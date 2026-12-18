import {createRoot} from 'react-dom/client'
import {useEffect,useState} from 'react'
import MxProducts from './MxProducts'
import CreBlock from './BrickFactory'
import type {Api} from './types'

const api:Api = async (path,body,method,responseType)=>{
 const token=sessionStorage.getItem('token')
 const response=await fetch('/api'+path,{
  method:method??(body===undefined?'GET':'POST'),
  headers:{'Content-Type':'application/json','X-Shop-ID':localStorage.getItem('shop')||'default',
   ...(token?{Authorization:'Bearer '+token}:{})},
  body:JSON.stringify(body)
 })
 if(!response.ok){
  const error=await response.json().catch(()=>null)
  throw Error(error?.detail||'请求失败 '+response.status)
 }
 return responseType==='blob'?response.blob():response.json()
}
function FactoryPage(){
 const [products,show]=useState(location.hash==='#products')
 useEffect(()=>{
  const change=()=>show(location.hash==='#products')
  window.addEventListener('hashchange',change)
  return()=>window.removeEventListener('hashchange',change)
 },[])
 return products?<main className="factory"><h1>产品档案 <small>CreBlock</small></h1>
  <p><a href="#video">← 返回素材积木工厂</a></p><MxProducts api={api}/></main>:<CreBlock api={api}/>
}
createRoot(document.getElementById('root')!).render(<FactoryPage/>)
