"""Trusted admission, bounded Docker statistics and conservative circuit breaking.

No in-container probe: a saturated PID group must not need another child process
to be observed. Counters below measure samples, not fork calls or pids.events.
"""
import asyncio
import hashlib
import json
import math
import os
import time
from uuid import uuid4
from sqlalchemy import select, text
from app import store

ALERT_KIND='sandbox_resource_alert'


def settings():
    from app.sandbox import SandboxError
    def number(key,default,low,high):
        try:value=int(os.getenv(key,str(default)))
        except ValueError:raise SandboxError('RESOURCE_POLICY','沙箱资源配置无效，停止创建或执行') from None
        if not low<=value<=high:raise SandboxError('RESOURCE_POLICY','沙箱资源配置超出安全范围')
        return value
    return {'max_containers':number('SANDBOX_MAX_CONTAINERS',4,1,64),
            'interval':number('SANDBOX_RESOURCE_INTERVAL_SECONDS',2,1,60),
            'samples':number('SANDBOX_PID_PRESSURE_SAMPLES',3,2,30),
            'percent':number('SANDBOX_PID_PRESSURE_PERCENT',95,50,100),
            'errors':number('SANDBOX_MONITOR_ERROR_LIMIT',3,2,30)}


def alert(conn,workspace,scope,code,message,**fields):
    key=hashlib.sha256((workspace+':'+scope+':'+code).encode()).hexdigest()
    old=store.get(key,ALERT_KIND,workspace,conn)
    now=time.time()
    # Update one bounded incident record instead of appending on every sample.
    value={**(old or {}),'id':key,'scope':scope,'code':code,'message':message,
           'active':True,'first_seen':(old or {}).get('first_seen',now),'last_seen':now,
           'occurrences':(old or {}).get('occurrences',0)+1,**fields}
    store.put(conn,ALERT_KIND,value,workspace)


def resolve(conn,workspace,scope,code):
    key=hashlib.sha256((workspace+':'+scope+':'+code).encode()).hexdigest()
    item=store.get(key,ALERT_KIND,workspace,conn)
    if item and item.get('active'):
        item.update(active=False,resolved_at=time.time())
        store.put(conn,ALERT_KIND,item,workspace)


def admission(conn,workspace,key,observed):
    """Caller holds BEGIN IMMEDIATE (SQLite) or this advisory transaction lock."""
    from app import sandbox as s
    conf=settings()
    if conn.dialect.name=='postgresql':
        conn.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':734221306})
    reserved=set(observed)
    for raw in conn.execute(select(store.records.c.payload).where(store.records.c.kind=='sandbox_run')).scalars():
        item=json.loads(raw)
        if item.get('container') and not item.get('stopped_confirmed'):
            reserved.add(item['id'])
    if len(reserved)>=conf['max_containers']:
        alert(conn,workspace,'capacity','CAPACITY_LIMIT','沙箱总量已达到上限，请等待已有任务结束或安全回收。',
              limit=conf['max_containers'])
        return s.SandboxError('CAPACITY_LIMIT','沙箱总量已达到上限，未创建新环境')
    resolve(conn,workspace,'capacity','CAPACITY_LIMIT')
    return None


async def inventory(ctx,key):
    from app import sandbox as s
    # Preserve cleanup fencing even if Docker is currently unreachable.
    for item in store.list_records('sandbox_run',ctx['workspace']):
        if item['run_id']==ctx['run_id'] and item.get('container') and not item.get('stopped_confirmed'):
            raise s.SandboxError('CLEANUP_UNCONFIRMED','前一次沙箱回收尚未确认，禁止创建')
    try:return await _inventory()
    except s.SandboxError as exc:
        s.audit(ctx,key,status='failed',stopped_confirmed=True,error_code=exc.observation['code'])
        raise


async def _inventory():
    """Count this application's labelled containers across workspaces/copies."""
    from app import sandbox as s
    conf=settings()
    rc,out,_=await s.command(['ps','--all','--filter','label=ai.shop.project','--format','{{.ID}}'],timeout=5)
    if rc:raise s.SandboxError('RUNTIME_UNAVAILABLE','无法核对沙箱总量，未创建新环境')
    ids=[value for value in out.decode().splitlines() if value.strip()]
    if len(ids)>=conf['max_containers']:return set(ids)
    if len(ids)>256:raise s.SandboxError('CAPACITY_LIMIT','待核对沙箱数量过多，停止创建')
    observed=set()
    for container_id in ids:
        item=await s.inspect(container_id)
        if item:
            labels=item.get('Config',{}).get('Labels',{})
            if labels.get('ai.shop.project'):observed.add(labels.get('ai.shop.sandbox') or item['Id'])
    return observed


def check(ctx,key):
    from app import sandbox as s
    item=store.get(key,'sandbox_run',ctx['workspace'])
    if item and item.get('resource_trip'):
        exc=s.SandboxError(item.get('resource_error','PROCESS_LIMIT'),'沙箱资源保护已触发，任务执行已停止',
                           sandbox_id=key,stopped=item.get('stopped_confirmed') is True)
        exc.observation['external_effect']=item.get('external_effect','unknown')
        exc.observation['resources']={**(item.get('resources') or {}),'pid_limit':item['policy']['pids']}
        raise exc


def parse(raw):
    """Docker values only; never accept worker-provided resource claims."""
    values=json.loads(raw)
    pids=int(values['PIDs'])
    cpu=float(values['CPUPerc'].rstrip('%'))
    memory=float(values['MemPerc'].rstrip('%'))
    if not 0<=pids<=10_000_000 or not math.isfinite(cpu) or not 0<=cpu<=100000 or not math.isfinite(memory) or not 0<=memory<=105:
        raise ValueError('Invalid Docker statistics')
    return {'pids':pids,'cpu_percent':cpu,'memory_percent':memory}


async def sample(workspace,key,*,force=False):
    from app import sandbox as s
    conf=settings();now=time.time();owner=str(uuid4())
    with store.db(write=True) as conn:
        conn.execute(select(store.records.c.id).where(store.records.c.kind=='sandbox_run',
                     store.records.c.id==key,store.records.c.shop==workspace).with_for_update()).first()
        item=store.get(key,'sandbox_run',workspace,conn)
        if not item or item.get('stopped_confirmed') or item.get('resource_trip'):return
        if item.get('labels',{}).get('ai.shop.project')!=s.PROJECT:return
        if not item.get('container_id') or item.get('resource_lease_until',0)>now:return
        if not force and now-item.get('resource_sample_at',0)<conf['interval']:return
        item.update(resource_lease_until=now+12,resource_lease_owner=owner)
        store.put(conn,'sandbox_run',item,workspace)
    metrics=None;failure=False
    try:
        # Immutable container ID, bounded output. No exec, no Docker socket in sandbox.
        state=await s.inspect(item['container_id'])
        if state is None or state['Id']!=item['container_id']:raise ValueError('Container missing')
        if any(state['Config'].get('Labels',{}).get(k)!=v for k,v in item['labels'].items()):raise ValueError('Identity mismatch')
        if not state.get('State',{}).get('Running'):return
        rc,out,_=await s.command(['stats','--no-stream','--format','{{json .}}',item['container_id']],timeout=5,limit=8192)
        if rc:raise ValueError('Statistics unavailable')
        metrics=parse(out)
    except Exception:failure=True
    finally:
        trip=False;current=None
        with store.db(write=True) as conn:
            conn.execute(select(store.records.c.id).where(store.records.c.kind=='sandbox_run',
                         store.records.c.id==key,store.records.c.shop==workspace).with_for_update()).first()
            current=store.get(key,'sandbox_run',workspace,conn)
            if current and current.get('resource_lease_owner')==owner:
                current.update(resource_lease_until=0,resource_sample_at=time.time())
                if not current.get('stopped_confirmed') and not current.get('resource_trip'):
                    if failure:
                        count=current.get('resource_errors',0)+1
                        current['resource_errors']=count
                        if current.get('resources'):current['resources']['pressure_samples']=0
                        alert(conn,workspace,key,'MONITOR_UNAVAILABLE','无法读取沙箱资源指标。',failures=count)
                        trip=count>=conf['errors']
                        if trip:current['resource_error']='RESOURCE_MONITOR_UNAVAILABLE'
                    elif metrics:
                        resolve(conn,workspace,key,'MONITOR_UNAVAILABLE')
                        previous=current.get('resources') or {}
                        pressure=metrics['pids']>=math.ceil(current['policy']['pids']*conf['percent']/100)
                        # A gap breaks the consecutive sequence, not a permanent accumulation.
                        consecutive=previous.get('pressure_samples',0) if now-previous.get('sampled_at',0)<=max(30,conf['interval']*3) else 0
                        metrics.update(sampled_at=time.time(),pressure_samples=consecutive+1 if pressure else 0,
                                       pressure_observations=previous.get('pressure_observations',0)+int(pressure),
                                       pids_peak=max(metrics['pids'],previous.get('pids_peak',0)))
                        current.update(resources=metrics,resource_errors=0)
                        if pressure:
                            alert(conn,workspace,key,'PID_PRESSURE','沙箱进程或线程数量接近上限。',**metrics)
                        else:resolve(conn,workspace,key,'PID_PRESSURE')
                        if metrics['memory_percent']>=90:
                            alert(conn,workspace,key,'MEMORY_PRESSURE','沙箱内存使用接近上限。',memory_percent=metrics['memory_percent'])
                        else:resolve(conn,workspace,key,'MEMORY_PRESSURE')
                        trip=metrics['pressure_samples']>=conf['samples']
                        if trip:current['resource_error']='PROCESS_LIMIT'
                    if trip:
                        current.update(resource_trip=True,restore_ready=False,resource_stop_confirmed=False)
                        alert(conn,workspace,key,current['resource_error'],'沙箱资源保护已触发，正在终止整个环境。')
                store.put(conn,'sandbox_run',current,workspace)
        if trip and current:await terminate(workspace,current)


async def terminate(workspace,item):
    from app import sandbox as s
    try:stopped=await s.stop_remove(item['container_id'],item['labels'])
    except Exception:stopped=False
    with store.db(write=True) as conn:
        conn.execute(select(store.records.c.id).where(store.records.c.kind=='sandbox_run',
                     store.records.c.id==item['id'],store.records.c.shop==workspace).with_for_update()).first()
        current=store.get(item['id'],'sandbox_run',workspace,conn)
        if not current or not current.get('resource_trip'):return
        current.update(status='failed',stopped_confirmed=stopped,resource_stop_confirmed=stopped,
                       error_code=current.get('resource_error','PROCESS_LIMIT'),resource_retry_at=time.time()+10)
        store.put(conn,'sandbox_run',current,workspace)
        if stopped:
            for code in ('PID_PRESSURE','MEMORY_PRESSURE','MONITOR_UNAVAILABLE'):
                resolve(conn,workspace,item['id'],code)
        alert(conn,workspace,item['id'],current['error_code'],'沙箱资源保护已终止环境。' if stopped else '沙箱资源保护未确认停止，禁止继续执行。',
              stopped_confirmed=stopped)


async def watch_all():
    from app import sandbox as s
    candidates=[]
    with store.db() as conn:
        rows=conn.execute(select(store.records.c.shop,store.records.c.payload).where(store.records.c.kind=='sandbox_run')).yield_per(100)
        for workspace,raw in rows:
            item=json.loads(raw)
            if not item.get('stopped_confirmed') and item.get('labels',{}).get('ai.shop.project')==s.PROJECT:
                candidates.append((workspace,item))
    async def watch(workspace,item):
        if item.get('resource_trip'):
            if item.get('resource_retry_at',0)<=time.time():await terminate(workspace,item)
        else:await sample(workspace,item['id'])
    incomplete=False
    for start in range(0,len(candidates),4):
        outcomes=await asyncio.gather(*(watch(workspace,item) for workspace,item in candidates[start:start+4]),return_exceptions=True)
        incomplete=incomplete or any(isinstance(value,Exception) for value in outcomes)
    if incomplete:raise RuntimeError('Resource monitor incomplete')


async def monitor_call(ctx,key,task):
    """Separate async watcher; call completion need not wait for a slow stats CLI."""
    conf=settings()
    while not task.done():
        await asyncio.sleep(conf['interval'])
        if not task.done():await sample(ctx['workspace'],key)
