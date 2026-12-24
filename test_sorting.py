"""Run the actual inline sorting functions against movie rows with Node.js."""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which('node'), 'Node.js is optional for frontend regression tests')
class SortTests(unittest.TestCase):
    def test_column_and_secondary_sorting(self):
        html=Path(__file__).with_name('index.html').read_text()
        first=html[html.index('function movieTitle('):html.index('function setTableFontSize(')]
        second=html[html.index('function sortBy('):html.index('function goPage(')]
        script="""
const assert=require('node:assert/strict');
const chosen=new Set(),collator=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'});
let sortColumn='title',sortDirection=1,secondaryColumn='title',secondaryDirection=1;
function resetPage(){}
"""+first+second+"""
const item=(title,added,size)=>({title,added,year:2000,kind:'movie',files:[{size}]});
const rows=[
 {a:item('Zebra','2020-02-01T00:00:00',10),b:item('Zebra','2025-01-01T00:00:00',10)},
 {a:item('Alpha','2020-02-01T00:00:00',5),b:item('Alpha','2023-01-01T00:00:00',5)},
 {a:item('Alpha','2022-01-01T00:00:00',15),b:item('Alpha','2021-01-01T00:00:00',15)},
 {a:item('Beta',null,20),b:null},
 {a:null,b:item('Gamma','not-a-date',3)}
].map((r,i)=>({r,i}));
const sorted=()=>[...rows].sort(compareSortRows).map(x=>x.i);
assert.deepEqual(sorted(),[1,2,3,4,0]); // movie title A-Z, stable ties
sortBy('addedA');assert.deepEqual(sorted(),[2,1,0,3,4]); // newest source, then title
sortBy('addedA');assert.deepEqual(sorted(),[1,0,2,3,4]); // oldest source, missing last
sortBy('addedB');assert.deepEqual(sorted(),[0,1,2,3,4]); // newest destination
sortBy('addedB');assert.deepEqual(sorted(),[2,1,0,3,4]); // oldest destination
sortBy('title');setSecondarySort('addedA:-1');assert.deepEqual(sorted(),[2,1,3,4,0]);
sortBy('title');assert.deepEqual(sorted(),[0,4,3,2,1]); // Z-A, secondary independent
sortBy('a');setSecondarySort('none:1');assert.deepEqual(sorted(),[4,1,0,2,3]); // original size sort
"""
        result=subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        for label in ('sort_addedA','sort_addedB','secondarySort','checkUpdate'):
            self.assertIn('id="'+label+'"',html)


if __name__=='__main__':unittest.main()
