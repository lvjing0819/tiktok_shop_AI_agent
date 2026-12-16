import {createContext,useContext,useEffect,useState,type ReactNode} from 'react';
import type {Api} from './types';
import seed from '../../app/api_field_names.json';
import './syncPresentation.css';

export type FieldTerm={table?:string;field:string;name:string};
export type SyncRule={id:string;scope?:string;label?:string;summary?:string;table?:string;tables?:string[];fields?:string[];field_names?:FieldTerm[];workspace?:string;shop_id?:string;condition?:string;action?:string;exceptions?:string};
const initial=Object.fromEntries(Object.entries(seed).map(([key,v])=>[key,v.name]));
const Terms=createContext<Record<string,string>>(initial);
export function SyncFieldProvider({api,children}:{api:Api;children:ReactNode}){
 const [terms,setTerms]=useState(initial),[failed,setFailed]=useState(false);
 useEffect(()=>{let live=true;setTerms(initial);setFailed(false);api('/database/field-catalog').then(data=>{if(live){setTerms({...initial,...Object.fromEntries((data.items||[]).map((f:FieldTerm)=>[f.table+'.'+f.field,f.name]))});}}).catch(()=>{if(live)setFailed(true);});return()=>{live=false;};},[api]);
 return <Terms.Provider value={terms}>{failed&&<p className="field-hint" role="status">中文字段目录暂未刷新，当前使用随版本发布的名称。</p>}{children}</Terms.Provider>;
}
function useName(field:string,table?:string,name?:string){
 const terms=useContext(Terms);if(name)return name;
 const direct=(table&&terms[table+'.'+field])||terms['*.'+field];if(direct)return direct;
 const names=[...new Set(Object.entries(terms).filter(([key])=>key.endsWith('.'+field)).map(([,v])=>v))];
 return names.length===1?names[0]:'字段含义待登记';
}
export function SyncField({field,table,name}:{field:string;table?:string;name?:string}){const label=useName(field,table,name);return <span className="sync-field"><span>{label}</span><small><code>{field}</code></small></span>;}
function FieldLabel({field,table,name}:{field:string;table?:string;name?:string}){return <>{useName(field,table,name)}</>;}
export function RuleTitle({rule:r}:{rule:SyncRule}){return <>{r.label||(r.field_names?.map(f=>f.name).join('、'))||r.fields?.map((f,i)=><span key={f}>{i?'、':''}<FieldLabel field={f} table={r.table||r.tables?.[0]}/></span>)||'规则信息未保存'}</>;}
export function RuleDetails({rule:r}:{rule:SyncRule}){return <div className="sync-rule-details"><p className="field-hint">表：{r.tables?.join('、')||r.table||'未保存'} · 字段：<code>{r.fields?.join('、')||'未保存'}</code></p><p className="field-hint">工作区：{r.workspace||'未保存'} · 适用范围：{r.scope==='workspace'||r.shop_id==='ALL'?'全部国家及店铺（公共规则）':r.shop_id||'未保存'}</p><p>条件：{r.condition||'本条记录未保存条件说明'}</p><details className="rule-explanation"><summary>更多规则说明</summary><p>{r.summary||'本条记录未保存更多说明'}</p>{r.action&&<p>执行：{r.action}</p>}{r.exceptions&&<p>例外：{r.exceptions}</p>}</details></div>;}
export function RuleRecord({rule}:{rule:SyncRule}){return <div className="database-rule-option"><strong><RuleTitle rule={rule}/></strong><RuleDetails rule={rule}/></div>;}
export function RuleReferences({ids,rules}:{ids:string[];rules:SyncRule[]}){return <>{ids.map(id=>{const rule=rules.find(r=>r.id===id);return rule?<RuleRecord key={id} rule={rule}/>:<p key={id}>历史规则说明未保存<small><code>{id}</code></small></p>;})}</>;}
export function SyncOutcome({title,tone='info',className='',children}:{title:ReactNode;tone?:'info'|'warning';className?:string;children:ReactNode}){return <section className={'sync-outcome '+(tone==='warning'?'notification-warning':'notification-result')+' '+className} role={tone==='warning'?'alert':'status'}><strong>{title}</strong>{children}</section>;}
export function SyncCard({title,subtitle,status,className='',children}:{title:ReactNode;subtitle?:ReactNode;status?:ReactNode;className?:string;children:ReactNode}){return <article className={'sync-card '+className}><header className="panel-heading"><div><h2>{title}</h2>{subtitle&&<p className="field-hint">{subtitle}</p>}</div>{status}</header>{children}</article>;}
export function SyncSection({title,children}:{title:string;children:ReactNode}){return <section className="sync-section"><h3>{title}</h3>{children}</section>;}
export function policyRules(policy:any,workspace?:string,shop_id?:string):SyncRule[]{
 const definitions:SyncRule[]=(policy.rules_display||policy.rules||[]).map((r:any)=>({...r,workspace:r.workspace||workspace,shop_id:r.shop_id||shop_id}));
 const covered=new Set(definitions.flatMap(r=>r.fields||[]));
 const legacy=(policy.fields||[]).filter((f:string)=>!covered.has(f));
 if(legacy.length)definitions.push({id:'saved-fields',table:policy.table||'platform_order_headers_v1',fields:legacy,workspace,shop_id,condition:'本版本未保存条件说明'});
 return definitions;
}
