import { useState } from 'react';
import type { Api } from './types';

export default function AuditTrail({api,runId}:{api:Api;runId:string}) {
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[verification,setVerification]=useState<any>(null),[rows,setRows]=useState<any[]>([]),[cursor,setCursor]=useState(0);
  async function page(after:number) {
    const result=await api('/audit/events?run_id='+encodeURIComponent(runId)+'&after='+after+'&limit=50');setRows(result.events);setCursor(result.next_after);
  }
  async function verify() {
    setBusy(true);setError('');setRows([]);
    try {const result=await api('/audit/verify',{});setVerification(result);if(result.valid)await page(0);}
    catch(e){setError(String(e));}finally{setBusy(false);}
  }
  async function exportCheckpoint() {
    setBusy(true);setError('');
    try {
      const result=await api('/audit/checkpoint');if(!result.fully_checkpointed || !result.checkpoint)throw new Error('当前没有覆盖完整历史的签名检查点');
      const url=URL.createObjectURL(new Blob([JSON.stringify(result.checkpoint,null,2)],{type:'application/json'}));const link=document.createElement('a');link.href=url;link.download='audit-checkpoint-'+runId+'.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){setError(String(e));}finally{setBusy(false);}
  }
  return <details className="step-data"><summary>审计历史与完整性校验</summary><p className="muted">校验整个工作区的审计链，下面按本任务筛选展示。导出检查点后可独立保存，用于后续核对。迁移快照不证明迁移前的历史真实完整。</p><div className="button-group"><button type="button" disabled={busy} onClick={verify}>{busy?'正在处理…':'校验审计历史'}</button><button type="button" className="secondary" disabled={busy || !verification?.valid || !verification?.fully_checkpointed || !verification?.checkpoint} onClick={exportCheckpoint}>导出签名检查点</button></div>{error&&<p className="error" role="alert">{error}</p>}{verification && <p role="status" className={!verification.valid || !verification.fully_checkpointed?'error':'muted'}>{verification.valid?(verification.fully_checkpointed?'校验通过':'链内容校验通过，检查点尚未补齐')+' · 已核对 '+verification.seq+' 条事件':'校验失败：'+verification.code+(verification.first_bad_seq?' · 序号 '+verification.first_bad_seq:'')}</p>}{rows.length>0&&<><div className="table-scroll"><table><thead><tr><th>序号</th><th>来源</th><th>事件</th><th>状态</th></tr></thead><tbody>{rows.map(row=><tr key={row.event_id}><td>{row.seq}</td><td>{row.source_kind}</td><td>{row.payload.summary?.kind || row.payload.summary?.action || row.payload.action}</td><td>{row.payload.summary?.status || row.payload.summary?.run_status || row.payload.summary?.action || '—'}</td></tr>)}</tbody></table></div><button type="button" className="secondary" disabled={busy} onClick={async()=>{setBusy(true);try{await page(cursor);}catch(e){setError(String(e));}finally{setBusy(false);}}}>下一页审计记录</button></>}{verification?.valid&&rows.length===0&&<p className="muted">此页没有对应任务的审计事件。</p>}</details>;
}
