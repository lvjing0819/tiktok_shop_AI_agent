import { useState } from 'react';
import type { Run } from './types';

export function hasCodeGrant(run:Run) {
  const grant=run.code_permission;
  return grant?.approved===true && grant.actor==='owner' && grant.revision===run.revision && grant.plan_hash===run.plan_hash;
}

export default function CodeAuthorization({run,busy,onGrant}:{run:Run;busy:boolean;onGrant:(allow:boolean)=>void}) {
  const [confirmed,setConfirmed]=useState(false);
  const steps=run.plan.steps.filter(s=>s.tool==='sandbox.execute');
  if(!steps.length) return null;
  const granted=hasCodeGrant(run),editable=typeof run.plan_hash==='string' && !run.archived && ['draft','waiting_input','blocked','waiting_approval','failed','budget_exceeded'].includes(run.status);
  return <section className="approval-panel"><h3>通用代码执行授权</h3><p>{granted?'当前计划版本已单独授权。':'默认关闭：确认执行计划、文件分析授权及平台写入审批均不包含此权限。'}</p><p>涉及 {steps.length} 个代码步骤。授权允许本计划中的 Shell／Python 操作任务文件和创建子进程；仍受断网、资源及超时限制。修改计划后需重新授权。</p>{editable && !granted && <><label><input type="checkbox" checked={confirmed} disabled={busy} onChange={e=>setConfirmed(e.target.checked)}/>我已核对本计划展示的代码，同意授予本计划通用代码执行权限。</label><button type="button" disabled={busy || !confirmed} onClick={()=>{setConfirmed(false);onGrant(true);}}>授权本计划的通用代码执行</button></>}{editable && granted && <button type="button" className="secondary" disabled={busy} onClick={()=>onGrant(false)}>撤销代码执行授权</button>}</section>;
}
