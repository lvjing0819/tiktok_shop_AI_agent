import {useEffect,useRef,useState} from 'react';
import type {Api} from './types';
import {formatTime} from './ui';
import {SyncOutcome} from './SyncUI';

type Progress={label?:string;completed?:number;total?:number|null;unit?:string;failed?:number;needs_review?:number;deferred?:number;statements_seen?:number};
export type RetryReceipt={id:string;status:string;requested_at?:number;started_at?:number;finished_at?:number;message?:string;failure?:{code?:string;message?:string};progress?:Progress;tracking_warning?:string};
type Status={schedule_id?:string;kind_label?:string;state:string;state_label:string;checked_at?:number;is_syncing?:boolean|null;last_success_at?:number;next_at?:number;failure?:{code?:string;message?:string;http_status?:number;upstream_code?:string|number};progress?:Progress;request?:RetryReceipt;retry_available?:boolean;retry_unavailable_reason?:string;retry_request?:{schedule_id:string;version:string}};
const pending=(r?:RetryReceipt)=>!!r&&['queued','running'].includes(r.status);
const date=(n?:number)=>n?formatTime(n):'暂无记录';
function ProgressText({progress:p}:{progress?:Progress}){
 if(!p)return null;
 return <div className="sync-progress-detail"><strong>{p.label}</strong>{p.completed!==undefined&&<p>已处理 {p.completed}{p.total!==undefined&&p.total!==null?' / '+p.total:''} {p.unit||'项'}{p.total===null?'（总数尚未确定）':''}</p>}{p.statements_seen!==undefined&&<p>已发现 {p.statements_seen} 份结算单</p>}{!!p.failed&&<p>读取失败 {p.failed} 项，尚未全部同步成功</p>}{!!p.needs_review&&<p>需确认 {p.needs_review} 项</p>}{!!p.deferred&&<p>暂未到结算条件 {p.deferred} 单</p>}</div>;
}
export function SyncRetryResult({request:r}:{request?:RetryReceipt}){
 if(!r)return null;
 const title=r.tracking_warning?'本次重试：执行结果待确认':{queued:'本次重试：已排队，尚未开始',running:'本次重试：正在同步',succeeded:'本次重试：同步成功',failed:'本次重试：失败',needs_decision:'本次重试：需要处理数据问题'}[r.status]||'本次重试：结果待确认';
 return <SyncOutcome className="sync-retry-result" tone={r.status==='failed'||r.status==='needs_decision'||!!r.tracking_warning?'warning':'info'} title={title}><p>{r.message}</p>{r.failure?.message&&<p>{r.failure.message}{r.failure.code&&<small>（{r.failure.code}）</small>}</p>}{r.tracking_warning&&<p>{r.tracking_warning}</p>}<ProgressText progress={r.progress}/><p className="field-hint">提交：{date(r.requested_at)}{r.started_at?' · 开始：'+date(r.started_at):''}{r.finished_at?' · 结束：'+date(r.finished_at):''}</p></SyncOutcome>;
}

export default function SyncStatusPanel({api,shopId,kind,initial,fallback,eventCreatedAt=0,onSucceeded}:{api:Api;shopId?:string;kind:string;initial?:Status;eventCreatedAt?:number;fallback:{last_success_at?:number;next_at?:number;cause?:string;error_code?:string};onSucceeded:()=>Promise<unknown>}){
 const [data,setData]=useState<Status|undefined>(initial),[busy,setBusy]=useState<'read'|'retry'|null>(null),[error,setError]=useState(''),[feedback,setFeedback]=useState(''),[uncertain,setUncertain]=useState(false);
 const pendingManual=useRef(false);
 const lock=useRef(false),live=useRef(true),settled=useRef(''),submittedAt=useRef(0),notify=useRef(onSucceeded);notify.current=onSucceeded;
 const path='/database-sync/progress?shop_id='+encodeURIComponent(shopId||'')+'&kind='+encodeURIComponent(kind);
 const accept=(next:Status)=>{if(!live.current)return;setData(next);setError('');if(next.request&&(next.request.requested_at||0)>=submittedAt.current)setUncertain(false);};
 async function read(manual=false){
  if(!shopId)return;
  if(lock.current){if(manual){pendingManual.current=true;setBusy('read');}return;}
  lock.current=true;if(manual)setBusy('read');
  try{const latest=await api(path);accept(latest);if(manual&&live.current){if(latest.retry_request)setUncertain(false);setFeedback('已查看最新进度。此操作不会启动同步。');await notify.current();}}
  catch(err){if(live.current){setError(/Not Found|404/.test(String(err))?'后台尚未加载新版同步进度接口，请先重载 API 服务。':'进度读取失败：'+String(err).replace(/^Error: /,''));
   // Old APIs can still expose genuine schedule timestamps. Never fake retry support.
   try{const old=await api('/database-sync/status'),row=old.schedules?.find((s:any)=>s.shop_id===shopId&&s.kind===kind);if(live.current&&row)setData({state:row.status==='running'?'unknown':!old.service_running?'offline':row.status==='blocked'?'blocked':row.next_at<=Date.now()/1000?'queued':'waiting',state_label:row.status==='running'?'后台记录为运行中，详细进度待确认':!old.service_running?'未在同步：后台同步服务未运行':row.status==='blocked'?'未在同步：等待处理数据冲突':row.next_at<=Date.now()/1000?'尚未开始：等待调度执行':'未在同步：等待下次定时同步',last_success_at:row.last_clean_at,next_at:row.next_at,failure:{code:fallback.error_code,message:fallback.cause},retry_available:false,retry_unavailable_reason:'请重新加载后端 API 和同步调度服务后再重试。',checked_at:Date.now()/1000});}catch{/* Keep the last successful read visible, marked stale. */}
  }}finally{lock.current=false;if(live.current){if(manual)setBusy(null);if(pendingManual.current){pendingManual.current=false;void read(true);}}}
 }
 useEffect(()=>{live.current=true;void read();return()=>{live.current=false;};},[api,path]);
 const receipt=data?.request&&Math.max(data.request.requested_at||0,data.request.finished_at||0)>=eventCreatedAt?data.request:undefined;
 const watch=data?.state==='running'||data?.state==='queued'||pending(receipt);
 useEffect(()=>{if(!watch||error||receipt?.tracking_warning)return;const timer=window.setInterval(()=>void read(),3000);return()=>window.clearInterval(timer);},[watch,error,receipt?.tracking_warning,api,path]);
 useEffect(()=>{const r=receipt;if(r?.status==='succeeded'&&settled.current!==r.id){settled.current=r.id;void notify.current().catch(()=>{if(live.current)setError('本次同步已成功，但通知列表未刷新；可再次查看最新进度。');});}},[receipt?.id,receipt?.status]);
 async function retry(){
  if(lock.current||!data?.retry_request||!data.retry_available||uncertain)return;
  submittedAt.current=Date.now()/1000;lock.current=true;setBusy('retry');setError('');setFeedback('正在向后台提交重试要求…');
  try{const result=await api('/database-sync/retry',data.retry_request);if(live.current)setFeedback(result.message||'重试已提交，正在等待运行回执。');accept(await api(path));}
  catch(err){if(live.current){setError('重试未确认：'+String(err).replace(/^Error: /,'')+'。请先查看最新进度，勿重复提交。');setUncertain(true);}}
  finally{lock.current=false;if(live.current)setBusy(null);}
 }
 const dueAt=data?.next_at||fallback.next_at,overdue=!!dueAt&&dueAt<=Date.now()/1000;
 const running=data?.state==='running';
 const timingLabel=running||overdue?'本轮原定时间（北京时间）':'下次同步时间（北京时间）';
 const timingNote=running?'本轮正在执行；下次同步时间在结束后确定。':overdue?(data?.state==='queued'?'已到期，排队中；实际开始时间待定。':data?.state==='offline'?'已到期，待后台服务恢复后补做。':data?.state==='blocked'?'已到期，待处理数据冲突后恢复。':'已到原定时间；实际执行情况待确认。'):'';
 const failure=data?.failure?.message||fallback.cause;
 const retryReason=uncertain?'上次提交结果尚未确认，请先查看最新进度。':data?.state==='running'?'此任务已经在同步，无需重复启动。':data?.retry_unavailable_reason||(!data?.retry_request?'后端进度接口尚未就绪，暂不能重试。':'');
 return <section className="sync-status-panel" aria-label="同步进度">
  <h3>{data?.kind_label|| (kind==='orders'?'订单及商品明细':'财务原始记录及 SKU 汇总')}同步</h3>
  <dl className="sync-status-grid"><div><dt>当前是否正在同步</dt><dd>{data?.state_label||'正在查询后台同步任务…'}{error&&<small>以上为上次已知信息，尚未取得最新进度</small>}</dd></div><div><dt>最近成功时间</dt><dd>{date(data?.last_success_at||fallback.last_success_at)}</dd></div><div><dt>最近失败原因</dt><dd>{failure||'暂无失败记录'}{(data?.failure?.code||fallback.error_code)&&<small>{data?.failure?.code||fallback.error_code}{data?.failure?.http_status?' · HTTP '+data.failure.http_status:''}{data?.failure?.upstream_code?' · 平台错误码 '+data.failure.upstream_code:''}</small>}</dd></div><div><dt>{timingLabel}</dt><dd>{date(dueAt)}{timingNote&&<small>{timingNote}</small>}</dd></div></dl>
  {(data?.state==='running'||receipt?.status==='running')&&<ProgressText progress={data?.progress}/>}
  <SyncRetryResult request={receipt}/>
  <div className="database-resolution-actions"><button className="secondary" disabled={!!busy} onClick={()=>void read(true)}>{busy==='read'?'正在查看…':'查看最新进度'}</button><button disabled={!!busy||!!error||!data?.retry_available||!data?.retry_request||uncertain} title={retryReason} onClick={()=>void retry()}>{busy==='retry'?'正在提交重试…':'立即重试同步'}</button></div>
  {retryReason&&<p className="field-hint">{retryReason}</p>}
  {watch&&!error&&!receipt?.tracking_warning&&<p className="field-hint">每 3 秒自动更新进度，直至本次执行结束。</p>}
  {data?.checked_at&&<p className="field-hint">进度读取时间：{date(data.checked_at)}（不是同步成功时间）</p>}
  {feedback&&<p className="sync-refresh-feedback" role="status">{feedback}</p>}{error&&<p className="sync-refresh-feedback error" role="alert">{error}</p>}
 </section>;
}
