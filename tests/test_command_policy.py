import asyncio
import copy
import json
import os
import runpy
import time
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator,ValidationError
from app import harness as h,store,sandbox as s,local_tools,task_files as files,code_authorization as auth
from app.task_sandbox import task_scope
from app.main import app
from app.tool_registry import ExecutionError
from sandbox import command_policy as policy
from test_sandbox import engine
from test_task_files import env,upload,context,code_plan

FILE='01234567-0123-0123-0123-0123456789ab'
CODE={'runtime':'python','source':'print(5)','file_ids':[],'outputs':[]}


def command_plan(file_id,command='wc',**options):
    args={'command':command,'file_id':file_id,**options}
    run=h.create('default','读取任务文件',h.Plan(title='受控命令',steps=[h.Step(id='one',agent='product',goal='统计',tool='files.command',arguments=args,success_criteria='返回统计')]),file_ids=[file_id])
    return run,args


@pytest.mark.parametrize('command',['sh','bash','python','curl','wget','rm','find','awk','sed','cat;id','/bin/cat','CAT','$(id)','cat\nsh'])
def test_interpreters_and_unknown_commands_are_not_allowlisted(command):
    with pytest.raises(ValueError):policy.validate({'command':command,'file_id':FILE})


@pytest.mark.parametrize('args',[
    {'command':'cat','file_id':FILE,'args':['/etc/passwd']},
    {'command':'head','file_id':FILE,'lines':'2; id'},
    {'command':'head','file_id':FILE,'lines':True},
    {'command':'head','file_id':FILE,'lines':0},
    {'command':'head','file_id':FILE,'lines':201},
    {'command':'cat','file_id':FILE,'lines':2},
    {'command':'wc','file_id':FILE,'count':'--files0-from=/etc/passwd'},
    {'command':'wc','file_id':FILE,'lines':1},
    {'command':'head','file_id':FILE,'count':'lines'},
    {'command':'head','file_id':FILE,'path':'/etc/passwd'},
    {'command':'cat','file_id':'../../etc/passwd'},
    {'command':'cat','file_id':FILE+';id'},
])
def test_command_specific_arguments_and_schema_both_reject_injection(args):
    with pytest.raises(ValueError):policy.validate(args)
    with pytest.raises(ValidationError):Draft202012Validator(policy.schema()).validate(args)


@pytest.mark.parametrize('args,options',[
    ({'command':'cat','file_id':FILE},[]),
    ({'command':'head','file_id':FILE,'lines':2},['-n','2']),
    ({'command':'tail','file_id':FILE},['-n','40']),
    ({'command':'wc','file_id':FILE,'count':'bytes'},['-c']),
])
def test_argv_uses_fixed_executable_and_one_server_generated_operand(args,options):
    Draft202012Validator(policy.schema()).validate(args)
    argv=policy.argv(args,FILE+'.csv')
    assert argv==['/usr/bin/'+args['command'],*options,'--','/work/task/inputs/'+FILE+'.csv']
    for name in ('/etc/passwd',FILE+'.csv/../../x',FILE+'.csv;id','--help',str(uuid4())+'.csv'):
        with pytest.raises(ValueError):policy.argv(args,name)


def test_worker_uses_same_policy_and_vector_execution_without_shell():
    worker=runpy.run_path('sandbox/worker.py');glob=worker['file_command'].__globals__;seen=[]
    glob['command_policy']=lambda:{'validate':policy.validate,'argv':policy.argv}
    glob['task_inputs']=lambda rows:[{'path':'inputs/'+FILE+'.csv'}]
    def process(argv,seconds):
        seen.append((argv,seconds));return {'exit_code':0,'stdout':'3','stderr':''}
    glob['task_process']=process
    item={'file_id':FILE,'name':FILE+'.csv','content_b64':'YQ=='}
    result=worker['file_command']({'arguments':{'command':'wc','file_id':FILE},'inputs':[item]})
    assert seen==[(['/usr/bin/wc','-l','--','/work/task/inputs/'+FILE+'.csv'],10)]
    assert result['file']=={'file_id':FILE,'path':'inputs/'+FILE+'.csv'}
    with pytest.raises(ValueError):worker['file_command']({'arguments':{'command':'sh','file_id':FILE},'inputs':[item]})
    assert len(seen)==1


def test_code_is_denied_at_start_handler_and_low_level_before_docker(engine):
    run=h.create('default','运行代码',h.Plan(title='代码',steps=[h.Step(id='one',agent='product',goal='计算',tool='sandbox.execute',arguments=CODE,success_criteria='完成')]))
    with pytest.raises(auth.CodePermissionError):h.start('default',run['id'],1,run['state_version'])
    ctx=context(run)
    async def work():
        async with task_scope(ctx) as task:
            with pytest.raises(auth.CodePermissionError):await local_tools.execute(ctx,CODE)
            with pytest.raises(auth.CodePermissionError):await task.run(ctx,'code_execute_v1',{'runtime':'python','source':'print(5)','inputs':[],'outputs':[]})
    asyncio.run(work())
    assert not engine[1] and not store.list_records('sandbox_run')


def test_grant_is_separate_from_other_approvals_revision_bound_and_revocable(env):
    run=h.create('default','代码',h.Plan(title='代码',steps=[h.Step(id='one',agent='product',goal='计算',tool='sandbox.execute',arguments=CODE,success_criteria='完成')]))
    run['approval']={'approved':True,'revision':1,'plan_hash':run['plan_hash']};store.save(run,'operation_run')
    with pytest.raises(auth.CodePermissionError):auth.require(context(run),CODE)
    path='/api/operations/'+run['id']+'/code-authorization'
    body={'revision':1,'state_version':run['state_version'],'approved':True}
    assert env.post(path,json={**body,'approved':'yes'}).status_code==422
    updated=env.post(path,json=body);assert updated.status_code==200
    granted=updated.json();assert auth.approved(granted) and granted['state_version']==run['state_version']+1
    auth.require(context(granted),CODE)
    assert env.post(path,json=body).status_code==409
    for args in ({**CODE,'source':'print(9)'},{**CODE,'runtime':'shell'},{**CODE,'file_ids':[FILE]},{**CODE,'outputs':['hidden.txt']}):
        with pytest.raises(auth.CodePermissionError):auth.require(context(granted),args)
    other=h.create('default','另一个任务',h.Plan(title='另一个任务',steps=[h.Step(id='one',agent='product',goal='计算',tool='sandbox.execute',arguments=CODE,success_criteria='完成')]))
    with pytest.raises(auth.CodePermissionError):auth.require(context(other),CODE)
    copied=copy.deepcopy(other);copied['workspace']='default';copied['code_permission']=granted['code_permission']
    assert not auth.approved(copied)
    revoked=auth.set_grant('default',run['id'],1,granted['state_version'],False)
    with pytest.raises(auth.CodePermissionError):auth.require(context(revoked),CODE)
    granted=auth.set_grant('default',run['id'],1,revoked['state_version'],True)
    revised=h.revise('default',run['id'],1,h.Plan.model_validate(run['plan']),granted['state_version'])
    assert revised['code_permission'] is None
    with pytest.raises(auth.CodePermissionError):auth.require(context(revised),CODE)
    assert {'code_authorized','code_revoked'}<={e['kind'] for e in store.list_records('agent_event')}


def test_grant_rejects_foreign_workspace_and_running_task(env,monkeypatch):
    r=code_plan(CODE);path='/api/operations/'+r['id']+'/code-authorization';body={'revision':r['revision'],'state_version':r['state_version'],'approved':False}
    assert env.post(path,json=body,headers={'X-Shop-Id':'other'}).status_code==404
    monkeypatch.setenv('APP_TOKEN','owner-only')
    assert env.post(path,json=body).status_code==401
    h.start('default',r['id'],r['revision'],r['state_version'])
    current=h.get(r['id'],'default')
    with pytest.raises(ExecutionError):auth.set_grant('default',r['id'],1,current['state_version'],False)


def test_invalid_commands_never_create_container(engine):
    a=upload();run,args=command_plan(a['id']);ctx=context(run)
    async def work():
        async with task_scope(ctx) as task:
            for bad in ({**args,'command':'sh'},{**args,'path':'/etc/passwd'}):
                with pytest.raises(ExecutionError):await local_tools.command(ctx,bad)
            with pytest.raises(s.SandboxError) as exc:await task.run(ctx,'file_command_v1',{'arguments':{'command':'sh','file_id':a['id']},'inputs':[]})
            assert exc.value.observation['code']=='COMMAND_DENIED'
    asyncio.run(work());assert not engine[1]


def test_whitelisted_commands_share_task_container_without_code_grant(engine,monkeypatch):
    state,calls=engine;original=s.command
    async def command(args,**kw):
        if args[0]=='exec' and json.loads(kw['input'])['job']=='file_command_v1':
            calls.append((args,kw));data=json.loads(kw['input'])['data'];params=data['arguments'];item=data['inputs'][0]
            result={'command':params['command'],'argv':policy.argv(params,item['name']),'file':{'file_id':item['file_id'],'path':'inputs/'+item['name']},'exit_code':0,'stdout':'3','stderr':''}
            return 0,json.dumps({'protocol':1,'job':'file_command_v1','data':result,'usage':{'cpu_seconds':.01,'peak_rss_kib':8000}}).encode(),b''
        return await original(args,**kw)
    monkeypatch.setattr(s,'command',command)
    a=upload();run,args=command_plan(a['id']);ctx=context(run)
    async def work():
        async with task_scope(ctx) as root:
            for mode in ('lines','words','bytes'):
                result=await local_tools.command(ctx,{**args,'count':mode})
                assert result['data']['stdout']=='3' and root.runtime_state_required
    asyncio.run(work())
    assert len([a for a,_ in calls if a[0]=='create'])==1 and len([a for a,_ in calls if a[0]=='exec'])==3
    assert not auth.approved(h.get(run['id'],'default'))
    audits=store.list_records('sandbox_call');assert len(audits)==3 and all(a['command_policy']==policy.VERSION for a in audits)


def test_cat_size_and_cross_task_file_scope_prechecked_without_docker(engine):
    a=upload(body=b'a'*32769);run,args=command_plan(a['id'],'cat');ctx=context(run)
    async def work():
        async with task_scope(ctx):
            with pytest.raises(ExecutionError,match='32KiB'):await local_tools.command(ctx,args)
            b=upload()
            with pytest.raises(ExecutionError):await local_tools.command(ctx,{**args,'file_id':b['id']})
    asyncio.run(work());assert not engine[1]


@pytest.mark.skipif(os.getenv('RUN_DOCKER_SANDBOX_TESTS')!='1',reason='Real Docker required; mocks do not prove actual command execution/isolation')
def test_real_readonly_command_vectors_and_container_reuse():
    a=upload();run,args=command_plan(a['id']);ctx=context(run)
    async def work():
        async with task_scope(ctx) as root:
            head=await local_tools.command(ctx,{'command':'head','file_id':a['id'],'lines':1});assert head['data']['stdout']=='sku,quantity\n'
            tail=await local_tools.command(ctx,{'command':'tail','file_id':a['id'],'lines':1});assert tail['data']['stdout']=='b,3\n'
            count=await local_tools.command(ctx,args);assert count['data']['stdout'].strip().split()[0]=='3'
            cat=await local_tools.command(ctx,{'command':'cat','file_id':a['id']});assert cat['data']['stdout']=='sku,quantity\na,2\nb,3\n'
            assert root.calls==4
    asyncio.run(work())


def test_model_cannot_self_grant_or_call_different_code_after_grant(engine):
    run=code_plan(CODE);ctx=context(run,'code1')
    poisoned=copy.deepcopy(run);poisoned['code_permission']['actor']='model'
    assert not auth.approved(poisoned)
    poisoned=copy.deepcopy(run);poisoned['plan']['steps'][0]['arguments']['source']='print(999)'
    assert not auth.approved(poisoned)
    async def work():
        async with task_scope(ctx) as task:
            with pytest.raises(auth.CodePermissionError):await local_tools.execute(ctx,{**CODE,'source':'print(9)'})
            with pytest.raises(auth.CodePermissionError):await task.run(ctx,'code_execute_v1',{'runtime':'shell','source':'id','inputs':[],'outputs':[]})
    asyncio.run(work());assert not engine[1]
