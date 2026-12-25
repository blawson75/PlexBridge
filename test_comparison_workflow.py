"""Regression tests for background comparison, SQLite caching and metadata retries."""
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

import app as pb
import comparison_store as store

def movie(key, title='Example', watched=False, added=100, updated=123):
    raw=ET.Element('Video',ratingKey=str(key),title=title,addedAt=str(added),updatedAt=str(updated),viewCount=str(int(watched)))
    from datetime import datetime
    return SimpleNamespace(ratingKey=key,title=title,media=[],addedAt=datetime.fromtimestamp(added),
        viewCount=int(watched),_data=raw,_autoReload=True,year=2000,guids=[SimpleNamespace(id='imdb://1')])

class Section:
    type='movie';key=1;locations=['/movies']
    def __init__(self,items): self.items=items;self.calls=[]
    def all(self,**kwargs): return self.items
    def fetchItems(self,keys,**kwargs):
        self.calls.append(keys)
        return [movie(m.ratingKey,m.title,bool(m.viewCount),int(m.addedAt.timestamp()),int(m._data.get('updatedAt'))) for m in self.items if m.ratingKey in keys]

class Workflow(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env=patch.dict(os.environ,{'PLEXBRIDGE_STATE_DIR':self.temp.name})
        env.start();self.addCleanup(env.stop)
    def test_incremental_cache_refreshes_changed_and_removed_movies(self):
        section=Section([movie(1),movie(2)])
        args=(dict(root=None),'Movies',section)
        opts=dict(database_only=True,batch_details=True,cache_scope=('account','server/library'))
        self.assertEqual(len(pb.inventory(*args,**opts)),2)
        self.assertEqual(section.calls,[[1,2]])
        self.assertEqual(len(pb.inventory(*args,**opts)),2)
        self.assertEqual(section.calls,[[1,2]])
        # Watched state changes even if updatedAt did not.
        section.items=[movie(1,watched=True)]
        rows=pb.inventory(*args,**opts)
        self.assertEqual(section.calls,[[1,2],[1]])
        self.assertEqual(len(rows),1);self.assertTrue(rows[0]['watched'])
        self.assertEqual(set(store.load_cache('account','server/library')),{'1'})
        pb.inventory(*args,**opts,refresh_cache=True)
        self.assertEqual(section.calls[-1],[1])
        self.assertEqual(store.load_cache('other','server/library'),{})
        store.invalidate_cache('account')
        self.assertEqual(store.load_cache('account','server/library'),{})
    def test_cache_rejects_missing_change_marker_and_preserves_age(self):
        m=movie(1); del m._data.attrib['updatedAt']
        self.assertIsNone(store.fingerprint(m))
        old=time.time()-store.CACHE_TTL-1
        store.save_cache('account','scope',[('1','fingerprint',old,{'key':'1'})])
        self.assertEqual(store.load_cache('account','scope'),{})
    def test_snapshot_account_isolation_and_retention(self):
        store.save_snapshot('first',{'result':{'id':None},'machines':['A','B']})
        self.assertEqual(store.load_snapshot('first')['machines'],['A','B'])
        self.assertIsNone(store.load_snapshot('second'))
        with store.database() as db: db.execute('UPDATE snapshot SET updated=0')
        self.assertIsNone(store.load_snapshot('first'))
    def test_metadata_retries_and_verifies_fresh_records(self):
        state={'added':200,'watched':True,'edits':0,'watch_edits':0}
        def fetch(key):
            m=movie(key,watched=state['watched'],added=state['added'])
            m._server=server
            def edit(value,locked):
                self.assertTrue(locked);state['edits']+=1
                if state['edits']>=2:state['added']=value
            def unwatch():
                state['watch_edits']+=1;state['watched']=False
            m.editAddedAt=edit;m.markUnwatched=unwatch
            return m
        server=SimpleNamespace(fetchItem=fetch)
        with patch.object(pb.time,'sleep'):
            self.assertEqual(pb.sync_movie_metadata(movie(1,added=100),fetch(2)),[])
        self.assertEqual((state['added'],state['watched'],state['edits'],state['watch_edits']),(100,False,2,1))
    def test_metadata_server_ignores_date_edit_is_failure(self):
        target=movie(2,added=200)
        target.editAddedAt=lambda *a,**k:None
        target._server=SimpleNamespace(fetchItem=lambda key:target)
        with patch.object(pb.time,'sleep'):
            errors=pb.sync_movie_metadata(movie(1,added=100),target)
        self.assertIn('Date added not preserved',errors[0])
    def test_background_comparison_survives_idle_and_recovers(self):
        owner='tester';other='other'
        sa=Section([movie(1)]);sb=Section([movie(2,added=200)])
        pb.SERVERS.update(a={'owner':owner,'root':None,'connection':SimpleNamespace(machineIdentifier='A',library=SimpleNamespace(section=lambda n:sa))},
                          b={'owner':owner,'root':None,'connection':SimpleNamespace(machineIdentifier='B',library=SimpleNamespace(section=lambda n:sb))})
        pb.LOGIN.accounts['test']=(owner,SimpleNamespace(id=42,username='Tester'))
        pb.LOGIN.accounts['other']=(other,SimpleNamespace(id=43,username='Other'))
        self.addCleanup(lambda: pb.LOGIN.accounts.clear())
        self.addCleanup(lambda: pb.SERVERS.clear())
        self.addCleanup(lambda: pb.COMPARE_JOBS.clear())
        self.addCleanup(lambda: pb.COMPARISONS.clear())
        self.addCleanup(lambda: pb.PLANS.clear())
        self.addCleanup(lambda: pb.LAST_ACTIVE.clear())
        started=threading.Event();release=threading.Event()
        original=pb.inventory
        def delayed(*args,**kwargs):
            started.set()
            if not release.wait(5): raise RuntimeError('Test timed out')
            return original(*args,**kwargs)
        self.addCleanup(release.set)
        with patch.object(pb.LOGIN,'verify',return_value=True),patch.object(pb,'inventory',side_effect=delayed):
            c=pb.app.test_client()
            with c.session_transaction() as sess: sess.update(owner=owner,csrf='test')
            q=dict(a='a',b='b',al='Movies',bl='Movies',exact=False)
            response=c.post('/compare/start',json=q,headers={'X-CSRF':'test'})
            self.assertEqual(response.status_code,200)
            token=response.json['token']
            self.assertTrue(started.wait(3))
            pb.LAST_ACTIVE[owner]=time.monotonic()-100000
            self.assertFalse(pb.expired(owner))
            self.assertEqual(c.get('/compare/status/'+token).json['state'],'running')
            self.assertEqual(c.get('/compare/recover').json['token'],token)
            self.assertEqual(c.post('/logout',json={},headers={'X-CSRF':'test'}).status_code,409)
            other_client=pb.app.test_client()
            with other_client.session_transaction() as sess:sess.update(owner=other,csrf='other')
            self.assertEqual(other_client.get('/compare/status/'+token).status_code,404)
            release.set()
            for _ in range(200):
                status=c.get('/compare/status/'+token).json
                if status['state']!='running':break
                time.sleep(.025)
            self.assertEqual(status['state'],'completed',status)
            self.assertEqual(status['result']['rows'][0]['status'],'Metadata differs')
            self.assertFalse(pb.running_comparison(owner))
            self.assertEqual(store.load_snapshot('42')['result']['id'],None)
            self.assertIsNone(store.load_snapshot('43'))
            # A completed status must not return an executable plan ID once
            # the corresponding plan is gone. Fall back to the saved snapshot.
            plan=status['result']['id']
            pb.PLANS.pop(plan)
            self.assertEqual(c.get('/compare/status/'+token).status_code,404)
            recovered=c.get('/compare/recover').json
            self.assertFalse(recovered['live']);self.assertIsNone(recovered['result']['id'])
            # After a session reset the same authenticated account can recover
            # the read-only snapshot, not the old executable plan.
            pb.COMPARE_JOBS.pop(owner)
            recovered=c.get('/compare/recover').json
            self.assertFalse(recovered['live']);self.assertIsNone(recovered['result']['id'])
            self.assertFalse(other_client.get('/compare/recover').json.get('result'))
            # Fresh registrations after a restart can safely rebuild a plan
            # using the ordinary Plex inventory and existing metadata cache.
            before_calls=(len(sa.calls),len(sb.calls))
            restart=c.post('/compare/start',json=q,headers={'X-CSRF':'test'})
            self.assertEqual(restart.status_code,200)
            for _ in range(200):
                fresh=c.get('/compare/status/'+restart.json['token']).json
                if fresh['state']!='running':break
                time.sleep(.025)
            self.assertEqual(fresh['state'],'completed',fresh)
            self.assertNotEqual(fresh['result']['id'],plan)
            self.assertIn(fresh['result']['id'],pb.PLANS)
            self.assertEqual((len(sa.calls),len(sb.calls)),before_calls)

if __name__=='__main__': unittest.main()
