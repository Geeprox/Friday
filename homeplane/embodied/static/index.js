const loadCalibrationCodec = () => import('./base64-bytes.js');
const debugView=new URLSearchParams(location.search).get('debug')==='1';

const $=id=>document.getElementById(id),key=new URLSearchParams(location.search).get('k')||sessionStorage.getItem('friday-view-key')||'',url=p=>p+'?k='+encodeURIComponent(key),v=$('video'),vc=v.getContext('2d'),map=$('map'),mc=map.getContext('2d'),hc=$('hand').getContext('2d');
if(debugView){document.title='Friday · 识别调试';document.querySelector('h1').textContent='识别调试';document.querySelector('header .muted').textContent='人体追踪 · 手势 · 指认';}
if(key){sessionStorage.setItem('friday-view-key',key);history.replaceState(null,'',location.pathname);}

const bodyEdges=[['nose','neck'],['neck','leftShoulder'],['neck','rightShoulder'],['leftShoulder','rightShoulder'],['leftShoulder','leftElbow'],['leftElbow','leftWrist'],['rightShoulder','rightElbow'],['rightElbow','rightWrist'],['leftShoulder','leftHip'],['rightShoulder','rightHip'],['leftHip','root'],['root','rightHip'],['leftHip','leftKnee'],['leftKnee','leftAnkle'],['rightHip','rightKnee'],['rightKnee','rightAnkle']];
const gestureNames={ok:'OK',yeah:'Yeah',open_palm:'手掌',pointing:'食指指认',hand_visible:'手部可见',
    fist:'握拳',thumb_up:'点赞',thumb_down:'拇指向下',shaka:'电话手势',horns:'摇滚手势'};
const fingers=[['wrist','thumbCMC','thumbMP','thumbIP','thumbTip'],['wrist','indexMCP','indexPIP','indexDIP','indexTip'],['wrist','middleMCP','middlePIP','middleDIP','middleTip'],['wrist','ringMCP','ringPIP','ringDIP','ringTip'],['wrist','littleMCP','littlePIP','littleDIP','littleTip']],handEdges=fingers.flatMap(a=>a.slice(1).map((b,i)=>[a[i],b]));
let latest=null,pending=null,drawing=false,shown=null,frozen=null,draft=null,editing=false,lastLive=0,editCameraMode=null,editRequest=null,saving=false;
function skeleton(c,j,edges,x,y,sx,sy,ox=0,oy=0,line=3){if(!j)return;c.lineCap='round';c.strokeStyle='#96e7ad';c.lineWidth=line;for(const [a,b]of edges){const p=j[a],q=j[b];if(!p||!q)continue;c.beginPath();c.moveTo(x+(p.x-ox)*sx,y+(p.y-oy)*sy);c.lineTo(x+(q.x-ox)*sx,y+(q.y-oy)*sy);c.stroke()}c.fillStyle='#f4fff5';for(const p of Object.values(j)){c.beginPath();c.arc(x+(p.x-ox)*sx,y+(p.y-oy)*sy,line*.8,0,7);c.fill()}}
function mark(c,x,y,label,color='#568564',r=13){c.fillStyle=color;c.beginPath();c.arc(x,y,r,0,7);c.fill();c.font='500 15px sans-serif';c.textAlign='center';c.fillStyle='#fff';c.fillText(label,x,y+5);c.textAlign='left'}
function drawMap(s){mc.clearRect(0,0,600,850);const r=s?.room||{},layout=editing?draft:r;mc.strokeStyle='#b6c3ae';mc.lineWidth=3;mc.beginPath();for(const [i,p]of (layout?.outline||[[.05,.04],[.95,.04],[.95,.97],[.05,.97]]).entries()){if(i)mc.lineTo(p[0]*600,p[1]*850);else mc.moveTo(p[0]*600,p[1]*850)}mc.closePath();mc.stroke();mc.font='18px sans-serif';mc.textAlign='center';for(const f of layout?.furniture||[]){const [x,y,w,h]=f.rect;mc.fillStyle='#dce1d5';mc.fillRect(x*600,y*850,w*600,h*850);mc.fillStyle='#86917c';mc.fillText(f.name+'·示意',(x+w/2)*600,(y+h/2)*850+6)}mc.textAlign='left';for(const seat of (editing&&draft.dynamic_seats!==false?r.seats:layout?.seats)||[]){if(seat.located===false)continue;const t=r.pointing?.find(p=>p.target===seat.id&&!p.ambiguous);mark(mc,seat.map[0]*600,seat.map[1]*850,String(seat.id),t?(t.confirmed?'#396f4c':'#80a18a'):'#a8b39e',t?22:18)}
for(const o of r.observed_furniture||[]){if(!o.ground_edge)continue;const [a,b]=o.ground_edge;mc.strokeStyle='#598261';mc.lineWidth=3;mc.beginPath();mc.moveTo(a[0]*600,a[1]*850);mc.lineTo(b[0]*600,b[1]*850);mc.stroke();mc.fillStyle='#598261';mc.font='15px sans-serif';mc.fillText(o.name+'·观测',(a[0]+b[0])*300,(a[1]+b[1])*425-12)}
for(const p of s?.people||[]){if(!p.position)continue;const x=p.position.x*600,y=p.position.y*850;mc.strokeStyle='#426d4e';mc.lineWidth=2;mc.beginPath();mc.arc(x,y,19,0,7);mc.stroke();if(p.position.method==='visible_ankle')mark(mc,x,y,'', '#426d4e',7);else{mc.setLineDash([4,5]);mc.beginPath();mc.arc(x,y,34,0,7);mc.stroke();mc.setLineDash([]);}mc.font='16px sans-serif';mc.fillStyle='#426d4e';mc.fillText(p.seat?p.seat+'号':'#'+p.id,x+19,y+5);for(const t of r.pointing||[]){if(t.person_id!==p.id||t.ambiguous)continue;const seat=r.seats.find(z=>z.id===t.target);if(!seat)continue;mc.setLineDash([6,7]);mc.beginPath();mc.moveTo(x,y);mc.lineTo(seat.map[0]*600,seat.map[1]*850);mc.stroke();mc.setLineDash([])}}
if(editing){for(const [i,a]of draft.anchors.entries())mark(mc,a.map[0]*600,a.map[1]*850,'A'+(i+1),'#627c6b',17)}else if(s?.people?.length&&!s.people.some(p=>p.position)){mc.fillStyle='#87917f';mc.font='16px sans-serif';mc.fillText('暂无可靠地面落点',50,805)}}
function drawHands(s){hc.fillStyle='#162019';hc.fillRect(0,0,640,280);const hands=[...(s?.hands||[])].sort((a,b)=>(b.gesture==='pointing')-(a.gesture==='pointing')).slice(0,2);if(!hands.length){hc.fillStyle='#849989';hc.font='18px sans-serif';hc.fillText('等待可见手部',235,145);return}for(const [i,h]of hands.entries()){const pts=Object.values(h.joints),ratio=(s.width||1920)/(s.height||1080),xs=pts.map(p=>p.x*ratio),ys=pts.map(p=>p.y),minX=Math.min(...xs),minY=Math.min(...ys),maxX=Math.max(...xs),maxY=Math.max(...ys),width=640/hands.length,scale=Math.min((width-65)/Math.max(.01,maxX-minX),190/Math.max(.01,maxY-minY)),x=i*width+(width-(maxX-minX)*scale)/2,y=40+(190-(maxY-minY)*scale)/2;skeleton(hc,h.joints,handEdges,x,y,scale*ratio,scale,minX/ratio,minY,3);hc.fillStyle='#b6d2bd';hc.font='15px sans-serif';hc.fillText((h.person_id?'人体 '+h.person_id+' · ':'')+(gestureNames[h.gesture]||'手部可见'),i*width+20,260)}}
function render(item,img){const s=item.meta;shown=item;v.width=s.width||1920;v.height=s.height||1080;vc.drawImage(img,0,0,v.width,v.height);const w=v.width,h=v.height;for(const p of s.people||[]){skeleton(vc,p.joints,bodyEdges,0,0,w,h,0,0,Math.max(2,w/450));const b=p.box;vc.fillStyle='#c9f2d2';vc.font=`${Math.max(17,w/65)}px sans-serif`;vc.fillText(p.seat?p.seat+'号':'#'+p.id,b.x*w,Math.max(25,b.y*h-10))}for(const hand of s.hands||[])skeleton(vc,hand.joints,handEdges,0,0,w,h,0,0,Math.max(2,w/650));
for(const o of s.room?.observed_furniture||[]){const b=o.box;vc.strokeStyle='#d5efdcaa';vc.lineWidth=2;vc.setLineDash([8,8]);vc.strokeRect(b.x*w,b.y*h,b.w*w,b.h*h);vc.setLineDash([]);vc.fillStyle='#c9eed1';vc.font='22px sans-serif';vc.fillText(o.name+(o.source==='detector_with_living_room_prior'?'·户型先验':'·检测'),b.x*w+8,b.y*h+27)}for(const seat of s.room?.seats||[]){const q=editing?draft.seats.find(z=>z.id===seat.id)?.image:seat.current_image;if(q)mark(vc,q[0]*w,q[1]*h,String(seat.id),'#66836bbb',Math.max(12,w/90))}for(const t of s.room?.pointing||[]){vc.strokeStyle=t.confirmed?'#b8ffca':'#d3e6d6';vc.lineWidth=4;vc.setLineDash(t.ambiguous?[6,7]:[]);vc.beginPath();vc.moveTo(t.origin[0]*w,t.origin[1]*h);vc.lineTo(t.target_image[0]*w,t.target_image[1]*h);vc.stroke();vc.setLineDash([])}if(editing){for(const [i,a]of draft.anchors.entries())mark(vc,a.image[0]*w,a.image[1]*h,'A'+(i+1),'#5c8468',18)}
$('empty').style.display='none';$('status').textContent=editing?'标定画面已冻结':'本地实时 · '+(s.people?.length||0)+' 人';$('stamp').textContent=new Date(s.received_at*1000).toLocaleTimeString('zh-CN',{hour12:false});drawMap(s);drawHands(s);const t=s.room?.pointing?.[0];$('target').textContent=t?(t.ambiguous?'目标重合，待确认':(t.confirmed?'持续指认 ':'候选 ')+t.target+' 号'):(s.hands||[]).filter(h=>h.gesture!=='hand_visible').map(h=>gestureNames[h.gesture]).filter(Boolean).join(' · ')||'等待指认';$('hold').style.width=((t?.progress||0)*100)+'%';$('hint').textContent=t?(t.ambiguous?'调整指向或座位标记':'人体 '+t.person_id+' · '+(t.confirmed?'已保持 1 秒':'继续保持指向')):'伸出食指，持续指向约 1 秒';$('metrics').textContent=`处理 ${s.processed_fps||0} fps / 采集 ${s.capture_fps||0} fps · 接收→结果 ${s.pipeline_ms||0} ms`;$('mapnote').textContent=s.room?.seat_mode==='dynamic_players'?'玩家自动锚定 · 灰色为户型示意，绿线为家具观测 · 虚线圆为支撑估计':s.room?.note||'等待点位';$('registration').textContent=({locked:s.room?.registration?.compensated?'背景已对齐 · 转动补偿':'背景已对齐',moving:'镜头转动中 · 暂停定位',settling:'画面稳定中',camera_moved:'等待背景重新对齐',background_unavailable:'背景匹配不足 · 暂停定位'})[s.room?.registration?.status]||'背景匹配中';const camera=s.camera_control;if(camera){$('cameraStatus').textContent=(camera.preset_name?camera.preset_name+' · ':'')+camera.reason;if(document.activeElement!==$('cameraMode'))$('cameraMode').value=camera.mode||'hold'}lastLive=Date.now()}
async function draw(){if(drawing||!pending||editing)return;drawing=true;const item=pending;pending=null;try{const img=await createImageBitmap(new Blob([item.jpeg],{type:'image/jpeg'}));if(!editing){render(item,img);latest=item}img.close()}catch{}drawing=false;if(pending)draw()}
function connect(){const ws=new WebSocket(`${location.protocol==='https:'?'wss:':'ws:'}//${location.host}/ws?k=${encodeURIComponent(key)}`);ws.binaryType='arraybuffer';ws.onmessage=e=>{const b=e.data,d=new DataView(b),n=d.getUint32(0),j=d.getUint32(4),meta=JSON.parse(new TextDecoder().decode(new Uint8Array(b,8,n)));if(meta.status!=='live'||!j){if(!editing){$('empty').style.display='grid';$('empty').textContent=meta.status==='stopped'?'检测已停止':'等待实时画面';$('status').textContent='视频未接通';drawMap(null);drawHands(null)}return}pending={meta,jpeg:b.slice(8+n,8+n+j)};draw()};ws.onclose=()=>setTimeout(connect,1500)}
async function control(a){await fetch(url('/api/'+a),{method:'POST'})}
async function cameraMode(mode){try{const r=await fetch(url('/api/camera'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode}),signal:AbortSignal.timeout(5000)});if(r.ok)return true}catch{}$('cameraStatus').textContent='镜头控制未就绪';return false}
function options(){const s=$('object');s.replaceChildren();for(const [kind,items]of [['anchor',draft.anchors],...(draft.dynamic_seats!==false?[]:[['seat',draft.seats]])])for(const [i,a]of items.entries()){const o=document.createElement('option');o.value=kind+':'+i;o.textContent=kind==='anchor'?'锚点 A'+(i+1)+(a.name&&a.name!=='A'+(i+1)?' · '+a.name:''):'座位 '+a.id;s.append(o)}updateCoordinateFields()}
function updateCoordinateFields(){if(!draft)return;const[type,index]=$('object').value.split(':'),obj=(type==='anchor'?draft.anchors:draft.seats)[Number(index)];if(!obj)return;for(const kind of ['image','map'])for(const[axis,i]of [['X',0],['Y',1]])$(kind+axis).value=Number(obj[kind][i]).toFixed(3)}
function selectObject(){updateCoordinateFields();redrawFrozen()}
function coordinateInput(){if(!editing||!draft)return false;const[type,index]=$('object').value.split(':'),obj=(type==='anchor'?draft.anchors:draft.seats)[Number(index)];if(!obj)return false;const updates=[];for(const kind of ['image','map'])for(const[axis,i]of [['X',0],['Y',1]]){const input=$(kind+axis),value=Number(input.value);if(!input.value.trim()||!Number.isFinite(value)||value<0||value>1){input.setAttribute('aria-invalid','true');$('editerror').textContent='坐标应在 0 到 1 之间，修改后再保存。';return false;}input.removeAttribute('aria-invalid');updates.push([kind,i,value]);}for(const[kind,i,value]of updates)obj[kind][i]=value;$('editerror').textContent='';redrawFrozen();return true;}

async function editorFailure(response,fallback){let message=fallback;try{const value=await response.json();if(typeof value.detail==='string'&&value.detail.length<=80)message=value.detail}catch{}return Object.assign(new Error(message),{userMessage:message})}
async function edit(){
 if(!latest||editing||editRequest||saving)return;
 const request={controller:new AbortController()};editRequest=request;
 $('editopenerror').textContent='';$('edit').disabled=true;editCameraMode=latest.meta.camera_control?.mode||null;
 const timer=setTimeout(()=>request.controller.abort(),6500);
 try{
  if(editCameraMode){if(!await cameraMode('hold'))throw Object.assign(new Error(),{userMessage:'镜头尚未准备好，请稍后再试'});$('cameraMode').value='hold';}
  if(editRequest!==request)return;
  const [response,{decodeBase64}]=await Promise.all([fetch(url('/api/calibration'),{signal:request.controller.signal}),loadCalibrationCodec()]);
  if(!response.ok)throw await editorFailure(response,'暂时无法打开校准，请稍后重试');
  const value=await response.json(),reference=value._reference;
  if(editRequest!==request)return;
  if(!reference||typeof reference.jpeg!=='string'||!reference.meta||!Array.isArray(value.anchors)||!Array.isArray(value.seats)||!value._source?.frame)throw new Error();
  const bytes=decodeBase64(reference.jpeg);
  delete value._reference;draft=value;const meta={...reference.meta};delete meta.camera_control;frozen={jpeg:bytes.buffer,meta};editing=true;
  $('cameraMode').disabled=true;$('mapTitle').textContent='位置图';document.body.classList.add('calibrating');$('editor').style.display='grid';
  $('seatCount').value=draft.seats.length;$('autoSeats').checked=draft.dynamic_seats!==false;$('seatCount').disabled=draft.dynamic_seats!==false;
  $('editerror').textContent='';options();await redrawFrozen();
  if(editRequest===request)editRequest=null;
 }catch(error){
  if(editRequest!==request)return;
  const message=error.userMessage||(request.controller.signal.aborted?'连接超时，请重试':'暂时无法打开校准，请稍后重试');
  cancel();$('editopenerror').textContent=message;
 }finally{clearTimeout(timer)}
}
async function redrawFrozen(){const item=frozen;if(!item)return;const img=await createImageBitmap(new Blob([item.jpeg],{type:'image/jpeg'}));try{if(editing&&frozen===item)render(item,img)}finally{img.close()}}
function cancel(){if(saving)return;$('mapTitle').textContent='玩家位置';editRequest?.controller.abort();editRequest=null;editing=false;frozen=null;draft=null;document.body.classList.remove('calibrating');$('editor').style.display='none';$('edit').disabled=false;$('cameraMode').disabled=false;const prior=editCameraMode;editCameraMode=null;if(prior)cameraMode(prior);draw();$('edit').focus()}
function toggleAutoSeats(){draft.dynamic_seats=$('autoSeats').checked;$('seatCount').disabled=draft.dynamic_seats;options();redrawFrozen()}
function resizeSeats(){const n=Math.max(2,Math.min(12,Number($('seatCount').value)||6));draft.seats=Array.from({length:n},(_,i)=>draft.seats[i]||{id:i+1,image:[.77+.10*Math.cos(i/n*2*Math.PI),.42+.08*Math.sin(i/n*2*Math.PI)],map:[.5+.28*Math.cos(i/n*2*Math.PI),.30+.18*Math.sin(i/n*2*Math.PI)]});options();redrawFrozen()}
for(const [canvas,kind]of [[v,'image'],[map,'map']])canvas.addEventListener('click',e=>{if(!editing)return;const [type,index]=$('object').value.split(':'),obj=(type==='anchor'?draft.anchors:draft.seats)[Number(index)],r=canvas.getBoundingClientRect();obj[kind]=[Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))];updateCoordinateFields();redrawFrozen()});
async function save(){
 if(saving||!editing||!frozen)return;
 if(!coordinateInput()){$('editor').querySelector('[aria-invalid="true"]')?.focus();return;}
 const button=$('editor').querySelector('[data-click="save()"]'),cancelButton=$('editor').querySelector('[data-click="cancel()"]');
 const label=button?.textContent;saving=true;if(button){button.disabled=true;button.textContent='保存中…'}if(cancelButton)cancelButton.disabled=true;
 try{
  draft.mode='relative_calibrated';let binary='';for(const b of new Uint8Array(frozen.jpeg))binary+=String.fromCharCode(b);
  const res=await fetch(url('/api/calibration'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:draft,reference_jpeg:btoa(binary)}),signal:AbortSignal.timeout(12000)});
  if(!res.ok)throw await editorFailure(res,'暂时无法保存，请稍后重试');
  const result=await res.json();if(result.saved!==true)throw new Error();
  saving=false;latest=null;pending=null;cancel();$('empty').style.display='grid';$('empty').textContent='正在更新空间';
 }catch(error){$('editerror').textContent=error.userMessage||'暂时无法确认保存结果，请重新打开校准查看'}
 finally{saving=false;if(button){button.disabled=false;button.textContent=label}if(cancelButton)cancelButton.disabled=false}
}
setInterval(()=>{if(!editing&&lastLive&&Date.now()-lastLive>1500){$('empty').style.display='grid';$('empty').textContent='画面已过期';drawMap(null);drawHands(null);$('target').textContent='等待实时画面';$('hold').style.width='0%'}},500);drawHands(null);drawMap(null);connect();

function delegatedCall(node,call){switch(call){case 'cameraMode(this.value)': cameraMode(node.value); break;
case 'cancel()': cancel(); break;
case "control('seats_reset')": control('seats_reset'); break;
case "control('start')": control('start'); break;
case "control('stop')": control('stop'); break;
case 'document.documentElement.requestFullscreen?.()': document.documentElement.requestFullscreen?.(); break;
case 'edit()': edit(); break;
case 'resizeSeats()': resizeSeats(); break;
case 'selectObject()': selectObject(); break;
case 'coordinateInput()': coordinateInput(); break;
case 'save()': save(); break;
case 'toggleAutoSeats()': toggleAutoSeats(); break;}}
for(const kind of ['click','change','input'])document.addEventListener(kind,e=>{const node=e.target.closest('[data-'+kind+']');if(node)delegatedCall(node,node.getAttribute('data-'+kind));});
