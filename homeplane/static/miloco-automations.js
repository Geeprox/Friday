const h=(tag,text,attrs={})=>{
 const node=document.createElement(tag);
 if(text!=null)node.textContent=text;
 for(const [key,value] of Object.entries(attrs))node.setAttribute(key,value);
 return node;
};
const button=(name,onClick)=>{const node=h('button',name,{type:'button'});node.onclick=onClick;return node;};
const jsonView=(title,data)=>{
 const details=h('details');details.append(h('summary',title),h('pre',JSON.stringify(data,null,2)));return details;
};
const apiBase='/api/home/miloco/automations';

export function mountNativeAutomations(root,{api}){
 let report=null, selectedKind='rules', sequence=0;
 const heading=h('h3','Miloco 服务规则与任务');
 const info=h('p','这些记录来自当前连接的 Miloco 服务。服务按实例保存规则和任务。',{class:'caption'});
 const sections=h('div',null,{class:'category-tabs','aria-label':'Miloco 记录类型'});
 const rows=h('div',null,{class:'owned-automation-list'}),detail=h('section',null,{'aria-live':'polite'});
 const status=h('p','',{role:'status'});
 root.append(heading,info,sections,status,rows,detail);
 async function reload(){
  const version=++sequence;
  detail.replaceChildren();status.textContent='正在读取 Miloco 服务…';
  try{
   const value=await api(apiBase);if(version!==sequence||!root.isConnected)return;
   report=value;status.textContent='';draw();
  }catch{if(version===sequence&&root.isConnected){rows.replaceChildren();status.textContent='Miloco 记录暂时无法读取。';sections.replaceChildren(button('重新读取',reload));}}
 }
 function draw(){
  sections.replaceChildren();rows.replaceChildren();detail.replaceChildren();
  for(const [kind,name] of [['rules','规则'],['tasks','任务']]){
   const tab=button(name,()=>{sequence++;selectedKind=kind;draw();});tab.setAttribute('aria-pressed',String(kind===selectedKind));sections.append(tab);
  }
  const inspect=(name,route)=>button(name,async()=>{
   const version=++sequence;detail.replaceChildren(h('p','正在读取…'));
   try{const result=await api(apiBase+route);if(version===sequence&&detail.isConnected){
    if(result.scope!==report.scope)throw Error();
    const visible=result.history||result.tasks||result.diagnostics;const resultView=jsonView(name,visible);resultView.open=true;detail.replaceChildren(resultView);
   }}catch{if(version===sequence&&detail.isConnected)detail.replaceChildren(h('p','资料暂时无法读取。'));}
  });
  if(selectedKind==='tasks')sections.append(inspect('今日汇总','/tasks/summary?window=day'),inspect('全部汇总','/tasks/summary?window=all'));
  else sections.append(inspect('运行日志','/rules/logs'),inspect('IoT 诊断','/rules/iot/diagnostics'));
  const items=report[selectedKind];
  if(report.paused)sections.append(h('p','家庭控制已暂停。',{class:'caption'}));
  if(report.can_manage&&selectedKind==='tasks')sections.append(button('新建任务',()=>{
   sequence++;detail.replaceChildren(h('h4','新建 Miloco 任务'));mountCommands(detail,{api,report,kind:'tasks',id:'',create:true,onReload:reload});
  }));
  if(!items.length)rows.append(h('p',selectedKind==='rules'?'Miloco 服务还没有规则。':'Miloco 服务还没有任务。'));
  for(const item of items){
   const row=h('article',null,{class:'owned-automation'}),text=h('div');
   text.append(h('h4',item.name),h('p',item.id+' · '+(item.enabled?'已启用':'已停用'),{class:'caption'}));
   const open=button('查看详情',()=>show(item));open.disabled=item.addressable===false;row.append(text,open);rows.append(row);
  }
 }
 async function show(item){
  const version=++sequence,kind=selectedKind,path=apiBase+'/'+kind+'/'+encodeURIComponent(item.id);
  detail.replaceChildren(h('p','正在读取详情…',{role:'status'}));
  try{
   const definition=await api(path);if(version!==sequence||!root.isConnected)return;
   if(definition.scope!==report.scope)throw Error();
   detail.replaceChildren(h('h4',item.name),h('p',item.id,{class:'caption'}),jsonView('查看完整定义',definition.record));
   const history=h('div'),label=kind==='rules'?'查看运行记录':'查看任务记录';
   const load=button(label,async()=>{
    load.disabled=true;
    try{
     const result=await api(path+'/history');if(version!==sequence||!root.isConnected)return;
     if(result.scope!==report.scope)throw Error();
     history.replaceChildren();
     if(kind==='rules'){
      const events=result.history.rule_logs;if(!events.length)history.append(h('p','没有返回运行记录。'));
      for(const event of events)history.append(jsonView(new Date(event.timestamp).toLocaleString()+' · '+event.kind,event));
     }else{
      if(result.history.record===null)history.append(h('p','此任务尚未建立记录。'));
      else history.append(jsonView('当前任务记录',result.history.record));
      history.append(jsonView('历史归档',result.history.archives));
     }
    }catch{if(version===sequence&&root.isConnected)history.replaceChildren(h('p','记录暂时无法读取。'));}
    finally{load.disabled=false;}
   });
   detail.append(load,history);
   if(kind==='tasks')detail.append(button('计算当前记录',async()=>{
    try{const result=await api(path+'/record/compute');
     if(version===sequence&&root.isConnected&&result.scope===report.scope)history.replaceChildren(jsonView('计算结果',result.computed));
    }catch{if(version===sequence&&root.isConnected)history.replaceChildren(h('p','当前记录无法计算。'));}
   }));
   if(report.can_manage){
    const edit=details=>{const body=h('div');details.append(body);mountCommands(body,{api,report,kind,id:item.id,definition,onReload:reload});};
    const manage=h('details');manage.append(h('summary',kind==='rules'?'管理规则':'管理任务'));edit(manage);detail.append(manage);
    if(kind==='tasks'){
     const create=h('details');create.append(h('summary','在此任务中新建规则'));mountCommands(create,{api,report,kind:'rules',id:item.id,definition,create:true,onReload:reload});detail.append(create);
    }
   }
  }catch{if(version===sequence&&root.isConnected)detail.replaceChildren(h('p','详情已变化或暂时无法读取。'),button('重新读取',reload));}
 }
 void reload();
}
const ruleOps=[['update','修改规则'],['replace','替换完整规则'],['enable','启用规则'],['disable','停用规则'],['trigger','触发规则'],['delete','删除规则']];
const taskOps=[['update','修改任务'],['actions','编辑边界动作'],['enable','启用任务'],['disable','停用任务'],['delete','删除任务及关联规则'],['record_init','建立任务记录'],['record_update','修改记录配置'],['progress_increment','增加进度'],['event_append','添加事件'],['session_start','开始计时'],['session_end','结束计时']];
const recordOps=new Set(['record_init','record_update','progress_increment','event_append','session_start','session_end']);
const field=(label,node)=>{node.setAttribute('aria-label',label);const group=h('label',null,{class:'product-field'});group.append(h('span',label),node);return group;};
const select=items=>{const node=h('select');for(const [value,label] of items)node.append(h('option',label,{value}));return node;};
function defaults(kind,op,id,row){
 if(op==='create')return kind==='tasks'?{description:''}:{name:'',task_id:id,enabled:false,condition:{perceive_device_ids:[],query:''},actions:[]};
 if(op==='replace'){const {id,created_at,updated_at,...value}=row;return value;}
 if(op==='update')return kind==='rules'?{name:row.name}:{description:row.description};
 if(op==='actions')return row.actions||{};
 if(op==='trigger')return {context:''};
 if(op==='delete'&&kind==='tasks')return {reason:'completed'};
 if(op==='record_init')return {kind:'event',content:{}};
 if(op==='event_append')return {description:''};
 if(op==='progress_increment')return {delta:1};
 return {};
}
function mountCommands(root,{api,report,kind,id,definition,create=false,onReload}){
 const form=h('form',null,{class:'settings-form'}),out=h('div',null,{role:'status'});
 const ops=create?[['create',kind==='tasks'?'新建任务':'在此任务中新建规则']]:(kind==='rules'?ruleOps:taskOps);
 const operation=select(ops),item=h('input',null,{required:'',type:'text'});item.value=id;
 const editor=h('textarea',null,{rows:'7',spellcheck:'false'}),argsField=field('上游参数（JSON）',editor);
 const send=h('button','授权并提交',{type:'submit',class:'primary'});
 if(create&&kind==='tasks')form.append(field('任务 ID',item));else form.append(h('p',id,{class:'caption'}));
 if(!create)form.append(field('操作',operation));
 const textInput=h('input',null,{type:'text'}),textLabel=field('说明',textInput);
 const advanced=h('details'),more=h('summary','更多上游参数');advanced.append(more,argsField);
 form.append(textLabel,advanced,send,out);
 const noBody=()=>['enable','disable'].includes(operation.value)||(kind==='rules'&&operation.value==='delete');
 const simple=()=>({
  create:kind==='tasks'?['description','任务说明']:['name','规则名称'],
  update:kind==='tasks'?['description','任务说明']:['name','规则名称'],
  trigger:['context','触发说明'],event_append:['description','事件说明'],
 })[operation.value];
 const edit=()=>{
  const setting=simple(),values=defaults(kind,operation.value,item.value,definition?.record||{});
  textLabel.hidden=!setting;
  if(setting){const [key,label]=setting;textLabel.firstChild.textContent=label;textInput.setAttribute('aria-label',label);textInput.value=values[key]||'';delete values[key];}
  advanced.hidden=noBody();advanced.open=!setting&&!noBody()||operation.value==='create'&&kind==='rules';
  editor.value=JSON.stringify(values,null,2);out.replaceChildren();
 };
 operation.onchange=edit;edit();
 let priorKey,priorId,submitted=false;
 form.onsubmit=async event=>{
  event.preventDefault();if(send.disabled||submitted)return;
  const target=item.value.trim(),op=operation.value;
  let args;
  try{
   args=noBody()?{}:JSON.parse(editor.value);
   if(!args||typeof args!=='object'||Array.isArray(args))throw Error();
   const setting=simple();if(setting)args[setting[0]]=textInput.value;
   if(create){if(kind==='tasks')args.task_id=target;else args.task_id=id;}
  }catch{out.textContent='请填写有效的 JSON 对象。';return;}
  const path=apiBase+'/'+kind+'/'+encodeURIComponent(target);
  send.disabled=true;out.textContent='正在核对条目与本次授权…';
  try{
   let revision=definition?.revision||report.new_task_revision;
   if(recordOps.has(op)){
    const history=await api(path+'/history');
    if(history.scope!==report.scope)throw Error();
    revision=history.revision;
   }
   const key=JSON.stringify([kind,target,op,revision,args,report.scope,report.pause_generation]);
   if(key!==priorKey){priorKey=key;priorId=crypto.randomUUID();}
   const command={scope:report.scope,pause_generation:report.pause_generation,revision,request_id:priorId,operation:op,arguments:args};
   const grant=await api(path+'/grant',undefined,{method:'PUT',body:JSON.stringify(command)});
   if(!grant.granted)throw Error();
   const result=await api(path+'/execute',command);if(!form.isConnected)return;
   submitted=true;
   const labels={accepted:'Miloco 已接受本次操作。',partial:'Miloco 已处理，仍有未完成的动作。',rejected:'Miloco 拒绝了本次操作。',unknown:'结果尚未确认。请读取当前定义与运行记录。'};
   out.replaceChildren(h('p',labels[result.status]||labels.unknown),button('重新读取',onReload));
   if(result.data!=null)out.append(jsonView('上游回执',result.data));
  }catch{if(form.isConnected)out.replaceChildren(h('p','本次操作未确认。可以重新读取，或核对后重试同一请求。'),button('重新读取',onReload));}
  finally{send.disabled=submitted;}
 };
 root.append(form);
}
