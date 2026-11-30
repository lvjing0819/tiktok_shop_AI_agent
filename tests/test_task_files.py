import asyncio
import base64
import hashlib
import json
import os
import runpy
import time
from pathlib import Path
from uuid import uuid4
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from app import task_files as f, sandbox as s, store, harness as h, local_tools, leader, model, code_authorization
from app.task_sandbox import task_scope
from app.tool_registry import ExecutionError
from app.main import app
from test_sandbox import engine


@pytest.fixture(autouse=True)
def env(tmp_path,monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False);monkeypatch.delenv('APP_TOKEN',raising=False)
    monkeypatch.delenv('ADS_TOKEN_ENCRYPTION_KEY',raising=False)
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'files.sqlite'))
    monkeypatch.setenv('SANDBOX_ARTIFACT_DIR',str(tmp_path/'encrypted'))
    monkeypatch.setenv('SANDBOX_ARTIFACT_KEY',Fernet.generate_key().decode())
    return TestClient(app)


def upload(name='orders.csv',body=b'sku,quantity\na,2\nb,3\n',**kw):return f.save('default',name,body,kw.pop('allow_model',True),**kw)


def plan(file_ids=None):
    return h.create('default','分析文件',h.Plan(title='附件计算',steps=[h.Step(id='one',agent='product',goal='读取',tool='files.read',arguments={'file_id':file_ids[0] if file_ids else 'unused'},success_criteria='完成')]),file_ids=file_ids)


def code_plan(args,file_ids=None):
    items=args if isinstance(args,list) else [args]
    steps=[h.Step(id='code'+str(i+1),agent='product',goal='测试代码',tool='sandbox.execute',arguments=item,success_criteria='完成') for i,item in enumerate(items)]
    r=h.create('default','明确授权测试代码',h.Plan(title='代码测试',steps=steps),file_ids=file_ids)
    return code_authorization.set_grant('default',r['id'],r['revision'],r['state_version'],True)


def context(run,step='one',**kw):
    return {'workspace':'default','run_id':run['id'],'step_id':step,'attempt_id':'attempt','assert_current':lambda conn:None,'deadline_monotonic':time.monotonic()+120,**kw}


def blob(key):return Path(os.environ['SANDBOX_ARTIFACT_DIR'])/hashlib.sha256(b'default').hexdigest()/(key+'.bin')


def bundle(name='report.csv',raw=b'sku,total\na,2\n'):
    return {'name':name,'sha256':hashlib.sha256(raw).hexdigest(),'content_b64':base64.b64encode(raw).decode()}


def test_encrypted_text_roundtrip_and_scope(env):
    item=upload();assert f.read('default',item['id'])[1].startswith(b'sku')
    assert b'sku' not in blob(item['id']).read_bytes() and blob(item['id']).stat().st_mode&0o777==0o600
    assert env.get('/api/task-files/'+item['id']+'/download',headers={'X-Shop-Id':'other'}).status_code==404
    response=env.get('/api/task-files/'+item['id']+'/download')
    assert response.status_code==200 and response.headers['cache-control']=='no-store'
    assert response.headers['content-type']=='application/octet-stream'
    assert env.get('/api/task-files/not-a-uuid/download').status_code==422
    monkey_key=os.environ.pop('SANDBOX_ARTIFACT_KEY')
    try:
        with pytest.raises(ExecutionError):upload()
    finally:os.environ['SANDBOX_ARTIFACT_KEY']=monkey_key


@pytest.mark.parametrize('name',['../x.csv','/x.csv','.env','a/b.csv','x.html','x.xlsx','x.pdf','x..csv','x.csv\n'])
def test_reject_paths_and_active_or_unimplemented_types(name):
    with pytest.raises(ExecutionError):upload(name)
    assert not store.list_records(f.KIND)


@pytest.mark.parametrize('raw',[b'\x00',b'\xff',b'api_key=secret',b'<script>alert(1)</script>',b'-----BEGIN PRIVATE KEY-----'])
def test_reject_obvious_secrets_and_binary(raw):
    with pytest.raises(ExecutionError):upload(body=raw)


def test_known_secret_and_size_are_rejected(monkeypatch):
    monkeypatch.setenv('DASHSCOPE_API_KEY','private-model-key')
    for raw in (b'private-model-key',b'a'*(f.MAX_FILE+1)):
        with pytest.raises(ExecutionError):upload(body=raw)


def test_upload_requires_owner_and_consent_before_atomic_binding(env,monkeypatch):
    monkeypatch.setenv('APP_TOKEN','owner-token')
    assert env.post('/api/task-files',json={'name':'a.csv','content_b64':'YQ==','allow_model':True}).status_code==401
    item=upload(allow_model=False)
    with pytest.raises(ExecutionError):plan([item['id']])
    assert not store.list_records('operation_run') and not f.get('default',item['id'])['run_id']
    item=upload();r=plan([item['id']]);assert f.get('default',item['id'])['run_id']==r['id']
    with pytest.raises(ExecutionError):plan([item['id']])
    with pytest.raises(ExecutionError):f.delete('default',item['id'])
    assert len(store.list_records('operation_run'))==1


def test_input_binding_limits_and_cross_task():
    a=upload();r=plan([a['id']]);b=upload();other=plan([b['id']])
    data=f.inputs(context(r),[a['id']]);assert data[0]['name']==a['id']+'.csv'
    with pytest.raises(ExecutionError):f.inputs(context(other),[a['id']])
    with pytest.raises(ExecutionError):f.inputs(context(r),[a['id'],a['id']])
    with pytest.raises(ExecutionError):f.inputs(context(r,workspace='other'),[a['id']])


def test_output_publish_validates_entire_bundle_and_fences_before_storage():
    r=plan();ctx=context(r)
    with pytest.raises(ExecutionError):f.publish(ctx,[bundle('report.csv'),bundle('../escape.csv')],['report.csv','../escape.csv'])
    assert not store.list_records(f.KIND)
    bad=bundle();bad['sha256']='0'*64
    with pytest.raises(ExecutionError):f.publish(ctx,[bad],['report.csv'])
    def stale(conn):raise ExecutionError('stale')
    with pytest.raises(ExecutionError):f.publish({**ctx,'assert_current':stale},[bundle()],['report.csv'])
    assert not store.list_records(f.KIND)
    refs=f.publish(ctx,[bundle()],['report.csv'])
    assert refs[0]['file_id']==refs[0]['id'] and f.read('default',refs[0]['id'])[1]==b'sku,total\na,2\n'


def test_generated_files_require_current_completed_direct_dependency():
    r=plan();ctx=context(r);ref=f.publish(ctx,[bundle()],['report.csv'])[0]
    with pytest.raises(ExecutionError):f.inputs(ctx,[ref['id']])
    r['plan']['steps'].append({'id':'two','depends_on':['one']});r['steps']['one'].update(status='completed',attempt_id='attempt')
    store.save(r,'operation_run')
    assert f.inputs(context(r,'two'),[ref['id']])
    r['steps']['one']['attempt_id']='new-attempt';store.save(r,'operation_run')
    with pytest.raises(ExecutionError):f.inputs(context(r,'two'),[ref['id']])


def test_integrity_symlink_and_hardlink_rejected(tmp_path):
    a=upload();path=blob(a['id']);path.write_bytes(b'corrupt')
    with pytest.raises(ExecutionError):f.read('default',a['id'])
    path.unlink();target=tmp_path/'private';target.write_bytes(b'private');path.symlink_to(target)
    with pytest.raises(ExecutionError):f.read('default',a['id'])
    path.unlink();os.link(target,path)
    with pytest.raises(ExecutionError):f.read('default',a['id'])


def test_delete_completed_task_files_and_audit(env):
    a=upload();r=plan([a['id']]);r['status']='completed';store.save(r,'operation_run')
    assert f.delete('default',a['id'])['deleted'] and not blob(a['id']).exists()
    assert env.get('/api/task-files/'+a['id']+'/download').status_code==404
    assert {'uploaded','bound','deleted'}<={i['action'] for i in store.list_records('sandbox_file_event')}


def test_no_task_means_no_host_fallback():
    with pytest.raises(ExecutionError):asyncio.run(local_tools.execute({'workspace':'default','run_id':'missing'},{'runtime':'shell','source':'echo test','file_ids':[],'outputs':[]}))


def test_runtime_unavailable_stops_without_executing_host_code(monkeypatch,tmp_path):
    target=tmp_path/'must-not-exist'
    args={'runtime':'python','source':f'open({str(target)!r},"w").write("bad")','file_ids':[],'outputs':[]}
    r=code_plan(args);ctx=context(r,'code1')
    async def unavailable(*a,**kw):raise FileNotFoundError()
    monkeypatch.setattr(s,'command',unavailable)
    async def work():
        async with task_scope(ctx):await local_tools.execute(ctx,args)
    with pytest.raises(s.SandboxError):asyncio.run(work())
    assert not target.exists()


def test_reuse_task_container_for_read_and_execute_mocked_contract(engine,monkeypatch):
    # This verifies routing/reuse/publication, NOT actual code execution/isolation.
    state,calls=engine;original=s.command
    async def command(args,**kw):
        if args[0]=='exec':
            request=json.loads(kw['input'])
            if request['job'] in ('file_read_v1','code_execute_v1'):
                calls.append((list(args),kw))
                data={'file':{'file_id':request['data']['inputs'][0]['file_id']},'text':'sku,quantity','has_more':False} if request['job']=='file_read_v1' else {'exit_code':0,'stdout':'5','stderr':'','inputs':[],'outputs':[bundle()]}
                return 0,json.dumps({'protocol':1,'job':request['job'],'data':data,'usage':{'cpu_seconds':.01,'peak_rss_kib':8000}}).encode(),b''
        return await original(args,**kw)
    monkeypatch.setattr(s,'command',command)
    a=upload();args={'runtime':'python','source':'print(5)','file_ids':[a['id']],'outputs':['report.csv']}
    r=code_plan(args,[a['id']]);ctx=context(r,'code1')
    async def work():
        async with task_scope(ctx) as root:
            read=await local_tools.read(ctx,{'file_id':a['id']});assert read['data']['text']=='sku,quantity'
            result=await local_tools.execute(ctx,args)
            assert root.runtime_state_required and result['data']['file_refs'][0]['name']=='report.csv'
            assert 'content_b64' not in json.dumps(result)
    asyncio.run(work())
    assert len([a for a,_ in calls if a[0]=='create'])==1
    assert len([a for a,_ in calls if a[0]=='exec'])==2
    assert len([a for a,_ in calls if a[0]=='rm'])==1


def test_leader_gets_metadata_only_then_binds_files(monkeypatch):
    a=upload(body=b'NEVER_IN_PLANNING_PROMPT');monkeypatch.setenv('MODEL_MODE','bailian')
    def reply(messages,tools):
        prompt=json.dumps(messages,ensure_ascii=False)
        assert a['id'] in prompt and 'NEVER_IN_PLANNING_PROMPT' not in prompt
        spec={'title':'读取附件','steps':[{'id':'one','agent':'product','goal':'读取','tool':'files.read','arguments':{'file_id':a['id']},'bindings':{},'depends_on':[],'success_criteria':'读取完成'}]}
        return {'tool_calls':[{'function':{'name':'submit_plan','arguments':json.dumps(spec)}}]}
    monkeypatch.setattr(model,'message',reply)
    r=asyncio.run(leader.plan('default','读取附件',file_ids=[a['id']]))
    assert f.get('default',a['id'])['run_id']==r['id']


@pytest.mark.skipif(os.getenv('RUN_DOCKER_SANDBOX_TESTS')!='1',reason='Real Docker required; mocked tests do not prove code isolation')
def test_real_shell_python_files_network_and_timeout():
    a=upload()
    source='import csv\nrows=list(csv.DictReader(open("inputs/'+a['id']+'.csv")))\nprint(sum(int(r["quantity"]) for r in rows))\nopen("outputs/result.txt","w").write("5")'
    checks='import os,socket\nassert not os.path.exists("/var/run/docker.sock")\nassert not os.path.exists("/app/.env")\nassert "DASHSCOPE_API_KEY" not in os.environ\ntry: open("/proc/1/mem","rb")\nexcept PermissionError: pass\nelse: raise RuntimeError("supervisor memory leaked")\ns=socket.socket();s.settimeout(.2)\ntry: s.connect(("1.1.1.1",443))\nexcept OSError: pass\nelse: raise RuntimeError("network leaked")'
    args=[{'runtime':'python','source':source,'file_ids':[a['id']],'outputs':['result.txt']},
          {'runtime':'shell','source':'cat outputs/result.txt','file_ids':[],'outputs':[]},
          {'runtime':'python','source':checks,'file_ids':[],'outputs':[]},
          {'runtime':'python','source':'while True: pass','file_ids':[],'outputs':[]}]
    r=code_plan(args,[a['id']]);ctx=context(r,'code1')
    async def work():
        async with task_scope(ctx) as root:
            await local_tools.read(ctx,{'file_id':a['id']})
            result=await local_tools.execute(ctx,args[0]);assert result['data']['stdout']=='5\n'
            result=await local_tools.execute(context(r,'code2'),args[1]);assert result['data']['stdout']=='5' and root.calls==3
            await local_tools.execute(context(r,'code3'),args[2])
            with pytest.raises(s.SandboxError):await local_tools.execute(context(r,'code4'),args[3])
    asyncio.run(work())


def test_upload_wire_limit_and_invalid_fields(env):
    assert env.post('/api/task-files',content=b'x'*1_500_001).status_code==413
    assert env.post('/api/task-files',json={'name':'x.csv','content_b64':'YQ==','unknown':'bad'}).status_code==422
    response=env.post('/api/task-files',json={'name':'x.csv','content_b64':'YQ==','allow_model':True})
    assert response.status_code==201
    assert f.read('default',response.json()['id'])[1]==b'a'


def test_storage_quota_rolls_back_new_ciphertext():
    with store.db(write=True) as conn:
        for _ in range(128):store.put(conn,f.KIND,{'id':str(uuid4()),'state':'available','size':1},'default')
    with pytest.raises(ExecutionError):upload()
    assert not list(Path(os.environ['SANDBOX_ARTIFACT_DIR']).rglob('*.bin'))


def test_worker_read_and_input_symlink_rejection(tmp_path):
    worker=runpy.run_path('sandbox/worker.py')
    def directory(name):
        path=tmp_path/name;path.mkdir(exist_ok=True)
        return path,os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    worker['task_read'].__globals__['task_dir']=directory
    raw='列名,数量\na,2\n'.encode();row={'name':'input.csv','file_id':'file','original_name':'订单.csv','sha256':hashlib.sha256(raw).hexdigest(),'content_b64':base64.b64encode(raw).decode()}
    result=worker['task_read']({'inputs':[row],'offset':1,'max_chars':3})
    assert result['text']=='名,数' and result['has_more'] and result['trust']=='untrusted_file_data'
    path=tmp_path/'inputs'/'input.csv';path.unlink();target=tmp_path/'private';target.write_text('private');path.symlink_to(target)
    with pytest.raises(OSError):worker['task_read']({'inputs':[row],'offset':0,'max_chars':100})
    assert target.read_text()=='private'


def test_file_content_cannot_be_bound_directly_as_execution_code():
    first=h.Step(id='read',agent='product',goal='读取',tool='files.read',arguments={'file_id':'untrusted'},success_criteria='读取')
    second=h.Step(id='execute',agent='product',goal='运行',tool='sandbox.execute',arguments={'runtime':'python','file_ids':[],'outputs':[]},bindings={'source':h.Binding(step='read',path=['text'])},depends_on=['read'],success_criteria='完成')
    with pytest.raises(ExecutionError,match='不能从文件'):h.validate_plan(h.Plan(title='不可执行文件指令',steps=[first,second]))


def test_upload_consent_cannot_be_coerced(env):
    assert env.post('/api/task-files',json={'name':'x.csv','content_b64':'YQ==','allow_model':'yes'}).status_code==422


@pytest.mark.parametrize('rc,code',[(124,'TIMEOUT'),(125,'OUTPUT_LIMIT'),(126,'RESIDUAL_PROCESSES')])
def test_code_limits_return_structured_errors_and_stop_container(engine,monkeypatch,rc,code):
    original=s.command
    async def command(args,**kw):
        if args[0]=='exec' and json.loads(kw['input'])['job']=='code_execute_v1':
            assert kw['timeout']<=40
            return rc,b'',b'Task code limit or process cleanup failure'
        return await original(args,**kw)
    monkeypatch.setattr(s,'command',command)
    args={'runtime':'python','source':'print(1)','file_ids':[],'outputs':[]}
    r=code_plan(args);ctx=context(r,'code1')
    async def work():
        async with task_scope(ctx):await local_tools.execute(ctx,args)
    with pytest.raises(s.SandboxError) as failure:asyncio.run(work())
    assert failure.value.observation['code']==code and failure.value.observation['stopped_confirmed']
    assert failure.value.observation['automatic_retry'] is False and engine[0]['container'] is None


def test_saved_code_result_is_not_mistaken_for_runtime_checkpoint():
    from app.operation_tools import validate_delivery
    with pytest.raises(ExecutionError,match='临时状态'):validate_delivery('sandbox.execute',{'file_refs':[]},'default')
    a=upload();validate_delivery('files.read',{'file':{'file_id':a['id']}},'default')
    f.delete('default',a['id'])
    with pytest.raises(ExecutionError):validate_delivery('files.read',{'file':{'file_id':a['id']}},'default')
