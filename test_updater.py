"""Exercise the updater against real, temporary Git repositories."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import app as pb
import update_manager as updates

FIXTURE = """from flask import Flask
app=Flask(__name__)
@app.get('/')
def home(): return 'OK'
@app.get('/update/status')
def status(): return 'OK'
"""


@unittest.skipUnless(shutil.which('git'), 'Git required')
class GitUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.publisher = root/'publisher'
        self.publisher.mkdir()
        self.remote = root/'remote.git'
        self.local = root/'installed'
        self.git(self.publisher,'init','-b','develop/v0.2.0')
        self.git(self.publisher,'config','user.name','PlexBridge test')
        self.git(self.publisher,'config','user.email','test@example.invalid')
        (self.publisher/'app.py').write_text(FIXTURE)
        (self.publisher/'requirements.txt').write_text('Flask\n')
        (self.publisher/'.gitignore').write_text('.plexbridge-runtime/\n__pycache__/\n')
        self.git(self.publisher,'add','.')
        self.git(self.publisher,'commit','-m','baseline')
        self.git(root,'clone','--bare',str(self.publisher),str(self.remote))
        self.git(root,'clone',str(self.remote),str(self.local))
        self.git(self.local,'config','user.name','Local test')
        self.git(self.local,'config','user.email','test@example.invalid')
        self.original=self.git(self.local,'rev-parse','HEAD')
        patcher=patch.object(updates,'trusted_origin',side_effect=lambda url:url==str(self.remote))
        patcher.start();self.addCleanup(patcher.stop)
        self.updater=updates.GitUpdater(self.local)

    @staticmethod
    def git(cwd,*args):
        return subprocess.run(['git',*args],cwd=cwd,check=True,capture_output=True,text=True).stdout.strip()

    def publish(self,code=FIXTURE+'\n# New version\n',requirements=None):
        (self.publisher/'app.py').write_text(code)
        if requirements is not None: (self.publisher/'requirements.txt').write_text(requirements)
        self.git(self.publisher,'add','.')
        self.git(self.publisher,'commit','-m','update')
        self.git(self.publisher,'push',str(self.remote),'HEAD:refs/heads/develop/v0.2.0')
        return self.git(self.publisher,'rev-parse','HEAD')

    def test_current_and_verified_fast_forward(self):
        self.assertFalse(self.updater.check()['available'])
        latest=self.publish()
        candidate=self.updater.check()
        self.assertTrue(candidate['available'])
        self.assertEqual(candidate['branch'],'develop/v0.2.0')
        self.assertEqual(candidate['latest'],latest)
        phases=[]
        interpreter=self.updater.install(candidate,phases.append)
        self.assertEqual(interpreter,sys.executable)
        self.assertEqual(self.git(self.local,'rev-parse','HEAD'),latest)
        self.assertFalse(self.updater.check()['available'])
        self.assertIn('Testing the downloaded version…',phases)
        self.assertEqual(self.git(self.local,'status','--porcelain'),'')
        self.assertEqual(self.git(self.local,'worktree','list','--porcelain').count('worktree '),1)

    def test_local_changes_are_never_overwritten(self):
        self.publish()
        (self.local/'app.py').write_text('# My local changes')
        with self.assertRaisesRegex(updates.UpdateError,'Local files have changes'):
            self.updater.check()
        self.assertEqual((self.local/'app.py').read_text(),'# My local changes')
        self.assertEqual(self.git(self.local,'rev-parse','HEAD'),self.original)

    def test_untracked_files_are_preserved(self):
        self.publish()
        (self.local/'notes.txt').write_text('local notes')
        with self.assertRaisesRegex(updates.UpdateError,'Local files have changes'):
            self.updater.check()
        self.assertTrue((self.local/'notes.txt').exists())

    def test_divergence_and_wrong_origin_refused(self):
        self.publish()
        (self.local/'app.py').write_text(FIXTURE+'\n# local commit\n')
        self.git(self.local,'commit','-am','local')
        with self.assertRaisesRegex(updates.UpdateError,'diverged'):
            self.updater.check()
        self.git(self.local,'remote','set-url','origin','https://example.invalid/not-plexbridge.git')
        with self.assertRaisesRegex(updates.UpdateError,'origin remote'):
            self.updater.check()

    def test_invalid_update_keeps_old_tree_and_runtime(self):
        self.publish('raise RuntimeError("broken startup")\n')
        candidate=self.updater.check()
        with self.assertRaisesRegex(updates.UpdateError,'failed its startup test'):
            self.updater.install(candidate,lambda phase:None)
        self.assertEqual(self.git(self.local,'rev-parse','HEAD'),self.original)
        self.assertEqual((self.local/'app.py').read_text(),FIXTURE)
        self.assertEqual(self.git(self.local,'status','--porcelain'),'')
        self.assertEqual(self.git(self.local,'worktree','list','--porcelain').count('worktree '),1)

    def test_candidate_changed_after_check(self):
        self.publish()
        checked=self.updater.check()
        self.publish(FIXTURE+'\n# newer update\n')
        with self.assertRaisesRegex(updates.UpdateError,'changed'):
            self.updater.install(checked,lambda phase:None)
        self.assertEqual(self.git(self.local,'rev-parse','HEAD'),self.original)

    def test_dependency_install_failure_preserves_checkout(self):
        self.publish(requirements='Flask\nnot-a-real-dependency\n')
        checked=self.updater.check()
        with patch.object(self.updater,'command',side_effect=updates.UpdateError('dependency failure')):
            with self.assertRaisesRegex(updates.UpdateError,'dependency failure'):
                self.updater.install(checked,lambda phase:None)
        self.assertEqual(self.git(self.local,'rev-parse','HEAD'),self.original)
        self.assertEqual((self.local/'requirements.txt').read_text(),'Flask\n')
        self.assertFalse((self.local/updates.RUNTIME_DIR/'active.json').exists())

    def test_dependency_update_uses_isolated_runtime(self):
        # A stdlib-only fixture makes this an actual offline venv/pip test.
        code="""class Response:
    status_code=200
class Client:
    def get(self,path): return Response()
class App:
    def test_client(self): return Client()
app=App()
"""
        latest=self.publish(code,requirements='# No dependencies in this test fixture\n')
        with patch.dict('os.environ',{'PIP_NO_INDEX':'1'}):
            interpreter=Path(self.updater.install(self.updater.check(),lambda phase:None))
        self.assertEqual(self.git(self.local,'rev-parse','HEAD'),latest)
        self.assertTrue(interpreter.is_file())
        self.assertEqual(updates.managed_python(self.local),interpreter)
        with patch.object(updates.os,'execv') as restart:
            updates.use_managed_runtime(self.local)
            restart.assert_called_once()
            self.assertEqual(restart.call_args.args[0],str(interpreter))
        self.assertNotEqual(str(interpreter),sys.executable)


class UpdateRouteTests(unittest.TestCase):
    def setUp(self):
        self.client=pb.app.test_client()
        self.assertEqual(self.client.get('/').status_code,200)
        with self.client.session_transaction() as sess: self.csrf=sess['csrf']
        self.headers={'X-CSRF':self.csrf}
        self.candidate={'current':pb.UPDATE_REVISION,'latest':'a'*40,'branch':'develop/v0.2.0'}

    def test_local_only_and_csrf(self):
        self.assertEqual(self.client.get('/update/status').status_code,200)
        self.assertEqual(self.client.get('/update/status',headers={'Host':'example.invalid'}).status_code,403)
        self.assertEqual(self.client.get('/update/status',environ_overrides={'REMOTE_ADDR':'192.168.1.1'}).status_code,403)
        self.assertNotEqual(self.client.post('/update/install',json=self.candidate).status_code,202)
        self.assertEqual(self.client.post('/update/check',headers={**self.headers,'Origin':'https://example.invalid'},json={}).status_code,403)

    def test_refuse_install_during_active_operations(self):
        with patch.object(pb,'UPDATE_RESTART',lambda path:None),patch.dict(pb.JOBS,{'t':{'state':'running'}}):
            res=self.client.post('/update/install',headers=self.headers,json=self.candidate)
            self.assertEqual(res.status_code,409)
        with patch.object(pb,'UPDATE_RESTART',lambda path:None),patch.dict(pb.COMPARISONS,{('a','b'):True}):
            self.assertEqual(self.client.post('/update/install',headers=self.headers,json=self.candidate).status_code,409)
        with patch.object(pb,'UPDATE_RESTART',lambda path:None),patch.object(pb,'UPDATE_ACTIVE_REQUESTS',1):
            self.assertEqual(self.client.post('/update/install',headers=self.headers,json=self.candidate).status_code,409)

    def test_install_gate_blocks_new_operations(self):
        with patch.object(pb,'UPDATE_BUSY',True):
            self.assertEqual(self.client.get('/discover').status_code,503)
            self.assertEqual(self.client.get('/update/status').status_code,200)

    def test_unsupported_launch_mode(self):
        with patch.object(pb,'UPDATE_RESTART',None):
            self.assertEqual(self.client.post('/update/check',headers=self.headers,json={}).status_code,409)

    def test_running_revision_not_disk_revision(self):
        result=dict(current='b'*40,latest='b'*40,available=False)
        with patch.object(pb,'UPDATE_RESTART',lambda path:None),patch.object(updates.GitUpdater,'check',return_value=result):
            self.assertEqual(self.client.post('/update/check',headers=self.headers,json={}).status_code,409)


if __name__=='__main__': unittest.main()
