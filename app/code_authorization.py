"""Owner grants for arbitrary task code, independent of file/model/write consent."""
import time
from app import store
from app.tool_registry import ExecutionError


class CodePermissionError(ExecutionError):
    pass


def approved(run):
    from app.harness import digest
    grant=run.get('code_permission') or {}
    if not isinstance(grant,dict):return False
    return (grant.get('approved') is True and grant.get('actor')=='owner' and grant.get('run_id')==run['id'] and grant.get('workspace')==run.get('workspace') and grant.get('revision')==run['revision']
            and grant.get('plan_hash')==run['plan_hash']==digest(run['plan']))


def require_run(run):
    if not approved(run):raise CodePermissionError('通用Shell/Python默认关闭，请在任务详情单独授权当前计划版本；确认计划或平台写入审批不能替代此授权')


def set_grant(workspace,key,revision,state_version,allow):
    from app import harness as h,agent_state
    if type(allow) is not bool:raise ExecutionError('授权必须明确为真或假')
    with store.db(write=True) as conn:
        run=h.lock(conn,key,workspace)
        from app.sandbox_idle import guard
        guard(conn,run)
        agent_state.check_edit(run,state_version)
        if run['revision']!=revision:raise ExecutionError('任务版本已变化，请刷新后授权')
        if run['status'] not in ('draft','waiting_input','blocked','waiting_approval','failed','budget_exceeded'):
            raise ExecutionError('只允许为尚未执行或已等待的任务变更代码授权')
        steps=[s['id'] for s in run['plan']['steps'] if s['tool']=='sandbox.execute']
        if not steps:raise ExecutionError('此计划没有通用代码步骤，无需授予代码权限')
        run['code_permission']={'approved':allow,'run_id':run['id'],'workspace':workspace,'revision':revision,'plan_hash':run['plan_hash'],'at':time.time(),'actor':'owner','steps':steps}
        h.timeline(run,'code_authorized' if allow else 'code_revoked',revision=revision,steps=steps,actor='owner')
        agent_state.save(conn,run,workspace)
        return run


def require(ctx,args,conn=None):
    if conn is None:
        with store.db(write=True) as opened:return require(ctx,args,opened)
    if ctx.get('assert_current'):ctx['assert_current'](conn)
    from app import harness as h
    run=h.lock(conn,ctx['run_id'],ctx['workspace']);require_run(run)
    step=next((s for s in run['plan']['steps'] if s['id']==ctx['step_id']),None)
    if not step or step['id'] not in (run.get('code_permission') or {}).get('steps',[]) or step['tool']!='sandbox.execute' or step['agent'] not in ('product','content','ads'):
        raise CodePermissionError('当前步骤没有通用代码执行权限')
    expected=h.resolve(h.Step.model_validate(step),run)
    if args!=expected:raise CodePermissionError('待执行代码或参数与已授权计划不符，请修订计划重新授权')
    return run
