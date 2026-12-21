// 家具只用于表达房间尺度。摆设不写入户型，不参与设备匹配、感知或操作。
import * as T from './vendor/three.module.js';

function inside(x,y,ring){
 let hit=false;
 for(let i=0,j=ring.length-1;i<ring.length;j=i++){
  const a=ring[i],b=ring[j];
  if((a.y>y)!==(b.y>y)&&x<(b.x-a.x)*(y-a.y)/(b.y-a.y)+a.x)hit=!hit;
 }
 return hit;
}

// 在主轮廓中寻找不穿墙、不覆盖孔洞的矩形。边界经过的网格整格舍弃。
export function clearFloor(rings){
 const n=28,points=rings[0],xs=points.map(p=>p.x),ys=points.map(p=>p.y);
 const x0=Math.min(...xs),y0=Math.min(...ys),dx=(Math.max(...xs)-x0)/n,dy=(Math.max(...ys)-y0)/n;
 const heights=new Array(n).fill(0);
 let best=null;
 function clear(x,y){
  if(!inside(x,y,points)||rings.slice(1).some(r=>inside(x,y,r)))return false;
  for(const ring of rings)for(let i=0;i<ring.length;i++){
   const a=ring[i],b=ring[(i+1)%ring.length];
   if(Math.max(a.x,b.x)<x-dx*.51||Math.min(a.x,b.x)>x+dx*.51||
      Math.max(a.y,b.y)<y-dy*.51||Math.min(a.y,b.y)>y+dy*.51)continue;
   const u=b.x-a.x,v=b.y-a.y;
   if(Math.abs((x-a.x)*v-(y-a.y)*u)<=(Math.abs(v)*dx+Math.abs(u)*dy)*.51)return false;
  }
  return true;
 }
 for(let j=0;j<n;j++)for(let i=0;i<n;i++){
  heights[i]=clear(x0+(i+.5)*dx,y0+(j+.5)*dy)?heights[i]+1:0;
  let h=heights[i];
  for(let k=i;k>=0&&h;k--){
   h=Math.min(h,heights[k]);
   const w=(i+1-k)*dx,d=h*dy,score=w*d*Math.min(1,1.8*Math.min(w,d)/Math.max(w,d));
   if(score>(best?.score||0))best={x:x0+(k+i+1)*dx/2,z:-y0-(j+1-h/2)*dy,w,d,score};
  }
 }
 return best;
}

function cushion(){
 const geo=new T.BoxGeometry(1,1,1,6,6,6),{position,normal}=geo.attributes;
 const v=new T.Vector3(),c=new T.Vector3();
 for(let i=0;i<position.count;i++){
  v.fromBufferAttribute(position,i);c.copy(v).clampScalar(-.37,.37);v.sub(c).normalize();
  normal.setXYZ(i,v.x,v.y,v.z);c.addScaledVector(v,.13);position.setXYZ(i,c.x,c.y,c.z);
 }
 return geo;
}

export function dressRooms(areas){
 const group=new T.Group(),parts=[[],[],[],[]];
 const timber=0x875336,oak=0xc49666,linen=0xf3e9d5,ink=0x373b37,teal=0x527777,olive=0x567055,rust=0xb76943;
 for(const {name,area,items} of areas){
  if(!area||(!Array.isArray(items)&&Math.min(area.w,area.d)<1.25))continue;
  const scale=Math.min(1.42,area.w/3.65,area.d/3.65),transform=new T.Object3D();
  function put(shape,x,z,y,w,d,h,color,a=0,tilt=0){
   transform.position.set(area.x+scale*x,scale*y,area.z+scale*z);
   transform.rotation.set(tilt,a,0);transform.scale.set(w*scale,h*scale,d*scale);
   transform.updateMatrix();parts[shape].push([transform.matrix.clone(),color]);
  }
  const box=(...p)=>put(0,...p),soft=(...p)=>put(1,...p),disc=(...p)=>put(2,...p);
  function plant(x,z){
   disc(x,z,.19,.31,.31,.38,0xd5b693);
   disc(x,z,.38,.28,.28,.025,0x584634);
   for(let i=0;i<10;i++){
    const a=i*2.4,r=.165*(1-i/15);
    put(3,x+Math.sin(a)*r,z+Math.cos(a)*r,.55+.034*i,.17,.17,.52,[olive,0x849360,0x3c603e][i%3],a,.88-i*.065);
   }
  }
  function chair(x,z,a=0){
   box(x,z,.22,.38,.38,.44,timber,a);
   soft(x,z,.46,.53,.52,.13,linen,a);
   soft(x+Math.sin(a)*.225,z+Math.cos(a)*.225,.65,.55,.085,.48,oak,a);
  }
  if(Array.isArray(items)){
   // 可用矩形已经去掉墙边和孔洞。按四分之一圈旋转局部坐标和家具自身的朝向。
   for(const item of items){
    const {width,depth,turn,color,kind}=item,a=turn*Math.PI/2;
    const rw=area.w/scale,rd=area.d/scale,twist=turn%2;
    const w=(twist?rd:rw)*width,d=(twist?rw:rd)*depth;
    const halfX=(twist?d:w)/2,halfZ=(twist?w:d)/2;
    const cx=T.MathUtils.clamp((item.x-.5)*rw,halfX-rw/2,rw/2-halfX);
    const cz=T.MathUtils.clamp((item.z-.5)*rd,halfZ-rd/2,rd/2-halfZ);
    function piece(shape,x,z,y,sx,sz,h,tone){
     const dx=x*w,dz=z*d;
     put(shape,cx+dx*Math.cos(a)+dz*Math.sin(a),cz-dx*Math.sin(a)+dz*Math.cos(a),y,sx*w,sz*d,h,tone,a);
    }
    const wood=0x805639,light=new T.Color(color).lerp(new T.Color(0xfff3db),.22);
    if(kind==='table'||kind==='chair'){
     const y=kind==='table'?.71:.40;
     for(const i of [-1,1])for(const j of [-1,1])piece(0,.39*i,.39*j,y/2,.08,.08,y,wood);
     piece(1,0,0,y,1,1,.11,color);
     if(kind==='chair')piece(1,0,-.42,.65,.98,.14,.55,light);
    }else if(kind==='bed'){
     piece(0,0,0,.17,1,1,.32,wood);piece(1,0,-.45,.5,1,.09,.96,color);
     piece(1,0,0,.41,1,.94,.27,linen);piece(1,0,.12,.56,1,.73,.17,color);
     piece(1,0,-.19,.655,.99,.1,.05,light);
     piece(1,0,.32,.655,1,.18,.05,new T.Color(color).multiplyScalar(.55));
     for(const sign of [-1,1])piece(1,.23*sign,-.31,.62,.41,.19,.15,light);
    }else{
     piece(1,0,0,.2,.99,1,.38,color);
     if(kind==='sofa'){
      piece(1,0,-.405,.56,1,.19,.73,color);
      for(const i of [-1,0,1]){
       piece(1,i*.278,.06,.46,.27,.76,.2,light);
       piece(1,i*.278,-.295,.73,.27,.17,.48,light);
      }
      piece(1,-.32,-.15,.70,.17,.14,.35,linen);
      for(const i of [-1,1])piece(1,i*.455,.04,.45,.09,.87,.39,color);
     }else piece(1,0,0,.42,1,1,.18,light);
    }
   }
   continue;
  }
  if(/卧|睡眠|儿童|bedroom|nursery/i.test(name)){
   box(0,.16,.022,2.69,2.56,.044,0xb0b1a2);
   soft(0,-.21,.21,1.94,2.46,.36,timber);
   soft(0,-1.42,.49,2.02,.14,.98,0x97765b);
   soft(0,-.2,.48,1.96,2.37,.27,0xfffbf5);
   soft(0,.18,.62,2.02,1.66,.19,0xd7d5c6);
   soft(0,.68,.72,2.04,.55,.065,teal);
   for(const side of [-1,1]){
    soft(.47*side,-1,.7,.83,.43,.21,linen,.04*side);
    box(1.33*side,-1.09,.27,.51,.55,.54,timber);
    disc(1.33*side,-1.09,.68,.24,.24,.28,0xffe1ae);
   }
  }else if(/起居|客厅|会客|living|lounge/i.test(name)){
   box(-.04,.07,.02,2.98,2.48,.04,0xcfbda4);
   soft(0,-1,.27,2.92,1.04,.5,0xada490);
   soft(0,-1.39,.59,2.95,.25,.8,0xd3c8b5);
   for(const i of [-1,0,1]){
    soft(i*.87,-.89,.5,.86,.79,.21,linen);
    soft(i*.87,-1.24,.77,.85,.25,.53,linen,0,-.14);
   }
   for(const i of [-1,1])soft(i*1.36,-.9,.56,.23,.96,.38,0xdfd0b6);
   soft(-1,-1,.77,.42,.25,.42,rust,.18);soft(.91,-1,.77,.42,.25,.42,teal,-.2);
   soft(.94,-.14,.3,.95,.8,.6,linen);
   disc(-.32,.27,.22,.8,.8,.39,timber);
   disc(-.32,.27,.43,1.04,1.04,.075,oak);
   box(-.42,.27,.5,.28,.36,.05,linen,.3);
   soft(-1.23,.85,.32,.76,.78,.64,teal,.37);
   box(.24,1.47,.23,2.25,.39,.46,timber);
   box(.24,1.51,.94,1.9,.071,1,ink);plant(1.41,1.13);
  }else if(/厨|kitchen/i.test(name)){
   for(let i=0;i<5;i++)box(-1.23+i*.61,-1.22,.44,.593,.69,.88,0x77827a);
   box(0,-1.22,.92,3.13,.77,.09,linen);
   box(-.82,-1.22,.97,.67,.47,.025,0x899497);
   box(.77,-1.22,.97,.75,.5,.03,ink);
   for(const x of [.6,.95])disc(x,-1.22,.998,.24,.24,.017,0x676a69);
   box(0,.25,.39,1.96,.75,.78,timber);box(0,.25,.82,2.08,.89,.1,linen);
   for(const x of [-.53,.53])chair(x,1.02);
  }else if(/餐|dining/i.test(name)){
   for(const x of [-.61,.61])for(const z of [-.93,.93])chair(x,z,z<0?Math.PI:0);
   soft(0,0,.38,1.35,.4,.76,timber);
   soft(0,0,.8,2.24,1.21,.12,oak);
   for(const x of [-.6,.6])for(const z of [-.32,.32])disc(x,z,.88,.37,.37,.05,linen);
   disc(0,0,1.03,.24,.24,.35,teal);plant(-1.33,-1.28);
  }else if(/书|工作|office|study/i.test(name)){
   box(-.03,-.84,.76,2.47,.91,.093,oak);
   for(const x of [-1,1])box(x,-.84,.36,.29,.8,.72,timber);
   box(-.18,-1.03,1.16,1.02,.06,.67,ink);box(-.18,-.63,.83,.7,.24,.04,0x807f78);
   chair(-.18,.02);box(-1.37,.4,.51,.4,2.19,1.02,timber);
   for(let i=0;i<15;i++)box(-1.37,-.52+i*.13,1.13,.31,.11,.22,[teal,linen,rust,oak][i%4]);
   plant(1.22,1.12);
  }else if(/健身|运动|gym/i.test(name)){
   soft(-.73,0,.036,.98,2.8,.072,teal);soft(.65,.15,.41,.68,2.04,.2,ink);
   for(const z of [-.64,.95])box(.65,z,.19,.44,.12,.38,0x6f716d);
   put(3,1.07,-1.1,.4,.8,.8,.8,0x919f9d);
  }else if(/阳台|露台|花园|garden|balcony/i.test(name)){
   plant(-1,-.67);plant(-1.1,.24);plant(-.66,1);chair(.78,.47,.4);
   disc(.27,-.38,.27,.45,.45,.54,oak);
  }
 }
 for(const [i,items] of parts.entries()){
  if(!items.length)continue;
  const geometry=[()=>new T.BoxGeometry(),cushion,()=>new T.CylinderGeometry(.5,.5,1,24),()=>new T.SphereGeometry(.5,12,8)][i]();
  const mesh=new T.InstancedMesh(geometry,new T.MeshStandardMaterial({roughness:.84}),items.length);
  items.forEach(([matrix,color],j)=>{mesh.setMatrixAt(j,matrix);mesh.setColorAt(j,new T.Color(color));});
  mesh.castShadow=mesh.receiveShadow=true;group.add(mesh);
 }
 return group;
}
