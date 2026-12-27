"""On-demand movie details and live single-row metadata sync regressions."""
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

import app as pb
import comparison_store as store

def raw_movie(key=1, imdb='tt0123456', **attrs):
    values=dict(type='movie',ratingKey=str(key),title='Example',year='2000',
                originallyAvailableAt='2000-06-01',contentRating='PG-13',
                summary=' A fictional story with two heroes. ',
                thumb=f'/library/metadata/{key}/thumb/123',
                rating='8.4',ratingImage='rottentomatoes://image.rating.ripe',
                audienceRating='7.5',audienceRatingImage='imdb://image.rating')
    values.update(attrs)
    raw=ET.Element('Video',values)
    ET.SubElement(raw,'Guid',id='imdb://'+imdb)
    for genre in ('Action','Adventure','Action',' ',' Comedy '): ET.SubElement(raw,'Genre',tag=genre)
    ET.SubElement(raw,'Genre')
    for i in range(7): ET.SubElement(raw,'Role',tag=f'Actor {i}',role=f'Character {i}')
    return raw

class MovieInfoTests(unittest.TestCase):
    def test_fields_and_sources(self):
        data=pb.movie_info_fields(raw_movie())
        self.assertEqual(data['imdb_id'],'tt0123456')
        self.assertEqual(data['release_date'],'2000-06-01')
        self.assertEqual(data['content_rating'],'PG-13')
        self.assertEqual(data['genres'],['Action','Adventure','Comedy'])
        self.assertEqual(data['synopsis'],'A fictional story with two heroes.')
        self.assertIsNone(pb.movie_info_fields(raw_movie(summary='   '))['synopsis'])
        self.assertEqual(data['ratings'],[
            dict(source='Rotten Tomatoes',kind='Critic',score='84%'),
            dict(source='IMDb',kind='Viewer',score='7.5/10')])
        self.assertEqual(len(data['cast']),5)
        self.assertEqual(data['cast'][0],dict(name='Actor 0',character='Character 0'))
        empty=pb.movie_info_fields(ET.Element('Video',rating='NaN',audienceRating='11',originallyAvailableAt='unknown',guid='com.plexapp.agents.imdb://tt7654321?lang=en'))
        self.assertEqual(empty['imdb_id'],'tt7654321')
        self.assertEqual(empty['ratings'],[])
        self.assertEqual(empty['genres'],[])
        self.assertIsNone(empty['synopsis'])
        self.assertIsNone(empty['release_date'])
        self.assertEqual(pb.movie_info_fields(raw_movie(ratingImage='imdb://image.rating',audienceRatingImage='themoviedb://image.rating'))['ratings'][0]['kind'],'Viewer')
        self.assertIsNone(pb.imdb_title_id(['imdb://tt1234567/invalid']))
    def test_poster_is_bounded_and_private(self):
        p=SimpleNamespace(url=Mock(return_value='http://plex/photo/:/transcode'),_token='secret')
        response=Mock(status_code=200,headers={'Content-Type':'image/jpeg'})
        response.__enter__=Mock(return_value=response); response.__exit__=Mock(return_value=False)
        response.iter_content.return_value=[b'jpeg bytes']
        with patch.object(pb.requests,'get',return_value=response) as get:
            self.assertEqual(pb.movie_poster(p,raw_movie(),1),'data:image/jpeg;base64,anBlZyBieXRlcw==')
            self.assertFalse(get.call_args.kwargs['allow_redirects'])
            self.assertEqual(get.call_args.kwargs['params']['width'],180)
            self.assertEqual(get.call_args.kwargs['headers']['X-Plex-Token'],'secret')
            p.url.assert_called_with('/photo/:/transcode',includeToken=False)
            get.reset_mock()
            self.assertIsNone(pb.movie_poster(p,raw_movie(thumb='https://evil.invalid/image'),1))
            self.assertIsNone(pb.movie_poster(p,raw_movie(key=2),1))
            get.assert_not_called()
            response.iter_content.return_value=[b'x'*(1024*1024+1)]
            self.assertIsNone(pb.movie_poster(p,raw_movie(),1))
            response.status_code=302
            self.assertIsNone(pb.movie_poster(p,raw_movie(),1))

    def test_info_only_for_live_owned_movie_and_correct_section(self):
        raw=raw_movie()
        item=SimpleNamespace(_data=raw,ratingKey=1,librarySectionID=7)
        p=SimpleNamespace(machineIdentifier='A',library=SimpleNamespace(section=lambda name:SimpleNamespace(type='movie',key=7)),
                          fetchItem=Mock(return_value=item))
        owner='movie-owner'
        servers=dict(a=dict(owner=owner,connection=p),b=dict(owner=owner,connection=p))
        rows=[dict(a=dict(key='1',kind='movie',ids=['imdb://tt0123456'],title='Example',year=2000),b=None)]
        with patch.dict(pb.SERVERS,servers,clear=True),patch.dict(pb.PLANS,{'plan':(dict(a='a',b='b',al='Movies',bl='Movies'),rows)},clear=True),patch.object(pb.LOGIN,'owns_session',return_value=True),patch.object(pb.LOGIN,'verify',return_value=True),patch.object(pb,'movie_poster',return_value=None) as poster:
            c=pb.app.test_client()
            with c.session_transaction() as sess: sess.update(owner=owner,csrf='test')
            result=c.get('/movie-info/plan/0/a')
            self.assertEqual(result.status_code,200,result.json)
            self.assertEqual(result.json['imdb_id'],'tt0123456')
            self.assertEqual(result.headers['Cache-Control'],'private, no-store')
            p.fetchItem.assert_called_once_with(1,params={'includeGuids':1})
            self.assertEqual(c.get('/movie-info/plan/0/b').status_code,404)
            self.assertEqual(c.get('/movie-info/plan/4/a').status_code,404)
            self.assertEqual(c.get('/movie-info/plan/0/x').status_code,404)
            item.librarySectionID=8
            self.assertEqual(c.get('/movie-info/plan/0/a').status_code,409)
            item.librarySectionID=7;item._data=raw_movie(imdb='tt9876543')
            self.assertEqual(c.get('/movie-info/plan/0/a').status_code,409)
            with c.session_transaction() as sess: sess['owner']='other'
            self.assertEqual(c.get('/movie-info/plan/0/a').status_code,403)
            poster.assert_called_once()
    def test_single_row_post_verifies_destination_without_touching_other_movies(self):
        owner='sync-owner'
        state={'added':200,'watched':False,'edits':[]}
        section=SimpleNamespace(type='movie',key=7)
        def record(key,added,watched,server):
            raw=raw_movie(key,addedAt=str(added),viewCount=str(int(watched)))
            return SimpleNamespace(ratingKey=key,librarySectionID=7,title='Example',year=2000,
                media=[],addedAt=datetime.fromtimestamp(added),viewCount=int(watched),_data=raw,
                _server=server,guids=[SimpleNamespace(id='imdb://tt0123456')])
        def source_fetch(key):
            self.assertEqual(key,1)
            return record(key,100,True,sp)
        def target_fetch(key):
            self.assertEqual(key,2)
            m=record(key,state['added'],state['watched'],dp)
            def edit(value,locked):
                self.assertTrue(locked);state['added']=value;state['edits'].append('added')
            def watch():
                state['watched']=True;state['edits'].append('watched')
            m.editAddedAt=edit;m.markWatched=watch
            return m
        sp=SimpleNamespace(machineIdentifier='A',library=SimpleNamespace(section=lambda name:section),fetchItem=source_fetch)
        dp=SimpleNamespace(machineIdentifier='B',library=SimpleNamespace(section=lambda name:section),fetchItem=target_fetch)
        servers=dict(a=dict(owner=owner,connection=sp),b=dict(owner=owner,connection=dp))
        a=pb.inventory(servers['a'],'Movies',section,items=[source_fetch(1)],database_only=True)[0]
        b=pb.inventory(servers['b'],'Movies',section,items=[target_fetch(2)],database_only=True)[0]
        row=pb.compare([a],[b])[0]
        self.assertEqual(row['status'],'Metadata differs')
        other=dict(row,a=dict(a,key='3'),b=dict(b,key='4'))
        rows=[row,other]
        q=dict(a='a',b='b',al='Movies',bl='Movies')
        with patch.dict(pb.SERVERS,servers,clear=True),patch.dict(pb.PLANS,{'plan':(q,rows)},clear=True),patch.object(pb.LOGIN,'owns_session',return_value=True),patch.object(pb.LOGIN,'verify',return_value=True),patch.object(pb,'invalidate_movie_cache') as invalidate,patch.object(pb,'update_saved_comparison'),patch.object(pb,'copy_verified',side_effect=AssertionError('No file copy allowed')):
            c=pb.app.test_client()
            with c.session_transaction() as sess: sess.update(owner=owner,csrf='test')
            result=c.post('/metadata/sync',json={'id':'plan','indices':[0]},headers={'X-CSRF':'test'})
            self.assertEqual(result.status_code,200,result.json)
            self.assertEqual(result.json['results'],['Example: Date added and watched status verified'])
            self.assertEqual(state['edits'],['added','watched'])
            self.assertEqual((state['added'],state['watched']),(100,True))
            self.assertEqual(result.json['updates'][0]['row']['b']['added'],a['added'])
            self.assertEqual(rows[0]['status'],'Probable match')
            self.assertIs(rows[1],other)
            invalidate.assert_called_once_with(owner,['1','2'])

    def test_metadata_only_update_keeps_file_verification(self):
        f=dict(part_id='1',plex_path='/movies/Example.mp4',size=100,sha256='hash',path='/mnt/Example.mp4')
        a=dict(kind='movie',key='1',title='Example',edition='',ids=['imdb://tt0123456'],year=2000,files=[f],collections=[],summary='',added='old',watched=True)
        b=dict(a,key='2',added='new',watched=False)
        row=dict(a=a,b=b,status='Metadata differs',media_verified=True,source_candidates=[],identity_unconfirmed=False)
        live_f={k:v for k,v in f.items() if k!='sha256'}
        result=pb.metadata_updated_row(row,dict(a,files=[live_f]),dict(b,files=[live_f],added='old',watched=True),{})
        self.assertEqual(result['status'],'Identical')
        self.assertTrue(result['media_verified'])
        self.assertEqual(result['a']['files'][0]['sha256'],'hash')
        self.assertEqual(result['source_candidates'],[])
    def test_targeted_cache_invalidation(self):
        with tempfile.TemporaryDirectory() as d,patch.dict('os.environ',{'PLEXBRIDGE_STATE_DIR':d}):
            import time
            store.save_cache('account','library',[(k,'fingerprint',time.time(),{'key':k}) for k in ['1','2','3']])
            store.invalidate_cache('account',['1','3'])
            self.assertEqual(set(store.load_cache('account','library')),{'2'})

@unittest.skipUnless(shutil.which('node'),'Node.js is optional for frontend regressions')
class MovieUITests(unittest.TestCase):
    def test_row_sync_preserves_selection_and_popup_fetches_on_demand(self):
        html=Path(__file__).with_name('index.html').read_text()
        sync=html[html.index('function canSyncRowMetadata('):html.index('function filteredRows(')]
        popup=html[html.index('const movieInfoCache='):html.index('let mediaBase=null')]
        script="""
const assert=require('node:assert/strict');
const elements=new Map();
const $=id=>{if(!elements.has(id))elements.set(id,{open:false,hidden:false,textContent:'',
 addEventListener(){},showModal(){this.open=true},close(){this.open=false},
 removeAttribute(){},children:[],replaceChildren(){this.children=[]},append(...nodes){this.children.push(...nodes)},classList:{toggle(){}}});return elements.get(id)};
const document={createElement(){return {setAttribute(){}}},createTextNode(s){return s}};
const f=(id)=>({part_id:id,plex_path:'/movies/'+id});
const a={kind:'movie',key:'1',title:'Example',year:2000,files:[f('1'),f('2')],added:'old',watched:true};
const r={a,b:{...a,key:'2',added:'new',watched:false},status:'Metadata differs'};
let data={id:'plan',rows:[r,r]},chosen=new Set([0,1]),filePicks=new Map([[0,new Set([1])],[1,new Set([0])]]);
let comparisonBusy=false,job=null,previewSignature=null,requests=[],draws=0,reply,rowMetadataFeedback=null;
function metadataActionBusy(){return comparisonBusy||!data.id}
function dateWatchedDiffers(r){return !!(r.a?.kind==='movie'&&r.b&&!r.identity_unconfirmed&&(r.a.added!==r.b.added||r.a.watched!==r.b.watched))}
function updateSwapState(){}
function draw(){draws++}
function movieTitle(r){return (r.a||r.b).title}
function serverName(){return 'Plex'}
function cancelPreview(){throw Error('unexpected preview cancellation')}
async function api(path,body){requests.push({path,body});return reply;}
""" + sync + popup + """
(async()=>{
 assert.equal(canSyncRowMetadata(r),true);
 assert.equal(canSyncRowMetadata({...r,status:'Ambiguous'}),false);
 assert.equal(canSyncRowMetadata({...r,b:null}),false);
 assert.equal(canSyncRowMetadata({...r,identity_unconfirmed:true}),false);
 reply={updates:[{index:0,row:{...r,a:{...a,files:[f('2'),f('1')]},b:{...a}}}],results:['Example: Date added and watched status verified']};
 await syncRowMetadata(0);
 assert.deepEqual(requests[0],{path:'/metadata/sync',body:{id:'plan',indices:[0]}});
 assert.deepEqual([...chosen],[0,1]);assert.deepEqual([...filePicks.get(0)],[0]);assert.deepEqual([...filePicks.get(1)],[0]);
 assert.equal(canSyncRowMetadata(data.rows[0]),false);
 assert.match($('rowMetadataStatus').textContent,/verified/);
 assert.equal(comparisonBusy,false);assert.equal(draws,1);
 assert.equal(requests.length,1);
 reply={release_date:'2000-06-01',content_rating:'PG-13',genres:['Action','Adventure'],synopsis:'A fictional <story>.',ratings:[],cast:[],imdb_id:'tt0123456',poster:null};
 await openMovieInfo(0,'a');
 assert.equal(requests[1].path,'/movie-info/plan/0/a');
 assert.equal($('movieInfoIMDb').href,'https://www.imdb.com/title/tt0123456/');
 const genreField=()=>$('movieInfoDetails').children[$('movieInfoDetails').children.findIndex(n=>n.textContent==='Genre')+1].textContent;
 assert.equal(genreField(),'Action, Adventure');
 assert.equal($('movieInfoSynopsis').textContent,'A fictional <story>.');
 await openMovieInfo(0,'a');assert.equal(requests.length,2);
 clearMovieInfo();reply={...reply,genres:[],synopsis:null};await openMovieInfo(0,'a');assert.equal(requests.length,3);
 assert.equal(genreField(),'Unavailable');
 assert.equal($('movieInfoSynopsis').textContent,'Synopsis unavailable.');
 assert.deepEqual([...chosen],[0,1]);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result=subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

if __name__=='__main__': unittest.main()
