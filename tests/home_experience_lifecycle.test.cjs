// Exercise the product's actual overview loader with delayed synthetic transport.
// No camera, device, model, browser or household service is started.
const fs=require('node:fs'),vm=require('node:vm'),test=require('node:test'),assert=require('node:assert/strict');
const source=fs.readFileSync('homeplane/static/home-experience.js','utf8');
const loader=source.slice(source.indexOf(' let receivedAt='),source.indexOf('\n async function control('));
const ownerStart=source.lastIndexOf('\n return{');assert(ownerStart>=0);
const ownerSource=source.slice(ownerStart,source.lastIndexOf('\n}'));
const bootSource=source.slice(source.indexOf(' void load(true);'),ownerStart);
const settle=()=>new Promise(setImmediate);
function fixture(){
 const reads=[],events=[],toasts=[],draws=[],updates=[],attrs=new Map();let tick,now=0;
 const view={children:[],setAttribute:(k,v)=>attrs.set(k,v),removeAttribute:k=>attrs.delete(k),replaceChildren(...nodes){this.children=nodes;}};
 const h=(tag,text,attrs={})=>({tag,text,attrs,children:[],append(node){this.children.push(node);}});
 const context=vm.createContext({alive:true,busy:false,targetViews:new Set(),syncTargets(){},page:'Home',spatialRoom:null,handoff:null,placementSaving:false,performance:{now:()=>now},loadVersion:0,loadAbort:null,hasDrawn:false,data:null,AbortController,Map,
  entityLabel:d=>d.name==='Hall light'?'玄关灯':d.name,roomName:r=>r==='hall'?'玄关':r,
  requestedPositions:new Map(),cameraStates:new Map(),room:'全部',category:'全部',query:'',view,h,add:(node,...children)=>{node.children.push(...children);return node;},
  homeStatus:null,connectionSetup:null,layoutDialog:null,speechOutput:null,timer:null,setInterval(fn){tick=fn;return 1;},clearInterval(){tick=null;},stopPreview(){},recordingsView:null,cameraPrivacy:null,cameraConnection:null,recognitionDebug:null,automationView:null,model:null,thumbnails:null,interactions:null,
  ico:name=>h('i',name),btn:(text,run)=>({...h('button',text),run}),go(){},
  document:{addEventListener(k,f){this[k]=f;},removeEventListener(k,f){if(this[k]===f)delete this[k];},dispatchEvent:event=>events.push(event)},CustomEvent:class{constructor(type,opts){this.type=type;Object.assign(this,opts);}},
  draw(){draws.push(context.data);view.replaceChildren(h('section','家庭空间'));},update(){updates.push(context.data);},toast:(...args)=>toasts.push(args),
  api(path,body,options={}){
   if(path==='/api/home/health')return Promise.resolve({connected:true,simulated:false});
   if(path==='/api/home/layout')return Promise.resolve({rooms:[]});
   assert.equal(path,'/api/home/overview');
   // Deliberately allow an already-delivered response after abort: generation
   // fencing must protect UI state even when cancellation arrives too late.
   return new Promise((resolve,reject)=>reads.push({resolve,reject,headers:options.headers,signal:options.signal}));
  }});
 vm.runInContext(loader,context);
 const owner=vm.runInContext('(function(){'+ownerSource+'})()',context);
 const overview=(value,time)=>({rooms:['hall'],devices:[{id:'lamp',name:'Hall light',room:'hall',controls:[{id:'lamp',value,attributes:{}}]}],generated_at:time,connected:true,simulated:true,control_count:1});
 return{navigation:owner.navigationOverview,advance:ms=>now+=ms,context,reads,events,toasts,draws,updates,view,attrs,overview,load:initial=>context.load(initial),
  startPolling(){vm.runInContext(bootSource,context);},tick(){tick();},
  async ready(){const job=this.load(true);reads.at(-1).resolve(overview('on',1));await job;},
  dispose(){owner.dispose();}};
}

test('an older overview cannot rewind a newer control readback or its status event',async()=>{
 const f=fixture();await f.ready();
 const old=f.load(),oldRead=f.reads.at(-1),fresh=f.load(),freshRead=f.reads.at(-1);
 assert.equal(oldRead.signal.aborted,true);
 freshRead.resolve(f.overview('off',3));await fresh;
 oldRead.resolve(f.overview('on',2));await old;
 assert.equal(f.context.data.devices[0].controls[0].value,'off');
 assert.deepEqual(f.events.map(e=>e.detail.generated_at),[1,3]);
 assert.equal(f.updates.length,1);assert.equal(f.toasts.length,0);
});

test('automatic polling does not repeatedly cancel a slow first read',async()=>{
 const f=fixture();f.startPolling();const initial=f.reads.at(-1);
 f.tick();f.tick();f.tick();assert.equal(f.reads.length,1);assert.equal(initial.signal.aborted,false);
 initial.resolve(f.overview('on',1));await settle();assert.equal(f.draws.length,1);
 f.tick();assert.equal(f.reads.length,2);f.reads.at(-1).resolve(f.overview('off',2));await settle();
 assert.equal(f.context.data.generated_at,2);f.dispose();
});

test('a refresh overtaking the first read still draws the page and clears loading',async()=>{
 const f=fixture(),first=f.load(true),firstRead=f.reads.at(-1);
 assert.equal(f.view.children[0].attrs.role,'status');assert.equal(f.attrs.get('aria-busy'),'true');
 const fresh=f.load();f.reads.at(-1).resolve(f.overview('off',2));await fresh;
 assert.equal(f.draws.length,1);assert.equal(f.view.children[0].text,'家庭空间');assert.equal(f.attrs.has('aria-busy'),false);
 firstRead.resolve(f.overview('on',1));await first;
 assert.equal(f.draws.length,1);assert.equal(f.context.data.generated_at,2);
});

test('stale and disposed failures cannot replace the page or announce a false outage',async()=>{
 const f=fixture();await f.ready();const old=f.load(),oldRead=f.reads.at(-1),fresh=f.load();
 f.reads.at(-1).resolve(f.overview('off',3));await fresh;oldRead.reject(Error('late failure'));await old;
 assert.equal(f.toasts.length,0);assert.equal(f.view.children[0].text,'家庭空间');
 const pending=f.load(),pendingRead=f.reads.at(-1);f.dispose();assert.equal(pendingRead.signal.aborted,true);
 pendingRead.reject(Error('navigation finished'));await pending;
 assert.equal(f.toasts.length,0);assert.equal(f.view.children.length,0);assert.deepEqual(f.events.map(e=>e.detail.generated_at),[1,3]);
});

test('an initial outage has a usable retry and a failed refresh retains the last state',async()=>{
 const f=fixture(),first=f.load(true);f.reads.at(-1).reject(Error('offline'));await first;
 assert.equal(f.view.children[0].children.find(n=>n.tag==='h2').text,'未能读取家庭状态');
 const retry=f.view.children[0].children.find(n=>n.tag==='button'&&n.text==='重试').run();
 assert.equal(f.view.children[0].attrs.role,'status');f.reads.at(-1).resolve(f.overview('off',2));await retry;
 assert.equal(f.draws.length,1);assert.equal(f.attrs.has('aria-busy'),false);
 const refresh=f.load();f.reads.at(-1).reject(Error('offline again'));await refresh;await settle();
 assert.equal(f.context.data.generated_at,2);assert.equal(f.view.children[0].text,'家庭空间');
 assert.equal(f.toasts.length,1);assert.equal(f.toasts[0][0],'家庭状态同步暂时中断');
});

test('居民首页只请求总览，自动化共用展示目录，基础控制台保留完整快照入口',()=>{
 const shell=fs.readFileSync('homeplane/static/app.js','utf8');
 const route=shell.slice(shell.indexOf('function startsWithOverview()'),shell.indexOf('function renderSourceStatus()'));
 const begin=shell.indexOf('render();',shell.indexOf('const initial=pageLocation()'));
 const boot=shell.slice(begin,shell.indexOf('globalThis.addEventListener',begin));
 for(const [page,surface,expected] of [
  ['Home','product',0],['Devices','product',0],['Cameras','product',0],
  ['Interaction','product',0],['Activity','product',0],['Mijia','product',0],['Games','product',0],
  ['Home','legacy',1],['Automations','product',0],['Settings','product',1],
 ]){
  let renders=0,reads=0;
  vm.runInNewContext(route+boot,{page,basicExperiencePage:null,document:{body:{dataset:{consoleSurface:surface}}},
   render:()=>renders++,refresh:()=>reads++});
  assert.equal(renders,1);assert.equal(reads,expected,page+' '+surface);
 }
});


test('仅示例概览使用本地化名称，真实家庭保留用户的原始命名和控制标识',async()=>{
 const f=fixture();
 for(const simulated of [true,false]){
  const pending=f.load(),reply=f.overview('on',1);
  reply.simulated=simulated;
  f.reads.at(-1).resolve(reply);await pending;
  const device=f.context.data.devices[0];
  assert.equal(device.room,simulated?'玄关':'hall');
  assert.equal(device.name,simulated?'玄关灯':'Hall light');
  assert.equal(f.context.data.rooms[0],device.room);
  assert.equal(device.controls[0].id,'lamp');
 }
});

test('隐藏期间不重扫家庭，前台补读一次，手动读回独立，退出后取消订阅',async()=>{
 const f=fixture();f.startPolling();f.reads[0].resolve(f.overview('on',1));await settle();
 const doc=f.context.document;doc.hidden=true;doc.visibilitychange();
 for(let i=0;i<360;i++)f.tick();
 assert.equal(f.reads.length,1);
 doc.hidden=false;doc.visibilitychange();f.tick();
 assert.equal(f.reads.length,2);assert.equal(f.reads[1].headers['X-Friday-Refresh'],'passive');
 const manual=f.load();assert.equal(f.reads[2].headers,undefined);
 f.reads[2].resolve(f.overview('off',3));await manual;
 f.reads[1].resolve(f.overview('on',2));await settle();
 assert.equal(f.context.data.generated_at,3);
 f.dispose();assert.equal(doc.visibilitychange,undefined);
});

test('总览请求实际发出展示标记，普通读取和控制没有该标记',async()=>{
 const sent=[];
 const api=vm.runInNewContext(source.slice(source.indexOf('const api='),source.indexOf('const names='))+'\napi',{
  fetch:async(path,options)=>{sent.push(options);return {ok:true,json:async()=>({})};}
 });
 await api('/api/home/overview',undefined,{headers:{'X-Friday-Refresh':'passive'}});
 await api('/api/home/overview');
 await api('/api/home/control',{simulated:true});
 assert.deepEqual(sent.map(o=>o.headers['X-Friday-Refresh']),['passive',undefined,undefined]);
 assert.ok(sent.every(o=>o.headers['Content-Type']==='application/json'));
 assert.equal(sent[2].method,'POST');
});

test('切到设备页立即显示本窗口上次总览，并行读取新状态，失败后不能再次传递',async()=>{
 const home=fixture();await home.ready();
 const devices=fixture();devices.context.page='Devices';devices.context.handoff=home.navigation('Devices');
 assert.equal(home.navigation('Cameras'),null);
 assert.equal(home.navigation('Settings'),null);
 home.dispose();
 const reading=devices.load(true);
 assert.equal(devices.draws.length,1);
 assert.equal(devices.context.data.generated_at,1);
 assert.equal(devices.reads[0].headers['X-Friday-Refresh'],'passive');
 assert.equal(devices.events.length,0);
 devices.reads[0].reject(Error('network'));await reading;
 assert.equal(devices.events.at(-1).type,'Friday.homeReadFailed');
 assert.equal(devices.navigation('Home'),null);
 const refresh=devices.load();devices.reads.at(-1).resolve(devices.overview('off',2));await refresh;
 assert.equal(devices.navigation('Home').data.generated_at,2);
 devices.advance(30001);
 assert.equal(devices.navigation('Home'),null);
 devices.dispose();
});

test('写入中、未连接和已销毁的视图不交接旧状态',async()=>{
 const home=fixture();await home.ready();
 home.context.busy=true;assert.equal(home.navigation('Devices'),null);
 home.context.busy=false;home.context.data.simulated=false;home.context.data.connected=false;
 assert.equal(home.navigation('Devices'),null);
 home.context.data.connected=true;home.dispose();
 assert.equal(home.navigation('Devices'),null);
});

test('合并展示通知，切到后台和退出时关闭订阅，旧事件不触发读取',async()=>{
 const f=fixture(),streams=[];
 Object.assign(f.context,{
  EventSource:class{
   constructor(path){assert.equal(path,'/api/home/updates');streams.push(this);}
   close(){this.closed=true;}
  }
 });
 f.startPolling();
 assert.equal(f.reads[0].headers['X-Friday-Refresh'],'passive');
 f.reads[0].resolve({...f.overview('on',1),display_revision:'a'});await settle();
 const stream=streams[0];
 stream.onmessage({data:'a'});assert.equal(f.reads.length,1);
 f.tick();
 f.reads[1].resolve({...f.overview('on',2),display_revision:'b'});await settle();
 assert.equal(f.reads.length,2);
 stream.onmessage({data:'c'});stream.onmessage({data:'d'});stream.onmessage({data:'b'});
 assert.equal(f.reads.length,3);
 f.reads[2].resolve({...f.overview('off',3),display_revision:'c'});await settle();
 // 在途的第一份结果没有覆盖新变化，只需再取一次。
 assert.equal(f.reads.length,4);
 stream.onmessage({data:'e'});
 f.reads[3].resolve({...f.overview('on',4),display_revision:'e'});await settle();
 assert.equal(f.reads.length,4);
 f.context.document.hidden=true;f.context.document.visibilitychange();
 assert.equal(stream.closed,true);stream.onmessage({data:'f'});assert.equal(f.reads.length,4);
 f.context.document.hidden=false;f.context.document.visibilitychange();
 f.reads[4].resolve({...f.overview('on',5),display_revision:'f'});await settle();
 assert.equal(streams.length,2);f.dispose();assert.equal(streams[1].closed,true);
});

test('独立页面读取家庭连接时不启动整屋快照，过期的失败不会覆盖新页面',async()=>{
 const shell=fs.readFileSync('homeplane/static/app.js','utf8');
 const source=shell.slice(shell.indexOf('function startsWithOverview()'),shell.indexOf('function renderSourceStatus()'));
 const reads=[],mode={setAttribute(_,value){this.state=value;}};
 const context=vm.createContext({page:'Games',document:{hidden:false},AbortController,overviewStatus:{simulated:false},
   $:id=>id==='mode'?mode:{},api:(path,options)=>new Promise((resolve,reject)=>reads.push({path,options,resolve,reject}))});
 vm.runInContext(source,context);
 const first=context.refreshConnection();context.page='Mijia';
 const next=context.refreshConnection();
 assert.deepEqual(reads.map(r=>r.path),['/api/home/health','/api/home/health']);
 assert.equal(reads[0].options.signal.aborted,true);
 reads[1].resolve({connected:true,simulated:false});await next;
 reads[0].reject(Error());await first;
 assert.equal(mode.textContent,'家庭已连接');
 const offline=context.refreshConnection();
 reads[2].resolve({connected:false,simulated:false});await offline;
 assert.equal(mode.state,'offline');assert.equal(context.overviewStatus,null);
});


test('自动化首屏只识别家庭来源，不依赖概览回包',async()=>{
 const f=fixture();
 let mode;
 Object.assign(f.context,{page:'Automations',showConnection:state=>assert.equal(state.connected,true),drawAutomations:source=>{mode=source;}});
 await f.load(true);
 assert.equal(mode,'miloco');
 assert.equal(f.reads.length,0);
 f.dispose();
});

test('目录变化后移除失效详情、筛选和镜头状态，迟到的旧回包不触发动作',async()=>{
 const f=fixture();
 f.context.page='Devices';await f.ready();
 Object.assign(f.context,{selected:'lamp',room:'玄关',category:'light'});
 const start=source.indexOf(' async function readCamera(');
 vm.runInContext(source.slice(source.indexOf('const controlEventId='),source.indexOf('const api=async'))+source.slice(start,source.indexOf(' const toast=',start)),f.context);
 const api=f.context.api;
 let finish,writes=0;
 f.context.api=(url,body,...args)=>{
  if(!url.endsWith('/power'))return api(url,body,...args);
  if(body){writes++;return;}
  return new Promise(resolve=>{finish=resolve;});
 };
 const wake=f.context.wakeCamera('synthetic');
 const pending=f.load();
 f.reads.at(-1).resolve({...f.overview('on',2),devices:[],rooms:[]});await pending;
 assert.equal(f.draws.length,2);
 assert.equal(f.context.selected,null);
 assert.equal(f.context.room,'全部');assert.equal(f.context.category,'active');
 finish({enabled:false,revision:7});
 await assert.rejects(wake,/camera_source_changed/);
 assert.equal(writes,0);assert.equal(f.context.cameraStates.size,0);
 f.dispose();
});

test('空增量保留焦点和卡片，设备推送只替换变化项，主动刷新不用旧版本',async()=>{
 const f=fixture(),first=f.load(true);
 const overview={...f.overview('on',1),simulated:false,display_token:'a',display_revision:'r1'};
 const sensor={id:'sensor',name:'温度',controls:[]};
 overview.devices.push(sensor);
 f.reads.at(-1).resolve(overview);await first;
 const passive=f.context.load(false,true);
 assert.equal(f.reads.at(-1).headers['X-Friday-Base'],'a');
 f.reads.at(-1).resolve({display_base:'a',display_token:'a',display_revision:'r2',generated_at:2,changed:[]});
 await passive;
 assert.equal(f.context.data.display_revision,'r2');assert.equal(f.updates.length,0);
 assert.equal(f.events.at(-1).detail.connected,true);
 const push=f.context.load(false,true);
 f.reads.at(-1).resolve({display_base:'a',display_token:'b',display_revision:'r3',generated_at:3,changed:f.overview('off',3).devices});
 await push;
 assert.equal(f.updates.length,1);assert.equal(f.context.data.devices[0].controls[0].value,'off');
 assert.equal(f.context.data.devices[1],sensor);
 const manual=f.load();assert.equal(f.reads.at(-1).headers,undefined);
 f.reads.at(-1).resolve(f.overview('on',4));await manual;f.dispose();
});

test('回看独立于家庭总览，旧控制台仍有自己的读取入口',async()=>{
 const f=fixture();let mounted=0;
 Object.assign(f.context,{page:'Activity',drawRecordings(){mounted++;}});
 f.startPolling();
 assert.equal(mounted,1);
 assert.equal(f.reads.length,0);
 f.dispose();
 const shell=fs.readFileSync('homeplane/static/app.js','utf8');
 const route=shell.slice(shell.indexOf('function startsWithOverview()'),shell.indexOf('function renderSourceStatus()'));
 for(const [surface,expected] of [['product',true],['legacy',false]]){
  const ctx={page:'Activity',basicExperiencePage:null,document:{body:{dataset:{consoleSurface:surface}}}};
  assert.equal(vm.runInNewContext(route+'independentPage()',ctx),expected);
 }
});

function recordingsFixture(api){
 const element=()=>({append(){},setAttribute(){},replaceChildren(){},remove(){},addEventListener(){}});
 const code=fs.readFileSync('homeplane/static/protected-recordings.js','utf8')
  .replace(/^import .*$/m,'').replaceAll('export function','function');
 const context=vm.createContext({document:{createElement:element,getElementById:()=>true},AbortController,URLSearchParams,
  setInterval:()=>1,clearInterval(){}});
 vm.runInContext(code,context);
 return context.mountRecordings(element(),{api,camera:'cam_0000000000'});
}

test('录像列表只在缺失挂载时尝试恢复，重试一次且保留摄像头与筛选条件',async()=>{
 const path='/api/home/recordings?camera=cam_0000000000',prepare='/api/home/storage/prepare';
 for(const code of [null,'recordings_mount_required','recording_camera_mapping_required','recordings_temporarily_unavailable']){
  const calls=[];
  const view=recordingsFixture(async(url,body,{signal})=>{
   calls.push([url,body!==undefined,signal]);
   if(url===prepare)return {readable:true};
   return code?{connected:false,code}:{connected:true,camera:{id:'cam_0000000000'},files:[]};
  });
  await settle();
  assert.deepEqual(calls.map(x=>x.slice(0,2)),code==='recordings_mount_required'?
   [[path,false],[prepare,true],[path,false]]:[[path,false]]);
  assert.ok(calls.every(x=>x[2]===calls[0][2]));
  view.dispose();
 }
});

test('离开回看时即使挂载稍后成功也不能重新枚举',async()=>{
 let finish;const calls=[];
 const view=recordingsFixture((url,body,{signal})=>{
  calls.push(signal);
  if(body)return new Promise(resolve=>{finish=resolve;});
  return Promise.resolve({connected:false,code:'recordings_mount_required'});
 });
 await settle();assert.equal(calls.length,2);
 view.dispose();assert.ok(calls[1].aborted);
 finish({readable:true});await settle();assert.equal(calls.length,2);
});

test('回看刷新和离开页面会取消旧的录像列表请求',async()=>{
 const pending=[];
 const view=recordingsFixture((url,body,{signal})=>new Promise((resolve,reject)=>{
  pending.push({signal,url});
  signal.addEventListener('abort',()=>reject(Error('cancelled')),{once:true});
 }));
 assert.equal(pending[0].url,'/api/home/recordings?camera=cam_0000000000');
 const refresh=view.refresh();
 assert.equal(pending[0].signal.aborted,true);
 assert.equal(pending[1].signal.aborted,false);
 assert.equal(pending[1].url,'/api/home/recordings?refresh=true&camera=cam_0000000000');
 view.dispose();await refresh;
 assert.equal(pending[1].signal.aborted,true);
});


test('首页沿用同一份户型，跨页交接先重新确认，户型删除立即生效',async()=>{
 const f=fixture();
 const request=f.context.api;
 let layouts=0;
 f.context.api=(...args)=>{if(args[0]==='/api/home/layout')layouts++;return request(...args);};
 const full={...f.overview('on',1),simulated:false,display_token:'known',layout:{rooms:[],revision:5}};
 const first=f.load(true);
 assert.equal(f.reads.at(-1).headers['X-Friday-View'],'home');
 f.reads.at(-1).resolve(full);await first;
 const second=f.context.load(false,true);
 f.reads.at(-1).resolve({display_base:'known',display_token:'next',generated_at:2,changed:[]});
 await second;assert.equal(f.context.data.layout,full.layout);assert.equal(layouts,0);
 const blank=f.context.load(false,true);
 f.reads.at(-1).resolve({...full,display_token:'blank',layout:null});
 await blank;assert.equal(f.context.data.layout,null);assert.equal(layouts,0);f.dispose();

 const again=fixture();
 again.context.handoff={data:full,layout:full.layout,receivedAt:0};
 const returned=again.load(true);
 assert.equal(again.reads.at(-1).headers['X-Friday-Base'],undefined);
 again.reads.at(-1).resolve({...full,display_token:'other',layout:null});
 await returned;assert.equal(again.context.data.layout,null);again.dispose();
});

test('跨块读取回看列表，首批和最终结果分离，断流时不能报告完成',async()=>{
 const code=fs.readFileSync('homeplane/static/protected-recordings.js','utf8')
  .replace(/^import .*$/m,'').replaceAll('export function','function');
 const first={provisional:true,files:[{name:'合成片段'}]},last={files:[{},{}]};
 for(const complete of [true,false]){
  const bytes=new TextEncoder().encode([first,...(complete?[last]:[])].map(v=>JSON.stringify(v)+'\n').join(''));
  const chunks=Array.from(bytes,v=>Uint8Array.of(v));
  const received=[];
  let closed=false;
  const context=vm.createContext({TextDecoder,fetch:async(_,options)=>{
   assert.equal(options.headers.Accept,'application/x-ndjson');
   return {ok:true,headers:{get:()=>options.headers.Accept},body:{getReader:()=>({
    read:async()=>({done:!chunks.length,value:chunks.shift()}),cancel:async()=>{closed=true;}
   })}};
  }});
  vm.runInContext(code,context);
  const result=context.readPages('synthetic',null,row=>received.push(row));
  if(complete)assert.equal(JSON.stringify(await result),JSON.stringify(last));
  else await assert.rejects(result,/recordings_incomplete/);
  assert.equal(JSON.stringify(received),JSON.stringify([first]));
  assert.ok(closed);
 }
});

test('窗帘仅显示设备明确上报的数值，待更新或离线时清除诊断提示',()=>{
 const read=vm.runInNewContext(source.slice(source.indexOf('const modeNames='),source.indexOf('export function mountExperience'))+'\nstateText');
 const curtain={kind:'cover',value:null,available:true,attributes:{cover_diagnostic:'unknown',cover_status_code:23,reported_position:0}};
 assert.equal(read(curtain),'设备上报 0% · 未知状态码 23');
 assert.equal(read({...curtain,pending:true}),'待更新');
 assert.equal(read({...curtain,available:false}),'设备离线');
 assert.equal(read({...curtain,attributes:{cover_diagnostic:'not_reported',requested_position:100}}),'位置待确认 · 故障状态待更新');
 assert.equal(read({...curtain,attributes:{cover_diagnostic:'fault',cover_status_code:1}}),'设备报错 1 · 位置待确认');
 assert.equal(read({...curtain,value:'closed',attributes:{current_position:0}}),'关闭');
});
