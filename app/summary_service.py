"""Independent local-only read-model repair. Never queries platform or edits raw facts."""
import fcntl
import json
import logging
import os
import signal
import time
from collections import defaultdict
from pathlib import Path
from uuid import uuid4
from sqlalchemy import select,exists,func
from app import store,order_financial_summary as model,order_capture as orders,order_ledger as raw

ROOT=Path(__file__).resolve().parents[1]
LEASE_SECONDS=90
BATCH=50
DEEP_BATCH=10
logger=logging.getLogger(__name__)

class LeaseLost(RuntimeError):pass


def identity(workspace,shop_id,suffix):return raw.digest([workspace,shop_id,suffix])


def ensure_dirty(workspace,shop_id,oid):
    key=raw.digest([workspace,shop_id,oid])
    with store.db(write=True) as conn:
        if not store.get(key,'order_summary_dirty',workspace,conn):model.mark_dirty(conn,workspace,shop_id,oid)


def audit(workspace,shop,now):
    """Fast missing-row repair plus a bounded rolling deep source-version check."""
    sid=shop['id'];key=identity(workspace,sid,'summary_audit')
    state=store.get(key,'summary_reconcile',workspace) or {'id':key,'shop_id':sid,'cursor':'','next_at':0,'scanned':0}
    with store.db() as conn:
        missing=list(conn.execute(select(orders.headers.c.order_id).where(*raw.key_clause(orders.headers,workspace,sid),
            ~exists(select(1).where(model.summaries.c.workspace==orders.headers.c.workspace,
                model.summaries.c.shop_id==orders.headers.c.shop_id,model.summaries.c.order_id==orders.headers.c.order_id))).limit(100)).scalars())
    for oid in missing:ensure_dirty(workspace,sid,oid)
    if state['next_at']>now:return {'missing_queued':len(missing),'checked':0}
    with store.db() as conn:
        ids=list(conn.execute(select(orders.headers.c.order_id).where(*raw.key_clause(orders.headers,workspace,sid),
            orders.headers.c.order_id>state['cursor']).order_by(orders.headers.c.order_id).limit(DEEP_BATCH)).scalars())
    mismatches=0
    for oid in ids:
        try:
            with store.db() as conn:
                if conn.dialect.name=='sqlite':conn.exec_driver_sql('BEGIN')
                expected=model.rebuild(conn,workspace,shop,oid,inspect_only=True)
                actual=conn.execute(select(model.summaries).where(*raw.key_clause(model.summaries,workspace,sid,order_id=oid))).mappings().first()
                same=expected is not None and model.projection_matches(actual,expected)
            if not same:ensure_dirty(workspace,sid,oid);mismatches+=1
        except raw.LedgerError:
            # The normal repair path preserves business evidence and asks the
            # user. Auditing never invents a fee or relaxes a merge rule.
            ensure_dirty(workspace,sid,oid);mismatches+=1
    state.update(cursor=ids[-1] if ids else '',next_at=now if ids else now+300,
        scanned=state['scanned']+len(ids),last_checked_at=now,policy=model.POLICY)
    store.save(state,'summary_reconcile',workspace)
    return {'missing_queued':len(missing),'checked':len(ids),'mismatch_queued':mismatches}


def publish(workspace,shop,now,error=None,allow_resolve=True):
    sid=shop['id'];pending=[r for r in store.list_records('order_summary_dirty',workspace) if r['shop_id']==sid]
    oldest=min((r.get('updated_at',r.get('observed_at',now)) for r in pending),default=now)
    review=next((r.get('error') for r in pending if r.get('error')),None)
    code=(error or {}).get('code') or ('SUMMARY_REVIEW_REQUIRED' if review else 'SUMMARY_BACKLOG' if pending and now-oldest>300 else None)
    aid=identity(workspace,sid,'summary_alert');key=identity(workspace,sid,'summary_status')
    verified=max((r.get('verified_at',0) for r in store.list_records('summary_refresh_receipt',workspace) if r.get('shop_id')==sid),default=0)
    with store.db(write=True) as conn:
        previous=store.get(key,'summary_service_status',workspace,conn) or {}
        value={'id':key,'shop_id':sid,'checked_at':now,'pending':len(pending),'oldest_pending_at':oldest if pending else None,
            'state':'failed' if error else 'review' if review else 'processing' if pending else 'idle',
            'last_verified_at':verified or previous.get('last_verified_at'),'error':error,'policy':model.POLICY}
        store.put(conn,'summary_service_status',value,workspace)
        old=store.get(aid,'summary_sync_alert',workspace,conn)
        if code:
            detail={k:v for k,v in (error or {}).items() if k in ('code','database_error_code','database_error_name','database_transaction_stage','database_rollback_confirmed')}
            if not old or old.get('status')!='active' or old.get('code')!=code:
                store.put(conn,'summary_sync_alert',{'id':aid,'shop_id':sid,'status':'active','code':code,
                    'created_at':now,'updated_at':now,'detail':detail,'pending':len(pending)},workspace)
        elif old and old.get('status')=='active' and not pending and allow_resolve:
            store.put(conn,'summary_sync_alert',{**old,'status':'resolved','resolved_at':now},workspace)
    return value


class Service:
    def __init__(self,standalone=False):
        self.owner=str(uuid4());self.audit_at={};self.monitor_at=0;self.standalone=standalone

    def cycle(self,workspace,shops,now=None):
        now=time.time() if now is None else now
        lid=raw.digest([workspace,'summary_service_lease'])
        with store.db(write=True) as conn:
            lease=store.get(lid,'summary_service_lease',workspace,conn) or {}
            if lease.get('until',0)>now and lease.get('owner')!=self.owner:return {'leased':False}
            store.put(conn,'summary_service_lease',{'id':lid,'owner':self.owner,'until':now+LEASE_SECONDS},workspace)
        result=None
        try:
            for shop in shops:
                key=(workspace,shop['id'])
                if now-self.audit_at.get(key,0)>=5:
                    audit(workspace,shop,now);self.audit_at[key]=now
            def fence(conn):
                lease=store.get(lid,'summary_service_lease',workspace,conn) or {}
                if lease.get('owner')!=self.owner or lease.get('until',0)<time.time():raise LeaseLost('SUMMARY_LEASE_LOST')
                if lease['until']<time.time()+45:
                    store.put(conn,'summary_service_lease',{'id':lid,'owner':self.owner,'until':time.time()+LEASE_SECONDS},workspace)
            requests={}
            for req in store.list_records('summary_repair_request',workspace):
                if req.get('status') not in ('queued','running'):continue
                if req['shop_id'] not in {s['id'] for s in shops}:continue
                with store.db(write=True) as conn:
                    fence(conn)
                    latest=store.get(req['id'],'summary_repair_request',workspace,conn)
                    if latest.get('status') not in ('queued','running'):continue
                    latest.update(status='running',started_at=latest.get('started_at') or now,message='正在检查并补算；不修改原始订单或财务数据。')
                    store.put(conn,'summary_repair_request',latest,workspace)
                    for dirty in store.list_records('order_summary_dirty',workspace):
                        if dirty['shop_id']==req['shop_id']:
                            dirty['next_at']=0;store.put(conn,'order_summary_dirty',dirty,workspace)
                    requests[req['shop_id']]=latest
            def verified(conn,event,values):
                from app.runtime_health import LOADED_RELEASE
                store.put(conn,'summary_refresh_receipt',{'id':identity(workspace,event['shop_id'],event['order_id']),
                    'shop_id':event['shop_id'],'order_id':event['order_id'],'source_version':values['source_version'],
                    'source_event_at':event.get('updated_at',event.get('observed_at')),'verified_at':time.time(),'processor_id':self.owner,
                    'release':LOADED_RELEASE,'policy':model.POLICY,'all_fields_verified':True},workspace)
            result=model.refresh_dirty(workspace,shops,limit=BATCH,fence=fence,on_verified=verified)
            for shop in shops:
                model.acknowledge(workspace,shop['id'],'summary_service')
                req=requests.get(shop['id'])
                state=publish(workspace,shop,now,allow_resolve=req is None)
                if req and (not state['pending'] or state['state']=='review'):
                    req.update(status='needs_review' if state['state']=='review' else 'succeeded',finished_at=time.time(),
                        data_verified=not state['pending'],pending=state['pending'],
                        message='存在待确认财务情况，未覆盖原值。' if state['state']=='review' else '本次待刷新队列已处理并回读核验，原始数据未修改。')
                    store.save(req,'summary_repair_request',workspace)
                    publish(workspace,shop,now)
            from app.data_source_migration import reconcile
            reconcile(workspace)
            return {'leased':True,**result}
        except LeaseLost:
            return {'leased':False,'recovered_by_other':True}
        except Exception as exc:
            from app.failure_policy import exception_data
            details=exception_data(exc)
            if details.get('code')=='UPSTREAM_UNKNOWN':details={'code':'SUMMARY_REFRESH_FAILED','error_origin':'local_summary','exception_type':type(exc).__name__}
            for shop in shops:
                try:publish(workspace,shop,now,details)
                except Exception:logger.warning('summary_failure_notice_pending')
            raise
        finally:
            with store.db(write=True) as conn:
                lease=store.get(lid,'summary_service_lease',workspace,conn) or {}
                if lease.get('owner')==self.owner:
                    # Hold a short gap so helper loops do not duplicate a just
                    # completed cycle; a dead process recovers after its lease.
                    store.put(conn,'summary_service_lease',{'id':lid,'owner':self.owner,'until':time.time()+(LEASE_SECONDS if self.standalone else 2)},workspace)

    def tick(self):
        from app import analytics_sources,runtime_health
        with store.db() as conn:
            workspaces=list(conn.execute(select(store.records.c.shop).where(store.records.c.kind.in_(
                ('order_summary_dirty','order_capture','finance_capture'))).distinct()).scalars())
        results=[]
        for workspace in workspaces:
            shops=analytics_sources.shops(workspace)
            if not shops:continue
            results.append(self.cycle(workspace,shops))
            if time.time()-self.monitor_at>30:runtime_health.monitor(workspace)
        if time.time()-self.monitor_at>30:self.monitor_at=time.time()
        return results


_helper=None
def helper_tick():
    global _helper
    if _helper is None:_helper=Service()
    return _helper.tick()

def main():
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env');os.chdir(ROOT)
    logging.basicConfig(level=logging.INFO)
    folder=Path(os.getenv('SUMMARY_SERVICE_DIR',str(ROOT/'work'/'summary-service'))).resolve();folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (folder/'service.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        from app import runtime_health
        service=Service(standalone=True)
        supervisor=os.getenv('SUMMARY_SUPERVISOR_PID','')
        details={'summary_policy':model.POLICY,'processor_id':service.owner}
        if supervisor.isdigit():details['supervisor_pid']=int(supervisor)
        runtime_health.start('summary',details)
        def stop(signum,frame):raise KeyboardInterrupt
        signal.signal(signal.SIGTERM,stop)
        failures=0
        try:
            while True:
                if supervisor.isdigit() and os.getppid()!=int(supervisor):break
                backlog=False
                try:
                    results=service.tick()
                    backlog=any(r.get('updated',0)>=BATCH for r in results)
                    failures=0
                except Exception as exc:
                    failures+=1
                    from app.failure_policy import exception_data
                    info=exception_data(exc)
                    logger.warning('summary_cycle_failed_checkpoint_retained %s',json.dumps({k:info[k] for k in
                        ('code','database_error_code','database_error_name','database_transaction_stage','database_rollback_confirmed') if k in info}))
                time.sleep(.15 if backlog else min(30,5*max(1,failures)))
        except KeyboardInterrupt:pass
        finally:
            runtime_health.stop('summary')
            with store.db(write=True) as conn:
                leases=conn.execute(select(store.records.c.shop,store.records.c.payload).where(store.records.c.kind=='summary_service_lease')).all()
                for workspace,payload in leases:
                    lease=json.loads(payload)
                    if lease.get('owner')==service.owner:
                        lease['until']=0;store.put(conn,'summary_service_lease',lease,workspace)

if __name__=='__main__':main()
