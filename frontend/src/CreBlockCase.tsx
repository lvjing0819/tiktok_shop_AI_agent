import {useEffect, useState} from 'react'
import type {Api} from './types'

export type CaseMaterial = {
 id: string
 kind: string
 title: string
 data: Record<string,string>
}

const cases: Record<string,{title:string; use:string; pieces:[string,string][]; limits:string}> = {
 '7635486785716660453.mp4': {
  title:'束腰怎么脱？两段画面就能讲清',
  use:'适合回答排扣式束腰怎么脱。可配新旁白「从上往下逐排解开，再把两边拉开。」',
  pieces:[['S004','操作：看到手指沿排扣向下移动'],['S005','结果：两翼分开，确认束腰已经打开']],
  limits:'原片同期口播讨论腰围和健康。这两段建议只借用画面。新款须为同类前排扣结构。',
 },
 '7471934126468107546.mp4': {
  title:'从久坐吐槽切到后脱结构',
  use:'适合做「连体衣上厕所怎么脱」的开头。先交代久坐人群，再用一句顾虑引出后片。',
  pieces:[['S010','开头：工位坐姿交代目标人群'],['L010','问题：把穿脱顾虑说具体'],['L013','转折：点出后脱设计'],['S017','细节：展示后片']],
  limits:'原片片段可以交代后脱结构。需要展示完整的下拉和回位时，先找已有的同款操作镜头。',
 },
 '7416606784875449652.mp4': {
  title:'长指甲怎么操作底裆暗扣',
  use:'适合讲底扣怎么解、怎么穿。先给手部动作，再讲先预扣、再套腿的顺序。',
  pieces:[['S066','起手：手指捏住扣件'],['S067','操作：打开底扣'],['L064','穿法提示：先扣好'],['L065','下一步：再套入双腿']],
  limits:'原片把这个扣子当作便利设计。复用片段时保留这个语境，适用款式为同类底扣结构。',
 },
}

export function ClipPreview({api,path}:{api:Api;path:string}){
 const [open,setOpen]=useState(false)
 const [url,setUrl]=useState('')
 const [error,setError]=useState('')
 useEffect(()=>{
  if(!open)return
  let active=true
  let objectUrl=''
  async function load(){
   try{
    const {items}=await api('/video-library')
    const index=items.findIndex((item:{path:string})=>item.path===path)
    if(index<0)throw Error('素材索引里找不到这段镜头。')
    const blob=await api('/video-library/'+index,undefined,'GET','blob')
    if(active){objectUrl=URL.createObjectURL(blob);setUrl(objectUrl)}
   }catch(e){if(active)setError(String(e))}
  }
  void load()
  return ()=>{active=false;if(objectUrl)URL.revokeObjectURL(objectUrl)}
 },[api,open,path])
 if(!open)return <button onClick={()=>setOpen(true)}>预览</button>
 if(error)return <small role="alert">{error}</small>
 return url?<video src={url} controls playsInline preload="metadata"/>:<small>正在读取镜头…</small>
}

export default function CreBlockCase({api,source,materials,locked,add}:{
 api:Api;source:string;materials:CaseMaterial[];locked:boolean;add:(ids:string[])=>void
}){
 const example=cases[source]
 if(!example)return null
 const picks=example.pieces.flatMap(([key,reason])=>{
  const material=materials.find(item=>item.id.endsWith('-'+key))
  return material?[{material,reason}]:[]
 })
 if(!picks.length)return null
 return <>
  <strong>{example.title}</strong>
  <p>{example.use}</p>
  <ol className="cb-case-picks">{picks.map(({material,reason})=><li key={material.id}>
   <p><b>{reason}</b></p>
   <p>{material.title} <small>· 原片 {material.data['时间']}{material.kind==='TXT'?' · 转写待核':''}</small></p>
   <div className="cb-case-tools">
    {material.kind==='REAL'&&material.data['路径']&&<ClipPreview api={api} path={material.data['路径']}/>}
    <button disabled={locked} onClick={()=>add([material.id])}>加入工作台</button>
   </div>
  </li>)}</ol>
  <small>{example.limits}</small>
  {picks.length===example.pieces.length&&<button disabled={locked} onClick={()=>add(picks.map(row=>row.material.id))}>加入以上 {picks.length} 项</button>}
  <details><summary>原始拆解与全部引用 · {materials.length} 项</summary>
   {materials.map(item=><p key={item.id}>{item.data['时间']} · {item.title}</p>)}
  </details>
 </>
}
