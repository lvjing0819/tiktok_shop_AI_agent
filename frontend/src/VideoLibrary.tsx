import {useEffect, useRef, useState} from "react";
import type {Api} from "./types";
import {Icon} from "./ui";
import "./videoLibrary.css";

export type Item = {prompt?:string;id:string;category:string;type:string;title:string;note:string;time:string;tags:string;path:string};
type Catalog = {source:string;items:Item[]};
const types=["短片","成组参考","关键帧"];
const categories="自身痛点 其他产品痛点 产品功能细节 穿着过程 效果展示 前后对比 生活穿搭场景 情绪反应 购买顾虑 悬念揭秘 转场动作 成交引导".split(" ").map((c,i)=>String(i+1).padStart(2,"0")+"_"+c);
type Load = (i:number)=>Promise<Blob>;

export function Asset({row,load,index,children}:{row:Item;load:Load;index:number;children?:React.ReactNode}){
  const ref=useRef<HTMLElement>(null);
  const [url,setUrl]=useState(""), [failed,setFailed]=useState(false);
  useEffect(()=>{
    let live=true,src="";
    setUrl("");setFailed(false);
    const observer=new IntersectionObserver(([entry])=>{
      if(!entry.isIntersecting)return;
      observer.disconnect();
      load(index).then(blob=>{
        if(live){src=URL.createObjectURL(blob);setUrl(src);}
      }).catch(()=>{if(live)setFailed(true)});
    },{rootMargin:"200px"});
    observer.observe(ref.current!);
    return ()=>{live=false;observer.disconnect();if(src)URL.revokeObjectURL(src)};
  },[load,index]);
  return <article ref={ref}>
    <div className="vl-preview" style={row.type==="AI原声"?{aspectRatio:"auto",minHeight:72}:undefined}>{failed ? "文件不可用，请重新连接" : !url ? "加载中…" : row.type==="AI原声" ? <audio controls src={url} style={{width:"100%"}} aria-label={row.title}/> : row.type==="关键帧" ?
      <a href={url} target="_blank" rel="noreferrer"><img src={url} alt={row.title} onError={()=>setFailed(true)}/></a> :
      <video src={url+"#t=0.08"} controls playsInline muted loop preload="metadata" aria-label={row.title} onError={()=>setFailed(true)} onPlay={e=>document.querySelectorAll(".vl video").forEach(v=>{if(v!==e.currentTarget)(v as HTMLVideoElement).pause()})}/>}</div>
    <div className="vl-meta"><span>{row.category.slice(3)}</span><small>#{row.id}</small></div>
    <strong>{row.title}</strong><small>{row.time}</small><p>{row.note}</p>
    {url&&!failed&&<a className="vl-save" href={url} download={row.path.split("/").pop()}><Icon name="download" size={15}/>保存{row.type}</a>}
    {row.prompt&&<details><summary>生成提示词 · 文件名摘录</summary><p>{row.prompt}</p><button onClick={()=>navigator.clipboard.writeText(row.prompt!)}>复制摘录</button></details>}
    {children}
  </article>;
}

export default function VideoLibrary({api}:{api:Api}){
  const [catalog,setCatalog]=useState<Catalog>(),[load,setLoad]=useState<Load>();
  const [kind,setKind]=useState(types[0]),[cat,setCat]=useState(""),[q,setQ]=useState(""),[page,setPage]=useState(0);
  const [status,setStatus]=useState("正在读取移动硬盘…");
  const input=useRef<HTMLInputElement>(null),version=useRef(0);
  async function refresh(){
    const id=++version.current;
    setCatalog(undefined);setStatus("正在读取移动硬盘…");
    try{
      const data=await api("/video-library");
      if(id!==version.current)return;
      if(!Array.isArray(data.items))throw Error();
      setLoad(()=> (i:number)=>api("/video-library/"+i,undefined,"GET","blob"));
      setCatalog(data);setPage(0);
    }catch{if(id===version.current)setStatus("未自动连接。请选择 Elements 中的 shapewear-video-database 文件夹，文件仅在本机读取。")}
  }
  useEffect(()=>{refresh();return ()=>{version.current++}},[api]);
  async function select(files:File[]){
    if(!files.length)return;
    const id=++version.current;
    try{
      const map=new Map(files.map(f=>[f.webkitRelativePath.split("/").slice(1).join("/").normalize(),f]));
      const data=JSON.parse(await map.get("素材索引.json")!.text()) as Catalog;
      if(!Array.isArray(data.items)||!data.items.every(i=>typeof i.path==="string"&&/\.(jpg|mp4)$/i.test(i.path)))throw Error();
      if(version.current!==id)return;
      setLoad(()=>async(i:number)=>{const file=map.get(data.items[i].path.normalize());if(!file)throw Error();return file});
      setCatalog(data);setPage(0);
    }catch{setCatalog(undefined);setStatus("未找到有效的素材索引，请选择包含素材索引.json 的根目录。")}
  }
  const rows=(catalog?.items||[]).map((r,i)=>({r,i}));
  const filtered=rows.filter(({r})=>r.type===kind&&(!cat||cat===r.category)&&[r.title,r.id,r.tags,r.note,r.path].join(" ").toLowerCase().includes(q.trim().toLowerCase()));
  const size=20;
  return <section className="vl">
    <div className="vl-head"><div><h2>塑身衣素材库</h2><small>{catalog ? catalog.source+" · "+rows.length+" 项素材" : status}</small></div>
    <div className="vl-tools"><button onClick={refresh}><Icon name="refresh" size={15}/>刷新</button>
    <button onClick={()=>input.current?.click()}>选择素材目录</button>
    <input hidden type="file" multiple ref={node=>{input.current=node;node?.setAttribute("webkitdirectory","")}} onChange={e=>{select(Array.from(e.target.files||[]));e.target.value=""}}/></div></div>
    {catalog&&<>
    <div className="database-view-tabs">{types.map(t=><button key={t} className={kind===t?"active":""} onClick={()=>{setKind(t);setPage(0)}}>{t}　{rows.filter(x=>x.r.type===t).length}</button>)}</div>
    <div className="vl-tools"><input type="search" placeholder="搜索动作、标签或编号" aria-label="搜索素材" value={q} onChange={e=>{setQ(e.target.value);setPage(0)}}/>
    <select aria-label="素材类别" value={cat} onChange={e=>{setCat(e.target.value);setPage(0)}}><option value="">全部类别</option>{categories.map(c=><option key={c} value={c}>{c.replace("_"," · ")}</option>)}</select>
    <small>共 {filtered.length} 项</small>
    {filtered.length>size&&<><button disabled={!page} onClick={()=>setPage(page-1)}>上一页</button><small>{page+1} / {Math.ceil(filtered.length/size)}</small><button disabled={(page+1)*size>=filtered.length} onClick={()=>setPage(page+1)}>下一页</button></>}</div>
    {!filtered.length&&<p>暂无匹配的{kind}，请切换类型或筛选条件。</p>}
    <div className="vl-grid">{filtered.slice(page*size,page*size+size).map(({r,i})=><Asset key={r.path} row={r} index={i} load={load!}/>)}</div>
    </>}
  </section>
}
