import os, json, hashlib, shutil, tempfile, threading, socket, secrets, time, stat
from pathlib import Path, PurePosixPath
from flask import Flask, request, render_template_string, jsonify, abort, session, Response
import re
import ntpath
import mimetypes
import subprocess
import math
import logging
import requests
app=Flask(__name__); app.logger.setLevel(logging.INFO); app.secret_key=secrets.token_bytes(32)
SERVERS={}; PLANS={}; JOBS={}; LOCK=threading.Lock()
from plex_login import LoginRegistry
from storage import mounted_storage, candidates
from smb_storage import Destination, relative_path, discover_mappings, storage_error, test_login
import ipaddress
from urllib.parse import urlsplit
SMB_DESTINATIONS={}
SMB_SOURCES={}
COMPARISONS={}
LOGIN=LoginRegistry()
SESSION_LOCK=threading.RLock()
LAST_ACTIVE={}; SESSION_TIMEOUT={}; ACTIVE_REQUESTS={}; STREAMS={}
DEFAULT_TIMEOUT=60
LOCAL_PREVIEW_LIMIT=threading.BoundedSemaphore(2)


def digest(p):
    with open(p,'rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()
def mapped(path, server):
    prefix=server['prefix'].replace('\\','/').rstrip('/')+'/'
    path=path.replace('\\','/')
    if not path.startswith(prefix): raise ValueError('Media path outside configured Plex prefix')
    root=Path(server['root']).resolve(); out=(root/path[len(prefix):]).resolve()
    if not out.is_relative_to(root): raise ValueError('Path escapes media root')
    return out

def subtitles(p):
    return sorted(x for x in p.parent.iterdir() if x.is_file() and x.suffix.lower()=='.srt' and (x.stem==p.stem or x.stem.startswith(p.stem+'.')))
def copy_verified(src,dst,progress=None):
    if not src.is_file(): raise FileNotFoundError(str(src))
    if src.resolve()==dst.resolve(): return 'identical'
    if dst.exists():
        if src.stat().st_size==dst.stat().st_size and digest(src)==digest(dst): return 'identical'
        raise FileExistsError('Destination conflict: '+str(dst))
    dst.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.plexbridge-',dir=dst.parent); os.close(fd)
    try:
        if progress:
            size=0
            with src.open('rb') as inp, open(tmp,'wb') as out:
                while chunk:=inp.read(1024*1024):
                    out.write(chunk);size+=len(chunk);progress('copying',size)
            progress('verifying checksum',size)
        else: shutil.copyfile(src,tmp)
        if digest(src)!=digest(tmp): raise IOError('Checksum verification failed')
        os.link(tmp,dst) # atomic no-overwrite publish; fail closed on unsupported storage
        return 'copied'
    finally: os.unlink(tmp)

def connect(s):
    p=s['connection']
    if not LOGIN.verify(s['owner'],p.machineIdentifier):
        raise ValueError('Server ownership could not be verified')
    return p
def library_items(section,maxresults=None):
    # PlexAPI paginates the library internally; larger pages reduce HTTP calls.
    options={'container_size':200}
    if maxresults is not None: options['maxresults']=maxresults
    if section.type=='artist': return section.search(libtype='track',**options)
    if section.type=='photo': return section.search(libtype='photo',**options)
    if section.type=='movie': return section.all(**options)
    raise ValueError('Choose a movie or music library')

def comparison_movie_details(section,items,batch_size=40):
    """Fetch full movie metadata in bounded groups, falling back to normal lazy loads."""
    if not items: return []
    def complete_detail(original,detail):
        # A server that returns a partial/incompatible batch must not silently
        # lose identity, watched state, media paths, or other listed metadata.
        before=getattr(original,'_data',None); after=getattr(detail,'_data',None)
        if before is None or after is None: return False
        attrs=('ratingKey','title','year','editionTitle','summary','addedAt','viewCount','updatedAt')
        if any(k in before.attrib and k not in after.attrib for k in attrs): return False
        def tags(node,tag,attr):
            return {v.get(attr) for v in node.findall(tag) if v.get(attr)}
        for tag,attr in (('Guid','id'),('Collection','tag'),('Media/Part','id')):
            if not tags(before,tag,attr)<=tags(after,tag,attr): return False
        for media in before.findall('Media'):
            candidates=[m for m in after.findall('Media') if m.get('id')==media.get('id')]
            if len(candidates)!=1 or any(k in media.attrib and k not in candidates[0].attrib for k in ('duration','videoResolution','videoCodec','audioCodec','bitrate','container','width','height')): return False
        for part in before.findall('Media/Part'):
            candidates=[p for p in after.findall('Media/Part') if p.get('id')==part.get('id')]
            if len(candidates)!=1 or any(k in part.attrib and k not in candidates[0].attrib for k in ('file','size','duration')): return False
            if not tags(part,'Stream','id')<=tags(candidates[0],'Stream','id'): return False
        return True
    hydrated=[]; batches=0; fallbacks=0
    for start in range(0,len(items),batch_size):
        group=items[start:start+batch_size]
        try:
            keys=[int(item.ratingKey) for item in group]
            details=section.fetchItems(keys,container_size=len(keys),params={'includeGuids':1})
            by_key={int(item.ratingKey):item for item in details}
            if len(details)!=len(group) or set(by_key)!=set(keys): raise ValueError('Incomplete batch metadata')
            completed=[]; group_fallbacks=0
            for original in group:
                detail=by_key[int(original.ratingKey)]
                if not complete_detail(original,detail):
                    completed.append(original); group_fallbacks+=1; continue
                # These are the detail endpoint results, not lightweight search
                # results. Prevent empty optional fields from triggering N more
                # network requests, without changing any global PlexAPI setting.
                detail._autoReload=False
                completed.append(detail)
            hydrated.extend(completed); fallbacks+=group_fallbacks; batches+=1
        except Exception as exc:
            app.logger.info('Batch movie metadata unavailable (%s); using standard retrieval',type(exc).__name__)
            hydrated.extend(items[start:]); fallbacks+=len(items)-start; break
    app.logger.info('Comparison movie detail batches: %d requests, %d item fallbacks',batches,fallbacks)
    return hydrated

def inventory(s,library,section=None,progress=None,items=None,batch_details=False):
    section=section if section is not None else connect(s).library.section(library)
    rows=[]
    started=time.monotonic()
    items=library_items(section) if items is None else items
    app.logger.info('Comparison library retrieval: %d entries in %.2fs',len(items),time.monotonic()-started)
    started=time.monotonic()
    if batch_details and section.type=='movie': items=comparison_movie_details(section,items)
    if progress: progress(0,len(items))
    for m in items:
        files=[]
        for media in m.media:
            for part in media.parts:
                p=mapped(part.file,s) if s.get('root') else None
                files.append({'part_id':str(part.id), 'plex_path':part.file, 'duration':getattr(part,'duration',None) or getattr(media,'duration',None), 'filename':str(part.file or '').replace('\\','/').rsplit('/',1)[-1],'path':str(p) if p else None,'size':(p.stat().st_size if p.is_file() else None) if p else getattr(part,'size',None),'resolution':getattr(media,'videoResolution',None),'codec':getattr(media,'videoCodec',None),'audio':getattr(media,'audioCodec',None),'bitrate':getattr(media,'bitrate',None),'container':getattr(media,'container',None),'width':getattr(media,'width',None),'height':getattr(media,'height',None),'sample_rate':next((getattr(st,'samplingRate',None) for st in getattr(part,'streams',[]) if getattr(st,'streamType',None)==2),None),'bit_depth':next((getattr(st,'bitDepth',None) for st in getattr(part,'streams',[]) if getattr(st,'streamType',None)==2),None)})
                if section.type=='movie':
                    raw=getattr(part,'_data',None)
                    files[-1]['external_subtitles']=plex_subtitle_candidates(part) if raw is not None and raw.findall('Stream') else None
        rows.append({'key':str(m.ratingKey),'title':m.title,'kind':{'artist':'track','photo':'photo'}.get(section.type,'movie'),'date_taken':str(getattr(m,'originallyAvailableAt',None) or ''),'artist':getattr(m,'originalTitle',None) or getattr(m,'grandparentTitle',''),'album_artist':getattr(m,'grandparentTitle',''),'album':getattr(m,'parentTitle',''),'track':getattr(m,'index',None),'disc':getattr(m,'parentIndex',None),'year':getattr(m,'year',None),'edition':getattr(m,'editionTitle',None) or '', 'ids':sorted(g.id for g in (getattr(m,'guids',None) or [])), 'files':files,'collections':sorted(c.tag for c in (getattr(m,'collections',None) or [])),'summary':getattr(m,'summary',None) or '', 'watched':bool(getattr(m,'viewCount',0)), 'added':m.addedAt.isoformat() if getattr(m,'addedAt',None) else None})
        if progress and (len(rows)%25==0 or len(rows)==len(items)): progress(len(rows),len(items))
    app.logger.info('Comparison metadata extraction: %d entries in %.2fs',len(rows),time.monotonic()-started)
    return rows

def movie_file_key(f):
    name=str(f.get('filename') or '').strip().casefold()
    size=f.get('size')
    return ('movie-file',name,size) if name and isinstance(size,int) and size>0 else None

def movie_file_match(a,b):
    # Plex agents can assign different GUIDs, release years, or omit an edition
    # even when indexing the same movie. Corroborate the reported file using
    # either verified bytes or an exact basename/byte length and title/ID.
    files_a=a.get('files',[]); files_b=b.get('files',[])
    hashes={f['sha256'] for f in files_a if f.get('sha256')}
    if any(f.get('sha256') in hashes for f in files_b if f.get('sha256')): return True
    ea=a.get('edition','').strip().casefold(); eb=b.get('edition','').strip().casefold()
    if ea and eb and ea!=eb: return False
    def base_title(item):
        # A filename-derived Plex title may include the edition suffix, while
        # a matched agent title omits it (e.g. "300 Extended" vs "300").
        # Only use this normalization in the file-evidence fallback below.
        title=' '.join(str(item.get('title') or '').casefold().replace('’',"'").split())
        edition=r"(?:extended(?: cut| edition| version)?|director'?s cut|theatrical(?: cut| edition| version)?|unrated(?: cut| edition| version)?|special edition|collector'?s edition|final cut)"
        return re.sub(r"(?:\s*[\[(]\s*"+edition+r"\s*[\])]|[\s:–—-]+"+edition+r")\s*$",'',title).rstrip(' :–—-')
    title_a,title_b=base_title(a),base_title(b)
    same_title=bool(title_a) and title_a==title_b
    shared_id=bool(set(a.get('ids',[]))&set(b.get('ids',[])))
    if not (same_title or shared_id): return False
    for f in files_a:
        key=movie_file_key(f)
        if key is None: continue
        for g in files_b:
            if key!=movie_file_key(g): continue
            if f.get('sha256') and g.get('sha256') and f['sha256']!=g['sha256']: continue
            return True
    return False

def matches(a,b):
    if a.get('kind','movie')!=b.get('kind','movie'): return False
    if a.get('kind')=='photo':
        # Never infer photo identity from filename or title alone. Require verified bytes.
        return bool(set(f.get('sha256') for f in a['files'] if f.get('sha256')) & set(f.get('sha256') for f in b['files'] if f.get('sha256')))
    if a.get('kind')=='track':
        # Keep different album releases and disc/track positions separate.
        fields=('artist','album_artist','album','title','disc','track','year')
        return all(str(a.get(k) or '').strip().casefold()==str(b.get(k) or '').strip().casefold() for k in fields)
    if a['edition'].casefold()==b['edition'].casefold():
        if a['ids'] and b['ids']:
            if set(a['ids'])&set(b['ids']): return True
        elif a['title'].casefold()==b['title'].casefold() and a['year']==b['year']: return True
    return movie_file_match(a,b)
def normalized_attribute(f,key):
    value=str(f.get(key) or '').strip().casefold()
    if key=='resolution':
        return {'4k':'2160','uhd':'2160','2160p':'2160','1080p':'1080','720p':'720','480p':'480'}.get(value,value)
    if key in ('codec','audio'):
        return {'avc':'h264','avc1':'h264','h.264':'h264','h.265':'hevc','h265':'hevc','hev1':'hevc','hvc1':'hevc','aac-lc':'aac'}.get(value,value)
    return value

def file_evidence(a,b):
    if a.get('sha256') and b.get('sha256'):
        return ('Identical' if a['sha256']==b['sha256'] else 'Different files',[])
    if a.get('size') is None or b.get('size') is None: return 'Unavailable file',[]
    if a['size']!=b['size']: return 'Different files',['size']
    differences=[k for k in ('resolution','codec','audio','bitrate','sample_rate','bit_depth','width','height')
                 if normalized_attribute(a,k) and normalized_attribute(b,k) and normalized_attribute(a,k)!=normalized_attribute(b,k)]
    return ('Needs verification' if differences else 'Probable match',differences)

def media_evidence(a,b):
    # Match versions one-to-one, preferring checksum evidence over metadata.
    remaining=list(range(len(b)))
    pairs=[]; details=[]
    priority={'Identical':0,'Probable match':1,'Needs verification':2}
    for i,f in enumerate(a):
        options=[]
        for j in remaining:
            status,fields=file_evidence(f,b[j])
            if status in priority: options.append((priority[status],j,status,fields))
        if not options: continue
        _,j,status,fields=min(options)
        remaining.remove(j);pairs.append((i,j,status))
        if fields: details.append({'source':i,'destination':j,'fields':fields})
    unmatched=[i for i in range(len(a)) if i not in {p[0] for p in pairs}]
    if unmatched or remaining:
        status='Unavailable file' if any(f.get('size') is None for f in a+b) else 'Different files'
    elif any(p[2]=='Needs verification' for p in pairs): status='Needs verification'
    elif pairs and all(p[2]=='Identical' for p in pairs): status='Identical'
    else: status='Probable match'
    return status,unmatched,details

def possible_movie_file(f,g):
    key=movie_file_key(f)
    return bool(key and key==movie_file_key(g) and not (
        f.get('sha256') and g.get('sha256') and f['sha256']!=g['sha256']))

def source_candidates(row, exact=False):
    a,b=row.get('a'),row.get('b')
    if not a: return []
    if not b or row['status'] in ('Ambiguous','Unavailable file'): return list(range(len(a['files'])))
    if row.get('identity_unconfirmed') and not exact:
        # Pair only matching filenames and sizes, one-to-one.
        remaining=list(b['files']);missing=[]
        for i,f in enumerate(a['files']):
            j=next((j for j,g in enumerate(remaining) if possible_movie_file(f,g)),None)
            if j is None: missing.append(i)
            else: remaining.pop(j)
        return missing
    if exact:
        existing={f['sha256'] for f in b['files'] if f.get('sha256')}
        return [i for i,f in enumerate(a['files']) if not f.get('sha256') or f['sha256'] not in existing]
    return media_evidence(a['files'],b['files'])[1]

def match_index_keys(item):
    kind=item.get('kind','movie')
    if kind=='photo': return [('photo',f['sha256']) for f in item['files'] if f.get('sha256')]
    if kind=='track':
        fields=('artist','album_artist','album','title','disc','track','year')
        return [('track',)+tuple(str(item.get(k) or '').strip().casefold() for k in fields)]
    edition=item['edition'].casefold()
    keys=[('title',edition,item['title'].casefold(),item['year'])]+[('id',edition,g) for g in item['ids']]
    for f in item.get('files',[]):
        if f.get('sha256'): keys.append(('movie-sha256',f['sha256']))
        key=movie_file_key(f)
        if key: keys.append(key)
    return keys

def compare(a,b,progress=None):
    result=[]; used=set()
    index={}
    for j,y in enumerate(b):
        for key in match_index_keys(y): index.setdefault(key,[]).append(j)
    for i,x in enumerate(a):
        possible=set()
        for key in match_index_keys(x): possible.update(index.get(key,()))
        candidates=[b[j] for j in sorted(possible) if matches(x,b[j])]
        tentative=False; details=[]
        if not candidates and x.get('kind','movie')=='movie':
            candidates=[b[j] for j in sorted(possible) if b[j].get('kind','movie')=='movie' and
                        any(possible_movie_file(f,g) for f in x['files'] for g in b[j]['files'])]
            tentative=bool(candidates)
        if len(candidates)>1: status='Ambiguous'; y=None; used.update(z['key'] for z in candidates)
        elif not candidates: status='Source only'; y=None
        else:
            y=candidates[0]; used.add(y['key'])
            status,_,details=media_evidence(x['files'],y['files'])
            if tentative: status='Needs verification'
            if status in ('Probable match','Identical'):
                if all(f.get('path') for f in x['files']+y['files']) and sorted((p.name[len(Path(f['path']).stem):],p.stat().st_size) for f in x['files'] for p in subtitles(Path(f['path'])))!=sorted((p.name[len(Path(f['path']).stem):],p.stat().st_size) for f in y['files'] for p in subtitles(Path(f['path']))): status='Subtitle differences'
                elif x['collections']!=y['collections'] or x['summary']!=y['summary'] or x.get('watched')!=y.get('watched') or x.get('added')!=y.get('added'): status='Metadata differs'
        result.append({'a':x,'b':y,'status':status,'file_differences':details if y else [],'identity_unconfirmed':bool(tentative and y)})
        if progress and ((i+1)%25==0 or i+1==len(a)): progress(i+1,len(a))
    result.extend({'a':None,'b':y,'status':'Destination only'} for y in b if y['key'] not in used)
    return result

def discover():
    found={}
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1); sock.settimeout(.4)
        for host in ('239.0.0.250','255.255.255.255'):
            try: sock.sendto(b'M-SEARCH * HTTP/1.0\r\n\r\n',(host,32414))
            except OSError: pass
        until=time.monotonic()+3
        while time.monotonic()<until:
            try: data,addr=sock.recvfrom(8192)
            except socket.timeout: continue
            fields=dict((k.lower(),v.strip()) for k,v in (line.split(':',1) for line in data.decode(errors='replace').splitlines() if ':' in line))
            port=fields.get('port','32400'); url=f'http://{addr[0]}:{port}'
            found[url]={'url':url,'name':fields.get('name',addr[0])}
    return list(found.values())

def running_transfer(owner):
    return any(j['state']=='running' and SERVERS.get(j['q']['a'],{}).get('owner')==owner for j in JOBS.values())

def clear_owner(owner):
    # Called under SESSION_LOCK, only when no protected operation is active.
    LOGIN.logout(owner)
    owned={k for k,v in SERVERS.items() if v['owner']==owner}
    for key,(q,rows) in list(PLANS.items()):
        if q['a'] in owned or q['b'] in owned: PLANS.pop(key,None)
    for key,j in list(JOBS.items()):
        if j['q']['a'] in owned or j['q']['b'] in owned: JOBS.pop(key,None)
    for key in owned: SERVERS.pop(key,None)
    LAST_ACTIVE.pop(owner,None); SESSION_TIMEOUT.pop(owner,None)
    for key in [k for k in COMPARISONS if k[0]==owner]: COMPARISONS.pop(key,None)
    callbacks=list(STREAMS.pop(owner,{}).values())
    for key,config in list(SMB_DESTINATIONS.items()):
        if key[0]==owner:
            SMB_DESTINATIONS.pop(key,None); callbacks.append(config['destination'].close)
    for key,config in list(SMB_SOURCES.items()):
        if key[0]==owner:
            SMB_SOURCES.pop(key,None); callbacks.append(config['source'].close)
    return callbacks

def expired(owner):
    return (owner in LAST_ACTIVE and
            time.monotonic()-LAST_ACTIVE[owner]>=60*SESSION_TIMEOUT.get(owner,DEFAULT_TIMEOUT)
            and not ACTIVE_REQUESTS.get(owner) and not running_transfer(owner))

def close_streams(callbacks):
    for callback in callbacks:
        try: callback()
        except Exception: pass

def reap_sessions():
    while True:
        time.sleep(5)
        callbacks=[]
        with SESSION_LOCK:
            for owner in list(LAST_ACTIVE):
                if expired(owner): callbacks.extend(clear_owner(owner))
        close_streams(callbacks)

@app.before_request
def guard():
    if request.method=='POST' and (not session.get('csrf') or request.headers.get('X-CSRF')!=session.get('csrf')): abort(403)
    owner=session.get('owner')
    endpoint=request.endpoint
    callbacks=[]
    with SESSION_LOCK:
        if expired(owner): callbacks=clear_owner(owner)
        signed=LOGIN.owns_session(owner)
        if signed and endpoint not in ('session_status','logout','job','media_preview','static','home'):
            LAST_ACTIVE[owner]=time.monotonic()
        if signed and endpoint not in ('session_status','logout','job','media_preview','static','home'):
            ACTIVE_REQUESTS[owner]=ACTIVE_REQUESTS.get(owner,0)+1
            from flask import g
            g.active_owner=owner
    close_streams(callbacks)
    if endpoint not in ('home','discovery','login_start','login_poll','session_status','static') and not signed:
        return jsonify(error='Plex session expired or signed out'),401

@app.teardown_request
def finish_request(error):
    from flask import g
    owner=getattr(g,'active_owner',None)
    if owner:
        with SESSION_LOCK:
            count=ACTIVE_REQUESTS.get(owner,1)-1
            if count: ACTIVE_REQUESTS[owner]=count
            else: ACTIVE_REQUESTS.pop(owner,None)
            if LOGIN.owns_session(owner): LAST_ACTIVE[owner]=time.monotonic()

@app.get('/session/status')
def session_status():
    owner=session.get('owner')
    with SESSION_LOCK:
        info=LOGIN.account_info(owner)
        return jsonify(signed=bool(info),account=info,timeout=SESSION_TIMEOUT.get(owner,DEFAULT_TIMEOUT),
                       running=running_transfer(owner),busy=bool(ACTIVE_REQUESTS.get(owner)))

@app.post('/session/activity')
def session_activity():
    return jsonify(ok=True)

@app.post('/session/settings')
def session_settings():
    minutes=request.json.get('timeout')
    if type(minutes) is not int or not 1<=minutes<=1440: raise ValueError('Timeout must be 1–1440 minutes')
    with SESSION_LOCK: SESSION_TIMEOUT[session['owner']]=minutes
    return jsonify(timeout=minutes)

@app.post('/logout')
def logout():
    owner=session.get('owner')
    with SESSION_LOCK:
        if running_transfer(owner) or ACTIVE_REQUESTS.get(owner):
            return jsonify(error='Wait for active operations to finish before signing out'),409
        callbacks=clear_owner(owner)
    close_streams(callbacks)
    session.clear()
    return jsonify(ok=True)

@app.errorhandler(Exception)
def errors(e):
    return jsonify(error='Request failed: '+type(e).__name__ if not isinstance(e,(ValueError,FileExistsError)) else str(e)),400
@app.get('/')
def home():
    session.setdefault('owner',secrets.token_hex(24)); session.setdefault('csrf',secrets.token_hex(24)); return render_template_string(Path(__file__).with_name('index.html').read_text(encoding='utf-8'),csrf=session['csrf'])
@app.get('/discover')
def discovery(): return jsonify(discover())
@app.post('/login/start')
def login_start():
    return jsonify(LOGIN.start(session['owner']))
@app.post('/login/poll')
def login_poll():
    with SESSION_LOCK:
        result=LOGIN.poll(session['owner'],request.json['id'])
        if result['state']=='connected': LAST_ACTIVE[session['owner']]=time.monotonic()
    return jsonify(result)
@app.post('/login/servers')
def login_servers():
    return jsonify(LOGIN.list_servers(session['owner'],request.json['account']))
@app.post('/login/connect')
def login_connect():
    q=request.json
    p=LOGIN.connect(session['owner'],q['resource'])
    sections=[l for l in p.library.sections() if l.type in ('movie','artist','photo')]
    return jsonify(name=p.friendlyName,libraries=[{'name':l.title,'type':l.type,'locations':l.locations} for l in sections])
@app.post('/login/register')
def login_register():
    q=request.json
    root=Path(q['root']).resolve() if q.get('root') else None
    if root is not None and (not root.is_dir() or not q.get('prefix')): raise ValueError('Choose an accessible mounted movie folder')
    p=LOGIN.connect(session['owner'],q['resource'])
    sections=[l for l in p.library.sections() if l.type in ('movie','artist','photo')]
    if root is not None and not any(q['prefix'] in l.locations and len(l.locations)==1 for l in sections): raise ValueError('Choose a reported Plex library location')
    key=secrets.token_hex(8)
    SERVERS[key]={'connection':p,'owner':session['owner'],'prefix':q.get('prefix',''),'root':str(root) if root else None}
    return jsonify(id=key,name=p.friendlyName,libraries=[l.title for l in sections if root is None or (q['prefix'] in l.locations and len(l.locations)==1)],library_types={l.title:l.type for l in sections},storage=bool(root))
@app.post('/storage/detect')
def storage_detect():
    q=request.json
    p=LOGIN.connect(session['owner'],q['resource'])
    section=p.library.section(q['library'])
    if section.type not in ('movie','artist','photo') or len(section.locations)!=1:
        raise ValueError('Storage detection currently supports single-location media libraries')
    samples=[]
    for movie in library_items(section,maxresults=10):
        for media in movie.media:
            for part in media.parts:
                if part.file and getattr(part,'size',None) is not None:
                    samples.append((part.file,part.size))
        if len(samples)>=3: break
    return jsonify(prefix=section.locations[0],candidates=candidates(section.locations[0],mounted_storage(),samples[:3]))
@app.post('/server')
def add():
    raise ValueError('Manual token registration is disabled. Sign in with Plex and choose an owned server.')
def apply_verified_destinations(rows,q,config,jobs):
    # Remember successful copies/verified skips for this session and connection
    # only. Re-stat the actual path; never claim current checksum identity from
    # cached evidence or assume an unindexed file is a Plex library entry.
    known={}
    for job in jobs:
        if job.get('smb') is not config or job.get('state') not in ('completed','completed with issues'): continue
        if any(job['q'].get(k)!=q.get(k) for k in ('a','b','al','bl')): continue
        for n,op in enumerate(job['ops']):
            result=job.get('outcomes',{}).get(n,{})
            if op.get('sidecar') or result.get('result') not in ('copied','identical'): continue
            known[(op.get('rating_key'),op.get('part_id'),op.get('src'),op.get('size'))]=result.get('actual')
    destination=config['destination']
    for row in rows:
        a=row.get('a')
        if not a: continue
        present=[]
        for fi in row.get('source_candidates',[]):
            f=a['files'][fi]
            path=known.get((a['key'],f.get('part_id'),f.get('plex_path'),f.get('size')))
            if not path: continue
            try:
                if destination.exists(path) and destination.size(path)==f.get('size'): present.append(fi)
            except Exception: continue
        if present:
            row['source_candidates']=[fi for fi in row['source_candidates'] if fi not in present]
            row['awaiting_scan']=present
            if row['status']!='Ambiguous': row['status']='Awaiting Plex library scan'

def check_destination_paths(rows,config=None,inspect=None):
    # An absent Plex entry is not evidence that its original file is absent.
    # Probe only unmatched paths; do not read or copy gigabytes during comparison.
    if config:
        destination=config['destination']
        try:
            if not destination.exists(destination.root): config=None
        except Exception: config=None
        if config:
            def inspect(f):
                path=destination.path(relative_path(f['plex_path'],config['source_prefix']))
                return destination.probe_file(path)
    unavailable=False
    for row in rows:
        if not row.get('a'): continue
        present=[]; missing=[]; unchecked=[]; conflicts=[]
        for fi in row.get('source_candidates',[]):
            f=row['a']['files'][fi]
            if row['status']=='Ambiguous' or inspect is None or unavailable:
                unchecked.append(fi);continue
            try:
                size=inspect(f)
                if size is None: missing.append(fi)
                elif size==f.get('size') and isinstance(size,int) and size>0: present.append(fi)
                else: conflicts.append(fi)
            except ValueError:
                # Outside the configured library path; not verifiable.
                unchecked.append(fi)
            except Exception:
                # Stop probing a broken/denied connection. Never report these as missing.
                unavailable=True;unchecked.append(fi)
        row['source_candidates']=missing
        row['present_unverified']=sorted(set(row.get('present_unverified',[])+present))
        row['unchecked_candidates']=unchecked
        row['conflict_candidates']=conflicts
        if row['status']=='Ambiguous': continue
        if not missing:
            if unchecked: row['status']='Storage not checked'
            elif conflicts: row['status']='Destination file conflict'
            elif row.get('awaiting_scan'): row['status']='Awaiting Plex library scan'
            elif present: row['status']='Destination file present'
    return {'unchecked':sum(len(r.get('unchecked_candidates',[])) for r in rows if r['status']!='Ambiguous'),
            'connected':inspect is not None,'interrupted':unavailable}

def check_movie_storage(rows,q,src,dst,owner,source_locations=None):
    config=SMB_DESTINATIONS.get(smb_key(owner,q))
    if config and config.get('source_id')==q['a'] and config.get('source_library')==q['al']:
        if not q.get('exact'): apply_verified_destinations(rows,q,config,JOBS.values())
        return check_destination_paths(rows,config)
    if dst.get('root'):
        if source_locations is None:
            source_locations=connect(src).library.section(q['al']).locations
        if len(source_locations)==1:
            root=Path(dst['root']).resolve()
            if root.is_dir():
                def inspect(f):
                    path=mapped(f['plex_path'],{'prefix':source_locations[0],'root':str(root)})
                    try: info=path.stat()
                    except FileNotFoundError: return None
                    return info.st_size if stat.S_ISREG(info.st_mode) else -1
                return check_destination_paths(rows,inspect=inspect)
    return check_destination_paths(rows)

def compare_request(q,owner,progress):
    if running_transfer(owner): raise ValueError('Wait for the active transfer to finish before comparing')
    if SERVERS[q['a']]['connection'].machineIdentifier == SERVERS[q['b']]['connection'].machineIdentifier: raise ValueError('Choose two different Plex servers')
    sa,sb=SERVERS[q['a']],SERVERS[q['b']]
    if any(s['owner']!=owner for s in (sa,sb)): abort(403)
    progress('Verifying Plex server ownership')
    from concurrent.futures import ThreadPoolExecutor
    def load(side,server,library):
        started=time.monotonic()
        section=connect(server).library.section(library)
        app.logger.info('Comparison %s ownership and library lookup: %.2fs',side,time.monotonic()-started)
        items=inventory(server,library,section,batch_details=True)
        app.logger.info('Comparison %s library ready: %d entries in %.2fs',side,len(items),time.monotonic()-started)
        return section.type,items,section.locations
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa=pool.submit(load,'a',sa,q['al'])
        fb=pool.submit(load,'b',sb,q['bl'])
        ta,a,source_locations=fa.result(); tb,b,_=fb.result()
    if ta!=tb: raise ValueError('Choose libraries of the same media type')
    if ta=='photo':
        progress('Verifying photo checksums')
        if not q.get('exact'): raise ValueError('Photo comparison requires exact checksums and mounted storage on both servers')
        for item in a+b:
            for f in item['files']:
                if not f.get('path') or not Path(f['path']).is_file(): raise ValueError('Photo comparison requires accessible original files')
                f['sha256']=digest(Path(f['path']))
    progress('Matching library entries')
    started=time.monotonic()
    rows=compare(a,b)
    app.logger.info('Comparison indexed matching: %d rows in %.2fs',len(rows),time.monotonic()-started)
    if q.get('exact'):
        started=time.monotonic()
        progress('Verifying original file checksums')
        if not all(SERVERS[q[k]].get('root') for k in ('a','b')): raise ValueError('Configure storage on both servers for exact checksums')
        for r in rows:
            if r['a'] and r['b'] and r['status']!='Unavailable file':
                af=[Path(f['path']) for f in r['a']['files']]; bf=[Path(f['path']) for f in r['b']['files']]
                for f,p in zip(r['a']['files']+r['b']['files'],af+bf):
                    if not f.get('sha256'): f['sha256']=digest(p)
                same=sorted(f['sha256'] for f in r['a']['files'])==sorted(f['sha256'] for f in r['b']['files'])
                if not same: r['status']='Different files'
                else:
                    r['identity_unconfirmed']=False
                    sa=sorted((p.name[len(f.stem):],digest(p)) for f in af for p in subtitles(f)); sb=sorted((p.name[len(f.stem):],digest(p)) for f in bf for p in subtitles(f))
                    r['status']='Subtitle differences' if sa!=sb else ('Metadata differs' if r['a']['collections']!=r['b']['collections'] or r['a']['summary']!=r['b']['summary'] or r['a'].get('watched')!=r['b'].get('watched') or r['a'].get('added')!=r['b'].get('added') else 'Identical')
        app.logger.info('Comparison exact checksum pass: %.2fs',time.monotonic()-started)
    started=time.monotonic()
    for r in rows:
        r['source_candidates']=source_candidates(r,bool(q.get('exact')))
        annotate_subtitles(r)
    storage_check=None
    if ta=='movie':
        progress('Checking destination file presence')
        storage_check=check_movie_storage(rows,q,sa,sb,owner,source_locations)
    progress('Preparing comparison results')
    key=secrets.token_hex(12); PLANS[key]=(q,rows)
    response=jsonify(id=key,rows=rows,counts={'a':len(a),'b':len(b)},storage_check=storage_check)
    app.logger.info('Comparison result preparation: %.2fs',time.monotonic()-started)
    return response
@app.post('/compare')
def comparison():
    q=request.json; owner=session.get('owner')
    token=secrets.token_hex(16)
    key=(owner,token)
    with LOCK:
        if any(k[0]==owner for k in COMPARISONS): raise ValueError('A comparison is already running')
        COMPARISONS[key]=True
    started=time.monotonic()
    def progress(phase):
        app.logger.info('Comparison stage: %s (%.2fs elapsed)',phase,time.monotonic()-started)
    try: return compare_request(q,owner,progress)
    finally:
        app.logger.info('Comparison request finished in %.2fs',time.monotonic()-started)
        with LOCK: COMPARISONS.pop(key,None)

def local_preview(p, part, server, mode, audio_only, offset=0):
    """Pipe authenticated Plex bytes to FFmpeg; never put the Plex token in argv."""
    binary=shutil.which('ffmpeg')
    if not binary: return Response('FFmpeg is not installed on the application host',status=503)
    if not LOCAL_PREVIEW_LIMIT.acquire(blocking=False):
        return Response('Local preview capacity reached; close another preview',status=503)
    owner=server['owner']
    stream_id=secrets.token_hex(16)
    lock=threading.Lock()
    stopped=threading.Event()
    proc=None
    upstream=None
    def cleanup():
        with lock:
            if stopped.is_set(): return
            stopped.set()
        try:
            if proc is not None:
                try: proc.kill()
                except OSError: pass
                try: proc.wait(timeout=5)
                except (OSError,subprocess.TimeoutExpired): pass
            if upstream is not None: upstream.close()
        finally:
            with SESSION_LOCK:
                STREAMS.get(owner,{}).pop(stream_id,None)
            LOCAL_PREVIEW_LIMIT.release()
    try:
        upstream=requests.get(p.url(part.key,includeToken=False),
                              headers={'X-Plex-Token':p._token,'Accept-Encoding':'identity'},
                              stream=True,timeout=(10,30),allow_redirects=False)
        if upstream.status_code!=200:
            app.logger.warning('Local preview input: Plex HTTP %s',upstream.status_code)
            cleanup()
            return Response('Plex rejected the original media request',status=502)
        args=[binary,'-hide_banner','-loglevel','error','-nostdin',
              '-protocol_whitelist','pipe','-i','pipe:0']
        # Input is a non-seekable pipe. Output-side seek decodes/discards until the requested time.
        if offset:
            args+=['-ss',str(offset)]
        if audio_only:
            args+=['-map','0:a:0','-vn','-sn','-dn','-c:a','libmp3lame','-b:a','192k','-f','mp3']
            mime='audio/mpeg'
        else:
            args+=['-map','0:v:0','-map','0:a:0?','-sn','-dn']
            if mode=='remux':
                args+=['-c','copy']
            else:
                args+=['-vf',"scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                       '-c:v','libx264','-preset','veryfast','-crf','23','-pix_fmt','yuv420p',
                       '-threads','2','-c:a','aac','-b:a','128k','-ac','2']
            args+=['-movflags','frag_keyframe+empty_moov+default_base_moof','-f','mp4']
            mime='video/mp4'
        proc=subprocess.Popen(args+['pipe:1'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,bufsize=0)
        with SESSION_LOCK:
            valid=LOGIN.owns_session(owner)
            if valid: STREAMS.setdefault(owner,{})[stream_id]=cleanup
        if not valid:
            cleanup()
            return Response(status=401)
        def feed():
            try:
                for chunk in upstream.iter_content(chunk_size=128*1024):
                    if stopped.is_set(): break
                    if chunk:
                        view=memoryview(chunk)
                        while view and not stopped.is_set():
                            n=proc.stdin.write(view)
                            if not n: raise OSError('FFmpeg input closed')
                            view=view[n:]
            except (OSError,ValueError,requests.RequestException):
                pass
            finally:
                try: proc.stdin.close()
                except (OSError,ValueError): pass
        threading.Thread(target=feed,daemon=True).start()
        # Bound startup time, including files that require seeking or have incompatible codecs.
        import select
        ready,_,_=select.select([proc.stdout],[],[],180 if offset else 45)
        first=os.read(proc.stdout.fileno(),65536) if ready else b''
        if not first or stopped.is_set():
            app.logger.warning('FFmpeg preview startup failed: mode=%s exit=%s',mode,proc.poll())
            cleanup()
            return Response('FFmpeg could not start the selected preview mode',status=502)
        def chunks():
            try:
                yield first
                while not stopped.is_set():
                    ready,_,_=select.select([proc.stdout],[],[],45)
                    if not ready:
                        app.logger.warning('FFmpeg preview output stalled: mode=%s',mode)
                        break
                    chunk=os.read(proc.stdout.fileno(),65536)
                    if not chunk: break
                    yield chunk
                if proc.poll() not in (None,0) and not stopped.is_set():
                    app.logger.warning('FFmpeg preview exited: mode=%s status=%s',mode,proc.returncode)
            finally:
                cleanup()
        response=Response(chunks(),headers={'Content-Type':mime,'Cache-Control':'private, no-store',
                          'X-Content-Type-Options':'nosniff','X-Accel-Buffering':'no'})
        response.call_on_close(cleanup)
        return response
    except (OSError,ValueError,requests.RequestException):
        app.logger.warning('Local preview could not be initialized: mode=%s',mode)
        cleanup()
        return Response('Local FFmpeg preview could not be initialized',status=502)

@app.get('/media-preview/<plan>/<int:row>/<side>/<int:file_index>')
def media_preview(plan,row,side,file_index):
    # Resolve only a part recorded in this session's comparison. Never accept a URL or path from the browser.
    entry=PLANS.get(plan)
    if not entry or side not in ('a','b'): abort(404)
    q,rows=entry
    server=SERVERS.get(q[side])
    if not server or server['owner']!=session.get('owner'): abort(403)
    if not 0<=row<len(rows) or not rows[row][side]: abort(404)
    movie=rows[row][side]
    if not 0<=file_index<len(movie['files']): abort(404)
    selected=movie['files'][file_index]
    p=connect(server)
    item=p.fetchItem(int(movie['key']))
    match=next(((mi,pi,part) for mi,media in enumerate(item.media) for pi,part in enumerate(media.parts)
               if str(part.id)==selected['part_id'] and part.file==selected['plex_path']),None)
    if match is None: abort(404)
    media_index,part_index,part=match
    # Restrict upstream requests to an actual Plex media part, with no redirects.
    if not re.fullmatch(r'/library/parts/\d+/[^?#]*',part.key or ''): abort(404)
    headers={'X-Plex-Token':p._token,'Accept-Encoding':'identity'}
    mode=request.args.get('mode','direct')
    if mode not in ('direct','transcode','remux','ffmpeg'): return Response('Unknown playback mode',status=400)
    try:
        offset=float(request.args.get('offset','0'))
        duration=float(selected.get('duration') or 0)/1000
        if not math.isfinite(offset) or offset<0 or (offset and (duration<=0 or offset>=duration)):
            raise ValueError('Invalid preview offset')
    except (TypeError,ValueError):
        return Response('Invalid preview offset',status=400)
    if offset and mode=='direct': return Response('Direct playback uses browser byte ranges',status=400)
    # Stream-copy seeking on a pipe is keyframe-dependent; use accurate local encoding after a jump.
    if offset and mode=='remux': mode='ffmpeg'
    transcoded=mode=='transcode'
    params=None
    endpoint=part.key
    audio_only=movie.get('kind')=='track'
    photo_only=movie.get('kind')=='photo'
    if mode!='direct' and photo_only: return Response(status=400)
    if mode in ('remux','ffmpeg'):
        if audio_only and mode=='remux': return Response('Remux is available for video only',status=400)
        if mode=='remux' and (str(selected.get('codec')).lower()!='h264' or str(selected.get('audio')).lower() not in ('aac','none','')):
            return Response('Remux requires H.264 video and AAC audio',status=422)
        return local_preview(p,part,server,mode,audio_only,offset)
    transcode_base='/music/:/transcode/universal/' if audio_only else '/video/:/transcode/universal/'
    if transcoded:
        # Progressive MP4 avoids external playlist URLs and keeps credentials on the host.
        endpoint=transcode_base+('start.mp3' if audio_only else 'start.mp4')
        params={'path':'/library/metadata/'+str(int(movie['key'])),
                'mediaIndex':media_index,'partIndex':part_index,'protocol':'http',
                'directPlay':0,'directStream':0,'videoResolution':'1280x720',
                'maxVideoBitrate':3000,'videoQuality':75,'subtitles':'none',
                'session':secrets.token_hex(16),'offset':offset}
        headers.update({'X-Plex-Client-Identifier':'plexbridge-preview',
                        'X-Plex-Product':'PlexBridge','X-Plex-Version':'0.2.0',
                        'X-Plex-Platform':'Chrome',
                        'X-Plex-Client-Profile-Extra':'add-transcode-target(type=videoProfile&context=streaming&protocol=http&container=mp4&videoCodec=h264&audioCodec=aac)'})
        if audio_only:
            for k in ('videoResolution','maxVideoBitrate','videoQuality','subtitles'): params.pop(k,None)
            params.update(audioCodec='mp3',maxAudioBitrate=192)
            headers['X-Plex-Client-Profile-Extra']='add-transcode-target(type=musicProfile&context=streaming&protocol=http&container=mp3&audioCodec=mp3)'
    byte_range=request.headers.get('Range') if not transcoded else None
    if byte_range:
        if not re.fullmatch(r'bytes=(?:\d+-\d*|-\d+)',byte_range): return Response(status=416)
        headers['Range']=byte_range
    try:
        upstream=requests.get(p.url(endpoint,includeToken=False),headers=headers,params=params,
                              stream=True,timeout=(10,90 if transcoded else 30),allow_redirects=False)
    except requests.RequestException:
        return Response('Media server unavailable',status=502)
    if upstream.status_code not in (200,206,416):
        app.logger.warning('Plex preview HTTP %s, mode=%s',upstream.status_code,mode)
        upstream.close()
        return Response('Plex could not supply this media file',status=502)
    out={k:upstream.headers[k] for k in ('Content-Length','Content-Range','Accept-Ranges') if k in upstream.headers}
    if transcoded:
        out.pop('Accept-Ranges',None)
        out.pop('Content-Range',None)
        if upstream.status_code!=200 or not any(t in upstream.headers.get('Content-Type','').lower() for t in (('audio/mpeg','audio/mp3') if audio_only else ('mp4',))):
            upstream.close()
            return Response('Plex did not provide a compatible MP4 transcode',status=502)
    mime=('audio/mpeg' if audio_only else 'video/mp4') if transcoded else (mimetypes.guess_type(selected['filename'])[0] or 'application/octet-stream')
    if photo_only:
        if mime not in ('image/jpeg','image/png','image/gif','image/webp','image/bmp','image/avif','image/tiff','image/heic','image/heif'): mime='application/octet-stream'
    elif not mime.startswith(('video/','audio/')): mime='application/octet-stream'
    out.update({'Content-Type':mime,'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
    cleaned=False
    stream_owner=server['owner']; stream_id=secrets.token_hex(16)
    cleanup_lock=threading.Lock()
    def cleanup():
        nonlocal cleaned
        with cleanup_lock:
            if cleaned: return
            cleaned=True
        with SESSION_LOCK:
            STREAMS.get(stream_owner,{}).pop(stream_id,None)
        upstream.close()
        if transcoded:
            try:
                with requests.get(p.url(transcode_base+'stop',includeToken=False),
                                  params={'session':params['session']},headers=headers,
                                  timeout=5,allow_redirects=False) as stopped:
                    pass
            except requests.RequestException:
                pass
    with SESSION_LOCK:
        valid=LOGIN.owns_session(stream_owner)
        if valid: STREAMS.setdefault(stream_owner,{})[stream_id]=cleanup
    if not valid:
        cleanup()
        return Response(status=401)
    def chunks():
        try:
            for chunk in upstream.iter_content(chunk_size=256*1024):
                if cleaned: break
                yield chunk
        finally:
            cleanup()
    response=Response(chunks(),status=upstream.status_code,headers=out)
    response.call_on_close(cleanup)
    return response

def movie_metadata(item):
    added=getattr(item,'addedAt',None)
    return {'added':int(added.timestamp()) if added is not None else None,'watched':bool(getattr(item,'viewCount',0))}

def sync_movie_metadata(source,destination):
    wanted=movie_metadata(source)
    before=movie_metadata(destination)
    errors=[]
    if wanted['added'] is None:
        errors.append('Source date added unavailable')
    elif wanted['added']!=before['added']:
        try: destination.editAddedAt(wanted['added'],locked=True)
        except Exception as e: errors.append('Date added edit failed ('+type(e).__name__+')')
    if wanted['watched']!=before['watched']:
        try:
            if wanted['watched']: destination.markWatched()
            else: destination.markUnwatched()
        except Exception as e: errors.append('Watched status edit failed ('+type(e).__name__+')')
    # Fetch a new object rather than trust cached attributes after mutation.
    destination=destination._server.fetchItem(int(destination.ratingKey))
    actual=movie_metadata(destination)
    for field in ('added','watched'):
        if actual[field]!=wanted[field]: errors.append(field+' verification mismatch: expected '+str(wanted[field])+', got '+str(actual[field]))
    return errors

def find_metadata_target(server,section,source_row,expected):
    # Avoid exact title search and full inventory extraction: use Plex file parts
    # to locate the transferred item even when Plex agents choose different titles.
    found=section.search(title=source_row['title'])
    candidates=inventory(server,section.title,section,items=found)
    def contains_expected(candidate):
        return all(any(f['filename'].casefold()==ntpath.basename(path).casefold() and f['size']==size
                       for f in candidate['files']) for path,size in expected)
    matched=[m for m in candidates if matches(source_row,m) and contains_expected(m)]
    if not matched:
        # Fallback: find by actual published filename and size, retaining identity checks.
        for item in section.all():
            if not any(ntpath.basename(str(part.file).replace('/','\\')).casefold()==ntpath.basename(path).casefold() and getattr(part,'size',None)==size for media in item.media for part in media.parts for path,size in expected): continue
            candidate=inventory(server,section.title,section,items=[item])[0]
            if matches(source_row,candidate) and contains_expected(candidate): matched.append(candidate)
    if len(matched)!=1: return None
    return connect(server).fetchItem(int(matched[0]['key']))

def plan_owned(plan):
    q,rows=PLANS[plan]
    src,dst=SERVERS[q['a']],SERVERS[q['b']]
    if any(s['owner']!=session.get('owner') for s in (src,dst)): abort(403)
    return q,rows,src,dst

@app.post('/compare/verify')
def verify_comparison_row():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    i=request.json.get('index')
    if type(i) is not int or not 0<=i<len(rows): raise ValueError('Invalid comparison row')
    row=rows[i]
    if not row['a'] or not row['b']: raise ValueError('Select a matched row')
    key=(owner,'verify')
    with LOCK:
        if running_transfer(owner) or any(k[0]==owner for k in COMPARISONS): raise ValueError('Wait for active operations')
        COMPARISONS[key]=True
    try:
        # Read originals through Plex, without writing files or requiring SMB.
        fresh=[]
        for side,server in (('a',src),('b',dst)):
            item=dict(row[side],files=[dict(f) for f in row[side]['files']])
            for f in item['files']:
                h=hashlib.sha256();count=0
                op={'rating_key':item['key'],'part_id':f['part_id'],'src':f['plex_path']}
                for chunk in original_stream(server,op):
                    h.update(chunk);count+=len(chunk)
                if count!=f['size']: raise ValueError('Original file size changed; compare again')
                f['sha256']=h.hexdigest()
            fresh.append(item)
        updated=compare([fresh[0]],[fresh[1]])[0]
        updated['source_candidates']=source_candidates(updated,True)
        updated['media_verified']=bool(fresh[0]['files'] and sorted(f['sha256'] for f in fresh[0]['files'])==sorted(f['sha256'] for f in fresh[1]['files']))
        if updated['a'].get('kind','movie')=='movie': check_movie_storage([updated],q,src,dst,owner)
        annotate_subtitles(updated)
        rows[i]=updated
        return jsonify(index=i,row=updated)
    finally:
        with LOCK: COMPARISONS.pop(key,None)

@app.post('/metadata/sync')
def sync_selected_metadata():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    indices=request.json.get('indices',[])
    if not isinstance(indices,list) or not indices or any(type(i) is not int or not 0<=i<len(rows) for i in indices): raise ValueError('Select valid matched movie rows')
    key=(owner,'metadata')
    with LOCK:
        if running_transfer(owner) or any(k[0]==owner for k in COMPARISONS): raise ValueError('Wait for active operations')
        COMPARISONS[key]=True
    try:
        sp,dp=connect(src),connect(dst)
        section=dp.library.section(q['bl'])
        if section.type!='movie': raise ValueError('Metadata sync currently supports movies only')
        results=[];updates=[]
        for i in dict.fromkeys(indices):
            r=rows[i];a,b=r.get('a'),r.get('b')
            if not a or not b or a.get('kind')!='movie' or r['status']=='Ambiguous' or r.get('identity_unconfirmed'):
                results.append('Skipped: select a verified or unambiguous matched movie');continue
            try:
                source=sp.fetchItem(int(a['key']))
                target=dp.fetchItem(int(b['key']))
                live_a=inventory(src,q['al'],sp.library.section(q['al']),items=[source])[0]
                live_b=inventory(dst,q['bl'],section,items=[target])[0]
                if not matches(a,live_a) or not matches(a,live_b) or str(target.librarySectionID)!=str(section.key): raise ValueError('Movie identity changed')
                errors=sync_movie_metadata(source,target)
                target=dp.fetchItem(int(b['key']))
                live_b=inventory(dst,q['bl'],section,items=[target])[0]
                fresh=compare([live_a],[live_b])[0]
                fresh['source_candidates']=source_candidates(fresh)
                check_movie_storage([fresh],q,src,dst,owner)
                annotate_subtitles(fresh);rows[i]=fresh;updates.append({'index':i,'row':fresh})
                results.append(a['title']+': '+('; '.join(errors) if errors else 'Date added and watched status verified'))
            except Exception as e:
                results.append(a['title']+': metadata sync failed ('+type(e).__name__+')')
        return jsonify(results=results,updates=updates)
    finally:
        with LOCK: COMPARISONS.pop(key,None)

def smb_key(owner,q):
    return owner,q['b'],q['bl']

def smb_source_key(owner,q):
    return owner,q['a'],q['al']

def local_smb_hosts(owner,p):
    # No credentials are sent during address probing.
    hosts=[]
    def add(address):
        try:
            ip=ipaddress.ip_address(address)
            if ip.version==4 and ip.is_private and not (ip.is_loopback or ip.is_link_local or ip.is_unspecified) and str(ip) not in hosts:
                hosts.append(str(ip))
        except ValueError: pass
    active=urlsplit(getattr(p,'_baseurl','')).hostname or ''
    add(active)
    with LOGIN.lock:
        resources=[r for who,r in LOGIN.resources.values() if who==owner and r.clientIdentifier==p.machineIdentifier]
    for resource in resources:
        for c in getattr(resource,'connections',[]):
            if not getattr(c,'local',False) or getattr(c,'relay',False): continue
            address=str(getattr(c,'address','') or '')
            if active==urlsplit(str(getattr(c,'uri','') or '')).hostname:
                add(address)
                if address in hosts: hosts.remove(address);hosts.insert(0,address)
            else: add(address)
    return hosts[:8]

def smb_reachable(host):
    try:
        with socket.create_connection((host,445),timeout=1.5): return True
    except OSError: return False

@app.post('/storage/smb/hosts')
def smb_hosts():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    side=request.json.get('side','b')
    if side not in ('a','b'): raise ValueError('Invalid storage side')
    p=connect(src if side=='a' else dst)
    from concurrent.futures import ThreadPoolExecutor
    hosts=local_smb_hosts(owner,p)
    with ThreadPoolExecutor(max_workers=8) as pool:
        reachable=list(pool.map(smb_reachable,hosts))
    return jsonify(hosts=[{'address':h,'reachable':ok} for h,ok in zip(hosts,reachable)])

@app.post('/storage/smb/login-test')
def smb_login_test():
    q,rows,src,dst=plan_owned(request.json['id'])
    side=request.json.get('side','b')
    if side not in ('a','b'): raise ValueError('Invalid storage side')
    connect(src if side=='a' else dst)
    host=str(request.json.get('host','')).strip()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,252}',host): raise ValueError('Enter a valid storage address')
    if not smb_reachable(host):
        return jsonify(network='unreachable',state='unverified',message='SMB port 445 is unreachable from PlexBridge. Credentials were not tested.')
    result=test_login(host,str(request.json.get('username','')),str(request.json.get('password','')),side)
    return jsonify(network='reachable',**result)

@app.post('/storage/smb/discover')
def smb_discover():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    if running_transfer(owner): raise ValueError('Wait for the active transfer')
    side=request.json.get('side','b')
    if side not in ('a','b'): raise ValueError('Invalid storage side')
    p=connect(src if side=='a' else dst)
    target=p.library.section(q[side+'l'])
    if len(target.locations)!=1: raise ValueError('Automatic storage discovery requires a single-location library')
    host=str(request.json.get('host','')).strip()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,252}',host): raise ValueError('Confirm a valid storage address before discovery')
    if not smb_reachable(host): raise ValueError('SMB is not reachable at the selected address from PlexBridge (TCP 445). Check the address before changing permissions.')
    samples=[f for r in rows if r[side] for f in r[side]['files'] if f.get('size') is not None][:3]
    mappings=[]; diagnostics=[]; stages={'login':'not tested','share':'not verified'}
    if samples:
        mappings=discover_mappings(host,target.locations[0],samples,str(request.json.get('username','')),str(request.json.get('password','')),diagnostics=diagnostics,side=side,stages=stages)
    return jsonify(host=host,prefix=target.locations[0],mappings=mappings,stages=stages,
                   reason='' if mappings else ('No sample files available; confirm a manual mapping.' if not samples else ('No verified SMB mapping found. '+ ' '.join(dict.fromkeys(diagnostics)) if diagnostics else 'No verified SMB mapping found. Check credentials or use advanced settings.')))

@app.post('/storage/smb/connect')
def smb_connect():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    if running_transfer(owner): raise ValueError('Wait for the active transfer')
    source=connect(src).library.section(q['al'])
    target=connect(dst).library.section(q['bl'])
    if len(source.locations)!=1 or len(target.locations)!=1:
        raise ValueError('Direct SMB transfer currently requires single-location libraries')
    side=request.json.get('side','b')
    if side not in ('a','b'): raise ValueError('Invalid storage side')
    library=source if side=='a' else target
    config=Destination(str(request.json.get('host','')).strip(),str(request.json.get('share','')).strip(),
                       str(request.json.get('folder','')).strip(),str(request.json.get('username','')),str(request.json.get('password','')),side=side)
    try:
        samples=[f for r in rows if r[side] for f in r[side]['files'] if f.get('size') is not None][:3]
        for f in samples:
            path=config.path(relative_path(f['plex_path'],library.locations[0]))
            if config.size(path)!=f['size']:
                raise ValueError('SMB folder does not match the destination Plex library')
        if not samples and request.json.get('confirm_empty') is not True:
            raise ValueError('No sample files available: explicitly confirm the destination folder mapping')
        if side=='b': config.verify_write()
        else:
            if not samples: raise ValueError('Source verification requires sample files')
            for f in samples:
                import ntpath
                config.client.listdir(ntpath.dirname(config.path(relative_path(f['plex_path'],library.locations[0]))),**config.kw)
                with config.client.open_file(config.path(relative_path(f['plex_path'],library.locations[0])),mode='rb',**config.kw) as stream: stream.read(1)
    except Exception as exc:
        config.close()
        if isinstance(exc,ValueError): raise
        raise ValueError(storage_error(exc,'read',side)) from None
    if side=='a':
        key=smb_source_key(owner,q)
        previous=SMB_SOURCES.get(key)
        SMB_SOURCES[key]={'source':config,'prefix':library.locations[0]}
        if previous: previous['source'].close()
        return jsonify(connected=True,root=config.root)
    key=smb_key(owner,q)
    previous=SMB_DESTINATIONS.get(key)
    SMB_DESTINATIONS[key]={'destination':config,'source_prefix':source.locations[0],'source_id':q['a'],'source_library':q['al']}
    if previous: previous['destination'].close()
    return jsonify(connected=True,root=config.root,source_prefix=source.locations[0],destination_prefix=target.locations[0])

def original_stream(server,op):
    p=connect(server)
    item=p.fetchItem(int(op['rating_key']))
    part=next((part for media in item.media for part in media.parts
               if str(part.id)==op['part_id'] and part.file==op['src']),None)
    if part is None or not re.fullmatch(r'/library/parts/\d+/[^?#]*',part.key or ''):
        raise ValueError('Original media changed since comparison')
    with requests.get(p.url(part.key,includeToken=False),headers={'X-Plex-Token':p._token,'Accept-Encoding':'identity'},
                      stream=True,timeout=(10,60),allow_redirects=False) as response:
        if response.status_code!=200: raise ValueError('Plex original download failed')
        yield from response.iter_content(chunk_size=1024*1024)

def annotate_subtitles(row):
    """Compare reported external SRT descriptors only, not subtitle contents."""
    a,b=row.get('a'),row.get('b')
    row['missing_subtitles']=[]
    row['subtitle_differences']=False
    if not a or not b or a.get('kind')!='movie' or row['status']=='Ambiguous': return
    def signature(f):
        return (f.get('size'),normalized_attribute(f,'resolution'),normalized_attribute(f,'codec'),normalized_attribute(f,'audio'))
    def keys(f):
        return {s['suffix'] for s in f['external_subtitles']}
    for i,f in enumerate(a['files']):
        matches_=[g for g in b['files'] if signature(f)==signature(g)]
        if len(matches_)!=1 or f.get('external_subtitles') is None or matches_[0].get('external_subtitles') is None: continue
        missing=keys(f)-keys(matches_[0])
        if missing: row['missing_subtitles'].append({'file_index':i,'suffixes':sorted(missing)})
        if keys(f)!=keys(matches_[0]): row['subtitle_differences']=True

def plex_subtitle_candidates(part):
    """Only external SRT streams with a server-local download key."""
    results=[]
    for stream in getattr(part,'streams',[]):
        if getattr(stream,'streamType',None)!=3: continue
        key=str(getattr(stream,'key','') or '')
        if not re.fullmatch(r'/library/streams/\d+(?:\.srt)?',key): continue
        if str(getattr(stream,'codec','')).lower()!='srt': continue
        language=str(getattr(stream,'languageCode','') or 'und').lower()
        if not re.fullmatch(r'[a-z]{2,3}',language): language='und'
        suffix='.'+language
        if getattr(stream,'forced',False): suffix+='.forced'
        if getattr(stream,'hearingImpaired',False): suffix+='.sdh'
        suffix+='.srt'
        results.append({'stream_key':key,'suffix':suffix,'language':language,'forced':bool(getattr(stream,'forced',False)),'sdh':bool(getattr(stream,'hearingImpaired',False))})
    # Preserve distinct tracks even when language/flags coincide.
    seen=set()
    for sub in results:
        if sub['suffix'] in seen:
            sub['suffix']=sub['suffix'][:-4]+'.'+re.search(r'\d+',sub['stream_key']).group()+'.srt'
        seen.add(sub['suffix'])
    return results

def plex_subtitle_bytes(server,op,sub):
    p=connect(server)
    item=p.fetchItem(int(op['rating_key']))
    part=next((part for media in item.media for part in media.parts
               if str(part.id)==op['part_id'] and part.file==op['src']),None)
    if part is None or sub['stream_key'] not in {v['stream_key'] for v in plex_subtitle_candidates(part)}:
        raise ValueError('Subtitle stream changed since preview')
    limit=16*1024*1024
    data=bytearray()
    with requests.get(p.url(sub['stream_key'],includeToken=False),headers={'X-Plex-Token':p._token,'Accept-Encoding':'identity'},
                      stream=True,timeout=(10,30),allow_redirects=False) as response:
        if response.status_code!=200: raise ValueError('Plex subtitle download unavailable')
        for chunk in response.iter_content(chunk_size=65536):
            data.extend(chunk)
            if len(data)>limit: raise ValueError('Subtitle exceeds size limit')
    # Reject HTML/XML error pages or unrelated data, while preserving original encoding.
    raw=bytes(data)
    try: decoded=raw.decode('utf-16') if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else raw.decode('utf-8-sig')
    except UnicodeError: decoded=raw.decode('latin-1')
    if not re.search(r'\d{1,3}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{1,3}:\d{2}:\d{2}[,.]\d{3}',decoded):
        raise ValueError('Plex did not return valid SRT content')
    return raw

def smb_preview(q,rows,src,dst,config):
    destination=config['destination']
    source_config=SMB_SOURCES.get(smb_source_key(session.get('owner'),q)) if request.json.get('include_subtitles') else None
    include_subtitles=request.json.get('include_subtitles',True)
    plex_source=connect(src) if include_subtitles and not source_config else None
    items={}
    ops=[]; warnings=['Duplicate checks use SHA-256 during execution; existing files are never overwritten.']
    if include_subtitles and not source_config: warnings.append('Source share is optional. Plex-exposed external SRT streams will be attempted; unexposed or unavailable subtitles cannot be copied without source storage.')
    if not include_subtitles: warnings.append('External subtitle copying disabled.')
    warnings.append('XMP sidecars are not yet supported in direct SMB mode.')
    for i in request.json['indices']:
        if type(i) is not int or not 0<=i<len(rows): raise ValueError('Invalid row selection')
        r=rows[i]; a=r['a']
        if not a or r['status'] in ('Ambiguous','Unavailable file'): continue
        for fi,f in enumerate(a['files']):
            if 'files' in request.json and fi not in request.json['files'].get(str(i),[]): continue
            if f.get('size') is None: warnings.append('Unknown source size: '+f['filename']);continue
            target=destination.path(relative_path(f['plex_path'],config['source_prefix']))
            op={'src':f['plex_path'],'dst':target,'action':'verify or copy','rating_key':a['key'],'part_id':f['part_id'],'row_index':i,'file_index':fi,'size':f['size'],'subtitles':[]}
            if source_config and a.get('kind','movie')=='movie':
                source=source_config['source']
                media_path=source.path(relative_path(f['plex_path'],source_config['prefix']))
                for path,suffix,size in source.subtitles(media_path):
                    op['subtitles'].append({'src':path,'dst':str(PurePosixPath(target.replace('\\','/')).with_suffix('')) .replace('/','\\')+suffix,'suffix':suffix,'size':size,'action':'verify or copy'})
            elif plex_source and a.get('kind','movie')=='movie':
                try:
                    if a['key'] not in items: items[a['key']]=plex_source.fetchItem(int(a['key']))
                    part=next((part for media in items[a['key']].media for part in media.parts if str(part.id)==f['part_id'] and part.file==f['plex_path']),None)
                    if part is None: raise ValueError('Media part missing')
                    for sub in plex_subtitle_candidates(part):
                        op['subtitles'].append(dict(sub,src='Plex external subtitle',dst=ntpath.splitext(target)[0]+sub['suffix'],action='attempt download'))
                    if not op['subtitles']:
                        warnings.append('No downloadable external SRT streams reported by Plex for '+f['filename']+'. Embedded subtitles remain in the original file.')
                except Exception as exc:
                    app.logger.warning('Subtitle inspection failed: %s',type(exc).__name__)
                    warnings.append('Could not inspect Plex subtitles for '+f['filename']+' ('+type(exc).__name__+'); movie transfer remains available.')
            ops.append(op)
    key=secrets.token_hex(12)
    JOBS[key]={'plan_id':request.json['id'],'ops':ops,'warnings':warnings,'state':'preview','q':q,'indices':request.json['indices'],'rows':rows,'log':[],
               'smb':config,'smb_source':source_config}
    return jsonify(id=key,ops=ops,warnings=warnings)

@app.post('/preview')
def preview():
    q,rows,src,dst=plan_owned(request.json['id']); ops=[]; warnings=[]
    if running_transfer(session.get('owner')): raise ValueError('Wait for the active transfer')
    config=SMB_DESTINATIONS.get(smb_key(session.get('owner'),q))
    if request.json.get('transport')=='smb':
        if not config: raise ValueError('Connect destination SMB storage first')
        if config.get('source_id')!=q['a'] or config.get('source_library')!=q['al']: raise ValueError('Source library changed; reconnect destination storage')
        return smb_preview(q,rows,src,dst,config)
    if not src.get('root') or not dst.get('root'): raise ValueError('Configure storage on both servers and compare again before file transfers')
    if any(f.get('path') is None for r in rows for side in ('a','b') if r[side] for f in r[side]['files']): raise ValueError('Run comparison again after configuring storage')
    for i in request.json['indices']:
        r=rows[i]; a=r['a']; b=r['b']
        if not a or r['status'] in ('Ambiguous','Unavailable file'): warnings.append('Skipped: '+(a or b)['title']+' — '+r['status']); continue
        for fi,f in enumerate(a['files']):
            if 'files' in request.json and fi not in request.json['files'].get(str(i),[]): continue
            p=Path(f['path']);
            if not p.is_file(): warnings.append('Source unavailable: '+str(p)); continue
            target=Path(dst['root']).resolve()/p.relative_to(Path(src['root']).resolve())
            if b:
                candidates=[Path(g['path']) for g in b['files'] if g['size']==f['size'] and digest(p)==digest(Path(g['path']))]
                if len(candidates)>1: warnings.append('Multiple identical destinations: '+str(p)); continue
                if candidates: target=candidates[0]
            if not b or not candidates:
                # Search entire destination mount for identical media by size, including renamed files.
                matches_=[]
                for candidate in Path(dst['root']).rglob('*'):
                    if candidate.is_file() and candidate.resolve().is_relative_to(Path(dst['root']).resolve()) and candidate.stat().st_size==p.stat().st_size and digest(candidate)==digest(p): matches_.append(candidate)
                if len(matches_)>1: warnings.append('Multiple identical destinations: '+str(p)); continue
                if matches_: target=matches_[0]
            sidecars=subtitles(p) if a.get('kind','movie')=='movie' else ([x for x in p.parent.iterdir() if x.is_file() and x.suffix.lower()=='.xmp' and x.stem in (p.stem,p.name)] if a.get('kind')=='photo' else [])
            for x,y in [(p,target)]+[(x,target.with_name(target.stem+x.name[len(p.stem):])) for x in sidecars]:
                y=y.resolve()
                if not y.is_relative_to(Path(dst['root']).resolve()): raise ValueError('Destination path escapes root')
                if y.exists(): action='skip' if y.is_file() and x.stat().st_size==y.stat().st_size and digest(x)==digest(y) else 'conflict'
                else: action='copy'
                ops.append({'src':str(x),'dst':str(y),'action':action,'row_index':i,'file_index':fi,'sidecar':x!=p})
    key=secrets.token_hex(12); JOBS[key]={'plan_id':request.json['id'],'ops':ops,'warnings':warnings,'state':'preview','q':q,'indices':request.json['indices'],'rows':rows,'log':[]}; return jsonify(id=key,ops=ops,warnings=warnings)
@app.post('/run')
def run():
    job=JOBS[request.json['id']]
    if any(SERVERS[job['q'][k]]['owner']!=session.get('owner') for k in ('a','b')): abort(403)
    if job.get('smb') and SMB_DESTINATIONS.get(smb_key(session.get('owner'),job['q'])) is not job['smb']: raise ValueError('Destination connection changed; preview again')
    if job.get('smb_source') and SMB_SOURCES.get(smb_source_key(session.get('owner'),job['q'])) is not job['smb_source']: raise ValueError('Source connection changed; preview again')
    connect(SERVERS[job['q']['a']]); connect(SERVERS[job['q']['b']])
    with LOCK:
        if job['state']!='preview' or running_transfer(session.get('owner')): raise ValueError('Job already started or transfer active')
        job['state']='running'
        job['started']=time.time()
        job['outcomes']={}
        subtitle_total=sum(len(op.get('subtitles',[]))+int(bool(op.get('sidecar'))) for op in job['ops'])
        file_total=len(job['ops'])+sum(len(op.get('subtitles',[])) for op in job['ops'])
        job['progress']={'media_total':file_total-subtitle_total,'subtitle_total':subtitle_total,'unknown_sizes':0,'phase':'verifying server ownership','index':0,'total':file_total,'current':'','bytes':0,'size':None,'finished_bytes':0,'total_bytes':None,'copied':0,'skipped':0,'failed':0,'subtitle_copied':0,'subtitle_skipped':0,'subtitle_failed':0,'scan':'not requested','speed':0}
    def worker():
        import ntpath
        progress=job['progress']
        sizes=[]
        for op in job['ops']:
            try: sizes.append(op['size'] if 'size' in op else Path(op['src']).stat().st_size)
            except OSError: sizes.append(None)
        subtitle_sizes=[sub.get('size') for op in job['ops'] for sub in op.get('subtitles',[])]
        progress['unknown_sizes']=sum(v is None for v in sizes+subtitle_sizes)
        progress['total_bytes']=sum(v or 0 for v in sizes+subtitle_sizes)
        file_number=0
        def finish_file(size):
            progress.update(finished_bytes=progress['finished_bytes']+(size or 0),bytes=0,speed=0)
        def begin_file(name,size,phase='preparing file'):
            nonlocal file_number,copy_started,last_update
            file_number+=1;copy_started=time.monotonic();last_update=0
            progress.update(index=file_number,current=ntpath.basename(name),phase=phase,bytes=0,size=size,speed=0)
            job['log'].append('Starting: '+name)
        last_update=0
        copy_started=time.monotonic()
        def update(phase,size):
            nonlocal last_update
            now=time.monotonic()
            if phase==progress['phase'] and now-last_update<0.25: return
            last_update=now
            progress.update(phase=phase,bytes=size,speed=round(size/max(now-copy_started,0.001)) if phase=='copying' else 0)

        try:
            connect(SERVERS[job['q']['a']]); connect(SERVERS[job['q']['b']])
        except Exception:
            job['log'].append('Server ownership verification failed'); progress['phase']='failed'; job['finished']=time.time(); job['state']='failed'; return
        failed=False
        for index,op in enumerate(job['ops']):
            begin_file(op['dst'],sizes[index])
            actual=op['dst']
            media_ok=False
            sidecar=bool(op.get('sidecar'))
            try:
                if op['action']=='conflict': raise ValueError('Conflict not overwritten')
                if job.get('smb'):
                    destination=job['smb']['destination']
                    result,actual=destination.publish(op['dst'],original_stream(SERVERS[job['q']['a']],op),op['size'],progress=update)
                else: result=copy_verified(Path(op['src']),Path(op['dst']),update)
                job['outcomes'][index]={'result':result,'actual':str(actual)}
                progress['copied' if result=='copied' else 'skipped']+=1
                if sidecar: progress['subtitle_copied' if result=='copied' else 'subtitle_skipped']+=1
                job['log'].append(result+': '+str(actual))
                media_ok=True
            except Exception as e:
                job['outcomes'][index]={'result':'failed'}
                failed=True;progress['failed']+=1
                if sidecar: progress['subtitle_failed']+=1
                job['log'].append(type(e).__name__+': '+op['dst'])
            finish_file(sizes[index])
            for sub in op.get('subtitles',[]):
                target=ntpath.splitext(actual)[0]+sub['suffix']
                size=sub.get('size')
                begin_file(target,size,'preparing subtitle')
                try:
                    if not media_ok: raise ValueError('Parent movie transfer failed')
                    if sub.get('stream_key'):
                        update('downloading subtitle',0)
                        raw=plex_subtitle_bytes(SERVERS[job['q']['a']],op,sub)
                        if size is None:
                            progress['total_bytes']+=len(raw)
                            progress['unknown_sizes']-=1
                        else: progress['total_bytes']+=len(raw)-size
                        size=len(raw);progress['size']=size
                        outcome=destination.publish(target,iter((raw,)),size,sidecar=True,progress=update)
                    else:
                        outcome=destination.publish(target,job['smb_source']['source'].read_chunks(sub['src']),size,sidecar=True,progress=update)
                    progress['copied' if outcome=='copied' else 'skipped']+=1
                    progress['subtitle_copied' if outcome=='copied' else 'subtitle_skipped']+=1
                    job['log'].append(outcome+': '+target)
                except Exception as e:
                    failed=True;progress['failed']+=1;progress['subtitle_failed']+=1
                    job['log'].append('Subtitle transfer failed ('+type(e).__name__+'): '+target)
                finish_file(size)
        progress.update(phase='requesting Plex library scan',scan='requesting',current='')
        try:
            connect(SERVERS[job['q']['b']]).library.section(job['q']['bl']).update()
            progress['scan']='requested; Plex may still be scanning'
        except Exception: failed=True; progress['scan']='request failed'; job['log'].append('Plex scan request failed')
        # Metadata belongs to the Plex library item, not the movie file.
        metadata_tasks={}
        for n,op in enumerate(job['ops']):
            outcome=job['outcomes'].get(n,{})
            if op.get('sidecar') or outcome.get('result') not in ('copied','identical') or 'row_index' not in op: continue
            metadata_tasks.setdefault(op['row_index'],[]).append((outcome['actual'],sizes[n]))
        plan=PLANS.get(job.get('plan_id'))
        if plan:
            _,plan_rows=plan
            metadata_tasks={i:expected for i,expected in metadata_tasks.items() if plan_rows[i].get('a',{}).get('kind')=='movie'}
        else: metadata_tasks={}
        if metadata_tasks:
            progress.update(phase='preserving date added and watched status',metadata_total=len(metadata_tasks),metadata_done=0,metadata_failed=0)
            deadline=time.monotonic()+180
            try:
                source_server=SERVERS[job['q']['a']];destination_server=SERVERS[job['q']['b']]
                sp=connect(source_server);section=connect(destination_server).library.section(job['q']['bl'])
                while metadata_tasks:
                    for i,expected in list(metadata_tasks.items()):
                        a=plan_rows[i]['a']
                        try:
                            target=find_metadata_target(destination_server,section,a,expected)
                            if target is None: continue
                            source=sp.fetchItem(int(a['key']))
                            errors=sync_movie_metadata(source,target)
                            if errors:
                                failed=True;progress['metadata_failed']+=1
                                job['log'].append('Metadata: '+a['title']+' — '+'; '.join(errors))
                            else:
                                progress['metadata_done']+=1
                                job['log'].append('Metadata verified: '+a['title']+' — date added and watched status')
                        except Exception as e:
                            failed=True;progress['metadata_failed']+=1
                            job['log'].append('Metadata failed: '+a['title']+' ('+type(e).__name__+')')
                        metadata_tasks.pop(i)
                    if not metadata_tasks or time.monotonic()>=deadline: break
                    time.sleep(5)
            except Exception:
                job['log'].append('Unable to connect for metadata updates')
            for i in metadata_tasks:
                failed=True;progress['metadata_failed']+=1
                job['log'].append('Metadata pending: '+plan_rows[i]['a']['title']+' — use Sync date added & watched after Plex recognizes the movie')
        progress['phase']='completed with issues' if failed else 'completed'
        job['finished']=time.time()
        job['state']='completed with issues' if failed else 'completed'
    threading.Thread(target=worker,daemon=True).start(); return jsonify(ok=True)
@app.get('/job/<key>')
def job(key):
    j=JOBS[key]
    if SERVERS[j['q']['a']]['owner']!=session.get('owner'): abort(403)
    return jsonify(state=j['state'],log=j['log'],progress=j.get('progress'),started=j.get('started'),finished=j.get('finished'))

@app.post('/transfer/reconcile')
def reconcile_transfer():
    j=JOBS[request.json['id']]
    plan=j.get('plan_id')
    if not plan: raise ValueError('This transfer predates incremental comparison support')
    q,rows,src,dst=plan_owned(plan)
    if j['state'] in ('preview','running'): raise ValueError('Transfer is not complete')
    if running_transfer(session.get('owner')): raise ValueError('Another transfer is running')
    if q.get('exact') or any(rows[i]['a'].get('kind','movie')!='movie' for i in j['indices'] if rows[i]['a']):
        return jsonify(plan_id=plan,updates=[],pending=0,notice='Incremental refresh currently supports non-exact movie comparisons only.')
    section=connect(dst).library.section(q['bl'])
    updates=[]; pending=0
    for i in j['indices']:
        old=rows[i]; a=old['a']
        if not a: continue
        successes={}; retry=set()
        for n,op in enumerate(j['ops']):
            if op.get('row_index')!=i: continue
            outcome=j.get('outcomes',{}).get(n,{})
            fi=op['file_index']
            if outcome.get('result') not in ('copied','identical'): retry.add(fi)
            elif not op.get('sidecar'): successes[fi]=outcome['actual']
        if not successes:
            updates.append({'index':i,'row':old,'retry':sorted(retry)})
            continue
        try:
            # Search only the affected title, plus the previous destination record.
            # Use the same identity rules as the full comparison.
            found={str(m.ratingKey):m for m in section.search(title=a['title'])}
            if old['b']:
                try:
                    m=section.fetchItem(int(old['b']['key']))
                    found[str(m.ratingKey)]=m
                except Exception: pass
            candidates=inventory(dst,q['bl'],section,items=list(found.values()))
            fresh=compare([a],candidates)[0]
            fresh['source_candidates']=source_candidates(fresh)
            # Confirm copied versions by recognized destination filename and size.
            import ntpath
            confirmed={fi for fi,path in successes.items() if fresh['b'] and any(
                f['filename'].casefold()==ntpath.basename(path).casefold() and f['size']==a['files'][fi]['size']
                for f in fresh['b']['files'])}
            waiting=set(successes)-confirmed
            if waiting:
                pending+=1
                fresh['status']='Awaiting Plex library scan' if fresh['status']!='Ambiguous' else 'Ambiguous'
            fresh['source_candidates']=sorted((set(fresh['source_candidates'])-set(successes))|retry)
            fresh['awaiting_scan']=sorted(waiting)
            check_movie_storage([fresh],q,src,dst,session.get('owner'))
            annotate_subtitles(fresh)
            rows[i]=fresh
            updates.append({'index':i,'row':fresh,'retry':sorted(retry),'confirmed':sorted(confirmed),'copied':sorted(successes)})
        except Exception:
            pending+=1
            fresh=dict(old,status='Awaiting Plex library scan',awaiting_scan=sorted(successes),
                       source_candidates=sorted((set(source_candidates(old))-set(successes))|retry))
            check_movie_storage([fresh],q,src,dst,session.get('owner'))
            rows[i]=fresh
            updates.append({'index':i,'row':fresh,'retry':sorted(retry),'copied':sorted(successes)})
    # Count newly recognized records without counting duplicate matches twice.
    # Source count stays unchanged; destination count is a delta from the original snapshot.
    return jsonify(plan_id=plan,updates=updates,pending=pending)

@app.get('/transfer/history')
def transfer_history():
    owner=session.get('owner')
    return jsonify([{'id':key,'state':j['state'],'progress':j.get('progress'),'started':j.get('started'),'finished':j.get('finished')} for key,j in list(JOBS.items()) if j.get('started') and SERVERS.get(j['q']['a'],{}).get('owner')==owner][::-1])
@app.post('/collections')
def collections():
    q,rows=PLANS[request.json['id']]; connect(SERVERS[q['a']]); section=connect(SERVERS[q['b']]).library.section(q['bl']);
    if section.type!='movie': raise ValueError('Music collection and playlist migration is not yet supported')
    dest=inventory(SERVERS[q['b']],q['bl']); existing={c.title:c for c in section.collections()}; report=[]
    for i in request.json['indices']:
        a=rows[i]['a']
        if not a: continue
        candidates=[b for b in dest if matches(a,b)]
        if len(candidates)!=1: report.append('Unmatched: '+a['title']); continue
        item=section._server.fetchItem(int(candidates[0]['key']))
        for name in a['collections']:
            c=existing.get(name)
            if c is None: existing[name]=section.createCollection(name,items=[item]); report.append('Created '+name)
            elif c.smart: report.append('Smart collection skipped: '+name)
            elif name not in candidates[0]['collections']: c.addItems([item]); report.append('Added '+a['title']+' to '+name)
    return jsonify(report)
if __name__=='__main__':
    threading.Thread(target=reap_sessions,daemon=True).start()
    app.run(host='127.0.0.1',port=8765,threaded=True)

