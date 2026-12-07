const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const assert = require('node:assert/strict');
const {randomUUID} = require('node:crypto');
const source = readFileSync('homeplane/static/miloco-devices.js', 'utf8').replace('export function', 'function');
const fixture = require('./miloco_device_console_fixture.json');
const tick = () => new Promise(resolve => setImmediate(resolve));
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.attrs={}; this.events={}; this.textContent=''; this.value=''; }
  setAttribute(k,v) { this.attrs[k]=String(v); }
  append(...children) { for(const child of children) { child.parent=this; this.children.push(child); } }
  replaceChildren(...children) { this.children=[]; this.append(...children); }
  addEventListener(k,v) { this.events[k]=v; }
  get childElementCount() { return this.children.length; }
  before(child) { child.parent=this.parent; this.parent.children.splice(this.parent.children.indexOf(this),0,child); }
  remove() { if(this.parent) this.parent.children=this.parent.children.filter(el=>el!==this); }
  checkValidity() { return true; }
}
const all = root => [root,...root.children.flatMap(all)];
const find = (root,tag,text) => all(root).find(e=>e.tag===tag && (text===undefined||e.textContent===text));
const byIid = (root,iid) => all(root).find(e=>e.attrs['data-iid']===iid);
async function setup({readonly=false,hash='#mijia',intercept}={}) {
  const root=new Element('section'), calls=[], events={}, data=structuredClone(fixture);
  const location={hash}, history={replaceState(_state,_title,value){location.hash=value;}};
  async function fetch(path,options={}) {
    const url=new URL(path,'http://synthetic.invalid'), method=options.method||'GET';
    calls.push({url,method,body:options.body});
    let result;
    const injected=await intercept?.(url,method,options);
    if(injected) return injected;
    if(method==='PUT') {
      const iid=url.pathname.split('/').pop(), grant=JSON.parse(options.body);
      const spec=data.catalog.devices[0].spec[iid];
      assert.equal(spec.revision,grant.revision); assert.equal(grant.scope,data.catalog.scope);
      spec.authorized=grant.enabled; result={iid,enabled:grant.enabled,revision:grant.revision};
    } else if(method==='POST') result={status:'accepted',out:[0]};
    else if(url.pathname.endsWith('/properties')) {
      assert.equal(url.searchParams.get('home_id'),'house-sim');
      result={properties:data.properties.filter(row=>url.searchParams.getAll('iid').includes(row.iid))};
    } else { assert.equal(url.pathname,'/api/home/miloco/devices'); result=data.catalog; }
    return {ok:true,text:async()=>JSON.stringify(result)};
  }
  const ctx=vm.createContext({URLSearchParams, AbortController,location,history, fetch,crypto:{randomUUID},
    addEventListener:(name,fn)=>events[name]=fn,removeEventListener:name=>delete events[name],
    document:{createElement:tag=>new Element(tag)}});
  const mount=vm.runInContext(source+'; mountMilocoDevices',ctx);
  const view=mount(root,{go(){},readOnly:readonly});
  await tick();
  async function navigate(value) { location.hash=value; events.hashchange(); await tick(); }
  return {root,view,calls,navigate,data};
}
const deviceHash='#mijia?device=demo-air-01';
const submit = form=>form.events.submit({preventDefault(){}});
test('纯通知属性展示本轮上报和中枢接收时间，刷新不尝试读取设备',async()=>{
  const catalog=structuredClone(fixture.catalog), device=catalog.devices[0];
  const properties={'prop.7.1':{description:'占用',format:'bool'},'prop.7.2':{description:'计数',format:'uint8'}};
  device.spec=Object.fromEntries(Object.entries(properties).map(([iid,p])=>[iid,{...p,notify:true,readable:false}]));
  device.addressable=false;
  let reports=[];
  const ok=value=>({ok:true,text:async()=>JSON.stringify(value)});
  const s=await setup({hash:deviceHash,readonly:true,intercept:url=>{
    if(url.pathname==='/api/home/miloco/devices')return ok(catalog);
    assert(url.pathname.endsWith('/reports'));
    assert.equal(url.searchParams.get('scope'),catalog.scope);
    assert.equal(url.searchParams.get('home_id'),catalog.home_id);
    return ok({scope:catalog.scope,home_id:catalog.home_id,did:device.did,reports});
  }});
  const value=iid=>find(byIid(s.root,iid),'output').textContent;
  assert.match(value('prop.7.1'),/尚未收到/);
  reports=Object.keys(properties).map((iid,index)=>({iid,value:index===0?false:0,source:'iot_push',
    source_reported_at:'2026-12-01T11:22:33Z',received_at:'2026-12-01T11:22:34Z',measured_at:null}));
  const refresh=find(s.root,'button','刷新读数');
  await refresh.events.click();
  assert.match(value('prop.7.1'),/推送.*false.*中枢收到/);
  assert.match(value('prop.7.2'),/推送.*0.*中枢收到/);
  reports[1].source='iot_align';
  await refresh.events.click();
  assert.match(value('prop.7.2'),/中枢对齐.*0.*中枢记录/);
  reports=[];
  await refresh.events.click();
  assert.match(value('prop.7.2'),/尚未收到/);
  assert(s.calls.every(c=>c.method==='GET'&&!c.url.pathname.endsWith('/properties')));
  s.view.dispose();
});
test('目录、房间检索、精确原值和缺报',async()=>{
  const s=await setup();
  assert.deepEqual(s.calls.map(c=>c.method),['GET']);
  const lookup=find(s.root,'input');lookup.value='玄关';lookup.events.input();
  assert.equal(all(s.root).filter(el=>el.tag==='a').length,1);
  await s.navigate(deviceHash);
  const displays=iid=>find(byIid(s.root,iid),'output').textContent;
  assert.equal(displays('prop.2.1'),'原始值 false');
  assert.equal(displays('prop.2.3'),'原始值 0');
  assert.equal(displays('prop.3.3'),'原始值 ""');
  assert.equal(displays('prop.3.1'),'读取失败 · 返回码 -4004');
  assert.equal(displays('prop.3.2'),'未收到读数');
  assert(!s.calls.some(c=>c.method!=='GET'));
  s.view.dispose();
});
test('逐项授权、只提交一次、按规格保留枚举布尔和 64 位整数',async()=>{
  const s=await setup({hash:deviceHash});
  const row=byIid(s.root,'action.2.1'), form=find(row,'form');
  assert(find(row,'button','执行动作').disabled);
  await submit(form);
  assert.equal(s.calls.length,2);
  await find(row,'button','授权给 Friday').events.click();
  assert(!find(row,'button','执行动作').disabled);
  await submit(form);
  assert.equal(s.calls.filter(c=>c.method==='POST').length,0);
  find(row,'input').value='9'; find(row,'select').value='1';
  await submit(form);
  let calls=s.calls.filter(c=>c.method==='POST');
  assert.equal(calls.length,1); assert.deepEqual(JSON.parse(calls[0].body).params,[9,false]);
  assert.match(find(form,'output').textContent,/已接受.*\[0\]/);
  await find(row,'button','撤销授权').events.click();
  await submit(form);
  assert.equal(s.calls.filter(c=>c.method==='POST').length,1);
  const wide=byIid(s.root,'prop.3.2');
  await find(wide,'button','授权给 Friday').events.click();
  find(wide,'input').value='18446744073709551615';await submit(find(wide,'form'));
  assert.match(s.calls.at(-1).body,/"prop.3.2":18446744073709551615/);
  const speed=byIid(s.root,'prop.2.3');
  await find(speed,'button','授权给 Friday').events.click();
  find(speed,'select').value='0'; await submit(find(speed,'form'));
  assert.deepEqual(JSON.parse(s.calls.at(-1).body).values,{'prop.2.3':0});
  const issued=s.calls.filter(c=>c.method==='POST').map(c=>JSON.parse(c.body).request_id);
  assert.equal(issued.length,new Set(issued).size);
});
test('并发点击使用同一个在途请求，网络失败不自动重发',async()=>{
  let reject;
  const s=await setup({hash:deviceHash,intercept:(_url,method)=>method==='POST'?new Promise((_ok,fail)=>reject=fail):null});
  const row=byIid(s.root,'prop.2.2'), form=find(row,'form');
  find(row,'input').value='20.5';
  const first=submit(form); await tick(); await submit(form);
  assert.equal(s.calls.filter(c=>c.method==='POST').length,1); reject(Error('socket closed'));await first;
  assert.match(find(form,'output').textContent,/结果未知/);
  assert.equal(s.calls.filter(c=>c.method==='POST').length,1);
});
test('迟到的读数无法覆盖下一台设备，且只读模式的权限和派发入口无副作用',async()=>{
  let release;
  const s=await setup({hash:deviceHash,readonly:true,intercept:url=>url.pathname.endsWith('/properties')
    ?new Promise(done=>release=()=>done({ok:true,text:async()=>'{"properties":[]}' })):null});
  const row=byIid(s.root,'prop.2.2');
  assert(find(row,'button','写入属性').disabled);await submit(find(row,'form'));
  const revoke=find(row,'button','撤销授权');assert(revoke.disabled);await revoke.events.click();
  await s.navigate('#mijia?device=demo-sensor-02');release();await tick();
  assert(find(s.root,'h2','模拟门磁'));assert(!byIid(s.root,'prop.2.2'));
  assert(s.calls.every(c=>c.method==='GET'));s.view.dispose();
});
test('宽整数原始读数在 JSON 进入控件时仍保留每一位',async()=>{
  const exact='18446744073709551615';
  const s=await setup({hash:deviceHash,intercept:url=>url.pathname.endsWith('/properties')
    ?{ok:true,text:async()=>'{"properties":[{"iid":"prop.3.2","code":0,"value":'+exact+'}]}' }:null});
  assert.equal(find(byIid(s.root,'prop.3.2'),'output').textContent,'原始值 '+exact);
});
test('特殊 DID 经查询参数原样传递，事件只在展开时读取',async()=>{
  const did='child/radio?#%';
  const other=structuredClone(fixture.catalog);
  other.devices[0].did=did;other.devices[0].addressing='query';other.devices[0].addressable=true;
  const ok=value=>({ok:true,text:async()=>JSON.stringify(value)});
  const s=await setup({hash:'#mijia?'+new URLSearchParams({device:did}),intercept:(url,method,options)=>{
    if(url.pathname==='/api/home/miloco/devices')return ok(other);
    assert.equal(url.searchParams.get('did'),did);
    if(url.pathname.endsWith('/events')){
      assert.equal(url.pathname,'/api/home/miloco/device/events');
      return ok({scope:other.scope,did,delivery:'unavailable',events:[{iid:'event.7.1',description:'样例事件',
        arguments:[{iid:'prop.7.6',name:'样本',format:'uint16',unit:'ppm'}]}]});
    }
    if(url.pathname.endsWith('/properties')){assert.equal(url.pathname,'/api/home/miloco/device/properties');return ok({properties:fixture.properties});}
    if(method==='PUT') return ok({iid:'prop.2.3',enabled:true,revision:'r3'});
    if(method==='POST') {assert.equal(url.pathname,'/api/home/miloco/device/control');return ok({status:'accepted'});}
    assert.fail('意外请求 '+url);
  }});
  assert(!s.calls.some(c=>c.url.pathname.endsWith('/events')));
  const events=find(s.root,'details');events.open=true;await events.events.toggle();
  assert(find(events,'code','event.7.1'));assert(find(events,'small','样本 · prop.7.6 · uint16 · ppm'));
  assert(find(events,'p','这台设备当前没有可用的中枢局域网事件通道。'));
  await events.events.toggle();assert.equal(s.calls.filter(c=>c.url.pathname.endsWith('/events')).length,1);
  const speed=byIid(s.root,'prop.2.3');await find(speed,'button','授权给 Friday').events.click();
  find(speed,'select').value='1';await submit(find(speed,'form'));
  assert.equal(s.calls.filter(c=>c.method==='PUT')[0].url.pathname,'/api/home/miloco/device/grants/prop.2.3');
  assert.deepEqual(JSON.parse(s.calls.at(-1).body).values,{'prop.2.3':2});
});
test('当前部署不能寻址的子设备保留规格，读取与派发保持禁用',async()=>{
  const catalog=structuredClone(fixture.catalog);catalog.devices[0].addressable=false;
  const s=await setup({hash:deviceHash,intercept:url=>url.pathname.endsWith('/devices')?
    {ok:true,text:async()=>JSON.stringify(catalog)}:null});
  const row=byIid(s.root,'prop.2.2');assert.equal(find(row,'output').textContent,'读数未接入');
  assert(find(row,'button','写入属性').disabled);
  await submit(find(row,'form'));
  assert.equal(s.calls.length,1);
});

test('事件详情从按设备的订阅回执显示零值与实际接收时间', async()=>{
  let received=false;
  const s=await setup({hash:deviceHash,intercept:(url)=>{
    if(!url.pathname.endsWith('/events')) return null;
    const row={iid:'event.7.4',name:'按键',arguments:[{iid:'prop.7.6',name:'次数',format:'uint16'}],
      delivery:received?'local_report':'local_requested'};
    if(received)row.last_report={received_at_ms:1796594400000,arguments:{'prop.7.6':0}};
    return {ok:true,text:async()=>JSON.stringify({scope:fixture.catalog.scope,did:'demo-air-01',delivery:'local_available',events:[row]})};
  }});
  const detail=find(s.root,'summary','事件规格').parent;
  detail.open=true;await detail.events.toggle();
  assert(find(detail,'p','已向中枢申请订阅'));
  received=true;
  await find(detail,'button','刷新事件状态').events.click();
  assert(find(detail,'p','中枢已收到事件'));assert(find(detail,'p','prop.7.6 · 0'));
  assert(all(detail).some(e=>e.textContent.startsWith('最近接收于')));
  assert(!s.calls.some(c=>c.method!=='GET'));
});

test('设备详情按需读取独立路由能力，不将在线或订阅登记当成控制回执', async()=>{
  let bridge=true;
  const s=await setup({hash:deviceHash,intercept:async url=>{
    if(!url.pathname.endsWith('/routes'))return;
    assert.equal(url.pathname,'/api/home/miloco/device/routes');
    assert.equal(url.searchParams.get('did'),'demo-air-01');
    assert.equal(url.searchParams.get('scope'),fixture.catalog.scope);
    const reply={scope:fixture.catalog.scope,did:'demo-air-01',status:bridge?'available':'bridge_unavailable',
      local_control:true,local_push:false,local_cooldown:true,subscription_state:'registered',
      subscription_source:'cloud',cloud_push_connected:false};
    return {ok:true,text:async()=>JSON.stringify(reply)};
  }});
  assert(!s.calls.some(c=>c.url.pathname.endsWith('/routes')));
  const detail=find(s.root,'summary','本地控制与推送').parent;detail.open=true;await detail.events.toggle();
  assert(find(detail,'p','本地控制：可用 · 正在冷却，SDK 暂走云端'));
  assert(find(detail,'p','本地属性推送：不可用'));
  assert(find(detail,'p','当前登记的推送通道：米家云端 · 云端连接已断开'));
  bridge=false;detail.open=false;await detail.events.toggle();detail.open=true;await detail.events.toggle();
  assert(find(detail,'p','当前中枢未提供路由详情，本地控制和推送能力未知。'));
  assert(s.calls.every(c=>c.method==='GET'));s.view.dispose();
});
