"""One lazy Docker environment per task execution segment, shared across steps.

The fixed idle entrypoint holds the container; each reviewed operation is a
short-lived exec process. No transport/event-loop handles survive between the
Harness's asyncio.run calls. Waiting environments are handed to the durable
idle manager; reclaim requires verified recovery data, never another task's box.
"""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict
import hashlib
import json
import math
import re
import time
from uuid import uuid4
from sqlalchemy import select
from app import sandbox as s, store, adaptive_timeout as adaptive
from app.audit_ledger import AuditError
from app.tool_registry import ExecutionError

active_task=ContextVar('task_sandbox',default=None)
CALL_KIND='sandbox_call'


def call_audit(ctx,key,sandbox_id,**fields):
    with store.db(write=True) as conn:
        item=store.get(key,CALL_KIND,ctx['workspace'],conn) or {
            'id':key,'sandbox_id':sandbox_id,'run_id':ctx['run_id'],
            'step_id':ctx.get('step_id'),'attempt_id':ctx.get('attempt_id'),'created_at':time.time()}
        item.update(fields,updated_at=time.time());store.put(conn,CALL_KIND,item,ctx['workspace'])


class TaskSandbox:
    def __init__(self,ctx):
        self.ctx=dict(ctx);self.key=str(uuid4());self.name='shop-task-sbx-'+self.key
        self.labels=s.identity(self.ctx,self.key);self.policy=s.Policy()
        self.image=None;self.created=False;self.ready=False;self.closed=False
        self.busy=False;self.calls=0;self.failed=False
        self.error_code=None
        self.remote_started=False
        self.container_id=None;self.parked=False;self.runtime_state_required=False

    def require_runtime(self):
        """Trusted tool adapter marks necessary state without a save/restore adapter."""
        self.runtime_state_required=True
        if self.created:s.audit(self.ctx,self.key,runtime_state_required=True)

    def bind_run(self,key):
        if self.created or self.calls:raise ExecutionError('已经执行的沙箱不能改绑任务')
        self.ctx['run_id']=key;self.labels=s.identity(self.ctx,self.key)

    async def check(self,ctx):
        if self.closed:raise s.SandboxError('TASK_SANDBOX_CLOSED','任务沙箱已回收，需重新开始任务执行')
        if self.failed:raise s.SandboxError('CLEANUP_UNCONFIRMED','任务沙箱已经失败且回收未确认，禁止继续执行')
        if (ctx['workspace'],ctx['run_id'])!=(self.ctx['workspace'],self.ctx['run_id']):
            raise s.SandboxError('TASK_SANDBOX_SCOPE','禁止跨任务或跨工作区复用沙箱')
        if time.monotonic()>=min(self.ctx['deadline_monotonic'],ctx.get('deadline_monotonic',self.ctx['deadline_monotonic'])):raise s.SandboxError('TIMEOUT','任务执行期限已到')
        from app import sandbox_resources as resources
        resources.settings();resources.check(self.ctx,self.key)
        await s.current(self.ctx);await s.current(ctx)

    async def ensure(self,ctx):
        await self.check(ctx)
        if self.ready:return
        from app import sandbox_idle
        if await sandbox_idle.adopt(self):return
        from app import sandbox_resources as resources
        from app import failure_policy as failures
        waits=0
        while True:
            await self.check(ctx)
            observed=await resources.inventory(ctx,self.key)
            capacity_error=None
            with store.db(write=True) as conn:
                ctx['assert_current'](conn)
                # Includes old per-call runs: never bypass unconfirmed cleanup.
                for raw, in conn.execute(select(store.records.c.payload).where(store.records.c.kind=='sandbox_run',store.records.c.shop==ctx['workspace'])):
                    prior=json.loads(raw)
                    if prior['run_id']==ctx['run_id'] and not prior.get('stopped_confirmed'):
                        raise s.SandboxError('CLEANUP_UNCONFIRMED','本任务上次沙箱尚未确认回收')
                capacity_error=resources.admission(conn,ctx['workspace'],self.key,observed)
                if capacity_error is None:
                    store.put(conn,'sandbox_run',{'id':self.key,'run_id':ctx['run_id'],'step_id':'task',
                        'attempt_id':self.ctx['attempt_id'],'task_owner':self.ctx['attempt_id'],
                        'granularity':'task','created_at':time.time(),'updated_at':time.time(),
                        'policy_version':s.POLICY_VERSION,'status':'preparing','job':'task',
                        'container':self.name,'labels':self.labels,'policy':asdict(self.policy),
                        'deadline_at':time.time()+max(0,self.ctx['deadline_monotonic']-time.monotonic())+90,
                        'call_count':0,'plan_hash':self.ctx.get('plan_hash'),'plan_revision':self.ctx.get('plan_revision'),
                        'recovery_retries_used':getattr(self,'recovery_retries_used',0),
                        'runtime_state_required':self.runtime_state_required},ctx['workspace'])
                    store.put(conn,sandbox_idle.HEAD,{'id':ctx['run_id'],'sandbox_id':self.key},ctx['workspace'])
            if capacity_error is None:break
            delay=failures.backoff(waits,{})
            if (waits>=failures.MAX_RETRIES or delay+1>=ctx['deadline_monotonic']-time.monotonic()
                    or not failures.reserve_retry(self)):
                capacity_error.observation['automatic_retries_used']=waits
                raise capacity_error
            await asyncio.sleep(delay)
            waits+=1
        rc,out,_=await s.command(['info','--format','{{json .}}'],limit=131072)
        if rc:raise s.SandboxError('RUNTIME_UNAVAILABLE','Docker未就绪')
        info=json.loads(out)
        if info.get('CgroupVersion')!='2' or not any('seccomp' in str(v) for v in info.get('SecurityOptions',[])):
            raise s.SandboxError('RUNTIME_UNAVAILABLE','任务沙箱需要cgroup v2与seccomp')
        rc,out,_=await s.command(['image','inspect',s.IMAGE_TAG])
        if rc:raise s.SandboxError('IMAGE_UNAVAILABLE','请先构建v5任务沙箱镜像')
        self.image=json.loads(out)[0];image_id=self.image['Id']
        if not re.fullmatch(r'sha256:[0-9a-f]{64}',image_id) or self.image['Config'].get('Labels',{}).get('ai.tiktok.shop.sandbox')!=s.IMAGE_VERSION:
            raise s.SandboxError('IMAGE_UNAVAILABLE','任务沙箱镜像校验失败')
        p=self.policy
        args=['create','--name',self.name,'--network','none','--read-only','--user','65532:65532',
            '--cap-drop','ALL','--security-opt','no-new-privileges','--ipc','private','--cgroupns','private',
            '--memory',str(p.memory),'--memory-swap',str(p.memory),'--cpus',str(p.nano_cpus/1e9),
            '--pids-limit',str(p.pids),'--log-driver','none','--restart','no',
            '--tmpfs',f'/work:rw,nosuid,nodev,noexec,size={p.tmp_bytes},uid=65532,gid=65532,mode=0700',
            '--tmpfs','/tmp:rw,nosuid,nodev,noexec,size=16777216,uid=65532,gid=65532,mode=0700']
        for k,v in self.labels.items():args+=['--label',k+'='+v]
        args+=[image_id,'--idle'];self.created=True
        rc,_,_=await s.command(args)
        if rc:raise s.SandboxError('CREATE_FAILED','无法创建任务沙箱')
        await self.verify()
        await self.check(ctx)
        rc,_,_=await s.command(['start',self.name])
        if rc:raise s.SandboxError('CREATE_FAILED','无法启动任务沙箱')
        await self.verify(running=True)
        self.ready=True
        s.audit(self.ctx,self.key,status='running',image_id=image_id,container_id=self.container_id,started_at=time.time())

    async def verify(self,*,running=False):
        item=await s.inspect(self.container_id or self.name)
        if item is None:raise s.SandboxError('STATE_UNKNOWN','无法确认任务沙箱状态')
        s.verify_container(item,self.labels,self.image['Id'],self.policy,self.image['Config'].get('Env'),task_mode=True)
        if self.container_id and item['Id']!=self.container_id:raise s.SandboxError('POLICY_MISMATCH','任务容器身份发生变化')
        self.container_id=item['Id']
        state=item.get('State',{})
        if state.get('OOMKilled'):raise s.SandboxError('MEMORY_LIMIT','任务沙箱超过内存限制',diagnostic=s.diagnostics(state=state))
        if running and not state.get('Running'):raise s.SandboxError('STATE_UNKNOWN','任务沙箱已停止',diagnostic=s.diagnostics(state=state))
        return item

    async def run(self,ctx,job,data,*,policy=None,gateway=None):
        if self.parked:raise s.SandboxError('TASK_SANDBOX_IDLE','任务处于等待状态，旧执行者不能继续调用')
        if self.busy:raise s.SandboxError('TASK_SANDBOX_BUSY','同一任务沙箱暂不支持并行执行')
        if job not in ('pricing_v1','pricing_export_v1','api_gateway_v1','file_read_v1','code_execute_v1','file_command_v1') or (job=='api_gateway_v1')!=(gateway is not None):
            raise s.SandboxError('UNKNOWN_JOB','未登记的任务沙箱操作')
        if job=='code_execute_v1':
            from app.code_authorization import require
            require(ctx,{'runtime':data.get('runtime'),'source':data.get('source'),'file_ids':[i.get('file_id') for i in data.get('inputs',[])],'outputs':data.get('outputs')})
        command_details={}
        if job=='file_command_v1':
            from sandbox import command_policy
            try:
                args=command_policy.validate(data['arguments'])
                if len(data['inputs'])!=1 or data['inputs'][0]['file_id']!=args['file_id']:raise ValueError('File scope mismatch')
                command_details={'command_policy':command_policy.VERSION,'command_argv':command_policy.argv(args,data['inputs'][0]['name'])}
            except (KeyError,TypeError,ValueError):raise s.SandboxError('COMMAND_DENIED','命令、参数或路径不属于白名单') from None
        policy=policy or s.Policy()
        if any(getattr(policy,k)!=getattr(self.policy,k) for k in ('memory','nano_cpus','pids','tmp_bytes')):
            raise s.SandboxError('POLICY_MISMATCH','任务期间不可扩大或更换沙箱资源策略')
        request=json.dumps({'job':job,'data':data,'limits':asdict(self.policy)},ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()+b'\n'
        if len(request)>(8_000_000 if job in ('file_read_v1','code_execute_v1','file_command_v1') else s.MAX_INPUT):raise s.SandboxError('INPUT_LIMIT','任务输入过大')
        decision=adaptive.choose(ctx['workspace'],adaptive.descriptor(job,data,version=s.IMAGE_VERSION)) if job in adaptive.BOUNDS else None
        remaining=lambda:min(self.ctx['deadline_monotonic'],ctx.get('deadline_monotonic',self.ctx['deadline_monotonic']))-time.monotonic()
        self.busy=True;key=self.key+':'+str(uuid4());started=time.monotonic();task=None;safe_upstream=False;diagnostic=None;watcher=None
        phases={};execution_started=None
        if gateway is not None:gateway.sandbox_id=self.key;gateway.call_id=key
        try:
            if decision is not None:decision=decision.clamp(min(remaining(),policy.timeout+decision.reserve))
            await self.ensure(ctx);await self.verify(running=True)
            phases['prepare_seconds']=round(time.monotonic()-started,6)
            if decision is not None:decision=decision.clamp(min(remaining(),policy.timeout+decision.reserve))
            limits=asdict(self.policy)
            if decision is not None:limits['execution_seconds']=decision.seconds
            request=json.dumps({'job':job,'data':data,'limits':limits},ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()+b'\n'
            outer=min(policy.timeout,remaining()-adaptive.CLEANUP_RESERVE,decision.outer_cap if decision else policy.timeout,
                      decision.seconds+decision.guard if decision else policy.timeout)
            if outer<=0:raise TimeoutError('任务预算已耗尽，未启动工具')
            call_deadline=time.monotonic()+outer
            if job in ('file_read_v1','code_execute_v1','file_command_v1'):self.require_runtime()
            if gateway is not None:
                # Issue the usable lifetime after cold start, before disclosing
                # the one-use capability to this fixed worker process.
                gateway.expires=min(time.monotonic()+60,gateway.scope.ctx['deadline_monotonic'])
            self.calls+=1
            call_audit(ctx,key,self.key,status='running',job=job,input_checksum=hashlib.sha256(request).hexdigest(),timeout_policy={**decision.public(),'outer_seconds':outer} if decision else {'mode':'gateway_separate_budget','outer_seconds':outer},phase_timings=phases,**command_details)
            s.audit(self.ctx,self.key,call_count=self.calls)
            options={'gateway':gateway,'gateway_errors':True,'limit':2_100_000} if gateway else ({'limit':8_000_000} if job=='code_execute_v1' else {'limit':150_000} if job in ('file_read_v1','file_command_v1') else {})
            if time.monotonic()>=call_deadline:raise TimeoutError('授权审计期间预算已耗尽，未启动工具')
            execution_started=time.monotonic()
            task=asyncio.create_task(s.command(['exec','--interactive',self.container_id,'python','-I','-B','/opt/shop-sandbox/worker.py'],
                input=request,timeout=max(.01,call_deadline-time.monotonic()),**options))
            from app import sandbox_resources as resources
            watcher=asyncio.create_task(resources.monitor_call(ctx,self.key,task))
            while not task.done():
                await asyncio.wait({task},timeout=.25)
                if watcher.done() and not watcher.cancelled() and watcher.exception() is not None:
                    failure=watcher.exception()
                    raise s.SandboxError('AUDIT_INTEGRITY' if isinstance(failure,AuditError) else 'RESOURCE_MONITOR_UNAVAILABLE','任务监控或审计不可用，执行已停止')
                await self.check(ctx)
            rc,out,stderr=await task
            phases['transport_seconds']=round(time.monotonic()-execution_started,6)
            sensitive=((gateway.token,)+gateway.sensitive) if gateway else ()
            diagnostic=s.diagnostics(rc,stderr,sensitive=sensitive)
            self.remote_started=self.remote_started or bool(gateway is not None and gateway.used)
            await self.check(ctx);item=await self.verify(running=True)
            diagnostic=s.diagnostics(rc,stderr,state=item.get('State'),sensitive=sensitive)
            if gateway is not None and gateway.error is not None:
                # Our fixed worker exits with 2 on the gateway-error frame.
                # Other codes may mean a broken exec channel, not safe recovery.
                if rc==2:
                    from app.shop_api import ShopError
                    from app.mcp_connection import MCPError
                    safe_upstream=isinstance(gateway.error,(ShopError,MCPError))
                    raise gateway.error
                raise s.SandboxError('STATE_UNKNOWN','无法确认失败的API执行进程已正常结束')
            if rc:
                code={124:'TIMEOUT',125:'OUTPUT_LIMIT',126:'RESIDUAL_PROCESSES'}.get(rc,'JOB_FAILED')
                raise s.SandboxError(code,'任务中的工具执行失败')
            try:result=json.loads(out)
            except (ValueError,TypeError):raise s.SandboxError('INVALID_OUTPUT','工具输出不是有效JSON') from None
            if set(result)-{'timing','files'}!={'protocol','job','data','usage'} or type(result['protocol']) is not int or result['protocol']!=1 or result['job']!=job or not isinstance(result['data'],dict) or 'file_refs' in result['data']:
                raise s.SandboxError('INVALID_OUTPUT','工具输出不符合数据契约')
            try:timing=adaptive.validate_timing(result.get('timing'),phases['transport_seconds'],decision.seconds if decision else outer)
            except ValueError:raise s.SandboxError('INVALID_OUTPUT','执行耗时统计无效') from None
            if timing:phases.update(worker_probe_seconds=timing['probe_seconds'],execution_seconds=timing['execution_seconds'])
            if gateway is not None:phases.update(gateway.phase_timings)
            usage=result['usage']
            if not isinstance(usage,dict) or set(usage)!={'cpu_seconds','peak_rss_kib'} or any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in usage.values()):raise s.SandboxError('INVALID_OUTPUT','资源统计无效')
            if gateway is not None:gateway.validate_delivery(result['data'])
            from app import sandbox_files
            try:refs=sandbox_files.stage({**ctx,'sandbox_id':self.key},job,result.get('files',[]))
            except sandbox_files.FileError as exc:raise s.SandboxError(exc.code,str(exc)) from None
            call_audit(ctx,key,self.key,status='completed',output_checksum=hashlib.sha256(out).hexdigest(),worker_reported_usage=usage,phase_timings=phases,elapsed_seconds=round(time.monotonic()-started,3))
            measurement=adaptive.Measurement(decision,timing['execution_seconds'],lambda **fields:call_audit(ctx,key,self.key,**fields)) if decision is not None and timing else None
            return adaptive.MeasuredResult({**result['data'],**({'file_refs':refs} if refs else {})},measurement)
        except BaseException as exc:
            self.remote_started=self.remote_started or bool(gateway is not None and gateway.used)
            if task is not None and not task.done():
                task.cancel();await asyncio.gather(task,return_exceptions=True)
            code=exc.observation['code'] if isinstance(exc,s.SandboxError) else ('AUDIT_INTEGRITY' if isinstance(exc,AuditError) else 'TIMEOUT' if isinstance(exc,TimeoutError) else 'CANCELLED' if isinstance(exc,asyncio.CancelledError) else 'STALE_ATTEMPT' if isinstance(exc,ExecutionError) else 'TOOL_FAILED')
            diagnostic=diagnostic or getattr(exc,'sandbox_diagnostics',None)
            failure=exc if isinstance(exc,s.SandboxError) else s.SandboxError(code,'任务沙箱执行已停止',elapsed=time.monotonic()-started)
            if diagnostic:
                prior=failure.observation.get('diagnostics',{})
                failure.observation['diagnostics']={**diagnostic,**{k:v for k,v in prior.items() if v not in (None,'',False)}}
            if execution_started is not None:phases['transport_seconds']=round(time.monotonic()-execution_started,6)
            try:call_audit(ctx,key,self.key,status='failed',error_code=code,phase_timings=phases,timeout_policy=decision.public() if decision else None,elapsed_seconds=round(time.monotonic()-started,3))
            except Exception:pass  # Audit failure still stops execution, never permits a fallback.
            if not safe_upstream:
                self.failed=True;self.error_code=code
                try:await self.close()
                except s.SandboxError as cleanup:
                    cleanup.observation['cause_code']=code
                    if failure.observation.get('diagnostics'):cleanup.observation['diagnostics']=failure.observation['diagnostics']
                    failure=cleanup
            if decision is not None and execution_started is not None:
                try:adaptive.observe(decision,None,'timeout' if code=='TIMEOUT' else 'failure')
                except Exception:pass
            if safe_upstream:raise
            existing=failure.observation.get('sandbox_id')
            failure.observation.update(sandbox_id=existing or self.key,stopped_confirmed=self.closed if not existing or existing==self.key else False)
            if gateway is not None and gateway.used:failure.observation['external_effect']='read_only_requests_possible'
            try:call_audit(ctx,key,self.key,observation=failure.observation)
            except Exception:pass
            raise failure from None
        finally:
            if watcher is not None:
                watcher.cancel();await asyncio.gather(watcher,return_exceptions=True)
            self.busy=False

    async def close(self):
        if self.closed or self.parked:return
        stopped=not self.created
        if self.created:
            try:stopped=await asyncio.shield(s.stop_remove(self.container_id or self.name,self.labels))
            except Exception:stopped=False
        if stopped:self.closed=True  # Physical cleanup is independent of audit availability.
        # Do not invent a sandbox_run when the task never needed a container.
        with store.db() as conn:record=store.get(self.key,'sandbox_run',self.ctx['workspace'],conn)
        try:
            if record:s.audit(self.ctx,self.key,status='failed' if self.failed or not stopped else 'completed',
                stopped_confirmed=stopped,finished_at=time.time(),call_count=self.calls,
                elapsed_seconds=round(time.time()-record['created_at'],3),
                external_effect='read_only_requests_possible' if self.remote_started else 'none',
                **({'error_code':'CLEANUP_UNCONFIRMED'} if not stopped else {'error_code':self.error_code} if self.error_code else {}))
        except AuditError as exc:
            failure=s.SandboxError('AUDIT_INTEGRITY','沙箱已尝试回收，但审计历史保护未通过，请先处理审计异常',stopped=stopped,sandbox_id=self.key)
            failure.observation['audit_error']={'code':exc.code,'database_committed':exc.committed}
            raise failure from None
        if not stopped:
            failure=s.SandboxError('CLEANUP_UNCONFIRMED','任务沙箱回收未确认，禁止继续执行',sandbox_id=self.key)
            if self.remote_started:failure.observation['external_effect']='read_only_requests_possible'
            raise failure
        self.closed=True


@asynccontextmanager
async def task_scope(ctx):
    existing=active_task.get()
    if existing is not None:
        if (ctx['workspace'],ctx['run_id'])!=(existing.ctx['workspace'],existing.ctx['run_id']):
            raise s.SandboxError('TASK_SANDBOX_SCOPE','禁止嵌套不同任务的沙箱')
        yield existing
        return
    task=TaskSandbox(ctx);token=active_task.set(task)
    try:yield task
    except BaseException:
        task.failed=True
        raise
    finally:
        try:
            if not task.parked:await task.close()
        finally:active_task.reset(token)
