import {useState,useEffect,useMemo,useCallback,useRef} from 'react'
import type {Api} from './types'
import {Asset,type Item} from './VideoLibrary'
import {CopyLibrary,type Library,type Block} from './CreBlock'
import {guidance} from './copyGuidance'
import './factoryTags.css'

type Tag={id:number;name:string;aliases:string[];dim:string}
type Dictionary={tags:Tag[];labels:Record<string,Record<string,string>>;stars:string[]}
type Video=Item&{uid:string;prompt?:string}
type Row={id:string;kind:string;title:string;star:boolean;duration?:number;index?:number;block?:Block}
const levels=['全部','完整文案','文案结构','营销段落','单句话术','草稿']
const level=(b?:Block)=>b?.data.层级||(b?.data.来源?'单句话术':'草稿')
const tabs=[['video','视频积木工厂'],['AUDIO','音频积木工厂'],['copy','口播文案积木工厂'],['GRP','复合积木库'],['AVATAR','AI 达人库'],['manage','⚙ 标签管理']]
const view=()=>tabs.find(t=>t[0]===location.hash.slice(1))?.[0]||'video'
function duration(time=''){
 const pair=time.match(/([\d.]+)\s*[–—-]\s*([\d.]+)/)
 return pair?Math.round((+pair[2]- +pair[1])*1000)/1000:undefined
}
export default function Factory({api}:{api:Api}){
 const [tab,go]=useState(view),[lib,setLib]=useState<Library>(),[videos,setVideos]=useState<Video[]>([])
 const [dict,setDict]=useState<Dictionary>({tags:[],labels:{},stars:[]})
 const [error,fail]=useState(''),[offline,setOffline]=useState(false),[busy,setBusy]=useState(false)
 const [includeSource,setIncludeSource]=useState(false)
 const [query,search]=useState(''),[fav,star]=useState(false),[more,expand]=useState(false)
 const [chosen,choose]=useState<number[]>([]),[range,setRange]=useState<number[]>([])
 const [menu,open]=useState(''),[term,find]=useState(''),[draft,check]=useState<number[]>([])
 const [page,turn]=useState(0),[type,setType]=useState('全部'),[sort,order]=useState('')
 const [dim,manage]=useState('目标人群'),[edit,editRow]=useState<Row>(),[tag,editTag]=useState<Tag>(),[merge,setMerge]=useState(false)
 const dialog=useRef<HTMLDialogElement>(null)
 const dims=[...new Set(dict.tags.map(t=>t.dim))]
 const reload=useCallback(async()=>{
   const [library,dictionary]=await Promise.all([api('/creblock'),api('/creblock/tags')])
   setLib(library);setDict(dictionary)
 },[api])
 async function refresh(){
   fail('')
   try{await reload()}catch(e){fail(String(e))}
   const [real,ai]=await Promise.allSettled([api('/video-library'),api('/video-library/ai/index')])
   setVideos([...(real.status==='fulfilled'?real.value.items:[]),...(ai.status==='fulfilled'?ai.value?.items??[]:[])])
   setOffline(real.status==='rejected')
   if(ai.status==='rejected')fail('AI 索引读取失败')
 }
 useEffect(()=>{void refresh()
  const change=()=>{go(view());setBasis('');turn(0);setType('全部');open('')}
  const outside=(e:MouseEvent)=>{if(!(e.target as Element).closest('.facet'))open('')}
  window.addEventListener('hashchange',change);document.addEventListener('click',outside)
  return()=>{window.removeEventListener('hashchange',change);document.removeEventListener('click',outside)}
 },[api])
 const loader=useCallback((i:number)=>api('/video-library/'+(videos[i].uid.startsWith('ai-')?'ai/media/'+videos[i].uid:i),undefined,'GET','blob'),[api,videos])
 async function mutate(data:Record<string,unknown>){
  setBusy(true);fail('')
  try{
   await api('/creblock/tags',data)
   await reload()
   if(data.action==='merge')choose(ids=>[...new Set(ids.map(id=>id===data.tag?Number(data.target):id))])
   dialog.current?.close()
  }catch(e){fail(String(e))}finally{setBusy(false)}
 }
 const rows=useMemo(()=>{
  const stars=new Set(dict.stars)
  const all:Row[]=videos.map((v,index)=>({id:'video:'+v.uid,kind:v.type==='AI原声'?'AUDIO':'video',title:v.title,index,star:stars.has('video:'+v.uid),duration:duration(v.time)}))
  const previous=new Set(lib?.items.filter(b=>b.id.startsWith('M2-')&&b.base).map(b=>b.base))
  for(const b of lib?.items||[])if(!previous.has(b.id)&&['TXT','GRP','AVATAR','AUDIO'].includes(b.kind))
   all.push({id:b.id,kind:b.kind==='TXT'?'copy':b.kind,title:b.title,star:b.star,block:b,duration:b.duration_ms?b.duration_ms/1000:duration(b.data.时间)})
  const lookup=new Map(dict.tags.map(t=>[t.id,t]))
  return all.map(r=>{
   const tags=Object.keys(dict.labels[r.id]||{}).map(k=>lookup.get(+k)).filter((x):x is Tag=>!!x)
   const searchable=tags.filter(t=>includeSource||!dict.labels[r.id][t.id].includes("整片描述"))
   const v=r.index===undefined?undefined:videos[r.index]
   const text=[r.title,v?.path,v?.prompt,v?.note,includeSource?v?.tags:v?.tags?.replace(/^\S+\s+(?=同款限定|通用构图|同结构限定)/,""),r.block?.data.文案,r.block?.data.来源,r.block?.data.营销意图,r.block?.data.场景,r.block?.data.话术,...Object.values(guidance(r.id)),...searchable.flatMap(t=>[t.name,...t.aliases])].join(' ').toLowerCase()
   return {...r,tags,searchable,text}
  })
 },[lib,videos,dict,includeSource])
 const byId=new Map(rows.map(r=>[r.id,r]))
 const selected=dict.tags.filter(t=>chosen.includes(t.id))
 const groups=[...new Set(selected.map(t=>t.dim))]
 function matches(r:typeof rows[number],skip=''){
  return (!fav||r.star)&&r.text.includes(query.trim().toLowerCase())&&(!range.length||(r.duration!==undefined&&r.duration>=range[0]&&r.duration<=range[1]))&&groups.every(k=>k===skip||r.searchable.some(t=>t.dim===k&&chosen.includes(t.id)))
 }
 const hits=rows.filter(r=>matches(r)),local=hits.filter(r=>r.kind===tab)
 const [basis,setBasis]=useState('')
 const reasons=(id:string)=>selected.map(t=>dict.labels[id]?.[t.id]).filter(Boolean)
 const visibleBasis=tab==='video'&&selected.length?basis:''
 const shown=local.filter(r=>!visibleBasis||reasons(r.id).some(x=>x.replace(/^P0 · /,'').startsWith(visibleBasis))).filter(r=>type==='全部'||(tab==='copy'?level(r.block)===type:tab!=='video'||videos[r.index!].type===type))
 if(sort)shown.sort((a,b)=>a.duration==null?1:b.duration==null?-1:(a.duration-b.duration)*Number(sort))
 const current=Math.min(page,Math.max(0,Math.ceil(shown.length/20)-1))
 const reset=()=>{setBasis('');turn(0);setType('全部')}
 const clear=()=>{setIncludeSource(false);choose([]);setRange([]);star(false);search('');reset();open('')}
 function toggle(id:number){check(a=>a.includes(id)?a.filter(x=>x!==id):[...a,id])}
 function tools(id:string){
  const r=byId.get(id)!
  return <div className="tagchips">{r.kind==='video'&&reasons(id).length>0&&<small style={{width:'100%',color:'var(--ab-accent)'}}>匹配依据 · {[...new Set(reasons(id))].join(' / ')}</small>}{r.searchable.map(t=><button key={t.id} title={dict.labels[id][t.id]} onClick={()=>{choose(a=>a.includes(t.id)?a.filter(i=>i!==t.id):[...a,t.id]);reset()}}>{dict.labels[id][t.id]?.includes("候选")?"待核 · ":""}{t.name}</button>)}
  <button onClick={()=>{editRow(r);editTag(undefined);check(r.tags.map(t=>t.id));fail('');dialog.current?.showModal()}}>编辑标签</button>
  {r.kind!=='copy'&&<button disabled={busy} onClick={async()=>{if(r.index!==undefined)await mutate({action:'star',asset:id});else try{await api('/creblock/star/'+id,{});await reload()}catch(e){fail(String(e))}}}>{r.star?'★ 已收藏':'☆ 收藏'}</button>}</div>
 }
 function tagDialog(t?:Tag,m=false){editRow(undefined);editTag(t);setMerge(m);fail('');dialog.current?.showModal()}
 const options=menu?rows.filter(r=>matches(r,menu)):[]
 return <main className="factory" onKeyDown={e=>{if(e.key==='Escape')open('')}}>
 <h1>积木工厂 <small>CreBlock</small><a href="#products" style={{float:"right",fontSize:15}}>产品档案 →</a></h1>
 {error&&<p role="alert">{error}</p>}
 {offline&&<p>视频索引离线，统计仅含已加载的积木。<button onClick={refresh}>重新连接</button></p>}
 {!lib&&<button onClick={refresh}>{error?'重新加载':'正在读取积木…'}</button>}
 {lib&&tab!=='manage'&&<section className="filterPanel">
 <div className="tagrow"><input type="search" placeholder="搜索全部积木、标签或同义词…" value={query} onChange={e=>{search(e.target.value);reset()}}/>
 <b>全库匹配 {hits.length} 项</b><button aria-pressed={fav} onClick={()=>{star(!fav);reset()}}>{fav?'★':'☆'} 仅收藏</button><label><input type="checkbox" checked={includeSource} onChange={e=>{setIncludeSource(e.target.checked);reset()}}/>含整片款式推测</label><button onClick={clear}>清空筛选</button></div>
 <div className="tagrow">{(more?[...dims,'时长']:dims.slice(0,7)).map(k=><div className="facet" key={k}>
 <button aria-expanded={menu===k} aria-pressed={k==='时长'?!!range.length:groups.includes(k)} onClick={()=>{open(menu===k?'':k);check(chosen);find('')}}>{k} ▾</button>
 {menu===k&&<form ref={el=>{if(el){el.style.left='0';const dx=innerWidth-el.getBoundingClientRect().right-12;if(dx<0)el.style.left=dx+'px';if(innerWidth<=760)el.style.left='5vw'}}} className="facetMenu" onSubmit={e=>{
 e.preventDefault()
 if(k==='时长'){const f=new FormData(e.currentTarget);const a=Number(f.get('min')),b=Number(f.get('max'));if(a>b){find('最短时长不能大于最长时长');return}setRange([a,b])}
 else choose(draft)
 reset();open('')
 }}>
 {k==='时长'?<>时长范围（秒）<input required name="min" type="number" min="0" step="any" defaultValue={range[0]??0}/><input required name="max" type="number" min="0" step="any" defaultValue={range[1]??3}/>{term}</>:<>
 <input placeholder={'搜索'+k+'或同义词'} value={term} onChange={e=>find(e.target.value)}/>
 <div className="taglist">{dict.tags.filter(t=>t.dim===k&&[t.name,...t.aliases].join(' ').includes(term)).map(t=><label key={t.id}><input type="checkbox" checked={draft.includes(t.id)} onChange={()=>toggle(t.id)}/>{t.name}<small>{options.filter(r=>r.searchable.includes(t)).length}</small></label>)}</div></>}
 <div className="tagrow"><button type="button" onClick={()=>{if(k==='时长')setRange([]);else choose(selected.filter(t=>t.dim!==k).map(t=>t.id));reset();open('')}}>清空</button><button className="ok">确定</button></div>
 </form>}</div>)}
 <button onClick={()=>{expand(!more);open('')}}>{more?'收起':'更多筛选 ▾'}</button></div>
 <div className="tagchips">{selected.map(t=><button key={t.id} onClick={()=>{choose(chosen.filter(x=>x!==t.id));reset()}}>{t.name} ×</button>)}{!!range.length&&<button onClick={()=>{setRange([]);reset()}}>{range.join('–')} 秒 ×</button>}</div></section>}
 <nav aria-label="积木库">{tabs.map(([id,title])=><a key={id} href={'#'+id} aria-current={tab===id?'page':undefined}>{title} {id!=='manage'&&<em>{id==='video'&&offline?'离线':hits.filter(r=>r.kind===id).length}</em>}</a>)}</nav>
 {lib&&tab==='manage'&&<section className="filterPanel"><div className="tagrow"><select value={dim} onChange={e=>manage(e.target.value)}>{dims.map(k=><option key={k}>{k}</option>)}</select><button className="ok" onClick={()=>tagDialog()}>＋ 新增标签</button></div>
 {dict.tags.filter(t=>t.dim===dim).map(t=><div className="tagrow entry" key={t.id}><b>{t.name}</b><span>同义词　{t.aliases.join('、')||'—'}</span><small>{rows.filter(r=>r.tags.includes(t)).length} 项</small><button onClick={()=>tagDialog(t)}>编辑</button><button onClick={()=>tagDialog(t,true)}>合并</button></div>)}</section>}
 {lib&&tab!=='manage'&&<div className="tagrow summary"><strong>匹配 {shown.length} 项</strong>
 {tab==='copy'&&levels.map(k=><button key={k} aria-pressed={k===type} onClick={()=>{setType(k);turn(0)}}>{k} {local.filter(r=>k==='全部'||level(r.block)===k).length}</button>)}
 {tab==='video'&&['全部','短片','成组参考','关键帧','AI原片','AI片段'].map(k=><button key={k} aria-pressed={k===type} onClick={()=>{setType(k);setBasis('');turn(0)}}>{k} {local.filter(r=>k==='全部'||videos[r.index!].type===k).length}</button>)}
 {tab==='video'&&selected.length>0&&<select aria-label="匹配依据" value={visibleBasis} onChange={e=>{setBasis(e.target.value);turn(0)}}><option value="">全部匹配依据</option>{[...new Set(local.flatMap(r=>reasons(r.id).map(x=>x.replace(/^P0 · /,'').split(' · ')[0])))].map(x=><option key={x}>{x}</option>)}</select>}
 <select value={sort} onChange={e=>{order(e.target.value);turn(0)}}><option value="">默认排序</option><option value="1">时长升序</option><option value="-1">时长降序</option></select>
 <button onClick={refresh}>刷新</button>
 {shown.length>20&&<><button disabled={!current} onClick={()=>turn(current-1)}>上一页</button>{current+1} / {Math.ceil(shown.length/20)}<button disabled={(current+1)*20>=shown.length} onClick={()=>turn(current+1)}>下一页</button></>}</div>}
 {lib&&<div hidden={tab!=='copy'}><CopyLibrary api={api} lib={lib} items={tab==='copy'?shown.slice(current*20,current*20+20).map(r=>r.block!):[]} reload={reload} tagTools={tools}/></div>}
 {lib&&tab!=='copy'&&tab!=='manage'&&<section className="vl">{!shown.length&&<p>当前库暂无匹配素材，可切换到有结果的工厂。</p>}
 <div className="vl-grid">{shown.slice(current*20,current*20+20).map(r=>r.index!==undefined?<Asset key={r.id} row={videos[r.index]} load={loader} index={r.index}>{tools(r.id)}</Asset>:<article key={r.id}><strong>{r.title}</strong>{r.block?.parts.map((id,i)=><small key={i}>{lib.items.find(b=>b.id===id)?.title}</small>)}{tools(r.id)}</article>)}</div></section>}
 <dialog className="filterPanel" ref={dialog} onClose={()=>{editRow(undefined);editTag(undefined);setMerge(false);fail('')}}>
 <form key={edit?.id||tag?.id||'new'} onSubmit={e=>{
 e.preventDefault();const f=new FormData(e.currentTarget)
 void mutate(edit?{action:'assign',asset:edit.id,tags:draft}:merge?{action:'merge',tag:tag?.id,target:Number(f.get('target'))}:{action:'save',dim,tag:tag?.id,name:f.get('name'),aliases:String(f.get('aliases')).split(/[、，,]/)})
 }}>
 <h3>{edit?'编辑标签 · '+edit.title:merge?'合并标签 · '+tag?.name:tag?'编辑标签':'新增标签 · '+dim}</h3>
 {edit?<div className="taglist">{dims.map(k=><details key={k} open={k===dims[0]||dict.tags.some(t=>t.dim===k&&draft.includes(t.id))}><summary>{k}</summary>{dict.tags.filter(t=>t.dim===k).map(t=><label key={t.id}><input type="checkbox" checked={draft.includes(t.id)} onChange={()=>toggle(t.id)}/>{t.name}<small>{dict.labels[edit.id]?.[t.id]}</small></label>)}</details>)}</div>:merge?<><p>所有关联将转入目标标签，原名保留为同义词。</p><select name="target" required defaultValue=""><option value="" disabled>选择目标标签</option>{dict.tags.filter(t=>t.dim===dim&&t.id!==tag?.id).map(t=><option value={t.id} key={t.id}>{t.name}</option>)}</select></>:<>标准名称<input required name="name" maxLength={48} defaultValue={tag?.name}/>同义词（逗号分隔）<input name="aliases" defaultValue={tag?.aliases.join('，')}/></>}
 {error&&<p role="alert">{error}</p>}<div className="tagrow"><button type="button" onClick={()=>dialog.current?.close()}>取消</button><button disabled={busy} className="ok">{merge?'确认合并':'保存'}</button></div></form></dialog>
 </main>
}
