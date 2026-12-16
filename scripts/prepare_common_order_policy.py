"""Prepare a common baseline; retain local rules as unapproved candidates, never merge automatically."""
import argparse,json,os,re,sys,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))

def main():
    p=argparse.ArgumentParser();p.add_argument('--workspace',default='default');p.add_argument('--apply',action='store_true')
    args=p.parse_args()
    if not re.fullmatch('[A-Za-z0-9_-]{1,64}',args.workspace):p.error('工作区标识无效')
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env');os.chdir(ROOT)
    from app import store,order_policy_runtime as runtime
    from sqlalchemy import select
    if args.apply:
        folder=ROOT/'work'/'common-order-policy';folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        with store.db(write=True) as c:
            original=[json.loads(payload) for payload, in c.execute(select(store.records.c.payload).where(
                store.records.c.kind=='order_update_policy',store.records.c.shop==args.workspace))]
            common=store.get(runtime.policy_id(workspace=args.workspace),'order_update_policy',args.workspace,c)
            if not common:
                backup=folder/(args.workspace+'-before-'+time.strftime('%Y%m%d-%H%M%S')+'.json')
                fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'w') as f:json.dump({'workspace':args.workspace,'policies':original},f,ensure_ascii=False,indent=2)
            runtime.bootstrap_common(c,args.workspace)
            for row in original:
                if row['id']!=runtime.policy_id(workspace=args.workspace) and store.get(row['id'],'order_update_policy',args.workspace,c)!=row:raise ValueError('旧店铺规则历史回读不一致，已回滚')
    result=runtime.listing(args.workspace)
    print(json.dumps({'workspace':args.workspace,'prepared':bool(result['items']),'scope':result['scope'],
        'common_rule_count':sum(len(v.get('rules',[])) for v in result['items']),
        'candidates':[{'id':v['id'],'fields':v['definition']['fields'],'origin_shops':v['origin_shops'],'status':v['status']} for v in result['candidates']],
        'runtime_loaded':bool(result['items']) and all(v['runtime_status']=='loaded' for v in result['items']),
        'raw_orders_or_finance_modified':False},ensure_ascii=False),flush=True)
if __name__=='__main__':main()
