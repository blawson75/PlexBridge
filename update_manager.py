"""Fast-forward-only updates of a local PlexBridge Git installation."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

PROJECT_URLS = {
    'https://github.com/blawson75/plexbridge',
    'https://github.com/blawson75/plexbridge.git',
    'git@github.com:blawson75/plexbridge.git',
    'ssh://git@github.com/blawson75/plexbridge.git',
}
RUNTIME_DIR = '.plexbridge-runtime'
REVISION = re.compile(r'^[0-9a-f]{40}(?:[0-9a-f]{24})?$')


class UpdateError(Exception):
    pass


def trusted_origin(url):
    return url.rstrip('/').lower() in PROJECT_URLS


def requirements_hash(root):
    path = root / 'requirements.txt'
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def managed_python(root):
    """Use a previously installed isolated runtime only for matching requirements."""
    try:
        marker = json.loads((root / RUNTIME_DIR / 'active.json').read_text())
        digest=requirements_hash(root)
        python=marker.get('runtimes',{}).get(digest)
        if not python and marker.get('requirements')==digest:
            python=marker.get('python')
        if not python: return None
        relative = Path(python)
        if relative.is_absolute() or '..' in relative.parts:
            return None
        if len(relative.parts)!=5 or relative.parts[:2] != (RUNTIME_DIR, 'envs') or relative.parts[3:] not in (('bin','python'),('Scripts','python.exe')):
            return None
        path = root / relative
        if path.is_file() and os.access(path, os.X_OK):
            return path
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def use_managed_runtime(root):
    interpreter = managed_python(root)
    if interpreter and os.path.abspath(sys.executable) != str(interpreter.absolute()):
        os.execv(str(interpreter), [str(interpreter), str(root / 'app.py'), *sys.argv[1:]])


def running_revision(root):
    if not (root/'.git').exists(): return None
    try:
        result = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=root, capture_output=True,
                                text=True, timeout=5, check=True)
        sha = result.stdout.strip()
        return sha if REVISION.fullmatch(sha) else None
    except (OSError, subprocess.SubprocessError):
        return None


class GitUpdater:
    def __init__(self, root, python=None):
        self.root = Path(root).resolve()
        self.python = str(python or sys.executable)

    def git(self, *args, timeout=60, check=True):
        env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0')
        env.setdefault('GIT_SSH_COMMAND','ssh -o BatchMode=yes -o ConnectTimeout=15')
        # Do not run checkout/merge hooks as a side effect of a browser action.
        try:
            result = subprocess.run(
                ['git', '-c', 'core.hooksPath='+os.devnull, '-c', 'credential.interactive=never', *args],
                cwd=self.root, text=True, capture_output=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        except FileNotFoundError as exc:
            raise UpdateError('Git is not installed on the PlexBridge host.') from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UpdateError('Git could not finish the update operation. Check the host and GitHub connection.') from exc
        if check and result.returncode:
            # Git output can contain local paths or authentication material.
            raise UpdateError('Git could not complete '+args[0]+'. Check the repository and network on the host.')
        return result

    def clean(self):
        if self.git('status', '--porcelain=v1', '--untracked-files=normal').stdout.strip():
            raise UpdateError('Local files have changes. Commit or save them on the host before updating.')

    def check(self):
        if not (self.root/'.git').exists():
            raise UpdateError('Install PlexBridge from its own Git clone to use automatic updates.')
        top = self.git('rev-parse', '--show-toplevel').stdout.strip()
        if Path(top).resolve() != self.root:
            raise UpdateError('Install PlexBridge from its own Git clone to use automatic updates.')
        branch_result = self.git('symbolic-ref', '--quiet', '--short', 'HEAD', check=False)
        if branch_result.returncode:
            raise UpdateError('Check out a PlexBridge branch before updating.')
        branch = branch_result.stdout.strip()
        if not branch or branch.startswith('-'):
            raise UpdateError('The current Git branch is not supported.')
        origins = self.git('remote', 'get-url', '--all', 'origin').stdout.splitlines()
        if len(origins) != 1 or not trusted_origin(origins[0]):
            raise UpdateError('The origin remote must point to blawson75/PlexBridge on GitHub.')
        current = self.git('rev-parse', 'HEAD').stdout.strip()
        self.git('fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head', 'origin',
                 '+refs/heads/'+branch+':refs/plexbridge/update-candidate', timeout=90)
        latest = self.git('rev-parse', 'refs/plexbridge/update-candidate').stdout.strip()
        if not REVISION.fullmatch(current) or not REVISION.fullmatch(latest):
            raise UpdateError('Git returned an invalid revision.')
        if current == latest:
            return dict(branch=branch, current=current, latest=latest, available=False)
        if self.git('merge-base', '--is-ancestor', current, latest, check=False).returncode:
            raise UpdateError('The local branch is ahead of or has diverged from GitHub. Automatic updates never overwrite it.')
        self.clean()
        return dict(branch=branch, current=current, latest=latest, available=True)

    def command(self, args, cwd, timeout, error):
        env = dict(os.environ, PYTHONPATH='', PIP_NO_INPUT='1', PYTHONDONTWRITEBYTECODE='1')
        try:
            proc = subprocess.run([str(a) for a in args], cwd=cwd, env=env,
                                  capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UpdateError(error) from exc
        if proc.returncode:
            raise UpdateError(error)

    def install(self, candidate, progress):
        """Stage, validate and fast-forward exactly the checked commit; return interpreter."""
        progress('Checking GitHub again…')
        fresh = self.check()
        if not fresh['available'] or any(fresh[k] != candidate.get(k) for k in ('branch','current','latest')):
            raise UpdateError('GitHub or the local revision changed. Check for updates again.')
        old, target = fresh['current'], fresh['latest']
        self.clean()
        runtime = self.root / RUNTIME_DIR
        interpreter = Path(self.python)
        new_env = None
        marker_path = runtime / 'active.json'
        old_marker = None
        marker_written = False
        merged = False
        with tempfile.TemporaryDirectory(prefix='plexbridge-update-') as temp:
            stage = Path(temp) / 'source'
            self.git('worktree','add','--detach','--quiet',str(stage),target,timeout=90)
            try:
                if requirements_hash(stage) != requirements_hash(self.root):
                    progress('Installing dependencies in a separate environment…')
                    envs = runtime / 'envs'
                    envs.mkdir(parents=True, exist_ok=True, mode=0o700)
                    new_env = Path(tempfile.mkdtemp(prefix=target[:12]+'-', dir=envs))
                    self.command([self.python,'-m','venv',str(new_env)], stage, 120,
                                 'Could not create an isolated Python environment; the installed version was not changed.')
                    interpreter = new_env / ('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                    self.command([interpreter,'-m','pip','install','--disable-pip-version-check','-r','requirements.txt'],
                                 stage, 600, 'Dependency installation failed; the installed version was not changed.')
                    self.command([interpreter,'-m','pip','check'], stage, 60,
                                 'The new dependencies are inconsistent; the installed version was not changed.')
                progress('Testing the downloaded version…')
                self.command([interpreter,'-c',
                              "import app; r=app.app.test_client().get('/'); assert r.status_code==200; assert app.app.test_client().get('/update/status').status_code==200"],
                             stage, 90, 'The downloaded version failed its startup test; the installed version was not changed.')
                # Recheck after staging; never overwrite an edit made while testing.
                self.clean()
                if self.git('rev-parse','HEAD').stdout.strip()!=old or self.git('symbolic-ref','--short','HEAD').stdout.strip()!=fresh['branch']:
                    raise UpdateError('The local revision changed while testing. Check again.')
                progress('Installing the verified update…')
                if new_env:
                    runtime.mkdir(mode=0o700,exist_ok=True)
                    old_marker = marker_path.read_bytes() if marker_path.exists() else None
                    # Keep older requirement/runtime associations so a crash
                    # before the merge still boots the previous environment.
                    runtimes={}
                    if old_marker:
                        try:
                            existing=json.loads(old_marker)
                            runtimes=dict(existing.get('runtimes',{}))
                            if existing.get('requirements') and existing.get('python'):
                                runtimes[existing['requirements']]=existing['python']
                        except (ValueError,TypeError,AttributeError): pass
                    runtimes[requirements_hash(stage)]=str(interpreter.relative_to(self.root))
                    temp_marker = runtime / 'active.tmp'
                    temp_marker.write_text(json.dumps({'runtimes':runtimes}))
                    os.replace(temp_marker,marker_path)
                    marker_written=True
                self.git('merge','--ff-only','--no-edit','--no-overwrite-ignore',target,timeout=90)
                merged = True
                if self.git('rev-parse','HEAD').stdout.strip()!=target:
                    raise UpdateError('Git did not install the verified revision.')
                return str(interpreter)
            except Exception:
                # Only undo a change this operation actually made. A normal
                # failed merge leaves the running checkout and dependencies alone.
                if merged and self.git('rev-parse','HEAD').stdout.strip()==target:
                    self.git('reset','--keep',old)
                if marker_written:
                    if old_marker is None: marker_path.unlink(missing_ok=True)
                    else: marker_path.write_bytes(old_marker)
                if new_env: shutil.rmtree(new_env,ignore_errors=True)
                raise
            finally:
                try: self.git('worktree','remove','--force',str(stage),timeout=60)
                except UpdateError: pass
