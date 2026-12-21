const test=require('node:test');
const assert=require('node:assert/strict');

test('户型首帧只做零等待查询，恢复时重绘，切页后不再访问画布',async t=>{
 const {prepareHouseCanvas}=await import('../homeplane/static/house-model.js');
 const canvas=new EventTarget(), pending=new Map(), deleted=[], requests=[];
 canvas.style={};
 let ready=false, id=0, flushed=0, paints=0;
 const gl={
  SYNC_GPU_COMMANDS_COMPLETE:1,TIMEOUT_EXPIRED:2,
  fenceSync:()=>++id,flush(){flushed++;},
  clientWaitSync(sync,flags,timeout){requests.push([sync,flags,timeout]);return ready?3:2;},
  deleteSync(sync){deleted.push(sync);}
 };
 global.requestAnimationFrame=fn=>{pending.set(id,fn);return id;};
 global.cancelAnimationFrame=key=>pending.delete(key);
 t.after(()=>{delete global.requestAnimationFrame;delete global.cancelAnimationFrame;});
 const view=prepareHouseCanvas({domElement:canvas,getContext:()=>gl},()=>paints++);
 view.submitted();
 assert.equal(canvas.style.visibility,'hidden');
 assert.equal(view.pending(),true);
 pending.get(1)();
 assert.deepEqual(requests,[[1,0,0]]);
 assert.equal(paints,0);
 ready=true;
 pending.get(1)();
 assert.equal(paints,1);
 assert.equal(canvas.style.visibility,'');
 assert.equal(view.pending(),false);
 assert.deepEqual(deleted,[1]);
 view.submitted();
 assert.equal(flushed,1);
 canvas.dispatchEvent(new Event('webglcontextrestored'));
 assert.equal(paints,2);
 view.submitted();
 const stale=pending.get(2);
 view.dispose();
 stale();
 canvas.dispatchEvent(new Event('webglcontextrestored'));
 assert.equal(paints,2);
 assert.equal(pending.size,0);
 assert.deepEqual(deleted,[1,2]);
});

test('窗帘仅在遮挡形状变化时要求更新阴影',async()=>{
 const {createDeviceModel}=await import('../homeplane/static/device-models.js');
 const cover=position=>({kind:'cover',controls:[{kind:'cover',available:true,attributes:{current_position:position}}]});
 const model=createDeviceModel(cover(20));
 assert.equal(model.update(cover(20)),false);
 assert.equal(model.update(cover(80)),true);
 assert.equal(model.update(cover(80)),false);
 assert.equal(model.update({kind:'cover',controls:[]}),true);
});

test('切页立即释放模型，驱动完成后再回收上下文，挂起或丢失时停止查询',async t=>{
 const {disposeRenderer}=await import('../homeplane/static/device-models.js');
 const timers=[];
 t.mock.method(global,'setTimeout',fn=>timers.push(fn));
 for(const mode of ['ready','hang','lost','error','missing']){
  let lost=false,disposed=0,checks=0,destroyed=0,deleted=0;
  const gl={
   SYNC_GPU_COMMANDS_COMPLETE:1,TIMEOUT_EXPIRED:2,CONDITION_SATISFIED:3,ALREADY_SIGNALED:4,
   getExtension:()=>mode==='missing'?null:{loseContext(){destroyed++;}},
   isContextLost:()=>lost,fenceSync:()=>7,flush(){},
   clientWaitSync(sync,flags,timeout){
    assert.deepEqual([sync,flags,timeout],[7,0,0]);
    return ++checks<3||mode==='hang'?2:mode==='error'?5:3;
   },
   deleteSync(sync){assert.equal(sync,7);deleted++;}
  };
  disposeRenderer({getContext:()=>gl,dispose(){disposed++;}});
  assert.deepEqual([disposed,checks,destroyed],[1,0,0]);
  if(mode==='lost')lost=true;
  while(timers.length){assert.ok(checks<12);timers.shift()();}
  assert.equal(destroyed,mode==='ready'?1:0);
  assert.equal(deleted,['lost','missing'].includes(mode)?0:1);
 }
});

test('示意家具避让孔洞和凹角，按几何类型合批且不生成设备',async()=>{
 const {clearFloor,dressRooms}=await import('../homeplane/static/house-interior.js');
 const ring=(...points)=>points.map(([x,y])=>({x,y}));
 const base=ring([0,0],[9,0],[9,9],[0,9]);
 const hole=ring([2,2],[2,6],[6,6],[6,2]);
 const recess=ring([0,0],[9,0],[9,2],[2,2],[2,9],[0,9]);
 for(const [rings,size] of [[[base,hole],6],[[recess],9]]){
  const {x,z,w,d}=clearFloor(rings);
  assert.ok(w>0&&d>0&&x-w/2>=0&&-z-d/2>=0);
  assert.ok(x+w/2<=2||-z+d/2<=2||x-w/2>=size||-z-d/2>=size);
 }
 const areas=['卧室','起居室','厨房','书房','餐厅','阳台'].map((name,i)=>({
  name,area:{w:4,d:4,x:i*4,z:0}
 }));
 const group=dressRooms(areas);
 assert.ok(group.children.length>0&&group.children.length<=4);
 assert.ok(group.children.reduce((n,m)=>n+m.count,0)>50);
 for(const mesh of group.children){
  assert.ok(mesh.isInstancedMesh&&!mesh.userData.device);
  assert.ok(mesh.instanceMatrix.array.every(Number.isFinite));
  mesh.dispose();mesh.geometry.dispose();mesh.material.dispose();
 }
 assert.equal(dressRooms([{name:'过道',area:null}]).children.length,0);
});

test('多件陈设在可用地板内错开，编辑值直接进入三维实例',async()=>{
 const {proposed,fit}=await import('../homeplane/static/home-furniture.js');
 const {dressRooms}=await import('../homeplane/static/house-interior.js');
 const items=proposed(['sofa','table','chair'].map(kind=>({kind,color:'#c02010',u:.43,v:.63,span:.27})));
 for(const [i,item] of items.entries()){
  const {w,d}=fit(item);
  assert.ok(item.x>=w/2&&item.x<=1-w/2&&item.z>=d/2&&item.z<=1-d/2);
  for(const other of items.slice(i+1)){
   const size=fit(other);
   assert.ok(Math.abs(item.x-other.x)>=(w+size.w)/2||Math.abs(item.z-other.z)>=(d+size.d)/2);
  }
 }
 const group=dressRooms([{name:'空房',area:{x:0,z:0,w:3,d:4},items}]);
 assert.ok(group.children.length&&group.children.every(m=>m.isInstancedMesh));
 for(const mesh of group.children){mesh.dispose();mesh.geometry.dispose();mesh.material.dispose();}
});

test('狭长房间转向保留物理边长，放不下不改变原件或邻居',async()=>{
 const {rotatePiece,fit,proposed}=await import('../homeplane/static/home-furniture.js');
 const item={width:.29,depth:.36,x:.5,z:.5,turn:0};
 const expected=structuredClone(item);
 for(let i=0;i<4;i++){
  assert.equal(rotatePiece(item,2,[item]),true);
  const {w,d}=fit(item);
  assert.deepEqual([w*2,d].sort(),[.36,.58]);
 }
 assert.deepEqual(item,expected);
 assert.equal(rotatePiece(item,4,[item]),false);
 assert.deepEqual(item,expected);
 const [chair]=proposed([{kind:'chair',u:.5,v:.5,span:.22}],2);
 assert.equal(chair.width*2,chair.depth);
 const {dressRooms}=await import('../homeplane/static/house-interior.js');
 const narrow=dressRooms([{name:'小房间',area:{x:0,z:0,w:1,d:2},items:[{...item,kind:'chair',color:'#885544'}]}]);
 assert.ok(narrow.children.length);
 for(const mesh of narrow.children){mesh.dispose();mesh.geometry.dispose();mesh.material.dispose();}
});

test('镜头必须唯一、当前开启且在持续识别，拒绝过期和其他镜头的状态',async()=>{
 const {cameraReady}=await import('../homeplane/static/home-furniture.js');
 const active={camera:'lens',state:'live',recognition:'running',preview_fresh:true,recognition_at:Date.now()/1000};
 const report={owned:true,capture_enabled:true,camera_sessions:[active]};
 assert.equal(cameraReady(report,'lens'),'ready');
 for(const patch of [{preview_fresh:false},{recognition:'waiting'},{recognition_at:active.recognition_at-5},{camera:'other'},{state:'stopped'}]){
  assert.equal(cameraReady({...report,camera_sessions:[{...active,...patch}]},'lens'),'unknown');
 }
 for(const patch of [{owned:false},{capture_enabled:false},{camera_sessions:[active,active]}]){
  assert.equal(cameraReady({...report,...patch},'lens'),'unknown');
 }
 assert.equal(cameraReady({...report,camera_sessions:[{...active,state:'shutter_closed'}]},'lens'),'closed');
 assert.equal(cameraReady(undefined,'lens'),'unknown');
});
