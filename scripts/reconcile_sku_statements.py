"""Verify/apply only the user-approved statement-reference repair rule.

No DDL, no raw transaction writes, no legacy sync restart, no source cutover.
Historical backups are evidence only; nothing is restored from them.
"""
import argparse,asyncio,csv,fcntl,hashlib,json,os,sqlite3,sys,time
from contextlib import contextmanager
from pathlib import Path
from collections import Counter,defaultdict
from uuid import uuid4
import httpx
from sqlalchemy import create_engine,select
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT/'.env')
from app import store,shop_api as api,order_ledger as raw,finance_capture as finance,audit_ledger
from app import sku_statement_reconciliation as rule


def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix(path.suffix+'.tmp')
    fd=os.open(temporary,os.O_CREAT|os.O_TRUNC|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as f:json.dump(value,f,ensure_ascii=False,indent=2)
    os.replace(temporary,path)


def readonly(path):
    c=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=10);c.row_factory=sqlite3.Row
    c.execute('PRAGMA query_only=ON');return c


@contextmanager
def transaction(engine):
    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE');conn.info.pop('audit_heads',None)
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback();raise
        heads=conn.info.pop('audit_heads',None)
        if heads:audit_ledger.flush(heads)  # Commit uncertainty is not replayed.


def fingerprint(c,table):
    columns=[r['name'] for r in sorted(c.execute('pragma table_info('+table+')'),key=lambda r:r['pk']) if r['pk']]
    h=hashlib.sha256();n=0
    for r in c.execute('select * from '+table+' order by '+','.join(columns)):
        h.update(raw.encoded(list(r)).encode());h.update(b'\n');n+=1
    return {'rows':n,'sha256':h.hexdigest()}


class Client:
    def __init__(self,credentials):
        self.credentials=credentials;self.last=0;self.lock=asyncio.Lock();self.evidence=[]
    async def get(self,shop,path,query):
        cfg,tokens,cipher=self.credentials[shop]
        if tokens.get('access_token_expire_in',0)<time.time()+120:raise rule.RecheckRequired('AUTH_EXPIRED')
        async with self.lock:
            await asyncio.sleep(max(0,self.last+getattr(self,"interval",.26)-time.monotonic()));self.last=time.monotonic()
        for attempt in range(3):
            params={'app_key':cfg['app_key'],'timestamp':str(int(time.time())),'shop_cipher':cipher,**query}
            params['sign']=api.sign(path,params,b'',cfg['app_secret'])
            try:
                response=await api._request_json(api.API_ROOT+path,params=params,headers={'x-tts-access-token':tokens['access_token'],'Content-Type':'application/json'})
                result={'response':response,'fetched_at':time.time()}
                self.evidence.append({'shop_id':shop,'path':path,'query':query,**result});return result
            except api.ShopError as exc:
                if attempt==2 or getattr(exc,'failure_code',None) not in ('RATE_LIMITED','NETWORK_TIMEOUT','NETWORK_UNAVAILABLE','UPSTREAM_UNAVAILABLE'):raise
                await asyncio.sleep(2**attempt)
    async def statements(self,shop,lo,hi):
        result={};oldest=time.time()
        for start in range(lo,hi,31*86400):
            end=min(start+31*86400,hi);token='';seen=set()
            while True:
                page=await self.get(shop,'/finance/202309/statements',{'statement_time_ge':start,'statement_time_lt':end,
                    'sort_field':'statement_time','sort_order':'ASC','page_size':'100',**({'page_token':token} if token else {})})
                oldest=min(oldest,page['fetched_at']);data=page['response']['data'];rows=data.get('statements')
                if rows is None and not data.get('next_page_token'):rows=[]
                if not isinstance(rows,list):raise rule.RecheckRequired('INCOMPLETE_STATEMENT_HEADERS')
                for r in rows:
                    sid=raw.identifier(r.get('id'),'结算单ID')
                    if sid in result or not isinstance(r.get('statement_time'),int) or not start<=r['statement_time']<end:
                        raise rule.RecheckRequired('STATEMENT_HEADER_PAGINATION_CHANGED')
                    result[sid]=r
                next_token=data.get('next_page_token') or ''
                if not next_token:break
                if next_token==token or next_token in seen:raise rule.RecheckRequired('STATEMENT_HEADER_CURSOR_LOOP')
                seen.add(next_token);token=next_token
        return result,oldest
    async def flows(self,shop,statement):
        pages=[];token='';seen=set()
        while True:
            page=await self.get(shop,f'/finance/202501/statements/{statement}/statement_transactions',
                {'page_size':'100','sort_field':'order_create_time','sort_order':'ASC',**({'page_token':token} if token else {})})
            pages.append(page);next_token=page['response']['data'].get('next_page_token') or ''
            if not next_token:break
            if next_token==token or next_token in seen:raise rule.RecheckRequired('STATEMENT_FLOW_CURSOR_LOOP')
            seen.add(next_token);token=next_token
        rule.complete_statement(pages,statement);return pages


def credentials(c,workspace):
    configs=[api.config()];result={}
    for r in c.execute("select payload from records_v2 where kind='shop_grant' and shop=?",(workspace,)):
        g=json.loads(r['payload'])
        if g.get('sealed_config'):configs.append(json.loads(api.cipher().decrypt(g['sealed_config'].encode())))
    for r in c.execute("select payload from records_v2 where kind='shop_connection' and shop=?",(workspace,)):
        connection=json.loads(r['payload'])
        if connection.get('status')!='connected' or not connection.get('sealed'):continue
        for cfg in configs:
            if cfg.get('binding')!=connection.get('binding'):continue
            data=api.unseal(connection['sealed'],cfg)
            for shop in data.get('shops',[]):
                if shop['id'] in result and result[shop['id']][0]['binding']!=cfg['binding']:raise rule.RecheckRequired('AMBIGUOUS_SHOP_AUTHORIZATION')
                result[shop['id']]=(cfg,data['tokens'],shop['cipher'])
    return result


async def run(args):
    url=store.database_url()
    if not url.startswith('sqlite:///'):raise ValueError('本次执行仅支持已核查SQLite项目')
    db_path=Path(url[10:]).absolute();c=readonly(db_path);history=readonly(args.history_db)
    before={t:fingerprint(c,t) for t in (finance.records.name,finance.summaries.name)}
    native_columns={r['name'] for r in c.execute('pragma table_info('+finance.records.name+')')}
    if {'source','source_id'}&native_columns:raise rule.RecheckRequired('RAW_TABLE_NOT_REBUILT')
    current={}
    for r in c.execute('select * from '+finance.summaries.name+' where workspace=?',(args.workspace,)):
        v=dict(r);v['adjustment_details']=json.loads(v['adjustment_details']) if isinstance(v.get('adjustment_details'),str) else v.get('adjustment_details')
        current[(v['shop_id'],v['order_id'],v['sku_id'])]=v
    auth=credentials(c,args.workspace);c.close()
    targets=[]
    for r in csv.DictReader(args.candidate_csv.open(encoding='utf-8-sig')):
        if r['field']!='base_statement_id' or r['workspace']!=args.workspace:continue
        key=(r['shop_id'],r['order_id'],r['sku_id']);saved=current.get(key)
        if saved and saved['base_statement_id']==r['stored']:
            targets.append({'shop_id':key[0],'order_id':key[1],'sku_id':key[2],'old':r['stored'],'new':r['live'],'summary':saved})
    old_statements={};old_orders={}
    for row in history.execute('select * from platform_financial_records_v1 where workspace=?',(args.workspace,)):
        if row['source']=='statement':old_statements[(row['shop_id'],row['source_id'])]=raw.unseal(row['sealed'])['record']
        elif row['source']=='order_financial':old_orders[(row['shop_id'],row['source_id'])]=raw.unseal(row['sealed'])['record']
    history.close()
    byshop=defaultdict(list)
    for target in targets:byshop[target['shop_id']].append(target)
    client=Client(auth);engine=create_engine(url,connect_args={'timeout':10})
    run_id=str(uuid4());report={'id':run_id,'policy':rule.POLICY,'mode':'apply' if args.apply else 'check_only','started_at':time.time(),
        'target_sku_rows':len(targets),'target_orders':len({(t['shop_id'],t['order_id']) for t in targets}),'updated':0,'results':[]}
    args.output.mkdir(parents=True,exist_ok=True)
    if args.apply:
        with transaction(engine) as conn:rule.authorize_policy(conn,args.workspace)
    results=report['results'];flow_cache={};order_cache={};headers_by_shop={}
    async with httpx.AsyncClient(timeout=30,follow_redirects=False) as http:
        token=api.request_client.set(http)
        try:
            for shop,rows in byshop.items():
                originals=[old_statements.get((shop,t['old'])) for t in rows]
                times=[v['statement_time'] for v in originals if v and isinstance(v.get('statement_time'),int)]
                if not times:
                    for t in rows:results.append({k:v for k,v in t.items() if k!='summary'}|{'status':'pending','reason':'MISSING_HISTORICAL_STATEMENT'})
                    continue
                try:headers,header_at=await client.statements(shop,min(times),max(times)+86400)
                except Exception as exc:
                    for t in rows:results.append({k:v for k,v in t.items() if k!='summary'}|{'status':'pending','reason':getattr(exc,'code',getattr(exc,'failure_code',type(exc).__name__))})
                    continue
                headers_by_shop[shop]=headers
                for t in rows:
                    item={k:v for k,v in t.items() if k!='summary'};item['status']='pending'
                    try:
                        changes=rule.statement_changes(old_statements.get((shop,t['old'])),headers.get(t['new']),t['old'],t['new'])
                        if changes:
                            item['difference_hash']=raw.digest([old_statements.get((shop,t['old'])),headers.get(t['new'])])
                            raise rule.RecheckRequired('STATEMENT_FIELDS_CHANGED',changes)
                        order_key=(shop,t['order_id'])
                        if order_key not in order_cache:
                            order_cache[order_key]=await client.get(shop,f"/finance/202501/orders/{t['order_id']}/statement_transactions",{})
                        fetched=order_cache[order_key];old=old_orders.get(order_key)
                        if old is None:raise rule.RecheckRequired('MISSING_HISTORICAL_ORDER_FINANCE')
                        after=fetched['response']['data'];mapping=rule.reference_mapping(old,after,t['order_id'])
                        proofs={}
                        for a,b in mapping.items():
                            if a==b:continue
                            for sid in (a,b):
                                if (shop,sid) not in flow_cache:flow_cache[(shop,sid)]=await client.flows(shop,sid)
                                proofs[sid]=flow_cache[(shop,sid)]
                        old_headers={a:old_statements.get((shop,a)) for a,b in mapping.items() if a!=b}
                        new_headers={b:headers.get(b) for a,b in mapping.items() if a!=b}
                        evidence={'before_order':old,'after_order':after,'old_statements':old_headers,'new_statements':new_headers,
                            'flow_pages':proofs,'fetched_at':fetched['fetched_at'],'header_fetched_at':header_at}
                        proposal=rule.plan(t['summary'],old,after,old_headers,new_headers,proofs,fetched_at=fetched['fetched_at'],header_fetched_at=header_at)
                        if not proposal:item.update(status='unchanged',reason='NO_REFERENCE_CHANGE')
                        elif args.apply:
                            with transaction(engine) as conn:identity=rule.apply(conn,proposal,evidence)
                            # Separate connection readback verifies the committed row and its history.
                            with engine.connect() as conn:
                                saved=conn.execute(select(finance.summaries).where(*raw.key_clause(finance.summaries,args.workspace,shop,order_id=t['order_id'],sku_id=t['sku_id']))).mappings().one()
                                event=store.get(identity,rule.HISTORY_KIND,args.workspace,conn)
                                if raw.digest(dict(saved))!=event['after_hash']:raise rule.RecheckRequired('COMMITTED_READBACK_MISMATCH')
                            item.update(status='updated_verified',history_id=identity);report['updated']+=1
                        else:item.update(status='eligible',reason='VERIFIED_ID_ONLY_CHANGE')
                    except audit_ledger.AuditError:raise  # May be committed; never blindly replay.
                    except Exception as exc:
                        item.update(reason=getattr(exc,'code',type(exc).__name__),fields=getattr(exc,'paths',[]))
                    results.append(item)
                print(json.dumps({'shop_id':shop,'checked_sku_rows':len(rows),'updated':report['updated'],'reasons':dict(Counter(r.get('reason','updated') for r in results if r['shop_id']==shop))},ensure_ascii=False),flush=True)
        finally:api.request_client.reset(token)
    if args.apply:
        with transaction(engine) as conn:
            for shop,rows in byshop.items():
                pending=[r for r in results if r['shop_id']==shop and r['status']=='pending']
                if not pending:continue
                group_keys={(r['old'],r['new']) for r in pending};sample=pending[0]
                affected=sorted({r['order_id'] for r in pending});reason_counts=dict(Counter(r['reason'] for r in pending))
                identity=raw.digest([rule.POLICY,shop,pending])
                if not store.get(identity,'financial_decision',args.workspace,conn):
                    evidence={'before':{'record':old_statements.get((shop,sample['old']),{})},
                        'after':{'record':headers_by_shop.get(shop,{}).get(sample['new'],{})},'blocked_rows':pending,'run_id':run_id}
                    store.put(conn,'financial_decision',{'id':identity,'shop_id':shop,'code':'STATEMENT_REFERENCE_REVIEW_REQUIRED',
                        'title':'结算单关联更新需要确认','message':f'{len(affected)}笔订单未更新结算单关联：除了ID，还有其他财务变化或缺少完整证据。请核对付款时间、费用明细等差异。',
                        'business_key':{'statement_group_count':len(group_keys),'order_count':len(affected)},'status':'pending','policy':rule.POLICY,
                        'table':finance.summaries.name,'created_at':time.time(),'sealed_evidence':raw.seal(evidence),'reason_counts':reason_counts},args.workspace)
            store.put(conn,'sku_statement_run',{'id':run_id,'policy':rule.POLICY,'status':'completed','updated':report['updated'],
                'checked':len(results),'pending':sum(r['status']=='pending' for r in results),'consumer':'reconcile_sku_statements_cli',
                'implementation_hash':hashlib.sha256(Path(rule.__file__).read_bytes()).hexdigest(),'finished_at':time.time()},args.workspace)
    c=readonly(db_path);report['tables_before']=before;report['tables_after']={t:fingerprint(c,t) for t in before};c.close()
    report.update(status='completed',finished_at=time.time(),pending=sum(r['status']=='pending' for r in results),
        raw_financial_table_unchanged=before[finance.records.name]==report['tables_after'][finance.records.name],
        reason_counts=dict(Counter(r.get('reason','updated') for r in results)),api_requests=len(client.evidence))
    save(args.output/'receipt.json',report)
    save(args.output/'api-evidence-sealed.json',{'sealed':raw.seal(client.evidence)})
    with (args.output/'待确认明细.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=['shop_id','order_id','sku_id','old','new','status','reason','fields'],extrasaction='ignore');writer.writeheader();writer.writerows(results)
    print(json.dumps({k:v for k,v in report.items() if k!='results'},ensure_ascii=False),flush=True)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--workspace',default='default')
    parser.add_argument('--history-db',type=Path,required=True);parser.add_argument('--candidate-csv',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--apply',action='store_true')
    args=parser.parse_args();os.chdir(ROOT)
    with (ROOT/'work'/'sku-statement-reconcile.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);asyncio.run(run(args))
if __name__=='__main__':main()
