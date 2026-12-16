import "./databaseNavigation.js";
const root=document.getElementById('shop-auth-preview'),q=id=>root.querySelector('#'+id);
const views=['form-view','waiting-view','confirm-view','done-view'];
let snapshot, current, opener, poll, busy=false;
const flags={MY:'🇲🇾',MX:'🇲🇽',US:'🇺🇸',GB:'🇬🇧',EU:'🇪🇺',KR:'🇰🇷',JP:'🇯🇵',TH:'🇹🇭',SA:'🇸🇦',AU:'🇦🇺',CA:'🇨🇦',TR:'🇹🇷'};
function node(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
async function api(path,body,method='GET'){
 const response=await fetch('/api/shop/'+path,{method,headers:{'Content-Type':'application/json','X-Shop-ID':localStorage.getItem('shop')||'default',...(sessionStorage.getItem('token')?{'Authorization':'Bearer '+sessionStorage.getItem('token')}:{})},...(body?{body:JSON.stringify(body)}:{})});
 const data=await response.json();if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:response.status===401?'工作台已锁定，请先到设置页填写访问令牌。':'授权参数校验失败，请检查国家、应用信息和回调地址。');return data;
}
function view(id){views.forEach(v=>q(v).hidden=v!==id)}
function close(){clearTimeout(poll);q('overlay').hidden=true;q('secret').value='';q('callback-url').value='';opener?.focus()}
function action(text,fn){const b=node('button','link',text);b.onclick=fn;return b}
async function refresh(){snapshot=await api('authorizations');render()}
function render(){
 q('connected').replaceChildren();q('pending').replaceChildren();
 q('country-count').textContent=snapshot.countries.length;
 for(const country of snapshot.countries){
  const section=node('section','country'),head=node('div','country-head'),shops=node('div','shops');
  head.append(node('span','flag',flags[country.country]||'🌐'),node('strong','',country.name),node('span','sub',country.country+' · '+country.shops.length+' 家店铺'),node('span','push status','已授权'),action('＋ 添加店铺',()=>open(country.country)));
  for(const shop of country.shops){const row=node('div','shop'),identity=node('div','',shop.name||'未命名店铺');identity.append(node('div','sub','店铺 ID：'+shop.id));row.append(node('span','shop-icon','▣'),identity,node('span','push sub',(snapshot.connections.find(c=>c.id===shop.connection_id)?.application==='custom'?'其他应用':'项目应用')+' · 已连接'),action('查看详情',()=>details(shop.connection_id)));shops.append(row)}section.append(head,shops);q('connected').append(section)
 }
 if(!snapshot.countries.length)q('connected').append(node('p','','尚未添加已确认的店铺。'));
 for(const market of snapshot.markets.filter(m=>!m.authorized)){const card=node('div','market'),label=node('div','',market.name);label.append(node('div','sub',market.country+' · 未授权'));card.append(node('span','flag',flags[market.country]||'🌐'),label,action('授权',()=>open(market.country)));q('pending').append(card)}
 const pending=snapshot.connections.filter(c=>!['connected','disconnected'].includes(c.status));
 for(const grant of pending){const row=node('div','country-head');row.append(node('span','','待处理连接：'+(grant.note||grant.requested_country||grant.id)+' · '+grant.status),action(grant.status==='pending_confirmation'?'确认店铺':'继续处理',()=>resume(grant)),action('移除',()=>remove(grant.id)));q('connected').append(row)}
}
function open(country='MX'){opener=document.activeElement;current=null;q('country').value=country;q('form-error').textContent='';q('overlay').hidden=false;view('form-view');q('country').focus()}
function resume(grant){opener=document.activeElement;current=grant.id;q('overlay').hidden=false;if(grant.status==='pending_confirmation'){showConfirmation(grant)}else{view('waiting-view');q('waiting-status').textContent=grant.error||'请完成卖家授权；如果已过期，请移除此连接并重新添加。'}}
function showConfirmation(grant){view('confirm-view');q('result-name').textContent=grant.shops.map(s=>s.name||s.id).join('、');q('result-country').textContent=grant.shops.map(s=>s.region+' · '+s.id).join(' / ')}
async function check(){if(!current||q('overlay').hidden)return;try{await refresh();const grant=snapshot.connections.find(c=>c.id===current);if(grant?.status==='pending_confirmation'){showConfirmation(grant);return}q('waiting-status').textContent=grant?.error||'已检查：本机尚未收到授权回调。若 TikTok 中已完成授权，请展开下方说明，将授权结束后地址栏中带 code 和 state 的完整回调地址粘贴到本页，再点“提交验证”。';if(grant?.status==='connecting'||grant?.status==='exchanging')poll=setTimeout(check,3000)}catch(e){q('waiting-status').textContent=e.message}}
function details(id){const grant=snapshot.connections.find(c=>c.id===id);q('notice').replaceChildren(node('span','',`连接状态：${grant.status} · ${grant.note||'无备注'} · ${grant.shops.length} 家店铺。 `),action('移除此授权连接',()=>remove(id)))}
async function remove(id){if(!window.confirm('仅移除此项目中的连接，其下店铺将停止访问。平台远程授权不会撤销。是否继续？'))return;try{await api('authorizations/'+encodeURIComponent(id),null,'DELETE');q('notice').textContent='连接已移除';await refresh()}catch(e){q('notice').textContent=e.message}}
root.querySelector('[data-add]').onclick=()=>open();['close','cancel','done'].forEach(id=>q(id).onclick=close);
q('application').onchange=()=>{const custom=q('application').value==='custom';q('existing').hidden=custom;q('custom').hidden=!custom;q('redirect-field').hidden=!custom;if(!custom)q('secret').value=''};
q('authorize').onclick=async()=>{if(busy)return;busy=true;const button=q('authorize');button.disabled=true;let popup=null;try{q('form-error').textContent='';if(q('application').value==='custom'){const fields=[['key','App Key'],['secret','App Secret'],['service','官方卖家授权链接'],['redirect','已登记的 HTTPS 回调地址']];const missing=fields.filter(([id])=>!q(id).value.trim());if(missing.length)throw new Error('请填写：'+missing.map(([,label])=>label).join('、'));}popup=window.open('about:blank','_blank');if(popup)popup.opener=null;const body={country:q('country').value,application:q('application').value==='custom'?'custom':'project',note:q('note').value};if(body.application==='custom')Object.assign(body,{app_key:q('key').value.trim(),app_secret:q('secret').value,authorization_url:q('service').value.trim(),redirect_uri:q('redirect').value.trim()});const result=await api('authorizations',body,'POST');q('secret').value='';current=result.connection_id;view('waiting-view');q('waiting-status').textContent='等待卖家完成授权…';if(popup){popup.location=result.authorization_url}else{q('waiting-status').replaceChildren(node('span','','浏览器阻止了弹窗。'),Object.assign(node('a','','点击打开 TikTok 授权'),{href:result.authorization_url,target:'_blank',rel:'noopener noreferrer'}))}poll=setTimeout(check,2000)}catch(e){popup?.close();q('form-error').textContent=e.message;q('form-error').scrollIntoView({block:'nearest',behavior:'smooth'})}finally{busy=false;button.disabled=false}};
q('check-auth').onclick=async()=>{clearTimeout(poll);const button=q('check-auth');button.disabled=true;button.textContent='正在检查…';try{await check();if(!q('waiting-view').hidden)q('waiting-view').querySelector('details').open=true;}finally{button.disabled=false;button.textContent='我已完成，检查连接'}};q('back').onclick=()=>{view('form-view')};
q('submit-callback').onclick=async()=>{try{await api('complete-redirect',{callback_url:q('callback-url').value.trim()},'POST');q('callback-url').value='';await check()}catch(e){q('waiting-status').textContent=e.message}};
q('confirm').onclick=async()=>{if(busy)return;busy=true;q('confirm').disabled=true;try{await api('authorizations/'+encodeURIComponent(current)+'/confirm',{},'POST');await refresh();localStorage.setItem('shop-authorizations-changed:'+(localStorage.getItem('shop')||'default'),String(Date.now()));view('done-view')}catch(e){q('result-country').textContent=e.message}finally{busy=false;q('confirm').disabled=false}};
root.addEventListener('keydown',e=>{if(e.key==='Escape')close();if(e.key==='Tab'&&!q('overlay').hidden){const els=[...q('overlay').querySelectorAll('button,input,select,a')].filter(x=>x.getClientRects().length&&!x.disabled);if(e.shiftKey&&document.activeElement===els[0]){e.preventDefault();els.at(-1).focus()}else if(!e.shiftKey&&document.activeElement===els.at(-1)){e.preventDefault();els[0].focus()}}});
refresh().catch(e=>{q('connected').replaceChildren();q('pending').replaceChildren();q('notice').textContent=e.message});

// Same navigation destinations and lock behavior as Agent Hub.
document.getElementById('navHubBtn').onclick=()=>location.assign('/analytics.html?view=hub');
document.getElementById('navDashBtn').onclick=()=>location.assign('/analytics.html?view=dashboard');
document.querySelector('.brand-btn').onclick=()=>location.assign('/analytics.html?view=hub');
document.getElementById('historyBtn').onclick=()=>location.assign('/analytics.html?view=hub&history=1');
document.getElementById('settingsBtn').onclick=()=>location.assign('/?view=settings');
document.getElementById('clearAccessBtn').onclick=()=>{sessionStorage.removeItem('token');location.assign('/?view=settings')};
