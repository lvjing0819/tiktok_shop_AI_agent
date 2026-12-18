import {useState} from 'react'

export type Analysis={
 name:string;code:string;review:string;refs:number[];shape:string;claim:string;audience:string;scene:string;
 pain:string;hook:string;shot:string;avoid:string;motion:string
}
export function AnalysisPanel({a,stale}:{a?:Analysis;stale?:boolean}){
 const [message,set]=useState('')
 if(!a||stale)return <p>{stale?'商品资料已更新，请重新核对款式与证据。':'暂无分析'}</p>
 const usable=a.review==='图文可参考'
 const conflict=['图文冲突','证据不足'].includes(a.review)
 const prompt='墨西哥成年女达人，居家自然光，9:16 手机固定机位，单镜头，自然站姿，无文字。参照本商品主图 '+a.refs.join('、')+'。'+a.shape+'。'+a.motion+'。只展示穿搭，不改变衣物结构，不生成开合过程或夸张的前后变化。'
 const fields=[
  ['图片所见',a.shape],['商家描述与待核项',a.claim],
  ...(!conflict?[
   ['目标人群建议',a.audience],['生活场景',a.scene],['用户痛点假设',a.pain],
   ['墨西哥西语开场建议',a.hook]]:[]),
  ['实拍选镜',a.shot],['排除与限制',a.avoid],
  ...(!conflict?[
   ['AI 达人提示词',prompt],
   ['真实性检查','实拍不露脸、不保留中英文字幕。颜色可变，主款的袖型、肩带、裤型、开合要与证据一致。仅凭商品图不能承诺减围、舒适度或健康效果。']]:[])
 ]
 return <section className="mxAnalysis">
  <div className="tagrow"><b>{a.code} {a.name}</b><strong className={usable?'':'mxWarn'}>{a.review}</strong>
  {usable&&<button onClick={async()=>{try{
   await navigator.clipboard.writeText([a.code+' '+a.name,...fields.map(([k,v])=>k+' · '+v)].join('\n'))
   set('已复制')}catch{set('请选中文字复制')}
  }}>复制创作参考</button>}<small role="status">{message}</small></div>
  <p>{a.refs.length?'证据见主图 '+a.refs.join('、'):'缺少可用主图'} · {usable?'商家图文核对，未经实物验证':'仅供核对，暂不用于成片'}</p>
  <dl>{fields.map(([k,v])=><div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>
 </section>
}
