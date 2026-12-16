import {useEffect,useRef,useState} from 'react';
import type {Api} from './types';
import {Icon,RichText,formatTime} from './ui';
import NotificationCard,{type Notice} from './NotificationCard';
import NotificationRules from './NotificationRules';
import {SyncFieldProvider} from './SyncUI';

type Column={name:string;description:string;type:string;primary_key:boolean;nullable:boolean;source_path?:string;contributory?:boolean};
type Table={name:string;label:string;description:string;category:string;row_count:number|null;updated_at:number|null;column_count:number;primary_key:string[];columns:Column[];scope:string};
type Event=Notice;
export default function DatabasePanel({api,view,onNavigate}:{api:Api;view:'database'|'notifications';onNavigate:(view:string,run?:string)=>void}) {
 const [apiFields,setApiFields]=useState<any[]>([]);
 const [tables,setTables]=useState<Table[]>([]),[events,setEvents]=useState<Event[]>([]),[time,setTime]=useState(0),[loading,setLoading]=useState(true),[error,setError]=useState('');
 const [category,setCategory]=useState('all'),[search,setSearch]=useState(''),[context,setContext]=useState(''),[assistant,setAssistant]=useState(false),[question,setQuestion]=useState(''),[answer,setAnswer]=useState(''),[busy,setBusy]=useState(false);
 const [noticeType,setNoticeType]=useState('all'),[noticeSearch,setNoticeSearch]=useState('');
 const inboxRef=useRef<HTMLDivElement>(null),detailRef=useRef<HTMLDivElement>(null);
 const [eventCategory,setEventCategory]=useState('all'),[history,setHistory]=useState(false),[selected,setSelected]=useState(''),[showRules,setShowRules]=useState(false);
 async function load(){setError('');setLoading(true);try{
  if(view==='database'){const data=await api('/database/catalog');setTables(data.tables);setApiFields(data.api_fields||[]);setTime(data.retrieved_at);}
  else{const data=await api('/database/notifications');receiveNotifications(data,current?.active?current.id:undefined,current?.resolution?.plan_id);}
 }catch(e){setError(String(e));}finally{setLoading(false);}}
 useEffect(()=>{let live=true;setLoading(true);setError('');const path=view==='database'?'/database/catalog':'/database/notifications';api(path).then(data=>{if(!live)return;if(view==='database'){setTables(data.tables);setApiFields(data.api_fields||[]);}else setEvents(data.items);setTime(data.retrieved_at);}).catch(e=>{if(live)setError(String(e));}).finally(()=>{if(live)setLoading(false);});return()=>{live=false;};},[api,view]);
 const shown=tables.filter(t=>(category==='all'||t.category===category)&&(`${t.name} ${t.label} ${t.description}`).toLowerCase().includes(search.toLowerCase()));
 const paneEvents=events.filter(e=>(history?!e.active:e.active)&&(eventCategory==='all'||e.category===eventCategory));
 const notices=paneEvents.filter(e=>(noticeType==='all'||e.source_kind===noticeType)&&JSON.stringify([e.title,e.message,e.cause,e.shop_id,e.business_key,e.error_code,e.comparison?.map(c=>[c.field,c.label])]).toLowerCase().includes(noticeSearch.toLowerCase()));
 const current=notices.find(e=>e.id===selected)||notices[0];
 const focused=useRef<Event|undefined>(undefined);focused.current=current;
 function receiveNotifications(data:any,origin?:string,plan?:string){
  setEvents(data.items);setTime(data.retrieved_at);
  // The read can complete verification and archive before the action response says verified.
  // Follow the actual archive for this exact plan, never a previous recurrence or another card.
  if(origin&&plan&&focused.current?.active&&focused.current.id===origin){
   const archived=data.items.find((e:Notice)=>!e.active&&e.origin_id===origin&&e.resolution?.plan_id===plan);
   if(archived){setHistory(true);setSelected(archived.id);}
  }
 }
 const processing=events.some(e=>['rechecking','applying','verifying','partial'].includes(e.resolution?.status||''));
 useEffect(()=>{if(view!=='notifications'||!processing)return;let live=true;const origin=current?.active?current.id:undefined,plan=current?.resolution?.plan_id;
  const timer=setInterval(()=>{api('/database/notifications').then(data=>{if(live)receiveNotifications(data,origin,plan);}).catch(()=>{});},2000);
  return()=>{live=false;clearInterval(timer);};
 },[api,view,processing,current?.id,current?.active,current?.resolution?.plan_id]);
 useEffect(()=>{const node=inboxRef.current;if(!node)return;const fit=()=>node.style.setProperty('--inbox-height',Math.max(300,window.innerHeight-Math.max(0,node.getBoundingClientRect().top)-20)+'px');fit();window.addEventListener('resize',fit);return()=>window.removeEventListener('resize',fit);},[view,loading,showRules,history,current?.id]);
 useEffect(()=>{if(detailRef.current)detailRef.current.scrollTop=0;},[current?.id]);
 const selectedTable=tables.find(t=>t.name===context);
 async function updateNotice(result?:any){
  const source=current,origin=source?.id,plan=result?.plan_id||source?.resolution?.plan_id;
  const data=await api('/database/notifications');receiveNotifications(data,origin,plan);
  const active=data.items.find((e:Notice)=>e.id===origin&&e.active);
  const archived=!active?data.items.filter((e:Notice)=>!e.active&&e.origin_id===origin&&(plan?e.resolution?.plan_id===plan:(e.archived_at||0)>=(source?.created_at||0))).sort((a:Notice,b:Notice)=>(b.archived_at||0)-(a.archived_at||0))[0]:undefined;
  // A sync-status refresh has no order plan. Follow its actual closed alert, not a different event.
  if(!result&&source?.source_kind==='capture_sync_alert'&&archived&&focused.current?.id===origin){setHistory(true);setSelected(archived.id);}
  return {event:active||archived,checked_at:data.retrieved_at||Date.now()/1000};
 }
 async function analyze(e:React.FormEvent){e.preventDefault();if(!question.trim())return;setBusy(true);setError('');setAnswer('');try{const data=await api('/database/analyze',{question,table:context||null});setAnswer(data.answer);}catch(e){setError(String(e));}finally{setBusy(false);}}
 return <SyncFieldProvider api={api}><section className="database-console">
  <div className="page-heading"><div><div className="eyebrow">{view==='database'?'DATABASE CATALOG':'NOTIFICATION CENTER'}</div><h1>{view==='database'?'数据库':'通知中心'}</h1><p>{view==='database'?'查看真实表结构、字段用途和当前工作区的数据规模。':'集中查看数据同步问题和任务审核结果。'}</p></div><button className="secondary" disabled={loading} onClick={load}><Icon name="refresh" size={15}/>刷新</button></div>
  {error&&<p className="toast error" role="alert">{error.replace(/^Error: /,'')}</p>}
  {view==='database'?<>
   <div className="database-view-tabs"><button className={!assistant?'active':''} onClick={()=>setAssistant(false)}>数据库目录</button><button className={assistant?'active':''} onClick={()=>setAssistant(true)}>数据 AI 助手</button><button onClick={()=>onNavigate('notifications')}>查看同步与审核通知<Icon name="arrow" size={13}/></button></div>
   {!assistant?<>
    <div className="database-overview"><span><strong>{tables.length}</strong> 张实际数据表</span><span>统计范围：当前工作区</span><span>读取于 {time?formatTime(time):'—'}</span></div>
    <div className="database-toolbar"><div className="database-filters">{[['all','全部'],['orders','订单'],['finance','财务'],['inventory','商品与库存'],['system','系统']].map(([key,label])=><button className={category===key?'active':''} onClick={()=>setCategory(key)} key={key}>{label}</button>)}</div><input aria-label="搜索数据表" placeholder="搜索表名或用途" value={search} onChange={e=>setSearch(e.target.value)}/></div>
    {loading?<p role="status">正在读取数据库目录…</p>:<div className="database-table-list">{shown.map(t=><details className="database-table" key={t.name}>
     <summary><div><strong>{t.label}</strong><p>{t.description}</p><code>{t.name}</code></div><div className="database-table-count">{t.row_count===null?'未统计':t.row_count.toLocaleString()}<small>{t.row_count===null?'仅展示结构':'条记录'}</small></div><div className="database-table-updated">{t.updated_at?formatTime(t.updated_at):'暂无更新时间'}<small>本地记录时间</small></div></summary>
     <div className="database-fields"><div className="panel-heading"><h2>数据库表头 · 共 {t.column_count} 个</h2><button className="secondary" onClick={()=>{setContext(t.name);setQuestion('解释这张表的用途、唯一键及与其他表的关联。');setAssistant(true);setAnswer('');}}>让 AI 分析</button></div><p className="field-hint">实际主键：{t.primary_key.join(' ＋ ')||'未定义主键'}</p><div className="table-scroll"><table><thead><tr><th>字段（中文 / 原始名）</th><th>类型</th><th>标识</th></tr></thead><tbody>{t.columns.map(c=><tr key={c.name}><td>{c.description}<small><code>{c.name}</code></small>{c.source_path&&<small>API 来源：<code style={{whiteSpace:"normal",overflowWrap:"anywhere"}}>{c.source_path}</code>{c.contributory===false&&" · 说明项，不重复计入合计"}</small>}</td><td>{c.type}</td><td>{c.primary_key?'主键':c.nullable?'可为空':'必填'}</td></tr>)}</tbody></table></div><details className="notification-details"><summary>API 字段中文目录 · 共 {apiFields.filter(f=>f.table===t.name).length} 项</summary>{apiFields.filter(f=>f.table===t.name).map(f=><p key={f.field}>{f.name}<small><code>{f.field}</code></small></p>)}</details><p className="field-hint">这里统计物理字段。加密列中的嵌套 API 字段不计为独立数据库列；未配置工作区隔离规则的内部表不显示全库行数。</p></div>
    </details>)}{shown.length===0&&<p className="database-empty">没有匹配的数据表。</p>}</div>}
   </>:<article className="database-assistant"><div className="panel-heading"><h2>数据 AI 助手</h2><span className="status-badge blue">真实元数据 · 只读</span></div><p>基于当前表结构、主键、行数和本地更新时间分析；不把目录信息当作订单金额或完整业务数据。</p><form onSubmit={analyze}><label>分析范围<select value={context} onChange={e=>{setContext(e.target.value);setAnswer('');}}><option value="">全部表结构</option>{tables.map(t=><option value={t.name} key={t.name}>{t.label}</option>)}</select></label>{selectedTable&&<p className="field-hint">{selectedTable.description}</p>}<label>分析或变更方案要求<textarea value={question} onChange={e=>setQuestion(e.target.value)} placeholder="例如：解释订单表与商品明细表的关联，或提出新增汇总表的方案。" required maxLength={3000}/></label><p className="field-hint">数据处理和建表只生成待确认方案，本入口不直接执行 SQL 或修改数据库。</p><button disabled={busy||!question.trim()}>{busy?'分析中…':'开始分析'}</button></form>{answer&&<section className="database-answer"><RichText text={answer}/></section>}</article>}
  </>:<>
   <div className="database-toolbar"><div className="database-filters">{[['all','全部'],['sync','数据同步'],['review','任务审核']].map(([key,label])=><button className={eventCategory===key?'active':''} onClick={()=>{setEventCategory(key);setSelected('');}} key={key}>{label}</button>)}</div><div className="database-filters"><button className={!history?'active':''} onClick={()=>setHistory(false)}>待处理 {events.filter(e=>e.active).length}</button><button className={history?'active':''} onClick={()=>setHistory(true)}>处理历史 {events.filter(e=>!e.active).length}</button></div></div>
   {history?<p className="field-hint">正在查看处理历史：共 {paneEvents.length} 条已结束记录，不计入待处理数量。</p>:<p className="field-hint">需要确认 {events.filter(e=>e.active&&(e.category==='review'||e.source_kind==='order_capture'||e.source_kind==='financial_decision'||e.source_kind==='affiliate_order_decision')).length} · 同步异常 {events.filter(e=>e.active&&(e.source_kind==='capture_sync_alert'||e.source_kind==='summary_sync_alert'||e.source_kind==='service_health_alert')).length}。同步异常不要求批准覆盖数据。</p>}
   {!showRules&&<div className="database-toolbar notification-list-tools"><select aria-label="通知类型" value={noticeType} onChange={e=>{setNoticeType(e.target.value);setSelected('');}}><option value="all">全部通知类型</option><option value="order_capture">订单数据变化</option><option value="financial_decision">财务待决策</option><option value="affiliate_order_decision">联盟订单待决策</option><option value="capture_sync_alert">同步异常</option><option value="summary_sync_alert">汇总刷新异常</option><option value="service_health_alert">后台服务检查</option><option value="agent_notification">任务审核</option></select><input aria-label="搜索通知" placeholder="搜索订单号、店铺、字段或错误码" value={noticeSearch} onChange={e=>{setNoticeSearch(e.target.value);setSelected('');}}/><span className="field-hint">显示 {notices.length} 条</span></div>}
   <div className="database-filters"><button className={showRules?'active':''} onClick={()=>setShowRules(v=>!v)}>规则管理</button></div>
   {showRules?<NotificationRules api={api}/>:loading?<p role="status">正在读取通知…</p>:!current?<article className="database-empty">{noticeSearch||noticeType!=='all'?'没有匹配的通知。':history?'尚无历史记录。':'当前没有待处理事件。'}</article>:<div className="database-inbox" ref={inboxRef}><aside aria-label="通知列表">{notices.map(e=><button key={e.id} className={current.id===e.id?'active':''} onClick={()=>setSelected(e.id)}><span className={'status-badge '+(history?'green':'amber')}>{history?'历史 · ':''}{e.category==='review'?'任务审核':e.source_kind==='capture_sync_alert'?'同步异常':e.source_kind==='summary_sync_alert'?'汇总异常':e.source_kind==='service_health_alert'?'服务检查':e.source_kind==='financial_decision'?'财务事项':e.source_kind==='affiliate_order_decision'?'联盟订单':'订单事项'}</span><strong>{e.title}</strong><small>{e.business_key?.order_id?'订单 '+String(e.business_key.order_id):e.shop_id?'店铺 '+e.shop_id:''}</small>{history&&<small>{e.resolution?.status==='applied'?'已核验处理':e.resolution?.status==='ignored'?'已忽略':'原事件已结束'} · {e.archived_at?formatTime(e.archived_at):'未记录时间'}</small>}</button>)}</aside><div className="database-inbox-detail" aria-label="通知详情" ref={detailRef}><NotificationCard key={current.id} event={current} api={api} onUpdated={updateNotice} onNavigate={onNavigate}/></div></div>}
  </>}
 </section></SyncFieldProvider>;
}
