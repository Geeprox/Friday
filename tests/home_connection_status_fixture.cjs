const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(process.argv[2], 'homeplane/static/app.js'), 'utf8');
const begin = source.indexOf('function showMilocoStatus(output) {');
const end = source.indexOf('function renderLocalReadSources', begin);
assert(begin >= 0 && end > begin);
const context = vm.createContext({milocoStatus:null, settingsData:null, safeSettingsLink:()=>null,
  settingsMessage:(output,text)=>{output.message=text;}, detail:()=>({}), copyName:value=>value});
vm.runInContext(source.slice(begin,end),context);
const cases = [
  [{credential_available:true,authorization_state:'saved_record_available'}, '本机服务凭据已保存'],
  [{credential_available:true,home_readable:true}, '已读取米家家庭'],
  [{credential_available:true,authorization_state:'login_required'}, '完成账号绑定'],
  [{credential_available:false,authorization_state:'unavailable'}, '检查 Miloco 服务'],
];
for (const [status, expected] of cases) {
  const output = {setAttribute(){},append(){}};
  context.milocoStatus=status;
  context.showMilocoStatus(output);
  assert(output.message.includes(expected));
  assert.notEqual(output.message,'已授权');
}
console.log('PASS actual Settings consumer distinguishes saved record, readable home and unavailable authorization');

const consumerBegin=source.indexOf('function arlRefreshNotice(report) {');
const consumerEnd=source.indexOf('function showMilocoStatus(output) {',consumerBegin);
assert(consumerBegin>=0&&consumerEnd>consumerBegin);
const consumers=vm.createContext({el:(_tag,text)=>({text}),console});
vm.runInContext(source.slice(consumerBegin,consumerEnd),consumers);
for(const status of ['policy_not_configured','codex_unavailable','planning_contract_unavailable','owned_source_unavailable','review_required']) {
  const output={rows:[],append(row){this.rows.push(row.text);}};
  consumers.showArlConsumers(output,{query:{console_readable:true,configured:false},planning:{status}});
  assert(output.rows.includes('家庭状态可在本机只读查询。'));
  assert(output.rows.includes('跨应用家庭查询尚未接通。'));
  assert(!output.rows.some(text=>text.includes('业务就绪')));
  if(status==='review_required')assert(output.rows.some(text=>text.includes('明确批准')));
}
console.log('PASS actual ARL Settings consumer separates runtime, query scope and reviewed planning');

const configured={rows:[],append(row){this.rows.push(row.text);}};
consumers.showArlConsumers(configured,{query:{console_readable:false,configured:true},planning:{status:'review_required'}});
assert(configured.rows.includes('读取消费者已配置；跨应用调用仍待接通。'));
assert(configured.rows.includes('家庭尚未连接，暂不能查询状态。'));

const knownPending={status:'ready',ready:true,metadata_refresh_pending:true,metadata_freshness:'last_known',metadata_refresh_source:'local_worker'};
const unknownPending={status:'runtime_busy',ready:false,metadata_refresh_pending:true,metadata_freshness:'unknown',metadata_refresh_source:'local_worker'};
assert(consumers.arlRefreshNotice(knownPending).includes('保留上次服务状态'));
assert(consumers.arlRefreshNotice(unknownPending).includes('尚无最近连接记录'));
assert(!consumers.arlRefreshNotice(unknownPending).includes('不可用'));
assert(!consumers.arlRefreshNotice({...knownPending,metadata_refresh_source:'sdk'}).includes('本机正在处理另一项工作'));
assert.equal(consumers.arlRefreshNotice({status:'disconnected',metadata_refresh_pending:false}), '');
const statusBegin=source.indexOf('  let arlConsumerSequence = 0;');
const statusEnd=source.indexOf('  const checkArl = async path',statusBegin);
assert(statusBegin>=0&&statusEnd>statusBegin);
const statusOutput={rows:[],isConnected:true,append(row){this.rows.push(row.text);}};
const arlSource=fs.readFileSync(path.join(process.argv[2],'homeplane/static/arl-status.js'),'utf8');
const statusContext=vm.createContext({arl:{output:statusOutput},page:'Settings',loadArlStatus:()=>import('data:text/javascript;base64,'+Buffer.from(arlSource).toString('base64')),
  document:{body:{dataset:{consoleReadOnly:'false'}}},el:(_tag,text)=>({text}),
  settingsMessage:(output,text)=>{output.message=text;output.rows=[];}});
const display=source.slice(statusBegin,statusEnd).replace("import('/static/arl-status.js')","loadArlStatus()");
vm.runInContext(display+'\n globalThis.displayArl=showArl;',statusContext);
async function checkArlDisplay(){
  await statusContext.displayArl(knownPending);
  assert.match(statusOutput.message,/上次健康通信正常.*正在刷新/);
  assert(statusOutput.rows.some(text=>text.includes('等待本次检查完成')));
  await statusContext.displayArl(unknownPending);
  assert.match(statusOutput.message,/尚无最近确认记录/);
  await statusContext.displayArl({status:'disconnected',metadata_freshness:'current'});
  assert.match(statusOutput.message,/连接检查失败/);
  console.log('PASS actual ARL Settings display preserves known and unknown states during refresh');
}
checkArlDisplay().catch(error=>{console.error(error);process.exitCode=1;});
