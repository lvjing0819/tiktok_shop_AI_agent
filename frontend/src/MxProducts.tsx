import {AnalysisPanel,type Analysis} from './ProductAnalysis'
import {useEffect,useRef,useState} from 'react'
import type {Api} from './types'
import './mxProducts.css'

type Offer={id:string;name:string;start:number;end:number;amount?:string;currency:string;level:string}
type Sku={id:string;seller:string;stock:number|null;original?:string;currency:string;image?:string;specs:{name:string;value:string}[];offers:Offer[]}
type Product={imageText?:Record<string,{text:string;labels:string[];note:string;state:string}>;analysis?:Analysis;reviewNeeded?:boolean;id:string;title:string;category:string[];description:string;status:string;brand?:string;main:string[];detail:string[];sizes:string[];skus:Sku[];partial:boolean;attributes:{name:string;values:string[]}[];weight?:{value:string;unit:string};dimensions?:{width:string;height:string;length:string;unit:string}}
type Catalog={products:Product[];summary?:{synced:number;missing:number;promotion_error:string;activities:number;skus:number}}
type Shop={id:string;name:string}
const fmt=(unix:number)=>new Date(unix*1000).toLocaleString('zh-CN',{timeZone:'America/Mexico_City',hour12:false})
const status=(p:Product)=>({ACTIVATE:'在售',DRAFT:'草稿',SELLER_DEACTIVATED:'已下架',PLATFORM_DEACTIVATED:'平台下架'} as Record<string,string>)[p.status]||p.status
const specs=(s:Sku)=>s.specs.map(a=>a.value).join(' / ')
export function offers(s:Sku,now:number){
 return s.offers.filter(o=>o.start<=now&&(!o.end||now<o.end)&&o.currency==='MXN'&&o.amount!=null&&o.amount!==''&&Number.isFinite(Number(o.amount)))
}
function price(values:(string|undefined)[]){
 const list=values.filter(v=>v!=null&&v!==''&&Number.isFinite(Number(v))).map(Number)
 if(!list.length)return '—'
 const lo=Math.min(...list),hi=Math.max(...list)
 return '$'+lo.toFixed(2)+(lo===hi?'':' – $'+hi.toFixed(2))
}
function Photo({api,src,alt}:{api:Api;src?:string;alt:string}){
 const ref=useRef<HTMLSpanElement>(null)
 const [url,set]=useState('')
 useEffect(()=>{
  let live=true,tmp=''
  set('')
  if(!src)return
  const ob=new IntersectionObserver(entries=>{
   if(!entries.some(e=>e.isIntersecting))return
   ob.disconnect()
   api(src,undefined,'GET','blob').then(blob=>{if(live){tmp=URL.createObjectURL(blob);set(tmp)}}).catch(()=>{if(live)set('error')})
  },{rootMargin:'120px'})
  ob.observe(ref.current!)
  return()=>{live=false;ob.disconnect();if(tmp)URL.revokeObjectURL(tmp)}
 },[src,api])
 return <span ref={ref} className="mxPhoto">{!src?'暂无图片':url==='error'?'图片离线':url?<a href={url} target="_blank" rel="noreferrer"><img src={url} alt={alt}/></a>:'加载中…'}</span>
}
export default function MxProducts({api}:{api:Api}){
 const [shops,setShops]=useState<Shop[]>([]),[shop,pick]=useState(''),[catalog,load]=useState<Catalog>()
 const [busy,wait]=useState(false),[err,fail]=useState(''),[q,search]=useState(''),[filter,choose]=useState('全部')
 const [current,select]=useState<Product>(),[now,tick]=useState(Date.now()/1000)
 const dialog=useRef<HTMLDialogElement>(null)
 const root='/creblock/mx/'+shop
 useEffect(()=>{
  api('/creblock/mx/shops').then((s:Shop[])=>{setShops(s);if(s.length)pick(s[0].id);else fail('请先授权墨西哥店铺')}).catch(e=>fail(String(e)))
  const timer=setInterval(()=>tick(Date.now()/1000),30000)
  return()=>clearInterval(timer)
 },[api])
 useEffect(()=>{
  if(!shop)return
  let live=true
  load(undefined);fail('');select(undefined)
  api(root+'/products').then(x=>{if(live)load(x)}).catch(e=>{if(live)fail(String(e))})
  return()=>{live=false}
 },[api,root,shop])
 async function sync(){
  wait(true);fail('')
  try{await api(root+'/sync',{});load(await api(root+'/products'));tick(Date.now()/1000)}
  catch(e){fail(String(e))}finally{wait(false)}
 }
 const thumb=(k:string|undefined,alt:string)=><Photo key={k||alt} api={api} alt={alt} src={k?root+'/images/'+k:undefined}/>
 const summary=catalog?.summary
 const items=catalog?.products||[]
 const active=(p:Product)=>p.status==='ACTIVATE'?p.skus.flatMap(s=>offers(s,now)):[]
 const visible=items.filter(p=>(filter==='全部'||p.analysis?.review===filter||(filter==='待复核'&&(p.reviewNeeded||p.analysis?.review!=='图文可参考'))||(filter==='有活动价'?active(p).length>0:status(p)===filter))&&
   [p.title,p.id,p.brand,p.analysis?.name,p.analysis?.code,p.analysis?.shape,p.analysis?.scene,p.analysis?.pain,p.analysis?.audience,...p.skus.flatMap(s=>[s.id,s.seller,specs(s)])].join(' ').toLowerCase().includes(q.trim().toLowerCase()))
 const original=(s:Sku)=>s.currency==='MXN'?s.original:undefined
 const p=current
 return <section className="mx">
 <div className="filterPanel"><div className="tagrow"><b>墨西哥 · MXN</b>
 <select aria-label="墨西哥店铺" disabled={busy} value={shop} onChange={e=>pick(e.target.value)}>{shops.map(s=><option key={s.id} value={s.id}>{s.name||s.id}</option>)}</select>
 <input aria-label="搜索商品" type="search" placeholder="搜款式、货号、场景、痛点或 SKU" value={q} onChange={e=>search(e.target.value)}/>
 <button disabled={!shop||busy} onClick={sync}>{busy?'正在同步商品、活动与图片…':'同步 TikTok Shop'}</button></div>
 <div className="tagrow">{[...new Set(['全部','在售','有活动价','草稿','图文可参考','待复核','图文冲突',...items.map(status)])].map(f=><button key={f} aria-pressed={f===filter} onClick={()=>choose(f)}>{f}</button>)}<b>{visible.length} 件</b>
 {summary&&<small>全店 {summary.skus} 个 SKU · {summary.activities} 个价格活动 · 墨西哥城时间 {fmt(summary.synced)} 同步</small>}</div>
 <p>原价为折扣前展示价。促销价仅列出同步时匹配且尚未到期的卖家活动，不含优惠券或平台补贴。发布前请重新同步。</p>
 {summary?.promotion_error&&<p role="alert">促销查询失败，价格待核。{summary.promotion_error}</p>}
 {!!summary?.missing&&<p role="alert">{summary.missing} 张图片未缓存，请重试同步。</p>}
 {err&&<p role="alert">{err}</p>}</div>
 {!visible.length&&catalog&&<p>{summary?'没有匹配的商品':'点击同步建立商品档案'}</p>}
 <div className="mxGrid">{visible.map(product=>{
 const discounts=active(product)
 return <article key={product.id}>{thumb(product.main[0],product.title)}
 <div className="mxBody"><small>{status(product)} · {product.skus.length} 个 SKU · {product.detail.length} 张详情图</small>
 {product.analysis&&<div className="mxStyle"><b>{product.analysis.code} {product.analysis.name}</b><small className={product.analysis.review==='图文可参考'?'':'mxWarn'}>{product.analysis.review}</small></div>}
 <h3>{product.title}</h3><p>原价 {price(product.skus.map(original))}</p>
 <b>促销价 {discounts.length?price(discounts.map(o=>o.amount)):product.status==='DRAFT'?'草稿不适用':summary?.promotion_error?'待核':'未匹配'}</b>
 <button onClick={()=>{select(product);dialog.current?.showModal();dialog.current?.scrollTo(0,0)}}>查看产品档案 →</button></div></article>
 })}</div>
 <dialog ref={dialog} aria-label="商品档案" onClose={()=>select(undefined)}>{p&&<>
 <header><b>{status(p)} · {p.id}</b><button onClick={()=>dialog.current?.close()}>关闭 ×</button></header>
 <h2>{p.title}</h2><small>{[p.brand,...p.category].filter(Boolean).join(' / ')} {p.partial&&' · 草稿详情不完整'}</small>
 <AnalysisPanel key={p.id} a={p.analysis} stale={p.reviewNeeded}/>
 {p.imageText && <details><summary>商品图文字与卖点 · {Object.keys(p.imageText).length} 图</summary>
 <p>商家图片声明，中文关键词仅供检索。请对照原图核实参数与功效。</p>
 {Object.entries(p.imageText).sort(([,a],[,b])=>Number(!!b.note)-Number(!!a.note)||b.labels.length-a.labels.length).map(([key,item])=>{
 const source=p.main.includes(key)?'主图 '+(p.main.indexOf(key)+1):p.detail.includes(key)?'详情 '+(p.detail.indexOf(key)+1):p.sizes.includes(key)?'尺码表':'SKU'
 return <details key={key}><summary>{source} · {item.state}　{item.note||[...new Set(item.labels)].join(' / ')}</summary>
 <div className="mxGallery"><div>{thumb(key,source)}</div></div>
 <p style={{whiteSpace:'pre-line'}}>{item.text}</p></details>})}</details>}
 <h3>主图 · {p.main.length}</h3><div className="mxGallery">{p.main.map((k,i)=><div key={i}>{thumb(k,'主图 '+(i+1))}<small>主图 {i+1}{p.analysis?.refs.includes(i+1)?' · 款式依据':''}</small></div>)}</div>
 <h3>规格与价格 · MXN</h3>
 <div className="mxTable"><table><thead><tr>{['规格图','规格','商家 SKU / 平台 ID','库存','原价','促销价','活动与截止时间（墨西哥城）'].map(h=><th key={h}>{h}</th>)}</tr></thead>
 <tbody>{p.skus.map(s=>{
 const promos=p.status==='ACTIVATE'?offers(s,now):[]
 return <tr key={s.id}><td>{s.image&&thumb(s.image,specs(s))}</td><td>{specs(s)}</td><td>{s.seller}<br/><small>{s.id}</small></td><td>{s.stock??'—'}</td><td>{price([original(s)])}</td><td><b>{price(promos.map(o=>o.amount))}</b></td><td>{promos.map(o=><div key={o.id}>{o.level==='PRODUCT'?'整款':'指定 SKU'} · {o.name} · {price([o.amount])}<br/>{o.end?fmt(o.end):'未给出截止时间'}</div>)}{!promos.length&&(summary?.promotion_error?'待核':'—')}</td></tr>
 })}</tbody></table></div>
 {!p.skus.length&&<p>平台未返回 SKU</p>}
 {p.attributes.map((a,i)=><p key={i}>{a.name} · {a.values.join(' / ')}</p>)}
 {p.weight&&<p>包装重量 {p.weight.value} {p.weight.unit}</p>}
 {p.dimensions&&<p>包装尺寸 {p.dimensions.length} × {p.dimensions.width} × {p.dimensions.height} {p.dimensions.unit}</p>}
 {p.description&&<p style={{whiteSpace:'pre-wrap'}}>{p.description}</p>}
 <h3>尺码表与详情图 · {p.sizes.length+p.detail.length}</h3>
 <div className="mxGallery mxDetail">{[...p.sizes,...p.detail].map((k,i)=><div key={i}>{thumb(k,'详情图 '+(i+1))}</div>)}</div>
 </>}</dialog></section>
}
