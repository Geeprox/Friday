// 摄像头观察到的是投影。使用归一化房间坐标保存用户校正过的陈设。
const kinds={sofa:'沙发',chair:'椅子',table:'桌子',soft_furniture:'软体家具',bed:'床'};
const clamp=(value,min,max)=>Math.min(max,Math.max(min,value));
export function fit(item){
 const w=item.turn%2?item.depth:item.width,d=item.turn%2?item.width:item.depth;
 item.x=clamp(item.x,w/2,1-w/2);item.z=clamp(item.z,d/2,1-d/2);
 return {w,d};
}
// 旋转或投影重叠时，优先选离观测落点最近的空位。空间不足则保留可编辑原值。
export function separate(item,others){
 const {w,d}=fit(item);
 const fixed=others.filter(other=>other!==item).map(other=>({...fit(other),x:other.x,z:other.z}));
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
export function proposed(objects){
 const estimates=objects.map(({kind,u,v,span,color})=>{
  const width=clamp(span/(.68+v*.40),.10,.84);
  const depth=clamp(width*({chair:1,sofa:.45,table:.65,soft_furniture:.9}[kind]||1),.11,.74);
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

export function mountFurnishing({model,toolbar,scene,snapshot,api,decor}){
 const endpoint='/api/home/layout/furniture',controller=new AbortController(),options={signal:controller.signal};
 const live=new Map();
 const cameras=()=>snapshot().devices.filter(d=>d.kind==='camera'&&d.room_id)
  .map(d=>({...d,camera_state:live.get(d.id)??d.camera_state}));
 const host=node('section',null,'furnish-editor');host.hidden=true;host.setAttribute('aria-label','还原房间陈设');
 const launch=action('还原陈设',()=>host.hidden?open():close());
 launch.setAttribute('aria-expanded','false');
 toolbar.prepend(launch);scene.before(host);
 let saved=null,selected='',room='',items=[],active=0,busy=false,epoch=0;
 const list=node('div',null,'furnish-tools'),fields=node('div',null,'furnish-fields'),floor=node('div',null,'furnish-floor');
 const note=node('p',null,'caption'),heading=node('div',null,'furnish-heading');
 note.role='status';host.append(floor,list);list.append(heading,note,fields);
 const camera=()=>cameras().find(d=>d.id===selected&&d.room_id===room);
 const identity=()=>({key:saved.key,revision:saved.revision,room});
 let loading;
 const refresh=()=>loading??=(async()=>{
  const state=await api(endpoint,undefined,options);
  if(controller.signal.aborted||!state?.rooms)return;
  saved=state;
  if(Object.keys(saved.rooms).length){
   model.furnish(saved.rooms);
   decor.textContent='显示陈设';
  }
 })().finally(()=>{loading=null;});
 if(cameras().length)void refresh().catch(()=>{});
 else launch.hidden=true;
 async function open(){
  if(!saved){
   launch.disabled=true;
   try{await refresh();}catch{}finally{launch.disabled=false;}
   if(!saved){launch.textContent='重试读取陈设';return;}
  }
  launch.textContent='还原陈设';
  launch.disabled=true;live.clear();
  try{
   const report=await api('/api/embodied/status?coverage=true',undefined,options);
   for(const row of report.camera_sessions||[])live.set(row.camera,row.state);
  }catch{}finally{launch.disabled=false;}
  if(controller.signal.aborted)return;
  const entries=cameras();if(!entries.length)return;
  host.hidden=false;launch.setAttribute('aria-expanded','true');
  if(decor.getAttribute('aria-pressed')!=='true')decor.click();
  const next=entries.find(d=>d.camera_state==='live')||entries[0];
  select(next.id);
  host.scrollIntoView({block:'nearest'});
 }
 function close(){
  ++epoch;host.hidden=true;launch.setAttribute('aria-expanded','false');
  if(saved)model.furnish(saved.rooms);
  launch.focus({preventScroll:true});
 }
 function select(id){
  const d=cameras().find(d=>d.id===id);if(!d)return;
  selected=id;room=d.room_id;items=structuredClone(saved.rooms[room]||[]);active=0;
  note.textContent=items.length?'已保存的陈设，可拖动调整。':'只分析已开启镜头的当前画面，不保存图片。';
  if(d.camera_state!=='live')note.textContent='没有实时画面，可以手动调整陈设。';
  if(d.camera_state==='shutter_closed')note.textContent='米家已遮蔽，保留现有陈设。';
  render();
 }
 function display(){
  model.furnish({...saved.rooms,[room]:items});
 }
 function place(b,item){
  const {w,d}=fit(item);
  Object.assign(b.style,{left:item.x*100+'%',top:item.z*100+'%',width:w*100+'%',height:d*100+'%',background:item.color});
 }
 function draw(){
  floor.replaceChildren();
  if(!items.length)floor.append(node('span','等待识别'));
  items.forEach((item,index)=>{
   const label=kinds[item.kind],b=action(null,()=>{active=index;render();});
   const text=node('span',label);b.append(text);b.setAttribute('aria-pressed',String(active===index));place(b,item);
   b.onpointerdown=e=>{
    if(e.button!==0||busy)return;
    b.setPointerCapture(e.pointerId);
    const initial={x:item.x,z:item.z},r=floor.getBoundingClientRect();
    b.onpointermove=move=>{
     if(move.pointerId!==e.pointerId)return;
     item.x=initial.x+(move.clientX-e.clientX)/r.width;
     item.z=initial.z+(move.clientY-e.clientY)/r.height;place(b,item);
    };
    b.onlostpointercapture=()=>{b.onpointermove=null;separate(item,items);place(b,item);display();};
   };
   b.onkeydown=e=>{
    const dir={ArrowUp:[0,-1],ArrowDown:[0,1],ArrowLeft:[-1,0],ArrowRight:[1,0]}[e.key];
    if(!dir)return;
    e.preventDefault();item.x+=.02*dir[0];item.z+=.02*dir[1];place(b,item);display();
   };
   floor.append(b);
  });
  display();
 }
 function render(){
  const d=camera();
  const choose=picker('选择摄像头',cameras().map(c=>[c.id,c.room+' · '+c.name+(c.camera_state==='live'?'':' · 暂无画面')]),select);
  choose.value=selected;
  const scan=action(busy?'处理中…':'识别家具',()=>submit(true));
  scan.disabled=!d||d.camera_state!=='live';
  const save=action(items.length?'保存到户型':'恢复示意',()=>submit(false),'primary');
  save.disabled=!d||(!items.length&&!saved.rooms[room]);
  heading.replaceChildren(choose,scan,save,action('取消',close));
  fields.replaceChildren();
  const item=items[active];
  if(item){
   const kind=picker('家具类型',Object.entries(kinds),value=>{item.kind=value;draw();});kind.value=item.kind;
   const color=node('input');color.type='color';color.value=item.color;color.setAttribute('aria-label','家具颜色');
   color.onchange=()=>{item.color=color.value;draw();};
   fields.append(kind,color);
   for(const [prop,name] of [['width','宽'],['depth','深']]){
    const label=node('label',name),input=node('input');input.type='range';
    input.min=6;input.max=95;input.value=Math.round(item[prop]*100);
    input.oninput=()=>{item[prop]=Number(input.value)/100;fit(item);draw();};
    input.onchange=()=>{separate(item,items);draw();};
    label.append(input);fields.append(label);
   }
   fields.append(action('旋转',()=>{item.turn=(item.turn+1)%4;
     if(!separate(item,items)){
      const placed=[item];
      for(const other of items)if(other!==item){separate(other,placed);placed.push(other);}
     }
     draw();}),
    action('移除',()=>{items.splice(active,1);active=0;render();}));
  }
  const objects=picker('选择家具',[['','选择家具'],...items.map((f,i)=>[String(i),kinds[f.kind]+' '+(i+1)])],v=>{
   if(v!==''){active=Number(v);render();}
  });
  if(item){objects.value=String(active);fields.prepend(objects);}
  const add=picker('添加家具',[['','添加家具'],...Object.entries(kinds)],kind=>{
   if(!kind||items.length>=32)return;
   active=items.length;items.push({kind,color:'#c49b72',x:.5,z:.5,width:.32,depth:.22,turn:0});separate(items[active],items);render();
  });
  fields.append(add);
  for(const el of [floor,fields,heading])el.inert=busy;
  draw();
 }
 async function submit(read){
  if(busy||!camera())return;
  const version=++epoch;busy=true;launch.disabled=true;render();
  note.textContent=read?'正在本机比对多帧…':'正在保存…';
  try{
   const result=await api(endpoint+(read?'/scan':''),{...identity(),...(read?{camera:selected}:{items})},options);
   if(controller.signal.aborted||version!==epoch||!camera())return;
   if(!read){
    saved=result;launch.disabled=false;decor.textContent=Object.keys(saved.rooms).length?'显示陈设':'陈设示意';close();return;
   }
   if(!result.objects.length){note.textContent='没找到连续可见的家具，保留原布置。';return;}
   items=proposed(result.objects);active=0;
   note.textContent=result.samples+' 帧中识别到 '+items.length+' 件。位置和大小为估计，可拖动校正。';
  }catch(error){
   if(controller.signal.aborted||version!==epoch)return;
   note.textContent=error.message==='layout_revision_conflict'?'户型或陈设已变更，请刷新。':
    error.message==='scene_model_unavailable'?'本机家具识别模型暂不可用。':
    read?'未能取得连续画面，请核对镜头状态。':'未保存，请重新读取户型。';
  }finally{
   busy=false;launch.disabled=false;
   if(version===epoch&&!controller.signal.aborted)render();
  }
 }
 host.onkeydown=e=>{if(e.key==='Escape'&&!busy)close();};
 return ()=>{++epoch;controller.abort();host.remove();launch.remove();};
}
