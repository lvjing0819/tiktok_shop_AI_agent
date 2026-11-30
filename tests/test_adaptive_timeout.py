"""Adaptive budgets are hints within fixed limits, never permission or isolation proof."""
import asyncio
import copy
import io
import json
import math
import runpy
import time
from dataclasses import FrozenInstanceError,replace
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from app import adaptive_timeout as a,api_gateway as g,sandbox as s,store,local_tools
from app.task_sandbox import task_scope
from app.main import app
from sandbox.timeout_policy import worker_budget
from test_sandbox import engine,payload


@pytest.fixture(autouse=True)
def env(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'timings.sqlite'))
    for k in ('ENABLED','ALPHA','BETA','MAX_AGE_SECONDS'):monkeypatch.delenv('ADAPTIVE_TIMEOUT_'+k,raising=False)
    monkeypatch.setenv('ADAPTIVE_TIMEOUT_MIN_SAMPLES','10')


def context(**kw):
    return {'workspace':'default','run_id':'run','step_id':'price','attempt_id':'attempt',
            'assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+240,**kw}


def decision(job='pricing_v1',**kw):return a.choose('default',a.descriptor(job,payload() if job.startswith('pricing') else kw))
def train(d,values=(.5,)*10):
    for value in values:a.observe(d,value,'success')


def test_cold_start_minimum_samples_ema_tail_and_immutable_decision():
    d=decision();assert d.seconds==110 and d.mode=='fixed_insufficient_history'
    train(d,[.5]*9);assert decision().seconds==110
    a.observe(d,8,'success');current=decision()
    assert current.mode=='adaptive' and current.seconds==10  # Tail exceeds EMA*2.
    assert current.ema==2 and current.p95==8
    assert d.seconds==110
    with pytest.raises(FrozenInstanceError):current.seconds=200


def test_failure_and_timeout_are_not_success_samples_and_high_timeout_falls_back():
    d=decision()
    a.observe(d,None,'timeout');a.observe(d,None,'failure')
    profile=store.get(d.profile_id,a.KIND)
    assert profile['timeouts']==1 and profile['failures']==1 and not profile['samples']
    train(d);before=decision()
    a.observe(d,None,'timeout');after=decision()
    assert after.ema==before.ema and after.sample_count==10 and after.mode=='fixed_high_timeout_rate'
    assert after.seconds==110 and after.timeout_rate>0


def test_profiles_are_bounded_scoped_and_stale_history_restarts_learning(monkeypatch):
    d=decision();train(d,[.5]*140)
    p=store.get(d.profile_id,a.KIND);assert len(p['samples'])==len(p['outcomes'])==128
    assert a.choose('other',d.descriptor).sample_count==0
    p['last_success']=time.time()-90000;store.save(p,a.KIND)
    assert decision().mode=='fixed_stale_history'
    a.observe(d,.2,'success');assert decision().sample_count==1 and decision().mode=='fixed_insufficient_history'
    monkeypatch.setattr(a,'MAX_PROFILES',3)
    for i in range(4):
        desc=a.descriptor('network_read_v1',{},service='shop',operation=str(i))
        a.observe(a.choose('default',desc),.1,'success')
    assert len(store.list_records(a.KIND))==3


def test_concurrent_samples_do_not_lose_updates():
    d=decision()
    with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(lambda _:a.observe(d,.2,'success'),range(20)))
    p=store.get(d.profile_id,a.KIND);assert p['successes']==20 and len(p['samples'])==20


@pytest.mark.parametrize('value',[float('nan'),float('inf'),-1,True,111.01])
def test_invalid_success_values_do_not_train(value):
    d=decision();a.observe(d,value,'success');assert store.get(d.profile_id,a.KIND) is None


def test_invalid_cache_disabled_or_unavailable_always_uses_fixed_limits(monkeypatch):
    d=decision();p={'id':d.profile_id,'samples':[float('nan')],'outcomes':['success'],'successes':100,'ema':100000,'last_success':time.time()}
    store.save(p,a.KIND);assert decision().mode=='fixed_invalid_history'
    monkeypatch.setenv('ADAPTIVE_TIMEOUT_ENABLED','0');assert decision().seconds==110
    monkeypatch.setattr(store,'get',lambda *x:(_ for _ in ()).throw(RuntimeError()))
    assert decision().seconds==110
    monkeypatch.setenv('ADAPTIVE_TIMEOUT_BETA','100')
    with pytest.raises(ValueError):decision()


def test_remaining_budget_can_only_shrink_and_reserves_cleanup():
    d=decision();small=d.clamp(22)
    assert small.seconds==7 and small.public()['frozen']
    assert small.clamp(200).seconds==7
    for remaining in (16,0,-1,math.inf,math.nan):
        with pytest.raises(TimeoutError):d.clamp(remaining)


def test_script_identity_input_size_operation_and_image_are_not_mixed():
    code={'runtime':'python','source':'print(1)','inputs':[],'outputs':[]}
    d=a.descriptor('code_execute_v1',code)
    variants=[a.descriptor('code_execute_v1',{**code,'source':'print(2)'}),
        a.descriptor('code_execute_v1',{**code,'runtime':'shell'}),
        a.descriptor('code_execute_v1',{**code,'inputs':[{'content_b64':'a'*90000}]}),
        a.descriptor('code_execute_v1',code,version='v99')]
    assert all(a.sha(d)!=a.sha(v) for v in variants)
    assert 'print(1)' not in json.dumps(d)
    x=a.descriptor('network_read_v1',{'advertiser_id':'123'},service='ads',operation='report')
    y=a.descriptor('network_read_v1',{'advertiser_id':'999'},service='ads',operation='report')
    assert x==y and x!=a.descriptor('network_read_v1',{},service='social',operation='report')
    assert '123' not in json.dumps(x)


def test_only_host_accepted_result_trains_once_even_after_reject():
    d=decision();audits=[];result=a.MeasuredResult({'data':'x'},a.Measurement(d,.1,lambda **kw:audits.append(kw)))
    a.accept(result);a.reject(result);a.accept(result)
    assert store.get(d.profile_id,a.KIND)['successes']==1 and audits==[{'host_validation':'accepted'}]
    failed=a.MeasuredResult({},a.Measurement(d,.2,lambda **kw:None));a.reject(failed)
    p=store.get(d.profile_id,a.KIND);assert p['successes']==1 and p['failures']==1
    assert json.loads(json.dumps(result))=={'data':'x'}


@pytest.mark.parametrize('value',[{'probe_seconds':0,'execution_seconds':200}, {'probe_seconds':float('nan'),'execution_seconds':0},{'execution_seconds':0},{'probe_seconds':False,'execution_seconds':0}])
def test_worker_cannot_forge_invalid_timings(value):
    with pytest.raises(ValueError):a.validate_timing(value,2,10)


def test_worker_enforces_own_bounds_even_if_request_claims_more():
    assert worker_budget('code_execute_v1',{})==30
    assert worker_budget('code_execute_v1',{'execution_seconds':5})==5
    for value in (0,4.99,30.01,True,float('nan'),float('inf')):
        with pytest.raises(ValueError):worker_budget('code_execute_v1',{'execution_seconds':value})


def test_worker_main_reports_separate_phases_and_arms_fixed_timer(monkeypatch):
    worker=runpy.run_path('sandbox/worker.py');ns=worker['main'].__globals__
    probe={'uid':65532,'seccomp':'2','no_new_privs':'1','capabilities':'0','network_blocked':True,'root_readonly':True,
        'limits':{'cpu.max':'100000 100000','memory.max':'1024','memory.swap.max':'0','pids.max':'64'}}
    monkeypatch.setitem(ns,'runtime_probe',lambda _:probe)
    original=runpy.run_path
    monkeypatch.setattr(runpy,'run_path',lambda path:original('sandbox/timeout_policy.py') if path.endswith('/timeout_policy.py') else original(path))
    monkeypatch.setattr(ns['os'],'statvfs',lambda _:SimpleNamespace(f_frsize=1,f_blocks=1024))
    import signal
    alarms=[];monkeypatch.setattr(signal,'setitimer',lambda *args:alarms.append(args))
    request={'job':'pricing_v1','data':payload(),'limits':{'memory':1024,'pids':64,'nano_cpus':1000000000,'tmp_bytes':1024,'execution_seconds':2}}
    output=io.StringIO();monkeypatch.setattr(ns['sys'],'stdin',SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode()+b'\n')));monkeypatch.setattr(ns['sys'],'stdout',output)
    worker['main']();result=json.loads(output.getvalue())
    assert result['data']['proposed_price']=='21.67' and set(result['timing'])=={'probe_seconds','execution_seconds'}
    assert alarms[0][1]==2 and alarms[-1][1]==0


def test_task_reuses_one_container_excludes_prepare_and_requires_host_acceptance(engine,monkeypatch):
    original=s.command
    async def command(args,**kw):
        if args[0]=='create':await asyncio.sleep(.02)
        rc,out,err=await original(args,**kw)
        if args[0]=='exec':
            result=json.loads(out);result['timing']={'probe_seconds':.001,'execution_seconds':.002};out=json.dumps(result).encode()
        return rc,out,err
    monkeypatch.setattr(s,'command',command)
    async def run():
        ctx=context()
        async with task_scope(ctx) as root:
            for _ in range(2):
                result=await root.run(ctx,'pricing_v1',payload())
                a.accept(result)
    asyncio.run(run())
    calls=store.list_records('sandbox_call');assert len(calls)==2
    assert max(c['phase_timings']['prepare_seconds'] for c in calls)>=.02
    assert all(c['phase_timings']['execution_seconds']==.002 and c['host_validation']=='accepted' for c in calls)
    profile=store.list_records(a.KIND)[0];assert profile['samples']==[.002,.002]
    assert len([args for args,_ in engine[1] if args[0]=='create'])==1
    assert all(json.loads(kw['input'])['limits']['execution_seconds']<=110 for args,kw in engine[1] if args[0]=='exec')


def test_legacy_missing_timing_does_not_train_and_impossible_timing_stops(engine,monkeypatch):
    async def run():
        ctx=context()
        async with task_scope(ctx) as root:a.accept(await root.run(ctx,'pricing_v1',payload()))
    asyncio.run(run());assert not store.list_records(a.KIND)
    original=s.command
    async def bad(args,**kw):
        rc,out,err=await original(args,**kw)
        if args[0]=='exec':
            result=json.loads(out);result['timing']={'probe_seconds':0,'execution_seconds':10000};out=json.dumps(result).encode()
        return rc,out,err
    monkeypatch.setattr(s,'command',bad)
    with pytest.raises(s.SandboxError) as failure:asyncio.run(run())
    assert failure.value.observation['code']=='INVALID_OUTPUT' and engine[0]['container'] is None
    assert all(not p['samples'] for p in store.list_records(a.KIND))


def test_exhausted_task_does_not_start_container(engine):
    async def run():
        ctx=context(deadline_monotonic=time.monotonic()+10)
        async with task_scope(ctx) as root:await root.run(ctx,'pricing_v1',payload())
    with pytest.raises(s.SandboxError) as failure:asyncio.run(run())
    assert failure.value.observation['code']=='TIMEOUT'
    assert not any(args[0]=='create' for args,_ in engine[1])


def test_network_budget_is_frozen_and_timeout_is_not_success(monkeypatch):
    original=a.choose;frozen=[]
    def tiny(*args,**kw):
        value=replace(original(*args,**kw),seconds=.02,minimum=.001)
        frozen.append(value);return value
    monkeypatch.setattr(a,'choose',tiny)
    async def perform():await asyncio.sleep(1)
    async def run():
        with g.execution(context(),'ads.accounts',{}) as scope:
            grant=g.Grant(scope,'tools.list',{},perform)
            with pytest.raises(Exception):await grant.dispatch({'protocol':1,'kind':'gateway_request',**grant.input()})
            assert grant.used and grant.timeout_decision==frozen[0] and grant.phase_timings['network_seconds']>=.015
            assert g.active.get() is scope
    started=time.monotonic();asyncio.run(run());assert time.monotonic()-started<1
    profile=store.list_records(a.KIND)[0];assert profile['timeouts']==1 and not profile['samples']


def test_network_success_timing_and_sensitive_result_rejection():
    async def run():
        with g.execution(context(),'ads.accounts',{}) as scope:
            async def perform():return {'cost':1}
            grant=g.Grant(scope,'tools.list',{},perform)
            await grant.dispatch({'protocol':1,'kind':'gateway_request',**grant.input()})
            assert grant.phase_timings['network_seconds']>=0
            async def secret():return {'access_token':'not-for-the-container'}
            bad=g.Grant(scope,'tools.list',{},secret)
            with pytest.raises(s.SandboxError):await bad.dispatch({'protocol':1,'kind':'gateway_request',**bad.input()})
    asyncio.run(run());p=store.list_records(a.KIND)[0];assert p['successes']==1 and p['failures']==1


def test_local_validation_failure_rejects_measurement(monkeypatch):
    d=decision();result=a.MeasuredResult({'text':'bad'},a.Measurement(d,.2,lambda **kw:None))
    class Task:
        async def run(self,*args):return result
    monkeypatch.setattr(local_tools,'task_only',lambda _:Task())
    monkeypatch.setattr(local_tools.task_files,'inputs',lambda *args:[])
    monkeypatch.setattr(local_tools.task_files,'validate_content',lambda _:(_ for _ in ()).throw(ValueError()))
    with pytest.raises(ValueError):asyncio.run(local_tools.read(context(),{'file_id':'x'}))
    p=store.get(d.profile_id,a.KIND);assert p['failures']==1 and not p['samples']


def test_status_requires_owner_and_does_not_leak_sources(monkeypatch):
    d=decision('code_execute_v1',runtime='python',source='private script text',inputs=[]);train(d)
    client=TestClient(app)
    value=client.get('/api/sandbox/timeouts');assert value.status_code==200
    assert 'private script text' not in value.text and value.json()['profiles'][0]['successful_samples']==10
    assert client.get('/api/sandbox/timeouts',headers={'X-Shop-ID':'other'}).json()['profiles']==[]
    monkeypatch.setenv('APP_TOKEN','owner');assert client.get('/api/sandbox/timeouts').status_code==401


def test_corrupt_profile_is_visible_without_invalid_json():
    d=decision();store.save({'id':d.profile_id,'descriptor':d.descriptor,'ema':float('nan')},a.KIND)
    response=TestClient(app).get('/api/sandbox/timeouts')
    assert response.status_code==200 and response.json()['profiles'][0]['valid'] is False


def test_slow_budget_lookup_does_not_extend_network_task_deadline(monkeypatch):
    clock=[100.];monkeypatch.setattr(g,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    original=a.choose
    def slow(*args,**kw):
        value=original(*args,**kw);clock[0]=146.;return value
    monkeypatch.setattr(a,'choose',slow)
    async def perform():raise AssertionError('Expired budget must not call API')
    with g.execution(context(deadline_monotonic=150.),'ads.accounts',{}) as scope:
        grant=g.Grant(scope,'tools.list',{},perform)
        with pytest.raises(TimeoutError):grant.freeze_timeout()


def test_authorization_audit_does_not_restart_outer_budget(engine,monkeypatch):
    from app import task_sandbox as t
    clock=[time.monotonic()];original=t.call_audit
    monkeypatch.setattr(t,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time))
    def slow(*args,**kw):
        original(*args,**kw)
        if kw.get('status')=='running':clock[0]+=31
    monkeypatch.setattr(t,'call_audit',slow)
    async def run():
        ctx=context(deadline_monotonic=clock[0]+30)
        async with task_scope(ctx) as root:await root.run(ctx,'pricing_v1',payload())
    with pytest.raises(s.SandboxError) as failure:asyncio.run(run())
    assert failure.value.observation['code']=='TIMEOUT'
    assert not any(args[0]=='exec' for args,_ in engine[1]) and engine[0]['container'] is None
