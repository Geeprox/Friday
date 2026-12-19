const h=(tag,text,attrs={})=>{const n=document.createElement(tag);if(text!=null)n.textContent=text;for(const[k,v]of Object.entries(attrs))n.setAttribute(k,v);return n;};
const add=(n,...children)=>{children.forEach(c=>c&&n.append(c));return n;};
const button=(text,run,primary=false)=>{const n=h('button',text,{type:'button',...(primary?{class:'primary'}:{})});n.onclick=run;return n;};
const link=(text,url)=>h('a',text,{href:url,target:'_blank',rel:'noopener noreferrer',class:'setup-link'});
const request=async(path,body)=>{const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);try{const r=await fetch(path,{signal:controller.signal,...(body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})});const value=await r.json();if(!r.ok)throw Error(value.code||'connection_unavailable');return value;}finally{clearTimeout(timer);}};
export function setupPresentation(config, status) {
 const connected = config.active_source === 'miloco' && config.home_readable === true;
 const credential = status.credential_available === true || status.authorization_state === 'saved_record_available';
 return {connected, credential, loginRequired: ['login_required','renewal_rejected'].includes(status.authorization_state)};
}
export function mountCameraSetup(root){
 const existing=root.querySelector('.camera-setup');if(existing){existing.querySelector('summary')?.focus();return{dispose(){existing.remove();}};}
 const slot=h('section',null,{class:'setup-form camera-setup','aria-label':'摄像头接入方式'}),form=h('form',null,{class:'setup-form'}),url=h('input',null,{type:'url',required:'',placeholder:'http://你的服务地址:端口'}),result=h('p','',{role:'status','aria-live':'polite'}),submit=h('button','连接服务',{type:'submit'});
 const guide=add(h('details',null,{class:'setup-help'}),h('summary','已有兼容的 Miloco 服务？'),h('p','此入口适用于旧版 Miloco 本机服务。在服务自己的本机页面完成米家登录后，填写服务地址。当前 Miloco 插件请按上方官方指南部署。'));
 slot.append(h('h4','选择摄像头接入方式'),h('p','使用本机米家 SDK 的摄像头，可在下方“摄像头与识别”中检查授权或重新登录。首次安装 SDK 与模型请按部署指南准备，连接检查不会下载或启动它们。'),link('Friday 摄像头部署指南','https://github.com/Geeprox/Friday/blob/main/docs/deployment.md#3-摄像头与媒体'),guide,result);
 guide.append(form);form.append(add(h('label'),h('span','Miloco 兼容服务地址'),url),submit);
 let alive=true;
 void request('/api/settings/setup').then(c=>{if(alive)url.value=c.camera_service_url||'';}).catch(()=>{if(alive)result.textContent='暂时无法读取已有配置，可以填写地址重新连接。';});
 form.onsubmit=async e=>{e.preventDefault();if(!form.reportValidity())return;submit.disabled=true;result.textContent='正在连接摄像头服务…';try{await request('/api/settings/setup',{camera_service_url:url.value.trim()});const report=await request('/api/settings/camera/probe',{});if(!alive||!slot.isConnected)return;result.textContent=report.account_bound===true?'米家账号已连接。实时画面与识别仍需单独启用。':report.status==='service_login_required'||report.status==='account_login_required'?'服务需要登录。请在服务自己的本机页面完成米家授权，再点击连接服务。':'尚未连通兼容服务。请确认服务已启动、地址正确并已在本机登录后重试。';if(report.service_reachable||report.status==='service_login_required'||report.status==='account_login_required'){const open=link('打开服务登录',url.value.trim());result.append(document.createTextNode(' '),open);}}catch(_){if(alive)result.textContent='连接未完成。请检查服务地址与本机登录状态，然后重试。';}finally{submit.disabled=false;}};
 root.append(slot);slot.querySelector('summary').focus();return{dispose(){alive=false;slot.remove();}};
}
const installGuide = 'https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/scripts/install-guide.md';
const messages = {
 miloco_authorization_required: '请在 Miloco 控制台重新绑定小米账号，然后重新读取。',
 miloco_invalid_credentials: '本机 Miloco 服务凭据不可用。请检查 Miloco 安装和当前用户，再重新读取。',
 miloco_scope_changed: '米家家庭或服务地址已更改。请核对所选家庭，重新读取设备。',
 miloco_unavailable: 'Miloco 暂时无法连接。请检查服务状态和地址，然后重新读取。',
 miloco_configuration_or_protocol_error: '请检查 Miloco 服务地址和兼容版本后重试。',
 source_conflict: '连接设置已更改，请重新读取。',
};

export function mountConnectionSetup(root, {standalone=false, onConnected=()=>location.assign('/#home'), onCameraSetup=null, includeCamera=true}={}) {
 let alive = true, busy = false, revision = 0, config, status;
 const panel = h('section', null, {class:'connection-setup','aria-label':'家庭连接设置'});
 const body = h('div');
 const notice = h('p', '', {class:'setup-notice',role:'status','aria-live':'polite'});
 panel.append(body, notice);
 root.append(panel);
 const say = text => { if (alive) notice.textContent = text; };
 const help = (title, ...children) => add(h('details', null, {class:'setup-help'}), h('summary', title), ...children);

 async function run(action, message) {
  if (busy || !alive) return;
  busy = true;
  panel.setAttribute('aria-busy','true');
  panel.querySelectorAll('button').forEach(b => b.disabled = true);
  say(message);
  try {
   await action();
  } catch (error) {
   say(messages[error.message] || '连接未完成。请检查本机 Miloco 服务和地址后重试。');
  } finally {
   busy = false;
   panel.removeAttribute('aria-busy');
   panel.querySelectorAll('button').forEach(b => b.disabled = false);
  }
 }
 async function read() {
  const current = ++revision;
  const [c, s] = await Promise.all([
   request('/api/settings/setup'),
   request('/api/settings/miloco/status').catch(() => ({authorization_state:'unavailable'})),
  ]);
  if (!alive || current !== revision) return;
  config = c;
  status = s;
  draw();
 }
 function step(number, title, state, description, optional=false) {
  const copy = add(h('div', null, {class:'setup-step-copy'}), add(h('h3', title), optional ? h('small','可选') : null),
   h('span', state, {class:'setup-state'}), h('p', description));
  return {copy, card:add(h('li',null,{class:'setup-step'}), h('span',number,{'aria-hidden':'true',class:'setup-number'}),copy)};
 }
 function addressForm(slot) {
  const form = h('form',null,{class:'setup-form'});
  const input = h('input',null,{type:'url',required:'',autocomplete:'url',placeholder:'http://127.0.0.1:1810'});
  input.value = config.miloco_url || '';
  form.append(add(h('label'),h('span','本机 Miloco 地址'),input),
   add(h('div',null,{class:'setup-actions'}),h('button','保存地址',{type:'submit',class:'primary'}),button('取消',draw)));
  form.onsubmit = e => {
   e.preventDefault();
   if (form.reportValidity()) void run(async () => {
    await request('/api/settings/setup', {miloco_url:input.value.trim()});
    await read();
    say('地址已保存。');
   }, '正在保存 Miloco 地址…');
  };
  slot.replaceChildren(form);
  input.focus();
 }
 async function connect() {
  await run(async () => {
   const result = await request(config.desktop ? '/desktop/connect' : '/api/settings/miloco/activate',{});
   if (!alive) return;
   await read();
   if (setupPresentation(config,status).connected && !setupPresentation(config,status).loginRequired) {
    say('已读取米家房间与设备。');
    onConnected();
   } else {
    say(status.authorization_state==='renewal_rejected'?'米家授权尚未恢复。':messages[result.failure] || '尚未读到米家设备。请核对 Miloco 中的家庭和账号绑定。');
   }
  }, '正在读取米家房间与设备…');
 }
 function draw() {
  if (!alive) return;
  const p = setupPresentation(config,status);
  const expired = p.loginRequired && p.credential;
  panel.dataset.state = expired ? 'expired' : p.connected ? 'connected' : 'setup';
  body.replaceChildren(add(h('header',null,{class:'setup-intro'}), h(standalone?'h1':'h2',expired?'小米账号需要重新授权':p.connected?'家庭已连接':'连接米家家庭'),
   h('p',expired?(p.connected?'当前仍能读取设备，但账号续期失败。请在 Miloco 重新授权。':'米家拒绝了续期请求。请在 Miloco 中重新绑定原账号，再回来核对设备。'):p.connected?'查看当前家庭设置或管理米家账号。':'使用本机 Miloco 读取已绑定家庭的房间和设备。')));
  const steps = h('ol',null,{class:'setup-steps'});
  if (p.connected && !expired && !standalone) body.append(add(h('details',null,{class:'setup-completed'}),h('summary','家庭连接详情'),steps));
  else body.append(steps);

  const account = step('1','连接 Miloco',p.loginRequired?'需要登录':p.connected?'账号可用':p.credential?'本机服务凭据已就绪':'等待核对',
   expired?'请保留原账号和家庭选择。':p.connected?'米家账号已通过设备读取验证。':'在 Miloco 控制台绑定小米账号，并选择自己的家庭。');
  steps.append(account.card);
  const actions = h('div',null,{class:'setup-actions'}), slot = h('div');
  account.copy.append(actions,slot);
  if (config.miloco_url) {
   actions.append(link('打开 Miloco 控制台',config.miloco_url));
  }
  actions.append(button(config.miloco_url?'更改地址':'填写地址',()=>addressForm(slot)));
  account.copy.append(help('安装 Miloco',link('官方安装指南',installGuide)));

  const family = step('2','读取房间与设备',p.connected?'已连接':'尚未读取',
   p.connected?'设备显示其可用状态与操作。':'绑定账号后，读取 Miloco 返回的设备目录。');
  steps.append(family.card);
  if (config.miloco_url) family.copy.append(button(expired?'已完成授权，重新读取':p.connected?'重新读取':'连接并读取设备',connect,!p.connected&&!expired));
  if (p.connected && !config.control_enabled) family.copy.append(link('查看设备控制权限','https://github.com/Geeprox/Friday/blob/main/docs/deployment.md#6-设备控制权限'));
  if (p.connected && standalone) family.copy.append(button('进入我的家',onConnected,true));

  if (!includeCamera) return;
  const camera = step('3','摄像头与互动',config.camera_configured?'已配置':'尚未设置',
   config.camera_configured?'可分别查看授权、镜头开关和识别状态。':'摄像头支持实时画面和人物、手势识别。',true);
  if (p.connected && !standalone) body.append(add(h('ol',null,{class:'setup-steps',start:'3'}),camera.card));
  else steps.append(camera.card);
  if (onCameraSetup) camera.copy.append(button(config.camera_configured?'管理摄像头连接':'设置摄像头连接',()=>onCameraSetup(camera.copy)));
  else camera.copy.append(h('p','可在设置中添加摄像头。'));
 }
 body.append(h('p','正在读取连接配置…',{role:'status'}));
 void read().catch(() => {
  if (alive) body.replaceChildren(h('h2','暂时无法读取连接配置'),button('重新读取',()=>run(read,'正在读取连接配置…'),true));
 });
 return {refresh:read,dispose(){alive=false;panel.remove();}};
}
