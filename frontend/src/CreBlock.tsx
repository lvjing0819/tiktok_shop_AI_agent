import {useEffect,useState} from 'react'
import type {Api} from './types'
import CreBlockCase from './CreBlockCase'
import VideoLibrary from './VideoLibrary'
import './creblock.css'

type Block={base?:string,id:string,kind:string,title:string,parts:string[],star:boolean,data:Record<string,string>}
type Library={history:string[],health:{last?:string,error?:string,month?:string,week?:string,count?:number},items:Block[],online:boolean,latest:string|null}
const kinds:Record<string,string>={IDEA:'参考案例',TXT:'口播文案',REAL:'实拍引用',GRP:'组合'}
export default function CreBlock({api}:{api:Api}){
 const [view,setView]=useState<'blocks'|'video'|'audio'>('blocks')
 const sections=[
  {id:'blocks',label:'内容积木'},
  {id:'video',label:'视频'},
  {id:'audio',label:'音频'},
 ] as const
 return <>
  <h2>CreBlock · 积木工厂</h2>
  <nav className="database-view-tabs" aria-label="积木工厂分类">
   {sections.map(section=><button key={section.id} className={view===section.id?'active':''}
    aria-pressed={view===section.id} onClick={()=>setView(section.id)}>{section.label}</button>)}
  </nav>
  <div hidden={view!=='blocks'}><BlockLibrary api={api}/></div>
  {view==='video'&&<VideoLibrary api={api}/>}
  {view==='audio'&&<section className="vl"><p>暂无音频积木。原片口播可通过对应的文案时间码查找。</p></section>}
 </>
}

function BlockLibrary({api}:{api:Api}){
 const [lib,set]=useState<Library>(),[error,alert]=useState(''),[q,query]=useState(''),[tab,filter]=useState('IDEA')
 const [parts,choose]=useState<string[]>([]),[name,title]=useState(''),[body,write]=useState(''),[busy,wait]=useState(false)
 const [locked,lock]=useState(false)
 const [base,revise]=useState(''),[receipt,report]=useState('')
 const items=lib?.items||[],byId=new Map(items.map(b=>[b.id,b]))
 async function load(path='',data?:unknown){
   wait(true);alert('')
   try{
    if(data!==undefined){const result=await api('/creblock'+path,data);if(result?.path)report('已恢复 '+result.count+' 块至 '+result.path)}
    set(await api('/creblock'))
    if(path===''&&data!==undefined){lock(false);revise('');choose([]);title('');write('');filter(parts.length?'GRP':'TXT');query('')}
   }catch(e){alert(String(e))}finally{wait(false)}
 }
 useEffect(()=>{void load()},[api])
 const show=items.filter(b=>(tab==='star'?b.star:tab===b.kind)&&JSON.stringify([b,...b.parts.map(k=>byId.get(k))]).toLowerCase().includes(q.trim().toLowerCase()))
 return <section className="vl cb">
 <div className="vl-head"><div><small>本机积木记录　/　{items.length} 块素材　·　{!lib?'正在连接本机数据库':lib.online?'Elements 已连接':'硬盘离线，备份暂停'}</small></div>
 <div className="vl-tools"><small>{lib?.latest||'暂无可见备份'}</small><button disabled={busy||!lib?.online} onClick={()=>load('/backup',{})}>立即备份</button><button onClick={()=>load()}>刷新</button></div></div>
 {lib?.health?.error&&<p role="alert">自动备份异常 · {lib.health.error}</p>}
 <details><summary>数据安全中心 · 独立恢复副本</summary><p>最后检查 {lib?.health?.last||'尚无记录'}　周检 {lib?.health?.week}　月度恢复演练 {lib?.health?.month}　{lib?.health?.count} 块</p>
 <p>仅在本机创建新副本，当前数据库保持不变。</p><div className="vl-tools">{lib?.history?.map(n=><button key={n} disabled={busy} onClick={()=>load('/recover/'+n,{})}>恢复 {n}</button>)}</div><p>{receipt}</p></details>
 {error&&<p role="alert">{error}</p>}
 <div className="database-view-tabs">{Object.entries({...kinds,star:'收藏'}).map(([k,label])=><button key={k} className={tab===k?'active':''} onClick={()=>filter(k)}>{label}　{items.filter(x=>k==='star'?x.star:x.kind===k).length}</button>)}</div>
 <div className="vl-tools"><input type="search" placeholder="搜索场景、功能、原片编号" value={q} onChange={e=>query(e.target.value)}/><small>匹配 {show.length} 项</small></div>
 <div className="cb-layout"><div className="vl-grid">{show.map(b=><article key={b.id}>
 <div className="vl-meta"><small>{kinds[b.kind]} · {b.data['状态']||'本机草稿'}</small><button disabled={busy} onClick={()=>load('/star/'+b.id,{})}>{b.star?'★ 已收藏':'☆ 收藏'}</button></div>
 {b.kind==='IDEA' && ['7635486785716660453.mp4','7471934126468107546.mp4','7416606784875449652.mp4'].includes(b.data['来源']) ? <CreBlockCase api={api} source={b.data['来源']}
  materials={b.parts.flatMap(id=>{const item=byId.get(id);return item?[item]:[]})}
  locked={locked} add={ids=>choose(current=>[...current,...ids])}/> : <>
 <strong>{b.title}</strong>{Object.entries(b.data).filter(([k,v])=>k!=='状态'&&v).map(([k,v])=><p key={k}><b>{k}　</b>{v}</p>)}
 {b.parts.length>0&&<details><summary>查看组成 · {b.parts.length}</summary>{b.parts.map((k,i)=><p key={i}>{i+1}　{byId.get(k)?.title}</p>)}<button disabled={locked} onClick={()=>choose([...parts,...b.parts])}>拆分到工作台</button></details>}
 {b.base&&<small>上一版 · {byId.get(b.base)?.title}</small>}
 <button disabled={locked} onClick={()=>{revise(b.id);title(b.title);write(b.data['文案']||(b.kind==='TXT'?b.title:''));choose(b.parts.length?[...b.parts]:b.kind==='TXT'?[]:[b.id])}}>另起修订版</button>
 <button disabled={locked} onClick={()=>choose([...parts,b.id])}>＋ 加入组合</button> </>}</article>)}</div>
 <aside><button aria-pressed={locked} onClick={()=>lock(!locked)}>{locked?'解锁组合顺序':'锁定组合顺序'}</button>{base&&<button onClick={()=>revise('')}>取消版本关联 · {byId.get(base)?.title}</button>}<h3>拼搭工作台 · {parts.length}</h3><small>按加入顺序保存，可再次拆分。留空组合可单独存文案。</small>
 {parts.map((k,i)=><div className="cb-part" key={i}><span>{byId.get(k)?.title}</span><button disabled={locked||!i} onClick={()=>{const a=parts.slice();a.splice(i,1);a.splice(i-1,0,k);choose(a)}}>上移</button><button disabled={locked} onClick={()=>choose(parts.filter((_,j)=>j!==i))}>移除</button></div>)}
 <input placeholder="积木名称" value={name} onChange={e=>title(e.target.value)}/><textarea placeholder="写下文案或组合说明" rows={5} value={body} onChange={e=>write(e.target.value)}/>
 <button disabled={busy||!name.trim()||(!parts.length&&!body.trim())} onClick={()=>load('',{title:name,text:body,parts,base:base||null})}>保存{parts.length?'组合':'文案'}</button></aside></div>
 </section>
}
