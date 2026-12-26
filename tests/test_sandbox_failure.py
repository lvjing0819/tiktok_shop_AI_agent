import asyncio
import json
import time
import pytest

pytestmark = pytest.mark.usefixtures("independent_reviewer_model")
from fastapi.testclient import TestClient
from app import sandbox as s, sandbox_failure as f, model, harness as h, store, conversation
from app.main import app
from app.task_sandbox import task_scope
from test_sandbox import engine, payload


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('APP_TOKEN', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path/'failures.sqlite'))
    monkeypatch.setenv('MODEL_MODE', 'bailian')


def run(coro): return asyncio.run(coro)


def proposer(monkeypatch, action='ask', extra=None):
    seen = []
    def message(messages, functions):
        seen.append(messages)
        body = {'action': action, 'summary': '检查输入后请求确认。', **(extra or {})}
        return {'tool_calls': [{'function': {'name': 'handle_sandbox_failure', 'arguments': json.dumps(body)}}]}
    monkeypatch.setattr(model, 'message', message)
    return seen


@pytest.mark.parametrize('code', ['JOB_FAILED', 'STATE_UNKNOWN', 'MEMORY_LIMIT', 'INVALID_OUTPUT',
                                  'RUNTIME_UNAVAILABLE', 'CLEANUP_UNCONFIRMED', 'GATEWAY_DENIED', 'TIMEOUT'])
def test_every_error_returns_observation_but_only_logic_calls_model(monkeypatch, code):
    seen = proposer(monkeypatch)
    async def fail(*a, **kw): raise s.SandboxError(code, '执行异常', stopped=code!='CLEANUP_UNCONFIRMED')
    monkeypatch.setattr(h, 'gateway', fail)
    step = h.Step(id='price', agent='product', goal='定价', tool='product.prepare_listing', arguments={}, success_criteria='草案')
    result = run(h.run_role(None, step, {}))
    value = result['data']['sandbox_observation']
    assert bool(seen) is (code in ('JOB_FAILED','INVALID_OUTPUT'))
    if seen:assert json.loads(seen[0][1]['content'])['observation']==value
    assert value['code']==code and value['untrusted_data'] and not value['automatic_retry']
    assert result['data']['agent_decision']['execution']=='not_executed'
    assert not store.list_records('listing_draft')


@pytest.mark.parametrize('code,stopped,external,effect', [
    ('JOB_FAILED', False, 'none', 'read'), ('JOB_FAILED', True, 'unknown', 'read'),
    ('JOB_FAILED', True, 'read_only_requests_possible', 'read'),
    ('JOB_FAILED', True, 'none', 'external_write'), ('POLICY_MISMATCH', True, 'none', 'draft'),
    ('MEMORY_LIMIT', True, 'none', 'draft'), ('GATEWAY_DENIED', True, 'none', 'read'),
])
def test_model_cannot_authorize_retry_across_boundaries(monkeypatch, code, stopped, external, effect):
    proposer(monkeypatch, 'retry')
    value=s.SandboxError(code, 'failed', stopped=stopped).observation
    value['external_effect']=external
    result=run(f.handle(value, goal='query', effect=effect))
    assert not result['data']['sandbox_observation']['retryable']
    decision=result['data']['agent_decision']
    assert decision['action']=='ask'
    assert decision['review']==('rejected_by_policy' if result['data']['sandbox_observation']['model_needed'] else 'deterministic_policy')


@pytest.mark.parametrize('action', ['retry','correct'])
def test_safe_local_proposal_waits_for_confirmation_and_does_not_execute(monkeypatch, action):
    proposer(monkeypatch, action)
    result=run(f.handle(s.SandboxError('JOB_FAILED','failed',stopped=True).observation,goal='定价',effect='draft'))
    assert result['status']=='waiting_input'
    assert result['data']['agent_decision']['action']==action
    assert result['data']['agent_decision']['execution']=='not_executed'
    assert result['data']['sandbox_observation']['requires_confirmation']


@pytest.mark.parametrize('response', ['unavailable','malformed','extra_fields','wrong_function'])
def test_invalid_or_unavailable_model_keeps_original_failure(monkeypatch,response):
    def decide(*a):
        if response=='unavailable':raise model.ModelError('failed')
        if response=='malformed':return {'content':'Retry immediately'}
        return {'tool_calls':[{'function':{'name':'other' if response=='wrong_function' else 'handle_sandbox_failure',
            'arguments':json.dumps({'action':'retry','summary':'run','arguments':{'budget':999}} if response=='extra_fields' else {'action':'ask','summary':'run'})}}]}
    monkeypatch.setattr(model,'message',decide)
    result=run(f.handle(s.SandboxError('JOB_FAILED','original',stopped=True).observation,goal='query',effect='read'))
    assert result['data']['sandbox_observation']['code']=='JOB_FAILED'
    assert result['data']['agent_decision']['action']=='ask'
    assert result['data']['agent_decision']['review']=='model_unavailable'


def test_secrets_in_errors_goals_and_model_proposals_are_redacted(monkeypatch):
    secret='known-provider-secret-123456'
    transient='transient-capability-123456'
    monkeypatch.setenv('DASHSCOPE_API_KEY',secret)
    raw=f'{secret} capability={transient} access_token=unknown-token Authorization: Bearer abcdefghi https://example.com/?code=xxx user@example.com'
    cleaned=f.safe_text(raw,sensitive=(transient,))
    assert all(v not in cleaned for v in (secret,transient,'unknown-token','abcdefghi','example.com','user@example.com'))
    seen=proposer(monkeypatch,extra={'summary':secret})
    value=s.SandboxError('JOB_FAILED',raw,stopped=True,diagnostic=f.diagnostics(2,raw.encode(),sensitive=(transient,))).observation
    result=run(f.handle(value,goal=secret,effect='read'))
    assert secret not in json.dumps(seen)+json.dumps(result)
    assert transient not in json.dumps(seen)+json.dumps(result)
    assert len(f.safe_text('x'*10000))<1650


def test_docker_exit_convention_is_not_reported_as_proven_oom():
    diag=f.diagnostics(137,b'killed')
    assert diag['signal']==9 and diag['signal_source']=='exit_code_convention'
    assert not diag['oom_killed'] and diag['container_exit_code'] is None


@pytest.mark.parametrize('oom', [False,True])
def test_task_process_failure_preserves_diagnostics_after_cleanup(engine,monkeypatch,oom):
    original=s.command
    async def command(args,**kwargs):
        if args[0]=='exec':
            if oom:
                engine[0]['container']['State'].update(Running=False,OOMKilled=True,ExitCode=137)
            return (137 if oom else 2),b'',b'FileNotFoundError: pricing input missing'
        return await original(args,**kwargs)
    monkeypatch.setattr(s,'command',command)
    ctx={'workspace':'default','run_id':'failed-task','step_id':'price','attempt_id':'one',
         'assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+120}
    async def execute():
        with pytest.raises(s.SandboxError) as failure:
            async with task_scope(ctx):
                await s.run_job(ctx,'pricing_v1',payload())
        return failure.value.observation
    value=run(execute())
    assert value['code']==('MEMORY_LIMIT' if oom else 'JOB_FAILED')
    assert value['stopped_confirmed'] and engine[0]['container'] is None
    assert value['diagnostics']['exit_code']==(137 if oom else 2)
    assert value['diagnostics']['oom_killed'] is oom
    assert 'FileNotFoundError' in value['diagnostics']['stderr_summary']
    calls=store.list_records('sandbox_call')
    assert calls[0]['observation']['diagnostics']==value['diagnostics']


def test_conversation_failure_enters_model_context_and_remains_unverified(monkeypatch):
    seen=proposer(monkeypatch)
    async def fail(*a,**k):raise s.SandboxError('JOB_FAILED','failed',stopped=True)
    monkeypatch.setattr(conversation,'dispatch',fail)
    result=run(conversation.route('session','default','查广告',[],{'query_context':{'last_domain':'ads'}}))
    assert seen and result['run']['status']=='needs_input'
    assert result['run']['sandbox_observation']['code']=='JOB_FAILED'
    assert not result['run']['data_verified'] and result['run']['evidence']==[]
    assert result['query_context']=={'last_domain':'ads'}


def test_conversation_api_persists_failure_without_fabricated_evidence(monkeypatch):
    seen=proposer(monkeypatch)
    async def fail(*a,**k):raise s.SandboxError('STATE_UNKNOWN','容器停止',stopped=True)
    monkeypatch.setattr(conversation,'dispatch',fail)
    client=TestClient(app)
    sid=client.post('/api/sessions',json={}).json()['id']
    response=client.post(f'/api/sessions/{sid}/messages',json={'content':'查询广告'})
    assert response.status_code==200 and not seen
    last=response.json()['last_run']
    record=store.get(last['id'],'conversation_run')
    assert record['status']=='blocked' and not record['data_verified']
    assert record['sandbox_observation']['code']=='STATE_UNKNOWN' and record['evidence']==[]
    assert record['agent_decision']['execution']=='not_executed'


def test_cleanup_failure_preserves_original_error_and_prevents_retry(engine,monkeypatch):
    original=s.command
    async def command(args,**kwargs):
        if args[0]=='exec':
            engine[0]['refuse_stop']=True
            return 2,b'',b'Input missing'
        return await original(args,**kwargs)
    monkeypatch.setattr(s,'command',command)
    ctx={'workspace':'default','run_id':'cleanup','step_id':'price','attempt_id':'one',
         'assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+120}
    async def execute():
        with pytest.raises(s.SandboxError) as failure:
            async with task_scope(ctx):
                try:await s.run_job(ctx,'pricing_v1',payload())
                except s.SandboxError as exc:
                    # Inspect the original failure before the outer context retries cleanup.
                    assert exc.observation['cause_code']=='JOB_FAILED'
                    assert exc.observation['diagnostics']['exit_code']==2
                    value=f.observation(exc.observation,effect='draft')
                    assert not value['retryable'] and not value['stopped_confirmed']
                    raise
        return failure.value
    assert run(execute()).observation['code']=='CLEANUP_UNCONFIRMED'


def test_final_cleanup_failure_also_reaches_agent_without_rewriting_delivery(engine,monkeypatch):
    from app.tool_registry import Tool,Registry
    async def handler(ctx,args):
        data=await s.run_job(ctx,'pricing_v1',payload())
        engine[0]['refuse_stop']=True
        return {'status':'completed','data':data,'summary':'calculated','data_verified':True,'evidence':[]}
    tool=Tool('test.price','test',('product',),{'type':'object'},handler)
    monkeypatch.setattr(h,'registry',lambda:Registry([tool]))
    seen=[]
    def decide(messages,tools):
        name=tools[0]['function']['name']
        if name=='handle_sandbox_failure':
            seen.append(messages)
            value={'action':'retry','summary':'retry'}
        else:value={'decision':'accept','summary':'calculated'}
        return {'tool_calls':[{'function':{'name':name,'arguments':json.dumps(value)}}]}
    monkeypatch.setattr(model,'message',decide)
    task=h.create('default','price',h.Plan(title='price',steps=[
        h.Step(id='a',agent='product',tool='test.price',arguments={},goal='price',success_criteria='draft')]))
    h.start('default',task['id'],1)
    h.process_one()
    current=h.get(task['id'],'default')
    assert not seen and current['status']=='completed' and current['sandbox_attention']
    assert current['sandbox_failure']['sandbox_observation']['code']=='CLEANUP_UNCONFIRMED'
    assert current['sandbox_failure']['agent_decision']['review']=='deterministic_policy'
    assert len([a for a,_ in engine[1] if a[0]=='exec'])==1


@pytest.mark.parametrize('service,path,body', [
    ('ads','/api/ads/analyze',{'advertiser_id':'123','question':'查询','start_date':'2026-11-01','end_date':'2026-11-02'}),
    ('social','/api/social/query',{'question':'查询'}),
])
def test_direct_specialist_failure_has_structured_response(monkeypatch,service,path,body):
    from app import ads_analysis,social_agent
    seen=proposer(monkeypatch)
    async def fail(*a,**k):raise s.SandboxError('RUNTIME_UNAVAILABLE','Docker不可用',stopped=True)
    monkeypatch.setattr(ads_analysis if service=='ads' else social_agent,'analyze' if service=='ads' else 'query',fail)
    response=TestClient(app).post(path,json=body)
    assert response.status_code==503
    assert not seen and response.json()['detail']['data']['sandbox_observation']['code']=='RUNTIME_UNAVAILABLE'
