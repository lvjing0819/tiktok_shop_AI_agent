"""Durable idle ownership, verified fixed-job checkpoints and conservative reclaim.

No Docker calls under SQL write locks. Transitions are leased and share the
same run-row lock ordering as the scheduler, so resume cannot race deletion.
"""
import hashlib
import json
import os
import time
from uuid import uuid4
from sqlalchemy import select
from app import store,sandbox as s,agent_artifacts,sandbox_files
from app.tool_registry import ExecutionError

WAITING={'waiting_input','waiting_approval'}
TRANSITION={'parking','checkpointing','adopting','reaping'}
TERMINAL={'completed','cancelled','rejected'}
HEAD='sandbox_task_head'


def checksum(value):return hashlib.sha256(agent_artifacts.encoded(value).encode()).hexdigest()


def head(conn,workspace,key):
    pointer=store.get(key,HEAD,workspace,conn)
    return store.get(pointer['sandbox_id'],'sandbox_run',workspace,conn) if pointer else None


def guard(conn,run):
    item=head(conn,run['workspace'],run['id'])
    if item and not item.get('stopped_confirmed') and (item['status'] in TRANSITION or item['status']=='failed' or
        item['status'] in ('running','preparing') and run.get('lease_owner') and run.get('lease_until',0)>time.time()):
        raise ExecutionError('沙箱正在保存或切换运行状态，请稍后刷新重试')


def claimable(conn,workspace,key):
    item=head(conn,workspace,key)
    return not item or item.get('stopped_confirmed') or item['status'] not in TRANSITION


def lock_record(conn,workspace,item_id):
    conn.execute(select(store.records.c.id).where(store.records.c.kind=='sandbox_run',store.records.c.id==item_id,store.records.c.shop==workspace).with_for_update()).first()
    return store.get(item_id,'sandbox_run',workspace,conn)


def source(conn,workspace,item):
    kind=item.get('source_kind','operation_run')
    key=item.get('source_id',item['run_id'])
    conn.execute(select(store.records.c.id).where(store.records.c.kind==kind,store.records.c.id==key,store.records.c.shop==workspace).with_for_update()).first()
    value=store.get(key,kind,workspace,conn)
    return kind,value


def timeout_seconds():
    try:
        value=int(os.getenv('SANDBOX_IDLE_TIMEOUT_SECONDS','900'))
        return value if 0<=value<=604800 else None
    except ValueError:return None


def notify(conn,workspace,item,reason,*,invalidate=True):
    if item.get('attention_reason')!=reason:
        store.put(conn,'agent_event',{'id':str(uuid4()),'run_id':item['run_id'],'sandbox_id':item['id'],
            'at':time.time(),'kind':'sandbox_idle_attention','reason':reason},workspace)
    item.update(requires_attention=True,attention_reason=reason)
    if invalidate:item['checkpoint_ready']=False


async def inspect_record(item):
    value=await s.inspect(item.get('container_id') or item['container'])
    if value is None:return None,None
    rc,out,_=await s.command(['image','inspect',item['image_id']])
    if rc:raise s.SandboxError('IMAGE_UNAVAILABLE','等待中的沙箱镜像不可用')
    image=json.loads(out)[0]
    if item.get('policy_version')!=s.POLICY_VERSION or image['Config'].get('Labels',{}).get('ai.tiktok.shop.sandbox')!=s.IMAGE_VERSION:
        raise s.SandboxError('POLICY_MISMATCH','等待环境的隔离策略版本不兼容')
    if item.get('container_id') and value['Id']!=item['container_id']:raise s.SandboxError('POLICY_MISMATCH','等待环境的容器身份已变化')
    policy=s.Policy(**item['policy'])
    s.verify_container(value,item['labels'],item['image_id'],policy,image['Config'].get('Env'),task_mode=True)
    if not value.get('State',{}).get('Running'):return image,None
    return image,value


async def probe(item):
    if item.get('runtime_state_required'):raise ExecutionError('runtime_state_required')
    _,container=await inspect_record(item)
    if container is None:raise ExecutionError('runtime_missing')
    request=json.dumps({'job':'checkpoint_probe_v1','data':{},'limits':item['policy']},separators=(',',':')).encode()+b'\n'
    rc,out,_=await s.command(['exec','--interactive',container['Id'],'python','-I','-B','/opt/shop-sandbox/worker.py'],input=request,timeout=15)
    if rc:raise ExecutionError('checkpoint_probe_failed')
    response=json.loads(out)
    if response.get('protocol')!=1 or response.get('job')!='checkpoint_probe_v1':raise ExecutionError('checkpoint_probe_failed')
    result=response['data']
    if result.get('adapter')!='fixed_jobs_v1' or result.get('recoverable') is not True:
        raise ExecutionError((result.get('reason_codes') or ['runtime_state_unknown'])[0])
    import re
    if not isinstance(result.get('files'),list) or len(result['files'])>64:raise ExecutionError('checkpoint_probe_failed')
    for f in result['files']:
        if not isinstance(f,dict) or set(f)!={'path','sha256','bytes'} or not re.fullmatch(r'output-[a-f0-9]{32}/(?:pricing|intermediate)\.json',str(f.get('path',''))) or not re.fullmatch(r'[a-f0-9]{64}',str(f.get('sha256',''))) or type(f['bytes']) is not int or not 0<=f['bytes']<=8192:
            raise ExecutionError('checkpoint_probe_failed')
    return result


def file_refs(value):
    if isinstance(value,dict):
        for ref in value.get('file_refs',[]):yield ref
        for key,child in value.items():
            if key!='file_refs':yield from file_refs(child)
    elif isinstance(value,list):
        for child in value:yield from file_refs(child)


def durable_checkpoint(conn,workspace,item,run,inventory):
    if not run:raise ExecutionError('progress_not_committed')
    artifacts=[];files=[];completed={}
    if item.get('source_kind','operation_run')=='operation_run':
        for key,step in run['steps'].items():
            result=step.get('result')
            if step['status']=='completed' and not result:raise ExecutionError('step_delivery_missing')
            if not result:continue
            ref=result.get('artifact_ref')
            if ref:
                payload=agent_artifacts.read(ref,workspace,conn);artifacts.append(ref)
            else:payload=result
            files.extend(file_refs(payload))
            if step['status']=='completed':completed[key]={'execution_id':step['execution_id'],'artifact_ref':ref}
    else:
        if run.get('session_id')!=item.get('session_id') or run.get('sandbox_task_id')!=item['run_id']:
            raise ExecutionError('query_progress_mismatch')
    # All registered pricing outputs in this environment must be durable, even
    # when a caller did not explicitly bind them into a later result yet.
    saved=conn.execute(select(store.records.c.payload).where(store.records.c.kind==sandbox_files.KIND,store.records.c.shop==workspace)).scalars()
    available={}
    for raw in saved:
        f=json.loads(raw)
        if f.get('sandbox_id')==item['id'] and f['state']=='available':
            files.append({'file_id':f['id'],'version':f['version'],'checksum':f['checksum']})
    unique={ref['file_id']:ref for ref in files}
    for ref in unique.values():
        f=sandbox_files.metadata(ref['file_id'],workspace,conn)
        if f['state']!='available' or (f['version'],f['checksum'])!=(ref['version'],ref['checksum']):raise ExecutionError('required_file_unavailable')
        sandbox_files._decode(f,workspace)  # Verifies encrypted body, size and checksum.
        available[f['checksum']]=f['id']
    for f in inventory.get('files',[]):
        if f['path'].endswith('/pricing.json') and f['sha256'] not in available:raise ExecutionError('output_not_persisted')
    return {'version':1,'adapter':'fixed_jobs_v1','workspace':workspace,'run_id':item['run_id'],
        'source_kind':item.get('source_kind','operation_run'),'source_id':item.get('source_id',item['run_id']),
        'plan_hash':run.get('plan_hash'),'plan_revision':run.get('revision'),
        'completed':completed,'artifacts':artifacts,'files':list(unique.values()),'inventory':inventory}


def validate_saved(conn,workspace,item,run):
    saved=item.get('checkpoint')
    if item.get('runtime_state_required') or not item.get('checkpoint_ready') or not saved or item.get('checkpoint_checksum')!=checksum(saved):
        raise ExecutionError('checkpoint_not_restorable')
    if saved['workspace']!=workspace or saved['run_id']!=item['run_id']:raise ExecutionError('checkpoint_scope_mismatch')
    for ref in saved['artifacts']:agent_artifacts.read(ref,workspace,conn)
    for ref in saved['files']:
        f=sandbox_files.metadata(ref['file_id'],workspace,conn)
        if f['state']!='available' or (f['version'],f['checksum'])!=(ref['version'],ref['checksum']):raise ExecutionError('required_file_unavailable')
        sandbox_files._decode(f,workspace)
    if not run:raise ExecutionError('progress_not_committed')
    if item.get('source_kind','operation_run')=='operation_run' and (run.get('revision'),run.get('plan_hash'))==(saved.get('plan_revision'),saved.get('plan_hash')):
        for key,expected in saved['completed'].items():
            step=run['steps'].get(key,{})
            if step.get('status')!='completed' or step.get('execution_id')!=expected['execution_id'] or (step.get('result') or {}).get('artifact_ref')!=expected['artifact_ref']:
                raise ExecutionError('checkpoint_progress_mismatch')
    return saved


async def park(task,*,source_kind='operation_run',source_id=None,session_id=None):
    if not task.created or task.closed:return False
    if task.busy or task.failed:raise ExecutionError('任务仍在执行或已经失败，不能标记为空闲')
    workspace=task.ctx['workspace'];now=time.time();ttl=timeout_seconds()
    with store.db(write=True) as conn:
        old=store.get(task.key,'sandbox_run',workspace,conn)
        preview={**old,'source_kind':source_kind,'source_id':source_id or task.ctx['run_id']}
        _,run=source(conn,workspace,preview)
        item=lock_record(conn,workspace,task.key)
        item.update(status='parking',maintenance_until=now+60,source_kind=source_kind,
                    maintenance_owner=task.ctx['attempt_id'],
                    source_id=source_id or task.ctx['run_id'],session_id=session_id,
                    runtime_state_required=task.runtime_state_required,
                    plan_revision=run.get('revision') if run else task.ctx.get('plan_revision'),
                    plan_hash=run.get('plan_hash') if run else task.ctx.get('plan_hash'))
        store.put(conn,'sandbox_run',item,workspace)
    try:
        inventory=await probe(item)
        with store.db() as conn:
            _,run=source(conn,workspace,item)
            saved=durable_checkpoint(conn,workspace,item,run,inventory)
        failure=None
    except Exception as exc:saved=None;failure=str(exc) if isinstance(exc,ExecutionError) else 'checkpoint_verification_failed'
    with store.db(write=True) as conn:
        current=lock_record(conn,workspace,task.key)
        if current['status']!='parking' or current.get('maintenance_owner')!=task.ctx['attempt_id']:
            task.parked=True
            raise ExecutionError('等待环境保存的执行权已变化，原执行者已停止')
        current.update(status='idle',idle_since=now,idle_until=now+ttl if ttl else None,
            idle_timeout_seconds=ttl,maintenance_until=0,task_owner=None,stopped_confirmed=False,
            checkpoint_ready=saved is not None,checkpoint=saved,checkpoint_checksum=checksum(saved) if saved else None)
        if failure and not (source_kind=='conversation_run' and failure=='progress_not_committed'):notify(conn,workspace,current,failure)
        if ttl is None:notify(conn,workspace,current,'idle_policy_invalid',invalidate=False)
        store.put(conn,'sandbox_run',current,workspace)
    task.parked=True
    return True


async def adopt(task):
    workspace=task.ctx['workspace'];reserved=None
    with store.db(write=True) as conn:
        item=head(conn,workspace,task.ctx['run_id'])
        if not item:return False
        _,run=source(conn,workspace,item)
        item=lock_record(conn,workspace,item['id'])
        if item.get('stopped_confirmed'):
            if item.get('resource_trip') and item.get('runtime_state_required'):
                raise s.SandboxError('CHECKPOINT_UNAVAILABLE','必要运行状态随资源保护终止而丢失，请重新规划或创建新任务',sandbox_id=item['id'],stopped=True)
            if item.get('restore_ready') and (item.get('plan_revision'),item.get('plan_hash'))==(task.ctx.get('plan_revision'),task.ctx.get('plan_hash')):
                validate_saved(conn,workspace,item,run)
            return False
        if item.get('resource_trip'):
            raise s.SandboxError(item.get('resource_error','PROCESS_LIMIT'),'资源保护已触发，禁止接管尚未确认停止的环境',sandbox_id=item['id'])
        if item['status']!='idle':raise s.SandboxError('CLEANUP_UNCONFIRMED','原任务环境正在处理或尚未确认回收，请稍后重试')
        if item.get('source_kind')=='conversation_run' and item.get('session_id')!=task.ctx.get('session_id'):raise s.SandboxError('TASK_SANDBOX_SCOPE','禁止跨会话接管等待环境')
        if item.get('source_kind','operation_run')=='operation_run' and run and run.get('lease_owner')!=task.ctx['attempt_id']:
            raise s.SandboxError('TASK_SANDBOX_SCOPE','当前执行者未持有任务租约')
        if run is None:raise s.SandboxError('CHECKPOINT_UNAVAILABLE','等待任务的持久化进度不可用，保留原环境')
        item.update(status='adopting',maintenance_until=time.time()+60,maintenance_owner=task.ctx['attempt_id'])
        store.put(conn,'sandbox_run',item,workspace);reserved=item
    try:
        image,container=await inspect_record(item)
        with store.db() as conn:
            _,run=source(conn,workspace,item)
            if container is None:validate_saved(conn,workspace,item,run)
        if container is None:
            with store.db(write=True) as conn:
                _,run=source(conn,workspace,item)
                current=lock_record(conn,workspace,item['id'])
                if current['status']!='adopting' or current.get('maintenance_owner')!=task.ctx['attempt_id']:raise ExecutionError('等待环境执行权已变化')
                current.update(status='reaping',maintenance_until=time.time()+60)
                store.put(conn,'sandbox_run',current,workspace)
            if not await s.stop_remove(item.get('container_id') or item['container'],item['labels']):raise s.SandboxError('CLEANUP_UNCONFIRMED','旧版本任务环境回收未确认')
            s.audit(task.ctx,item['id'],status='recovered',stopped_confirmed=True,finished_at=time.time(),restore_ready=True)
            return False
        await s.current(task.ctx)
        with store.db(write=True) as conn:
            current=lock_record(conn,workspace,item['id'])
            if current['status']!='adopting' or current.get('maintenance_owner')!=task.ctx['attempt_id']:raise ExecutionError('等待环境执行权已变化')
            current.update(status='running',task_owner=task.ctx['attempt_id'],maintenance_until=0,
                deadline_at=time.time()+max(0,task.ctx['deadline_monotonic']-time.monotonic())+90,
                idle_until=None,requires_attention=False,attention_reason=None,
                plan_hash=task.ctx.get('plan_hash'),plan_revision=task.ctx.get('plan_revision'))
            store.put(conn,'sandbox_run',current,workspace)
        task.key=item['id'];task.name=item['container'];task.labels=item['labels'];task.image=image
        task.container_id=container['Id'];task.created=True;task.ready=True
        task.calls=item.get('call_count',0);task.remote_started=item.get('external_effect')=='read_only_requests_possible'
        task.runtime_state_required=item.get('runtime_state_required',False)
        return True
    except BaseException as exc:
        with store.db(write=True) as conn:
            current=lock_record(conn,workspace,reserved['id'])
            if current and current['status'] in ('adopting','reaping') and current.get('maintenance_owner')==task.ctx['attempt_id']:
                deleting=current['status']=='reaping'
                current.update(status='reaping' if deleting else 'idle',maintenance_until=time.time()+60 if deleting else 0)
                notify(conn,workspace,current,'cleanup_unconfirmed' if deleting else 'resume_environment_unavailable',invalidate=not deleting)
                store.put(conn,'sandbox_run',current,workspace)
        if isinstance(exc,s.SandboxError):
            exc.observation['sandbox_id']=reserved['id']
            raise
        raise s.SandboxError('CHECKPOINT_UNAVAILABLE','原环境不能安全恢复，未创建替代沙箱',sandbox_id=reserved['id']) from None


async def recover(item,workspace):
    """Return True only when a container has been safely reclaimed."""
    now=time.time();key=item['id'];reservation=str(uuid4());resume_reaping=False
    with store.db(write=True) as conn:
        kind,run=source(conn,workspace,item)
        current=lock_record(conn,workspace,key)
        if current.get('stopped_confirmed'):return False
        if current['status'] in TRANSITION:
            if current.get('maintenance_until',0)>now:return False
            if current['status']=='reaping':resume_reaping=True
            else:
                current.update(status='idle',maintenance_until=0)
                store.put(conn,'sandbox_run',current,workspace)
        if resume_reaping:
            current.update(maintenance_owner=reservation,maintenance_until=now+60)
            store.put(conn,'sandbox_run',current,workspace)
            terminal=run is not None and (run['status'] in TERMINAL or run.get('archived'))
            item=current
        else:
            item=current
    if resume_reaping:
        try:
            if not terminal:
                with store.db() as conn:
                    _,run=source(conn,workspace,item);validate_saved(conn,workspace,item,run)
            if not await s.stop_remove(item.get('container_id') or item['container'],item['labels']):raise ExecutionError('cleanup_unconfirmed')
            s.audit({'workspace':workspace,'run_id':item['run_id']},key,status='idle_reclaimed',stopped_confirmed=True,finished_at=time.time(),restore_ready=not terminal,requires_attention=False,attention_reason=None)
            return True
        except Exception:
            with store.db(write=True) as conn:
                current=lock_record(conn,workspace,key)
                if current.get('maintenance_owner')==reservation:
                    notify(conn,workspace,current,'cleanup_unconfirmed',invalidate=False)
                    store.put(conn,'sandbox_run',current,workspace)
            return False
    with store.db(write=True) as conn:
        kind,run=source(conn,workspace,item)
        current=lock_record(conn,workspace,key)
        if current.get('stopped_confirmed') or current['status'] in TRANSITION:return False
        if current['status']!='idle':
            if kind!='operation_run' or not run or run['status'] not in WAITING:return False
            if run.get('lease_owner') and run.get('lease_until',0)>now:return False
            ttl=timeout_seconds()
            current.update(status='idle',idle_since=now,idle_until=now+ttl if ttl else None,source_kind=kind,
                           source_id=item['run_id'],checkpoint_ready=False,task_owner=None)
            if ttl is None:notify(conn,workspace,current,'idle_policy_invalid')
        terminal=run is not None and (run['status'] in TERMINAL or run.get('archived'))
        configuration=timeout_seconds()
        if not terminal and configuration in (0,None):
            if configuration is None:notify(conn,workspace,current,'idle_policy_invalid',invalidate=False)
            store.put(conn,'sandbox_run',current,workspace);return False
        if kind=='operation_run' and run and run['status']=='running':
            store.put(conn,'sandbox_run',current,workspace);return False
        if not terminal and (current.get('idle_until') is None or current['idle_until']>now or current.get('recheck_at',0)>now):
            store.put(conn,'sandbox_run',current,workspace);return False
        current.update(status='checkpointing',maintenance_owner=reservation,maintenance_until=now+60)
        store.put(conn,'sandbox_run',current,workspace);item=current
    try:
        saved=None
        if not terminal:
            try:inventory=await probe(item)
            except ExecutionError as exc:
                if str(exc)!='runtime_missing':raise
                with store.db() as conn:
                    _,run=source(conn,workspace,item)
                    inventory=validate_saved(conn,workspace,item,run)['inventory']
            with store.db() as conn:
                _,run=source(conn,workspace,item)
                saved=durable_checkpoint(conn,workspace,item,run,inventory)
        with store.db(write=True) as conn:
            _,run=source(conn,workspace,item)
            current=lock_record(conn,workspace,key)
            if current.get('maintenance_owner')!=reservation or current['status']!='checkpointing':return False
            if kind=='operation_run' and run and run['status']=='running':
                current.update(status='idle',maintenance_until=0);store.put(conn,'sandbox_run',current,workspace);return False
            if not terminal:
                # Confirm the saved file bodies and task references again before delete.
                current.update(checkpoint=saved,checkpoint_checksum=checksum(saved),checkpoint_ready=True)
                validate_saved(conn,workspace,current,run)
            current.update(status='reaping',maintenance_until=time.time()+60)
            store.put(conn,'sandbox_run',current,workspace)
        if not await s.stop_remove(item.get('container_id') or item['container'],item['labels']):raise ExecutionError('cleanup_unconfirmed')
        s.audit({'workspace':workspace,'run_id':item['run_id']},key,status='idle_reclaimed',stopped_confirmed=True,
                finished_at=time.time(),restore_ready=not terminal,requires_attention=False,attention_reason=None)
        return True
    except Exception as exc:
        reason=str(exc) if isinstance(exc,ExecutionError) else 'checkpoint_verification_failed'
        with store.db(write=True) as conn:
            current=lock_record(conn,workspace,key)
            if current and current.get('maintenance_owner')==reservation:
                reaping=current['status']=='reaping'
                current.update(status='reaping' if reaping else 'idle',maintenance_until=now+60 if reaping else 0,recheck_at=now+60)
                notify(conn,workspace,current,reason,invalidate=not reaping)
                store.put(conn,'sandbox_run',current,workspace)
        return False
