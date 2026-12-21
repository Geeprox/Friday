'use strict';
// Actual product controller with a minimal DOM and a recording transport.
// Verify spatial actions use the same single-command owner and fresh state.
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
class Element{
 constructor(tag){this.tagName=tag;this.children=[];this.attrs={};this.events={};this.dataset={};this.hidden=false;this.style={};this.textContent='';this.classList={
  toggle:(name,force=!this.classList.contains(name))=>{
   if(force&&!this.classList.contains(name))this.classList.add(name);
   if(!force)this.classList.remove(name);
   return Boolean(force);
  },
  add:n=>this.setAttribute('class',this.className+' '+n),remove:n=>this.setAttribute('class',this.className.split(' ').filter(x=>x!==n).join(' ')),contains:n=>this.className.split(' ').includes(n)};}
 setAttribute(k,v){this.attrs[k]=String(v);} getAttribute(k){return this.attrs[k]??null;} removeAttribute(k){delete this.attrs[k];}
 get className(){return this.attrs.class||'';} set className(v){this.attrs.class=v;}
 append(...cs){cs.forEach(c=>{this.children.push(c);c.parent=this;});}replaceChildren(...cs){this.children=[];this.append(...cs);}
 addEventListener(t,cb){(this.events[t]??=[]).push(cb);}remove(){if(this.parent)this.parent.children=this.parent.children.filter(c=>c!==this);}
 contains(n){return n===this||this.children.some(c=>c.contains(n));}
 prepend(node){this.children.unshift(node);node.parent=this;}
 before(node){this.parent.insertBefore(node,this);}
 insertBefore(node,before){this.children.splice(this.children.indexOf(before),0,node);node.parent=this;}
 replaceWith(node){this.parent.children[this.parent.children.indexOf(this)]=node;node.parent=this.parent;this.parent=null;}
 closest(selector){return this.matches(selector)?this:this.parent?.closest(selector);}
 matches(s){if(s==='[data-control-target]')return Boolean(this.dataset.controlTarget);if(s.startsWith('.'))return this.classList.contains(s.slice(1));if(s.startsWith('['))return this.getAttribute(s.slice(1,-1))!=null;return this.tagName===s;}
 querySelectorAll(s){const parts=s.split(' '),tail=parts.pop(),all=this.children.flatMap(c=>[c,...c.querySelectorAll('*')]);return all.filter(c=>(tail==='*'||c.matches(tail))&&(!parts.length||(()=>{for(let p=c.parent;p;p=p.parent)if(p.matches(parts[0]))return true;return false;})()));}
 querySelector(s){return this.querySelectorAll(s)[0]||null;}
 get isConnected(){return true;}
}
(async()=>{
 const appearance=await import('data:text/javascript;base64,'+fs.readFileSync('homeplane/static/house-appearance.js').toString('base64'));
 const body=new Element('body'),root=new Element('main');body.append(root);
 const doc=Object.assign(new EventTarget(),{body,activeElement:null,createElement:t=>new Element(t),getElementById:id=>body.querySelectorAll('*').find(n=>n.getAttribute('id')===id),dispatchEvent(){}});
 const channel=(id,name)=>({id,name,kind:'light',available:true,value:'off',state_version:'version-1',attributes:{},capabilities:[{name:'light.set'}],presentation:{emits_light:true,lighting_role:'main',fixture:'main_light'}});
 const lamp={id:'lamp-owner',name:'客厅主灯',room:'客厅',kind:'light',controls:[channel('lamp','客厅主灯')],readings:[]};
 const panel={id:'panel-owner',name:'两路灯',room:'客厅',kind:'light',controls:[channel('left','左灯'),channel('right','右灯')],readings:[]};
 const overview={layout_scope:'first-home',devices:[lamp,panel],rooms:['客厅'],presentation:{revision:0,climate_style:'auto',overrides:{}},preferences:{}};
 const layout={rooms:[{id:'room',name:'客厅',polygon:[[0,0],[1,0],[1,1],[0,1]]}],devices:[]};
 const writes=[],furnitureRequests=[];let hooks,latest=null,holdLight=null;
 const context=vm.createContext({document:doc,performance,console,Map,Set,Promise,structuredClone,AbortController,CustomEvent:class{constructor(type,options){this.type=type;Object.assign(this,options);}},crypto:require('node:crypto'),setInterval:()=>0,clearInterval:()=>{},setTimeout:()=>0,clearTimeout:()=>{},...appearance,
  mountHomeStatus:()=>({update(){},refresh(){},dispose(){}}),
  mountHouse:(container,opts)=>{hooks=opts;return{focus(){},updateDevices(ds){latest=ds;},dispose(){},place(){}};},
  fetch:async(url,options)=>({ok:true,json:async()=>{
   if(url==='/api/home/overview')return structuredClone(overview);
   if(url==='/api/home/layout')return structuredClone(layout);
   if(url.startsWith('/api/home/layout/furniture')){
    furnitureRequests.push([url,options?.method||'GET']);
    return {key:'second-layout',revision:0,rooms:{}};
   }
   if(url==='/api/home/control'){
    const request=JSON.parse(options.body);writes.push(request);
    if(holdLight&&request.target==='lamp')await holdLight;
    const c=overview.devices.flatMap(d=>d.controls).find(c=>c.id===request.target);assert.ok(c);c.value=request.desired.power;c.state_version='version-'+(writes.length+1);
    return {status:'reported_match'};
   }
   throw Error('unexpected path '+url);
  }})});
 const controlsSource=fs.readFileSync('homeplane/static/device-controls.js','utf8').replace(/export function /g,'function ');
 context.mainDeviceControls=vm.runInContext('(function(){'+controlsSource+';return mainDeviceControls;})()',context);
 const furnishingSource=fs.readFileSync('homeplane/static/home-furniture.js','utf8').replace(/export function /g,'function ');
 context.mountFurnishing=vm.runInContext('(function(){'+furnishingSource+';return mountFurnishing;})()',context);
 const source=fs.readFileSync('homeplane/static/home-experience.js','utf8').replace(/^import .*;$/gm,'').replace('export function mountExperience','function mountExperience');
 vm.runInContext(source,context);context.root=root;
 const owner=vm.runInContext("mountExperience(root,{page:'Home',go(){},snapshot:{}})",context);
 await new Promise(setImmediate);assert.ok(hooks);assert.ok(root.querySelector('.has-model'));
 const editor=root.querySelector('.furnish-editor');
 assert.equal(editor.hidden,true);
 assert.equal(root.querySelector('.model-toolbar').children[0].hidden,false,'没有镜头仍能编辑陈设');
 const pending=hooks.onDevice(lamp);hooks.onDevice(lamp);await pending;await new Promise(setImmediate);
 assert.equal(writes.length,1,'double click must not send a second command');
 assert.equal(writes[0].target,'lamp');assert.equal(writes[0].operation,'light.set');assert.equal(writes[0].desired.power,'on');assert.equal(writes[0].expected_state_version,'version-1');
 assert.equal(latest.find(d=>d.id==='lamp-owner').controls[0].value,'on');
 await hooks.onDevice(lamp);assert.equal(writes.length,2);assert.equal(writes[1].desired.power,'off');assert.equal(writes[1].expected_state_version,'version-2');
 await hooks.onDevice({id:'not-registered'});assert.equal(writes.length,2);
 hooks.onDevice(panel);assert.equal(writes.length,2,'multi-circuit panel click must open controls without actuating both');
 const inspector=root.querySelector('.spatial-panel');assert.equal(inspector.hidden,false);assert.equal(inspector.querySelectorAll('.type-control').length,2);
 hooks.onRoom('客厅');assert.equal(inspector.querySelectorAll('.spatial-device-row').length,2);
 assert.deepEqual(furnitureRequests,[['/api/home/layout/furniture','GET']],'无镜头房间也读取陈设');
 furnitureRequests.length=0;
 overview.layout_scope='other-home';
 overview.devices=[{...lamp,id:'other-device',layout_ids:[],room_id:null,controls:[{...lamp.controls[0],id:'other-control'}]}];
 overview.devices.push({id:'second-camera',kind:'camera',name:'示例镜头',room_id:'other-room',room:'书房',controls:[],readings:[]});
 await owner.refresh();await new Promise(setImmediate);
 assert.deepEqual(furnitureRequests,[['/api/home/layout/furniture','GET']],'只加载保存的陈设，不自动扫描');
 assert.notEqual(root.querySelector('.furnish-editor'),editor);
 assert.equal(root.querySelectorAll('.furnish-editor').length,1);
 hooks.onRoom('客厅','room');
 assert.equal(root.querySelector('.spatial-panel').querySelectorAll('.spatial-device-row').length,0);
 await hooks.onDevice(lamp);assert.equal(writes.length,2);
 owner.dispose();
 // 设备列表的单项更新、版本更新、滑块编辑与切换来源相互独立。
 overview.devices=[lamp,panel];
 const browser=context.mountExperience(root,{page:'Devices',go(){}});
 await new Promise(setImmediate);
 const rows=()=>root.querySelectorAll('.device-list-row');
 const [first,second]=rows();
 assert.equal(rows().length,2);
 const range=new Element('input');range.type='range';second.append(range);doc.activeElement=range;
 panel.controls[0].value='on';
 lamp.controls[0].state_version='version-4';
 await browser.refresh();
 assert.notEqual(rows()[0],first);assert.equal(rows()[1],second);
 doc.activeElement=null;
 await browser.refresh();
 assert.notEqual(rows()[1],second);
 const stable=rows()[1];
 await browser.refresh();assert.equal(rows()[1],stable);
 await rows()[0].querySelector('.device-power-button').events.click[0]();
 assert.equal(writes.length,3);assert.equal(writes.at(-1).expected_state_version,'version-4');
 // 一个目标等待设备确认期间，另一个目标可以立即操作。同一目标不能重复发送。
 let release;
 holdLight=new Promise(resolve=>{release=resolve;});
 const slow=rows()[0].querySelector('.device-power-button');
 const fast=rows()[1].querySelector('.device-power-button');
 const pendingWrite=slow.events.click[0]();
 await new Promise(setImmediate);
 assert.equal(slow.disabled,true);
 assert.equal(slow.getAttribute('aria-busy'),'true');
 assert.equal(fast.disabled,false);
 await slow.events.click[0]();
 await fast.events.click[0]();
 assert.deepEqual(writes.slice(3).map(r=>r.target),['lamp','left']);
 assert.notEqual(writes[3].event_id,writes[4].event_id);
 assert.equal(slow.disabled,true);
 release();
 await pendingWrite;
 assert.equal(rows()[0].querySelector('.device-power-button').disabled,false);

 // 几种温度和回路复用相同的紧凑控件。多段标识和步长不能从显示标签推断。
 const commands=[];
 const c={id:'climate:7:1',name:'模拟空调',kind:'climate',available:true,value:'on',
  attributes:{temperature:29.5},capabilities:[{name:'climate.power'},{name:'climate.temperature',minimum:16,maximum:30,step:.5}]};
 const compact=()=>context.mainDeviceControls({...c,controls:[c]},{compact:true,send:(item,op,value)=>commands.push([item.id,op,value.temperature])});
 const [on,down,up]=compact().querySelectorAll('button');
 assert.equal(on.getAttribute('aria-pressed'),'true');
 assert.equal(up.dataset.controlTarget,c.id);
 up.events.click[0]();down.events.click[0]();
 assert.deepEqual(commands,[[c.id,'climate.temperature',30],[c.id,'climate.temperature',29]]);
 c.attributes.temperature=30;
 assert.equal(compact().querySelectorAll('button')[2].disabled,true);
 delete c.attributes.temperature;
 assert(compact().querySelectorAll('button').slice(1).every(n=>n.disabled));
 const prior=rows();
 overview.layout_scope='new-home';await browser.refresh();
 assert.ok(rows().every(n=>!prior.includes(n)));
 overview.devices=[panel];await browser.refresh();
 assert.equal(rows().length,1);assert.equal(rows()[0].getAttribute('data-device'),panel.id);
 browser.dispose();console.log('spatial controls: single command, fresh state, synchronized readback, unknown target, multi-circuit selection OK');
})().catch(e=>{console.error(e);process.exitCode=1;});
