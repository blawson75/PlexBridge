"""Exercise the connection wizard and floating review action with the real JS."""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which('node'), 'Node.js is optional for frontend regression tests')
class ConnectionUITests(unittest.TestCase):
    def run_js(self, script):
        result=subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=12)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_connection_flow_and_fallbacks(self):
        html=Path(__file__).with_name('index.html').read_text()
        wizard=html[html.index('let storageContext=null,'):html.index('const filePicks=new Map()')]
        self.assertIn('id="smbManualFields"',html)
        self.assertNotIn('id="smbManual" ',html)
        self.assertIn('id="smbMountedHelp"',html)
        script=r"""
const assert=require('node:assert/strict');
let data={id:'live-plan',rows:[{a:{kind:'movie',key:'1',files:[{part_id:'1',size:100}]},b:{kind:'movie',files:[{size:100}]}}]};
let servers={a:{id:'a',storage:false},b:{id:'b',storage:false}};
const resourceSelections={a:'source',b:'destination'},chosen=new Set([0]),filePicks=new Map([[0,new Set([0])]]);
const elements=new Map(),pages=[];
const document={activeElement:null,querySelectorAll(){return pages},createElement(){return element()}};
function element(){
 const e={value:'',hidden:false,checked:false,disabled:false,open:false,textContent:'',dataset:{},
  children:[],options:[],events:{},classList:{toggle(){}},setAttribute(){},removeAttribute(){},
  addEventListener(name,fn){this.events[name]=fn},replaceChildren(){this.children=[];this.options=[];this.value=''},
  append(...nodes){this.children.push(...nodes)},add(o){this.options.push(o);if(this.options.length===1)this.value=o.value},
  focus(){if(!this.disabled)document.activeElement=this},scrollIntoView(){},
  showModal(){this.open=true},close(){this.open=false;this.events.close?.()},
  reset(){for(const id of ['smbDiscoveryHost','smbUser','smbPassword','smbHost','smbShare','smbFolder'])$(id).value='';$('smbEmpty').checked=false}};
 return e;
}
const $=id=>{if(!elements.has(id))elements.set(id,element());return elements.get(id)};
for(let n=1;n<=5;n++){const el=element();el.dataset.smbStep=String(n);pages.push(el)}
$('al').value=$('bl').value='Movies';$('mediaType').value='movie';
const requestAnimationFrame=fn=>fn();
function opt(el,value,label){el.add({value,label})}
function serverName(side){return side==='a'?'My Cloud Home':'SynNAS'}
function defaultFiles(){return [0]}
function libs(){}
let calls=[],resultMode='match',previewCount=0,diagnosticCount=0;
function preview(){previewCount++}
function openLiveDiagnostic(){diagnosticCount++}
function confirm(){return true}
async function compare(){throw Error('Unexpected full comparison')}
async function api(path,body){
 calls.push({path,body});
 if(path==='/storage/smb/hosts')return {hosts:[{address:'192.168.0.100',reachable:true}]};
 if(path==='/storage/smb/discover'){
  const mappings=resultMode==='match'?[{host:body.host,share:'Movies',folder:''}]:[];
  return {host:body.host,mappings,stages:{login:resultMode==='rejected'?'rejected':'accepted',share:mappings.length?'accessible':'not verified'},reason:resultMode==='empty'?'No samples available.':'No matching folder.'};
 }
 if(path==='/storage/smb/connect'){
  if(resultMode==='permission')throw Error('Folder permission denied');
  return {connected:true};
 }
 if(path==='/storage/detect')return {prefix:'/movies',candidates:[]};
 throw Error('Unexpected request '+path);
}
""" + wizard + r"""
(async()=>{
 openSmbDialog();
 assert.equal(smbStep,1);
 assert.match($('smbRouteSource').textContent,/My Cloud Home/);
 assert.match($('smbRouteDestination').textContent,/SynNAS/);
 assert.match($('smbSourceState').textContent,/optional/);
 assert.equal($('smbSkipSource').hidden,true);
 assert.equal(calls.length,0);
 await smbSubmit();
 assert.equal(smbStep,2);
 assert.deepEqual(calls[0],{path:'/storage/smb/hosts',body:{id:'live-plan',side:'b'}});
 assert.equal($('smbDiscoveryHost').value,'192.168.0.100');
 assert.equal(document.activeElement,$('smbUser'));
 assert.equal($('smbDetectedAddresses').hidden,true);
 $('smbUser').value='brian';$('smbPassword').value='secret';
 resultMode='rejected';await smbSubmit();
 assert.equal(smbStep,2);
 assert.match($('smbStatus').textContent,/rejected/);
 assert.equal($('smbConnect').disabled,false);
 assert.equal(calls.filter(c=>c.path==='/storage/smb/connect').length,0);
 resultMode='match';await smbSubmit();
 assert.equal(smbStep,3);
 assert.equal($('smbMatches').hidden,false);
 assert.equal($('smbManualFields').hidden,true);
 assert.match($('smbConnect').textContent,/review files/);
 // Choosing a manually entered folder is a single switch, not another checkbox.
 $('smbManualToggle').events.click();
 assert.equal($('smbManualFields').hidden,false);
 assert.equal($('smbMatches').hidden,true);
 $('smbManualToggle').events.click();
 assert.equal($('smbMatches').hidden,false);
 resultMode='permission';await smbSubmit();
 assert.equal(smbStep,3);assert.match($('smbStatus').textContent,/permission denied/);
 assert.equal($('smbPermissionHelp').open,true);assert.equal(previewCount,0);
 resultMode='match';await smbSubmit();
 assert.equal($('smbDialog').open,false);assert.equal(previewCount,1);
 assert.equal($('smbPassword').value,'');assert.equal(smbConnections.has(smbSelectionKey()),true);
 assert.deepEqual([...chosen],[0]);assert.deepEqual([...filePicks.get(0)],[0]);

 // Empty destination: automatic search offers the manual fields, but the
 // actual connection still requires explicit confirmation of the folder.
 data.rows[0].b=null;
 openSmbDialog();await smbSubmit();resultMode='empty';await smbSubmit();
 assert.equal(smbStep,3);assert.equal($('smbManualFields').hidden,false);
 assert.equal($('smbEmptyLabel').hidden,false);
 $('smbShare').value='Movies';let connects=calls.filter(c=>c.path==='/storage/smb/connect').length;
 await smbSubmit();
 assert.match($('smbStatus').textContent,/Confirm/);
 assert.equal(calls.filter(c=>c.path==='/storage/smb/connect').length,connects);
 $('smbEmpty').checked=true;await smbSubmit();
 assert.equal(calls.at(-1).body.confirm_empty,true);assert.equal(previewCount,2);

 // A mounted-folder dead end stays in the modal and returns to its method page.
 openSmbDialog();await requestStorage(true);
 assert.equal(smbStep,5);assert.equal($('smbDialog').open,true);
 assert.match($('smbStatus').textContent,/No matching mounted folders/);
 assert.equal($('smbBack').hidden,false);
 $('smbBack').events.click();assert.equal(smbStep,1);
 assert.equal($('smbDialog').open,true);
 closeSmbWizard();

 // Optional source is not required for a destination review, and can be skipped.
 openSmbDialog('a');assert.equal($('smbSkipSource').hidden,false);
 assert.match($('smbTitle').textContent,/optional/);
 $('smbSkipSource').events.click();assert.equal(previewCount,3);
 assert.equal($('smbDialog').open,false);
 assert.equal(smbSubtitleSkips.has(smbSelectionKey()),true);

 // A known share can be entered directly after the address is confirmed.
 openSmbDialog('b','diagnostic');await smbSubmit();
 $('smbManualDirect').events.click();
 assert.equal(smbStep,3);assert.equal($('smbManualFields').hidden,false);
 assert.match($('smbConnect').textContent,/check destination/);
 $('smbShare').value='Movies';$('smbEmpty').checked=true;await smbSubmit();
 assert.equal(diagnosticCount,1);
 assert.equal(previewCount,3);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        self.run_js(script)

    def test_floating_review_mirrors_selection_and_disabled_state(self):
        html=Path(__file__).with_name('index.html').read_text()
        floating=html[html.index('function updateFloatingReview('):html.index('function updateSelectionActions(')]
        self.assertIn('id="floatingActions" aria-label="Quick actions"',html)
        self.assertIn('id="floatingReview" type="button" class="primary-action" hidden disabled onclick="preview()"',html)
        script=r"""
const assert=require('node:assert/strict');
let data={id:'live'},chosen=new Set(),rect={top:-100,bottom:-50};
const window={innerHeight:800};
const elements={floatingReview:{},transferPreviewButton:{hidden:false,disabled:false,getBoundingClientRect:()=>rect},backToTop:{hidden:false}};
const $=id=>elements[id];
""" + floating + r"""
updateFloatingReview();assert.equal($('floatingReview').hidden,true);
chosen.add(1);chosen.add(6);updateFloatingReview();
assert.equal($('floatingReview').hidden,false);
assert.equal($('floatingReview').disabled,false);
assert.equal($('floatingReview').textContent,'Review files to copy (2)');
$('transferPreviewButton').disabled=true;updateFloatingReview();assert.equal($('floatingReview').disabled,true);
rect={top:80,bottom:130};updateFloatingReview();assert.equal($('floatingReview').hidden,true);
rect={top:-100,bottom:-50};$('backToTop').hidden=true;updateFloatingReview();assert.equal($('floatingReview').hidden,true);
$('backToTop').hidden=false;data.id=null;updateFloatingReview();assert.equal($('floatingReview').hidden,true);
data.id='live';$('transferPreviewButton').hidden=true;updateFloatingReview();assert.equal($('floatingReview').hidden,true);
"""
        self.run_js(script)

if __name__=='__main__':unittest.main()
