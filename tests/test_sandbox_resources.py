import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import time
import pytest
from fastapi.testclient import TestClient
from app import sandbox as s, sandbox_resources as r, store, sandbox_failure
from app.task_sandbox import TaskSandbox,task_scope
from app.main import app
from test_sandbox import engine,payload


@pytest.fixture(autouse=True)
def env(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'resource.sqlite'))
    for key in ('SANDBOX_MAX_CONTAINERS','SANDBOX_RESOURCE_INTERVAL_SECONDS','SANDBOX_PID_PRESSURE_SAMPLES','SANDBOX_PID_PRESSURE_PERCENT','SANDBOX_MONITOR_ERROR_LIMIT'):
        monkeypatch.delenv(key,raising=False)


def ctx(name='task',workspace='default'):
    return {'workspace':workspace,'run_id':name,'step_id':'price','attempt_id':name,
            'assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+120}


def run(coro):return asyncio.run(coro)


async def box(name='task',workspace='default'):
    root=TaskSandbox(ctx(name,workspace))
    await root.ensure(root.ctx)
    return root


def metrics(pids,cpu=10,memory=5):
    return {'PIDs':str(pids),'CPUPerc':str(cpu)+'%','MemPerc':str(memory)+'%'}


def test_single_pressure_spike_only_warns_then_resolves(engine):
    async def execute():
        root=await box()
        engine[0]['stats_samples']=[metrics(63),metrics(2),metrics(63),metrics(2)]
        for _ in range(4):await r.sample('default',root.key,force=True)
        value=store.get(root.key,'sandbox_run')
        assert not value.get('resource_trip') and value['resources']['pressure_samples']==0
        assert value['resources']['pressure_observations']==2
        assert value['resources']['pids_peak']==63
        alerts=store.list_records(r.ALERT_KIND)
        assert len(alerts)==1 and not alerts[0]['active'] and alerts[0]['occurrences']==2
        assert not any(args[0]=='exec' for args,_ in engine[1])
        await root.close()
    run(execute())


def test_sustained_pressure_stops_whole_container_and_exposes_failure(engine):
    async def execute():
        root=await box()
        engine[0]['stats']=metrics(64,100,91)
        for _ in range(3):await r.sample('default',root.key,force=True)
        value=store.get(root.key,'sandbox_run')
        assert value['resource_trip'] and value['resource_stop_confirmed'] and value['stopped_confirmed']
        assert engine[0]['container'] is None
        with pytest.raises(s.SandboxError) as failure:r.check(root.ctx,root.key)
        obs=sandbox_failure.observation(failure.value.observation,effect='draft')
        assert obs['code']=='PROCESS_LIMIT' and not obs['retryable']
        assert obs['resources']['pids']==64
        assert any(a['code']=='PROCESS_LIMIT' for a in store.list_records(r.ALERT_KIND))
    run(execute())


def test_dangerous_idle_runtime_is_stopped_despite_restore_protection(engine):
    async def execute():
        root=await box()
        s.audit(root.ctx,root.key,status='idle',runtime_state_required=True)
        engine[0]['stats']=metrics(64)
        for _ in range(3):await r.sample('default',root.key,force=True)
        value=store.get(root.key,'sandbox_run')
        assert value['runtime_state_required'] and value['stopped_confirmed'] and not value['restore_ready']
        with pytest.raises(s.SandboxError) as failure:await box()
        assert failure.value.observation['code']=='CHECKPOINT_UNAVAILABLE'
    run(execute())


def test_high_cpu_and_memory_alone_do_not_kill_valid_work(engine):
    async def execute():
        root=await box()
        engine[0]['stats']=metrics(3,100,96)
        for _ in range(4):await r.sample('default',root.key,force=True)
        assert not store.get(root.key,'sandbox_run').get('resource_trip')
        assert engine[0]['container']['State']['Running']
        assert len(store.list_records(r.ALERT_KIND))==1
        await root.close()
    run(execute())


def test_failed_read_interrupts_consecutive_pressure_sequence(engine):
    async def execute():
        root=await box();engine[0]['stats']=metrics(64)
        await r.sample('default',root.key,force=True)
        engine[0]['stats_error']=True
        await r.sample('default',root.key,force=True)
        engine[0]['stats_error']=False
        await r.sample('default',root.key,force=True)
        value=store.get(root.key,'sandbox_run')
        assert value['resources']['pressure_samples']==1 and not value.get('resource_trip')
        assert not next(a for a in store.list_records(r.ALERT_KIND) if a['code']=='MONITOR_UNAVAILABLE')['active']
        await root.close()
    run(execute())


def test_repeated_monitor_failure_stops_without_assuming_fork_bomb(engine):
    async def execute():
        root=await box();engine[0]['stats_error']=True
        for _ in range(3):await r.sample('default',root.key,force=True)
        value=store.get(root.key,'sandbox_run')
        assert value['resource_error']=='RESOURCE_MONITOR_UNAVAILABLE'
        assert value['stopped_confirmed'] and engine[0]['container'] is None
        assert len([a for a in store.list_records(r.ALERT_KIND) if a['code']=='MONITOR_UNAVAILABLE'])==1
    run(execute())


def test_unconfirmed_termination_keeps_capacity_and_retries(engine,monkeypatch):
    monkeypatch.setenv('SANDBOX_MAX_CONTAINERS','1')
    async def execute():
        root=await box();engine[0].update(stats=metrics(64),refuse_stop=True)
        for _ in range(3):await r.sample('default',root.key,force=True)
        item=store.get(root.key,'sandbox_run')
        assert item['resource_trip'] and not item['stopped_confirmed']
        with pytest.raises(s.SandboxError) as failure:await box('second')
        assert failure.value.observation['code']=='CAPACITY_LIMIT'
        engine[0]['refuse_stop']=False
        item['resource_retry_at']=0;store.save(item,'sandbox_run')
        await r.watch_all()
        assert store.get(root.key,'sandbox_run')['resource_stop_confirmed']
        second=await box('second')
        await second.close()
    run(execute())


def test_idle_box_counts_toward_shared_capacity_and_is_not_evicted(engine,monkeypatch):
    monkeypatch.setenv('SANDBOX_MAX_CONTAINERS','1')
    async def execute():
        first=await box()
        s.audit(first.ctx,first.key,status='idle',runtime_state_required=True)
        with pytest.raises(s.SandboxError) as failure:await box('second','other')
        assert failure.value.observation['code']=='CAPACITY_LIMIT'
        assert len(engine[0]['containers'])==1 and engine[0]['container']['State']['Running']
        assert store.list_records(r.ALERT_KIND,'other')[0]['code']=='CAPACITY_LIMIT'
        assert not store.list_records(r.ALERT_KIND,'default')
        await first.close()
        second=await box('second','other')
        assert not store.list_records(r.ALERT_KIND,'other')[0]['active']
        await second.close()
    run(execute())


def test_sql_reservations_prevent_concurrent_oversubscription(monkeypatch):
    monkeypatch.setenv('SANDBOX_MAX_CONTAINERS','2')
    with store.db(write=True):pass
    def reserve(i):
        with store.db(write=True) as conn:
            error=r.admission(conn,'default',str(i),set())
            if error:return False
            store.put(conn,'sandbox_run',{'id':str(i),'run_id':str(i),'container':'pending-'+str(i)},'default')
            return True
    with ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(reserve,range(12)))
    assert sum(results)==2 and len(store.list_records('sandbox_run'))==2


def test_resource_lease_and_poll_interval_prevent_double_samples(engine):
    async def execute():
        root=await box()
        await asyncio.gather(r.sample('default',root.key),r.sample('default',root.key))
        await r.sample('default',root.key)
        assert len([a for a,_ in engine[1] if a[0]=='stats'])==1
        await root.close()
    run(execute())


@pytest.mark.parametrize('value',[
    {},{'PIDs':'n/a','CPUPerc':'0%','MemPerc':'0%'},
    metrics(-1),metrics(1,cpu='nan'),metrics(1,memory=200)])
def test_bad_statistics_are_rejected(value):
    with pytest.raises((ValueError,KeyError,TypeError)):r.parse(json.dumps(value))


@pytest.mark.parametrize('key,value',[
    ('SANDBOX_MAX_CONTAINERS','0'),('SANDBOX_MAX_CONTAINERS','unlimited'),
    ('SANDBOX_PID_PRESSURE_SAMPLES','1'),('SANDBOX_RESOURCE_INTERVAL_SECONDS','0')])
def test_invalid_policy_fails_closed(monkeypatch,key,value):
    monkeypatch.setenv(key,value)
    with pytest.raises(s.SandboxError) as failure:r.settings()
    assert failure.value.observation['code']=='RESOURCE_POLICY'


def test_workspace_alert_api_does_not_expose_other_workspaces(monkeypatch):
    with store.db(write=True) as conn:
        r.alert(conn,'default','one','PROCESS_LIMIT','limit')
        r.alert(conn,'other','two','PROCESS_LIMIT','private')
    client=TestClient(app)
    rows=client.get('/api/sandbox/alerts').json()
    assert len(rows)==1 and rows[0]['scope']=='one'
    monkeypatch.setenv('APP_TOKEN','owner')
    assert client.get('/api/sandbox/alerts').status_code==401


def test_live_call_is_interrupted_and_no_local_fallback(engine,monkeypatch):
    monkeypatch.setenv('SANDBOX_RESOURCE_INTERVAL_SECONDS','1')
    monkeypatch.setenv('SANDBOX_PID_PRESSURE_SAMPLES','2')
    engine[0].update(behavior='wait',stats=metrics(64))
    async def execute():
        async with task_scope(ctx()) as root:
            with pytest.raises(s.SandboxError) as failure:
                await s.run_job(ctx(),'pricing_v1',payload())
            assert failure.value.observation['code']=='PROCESS_LIMIT'
            assert failure.value.observation['stopped_confirmed']
            assert root.closed and engine[0]['container'] is None
    run(execute())
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_tripped_environment_cannot_start_another_platform_request(engine):
    from app import api_gateway as gateway
    performed=[]
    async def execute():
        async with task_scope(ctx()) as root:
            await root.ensure(root.ctx)
            s.audit(root.ctx,root.key,resource_trip=True,resource_error='PROCESS_LIMIT')
            with gateway.execution(ctx(),'social.analyze',{}) as scope:
                async def perform():performed.append(True);return {}
                with pytest.raises(s.SandboxError) as failure:
                    await scope.invoke('tools.list',{},perform)
                assert failure.value.observation['code']=='PROCESS_LIMIT'
    run(execute())
    assert not performed and not any(a[0]=='exec' for a,_ in engine[1])


@pytest.mark.skipif(os.getenv('RUN_DOCKER_SANDBOX_TESTS')!='1',reason='Requires actual Docker, mocks do not prove limits')
def test_real_docker_external_metrics_and_capacity(monkeypatch):
    monkeypatch.setenv('SANDBOX_MAX_CONTAINERS','1')
    async def execute():
        first=await box('real-resource-test')
        try:
            await r.sample('default',first.key,force=True)
            item=store.get(first.key,'sandbox_run')
            assert item['resources']['pids']>=1 and not item.get('resource_trip')
            with pytest.raises(s.SandboxError) as failure:await box('real-capacity-test')
            assert failure.value.observation['code']=='CAPACITY_LIMIT'
        finally:await first.close()
    run(execute())
