"""Durable, bounded full-history reads for all authorized dashboard shops."""
from calendar import monthrange
import argparse
import asyncio
import json
import time
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
load_dotenv()
from app import analytics_sources as sources, store


def plan(workspace):
    plans=[]
    async def discover():
        for shop in sources.shops(workspace):
            today=datetime.now(ZoneInfo(shop['timezone'])).date()
            response=await sources.request(workspace,shop['id'],'/order/202309/orders/search',
                {'page_size':'1','sort_field':'create_time','sort_order':'ASC'},
                {'create_time_ge':1688169600,'create_time_lt':int(time.time())})
            data=response['data'];orders=data.get('orders')
            if orders is None and data.get('total_count')==0:orders=[]
            if not isinstance(orders,list) or (not orders and data.get('total_count')!=0):
                raise ValueError('历史起点查询未返回有效订单列表')
            first=datetime.fromtimestamp(orders[0]['create_time'],ZoneInfo(shop['timezone'])).date().replace(day=1) if orders else today.replace(day=1)
            cursor=first; jobs=[]
            while cursor<=today:
                end=min(cursor.replace(day=monthrange(cursor.year,cursor.month)[1]),today)
                window=sources.Window(start_date=cursor,end_date=end,shop_id=shop['id'])
                receipt=sources.enqueue(workspace,window,only_missing=True,
                    source_names=('orders','finance','affiliate'),include_previous=False,include_year_ago=False,
                    priority='background',history_sync=True)
                jobs.append(receipt['id']);cursor=end+timedelta(days=1)
            row={'id':'history:'+shop['id'],'shop_id':shop['id'],'region':shop['region'],'start_date':str(first),
                'end_date':str(today),'expected_orders':data.get('total_count'),'job_ids':jobs,'status':'queued','created_at':time.time()}
            store.save(row,'shop_history_sync',workspace);plans.append(row)
    asyncio.run(discover())
    return plans


def run(workspace):
    last=None
    while True:
        plans=store.list_records('shop_history_sync',workspace)
        ids={id for row in plans for id in row['job_ids']}
        jobs=[store.get(id,'analytics_job',workspace) for id in ids]
        pending=[j for j in jobs if j and j['status'] in ('history_queued','queued','running')]
        state={'jobs_total':len(jobs),'completed':sum(j and j['status']=='completed' for j in jobs),
            'partial':sum(j and j['status']=='partial' for j in jobs),'pending':len(pending)}
        if state!=last:print(json.dumps(state),flush=True);last=state
        if not pending:
            for row in plans:
                own=[store.get(id,'analytics_job',workspace) for id in row['job_ids']]
                row['status']='completed' if all(j and j['status']=='completed' for j in own) else 'partial'
                row['finished_at']=time.time();store.save(row,'shop_history_sync',workspace)
            return
        if not sources.process_one(ids):time.sleep(3)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--workspace',default='default');parser.add_argument('--plan',action='store_true')
    args=parser.parse_args()
    if args.plan:
        rows=plan(args.workspace)
        for r in rows:print(json.dumps({k:r[k] for k in ('region','start_date','end_date','expected_orders')},ensure_ascii=False),flush=True)
    run(args.workspace)

if __name__=='__main__':main()
