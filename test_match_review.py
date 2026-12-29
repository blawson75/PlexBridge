"""Plex movie identity review, persistent decisions and safe metadata editing."""
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app as pb
import comparison_store as store


def films():
    a=dict(kind='movie',key='1',title='Charlie dan Pabrik Cokelat Ajaib',year=2005,
           ids=['imdb://tt0367594'],edition='',summary='',collections=[],added='2020-01-01',watched=False,
           files=[dict(filename='Charlie.and.the.Chocolate.Factory.2005.1080p.BrRip.x264.mp4',
                       plex_path='/movies/Charlie.mp4',part_id='11',size=1610000000)])
    b=dict(a,key='2',title='Charlie and the Chocolate Factory',added='2026-12-01',watched=True,
           files=[dict(filename='Willy Wonka (HD).mkv',plex_path='/movies/Willy Wonka.mkv',
                       part_id='22',size=2910000000)])
    return a,b


class MatchingTests(unittest.TestCase):
    def test_shared_plex_id_conflicting_filenames_flagged_without_reads(self):
        a,b=films()
        with patch.object(pb,'digest',side_effect=AssertionError('unexpected hashing')),patch.object(pb,'subtitles',side_effect=AssertionError('unexpected filesystem scan')):
            r=pb.compare([a],[b])[0]
        self.assertEqual(r['status'],'Possible incorrect match')
        self.assertEqual(r['match_reason'],'Shared Plex movie identifier')
        self.assertTrue(r['identity_unconfirmed'])
        self.assertEqual(pb.source_candidates(r),[])
        self.assertEqual(pb.source_candidates(r,True),[])
        # Shared title terms and same filename/size remain normal version matches.
        normal=dict(b,files=[dict(b['files'][0],filename='Charlie and the Chocolate Factory (2005).mkv')])
        self.assertEqual(pb.compare([a],[normal])[0]['status'],'Different files')
        remake=dict(b,files=[dict(b['files'][0],filename='Willy Wonka and the Chocolate Factory (1971).mkv')])
        self.assertIn('different release years',pb.compare([a],[remake])[0]['identity_warning'])
        self.assertIsNone(pb.movie_filename_year({'filename':'2001 A Space Odyssey.mkv'}))
        a['files'][0]['sha256']=b['files'][0]['sha256']='same'
        r=pb.compare([a],[b])[0]
        self.assertEqual(r['status'],'Metadata differs')
        self.assertFalse(r['identity_unconfirmed'])
        self.assertEqual(r['match_reason'],'Matching file SHA-256')

    def test_decisions_are_account_and_library_scoped_and_follow_direction(self):
        a,b=films();q=dict(a='a',b='b',al='Movies',bl='Movies')
        servers={k:dict(owner='owner',connection=SimpleNamespace(machineIdentifier=k.upper())) for k in ('a','b')}
        with tempfile.TemporaryDirectory() as d,patch.dict(pb.os.environ,{'PLEXBRIDGE_STATE_DIR':d}),patch.dict(pb.SERVERS,servers,clear=True),patch.object(pb.LOGIN,'stable_account',side_effect=lambda owner:owner):
            scope,sides=pb.match_scope(q)
            store.save_match_decision('owner',scope,pb.match_pair(sides,a,b),'separate')
            decide=pb.match_decider(q,'owner')
            self.assertEqual([r['status'] for r in pb.compare([a],[b],decide=decide)],['Source only','Destination only'])
            reverse=dict(a='b',b='a',al='Movies',bl='Movies')
            self.assertEqual(pb.match_decider(reverse,'owner')(b,a),'separate')
            self.assertIsNone(pb.match_decider(q,'different-account')(a,b))
            self.assertIsNone(pb.match_decider(dict(q,bl='Other movies'),'owner')(a,b))
            self.assertEqual(decide(dict(a,added='new',watched=True),b),'separate')
            self.assertIsNone(decide(a,dict(b,title='Willy Wonka and the Chocolate Factory',year=1971,ids=['imdb://tt0067992'])))
            self.assertIsNone(decide(a,dict(b,files=[dict(b['files'][0],size=42)])))
            store.save_match_decision('owner',scope,pb.match_pair(sides,a,b),'confirm')
            r=pb.compare([a],[b],decide=pb.match_decider(q,'owner'))[0]
            self.assertEqual(r['status'],'Different files')
            self.assertFalse(r['identity_unconfirmed'])
            self.assertEqual(r['match_decision'],'confirm')

    def test_review_routes_and_metadata_guard(self):
        a,b=films();q=dict(a='a',b='b',al='Movies',bl='Movies')
        rows=pb.compare([a],[b])
        section=SimpleNamespace(type='movie',key=1)
        plex=SimpleNamespace(library=SimpleNamespace(section=lambda name:section),fetchItem=Mock())
        servers={k:dict(owner='owner',connection=SimpleNamespace(machineIdentifier=k.upper())) for k in ('a','b')}
        jobs={'preview':dict(plan_id='plan',state='preview',q=q)}
        with tempfile.TemporaryDirectory() as d,patch.dict(pb.os.environ,{'PLEXBRIDGE_STATE_DIR':d}),patch.dict(pb.SERVERS,servers,clear=True),patch.dict(pb.PLANS,{'plan':(q,rows)},clear=True),patch.dict(pb.JOBS,jobs,clear=True),patch.object(pb.LOGIN,'owns_session',return_value=True),patch.object(pb.LOGIN,'stable_account',return_value='account'),patch.object(pb,'connect',return_value=plex),patch.object(pb,'sync_movie_metadata') as sync:
            c=pb.app.test_client()
            with c.session_transaction() as sess:sess.update(owner='owner',csrf='csrf')
            def post(path,body):return c.post(path,json=dict(id='plan',**body),headers={'X-CSRF':'csrf'})
            status=post('/metadata/sync',dict(indices=[0]))
            self.assertEqual(status.status_code,200,status.json)
            self.assertIn('Skipped',status.json['results'][0])
            sync.assert_not_called();plex.fetchItem.assert_not_called()
            self.assertEqual(post('/preview',dict(indices=[0],transport='mounted')).status_code,400)
            resp=post('/compare/match-decision',dict(index=0,decision='separate'))
            self.assertEqual(resp.status_code,200,resp.json)
            self.assertEqual(resp.json['row']['status'],'Source only')
            self.assertEqual(resp.json['appended'][0]['status'],'Destination only')
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0]['source_candidates'],[0])
            self.assertEqual(pb.JOBS['preview']['state'],'stale')
            self.assertEqual(pb.match_decider(q,'owner')(a,b),'separate')
            self.assertEqual(post('/compare/match-decision',dict(index=0,decision='confirm')).status_code,400)
            # A stale comparison in a different tab cannot bypass the decision.
            rows[:]=pb.compare([a],[b])
            result=post('/metadata/sync',dict(indices=[0]))
            self.assertIn('Skipped',result.json['results'][0])
            self.assertEqual(post('/preview',dict(indices=[0])).status_code,400)
            # Confirm from a still-matched review row replaces the saved decision.
            resp=post('/compare/match-decision',dict(index=0,decision='confirm'))
            self.assertEqual(resp.status_code,200,resp.json)
            self.assertFalse(resp.json['row']['identity_unconfirmed'])
            self.assertEqual(pb.match_decider(q,'owner')(a,b),'confirm')
            sync.assert_not_called()


@unittest.skipUnless(shutil.which('node'),'Node.js optional for frontend checks')
class MatchingUI(unittest.TestCase):
    def test_review_action_keeps_other_selected_movies(self):
        html=Path(__file__).with_name('index.html').read_text()
        review=html[html.index('async function reviewMovieMatch('):html.index('function filteredRows(')]
        state=html[html.index('function sourceCandidates('):html.index('function movieTitle(')]
        script="""
const assert=require('node:assert/strict');
const a={kind:'movie',title:'Charlie',files:[{}]},b={kind:'movie',title:'Willy',files:[{}]};
const flagged={a,b,status:'Possible incorrect match',identity_warning:'Filenames differ',identity_unconfirmed:true,source_candidates:[]};
let data={id:'p',rows:[flagged,{a,b}]},chosen=new Set([0,1]),filePicks=new Map([[0,new Set([0])],[1,new Set([0])]]);
let comparisonBusy=false,job=null,previewSignature=null,rowMetadataFeedback=null,draws=0;
const elements={filter:{value:'All'},rowMetadataStatus:{textContent:''}};
const $=id=>elements[id];function metadataActionBusy(){return false}function confirm(){return true}
function updateSwapState(){}function draw(){draws++}function serverName(side){return side}
const source={a,b:null,status:'Source only',source_candidates:[0]},dest={a:null,b,status:'Destination only'};
async function api(path,body){assert.equal(path,'/compare/match-decision');assert.deepEqual(body,{id:'p',index:0,decision:'separate'});return {index:0,row:source,appended:[dest]}}
"""+state+review+"""
(async()=>{
 assert.deepEqual(defaultFiles(flagged),[]);
 assert.equal(dateWatchedDiffers(flagged),false);
 assert.match(statusText(flagged),/Possible incorrect match/);
 await reviewMovieMatch(0,'separate');
 assert.deepEqual([...chosen],[1]);assert.equal(filePicks.has(0),false);
 assert.equal(data.rows[0],source);assert.equal(data.rows[2],dest);assert.equal(draws,1);
 assert.match(elements.rowMetadataStatus.textContent,/remember/);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        run=subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(run.returncode,0,run.stderr)
        draw=html[html.index('function draw(){'):html.index('const movieInfoCache=')]
        self.assertNotIn('const movieCell=',draw)
        self.assertIn('appendMovieTitle(title,m,i,side)',draw)
        self.assertIn("decisionButton('Not the same movie','separate')",draw)
        self.assertIn("decisionButton('Same movie','confirm')",draw)
        self.assertIn('c.disabled=!data?.id||!!r.identity_warning',draw)
