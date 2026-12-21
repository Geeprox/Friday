// 摄像头观察到的是投影。使用归一化房间坐标保存用户校正过的陈设。
const kinds={sofa:'沙发',chair:'椅子',table:'桌子',soft_furniture:'软体家具',bed:'床'};
const clamp=(value,min,max)=>Math.min(max,Math.max(min,value));
function size(item){
 const w=item.turn%2?item.depth:item.width,d=item.turn%2?item.width:item.depth;
 return {w,d};
}
export function fit(item){
 const {w,d}=size(item);
 item.x=clamp(item.x,w/2,1-w/2);item.z=clamp(item.z,d/2,1-d/2);
 return {w,d};
}
// 旋转或投影重叠时，优先选离观测落点最近的空位。空间不足则保留可编辑原值。
export function separate(item,others){
 const {w,d}=fit(item);
 const fixed=others.filter(other=>other!==item).map(other=>({...size(other),x:other.x,z:other.z}));
 const free=(x,z)=>fixed.every(o=>Math.abs(o.x-x)>=(w+o.w)/2+.014||Math.abs(o.z-z)>=(d+o.d)/2+.014);
 if(free(item.x,item.z))return true;
 let nearest=Infinity,position=null;
 for(let i=0;i<=32;i++)for(let j=0;j<=32;j++){
  const x=w/2+i*(1-w)/32,z=d/2+j*(1-d)/32,dist=(x-item.x)**2+(z-item.z)**2;
  if(dist<nearest&&free(x,z)){nearest=dist;position={x,z};}
 }
 if(position)Object.assign(item,position);
 return Boolean(position);
}
export function proposed(objects,aspect=1){
 const estimates=objects.map(({kind,u,v,span,color})=>{
  const width=clamp(span/(.68+v*.40),.10,.84);
  const depth=clamp(width*aspect*({chair:1,sofa:.45,table:.65,soft_furniture:.9}[kind]||1),.11,.74);
  const item={kind,x:u,z:v-depth/2,width,depth,turn:0,color};
  fit(item);return item;
 });
 const fitted=[];
 for(const item of estimates.sort((a,b)=>b.width*b.depth-a.width*a.depth)){
  separate(item,fitted);fitted.push(item);
 }
 return fitted;
}
const node=(tag,text,cls)=>{
 const el=document.createElement(tag);if(text)el.textContent=text;if(cls)el.className=cls;return el;
};
function action(label,run,cls){
 const b=node('button',label,cls);b.type='button';b.onclick=run;return b;
}
function picker(title,entries,change){
 const el=node('select');el.setAttribute('aria-label',title);
 for(const [key,label] of entries)el.add(new Option(label,key));
 el.onchange=()=>change(el.value);return el;
}

// 文件中的两条边是占所在轴的比例。转向时保持实际边长，不能把长房间当成正方形。
export function rotatePiece(item,aspect,others){
 const {w,d}=size(item),turn=(item.turn+1)%4,x=d/aspect,z=w*aspect;
 if(Math.min(x,z)<.06||Math.max(x,z)>.95)return false;
 const next={...item,turn,width:turn%2?z:x,depth:turn%2?x:z};
 if(!separate(next,others.filter(o=>o!==item)))return false;
 Object.assign(item,next);return true;
}
export function cameraReady(report,id){
 const rows=report?.camera_sessions?.filter(row=>row.camera===id)||[];
 if(rows.length!==1)return 'unknown';
 const [row]=rows;
 if(row.state==='shutter_closed')return 'closed';
 const age=Date.now()/1000-row.recognition_at;
 return report.owned===true&&report.capture_enabled===true&&row.state==='live'&&
  row.recognition==='running'&&row.preview_fresh===true&&age>=0&&age<=2?'ready':'unknown';
}

export function mountFurnishing({model,toolbar,scene,snapshot,api,decor,currentRoom,onRoom}){
 const endpoint='/api/home/layout/furniture',controller=new AbortController(),options={signal:controller.signal};
 const rooms=snapshot().layout.rooms;
 const usable=()=>!host.hidden&&!controller.signal.aborted&&document.visibilityState!=='hidden';
 const cameras=()=>snapshot().devices.filter(d=>d.kind==='camera'&&d.room_id===room);
 const host=node('section',null,'furnish-editor');host.hidden=true;host.setAttribute('aria-label','还原房间陈设');
 const launch=action('还原陈设',()=>host.hidden?open():close());
 launch.setAttribute('aria-expanded','false');
 toolbar.prepend(launch);scene.before(host);
 let saved=null,selected='',room='',items=[],active=0,busy=false,epoch=0,plan,frame,loading;
 const drafts=new Map(),undo=new Map();
 const list=node('div',null,'furnish-tools'),fields=node('div',null,'furnish-fields'),floor=node('div',null,'furnish-floor');
 const stage=node('div',null,'furnish-stage'),map=node('div',null,'furnish-map');
 const note=node('p',null,'caption'),heading=node('div',null,'furnish-heading');
 const source=node('div',null,'furnish-source'),status=node('span'),scan=action('识别家具',()=>submit(true));
 const check=action('刷新镜头状态',checkCamera),save=action('保存到户型',()=>submit(false),'primary');
 let roomSelect,add;
 const revert=action('撤回识别',()=>{items=undo.get(room);undo.delete(room);active=0;note.textContent='已撤回本次识别。';render();});
 note.role='status';status.role='status';
 stage.append(map);host.append(stage,list);
 list.append(heading,source,fields,note);
 const camera=()=>cameras().find(d=>d.id===selected);
 const identity=()=>({key:saved.key,revision:saved.revision,room});
 function labelDecor(){decor.textContent=Object.keys(saved.rooms).length?'显示陈设':'陈设示意';}
 const refresh=()=>loading??=(async()=>{
  const state=await api(endpoint,undefined,options);
  if(controller.signal.aborted||!state?.rooms)return;
  saved=state;
  if(Object.keys(saved.rooms).length){model.furnish(saved.rooms);labelDecor();}
 })().finally(()=>{loading=null;});
 void refresh().catch(()=>{});
 async function open(){
  if(!saved){
   launch.disabled=true;
   try{await refresh();}catch{}finally{launch.disabled=false;}
   if(!saved){launch.textContent='重试读取陈设';return;}
  }
  if(controller.signal.aborted)return;
  if(!roomSelect){
   roomSelect=picker('选择房间',rooms.map(r=>[r.id,r.name]),select);
   add=picker('添加家具',[['','添加家具'],...Object.entries(kinds)],addItem);
   heading.append(roomSelect,add,save,action('取消',close));
  }
  launch.textContent='还原陈设';host.hidden=false;launch.setAttribute('aria-expanded','true');
  if(decor.getAttribute('aria-pressed')!=='true')decor.click();
  const chosen=currentRoom?.();
  select((rooms.find(r=>r.id===chosen)||rooms[0]).id);
  host.scrollIntoView({block:'nearest'});roomSelect.focus({preventScroll:true});
 }
 function close(){
  if(busy)return;
  ++epoch;cancelAnimationFrame(frame);frame=null;drafts.clear();undo.clear();room='';
  host.hidden=true;launch.setAttribute('aria-expanded','false');
  if(saved)model.furnish(saved.rooms);
  launch.focus({preventScroll:true});
 }
 function select(id){
  const target=rooms.find(r=>r.id===id);if(!target||busy)return;
  room=roomSelect.value=id;items=drafts.get(id)??structuredClone(saved.rooms[id]||[]);active=0;
  plan=model.floorPlan(id);onRoom?.(target);
  configureFloor();
  const entries=cameras();selected=entries[0]?.id||'';
  source.replaceChildren();source.hidden=!selected;
  if(selected){
   const lens=entries.length===1?node('strong',entries[0].name):picker('选择摄像头',entries.map(c=>[c.id,c.name]),value=>{selected=value;checkCamera();});
   source.append(lens,status,check,scan,revert);checkCamera();
  }else ++epoch;
  note.textContent=plan?'':'没有足够的可用地面，请检查房间轮廓。';
  render();
 }
 function configureFloor(){
  map.replaceChildren();map.hidden=!plan;
  if(!plan)return;
  const {w,d,path,left,top,width,depth}=plan;
  map.style.aspectRatio=w+' / '+d;map.style.maxWidth=206*w/d+'px';
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('viewBox','0 0 '+w+' '+d);svg.setAttribute('aria-hidden','true');
  const shape=document.createElementNS(svg.namespaceURI,'path');shape.setAttribute('d',path);
  shape.setAttribute('fill-rule','evenodd');shape.setAttribute('vector-effect','non-scaling-stroke');
  svg.append(shape);
  Object.assign(floor.style,{left:left*100+'%',top:top*100+'%',width:width*100+'%',height:depth*100+'%'});
  map.append(svg,floor);
 }
 async function checkCamera(){
  const version=++epoch;
  scan.disabled=check.disabled=true;status.textContent='正在核对镜头状态…';
  let report;
  try{report=await api('/api/embodied/status?coverage=true',undefined,options);}catch{}
  if(controller.signal.aborted||version!==epoch)return false;
  const state=usable()&&camera()?cameraReady(report,selected):'unknown';
  status.textContent={ready:'仅在本机识别，不保存画面',closed:'米家已遮蔽，可手动布置',unknown:'暂无可用画面，可手动布置'}[state];
  check.disabled=false;scan.disabled=state!=='ready'||!plan;
  return !scan.disabled;
 }
 function changed(id){return JSON.stringify(drafts.get(id))!==JSON.stringify(saved.rooms[id]||[]);}
 function update(){
  drafts.set(room,items);revert.hidden=!undo.has(room);
  add.disabled=!plan||items.length>=32;save.disabled=!plan||!changed(room);
  save.textContent=items.length||!saved.rooms[room]?'保存到户型':'恢复示意';
  for(const option of roomSelect.options)option.textContent=rooms[option.index].name+(drafts.has(option.value)&&changed(option.value)?' · 未保存':'');
  if(!frame)frame=requestAnimationFrame(()=>{frame=null;model.furnish({...saved.rooms,...Object.fromEntries(drafts)});});
 }
 function addItem(kind){
  if(!kind||busy||add.disabled)return;
  add.value='';
  const [width,depth,color]={sofa:[.55,.24,'#72847a'],bed:[.46,.54,'#a2aea0'],table:[.31,.2,'#bc8b5d'],
   chair:[.15,.15,'#c07c55'],soft_furniture:[.23,.2,'#b28b75']}[kind];
  const item={kind,color,x:.5,z:.5,width,depth:clamp(depth*plan.aspect,.06,.95),turn:0};
  const placed=separate(item,items);active=items.length;items.push(item);render();
  if(!placed)note.textContent='空位不足，请缩小或移开重叠的家具。';
 }
 function place(b,item){
  const {w,d}=fit(item);
  Object.assign(b.style,{left:item.x*100+'%',top:item.z*100+'%',width:w*100+'%',height:d*100+'%',backgroundColor:item.color});
  b.dataset.kind=item.kind;b.dataset.turn=item.turn;
 }
 function draw(){
  floor.replaceChildren();
  if(!items.length)floor.append(node('span','可用区域'));
  items.forEach((item,index)=>{
   const label=kinds[item.kind],b=action(null,()=>choose(index));
   b.title=label+' '+(index+1);b.setAttribute('aria-label',b.title);
   b.setAttribute('aria-pressed',String(active===index));
   place(b,item);
   b.onpointerdown=e=>{
    if(e.button!==0||busy)return;
    choose(index);b.setPointerCapture(e.pointerId);
    const initial={x:item.x,z:item.z},r=floor.getBoundingClientRect();
    b.onpointermove=move=>{
     if(move.pointerId!==e.pointerId)return;
     item.x=initial.x+(move.clientX-e.clientX)/r.width;
     item.z=initial.z+(move.clientY-e.clientY)/r.height;place(b,item);
    };
    b.onpointercancel=()=>Object.assign(item,initial);
    b.onlostpointercapture=()=>{
     b.onpointermove=null;if(!floor.contains(b))return;
     if(item.x!==initial.x||item.z!==initial.z){separate(item,items);place(b,item);update();}
    };
   };
   b.onkeydown=e=>{
    const dir={ArrowUp:[0,-1],ArrowDown:[0,1],ArrowLeft:[-1,0],ArrowRight:[1,0]}[e.key];
    if(!dir||busy)return;
    e.preventDefault();choose(index);
    const step=e.shiftKey?.005:.02;
    item.x+=step*dir[0];item.z+=step*dir[1];separate(item,items);place(b,item);update();
   };
   floor.append(b);
  });
 }
 function choose(index){
  if(active===index)return;
  active=index;
  Array.from(floor.children).forEach((el,i)=>el.setAttribute('aria-pressed',String(i===active)));
  controls();
 }
 function controls(){
  fields.replaceChildren();const item=items[active];
  if(!item||!plan)return;
  const objects=picker('选择家具',items.map((f,i)=>[String(i),'第 '+(i+1)+' 件 · '+kinds[f.kind]]),v=>{
   choose(Number(v));fields.firstChild.focus({preventScroll:true});
  });
  objects.value=String(active);objects.hidden=items.length===1;
  const kind=picker('家具类型',Object.entries(kinds),value=>{
   item.kind=value;objects.selectedOptions[0].textContent='第 '+(active+1)+' 件 · '+kinds[value];draw();update();
  });
  kind.value=item.kind;
  const color=node('input');color.type='color';color.value=item.color;color.setAttribute('aria-label','家具颜色');
  color.onchange=()=>{item.color=color.value;draw();update();};
  const type=node('label','类型');type.append(kind);
  fields.append(objects,type,color);
  const sliders=[];
  for(const [prop,name] of [['width','宽'],['depth','深']]){
   const label=node('label',name),input=node('input');input.type='range';
   input.min=6;input.max=95;input.value=Math.round(item[prop]*100);
   sliders.push(()=>{input.value=Math.round(item[prop]*100);});
   input.oninput=()=>{item[prop]=Number(input.value)/100;fit(item);draw();update();};
   input.onchange=()=>{separate(item,items);draw();update();};
   label.append(input);fields.append(label);
  }
  fields.append(action('旋转',()=>{
   if(!rotatePiece(item,plan.aspect,items)){note.textContent='转向后空间不足，请先调整尺寸或位置。';return;}
   for(const sync of sliders)sync();
   note.textContent='';draw();update();
  }),action('移除',()=>{items.splice(active,1);active=Math.max(0,active-1);render();add.focus();}));
 }
 function render(){
  if(items.length&&plan)note.textContent='拖动或用方向键微调位置，按住 Shift 可精细移动。';
  else if(plan)note.textContent='从「添加家具」开始布置，保存后替换房间里的示意家具。';
  controls();draw();update();
 }
 async function submit(read){
  if(busy||!plan||(read?!camera()||scan.disabled:save.disabled))return;
  busy=true;launch.disabled=true;host.inert=true;
  let version=epoch;
  try{
   if(read){
    const ready=await checkCamera();version=epoch;
    if(!ready)return;
   }
   note.textContent=read?'正在本机比对多帧…':'正在保存…';
   const result=await api(endpoint+(read?'/scan':''),{...identity(),...(read?{camera:selected}:{items})},options);
   if(controller.signal.aborted||version!==epoch)return;
   if(!read){
    saved=result;labelDecor();undo.delete(room);drafts.delete(room);
    const pending=[...drafts.keys()].find(changed);
    busy=false;
    if(pending)select(pending);else close();
    return;
   }
   if(!usable()||!camera()||!result.objects.length){note.textContent='没找到连续可见的家具，保留原布置。';return;}
   undo.set(room,items);items=proposed(result.objects,plan.aspect);active=0;render();
   note.textContent=result.samples+' 帧中识别到 '+items.length+' 件。位置和大小为估计，可拖动校正。';
  }catch(error){
   if(controller.signal.aborted||version!==epoch)return;
   note.textContent=error.message==='layout_revision_conflict'?'户型或陈设已变更，请刷新。':
    error.message==='scene_model_unavailable'?'本机家具识别模型暂不可用。':
    read?'未能取得连续画面，请核对镜头状态。':'未保存，请重新读取户型。';
   if(read)void checkCamera();
  }finally{
   busy=false;launch.disabled=false;host.inert=false;
   if(!controller.signal.aborted)(host.hidden?launch:read?scan:roomSelect).focus({preventScroll:true});
  }
 }
 host.onkeydown=e=>{if(e.key==='Escape'&&!busy)close();};
 document.addEventListener?.('visibilitychange',()=>{
  if(!usable()){scan.disabled=true;return;}
  if(!busy&&selected)void checkCamera();
 },options);
 return ()=>{++epoch;controller.abort();if(frame)cancelAnimationFrame(frame);host.remove();launch.remove();};
}
