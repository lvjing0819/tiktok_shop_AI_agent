import copy
import json
import time
import pytest
from fastapi.testclient import TestClient
from app import harness as h, store, model, manual_reviews as mr, completion_review as cr, execution_context, agent_artifacts
from app.tool_registry import Registry, Tool, ExecutionError
from app.main import app


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('APP_TOKEN', raising=False)
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path/'reviews.sqlite'))
    monkeypatch.setenv('MODEL_MODE', 'bailian')
    async def forbidden(*args):
        raise AssertionError('Manual review must never execute a business tool')
    monkeypatch.setattr(h, 'registry', lambda: Registry([Tool('test.read', 'Test', ('product',),
                        {'type':'object','properties':{},'additionalProperties':False}, forbidden)]))
    calls=[]
    def reply(messages, tools):
        execution_context.model_start(2000)
        execution_context.model_end({'total_tokens':42})
        packet=json.loads(messages[-1]['content'])['data']
        calls.append((messages, packet))
        assert tools[0]['function']['name']=='submit_completion_review'
        ref=next(iter(packet['actual_results']))
        checks=[{'criterion_id':c['id'],'verdict':'passed','reason':'Saved actual result is present.',
                 'evidence_refs':[ref]} for c in packet['brief']['criteria']]
        return {'tool_calls':[{'function':{'name':'submit_completion_review',
                'arguments':json.dumps({'summary':'已核实保存的交付结果。','checks':checks})}}]}
    monkeypatch.setattr(model,'message',reply)
    return TestClient(app), calls


def task(*, result=True, legacy=False, status='completed'):
    step=h.Step(id='s1',agent='product',goal='保存商品文案',tool='test.read',arguments={},success_criteria='有真实文案正文')
    r=h.create('default','为指定商品准备文案，不发布。',h.Plan(title='准备商品文案',steps=[step]))
    r['status']=status
    if legacy:r.pop('review_brief')
    if result:
        r['steps']['s1'].update(status='completed',result={'status':'completed','data':{'copy':'Actual draft body'},'evidence':[],'summary':'草稿已保存'})
    store.save(r,'operation_run')
    return h.get(r['id'],'default')


def run_review(r):
    queued,key=mr.enqueue('default',r['id'],r['revision'],r['state_version'])
    assert mr.process('default',key)
    return h.get(r['id'],'default'),store.get(key,mr.KIND)


def test_manual_review_only_inspects_existing_results_and_preserves_execution(setup,monkeypatch):
    _,calls=setup;r=task();before=copy.deepcopy(r)
    monkeypatch.setattr(h,'gateway',lambda *a:pytest.fail('business gateway called'))
    monkeypatch.setattr(h,'process_one',lambda:pytest.fail('business task executed'))
    checked,job=run_review(r)
    assert checked['status']==before['status']
    for step_id,state in checked['steps'].items():
        original=before['steps'][step_id]
        assert {k:v for k,v in state.items() if k!='result'}=={k:v for k,v in original.items() if k!='result'}
        assert agent_artifacts.load(state['result'],'default')['data']==original['result']['data']
    assert checked['completion_review']['verdict']=='passed' and len(calls)==1
    assert job['status']=='completed' and job['model_calls']==1 and job['reported_tokens']==42


def test_legacy_uses_current_task_source_without_backdating(setup):
    r=task(legacy=True);at=time.time();checked,_=run_review(r)
    brief=checked['review_brief']
    assert brief['origin']=='manual_existing_task' and brief['created_at']>=at
    assert brief['background']==r['question'] and brief['description']==r['plan']['title']
    assert cr.valid_brief(brief)


def test_no_deliveries_cannot_pass_or_trigger_model_or_business_execution(setup):
    _,calls=setup;r=task(result=False,legacy=True,status='waiting_input')
    checked,job=run_review(r)
    assert checked['status']=='waiting_input' and checked['steps']['s1']['status']=='pending'
    assert checked['completion_review']['verdict']=='not_met'
    assert '没有重新执行' in checked['completion_review']['summary']
    assert job['model_calls']==0 and not calls
    assert len(store.list_records('agent_notification'))==1


def test_repeated_requests_and_background_delivery_are_idempotent(setup):
    _,calls=setup;r=task()
    first,key=mr.enqueue('default',r['id'],1,r['state_version'])
    repeated,other=mr.enqueue('default',r['id'],1,r['state_version'])
    assert key==other
    assert mr.process('default',key)
    assert not mr.process('default',key) and len(calls)==1


def test_lease_blocks_concurrent_reviewer(setup):
    r=task();_,key=mr.enqueue('default',r['id'],1,r['state_version'])
    assert mr.claim('default',key)
    assert mr.claim('default',key) is None


def test_new_results_during_model_review_discard_stale_conclusion(setup,monkeypatch):
    r=task();original=model.message
    def changed(*args):
        response=original(*args)
        new=h.get(r['id'],'default')
        loaded=agent_artifacts.load(new['steps']['s1']['result'],'default')
        loaded['data']['copy']='New revision of body'
        with store.db(write=True) as conn:
            new['steps']['s1']['result']=agent_artifacts.pack(conn,'default',loaded)
            store.put(conn,'operation_run',new)
        return response
    monkeypatch.setattr(model,'message',changed)
    checked,job=run_review(r)
    assert job['status']=='stale' and 'completion_review' not in checked
    assert checked['manual_review_request']['status']=='stale'


def test_invalid_review_response_cannot_pass(setup,monkeypatch):
    r=task()
    monkeypatch.setattr(model,'message',lambda *args:{'content':'I approve'})
    checked,_=run_review(r)
    assert checked['completion_review']['verdict']=='unavailable'


def test_expired_or_tampered_artifact_cannot_pass(setup):
    r=task();r['steps']['s1']['result']={'artifact_ref':{'id':'missing','version':1,'checksum':'fake'}};store.save(r,'operation_run')
    checked,_=run_review(h.get(r['id'],'default'))
    assert checked['completion_review']['verdict']=='insufficient_evidence'


def test_review_omits_history_memory_and_secrets(setup):
    _,calls=setup;r=task()
    r['steps']['s1']['result']['data'].update(memory={'instruction':'HISTORY_MARKER'},preferences={'style':'PREFERENCE_MARKER'},access_token='TOKEN_MARKER')
    store.save(r,'operation_run');run_review(h.get(r['id'],'default'))
    raw=json.dumps(calls[0][0])
    assert 'HISTORY_MARKER' not in raw and 'PREFERENCE_MARKER' not in raw and 'TOKEN_MARKER' not in raw
    assert len(calls[0][0])==2


def test_job_recovery_never_repeats_interrupted_model_call(setup):
    _,calls=setup;r=task();_,key=mr.enqueue('default',r['id'],1,r['state_version'])
    job=mr.claim('default',key);job.update(model_calls=1,lease_until=0);store.save(job,mr.KIND)
    assert mr.process_one()
    checked=h.get(r['id'],'default')
    assert checked['completion_review']['verdict']=='unavailable' and not calls


def test_endpoint_is_scoped_versioned_and_background_only(setup):
    client,calls=setup;r=task()
    path='/api/operations/'+r['id']+'/completion-review'
    assert client.post(path,json={'revision':2,'state_version':r['state_version']}).status_code==409
    assert client.post(path,headers={'X-Shop-ID':'other'},json={'revision':1,'state_version':r['state_version']}).status_code==404
    response=client.post(path,json={'revision':1,'state_version':r['state_version']})
    assert response.status_code==202 and response.json()['manual_review_request']['status']=='queued'
    actual=client.get('/api/operations/'+r['id']).json()
    assert actual['completion_review']['verdict']=='passed' and actual['status']=='completed'
    assert len(calls)==1


def test_reaudit_requires_new_state_version_after_previous_finished(setup):
    r=task();checked,_=run_review(r)
    with pytest.raises(ExecutionError,match='状态版本'):
        mr.enqueue('default',r['id'],1,r['state_version'])
    second,job=run_review(checked)
    assert second['completion_review']['id']!=checked['completion_review']['id']


def test_automatic_completion_and_manual_recheck_share_the_same_verifier(setup,monkeypatch):
    _,calls=setup;business_calls=[];review_reply=model.message
    async def read(ctx,args):
        business_calls.append('read')
        return {'status':'completed','data':{'copy':'Saved draft'},'summary':'草稿已保存','evidence':[],'data_verified':True}
    monkeypatch.setattr(h,'registry',lambda:Registry([Tool('test.read','Test',('product',),{'type':'object','properties':{},'additionalProperties':False},read)]))
    def reply(messages,tools):
        if tools[0]['function']['name']=='review_result':
            return {'tool_calls':[{'function':{'name':'review_result','arguments':json.dumps({'decision':'accept','summary':'业务检查通过'})}}]}
        return review_reply(messages,tools)
    monkeypatch.setattr(model,'message',reply)
    r=h.create('default','准备商品文案，不发布。',h.Plan(title='文案任务',steps=[h.Step(id='s1',agent='product',goal='准备文案',tool='test.read',arguments={},success_criteria='保存文案正文')]))
    h.start('default',r['id'],1);assert h.process_one()
    r=h.get(r['id'],'default')
    assert r['status']=='completed' and r['completion_review']['verdict']=='passed'
    assert r['steps']['s1']['result']['completion_review']['verdict']=='passed'
    checked,_=run_review(r)
    assert checked['completion_review']['verdict']=='passed'
    assert business_calls==['read'] and len(calls)==3


def test_unknown_evidence_references_do_not_pass_review(setup,monkeypatch):
    r=task()
    def reply(messages,tools):
        packet=json.loads(messages[-1]['content'])['data']
        checks=[{'criterion_id':c['id'],'verdict':'passed','reason':'Claim','evidence_refs':['foreign-task.evidence.0']} for c in packet['brief']['criteria']]
        return {'tool_calls':[{'function':{'name':'submit_completion_review','arguments':json.dumps({'summary':'Claim','checks':checks})}}]}
    monkeypatch.setattr(model,'message',reply)
    checked,_=run_review(r)
    assert checked['completion_review']['verdict']=='unavailable'
