"""Session-scoped SMB destination access. No mounts or elevated privileges."""
import hashlib
import errno
import ntpath
import re
import secrets
import stat

def storage_error(exc, stage='connect', side='b'):
    """Return safe actionable diagnostics; never expose raw exception text or credentials."""
    status=getattr(exc,'status',None)
    try: status=int(status)
    except (TypeError,ValueError): status=None
    name=type(exc).__name__.lower()
    if status in (0xC000006D,0xC000006A,0xC0000064,0xC0000072,0xC0000234,0xC0000071) or any(x in name for x in ('logonfailure','wrongpassword','accountdisabled','accountlocked','passwordexpired','noauth')):
        return 'Storage sign-in rejected. Check the NAS/computer username, password and account status; Plex credentials may be different.'
    if isinstance(exc,PermissionError) or status in (0xC0000022,0xC0000061,0xC00000A2,0xC0000043,0xC0000121) or 'accessdenied' in name or 'privilegenotheld' in name:
        if stage=='rename': need='permission to rename its own temporary files (including delete rights on those files and create rights in the parent folder)'
        elif stage=='delete': need='permission to delete its own temporary files'
        elif stage=='mkdir': need='permission to create subfolders'
        elif stage=='write': need='permission to create and write files'
        else: need='permission to connect to the share, list folders and read files'
        extra=' The destination account also needs create, write, rename and temporary-file delete permissions.' if side=='b' else ' Source access only needs read and list permissions.'
        return 'Storage access denied: grant the storage account or its authorized group '+need+'. Check both share permissions and filesystem permissions, including inherited permissions on subfolders.'+extra+' Do not grant Everyone write access.'
    if isinstance(exc,FileNotFoundError) or status in (0xC0000034,0xC000003A,0xC00000CC) or 'badnetworkname' in name:
        return 'Shared folder or file not found. Check the share name, folder within the share and the selected Plex library.'
    if isinstance(exc,(TimeoutError,ConnectionError)) or 'timeout' in name:
        return 'Cannot reach the storage server. Check its network address, SMB service and firewall (TCP 445).'
    if isinstance(exc,ValueError): return 'Storage verification failed. Check the selected folder and library mapping.'
    return 'SMB operation failed. Check the server address, credentials, SMB signing support and share configuration. A permission problem could not be confirmed.'

def test_login(host, username, password, side='b'):
    """Authenticate an SMB session without opening a share."""
    import smbclient
    cache={}
    try:
        smbclient.register_session(host,username=username or None,password=password or None,
                                   connection_cache=cache,connection_timeout=10,require_signing=True)
        return {'state':'accepted','message':'SMB session established. Share and folder permissions have not been verified.'}
    except Exception as exc:
        message=storage_error(exc,'connect',side)
        state='rejected' if message.startswith('Storage sign-in rejected') else 'unverified'
        return {'state':state,'message':message}
    finally:
        try: smbclient.reset_connection_cache(connection_cache=cache)
        except Exception: pass

def relative_path(path, prefix):
    path=str(path).replace('\\','/')
    prefix=str(prefix).replace('\\','/').rstrip('/')+'/'
    if not path.startswith(prefix): raise ValueError('Media path outside library location')
    parts=path[len(prefix):].split('/')
    if not parts or any(not p or p in ('.','..') or ':' in p or '\x00' in p or p.endswith((' ',' .')) or p.endswith('.') for p in parts):
        raise ValueError('Invalid SMB media path')
    return parts

def discover_mappings(host, prefix, samples, username, password, diagnostics=None, side='b', stages=None):
    """Try bounded library-path suffixes; verify every candidate against known files."""
    import smbclient
    import time
    if not samples: return []
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,252}',host): return []
    parts=[p for p in prefix.replace('\\','/').strip('/').split('/')
           if p and p not in ('.','..') and not any(c in p for c in '\\/:*?"<>|\x00') and not p.endswith((' ','.'))]
    # The share name may be any directory component (e.g. volume1/Movies).
    # Plex paths alone cannot expose arbitrary SMB aliases.
    paths=[(parts[i],'/'.join(parts[i+1:])) for i in range(len(parts)-1,max(-1,len(parts)-9),-1)]
    cache={}
    found=[]
    deadline=time.monotonic()+25
    try:
        smbclient.register_session(host,username=username or None,password=password or None,
                                   connection_cache=cache,connection_timeout=5,require_signing=True)
        if stages is not None: stages['login']='accepted'
        for share,folder in paths:
            if time.monotonic()>deadline: break
            root='\\\\'+host+'\\'+share+('\\'+folder.replace('/','\\') if folder else '')
            try:
                smbclient.listdir(root,connection_cache=cache)
                if stages is not None: stages['share']='accessible'
                if all(smbclient.stat(ntpath.join(root,*relative_path(f['plex_path'],prefix)),
                                      connection_cache=cache).st_size==f['size'] for f in samples):
                    found.append({'host':host,'share':share,'folder':folder})
            except Exception as exc:
                if diagnostics is not None: diagnostics.append(storage_error(exc,'read',side))
                continue
    except Exception as exc:
        message=storage_error(exc,'connect',side)
        if stages is not None: stages['login']='rejected' if message.startswith('Storage sign-in rejected') else 'unverified'
        if diagnostics is not None: diagnostics.append(message)
    finally:
        try: smbclient.reset_connection_cache(connection_cache=cache)
        except Exception: pass
    return found

class Destination:
    def __init__(self, host, share, folder, username, password, side='b'):
        import smbclient
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,252}',host): raise ValueError('Enter a destination SMB hostname or IPv4 address')
        parts=[share]+(folder.replace('\\','/').strip('/').split('/') if folder.strip('/\\') else [])
        if any(not p or p in ('.','..') or any(c in p for c in '\\/:*?"<>|\x00') or p.endswith((' ','.')) for p in parts): raise ValueError('Invalid share or folder')
        self.client=smbclient
        self.cache={}
        self.host=host
        self.root='\\\\'+host+'\\'+'\\'.join(parts)
        self.kw={'connection_cache':self.cache}
        try:
            smbclient.register_session(host,username=username or None,password=password or None,connection_cache=self.cache,connection_timeout=15,require_signing=True)
        except Exception as exc:
            self.close()
            raise ValueError('SMB session not established: '+storage_error(exc,'connect',side)) from None
        try:
            smbclient.listdir(self.root,**self.kw)
        except Exception as exc:
            self.close()
            raise ValueError('SMB sign-in accepted, but share/folder access failed: '+storage_error(exc,'read',side)) from None
    def close(self):
        try: self.client.reset_connection_cache(connection_cache=self.cache)
        except Exception: pass
    def path(self, parts):
        return ntpath.join(self.root,*parts)
    def exists(self,path):
        return self.client.path.exists(path,**self.kw)
    def size(self,path):
        return self.client.stat(path,**self.kw).st_size
    def probe_file(self,path):
        # Missing paths and inaccessible storage must be distinguished.
        try:
            info=self.client.stat(path,follow_symlinks=False,**self.kw)
        except OSError as exc:
            if exc.errno==errno.ENOENT: return None
            raise
        return info.st_size if stat.S_ISREG(info.st_mode) else -1
    def digest(self,path):
        with self.client.open_file(path,mode='rb',**self.kw) as f:
            return hashlib.file_digest(f,'sha256').hexdigest()
    def find_identical(self,size,checksum):
        for directory,dirs,files in self.client.walk(self.root,follow_symlinks=False,**self.kw):
            for name in files:
                if name.startswith('.plexbridge-'): continue
                path=ntpath.join(directory,name)
                info=self.client.stat(path,follow_symlinks=False,**self.kw)
                if stat.S_ISREG(info.st_mode) and info.st_size==size and self.digest(path)==checksum:
                    return path
        return None
    def verify_write(self):
        # Test the same directory and file operations used during publication.
        folder=self.path(['.plexbridge-probe-'+secrets.token_hex(12)])
        path=ntpath.join(folder,'probe')
        renamed=ntpath.join(folder,'renamed')
        created=False
        current=None
        stage='mkdir'
        try:
            self.client.mkdir(folder,**self.kw)
            created=True
            stage='write'
            with self.client.open_file(path,mode='xb',**self.kw) as f:
                current=path
                f.write(b'plexbridge')
            stage='read'
            if self.size(path)!=10: raise ValueError('SMB write verification failed')
            with self.client.open_file(path,mode='rb',**self.kw) as f:
                if f.read()!=b'plexbridge': raise ValueError('SMB readback failed')
            stage='rename'
            self.client.rename(path,renamed,**self.kw)
            current=renamed
            stage='delete'
            self.client.remove(current,**self.kw)
            current=None
            self.client.rmdir(folder,**self.kw)
            created=False
        except Exception as exc:
            raise ValueError(storage_error(exc,stage,'b')) from None
        finally:
            if current:
                try: self.client.remove(current,**self.kw)
                except Exception: pass
            if created:
                try: self.client.rmdir(folder,**self.kw)
                except Exception: pass
    def subtitles(self,media_path):
        """Return adjacent SRT files with the movie stem and optional language suffixes."""
        folder=ntpath.dirname(media_path)
        stem=ntpath.splitext(ntpath.basename(media_path))[0]
        results=[]
        for entry in self.client.scandir(folder,**self.kw):
            name=entry.name
            base,ext=ntpath.splitext(name)
            if ext.lower()!='.srt' or not (base.casefold()==stem.casefold() or base.casefold().startswith(stem.casefold()+'.')): continue
            if not entry.is_file(follow_symlinks=False): continue
            path=ntpath.join(folder,name)
            results.append((path,name[len(stem):],entry.stat(follow_symlinks=False).st_size))
        return sorted(results)
    def read_chunks(self,path):
        with self.client.open_file(path,mode='rb',**self.kw) as f:
            while chunk:=f.read(1024*1024):
                yield chunk
    def publish(self,target,chunks,expected_size,sidecar=False,progress=None,duplicate_candidates=()):
        # Existing targets need only a read-only checksum comparison, not a
        # complete temporary copy over the network. Never overwrite a conflict.
        if self.exists(target):
            if self.size(target)!=expected_size: raise FileExistsError('Destination conflict')
            h=hashlib.sha256(); size=0
            if progress: progress('verifying existing file (no copy)',0)
            for chunk in chunks:
                h.update(chunk);size+=len(chunk)
                if progress: progress('verifying existing file (no copy)',size)
            if size!=expected_size: raise ValueError('Source file size changed during verification')
            if progress: progress('verifying destination checksum',size)
            if self.size(target)==size and self.digest(target)==h.hexdigest():
                return 'identical' if sidecar else ('identical',target)
            raise FileExistsError('Destination conflict')
        self.client.makedirs(ntpath.dirname(target),exist_ok=True,**self.kw)
        tmp=ntpath.join(ntpath.dirname(target),'.plexbridge-'+secrets.token_hex(16)+'.partial')
        created=False
        try:
            h=hashlib.sha256(); size=0
            with self.client.open_file(tmp,mode='xb',**self.kw) as f:
                created=True
                for chunk in chunks:
                    if chunk:
                        f.write(chunk);h.update(chunk);size+=len(chunk)
                        if progress: progress('copying',size)
            if progress: progress('verifying checksum',size)
            if size!=expected_size or self.size(tmp)!=size or self.digest(tmp)!=h.hexdigest(): raise ValueError('Transfer checksum or size mismatch')
            if progress: progress('checking duplicates',size)
            if self.exists(target):
                if self.size(target)==size and self.digest(target)==h.hexdigest(): return 'identical' if sidecar else ('identical',target)
                raise FileExistsError('Destination conflict')
            if not sidecar:
                identical=[]
                for candidate in duplicate_candidates:
                    if self.probe_file(candidate)==size and self.digest(candidate)==h.hexdigest():
                        identical.append(candidate)
                if len(identical)>1: raise FileExistsError('Multiple identical destination files')
                if identical: return ('identical',identical[0])
            # SMB rename fails if the target already exists; never use replace().
            if progress: progress('publishing',size)
            self.client.rename(tmp,target,**self.kw)
            created=False
            return 'copied' if sidecar else ('copied',target)
        finally:
            if created:self.client.remove(tmp,**self.kw)


