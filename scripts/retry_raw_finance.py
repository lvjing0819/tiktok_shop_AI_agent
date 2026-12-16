"""Retry only failed read-only statement pages from a finished live import."""
import argparse,asyncio,fcntl,json,os,sys,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from scripts.rebuild_raw_finance import Importer,sku_fingerprint,save
from app import order_ledger as raw,shop_api
import httpx


async def run(folder):
    initial=json.loads((folder/'progress.json').read_text())
    if initial['status']=='running':raise raw.LedgerError('全量导入尚未结束，不并行启动重复任务')
    result={'initial_report':str(folder/'progress.json'),'origin':'live_official_api_retry',
        'sku_before':sku_fingerprint(),'retries':[],
        'unhandled_errors':[{'shop_id':s,**e} for s,v in initial['shops'].items() for e in v.get('errors',[]) if e.get('phase')!='flows'],
        'unhandled_raw_reviews':[{ 'shop_id':s,'count':v.get('counts',{}).get('review',0)} for s,v in initial['shops'].items() if v.get('counts',{}).get('review',0)]}
    async with httpx.AsyncClient(timeout=30,follow_redirects=False) as client:
        token=shop_api.request_client.set(client)
        try:
            importer=Importer(initial['workspace'],folder,initial['history_to_exclusive'],result)
            for shop,state in initial['shops'].items():
                metadata={r['id']:r for r in json.loads((folder/(shop+'-live-statements.json')).read_text())} if (folder/(shop+'-live-statements.json')).exists() else {}
                for err in state.get('errors',[]):
                    if err.get('phase')!='flows':continue
                    sid=err['statement_id'];entry={'shop_id':shop,'statement_id':sid}
                    try:
                        counts=await importer.flows(shop,metadata[sid])
                        entry.update(status='completed' if not counts.get('review') else 'needs_review',counts=counts)
                    except Exception as e:entry.update(status='failed',error_class=type(e).__name__,code=getattr(e,'failure_code',getattr(e,'code',None)))
                    result['retries'].append(entry);save(folder/'retry-receipt.json',result)
        finally:shop_api.request_client.reset(token)
    result.update(sku_after=sku_fingerprint(),finished_at=time.time())
    result['sku_unchanged']=result['sku_before']==result['sku_after']==initial['sku_before']
    result['status']='completed' if result['sku_unchanged'] and not result['unhandled_errors'] and not result['unhandled_raw_reviews'] and all(v['status']=='completed' for v in result['retries']) else 'partial'
    save(folder/'retry-receipt.json',result);print(json.dumps(result,ensure_ascii=False))
    return 0 if result['status']=='completed' else 2


def main():
    p=argparse.ArgumentParser();p.add_argument('--report-dir',type=Path,required=True);args=p.parse_args();os.chdir(ROOT)
    with (ROOT/'work'/'finance-capture'/'sync.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit('已有财务同步任务，没有重复启动')
        raise SystemExit(asyncio.run(run(args.report_dir.resolve())))


if __name__=='__main__':main()
