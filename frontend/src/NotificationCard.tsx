import {useEffect,useRef,useState} from 'react';
import type {Api} from './types';
import SyncStatusPanel,{SyncRetryResult,type RetryReceipt} from './SyncStatusPanel';
import {formatTime} from './ui';
import {SyncCard,SyncOutcome,SyncField,RuleTitle,RuleDetails,RuleRecord,RuleReferences} from './SyncUI';

type Change={before_presence_mixed?:boolean;before_present?:boolean;after_present?:boolean;evidence_check?:{status:string;message:string};table?:string;id?:string;field:string;label:string;before:unknown;after:unknown;before_known:boolean;after_known:boolean;is_time?:boolean;policy:string;inconsistent?:boolean;children?:{field:string;label:string;before:unknown;after:unknown;is_time?:boolean}[];sources?:{label:string}[]};
type Rule={scope?:string;evidence_check?:{status:string;message:string};definition?:unknown;id:string;kind:string;label:string;summary:string;selectable:boolean;tables?:string[];fields?:string[];workspace?:string;shop_id?:string;condition?:string;action?:string;exceptions?:string;field_names?:{field:string;name:string}[]};
export type Notice={execution_message?:string;summary_status?:{pending:number;state:string;last_verified_at?:number};local_repair_available?:boolean;local_repair?:{id:string;status:string;message:string};sync_status?:any;sync_retry_result?:RetryReceipt;id:string;origin_id?:string;active:boolean;terminal?:boolean;source_kind:string;source_hash:string;created_at?:number;archived_at?:number;retry_request?:{schedule_id:string;version:string};sync_kind?:string;title:string;category:string;message:string;cause?:string;shop_id?:string;business_key?:Record<string,unknown>;run_id?:string;error_code?:string;next_action?:string;retry_status?:string;next_at?:number;last_success_at?:number;event_type?:string;requires_decision?:boolean;actions?:string[];attempts?:any[];rule_first_hit?:{hit_at:number;order_id:string};observation?:{count:number;previous_event_id?:string};grouped_comparison?:Change[];comparison?:Change[];rule_options?:Rule[];request?:any;resolution?:any;recommended_plan?:{recommendation:string;can_apply:boolean;reason:string;impact:string}};
const labels:Record<string,string>={rechecking:'查询中',ready:'待确认',applying:'执行中',verifying:'等待核验',partial:'部分完成',failed:'执行失败',applied:'已核验成功',ignored:'已忽略',needs_input:'需补充方案',interrupted:'执行中断'};
function value(v:unknown,known:boolean,isTime?:boolean,present?:boolean){if(present===false)return 'API／原记录未包含此字段';if(!known)return '未取得';if(v===null||v==='')return '未填写';if(isTime&&typeof v==='number'&&v>0)return formatTime(v);if(typeof v==='object')return '展开查看结构明细';return String(v);}

function ruleVersion(r:Rule){return JSON.stringify([r.id,r.tables,r.fields,r.workspace,r.shop_id,r.scope,r.condition,r.action,r.exceptions,r.definition]);}


export default function NotificationCard({event:e,api,onUpdated,onNavigate}:{event:Notice;api:Api;onUpdated:(result?:any)=>Promise<{event?:Notice;checked_at:number}|void>;onNavigate:(v:string,id?:string)=>void}){
 const [busy,setBusy]=useState(false),[error,setError]=useState(''),[message,setMessage]=useState(''),[note,setNote]=useState(''),[selected,setSelected]=useState<string[]>([]);
 const selectedVersions=useRef<Record<string,string>>({});
 const autoEvidenceReads=useRef(new Set<string>());
 useEffect(()=>{setSelected([]);selectedVersions.current={};setMessage('');setError('');setNote(e.request?.note||'');},[e.id,e.source_hash]);
 const versions=JSON.stringify((e.rule_options||[]).filter(r=>r.selectable).map(r=>[r.id,ruleVersion(r)]));
 useEffect(()=>{const current=Object.fromEntries(JSON.parse(versions));setSelected(ids=>ids.filter(id=>selectedVersions.current[id]===current[id]));},[versions]);
 const localNotify=useRef(onUpdated);localNotify.current=onUpdated;
 const localPending=e.source_kind==='summary_sync_alert'&&['queued','running'].includes(e.local_repair?.status||'');
 useEffect(()=>{if(!localPending)return;const timer=window.setInterval(()=>void localNotify.current().catch(()=>{}),3000);return()=>window.clearInterval(timer);},[localPending,e.id]);
 async function repairSummary(){if(busy||localPending||!e.shop_id)return;setBusy(true);setError('');try{
  const result=await api('/system/summary/retry',{shop_id:e.shop_id},'POST');setMessage(result.message);await onUpdated();
 }catch(err){setError(String(err));}finally{setBusy(false);}}
 const terminal=!e.active||e.terminal;
 const state=e.resolution||{},changes=e.grouped_comparison||e.comparison||[],rules=e.rule_options||[];
 const proposals=rules.filter(r=>r.selectable&&r.scope==='workspace'),existing=rules.filter(r=>r.kind==='existing'),reviews=rules.filter(r=>(!r.selectable||r.scope!=='workspace')&&r.kind!=='existing').map(r=>r.scope!=='workspace'?{...r,selectable:false,summary:'后台尚未加载公共规则版本，不能继续采纳店铺专属规则。',action:'先安全重载后台，再重新查询订单。'}:r);
 const legacyRuleBackend=!terminal&&rules.some(r=>r.scope!=='workspace');
 const actions=e.actions|| (e.requires_decision===false||e.event_type==='failure'?[]:e.source_kind==='order_capture'?['apply','recheck','keep','custom']:['keep','custom']);
 const pending=['rechecking','applying'].includes(state.status);
 const failed=state.status==='failed'||state.status==='partial'||state.status==='interrupted';
 const next=state.next_step||(failed?{action:state.writes_committed?'verify':'recheck',title:state.writes_committed?'先核验已提交的结果':'重新查询并生成后续方案',reason:state.writes_committed?'不重复更新已成功部分。':'本次未完成，取得最新差异后再确认。'}:null);
 const dataOutcome=state.execution_outcome?.data||(state.checks?.data_verified?'verified':state.writes_committed===true?'written_pending_check':state.writes_committed===false?'not_written':'unknown');
 const ruleOutcome=state.execution_outcome?.rules||(state.checks?.rule_loaded?'loaded':state.checks?.rule_saved?'saved_pending_check':state.writes_committed===false?'not_added':'unknown');
 const planExpired=!!state.checked_at&&Date.now()/1000-state.checked_at>600;
 const canApply=!legacyRuleBackend&&!terminal&&!busy&&!pending&&!state.writes_committed&&state.status==='ready'&&!!state.plan_id&&!planExpired&&actions.includes('apply')&&e.recommended_plan?.can_apply&&state.source_hash===e.source_hash;
 const canChoose=!legacyRuleBackend&&!terminal&&!busy&&!pending&&!state.writes_committed&&(actions.includes('recheck')||actions.includes('apply'));
 const blockedPlan=state.source_hash===e.source_hash&&state.status==='needs_input'&&!planExpired;
 const canPrepare=canChoose&&!canApply&&!blockedPlan&&actions.includes('recheck');
 const conflict=['order_capture','financial_decision','affiliate_order_decision'].includes(e.source_kind);
 const isOrder=e.source_kind==='order_capture';
 const showOrderOptions=!terminal&&conflict&&e.requires_decision!==false&&!state.writes_committed&&!(actions.includes('verify')&&!actions.includes('recheck')&&!actions.includes('apply'));
 const ruleBlockReason=legacyRuleBackend?'后台尚未加载公共规则及证据检查版本，请先安全重载服务。':busy||pending?'正在处理，请等待结果。':state.writes_committed?'本次已提交，先核验执行结果。':state.source_hash===e.source_hash&&state.status==='needs_input'?(state.reason||e.recommended_plan?.reason||'还有待核对的问题。'):planExpired?'核验已过期，可重新核验；勾选不会修改数据。':selected.length?'已勾选 '+selected.length+' 条。先核验，再确认采纳；当前未修改数据。':'可先勾选规则，再核验；勾选不会修改数据。';
 function selectRule(rule:Rule,checked:boolean){if(checked)selectedVersions.current[rule.id]=ruleVersion(rule);else delete selectedVersions.current[rule.id];setSelected(ids=>checked?[...ids,rule.id]:ids.filter(id=>id!==rule.id));}

 async function resolve(action:string,adopt=false){setBusy(true);setError('');setMessage(action==='recheck'?'正在查询最新记录…':action==='verify'?'正在核验已执行结果…':'正在执行…');try{
  const result=await api('/database/notifications/'+e.id+'/resolve',{source_hash:action==='verify'?state.source_hash:e.source_hash,action,plan_id:state.plan_id||null,adopt_rule_ids:adopt?selected:[]});
  setMessage(result.message);await onUpdated(result);return result;
 }catch(err){setError(String(err));setMessage('');}finally{setBusy(false);}}
 async function decide(action:'apply'|'ignore',adopt=false){
  if(canApply){if(action==='ignore'&&!actions.includes('ignore'))return;return resolve(action,adopt);}
  if(!canPrepare)return;
  const result=await resolve('recheck');
  if(result)setMessage(result.status==='ready'&&result.can_apply?'核验完成。请核对差异和规则范围，再次点击所选处理按钮确认。本次查询未更新订单或采纳规则。':(result.reason||result.message||'核验未通过，请查看问题说明。'));
 }

 async function request(choice:string){setBusy(true);setError('');try{const result=await api('/database/notifications/'+e.id+'/request',{source_hash:e.source_hash,choice,note:choice==='custom'?note:''});setMessage(result.message);await onUpdated(result.resolution);}catch(err){setError(String(err));}finally{setBusy(false);}}
 const evidenceNeedsRead=!legacyRuleBackend&&!terminal&&e.source_kind==='order_capture'&&!!e.business_key?.order_id&&rules.some(r=>r.kind==='evidence')&&actions.includes('recheck')&&!state.writes_committed;
 useEffect(()=>{
  if(!evidenceNeedsRead||busy||pending||(state.source_hash===e.source_hash&&state.checked_at&&Date.now()/1000-state.checked_at<600))return;
  const key=e.id+':'+e.source_hash;if(autoEvidenceReads.current.has(key))return;
  autoEvidenceReads.current.add(key);void resolve('recheck');
 },[evidenceNeedsRead,e.id,e.source_hash,state.checked_at,state.source_hash,busy,pending]);
 if(!terminal&&e.source_kind==='order_capture'&&!e.business_key?.order_id&&!state.writes_committed){
  return <SyncCard className="notification-card" title="通知信息待核查" subtitle={e.shop_id?'店铺 '+e.shop_id:''} status={<span className="status-badge amber">信息不完整</span>}>
   <SyncOutcome tone="warning" title="这条记录没有可查询的订单号"><p>无法核对具体订单及变化。请刷新通知列表；同步任务的网络失败应在“同步异常”中查看。</p></SyncOutcome>
   <button className="secondary" disabled={busy} onClick={async()=>{setBusy(true);setError('');try{await onUpdated();}catch(err){setError(String(err));}finally{setBusy(false);}}}>{busy?'正在刷新…':'刷新通知列表'}</button>
   {error&&<p className="toast error" role="alert">{error.replace(/^Error: /,'')}</p>}
  </SyncCard>;
 }
 const needs=Array.from(new Set(changes.filter(c=>c.policy!=='已批准自动更新').map(c=>c.label)));
 const missingEvidence=changes.some(c=>c.evidence_check?.status==='missing_evidence');
 const problem=e.source_kind==='order_capture'?(legacyRuleBackend?'后台版本尚未加载，暂不能完成证据核验。':missingEvidence?'所需证据尚未取得，正在等待完整订单核验；这不代表业务条件不允许。':needs.length?needs.slice(0,3).join('、')+(needs.length>3?'等字段':'')+'的变化尚未获准自动更新。':changes.length?'本次变化符合已有规则，原阻塞仍需核验。':'订单数据发生变化，需要查询确认。'):e.cause||e.message;
 return <SyncCard className={'notification-card '+(terminal?'is-history':'')} title={e.business_key?.order_id?'订单 '+String(e.business_key.order_id):e.title} subtitle={<>{e.shop_id?'店铺 '+e.shop_id:''}{e.observation&&e.observation.count>1?' · 重复发现 '+e.observation.count+' 次':''}</>} status={<span className={'status-badge '+(terminal?'green':'amber')}>{terminal?(state.status==='ignored'?'已忽略归档':'历史记录'):labels[state.status]||'待处理'}</span>}>
  {(terminal||e.source_kind!=='capture_sync_alert')&&<p><strong>{terminal?'当时问题：':'问题：'}</strong>{problem}</p>}{terminal&&e.source_kind==='capture_sync_alert'&&<p className="field-hint">这是已结束的历史告警，不代表当前仍失败；当时状态保留供查阅。</p>}
  {conflict&&(state.review||state.review_pending)&&<SyncOutcome title="审核 Agent" tone={state.review_pending||state.review?.verdict==='passed'?undefined:'warning'}><p role="status">{state.review_pending?'已提交审核，等待核验结果。':(state.review.verdict==='passed'?'审核通过 · ':'尚未通过 · ')+state.review.summary}</p></SyncOutcome>}
  {legacyRuleBackend&&<SyncOutcome tone="warning" title="后台需要加载新版"><p>公共规则及证据检查尚未加载，当前不能执行更新或采纳店铺专属规则。</p></SyncOutcome>}
  {(failed||state.warning)&&<SyncOutcome tone="warning" title={state.writes_committed?'本次执行尚未全部核验成功':'本次未执行成功'}><p>{state.message||'前次处理未完成。'}</p><p>本次订单：{{not_written:'未更新',written_pending_check:'已提交，待核验',verified:'已回读核验',unknown:'结果待确认'}[dataOutcome as string]||'待确认'} · 本次规则：{{not_added:'未新增',saved_pending_check:'已保存，待确认加载',loaded:'程序已确认加载',unknown:'结果待确认'}[ruleOutcome as string]||'待确认'}</p>{state.warning&&<p>{state.warning}</p>}{next&&<section className="notification-next-step"><h3>下一步处理方案</h3><p><strong>{next.title}</strong></p><p>{next.reason}</p>{actions.includes(next.action)&&<button disabled={busy||pending} onClick={()=>resolve(next.action)}>{next.action==='recheck'?'按建议重新查询':'按建议核验结果'}</button>}</section>}</SyncOutcome>}
  {(state.message||message)&&<SyncOutcome title={(terminal?'执行结果':'当前结果')+'：'}>{e.execution_message||(state.writes_committed?state.message:message||state.message)}<div className="notification-checks">{state.checks?.source_closed?<span>{e.execution_message?'本次为汇总刷新或服务核验，原始业务数据未修改。':'原事件已结束，本入口未修改数据。'}</span>:state.checks&&<><span>数据：{state.checks.ignored?'已保留原值':state.checks.data_verified?'已回读核验':'尚未核验'}</span><span>规则：{state.checks.rule_cancelled?(state.checks.rule_loaded===true?'已取消并确认停用':'已放弃本次规则请求'):state.checks.rule_loaded===true?'同步程序已确认加载':state.checks.rule_saved?'已保存，待程序确认加载':'未新增'}</span></>}</div>{state.auto_updated_fields?.length>0&&<div>按已有规则更新：<div className="sync-field-list">{state.auto_updated_fields.map((f:string)=><SyncField key={f} field={f} table={changes.find(c=>c.field===f)?.table||rules.find(r=>r.fields?.includes(f))?.tables?.[0]||'platform_order_headers_v1'} name={changes.find(c=>c.field===f)?.label}/>)}</div></div>}{state.checks?.rule_loaded&&<small>首次实际命中由后续同步记录，不影响本次归档。</small>}</SyncOutcome>}
  {conflict&&<SyncOutcome title="数据库 AI 助手"><p>{state.analysis?.text||(pending?'正在核对平台数据…':terminal?'当时未记录分析。':'等待分析，重新查询可生成建议。')}</p></SyncOutcome>}
  {terminal&&state.checks?.source_closed?<p>仅记录原事件结束，本入口未修改数据或规则。</p>:terminal&&<p><strong>本次影响：</strong>{state.status==='ignored'?'保留原值，忽略本次确切变化':changes.length+' 项变化已核验'}；{state.checks?.rule_cancelled?'本次新增规则已取消':state.adopted_rule_ids?.length?'新增规则：'+rules.filter(r=>state.adopted_rule_ids.includes(r.id)).map(r=>r.label).join('、'):'未新增规则'}。</p>}
  {!terminal&&!failed&&!state.writes_committed&&e.source_kind!=='capture_sync_alert'&&<><p><strong>建议：</strong>{e.recommended_plan?.recommendation||e.next_action||'核对实际证据后处理。'}</p><p className="field-hint">影响：{e.source_kind==='order_capture'?changes.length+' 项订单字段'+(proposals.length?'；可选 '+proposals.length+' 条新规则':''):e.recommended_plan?.impact||'此店铺的数据读取'}。</p></>}
  {e.error_code&&(terminal||e.source_kind!=='capture_sync_alert')&&<details className="notification-details"><summary>{terminal?'当时错误与重试记录':'错误与重试详情'}</summary><p>{terminal?'当时错误代码':'错误代码'}：{e.error_code}</p>{e.sync_kind&&<p>同步类型：{e.sync_kind}</p>}<p>{terminal?'当时调度状态：':''}{e.retry_status}</p>{e.next_at&&<p>{terminal?'当时计划尝试时间':'计划尝试时间'}：{formatTime(e.next_at)}</p>}</details>}
  {!!changes.length&&<details className="notification-details"><summary>查看数据差异（{changes.length} 项）</summary><div className="table-scroll"><table className="database-change-table"><thead><tr><th>字段 / 来源</th><th>原值</th><th>平台新值</th><th>规则</th></tr></thead><tbody>{changes.map((c,i)=><tr key={c.id||i}><td><SyncField name={c.label} field={c.field}/><small>{c.sources?.map(s=>s.label).join('、')}</small>{c.inconsistent&&<strong>新值不一致</strong>}</td><td>{c.before_presence_mixed?'原值为空（含未提供）':value(c.before,c.before_known,c.is_time,c.before_present)}</td><td>{c.children?.length?<details><summary>展开 {c.children.length} 项明细变化</summary>{c.children.map((child,j)=><div key={j}><SyncField name={child.label} field={child.field}/><p>{value(child.before,true,child.is_time)} → {value(child.after,true,child.is_time)}</p></div>)}</details>:value(c.after,c.after_known,c.is_time,c.after_present)}</td><td>{c.policy}{c.evidence_check?.status==='missing_evidence'&&<p className="field-hint">{c.evidence_check.message}</p>}</td></tr>)}</tbody></table></div></details>}
  {terminal&&state.adopted_rule_ids?.length>0&&<details className="notification-details"><summary>本次采纳的规则范围</summary><RuleReferences ids={state.adopted_rule_ids} rules={rules}/></details>}
  {!terminal&&(proposals.length>0||reviews.length>0)&&<section className="notification-proposals" aria-label="规则采纳"><h3>处理建议与公共规则</h3>{[...proposals,...reviews].map(r=><div key={r.id} className="database-rule-option"><label className="checkbox-label"><input type="checkbox" disabled={!r.selectable||!canChoose} checked={r.selectable&&selected.includes(r.id)} onChange={ev=>r.selectable&&selectRule(r,ev.target.checked)}/><strong><RuleTitle rule={r}/>{r.selectable?'以后自动更新':' · '+(r.kind==='evidence'?'尚未核验':'需要单次确认')}</strong></label>{!r.selectable&&<p className="field-hint" role="status">{r.summary} 下一步：{r.action||'重新查询完整订单后再核验。'}</p>}<RuleDetails rule={r}/></div>)}</section>}
  {!terminal&&existing.length>0&&<details className="notification-details"><summary>已有规则覆盖 {existing.length} 项，无需重复确认</summary>{existing.map(r=><RuleRecord key={r.id} rule={r}/>)}</details>}
  {e.source_kind==='capture_sync_alert'&&(terminal?<SyncRetryResult request={e.sync_retry_result}/>:<><SyncStatusPanel api={api} shopId={e.shop_id} kind={e.sync_kind==='订单'?'orders':'finance'} initial={e.sync_status} fallback={e} eventCreatedAt={e.created_at} onSucceeded={onUpdated}/>{['AUTH_REQUIRED','AUTH_EXPIRED','PERMISSION_DENIED'].includes(e.error_code||'')&&<a className="secondary" href="/shop-authorization.html">检查店铺授权</a>}</>)}
  {!terminal&&<>{showOrderOptions&&proposals.length>0&&<p className="field-hint">采纳后的规则适用于当前工作区全部国家及店铺；仅更新本订单不会新增规则。</p>}{showOrderOptions&&<p className="field-hint rule-adoption-status" role="status">{canApply?(selected.length?'已勾选 '+selected.length+' 条，确认后采纳。':'请选择本次处理方式。'):blockedPlan?ruleBlockReason:busy||pending?'正在处理，请等待结果。':canPrepare?'尚未核验。点击处理选项将先查询记录；核验后需再次确认，不会直接写入。':ruleBlockReason}</p>}<div className="database-resolution-actions">{showOrderOptions&&<>
   <button disabled={!canApply&&!canPrepare} title={!canApply&&!canPrepare?ruleBlockReason:undefined} onClick={()=>decide('apply')}>{isOrder?'仅更新这笔订单':canApply?'确认仅更新这笔记录':'查询并生成方案'}</button>
   {isOrder&&<button disabled={(!canApply&&!canPrepare)||selected.length===0} title={proposals.length===0?'本次没有可采纳的新规则':selected.length===0?'请先勾选要采纳的规则':!canApply&&!canPrepare?ruleBlockReason:undefined} onClick={()=>decide('apply',true)}>更新并采纳勾选规则</button>}
   <button className="secondary" disabled={busy||pending||!actions.includes('keep')} onClick={()=>request('keep')}>暂不处理</button>
   {isOrder&&<button className="secondary" disabled={(!canApply&&!canPrepare)||(canApply&&!actions.includes('ignore'))} title={!canApply&&!canPrepare?ruleBlockReason:undefined} onClick={()=>decide('ignore')}>确认忽略本次变化</button>}
  </>}{actions.includes('verify')&&!(failed&&next?.action==='verify')&&<button disabled={busy||pending||state.review_pending} onClick={()=>resolve('verify')}>核验执行结果</button>}{actions.includes('cancel_rule')&&<button className="secondary" disabled={busy} onClick={()=>resolve('cancel_rule')}>放弃本次规则，仅保留已核验数据</button>}{!showOrderOptions&&actions.includes('keep')&&<button className="secondary" disabled={busy||pending} onClick={()=>request('keep')}>暂不处理</button>}</div>{actions.includes('recheck')&&!(failed&&next?.action==='recheck')&&<button className="secondary database-requery" disabled={busy||pending} onClick={()=>resolve('recheck')}>{isOrder?'重新查询订单':'重新查询记录'}</button>}
   {!terminal&&e.source_kind==='summary_sync_alert'&&<section className="notification-next-step">
    {e.summary_status&&<p>待刷新 {e.summary_status.pending} 笔 · {e.summary_status.last_verified_at?'最近汇总核验 '+formatTime(e.summary_status.last_verified_at):'尚无本轮完成核验'}</p>}
    {e.local_repair_available&&<button disabled={busy||localPending} onClick={repairSummary}>{busy?'正在提交…':e.local_repair?.status==='running'?'正在检查补算…':localPending?'已排队，等待处理':'立即检查并补算'}</button>}
    {e.local_repair&&<p role="status">{e.local_repair.message}</p>}
   </section>}
   {actions.includes('custom')&&<details className="notification-details"><summary>提出其他处理方案</summary><label>我的方案<textarea value={note} maxLength={3000} onChange={ev=>setNote(ev.target.value)} placeholder="写出希望修改的数据或新增规则"/></label><button disabled={busy||!note.trim()} onClick={()=>request('custom')}>生成我的处理方案</button>{e.request&&<section id="database-request-receipt"><p>已提交：{e.request.note}</p><p>{e.request.message}</p></section>}</details>}
   {e.run_id&&<button className="secondary" onClick={()=>onNavigate('operations',e.run_id)}>查看原任务</button>}
  </>}
  {error&&<p className="toast error" role="alert">{error.replace(/^Error: /,'')}</p>}
  <details className="notification-details"><summary>处理历史（{e.attempts?.length||0} 次）</summary>{e.attempts?.length?e.attempts.map(a=><SyncOutcome className="notification-attempt" key={a.id} tone={a.status==='failed'||a.status==='partial'?'warning':'info'} title={<>{formatTime(a.created_at)} · {labels[a.status]||a.status}</>}><p>{a.message}</p>{a.adopted_rule_ids?.length>0&&<div>采纳规则：<RuleReferences ids={a.adopted_rule_ids} rules={rules}/></div>}{a.steps?.map((s:any,i:number)=><small key={i}>{formatTime(s.at)} · {labels[s.status]||s.status} · {s.message}<br/></small>)}</SyncOutcome>):<p>尚无执行记录。</p>}{e.rule_first_hit&&<p>规则首次实际命中：{formatTime(e.rule_first_hit.hit_at)} · 订单 {e.rule_first_hit.order_id}</p>}{e.observation?.previous_event_id&&<p>关联此前同类事件：{e.observation.previous_event_id}</p>}{terminal&&e.request?.note&&<p>当时登记的要求：{e.request.note}</p>}{state.verified_at&&<p>{state.checks?.source_closed?'事件结束时间':'核验完成'}：{formatTime(state.verified_at)}</p>}{state.relevant_changes?.map((c:any,i:number)=><p key={i}><SyncField name={c.label} field={c.field||'未保存字段名'}/>：{c.reason}，确认值 {String(c.confirmed??'未填写')} → 最新值 {String(c.latest??'未填写')}</p>)}</details>
 </SyncCard>;
}
