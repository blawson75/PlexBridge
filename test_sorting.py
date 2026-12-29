"""Run the actual inline sorting functions against movie rows with Node.js."""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which('node'), 'Node.js is optional for frontend regression tests')
class SortTests(unittest.TestCase):
    def test_column_sorting_with_title_tiebreak(self):
        html=Path(__file__).with_name('index.html').read_text()
        first=html[html.index('function movieTitle('):html.index('function setTableFontSize(')]
        second=html[html.index('function resetMediaSort('):html.index('function goPage(')]
        script="""
const assert=require('node:assert/strict');
const chosen=new Set(),collator=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'});
let sortColumn='title',sortDirection=1;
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
sortBy('title');assert.deepEqual(sorted(),[1,2,3,4,0]);
sortBy('title');assert.deepEqual(sorted(),[0,4,3,1,2]); // Z-A, stable ties
sortBy('a');assert.deepEqual(sorted(),[4,1,0,2,3]); // original size sort
resetMediaSort();assert.deepEqual(sorted(),[1,2,3,4,0]); // fresh comparison
const tracks=[{a:{kind:'track',title:'Zebra',artist:'Aaron'}},{a:{kind:'track',title:'Alpha',artist:'Zane'}}].map((r,i)=>({r,i}));
assert.deepEqual(tracks.sort(compareSortRows).map(x=>x.i),[1,0]); // track name, not artist
const videos=[{a:{kind:'video',title:'Zoo'}},{a:{kind:'video',title:'Apple'}}].map((r,i)=>({r,i}));
assert.deepEqual(videos.sort(compareSortRows).map(x=>x.i),[1,0]);
// Leading "The" is ignored for movies, including destination-only entries.
// It is not removed from the title shown in the results.
const articles=[
 {a:item('Zorro','2020-01-01',10)},
 {a:item('The Matrix','2020-01-01',10)},
 {b:item('THE Avengers','2020-01-01',10)},
 {a:item('Theodore','2020-01-01',10)},
 {a:item('Batman','2020-01-01',10)},
 {a:item('The','2020-01-01',10)}
].map((r,i)=>({r,i}));
assert.deepEqual([...articles].sort(compareSortRows).map(x=>x.i),[2,4,1,5,3,0]);
assert.equal(movieTitle(articles[1].r),'The Matrix (2000)');
assert.equal(sortValue(articles[3].r,3,'title'),'Theodore');
assert.equal(sortValue(articles[5].r,5,'title'),'The');
sortBy('title');
assert.deepEqual([...articles].sort(compareSortRows).map(x=>x.i),[0,3,5,1,4,2]);
sortBy('addedA');
assert.deepEqual([...articles].sort(compareSortRows).map(x=>x.i),[4,1,5,3,0,2]);
assert.equal(sortValue({a:{kind:'track',title:'The Song'}},0,'title'),'The Song');


"""
        result=subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        for label in ('sort_addedA','sort_addedB','checkUpdate'):
            self.assertIn('id="'+label+'"',html)
        self.assertNotIn('secondarySort',html)
        self.assertIn('page=1;resetMediaSort();chosen.clear()',html)
        self.assertIn('id="pageSize" onchange="resetPage()"><option selected>10</option>',html)


if __name__=='__main__':unittest.main()
