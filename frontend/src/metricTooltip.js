import './metricTooltip.css';

// One viewport-positioned tooltip avoids clipping inside cards and tables.
let active, bubble;
const tooltipId='metric-help-tooltip';
function hide(){
  if(active?.getAttribute('aria-describedby')===tooltipId)active.removeAttribute('aria-describedby');
  active=null;
  bubble?.remove();bubble=null;
}
function show(target){
  if(!target?.dataset.metricHelp)return;
  if(active===target)return;
  hide();active=target;
  bubble=document.createElement('div');bubble.id=tooltipId;bubble.className='metric-tooltip';
  bubble.setAttribute('role','tooltip');bubble.textContent=target.dataset.metricHelp;
  document.body.append(bubble);target.setAttribute('aria-describedby',tooltipId);
  const rect=target.getBoundingClientRect(),box=bubble.getBoundingClientRect(),gap=8;
  const left=Math.max(gap,Math.min(rect.left,window.innerWidth-box.width-gap));
  const below=rect.bottom+gap;
  const top=below+box.height<=window.innerHeight-gap?below:Math.max(gap,rect.top-box.height-gap);
  bubble.style.left=left+'px';bubble.style.top=top+'px';
}
function trigger(event){return event.target instanceof Element?event.target.closest('[data-metric-help]'):null}
document.addEventListener('pointerover',event=>{const target=trigger(event);if(target)show(target)});
document.addEventListener('pointerout',event=>{if(active&&trigger(event)===active&&!(event.relatedTarget instanceof Node&&active.contains(event.relatedTarget))&&document.activeElement!==active)hide()});
document.addEventListener('focusin',event=>{const target=trigger(event);if(target)show(target);else hide()});
document.addEventListener('focusout',event=>{if(trigger(event)===active)hide()});
document.addEventListener('keydown',event=>{if(event.key==='Escape')hide()});
document.addEventListener('click',event=>{const target=trigger(event);if(target)show(target)});
window.addEventListener('resize',hide);
document.addEventListener('scroll',hide,true);
