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
    def publish(self,target,chunks,expected_size):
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
            if self.find_identical(size,h.hexdigest()): return 'identical'
            if self.exists(target): raise FileExistsError('Destination conflict')
            # SMB rename fails if the target already exists; never use replace().
            self.client.rename(tmp,target,**self.kw)
            created=False
            return 'copied'
        finally:
            if created:self.client.remove(tmp,**self.kw)
