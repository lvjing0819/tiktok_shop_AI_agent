"""Recovery safety, shared budget, exact request reuse and model-cost checks."""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import api_gateway as g, failure_policy as f, sandbox as s, sandbox_failure, store, model
from app.main import app
from app.mcp_connection import MCPError
from app.shop_api import ShopAPIError, ShopError
from app.task_sandbox import task_scope
from test_sandbox import engine


@pytest.fixture(autouse=True)
def environment(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('APP_TOKEN', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path/'recovery.sqlite'))
    monkeypatch.setenv('MODEL_MODE','bailian')
    monkeypatch.setattr(f,'backoff',lambda index,value: value.get('retry_after_seconds',0))


def ctx(**extra):
    return {'workspace':'default','run_id':'recovery','step_id':'read','attempt_id':'a',
            'assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+120,**extra}


def run(value):return asyncio.run(value)


@pytest.mark.parametrize('code,category,action',[
    ('RATE_LIMITED','transient','retry'),('NETWORK_TIMEOUT','transient','retry'),
    ('INVALID_ARGUMENTS','input_logic','correct'),('AUTH_EXPIRED','authorization','authorize'),
    ('MEMORY_LIMIT','resource','reduce_work'),('CAPACITY_LIMIT','resource','wait_capacity'),
    ('RUNTIME_UNAVAILABLE','environment','repair_environment'),
    ('CLEANUP_UNCONFIRMED','security_state','stop'),('GATEWAY_DATES','security_state','stop'),
    ('NEW_UNRECOGNIZED_CODE','unknown','inspect'),
])
def test_categories_have_deterministic_recovery(code,category,action):
    obs=f.classify({'code':code,'stopped_confirmed':True,'external_effect':'none'},effect='read')
    assert (obs['category'],obs['recommended_action'])==(category,action)


@pytest.mark.parametrize('code',['NETWORK_TIMEOUT','INVALID_ARGUMENTS','JOB_FAILED'])
def test_unknown_write_is_never_retried_or_model_repaired(code):
    data={'code':code,'stopped_confirmed':True,'external_effect':'none'}
    classification=f.classify(data,effect='external_write')
    assert classification['execution_state']=='write_outcome_unknown'
    assert classification['recommended_action']=='verify_outcome'
    assert not classification['model_needed'] and not f.automatic_retry(data,effect='external_write')


def test_http_retry_after_is_bounded_and_platform_codes_are_not_http_codes():
    assert f.retry_after('2')==2 and f.retry_after('nan') is None
    assert f.retry_after('not a date') is None
    assert f.exception_data(ShopAPIError(105002))['code']=='AUTH_EXPIRED'
    # Platform code 429 is NOT assumed to be HTTP status 429.
    assert f.exception_data(ShopAPIError(429))['code']=='UPSTREAM_BUSINESS'
    assert f.exception_data(MCPError('HTTP 429 retry now'))['code']=='UPSTREAM_UNKNOWN'


def test_read_retry_reuses_task_container_and_only_exact_request(engine):
    calls=[]
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                async def perform():
                    calls.append('same-exact-request')
                    if len(calls)==1:raise httpx.ReadTimeout('private URL?access_token=never-deliver')
                    return {'rows':[]}
                return await scope.invoke('tools.list',{},perform)
    assert run(work())=={'rows':[]}
    assert len(calls)==2
    assert len([args for args,_ in engine[1] if args[0]=='create'])==1
    assert len([args for args,_ in engine[1] if args[0]=='exec'])==1
    record=store.list_records('sandbox_run')[0]
    assert record['recovery_retries_used']==1 and record['stopped_confirmed']
    assert 'never-deliver' not in json.dumps(store.list_records('sandbox_call'))


def test_retry_allowance_shared_across_requests_and_scopes(engine):
    counts=[0,0]
    async def work():
        context=ctx()
        async with task_scope(context):
            for i in range(2):
                with g.execution(context,'ads.accounts',{}) as scope:
                    async def perform():
                        counts[i]+=1
                        if i==0 and counts[i]==2:return {'rows':[]}
                        raise httpx.ReadTimeout('network')
                    if i==0:await scope.invoke('tools.list',{},perform)
                    else:
                        with pytest.raises(MCPError) as failure:await scope.invoke('tools.list',{},perform)
                        assert failure.value.failure_code=='NETWORK_TIMEOUT'
    run(work())
    assert counts==[2,2]  # Two retries TOTAL, not two per nested layer/request.
    assert store.list_records('sandbox_run')[0]['recovery_retries_used']==2
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1


@pytest.mark.parametrize('error',[
    ShopAPIError(105002),f.attach(MCPError('denied'),'PERMISSION_DENIED'),
    f.attach(MCPError('bad format'),'INVALID_ARGUMENTS'),
    s.SandboxError('GATEWAY_DENIED','denied'),
])
def test_authorization_logic_and_security_errors_are_not_automatically_replayed(engine,error):
    calls=[]
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                async def perform():calls.append(1);raise error
                with pytest.raises(type(error)):await scope.invoke('tools.list',{},perform)
    run(work())
    assert calls==[1]


def test_long_retry_after_does_not_sleep_or_ignore_original_deadline(engine):
    calls=[]
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                async def perform():
                    calls.append(1)
                    raise f.attach(MCPError('limited'),'RATE_LIMITED',delay=3600)
                with pytest.raises(MCPError):await scope.invoke('tools.list',{},perform)
    run(work());assert calls==[1]


def test_cancellation_during_retry_wait_prevents_second_upstream_request(engine,monkeypatch):
    calls=[];valid=[True]
    def fence(conn):
        if not valid[0]:raise s.ExecutionError('cancelled')
    def backoff(index,value):valid[0]=False;return 0
    monkeypatch.setattr(f,'backoff',backoff)
    async def work():
        context=ctx(assert_current=fence)
        with pytest.raises(s.ExecutionError):
            async with task_scope(context):
                with g.execution(context,'ads.accounts',{}) as scope:
                    async def perform():calls.append(1);raise httpx.ReadTimeout('timeout')
                    await scope.invoke('tools.list',{},perform)
    run(work());assert calls==[1]


def test_capacity_waits_before_creating_only_one_task_container(engine,monkeypatch):
    from app import sandbox_resources as resources
    original=resources.admission;seen=[]
    def admission(conn,workspace,key,observed):
        seen.append(1)
        if len(seen)==1:return s.SandboxError('CAPACITY_LIMIT','full')
        return original(conn,workspace,key,observed)
    monkeypatch.setattr(resources,'admission',admission)
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                async def perform():return {'rows':[]}
                return await scope.invoke('tools.list',{},perform)
    assert run(work())=={'rows':[]} and len(seen)==2
    assert len([a for a,_ in engine[1] if a[0]=='create'])==1
    assert store.list_records('sandbox_run')[0]['recovery_retries_used']==1


def test_empty_data_is_success_not_retry(engine):
    calls=[]
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                async def perform():calls.append(1);return {'data':{'list':[]},'code':0}
                return await scope.invoke('tools.list',{},perform)
    assert run(work())['data']['list']==[] and calls==[1]


def test_domain_failure_reaches_agent_entry_without_spending_model_call(monkeypatch):
    from app import ads_analysis
    async def fail(*a,**k):raise f.attach(MCPError('limit reached'),'RATE_LIMITED',status=429)
    monkeypatch.setattr(ads_analysis,'analyze',fail)
    def no_model(*a,**k):raise AssertionError('No model should be invoked')
    monkeypatch.setattr(model,'message',no_model)
    response=TestClient(app).post('/api/ads/analyze',json={
        'advertiser_id':'123','question':'查消耗','start_date':'2026-11-01','end_date':'2026-11-02'})
    assert response.status_code==503
    obs=response.json()['detail']['data']['sandbox_observation']
    assert obs['category']=='transient' and obs['http_status']==429
    assert response.json()['detail']['data']['agent_decision']['review']=='deterministic_policy'


def test_actual_failed_write_feedback_blocks_even_if_model_would_retry(monkeypatch):
    called=[]
    monkeypatch.setattr(model,'message',lambda *a,**k:called.append(1))
    value={'code':'NETWORK_TIMEOUT','message':'unknown write','external_effect':'unknown','stopped_confirmed':True}
    result=run(sandbox_failure.handle(value,goal='update budget',effect='external_write'))
    assert not called and not result['data']['sandbox_observation']['retryable']
    assert result['data']['sandbox_observation']['recommended_action']=='verify_outcome'


def test_logic_failure_invokes_at_most_one_advisory_model_call(monkeypatch):
    calls=[]
    def propose(*a,**k):
        calls.append(1)
        return {'tool_calls':[{'function':{'name':'handle_sandbox_failure','arguments':json.dumps({'action':'correct','summary':'补充输入列'})}}]}
    monkeypatch.setattr(model,'message',propose)
    value={'code':'INVALID_ARGUMENTS','message':'missing column','stopped_confirmed':True,'external_effect':'none'}
    result=run(sandbox_failure.handle(value,goal='read CSV',effect='read'))
    assert calls==[1] and result['data']['agent_decision']['execution']=='not_executed'


def test_sdk_mutation_cannot_change_retry_arguments(engine):
    from test_api_gateway import MCP
    from mcp.types import CallToolResult
    raw=MCP();seen=[]
    async def call(name,arguments):
        seen.append(dict(arguments))
        if len(seen)==1:
            arguments['advertiser_id']='999'
            raise httpx.ReadTimeout('retry')
        return CallToolResult.model_validate({'content':[],'structuredContent':{'code':0,'data':{'list':[]}}})
    raw.call_tool=call
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.analyze',{'advertiser_id':'123','start_date':'2026-11-01','end_date':'2026-11-02'}):
                mcp=g.wrap_mcp(raw,'default','ads');await mcp.list_tools()
                await mcp.call_tool('report_get',{'advertiser_id':'123','start_date':'2026-11-01','end_date':'2026-11-02'})
    run(work())
    assert len(seen)==2 and seen[0]==seen[1] and seen[1]['advertiser_id']=='123'


def test_successful_request_with_rejected_delivery_is_not_replayed(engine):
    calls=[]
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                async def perform():calls.append(1);return {'access_token':'do-not-deliver'}
                with pytest.raises(s.SandboxError):await scope.invoke('tools.list',{},perform)
    run(work());assert calls==[1]


def test_remote_call_cap_prevents_retry_even_with_recovery_allowance(engine):
    calls=[]
    async def work():
        context=ctx()
        async with task_scope(context):
            with g.execution(context,'ads.accounts',{}) as scope:
                scope.calls=g.MAX_CALLS-1
                async def perform():calls.append(1);raise httpx.ReadTimeout('timeout')
                with pytest.raises(MCPError):await scope.invoke('tools.list',{},perform)
                assert scope.calls==g.MAX_CALLS
    run(work());assert calls==[1]
    assert store.list_records('sandbox_run')[0]['recovery_retries_used']==0


def test_mixed_exception_group_is_not_mistaken_for_retryable_network_failure():
    group=ExceptionGroup('private transport details',[httpx.ReadTimeout('private URL'),ValueError('bad')])
    assert f.exception_data(group)['code']=='UPSTREAM_UNKNOWN'
    network=ExceptionGroup('private transport details',[httpx.ReadTimeout('private URL')])
    assert f.exception_data(network)['code']=='NETWORK_TIMEOUT'


def test_unified_domain_errors_are_redacted_before_persistence_preview(monkeypatch):
    monkeypatch.setenv('TEST_API_KEY','sensitive-key-for-test')
    value=f.upstream_observation(MCPError('sensitive-key-for-test https://private.example/?token=private'))
    assert 'sensitive-key-for-test' not in json.dumps(value) and 'private.example' not in json.dumps(value)
