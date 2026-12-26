import test from 'node:test';
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import fs from 'node:fs';
import ts from 'typescript';
import {JSDOM} from 'jsdom';
const require=createRequire(import.meta.url),original=require.extensions['.js'];
require.extensions['.css']=()=>{};
require.extensions['.js']=(m,p)=>p.includes('/frontend/src/')?m._compile(ts.transpileModule(fs.readFileSync(p,'utf8'),{compilerOptions:{allowJs:true,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,esModuleInterop:true}}).outputText,p):original(m,p);
require.extensions['.tsx']=(m,p)=>m._compile(ts.transpileModule(fs.readFileSync(p,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText,p);
async function render(t,view='database',overrides={}){
 const dom=new JSDOM('<html><body><div id="app"></div></body></html>',{url:'http://localhost'}),previous=new Map();
 for(const [key,value] of Object.entries({window:dom.window,document:dom.window.document,Element:dom.window.Element,Node:dom.window.Node,IS_REACT_ACT_ENVIRONMENT:true})){previous.set(key,Object.getOwnPropertyDescriptor(globalThis,key));Object.defineProperty(globalThis,key,{value,writable:true,configurable:true});}
 const React=require('react'),{createRoot}=require('react-dom/client'),{default:Panel}=require(overrides.business?'../src/BusinessPanel.tsx':'../src/DatabasePanel.tsx');
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;};
 const table={name:'platform_order_headers_v1',label:'订单表',description:'实际订单公共信息',category:'orders',row_count:321,updated_at:17,column_count:1,primary_key:['order_id'],columns:[{name:'order_id',description:'订单ID',type:'VARCHAR(40)',primary_key:true,nullable:false}]};
 const event={id:'event',shop_id:'1',business_key:{order_id:'10'},source_kind:'order_capture',category:'sync',title:'订单变化',message:'变化字段：tracking_number',active:true,created_at:1,source_hash:'hash',changed_fields:['tracking_number'],...overrides};
 if(event.rule_options&&!overrides.legacy_scope)event.rule_options=event.rule_options.map(r=>({...r,scope:'workspace'}));
 let items=[event],notificationReads=0,progressReads=0,releaseRefresh;let syncProgress=overrides.sync_progress||{state:"waiting",state_label:"未在同步：上次失败，等待下次定时同步",checked_at:50,last_success_at:10,next_at:100,failure:{code:"NETWORK_UNAVAILABLE",message:"网络不可用"},retry_available:true,retry_request:{schedule_id:"schedule",version:"v"}};const refreshGate=new Promise(resolve=>{releaseRefresh=resolve;});const logs=[],nav=[];
 const api=async(path,body)=>{logs.push({path,body});
  if(path.startsWith('/database-sync/progress?')){progressReads++;if(progressReads>1&&overrides.defer_refresh)await refreshGate;if(progressReads>1&&overrides.refresh_error)throw Error(overrides.refresh_error);return syncProgress;}
  if(path==='/system/summary/retry'){event.local_repair={id:'summary-request',status:'queued',message:'已排队，尚未完成；只重算汇总。'};return event.local_repair;}
  if(path==='/database-sync/status')throw Error('旧进度接口不可用');
  if(path.startsWith('/business/dashboard?'))return {inventory:{warehouses:[],rows:[],transfers:[],reservations:[]},orders:{rows:[],polling:[],sync:[]},finance:{by_currency:{}}};
  if(path==='/business/catalog')return {products:[],skus:[],pricing:[]};
  if(path==='/shop/shops')return {shops:[{id:'1',name:'测试店铺',region:'MY'}]};
  if(path==='/database/field-catalog')return {items:overrides.field_terms||[]};
  if(path==='/database/catalog')return {tables:[{...table,...(overrides.table||{})}],retrieved_at:20};
  if(path==='/database/notifications'){
   notificationReads++;
   if(notificationReads>1&&overrides.defer_refresh)await refreshGate;
   if(notificationReads>1&&overrides.refresh_error)throw Error(overrides.refresh_error);
   if(notificationReads>1&&overrides.refreshed_event)items=[{...event,...overrides.refreshed_event}];
   if(overrides.archive_on_poll&&notificationReads>1)items=[{...event,id:'polled-history',origin_id:event.id,active:false,terminal:true,archived_at:30,actions:[],sync_retry_result:syncProgress.request?.status==='succeeded'?syncProgress.request:undefined,resolution:{...event.resolution,status:event.source_kind==='capture_sync_alert'?'source_closed':'applied',verified:true,message:event.source_kind==='capture_sync_alert'?'原告警已结束':'数据与规则核验成功',checks:event.source_kind==='capture_sync_alert'?{source_closed:true}:{data_verified:true,rule_saved:true,rule_loaded:true}}}];
   return {items,retrieved_at:20};
  }
  if(path==='/database-sync/retry'){if(overrides.retry_error)throw Error(overrides.retry_error);syncProgress={...syncProgress,state:'queued',state_label:'尚未开始：已排队',request:{id:'retry-1',status:'queued',requested_at:Date.now()/1000,message:'已在队列中，等待前序任务；尚未同步成功。'}};return {status:'queued',request_id:'retry-1',message:'已在队列中，等待前序任务；尚未同步成功。'};}
  if(path==='/database/rules')return {protocol:overrides.legacy_scope?undefined:'common-evidence-v1',items:overrides.saved_rules||[],candidates:overrides.candidates||[]};
  if(path==='/database/rules/common-candidates/adopt')return {message:'公共规则已保存，等待全部同步程序确认加载。'};
  if(path.endsWith('/disable'))return {message:'停用要求已保存，等待同步程序确认加载新版本。'};
  if(path.endsWith('/resolve')){
   if(body.action==='recheck'){if(overrides.query_error)throw Error(overrides.query_error);if(overrides.rechecked_rule_options)event.rule_options=overrides.rechecked_rule_options;event.actions=['apply','ignore','recheck','keep','custom'];event.resolution={plan_id:'verified-plan',source_hash:event.source_hash,status:'ready',can_apply:true,message:'最新差异已列出'};event.recommended_plan={recommendation:'仅更新本次值',reason:'已核验',impact:'单笔',can_apply:true};return event.resolution;}
   const result={...event.resolution,status:'applied',verified:true,message:'数据已回读核验',checks:{data_verified:true,rule_loaded:body.adopt_rule_ids?.length?true:null},adopted_rule_ids:body.adopt_rule_ids||[]};
   items=[{...event,id:'history',origin_id:'event',active:false,terminal:true,actions:[],resolution:result}];return overrides.archive_during_read?{...result,status:'verifying',verified:false,writes_committed:true}:result;
  }
  if(path==='/database/analyze')return {answer:'订单表按订单ID关联明细，当前目录321行。'};
  if(path.endsWith('/request')){event.request={choice:body.choice,note:body.note,status:'needs_review',message:body.choice==='keep'?'已暂缓，未修改数据':'已保存，尚未执行，需要补充方案'};return event.request;}
  throw Error('Unexpected request '+path);
 };
 const root=createRoot(dom.window.document.getElementById('app'));
 await React.act(async()=>root.render(React.createElement(Panel,{api,view,initialTab:'orders',onNavigate:(...a)=>nav.push(a)})));
 t.after(async()=>{await React.act(async()=>root.unmount());dom.window.close();for(const [key,descriptor] of previous){if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];}});
 const click=async text=>{const b=[...dom.window.document.querySelectorAll('button')].find(b=>b.textContent.includes(text));assert.ok(b,text);await React.act(async()=>b.click());};
 return {d:dom.window.document,w:dom.window,React,click,logs,nav,releaseRefresh,setSyncProgress:(v)=>{syncProgress=v;}};
}
test('catalog shows actual counts and folded field descriptions',async t=>{
 const {d,click,nav}=await render(t);assert.match(d.body.textContent,/321/);const entry=d.querySelector('.database-table');assert.equal(entry.open,false);entry.open=true;assert.match(entry.textContent,/共 1 个/);assert.match(entry.textContent,/订单ID/);await click('查看同步与审核通知');assert.deepEqual(nav,[['notifications']]);
});
test('summary fee headers show API source paths and non-additive commission explanations',async t=>{
 const column={name:'fee__affiliate_commission_amount_before_pit',description:'扣除个人所得税前达人佣金',type:'TEXT',primary_key:false,nullable:true,source_path:'fee_tax_breakdown.fee.affiliate_commission_amount_before_pit',contributory:false};
 const {d}=await render(t,'database',{table:{name:'platform_order_financial_summaries_v1',label:'订单财务汇总表',category:'finance',columns:[column]}});
 const entry=d.querySelector('.database-table');assert.equal(entry.open,false);entry.open=true;
 assert.match(entry.textContent,/扣除个人所得税前达人佣金/);assert.match(entry.textContent,/fee_tax_breakdown\.fee\.affiliate_commission_amount_before_pit/);assert.match(entry.textContent,/说明项，不重复计入合计/);
});
test('assistant uses selected metadata without business writes',async t=>{
 const {d,w,React,click,logs}=await render(t);await click('让 AI 分析');await React.act(async()=>d.querySelector('form').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true})));assert.equal(logs.find(x=>x.path==='/database/analyze').body.table,'platform_order_headers_v1');assert.match(d.querySelector('.database-answer').textContent,/321行/);
});
test('deferral stays pending and custom text is not mistaken for execution',async t=>{
 const {d,w,React,click,logs}=await render(t,'notifications');await click('暂不处理');assert.equal(logs.find(x=>x.path.endsWith('/request')).body.choice,'keep');assert.match(d.body.textContent,/待处理 1/);
 const textarea=d.querySelector('textarea');await React.act(async()=>{Object.getOwnPropertyDescriptor(w.HTMLTextAreaElement.prototype,'value').set.call(textarea,'先解释运单号变化');textarea.dispatchEvent(new w.Event('input',{bubbles:true}));});await click('生成我的处理方案');assert.equal(logs.filter(x=>x.path.endsWith('/request')).at(-1).body.choice,'custom');assert.match(d.querySelector('#database-request-receipt').textContent,/先解释运单号变化/);assert.match(d.body.textContent,/尚未执行/);assert.ok(!logs.some(x=>x.path.endsWith('/resolve')));
});
test('sync failure explains cause and offers read-only refresh without data approval buttons',async t=>{
 const {d,click,logs}=await render(t,'notifications',{source_kind:'capture_sync_alert',requires_decision:false,actions:[],event_type:'failure',cause:'网络不可用',error_code:'NETWORK_UNAVAILABLE',retry_status:'等待下一同步周期'});assert.match(d.body.textContent,/网络不可用/);assert.match(d.body.textContent,/NETWORK_UNAVAILABLE/);assert.match(d.body.textContent,/等待下次定时同步/);assert.equal(d.querySelectorAll('.notification-card button').length,2);await click('查看最新进度');assert.equal(logs.some(l=>l.path.endsWith('/resolve')),false);
});
test('success automatically moves to history and hides every card action',async t=>{
 const {d,click,logs}=await render(t,'notifications',{business_key:{order_id:'10'},recommended_plan:{recommendation:'先查询最新订单',can_apply:false}});assert.ok([...d.querySelectorAll('button')].some(b=>b.textContent==='仅更新这笔订单'));await click('重新查询订单');await click('仅更新这笔订单');const last=logs.filter(x=>x.path.endsWith('/resolve')).at(-1);assert.equal(last.body.action,'apply');assert.equal(last.body.plan_id,'verified-plan');assert.deepEqual(last.body.adopt_rule_ids,[]);assert.match(d.body.textContent,/待处理 0/);assert.match(d.body.textContent,/数据已回读核验/);assert.ok(d.querySelector('.notification-card.is-history'));assert.equal(d.querySelectorAll('.notification-card button').length,0);
});
test('new rules require opt-in and expose table field scope condition',async t=>{
 const {d,React,click,logs}=await render(t,'notifications',{recommended_plan:{recommendation:'更新本笔',can_apply:true},resolution:{source_hash:'hash',plan_id:'plan',status:'ready'},grouped_comparison:[{id:'g',field:'tracking_number',label:'运单号',before:'',after:'123',before_known:true,after_known:true,policy:'已批准自动更新',sources:[{label:'订单'},{label:'商品明细 1'}]}],rule_options:[{id:'tracking_number',kind:'existing',label:'运单号',summary:'空值补全',selectable:false},{id:'headers:collection_due_time',kind:'proposal',label:'揽收截止时间',summary:'自动更新',shop_id:'1',workspace:'default',tables:['platform_order_headers_v1'],fields:['collection_due_time'],condition:'此字段变化',selectable:true}]});
 const button=[...d.querySelectorAll('button')].find(b=>b.textContent==='更新并采纳勾选规则');assert.ok(button.disabled);assert.equal(d.querySelectorAll('.notification-proposals input[type=checkbox]').length,1);assert.match(d.querySelector('.notification-proposals').textContent,/platform_order_headers_v1/);assert.match(d.body.textContent,/default/);assert.equal(d.querySelectorAll('.database-change-table tbody tr').length,1);assert.match(d.querySelector('.database-change-table').textContent,/订单、商品明细 1/);await React.act(async()=>d.querySelector('.notification-proposals input[type=checkbox]').click());await click('更新并采纳勾选规则');assert.deepEqual(logs.find(x=>x.path.endsWith('/resolve')).body.adopt_rule_ids,['headers:collection_due_time']);assert.equal(d.querySelectorAll('.notification-card button').length,0);
});
test('partial result offers verification retry rather than duplicate apply',async t=>{
 const {d,click,logs}=await render(t,'notifications',{actions:['verify','recheck','custom'],resolution:{source_hash:'hash',plan_id:'p',status:'partial',writes_committed:true,message:'数据已更新，规则待加载',checks:{data_verified:true,rule_saved:true,rule_loaded:false}}});assert.match(d.querySelector('[role=alert]').textContent,/规则待加载/);assert.ok(![...d.querySelectorAll('button')].some(b=>b.textContent==='仅更新这笔订单'));await click('按建议核验结果');assert.equal(logs.find(x=>x.path.endsWith('/resolve')).body.action,'verify');
});


test('failed-before-write result shows actual outcome and an actionable next plan',async t=>{
 const {d,click,logs}=await render(t,'notifications',{actions:['recheck','custom'],resolution:{source_hash:'hash',status:'failed',writes_committed:false,message:'揽收截止时间又发生变化',execution_outcome:{data:'not_written',rules:'not_added'},next_step:{action:'recheck',title:'重新查询并生成后续方案',reason:'本次未写入，先查看最新差异'}}});
 const warning=d.querySelector('[role=alert]');
 assert.match(warning.textContent,/本次订单：未更新/);assert.match(warning.textContent,/本次规则：未新增/);
 assert.match(warning.textContent,/下一步处理方案/);
 await click('按建议重新查询');
 assert.equal(logs.find(x=>x.path.endsWith('/resolve')).body.action,'recheck');
});
test('every field displays Chinese plus raw name and the shared recommendation template',async t=>{
 const option={id:'paid',kind:'proposal',label:'支付时间',summary:'仅补全空值',selectable:true,tables:['platform_order_headers_v1'],fields:['paid_time'],field_names:[{field:'paid_time',name:'支付时间'}],workspace:'default',shop_id:'1',condition:'原值为空',action:'更新并保留历史',exceptions:'已有值变化通知确认'};
 const review={...option,id:'email',kind:'review',label:'买家邮箱',selectable:false,fields:['buyer_email'],field_names:[{field:'buyer_email',name:'买家邮箱'}],summary:'敏感值已脱敏，需核对'};
 const {d}=await render(t,'notifications',{comparison:[{field:'paid_time',label:'支付时间',before:null,after:200,before_known:true,after_known:true,policy:'本次需确认',table:'platform_order_headers_v1'}],rule_options:[option,review],actions:['recheck','keep','custom']});
 assert.match(d.querySelector('.database-change-table td').textContent,/支付时间paid_time/);
 const blocks=[...d.querySelectorAll('.database-rule-option')];assert.equal(blocks.length,2);
 for(const b of blocks){assert.match(b.textContent,/工作区：default · 适用范围：全部国家及店铺/);assert.match(b.textContent,/条件：原值为空/);assert.match(b.textContent,/执行：更新并保留历史/);assert.match(b.textContent,/例外：已有值变化通知确认/);assert.ok(b.querySelector('code'));assert.equal(b.querySelector('.rule-explanation').open,false);}
 assert.match(d.body.textContent,/重新查询订单/);assert.equal(blocks[1].querySelector('input').disabled,true);
});
test('rules can be selected before verification without writing and preserved for final confirmation',async t=>{
 const rule={id:'cancellation',kind:'proposal',label:'取消原因、取消时间、取消发起方',summary:'取消信息更新',selectable:true,fields:['cancel_reason','cancel_time','cancellation_initiator']};
 const {d,React,click,logs}=await render(t,'notifications',{actions:['recheck','keep','custom'],rule_options:[rule]});
 const section=d.querySelector('[aria-label="规则采纳"]');assert.match(d.querySelector('.rule-adoption-status').textContent,/尚未核验/);
 assert.equal(section.querySelectorAll('button').length,0);const checkbox=section.querySelector('input');assert.equal(checkbox.disabled,false);
 await React.act(async()=>checkbox.click());assert.equal(checkbox.checked,true);assert.equal(logs.filter(x=>x.path.endsWith('/resolve')).length,0);
 await click('更新并采纳勾选规则');assert.equal(logs.find(x=>x.path.endsWith('/resolve')).body.action,'recheck');
 assert.equal(logs.filter(x=>x.path.endsWith('/resolve')&&x.body.action==='apply').length,0);
 assert.equal(d.querySelector('.notification-proposals input').checked,true);
 await click('更新并采纳勾选规则');const apply=logs.find(x=>x.path.endsWith('/resolve')&&x.body.action==='apply');assert.deepEqual(apply.body.adopt_rule_ids,['cancellation']);
 assert.equal(d.querySelectorAll('.notification-card button').length,0);
});
test('unsupported changes permit a local choice but never execute without a valid plan',async t=>{
 const rule={id:'r',kind:'proposal',label:'取消原因',summary:'建议',selectable:true};
 const {d}=await render(t,'notifications',{actions:['recheck','keep','custom'],rule_options:[rule],resolution:{source_hash:'hash',plan_id:'p',status:'needs_input',reason:'商品明细身份需要核对'},recommended_plan:{can_apply:false}});
 assert.match(d.querySelector('.rule-adoption-status').textContent,/商品明细身份需要核对/);
 assert.equal(d.querySelector('.notification-proposals input').disabled,false);
 assert.ok([...d.querySelectorAll('button')].find(b=>b.textContent==='更新并采纳勾选规则').disabled);
});
test('expired plans retain local selection capability but require requery before adoption',async t=>{
 const {d}=await render(t,'notifications',{actions:['apply','recheck'],rule_options:[{id:'r',kind:'proposal',label:'取消原因',summary:'建议',selectable:true}],resolution:{source_hash:'hash',plan_id:'p',status:'ready',checked_at:Date.now()/1000-601},recommended_plan:{can_apply:true}});
 assert.match(d.querySelector('.rule-adoption-status').textContent,/尚未核验/);assert.equal(d.querySelector('.notification-proposals input').disabled,false);
 assert.ok([...d.querySelectorAll('button')].find(b=>b.textContent==='更新并采纳勾选规则').disabled);
});
test('a changed rule scope clears its earlier local selection after verification',async t=>{
 const rule={id:'r',kind:'proposal',label:'截止时间',selectable:true,condition:'旧条件',fields:['collection_due_time'],shop_id:'1'};
 const {d,React,click,logs}=await render(t,'notifications',{actions:['recheck'],rule_options:[rule],rechecked_rule_options:[{...rule,condition:'新条件'}]});
 await React.act(async()=>d.querySelector('.notification-proposals input').click());await click('更新并采纳勾选规则');
 assert.equal(d.querySelector('.notification-proposals input').checked,false);
 assert.ok([...d.querySelectorAll('button')].find(b=>b.textContent==='更新并采纳勾选规则').disabled);
 assert.equal(logs.some(x=>x.body?.action==='apply'),false);
});

test('deadline and cancellation rules share the same layout and bottom actions',async t=>{
 const options=[{id:'deadline',kind:'proposal',label:'揽收截止时间',selectable:true,summary:'按平台更新',fields:['collection_due_time']},{id:'cancel',kind:'proposal',label:'取消信息',selectable:true,summary:'按平台更新',fields:['cancel_reason','cancel_time','cancellation_initiator']}];
 const {d}=await render(t,'notifications',{actions:['apply','recheck','keep','ignore'],resolution:{source_hash:'hash',plan_id:'p',status:'ready'},recommended_plan:{can_apply:true},rule_options:options});
 const blocks=[...d.querySelectorAll('.notification-proposals .database-rule-option')];assert.equal(blocks.length,2);assert.deepEqual([...blocks[0].querySelectorAll('*')].map(n=>n.tagName),[...blocks[1].querySelectorAll('*')].map(n=>n.tagName));
 assert.equal(d.querySelector('.notification-proposals').querySelectorAll('button').length,0);for(const b of blocks)assert.equal(b.querySelector('.rule-explanation').open,false);
 const buttons=[...d.querySelectorAll('.database-resolution-actions button')].map(b=>b.textContent);assert.deepEqual(buttons,['仅更新这笔订单','更新并采纳勾选规则','暂不处理','确认忽略本次变化']);
});
test('all order sync states use the shared notification card shell',async t=>{
 for(const variant of [
  {name:'字段变化',source_kind:'order_capture',resolution:{status:'ready'}},
  {name:'待补充',source_kind:'order_capture',resolution:{status:'needs_input'}},
  {name:'待核验',source_kind:'order_capture',resolution:{status:'verifying',writes_committed:true}},
  {name:'失败',source_kind:'order_capture',resolution:{status:'failed',writes_committed:false}},
  {name:'历史',source_kind:'order_capture',active:false,terminal:true,resolution:{status:'applied',verified:true}},
  {name:'同步异常',source_kind:'capture_sync_alert',event_type:'failure',requires_decision:false,actions:[]}
 ])await t.test(variant.name,async child=>{
  const {d}=await render(child,'notifications',variant);
  if(variant.active===false){const history=[...d.querySelectorAll('button')].find(b=>b.textContent.startsWith('处理历史'));const React=require('react');await React.act(async()=>history.click());}
  const card=d.querySelector('.notification-card');assert.ok(card);assert.ok(card.querySelector('header.panel-heading'));
  assert.ok([...card.querySelectorAll('.notification-details summary')].some(n=>n.textContent.startsWith('处理历史')));
  assert.equal(card.querySelectorAll('.notification-proposals button').length,0);
  if(variant.active===false)assert.equal(card.querySelectorAll('button').length,0);else if(variant.event_type==='failure')assert.match(card.textContent,/查看最新进度/);
 });
});
test('pending, existing, archived and managed rules share one scope renderer',async t=>{
 const rule={id:'r',scope:'workspace',kind:'proposal',label:'揽收截止时间',selectable:true,summary:'保留修改历史',tables:['platform_order_headers_v1'],fields:['collection_due_time'],workspace:'default',shop_id:'ALL',condition:'平台有效时间变化',action:'更新',exceptions:'类型异常时确认'};
 let expected;
 for(const variant of ['pending','existing','history','management'])await t.test(variant,async child=>{
  const saved={id:'p',fields:rule.fields,table:rule.tables[0],workspace:'default',shop_id:'1',revision:1,version:'v',runtime_status:'loaded',hit_count:2,rules_display:[rule],history:[{revision:1,version:'v',fields:rule.fields,rules_display:[rule]}]};
  const {d,click,logs}=await render(child,'notifications',{rule_options:[{...rule,kind:variant==='existing'?'existing':'proposal',selectable:variant!=='existing'}],saved_rules:[saved],...(variant==='history'?{active:false,terminal:true,resolution:{status:'applied',verified:true,adopted_rule_ids:['r']}}:{})});
  if(variant==='history')await click('处理历史');if(variant==='management')await click('规则管理');
  const info=d.querySelector('.sync-rule-details');assert.ok(info);if(expected)assert.equal(info.innerHTML,expected);else expected=info.innerHTML;
  assert.equal(info.querySelector('.rule-explanation').open,false);
  if(variant==='management'){assert.equal(d.querySelectorAll('.notification-rules .sync-card').length,1);await click('停用公共新增规则');assert.deepEqual(logs.find(x=>x.path.endsWith('/disable')).body,{version:'v'});}
  else assert.equal(logs.filter(x=>x.body).length,0);
 });
});
test('result and history use maintained Chinese field names and read-only rule descriptions',async t=>{
 const {d}=await render(t,'notifications',{field_terms:[{table:'platform_order_headers_v1',field:'paid_time',name:'实际支付时刻'}],resolution:{status:'verifying',writes_committed:true,message:'结果等待核验',auto_updated_fields:['paid_time']},rule_options:[{id:'known',kind:'existing',label:'已批准规则',fields:['paid_time'],summary:'补空',tables:['platform_order_headers_v1'],selectable:false}],attempts:[{id:'a',status:'failed',created_at:1,message:'上次失败',adopted_rule_ids:['known','missing-history']} ]});
 const field=d.querySelector('.notification-result .sync-field');assert.match(field.textContent,/实际支付时刻paid_time/);
 const history=d.querySelector('.notification-attempt');assert.ok(history.classList.contains('sync-outcome'));
 assert.match(history.textContent,/已批准规则/);assert.match(history.textContent,/历史规则说明未保存/);assert.equal(history.querySelectorAll('button').length,0);
});

test('legacy order sync settings share section styling and link decisions to notifications without writes',async t=>{
 const {d,click,nav,logs}=await render(t,'notifications',{business:true});await click('同步管理');
 const manager=d.querySelector('.sync-manager');assert.ok(manager);assert.deepEqual([...manager.querySelectorAll('.sync-section>h3')].map(h=>h.textContent),['按日期同步','定时同步','最近同步范围']);
 assert.match(manager.textContent,/同步所选日期/);assert.match(manager.textContent,/开启 \/ 更新所选店铺/);
 assert.equal(manager.querySelectorAll('.drawer-section').length,0);await click('查看通知与处理结果');assert.deepEqual(nav,[['notifications']]);assert.equal(logs.filter(x=>x.body).length,0);
});

const fixedOrderChoices=['仅更新这笔订单','更新并采纳勾选规则','暂不处理','确认忽略本次变化'];
test('unverified, ready, unsupported, failed and expired order decisions keep the same four labels and positions',async t=>{
 for(const state of ['unverified','ready','needs_input','failed','expired'])await t.test(state,async child=>{
  const ready=state==='ready'||state==='expired';
  const {d}=await render(child,'notifications',{actions:ready?['apply','ignore','recheck','keep','custom']:['recheck','keep','custom'],recommended_plan:{can_apply:ready},resolution:state==='unverified'?undefined:{status:state==='expired'?'ready':state,source_hash:'hash',plan_id:'p',checked_at:Date.now()/1000-(state==='expired'?601:1),writes_committed:false,reason:'需核对原始证据'}});
  assert.deepEqual([...d.querySelectorAll('.database-resolution-actions>button')].map(b=>b.textContent),fixedOrderChoices);
  const adopt=d.querySelectorAll('.database-resolution-actions>button')[1];assert.ok(adopt.disabled);assert.match(adopt.title,/没有可采纳/);
  if(state==='needs_input'){assert.ok(d.querySelector('.database-resolution-actions>button').disabled);assert.match(d.querySelector('.rule-adoption-status').textContent,/需核对原始证据/);}
 });
});
test('update and ignore query first then require a second explicit click with unchanged labels',async t=>{
 for(const [label,action] of [['仅更新这笔订单','apply'],['确认忽略本次变化','ignore']])await t.test(action,async child=>{
  const {d,click,logs}=await render(child,'notifications',{actions:['recheck','keep','custom']});
  await click(label);assert.deepEqual(logs.filter(l=>l.path.endsWith('/resolve')).map(l=>l.body.action),['recheck']);
  assert.deepEqual([...d.querySelectorAll('.database-resolution-actions>button')].map(b=>b.textContent),fixedOrderChoices);
  assert.match(d.querySelector('.notification-result').textContent,/再次点击/);
  await click(label);assert.deepEqual(logs.filter(l=>l.path.endsWith('/resolve')).map(l=>l.body.action),['recheck',action]);
  assert.deepEqual(logs.filter(l=>l.path.endsWith('/resolve')).at(-1).body.adopt_rule_ids,[]);assert.equal(d.querySelectorAll('.notification-card button').length,0);
 });
});
test('query failure keeps the four choices and never sends an update or ignore',async t=>{
 const {d,click,logs}=await render(t,'notifications',{actions:['recheck','keep','custom'],query_error:'模拟查询失败'});await click('仅更新这笔订单');
 assert.match(d.querySelector('[role=alert]').textContent,/模拟查询失败/);assert.deepEqual([...d.querySelectorAll('.database-resolution-actions>button')].map(b=>b.textContent),fixedOrderChoices);
 assert.deepEqual(logs.filter(l=>l.path.endsWith('/resolve')).map(l=>l.body.action),['recheck']);
});

test('an action response still verifying follows its verified archive returned by the next read',async t=>{
 const {d,click,logs}=await render(t,'notifications',{archive_during_read:true,actions:['apply','recheck','keep'],resolution:{source_hash:'hash',plan_id:'exact-plan',status:'ready'},recommended_plan:{can_apply:true}});
 await click('仅更新这笔订单');assert.ok(d.querySelector('.notification-card.is-history'));assert.match(d.querySelector('.notification-card').textContent,/数据已回读核验/);
 assert.equal(d.querySelectorAll('.notification-card button').length,0);assert.match(d.body.textContent,/待处理 0/);assert.equal(logs.filter(l=>l.body?.action==='apply').length,1);
});
test('polling follows the default first card to the archive without an explicit list selection',async t=>{
 const {d,React}=await render(t,'notifications',{archive_on_poll:true,actions:['verify'],resolution:{source_hash:'hash',plan_id:'poll-plan',status:'verifying',writes_committed:true}});
 await React.act(async()=>new Promise(resolve=>setTimeout(resolve,2150)));
 assert.ok(d.querySelector('.notification-card.is-history'));assert.match(d.querySelector('.notification-card').textContent,/数据与规则核验成功/);assert.equal(d.querySelectorAll('.notification-card button').length,0);
});

test('notification panes scroll independently and changing selection resets the detail panel',async t=>{
 const {d,click}=await render(t,'notifications',{archive_during_read:true,actions:['apply'],resolution:{source_hash:'hash',plan_id:'p',status:'ready'},recommended_plan:{can_apply:true}});
 const list=d.querySelector('aside[aria-label="通知列表"]'),detail=d.querySelector('[aria-label="通知详情"]');assert.ok(list&&detail);assert.notEqual(list,detail);detail.scrollTop=400;
 await click('仅更新这笔订单');assert.equal(d.querySelector('[aria-label="通知详情"]').scrollTop,0);assert.match(d.body.textContent,/正在查看处理历史/);
});
test('historical failure is clearly past tense and has no execution or retry actions',async t=>{
 const {d,click}=await render(t,'notifications',{source_kind:'capture_sync_alert',active:false,terminal:true,event_type:'failure',error_code:'CAPTURE_FAILED',retry_status:'正在同步',next_at:1,resolution:{status:'source_closed',verified:true,verified_at:10,checks:{source_closed:true}}});
 await click('处理历史');const card=d.querySelector('.notification-card');assert.match(card.textContent,/已结束的历史告警/);assert.match(card.textContent,/当时调度状态：正在同步/);assert.match(card.textContent,/当时计划尝试时间/);assert.match(card.textContent,/事件结束时间/);assert.equal(card.querySelectorAll('button').length,0);
});
test('active sync retry only requests the existing schedule and displays queued rather than success',async t=>{
 const {d,click,logs}=await render(t,'notifications',{source_kind:'capture_sync_alert',event_type:'failure',requires_decision:false,actions:[],retry_request:{schedule_id:'schedule',version:'v'},error_code:'NETWORK_UNAVAILABLE'});
 await click('立即重试同步');assert.deepEqual(logs.find(l=>l.path==='/database-sync/retry').body,{schedule_id:'schedule',version:'v'});assert.match(d.querySelector('.sync-retry-result').textContent,/尚未同步成功/);assert.equal(logs.some(l=>l.path.endsWith('/resolve')),false);
});

const syncFailure={source_kind:'capture_sync_alert',requires_decision:false,event_type:'failure',actions:[],error_code:'NETWORK_UNAVAILABLE',cause:'网络不可用',retry_status:'等待自动重试'};
test('sync progress shows the four facts and loads a read-only view without retrying',async t=>{
 const {d,React,click,logs,releaseRefresh}=await render(t,'notifications',{...syncFailure,defer_refresh:true});
 for(const label of ['当前是否正在同步','最近成功时间','最近失败原因','本轮原定时间'])assert.match(d.querySelector('.sync-status-grid').textContent,new RegExp(label));
 assert.match(d.querySelector('.sync-status-grid').textContent,/未在同步/);
 await click('查看最新进度');const loading=[...d.querySelectorAll('button')].find(b=>b.textContent==='正在查看…');assert.ok(loading&&loading.disabled);
 await React.act(async()=>releaseRefresh());assert.match(d.querySelector('.sync-refresh-feedback').textContent,/不会启动同步/);assert.match(d.querySelector('[aria-label="同步进度"]').textContent,/不是同步成功时间/);
 assert.ok([...d.querySelectorAll('button')].some(b=>b.textContent==='查看最新进度'&&!b.disabled));assert.equal(logs.some(l=>l.body),false);
});
test('a changed task state displays running progress and never rewrites the previous success time',async t=>{
 const {d,click,logs,setSyncProgress}=await render(t,'notifications',syncFailure);
 setSyncProgress({state:'running',state_label:'正在同步',checked_at:60,last_success_at:10,progress:{label:'读取订单财务',completed:12,total:30,unit:'单'}});
 await click('查看最新进度');assert.match(d.querySelector('.sync-status-grid').textContent,/正在同步/);assert.match(d.querySelector('.sync-progress-detail').textContent,/已处理 12 \/ 30 单/);assert.equal(logs.some(l=>l.body),false);
 assert.match([...d.querySelectorAll('.sync-status-grid>div')][1].textContent,/1970/);
});
test('progress read failure stays visible and disables retry without claiming data success',async t=>{
 const {d,click,logs}=await render(t,'notifications',{...syncFailure,refresh_error:'状态接口不可用'});await click('查看最新进度');
 const error=d.querySelector('.sync-refresh-feedback[role=alert]');assert.match(error.textContent,/进度读取失败：状态接口不可用/);
 assert.ok([...d.querySelectorAll('button')].find(b=>b.textContent==='立即重试同步').disabled);assert.equal(logs.some(l=>l.body),false);
});
test('manual progress view follows a closed alert to read-only history',async t=>{
 const {d,click,logs}=await render(t,'notifications',{...syncFailure,archive_on_poll:true});await click('查看最新进度');
 const history=d.querySelector('.notification-card.is-history');assert.ok(history);assert.match(history.textContent,/原告警已结束/);assert.equal(history.querySelectorAll('button').length,0);assert.equal(logs.some(l=>l.body),false);
});
test('retry progresses from queued through running to actual success and stops polling',async t=>{
 const {d,React,click,logs,setSyncProgress}=await render(t,'notifications',{...syncFailure,archive_on_poll:true});await click('立即重试同步');
 assert.match(d.querySelector('.sync-retry-result').textContent,/已排队，尚未开始/);assert.match(d.body.textContent,/每 3 秒/);
 setSyncProgress({state:'running',state_label:'正在同步',request:{id:'retry-1',status:'running',requested_at:2,started_at:3},progress:{label:'读取结算流水',completed:3,total:7,unit:'份结算单'}});
 await React.act(async()=>new Promise(r=>setTimeout(r,3150)));assert.match(d.querySelector('.sync-progress-detail').textContent,/已处理 3 \/ 7/);assert.match(d.querySelector('.sync-retry-result').textContent,/正在同步/);
 setSyncProgress({state:'waiting',state_label:'未在同步：等待下次定时同步',last_success_at:80,request:{id:'retry-1',status:'succeeded',finished_at:80,message:'本次重试同步成功'}});
 await React.act(async()=>new Promise(r=>setTimeout(r,3150)));assert.ok(d.querySelector('.notification-card.is-history'));assert.equal(d.querySelectorAll('.notification-card button').length,0);assert.match(d.querySelector('.sync-retry-result').textContent,/同步成功/);assert.doesNotMatch(d.body.textContent,/每 3 秒/);assert.equal(logs.filter(l=>l.path==='/database-sync/retry').length,1);
 const reads=logs.filter(l=>l.path.startsWith('/database-sync/progress')).length;await React.act(async()=>new Promise(r=>setTimeout(r,3100)));assert.equal(logs.filter(l=>l.path.startsWith('/database-sync/progress')).length,reads);
});
test('retry failure shows the reason, keeps next time, and does not repeat the POST',async t=>{
 const {d,click,logs,setSyncProgress}=await render(t,'notifications',syncFailure);await click('立即重试同步');
 setSyncProgress({state:'waiting',state_label:'未在同步',next_at:99,request:{id:'retry-1',status:'failed',requested_at:2,finished_at:80,message:'本次重试失败',failure:{code:'NETWORK_UNAVAILABLE',message:'执行环境无法连接平台'}}});
 await click('查看最新进度');assert.match(d.querySelector('.sync-retry-result').textContent,/失败/);assert.match(d.querySelector('.sync-retry-result').textContent,/执行环境无法连接平台/);assert.doesNotMatch(d.body.textContent,/本次重试：同步成功/);assert.equal(logs.filter(l=>l.path==='/database-sync/retry').length,1);
});
test('ambiguous retry submission requires reading progress before any further attempt',async t=>{
 const {d,click,logs}=await render(t,'notifications',{...syncFailure,retry_error:'请求超时'});await click('立即重试同步');
 assert.match(d.querySelector('[role=alert]').textContent,/重试未确认/);assert.ok([...d.querySelectorAll('button')].find(b=>b.textContent==='立即重试同步').disabled);await click('查看最新进度');assert.equal(logs.filter(l=>l.path==='/database-sync/retry').length,1);
});
test('historical retry success remains visible without new action buttons',async t=>{
 const {d,click}=await render(t,'notifications',{...syncFailure,active:false,terminal:true,sync_retry_result:{id:'r',status:'succeeded',finished_at:80,message:'本次重试同步成功'},resolution:{status:'source_closed',checks:{source_closed:true}}});await click('处理历史');assert.match(d.querySelector('.sync-retry-result').textContent,/同步成功/);assert.equal(d.querySelectorAll('.notification-card button').length,0);
});
test('an earlier successful retry is not shown as the result of a newer alert',async t=>{
 const {d,logs}=await render(t,'notifications',{...syncFailure,created_at:100,sync_progress:{state:'waiting',state_label:'未在同步',request:{id:'old',status:'succeeded',requested_at:10,finished_at:20,message:'旧重试已成功'}}});
 assert.equal(d.querySelector('.sync-retry-result'),null);assert.equal(logs.filter(l=>l.path==='/database/notifications').length,1);
});
test('background polling stays silent while a deliberate click shows its own loading feedback',async t=>{
 const {d,React,click,logs,releaseRefresh}=await render(t,'notifications',{...syncFailure,defer_refresh:true,sync_progress:{state:'running',state_label:'正在同步',checked_at:50,progress:{label:'读取订单财务',completed:10,total:20,unit:'单'}}});
 await React.act(async()=>new Promise(r=>setTimeout(r,3150)));
 const button=()=>[...d.querySelectorAll('button')].find(b=>b.textContent==='查看最新进度');
 assert.ok(button()&&!button().disabled);assert.doesNotMatch(d.querySelector('[aria-label="同步进度"]').textContent,/正在查看/);
 assert.equal(logs.filter(l=>l.path.startsWith('/database-sync/progress')).length,2);
 await click('查看最新进度');assert.ok([...d.querySelectorAll('button')].find(b=>b.textContent==='正在查看…'&&b.disabled));
 await React.act(async()=>releaseRefresh());assert.ok(button()&&!button().disabled);assert.match(d.querySelector('.sync-refresh-feedback').textContent,/已查看最新进度/);assert.equal(logs.some(l=>l.body),false);
});
test('overdue queue time is labelled as this cycle original due time, never as a future start',async t=>{
 const {d}=await render(t,'notifications',{...syncFailure,sync_progress:{state:'queued',state_label:'尚未开始：已排队',next_at:Date.now()/1000-3600}});
 const timing=[...d.querySelectorAll('.sync-status-grid>div')].at(-1);assert.match(timing.textContent,/本轮原定时间/);assert.match(timing.textContent,/已到期，排队中；实际开始时间待定/);assert.doesNotMatch(timing.textContent,/下次同步时间/);
});
test('a future due time retains its next sync label',async t=>{
 const {d}=await render(t,'notifications',{...syncFailure,sync_progress:{state:'waiting',state_label:'未在同步',next_at:Date.now()/1000+3600}});
 const timing=[...d.querySelectorAll('.sync-status-grid>div')].at(-1);assert.match(timing.textContent,/下次同步时间/);assert.doesNotMatch(timing.textContent,/已到期|本轮原定/);
});
test('a malformed order notification without an order id cannot suggest or send order decisions',async t=>{
 const {d,click,logs}=await render(t,'notifications',{business_key:null,comparison:[],actions:['apply','recheck','keep','custom'],recommended_plan:{recommendation:'先重新查询这笔订单'}});
 const card=d.querySelector('.notification-card');assert.match(card.textContent,/没有可查询的订单号/);
 for(const label of ['重新查询订单','仅更新这笔订单','更新并采纳勾选规则','确认忽略本次变化','生成我的处理方案'])assert.ok(![...card.querySelectorAll('button')].some(b=>b.textContent===label));
 assert.doesNotMatch(card.textContent,/先重新查询这笔订单/);await click('刷新通知列表');assert.equal(logs.some(l=>l.body),false);
});

test('summary repair queues a bounded local request without order or rule actions',async t=>{
 const {d,click,logs}=await render(t,'notifications',{source_kind:'summary_sync_alert',business_key:null,event_type:'failure',requires_decision:false,title:'汇总刷新异常',cause:'汇总队列有积压',actions:[],local_repair_available:true,summary_status:{pending:12,state:'processing'}});
 assert.doesNotMatch(d.querySelector('.notification-card').textContent,/仅更新这笔订单|更新并采纳/);
 await click('立即检查并补算');
 const request=logs.find(l=>l.path==='/system/summary/retry');assert.deepEqual(request.body,{shop_id:'1'});
 assert.match(d.querySelector('.notification-card').textContent,/已排队，尚未完成/);
 assert.ok([...d.querySelectorAll('button')].some(b=>b.disabled&&b.textContent==='已排队，等待处理'));
 assert.equal(logs.some(l=>l.path.endsWith('/resolve')),false);
});

test('summary history shows verified execution result and no retry or order buttons',async t=>{
 const {d,click}=await render(t,'notifications',{source_kind:'summary_sync_alert',business_key:null,active:false,terminal:true,actions:[],execution_message:'本次待刷新队列已处理并回读核验，原始数据未修改。',resolution:{status:'source_closed',message:'原事件已结束',checks:{source_closed:true}}});
 await click('处理历史');
 const card=d.querySelector('.notification-card');assert.ok(card);
 assert.match(card.textContent,/本次待刷新队列已处理并回读核验/);
 assert.equal(card.querySelectorAll('button').length,0);
});


test('missing evidence is visibly disabled with a concrete reason in the same card template',async t=>{
 const option={id:'missing',kind:'evidence',scope:'workspace',label:'取消时间',selectable:false,summary:'尚未核验：缺少取消发起方。',action:'重新查询完整订单后再核验',fields:['cancel_time'],workspace:'default',shop_id:'ALL'};
 const {d,logs}=await render(t,'notifications',{rule_options:[option],resolution:{status:'needs_input',source_hash:'hash',checked_at:Date.now()/1000},actions:['recheck','keep','custom']});
 const box=d.querySelector('.notification-proposals input');assert.ok(box);assert.equal(box.disabled,true);
 assert.match(d.querySelector('.notification-proposals [role=status]').textContent,/缺少取消发起方/);
 assert.match(d.querySelector('.notification-proposals [role=status]').textContent,/重新查询完整订单/);
 assert.equal(logs.some(x=>x.body),false);
});
test('legacy backend proposals cannot be adopted as if they were common rules',async t=>{
 const {d,logs}=await render(t,'notifications',{legacy_scope:true,rule_options:[{id:'old',kind:'proposal',selectable:true,label:'旧店铺规则',summary:'old'}],actions:['recheck','keep','custom']});
 assert.equal(d.querySelector('.notification-proposals input').disabled,true);
 assert.match(d.querySelector('.notification-proposals').textContent,/后台尚未加载公共规则版本/);
 assert.equal([...d.querySelectorAll('button')].find(b=>b.textContent==='更新并采纳勾选规则').disabled,true);
 assert.equal(logs.some(x=>x.body),false);
});
test('common candidates show expanded scope and post only after an explicit selection',async t=>{
 const rule={id:'r',scope:'workspace',tables:['platform_order_headers_v1'],fields:['paid_time'],label:'支付时间',workspace:'default',shop_id:'ALL',condition:'仅空值补全',summary:'实际API值'};
 const common={id:'common',scope:'workspace',fields:[],rules:[],workspace:'default',shop_id:'ALL',version:'version-1',revision:1,history:[]};
 const {d,React,click,logs}=await render(t,'notifications',{saved_rules:[common],candidates:[{id:'candidate',status:'pending',origin_shops:['MY'],display:rule}]});
 await click('规则管理');assert.match(d.body.textContent,/全部国家及店铺/);
 assert.equal(logs.some(x=>x.path.endsWith('/adopt')),false);
 await React.act(async()=>d.querySelector('.notification-rules input[type=checkbox]').click());
 await click('确认启用勾选的公共规则');
 assert.deepEqual(logs.find(x=>x.path.endsWith('/adopt')).body,{version:'version-1',candidate_ids:['candidate']});
});

test('missing evidence triggers at most one read-only recheck and never automatic apply',async t=>{
 const {logs}=await render(t,'notifications',{rule_options:[{id:'m',kind:'evidence',scope:'workspace',selectable:false,label:'取消时间',summary:'缺少完整订单'}],actions:['recheck','keep','custom']});
 const calls=logs.filter(x=>x.path.endsWith('/resolve'));assert.equal(calls.length,1);assert.equal(calls[0].body.action,'recheck');
 assert.equal(calls.some(x=>x.body.action==='apply'),false);
});

test('financial and affiliate decisions share analysis, explicit single-record confirmation and audit lock',async t=>{
 for(const source_kind of ['financial_decision','affiliate_order_decision']){
  await t.test(source_kind,async child=>{
   const {d,click,logs}=await render(child,'notifications',{source_kind,actions:['apply','recheck','keep','custom'],recommended_plan:{can_apply:true},resolution:{status:'ready',plan_id:'bound',source_hash:'hash',analysis:{text:'请核对本次变化'}}});
   assert.match(d.body.textContent,/请核对本次变化/);
   assert.doesNotMatch(d.body.textContent,/更新并采纳勾选规则|确认忽略本次变化/);
   assert.equal(logs.filter(x=>x.body?.action==='apply').length,0);
   await click('确认仅更新这笔记录');
   assert.deepEqual(logs.filter(x=>x.body?.action==='apply').map(x=>x.body.plan_id),['bound']);
  });
  await t.test(source_kind+' review pending',async child=>{
   const {d}=await render(child,'notifications',{source_kind,actions:['verify'],resolution:{status:'verifying',writes_committed:true,review_pending:true}});
   assert.match(d.body.textContent,/审核 Agent/);
   assert.doesNotMatch(d.body.textContent,/确认仅更新这笔记录|暂不处理|生成我的处理方案/);
  });
 }
});
