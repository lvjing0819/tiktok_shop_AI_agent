import {useEffect,useState} from 'react'
import type {Api} from './types'
import './creblock.css'

type Block={id:string,kind:string,title:string,parts:string[],star:boolean,data:Record<string,string>}
type Library={items:Block[],online:boolean,latest:string|null}
const kinds:Record<string,string>={IDEA:'创意',TXT:'文案',REAL:'实拍',GRP:'组合'}
export default function CreBlock({api}:{api:Api}){
 const [lib,set]=useState<Library>(),[error,alert]=useState(''),[q,query]=useState(''),[tab,filter]=useState('IDEA')
 const [parts,choose]=useState<string[]>([]),[name,title]=useState(''),[body,write]=useState(''),[busy,wait]=useState(false)
 const items=lib?.items||[],byId=new Map(items.map(b=>[b.id,b]))
 async function load(path='',data?:unknown){
   wait(true);alert('')
   try{
    if(data!==undefined)await api('/creblock'+path,data)
    set(await api('/creblock'))
    if(path===''&&data!==undefined){choose([]);title('');write('');filter(parts.length?'GRP':'TXT');query('')}
   }catch(e){alert(String(e))}finally{wait(false)}
 }
 useEffect(()=>{void load()},[api])
 const show=items.filter(b=>(tab==='star'?b.star:tab===b.kind)&&JSON.stringify([b,...b.parts.map(k=>byId.get(k))]).toLowerCase().includes(q.trim().toLowerCase()))
 return <section className="vl cb">
 <div className="vl-head"><div><h2>CreBlock · 积木工厂</h2><small>创意中心　/　{items.length} 块素材　·　{!lib?'正在连接本机数据库':lib.online?'Elements 已连接':'硬盘离线，备份暂停'}</small></div>
 <div className="vl-tools"><small>{lib?.latest||'暂无可见备份'}</small><button disabled={busy||!lib?.online} onClick={()=>load('/backup',{})}>立即备份</button><button onClick={()=>load()}>刷新</button></div></div>
 {error&&<p role="alert">{error}</p>}
 <div className="database-view-tabs">{Object.entries({...kinds,star:'收藏'}).map(([k,label])=><button key={k} className={tab===k?'active':''} onClick={()=>filter(k)}>{label}　{items.filter(x=>k==='star'?x.star:x.kind===k).length}</button>)}</div>
 <div className="vl-tools"><input type="search" placeholder="搜索场景、功能、原片编号" value={q} onChange={e=>query(e.target.value)}/><small>匹配 {show.length} 项</small></div>
 <div className="cb-layout"><div className="vl-grid">{show.map(b=><article key={b.id}>
 <div className="vl-meta"><small>{kinds[b.kind]} · {b.data['状态']||'本机草稿'}</small><button disabled={busy} onClick={()=>load('/star/'+b.id,{})}>{b.star?'★ 已收藏':'☆ 收藏'}</button></div>
 <strong>{b.title}</strong>{Object.entries(b.data).filter(([k,v])=>k!=='状态'&&v).map(([k,v])=><p key={k}><b>{k}　</b>{v}</p>)}
 {b.parts.length>0&&<details><summary>查看组成 · {b.parts.length}</summary>{b.parts.map((k,i)=><p key={i}>{i+1}　{byId.get(k)?.title}</p>)}<button onClick={()=>choose([...parts,...b.parts])}>拆分到工作台</button></details>}
 <button onClick={()=>choose([...parts,b.id])}>＋ 加入组合</button></article>)}</div>
 <aside><h3>拼搭工作台 · {parts.length}</h3><small>按加入顺序保存，可再次拆分。留空组合可单独存文案。</small>
 {parts.map((k,i)=><div className="cb-part" key={i}><span>{byId.get(k)?.title}</span><button disabled={!i} onClick={()=>{const a=parts.slice();a.splice(i,1);a.splice(i-1,0,k);choose(a)}}>上移</button><button onClick={()=>choose(parts.filter((_,j)=>j!==i))}>移除</button></div>)}
 <input placeholder="积木名称" value={name} onChange={e=>title(e.target.value)}/><textarea placeholder="写下文案或组合说明" rows={5} value={body} onChange={e=>write(e.target.value)}/>
 <button disabled={busy||!name.trim()||(!parts.length&&!body.trim())} onClick={()=>load('',{title:name,text:body,parts})}>保存{parts.length?'组合':'文案'}</button></aside></div>
 </section>
}
