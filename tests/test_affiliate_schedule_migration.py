import asyncio
import copy
from datetime import datetime,date
from zoneinfo import ZoneInfo
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from app import store,capture_scheduler as scheduler,affiliate_orders as affiliate,order_ledger as raw,analytics_sources as source
from app import data_source_migration as migration,capture_progress


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'migration.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY',Fernet.generate_key().decode())
    monkeypatch.setattr(source,'shops',lambda workspace:[SHOP] if workspace=='default' else [])
    monkeypatch.setattr(scheduler,'ROOT',tmp_path)

SHOP={'id':'10','region':'MY','timezone':'Asia/Kuala_Lumpur','name':'shop','currency':'MYR'}
def stamp(s):return datetime.fromisoformat(s).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
def seed_capture():
    lo=int(stamp('2026-11-01T00:00:00'));hi=lo+86400
    value={'id':'100','create_time':lo+60,'skus':[{'sku_id':'200','creator_username':'creator','quantity':1,
        'settlement_status':'SETTLED','actual_paid_commission':{'amount':'2','currency':'MYR'}}]}
    page={'response':{'code':0,'request_id':'real-response','data':{'orders':[value],'total_count':1}},'retrieved_at':hi}
    with store.db(write=True) as conn:
        affiliate.ingest(conn,'default','10',[page],lo,hi,queried_at=hi)
        state={'id':raw.digest(['default','10','affiliate_history']),'shop_id':'10','policy':affiliate.POLICY,
            'status':'completed','from_time':lo,'to_time':hi,'started_at':hi-1,'finished_at':hi+1,
            'earliest_request_id':'earliest-response','cursor':hi}
        store.put(conn,'affiliate_order_capture',state,'default')
    return state


def seed_order_sources():
    from app import order_financial_summary as summary
    with store.db(write=True) as c:
        for kind,prefix in [('order_capture','order_capture_v1'),('finance_capture','finance_capture_v1')]:
            store.put(c,kind,{'id':source.key(prefix,'default','10'),'shop_id':'10','status':'completed'},'default')
    for role in ('orders','finance','analytics','summary_service'):summary.acknowledge('default','10',role)


def test_six_am_timezone_boundary_and_missed_schedule_survives_restart():
    state=seed_capture();now=stamp('2026-12-13T05:59:59')
    scheduler.bootstrap(now)
    cfg=next(v for _,v in scheduler.schedules() if v['kind']=='affiliate')
    assert cfg['next_at']==stamp('2026-12-13T06:00:00')
    assert scheduler.next_cycle('affiliate',cfg['next_at'])==stamp('2026-12-14T06:00:00')
    scheduler.bootstrap(now+3*86400)
    assert next(v for _,v in scheduler.schedules() if v['kind']=='affiliate')['next_at']==cfg['next_at']
    command=scheduler.command('default',cfg,state)
    assert command[1].endswith('scripts/sync_affiliate_orders.py') and '--refresh' not in command


def test_success_and_reviews_schedule_next_six_and_dont_affect_other_families():
    seed_capture();now=stamp('2026-12-13T06:00:00');allowed=scheduler.bootstrap(now)
    # Existing successful history should make the next run tomorrow 06:00.
    cfg=next(v for _,v in scheduler.schedules() if v['kind']=='affiliate');cfg['next_at']=now
    store.save(cfg,'capture_schedule')
    _,claimed=scheduler.claim('affiliate','owner',allowed,now)
    state=affiliate.capture('default','10');state.update(status='needs_review',to_time=now,finished_at=now+50)
    store.save(state,'affiliate_order_capture')
    assert scheduler.finish('default',claimed,2,now+60)
    result=store.get(cfg['id'],'capture_schedule')
    assert result['status']=='attention' and not result.get('last_clean_at')
    assert result['next_at']==stamp('2026-12-14T06:00:00')
    assert store.list_records('capture_sync_alert')[0]['code']=='AFFILIATE_REVIEW_REQUIRED'


def test_old_scheduler_heartbeat_cannot_claim_affiliate_runtime_loaded(monkeypatch):
    now=1000
    store.save({'id':'old','enabled':True,'heartbeat_at':now,'progress_protocol':capture_progress.PROTOCOL},'capture_service',scheduler.SYSTEM)
    assert capture_progress.service_running(now)
    assert not capture_progress.service_running(now,'affiliate')
    store.save({'id':'old','enabled':True,'heartbeat_at':now,'progress_protocol':capture_progress.PROTOCOL,'capture_kinds':list(scheduler.KINDS)},'capture_service',scheduler.SYSTEM)
    assert capture_progress.service_running(now,'affiliate')


def test_migration_requires_history_and_actual_api_route_proof_then_uses_new_table_only(monkeypatch):
    seed_capture();assert affiliate.readiness('default','10')['ready']
    migration.request('default','10');migration.reconcile('default',force=True)
    assert not affiliate.active('default','10')
    seed_order_sources()
    # All source families must be ready before the HTTP proof can commit them together.
    from app.main import app
    client=TestClient(app)
    response=client.get('/api/analytics/data-source-runtime')
    assert response.status_code==200
    migration.reconcile('default',force=True)
    assert affiliate.active('default','10')
    plan=store.list_records('dashboard_source_migration')[0]
    assert plan['sources']=={'affiliate':'applied','orders_finance':'applied'}
    assert not plan['blockers'] and plan['mode']=='workspace_atomic'
    w=source.Window(start_date=date(2026,11,1),end_date=date(2026,11,1))
    # Old snapshots deliberately contain contradictory data, which must be ignored.
    store.save({'id':source.key('default','10','affiliate',w.start_date,w.end_date),'data':{'rows':[{'id':'BAD'}]},'complete':True},'analytics_source')
    snap=source.snapshot('default','10','affiliate',w,SHOP['timezone'])
    assert snap['storage']==affiliate.TABLE_NAME and snap['data']['rows'][0]['id']=='100'
    async def never(*a,**kw):raise AssertionError('daily table read must not call platform')
    monkeypatch.setattr(source,'request',never)
    fetched=asyncio.run(source.fetch_source('default',SHOP,'affiliate',w))
    assert fetched['read_model'] and fetched['data']==snap['data']
    # Policy mismatch is explicit, without falling back to contradictory cache.
    gate=store.list_records('affiliate_order_cutover')[0];gate['policy']='obsolete';store.save(gate,'affiliate_order_cutover')
    with pytest.raises(affiliate.CaptureError):source.snapshot('default','10','affiliate',w,SHOP['timezone'])


def test_readiness_rejects_source_changes_and_keeps_legacy_read_until_confirmed():
    seed_capture()
    from sqlalchemy import update
    with store.db(write=True) as conn:conn.execute(update(affiliate.orders).values(content_hash='changed'))
    assert not affiliate.readiness('default','10')['ready']
    migration.request('default','10');migration.on_api('default')
    assert not affiliate.active('default','10')


def test_auth_failure_before_discovery_is_saved_for_scheduler_and_can_restart(monkeypatch):
    from scripts.sync_affiliate_orders import sync
    async def fail(*args,**kwargs):raise source.api.ShopAPIError(105005,'request-auth')
    monkeypatch.setattr(source,'request',fail)
    with pytest.raises(source.api.ShopAPIError):asyncio.run(sync('default','10'))
    state=affiliate.capture('default','10')
    assert state['status']=='retry' and state['error_info']['code']=='PERMISSION_DENIED'
    assert state['error_info']['upstream_code']==105005


def test_affiliate_only_controller_never_claims_or_changes_order_finance_jobs(monkeypatch):
    now=stamp('2026-12-13T22:00:00')
    store.save({'id':'seed'},'test_seed')
    scheduler.bootstrap(now,('orders','finance'))
    before={v['id']:copy.deepcopy(v) for _,v in scheduler.schedules()}
    children=[]
    class Child:
        def poll(self):return None
    def spawn(args,**kwargs):children.append(args);return Child()
    monkeypatch.setattr(scheduler.subprocess,'Popen',spawn)
    service=scheduler.Scheduler(('affiliate',));service.tick(now)
    assert len(children)==1 and children[0][1].endswith('scripts/sync_affiliate_orders.py')
    assert set(service.active)=={'affiliate'}
    for _,cfg in scheduler.schedules():
        if cfg['id'] in before:assert cfg==before[cfg['id']]


def test_active_affiliate_reader_never_enqueues_extra_platform_refresh(monkeypatch):
    seed_capture();seed_order_sources();migration.request('default','10');migration.on_api('default')
    assert affiliate.active('default','10')
    w=source.Window(start_date=date(2026,11,1),end_date=date(2026,11,1))
    job=source.enqueue('default',w,source_names=['affiliate'],include_previous=False)
    saved=store.get(job['id'],'analytics_job')
    assert not source.job_units(saved)


def test_ready_affiliate_never_switches_while_order_finance_is_blocked():
    seed_capture();migration.request('default','10');migration.on_api('default')
    assert not affiliate.active('default','10')
    assert not store.list_records('order_summary_cutover')
    plan=store.list_records('dashboard_source_migration')[0]
    assert plan['status']=='waiting' and plan['group_blockers']
    with pytest.raises(affiliate.CaptureError,match='GROUP_MIGRATION_REQUIRED'):affiliate.activate('default','10')


def group_fixture(monkeypatch):
    from app import order_financial_summary as summary,runtime_health as health
    monkeypatch.setattr(source,'shops',lambda w:[SHOP,{**SHOP,'id':'20'}] if w=='default' else [])
    for sid in ('10','20'):
        migration.request('default',sid)
        store.save({'id':raw.digest(['default',sid,'dashboard_api']),'shop_id':sid,'loaded_at':10**12,
            'api_release':health.disk_release(),'affiliate_policy':affiliate.POLICY,'summary_policy':summary.POLICY},'dashboard_consumer')
    monkeypatch.setattr(affiliate,'readiness',lambda w,s,conn=None:{'ready':True,'blockers':[],'rows':0})
    monkeypatch.setattr(summary,'readiness',lambda w,s,conn=None:{'ready':True,'blockers':[],'summaries':0,'warnings':[]})
    return summary


def test_one_blocked_shop_keeps_every_shop_and_family_on_old_sources(monkeypatch):
    summary=group_fixture(monkeypatch)
    monkeypatch.setattr(summary,'readiness',lambda w,s,conn=None:{'ready':s!='20','blockers':[{'code':'FINANCE_NOT_VERIFIED'}] if s=='20' else [],'summaries':0,'warnings':[]})
    result=migration.reconcile('default',force=True)
    assert all(p['status']=='waiting' for p in result)
    assert not store.list_records('affiliate_order_cutover') and not store.list_records('order_summary_cutover')


def test_group_commit_success_has_one_batch_and_all_shops_families(monkeypatch):
    group_fixture(monkeypatch)
    result=migration.reconcile('default',force=True)
    assert all(p['status']=='applied' for p in result)
    assert len({p['batch_id'] for p in result})==1
    assert len(store.list_records('affiliate_order_cutover'))==2
    assert len(store.list_records('order_summary_cutover'))==2
    assert store.list_records('dashboard_cutover_batch')[0]['shops']==['10','20']


def test_failure_halfway_rolls_back_all_source_gates_and_old_poll_shutdown(monkeypatch):
    summary=group_fixture(monkeypatch)
    store.save({'id':'old','shop_id':'10','enabled':True},'order_poll')
    original=summary._activate_verified
    def fail(conn,w,s,report):
        if s=='20':raise RuntimeError('injected local failure')
        return original(conn,w,s,report)
    monkeypatch.setattr(summary,'_activate_verified',fail)
    with pytest.raises(RuntimeError):migration.reconcile('default',force=True)
    assert not store.list_records('affiliate_order_cutover') and not store.list_records('order_summary_cutover')
    assert store.get('old','order_poll')['enabled']
    assert not store.list_records('dashboard_cutover_batch')
    assert all(p['status']!='applied' for p in store.list_records('dashboard_source_migration'))


def test_final_revalidation_blocks_source_changed_after_preflight(monkeypatch):
    summary=group_fixture(monkeypatch)
    monkeypatch.setattr(summary,'readiness',lambda w,s,conn=None:{'ready':conn is None,'blockers':[{'code':'SUMMARY_REFRESH_PENDING'}] if conn is not None else [],'summaries':0,'warnings':[]})
    migration.reconcile('default',force=True)
    assert not store.list_records('affiliate_order_cutover') and not store.list_records('order_summary_cutover')


def test_missing_shop_plan_prevents_accidental_subset_cutover(monkeypatch):
    seed_capture();migration.request('default','10')
    monkeypatch.setattr(source,'shops',lambda w:[SHOP,{**SHOP,'id':'20'}])
    plans=migration.reconcile('default',force=True)
    assert any(b['code']=='GROUP_TARGETS_INCOMPLETE' for b in plans[0]['group_blockers'] if 'code' in b)
    assert not affiliate.active('default','10')


def test_report_rebuilds_if_group_cutover_commits_between_shop_reads(monkeypatch):
    from app import analytics
    calls=[]
    def report(w,window):
        calls.append(1)
        if len(calls)==1:store.save({'id':'batch','status':'applied'},'dashboard_cutover_batch')
        return {'generation':len(calls)}
    monkeypatch.setattr(analytics,'_report',report)
    assert analytics.report('default',None)=={'generation':2}
