"""Session-scoped SMB destination access. No mounts or elevated privileges."""
import hashlib
import ntpath
import re
import secrets
import stat

def relative_path(path, prefix):
    path=str(path).replace('\\','/')
    prefix=str(prefix).replace('\\','/').rstrip('/')+'/'
    if not path.startswith(prefix): raise ValueError('Media path outside library location')
    parts=path[len(prefix):].split('/')
    if not parts or any(not p or p in ('.','..') or ':' in p or '\x00' in p or p.endswith((' ',' .')) or p.endswith('.') for p in parts):
        raise ValueError('Invalid SMB media path')
    return parts

def discover_mappings(host, prefix, samples, username, password):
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
        for share,folder in paths:
            if time.monotonic()>deadline: break
            root='\\\\'+host+'\\'+share+('\\'+folder.replace('/','\\') if folder else '')
            try:
                if all(smbclient.stat(ntpath.join(root,*relative_path(f['plex_path'],prefix)),
                                      connection_cache=cache).st_size==f['size'] for f in samples):
                    found.append({'host':host,'share':share,'folder':folder})
            except Exception:
                continue
    except Exception:
        pass
    finally:
        try: smbclient.reset_connection_cache(connection_cache=cache)
        except Exception: pass
    return found

class Destination:
    def __init__(self, host, share, folder, username, password):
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
            if not smbclient.path.isdir(self.root,**self.kw): raise ValueError('Destination folder does not exist')
        except Exception:
            self.close()
            raise ValueError('Could not connect to the SMB destination. Check share, credentials and signing support.') from None
    def close(self):
        try: self.client.reset_connection_cache(connection_cache=self.cache)
        except Exception: pass
    def path(self, parts):
        return ntpath.join(self.root,*parts)
    def exists(self,path):
        return self.client.path.exists(path,**self.kw)
    def size(self,path):
        return self.client.stat(path,**self.kw).st_size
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
        path=self.path(['.plexbridge-probe-'+secrets.token_hex(12)])
        created=False
        try:
            with self.client.open_file(path,mode='xb',**self.kw) as f:
                created=True
                f.write(b'plexbridge')
            if self.size(path)!=10: raise ValueError('SMB write verification failed')
        finally:
            if created:self.client.remove(path,**self.kw)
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
    def publish(self,target,chunks,expected_size,sidecar=False):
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
            if size!=expected_size or self.size(tmp)!=size or self.digest(tmp)!=h.hexdigest(): raise ValueError('Transfer checksum or size mismatch')
            if self.exists(target):
                if self.size(target)==size and self.digest(target)==h.hexdigest(): return 'identical' if sidecar else ('identical',target)
                raise FileExistsError('Destination conflict')
            if not sidecar:
                identical=self.find_identical(size,h.hexdigest())
                if identical: return ('identical',identical)
            # SMB rename fails if the target already exists; never use replace().
            self.client.rename(tmp,target,**self.kw)
            created=False
            return 'copied' if sidecar else ('copied',target)
        finally:
            if created:self.client.remove(tmp,**self.kw)
