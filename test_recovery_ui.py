"""Exercise the actual comparison-recovery and selection-state JS."""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which('node'), 'Node.js is optional for frontend regression tests')
class RecoveryUITests(unittest.TestCase):
    def test_snapshot_refresh_retry_and_exact_recovery(self):
        html = Path(__file__).with_name('index.html').read_text()
        state = html[html.index('const filePicks=new Map()'):html.index('function showActivity(')]
        recovery = html[html.index('function paintComparisonStatus('):html.index('function describe(')]
        self.assertIn('id="refreshSavedComparison"', html)
        self.assertLess(html.index('id="savedComparisonNotice"'), html.index('id="selectionBar"'))
        script = """
const assert=require('node:assert/strict');
let accountId='owner',servers={},data=null,job=null,chosen=new Set(),resources=[
 {id:'ra',machine:'A'},{id:'rb',machine:'B'}],resourceSelections={a:'',b:''};
let firstComparisonStarted=false,firstComparisonTimer=null,updateBusy=false,refreshingLibraries=false;
const elements=new Map();
const $=id=>{
 if(!elements.has(id))elements.set(id,{value:'',checked:false,textContent:'',hidden:false,
    replaceChildren(){},append(){},scrollIntoView(){throw Error('unexpected scroll')}});
 return elements.get(id);
};
const document={querySelectorAll(){return []},createElement(){return {style:{},setAttribute(){}}},
 createTextNode(text){return text}};
function libs(){}function refreshServers(){}function report(){}
function storageReady(){return !!(servers.a.storage&&servers.b.storage)}
function defaultFiles(r){return r.a?.files.map((_,i)=>i)||[]}
function filteredRows(){return (data?.rows||[]).map((r,i)=>({r,i}))}
function draw(){updateSelectionActions()}
function invalidate(){data=null;chosen.clear();filePicks.clear();stopComparisonStatus();draw()}
function restoreMountedSelection(){}
let requests=[],folderRequests=0,requestError='',lastError='';
let gate,release;
async function requestStorage(){folderRequests++}
async function task(fn){try{return await fn()}catch(e){lastError=e.message}}
const row={a:{kind:'movie',files:[{part_id:'1'}],key:'1'},b:null};
const saved={live:false,machines:['A','B'],libraries:['Movies','Movies'],saved_at:100,
 exact:false,result:{id:null,rows:[row]}};
const registration=id=>({id,libraries:saved.libraries,library_types:{Movies:'movie',Photos:'photo',Music:'artist'},storage:false});
async function api(path,body){
 requests.push({path,body});
 if(path==='/compare/recover')return saved;
 if(path==='/login/register')return registration(body.resource);
 if(path==='/compare/start'){
  assert.equal(data.id,null);assert.equal(data.rows[0],row);
  assert.equal($('selectAllButton').disabled,true);
  assert.match($('savedComparisonMessage').textContent,/enabled automatically/);
  // Even if full refresh was checked, automatic recovery stays incremental.
  if(requestError)throw Error(requestError);
  if(gate)await gate;
  return {token:'fresh'};
 }
 if(path.startsWith('/compare/status/'))return {state:'completed',result:{id:'live-plan',rows:[row]}};
 throw Error('unexpected '+path);
}
function reset(){
 data=null;servers={};chosen.clear();filePicks.clear();requests=[];lastError='';savedComparisonError='';
 $('fullCompare').checked=true;stopComparisonStatus();comparisonBusy=false;
}
function starts(){return requests.filter(r=>r.path==='/compare/start')}
""" + state + recovery + """
(async()=>{
 reset();gate=new Promise(resolve=>release=resolve);
 const work=recoverComparison();
 // Wait for delayed registration + comparison startup.
 for(let i=0;i<20&&!starts().length;i++)await Promise.resolve();
 assert.equal(starts().length,1);
 assert.equal(starts()[0].body.exact,false);assert.equal(starts()[0].body.full,false);
 assert.equal($('savedComparisonNotice').hidden,false);
 assert.equal($('refreshSavedComparison').disabled,true);
 assert.equal(data.id,null);
 release();await work;gate=null;
 assert.equal(data.id,'live-plan');assert.equal($('savedComparisonNotice').hidden,true);
 assert.equal($('selectAllButton').disabled,false);
 assert.equal(comparisonBusy,false);

 // A connection failure retains the old rows, but not executable controls.
 reset();requestError='Destination server unavailable';
 await recoverComparison();
 assert.equal(data.id,null);assert.equal(data.rows[0],row);
 assert.equal($('selectAllButton').disabled,true);
 assert.equal($('refreshSavedComparison').disabled,false);
 assert.match($('savedComparisonMessage').textContent,/Destination server unavailable/);
 requestError='';await compare({scroll:false});
 assert.equal(data.id,'live-plan');assert.equal($('selectAllButton').disabled,false);

 // Do not silently relaunch expensive checksum scans or open storage modals.
 reset();saved.exact=true;
 await recoverComparison();
 assert.equal(starts().length,0);assert.equal(folderRequests,0);
 assert.equal(data.id,null);assert.equal($('selectAllButton').disabled,true);
 assert.match($('savedComparisonMessage').textContent,/Reconnect both storage folders/);
 await compare({scroll:false});assert.equal(folderRequests,1);assert.equal(starts().length,0);

 // A browser reload in the same process resumes a live comparison instead.
 reset();saved.exact=false;saved.live=true;saved.q={al:'Movies',bl:'Movies',exact:false};
 saved.token='existing';saved.registrations=[registration('ra'),registration('rb')];
 await recoverComparison();
 assert.equal(starts().length,0);assert.equal(requests.filter(r=>r.path.startsWith('/compare/status/')).length,1);
 assert.equal(data.id,'live-plan');assert.equal($('selectAllButton').disabled,false);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
