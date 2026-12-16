"""Live-only full-history transaction import. Never writes either summary table."""
import argparse,asyncio,fcntl,hashlib,json,os,sqlite3,sys,time
import httpx
from collections import Counter
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT/'.env')
from sqlalchemy import inspect
from app import analytics_sources as source,store,order_ledger as raw
from app import raw_financial_records as ledger
from app import shop_api

FLOOR=1688169600
WINDOW=31*86400


def save(path,value):
    tmp=path.with_suffix('.tmp')
    fd=os.open(tmp,os.O_CREAT|os.O_TRUNC|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as f:json.dump(value,f,ensure_ascii=False,indent=2)
    os.replace(tmp,path)


def sku_fingerprint():
    url=store.database_url()
    if not url.startswith('sqlite:///'):raise ValueError('此次实机导入仅支持已核查的SQLite项目')
    c=sqlite3.connect('file:'+url[10:]+'?mode=ro',uri=True)
    h=hashlib.sha256();n=0
    for r in c.execute('select * from platform_order_sku_financial_summaries_v1 order by workspace,shop_id,order_id,sku_id'):
        h.update(json.dumps(r,ensure_ascii=False,separators=(',',':')).encode());h.update(b'\n');n+=1
    c.close();return {'rows':n,'sha256':h.hexdigest()}


class Importer:
    def __init__(self,workspace,folder,cutoff,progress):
        self.workspace,self.folder,self.cutoff,self.progress=workspace,folder,cutoff,progress
        self.last=0
        self.request_lock=asyncio.Lock()

    async def request(self,shop,path,query):
        async with self.request_lock:
            delay=1.05-(time.monotonic()-self.last)
            if delay>0:await asyncio.sleep(delay)
            self.last=time.monotonic()
        result=await asyncio.wait_for(source.request(self.workspace,shop,path,query),timeout=60)
        if result.get('code',0)!=0 or not isinstance(result.get('data'),dict):raise raw.LedgerError('未取得成功的官方API数据')
        return result

    def emit(self):
        save(self.folder/'progress.json',self.progress)
        print(json.dumps(self.progress,ensure_ascii=False),flush=True)

    async def statements(self,shop):
        found={}
        for lo in range(FLOOR,self.cutoff,WINDOW):
            hi=min(lo+WINDOW,self.cutoff);token='';seen=set()
            while True:
                reply=await self.request(shop,'/finance/202309/statements',{
                    'statement_time_ge':lo,'statement_time_lt':hi,'sort_field':'statement_time',
                    'sort_order':'ASC','page_size':'100',**({'page_token':token} if token else {})})
                data=reply['data'];rows=data.get('statements')
                if rows is None and not data.get('next_page_token'):rows=[]
                if not isinstance(rows,list):raise raw.LedgerError('结算单分页列表缺失')
                for row in rows:
                    sid=raw.identifier(row.get('id'),'结算单ID')
                    if not isinstance(row.get('statement_time'),int) or not lo<=row['statement_time']<hi:raise raw.LedgerError('结算单时间边界不一致')
                    if sid in found:raise raw.LedgerError('结算单分页ID重复')
                    found[sid]=row
                following=data.get('next_page_token') or ''
                if not following:break
                if following in seen or following==token:raise raw.LedgerError('结算单分页游标循环')
                seen.add(following);token=following
            if len(found) or lo+WINDOW>=self.cutoff:
                self.progress.update(shop_id=shop,phase='discover_statements',statements_found=len(found),window_end=hi)
                self.emit()
        values=sorted(found.values(),key=lambda v:(v['statement_time'],v['id']))
        save(self.folder/(shop+'-live-statements.json'),values)
        return values

    async def flows(self,shop,statement):
        sid=statement['id'];token='';tokens=set();ids=set();count=0;expected=None;counts=Counter()
        while True:
            reply=await self.request(shop,f'/finance/202501/statements/{sid}/statement_transactions',{
                'page_size':'100','sort_field':'order_create_time','sort_order':'ASC',**({'page_token':token} if token else {})})
            data=reply['data'];rows=data.get('transactions');total=data.get('total_count');following=data.get('next_page_token') or ''
            if data.get('id')!=sid:raise raw.LedgerError('流水结算单ID不匹配')
            if rows is None and total==0 and not following:rows=[]
            if not isinstance(rows,list) or not isinstance(total,int) or isinstance(total,bool):raise raw.LedgerError('流水分页列表或总数缺失')
            if expected is not None and total!=expected:raise raw.LedgerError('流水分页期间总数发生变化')
            expected=total;page_ids=[raw.identifier(v.get('id'),'平台流水ID') for v in rows]
            if len(set(page_ids))!=len(page_ids) or set(page_ids)&ids:raise raw.LedgerError('流水分页ID重复')
            count+=len(rows)
            if count>total or not following and count!=total:raise raw.LedgerError('流水分页数量不完整')
            if following and (following==token or following in tokens):raise raw.LedgerError('流水分页游标循环')
            # Validate the complete page before opening a short writer transaction.
            for value in rows:ledger.prepare(self.workspace,shop,sid,value,data,statement)
            with store.db(write=True) as conn:
                for value in rows:counts[ledger.insert(conn,self.workspace,shop,sid,value,data,statement)]+=1
            ids.update(page_ids)
            if not following:break
            tokens.add(following);token=following
        return dict(counts)


async def _run(args):
    folder=ROOT/'work'/'raw-finance-rebuild'/time.strftime('%Y%m%d-%H%M%S')
    folder.mkdir(parents=True,mode=0o700)
    before=sku_fingerprint()
    with store.db() as c:
        primary=inspect(c).get_pk_constraint(ledger.TABLE)['constrained_columns']
        if primary!=['workspace','shop_id','id']:raise raw.LedgerError('实际原始财务表仍是旧主键；拒绝插入')
    shops=source.shops(args.workspace)
    if args.shop:shops=[s for s in shops if s['id']==args.shop]
    if not shops:raise raw.LedgerError('没有可用的已授权店铺')
    state={'workspace':args.workspace,'status':'running','origin':'live_official_api',
        'history_from':FLOOR,'history_to_exclusive':int(time.time()),'shops':{},'sku_before':before}
    importer=Importer(args.workspace,folder,state['history_to_exclusive'],state)
    for shop in shops:
        sid=shop['id'];result={'region':shop.get('region'),'status':'running','statements':0,'completed_statements':0,'counts':{},'errors':[]}
        state['shops'][sid]=result;importer.emit()
        try:statements=await importer.statements(sid)
        except Exception as e:
            result.update(status='failed',errors=[{'phase':'statements','error_class':type(e).__name__,'code':getattr(e,'failure_code',getattr(e,'code',None))}]);importer.emit();continue
        result['statements']=len(statements);counts=Counter()
        queue=iter(statements)
        async def worker():
          for statement in queue:
            try:
                counts.update(await importer.flows(sid,statement));result['completed_statements']+=1
            except Exception as e:
                result['errors'].append({'phase':'flows','statement_id':statement['id'],'error_class':type(e).__name__,'code':getattr(e,'failure_code',getattr(e,'code',None)),
                    'detail':str(e) if isinstance(e,raw.LedgerError) else '读取失败，未把提交视为完成'})
            result['counts']=dict(counts);state.update(shop_id=sid,phase='statement_transactions',statement_id=statement['id']);importer.emit()
        await asyncio.gather(*(worker() for _ in range(4)))
        result['status']='completed' if not result['errors'] and not counts['review'] else 'needs_review';importer.emit()
    state['sku_after']=sku_fingerprint();state['sku_unchanged']=state['sku_after']==before
    state['status']='completed' if state['sku_unchanged'] and all(v['status']=='completed' for v in state['shops'].values()) else 'partial'
    state['finished_at']=time.time();importer.emit()
    return 0 if state['status']=='completed' else 2


async def run(args):
    async with httpx.AsyncClient(timeout=30,follow_redirects=False,
            limits=httpx.Limits(max_connections=4,max_keepalive_connections=4)) as client:
        token=shop_api.request_client.set(client)
        try:return await _run(args)
        finally:shop_api.request_client.reset(token)


def main():
    p=argparse.ArgumentParser();p.add_argument('--workspace',default='default');p.add_argument('--shop');p.add_argument('--apply',action='store_true');args=p.parse_args()
    if not args.apply:p.error('需要--apply才会从官方API读取并写入新表')
    os.chdir(ROOT)
    directory=ROOT/'work'/'finance-capture';directory.mkdir(parents=True,exist_ok=True)
    with (directory/'sync.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit('已有财务同步任务；没有启动重复任务')
        raise SystemExit(asyncio.run(run(args)))


if __name__=='__main__':main()
