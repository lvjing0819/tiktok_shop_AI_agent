import test from 'node:test';
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import fs from 'node:fs';
import ts from 'typescript';
import {JSDOM} from 'jsdom';
const require=createRequire(import.meta.url);
// The component imports browser JS and CSS through the shared metric helpers.
// Transpile only our source JS; keep Node/package modules on their native loader.
const originalJsLoader=require.extensions['.js'];
require.extensions['.css']=()=>{};
require.extensions['.js']=(module,filename)=>filename.includes('/frontend/src/')
 ? module._compile(ts.transpileModule(fs.readFileSync(filename,'utf8'),{compilerOptions:{allowJs:true,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,esModuleInterop:true}}).outputText,filename)
 : originalJsLoader(module,filename);
require.extensions['.tsx']=(module,filename)=>module._compile(ts.transpileModule(fs.readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText,filename);

async function render(t,overrides={}) {
 const {toolDefinitions=[],sandboxRecords=[],resourceAlerts=[],taskFiles=[],auditFailure=false,...runOverrides}=overrides;
 const dom=new JSDOM('<!doctype html><html><body><div id="app"></div></body></html>',{url:'http://localhost/?view=operations'});
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
 dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;};
 const keys=['window','document','HTMLElement','Element','Node','MouseEvent','navigator','confirm','IS_REACT_ACT_ENVIRONMENT','setInterval','clearInterval'];
 let poll;
 const old=new Map(keys.map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]));
 for(const [key,value] of Object.entries({window:dom.window,document:dom.window.document,HTMLElement:dom.window.HTMLElement,Element:dom.window.Element,Node:dom.window.Node,MouseEvent:dom.window.MouseEvent,navigator:dom.window.navigator,confirm:()=>true,IS_REACT_ACT_ENVIRONMENT:true,setInterval:callback=>{poll=callback;return 0;},clearInterval:()=>{}}))Object.defineProperty(globalThis,key,{value,writable:true,configurable:true});
 const React=require('react'),{createRoot}=require('react-dom/client'),{default:Panel}=require('../src/OperationsPanel.tsx');
 const logs=[];let run={id:'r1',revision:2,state_version:9,plan_hash:'hash-r2',question:'Prepare content',status:'waiting_input',created_at:1,plan:{title:'Task',steps:[{id:'s1',agent:'content',goal:'Copy',tool:'content.draft',arguments:{},bindings:{},depends_on:[],success_criteria:'Draft'}]},steps:{s1:{status:'completed',result:{status:'completed',summary:'Draft ready',artifact_ref:{id:'a1',version:1,checksum:'hash'}}}},usage:{model_calls:1,tool_calls:1,remote_calls:0,reported_tokens:10},...runOverrides};
 let file={id:"file",name:"pricing.json",revision:5,pinned:true,state:"available"};
 const api=async(path,body)=>{
  logs.push({path,body:body?JSON.parse(JSON.stringify(body)):body});
  if(path==='/agent-files/file')return file;
  if(path==='/agent-files/file/retention')return file={...file,pinned:body.pinned,revision:file.revision+1};
  if(path==='/agent-files/file/events')return [{action:'published'}];
  if(path==='/operations')return [run];
  if(path==='/operations/tools')return {tools:toolDefinitions};
  if(path==='/audit/verify')return auditFailure?{valid:false,fully_checkpointed:false,code:'AUDIT_EVENT_MISMATCH',first_bad_seq:2}:{valid:true,fully_checkpointed:true,seq:3,checkpoint:{seq:3,tip:'hash'}};
  if(path.startsWith('/audit/events?'))return {events:[{event_id:'audit-one',seq:1,source_kind:'sandbox_call',payload:{action:'created',summary:{status:'running'}}}],next_after:1};
  if(path==='/sandbox/alerts')return resourceAlerts;
  if(path==='/operations/r1/files')return taskFiles;
  if(path.startsWith('/task-files/') && !path.endsWith('/download'))return {deleted:true};
  if(path==='/operations/r1/sandboxes')return sandboxRecords;
  if(path==='/operations/r1')return run;
  if(path.endsWith('/result'))return {summary:'Draft ready',data:{title:'Actual saved title'},evidence:[]};
  if(path.endsWith('/code-authorization'))return run={...run,state_version:run.state_version+1,code_permission:{approved:body.approved,revision:run.revision,plan_hash:run.plan_hash,actor:'owner'}};
  if(path.endsWith('/start'))return run={...run,status:'queued',state_version:run.state_version+1};
  if(path.endsWith('/completion-review'))return run={...run,state_version:run.state_version+1,manual_review_request:{id:'review-job',status:'queued',created_at:1,updated_at:1}};
  if(path.endsWith('/resume'))return run={...run,status:'queued',state_version:10};
  if(path.endsWith('/cancel'))return run={...run,status:'cancelled',state_version:10};
  throw Error('Unexpected request '+path);
 };
 const root=createRoot(dom.window.document.getElementById('app'));
 await React.act(async()=>{root.render(React.createElement(Panel,{api,initialRunId:'r1'}));});
 t.after(async()=>{await React.act(async()=>root.unmount());dom.window.close();for(const key of keys){const descriptor=old.get(key);if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];}});
 const click=async(text)=>{const button=[...dom.window.document.querySelectorAll('button')].find(b=>b.textContent.includes(text));assert.ok(button,'missing button '+text);await React.act(async()=>button.click());};
 const consent=async()=>{const checkbox=dom.window.document.querySelector('.approval-panel input[type=checkbox]');assert.ok(checkbox);await React.act(async()=>checkbox.click());};
 return {document:dom.window.document,logs,click,consent,refresh:async changes=>{run={...run,...changes};await React.act(async()=>poll());}};
}

test('task result bodies are fetched only when requested',async t=>{
 const {document,logs,click}=await render(t);
 assert.equal(logs.filter(l=>l.path.endsWith('/result')).length,0);
 assert.ok(!document.body.textContent.includes('Actual saved title'));
 await click('读取完整交付物');
 assert.equal(logs.filter(l=>l.path.endsWith('/result')).length,1);
 assert.match(document.body.textContent,/Actual saved title/);
});

test('resume and cancellation send the observed plan and state versions',async t=>{
 const {logs,click}=await render(t);
 await click('已补充资料');
 assert.deepEqual(logs.find(l=>l.path.endsWith('/resume')).body,{revision:2,state_version:9});
 await click('停止任务');
 assert.deepEqual(logs.find(l=>l.path.endsWith('/cancel')).body,{revision:2,state_version:10});
});

test('archived tasks do not expose execution controls',async t=>{
 const {document}=await render(t,{archived:true,status:'failed'});
 const buttons=[...document.querySelectorAll('button')];
 assert.ok(!buttons.some(b=>b.textContent.includes('重试未完成')));
 assert.ok(!buttons.some(b=>b.textContent.includes('停止任务')));
 assert.ok(buttons.find(b=>b.textContent.includes('保存新版本')).disabled);
});

test('old backend responses keep unsupported runtime controls hidden',async t=>{
 const {document}=await render(t,{state_version:undefined});
 assert.ok(![...document.querySelectorAll('button')].some(b=>b.textContent.includes('已补充资料')||b.textContent.includes('停止任务')));
});


test('new delivery versions never display cached earlier result bodies',async t=>{
 const {document,click,refresh}=await render(t);
 await click('读取完整交付物');
 assert.match(document.body.textContent,/Actual saved title/);
 await refresh({revision:3,steps:{s1:{status:'completed',result:{summary:'Revised draft',artifact_ref:{id:'a2',version:1,checksum:'new'}}}}});
 assert.ok(!document.body.textContent.includes('Actual saved title'));
 assert.ok([...document.querySelectorAll('button')].some(b=>b.textContent.includes('读取完整交付物')));
});


test('file retention controls load state before changing the observed version',async t=>{
 const {document,logs,click}=await render(t,{steps:{s1:{status:'completed',result:{summary:'Exported',data:{file_refs:[{file_id:'file',version:1,checksum:'hash'}]}}}}});
 assert.ok([...document.querySelectorAll('button')].find(b=>b.textContent.includes('读取信息后设置保留')).disabled);
 await click('读取文件信息');
 await click('取消长期保留');
 assert.deepEqual(logs.find(l=>l.path.endsWith('/retention')).body,{revision:5,pinned:false});
 await click('文件审计');
 assert.match(document.body.textContent,/published/);
});

test('waiting sandbox shows retention and blocks automatic reclaim when state is not restorable',async t=>{
 const {document,click}=await render(t,{
  sandbox_attention:'等待环境保存未完成，已保留原沙箱',
  toolDefinitions:[{name:'content.draft',execution:'service_with_api_sandbox'}],
  sandboxRecords:[{id:'box',status:'idle',stopped_confirmed:false,idle_until:1900000000,requires_attention:true,checkpoint_ready:false}]
 });
 await click('刷新沙箱记录');
 assert.match(document.body.textContent,/已保留原环境，等待继续/);
 assert.match(document.body.textContent,/暂不自动回收/);
 assert.match(document.body.textContent,/执行环境需要处理/);
});

test('resource incidents and external metrics are visible in the task center',async t=>{
 const {document,click}=await render(t,{
  resourceAlerts:[{id:'incident',active:true,message:'沙箱资源保护已终止环境。'},{id:'old',active:false,message:'已恢复的旧告警'}],
  toolDefinitions:[{name:'content.draft',execution:'service_with_api_sandbox'}],
  sandboxRecords:[{id:'box',status:'failed',stopped_confirmed:true,resource_trip:true,resource_stop_confirmed:true,policy:{pids:64},resources:{pids:64,cpu_percent:50,memory_percent:70}}]
 });
 assert.match(document.body.textContent,/执行环境告警：沙箱资源保护已终止环境/);
 assert.ok(!document.body.textContent.includes('已恢复的旧告警'));
 await click('刷新沙箱记录');
 assert.match(document.body.textContent,/进程\/线程 64 \/ 64/);
 assert.match(document.body.textContent,/环境停止已确认/);
});


test('task file results use their dedicated list instead of pricing file controls',async t=>{
 const {document,logs,click}=await render(t,{status:'completed',taskFiles:[{id:'output-file',name:'summary.csv',size:100,source:'output'}]});
 assert.match(document.body.textContent,/summary.csv/);
 await click('删除文件');
 assert.ok(logs.some(l=>l.path==='/task-files/output-file'));
 assert.ok(!logs.some(l=>l.path==='/agent-files/output-file'));
});

test('code is visible before execution and new code tools expose execution records',async t=>{
 const {document}=await render(t,{status:'draft',toolDefinitions:[{name:'sandbox.execute',execution:'sandbox_code'}],plan:{title:'CSV calculation',steps:[{id:'s1',agent:'product',goal:'Calculate',tool:'sandbox.execute',arguments:{runtime:'python',source:'print(2 + 3)'},bindings:{},depends_on:[],success_criteria:'Return total'}]}});
 assert.match(document.body.textContent,/print\(2 \+ 3\)/);
 assert.match(document.body.textContent,/沙箱执行记录/);
 assert.ok(document.body.textContent.includes('确认并开始执行'));
});


test('general code needs separate consent and starts with the version returned by the grant',async t=>{
 const codePlan={title:'Calculation',steps:[{id:'s1',agent:'product',goal:'Calculate',tool:'sandbox.execute',arguments:{runtime:'python',source:'print(5)',file_ids:[],outputs:[]},bindings:{},depends_on:[],success_criteria:'Total'}]};
 const {document,logs,click,consent}=await render(t,{status:'draft',steps:{s1:{status:'pending'}},plan:codePlan});
 const button=text=>[...document.querySelectorAll('button')].find(b=>b.textContent.includes(text));
 assert.ok(button('确认并开始执行').disabled);
 assert.ok(button('授权本计划的通用代码执行').disabled);
 await consent();await click('授权本计划的通用代码执行');
 assert.deepEqual(logs.find(l=>l.path.endsWith('/code-authorization')).body,{revision:2,state_version:9,approved:true});
 assert.ok(!button('确认并开始执行').disabled);
 await click('确认并开始执行');
 assert.deepEqual(logs.find(l=>l.path.endsWith('/start')).body,{revision:2,state_version:10});
});

test('a changed plan clears displayed code consent and requires another owner grant',async t=>{
 const {document,refresh}=await render(t,{status:'draft',steps:{s1:{status:'pending'}},code_permission:{approved:true,revision:2,plan_hash:'hash-r2',actor:'owner'},plan:{title:'Calculation',steps:[{id:'s1',agent:'product',goal:'Calculate',tool:'sandbox.execute',arguments:{runtime:'python',source:'print(5)'},bindings:{},depends_on:[],success_criteria:'Total'}]}});
 assert.match(document.body.textContent,/当前计划版本已单独授权/);
 await refresh({revision:3,state_version:10,plan_hash:'hash-r3',code_permission:null});
 const grant=[...document.querySelectorAll('button')].find(b=>b.textContent.includes('授权本计划的通用代码执行'));
 assert.ok(grant.disabled);
 assert.equal(document.querySelector('.approval-panel input[type=checkbox]').checked,false);
});


test('audit verification runs on request and presents authenticated event history',async t=>{
 const {document,logs,click}=await render(t);
 assert.ok(!logs.some(l=>l.path==='/audit/verify'));
 await click('校验审计历史');
 assert.match(document.body.textContent,/校验通过 · 已核对 3 条事件/);
 assert.match(document.body.textContent,/sandbox_call/);
 assert.ok(logs.some(l=>l.path==='/audit/events?run_id=r1&after=0&limit=50'));
});

test('audit tampering is visible and prevents event display and checkpoint export',async t=>{
 const {document,logs,click}=await render(t,{auditFailure:true});
 await click('校验审计历史');
 assert.match(document.body.textContent,/校验失败：AUDIT_EVENT_MISMATCH · 序号 2/);
 assert.ok(!logs.some(l=>l.path.startsWith('/audit/events?')));
 const exportButton=[...document.querySelectorAll('button')].find(b=>b.textContent.includes('导出签名检查点'));
 assert.ok(exportButton.disabled);
});

test('completion reviews show frozen goals and real findings separately from execution status',async t=>{
 const {document}=await render(t,{
  status:'completed',
  review_brief:{revision:2,background:'邀请100名符合条件的达人',description:'邀请任务',hash:'brief-hash',created_at:1,criteria:[{id:'task',description:'平台确认100名不同达人邀请成功'}]},
  completion_review:{id:'review',version:'1.0.0',verdict:'not_met',summary:'仅核实80名，未达到100名目标。',created_at:2,checks:[{criterion_id:'task',verdict:'not_met',reason:'平台详情仅确认80名，尚差20名。',evidence_refs:['s1.evidence.0']}]},
 });
 const section=document.querySelector('.completion-review-panel');
 assert.match(section.textContent,/执行前审核单/);
 assert.match(section.textContent,/邀请100名符合条件的达人/);
 assert.match(section.textContent,/目标未完成/);
 assert.match(section.textContent,/平台详情仅确认80名/);
 assert.match(section.textContent,/s1.evidence.0/);
});

test('historical completed tasks do not get an invented passing review',async t=>{
 const {document}=await render(t,{status:'completed'});
 const section=document.querySelector('.completion-review-panel');
 assert.match(section.textContent,/未审核/);
 assert.match(section.textContent,/原任务与当前计划/);
 assert.doesNotMatch(section.textContent,/审核通过/);
});

test('task status summaries omit meaningless comparisons and keep review states active',async t=>{
 const {document}=await render(t,{status:'reviewing'});
 const summary=document.querySelector('.task-summary-grid');
 assert.ok(summary);
 assert.doesNotMatch(summary.textContent,/环比|同比/);
 assert.equal(summary.querySelector('strong').textContent,'1');
});

test('background description and goals are visible for legacy tasks without opening a disclosure',async t=>{
 const {document}=await render(t);
 const context=document.querySelector('.review-task-context');
 assert.match(context.textContent,/任务背景/);
 assert.match(context.textContent,/Prepare content/);
 assert.match(context.textContent,/任务描述/);
 assert.match(context.textContent,/任务目标/);
 assert.match(context.textContent,/Copy/);
 assert.match(context.textContent,/Draft/);
 assert.equal(context.closest('details'),null);
});

test('manual review sends current versions without starting or resuming a business task',async t=>{
 const {document,logs,click,refresh}=await render(t);
 await click('开始审核');
 assert.deepEqual(logs.find(l=>l.path.endsWith('/completion-review')).body,{revision:2,state_version:9});
 assert.ok(!logs.some(l=>/\/(start|resume|approval)$/.test(l.path)));
 const button=[...document.querySelectorAll('button')].find(b=>b.textContent.includes('审核中'));
 assert.ok(button.disabled);
 await refresh({manual_review_request:{id:'review-job',status:'completed',created_at:1,updated_at:2},completion_review:{id:'review',version:'1.0.0',verdict:'not_met',summary:'已有结果未满足目标。',checks:[],created_at:2}});
 assert.match(document.querySelector('.completion-review-panel').textContent,/已有结果未满足目标/);
 assert.ok([...document.querySelectorAll('button')].find(b=>b.textContent.includes('重新审核')));
});
