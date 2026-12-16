import copy
import json
import os
import sqlite3
import time
from contextlib import contextmanager
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select,update,delete
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from fastapi.testclient import TestClient
from app import store,order_capture as orders,order_ledger as raw,order_financial_summary as model
from app import summary_service as service,runtime_health as health,analytics_sources as sources

SHOP={'id':'10','name':'MY','region':'MY','currency':'MYR','timezone':'Asia/Kuala_Lumpur'}

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'runtime.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    monkeypatch.setattr(sources,'shops',lambda w:[SHOP] if w=='default' else [])
    monkeypatch.setattr(health,'disk_release',lambda:health.LOADED_RELEASE)


def seed(oid='1'):
    order={'id':oid,'create_time':1793491200,'status':'DELIVERED','payment':{'currency':'MYR','total_amount':'10'},
        'line_items':[{'id':oid+'1','sku_id':'101','sale_price':'10'}]}
    with store.db(write=True) as conn:orders.persist(conn,'default','10',order)
    return order


def test_dedicated_service_rebuilds_and_recovers_lost_queue_without_platform(monkeypatch):
    seed()
    with store.db(write=True) as conn:conn.execute(delete(store.records).where(store.records.c.kind=='order_summary_dirty'))
    async def never(*a,**kw):raise AssertionError('summary repair cannot request platform')
    monkeypatch.setattr(sources,'request',never)
    worker=service.Service()
    result=worker.cycle('default',[SHOP])
    assert result['updated']==1
    with store.db() as conn:assert conn.execute(select(model.summaries.c.order_id)).scalar_one()=='1'
    assert not store.list_records('order_summary_dirty')
    assert store.list_records('summary_service_status')[0]['state']=='idle'


def test_deep_audit_repairs_stale_value_even_if_source_queue_was_lost():
    seed();worker=service.Service();worker.cycle('default',[SHOP])
    with store.db(write=True) as conn:conn.execute(update(model.summaries).values(order_status='WRONG'))
    # Force the persisted rolling audit cursor back to this actual order.
    audit=store.list_records('summary_reconcile')[0];audit.update(cursor='',next_at=0);store.save(audit,'summary_reconcile')
    worker.audit_at.clear();worker.cycle('default',[SHOP],now=time.time()+6)
    with store.db() as conn:assert conn.execute(select(model.summaries.c.order_status)).scalar_one()=='DELIVERED'


def test_one_lease_owner_and_crash_expiry_preserve_pending_queue():
    seed();now=time.time();first=service.Service(standalone=True);second=service.Service()
    assert first.cycle('default',[SHOP],now=now)['leased']
    seed('2')
    assert not second.cycle('default',[SHOP],now=now+1)['leased']
    assert store.list_records('order_summary_dirty')
    assert second.cycle('default',[SHOP],now=now+service.LEASE_SECONDS+2)['leased']
    assert not store.list_records('order_summary_dirty')


def test_summary_failure_not_archived_until_repair_verified(monkeypatch):
    seed();worker=service.Service()
    def broken(*a,**kw):raise model.SummaryError('SUMMARY_UNAPPROVED_TEST_CASE')
    original=model.rebuild;monkeypatch.setattr(model,'rebuild',broken)
    result=worker.cycle('default',[SHOP])
    assert result['errors'] and store.list_records('order_summary_dirty')
    alert=store.list_records('summary_sync_alert')[0]
    assert alert['status']=='active' and alert['code']=='SUMMARY_REVIEW_REQUIRED'
    assert store.list_records('financial_decision')[0]['status']=='pending'
    # No auto-approval: for the test restore the valid implementation and
    # model the source decision as explicitly resolved, then request local retry.
    monkeypatch.setattr(model,'rebuild',original)
    with store.db(write=True) as conn:
        for decision in store.list_records('financial_decision'):
            decision['status']='resolved';store.put(conn,'financial_decision',decision)
    from app.main import app
    client=TestClient(app)
    req=client.post('/api/system/summary/retry',json={'shop_id':'10'})
    assert req.status_code==202
    assert client.post('/api/system/summary/retry',json={'shop_id':'10'}).json()['id']==req.json()['id']
    worker.cycle('default',[SHOP],now=time.time()+3)
    saved=store.get(req.json()['id'],'summary_repair_request')
    assert saved['status']=='succeeded' and saved['data_verified']
    assert store.list_records('summary_sync_alert')[0]['status']=='resolved'


def test_runtime_receipts_check_loaded_version_age_and_capture_capabilities(monkeypatch):
    now=time.time()
    for role in health.ROLES:health.beat(role,force=True,details={'capture_kinds':['orders','finance','affiliate']} if role=='capture' else None)
    assert health.status('default',now=now+1)['ready']
    monkeypatch.setattr(health,'disk_release',lambda:'new-unloaded-code')
    report=health.status('default',now=now+1)
    assert not report['ready'] and not report['api_version_matches']
    monkeypatch.setattr(health,'disk_release',lambda:health.LOADED_RELEASE)
    assert not health.status('default',now=now+health.EXPIRES_SECONDS+1)['ready']
    health.beat('capture',force=True,details={'capture_kinds':['affiliate']})
    capture=next(r for r in health.status('default')['components'] if r['role']=='capture')
    assert not capture['ready'] and capture['state']=='partial'


def test_runtime_alerts_deduplicate_and_only_resolve_after_fresh_correct_receipts(monkeypatch):
    monkeypatch.setattr(health,'STARTED_AT',time.time()-60)
    health.monitor('default');health.monitor('default')
    assert len(store.list_records('service_health_alert'))==len(health.ROLES)
    for role in health.ROLES:health.beat(role,force=True,details={'capture_kinds':['orders','finance','affiliate']} if role=='capture' else None)
    health.monitor('default')
    assert all(r['status']=='resolved' for r in store.list_records('service_health_alert'))


def test_commit_outcome_unknown_is_never_replayed(monkeypatch):
    store.save({'id':'initial'},'test')
    original=Connection.commit;calls=[]
    def commit_then_fail(conn):
        original(conn)
        if conn.info.pop('simulate_uncertain_commit',False):
            raise OperationalError('redacted',{},sqlite3.OperationalError('database is locked'))
    monkeypatch.setattr(Connection,'commit',commit_then_fail)
    def write():
        calls.append(1)
        with store.db(write=True) as conn:
            store.put(conn,'test',{'id':'committed'})
            conn.info['simulate_uncertain_commit']=True
    with pytest.raises(OperationalError) as raised:store.local_transaction(write)
    assert len(calls)==1 and raised.value.database_transaction_stage=='commit'
    assert not raised.value.local_rollback_confirmed
    assert store.get('committed','test') is not None


def test_only_proven_rolled_back_body_busy_is_bounded_retry():
    store.save({'id':'initial'},'test');calls=[]
    def write():
        calls.append(1)
        with store.db(write=True) as conn:
            if len(calls)<3:
                exc=sqlite3.OperationalError('database is locked');exc.sqlite_errorcode=sqlite3.SQLITE_BUSY
                raise OperationalError('redacted',{},exc)
            store.put(conn,'test',{'id':'one'})
    store.local_transaction(write)
    assert len(calls)==3 and store.get('one','test')


def test_admission_retry_budget_never_enters_business_body_while_database_locked(monkeypatch):
    monkeypatch.setenv('DATABASE_BUSY_TIMEOUT_SECONDS','.02')
    store.save({'id':'initial'},'test')
    lock=sqlite3.connect(os.environ['DATABASE_PATH']);lock.execute('begin immediate')
    calls=[];body=[]
    def write():
        calls.append(1)
        with store.db(write=True):body.append(1)
    try:
        with pytest.raises(OperationalError) as raised:store.local_transaction(write)
        assert calls==[1] and not body
        assert raised.value.database_transaction_stage=='begin' and raised.value.local_rollback_confirmed
    finally:lock.rollback();lock.close()


def test_system_health_and_summary_routes_are_workspace_scoped_and_no_raw_mutation():
    seed();service.Service().cycle('default',[SHOP])
    from app.main import app
    client=TestClient(app)
    assert client.get('/api/system/runtime').json()['loaded_release']==health.LOADED_RELEASE
    assert client.get('/api/system/summary-status',headers={'X-Shop-ID':'other'}).json()['states']==[]
    assert client.post('/api/system/summary/retry',json={'shop_id':'10'},headers={'X-Shop-ID':'other'}).status_code==404
    assert client.post('/api/system/summary/retry',json={'shop_id':'10','sql':'DELETE'}).status_code==422


def test_new_service_and_summary_alerts_use_shared_notification_without_order_actions(monkeypatch):
    from app.database_notifications import inbox
    store.save({'id':'s','shop_id':'10','status':'active','code':'SUMMARY_BACKLOG','created_at':1},'summary_sync_alert')
    store.save({'id':'h','role':'api','status':'active','code':'SERVICE_HEARTBEAT_MISSING','message':'未收到当前版本心跳','created_at':1},'service_health_alert')
    notices=inbox('default')['items']
    for kind in ('summary_sync_alert','service_health_alert'):
        event=next(n for n in notices if n['source_kind']==kind)
        assert event['event_type']=='failure' and not event['requires_decision']
        assert not event['actions'] and event['next_action']
    local=next(n for n in notices if n['source_kind']=='summary_sync_alert')
    assert local['local_repair_available']


def test_stop_runtime_heartbeat_cancels_background_thread(monkeypatch):
    health.start('api');assert 'api' in health._threads
    event=health._threads['api'];health.stop('api')
    assert event.is_set() and 'api' not in health._threads


def test_supervisor_exit_receipt_releases_only_its_owned_processor_lease(monkeypatch):
    from app import summary_supervisor
    monkeypatch.setattr(summary_supervisor.os,'getpid',lambda:42)
    for pid,parent,owner in [(100,42,'owned'),(101,99,'other')]:
        store.save({'id':str(pid),'role':'summary','pid':pid,'state':'running','details':{'supervisor_pid':parent,'processor_id':owner}},'service_runtime',health.SYSTEM)
        store.save({'id':owner,'owner':owner,'until':100},'summary_service_lease')
    summary_supervisor.stopped_child(100)
    assert store.get('owned','summary_service_lease')['until']==0
    assert store.get('other','summary_service_lease')['until']==100
    assert store.get('100','service_runtime',health.SYSTEM)['state']=='stopped'
    assert store.get('101','service_runtime',health.SYSTEM)['state']=='running'


def test_idle_queue_never_fabricates_a_new_readback_time():
    state=service.publish('default',SHOP,time.time())
    assert state['last_verified_at'] is None
    seed();worker=service.Service();worker.cycle('default',[SHOP])
    receipt=store.list_records('summary_refresh_receipt')[0]
    state=service.publish('default',SHOP,time.time()+100)
    assert state['last_verified_at']==receipt['verified_at']


def test_api_watchdog_detects_dead_summary_without_summary_loop(monkeypatch):
    store.save({'id':'capture','shop_id':'10'},'order_capture')
    monkeypatch.setattr(health,'STARTED_AT',time.time()-60)
    health.monitor_workspaces()
    alert=next(v for v in store.list_records('service_health_alert') if v['role']=='summary')
    assert alert['code']=='SERVICE_HEARTBEAT_MISSING' and alert['status']=='active'
    health.beat('summary',force=True);health.monitor_workspaces()
    assert store.get(alert['id'],'service_health_alert')['status']=='resolved'


def test_backlog_age_and_receipt_use_the_actual_dirty_event_timestamp():
    seed();dirty=store.list_records('order_summary_dirty')[0]
    state=service.publish('default',SHOP,dirty['updated_at']+301)
    assert state['oldest_pending_at']==dirty['updated_at']
    assert store.list_records('summary_sync_alert')[0]['code']=='SUMMARY_BACKLOG'
    service.Service().cycle('default',[SHOP])
    receipt=store.list_records('summary_refresh_receipt')[0]
    assert receipt['source_event_at']==dirty['updated_at']
