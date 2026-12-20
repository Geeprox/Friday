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
