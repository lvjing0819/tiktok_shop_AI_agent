// Shared existing-header entries. No second app shell or duplicate bell.
const actions=document.querySelector('.header-actions');
if(actions){
 if(!actions.querySelector('[data-database-link]')){
  const link=document.createElement('a');link.className='exit-btn';link.href='/?view=database';link.textContent='数据库';link.dataset.databaseLink='true';actions.insertBefore(link,actions.lastElementChild);
 }
 const db=actions.querySelector('[data-database-link]');
 if(db && !actions.querySelector('.vl-menu')){
  const menu=document.createElement('details');menu.className='vl-menu';
  const heading=document.createElement('summary');heading.className='exit-btn';heading.textContent='数据库';
  const choices=document.createElement('div');db.textContent='数据库目录';
  const videos=document.createElement('a');videos.href='/?view=video-library';videos.textContent='视频素材数据库';
  db.replaceWith(menu);choices.append(db,videos);menu.append(heading,choices);
  document.addEventListener('click',e=>{if(!menu.contains(e.target))menu.open=false;});
  menu.addEventListener('keydown',e=>{if(e.key==='Escape'){menu.open=false;heading.focus();}});
 }
 let bell=actions.querySelector('[data-notification-link]');
 if(!bell){bell=document.createElement('a');bell.className='exit-btn';bell.href='/?view=notifications';bell.dataset.notificationLink='true';bell.textContent='通知';bell.setAttribute('aria-label','通知中心');actions.insertBefore(bell,actions.lastElementChild);}
 const headers={'X-Shop-ID':localStorage.getItem('shop')||'default'};
 const token=sessionStorage.getItem('token');if(token)headers.Authorization='Bearer '+token;
 fetch('/api/database/notifications',{headers}).then(r=>{if(!r.ok)throw Error();return r.json();}).then(data=>{
  bell.textContent=data.pending_count>0?'通知 '+data.pending_count:'通知';bell.setAttribute('aria-label','通知中心，'+data.pending_count+'个待处理事件');
 }).catch(()=>{});
}
