import {useEffect,useState} from 'react';
import type {Api} from './types';
import {formatTime} from './ui';
import defaults from '../../app/database_update_rules.json';
import checklist from '../../app/order_checks.json';
import {SyncCard,SyncOutcome,RuleRecord,SyncField,policyRules} from './SyncUI';
export default function NotificationRules({api}:{api:Api}){
 const [policy,setPolicy]=useState<typeof defaults & {registered?:boolean,loaded?:boolean}>(defaults);
 const [protocol,setProtocol]=useState(false);
 const [rules,setRules]=useState<any[]>([]),[candidates,setCandidates]=useState<any[]>([]),[selected,setSelected]=useState<string[]>([]),[message,setMessage]=useState(''),[busy,setBusy]=useState(false),[error,setError]=useState(false);
 function accept(r:any){setPolicy(r.database_update_rules||defaults);setProtocol(r.protocol==='common-evidence-v1');setRules(r.protocol==='common-evidence-v1'?(r.items||[]):[]);setCandidates(r.candidates||[]);setSelected([]);}
 async function load(){accept(await api('/database/rules'));}
 useEffect(()=>{let live=true;api('/database/rules').then(r=>{if(live)accept(r);}).catch(e=>{if(live){setError(true);setMessage(String(e));}});return()=>{live=false;};},[api]);
 const pending=candidates.filter(r=>r.status==='pending'),common=rules.find(r=>r.scope==='workspace'||r.shop_id==='ALL');
 return <section className="notification-rules"><h2>公共规则管理</h2>
 <details className="notification-details"><summary>数据库更新规则 · 联盟订单与财务汇总</summary>
 <p>{policy.version} · {policy.scope}</p>
 <p>{policy.registered?'数据库已核对':'数据库版本待核验'} · {policy.loaded?'服务已加载':'服务版本待核验'}</p>
 {policy.items.map(item=><div className="database-rule-option" key={item.name}><strong>{item.name}</strong><p><code>{item.field}</code></p><p>{item.condition}</p></div>)}
 </details><details className="notification-details"><summary>检查项与证据清单</summary>{Object.entries(checklist.checks).map(([id,c])=><div key={id} className="database-rule-option"><strong>{c.name}</strong><p>{c.evidence_description}</p></div>)}</details><p>所有国家及店铺共用一套规则。历史店铺规则仅供追溯，未确认的候选不会自动启用。</p>{message&&<SyncOutcome title={error?'操作未完成':'处理结果'} tone={error?'warning':'info'}><p>{message}</p></SyncOutcome>}{!protocol?<p role="alert">后台尚未加载公共规则版本，旧店铺规则不能作为公共规则启用。请先安全重载服务。</p>:rules.length===0?<p>公共规则尚未初始化；不会退回使用店铺专属规则。</p>:rules.map(r=><SyncCard key={r.id} title={r.fields.length?'公共自动更新规则':'公共基础规则（未新增规则）'} subtitle={<>工作区：{r.workspace} · 全部国家及店铺 · 版本：{r.revision}</>} status={<span className={'status-badge '+(r.runtime_status==='loaded'?'green':'amber')}>{r.runtime_status==='loaded'?'已确认加载':r.runtime_status==='failed'?'加载失败':'等待加载确认'}</span>}>
  {policyRules(r,r.workspace,r.shop_id).map(rule=><RuleRecord key={rule.id} rule={rule}/>)}
  <details className="notification-details"><summary>新增字段范围（{r.fields.length} 项）</summary><div className="sync-field-list">{r.fields.map((f:string)=><SyncField key={f} field={f} table={r.table}/>)}</div></details>
  <p className="field-hint">实际命中 {r.hit_count} 次</p><details className="notification-details"><summary>公共规则版本记录</summary>{r.history?.map((v:any)=><SyncOutcome key={v.version} title={<>版本 {v.revision} · {v.updated_at?formatTime(v.updated_at):'未记录时间'}</>}>{policyRules(v,r.workspace,r.shop_id).length?policyRules(v,r.workspace,r.shop_id).map(rule=><RuleRecord key={rule.id} rule={rule}/>):<p>此版本未启用新增规则。</p>}</SyncOutcome>)}</details>
  {r.fields.length>0&&<div className="database-resolution-actions"><button className="secondary" disabled={busy} onClick={async()=>{setBusy(true);setError(false);try{const v=await api('/database/rules/'+r.id+'/disable',{version:r.version});setMessage(v.message);await load();}catch(e){setError(true);setMessage(String(e));}finally{setBusy(false);}}}>停用公共新增规则</button></div>}
 </SyncCard>)}
 {pending.length>0&&<SyncCard title="待确认的公共候选规则" subtitle="从历史店铺规则整理；勾选并确认后才适用于全部国家及店铺。">
 {pending.map(r=><div key={r.id} className="database-rule-option"><label className="checkbox-label"><input type="checkbox" disabled={busy} checked={selected.includes(r.id)} onChange={e=>setSelected(ids=>e.target.checked?[...ids,r.id]:ids.filter(id=>id!==r.id))}/>采纳为公共规则</label><RuleRecord rule={r.display}/><p className="field-hint">原店铺范围：{r.origin_shops?.join('、')}；确认后的范围：全部国家及店铺。</p></div>)}
 <button disabled={busy||!selected.length||!common} onClick={async()=>{setBusy(true);setError(false);try{const r=await api('/database/rules/common-candidates/adopt',{version:common.version,candidate_ids:selected});setMessage(r.message);await load();}catch(e){setError(true);setMessage(String(e));}finally{setBusy(false);}}}>确认启用勾选的公共规则</button>
 </SyncCard>}
 </section>;
}
