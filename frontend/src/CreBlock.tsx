import {useEffect,useState} from 'react'
import type {Api} from './types'
import './creblock.css'
import {guidance} from './copyGuidance'
import {ClipPreview} from './CreBlockCase'

export type Block={duration_ms?:number,base?:string,id:string,kind:string,title:string,parts:string[],star:boolean,data:Record<string,string>}
export type Library={history:string[],health:{last?:string,error?:string,month?:string,week?:string,count?:number},items:Block[],online:boolean,latest:string|null}

export function CopyLibrary({api,lib,items,reload,tagTools}:{api:Api;lib:Library;items:Block[];reload:()=>Promise<void>;tagTools:(id:string)=>React.ReactNode}){
 const [error,alert]=useState('')
 const [name,title]=useState(''),[body,write]=useState(''),[busy,wait]=useState(false)
 const [base,revise]=useState(''),[receipt,report]=useState('')
 const byId=new Map(lib.items.map(b=>[b.id,b]))
 async function load(path='',data?:unknown){
   wait(true);alert('')
   try{
    if(data!==undefined){const result=await api('/creblock'+path,data);if(result?.path)report('已恢复 '+result.count+' 块至 '+result.path)}
    await reload()
    if(path===''&&data!==undefined){revise('');title('');write('')}
   }catch(e){alert(String(e))}finally{wait(false)}
 }
 return <section className="vl cb">
 <div className="vl-head"><div><small>口播文案　/　本页 {items.length} 条　·　{!lib?'正在连接本机数据库':lib.online?'Elements 已连接':'硬盘离线，备份暂停'}</small></div>
 <div className="vl-tools"><small>{lib?.latest||'暂无可见备份'}</small><button disabled={busy||!lib?.online} onClick={()=>load('/backup',{})}>立即备份</button><button onClick={()=>load()}>刷新</button></div></div>
 {lib?.health?.error&&<p role="alert">自动备份异常 · {lib.health.error}</p>}
 <details><summary>数据安全中心 · 独立恢复副本</summary><p>最后检查 {lib?.health?.last||'尚无记录'}　周检 {lib?.health?.week}　月度恢复演练 {lib?.health?.month}　{lib?.health?.count} 块</p>
 <p>仅在本机创建新副本，当前数据库保持不变。</p><div className="vl-tools">{lib?.history?.map(n=><button key={n} disabled={busy} onClick={()=>load('/recover/'+n,{})}>恢复 {n}</button>)}</div><p>{receipt}</p></details>
 {error&&<p role="alert">{error}</p>}
 <div className="cb-layout"><div className="vl-grid">{items.map(b=><article key={b.id}>
 <div className="vl-meta"><small>{b.data.层级||b.data['话术']||'口播文案'} · {b.data['状态']||'本机草稿'}</small><button disabled={busy} onClick={()=>load('/star/'+b.id,{})}>{b.star?'★ 已收藏':'☆ 收藏'}</button></div>
 {tagTools(b.id)}
 <CopyContent block={b} api={api} items={lib?.items||[]}/>
 {b.base&&<small>上一版 · {byId.get(b.base)?.title}</small>}

 <button onClick={()=>{revise(b.id);title(b.title);write(b.data['文案']||b.title)}}>编辑副本</button>
 </article>)}{lib&&!items.length&&<p>暂无匹配的文案</p>}</div>
 <aside><strong>{base?'修订文案':'新建口播文案'}</strong>
 {base&&<button onClick={()=>{revise('');title('');write('')}}>取消修订</button>}
 <input placeholder="文案名称" value={name} onChange={e=>title(e.target.value)}/>
 <textarea placeholder="写下口播文案" rows={7} value={body} onChange={e=>write(e.target.value)}/>
 <button disabled={busy||!name.trim()||!body.trim()} onClick={()=>load('',{title:name,text:body,parts:[],base:base||null})}>保存文案</button>
 </aside></div></section>
}

function Contents({block,items,api}:{block:Block;items:Block[];api:Api}){
 const [open,setOpen]=useState(false)
 const [feedback,notify]=useState('')
 if(!block.parts.length||!block.data.层级||block.data.层级==='单句话术')return null
 const lookup=new Map(items.map(x=>[x.id,x]))
 const children=block.parts.map(id=>lookup.get(id)).filter((x):x is Block=>!!x)
 const category=children[0]?.data.层级
 return <details onToggle={e=>setOpen(e.currentTarget.open)}><summary>展开{category} · {children.length}</summary>
 {open&&children.map(x=><div className="cb-child" key={x.id}>
 <small>{x.data.时间}　{x.data.话术}</small>
 <p>{x.title}</p>
 {x.data.层级==='营销段落'&&<p>{x.data.文案}</p>}
 <button onClick={async()=>{try{await navigator.clipboard.writeText(x.data.文案||x.title);notify(x.id)}catch{notify('error')}}}>{feedback===x.id?'已复制':feedback==='error'?'请手动复制':'复制'+category}</button>
 {category==='单句话术'&&x.parts.map(id=>{
   const shot=lookup.get(id)
   return shot?.data.路径?<div className="copy-clip" key={id}>{shot.title}<ClipPreview api={api} path={shot.data.路径}/></div>:null
 })}
 <Contents block={x} items={items} api={api}/>
 </div>)}</details>
}

function CopyContent({block,api,items}:{block:Block;api:Api;items:Block[]}){
 const hint=guidance(block.id)
 const info:Record<string,string|undefined>={...hint,...block.data}
 const sameSource=items.filter(x=>block.data['来源']&&x.data['来源']===block.data['来源'])
 const shots=(block.data['对应镜头']||'').split(/ +/).filter(Boolean)
 const clips=sameSource.filter(x=>x.kind==='REAL'&&x.data['路径']&&shots.includes(x.id.split('-').pop()!)).sort((a,b)=>a.id.localeCompare(b.id))
 const previous=new Set(sameSource.filter(x=>x.id.startsWith('M2-')&&x.base).map(x=>x.base))
 const lines=sameSource.filter(x=>!previous.has(x.id)&&x.kind==='TXT'&&(block.data.层级?x.data.层级==='单句话术':!x.data.层级)).sort((a,b)=>a.id.localeCompare(b.id))
 const i=lines.findIndex(x=>x.id===block.id)
 const [playing,play]=useState(false)
 const {title,data}=block
 const text=data['文案']||title
 const span=data['时间']?.match(/^([\d.]+)–([\d.]+) 秒$/)
 const seconds=span?Number(span[2])-Number(span[1]):0
 const [feedback,setFeedback]=useState('')
 const source=['来源','语言','时间','时间缺口','句号','对应镜头','依据','原记录','原转写','复转对照','画面文字','复核记录'].filter(k=>data[k])
 const details=['可替换项','段落逻辑','次要作用','表达技巧','接续','后接','口型','推荐画面'].filter(k=>info[k])
 async function copy(){
  try{await navigator.clipboard.writeText(text);setFeedback('已复制')}
  catch{setFeedback('请选中原文复制')}
 }
 return <>
  {title!==text&&<small>{title}</small>}
  {data.层级==='完整文案'?<><strong className="copy-line">{data.结构}</strong><details><summary>阅读完整文案</summary><p className="cb-body">{text}</p></details></>:<strong className="copy-line cb-body">{text}</strong>}
  <Contents block={block} items={items} api={api}/>
  <div className="copy-tags">
   {data.类型&&<span>{data.类型}</span>}
   {data['语气']&&<span>{data['语气']}</span>}
   {seconds>0&&<span>{seconds.toFixed(2)} 秒</span>}
  </div>
  {hint.营销意图&&<small className="hint-note">复用参考 · 基于文案推断</small>}
  <dl className="copy-info">{['营销意图','场景','痛点','解决方案','画面依据','可见内容','复用方式','复用建议','改写公式'].map(k=>info[k]&&<div key={k}><dt>{k==='场景'?'适用场景':k}</dt><dd>{info[k]}</dd></div>)}</dl>
  {data.段内位置&&<small>段内第 {data.段内位置} 句 · {data.段落逻辑?'场景与公式取自整段':data.类型?'场景取自全片，公式供改写':'场景与公式取自整段'}</small>}
  {data.全片切入点&&!data.痛点&&<details><summary>全片人群、痛点与解决思路</summary><p>{data.全片切入点}</p></details>}
  {data.质量评分&&<details><summary>编辑检查 · {data.质量评分} · {data.状态}</summary><p>{data.评分说明}</p><p>{data.评分依据}</p></details>}
  {data.证据边界&&<small className="cb-limit">{data.证据边界}</small>}
  {data.使用限制&&<small className="cb-limit">{data.使用限制}</small>}
  {details.length>0&&<details><summary>查看画面建议与表达细节</summary>{details.map(k=><p key={k}><b>{k}　</b>{info[k]}</p>)}</details>}
  {clips.length>0&&<details onToggle={e=>play(e.currentTarget.open)}><summary>关联视频 · {clips.length} 个同期镜头</summary>
    {playing&&clips.map(x=><div className="copy-clip" key={x.id}><span>{x.title}</span><ClipPreview api={api} path={x.data['路径']}/></div>)}
  </details>}
  {block.data.层级!=='营销段落'&&i>=0&&lines.length>1&&<details><summary>查看上下文</summary><small>仅显示已收录的相邻话术，可能有间隔</small>
   {lines.slice(Math.max(0,i-1),i+2).map(x=><p key={x.id}>{x.id===block.id?<b>{text}</b>:x.data['文案']||x.title}</p>)}
  </details>}
  {data['来源']&&<small>独立原声未入库</small>}
  {source.length>0&&<details><summary>来源与复核</summary>{source.map(k=><p key={k}><b>{k}　</b>{data[k]}</p>)}</details>}
  <button className="copy-action" onClick={copy}>{feedback||'复制文案'}</button>
 </>
}
