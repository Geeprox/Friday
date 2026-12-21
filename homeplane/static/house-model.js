// Geometry and stable identities come from the import. Friday owns the visual
// proportions, materials and device styles; missing fixture positions stay unset.
import * as T from './vendor/three.module.js';
import {clearFloor,dressRooms} from './house-interior.js';
import {mainDeviceControls} from './device-controls.js';
import {inLayoutRoom,modelPoint,sourcePoint,placedDevice,roomLighting,directPower,roomDeviceSummary} from './house-appearance.js';
import {createDeviceModel,disposeRenderer} from './device-models.js';
export const defaultRooms=[];
const WALL_HEIGHT=1.34,WALL_THICKNESS=.118,INITIAL_ANGLE=-.42;
const world=p=>{const[x,z]=modelPoint(p);return new T.Vector3(x,0,z);};
function center(points){let x=0,z=0,area=0;for(let i=0;i<points.length;i++){const a=points[i],b=points[(i+1)%points.length],cross=a[0]*b[1]-b[0]*a[1];area+=cross;x+=(a[0]+b[0])*cross;z+=(a[1]+b[1])*cross;}return Math.abs(area)>1e-8?[x/(3*area),z/(3*area)]:points[0];}
// A small room-distance texture gives light strips a soft edge instead of a
// rectangular overlay. ShapeGeometry itself clips concave rooms and holes.
function roomDistance(rings,bounds){
 const n=128,pixels=new Uint8Array(n*n),[x,y,w,h]=bounds;
 const edges=rings.flatMap(r=>r.map((a,i)=>[a,r[(i+1)%r.length]]));
 for(let row=0;row<n;row++)for(let col=0;col<n;col++){
  const px=x+(col+.5)/n*w,py=y+(row+.5)/n*h;let nearest=Infinity;
  for(const[a,b]of edges){const dx=b.x-a.x,dy=b.y-a.y,den=dx*dx+dy*dy,t=den?T.MathUtils.clamp(((px-a.x)*dx+(py-a.y)*dy)/den,0,1):0;nearest=Math.min(nearest,Math.hypot(px-a.x-t*dx,py-a.y-t*dy));}
  pixels[row*n+col]=Math.round(Math.min(1,nearest/1.5)*255);
 }
 const texture=new T.DataTexture(pixels,n,n,T.RedFormat);texture.minFilter=texture.magFilter=T.LinearFilter;texture.needsUpdate=true;return texture;
}
function floorMaterial(rings){
 const points=rings.flat(),xs=points.map(p=>p.x),ys=points.map(p=>p.y),bounds=[Math.min(...xs),Math.min(...ys),Math.max(...xs)-Math.min(...xs),Math.max(...ys)-Math.min(...ys)];
 const distance=roomDistance(rings,bounds),uniforms={fridayBounds:{value:new T.Vector4(...bounds)},fridayDistance:{value:distance},fridayEnergy:{value:new T.Vector4()},fridayAccent:{value:0},fridaySelected:{value:0},fridayTint:{value:new T.Color(0xffcd86)},fridayPoints:{value:Array.from({length:12},()=>new T.Vector4(0,0,1,0))}};
 const material=new T.MeshStandardMaterial({color:0xc3a786,roughness:.76});
 material.onBeforeCompile=shader=>{
  Object.assign(shader.uniforms,uniforms);
  shader.vertexShader='varying vec2 fridayPosition;\n'+shader.vertexShader.replace('#include <begin_vertex>','#include <begin_vertex>\nfridayPosition=position.xy;');
  shader.fragmentShader=`varying vec2 fridayPosition;
   uniform vec4 fridayBounds,fridayEnergy; uniform sampler2D fridayDistance;
   uniform float fridayAccent,fridaySelected; uniform vec3 fridayTint; uniform vec4 fridayPoints[12];
   float fridayLight(){
    float edge=texture2D(fridayDistance,(fridayPosition-fridayBounds.xy)/fridayBounds.zw).r*1.5;
    float strips=exp(-edge*3.8)*fridayEnergy.y;
    float pools=0.0;
    for(int i=0;i<12;i++){vec4 p=fridayPoints[i];float r=length(fridayPosition-p.xy)/max(.08,p.z);pools+=exp(-r*r*2.0)*p.w;}
    return clamp(fridayEnergy.x*.88+strips*.72+fridayEnergy.y*.20+fridayEnergy.z*.24+fridayEnergy.w*.20+fridayAccent*.16+pools*.36,0.0,1.0);
   }
  `+shader.fragmentShader;
  shader.fragmentShader=shader.fragmentShader.replace('#include <color_fragment>',`#include <color_fragment>
   // 以模型坐标排板。按屏幕导数淡出远景接缝，避免转动时闪烁。
   vec2 pl=fridayPosition/vec2(1.54,.205);
   pl.x+=floor(pl.y)*.381966;
   vec2 board=floor(pl);
   float grain=fract(sin(dot(board,vec2(41.3,73.7)))*1752.4);
   vec2 uv=fract(pl);
   float seam=min(min(uv.x,1.-uv.x)*1.54,min(uv.y,1.-uv.y)*.205);
   float width=max(.006,length(fwidth(fridayPosition)));
   float edge=texture2D(fridayDistance,(fridayPosition-fridayBounds.xy)/fridayBounds.zw).r;
   float fiber=sin(uv.y*32.+sin(uv.x*7.+grain*5.)+grain*6.);
   diffuseColor.rgb*= (.87+grain*.20+fiber*.032)*(.58+.42*smoothstep(.0,.26,edge));
   diffuseColor.rgb*= 1.-.16*(1.-smoothstep(.0,width,seam))*min(1.,.021/width);
   float fridayGlow=fridayLight();
   diffuseColor.rgb=mix(diffuseColor.rgb,fridayTint,fridayGlow*.46);
   diffuseColor.rgb=mix(diffuseColor.rgb,vec3(.56,.58,.55),fridaySelected*.12);
  `).replace('#include <emissivemap_fragment>','#include <emissivemap_fragment>\ntotalEmissiveRadiance+=fridayTint*fridayGlow*.16;');
 };
 material.customProgramCacheKey=()=> 'friday-oak-v2';
 return {material,uniforms,distance};
}
// 首帧交给 GPU 后先显示房间按钮，完成前不让浏览器合成尚未就绪的画布。
// 在途的缩放、定位和状态变化由下一帧统一绘制，随页面一起释放等待。
export function prepareHouseCanvas(renderer,requestPaint){
 const canvas=renderer.domElement,gl=renderer.getContext();
 let first=true,fence=null,frame=0;
 function release(){
  if(!fence)return;
  cancelAnimationFrame(frame);
  gl.deleteSync(fence);
  fence=null;
  canvas.style.visibility='';
 }
 function check(){
  if(!fence)return;
  if(gl.clientWaitSync(fence,0,0)===gl.TIMEOUT_EXPIRED){
   frame=requestAnimationFrame(check);
   return;
  }
  release();
  requestPaint();
 }
 function restore(){
  // 丢失上下文时旧同步对象已由驱动释放。
  cancelAnimationFrame(frame);
  fence=null;
  canvas.style.visibility='';
  first=true;
  requestPaint(true);
 }
 canvas.addEventListener('webglcontextrestored',restore);
 return {
  pending:()=>Boolean(fence),
  submitted(){
   if(!first)return;
   first=false;
   fence=gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE,0);
   if(!fence)return;
   canvas.style.visibility='hidden';
   gl.flush();
   frame=requestAnimationFrame(check);
  },
  dispose(){
   canvas.removeEventListener('webglcontextrestored',restore);
   release();
  }
 };
}

export function mountHouse(container,{rooms,devices,placements=[],selectedRoom,onRoom,onDevice,send,onPlace,onCancelPlace}){
 let alive=true,angle=INITIAL_ANGLE,elevation=1.26,zoom=1,down=null,moved=false,placing=null,focusedRoom=selectedRoom;
 let frame=0,focusMotion=null,lightMotion=null,width=0,height=0,sceneDevicesKey=null;
 const motionPreference=matchMedia('(prefers-reduced-motion: reduce)');
 const scene=new T.Scene(),camera=new T.OrthographicCamera(-10,10,10,-10,.1,100),renderer=new T.WebGLRenderer({antialias:true,alpha:true,powerPreference:'low-power'});
 renderer.setPixelRatio(Math.min(devicePixelRatio,2));renderer.setClearColor(0,0);renderer.shadowMap.enabled=true;renderer.shadowMap.type=T.PCFSoftShadowMap;renderer.outputColorSpace=T.SRGBColorSpace;renderer.toneMapping=T.ACESFilmicToneMapping;renderer.toneMappingExposure=1.05;
 container.append(renderer.domElement);renderer.domElement.tabIndex=0;renderer.domElement.setAttribute('aria-label','家庭空间。方向键旋转，加减键缩放。定位设备时，方向键移动位置，回车保存，Esc 取消。');
 scene.add(new T.HemisphereLight(0xfff9ee,0xa69174,1.44));const sun=new T.DirectionalLight(0xfff4e7,2.05);sun.position.set(-7,15,8);sun.castShadow=true;sun.shadow.mapSize.set(2048,2048);Object.assign(sun.shadow.camera,{left:-18,right:18,top:18,bottom:-18});sun.shadow.bias=-.0003;sun.shadow.normalBias=.012;sun.shadow.radius=3;scene.add(sun);
 // 灯光着色和相机缩放不改变投影。只在遮挡物变化时更新深度图。
 sun.shadow.autoUpdate=false;
 sun.shadow.needsUpdate=true;
 const group=new T.Group();scene.add(group);const floors=[],interactive=[],labels=[],markers=[],walls=[],roomInfo=new Map();
 function box(parent,w,height,d,x,y,z,color){const mesh=new T.Mesh(new T.BoxGeometry(w,height,d),new T.MeshStandardMaterial({color,roughness:.85}));mesh.position.set(x,y,z);mesh.castShadow=true;mesh.receiveShadow=true;parent.add(mesh);return mesh;}
 function label(text,p,y,kind,action,roomId=null){
  const isRoom=kind==='room-label',n=document.createElement(isRoom?'div':'button');n.className='model-label '+kind;
  let wire=null,dot=null;
  if(isRoom){
   n.classList.add('model-room-anchor');
   const title=document.createElement('button');title.type='button';title.className='model-room-name';title.onclick=action;
   const name=document.createElement('strong');name.textContent=text;
   const summary=document.createElement('span');summary.className='model-room-summary';
   const chevron=document.createElement('span');chevron.className='icon icon-chevron-right';chevron.setAttribute('aria-hidden','true');title.append(name,summary,chevron);
   const pad=document.createElement('div');pad.className='room-actions';
   n.append(title,pad);n.dataset.room=text;
   dot=document.createElement('span');dot.className='room-pin';dot.setAttribute('aria-hidden','true');
   n.addEventListener('pointerenter',()=>dot.classList.add('highlight'));
   n.addEventListener('pointerleave',()=>dot.classList.remove('highlight'));
   container.append(dot);
   wire=document.createElementNS('http://www.w3.org/2000/svg','line');links.append(wire);
  }else{n.type='button';n.textContent=text;n.onclick=action;}
  container.append(n);labels.push({node:n,room:roomId,wire,dot,point:new T.Vector3(p.x,y,p.z)});return n;
 }
 const links=document.createElementNS('http://www.w3.org/2000/svg','svg');links.classList.add('model-room-links');links.setAttribute('aria-hidden','true');container.append(links);
 const all=[],areas=[];
 for(const room of rooms){
  const pieces=[{polygon:room.polygon,holes:room.holes||[]},...(room.parts||[])],roomFloors=[],points=[];
  for(const piece of pieces){
   const pts=piece.polygon.map(world);all.push(...pts);points.push(...pts);const rings=[piece.polygon,...(piece.holes||[])].map(r=>r.map(p=>{const w=world(p);return new T.Vector2(w.x,-w.z);})),shape=new T.Shape(rings[0]);
   for(const hole of rings.slice(1))shape.holes.push(new T.Path(hole));const visual=floorMaterial(rings);
   if(piece===pieces[0])areas.push({id:room.id,name:room.name,rings,area:clearFloor(rings)});
   const floor=new T.Mesh(new T.ShapeGeometry(shape),visual.material);floor.rotation.x=-Math.PI/2;floor.receiveShadow=true;floor.userData.room=room;group.add(floor);floors.push(floor);roomFloors.push({...visual,mesh:floor});interactive.push(floor);
   // 按真实外轮廓和孔洞挤出楼板。近侧墙体保留剖面，远侧墙体接受日照。
   const slab=new T.Mesh(new T.ExtrudeGeometry(shape,{depth:.22,steps:1,bevelEnabled:false}),new T.MeshStandardMaterial({color:0x938372,roughness:.84}));
   slab.rotation.x=-Math.PI/2;slab.position.y=-.23;slab.castShadow=true;slab.receiveShadow=true;group.add(slab);
   for(const ring of [piece.polygon,...(piece.holes||[])]){
    const edge=ring.map(world),signedArea=edge.reduce((sum,a,i)=>{const b=edge[(i+1)%edge.length];return sum+a.x*b.z-b.x*a.z;},0);
    for(let i=0;i<edge.length;i++){
     const a=edge[i],b=edge[(i+1)%edge.length],length=a.distanceTo(b);
     const wall=box(group,length+WALL_THICKNESS/2,WALL_HEIGHT,WALL_THICKNESS,(a.x+b.x)/2,WALL_HEIGHT/2,(a.z+b.z)/2,0xf1eee5);
     wall.rotation.y=-Math.atan2(b.z-a.z,b.x-a.x);
     const sill=box(group,length+.045,.084,WALL_THICKNESS+.024,wall.position.x,.043,wall.position.z,0xb7a68e);
     sill.rotation.y=wall.rotation.y;
     const outward=new T.Vector3(b.z-a.z,0,a.x-b.x).normalize().multiplyScalar(signedArea>0?1:-1);
     walls.push({mesh:wall,outward,room:room.name});
    }
   }
  }
  const {area}=areas.at(-1);
  const c=area?new T.Vector3(area.x,0,area.z):world(center(room.polygon)),bounds=new T.Box3().setFromPoints(points),size=bounds.getSize(new T.Vector3()),node=label(room.name,c,.08,'room-label',()=>onRoom(room.name,room.id),room.id);
  roomInfo.set(room.id,{room,center:c,size,floors:roomFloors,label:node,pin:labels.at(-1).dot});
 }
 let interior=dressRooms(areas);group.add(interior);
 // 俯视编辑和实例绘制共享同一个可用矩形、原点和轴向，保留凹角和孔洞。
 function floorPlan(id){
  const room=areas.find(r=>r.id===id);
  if(!room?.area)return null;
  const {rings,area}=room,vertices=rings[0],xs=vertices.map(v=>v.x),zs=vertices.map(v=>-v.y);
  const x=Math.min(...xs),z=Math.min(...zs),w=Math.max(...xs)-x,d=Math.max(...zs)-z;
  return {w,d,path:rings.map(ring=>'M'+ring.map(v=>[v.x-x,-v.y-z].join(',')).join('L')+'Z').join(' '),
   left:(area.x-x-area.w/2)/w,top:(area.z-z-area.d/2)/d,width:area.w/w,depth:area.d/d,aspect:area.w/area.d};
 }
 function furnish(rooms){
  if(!alive)return;
  const next=dressRooms(areas.map(room=>({...room,items:rooms[room.id]})));
  next.visible=interior.visible;
  group.remove(interior);
  for(const mesh of interior.children){mesh.dispose();mesh.geometry.dispose();mesh.material.dispose();}
  group.add(next);interior=next;
  sun.shadow.needsUpdate=true;
  requestPaint();
 }
 function fixture(d,p){
  const node=new T.Group(),kind=d.presentation?.fixture;node.position.set(p.x,0,p.z);group.add(node);
  const deviceModel=createDeviceModel(d);node.add(deviceModel.group);
  deviceModel.group.scale.setScalar(.65);
  if(d.presentation?.mount==='ceiling')deviceModel.group.position.y=WALL_HEIGHT-.3;
  node.traverse(o=>{if(o.isMesh)o.userData.device=d;});interactive.push(node);
  const caption=label('',p,kind==='ceiling_vent'?WALL_HEIGHT:.8,'device-label',()=>onDevice(node.userData.device));node.userData.device=d;
  const icon=document.createElement('span');icon.className='icon icon-'+({ceiling_vent:'ceiling-vent',led_strip:'light-strip',downlight:'downlight',spotlight:'spotlight',pendant:'pendant',power_supply:'plug'}[kind]||{light:'bulb',cover:'adjustments-horizontal',camera:'video',climate:'ceiling-vent'}[d.kind]||'devices');icon.setAttribute('aria-hidden','true');
  const name=document.createElement('span');name.textContent=d.name;caption.append(icon,name);caption.title=d.name;caption.setAttribute('aria-label','控制'+d.name);
  return {id:d.id,node,caption,deviceModel};
 }
 for(const placement of placements){const d=placedDevice(devices,placement.id);if(d)markers.push(fixture(d,world(placement.position)));}
 const bounds=new T.Box3().setFromPoints(all),fullTarget=bounds.getCenter(new T.Vector3()),extent=bounds.getSize(new T.Vector3());let target=fullTarget.clone(),viewSize=1,fullSize=1;
 function fitHome(aspect){
  let x=0,z=0;
  for(const p of all){
   const dx=p.x-fullTarget.x,dz=p.z-fullTarget.z;
   x=Math.max(x,Math.abs(dx*Math.cos(angle)-dz*Math.sin(angle)));
   z=Math.max(z,Math.abs(dx*Math.sin(angle)+dz*Math.cos(angle)));
  }
  return Math.max((x*2+.75)/aspect,(z*2*elevation+WALL_HEIGHT*1.65)/Math.hypot(1,elevation))*1.08;
 }
 const ground=new T.Mesh(new T.PlaneGeometry(150,150),new T.ShadowMaterial({opacity:.23}));ground.rotation.x=-Math.PI/2;ground.position.y=-.245;ground.receiveShadow=true;scene.add(ground);
 const firstFrame=prepareHouseCanvas(renderer,restored=>{
  if(restored)sun.shadow.needsUpdate=true;
  requestPaint();
 });
 function requestPaint(){if(alive&&!frame)frame=requestAnimationFrame(paintFrame);}
 function paintFrame(now){
  frame=0;
  if(!alive)return;
  if(focusMotion){
   const {started,from,destination,initial,size}=focusMotion;
   const t=motionPreference.matches?1:T.MathUtils.clamp((now-started)/240,0,1),ease=1-(1-t)**3;
   target.copy(from).lerp(destination,ease);viewSize=initial+(size-initial)*ease;
   if(t===1)focusMotion=null;
  }
  if(lightMotion){
   const {started,changes}=lightMotion;
   const t=motionPreference.matches?1:T.MathUtils.clamp((now-started)/160,0,1),ease=1-(1-t)**3;
   for(const c of changes){
    c.u.fridayEnergy.value.copy(c.from).lerp(c.energy,ease);
    c.u.fridayAccent.value=c.fromAccent+(c.accent-c.fromAccent)*ease;
    c.u.fridayTint.value.copy(c.fromTint).lerp(c.tint,ease);
   }
   if(t===1)lightMotion=null;
  }
  paint();
  if(focusMotion||lightMotion)requestPaint();
 }
 function paint(){
  const w=container.clientWidth,wide=w>=780;
  if(!w||!container.clientHeight)return;
  const h=wide?container.clientHeight:Math.min(478,Math.round(w*.84)+50),aspect=w/h;
  container.classList.toggle('stacked-model',!wide);
  container.style.setProperty('--map-height',h+'px');
  fullSize=fitHome(wide?(w-440)/h:aspect);
  if(!focusedRoom&&!focusMotion)viewSize=fullSize;
  const half=viewSize/zoom/2;camera.left=-half*aspect;camera.right=half*aspect;camera.top=half;camera.bottom=-half;camera.position.set(target.x+Math.sin(angle)*24,elevation*24,target.z+Math.cos(angle)*24);camera.lookAt(target);camera.updateProjectionMatrix();
  const facing=new T.Vector3(Math.sin(angle),0,Math.cos(angle));
  for(const {mesh,outward} of walls){
   const near=T.MathUtils.clamp((outward.dot(facing)+.1)/.7,0,1);
   const cut=1-.90*near;
   if(mesh.scale.y!==cut)sun.shadow.needsUpdate=true;
   mesh.scale.y=cut;mesh.position.y=WALL_HEIGHT*cut/2;
  }
  if(firstFrame.pending())camera.updateMatrixWorld();
  else{
   if(w!==width||h!==height){renderer.setSize(w,h,false);width=w;height=h;}
   renderer.render(scene,camera);
   firstFrame.submitted();
  }
  const roomLabels=[];
  labels.forEach(({node,point,room,wire,dot})=>{
   const p=point.clone().project(camera),x=(p.x*.5+.5)*w,y=(-p.y*.5+.5)*h;
   const hidden=p.z>1||p.x<-1.2||p.x>1.2||p.y<-1.2||p.y>1.2||Boolean(room&&roomInfo.has(focusedRoom)&&focusedRoom!==room);
   if(node.hidden!==hidden){node.hidden=hidden;if(dot)dot.hidden=hidden;if(wire)wire.style.display=hidden?'none':'';}
   if(!hidden&&room)roomLabels.push({node,wire,dot,anchorX:x,anchorY:y});
   else if(!hidden){node.style.left=x+'px';node.style.top=y+'px';}
  });
  const projected=roomLabels.map(p=>({...p,w:p.node.offsetWidth||132,h:p.node.offsetHeight||64}));
  // 先按投影左右分组，再按高度排版。引线始终连到对应区域。
  const sceneBox=container.parentElement;
  const sorted=projected.slice().sort((a,b)=>a.anchorX-b.anchorX);
  const arranged=[];
  if(wide){
   // 保持投影的左右次序。高度差不大时优先平分，避免设备多的单个房间撑高整屋。
   const total=sorted.reduce((sum,p)=>sum+p.h+10,0);
   let mid=sorted.length,left=0,best=Infinity;
   for(let i=1;i<sorted.length;i++){
    left+=sorted[i-1].h+10;
    const cost=Math.max(left,total-left)+Math.abs(i-sorted.length/2)*28;
    if(cost<best){mid=i;best=cost;}
   }
   const sides=[sorted.slice(0,mid),sorted.slice(mid)];
   const heights=sides.map(side=>side.reduce((sum,p)=>sum+p.h+10,0));
   sceneBox.style.minHeight=(84+Math.max(...heights))+'px';
   for(const [index,side] of sides.entries()){
    const gap=Math.max(10,(h-heights[index]-100)/(side.length+1)+10);
    let y=44+gap;
    for(const p of side.sort((a,b)=>a.anchorY-b.anchorY)){
     const edge=20+p.w/2;
     arranged.push({...p,x:index?w-edge:edge,y:y+p.h/2});y+=p.h+gap;
    }
   }
  }else{
   // 小屏将操作排在模型下方。按户型导入顺序排版，旋转时手指下的按钮不换房间。
   const columns=w>=675?3:w>=450?2:1;
   const cell=(w-16)/columns;
   let y=h;
   for(let i=0;i<projected.length;i+=columns){
    const row=projected.slice(i,i+columns);
    row.forEach((p,j)=>arranged.push({...p,x:8+(j+.5)*cell,y:y+p.h/2}));
    y+=Math.max(...row.map(p=>p.h))+8;
   }
   sceneBox.style.minHeight=(y+12)+'px';
  }
  for(const p of arranged){
   p.node.style.left=p.x+'px';p.node.style.top=p.y+'px';
   p.wire.setAttribute('x1',p.anchorX);p.wire.setAttribute('y1',p.anchorY);
   p.wire.setAttribute('x2',p.x+(wide?Math.sign(p.anchorX-p.x)*p.w/2:0));p.wire.setAttribute('y2',p.y);
   p.dot.style.left=p.anchorX+'px';p.dot.style.top=p.anchorY+'px';
  }

 }
 // 房间坐标来自导入。没有安装点的设备只绑定到所属房间。
 function shortcuts(info,next){
  const pad=info.label.querySelector('.room-actions');
  const items=next.filter(d=>inLayoutRoom(d,info.room)&&d.controls?.length&&d.kind!=='camera'
   &&!(directPower(d)&&markers.some(m=>m.id===d.id)));
  const key=JSON.stringify(items.map(d=>[d.id,d.name,d.kind,d.controls]));
  if(key===info.actionsKey)return;
  info.actionsKey=key;
  const active=document.activeElement;
  const selected=pad.contains(active)?active.dataset.controlKey:null;
  const selectedPin=info.pin.contains(active)?active.dataset.controlTarget:null;
  const lights=items.filter(d=>d.kind==='light'&&directPower(d));
  const main=lights.length===1?lights:lights.filter(d=>directPower(d).presentation?.lighting_role==='main');
  info.pin.replaceChildren();
  info.pin.setAttribute('aria-hidden',String(main.length!==1));
  if(main.length===1){
   const d=main[0],c=directPower(d);
   const power=mainDeviceControls(d,{send,compact:true}).querySelector('.device-power-button');
   if(power){
    power.querySelector('.icon').className='icon icon-bulb';
    power.dataset.controlTarget=c.id;
    power.title=power.getAttribute('aria-label');
    info.pin.append(power);
    if(selectedPin===c.id)power.focus({preventScroll:true});
   }
  }
  pad.replaceChildren();
  const short=name=>name.startsWith(info.room.name)&&name!==info.room.name?name.slice(info.room.name.length):name;
  for(const d of items){
   const actions=mainDeviceControls(d,{send,compact:true,details:()=>onDevice(d)});
   const buttons=Array.from(actions.querySelectorAll('button'));
   if(!buttons.length)continue;
   const group=document.createElement('div');group.className='room-device';
   group.setAttribute('role','group');group.setAttribute('aria-label',d.name);
   group.dataset.kind=d.kind;
   const entry=d.controls.find(c=>c.kind===d.kind)||d.controls[0];
   function caption(label){
    const tag=document.createElement('span');
    tag.textContent=short(label);tag.className='room-device-name';tag.title=label;
    return tag;
   }
   if(d.kind==='cover'){
    const tag=caption(d.name),a=entry.attributes||{};
    let text='';
    if(entry.available&&!entry.pending){
     if(a.cover_diagnostic||a.feedback_quality==='unreliable')text='待确认';
     else if(Number.isFinite(a.current_position))text=a.current_position+'%';
    }
    if(text){
     const reading=document.createElement('small');reading.textContent=text;
     if(a.cover_diagnostic)reading.title=Number.isInteger(a.cover_status_code)?'位置未确认 · 状态码 '+a.cover_status_code:'位置未确认';
     tag.append(reading);
    }
    group.append(tag);
   }
   const multi=buttons.length>1&&buttons.every(b=>b.classList.contains('device-power-button'));
   if(multi){
    group.classList.add('room-channels');
    group.append(caption(d.name));
   }
   for(const b of buttons){
    const control=d.controls.find(c=>c.id===b.dataset.controlTarget);
    b.title=b.getAttribute('aria-label');
    if(b.classList.contains('device-power-button')){
     const icon=b.querySelector('.icon');
     const kind={light:'bulb',climate:'ceiling-vent',switch:'plug',fan:'fan'}[d.kind];
     if(kind)icon.className='icon icon-'+kind;
     const label=multi&&control?.name?control.name:d.name;
     const prefix=d.name+' · ';
     const tag=caption(multi&&label.startsWith(prefix)?label.slice(prefix.length):label);
     if(tag.textContent.length>4)group.classList.add('room-long-name');
     b.append(tag);
    }
    if(b.dataset.controlKey.startsWith('temperature:1:')){
     const value=document.createElement('span'),t=entry.attributes?.temperature;
     value.className='room-target';
     value.textContent=entry.available&&!entry.pending&&Number.isFinite(t)?t+'°':'—';
     value.title='设定温度';value.setAttribute('aria-label',d.name+'设定温度 '+value.textContent);
     group.append(value);
    }
    group.append(b);
   }
   pad.append(group);
  }
  // 短名称成对排布。每段落单的开关占满本行，图标和后续设备左侧对齐。
  let half=null;
  for(const item of pad.children){
   if(item.matches('.room-long-name,.room-channels,[data-kind=climate],[data-kind=cover]')){
    half?.classList.add('room-full');
    half=null;
   }else half=half?null:item;
  }
  half?.classList.add('room-full');
  if(selected)Array.from(pad.querySelectorAll('button')).find(b=>b.dataset.controlKey===selected)?.focus({preventScroll:true});
 }
 function lighting(next,animated=true){
  const key=JSON.stringify(next.map(d=>[d.id,d.name,d.room,d.room_id,d.kind,d.available,d.presentation,d.bindings,d.controls]));
  if(key===sceneDevicesKey)return;
  sceneDevicesKey=key;
  const changes=[];
  for(const info of roomInfo.values()){
   const state=roomLighting(next,info.room),energy=new T.Vector4(state.main,state.strip,state.downlight,state.spotlight),tint=new T.Color(0xffc56e).lerp(new T.Color(0xe7efff),T.MathUtils.clamp((state.kelvin-2700)/4300,0,1));
   info.label.classList.toggle('lit',state.lights.length>0);
   shortcuts(info,next);
   const summary=roomDeviceSummary(next,info.room);info.label.querySelector('.model-room-summary').textContent=summary.on?summary.on+' 开启':'';
   info.label.querySelector('.model-room-name').setAttribute('aria-label','查看'+info.room.name+'设备，'+summary.label);
   info.label.dataset.hasOffline=String(summary.unavailable>0);
   for(const f of info.floors){
    changes.push({u:f.uniforms,from:f.uniforms.fridayEnergy.value.clone(),energy,accent:state.accent,fromAccent:f.uniforms.fridayAccent.value,tint,fromTint:f.uniforms.fridayTint.value.clone()});
    f.uniforms.fridayPoints.value.forEach(p=>p.w=0);let i=0;
    for(const light of state.lights){const point=placements.find(p=>placedDevice(next,p.id)?.id===light.device);if(!point||i>=12)continue;const p=world(point.position),radius={main:2.6,strip:.7,downlight:.6,spotlight:.4,accent:.9}[light.role];f.uniforms.fridayPoints.value[i++].set(p.x,-p.z,radius,light.level);}
   }
  }
  for(const {id,caption,node,deviceModel} of markers){
   const d=next.find(item=>item.id===id);
   node.visible=Boolean(d);
   caption.inert=!d;caption.style.visibility=d?'':'hidden';
   if(!d)continue;
   if(deviceModel.update(d))sun.shadow.needsUpdate=true;
   node.userData.device=d;
   node.traverse(o=>{if(o.isMesh)o.userData.device=d;});
   caption.lastElementChild.textContent=caption.title=d.name;
   caption.classList.toggle('on',Boolean(d.controls?.some(c=>c.available&&c.value==='on')));
   const power=directPower(d);
   if(power){
    caption.setAttribute('role','switch');
    caption.setAttribute('aria-checked',String(power.value==='on'));
    caption.setAttribute('aria-label',(power.value==='on'?'关闭':'开启')+d.name);
    caption.dataset.controlTarget=power.id;
    caption.disabled=!power.available;
   }else{
    caption.removeAttribute('role');
    caption.removeAttribute('aria-checked');
    caption.setAttribute('aria-label','查看'+d.name);
    delete caption.dataset.controlTarget;
    caption.disabled=false;
   }
  }
  lightMotion={started:animated&&changes.some(c=>!c.from.equals(c.energy)||c.fromAccent!==c.accent||!c.fromTint.equals(c.tint))?performance.now():-Infinity,changes};
  requestPaint();
 }
 function namedRoom(name){
  const matches=[...roomInfo.values()].filter(info=>info.room.name===name);
  return matches.length===1?matches[0]:null;
 }
 function focus(name,animated=true,id=null){
  const info=id?roomInfo.get(id):namedRoom(name);
  focusedRoom=info?.room.id;
  container.classList.toggle('model-focused-room',Boolean(info));
  for(const x of roomInfo.values())for(const f of x.floors)f.uniforms.fridaySelected.value=x===info?1:0;
  const destination=info?info.center:fullTarget,size=info?Math.max(info.size.x,info.size.z)*1.55:fullSize;
  focusMotion={started:animated?performance.now():-Infinity,from:target.clone(),destination,initial:viewSize/zoom,size};
  zoom=1;viewSize=focusMotion.initial;
  requestPaint();
 }
 const ray=new T.Raycaster(),pointer=new T.Vector2(),placementPoint=new T.Vector3();
 const cursor=new T.Mesh(new T.RingGeometry(.13,.23,32),new T.MeshBasicMaterial({color:0x365c47,side:T.DoubleSide,depthTest:false}));cursor.rotation.x=-Math.PI/2;cursor.position.y=.04;cursor.renderOrder=10;cursor.visible=false;scene.add(cursor);
 function placementHit(){ray.set(new T.Vector3(placementPoint.x,30,placementPoint.z),new T.Vector3(0,-1,0));return ray.intersectObjects(floors,false)[0];}
 function movePlacement(){cursor.position.set(placementPoint.x,.04,placementPoint.z);cursor.material.color.set(placementHit()?0x365c47:0xa84630);requestPaint();}
 renderer.domElement.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&placing){e.preventDefault();onCancelPlace?.();return;}
  if(e.key==='Enter'&&placing){e.preventDefault();const hit=placementHit();if(hit)onPlace?.(placing,hit.object.userData.room,sourcePoint([hit.point.x,hit.point.z]));return;}
  if(['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(e.key)){
   e.preventDefault();if(placing){const step=viewSize/zoom*.018*(e.shiftKey?.25:1),x=e.key==='ArrowLeft'?-1:e.key==='ArrowRight'?1:0,y=e.key==='ArrowUp'?-1:e.key==='ArrowDown'?1:0;placementPoint.x+=step*(x*Math.cos(angle)+y*Math.sin(angle));placementPoint.z+=step*(-x*Math.sin(angle)+y*Math.cos(angle));movePlacement();}
   else{focusMotion=null;angle+=e.key==='ArrowLeft'?.12:e.key==='ArrowRight'?-.12:0;elevation=T.MathUtils.clamp(elevation+(e.key==='ArrowUp'?.08:e.key==='ArrowDown'?-.08:0),.35,1.6);requestPaint();}return;
  }
  if(['+','=','-','_'].includes(e.key)){e.preventDefault();focusMotion=null;zoom=T.MathUtils.clamp(zoom+(e.key==='-'||e.key==='_'?-.1:.1),.7,2);requestPaint();}
 });
 renderer.domElement.addEventListener('pointerdown',e=>{if(down||e.button!==0)return;down={x:e.clientX,y:e.clientY,angle,elevation,id:e.pointerId};moved=false;renderer.domElement.setPointerCapture(e.pointerId);});
 renderer.domElement.addEventListener('pointermove',e=>{
  if(down?.id!==e.pointerId)return;
  const dx=e.clientX-down.x,dy=e.clientY-down.y;
  if(!moved&&Math.hypot(dx,dy)<=5)return;
  moved=true;focusMotion=null;
  angle=down.angle-dx*.006;elevation=T.MathUtils.clamp(down.elevation+dy*.004,.35,1.6);requestPaint();
 });
 renderer.domElement.addEventListener('lostpointercapture',e=>{if(down?.id===e.pointerId)down=null;});
 renderer.domElement.addEventListener('pointerup',e=>{if(down?.id!==e.pointerId)return;down=null;if(moved)return;const r=renderer.domElement.getBoundingClientRect();pointer.set((e.clientX-r.left)/r.width*2-1,-(e.clientY-r.top)/r.height*2+1);ray.setFromCamera(pointer,camera);const hit=ray.intersectObjects(placing?floors:interactive,true)[0];if(!hit)return;if(placing){onPlace?.(placing,hit.object.userData.room,sourcePoint([hit.point.x,hit.point.z]));return;}if(hit.object.userData.device)onDevice(hit.object.userData.device);else if(hit.object.userData.room)onRoom(hit.object.userData.room.name,hit.object.userData.room.id);});
 renderer.domElement.addEventListener('wheel',e=>{e.preventDefault();focusMotion=null;zoom=T.MathUtils.clamp(zoom-e.deltaY*.001,.7,2);requestPaint();},{passive:false});
 const observer=new ResizeObserver(()=>{if(container.clientWidth!==width||container.clientHeight!==height)requestPaint();});observer.observe(container);focus(selectedRoom,false);lighting(devices,false);
 return{focus,floorPlan,furnish,showInterior(value){interior.visible=value;sun.shadow.needsUpdate=true;requestPaint();},updateDevices:lighting,reset(){angle=INITIAL_ANGLE;elevation=1.26;focus(null);},place(device){placing=device;cursor.visible=Boolean(device);renderer.domElement.style.cursor=device?'crosshair':'grab';if(device){placementPoint.copy(('room_id' in device?roomInfo.get(device.room_id):namedRoom(device.room))?.center||target);movePlacement();renderer.domElement.focus({preventScroll:true});}else requestPaint();},dispose(){if(!alive)return;alive=false;cancelAnimationFrame(frame);firstFrame.dispose();observer.disconnect();sun.shadow.dispose();for(const info of roomInfo.values())for(const f of info.floors)f.distance.dispose();scene.traverse(o=>{if(o.isInstancedMesh)o.dispose();o.geometry?.dispose();if(Array.isArray(o.material))o.material.forEach(m=>m.dispose());else o.material?.dispose();});container.replaceChildren();disposeRenderer(renderer);}};
}
