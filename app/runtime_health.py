"""Loaded-code receipts and liveness; file existence is never a running-version proof."""
import hashlib
import json
import os
import time
from pathlib import Path
from uuid import uuid4
from sqlalchemy import select
from app import store

ROOT=Path(__file__).resolve().parents[1]
SYSTEM='__runtime_services__'
ROLES=('api','worker','capture','affiliate','summary')
HEARTBEAT_SECONDS=15
EXPIRES_SECONDS=75


def disk_release():
    digest=hashlib.sha256()
    files=sorted((ROOT/'app').glob('*.py'))+sorted((ROOT/'app').glob('*.json'))
    files += [ROOT/'scripts'/'run.py',ROOT/'scripts'/'reload_agent_tools.py']
    for path in sorted(files):
        digest.update(str(path.relative_to(ROOT)).encode());digest.update(b'\0');digest.update(path.read_bytes());digest.update(b'\0')
    return digest.hexdigest()


# Captured once on import in each new process, not recomputed to pretend reload.
LOADED_RELEASE=disk_release()
INSTANCE=str(uuid4())
STARTED_AT=time.time()
_last={}


def beat(role,*,force=False,state='running',details=None):
    if role not in ROLES:raise ValueError('未知服务角色')
    now=time.time()
    if not force and now-_last.get(role,0)<HEARTBEAT_SECONDS:return
    identity=hashlib.sha256(json.dumps([role,os.getpid(),INSTANCE]).encode()).hexdigest()
    value={'id':identity,'role':role,'pid':os.getpid(),'instance':INSTANCE,'release':LOADED_RELEASE,
        'started_at':STARTED_AT,'heartbeat_at':now,'state':state}
    if details:value['details']=details
    store.save(value,'service_runtime',SYSTEM);_last[role]=now
    return value


def stop(role):
    event=_threads.pop(role,None)
    if event:event.set()
    return beat(role,force=True,state='stopped')


def status(workspace,*,now=None):
    now=time.time() if now is None else now
    expected=disk_release();records=store.list_records('service_runtime',SYSTEM)
    components=[]
    for role in ROLES:
        all_rows=[r for r in records if r.get('role')==role]
        live=[r for r in all_rows if r.get('state')=='running' and 0<=now-r.get('heartbeat_at',0)<EXPIRES_SECONDS]
        matching=[r for r in live if r.get('release')==expected]
        covered=set(k for row in matching for k in row.get('details',{}).get('capture_kinds',[]))
        capabilities=role!='capture' or covered.issuperset({'orders','finance','affiliate'})
        ready=bool(matching) and len(matching)==len(live) and capabilities
        components.append({'role':role,'ready':ready,'state':'ready' if ready else 'outdated' if live and len(matching)!=len(live) else 'partial' if matching else 'unverified',
            'instances':[{'pid':r['pid'],'supervisor_pid':r.get('details',{}).get('supervisor_pid'),'release':r.get('release'),'heartbeat_at':r['heartbeat_at']} for r in live],
            'last_heartbeat_at':max((r.get('heartbeat_at',0) for r in all_rows),default=None)})
    return {'workspace':workspace,'api_pid':os.getpid(),'loaded_release':LOADED_RELEASE,'expected_release':expected,
        'api_version_matches':LOADED_RELEASE==expected,'ready':all(r['ready'] for r in components),
        'components':components,'checked_at':now,'protocol':'runtime-receipts-v1'}


def monitor(workspace):
    """One stable warning per role, cleared only by actual fresh matching receipts."""
    value=status(workspace);now=value['checked_at']
    with store.db(write=True) as conn:
        for item in value['components']:
            identity=hashlib.sha256(json.dumps([workspace,'runtime',item['role']]).encode()).hexdigest()
            old=store.get(identity,'service_health_alert',workspace,conn)
            if item['ready']:
                if old and old['status']=='active':store.put(conn,'service_health_alert',{**old,'status':'resolved','resolved_at':now},workspace)
                continue
            code='SERVICE_CAPABILITY_MISSING' if item['state']=='partial' else 'SERVICE_VERSION_MISMATCH' if item['state']=='outdated' else 'SERVICE_HEARTBEAT_MISSING'
            # Startup grace applies only to this newly starting monitor process.
            if not old and now-STARTED_AT<45:continue
            if old and old.get('status')=='active' and old.get('code')==code and old.get('expected_release')==value['expected_release']:continue
            store.put(conn,'service_health_alert',{'id':identity,'role':item['role'],'status':'active','code':code,
                'expected_release':value['expected_release'],'created_at':now,'updated_at':now,
                'message':'后台服务未加载当前版本' if item['state']=='outdated' else '新版本同步服务未覆盖全部同步类型' if item['state']=='partial' else '未收到当前版本服务的有效心跳'},workspace)
    return value


def monitor_workspaces():
    """The API remains a watchdog even when the derived processor has stopped."""
    with store.db() as conn:
        workspaces=list(conn.execute(select(store.records.c.shop).where(
            store.records.c.kind.in_(('order_capture','finance_capture','summary_service_status','summary_service_lease')),
            store.records.c.shop!=SYSTEM).distinct()).scalars())
    for workspace in workspaces:monitor(workspace)


_threads={}
def start(role,details=None):
    import atexit
    import logging
    import threading
    if role in _threads:return
    try:beat(role,force=True,details=details)
    except Exception:logging.getLogger(__name__).warning('runtime_initial_receipt_pending')
    stopped=threading.Event()
    def loop():
        while not stopped.wait(HEARTBEAT_SECONDS):
            try:
                beat(role,force=True,details=details)
                if role=='api':monitor_workspaces()
            except Exception:logging.getLogger(__name__).warning('runtime_heartbeat_pending')
    thread=threading.Thread(target=loop,daemon=True,name='runtime-'+role);thread.start();_threads[role]=stopped
    def finish():
        if stopped.is_set():return
        try:stop(role)
        except Exception:stopped.set()
    atexit.register(finish)
