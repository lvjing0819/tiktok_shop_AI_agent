import test from 'node:test'
import assert from 'node:assert/strict'
import {JSDOM} from 'jsdom'
import {build} from 'esbuild'

test('CreBlock shares selection, tag counts and synonyms across tabs', async()=>{
 const dom=new JSDOM('<div id="root"></div>',{url:'http://localhost/creblock.html#copy',runScripts:'outside-only'})
 const w=dom.window,d=w.document
 w.IntersectionObserver=class {observe(){} disconnect(){}}
 w.fetch=async url=>({ok:true,json:async()=>({
  '/api/creblock':{items:[{id:'a',title:'句子',kind:'TXT',parts:[],data:{}}],online:false},
  '/api/video-library/ai/index':{items:[]},
  '/api/video-library':{items:[{uid:'v',title:'镜头',category:'01_自身痛点',type:'短片',path:'a.mp4'}]},
  '/api/creblock/tags':{tags:[{id:1,name:'上厕所',dim:'生活场景',aliases:['如厕']},{id:2,name:'久坐',dim:'生活场景',aliases:[]},{id:3,name:'收腹',dim:'产品功能',aliases:[]},{id:4,name:'长袖',dim:'袖型',aliases:[]}],labels:{a:{1:'测试'},'video:v':{2:'测试',3:'测试',4:'P0 · 款式候选 · 整片描述'}},stars:[]}
 })[url]})
 const result=await build({entryPoints:['src/factory.tsx'],bundle:true,write:false,outdir:'dist',define:{'process.env.NODE_ENV':'"production"'}})
 w.eval(result.outputFiles.find(f=>f.path.endsWith('.js')).text)
 const pause=()=>new Promise(r=>setTimeout(r,35))
 const click=async el=>{assert.ok(el);el.click();await pause()}
 const counts=()=>Array.from(d.querySelectorAll('nav em'),x=>x.textContent)
 try{
  for(let i=0;i<30&&!d.querySelector('.facet');i++)await pause()
  assert.deepEqual(counts(),['1','0','1','0','0'])
  await click(d.querySelector('.facet button'))
  for(const el of d.querySelectorAll('.taglist input'))await click(el)
  await click(d.querySelector('.facetMenu .ok'))
  assert.deepEqual(counts(),['1','0','1','0','0'])
  await click(d.querySelectorAll('.facet>button')[1])
  await click(d.querySelector('.taglist input'))
  await click(d.querySelector('.facetMenu .ok'))
  assert.deepEqual(counts(),['1','0','0','0','0'])
  await click(d.querySelector('nav a'))
  assert.equal(d.querySelectorAll('.vl-preview').length,1)
  assert.equal(d.querySelectorAll('.filterPanel>.tagchips button').length,3)
  await click(d.querySelector('.filterPanel .tagrow button:last-child'))
  const input=d.querySelector('input[type=search]')
  Object.getOwnPropertyDescriptor(w.HTMLInputElement.prototype,'value').set.call(input,'如厕')
  input.dispatchEvent(new w.Event('input',{bubbles:true}));await pause()
  assert.deepEqual(counts(),['0','0','1','0','0'])
  Object.getOwnPropertyDescriptor(w.HTMLInputElement.prototype,'value').set.call(input,'长袖')
  input.dispatchEvent(new w.Event('input',{bubbles:true}));await pause()
  assert.equal(counts()[0],'0')
  await click(d.querySelector('.tagrow label input[type=checkbox]'))
  assert.equal(counts()[0],'1')
 }finally{w.close()}
})
