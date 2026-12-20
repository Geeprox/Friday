import {arlRuntimePresentation} from './arl-status.js';
import {safetyEventTitle} from './safety-event-labels.js';
const h=(tag,text,attrs={})=>{const n=document.createElement(tag);if(text!=null)n.textContent=String(text);for(const[k,v]of Object.entries(attrs))n.setAttribute(k,v);return n;};
const add=(n,...children)=>{n.append(...children);return n;};
const button=(text,run,attrs={})=>{const n=h('button',text,{type:'button',...attrs});n.onclick=run;return n;};
const icon=name=>h('span',null,{class:'icon icon-'+name,'aria-hidden':'true'});
const service=(label,state,text)=>({label,state,text});
const reviews={visual:'画面复核',sound:'声音复核'};

function automaticService(rules){
 const row=(state,text)=>service('自动任务',state,text);
 if(!rules)return row('unknown','未更新');
 if(rules.worker_failure)return row('warning','需要检查');
 if(!rules.available)return row('waiting','未就绪');
 if(rules.automatic_enabled===false)return row('off','已暂停');
 if(rules.task_attention?.items?.length)return row('warning','需要检查');
 if(rules.clock?.scheduled_count>0&&rules.clock.state==='recovering')return row('waiting','定时任务恢复中');
 if(rules.worker_running===false)return row('waiting','正在启动');
 if(rules.active_rule_count===0&&!rules.pending_count&&!rules.queued_count)return row('off','暂无待运行任务');
 if(rules.execution_state==='ready')return row('on','运行中');
 return row('waiting',({manual:'手动控制中',sleeping:'睡眠模式',starting:'正在启动'}[rules.execution_state]||'等待家庭状态'));
}

function reviewServices(worker){
 if(!worker?.owned||worker.capture_enabled===false||worker.state==='unavailable')return [];
 return Object.entries(reviews).flatMap(([review,label])=>{
  const value=worker.safety_review?.[review];
  const states={
   waiting_input:['waiting',review==='visual'?'等待画面':'等待声音'],
   waiting:['waiting','等待复核'],running:['on','运行中'],paused:['off','已暂停'],
   delayed:['degraded','复核延迟'],resource_limited:['degraded','资源不足'],
   recovering:['degraded','正在恢复'],unavailable:['warning','暂不可用'],
  };
  return Object.hasOwn(states,value)?[{...service(label,...states[value]),review}]:[];
 });
}

function cameraReading(session){
 const live=session.state==='live',detecting=live&&session.recognition==='running';
 const ms=detecting&&Number.isFinite(session.latency_ms)&&session.latency_ms>=0?session.latency_ms:null;
 const reading=(state,text)=>({id:session.camera,state,text,ms,detecting});
 if(session.state==='shutter_closed')return reading('off','已关闭');
 if(['stale','unavailable','failed'].includes(session.state))return reading('warning','画面中断');
 if(session.recognition==='recovering')return reading('recovering','感知恢复中');
 if(!detecting)return reading('waiting',({connecting:'正在连接',stopped:'待命',live:'等待识别'})[session.state]||'状态未更新');
 if(session.view_state==='limited')return reading('limited','视角受限');
 if(session.view_state==='adjusting')return reading('waiting','视角调整中');
 return ms>1000?reading('limited','处理较慢'):reading('on','识别中');
}

function perceptionService(worker) {
 const row=(state,text)=>service('家庭感知',state,text);
 if(!worker)return row('unknown','未更新');
 if(!worker.configured)return row('off','未启用');
 if(worker.capture_enabled===false)return row('off','已暂停');
 if(worker.recovery_pending)return row('warning','需要检查');
 const unavailable=['unavailable','failed'].includes(worker.state);
 if(!worker.owned)return unavailable?row('degraded','暂不可用'):row('waiting','待命');
 const sessions=(Array.isArray(worker.camera_sessions)?worker.camera_sessions:[])
  .filter(session=>typeof session?.camera==='string'&&session.camera);
 if(!sessions.length)return unavailable?row('degraded','暂不可用'):row('unknown','未更新');
 if(new Set(sessions.map(s=>s.camera)).size!==sessions.length)return row('unknown','未更新');
 const lanes=sessions.map(cameraReading);
 const open=lanes.filter(s=>s.state!=='off');
 if(!open.length)return {...row('off','镜头已关闭'),lanes};
 const active=open.filter(s=>s.detecting),waiting=open.filter(s=>!s.detecting);
 const interrupted=waiting.find(s=>s.state==='warning');
 const recovering=waiting.find(s=>s.state==='recovering');
 const measured=active.filter(s=>s.ms!==null);
 const slowest=measured.reduce((latest,s)=>!latest||s.ms>latest.ms?s:latest,null);
 const slow=slowest?.ms>1000;
 const limited=active.find(s=>s.state==='limited'||s.state==='waiting');
 const source=interrupted||recovering||waiting[0]||(slow?slowest:limited);
 let summary;
 if(active.length) {
  const count=waiting.length?active.length+' / '+open.length:active.length;
  summary=row(interrupted||recovering||limited?'degraded':waiting.length?'waiting':'on',count+' 台感知中');
 }else{
  summary=interrupted?row('degraded','暂不可用'):recovering?row('degraded','正在恢复'):row('waiting','等待画面');
 }
 return {...summary,lanes,source:source?{camera:source.id,text:source.text}:null,
  latency:slowest?{ms:slowest.ms,slow,multiple:measured.length>1}:null};
}

function voiceService(worker){
 if(!worker)return service('语音交互','unknown','未更新');
 if(!worker.configured)return service('语音交互','off','未启用');
 if(worker.voice_input===false||worker.interaction_enabled===false||worker.capture_enabled===false)return service('语音交互','off','已暂停');
 if(!worker.owned)return service('语音交互','waiting','待命');
 const sources=(Array.isArray(worker.voice_sessions)?worker.voice_sessions:worker.home?[worker.home]:[]).filter(s=>s?.enabled===true);
 if(!sources.length)return service('语音交互','waiting','待命');
 const failed=s=>s.voice==='unavailable'||s.audio_input?.status==='unavailable'||s.audio_analysis?.status==='unavailable';
 const ready=s=>['ready','transcribing'].includes(s.voice)&&!failed(s);
 const healthy=sources.filter(ready).length;
 if(sources.some(failed))return service('语音交互','warning',healthy?'部分可用':'暂不可用');
 if(healthy===sources.length)return service('语音交互','on',sources.some(s=>s.voice==='transcribing')?'处理中':'已就绪');
 if(healthy)return service('语音交互','waiting','部分就绪');
 if(sources.some(s=>s.voice==='loading_local_models'))return service('语音交互','waiting','正在准备');
 if(sources.every(s=>s.voice==='paused'))return service('语音交互','off','已暂停');
 if(sources.some(s=>!['not_started','stopped','paused'].includes(s.voice)))return service('语音交互','unknown','未更新');
 return service('语音交互','waiting','待命');
}
export function homeServiceSummary({worker=null,infrastructure=null,rules=null,arl=null,simulated=false}={}){
 const rows=[perceptionService(worker),voiceService(worker)];
 rows.push(automaticService(rules));
 if(worker?.configured){const recording=worker.safety_recording,state=recording?.state;rows.push(service('异常记录',worker.capture_enabled===false?'off':!worker.owned?'waiting':state==='unavailable'?'warning':state==='off'?'off':state==='ready'?'on':['saving','recovering'].includes(state)?'waiting':'unknown',worker.capture_enabled===false?'已暂停':!worker.owned?'待命':({unavailable:'需要检查',off:'已暂停',ready:'已就绪',saving:'正在保存',recovering:'正在恢复'}[state]||'未更新')));}
 const agent=arl?arlRuntimePresentation(arl):null;
 rows.push(service('智能服务',!agent?'unknown':agent.connected?'on':['disabled','sdk_missing','not_running'].includes(agent.state)?'off':['disconnected','unsafe_configuration'].includes(agent.state)?'warning':'waiting',!agent?'未更新':agent.connected?'已连接':['disabled','sdk_missing','not_running'].includes(agent.state)?'未启用':({registering:'正在连接',handshake_required:'尚未连接',upgrade_required:'需要更新'}[agent.state]||agent.label)));
 rows.push(...reviewServices(worker));
 const issue=worker?.infrastructure_failure||infrastructure?.failure||rows.some(r=>r.state==='warning');
 const degraded=rows.some(r=>r.state==='degraded');
 const unknown=rows.some(r=>r.state==='unknown');
 return {rows,label:simulated?'示例运行状态':issue?'有服务需要检查':degraded?'部分服务受影响':unknown?'部分状态未更新':rows.some(r=>r.state==='on')?'按配置运行中':'按配置待命',state:issue||degraded?'warning':unknown?'unknown':'on'};
}
export function homeAttention(devices,events=[],runs=[],recording=null,proposals=[],taskAttention=null){
 const items=[];
 if(recording?.state==='unavailable')items.push({key:'safety-recording',title:recording.dropped>0?'有提醒未能保存':recording.unconfirmed>0?'有提醒的保存结果待核对':recording.partial>0?'有提醒画面未完整保存':'提醒记录暂不可用',detail:recording.unconfirmed>0?'查看记录与本机存储':recording.partial>0?'查看已保存的记录':'检查本机存储',priority:0,page:'Safety'});
 for(const event of events.filter(e=>e.review==='unreviewed'&&!e.simulated).slice(0,3))items.push({key:'safety:'+event.id,eventId:event.id,title:safetyEventTitle(event,{includePerson:false}),detail:(event.kind==='fall'?event.person_name:null)||event.camera_name||'查看事件与关键画面',priority:0,page:'Safety'});
 for(const proposal of proposals.filter(p=>typeof p.id==='string'&&/^[a-f0-9]{64}$/.test(p.id)&&Date.parse(p.expires_at)>Date.now()).slice(0,8))items.push({key:'proposal:'+proposal.id,proposalRef:proposal.id,title:'有一项语音任务待确认',detail:proposal.task_review?.title||'核对任务后启用',priority:1,page:'Ask Home'});
 for(const d of devices){
  if(d.available===false){items.push({key:'device:'+d.id,title:d.name+'暂时不可用',detail:d.room,priority:2,device:d});continue;}
  const battery=(d.readings||[]).find(r=>r.available!==false&&r.value!=null&&r.device_class==='battery'&&Number.isFinite(Number(r.value))&&Number(r.value)<=20);
  if(battery)items.push({key:'battery:'+d.id,title:d.name+'电量偏低',detail:String(battery.value)+(battery.unit||'%')+' · '+d.room,priority:1,device:d});
 }
 if(taskAttention?.available===true&&Array.isArray(taskAttention.items)){
  for(const item of taskAttention.items.filter(item=>/^[a-f0-9]{64}$/.test(item.id)&&['missed','not_executed','unconfirmed'].includes(item.kind)))items.push({key:'task:'+item.id,attentionId:item.id,title:item.title||'自动任务',detail:({missed:'错过执行时间 · 重新安排',not_executed:'本次未执行 · 查看安排',unconfirmed:'执行结果待核对 · 查看详情'})[item.kind],priority:2,page:'Automations'});
 }else for(const run of runs.filter(r=>['failed','unknown_outcome'].includes(r.status)).slice(0,2))items.push({key:'task:'+run.id,title:run.status==='failed'?'有任务未能完成':'有任务结果需要核对',detail:'查看任务记录',priority:2,page:'Automations'});
 return items.sort((a,b)=>a.priority-b.priority);
}
export function mountHomeStatus(root,{api,go,devices=[],simulated=false,onDevice=()=>go('Devices'),onCamera=()=>go('Cameras')}={}){
 let alive=true,busy=false,controller=null,timer=null,expiry=null,currentDevices=devices,latest=null;
 const section=h('section',null,{class:'home-runtime','aria-label':'Friday 运行状态'}),status=h('span','正在读取',{class:'runtime-overall',role:'status'}),list=h('dl',null,{class:'runtime-services'}),resources=h('div',null,{class:'runtime-resources'});
 const heading=h('h2','Friday',{tabindex:'-1'});
 section.append(add(h('div',null,{class:'home-aside-heading'}),heading,button(null,()=>go('Settings'),{'aria-label':'Friday 设置',class:'quiet-icon'})),status,list,resources);
 section.querySelector('button').append(icon('settings'));
 const perceptionTitle=h('dt','家庭感知',{tabindex:'-1'}),perceptionValue=h('dd');
 const sourceDetail=h('dd',null,{class:'runtime-camera-detail'});
 const cameraRows=new Map();
 function drawCameras(lanes=[]){
  sourceDetail.hidden=!lanes.length;
  const wanted=new Set(lanes.map(lane=>lane.id));
  for(const [id,row] of cameraRows)if(!wanted.has(id)){
   if(document.activeElement===row.open)perceptionTitle.focus({preventScroll:true});
   row.open.remove();cameraRows.delete(id);
  }
  lanes.forEach(({id,state,text,ms},index)=>{
   let row=cameraRows.get(id);
   if(!row){
    const name=h('span',null,{class:'runtime-camera-name'}),value=h('small');
    const open=add(button(null,()=>onCamera(id),{class:'runtime-camera-open'}),icon('video'),name,value,icon('chevron-right'));
    row={name,value,open};cameraRows.set(id,row);
   }
   const {open,name,value}=row;
   const caption=currentDevices.find(d=>d.kind==='camera'&&d.id===id)?.name||'镜头 '+(index+1);
   const detail=ms===null?text:text+' · '+Math.round(ms)+' ms';
   if(name.textContent!==caption)name.textContent=caption;
   if(value.textContent!==detail)value.textContent=detail;
   open.dataset.state=state;
   open.setAttribute('aria-label','查看'+caption+'，'+detail);
   if(sourceDetail.children[index]!==open)sourceDetail.insertBefore(open,sourceDetail.children[index]||null);
  });
 }
 const perception=add(h('div',null,{class:'runtime-perception'}),perceptionTitle,perceptionValue,sourceDetail);
 list.append(perception);
 const serviceRows=new Map();
 for(const [label,review] of [['语音交互'],['自动任务'],['异常记录'],['智能服务'],
    ...Object.entries(reviews).map(([review,label])=>[label,review])]){
  const open=review?()=>go('Safety',{review}):label==='自动任务'?()=>go('Automations',{automationTab:'owned'}):null;
  const value=h(open?'span':'dd');
  const control=open?add(button(null,open,{class:'runtime-review-open'}),value,icon('chevron-right')):null;
  const group=add(h('div',null,open?{class:'runtime-review'}:{}),h('dt',label),control?add(h('dd'),control):value);
  serviceRows.set(label,{group,value,control});
  list.append(group);
 }
 const meters=['CPU','内存'].map(label=>{
  const value=h('strong','—'),meter=h('meter',null,{min:0,max:100,'aria-label':label+'使用率'});
  resources.append(add(h('div',null,{class:'runtime-resource'}),add(h('div'),h('span',label),value),meter));
  return {value,meter};
 });
 const latency=h('p',null,{class:'runtime-latency',hidden:''});resources.append(latency);
 const attention=h('section',null,{class:'home-attention','aria-label':'需要关注'}),count=h('span','',{class:'attention-count'}),items=h('div',null,{class:'home-attention-items'});
 const attentionTitle=h('h2','需要关注',{tabindex:'-1'}),rows=new Map(),emptyMessage=h('p');
 const emptyIcon=icon('check'),empty=add(h('div',null,{class:'home-attention-empty'}),emptyIcon,emptyMessage);
 const more=button(null,()=>{attention.dataset.expanded=String(attention.dataset.expanded!=='true');updateDisclosure();},{class:'home-attention-expand text-button'});
 function updateDisclosure(){
  const expanded=attention.dataset.expanded==='true';
  const text=expanded?'收起提醒':'展开 '+rows.size+' 项提醒';
  const styles='home-attention-expand text-button'+(rows.size>4?' has-overflow':'');
  if(more.textContent!==text)more.textContent=text;
  if(more.getAttribute('aria-expanded')!==String(expanded))more.setAttribute('aria-expanded',String(expanded));
  if(more.className!==styles)more.className=styles;
 }
 function openNotice(item){
  if(item.proposalRef){try{sessionStorage.setItem('Friday.taskReview',item.proposalRef);}catch{}go('Ask Home');}
  else if(item.device)onDevice(item.device);
  else if(item.eventId)go(item.page,{eventId:item.eventId});
  else if(item.attentionId)go(item.page,{attentionId:item.attentionId});
  else go(item.page);
 }
 function drawNotices(notices,report,pending){
  const keys=new Set(notices.map(item=>item.key)),active=document.activeElement,hadFocus=items.contains(active);
  for(const [key,entry] of rows)if(!keys.has(key)){entry.row.remove();rows.delete(key);}
  if(notices.length)empty.remove();
  else {
   const message=report?(report.events?'暂无需要你处理的事项':'事件记录暂未更新'):(pending?'正在更新待处理事项…':'提醒暂未更新');
   if(emptyMessage.textContent!==message)emptyMessage.textContent=message;
   emptyIcon.hidden=!report?.events;
   if(!items.contains(empty))items.append(empty);
  }
  notices.forEach((item,index)=>{
   let entry=rows.get(item.key);
   if(!entry){
    const title=h('strong'),detail=h('small');
    const row=button(null,()=>openNotice(entry.item),{class:'home-attention-item'});
    row.append(icon(item.priority===0?'alert-circle':item.device?'devices':'clock'),add(h('span'),title,detail),icon('chevron-right'));
    entry={row,title,detail};rows.set(item.key,entry);
   }
   entry.item=item;
   entry.row.dataset.priority=item.priority;
   if(entry.title.textContent!==item.title)entry.title.textContent=item.title;
   if(entry.detail.textContent!==item.detail)entry.detail.textContent=item.detail;
   if(items.children[index]!==entry.row)items.insertBefore(entry.row,items.children[index]||null);
  });
  if(notices.length>1){
   updateDisclosure();
   if(!items.contains(more))items.append(more);
  }else more.remove();
  const total=notices.length?String(notices.length):'';
  if(count.textContent!==total)count.textContent=total;
  if(hadFocus){
   if(!items.contains(active)||active.offsetParent===null)attentionTitle.focus({preventScroll:true});
   else if(document.activeElement!==active)active.focus({preventScroll:true});
  }
 }
 attention.append(add(h('div',null,{class:'home-aside-heading'}),attentionTitle,count),items);
 root.append(section,attention);
 let resourceExpiry=null;
 function drawResources(sample){
  clearTimeout(resourceExpiry);
  const age=sample?Date.now()-Date.parse(sample.sampled_at):NaN;
  const validFor=Math.min(15,sample?.valid_for_seconds||0)*1000;
  const fresh=sample?.available&&Number.isFinite(age)&&age>=-2000&&age<validFor;
  const cpu=fresh&&Number.isFinite(sample.cpu_percent)?sample.cpu_percent:null;
  const used=fresh&&Number.isFinite(sample.memory_used_bytes)?sample.memory_used_bytes:null,total=fresh&&Number.isFinite(sample.memory_total_bytes)?sample.memory_total_bytes:null;
  const gib=1073741824;
  const readings=[[cpu==null?'—':cpu.toFixed(0)+'%',cpu],[used==null||!total?'—':(used/gib).toFixed(1)+' / '+(total/gib).toFixed(0)+' GB',used==null||!total?null:used/total*100]];
  readings.forEach(([text,ratio],index)=>{
   const {value,meter}=meters[index];
   if(value.textContent!==text)value.textContent=text;
   meter.hidden=ratio==null;
   if(ratio!=null){
    const measured=String(Math.max(0,Math.min(100,ratio)));
    if(meter.getAttribute('value')!==measured)meter.setAttribute('value',measured);
   }
  });
  // 按采样时间到期，迟到的服务状态不能为旧读数续时。
  if(fresh)resourceExpiry=setTimeout(()=>drawResources(null),validFor-Math.max(0,age));
 }
 function draw(report,pending=false){
  const summary=homeServiceSummary({...report,simulated});
  if(status.textContent!==summary.label)status.textContent=summary.label;
  status.dataset.state=summary.state;
  const [camera,...otherServices]=summary.rows;
  perception.dataset.state=camera.state;
  if(perceptionValue.textContent!==camera.text)perceptionValue.textContent=camera.text;
  drawCameras(camera.lanes);
  for(const [label,{group,value,control}] of serviceRows){
   const row=otherServices.find(item=>item.label===label);
   if(!row&&control&&document.activeElement===control)heading.focus({preventScroll:true});
   group.hidden=!row;
   if(!row)continue;
   group.dataset.state=row.state;
   if(value.textContent!==row.text){
    value.textContent=row.text;
    control?.setAttribute('aria-label','查看'+label+'，'+row.text);
   }
  }
  latency.hidden=!camera.latency;
  if(camera.latency){
   const {ms,slow,multiple}=camera.latency;
   const label=slow?'画面处理较慢 · ':multiple?'最慢画面处理 ':'画面处理 ';
   const text=label+Math.round(ms)+' ms';
   if(latency.textContent!==text)latency.textContent=text;
   latency.dataset.state=slow?'degraded':'on';
  }
  latest=report;
  updateNotices(report,pending);
 }
 function updateNotices(report,pending){
  drawNotices(homeAttention(report?currentDevices:[],report?.events?.events||[],report?.rules?.runs||[],report?.worker?.owned?report.worker.safety_recording:null,report?.proposals?.proposals||[],report?.rules?.task_attention),report,pending);
 }
 async function refresh(force=false){
  if(!alive||busy||(!force&&document.hidden))return;busy=true;controller=new AbortController();
  const timeout=setTimeout(()=>controller?.abort(),7000);
  try{
   const paths={worker:'/api/embodied/status?home=true',rules:'/api/rules/core/runtime',events:'/api/embodied/safety/events',proposals:'/api/home-flow/task-proposals'};
   const report={};
   async function read(path){
    try{return await api(path,undefined,{signal:controller.signal});}
    catch{return null;}
   }
   // 三组独立提交。已返回的本机读数和服务状态都不等待另一组。
   const metrics=read('/api/home/resources').then(sample=>{
    if(alive)drawResources(controller.signal.aborted?null:sample);
   });
   const services=Promise.all(Object.entries(paths).map(async([key,path])=>{
    report[key]=await read(path);
   })).then(()=>{
    if(!alive)return;
    draw(report);
    clearTimeout(expiry);expiry=setTimeout(()=>{if(alive)draw(null);},16000);
   });
   const agent=read('/api/settings/arl/status').then(value=>{
    report.arl=value;
    if(alive&&latest===report)draw(report);
   });
   await Promise.all([metrics,services,agent]);
  }finally{clearTimeout(timeout);busy=false;}
 }
 const visibility=()=>{if(!document.hidden)void refresh();};
 document.addEventListener('visibilitychange',visibility);
 drawResources(null);draw(null,true);void refresh(true);timer=setInterval(()=>void refresh(),10000);
 return{refresh:()=>refresh(true),update(next){
  currentDevices=next;
  if(alive&&latest)updateNotices(latest,false);
 },dispose(){alive=false;latest=null;controller?.abort();document.removeEventListener('visibilitychange',visibility);clearInterval(timer);clearTimeout(expiry);clearTimeout(resourceExpiry);section.remove();attention.remove();}};
}
