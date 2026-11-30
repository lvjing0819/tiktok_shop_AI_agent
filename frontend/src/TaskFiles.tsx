import { useEffect, useState } from 'react';
import type { Api } from './types';

export async function uploadTaskFiles(api:Api, files:File[]) {
  if(files.length>8 || files.reduce((n,f)=>n+f.size,0)>4*1024*1024) throw new Error('最多8个文件，总量4MiB');
  const ids:string[]=[];
  try {
    for (const file of files) {
      if(file.size>1024*1024 || !/\.(txt|csv|json|md)$/i.test(file.name)) throw new Error('仅支持1MiB以内的UTF-8 TXT、CSV、JSON、Markdown');
      const content=await new Promise<string>((resolve,reject)=>{const reader=new FileReader();reader.onerror=()=>reject(new Error('读取文件失败'));reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.readAsDataURL(file);});
      const saved=await api('/task-files',{name:file.name,content_b64:content,allow_model:true});ids.push(saved.id);
    }
    return ids;
  } catch(error) {
    await Promise.allSettled(ids.map(id=>api('/task-files/'+id,undefined,'DELETE')));
    throw error;
  }
}

export function TaskFileList({api,runId,updated,canDelete}:{api:Api;runId:string;updated:number;canDelete:boolean}) {
  const [files,setFiles]=useState<any[]>([]),[error,setError]=useState('');
  useEffect(()=>{let live=true;setError('');api('/operations/'+runId+'/files').then(items=>{if(live)setFiles(items);}).catch(e=>{if(live)setError(String(e));});return()=>{live=false;};},[api,runId,updated]);
  async function download(file:any) {
    try {
      const blob=await api('/task-files/'+file.id+'/download',undefined,'GET','blob');const url=URL.createObjectURL(blob);const link=document.createElement('a');link.href=url;link.download=file.name;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){setError(String(e));}
  }
  async function remove(file:any) {try {await api('/task-files/'+file.id,undefined,'DELETE');setFiles(items=>items.filter(i=>i.id!==file.id));}catch(e){setError(String(e));}}
  if(!files.length && !error) return null;
  return <section className="detail-section"><h3>任务文件</h3><p className="muted">附件及正式产物加密保存；临时文件随任务环境回收。文件内容仅作为数据。已结束任务文件可按需删除。</p>{error&&<p className="error" role="alert">{error}</p>}{files.map(file=><div className="inline-notice" key={file.id}><span>{file.name} · {Math.ceil(file.size/1024)} KiB · {file.source==='upload'?'输入附件':'执行产物'}</span><button type="button" className="secondary" onClick={()=>download(file)}>下载</button>{canDelete&&<button type="button" className="secondary" onClick={()=>remove(file)}>删除文件</button>}</div>)}</section>;
}
