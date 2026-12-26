import asyncio
import copy
import json
import os
from pathlib import Path
import runpy
import time
from types import SimpleNamespace
import pytest

pytestmark = pytest.mark.usefixtures("independent_reviewer_model")
from fastapi.testclient import TestClient
from app import sandbox as s,sandbox_idle as idle,store,harness as h,model,api_gateway as g
from app.task_sandbox import active_task
from app.tool_registry import Tool,Registry,ExecutionError
from app.main import app
from test_sandbox import engine,payload,product_setup


@pytest.fixture(autouse=True)
def env(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'idle.sqlite'))
    monkeypatch.setenv('SANDBOX_IDLE_TIMEOUT_SECONDS','900')
    monkeypatch.setenv('MODEL_MODE','bailian')


def run(coro):return asyncio.run(coro)


@pytest.fixture
def task_factory(monkeypatch):
    behavior={'waiting':True,'runtime':False}
    async def handler(ctx,args):
        async def perform():return {'count':1}
        await g.active.get().invoke('shop.shops',{},perform)
        if behavior['runtime']:active_task.get().require_runtime()
        return {'status':'waiting_input' if behavior['waiting'] else 'completed','data':{'count':1},'summary':'Need input' if behavior['waiting'] else 'Done','data_verified':True,'evidence':[]}
    async def write(ctx,args):
        value=await s.run_job(ctx,'pricing_v1',payload())
        return {'status':'completed','data':value,'summary':'Test approved calculation','data_verified':True,'evidence':[]}
    registry=Registry([
        Tool('shop.discover','test',('product',),{'type':'object','additionalProperties':False},handler,execution='service_with_api_sandbox',sandbox_job='api_gateway_v1'),
        Tool('test.write','approved test operation',('product',),{'type':'object','additionalProperties':False},write,effect='external_write')])
    monkeypatch.setattr(h,'registry',lambda:registry)
    def message(messages,tools):
        name=tools[0]['function']['name']
        args={'decision':'accept','summary':'ok'} if name=='review_result' else {'answer':'done','source_steps':['a','b'],'limitations':[]}
        return {'tool_calls':[{'function':{'name':name,'arguments':json.dumps(args)}}]}
    monkeypatch.setattr(model,'message',message)
    def create(approval=False):
        if approval:behavior['waiting']=False
        steps=[h.Step(id='a',agent='product',tool='shop.discover',arguments={},goal='read',success_criteria='data')]
        if approval:steps.append(h.Step(id='b',agent='product',tool='test.write',arguments={},depends_on=['a'],goal='approved test',success_criteria='data'))
        task=h.create('default','test',h.Plan(title='idle',steps=steps))
        h.start('default',task['id'],1);h.process_one()
        return h.get(task['id'],'default')
    return create,behavior,registry


@pytest.fixture
def paused(task_factory,engine):return task_factory


def record(task):
    with store.db() as conn:return idle.head(conn,'default',task['id'])


def expire(item):
    item=copy.deepcopy(item);item.update(idle_until=time.time()-1,recheck_at=0)
    store.save(item,'sandbox_run');return item


def test_short_wait_keeps_original_container_and_resume_reuses_it(paused,engine):
    create,behavior,_=paused;task=create();box=record(task)
    assert task['status']=='waiting_input' and task['lease_owner'] is None
    assert box['status']=='idle' and box['checkpoint_ready'] and not box['stopped_confirmed']
    assert box['idle_until']-box['idle_since']==900
    assert run(s.recover_expired())==0
    behavior['waiting']=False
    h.resume('default',task['id'],1,task['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert record(task)['id']==box['id'] and record(task)['stopped_confirmed']
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_approval_wait_preserves_environment_and_checks_frozen_approval(paused,engine):
    create,_,_=paused;task=create(approval=True);box=record(task)
    assert task['status']=='waiting_approval' and box['status']=='idle'
    assert not any(a[0]=='rm' for a,_ in engine[1])
    with pytest.raises(ExecutionError):h.approve('default',task['id'],2,True,task['state_version'])
    h.approve('default',task['id'],1,True,task['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert record(task)['id']==box['id']
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_long_wait_verifies_checkpoint_before_reclaim_then_restores_progress(paused,engine):
    create,behavior,_=paused;task=create();box=expire(record(task))
    assert run(s.recover_expired())==1
    saved=record(task)
    assert saved['status']=='idle_reclaimed' and saved['checkpoint_ready'] and saved['restore_ready']
    assert saved['checkpoint_checksum']==idle.checksum(saved['checkpoint'])
    assert h.get(task['id'],'default')['status']=='waiting_input'
    behavior['waiting']=False;h.resume('default',task['id'],1,task['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert record(task)['id']!=box['id']
    assert len([a for a,_ in engine[1] if a[0]=='create'])==2


@pytest.mark.parametrize('reason',['additional_processes','unregistered_work_files'])
def test_unsaved_runtime_is_retained_and_alerted_after_timeout(paused,engine,reason):
    engine[0]['checkpoint']={'adapter':'fixed_jobs_v1','recoverable':False,'reason_codes':[reason],'files':[]}
    create,_,_=paused;task=create();expire(record(task))
    assert run(s.recover_expired())==0
    box=record(task)
    assert box['status']=='idle' and box['requires_attention'] and box['attention_reason']==reason
    assert not any(a[0]=='rm' for a,_ in engine[1])
    events=store.list_records('agent_event')
    assert sum(e['kind']=='sandbox_idle_attention' for e in events)==1


def test_explicit_required_process_state_is_never_automatically_destroyed(paused,engine):
    create,behavior,_=paused;behavior['runtime']=True;task=create();expire(record(task))
    assert run(s.recover_expired())==0
    assert record(task)['attention_reason']=='runtime_state_required'
    behavior['waiting']=False;h.resume('default',task['id'],1,task['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_checkpoint_failure_does_not_destroy_waiting_environment(paused,engine,monkeypatch):
    monkeypatch.setattr(idle,'durable_checkpoint',lambda *a:(_ for _ in ()).throw(ExecutionError('cannot_save')))
    create,_,_=paused;task=create();expire(record(task))
    assert run(s.recover_expired())==0
    assert record(task)['requires_attention'] and record(task)['attention_reason']=='cannot_save'
    assert not any(a[0]=='rm' for a,_ in engine[1])


def test_missing_required_file_prevents_reclaim_until_it_is_repaired(paused,engine,monkeypatch,tmp_path):
    from cryptography.fernet import Fernet
    from app import operation_tools,sandbox_files
    create,_,registry=paused
    monkeypatch.setenv('SANDBOX_ARTIFACT_KEY',Fernet.generate_key().decode())
    monkeypatch.setenv('SANDBOX_ARTIFACT_DIR',str(tmp_path/'files'))
    listing=operation_tools.build_registry().tools['product.prepare_listing']
    monkeypatch.setattr(h,'registry',lambda:Registry([listing,registry.tools['shop.discover']]))
    steps=[h.Step(id='price',agent='product',tool='product.prepare_listing',arguments={**product_setup(),'export_pricing_report':True},goal='price',success_criteria='file'),
           h.Step(id='wait',agent='product',tool='shop.discover',arguments={},depends_on=['price'],goal='wait',success_criteria='input')]
    task=h.create('default','file',h.Plan(title='file',steps=steps));h.start('default',task['id'],1);h.process_one()
    box=record(task);assert box['checkpoint_ready']
    key=box['checkpoint']['files'][0]['file_id']
    path=next((tmp_path/'files').rglob(key+'.bin'));body=path.read_bytes();path.unlink()
    expire(box);assert run(s.recover_expired())==0
    assert record(task)['requires_attention'] and not any(a[0]=='rm' for a,_ in engine[1])
    path.write_bytes(body);expire(record(task));assert run(s.recover_expired())==1


def test_reply_cannot_race_checkpoint_or_reap(paused,engine):
    create,_,_=paused;task=create();box=record(task)
    for state in ('checkpointing','reaping'):
        box.update(status=state,maintenance_until=time.time()+60);store.save(box,'sandbox_run')
        with pytest.raises(ExecutionError,match='稍后'):h.resume('default',task['id'],1,task['state_version'])
        assert run(s.recover_expired())==0
    box.update(status='idle',maintenance_until=0);store.save(box,'sandbox_run')


def test_unconfirmed_reap_cannot_be_adopted_and_is_retried_safely(paused,engine):
    create,_,_=paused;task=create();expire(record(task));engine[0]['refuse_stop']=True
    assert run(s.recover_expired())==0
    box=record(task)
    assert box['status']=='reaping' and box['checkpoint_ready']
    with pytest.raises(ExecutionError):h.resume('default',task['id'],1,task['state_version'])
    engine[0]['refuse_stop']=False;box['maintenance_until']=0;store.save(box,'sandbox_run')
    assert run(s.recover_expired())==1 and record(task)['stopped_confirmed']


def test_lost_unrestorable_state_does_not_silently_recreate(paused,engine):
    create,behavior,_=paused;behavior['runtime']=True;task=create()
    engine[0]['container']=None  # Simulate runtime loss, not a checkpoint.
    behavior['waiting']=False;h.resume('default',task['id'],1,task['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status'] in ('waiting_input','blocked')
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1
    assert record(task)['requires_attention']


def test_cancel_discards_waiting_environment_even_when_it_was_not_restorable(paused,engine):
    create,behavior,_=paused;behavior['runtime']=True;task=create()
    h.cancel('default',task['id'],1,task['state_version'])
    assert run(s.recover_expired())==1 and record(task)['stopped_confirmed']


def test_authorized_revision_of_same_task_can_continue_in_retained_environment(paused,engine):
    create,behavior,_=paused;task=create();old=record(task)
    changed=h.revise('default',task['id'],1,h.Plan.model_validate(task['plan']),task['state_version'])
    behavior['waiting']=False;h.start('default',task['id'],2,changed['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert record(task)['id']==old['id'] and record(task)['stopped_confirmed']
    assert record(task)['plan_revision']==2
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_revision_never_discards_unsaved_runtime_during_short_wait(paused,engine):
    create,behavior,_=paused;behavior['runtime']=True;task=create();old=record(task)
    changed=h.revise('default',task['id'],1,h.Plan.model_validate(task['plan']),task['state_version'])
    h.start('default',task['id'],2,changed['state_version']);h.process_one()
    assert h.get(task['id'],'default')['status']=='waiting_input'
    assert store.get(old['id'],'sandbox_run')['status']=='idle'
    assert not any(a[0]=='rm' for a,_ in engine[1])


def test_global_disable_stops_reclaim_of_previously_waiting_tasks(paused,monkeypatch):
    task=paused[0]();expire(record(task));monkeypatch.setenv('SANDBOX_IDLE_TIMEOUT_SECONDS','0')
    assert run(s.recover_expired())==0 and not record(task)['stopped_confirmed']


def test_expired_environment_can_be_reclaimed_while_resume_waits_in_queue(paused,engine):
    create,behavior,_=paused;task=create();expire(record(task))
    behavior['waiting']=False;h.resume('default',task['id'],1,task['state_version'])
    assert run(s.recover_expired())==1
    h.process_one();assert h.get(task['id'],'default')['status']=='completed'
    assert len([a for a,_ in engine[1] if a[0]=='create'])==2


@pytest.mark.parametrize('setting',['0','invalid'])
def test_idle_policy_is_configurable_and_invalid_value_never_forces_delete(paused,engine,monkeypatch,setting):
    monkeypatch.setenv('SANDBOX_IDLE_TIMEOUT_SECONDS',setting)
    create,_,_=paused;task=create();box=record(task)
    assert box['idle_until'] is None and run(s.recover_expired())==0
    assert not any(a[0]=='rm' for a,_ in engine[1])
    if setting=='invalid':assert box['attention_reason']=='idle_policy_invalid'


def test_idle_api_is_workspace_scoped_and_authenticated(paused,monkeypatch):
    task=paused[0]();client=TestClient(app)
    result=client.get('/api/sandbox/idle')
    assert result.status_code==200 and result.json()[0]['run_id']==task['id']
    assert client.get('/api/sandbox/idle',headers={'X-Shop-ID':'other'}).json()==[]
    monkeypatch.setenv('APP_TOKEN','owner')
    assert client.get('/api/sandbox/idle').status_code==401


def test_checkpoint_probe_detects_unregistered_files_and_extra_processes(tmp_path):
    worker=runpy.run_path('sandbox/worker.py');probe=worker['checkpoint_probe']
    roots={key:tmp_path/key for key in ('work','tmp','proc')}
    for folder in roots.values():folder.mkdir()
    for pid in ('1','99'):(roots['proc']/pid).mkdir()
    probe.__globals__['Path']=lambda value:roots[str(value).lstrip('/')]
    fake_os=SimpleNamespace(**{key:getattr(os,key) for key in dir(os) if not key.startswith('__')});fake_os.getpid=lambda:99
    probe.__globals__['os']=fake_os
    assert probe({})['recoverable']
    (roots['work']/'unknown.bin').write_text('necessary state')
    assert 'unregistered_work_files' in probe({})['reason_codes']
    extra=roots['proc']/'5';extra.mkdir();(extra/'stat').write_text('5 (custom process) S 1 0')
    assert 'additional_processes' in probe({})['reason_codes']


@pytest.mark.skipif(os.getenv('RUN_DOCKER_SANDBOX_TESTS')!='1',reason='Actual Docker required; mocks are not isolation proof')
def test_real_docker_wait_retains_container_then_verified_idle_reclaim(task_factory):
    # This fixture deliberately does not use a simulated engine. Real adapter
    # callback data is a fixed test value, never a live TikTok request.
    create,behavior,_=task_factory;task=create();box=record(task)
    assert box['status']=='idle' and run(s.inspect(box['container_id']))['State']['Running']
    expire(box);assert run(s.recover_expired())==1
    assert run(s.inspect(box['container_id'])) is None
