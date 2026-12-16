"""Fresh full-history affiliate capture. Never builds a query list from old databases."""
import argparse
import asyncio
import fcntl
import json
import os
import sys
import time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT/'.env')
from app import store,analytics_sources as source,affiliate_orders as model,order_ledger as raw


async def _sync(workspace,shop_id):
    key=raw.digest([workspace,shop_id,'affiliate_history'])
    state=store.get(key,'affiliate_order_capture',workspace)
    if not state or 'cursor' not in state or state.get('status') in ('completed','needs_review'):
        cutoff=int(time.time())
        earliest=await source.request(workspace,shop_id,'/order/202309/orders/search',
            {'page_size':'1','sort_field':'create_time','sort_order':'ASC'},{})
        data=earliest.get('data') or {};rows=data.get('orders')
        if rows is None and data.get('total_count')==0:rows=[]
        if not isinstance(rows,list):raise model.CaptureError('无法从实时订单API核实历史起点')
        lo=rows[0]['create_time'] if rows else cutoff
        if isinstance(lo,bool) or not isinstance(lo,int) or not 0<lo<=cutoff:raise model.CaptureError('实时历史起点无效')
        state={'id':key,'shop_id':shop_id,'from_time':lo,'to_time':cutoff,'cursor':lo,'started_at':time.time(),
            'status':'running','inserted':0,'unchanged':0,'windows':0,'review_windows':0,
            'earliest_request_id':earliest.get('request_id'),'origin':'live_official_api','policy':model.POLICY}
    store.save(state,'affiliate_order_capture',workspace)
    try:
        while state['cursor']<state['to_time']:
            lo=state['cursor'];hi=min(lo+31*86400,state['to_time']);started=time.time()
            async with asyncio.timeout(300):pages=await model.read_window(workspace,shop_id,lo,hi)
            with store.db(write=True) as conn:
                receipt=model.ingest(conn,workspace,shop_id,pages,lo,hi,queried_at=started)
                state.update(cursor=hi,status='running',windows=state['windows']+1,
                    inserted=state['inserted']+receipt['inserted'],unchanged=state['unchanged']+receipt['unchanged'],
                    review_windows=state['review_windows']+int(not receipt['complete']),last_read_id=receipt['read_id'])
                store.put(conn,'affiliate_order_capture',state,workspace)
            print(json.dumps({k:state[k] for k in ('shop_id','status','cursor','to_time','windows','inserted','unchanged','review_windows')}),flush=True)
        state.update(status='needs_review' if state['review_windows'] else 'completed',finished_at=time.time(),error=None)
        store.save(state,'affiliate_order_capture',workspace)
        return state
    except Exception as exc:
        from app.failure_policy import exception_data
        info=exception_data(exc)
        state.update(status='retry',error_info={k:v for k,v in info.items() if k in ('code','http_status','upstream_code')},error={'type':type(exc).__name__,'code':info.get('code'),
            'upstream_code':getattr(exc,'code',None),'request_id':getattr(exc,'request_id',None)},updated_at=time.time())
        store.save(state,'affiliate_order_capture',workspace)
        raise


async def sync(workspace,shop_id):
    try:return await _sync(workspace,shop_id)
    except Exception as exc:
        from app.failure_policy import exception_data
        key=raw.digest([workspace,shop_id,'affiliate_history'])
        state=store.get(key,'affiliate_order_capture',workspace) or {'id':key,'shop_id':shop_id,'policy':model.POLICY}
        info=exception_data(exc)
        details={k:v for k,v in info.items() if k in ('code','http_status','upstream_code')}
        if getattr(exc,'code',None) is not None:details['upstream_code']=exc.code
        state.update(status='retry',error_info=details,updated_at=time.time())
        store.save(state,'affiliate_order_capture',workspace)
        raise


async def run(args):
    shops=source.shops(args.workspace)
    if args.shop:shops=[s for s in shops if s['id']==args.shop]
    if not shops:raise ValueError('没有匹配的已授权店铺')
    results=[]
    for shop in shops:
        try:
            value=await sync(args.workspace,shop['id'])
            print(json.dumps(value),flush=True);results.append(value['status']=='completed')
        except Exception as exc:
            from app.failure_policy import exception_data
            print(json.dumps({'shop_id':shop['id'],'status':'retry','error_type':type(exc).__name__,
                'code':exception_data(exc).get('code'),'upstream_code':getattr(exc,'code',None)}),flush=True);results.append(False)
    return all(results)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--workspace',default='default');parser.add_argument('--shop')
    args=parser.parse_args();os.chdir(ROOT)
    folder=ROOT/'work'/'affiliate-orders';folder.mkdir(parents=True,exist_ok=True)
    with (folder/'sync.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:print('已有联盟订单历史同步，本次不重复启动。');return
        raise SystemExit(0 if asyncio.run(run(args)) else 2)

if __name__=='__main__':main()
