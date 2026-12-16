import json
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from app import store, capture_scheduler as s


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'test.sqlite'))
    monkeypatch.setenv('SHOP_TOKEN_ENCRYPTION_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('CAPTURE_SCHEDULER_ENABLED', '1')
    monkeypatch.setattr(s, 'ROOT', tmp_path)
    monkeypatch.setattr(s.source, 'shops', lambda w: [{'id':'10'}] if w=='w' else [])
    with store.db(write=True) as c:
        store.put(c, 'test_seed', {'id':'seed'}, 'w')


def stamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def state(kind, status='completed', **values):
    key=s.source.key('order_capture_v1' if kind=='orders' else 'finance_capture_v1','w','10')
    value={'id':key,'shop_id':'10','status':status,'watermark':100,'to_time':100,'finished_at':100,**values}
    store.save(value,'order_capture' if kind=='orders' else 'finance_capture','w')
    return value


def config(kind):
    return next(c for w,c in s.schedules() if w=='w' and c['kind']==kind)


def test_timezone_noon_boundary_and_restart_does_not_reset_due():
    now=stamp('2026-12-09T11:59:59')
    assert s.next_noon(now)==stamp('2026-12-09T12:00:00')
    assert s.next_noon(now+1)==stamp('2026-12-10T12:00:00')
    state('orders',watermark=now); state('finance',to_time=now)
    s.bootstrap(now)
    assert config('orders')['next_at']==now+14400
    assert config('finance')['next_at']==now+1
    s.bootstrap(now+86400)
    assert config('finance')['next_at']==now+1  # Missed noon remains due.


def test_new_shop_history_is_immediate_but_completed_finance_waits_next_noon():
    now=stamp('2026-12-09T19:00:00')
    s.bootstrap(now)
    assert config('orders')['next_at']==config('finance')['next_at']==now
    state('finance',to_time=now)
    assert s.command('w',config('finance'),s.capture_state('w','10','finance'))[-1]=='--refresh'
    with pytest.raises(ValueError,match='OTHER_MODE_UNFINISHED'):
        s.command('w',config('finance'),{'status':'running','raw_only':True})
    assert '--refresh' not in s.command('w',config('finance'),{'status':'retry','raw_only':False})


def test_family_claim_is_exclusive_across_controllers_and_stale_owner_is_fenced():
    allowed=s.bootstrap(100)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda owner:s.claim('orders',owner,allowed,100),['a','b']))
    selected=[r for r in results if r]
    assert len(selected)==1
    workspace,first=selected[0]
    second=s.claim('orders','new',allowed,100+s.LEASE+1)
    assert second and second[1]['token']!=first['token']
    assert not s.renew(workspace,first,300)
    assert not s.finish(workspace,first,0,300)
    assert store.get(config('orders')['id'],'capture_schedule','w')['token']==second[1]['token']


def test_order_success_uses_watermark_and_finance_catches_up_old_interrupted_run():
    allowed=s.bootstrap(200)
    w,cfg=s.claim('orders','a',allowed,200)
    state('orders',watermark=250)
    assert s.finish(w,cfg,0,260)
    assert config('orders')['next_at']==250+14400
    w,cfg=s.claim('finance','a',allowed,200)
    state('finance',to_time=150,finished_at=260)
    assert s.finish(w,cfg,0,260)
    assert config('finance')['next_at']==260 and config('finance')['cycle_at']==200
    w,cfg=s.claim('finance','a',allowed,261)
    assert '--refresh' in s.command(w,cfg,s.capture_state(w,'10','finance'))
    state('finance',to_time=261)
    s.finish(w,cfg,0,270)
    assert config('finance')['cycle_at'] is None and config('finance')['next_at']==s.next_noon(270)


def test_three_attempt_limit_and_blocked_event_deduplication():
    allowed=s.bootstrap(100)
    for attempt in range(3):
        now=100+attempt*300
        w,cfg=s.claim('finance','a',allowed,now)
        state('finance','retry')
        s.finish(w,cfg,2,now)
    assert config('finance')['status']=='failed'
    assert config('finance')['next_at']==s.next_noon(700)
    assert len(store.list_records('capture_sync_alert','w'))==1
    for now in (100,14500):
        w,cfg=s.claim('orders','a',allowed,now)
        state('orders','conflict',business_key={'order_id':'1'},table='platform_order_headers_v1',changed_fields=['payment'])
        s.finish(w,cfg,2,now)
    alerts=[a for a in store.list_records('capture_sync_alert','w') if a['kind']=='orders']
    assert len(alerts)==1 and config('orders')['status']=='blocked'


def test_review_is_not_clean_success_and_raw_only_does_not_count_as_full():
    allowed=s.bootstrap(100)
    w,cfg=s.claim('finance','a',allowed,100)
    state('finance','completed_with_reviews',to_time=100)
    with store.db(write=True) as conn:
        store.put(conn,'financial_decision',{'id':'decision','shop_id':'10','status':'pending'},'w')
    s.finish(w,cfg,0,110)
    assert config('finance')['status']=='attention' and 'last_clean_at' not in config('finance')
    assert store.list_records('capture_sync_alert','w')[0]['detail']=={'decision_ids':['decision']}
    tomorrow=s.next_noon(110)
    w,cfg=s.claim('finance','a',allowed,tomorrow)
    state('finance',to_time=tomorrow,raw_only=True)
    s.finish(w,cfg,0,tomorrow)
    assert config('finance')['status']=='retry'


def test_busy_orphan_retry_preserves_recovery_proof():
    allowed=s.bootstrap(100)
    w,first=s.claim('finance','old',allowed,100)
    w,recovered=s.claim('finance','new',allowed,100+s.LEASE+1)
    assert recovered['recovered_start']==100
    s.finish(w,recovered,None,222,reason='BUSY')
    w,next_cfg=s.claim('finance','third',allowed,253)
    assert next_cfg['recovered_start']==100
    state('finance',to_time=200,finished_at=230)
    s.finish(w,next_cfg,0,253)
    assert config('finance')['recovered_start'] is None


def test_cli_lock_probe_does_not_take_manual_lock():
    import fcntl
    path=s.ROOT/'work'/'finance-capture'; path.mkdir(parents=True)
    with (path/'sync.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert s.lock_busy('finance')
    assert not s.lock_busy('finance')


class Child:
    def __init__(self,args,**kwargs):
        self.args=args; self.returncode=None
    def poll(self):return self.returncode
    def terminate(self):self.returncode=-15
    def wait(self,timeout=None):return self.returncode
    def kill(self):self.returncode=-9


def test_controller_launches_fixed_commands_renews_and_stops_only_owned_children(monkeypatch):
    children=[]
    def spawn(args,**kwargs):
        child=Child(args,**kwargs); children.append(child)
        assert kwargs['stdin']==s.subprocess.DEVNULL and kwargs['cwd']==s.ROOT
        assert not kwargs.get('shell')
        return child
    monkeypatch.setattr(s.subprocess,'Popen',spawn)
    svc=s.Scheduler(); svc.tick(100)
    assert len(children)==3 and set(svc.active)==set(s.KINDS)
    assert any('--refresh' in c.args for c in children)
    assert all('--shop=10' in c.args and '--workspace=w' in c.args for c in children)
    svc.tick(120)
    assert len(children)==3 and config('orders')['lease_until']==240
    svc.close()
    assert all(c.returncode==-15 for c in children)
    assert config('orders')['status']=='retry'


def test_reclaimed_finished_child_is_reconciled_without_duplicate_api_run(monkeypatch):
    allowed=s.bootstrap(100)
    s.claim('finance','old',allowed,100)
    state('finance',to_time=200,finished_at=210)
    # Keep unrelated order work in the future.
    with store.db(write=True) as conn:
        c=config('orders'); c['next_at']=99999; store.put(conn,'capture_schedule',c,'w')
    monkeypatch.setattr(s.subprocess,'Popen',lambda *a,**k:pytest.fail('would duplicate finished capture'))
    svc=s.Scheduler(('finance',)); svc.tick(230)
    assert not svc.active and config('finance')['status']=='completed'


def test_status_route_is_workspace_scoped_and_detects_live_service():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.capture_scheduler_routes import router
    s.bootstrap(100)
    store.save({'id':'svc','enabled':True,'heartbeat_at':s.time.time()},'capture_service',s.SYSTEM)
    app=FastAPI(); app.include_router(router(lambda:'other'))
    data=TestClient(app).get('/api/database-sync/status').json()
    assert data['service_running'] and data['schedules']==[] and data['alerts']==[]


def test_order_cli_single_shop_does_not_sync_other_authorized_shops(monkeypatch):
    import asyncio
    from scripts import sync_orders
    monkeypatch.setattr(sync_orders.analytics_sources,'shops',lambda w:[{'id':'10','region':'MY'},{'id':'20','region':'TH'}])
    called=[]
    async def capture(w,shop,**kwargs):
        called.append(shop); return {'status':'completed'}
    monkeypatch.setattr(sync_orders.order_capture,'sync',capture)
    assert asyncio.run(sync_orders.run('w','20'))
    assert called==['20']


def test_zero_exit_with_stale_native_state_is_not_success():
    state('finance',to_time=50,finished_at=50)
    allowed=s.bootstrap(100)
    # A real noon due after the old native snapshot.
    cfg=config('finance'); cfg['next_at']=100
    store.save(cfg,'capture_schedule','w')
    w,cfg=s.claim('finance','a',allowed,100)
    s.finish(w,cfg,0,110)
    assert config('finance')['status']=='retry'


def test_manual_current_cycle_completion_avoids_duplicate_full_refresh(monkeypatch):
    state('orders',watermark=100)
    state('finance',to_time=100)
    s.bootstrap(100)
    cfg=config('finance'); cfg['next_at']=200
    store.save(cfg,'capture_schedule','w')
    state('finance',to_time=210,finished_at=220)
    monkeypatch.setattr(s.subprocess,'Popen',lambda *a,**k:pytest.fail('manual capture already fulfilled cycle'))
    svc=s.Scheduler(('finance',)); svc.tick(230)
    assert config('finance')['status']=='completed' and not svc.active


def test_authorization_listing_failure_is_durable_and_sanitized(monkeypatch):
    def fail(w):raise RuntimeError('secret upstream token must not be logged')
    monkeypatch.setattr(s.source,'shops',fail)
    assert s.bootstrap(100)==set()
    events=store.list_records('capture_sync_alert','w')
    assert len(events)==1 and events[0]['code']=='AUTHORIZATION_LISTING_FAILED'
    assert 'secret' not in json.dumps(events)
    monkeypatch.setattr(s.source,'shops',lambda w:[])
    s.bootstrap(110)
    assert store.list_records('capture_sync_alert','w')[0]['status']=='resolved'
