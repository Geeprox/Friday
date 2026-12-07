"""DOM lifecycle contract; actual browser proof is kept separately."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node unavailable")
def test_redacted_download_failed_policy_retry_and_late_navigation():
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const downloads=[],urls=new Set(),timers=[],posts=[];
const {Element, nodes} = require('./tests/copy_layout_dom.cjs').createConsoleElements();
Element.prototype.click = function () {
  if (this.tag === 'a') downloads.push(this.attrs);
  else return this.handlers.click?.();
};
const fixture={mode:'simulator',version:'SIMULATED',generated_at:new Date().toISOString(),entities:[],devices:[],states:[],rules:[],observations:[],events:[],limitations:[]};
let policyValid=true,reply='success',pending=null;
const policy=()=>({redacted:true,server_retention_seconds:0,max_bytes:65536,automatic_upload:!policyValid});
const response=value=>({ok:true,json:async()=>value});
const zip=()=>({ok:true,headers:{get:()=> 'application/zip'},blob:async()=>({size:2400,type:'application/zip'})});
const fetch=async(path,options={})=>{
 if(path==='/api/diagnostics')return response(policy());
 if(path==='/api/diagnostics/export'){
  posts.push(JSON.parse(options.body));assert.equal(options.method,'POST');
  if(reply==='pending')return await new Promise(resolve=>{pending=resolve;});
  return reply==='busy'?{ok:false,status:429}:zip();
 }
 if(options.method==='POST')throw Error('Unexpected device/provider write '+path);
 return response(path==='/api/doctor'?{capabilities:{}}:path==='/api/decision/providers'?{}:fixture);
};
const context=vm.createContext({document:{getElementById:id=>nodes.get(id),createElement:tag=>new Element(tag)},fetch,
 location:{hash:''},history:{replaceState(){}},Date,JSON,console,setInterval:()=>1,setTimeout:callback=>timers.push(callback),
 URL:{createObjectURL:()=>{const url='blob:SIMULATED-'+urls.size;urls.add(url);return url;},revokeObjectURL:url=>urls.delete(url)}});
vm.runInContext(fs.readFileSync('homeplane/static/app.js','utf8'),context);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const go=async()=>{vm.runInContext("go('System')",context);await settle();};
(async()=>{
 await settle();await go();assert.equal(nodes.get('diagnostics-export-download').disabled,false);
 await nodes.get('diagnostics-export-download').handlers.click();
 assert.equal(downloads.length,1);assert.equal(downloads[0].download,'friday-diagnostics.zip');
 assert.deepEqual(posts,[{redacted:true}]);assert.equal(urls.size,1);timers.shift()();assert.equal(urls.size,0);
 assert.match(nodes.get('diagnostics-export-status').textContent,/已交给浏览器下载/);
 reply='busy';await nodes.get('diagnostics-export-download').handlers.click();
 assert.match(nodes.get('diagnostics-export-status').textContent,/稍后重试/);assert.equal(nodes.get('diagnostics-export-download').disabled,false);
 reply='pending';const job=nodes.get('diagnostics-export-download').handlers.click();await settle();assert(pending);
 vm.runInContext("go('Devices')",context);await settle();pending(zip());await job;
 assert.equal(downloads.length,1,'navigation cancels a late download');assert.equal(urls.size,0);
 policyValid=false;await go();assert.equal(nodes.get('diagnostics-export-download').disabled,true);
 assert.match(nodes.get('diagnostics-export-status').textContent,/暂不可用/);
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run(["node", "-e", script], cwd=Path(__file__).parents[1], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
