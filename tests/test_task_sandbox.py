import asyncio
import json
import os
import time
import pytest

pytestmark = pytest.mark.usefixtures("independent_reviewer_model")
from app import sandbox as s,api_gateway as g,store,harness as h,model,agent_artifacts
from app.task_sandbox import task_scope,active_task
from app.tool_registry import Tool,Registry,ExecutionError
from test_sandbox import engine


@pytest.fixture(autouse=True)
def env(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'tasks.sqlite'))


def ctx(run='task',step='one',**extra):
    return {'workspace':'default','run_id':run,'step_id':step,'attempt_id':'attempt',
            'assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+120,**extra}


def run(coro):return asyncio.run(coro)


async def api(scope,value=1):
    async def perform():return {'value':value}
    return await scope.invoke('shop.shops' if scope.service=='shop' else 'tools.list',{},perform)


def test_multiple_requests_and_different_tool_scopes_share_one_task_container(engine):
    async def task():
        async with task_scope(ctx()) as root:
            with g.execution(ctx(),'ads.accounts',{}) as scope:await api(scope)
            with g.execution(ctx(step='two'),'social.analyze',{}) as scope:await api(scope,2)
            assert root.ready and not root.closed and engine[0]['container']['State']['Running']
            assert len(store.list_records('sandbox_run'))==1
            return root.key
    key=run(task())
    state,calls=engine
    assert state['container'] is None
    assert len([a for a,_ in calls if a[0]=='create'])==1
    assert len([a for a,_ in calls if a[0]=='exec'])==2
    assert len([a for a,_ in calls if a[0]=='rm'])==1
    meta=store.get(key,'sandbox_run')
    assert meta['granularity']=='task' and meta['call_count']==2 and meta['stopped_confirmed']
    executions=store.list_records('sandbox_call')
    assert len(executions)==2 and {c['step_id'] for c in executions}=={'one','two'}
    assert all(c['gateway']['status']=='completed' for c in executions)
    capabilities=[kwargs['gateway'].token for a,kwargs in calls if a[0]=='exec']
    assert len(set(capabilities))==2
    assert not any(token in json.dumps(meta)+json.dumps(executions) for token in capabilities)


def test_separate_tasks_never_reuse_container_and_no_sandbox_for_no_work(engine):
    async def task():
        async with task_scope(ctx('empty')):pass
        for key in ('first','second'):
            async with task_scope(ctx(key)):
                with g.execution(ctx(key),'social.analyze',{}) as scope:await api(scope)
    run(task())
    creates=[a for a,_ in engine[1] if a[0]=='create']
    assert len(creates)==2 and creates[0]!=creates[1]
    assert len(store.list_records('sandbox_run'))==2


def test_foreign_context_cannot_enter_existing_task(engine):
    async def task():
        async with task_scope(ctx('first')):
            with pytest.raises(s.SandboxError):
                async with task_scope(ctx('other')):pass
            with g.execution(ctx('first'),'social.analyze',{}) as scope:await api(scope)
    run(task());assert engine[0]['container'] is None


def test_failure_destroys_whole_task_and_does_not_silently_create_replacement(engine):
    async def task():
        async with task_scope(ctx()) as root:
            with g.execution(ctx(),'social.analyze',{}) as scope:
                await api(scope)
                engine[0]['behavior']='timeout'
                with pytest.raises(s.SandboxError) as error:await api(scope)
                assert error.value.observation['stopped_confirmed'] and root.closed
                engine[0]['behavior']='ok'
                with pytest.raises(s.SandboxError):await api(scope)
    run(task())
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_pause_and_resume_rebuilds_same_task_with_new_environment(engine):
    async def task():
        keys=[]
        for _ in range(2):
            async with task_scope(ctx()) as root:
                with g.execution(ctx(),'social.analyze',{}) as scope:await api(scope)
                keys.append(root.key)
            assert engine[0]['container'] is None
        return keys
    keys=run(task());assert keys[0]!=keys[1]
    assert all(item['stopped_confirmed'] for item in store.list_records('sandbox_run'))


def test_audit_write_failure_still_destroys_container(engine,monkeypatch):
    from app import task_sandbox
    async def task():
        async with task_scope(ctx()):
            with g.execution(ctx(),'social.analyze',{}) as scope:
                await api(scope)
                monkeypatch.setattr(task_sandbox,'call_audit',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('audit unavailable')))
                with pytest.raises(s.SandboxError) as failure:await api(scope)
                assert failure.value.observation['code']=='TOOL_FAILED'
                assert engine[0]['container'] is None
    run(task())


def test_safe_upstream_error_finishes_exec_then_allows_authorized_retry(engine):
    from app.shop_api import ShopAPIError
    async def task():
        async with task_scope(ctx()) as root:
            with g.execution(ctx(),'social.analyze',{}) as scope:
                async def bad():raise ShopAPIError(105002)
                with pytest.raises(ShopAPIError):await scope.invoke('tools.list',{},bad)
                assert root.ready and not root.closed
                await api(scope)
    run(task())
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1
    assert len([a for a,_ in engine[1] if a[0]=='exec'])==2


def test_unconfirmed_task_cleanup_blocks_new_container(engine):
    async def task():
        with pytest.raises(s.SandboxError,match='回收') as error:
            async with task_scope(ctx()):
                with g.execution(ctx(),'social.analyze',{}) as scope:await api(scope)
                engine[0]['refuse_stop']=True
        assert error.value.observation['external_effect']=='read_only_requests_possible'
        engine[0]['refuse_stop']=False
        async with task_scope(ctx()):
            with g.execution(ctx(),'social.analyze',{}) as scope:
                with pytest.raises(s.SandboxError,match='回收'):await api(scope)
    run(task())
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


def test_recovery_preserves_valid_task_owner_across_step_attempts(engine):
    async def task():
        c=ctx(attempt_id='owner')
        store.save({'id':'task','status':'running','lease_owner':'owner','lease_until':time.time()+120,
                    'steps':{'different':{'attempt_id':'unrelated'}}},'operation_run')
        async with task_scope(c):
            with g.execution(ctx(),'social.analyze',{}) as scope:await api(scope)
            assert await s.recover_expired()==0
            item=store.get('task','operation_run');item['lease_owner']='new';store.save(item,'operation_run')
            assert await s.recover_expired()==1
    run(task())


def test_harness_multiple_steps_share_environment_even_across_event_loops(engine,monkeypatch):
    async def handler(context,args):
        assert active_task.get() is not None
        await api(g.active.get(),args['value'])
        return {'status':'completed','data':{'value':args['value']},'summary':'read','data_verified':True,'evidence':[]}
    tool=Tool('shop.discover','test',('product',),{'type':'object','properties':{'value':{'type':'integer'}},'required':['value'],'additionalProperties':False},handler,
        execution='service_with_api_sandbox',sandbox_job='api_gateway_v1',version='3')
    monkeypatch.setattr(h,'registry',lambda:Registry([tool]))
    def message(messages,tools):
        name=tools[0]['function']['name']
        value={'decision':'accept','summary':'ok'} if name=='review_result' else {'answer':'done','source_steps':['a','b'],'limitations':[]}
        return {'tool_calls':[{'function':{'name':name,'arguments':json.dumps(value)}}]}
    monkeypatch.setattr(model,'message',message)
    steps=[h.Step(id='a',agent='product',tool='shop.discover',arguments={'value':1},goal='query',success_criteria='read'),
           h.Step(id='b',agent='product',tool='shop.discover',arguments={'value':2},depends_on=['a'],goal='query',success_criteria='read')]
    task=h.create('default','two',h.Plan(title='two',steps=steps));h.start('default',task['id'],1);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1
    assert len([a for a,_ in engine[1] if a[0]=='exec'])==2
    assert engine[0]['container'] is None and active_task.get() is None


def test_api_and_pricing_steps_use_same_task_container(engine,monkeypatch):
    from app import operation_tools
    from test_sandbox import product_setup
    async def handler(context,args):
        await api(g.active.get())
        return {'status':'completed','data':{},'summary':'read','data_verified':True,'evidence':[]}
    query=Tool('shop.discover','test',('product',),{'type':'object'},handler,
        execution='service_with_api_sandbox',sandbox_job='api_gateway_v1',version='3')
    listing=operation_tools.build_registry().tools['product.prepare_listing']
    monkeypatch.setattr(h,'registry',lambda:Registry([query,listing]))
    monkeypatch.setattr(model,'message',lambda messages,tools:{'tool_calls':[{'function':{
        'name':tools[0]['function']['name'],'arguments':json.dumps({'decision':'accept','summary':'ok'} if tools[0]['function']['name']=='review_result' else {'answer':'done','source_steps':['a','b'],'limitations':[]})}}]})
    steps=[h.Step(id='a',agent='product',tool='shop.discover',arguments={},goal='query',success_criteria='read'),
           h.Step(id='b',agent='product',tool='product.prepare_listing',arguments=product_setup(),depends_on=['a'],goal='price',success_criteria='draft')]
    task=h.create('default','mixed',h.Plan(title='mixed',steps=steps));h.start('default',task['id'],1);h.process_one()
    assert h.get(task['id'],'default')['status']=='completed'
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1
    assert {json.loads(k['input'])['job'] for a,k in engine[1] if a[0]=='exec'}=={'api_gateway_v1','pricing_v1'}


def test_repeated_file_exports_are_distinct_and_share_task_container(engine,monkeypatch,tmp_path):
    from cryptography.fernet import Fernet
    from test_sandbox import payload
    monkeypatch.setenv('SANDBOX_ARTIFACT_KEY',Fernet.generate_key().decode())
    monkeypatch.setenv('SANDBOX_ARTIFACT_DIR',str(tmp_path/'files'))
    async def task():
        async with task_scope(ctx()):
            first=await s.run_job(ctx(),'pricing_export_v1',payload())
            second=await s.run_job(ctx(step='two'),'pricing_export_v1',payload())
            assert first['file_refs']!=second['file_refs']
    run(task())
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1
    assert len(store.list_records('sandbox_file'))==2


@pytest.mark.skipif(os.getenv('RUN_DOCKER_SANDBOX_TESTS')!='1',reason='Actual Docker required; simulation is not isolation proof')
def test_real_docker_task_reuses_container_for_multiple_requests():
    async def task():
        async with task_scope(ctx()) as root:
            with g.execution(ctx(),'social.analyze',{}) as scope:
                await api(scope);first=(await s.inspect(root.name))['Id']
                await api(scope);second=(await s.inspect(root.name))['Id']
                assert first==second
            name=root.name
        assert await s.inspect(name) is None
    run(task())
