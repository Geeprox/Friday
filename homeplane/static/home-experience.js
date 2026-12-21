import {mountCameraConnection} from './camera-connection.js';
import {mountConnectionSetup,mountCameraSetup} from './connection-setup.js';
import {mainDeviceControls} from './device-controls.js';
import {mountFurnishing} from './home-furniture.js';
import {mountHouse} from './house-model.js';
import {directPower,powerOperation,placedDevice,inLayoutRoom} from './house-appearance.js';
import {deviceThumbnails} from './device-models.js';
import {mountAutomations} from './automations.js';
import {mountAutomationCatalog} from './automations-catalog.js';
import {mountSpeechOutput} from './speech-output.js';
import {mountRecognitionDebug} from './recognition-debug.js';
import {mountCameraPrivacy} from './camera-privacy.js';
import {mountRecordings} from './protected-recordings.js';
import {arlPresentation,arlRuntimePresentation} from './arl-status.js';
import {mountHomeStatus} from './home-status.js';
const h=(tag,text,attrs={})=>{const n=document.createElement(tag);if(text!=null)n.textContent=text;for(const[k,v]of Object.entries(attrs))n.setAttribute(k,v);return n;};
const add=(n,...children)=>{children.forEach(c=>c&&n.append(c));return n;};
const ico=name=>h('span',null,{class:'icon icon-'+name,'aria-hidden':'true'});
const btn=(text,run,attrs={})=>{const n=h('button',text,{type:'button',...attrs});n.addEventListener('click',run);return n;};
// 局域网 HTTP 页面可能缺少 randomUUID。每次用户操作仍须有独立的去重标识。
const controlEventId=()=>crypto.randomUUID?.()??Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');
const api=async(path,body,options={})=>{const r=await fetch(path,{...options,...(body===undefined?{}:{method:'POST',body:JSON.stringify(body)}),headers:{...options.headers,'Content-Type':'application/json'}});const d=await r.json();if(!r.ok)throw Error(d.detail||d.code||'连接暂时不可用');return d;};
const names={humidifier:'除湿与加湿',water_heater:'热水',trigger:'动作按键',light:'灯光',switch:'开关',cover:'窗帘',climate:'空调',camera:'摄像头',fan:'风扇',vacuum:'清洁',sensor:'环境',binary_sensor:'传感器',media_player:'影音',lock:'门锁'};
const marks={humidifier:'temperature',water_heater:'temperature',trigger:'adjustments-horizontal',light:'bulb',switch:'plug',cover:'adjustments-horizontal',climate:'air-conditioning',camera:'video',fan:'devices',vacuum:'devices',sensor:'temperature',binary_sensor:'devices',media_player:'player-play',lock:'door'};
const visualMark=d=>({ceiling_vent:'ceiling-vent',power_supply:'plug',led_strip:'light-strip',pendant:'pendant',downlight:'downlight',spotlight:'spotlight'}[d.presentation?.fixture]||(d.kind==='binary_sensor'&&d.readings?.some(r=>r.device_class==='door')?'door':marks[d.kind])||'devices');
const modeNames={off:'关闭',cool:'制冷',heat:'制热',auto:'自动',heat_cool:'自动冷暖',dry:'除湿',fan_only:'送风',on:'开启',open:'打开',closed:'关闭',opening:'正在打开',closing:'正在关闭',locked:'已上锁',unlocked:'未上锁',playing:'正在播放',paused:'已暂停',idle:'待机',buffering:'正在缓冲'};
const messageNames={reported_match:'已更新',accepted:'已发送，正在等待设备返回',unknown_outcome:'已发送，设备尚未回报结果',unauthorized:'设备连接状态已变化，请刷新后重试',stale_input:'正在更新设备状态，请稍后再试',source_conflict:'设备状态刚刚变化，请重试',unsupported:'设备不支持这项操作',offline_dependency:'家庭连接已中断',expired_request:'操作已过期'};
function coverNotice(c){
 const a=c.attributes;
 if(c.kind!=='cover'||!c.available||c.pending||!a?.cover_diagnostic)return '';
 const code=Number.isInteger(a.cover_status_code)?' '+a.cover_status_code:'';
 const reading=Number.isFinite(a.reported_position)?'设备上报 '+a.reported_position+'%':'位置待确认';
 if(a.cover_diagnostic==='fault')return '设备报错'+code+' · '+reading;
 if(a.cover_diagnostic==='unknown')return reading+' · 未知状态码'+code;
 return reading+' · 故障状态待更新';
}
const stateText=c=>c.pending?'待更新':!c.available?'设备离线':coverNotice(c)||(modeNames[c.value]??String(c.value??(c.kind==='cover'?'位置待确认':'等待状态上报')));
// 跨页面共享正在执行的控制项，不保存或重放指令。
const pendingTargets=new Set(),targetViews=new Set();
function notifyTargets(){for(const refresh of targetViews)refresh();}
export function mountExperience(root,{page,go,showConnection=()=>{},handoff=null,entityLabel,roomName,legacyConnections,legacyRules,openEvidenceRecording,archiveSettings=()=>{},requestArchiveSettings=false,onArchiveSettingsOpened=()=>{},developerMode=false,setDeveloperMode=()=>{},attentionId=null,automationTab=null,recordingCamera=null,onOpenArchiveSettings}){
 let recognitionDebug=null;
 let automationView=null;
 let cameraPrivacy=null;
 let cameraConnection=null;
 let connectionSetup=null;let connectionDraw=0;
 let recordingsView=null,homeStatus=null,speechOutput=null;
 let thumbnails=null;
 function deviceImage(d){
  try{
   thumbnails??=deviceThumbnails();
   const surface=thumbnails.render(d);surface.classList.add('device-model-image');return surface;
  }catch(_){return ico(visualMark(d));}
 }
 let alive=true,data=null,room='全部',category=page==='Devices'?'active':'全部',query='',selected=null,model=null,timer=null,busy=false,interactions=null;
 let loadVersion=0,loadAbort=null,hasDrawn=false;
 const view=add(h('div',null,{class:'experience','data-page':page}));root.append(view);
 let listSlot=null,inspectorSlot=null,modelSlot=null,spatialScene=null,spacePanel=null,spatialRoom=null,spatialRoomId=null,spatialDevice=null,placementNotice=null,placementSaving=false;
 let spatialTrigger=null,inspectorTrigger=null;
 let visibleRows=null,visibleRoomKey=null;
 let previewStop=null,layoutDialog=null;
 const requestedPositions=new Map();
 let cameraStates=new Map();
 async function readCamera(id,fresh=false){
  const scope=cameraStates,saved=scope.get(id);
  if(!fresh&&saved&&Date.now()-saved.at<15000)return saved.value;
  const value=await api(`/api/embodied/cameras/${id}/power`);
  scope.set(id,{value,at:Date.now()});return value;
 }
 async function wakeCamera(id){
  const scope=cameraStates,state=await readCamera(id,true);
  if(!alive||scope!==cameraStates)throw Error('camera_source_changed');
  if(state.enabled)return {...state,status:'reported_match'};
  const value=await api(`/api/embodied/cameras/${id}/power`,{enabled:true,revision:state.revision,event_id:controlEventId()});
  scope.delete(id);
  if(value.status==='reported_match')scope.set(id,{value,at:Date.now()});
  return value;
 }
 const toast=(text,error=false,persistent=false)=>{let n=document.getElementById('home-toast');if(!n){n=h('div',null,{id:'home-toast',role:'status','aria-live':'polite'});document.body.append(n);}n.replaceChildren(h('span',text));if(error)n.append(btn('关闭',()=>n.hidden=true,{'aria-label':'关闭提示'}));n.className=error?'error':'';n.hidden=false;clearTimeout(n.hideTimer);if(!error&&!persistent)n.hideTimer=setTimeout(()=>n.hidden=true,6000);};
 const field=(label,input)=>add(h('label',null,{class:'product-field'}),h('span',label),input);
 const choices=(items,label)=>{const n=h('select',null,{'aria-label':label});for(const[value,text]of items)n.append(h('option',text,{value}));return n;};
 const readingValue=r=>r.available===false||r.value==null?'暂时不可用':String(r.value)+(r.unit==='celsius'?'°C':r.unit||'');
 function deviceSummary(d){
  if(d.available===null)return '待更新';
  if(d.available===false)return d.online===false?'设备离线':d.online===true?'在线 · 等待状态上报':'暂时不可用';
  if(d.kind==='camera')return ({shutter_closed:'镜头已关闭',privacy_shutter_closed:'镜头已关闭',privacy_closed:'镜头已关闭',paused:'摄像头感知已暂停',live:'正在接收画面',connecting:'正在连接',recovering:'感知恢复中',stopped:'尚未查看'})[d.camera_state]||'查看画面与隐私状态';
  if(d.kind==='trigger')return d.triggers?.some(t=>t.role==='unknown')?'按键模式待确认':`${d.triggers?.length||0} 个动作按键`;
  if(d.kind==='lock'){const r=d.readings.find(r=>r.available!==false&&(/门状态|锁定状态/.test(r.name)||r.device_class==='lock'));return r?readingValue(r):'锁定状态未知';}
  if(d.controls.some(c=>c.pending))return '待更新';
  if(d.controls.length&&d.triggers?.length)return `${d.controls.filter(c=>c.available&&c.value==='on').length} 路开启 · ${d.triggers.length} 个动作按键`;
  if(d.controls.length===1){const c=d.controls[0];if(coverNotice(c))return coverNotice(c);if(c.attributes?.feedback_quality==='unreliable')return '叶片角度待确认';const state=stateText(c);if(c.kind==='cover'&&c.attributes.current_position!=null)return `${state} · ${c.attributes.current_position}%`;if(['climate','water_heater'].includes(c.kind)&&c.attributes.current_temperature!=null)return `${state} · 室温 ${c.attributes.current_temperature}°`;return state;}
  if(d.controls.length)return `${d.controls.filter(c=>c.available&&c.value==='on').length} 路开启`+(d.triggers?.length?` · ${d.triggers.length} 个动作按键`:'');
  const rank=r=>/电池|电量|battery|异常|故障/i.test(r.name)||r.device_class==='battery'?80:({occupancy:0,motion:0,moisture:0,door:0,opening:0,smoke:0,temperature:1,humidity:2,illuminance:3,carbon_dioxide:3,pm25:3}[r.device_class]??({'°C':1,'%':2,'lx':3,'ppm':3,'µg/m³':3,'dB':4,'B/s':5}[r.unit]??(/有人无人|门状态|漏水/.test(r.name)?0:50)));
  const seen=new Set(),readings=d.readings.filter(r=>!r.on_demand&&r.available!==false&&r.value!=null).sort((a,b)=>rank(a)-rank(b)).filter(r=>{const key=String(r.value)+':'+r.unit;if(seen.has(key))return false;seen.add(key);return true;});
  return readings.slice(0,2).map(r=>rank(r)===80?r.name+' '+readingValue(r):!r.unit&&/^\d+(\.\d+)?$/.test(String(r.value))?r.name+' '+readingValue(r):readingValue(r)).join(' · ')||(d.online?'在线 · 等待状态上报':'状态待更新');
 }
 function deviceReadings(d,slot){
  if(!d.readings.length)return;
  const readings=add(h('details',null,{class:'device-readings'}),h('summary','设备状态'));
  for(const r of d.readings)if(!r.on_demand||r.available)readings.append(add(h('div',null,{class:'reading-line'}),h('span',r.name),h('strong',readingValue(r))));
  const did=d.bindings?.find(b=>b.source==='miloco-device')?.external_id;
  if(did&&d.kind!=='camera'&&d.readings.some(r=>r.on_demand)){
   readings.append(h('a','查看全部米家属性',{class:'all-properties',href:'#mijia?'+new URLSearchParams({device:did})}));
  }
  slot.append(readings);
 }
 function drawCameras(){
  recognitionDebug?.dispose();cameraPrivacy?.dispose();view.replaceChildren();
  const layout=h('div',null,{class:'product-device-layout camera-device-layout'});listSlot=h('div');inspectorSlot=h('aside',null,{class:'product-inspector',id:'device-detail-panel',hidden:''});add(layout,listSlot,inspectorSlot);view.append(layout);const cameras=data.devices.filter(d=>d.kind==='camera');listSlot.append(tiles(cameras));if(!cameras.length&&!data.paused_cameras?.length)listSlot.append(add(h('div',null,{class:'product-empty'}),ico('video'),h('h2','还没有接入摄像头'),h('p','接入后可以查看画面、使用语音与动作控制。'),btn('接入摄像头',()=>go('Settings'))));
  if(data.paused_cameras?.length){
   const paused=h('section',null,{class:'paused-cameras','aria-label':'已暂停接入'});
   paused.append(h('h2','已暂停接入'));
   for(const camera of data.paused_cameras){
    const label=camera.name.includes(camera.room)?camera.name:camera.room+' · '+camera.name;
    paused.append(add(h('div',null,{class:'paused-camera'}),ico('video'),h('strong',label),h('span','不采集画面')));
   }
   view.append(paused);
  }
  cameraPrivacy=mountCameraPrivacy(view);
  view.append(add(h('section',null,{class:'camera-teaching-link'}),ico('hand'),add(h('div'),h('h2','手势与动作教学'),h('p','看动作示意，走到镜头前试一试。')),btn('开始体验',()=>{try{sessionStorage.setItem('Friday.interactionMode','gestures');}catch(_){}go('Interaction');})));
  const advanced=add(h('details',null,{class:'camera-tools'}),h('summary','人物与手势检查'));
  advanced.addEventListener('toggle',()=>{if(advanced.open&&!recognitionDebug)recognitionDebug=mountRecognitionDebug(advanced,{go});else if(!advanced.open){recognitionDebug?.dispose();recognitionDebug=null;}});view.append(advanced);
  try{const id=sessionStorage.getItem('Friday.cameraFocus');sessionStorage.removeItem('Friday.cameraFocus');const d=data.devices.find(d=>d.kind==='camera'&&d.id===id);if(d)inspect(d);}catch(_){}
 }
 // 只在本窗口的首页与设备页间交接最近一次成功的展示。切页不延长有效期。
 // 同一控制项可以同时出现在模型、房间和设备页。保留设备本身的离线与上下限禁用状态。
 const heldButtons=new WeakSet();
 function syncTargets(){
  busy=pendingTargets.size>0;
  for(const node of view.querySelectorAll('[data-control-target]')){
   const pending=pendingTargets.has(node.dataset.controlTarget);
   if(pending){
    node.setAttribute('aria-busy','true');
    if(!node.disabled){heldButtons.add(node);node.disabled=true;}
   }else if(node.getAttribute('aria-busy')==='true'){
    node.removeAttribute('aria-busy');
    if(heldButtons.delete(node))node.disabled=false;
   }
  }
 }
 if(['Home','Devices'].includes(page))targetViews.add(syncTargets);
 let receivedAt=null,navigationLayout=null,layoutSource=null;
 let updates=null,unseen=null;
 function sameDirectory(next){
  if(data.devices.length!==next.devices.length||JSON.stringify(data.rooms)!==JSON.stringify(next.rooms))return false;
  const prior=new Map(data.devices.map(d=>[d.id,d]));
  return next.devices.every(d=>{
   const old=prior.get(d.id);
   return old&&(old===d||old.kind===d.kind&&old.room===d.room&&old.room_id===d.room_id);
  });
 }
 function stopUpdates(){
  updates?.close();updates=null;unseen=null;
 }
 function syncUpdates(){
  if(!alive||document.hidden||!['Home','Devices','Cameras'].includes(page)){stopUpdates();return;}
  if(!updates&&data?.display_revision&&typeof EventSource==='function'){
   const stream=updates=new EventSource('/api/home/updates');
   stream.onmessage=event=>{
    // 重连可能重放当前版本，不能覆盖已排队的新通知或在下次轮询后触发回读。
    if(stream!==updates||event.data===data?.display_revision)return;
    unseen=event.data;
    syncUpdates();
   };
  }
  // 服务端已合并连续变化。在途读取结束后只追最新的未覆盖通知。
  if(!unseen||unseen===data?.display_revision||loadAbort)return;
  unseen=null;void load(false,true);
 }
 function navigationOverview(target){
  if(!alive||!hasDrawn||busy||placementSaving||layoutDialog?.open||receivedAt===null||
     !(page==='Home'&&target==='Devices'||page==='Devices'&&target==='Home')||
     !data?.connected&&!data?.simulated||performance.now()-receivedAt>30000)return null;
  return {data,receivedAt,layout:page==='Home'?data.layout:navigationLayout};
 }
 function showDeviceFocus(){
  if(page!=='Devices')return;
  try{
   const id=sessionStorage.getItem('Friday.deviceFocus');
   sessionStorage.removeItem('Friday.deviceFocus');
   const target=data.devices.find(d=>d.id===id);
   if(target)inspect(target);
  }catch(_){}
 }
 function pollVisible(){
  if(document.hidden)stopUpdates();
  if(alive&&!document.hidden&&!loadAbort)void load(false,true);
 }
 async function load(initial=false,passive=false){
  if(!alive)return;
  if(page==='Activity'){drawRecordings();return;}
  if(initial&&page==='Settings'){void drawConnections();return;}
  const version=++loadVersion;
  loadAbort?.abort();
  const controller=new AbortController();loadAbort=controller;
  if(initial&&!hasDrawn&&handoff){
   navigationLayout=handoff.layout;
   data={...handoff.data,layout:page==='Home'?navigationLayout:null};
   receivedAt=handoff.receivedAt;handoff=null;
   try{draw();hasDrawn=true;showDeviceFocus();}catch(_){data=null;receivedAt=null;}
   passive=true;initial=false;
  }
  if(!hasDrawn){view.setAttribute('aria-busy','true');view.replaceChildren(h('p','正在读取家庭状态…',{class:'loading-state',role:'status'}));}
  try{
   const options={signal:controller.signal};
   if(page==='Automations'){
    const state=await api('/api/home/health',undefined,options);
    if(!alive||version!==loadVersion)return;
    showConnection(state);
    drawAutomations(state.simulated?'simulator':'miloco');
    hasDrawn=true;
    return;
   }
   if(initial&&['Home','Devices','Cameras','Interaction'].includes(page))passive=true;
   const headers={'X-Friday-Refresh':'passive'};
   const home=page==='Home';
   if(home)headers['X-Friday-View']='home';
   // 从设备页交接的旧图只用于首次绘制，必须收到首页自己的目录才能接收后续差量。
   const base=passive&&hasDrawn&&receivedAt!==null&&(!home||layoutSource)&&data?.display_token;
   if(base)headers['X-Friday-Base']=base;
   const readLayout=()=>api('/api/home/layout',undefined,options).catch(()=>null);
   const [reply,manualLayout]=await Promise.all([
    api('/api/home/overview',undefined,passive?{...options,headers}:options),
    home&&!passive?readLayout():null,
   ]);
   if(!alive||version!==loadVersion)return;
   let next=reply;
   if(reply.display_base){
    if(!base||reply.display_base!==base||data?.display_token!==base)throw Error('home_base_changed');
    const changed=new Map(reply.changed.map(d=>[d.id,d]));
    next={...data,generated_at:reply.generated_at,display_revision:reply.display_revision,
     display_token:reply.display_token,devices:data.devices.map(d=>changed.get(d.id)??d)};
   }
   const embedded=home&&('layout' in reply||!!reply.display_base&&layoutSource==='inline');
   let layout=manualLayout;
   if(home&&passive)layout=embedded?next.layout:await readLayout();
   if(!alive||version!==loadVersion)return;
   if(layout?.source?.miloco_scope&&layout.source.miloco_scope!==next.layout_scope)layout=null;
   layoutSource=home&&reply.display_token?(embedded?'inline':'legacy'):null;
   if(next.simulated===true&&entityLabel&&roomName){
    for(const d of next.devices){
     d.name=entityLabel(d);
     if(!layout?.rooms?.length)d.room=roomName(d.room);
    }
    if(!layout?.rooms?.length)next.rooms=[...new Set(next.rooms.map(roomName))];
   }
   next.layout=layout;
   const switched=hasDrawn&&(data.simulated!==next.simulated||data.layout_scope!==next.layout_scope);
   const layoutChanged=hasDrawn&&(switched||data.connected!==next.connected||
    page==='Cameras'&&JSON.stringify(data.paused_cameras)!==JSON.stringify(next.paused_cameras)||
    home&&!reply.display_base&&JSON.stringify(data.layout)!==JSON.stringify(layout)||
    (home||page==='Devices'||page==='Cameras')&&!sameDirectory(next));
   if(layoutChanged){
    spatialDevice=null;spatialRoom=null;spatialRoomId=null;selected=null;navigationLayout=null;
    requestedPositions.clear();cameraStates=new Map();
    if(switched)query='';
    if(switched||!next.rooms.includes(room))room='全部';
    if(switched||!['active','全部'].includes(category)&&!next.devices.some(d=>d.kind===category))category=page==='Devices'?'active':'全部';
   }
   data=next;receivedAt=performance.now();
   if(unseen===data.display_revision)unseen=null;
   for(const d of data.devices)for(const c of d.controls)if(requestedPositions.has(c.id))c.attributes.requested_position=requestedPositions.get(c.id);
   document.dispatchEvent(new CustomEvent('Friday.homeStatus',{detail:{generated_at:next.generated_at,connected:next.connected,simulated:next.simulated,control_count:next.control_count}}));
   if(initial||!hasDrawn||layoutChanged){draw();hasDrawn=true;showDeviceFocus();}
   // 摄像头电源有独立的读取周期。详情面板失去焦点后也需要补上编辑期间推迟的更新。
   else if(!reply.display_base||reply.changed.length||page!=='Home'||spatialRoom)update();
  }catch(e){
   if(!alive||version!==loadVersion)return;
   receivedAt=null;stopUpdates();
   document.dispatchEvent(new CustomEvent('Friday.homeReadFailed',{detail:{}}));
   if(!hasDrawn)view.replaceChildren(add(h('div',null,{class:'product-empty'}),ico('home'),h('h2','未能读取家庭状态'),h('p','请重试，或到设置查看连接状态。'),btn('重试',()=>load(true),{class:'primary'}),btn('连接设置',()=>go('Settings'))));
   else toast('家庭状态同步暂时中断',true);
  }finally{
   if(alive&&version===loadVersion){view.removeAttribute('aria-busy');loadAbort=null;if(receivedAt!==null)syncUpdates();}
  }
 }
 async function control(c,operation,desired,button){
  if(!alive||pendingTargets.has(c.id))return;
  const owner=data.layout_scope,simulated=data.simulated;
  const current=()=>alive&&owner===data?.layout_scope&&simulated===data?.simulated;
  const event_id=controlEventId();
  pendingTargets.add(c.id);
  if(button)button.dataset.controlTarget=c.id;
  notifyTargets();
  toast('正在设置'+c.name+'…');
  try{
   const trace=await api('/api/home/control',{target:c.id,operation,desired,expected_state_version:c.state_version,event_id});
   if(!current())return;
   const uncertain=c.attributes?.feedback_quality==='unreliable'&&['accepted','reported_match'].includes(trace.status);
   if(uncertain&&desired.position!=null)requestedPositions.set(c.id,desired.position);
   const result=uncertain?'已发送，叶片角度待确认':messageNames[trace.status]||messageNames[trace.code]||'操作未完成';
   toast(c.name+' · '+result,['rejected','failed','expired'].includes(trace.status));
  }catch(_){
   if(current())toast(c.name+' · 结果未确认，正在更新状态',true);
  }finally{
   // 只核对一次当前目录。离开页面或家庭已切换时不能用旧回执更新新家。
   try{if(current())await load(false,true);}
   finally{
    pendingTargets.delete(c.id);
    notifyTargets();
    if(current()){
     syncUpdates();
     if(spatialRoom&&!spacePanel?.contains(document.activeElement))drawSpatialPanel();
     const fresh=data?.devices.find(d=>d.id===selected);
     if(fresh&&fresh.kind!=='camera'&&fresh.controls.some(x=>x.id===c.id))inspect(fresh);
    }
   }
  }
 }
 function typeControl(c,{showName=true}={}){
  const block=h('section',null,{class:'type-control'});if(showName)block.append(h('h3',c.name));
  if(!c.available)block.append(h('p',c.pending?'待更新':'设备离线',{class:'muted'}));
  if(coverNotice(c)){
   const a=c.attributes;
   const why=a.cover_diagnostic==='unknown'?'米家规格未定义该状态码。':a.cover_diagnostic==='fault'?'设备报告了故障。':'没有收到故障状态。';
   if(showName)block.append(h('p',coverNotice(c),{class:'control-reading'}));
   block.append(h('p',why+'当前无法确认是否到位。',{class:'caption'}));
  }
  const caps=new Map(c.capabilities.map(x=>[x.name,x]));
  const power=caps.has('light.set')?'light.set':caps.has('switch.set')?'switch.set':caps.has('fan.set')?'fan.set':null;
  if(power)block.append(mainDeviceControls({id:c.id,name:c.name,kind:c.kind,controls:[c]},{send:control}));
  function slider(label,cap,current,operation,key,format=x=>`${x}${cap.unit||''}`){const input=h('input',null,{type:'range',min:cap.minimum??0,max:cap.maximum??100,step:cap.step??1,'aria-label':label});input.value=current??cap.minimum??0;input.disabled=!c.available;const out=h('output',current==null?'—':format(Number(current)));input.addEventListener('input',()=>out.textContent=format(Number(input.value)));input.addEventListener('change',()=>control(c,operation,{[key]:Number(input.value),...(operation==='light.set'?{power:'on'}:{})},input));block.append(add(h('div',null,{class:'range-field'}),add(h('div'),h('span',label),out),input));}
  const brightness=caps.get('light.set');if(brightness?.maximum!=null&&c.value==='on')slider('亮度',brightness,c.attributes.brightness,'light.set','brightness',v=>Math.round(v/255*100)+'%');
  if(caps.has('light.color_temperature')&&c.value==='on')slider('色温',caps.get('light.color_temperature'),c.attributes.color_temp_kelvin,'light.color_temperature','color_temp_kelvin',v=>v+' K');
  const angular=c.attributes?.position_semantics==='slat_angle';if(angular)block.append(mainDeviceControls({id:c.id,name:c.name,kind:c.kind,controls:[c]},{send:control}));
  if(caps.has('cover.position')&&!angular){
   const row=h('div',null,{class:'segmented'});for(const[v,label]of [[0,'关闭'],[50,'半开'],[100,'打开']]){const b=btn(label,()=>control(c,'cover.position',{position:v},b));b.disabled=!c.available;row.append(b);}block.append(row);slider(coverNotice(c)?'设置目标开合度':'开合程度',caps.get('cover.position'),c.attributes.current_position,'cover.position','position',v=>v+'%');
  }
  if(caps.has('cover.state')&&!caps.has('cover.position')){const row=h('div',null,{class:'segmented'});for(const[state,label]of [['closed','关闭'],['open','打开']]){const b=btn(label,()=>control(c,'cover.state',{state},b));b.disabled=!c.available;row.append(b);}block.append(row);}
  if(!angular&&caps.get('cover.state')?.choices?.includes('stopped')){const stop=btn('停止',()=>control(c,'cover.state',{state:'stopped'},stop));stop.disabled=!c.available;block.append(stop);}
  if(['climate','humidifier','water_heater'].includes(c.kind))block.append(mainDeviceControls({id:c.id,name:c.name,kind:c.kind,controls:[c]},{send:control}));
  if(caps.has('cover.tilt'))slider('叶片角度',caps.get('cover.tilt'),c.attributes.current_tilt_position,'cover.tilt','tilt_position',v=>v+'%');
  if(caps.has('climate.mode')){
   const select=choices(caps.get('climate.mode').choices.map(x=>[x,modeNames[x]||x]),'空调模式');select.value=c.value;select.disabled=!c.available;select.addEventListener('change',()=>control(c,'climate.mode',{hvac_mode:select.value},select));block.append(field('模式',select));
  }
  if(['climate','water_heater'].includes(c.kind)&&c.attributes.current_temperature!=null)block.append(h('p',`${c.kind==='water_heater'?'当前水温':'当前室温'} ${c.attributes.current_temperature}°`,{class:'caption'}));
  if(caps.has('climate.fan_mode')){const select=choices(caps.get('climate.fan_mode').choices.map(x=>[x,modeNames[x]||x]),'空调风速');select.value=c.attributes.fan_mode??'';select.disabled=!c.available;select.addEventListener('change',()=>control(c,'climate.fan_mode',{fan_mode:select.value},select));block.append(field('风速',select));}
  if(caps.has('media_player.power')){const row=h('div',null,{class:'segmented'});for(const[power,label]of [['on','开启'],['off','关闭']]){const b=btn(label,()=>control(c,'media_player.power',{power},b));b.disabled=!c.available;row.append(b);}block.append(row);}
  if(caps.has('media_player.volume'))slider('音量',caps.get('media_player.volume'),c.attributes.volume_level,'media_player.volume','volume_level',v=>Math.round(v*100)+'%');
  if(caps.has('media_player.mute')){const muted=c.attributes.is_volume_muted===true,b=btn(muted?'取消静音':'静音',()=>control(c,'media_player.mute',{is_volume_muted:!muted},b),{'aria-pressed':String(muted)});b.disabled=!c.available;block.append(b);}
  if(caps.has('media_player.playback')){const row=h('div',null,{class:'segmented'});for(const[state,label]of [['playing','播放'],['paused','暂停']]){const b=btn(label,()=>control(c,'media_player.playback',{state},b));b.disabled=!c.available;row.append(b);}block.append(row);}
  if(caps.has('lock.set')){const row=h('div',null,{class:'segmented'});for(const[value,label]of [['locked','锁门'],['unlocked','解锁']]){const b=btn(label,()=>control(c,'lock.set',{lock:value},b));b.disabled=!c.available;row.append(b);}block.append(row);}
  if(caps.has('fan.percentage'))slider('风速',caps.get('fan.percentage'),c.attributes.percentage,'fan.percentage','percentage',v=>v+'%');
  for(const b of block.querySelectorAll('button,input,select'))b.dataset.controlTarget=c.id;
  return block;
 }
 function stopPreview(){
  const dispose=previewStop;
  previewStop=null;
  dispose?.();
 }
 function cameraPanel(d,slot,{start=false}={}){
  stopPreview();
  const endpoint='/api/embodied/cameras/'+d.id;
  let interactionSetting=null;
  let power=null,pending=false,viewing=false,previewEpoch=0,previewTimer=null,previewToken=null;
  let modePending=false,directionPending=false,followReport=null,cameraControl=null,previousIntent=null;
  let modeVersion=0,pollSequence=0,appliedPoll=0;
  let lastPoll=Date.now(),statusReadFailed=false;
  let picker=null;
  const targetPath=endpoint+'/follow-target';
  const frame=h('div',null,{class:'camera-frame'});
  const image=h('img',null,{alt:d.name+'实时画面',hidden:''});
  const placeholder=add(h('div',null,{class:'camera-placeholder','aria-hidden':'true'}),ico('video'));
  add(frame,image,placeholder);
  const targetCanvas=h('canvas',null,{'aria-label':'选取目标时的画面',role:'img'});
  const targetMarks=h('div',null,{class:'camera-target-marks','aria-hidden':'true'});
  const targetPhoto=add(h('div',null,{class:'camera-target-photo',hidden:''}),targetCanvas,targetMarks);
  const targetChoices=h('div',null,{class:'camera-target-choices',role:'group','aria-label':'画面中的目标',hidden:''});
  const status=h('p','正在读取镜头状态…',{class:'camera-status',role:'status','aria-live':'polite'});
  const gestures=h('span',null,{class:'camera-gestures',hidden:''});
  const powerStatus=h('span','正在读取…');
  const workspace=h('div',null,{class:'camera-workspace'});
  const liveControls=h('div',null,{class:'camera-live-controls',hidden:''});
  const followControls=h('div',null,{class:'camera-follow-actions',role:'group','aria-label':'镜头模式'});
  const cameraControls=h('div',null,{class:'camera-directions',role:'group','aria-label':'调整视角'});
  const surveyStatus=h('span',null,{role:'status'});
  const surveyCount=h('span',null,{'aria-hidden':'true'});
  const surveyProgress=h('progress',null,{'aria-label':'已确认视角'});
  const surveyTrack=add(h('div',null,{class:'camera-survey-progress'}),surveyProgress,surveyCount);
  const surveyReadback=add(h('div',null,{class:'camera-survey-readback'}),surveyStatus,surveyTrack);
  const followButtons=[],directions=[];
  const owns=()=>alive&&frame.isConnected&&previewStop===dispose;
  const current=epoch=>owns()&&epoch===previewEpoch;
  const hasLiveFrame=()=>followReport?.frame_available||followReport?.state==='live'||followReport?.status==='live';
  const live=()=>viewing&&hasLiveFrame();
  const surveyControl=()=>cameraControl?.mode==='survey'?cameraControl:null;
  const cruiseControl=()=>cameraControl?.mode==='cruise'?cameraControl:null;
  const surveying=()=>!!surveyControl()&&!cameraControl.survey_result&&cameraControl.phase!=='survey_finished';
  const selectingMode=()=>['person_target','pet_target'].includes(cameraControl?.mode);
  const setStatus=value=>{if(status.textContent!==value)status.textContent=value;};
  const release=token=>{if(token)void api(endpoint+'/preview/stop',{token}).catch(()=>{});};
  const modeAvailability=(button,available)=>{
   button.disabled=!available;
   button.setAttribute('aria-disabled',String(!available||modePending||!!picker));
  };

  function retireTargetPhoto(entry){
   if(!entry)return;
   clearTimeout(entry.expiry);
   entry.photo=null;
   targetCanvas.width=targetCanvas.height=0;
   targetMarks.replaceChildren();targetChoices.replaceChildren();
   targetPhoto.hidden=targetChoices.hidden=true;
   frame.hidden=false;
  }
  function leavePicker(){
   if(!picker)return;
   document.removeEventListener('visibilitychange',onPickerVisibility);
   picker.read?.abort();
   retireTargetPhoto(picker);
   picker=null;
   pickerTools.hidden=true;
  }

  function clearFrame(){
   gestures.hidden=true;gestures.textContent='';
   image.hidden=true;
   placeholder.hidden=false;
  }
  function stopViewing(){
   previewEpoch++;
   const token=previewToken;
   previewToken=null;
   release(token);
   viewing=false;
   leavePicker();
   followReport=null;
   clearFrame();
   image.removeAttribute('src');
  }
  function dispose(){
   clearInterval(previewTimer);
   stopViewing();
   cameraControl=previousIntent=null;
  }
  function syncControls(){
   workspace.setAttribute('data-viewing',String(viewing));
   workspace.setAttribute('data-picking',String(!!picker));
   liveControls.hidden=!viewing||!!picker;
   watch.textContent=viewing?'停止查看':power?.enabled===false?'打开镜头并查看':'查看实时画面';
   watch.classList.toggle('primary',!viewing);
   watch.disabled=!viewing&&(pending||!power);
   close.hidden=power?.enabled!==true;
   close.disabled=pending;
   refresh.hidden=Boolean(power);
   refresh.disabled=pending;
   powerStatus.textContent=power?.enabled===true?'镜头已开启':power?.enabled===false?'镜头已关闭':pending?'正在读取…':'镜头状态待确认';
   const frameCurrent=live();
   const recovering=followReport?.recognition==='recovering';
   const focused=globalThis.document?.activeElement;
   const canStart=frameCurrent&&!recovering&&followReport?.recognition_enabled!==false;
   const canPick=canStart&&followReport?.follow_target_available===true;
   targetToggle.hidden=!canPick;
   targetToggle.disabled=modePending||directionPending||!!picker;
   targetToggle.textContent=selectingMode()&&cameraControl?.phase!=='target_selecting'?'重新选择目标':'选择跟随目标';
   stopTargetButton.hidden=!viewing||!selectingMode()||!!picker;
   stopTargetButton.disabled=modePending;
   pickerTools.hidden=!picker;
   refreshTarget.hidden=!picker?.expired;
   cancelTarget.disabled=!!picker?.busy;
   for(const [kind,button]of kindButtons){
    button.setAttribute('aria-pressed',String(picker?.kind===kind));
    button.setAttribute('aria-disabled',String(!!picker?.busy||!canPick));
    button.disabled=kind==='pet'&&followReport?.pet_tracking?.supported!==true;
   }
   for(const [mode,b,label]of followButtons){
    const unsupported=mode==='pets'&&followReport?.pet_tracking?.supported!==true;
    const active=viewing&&cameraControl?.mode===mode;
    const retry=active&&cameraControl?.phase==='target_lost';
    const title=retry?'重新'+label:label;
    if(b.textContent!==title)b.textContent=title;
    modeAvailability(b,canStart&&!unsupported);
    b.title=recovering?'感知恢复中':!frameCurrent?'等待实时画面':followReport?.recognition_enabled===false?'当前镜头未开启识别':unsupported?'当前识别服务暂不支持宠物跟随':'';
    b.setAttribute('aria-pressed',String(active&&!retry));
   }
   const report=surveyControl(),running=surveying(),cruising=cruiseControl();
   const total=report?.survey_total_steps,confirmed=report?.survey_confirmed_moves;
   const hasProgress=Number.isSafeInteger(total)&&total>0&&Number.isSafeInteger(confirmed)&&confirmed>=0&&confirmed<=total;
   const routeHadFocus=focused===survey||focused===cruise;
   surveyRow.hidden=!!picker||(!report&&!cruising&&(!viewing||followReport?.recognition_enabled===false));
   surveyReadback.hidden=!report&&!cruising;
   const interrupted=report?.survey_interruption==='sound'?'本轮因异响结束':'本轮巡视未完成';
   let surveyText=({complete:'本轮巡视完成',interrupted}[report?.survey_result])||report?.reason||'';
   if(cruising)surveyText=cruising.reason||'准备巡航';
   if((running||cruising)&&statusReadFailed)surveyText=cruising?'巡航状态待更新':'巡视状态待更新';
   else if((running||cruising)&&recovering)surveyText='等待感知恢复';
   else if((running||cruising)&&followReport&&!hasLiveFrame())surveyText='等待画面恢复';
   if(surveyStatus.textContent!==surveyText)surveyStatus.textContent=surveyText;
   surveyTrack.hidden=!hasProgress;
   if(hasProgress){
    surveyProgress.max=total;
    surveyProgress.value=confirmed;
    surveyCount.textContent=confirmed+' / '+total;
    surveyProgress.setAttribute('aria-valuetext',confirmed+' / '+total+' 个视角已确认');
   }
   survey.hidden=!viewing&&!running;
   survey.textContent=running?'停止巡视':'巡视一轮';
   const canRoute=canStart&&cameraControl?.owner==='friday'&&cameraControl.phase!=='game_held';
   modeAvailability(survey,running?!!report.intent_revision:canRoute);
   cruise.hidden=!viewing&&!cruising;
   cruise.textContent=cruising?'停止巡航':'自动巡航';
   modeAvailability(cruise,cruising?!!cruising.intent_revision:canRoute);
   if(routeHadFocus&&(surveyRow.hidden||focused.hidden))watch.focus({preventScroll:true});
   if(recovering&&(focused===targetToggle||focused===survey&&survey.disabled||focused===cruise&&cruise.disabled
      ||followButtons.some(([,control])=>control===focused)))watch.focus({preventScroll:true});
   for(const b of directions)b.disabled=directionPending||!!picker||!frameCurrent||!(followReport?.primary||followReport?.manual_control);
  }
  async function readPower(){
   if(!owns()||pending)return;
   pending=true;syncControls();
   try{
    const result=await api(endpoint+'/power');
    if(!owns())return;
    power=result;
    if(!viewing)setStatus(power.enabled?'尚未查看':'镜头已关闭');
   }catch(_){
    if(owns()){power=null;setStatus('暂时无法读取镜头状态');}
   }finally{
    pending=false;
    if(owns())syncControls();
   }
  }
  const watch=btn('查看实时画面',async()=>{
   if(!owns())return;
   if(viewing){
    stopViewing();setStatus('已停止查看');syncControls();
    void poll();
    return;
   }
   if(pending||!power)return;
   const epoch=++previewEpoch;
   pending=true;syncControls();
   try{
    if(!power.enabled){
     setStatus('正在打开镜头…');
     const result=await api(endpoint+'/power',{enabled:true,revision:power.revision,event_id:controlEventId()});
     if(!current(epoch))return;
     if(result.status!=='reported_match'){
      power=null;setStatus('打开状态待确认');return;
     }
     power=result;
    }
    setStatus('正在连接画面…');
    const report=await api(endpoint+'/preview',{});
    if(!current(epoch)){release(report.preview_token);return;}
    viewing=true;previewToken=report.preview_token;
    syncControls();
    await poll();
   }catch(_){if(current(epoch))setStatus('暂时无法查看画面');}
   finally{pending=false;if(owns())syncControls();}
  },{class:'primary'});
  const close=btn('关闭镜头',async()=>{
   if(!owns()||pending||!power?.enabled)return;
   pending=true;stopViewing();setStatus('正在关闭镜头…');syncControls();
   try{
    const result=await api(endpoint+'/power',{enabled:false,revision:power.revision,event_id:controlEventId()});
    if(!owns())return;
    if(result.status==='reported_match'){power=result;setStatus('镜头已关闭');}
    else{power=null;setStatus('关闭状态待确认');}
   }catch(_){if(owns()){power=null;setStatus('关闭状态待确认');}}
   finally{pending=false;if(owns()){syncControls();void poll();}}
  },{class:'text-button'});
  const refresh=btn('刷新状态',()=>void readPower(),{class:'text-button',hidden:''});
  const recordings=btn('回看录像',()=>go('Activity',{recordingCamera:d.id}));
  const pickerIsCurrent=entry=>owns()&&viewing&&picker===entry;
  const kindNames={person:'人物',pet:'宠物'};
  const expiredTarget=entry=>{
   const restoreFocus=targetChoices.contains(document.activeElement);
   retireTargetPhoto(entry);
   entry.expired=true;
   setStatus('请刷新画面后再选');
   syncControls();
   if(restoreFocus)refreshTarget.focus({preventScroll:true});
  };
  function onPickerVisibility(){
   if(!document.hidden||!picker)return;
   picker.read?.abort();picker.read=null;
   expiredTarget(picker);
  }
  function receiveTargetMode(result,reason){
   modeVersion++;
   const prior=cameraControl?.intent_revision;
   previousIntent=prior&&prior!==result.intent_revision?prior:null;
   cameraControl={mode:result.mode,reason,intent_revision:result.intent_revision};
   setStatus(reason);
  }
  function validTargetView(report){
   return /^[a-f0-9]{32}$/.test(report.snapshot)&&typeof report.jpeg==='string'&&report.jpeg.length<=2666668
    &&Number.isFinite(report.ttl_ms)&&report.ttl_ms>0&&report.ttl_ms<=8000
    &&Array.isArray(report.choices)&&report.choices.length>0&&report.choices.length<=10
    &&report.choices.every((row,index)=>{
     const b=row?.box;
     return row?.choice===index+1&&b&&['x','y','w','h'].every(key=>Number.isFinite(b[key])&&b[key]>=0)
      &&b.w>0&&b.h>0&&b.x+b.w<=1.000001&&b.y+b.h<=1.000001;
    });
  }
  async function readTargetPhoto(entry){
   if(!pickerIsCurrent(entry)||document.hidden||entry.read||entry.busy||entry.photo||entry.expired||!entry.revision)return;
   const read=new AbortController(), began=performance.now();
   entry.read=read;
   try{
    const report=await api(targetPath,undefined,{signal:read.signal});
    if(!pickerIsCurrent(entry)||entry.read!==read||report.intent_revision!==entry.revision)return;
    if(report.status==='waiting'){setStatus('等'+kindNames[entry.kind]+'入镜');return;}
    if(report.status!=='ready'||!validTargetView(report))throw Error('invalid_target_view');
    const bytes=Uint8Array.from(atob(report.jpeg),value=>value.charCodeAt(0));
    const bitmap=await createImageBitmap(new Blob([bytes],{type:'image/jpeg'}));
    try{
     if(!pickerIsCurrent(entry)||entry.read!==read||document.hidden)return;
     const remaining=report.ttl_ms-(performance.now()-began);
     if(remaining<=0||bitmap.width>4096||bitmap.height>4096){expiredTarget(entry);return;}
     targetCanvas.width=bitmap.width;targetCanvas.height=bitmap.height;
     targetCanvas.getContext('2d').drawImage(bitmap,0,0);
     const controls=[],markers=[];
     for(const row of report.choices){
      const {x,y,w,h:height}=row.box;
      const marker=add(h('div',null,{class:'camera-target-mark'}),h('span',row.choice));
      Object.assign(marker.style,{left:x*100+'%',top:y*100+'%',width:w*100+'%',height:height*100+'%'});
      markers.push(marker);
      const name={cat:'猫',dog:'狗'}[row.species]||kindNames[entry.kind];
      const choice=btn(name+' '+row.choice,()=>void chooseTarget(entry,row.choice));
      choice.addEventListener('focus',()=>marker.setAttribute('data-focus','true'));
      choice.addEventListener('blur',()=>marker.removeAttribute('data-focus'));
      controls.push(choice);
     }
     targetMarks.replaceChildren(...markers);targetChoices.replaceChildren(...controls);
     entry.photo={token:report.snapshot,choices:report.choices,deadline:performance.now()+remaining};
     entry.expiry=setTimeout(()=>{if(pickerIsCurrent(entry))expiredTarget(entry);},remaining);
     targetPhoto.hidden=targetChoices.hidden=false;frame.hidden=true;
     setStatus('点选要跟随的目标');
    }finally{bitmap.close();}
   }catch(_){if(pickerIsCurrent(entry)&&entry.read===read)expiredTarget(entry);}
   finally{if(entry.read===read)entry.read=null;}
  }
  async function prepareTarget(kind){
   if(!owns()||!live()||modePending||directionPending||picker?.busy||!cameraControl?.intent_revision)return;
   const revision=cameraControl.intent_revision;
   leavePicker();
   const entry={kind,busy:true,photo:null};picker=entry;
   document.addEventListener('visibilitychange',onPickerVisibility);
   modeVersion++;syncControls();setStatus('正在准备画面…');
   kindButtons.get(kind).focus({preventScroll:true});
   try{
    const result=await api(targetPath,{action:'prepare',kind,revision});
    if(!pickerIsCurrent(entry))return;
    if(result.mode!==(kind==='pet'?'pet_target':'person_target')||!result.intent_revision)throw Error('camera_mode_unconfirmed');
    entry.revision=result.intent_revision;
    receiveTargetMode(result,'等'+kindNames[kind]+'入镜');
    entry.busy=false;
    await readTargetPhoto(entry);
   }catch(_){
    if(pickerIsCurrent(entry)){
     leavePicker();syncControls();setStatus('暂时无法选择目标');targetToggle.focus({preventScroll:true});
    }
   }
   finally{if(pickerIsCurrent(entry))entry.busy=false;if(owns())syncControls();}
  }
  async function chooseTarget(entry,choice){
   if(!pickerIsCurrent(entry)||entry.busy||!entry.photo)return;
   if(performance.now()>=entry.photo.deadline){expiredTarget(entry);return;}
   const token=entry.photo.token;
   entry.busy=true;
   modeVersion++;syncControls();setStatus('正在确认所选目标…');
   try{
    const result=await api(targetPath,{action:'choose',snapshot:token,choice});
    if(!pickerIsCurrent(entry))return;
    if(result.status!=='selected'||result.intent_revision!==entry.revision)throw Error('follow_target_changed');
    leavePicker();receiveTargetMode(result,'正在确认所选目标');
    syncControls();targetToggle.focus({preventScroll:true});await poll();
   }catch(_){if(pickerIsCurrent(entry))expiredTarget(entry);}
   finally{entry.busy=false;if(owns())syncControls();}
  }
  async function stopTarget(){
   if(!owns()||modePending||picker?.busy)return;
   const epoch=previewEpoch,revision=picker?picker.revision:cameraControl?.intent_revision;
   leavePicker();modeVersion++;syncControls();
   if(!revision){targetToggle.focus({preventScroll:true});return;}
   modePending=true;syncControls();
   try{
    const result=await api(targetPath,{action:'stop',revision});
    if(!current(epoch))return;
    if(result.mode!=='hold')throw Error('camera_mode_unconfirmed');
    receiveTargetMode(result,'停留当前视角');await poll();
   }catch(_){if(current(epoch))setStatus('停止状态待确认');}
   finally{modePending=false;if(current(epoch)){syncControls();targetToggle.focus({preventScroll:true});}}
  }
  const targetToggle=btn('选择跟随目标',()=>{
   if(!picker)void prepareTarget(cameraControl?.mode?.includes('pet')&&followReport?.pet_tracking?.supported===true?'pet':'person');
  },{hidden:''});
  const stopTargetButton=btn('停止跟随',()=>void stopTarget(),{hidden:''});
  const kindButtons=new Map(Object.entries(kindNames).map(([kind,label])=>[kind,btn(label,()=>{
   if(picker?.kind!==kind&&!picker?.busy)void prepareTarget(kind);
  },{'aria-pressed':'false'})]));
  const refreshTarget=btn('刷新画面',()=>{if(picker&&!picker.busy){picker.expired=false;syncControls();void readTargetPhoto(picker);}},{hidden:''});
  const cancelTarget=btn('取消',()=>void stopTarget(),{class:'text-button'});
  const pickerTools=add(h('div',null,{class:'camera-target-tools',hidden:''}),
   add(h('div',null,{role:'group','aria-label':'目标类型'}),...kindButtons.values()),refreshTarget,cancelTarget);
  targetPhoto.addEventListener('click',event=>{
   const entry=picker;
   if(!entry?.photo||entry.busy)return;
   const bounds=targetCanvas.getBoundingClientRect(), x=(event.clientX-bounds.left)/bounds.width,
    y=(event.clientY-bounds.top)/bounds.height;
   const hits=entry.photo.choices.filter(({box:b})=>b.x<=x&&x<=b.x+b.w&&b.y<=y&&y<=b.y+b.h);
   if(hits.length===1)void chooseTarget(entry,hits[0].choice);
   else if(hits.length>1)setStatus('请选择画面下方的编号');
  });
  pickerTools.addEventListener('keydown',event=>{if(event.key==='Escape'){event.stopPropagation();void stopTarget();}});
  targetChoices.addEventListener('keydown',event=>{if(event.key==='Escape'){event.stopPropagation();void stopTarget();}});
  async function changeMode(mode,surveyRevision=null){
   if(!owns()||modePending||(!viewing&&!surveyRevision)||picker)return;
   const epoch=previewEpoch,prior=cameraControl?.intent_revision;
   modeVersion++;modePending=true;syncControls();
   try{
    const result=await api(endpoint+'/control',surveyRevision?{mode,survey_revision:surveyRevision}:{mode});
    if(!current(epoch))return;
    if(result.mode!==mode)throw Error('camera_mode_unconfirmed');
    modeVersion++;
    const reason={auto:'等待人物',pets:'等待宠物',survey:'准备巡视',cruise:'准备巡航',
                  hold:cruiseControl()?'巡航已停止':'巡视已停止'}[mode];
    previousIntent=result.intent_revision&&prior&&result.intent_revision!==prior?prior:null;
    cameraControl={mode,reason,intent_revision:result.intent_revision};
    statusReadFailed=false;
    if(mode!=='survey')setStatus(reason);
    await poll();
   }catch(_){
    if(current(epoch)&&surveyRevision)await poll();
    if(current(epoch)&&(!surveyRevision||cameraControl?.intent_revision===surveyRevision)){
     setStatus({survey:'巡视状态待确认',cruise:'巡航状态待确认',hold:'停止状态待确认'}[mode]||'暂时无法切换跟随');
    }
   }finally{modePending=false;if(owns())syncControls();}
  }
  followControls.append(targetToggle,stopTargetButton);
  for(const [mode,label]of [['auto','跟随人物'],['pets','跟随宠物']]){
   const b=btn(label,()=>changeMode(mode),{'aria-pressed':'false'});
   followButtons.push([mode,b,label]);followControls.append(b);
  }
  const survey=btn('巡视一轮',()=>surveying()
   ? changeMode('hold',surveyControl().intent_revision)
   : changeMode('survey'));
  const cruise=btn('自动巡航',()=>cruiseControl()
   ? changeMode('hold',cruiseControl().intent_revision)
   : changeMode('cruise'));
  const routeActions=add(h('div',null,{class:'camera-route-actions'}),survey,cruise);
  const surveyRow=add(h('div',null,{class:'camera-survey'}),surveyReadback,routeActions);
  for(const [direction,label]of [['up','向上'],['left','向左'],['right','向右'],['down','向下']]){
   const control=btn(null,async()=>{
    if(!owns()||directionPending||!live()||picker)return;
    const epoch=previewEpoch;
    directionPending=true;syncControls();
    try{
     await api(endpoint+'/control',{direction});
     if(current(epoch))setStatus('调整指令已发送');
    }catch(_){if(current(epoch))setStatus('云台暂不可用');}
    finally{directionPending=false;if(owns())syncControls();}
   },{'aria-label':label,'data-direction':direction});
   control.append(ico('chevron-right'));
   directions.push(control);cameraControls.append(control);
  }
  async function poll(){
   if(!owns())return;
   lastPoll=Date.now();
   const epoch=previewEpoch,version=modeVersion,sequence=++pollSequence;
   const accepted=()=>current(epoch)&&version===modeVersion&&sequence>=appliedPoll;
   try{
    const report=await api(endpoint+'/preview');
    if(!accepted())return;
    appliedPoll=sequence;followReport=report;statusReadFailed=false;
    if(report.recognition_enabled===false){cameraControl=null;previousIntent=null;}
    else if(report.camera_control?.intent_revision!==previousIntent){
     cameraControl=report.camera_control||null;previousIntent=null;
    }
    if(!viewing)return;
    const recovering=report.recognition==='recovering';
    if(recovering&&picker){
     const focused=pickerTools.contains(document.activeElement)||targetChoices.contains(document.activeElement);
     leavePicker();
     if(focused)watch.focus({preventScroll:true});
    }
    if(live()){
     const names=report.recognition==='running'&&report.recognition_enabled!==false?report.hand_gestures:[];
     gestures.textContent=names?.length?'刚识别到'+names.join(' · '):'';
     gestures.hidden=!gestures.textContent;
     image.src=endpoint+'/frame?t='+Date.now();
     image.hidden=false;placeholder.hidden=true;
     if(picker?.revision&&(!selectingMode()||cameraControl?.intent_revision!==picker.revision||!report.follow_target_available))leavePicker();
     if(picker)void readTargetPhoto(picker);
     else setStatus(recovering?'实时画面 · 感知恢复中':
      report.recognition_enabled===false||surveyControl()||cruiseControl()?'实时画面':cameraControl?.reason||'实时画面');
    }else{
     leavePicker();
     clearFrame();
     const reason=report.reason||report.state||report.status;
     if(['privacy_closed','privacy_shutter_closed','shutter_closed'].includes(reason)){
      stopViewing();power=null;setStatus('镜头已关闭');void readPower();
     }else{
      setStatus(recovering?'感知恢复中':modePending&&cameraControl?.mode==='hold'?cameraControl.reason:'正在连接画面，请稍候…');
     }
    }
   }catch(_){
    if(!accepted())return;
    appliedPoll=sequence;followReport=null;statusReadFailed=true;
    if(viewing){leavePicker();clearFrame();setStatus('画面连接中断，正在重连…');}
   }finally{if(owns())syncControls();}
  }
  image.addEventListener('error',()=>{
   if(owns()&&viewing&&live()){clearFrame();if(!picker)setStatus('暂时无法显示画面');}
  });
  const viewActions=add(h('div',null,{class:'camera-view-actions'}),watch,recordings);
  const viewBar=add(h('div',null,{class:'camera-view-bar'}),status,gestures,viewActions);
  const picture=add(h('div',null,{class:'camera-picture'}),pickerTools,frame,targetPhoto,targetChoices,viewBar,surveyRow);
  add(liveControls,add(h('div'),h('h3','镜头模式'),followControls),add(h('div'),h('h3','调整视角'),cameraControls));
  const interaction=btn('正在读取…',async()=>{
   if(!owns()||!interactionSetting||interaction.disabled)return;
   interaction.disabled=true;
   try{
    await api(endpoint+'/interaction',{enabled:!interactionSetting.enabled,expected_revision:interactionSetting.revision});
   }catch(_){if(owns())toast('设置未保存，请重试。',true);}
   finally{if(owns())await refreshInteraction();}
  },{role:'switch','aria-label':'允许这台镜头接收语音和手势','aria-checked':'false'});
  interaction.disabled=true;
  async function refreshInteraction(){
   try{interactionSetting=await api(endpoint+'/interaction');}
   catch(_){interactionSetting=null;}
   if(!owns())return;
   interaction.textContent=interactionSetting?.enabled?'已开启':interactionSetting?'已关闭':'状态待确认';
   interaction.setAttribute('aria-checked',String(interactionSetting?.enabled===true));
   interaction.disabled=!interactionSetting;
  }
  const inputRow=add(h('div',null,{class:'camera-power-row'}),add(h('div'),ico('microphone'),h('span','语音与手势')),interaction);
  const powerRow=add(h('div',null,{class:'camera-power-row'}),add(h('div'),ico('power'),powerStatus),close,refresh,
    btn('人物识别',()=>go('People'),{class:'text-button'}));
  add(workspace,picture,liveControls,powerRow,d.camera?.preview_only===true?null:inputRow);slot.append(workspace);
  previewStop=dispose;
  if(d.camera?.preview_only!==true)void refreshInteraction();
  void readPower().then(()=>{if(start&&owns()&&power?.enabled)watch.click();});
  void poll();
  previewTimer=setInterval(()=>{
   if(viewing||surveying()||cruiseControl()||(!globalThis.document?.hidden&&Date.now()-lastPoll>=4500))return poll();
  },1500);
 }

 function closeInspector(){
  selected=null;inspectorSlot.hidden=true;stopPreview();updateTiles();
  const card=[...listSlot.querySelectorAll('[data-device]')].find(n=>n.dataset.device===inspectorTrigger?.device);
  const controls=card?[...card.querySelectorAll('[data-control-key]')]:[];
  (controls.find(n=>n.dataset.controlKey===inspectorTrigger?.key)||card?.querySelector('.device-open'))?.focus?.({preventScroll:true});
 }
 function toggleInspector(device){
  if(selected===device.id&&!inspectorSlot.hidden)closeInspector();
  else inspect(data.devices.find(d=>d.id===device.id)||device);
 }
 function inspect(d,{viewCamera=false}={}){if(!inspectorSlot)return;const wasOpen=selected===d.id&&!inspectorSlot.hidden;if(!wasOpen)inspectorTrigger={device:d.id,key:document.activeElement?.dataset?.controlKey||'details'};selected=d.id;stopPreview();inspectorSlot.replaceChildren();inspectorSlot.setAttribute('tabindex','-1');inspectorSlot.setAttribute('aria-label',d.name+'设备详情');
  const close=btn('关闭',closeInspector,{class:'inspector-close','aria-label':'关闭设备详情'});
  add(inspectorSlot,close,add(h('div',null,{class:'product-device-heading'}),ico(visualMark(d)),h('h2',d.name),h('p',d.room,{class:'device-room'})));
  inspectorSlot.hidden=false;
  if(d.kind!=='camera')inspectorSlot.append(h('p',deviceSummary(d),{class:'device-state-summary',role:'status'}));
  if(d.kind==='camera')cameraPanel(d,inspectorSlot,{start:viewCamera});
  else if(d.controls.length)d.controls.forEach(c=>inspectorSlot.append(typeControl(c,{showName:d.controls.length>1})));
  if(d.triggers?.length)inspectorSlot.append(mainDeviceControls({...d,controls:[]},{send:control}));
  deviceReadings(d,inspectorSlot);
  const details=add(h('details',null,{class:'device-diagnostics'}),h('summary','设备信息'),h('p',d.presentation?.label||names[d.kind]||'设备'),h('p',`房间：${d.room}`));inspectorSlot.append(details);
  inspectorSlot.onkeydown=e=>{if(e.key==='Escape'){e.preventDefault();close.click();}};updateTiles();if(!wasOpen){inspectorSlot.focus?.({preventScroll:true});if(globalThis.matchMedia?.('(max-width:1200px)').matches)inspectorSlot.scrollIntoView?.({block:'start'});}
 }
 function toggleSpatial(controlId,button){
  const c=data.devices.flatMap(d=>d.controls).find(c=>c.id===controlId),operation=powerOperation(c);
  if(!c||!operation)return;if(!c.available){toast('设备离线，暂时无法控制',true);return;}
  return control(c,operation,{power:c.value==='on'?'off':'on'},button);
 }
 function openSpatialDevice(device,direct=false){
  const d=data.devices.find(d=>d.id===device.id);if(!d)return;
  const power=directPower(d);if(direct&&power)return toggleSpatial(power.id);
  spatialTrigger=document.activeElement;focusRoom(d.room,d.room_id);spatialRoom=d.room;spatialRoomId=d.room_id;spatialDevice=d.id;drawSpatialPanel();spacePanel?.focus?.({preventScroll:true});
 }
 function openRoomDevices(name,id=null){spatialTrigger=document.activeElement;focusRoom(name,id);spatialRoom=name;spatialRoomId=id;spatialDevice=null;drawSpatialPanel();spacePanel?.focus?.({preventScroll:true});}
 function closeSpatialPanel(restore=true){stopPreview();spatialRoom=null;spatialRoomId=null;spatialDevice=null;if(spacePanel)spacePanel.hidden=true;spatialScene?.classList.remove('with-spatial-panel');if(restore&&spatialTrigger?.isConnected)spatialTrigger.focus?.({preventScroll:true});}
 function drawSpatialPanel(){
  if(!spacePanel||!spatialRoom)return;
  const d=spatialDevice&&data.devices.find(d=>d.id===spatialDevice);
  spacePanel.hidden=false;spatialScene.classList.add('with-spatial-panel');spacePanel.replaceChildren();
  const header=h('div',null,{class:'spatial-panel-head'}),close=add(btn(null,closeSpatialPanel,{'aria-label':'关闭空间控制',class:'spatial-close'}),ico('x'));
  if(d)header.append(btn('‹ '+spatialRoom+'设备',()=>{spatialDevice=null;drawSpatialPanel();},{class:'spatial-back'}));
  else header.append(h('h3',spatialRoom+' · 房间内设备'));
  header.append(close);spacePanel.append(header);
  const content=h('div',null,{class:'spatial-panel-content'});spacePanel.append(content);
  if(d){
   content.append(add(h('div',null,{class:'spatial-model-preview'}),deviceImage(d)));
   add(content,add(h('div',null,{class:'spatial-device-title'}),ico(visualMark(d)),h('h3',d.name)),h('p',deviceSummary(d),{class:'device-state-summary',role:'status'}));
   if(d.kind==='camera')cameraPanel(d,content);
   else if(d.controls.length)d.controls.forEach(c=>content.append(typeControl(c,{showName:d.controls.length>1})));
   if(d.triggers?.length)content.append(mainDeviceControls({...d,controls:[]},{send:control}));
   deviceReadings(d,content);
   content.append(btn('在空间中定位',()=>beginPlacement(d),{class:'spatial-position','aria-label':'定位'+d.name}));
  }else{
   const rooms=data.layout?.rooms.filter(r=>spatialRoomId?r.id===spatialRoomId:r.name===spatialRoom)||[];
   const list=data.devices.filter(d=>inLayoutRoom(d,data.layout?(rooms.length===1?rooms[0]:null):spatialRoom));
   for(const d of list){
    const row=h('div',null,{class:'spatial-device-row'}),open=btn(null,()=>openSpatialDevice(d),{class:'spatial-device-open','aria-label':'空间控制'+d.name});
    add(open,deviceImage(d),add(h('span'),h('strong',d.name),h('small',deviceSummary(d))));row.append(open);
    const power=directPower(d);
    if(power){const on=power.value==='on',toggle=btn(null,()=>toggleSpatial(power.id,toggle),{class:'spatial-power'+(on?' on':''),role:'switch','aria-checked':String(on),'aria-label':'空间'+(on?'关闭':'开启')+d.name});toggle.append(ico('power'));toggle.dataset.controlTarget=power.id;toggle.disabled=!power.available;row.append(toggle);}
    else row.append(btn('›',()=>openSpatialDevice(d),{'aria-label':'调整'+d.name,class:'spatial-expand'}));
    const located=data.layout.devices.some(p=>placedDevice([d],p.id));row.append(btn(located?'移位':'定位',()=>beginPlacement(d),{class:'spatial-position','aria-label':(located?'重新定位':'定位')+d.name}));content.append(row);
   }
   if(!list.length)content.append(h('p','这个房间还没有设备。',{class:'caption'}));
  }
 }
 function beginPlacement(d){
  if(!model)return;focusRoom(d.room,d.room_id);closeSpatialPanel();model.place(d);spatialScene.classList.add('placing-device');placementNotice.hidden=false;placementNotice.replaceChildren(h('span','点击 '+d.name+' 的实际位置；也可用方向键移动、回车保存，Esc 取消。'),btn('取消',cancelPlacement));
 }
 function cancelPlacement(){model?.place(null);spatialScene?.classList.remove('placing-device');if(placementNotice)placementNotice.hidden=true;}
 function tiles(devices){const grid=h('div',null,{class:'product-device-grid'});devices.forEach(d=>{
  const card=h('article',null,{class:'product-device device-kind-'+d.kind+(selected===d.id?' selected':''),'data-device':d.id});
  const open=btn(null,()=>toggleInspector(d),{class:'device-open','aria-label':'查看'+d.name,'data-control-key':'details','aria-expanded':String(selected===d.id),'aria-controls':'device-detail-panel'});add(open,add(h('span',null,{class:'tile-icon'+(d.controls.some(c=>c.available&&c.value==='on')?' active':'')}),ico(visualMark(d))),h('span',d.room,{class:'tile-room'}),h('strong',d.name));
  if(d.kind!=='camera')open.append(h('span',deviceSummary(d),{class:'tile-state'}));card.append(open);
  card.append(mainDeviceControls(d,{send:control,wake:wakeCamera,readCamera,viewCamera:d=>inspect(d,{viewCamera:true}),details:()=>inspect(d)}));grid.append(card);
 });return grid;}
 function updateTiles(){
  if(!listSlot||!data)return;
  const active=document.activeElement;
  if(page!=='Devices'&&listSlot.contains(active)&&active?.type==='range')return;
  const focused=listSlot.contains(active)?active?.closest?.('[data-device]')?.dataset.device:null;
  const needle=query.trim().toLowerCase();
  const filtered=data.devices.filter(d=>{
   if(page==='Cameras'&&d.kind!=='camera')return false;
   if(needle&&!([d.name,d.room,d.source_name].join(' ').toLowerCase().includes(needle)))return false;
   if(category==='active')return Boolean(needle||d.controls.length||d.kind==='camera'||d.id===selected);
   return category==='全部'||d.kind===category||category==='switch'&&d.kind==='trigger'||category==='light'&&d.controls.some(c=>c.kind==='light');
  });
  const ds=room==='全部'?filtered:filtered.filter(d=>d.room===room);
  if(page==='Devices')for(const item of view.querySelectorAll('.device-room-list [data-room]')){
   const label=item.querySelector('.room-device-count');
   if(label)label.textContent=String(item.dataset.room==='全部'?filtered.length:filtered.filter(d=>d.room===item.dataset.room).length);
  }
  if(page==='Devices'){
   const rebuilt=updateRows(ds,active);
   if(!rebuilt&&(!focused||listSlot.contains(active)))return;
  }else listSlot.replaceChildren(tiles(ds));
  const count=view.querySelector('[data-device-count]');if(count)count.textContent=ds.length+' 个设备';
  if(!ds.length)listSlot.append(add(h('div',null,{class:'product-empty'}),ico('devices'),h('h3',data.devices.length?'没有符合条件的设备':'还没有设备'),h('p',data.devices.length?'试试其他房间、类型或关键词。':'连接家庭后，设备会显示在这里。'),btn(data.devices.length?'显示全部设备':'连接家庭',()=>{if(!data.devices.length){go('Settings');return;}query='';category='全部';room='全部';drawHome();})));
  if(focused&&!listSlot.contains(active)){
   const card=[...listSlot.querySelectorAll('[data-device]')].find(n=>n.dataset.device===focused);
   const controls=card?[...card.querySelectorAll('[data-control-key]')]:[];
   (controls.find(n=>n.dataset.controlKey===active.dataset?.controlKey)||card?.querySelector('.device-open'))?.focus?.({preventScroll:true});
  }
 }
 function focusRoom(name,id=null){
  room=name;
  for(const b of view.querySelectorAll('.room-pills button'))b.setAttribute('aria-pressed',String((b.dataset.room||b.textContent)===room));
  model?.focus(room==='全部'?null:room,true,id);
  const title=view.querySelector('[data-room-heading]');if(title)title.textContent=room==='全部'?'设备':room+'的设备';
  updateTiles();
  if(spatialRoom&&name==='全部')closeSpatialPanel();
 }
 function filters(parent){
  const row=h('div',null,{class:'room-pills',role:'group','aria-label':'房间'});
  for(const name of ['全部',...data.rooms])row.append(btn(name,()=>name==='全部'?focusRoom(name):openRoomDevices(name),{'aria-pressed':String(room===name)}));
  parent.append(row);
 }
 function roomDirectory(parent){
  const rows=h('nav',null,{class:'room-pills device-room-list','aria-label':'房间'});
  for(const name of ['全部',...data.rooms]){
   const count=name==='全部'?data.devices.length:data.devices.filter(d=>d.room===name).length;
   const row=btn(null,()=>focusRoom(name),{'data-room':name,'aria-pressed':String(room===name)});
   row.append(h('span',name==='全部'?'全部设备':name),h('span',count,{class:'room-device-count'}));rows.append(row);
  }
  parent.append(rows);
 }
 function deviceRow(d){
  const row=h('article',null,{class:'product-device device-list-row'+(selected===d.id?' selected':''),'data-device':d.id});
  const open=btn(null,()=>toggleInspector(d),{class:'device-open','data-control-key':'details','aria-label':'查看'+d.name,'aria-expanded':String(selected===d.id),'aria-controls':'device-detail-panel'});
  open.append(add(h('span',null,{class:'tile-icon'+(d.controls.some(c=>c.available&&c.value==='on')?' active':'')}),ico(visualMark(d))),add(h('span',null,{class:'device-row-copy'}),h('strong',d.name),h('span',deviceSummary(d),{class:'tile-state'})));
  const details=(viewCamera=false)=>{const latest=data.devices.find(x=>x.id===d.id);if(latest)inspect(latest,{viewCamera});};
  return add(row,open,mainDeviceControls(d,{send:control,wake:wakeCamera,readCamera,viewCamera:()=>details(true),details:()=>details()}));
 }
 function updateRows(devices,active){
  // 分组和顺序稳定时只替换变化的行。签名包含写入核验所需的控制版本。
  const order=JSON.stringify([room,data.devices.length,devices.map(d=>[d.id,d.kind,d.room])]);
  const rebuild=visibleRows?.order!==order;
  const list=rebuild?h('div',null,{class:'device-rows'}):null;
  const groups=rebuild?new Map():null;
  if(rebuild)visibleRows={order,rows:new Map()};
  for(const d of devices){
   const prior=visibleRows.rows.get(d.id);
   if(prior&&active?.type==='range'&&prior.node.contains(active))continue;
   const key=JSON.stringify([selected===d.id,d.name,visualMark(d),d.camera_state,d.controls,d.triggers,deviceSummary(d)]);
   if(prior?.key===key)continue;
   const node=deviceRow(d);
   visibleRows.rows.set(d.id,{key,node});
   if(prior){prior.node.replaceWith(node);continue;}
   const name=room==='全部'?d.room:names[d.kind]||'其他';
   if(!groups.has(name)){
    const group=add(h('section',null,{class:'device-group'}),h('h3',name));
    groups.set(name,group);list.append(group);
   }
   groups.get(name).append(node);
  }
  if(list)listSlot.replaceChildren(list);
  return rebuild;
 }
 function openHomeDevice(d){
  if(model){openSpatialDevice(d);return;}
  try{sessionStorage.setItem('Friday.deviceFocus',d.id);}catch(_){}
  go('Devices');
 }
 function updateRoomList(){
  const groups=view.querySelector('.home-room-list');
  if(!groups)return;
  const rows=new Map();
  for(const d of data.devices){
   if(!d.controls.length&&d.kind!=='camera')continue;
   if(!rows.has(d.room))rows.set(d.room,[]);
   rows.get(d.room).push(d);
  }
  const key=JSON.stringify(data.devices.map(d=>[d.id,d.room,d.name,visualMark(d),deviceSummary(d),d.available]));
  if(visibleRoomKey===key)return;
  visibleRoomKey=key;
  const focused=groups.contains(document.activeElement)?document.activeElement.dataset.device:null;
  const sections=[];
  for(const [name,devices] of rows){
   const title=add(h('h3',name||'未分配房间'),h('small',devices.length+' 个设备'));
   const section=add(h('section'),title);
   for(const d of devices){
    const row=btn(null,()=>openHomeDevice(d),{'data-device':d.id});
    const state=h('span',deviceSummary(d),{class:'room-reading'});
    if(d.available===false)state.dataset.unavailable='true';
    section.append(add(row,ico(visualMark(d)),h('strong',d.name),state,ico('chevron-right')));
   }
   sections.push(section);
  }
  groups.replaceChildren(...sections);
  if(focused)Array.from(groups.querySelectorAll('button')).find(b=>b.dataset.device===focused)?.focus({preventScroll:true});
 }
 function drawHome(){
  stopPreview();model?.dispose();model=null;spacePanel=null;spatialScene=null;listSlot=null;inspectorSlot=null;visibleRows=null;visibleRoomKey=null;
  homeStatus?.dispose();homeStatus=null;view.replaceChildren();connectionSetup?.dispose();connectionSetup=null;
  if(!data.connected&&!data.simulated)view.append(add(h('section',null,{class:'home-source-banner source-offline',role:'status'}),ico('alert-circle'),add(h('div'),h('strong','家庭连接已中断'),h('p','显示上次记录，请恢复连接后再操作。')),btn('恢复连接',()=>go('Settings'))));
  const dashboard=page==='Home'?h('div',null,{class:'home-dashboard'}):null;
  const space=dashboard?h('section',null,{class:'home-space','aria-label':'家庭空间'}):null;
  if(dashboard){
   const mapped=Boolean(data.layout?.rooms?.length);
   const tools=add(h('div',null,{class:'home-space-tools'}),
    add(h('h2'),h('span',data.rooms.length+' 个房间'),h('span',data.devices.length+' 个设备')),
    add(h('div',null,{class:'home-shortcuts'}),
     btn('查看全部设备',()=>go('Devices'),{class:'primary'}),
     btn(mapped?'户型与位置':'添加户型',editHouse,{class:'text-button'})));
   dashboard.classList.toggle("has-model",mapped);space.append(tools);
   if(mapped)filters(space);
   dashboard.append(space);view.append(dashboard);
  }
  if(page==='Home'&&data.layout?.rooms?.length){
   const scene=h('section',null,{class:'house-scene','aria-label':'家庭空间控制'});spatialScene=scene;modelSlot=h('div',null,{class:'house-canvas'});scene.append(modelSlot);
   const decor=btn('陈设示意',()=>{
    const show=decor.getAttribute('aria-pressed')!=='true';
    decor.setAttribute('aria-pressed',String(show));model?.showInterior(show);
   },{'aria-pressed':'true',title:'显示或隐藏示意家具，设备位置以户型标注为准'});
   scene.append(add(h('div',null,{class:'model-toolbar'}),decor,btn('重置视角',()=>{focusRoom('全部');model?.reset();})));
   scene.append(h('span','拖动旋转 · 滚动缩放',{class:'model-hint'}));
   spacePanel=h('aside',null,{class:'spatial-panel',hidden:'',tabindex:'-1','aria-label':'空间设备控制'});
   spacePanel.addEventListener('keydown',e=>{if(e.key==='Escape'){e.preventDefault();closeSpatialPanel();}});
   placementNotice=h('div',null,{class:'spatial-placement',hidden:'',role:'status'});add(scene,spacePanel,placementNotice);space.append(scene);
   try{model=mountHouse(modelSlot,{rooms:data.layout.rooms,placements:data.layout.devices,devices:data.devices,selectedRoom:room,onRoom:openRoomDevices,onDevice:d=>openSpatialDevice(d,true),send:control,onPlace:savePlacement,onCancelPlace:cancelPlacement});}
   catch(_){modelSlot.append(add(h('div',null,{class:'product-empty'}),h('p','户型暂时无法显示，仍可在下方控制设备。'),btn('重新加载',()=>load(true))));}
   if(model&&data.layout_scope&&!data.simulated){
    const cleanup=mountFurnishing({model,scene,toolbar:scene.querySelector('.model-toolbar'),decor,snapshot:()=>data,api,
     currentRoom:()=>spatialRoomId||data.layout.rooms.find(r=>r.name===room)?.id,
     onRoom:r=>{if(spatialRoom)closeSpatialPanel(false);focusRoom(r.name,r.id);}});
    const dispose=model.dispose;
    model.dispose=()=>{cleanup();dispose();};
   }
   if(spatialRoom)drawSpatialPanel();
  }
  if(page==='Home'){
   if(!data.layout?.rooms?.length){
    space.append(h('div',null,{class:'home-room-list'}));
    updateRoomList();
   }
   const aside=h('aside',null,{class:'home-brief','aria-label':'运行与待处理事项'});dashboard.append(aside);
   homeStatus?.dispose();homeStatus=mountHomeStatus(aside,{
    api,go,devices:data.devices,simulated:data.simulated,
    onCamera:id=>{try{sessionStorage.setItem('Friday.cameraFocus',id);}catch(_){}go('Cameras');},
    onDevice:openHomeDevice,
   });
   return;
  }
  const browser=h('div',null,{class:'device-browser'});view.append(browser);roomDirectory(browser);
  const main=h('section',null,{class:'device-browser-main','aria-label':'设备列表'});browser.append(main);
  const toolbar=add(h('div',null,{class:'product-section-head device-list-heading'}),h('span',data.devices.length+' 个设备',{'data-device-count':'',class:'device-list-count'}));
  const search=h('input',null,{type:'search',placeholder:'搜索设备','aria-label':'搜索设备'});search.value=query;
  search.addEventListener('input',()=>{query=search.value;updateTiles();});toolbar.append(search,btn('米家设备',()=>go('Mijia'),{class:'text-button'}));main.append(toolbar);
  const kinds=choices([['active','可操作设备'],['全部','所有类型'],...Object.entries(names).filter(([k])=>data.devices.some(d=>d.kind===k))],'设备类型');kinds.value=category;kinds.addEventListener('change',()=>{category=kinds.value;updateTiles();});toolbar.insertBefore(kinds,search);
  const layout=h('div',null,{class:'product-device-layout'});listSlot=h('div');inspectorSlot=h('aside',null,{class:'product-inspector',id:'device-detail-panel',hidden:''});add(layout,listSlot,inspectorSlot);main.append(layout);
  listSlot.addEventListener('focusout',event=>{
   if(event.target.type==='range')queueMicrotask(()=>{if(alive)updateTiles();});
  });
  updateTiles();if(selected){const d=data.devices.find(x=>x.id===selected);if(d)inspect(d);}
 }
 async function savePlacement(device,placedRoom,position){if(placementSaving)return;placementSaving=true;model?.place(null);try{data.layout=await api('/api/home/layout/device-position',{expected_revision:data.layout.revision,expected_scope:data.layout_scope,device_id:device.id,room_id:placedRoom.id,position});cancelPlacement();toast(device.name+'的位置已保存');await load(true);}catch(_){toast('位置未保存，请刷新户型后重试',true);cancelPlacement();}finally{placementSaving=false;}}
 function editHouse(){
  if(layoutDialog?.open)return;
  const dialog=h('dialog',null,{class:'product-dialog','aria-labelledby':'house-import-title'});
  layoutDialog=dialog;
  add(dialog,h('h2','家庭空间档案',{id:'house-import-title'}),h('p','导入米家房间轮廓或 Friday 户型。先查看房间和设备位置的变化，再导入。'));
  const file=h('input',null,{type:'file',accept:'.json,application/json','aria-label':'导入家庭空间档案'});
  const out=h('div',null,{role:'status'});
  let version=0,previewController=null,saving=false;
  const active=stamp=>alive&&dialog.open&&version===stamp;
  const preview=async()=>{
   const stamp=++version;
   previewController?.abort();
   out.replaceChildren();
   const picked=file.files[0];
   if(!picked)return;
   if(picked.size>2*1024*1024){out.textContent='文件过大，请选择家庭空间 JSON。';return;}
   const controller=new AbortController();
   previewController=controller;
   out.textContent='正在预览户型变化…';
   try{
    const incoming=JSON.parse(await picked.text());
    if(!active(stamp))return;
    const report=await api('/api/home/layout/preview',{layout:incoming},{signal:controller.signal});
    if(!active(stamp))return;
    out.replaceChildren(h('p',`新增 ${report.rooms?.added?.length||0} 个房间，更新 ${report.rooms?.changed?.length||0} 个房间，新增 ${report.devices?.added?.length||0} 个设备位置。`));
    const conflicts=report.conflicts||[];
    if(conflicts.some(c=>c.kind!=='device_position_changed')){
     out.append(h('p','房间或设备归属有冲突，请核对档案后重新选择。'));return;
    }
    if(conflicts.length)out.append(h('p',`导入将更新 ${conflicts.length} 个已有的设备位置。`));
    const feedback=h('p',null,{role:'status'});
    const apply=btn(conflicts.length?'导入并更新设备位置':'导入户型',async()=>{
     if(!active(stamp)||saving)return;
     saving=true;file.disabled=apply.disabled=true;
     feedback.textContent='正在导入…';
     try{
      const layout=await api('/api/home/layout/import',{layout:incoming,expected_revision:report.base_revision,expected_scope:report.expected_scope,accept_device_changes:conflicts.length>0});
      if(!alive)return;
      data.layout=layout;
      if(dialog.open)dialog.close();
      await load(true);toast('户型已导入');
      view.querySelector('.home-space-tools .text-button')?.focus({preventScroll:true});
     }catch(error){
      if(!active(stamp))return;
      if(error.message==='layout_revision_conflict'){
       out.replaceChildren(h('p','当前户型已有更新，请重新预览。'),btn('重新预览',preview));
      }else{
       feedback.textContent='户型未能导入，请重试。';apply.disabled=false;
      }
     }finally{saving=false;file.disabled=false;}
    },{class:'primary'});
    out.append(apply,feedback);
   }catch(error){
    if(active(stamp)){
     out.textContent=error instanceof SyntaxError||error.message==='layout_invalid_import'?'文件格式不正确，请选择 Friday 户型或米家 FloorMapV3 JSON。':'暂时无法预览户型，请重试。';
     if(!(error instanceof SyntaxError)&&error.message!=='layout_invalid_import')out.append(btn('重新预览',preview));
    }
   }
  };
  file.onchange=preview;
  dialog.append(field('选择档案',file),out);
  if(data.layout){
   dialog.append(btn('撤销上次导入',async()=>{
    try{data.layout=await api('/api/home/layout/restore',{expected_revision:data.layout.revision});if(alive){dialog.close();drawHome();toast('已恢复上次户型');}}
    catch(_){if(alive)toast('没有可恢复的上一版户型',true);}
   }));
   dialog.append(btn('导出当前档案',()=>{
    const blob=new Blob([JSON.stringify(data.layout,null,2)],{type:'application/json'});
    const link=h('a',null,{href:URL.createObjectURL(blob),download:'Friday-home-layout.json'});
    link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000);
   }));
   const target=choices([['','选择需要定位的设备'],...data.devices.map(d=>[d.id,d.room+' · '+d.name])],'定位设备');
   const place=btn('在户型中定位',()=>{const d=data.devices.find(d=>d.id===target.value);if(d){dialog.close();beginPlacement(d);}});
   place.disabled=true;target.onchange=()=>{place.disabled=!target.value;};
   dialog.append(field('设备位置',target),place);
   const placed=new Set(data.layout.devices.map(p=>placedDevice(data.devices,p.id)?.id)),unplaced=data.devices.filter(d=>!placed.has(d.id));
   if(unplaced.length)dialog.append(h('p',`${unplaced.length} 个设备尚未定位，可在设备列表中控制。`));
  }
  presentationEditor(dialog);
  dialog.append(btn('完成',()=>dialog.close()));
  document.body.append(dialog);
  dialog.onclose=()=>{version++;previewController?.abort();if(layoutDialog===dialog)layoutDialog=null;dialog.remove();};
  dialog.showModal();
 }
 function presentationEditor(dialog){
  const section=add(h('section',null,{class:'presentation-editor'}),h('h3','Friday 设备样式'),h('p','为家中的实际设备选择外观。样式单独保存，重新导入户型时会保留。',{class:'caption'}));
  const profile=structuredClone(data.presentation),climate=choices([['auto','跟随设备类型'],['ceiling_vent','中央空调 · 吊顶出风口'],['wall_unit','壁挂空调']],'全屋空调样式');climate.value=profile.climate_style;
  const targets=data.devices.flatMap(d=>d.controls.filter(c=>['light','switch','climate'].includes(c.kind)).map(c=>({...c,room:d.room}))),target=choices([['','选择设备或灯光回路'],...targets.map(c=>[c.id,c.room+' · '+c.name])],'设备样式目标'),style=choices([['','自动识别']],'设备展示样式');
  target.onchange=()=>{const c=targets.find(c=>c.id===target.value);style.replaceChildren(h('option','自动识别',{value:''}));const options=c?.kind==='climate'?[['ceiling_vent','吊顶出风口'],['wall_unit','壁挂空调']]:[['main_light','主灯'],['pendant','吊灯'],['led_strip','吊顶灯带'],['downlight','筒灯'],['spotlight','射灯'],['accent_light','氛围灯'],['power_supply','照明供电（不发光）']];for(const[v,t]of options)style.append(h('option',t,{value:v}));style.value=profile.overrides[target.value]?.fixture||'';};
  style.onchange=()=>{if(!target.value)return;if(style.value)profile.overrides[target.value]={fixture:style.value};else delete profile.overrides[target.value];};
  const status=h('p','',{role:'status',class:'caption'}),save=btn('保存样式',async()=>{save.disabled=true;profile.climate_style=climate.value;try{data.presentation=await api('/api/home/presentation',{expected_revision:data.presentation.revision,profile});await load();dialog.close();drawHome();toast('设备样式已保存');}catch(_){status.textContent='样式未保存，请刷新后重试。';}finally{save.disabled=false;}},{class:'primary'});
  add(section,field('空调安装方式',climate),field('设备或回路',target),field('展示样式',style),save,status);dialog.append(section);
 }
 function drawRecordings(){
  recordingsView=mountRecordings(view,{api,isAlive:()=>alive,go,openEvidenceRecording,
   camera:recordingCamera,openArchiveSettings:onOpenArchiveSettings});
 }
 async function drawConnections(){const generation=++connectionDraw;connectionSetup?.dispose();cameraConnection?.dispose();cameraPrivacy?.dispose();view.replaceChildren();connectionSetup=mountConnectionSetup(view,{includeCamera:false,onCameraSetup:slot=>mountCameraSetup(slot)});const statusSlot=h('div');view.append(statusSlot);statusSlot.append(h('p','正在检查可选服务…'));let connections,desktop,worker;try{[connections,desktop,worker]=await Promise.all([api('/api/home/connections'),api('/desktop/status').catch(async()=>({arl:await api('/api/settings/arl/status').then(v=>({...v,metadataFreshness:v.metadata_freshness,refreshPending:v.metadata_refresh_pending})).catch(()=>null)})),api('/api/embodied/status')]);}catch(_){if(alive&&generation===connectionDraw)statusSlot.replaceChildren(h('p','可选服务状态暂不可用，家庭连接仍可在上方设置。'),btn('重试',drawConnections));return;}if(!alive||generation!==connectionDraw)return;statusSlot.remove();
  const arl=desktop?.arl?.metadata_freshness!==undefined?arlRuntimePresentation(desktop.arl):arlPresentation(desktop?.arl);const arlLabel=({connected:'已连接',registering:'正在连接',handshake_required:'尚未连接',upgrade_required:'需要更新'}[arl.state]||arl.label);
  const homeSource=connections.home.simulated?'Simulator · 示例家庭':({miloco:'Miloco','ha-read-only':'Home Assistant'}[connections.home.mode??connections.home.source]??'来源待核对');
  const rows=[['家庭设备',homeSource,connections.home.transport==='online',connections.home.simulated?'合成示例 · 未连接真实家庭':'房间、状态与设备控制'],['录像存储','系统共享目录',connections.nas.connected,connections.nas.connected?'已连接 · 可准备隐私预览':'连接后可查看录像'],['智能服务','ARL',arl.connected,arl.description,arlLabel,arl.recovery]];
  const direct=connections.file_source;if(direct){const online=direct.state==='online'&&direct.reachable===true&&direct.authenticated===true&&direct.readable===true;rows.splice(2,0,['家庭资料','NAS 直连',online,online?'资料目录可读取':'连接后可查看家庭资料目录']);}
  const list=h('section',null,{class:'connection-list'});rows.forEach(([title,source,on,description,label,recovery])=>{const info=add(h('div'),h('h2',title));if(recovery)info.append(add(h('details',null,{class:'connection-state-details'}),h('summary','连接详情'),h('p',description),h('p',recovery)));else info.append(h('p',description));const row=add(h('article',null,{class:'connection-row'}),add(h('span',null,{class:'connection-dot'+(on?' online':'')})),info,h('span',source,{class:'caption'}),h('strong',label||(on?'已连接':'需要连接')));if(title==='录像存储')info.append(btn('录像对应',()=>void openArchiveMapping(),{class:'text-button'}));list.append(row);});view.append(list);cameraConnection?.dispose();cameraConnection=mountCameraConnection(list,{api,go,legacyConnections,worker,isAlive:()=>alive});
  const intelligenceSlot=h('section',null,{'aria-label':'智能服务设置'});view.append(intelligenceSlot);
  import('/static/intelligence-settings.js').then(({mountIntelligenceSettings})=>{if(alive&&generation===connectionDraw&&intelligenceSlot.isConnected)void mountIntelligenceSettings(intelligenceSlot,{api:(path,options)=>api(path,undefined,options),onOpenConversation:()=>go('Ask Home')});}).catch(()=>{if(intelligenceSlot.isConnected)intelligenceSlot.append(h('p','智能配置暂不可读取，请刷新后重试。',{role:'status'}));});
  const archiveMapping=h('section',null,{class:'archive-mapping-settings',hidden:''});view.append(archiveMapping);let mappingLoaded=false,mappingPending=false;
  async function openArchiveMapping(){if(mappingPending)return;archiveMapping.hidden=false;if(!mappingLoaded){mappingPending=true;archiveMapping.replaceChildren(h('p','正在读取录像设置…',{role:'status'}));try{await archiveSettings(archiveMapping);mappingLoaded=true;}catch{if(alive)archiveMapping.replaceChildren(h('p','录像设置暂不可读取。',{role:'status'}),btn('重试',()=>void openArchiveMapping()));}finally{mappingPending=false;}}if(alive)archiveMapping.scrollIntoView?.({block:'start',behavior:'instant'});}
  if(requestArchiveSettings){requestArchiveSettings=false;onArchiveSettingsOpened();void openArchiveMapping();}
  cameraPrivacy?.dispose();cameraPrivacy=mountCameraPrivacy(view);
  const quiet=add(h('section',null,{class:'preference-row'}),add(h('div'),h('h2','静音语音回复')));
  let muted=Boolean(worker.quiet),savingMute=false;
  const toggle=btn(muted?'已静音':'未静音',async()=>{
   if(savingMute)return;
   savingMute=true;toggle.setAttribute('aria-busy','true');toggle.setAttribute('aria-disabled','true');
   try{
    const result=await api('/api/embodied/quiet',{quiet:!muted});
    if(!toggle.isConnected)return;
    muted=result.quiet;speechOutput?.setQuiet(muted);
    toggle.textContent=muted?'已静音':'未静音';
    toggle.setAttribute('aria-checked',String(muted));
   }catch(_){if(toggle.isConnected)toast('静音设置未保存，请重试。',true);}
   finally{savingMute=false;toggle.removeAttribute('aria-busy');toggle.removeAttribute('aria-disabled');}
  },{role:'switch','aria-label':'静音语音回复','aria-checked':String(muted)});
  quiet.append(toggle);view.append(quiet);
  speechOutput?.dispose();speechOutput=mountSpeechOutput(view,{api,isAlive:()=>alive,toast});
  const advanced=add(h('details',null,{class:'advanced-connections'}),h('summary','连接与权限详情'));advanced.addEventListener('toggle',()=>{if(advanced.open&&!advanced.loaded){advanced.loaded=true;legacyConnections(advanced);}});view.append(advanced);const nasSetup=btn('设置家庭资料连接',()=>{if(!advanced.loaded){advanced.loaded=true;legacyConnections(advanced,'settings-nas');}advanced.open=true;advanced.scrollIntoView?.({block:'start',behavior:'instant'});},{class:'text-button'});list.append(nasSetup);
  const experiments=add(h('details',null,{class:'advanced-connections'}),h('summary','实验功能与调试'));if(document.body.dataset.fileStewardEnabled==='true')experiments.append(h('p','家庭资料索引与整理预览仍在完善中。',{class:'caption'}),btn('打开资料索引预览',()=>go('Files')));const debug=h('input',null,{type:'checkbox'});debug.checked=developerMode;debug.addEventListener('change',()=>setDeveloperMode(debug.checked));experiments.append(add(h('label',null,{class:'settings-debug-toggle'}),debug,h('span','在导航中显示系统状态与调试工具')),btn('文字指令调试',()=>go('Ask Home')));view.append(experiments);
 }
 function drawAutomations(mode){
  automationView?.dispose();
  view.replaceChildren();
  automationView=mountAutomations(view,{api,go,toast,legacyRules,attentionId,automationTab,snapshot:{mode},
   loadCatalog:signal=>api('/api/home/overview',undefined,{signal,headers:{
    'X-Friday-Refresh':'passive','X-Friday-View':'automations',
   }}),
  });
 }
 async function drawInteraction(){const {mountInteractions}=await import('./interactions.js');if(alive){interactions?.dispose();view.replaceChildren();interactions=mountInteractions(view,{data,go,toast});}}
 function draw(){if(['Home','Devices'].includes(page))drawHome();else if(page==='Cameras')drawCameras();else if(page==='Settings')void drawConnections();else if(page==='Interaction')void drawInteraction();if(pendingTargets.size)syncTargets();}
 function update(){if(page==='Home')updateRoomList();homeStatus?.update(data.devices);if(page==='Cameras')updateTiles();if(['Home','Devices'].includes(page)){model?.updateDevices(data.devices);updateTiles();if(spatialRoom&&!busy&&data.devices.find(d=>d.id===spatialDevice)?.kind!=='camera'&&!spacePanel?.contains(document.activeElement))drawSpatialPanel();if(selected&&!busy&&inspectorSlot?.isConnected){const d=data.devices.find(x=>x.id===selected);if(d&&d.kind!=='camera'&&(document.activeElement===inspectorSlot||!inspectorSlot.contains(document.activeElement))){
    const open=[...inspectorSlot.querySelectorAll('details')].map(item=>item.open);
    inspect(d);
    inspectorSlot.querySelectorAll('details').forEach((item,i)=>{item.open=Boolean(open[i]);});
   }}}if(pendingTargets.size)syncTargets();}
 void load(true);if(['Home','Devices','Cameras'].includes(page)){
  document.addEventListener('visibilitychange',pollVisible);
  timer=setInterval(pollVisible,10000);
 }
 return{navigationOverview,selectTaskAttention(id){attentionId=id;automationView?.selectAttention(id);},refresh:()=>{if(homeStatus)void homeStatus.refresh();return automationView?automationView.refresh():recordingsView?recordingsView.refresh():page==='Settings'?drawConnections():load();},dispose(){alive=false;targetViews.delete(syncTargets);stopUpdates();document.removeEventListener('visibilitychange',pollVisible);layoutDialog?.close();++loadVersion;loadAbort?.abort();loadAbort=null;homeStatus?.dispose();connectionSetup?.dispose();clearInterval(timer);stopPreview();recordingsView?.dispose();cameraPrivacy?.dispose();cameraConnection?.dispose();recognitionDebug?.dispose();automationView?.dispose();model?.dispose();thumbnails?.dispose();interactions?.dispose();view.replaceChildren();}};
}
