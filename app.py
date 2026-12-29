import os, json, hashlib, shutil, tempfile, threading, socket, secrets, time, stat, sys
from pathlib import Path, PurePosixPath
from update_manager import GitUpdater, UpdateError, running_revision, use_managed_runtime
APP_ROOT=Path(__file__).resolve().parent
if __name__=='__main__': use_managed_runtime(APP_ROOT)
from flask import Flask, request, render_template_string, jsonify, abort, session, Response
import re
import base64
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
import comparison_store as comparison_store
from urllib.parse import urlsplit
SMB_DESTINATIONS={}
SMB_SOURCES={}
COMPARISONS={}
COMPARE_JOBS={}
LOGIN=LoginRegistry()
SESSION_LOCK=threading.RLock()
LAST_ACTIVE={}; SESSION_TIMEOUT={}; ACTIVE_REQUESTS={}; STREAMS={}
DEFAULT_TIMEOUT=60
LOCAL_PREVIEW_LIMIT=threading.BoundedSemaphore(2)
UPDATE_BOOT=secrets.token_hex(12)
UPDATE_REVISION=running_revision(APP_ROOT)
UPDATE_STATE={'state':'idle','phase':''}
UPDATE_BUSY=False
UPDATE_ACTIVE_REQUESTS=0
UPDATE_RESTART=None
UPDATE_GIT_LOCK=threading.Lock()
UPDATE_PASSIVE={'update_status','session_status','job','comparison_status','static'}
UPDATE_ROUTES={'update_check','update_install','update_status'}

def update_local_request():
    # The updater controls executable code on the host; expose it only at the
    # application's loopback address (including a local SSH-tunnel URL).
    try:
        host=urlsplit('//'+request.host).hostname
        if not ipaddress.ip_address(request.remote_addr or '').is_loopback or host not in ('localhost','127.0.0.1','::1'):
            return False
        origin=request.headers.get('Origin')
        return not origin or origin==request.host_url.rstrip('/')
    except (ValueError,TypeError):
        return False

def update_operation_active():
    return bool(UPDATE_ACTIVE_REQUESTS or COMPARISONS or any(j.get('state')=='running' for j in list(JOBS.values())) or any(STREAMS.values()))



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

def comparison_movie_details(section,items,batch_size=40,progress=None):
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
            if progress: progress(len(hydrated),len(items))
        except Exception as exc:
            app.logger.info('Batch movie metadata unavailable (%s); using standard retrieval',type(exc).__name__)
            hydrated.extend(items[start:]); fallbacks+=len(items)-start; break
    app.logger.info('Comparison movie detail batches: %d requests, %d item fallbacks',batches,fallbacks)
    return hydrated

def inventory(s,library,section=None,progress=None,items=None,batch_details=False,database_only=False,cache_scope=None,detail_progress=None,refresh_cache=False):
    section=section if section is not None else connect(s).library.section(library)
    rows=[]
    started=time.monotonic()
    items=library_items(section) if items is None else items
    app.logger.info('Comparison library retrieval: %d entries in %.2fs',len(items),time.monotonic()-started)
    started=time.monotonic()
    cached={}; records=[]; hits={}; fingerprints={}
    if cache_scope:
        try: cached={} if refresh_cache else comparison_store.load_cache(*cache_scope)
        except Exception: app.logger.warning('Comparison cache unavailable')
        for item in items:
            k=str(item.ratingKey); f=comparison_store.fingerprint(item)
            fingerprints[k]=f
            if f and k in cached and cached[k][0]==f: hits[k]=cached[k]
    if batch_details and section.type=='movie':
        changed=[m for m in items if str(m.ratingKey) not in hits]
        hydrated=comparison_movie_details(section,changed,progress=detail_progress)
        by_key={str(m.ratingKey):m for m in hydrated}
        items=[by_key.get(str(m.ratingKey),m) for m in items]
    if progress: progress(0,len(items))
    for m in items:
        k=str(m.ratingKey)
        if k in hits:
            f,updated,row=hits[k]
            rows.append(row); records.append((k,f,updated,row))
            if progress and (len(rows)%25==0 or len(rows)==len(items)): progress(len(rows),len(items))
            continue
        # Full detail responses have optional empty fields; avoid repeated lazy
        # reloads for fields that do not apply to movies.
        if batch_details and section.type=='movie' and getattr(m,'_autoReload',True):
            m=m._server.fetchItem(int(m.ratingKey),params={'includeGuids':1})
            m._autoReload=False
        files=[]
        for media in m.media:
            for part in media.parts:
                p=(Path(s['root']).joinpath(*relative_path(part.file,s['prefix'])) if database_only else mapped(part.file,s)) if s.get('root') else None
                files.append({'part_id':str(part.id), 'plex_path':part.file, 'duration':getattr(part,'duration',None) or getattr(media,'duration',None), 'filename':str(part.file or '').replace('\\','/').rsplit('/',1)[-1],'path':str(p) if p else None,'size':(p.stat().st_size if p.is_file() else None) if p and not database_only else getattr(part,'size',None),'resolution':getattr(media,'videoResolution',None),'codec':getattr(media,'videoCodec',None),'audio':getattr(media,'audioCodec',None),'bitrate':getattr(media,'bitrate',None),'container':getattr(media,'container',None),'width':getattr(media,'width',None),'height':getattr(media,'height',None),'sample_rate':next((getattr(st,'samplingRate',None) for st in getattr(part,'streams',[]) if getattr(st,'streamType',None)==2),None),'bit_depth':next((getattr(st,'bitDepth',None) for st in getattr(part,'streams',[]) if getattr(st,'streamType',None)==2),None)})
                if section.type=='movie':
                    raw=getattr(part,'_data',None)
                    files[-1]['external_subtitles']=plex_subtitle_candidates(part) if raw is not None and raw.findall('Stream') else None
        rows.append({'key':str(m.ratingKey),'title':m.title,'kind':{'artist':'track','photo':'photo'}.get(section.type,'movie'),'date_taken':str(getattr(m,'originallyAvailableAt',None) or ''),'artist':getattr(m,'originalTitle',None) or getattr(m,'grandparentTitle',''),'album_artist':getattr(m,'grandparentTitle',''),'album':getattr(m,'parentTitle',''),'track':getattr(m,'index',None),'disc':getattr(m,'parentIndex',None),'year':getattr(m,'year',None),'edition':getattr(m,'editionTitle',None) or '', 'ids':sorted(g.id for g in (getattr(m,'guids',None) or [])), 'files':files,'collections':sorted(c.tag for c in (getattr(m,'collections',None) or [])),'summary':getattr(m,'summary',None) or '', 'watched':bool(getattr(m,'viewCount',0)), 'added':m.addedAt.isoformat() if getattr(m,'addedAt',None) else None})
        if progress and (len(rows)%25==0 or len(rows)==len(items)): progress(len(rows),len(items))
        if cache_scope and fingerprints.get(k):
            records.append((k,fingerprints[k],time.time(),rows[-1]))
    if cache_scope:
        try: comparison_store.save_cache(*cache_scope,records)
        except Exception: app.logger.warning('Could not save comparison cache')
        app.logger.info('Comparison cache: %d reused / %d entries',len(hits),len(items))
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
def movie_match_reason(a,b,tentative=False):
    if a.get('kind','movie')!='movie' or b.get('kind','movie')!='movie': return None
    hashes={f['sha256'] for f in a['files'] if f.get('sha256')}
    if any(f.get('sha256') in hashes for f in b['files'] if f.get('sha256')): return 'Matching file SHA-256'
    if tentative: return 'Same filename and byte size; Plex identity differs'
    if a['edition'].casefold()==b['edition'].casefold():
        if set(a['ids'])&set(b['ids']): return 'Shared Plex movie identifier'
        if (not a['ids'] or not b['ids']) and a['title'].casefold()==b['title'].casefold() and a['year']==b['year']:
            return 'Same Plex title and release year'
    return 'Matching filename, size and title or identifier'

def movie_filename_words(f):
    # Ignore common release suffixes so encodes of the same title are not
    # confused with different movies. Use only local Plex inventory strings.
    stem=Path(str(f.get('filename') or '')).stem.casefold()
    stem=re.split(r'(?<![a-z0-9])(?:19\d{2}|20\d{2}|480p|720p|1080p|2160p|4k|bluray|brrip|webrip|web[._ -]?dl|x26[45]|h26[45]|hevc)(?![a-z0-9])',stem,maxsplit=1)[0]
    ignore={'the','and','for','with','from','extended','edition','version','director','cut','theatrical','special','final','unrated','remastered','hd','uhd','dvd','rip'}
    return {w for w in re.findall(r'[^\W\d_]+',stem) if len(w)>=3 and w not in ignore}

def movie_filename_year(f):
    stem=Path(str(f.get('filename') or '')).stem.casefold()
    # Only a trailing year or a year followed by common release tags; don't
    # interpret a four-digit number at the beginning of a movie title as a year.
    year=re.search(r'[.(_ -]((?:19|20)\d{2})(?=[)\] ._-]*(?:$|480p|720p|1080p|2160p|4k|hd(?:[. _-]|$)|bluray|brrip|webrip|web[._ -]?dl|x26[45]|h26[45]))',stem)
    return int(year.group(1)) if year else None

def movie_identity_warning(a,b):
    if a.get('kind','movie')!='movie' or b.get('kind','movie')!='movie': return None
    if not a.get('files') or not b.get('files'): return None
    for f in a['files']:
        for g in b['files']:
            if f.get('sha256') and f['sha256']==g.get('sha256'): return None
            if possible_movie_file(f,g): return None
    years_a=[movie_filename_year(f) for f in a['files']]
    years_b=[movie_filename_year(f) for f in b['files']]
    if all(x and y and x!=y for x in years_a for y in years_b):
        return 'The filenames contain different release years. Preview both movies before deciding.'
    words_a=[movie_filename_words(f) for f in a['files']]
    words_b=[movie_filename_words(f) for f in b['files']]
    # Require descriptive, completely disjoint names across all available
    # versions. A rename or alternate language is not proof of different content.
    if all(len(x)>=2 and len(y)>=2 and not x&y for x in words_a for y in words_b):
        return 'The media filenames suggest different movie titles. Preview both files before deciding.'
    # Inconsistent known release years may indicate a wrongly matched remake.
    if a.get('year') and b.get('year') and a['year']!=b['year'] and all(x and y and not x&y for x in words_a for y in words_b):
        return 'The release years and media filenames disagree. Review both movies.'
    return None

def match_scope(q):
    sides=[(str(SERVERS[q[k]]['connection'].machineIdentifier),str(q[k+'l'])) for k in ('a','b')]
    return json.dumps(sorted(sides),ensure_ascii=False),sides

def match_pair(sides,a,b):
    # A corrected Plex match or changed media parts invalidates a prior decision.
    # Watch state, added date and file checksums do not change movie identity.
    def identity(side,m):
        paths=sorted((str(f.get('part_id') or ''),str(f.get('plex_path') or f.get('filename') or ''),str(f.get('size') if f.get('size') is not None else '')) for f in m.get('files',[]))
        return [side,str(m['key']),sorted(m.get('ids',[])),m.get('title'),m.get('year'),m.get('edition'),paths]
    value=sorted([identity(sides[0],a),identity(sides[1],b)],key=lambda x:x[0])
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def match_decider(q,owner):
    account=LOGIN.stable_account(owner)
    if not account: return lambda a,b:None
    scope,sides=match_scope(q)
    decisions=comparison_store.load_match_decisions(account,scope)
    return (lambda a,b:decisions.get(match_pair(sides,a,b))) if decisions else (lambda a,b:None)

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
    if not a or row.get('identity_warning'): return []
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

def compare(a,b,progress=None,check_sidecars=False,decide=None):
    result=[]; used=set()
    decide=decide or (lambda a,b:None)
    index={}
    for j,y in enumerate(b):
        for key in match_index_keys(y): index.setdefault(key,[]).append(j)
    for i,x in enumerate(a):
        possible=set()
        for key in match_index_keys(x): possible.update(index.get(key,()))
        candidates=[b[j] for j in sorted(possible) if decide(x,b[j])!='separate' and matches(x,b[j])]
        tentative=False; details=[]; warning=None; reason=None; decision=None
        if not candidates and x.get('kind','movie')=='movie':
            candidates=[b[j] for j in sorted(possible) if b[j].get('kind','movie')=='movie' and decide(x,b[j])!='separate' and
                        any(possible_movie_file(f,g) for f in x['files'] for g in b[j]['files'])]
            tentative=bool(candidates)
        if len(candidates)>1: status='Ambiguous'; y=None; used.update(z['key'] for z in candidates)
        elif not candidates: status='Source only'; y=None
        else:
            y=candidates[0]; used.add(y['key'])
            status,_,details=media_evidence(x['files'],y['files'])
            reason=movie_match_reason(x,y,tentative)
            decision=decide(x,y)
            warning=movie_identity_warning(x,y) if decision!='confirm' else None
            if warning: status='Possible incorrect match'
            elif tentative: status='Needs verification'
            if status in ('Probable match','Identical'):
                if check_sidecars and all(f.get('path') for f in x['files']+y['files']) and sorted((p.name[len(Path(f['path']).stem):],p.stat().st_size) for f in x['files'] for p in subtitles(Path(f['path'])))!=sorted((p.name[len(Path(f['path']).stem):],p.stat().st_size) for f in y['files'] for p in subtitles(Path(f['path']))): status='Subtitle differences'
                elif x['collections']!=y['collections'] or x['summary']!=y['summary'] or x.get('watched')!=y.get('watched') or x.get('added')!=y.get('added'): status='Metadata differs'
        result.append({'a':x,'b':y,'status':status,'file_differences':details if y else [],'identity_unconfirmed':bool((tentative or warning) and y),'identity_warning':warning,'match_reason':reason,'match_decision':decision})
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
    return any(j['state']=='running' and SERVERS.get(j['q']['a'],{}).get('owner')==owner for j in list(JOBS.values()))

def running_comparison(owner):
    return any(k[0]==owner for k in list(COMPARISONS))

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
    COMPARE_JOBS.pop(owner,None)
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
            and not ACTIVE_REQUESTS.get(owner) and not running_transfer(owner) and not running_comparison(owner))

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
    global UPDATE_ACTIVE_REQUESTS
    if request.method=='POST' and (not session.get('csrf') or request.headers.get('X-CSRF')!=session.get('csrf')): abort(403)
    owner=session.get('owner')
    endpoint=request.endpoint
    callbacks=[]
    with SESSION_LOCK:
        if endpoint in UPDATE_ROUTES and not update_local_request():
            return jsonify(error='Updates are available only at the local PlexBridge address or through a local SSH tunnel.'),403
        if UPDATE_BUSY and endpoint not in UPDATE_PASSIVE:
            return jsonify(error='PlexBridge is installing an update. Wait for it to restart.'),503
        if endpoint not in UPDATE_PASSIVE and endpoint!='update_install':
            from flask import g
            UPDATE_ACTIVE_REQUESTS+=1
            g.update_active=True
        if expired(owner): callbacks=clear_owner(owner)
        signed=LOGIN.owns_session(owner)
        if signed and endpoint not in ('session_status','logout','job','comparison_status','media_preview','static','home'):
            LAST_ACTIVE[owner]=time.monotonic()
        if signed and endpoint not in ('session_status','logout','job','comparison_status','media_preview','static','home'):
            ACTIVE_REQUESTS[owner]=ACTIVE_REQUESTS.get(owner,0)+1
            from flask import g
            g.active_owner=owner
    close_streams(callbacks)
    if endpoint not in ('home','discovery','login_start','login_poll','session_status','static') and endpoint not in UPDATE_ROUTES and not signed:
        return jsonify(error='Plex session expired or signed out'),401

@app.teardown_request
def finish_request(error):
    global UPDATE_ACTIVE_REQUESTS
    from flask import g
    if getattr(g,'update_active',False):
        with SESSION_LOCK: UPDATE_ACTIVE_REQUESTS=max(0,UPDATE_ACTIVE_REQUESTS-1)
        g.update_active=False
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
                       running=running_transfer(owner),busy=bool(ACTIVE_REQUESTS.get(owner)) or running_comparison(owner))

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
        if running_transfer(owner) or running_comparison(owner) or ACTIVE_REQUESTS.get(owner):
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
    session.setdefault('owner',secrets.token_hex(24)); session.setdefault('csrf',secrets.token_hex(24)); return render_template_string(Path(__file__).with_name('index.html').read_text(encoding='utf-8'),csrf=session['csrf'],revision=UPDATE_REVISION[:8] if UPDATE_REVISION else '')
@app.get('/update/status')
def update_status():
    with SESSION_LOCK:
        result=dict(UPDATE_STATE,boot=UPDATE_BOOT,revision=UPDATE_REVISION,supported=UPDATE_RESTART is not None)
    response=jsonify(result)
    response.headers['Cache-Control']='no-store'
    return response

@app.post('/update/check')
def update_check():
    if UPDATE_RESTART is None:
        return jsonify(error='Start PlexBridge with python app.py to use automatic updates.'),409
    try:
        with UPDATE_GIT_LOCK:
            result=GitUpdater(APP_ROOT).check()
        if UPDATE_REVISION!=result['current']:
            return jsonify(error='The checkout changed since PlexBridge started. Restart PlexBridge once, then check again.'),409
        return jsonify(dict(result,boot=UPDATE_BOOT))
    except UpdateError as exc: return jsonify(error=str(exc)),409

@app.post('/update/install')
def update_install():
    global UPDATE_BUSY
    if UPDATE_RESTART is None:
        return jsonify(error='Start PlexBridge with python app.py to use automatic updates.'),409
    candidate=request.get_json(silent=True)
    if not isinstance(candidate,dict) or candidate.get('current')!=UPDATE_REVISION or not isinstance(candidate.get('latest'),str):
        return jsonify(error='Check for updates again.'),400
    with SESSION_LOCK:
        if UPDATE_BUSY or update_operation_active():
            return jsonify(error='Finish active comparisons, transfers, metadata updates and previews before installing.'),409
        UPDATE_BUSY=True
        UPDATE_STATE.update(state='running',phase='Preparing update…',target=candidate['latest'])
        UPDATE_STATE.pop('error',None)
    def progress(phase):
        with SESSION_LOCK: UPDATE_STATE.update(phase=phase)
    def worker():
        global UPDATE_BUSY
        try:
            with UPDATE_GIT_LOCK:
                interpreter=GitUpdater(APP_ROOT).install(candidate,progress)
            with SESSION_LOCK: UPDATE_STATE.update(state='restarting',phase='Update installed. Restarting PlexBridge…')
            UPDATE_RESTART(interpreter)
        except Exception as exc:
            app.logger.exception('PlexBridge update failed')
            with SESSION_LOCK:
                UPDATE_BUSY=False
                UPDATE_STATE.update(state='failed',error=str(exc) if isinstance(exc,UpdateError) else 'Update failed. Review the PlexBridge host log.')
    try: threading.Thread(target=worker,daemon=True).start()
    except Exception:
        with SESSION_LOCK:
            UPDATE_BUSY=False
            UPDATE_STATE.update(state='failed',error='Could not start update.')
        return jsonify(error='Could not start update.'),500
    return jsonify(ok=True,boot=UPDATE_BOOT,target=candidate['latest']),202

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
    registration=dict(id=key,name=p.friendlyName,libraries=[l.title for l in sections if root is None or (q['prefix'] in l.locations and len(l.locations)==1)],library_types={l.title:l.type for l in sections},storage=bool(root))
    SERVERS[key]['registration']=registration
    return jsonify(registration)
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
def mark_previous_transfers(rows,q,jobs):
    known=set()
    for job in jobs:
        if job.get('state') not in ('completed','completed with issues'): continue
        if any(job['q'].get(k)!=q.get(k) for k in ('a','b','al','bl')): continue
        for n,op in enumerate(job['ops']):
            if op.get('sidecar') or job.get('outcomes',{}).get(n,{}).get('result') not in ('copied','identical'): continue
            if op.get('rating_key') and op.get('part_id'):
                known.add((op['rating_key'],op['part_id'],op.get('plex_path',op.get('src')),op.get('size')))
    for row in rows:
        a=row.get('a')
        if not a or row['status']=='Ambiguous': continue
        previous=[i for i in row.get('source_candidates',[]) if
                  (a['key'],a['files'][i].get('part_id'),a['files'][i].get('plex_path'),a['files'][i].get('size')) in known]
        if previous:
            row['source_candidates']=[i for i in row['source_candidates'] if i not in previous]
            row['awaiting_scan']=previous
            if not row['source_candidates']: row['status']='Awaiting Plex library scan'

def compare_request(q,owner,progress):
    if running_transfer(owner): raise ValueError('Wait for the active transfer to finish before comparing')
    if SERVERS[q['a']]['connection'].machineIdentifier == SERVERS[q['b']]['connection'].machineIdentifier: raise ValueError('Choose two different Plex servers')
    sa,sb=SERVERS[q['a']],SERVERS[q['b']]
    if any(s['owner']!=owner for s in (sa,sb)): abort(403)
    progress('Verifying Plex server ownership')
    account=LOGIN.stable_account(owner)
    from concurrent.futures import ThreadPoolExecutor
    def load(side,server,library):
        started=time.monotonic()
        section=connect(server).library.section(library)
        app.logger.info('Comparison %s ownership and library lookup: %.2fs',side,time.monotonic()-started)
        label='Source' if side=='a' else 'Destination'
        progress(label+': reading Plex library')
        cache_scope=None
        if account and section.type=='movie' and not q.get('exact'):
            cache_scope=(account,json.dumps([server['connection'].machineIdentifier,str(section.key),server.get('prefix'),server.get('root')]))
        items=inventory(server,library,section,batch_details=True,database_only=not q.get('exact'),cache_scope=cache_scope,refresh_cache=bool(q.get('full')),
                        progress=lambda n,t:progress(f'{label}: processing records {n}/{t}',side,n,t),
                        detail_progress=lambda n,t:progress(f'{label}: retrieving changed details {n}/{t}'))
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
    rows=compare(a,b,progress=lambda n,t:progress(f'Matching library entries {n}/{t}'),decide=match_decider(q,owner))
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
                if not same: r['status']='Possible incorrect match' if r.get('identity_warning') else 'Different files'
                else:
                    r.update(identity_unconfirmed=False,identity_warning=None,match_reason='Matching file SHA-256')
                    sa=sorted((p.name[len(f.stem):],digest(p)) for f in af for p in subtitles(f)); sb=sorted((p.name[len(f.stem):],digest(p)) for f in bf for p in subtitles(f))
                    r['status']='Subtitle differences' if sa!=sb else ('Metadata differs' if r['a']['collections']!=r['b']['collections'] or r['a']['summary']!=r['b']['summary'] or r['a'].get('watched')!=r['b'].get('watched') or r['a'].get('added')!=r['b'].get('added') else 'Identical')
        app.logger.info('Comparison exact checksum pass: %.2fs',time.monotonic()-started)
    started=time.monotonic()
    for r in rows:
        r['source_candidates']=source_candidates(r,bool(q.get('exact')))
        annotate_subtitles(r)
    if ta=='movie' and not q.get('exact'):
        mark_previous_transfers(rows,q,JOBS.values())
    progress('Preparing comparison results')
    key=secrets.token_hex(12); PLANS[key]=(q,rows)
    result=dict(id=key,rows=rows,counts={'a':len(a),'b':len(b)})
    if account:
        try:
            comparison_store.save_snapshot(account,dict(result=dict(result,id=None), libraries=[q['al'],q['bl']], machines=[sa['connection'].machineIdentifier,sb['connection'].machineIdentifier],media_type=ta,exact=bool(q.get('exact'))))
        except Exception: app.logger.warning('Could not save comparison snapshot')
    response=jsonify(result)
    app.logger.info('Comparison result preparation: %.2fs',time.monotonic()-started)
    return response
@app.post('/compare')
def comparison():
    q=request.json; owner=session.get('owner')
    token=secrets.token_hex(16)
    key=(owner,token)
    with LOCK:
        if running_transfer(owner) or running_comparison(owner): raise ValueError('A comparison or transfer is already running')
        COMPARISONS[key]=True
    started=time.monotonic()
    def progress(phase,*args):
        app.logger.info('Comparison stage: %s (%.2fs elapsed)',phase,time.monotonic()-started)
    try: return compare_request(q,owner,progress)
    finally:
        app.logger.info('Comparison request finished in %.2fs',time.monotonic()-started)
        with LOCK: COMPARISONS.pop(key,None)

@app.post('/compare/start')
def start_comparison():
    q=dict(request.json); owner=session['owner']
    if any(SERVERS.get(q.get(k),{}).get('owner')!=owner for k in ('a','b')): abort(403)
    token=secrets.token_hex(16); key=(owner,token)
    with LOCK:
        if running_transfer(owner) or running_comparison(owner): raise ValueError('Wait for the active operation to finish')
        COMPARISONS[key]=True
        state={'token':token,'state':'running','phase':'Starting comparison','q':q,'progress':{}}
        COMPARE_JOBS[owner]=state
    def progress(phase,side=None,n=None,total=None):
        with LOCK:
            state['phase']=phase
            if side: state['progress'][side]={'done':n,'total':total}
    def worker():
        try:
            with app.app_context():
                result=compare_request(q,owner,progress).get_json()
            with SESSION_LOCK:
                LAST_ACTIVE[owner]=time.monotonic()
                with LOCK:
                    COMPARISONS.pop(key,None)
                    state.update(state='completed',result=result,phase='Comparison finished')
        except Exception as exc:
            app.logger.exception('Background comparison failed')
            with LOCK: state.update(state='failed',error=str(exc) if isinstance(exc,ValueError) else 'Comparison failed ('+type(exc).__name__+')')
            with SESSION_LOCK:
                LAST_ACTIVE[owner]=time.monotonic()
                with LOCK: COMPARISONS.pop(key,None)
    try: threading.Thread(target=worker,daemon=True).start()
    except Exception:
        with LOCK:
            COMPARISONS.pop(key,None); COMPARE_JOBS.pop(owner,None)
        raise
    return jsonify(token=token)

@app.get('/compare/status/<token>')
def comparison_status(token):
    owner=session['owner']
    with LOCK:
        state=COMPARE_JOBS.get(owner)
        if not state or state['token']!=token: return jsonify(error='Comparison is no longer available'),404
        payload=dict(state,progress=dict(state['progress']))
        if state['state']=='completed':
            plan=state['result']['id']
            if plan not in PLANS:
                return jsonify(error='Comparison is no longer available; refresh the libraries to continue'),404
            payload['result']=dict(state['result'],rows=PLANS[plan][1])
    return jsonify(payload)

@app.get('/compare/recover')
def recover_comparison():
    owner=session['owner']; account=LOGIN.stable_account(owner)
    with LOCK:
        state=COMPARE_JOBS.get(owner)
        live=state and (state['state']=='running' or
                        state['state']=='completed' and state.get('result',{}).get('id') in PLANS)
    if live:
        q=state['q']
        if all(SERVERS.get(q[k],{}).get('owner')==owner for k in ('a','b')):
            machines=[SERVERS[q[k]]['connection'].machineIdentifier for k in ('a','b')]
            return jsonify(live=True,token=state['token'],q=q,machines=machines,registrations=[SERVERS[q[k]].get('registration') for k in ('a','b')])
    try: saved=comparison_store.load_snapshot(account) if account else None
    except Exception: saved=None
    # A saved result is read-only, and may only be recovered by the original
    # authenticated account while it still owns both Plex servers.
    if saved and all(LOGIN.verify(owner,m) for m in saved['machines']):
        return jsonify(live=False,**saved)
    return jsonify(live=False)

def update_saved_comparison(owner,plan,rows):
    state=COMPARE_JOBS.get(owner)
    if not state or state.get('result',{}).get('id')!=plan: return
    account=LOGIN.stable_account(owner)
    if not account: return
    q=state['q']
    try:
        saved=comparison_store.load_snapshot(account)
        if not saved or saved['machines']!=[SERVERS[q[k]]['connection'].machineIdentifier for k in ('a','b')] or saved['libraries']!=[q['al'],q['bl']]: return
        saved.pop('saved_at',None)
        saved['result']['rows']=rows
        saved['result']['counts']={'a':len({r['a']['key'] for r in rows if r['a']}),'b':len({r['b']['key'] for r in rows if r['b']})}
        comparison_store.save_snapshot(account,saved)
    except Exception: app.logger.warning('Could not update saved comparison')

def invalidate_movie_cache(owner,keys=None):
    account=LOGIN.stable_account(owner)
    if account:
        try: comparison_store.invalidate_cache(account,keys)
        except Exception: app.logger.warning('Could not invalidate comparison cache')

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
                for pipe in (proc.stdin,proc.stdout):
                    if pipe is not None:
                        try: pipe.close()
                        except OSError: pass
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
                       '-c:v','libx264','-preset','veryfast','-tune','zerolatency','-crf','23','-pix_fmt','yuv420p',
                       '-force_key_frames','expr:gte(t,n_forced*2)',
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
            except (OSError,ValueError):
                if not stopped.is_set(): app.logger.warning('FFmpeg preview pipe closed: mode=%s',mode)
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

def imdb_title_id(values):
    for value in values:
        match=re.fullmatch(r'(?:com\.plexapp\.agents\.)?imdb://(tt[0-9]{7,12})(?:\?.*)?',str(value or ''),re.I)
        if match: return match.group(1).lower()
    return None

def movie_detail_ids(raw):
    return [g.get('id') for g in raw.findall('Guid') if g.get('id')]+[raw.get('guid')]

def movie_info_fields(raw):
    """Read one full Plex movie record, without triggering lazy metadata requests."""
    ratings=[]
    for field in ('rating','audienceRating'):
        try: value=float(raw.get(field,''))
        except (ValueError,TypeError): continue
        if not math.isfinite(value) or not 0<=value<=10: continue
        scheme=(raw.get(field+'Image') or '').split('://',1)[0].lower()
        if scheme=='imdb': source,kind,score='IMDb','Viewer',f'{value:g}/10'
        elif scheme in ('themoviedb','tmdb'): source,kind,score='TMDb','Viewer',f'{value:g}/10'
        elif scheme=='rottentomatoes':
            source,kind,score='Rotten Tomatoes',('Critic' if field=='rating' else 'Viewer'),f'{round(value*10)}%'
        else: source,kind,score='Plex (source unspecified)',('Critic' if field=='rating' else 'Viewer'),f'{value:g}/10'
        entry=dict(source=source,kind=kind,score=score)
        if entry not in ratings: ratings.append(entry)
    genres=list(dict.fromkeys(tag for genre in raw.findall('Genre') if (tag:=(genre.get('tag') or '').strip())))
    cast=[]
    for role in raw.findall('Role'):
        if not (role.get('tag') or '').strip(): continue
        cast.append({'name':role.get('tag'),'character':role.get('role') or None})
        if len(cast)==5: break
    date=raw.get('originallyAvailableAt') or ''
    try:
        from datetime import date as date_type
        date=date_type.fromisoformat(date).isoformat()
    except ValueError: date=None
    return dict(title=raw.get('title'),year=raw.get('year'),release_date=date,
                content_rating=raw.get('contentRating'),genres=genres,
                synopsis=(raw.get('summary') or '').strip() or None,ratings=ratings,cast=cast,
                imdb_id=imdb_title_id(movie_detail_ids(raw)))

def movie_poster(p,raw,key):
    # Proxy only this movie's Plex thumbnail; never expose the server token,
    # follow redirects, or accept a URL from the client.
    thumb=raw.get('thumb') or ''
    if not re.fullmatch(r'/library/metadata/'+re.escape(str(key))+r'/thumb(?:/[0-9]+)?',thumb): return None
    try:
        with requests.get(p.url('/photo/:/transcode',includeToken=False),
                          params={'url':thumb,'width':180,'height':270,'minSize':1,'upscale':0},
                          headers={'X-Plex-Token':p._token,'Accept-Encoding':'identity'},
                          stream=True,timeout=(4,8),allow_redirects=False) as response:
            mime=response.headers.get('Content-Type','').split(';',1)[0].strip().lower()
            if response.status_code!=200 or mime not in ('image/jpeg','image/png','image/webp'): return None
            content=bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content)>1024*1024: return None
            if not content: return None
            return 'data:'+mime+';base64,'+base64.b64encode(content).decode('ascii')
    except (requests.RequestException,OSError,ValueError): return None

@app.get('/movie-info/<plan>/<int:row>/<side>')
def movie_info(plan,row,side):
    entry=PLANS.get(plan)
    if not entry or side not in ('a','b'): return jsonify(error='Comparison is no longer available. Refresh the comparison.'),404
    q,rows=entry
    servers=[SERVERS.get(q[k]) for k in ('a','b')]
    if any(not s or s['owner']!=session.get('owner') for s in servers): return jsonify(error='Comparison is not available for this account.'),403
    if not 0<=row<len(rows): return jsonify(error='Movie not found.'),404
    movie=rows[row].get(side)
    if not movie or movie.get('kind')!='movie': return jsonify(error='Movie not found.'),404
    p=connect(SERVERS[q[side]])
    section=p.library.section(q[side+'l'])
    item=p.fetchItem(int(movie['key']),params={'includeGuids':1})
    raw=item._data
    if (section.type!='movie' or raw.get('type')!='movie' or
        str(item.librarySectionID)!=str(section.key) or str(item.ratingKey)!=str(movie['key'])):
        return jsonify(error='Movie changed. Refresh the comparison.'),409
    ids=set(movie.get('ids') or [])
    live_ids={value for value in movie_detail_ids(raw) if value}
    old_imdb,new_imdb=imdb_title_id(ids),imdb_title_id(live_ids)
    # Never return details for a different movie if Plex reused a rating key.
    if ((old_imdb and new_imdb and old_imdb!=new_imdb) or
        (not ids.intersection(live_ids) and not (old_imdb and old_imdb==new_imdb) and
         ((ids and live_ids) or (movie.get('title') or '').casefold()!=(raw.get('title') or '').casefold() or
          str(movie.get('year') or '')!=str(raw.get('year') or '')))):
        return jsonify(error='Movie identity changed. Refresh the comparison.'),409
    info=movie_info_fields(raw)
    if info['imdb_id'] is None: info['imdb_id']=old_imdb
    info['poster']=movie_poster(p,raw,movie['key'])
    response=jsonify(info)
    response.headers['Cache-Control']='private, no-store'
    return response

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
    raw=getattr(item,'_data',None)
    # Plex publishes Unix timestamps. Prefer those to a locally interpreted
    # naive datetime, particularly around daylight-saving transitions.
    if raw is not None and raw.get('addedAt') is not None:
        added=int(raw.get('addedAt'))
    else:
        value=getattr(item,'addedAt',None)
        added=int(value.timestamp()) if value is not None else None
    watched=bool(int(raw.get('viewCount') or '0')) if raw is not None else bool(getattr(item,'viewCount',0))
    return {'added':added,'watched':watched}

def sync_movie_metadata(source,destination,attempts=3):
    wanted=movie_metadata(source)
    target_key=int(destination.ratingKey)
    server=destination._server
    actual=None; failures={}
    # Only retry fields still unequal. Always verify with a new GET after the
    # edits; a successful HTTP response alone is not evidence of persistence.
    for attempt in range(attempts):
        try:
            destination=server.fetchItem(target_key)
            before=movie_metadata(destination)
            if wanted['added'] is not None and wanted['added']!=before['added']:
                try: destination.editAddedAt(wanted['added'],locked=True)
                except Exception as e: failures['added']=type(e).__name__
            if wanted['watched']!=before['watched']:
                try:
                    if wanted['watched']: destination.markWatched()
                    else: destination.markUnwatched()
                except Exception as e: failures['watched']=type(e).__name__
            actual=movie_metadata(server.fetchItem(target_key))
            if actual==wanted and wanted['added'] is not None: return []
        except Exception as e:
            actual=None; failures['read']=type(e).__name__
        if attempt+1<attempts: time.sleep(1)
    if actual is None: return ['Could not verify destination metadata ('+failures.get('read','unknown error')+')']
    errors=[]
    if wanted['added'] is None: errors.append('Source date added unavailable')
    for field,label in (('added','Date added'),('watched','Watched status')):
        if actual[field]!=wanted[field]:
            errors.append(label+' not preserved: expected '+str(wanted[field])+', Plex reports '+str(actual[field])+(' ('+failures[field]+')' if field in failures else ''))
    return errors

def published_plex_path(job,server,section,path):
    if job.get('smb'):
        config=job['smb']
        root=config['destination'].root
        relative=ntpath.relpath(path,root).replace('\\','/')
        if relative=='..' or relative.startswith('../'): raise ValueError('Published file outside selected share')
        prefix=config['destination_prefix']
    else:
        relative=Path(path).resolve().relative_to(Path(server['root']).resolve()).as_posix()
        prefix=server['prefix']
    if not any(diagnostic_path(location)==diagnostic_path(prefix) for location in section.locations):
        raise ValueError('Destination library location changed')
    return diagnostic_path(str(prefix).replace('\\','/').rstrip('/')+'/'+relative)

def recognized_target_key(items,expected):
    # Only a unique record whose complete set of parts matches the verified
    # published paths is safe for automatic metadata edits. A merged Plex
    # record containing unrelated media is deliberately left for manual review.
    wanted=set(expected)
    if not wanted: return None
    keys=set()
    for item in items:
        parts={(diagnostic_path(p.file),getattr(p,'size',None)) for m in item.media for p in m.parts}
        if parts & wanted:
            if parts!=wanted: return None
            keys.add(str(item.ratingKey))
    return next(iter(keys)) if len(keys)==1 else None

def find_metadata_target(server,section,source_row,expected,job,inventory_cache):
    paths=[(published_plex_path(job,server,section,path),size) for path,size in expected]
    # Search the affected title first; when Plex chose a different title,
    # share one metadata-only inventory across all pending movies in this poll.
    found=section.search(title=source_row['title'])
    key=recognized_target_key(found,paths)
    if key is None:
        if 'items' not in inventory_cache: inventory_cache['items']=library_items(section)
        key=recognized_target_key(inventory_cache['items'],paths)
    if key is None: return None
    target=section.fetchItem(int(key))
    if str(target.librarySectionID)!=str(section.key) or recognized_target_key([target],paths)!=key: return None
    return target

def plan_owned(plan):
    q,rows=PLANS[plan]
    src,dst=SERVERS[q['a']],SERVERS[q['b']]
    if any(s['owner']!=session.get('owner') for s in (src,dst)): abort(403)
    return q,rows,src,dst

def diagnostic_path(path):
    # Windows Plex paths are case insensitive; Linux NAS paths are not.
    value=str(path).replace('\\','/').rstrip('/')
    return value.casefold() if re.match(r'^[A-Za-z]:/|^//',value) else value

def isolated_test_section(section,sections):
    if section.title!='PlexBridge Test' or section.type!='movie' or len(section.locations)!=1:
        return False
    root=diagnostic_path(section.locations[0])
    if root.split('/')[-1].casefold()!='plexbridge-test': return False
    for other in sections:
        if str(other.key)==str(section.key): continue
        for location in other.locations:
            path=diagnostic_path(location)
            if path==root or path.startswith(root+'/') or root.startswith(path+'/'):
                return False
    return True

def diagnostic_fixture(rows,index):
    if type(index) is not int or not 0<=index<len(rows): raise ValueError('Select one source movie')
    source=rows[index].get('a')
    if not source or source.get('kind')!='movie' or len(source['files'])!=1:
        raise ValueError('Select one movie with exactly one media file')
    return source,source['files'][0]

@app.post('/diagnostics/destination')
def diagnose_destination():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    source,f=diagnostic_fixture(rows,request.json.get('index'))
    key=(owner,'destination-diagnostic')
    with LOCK:
        if running_transfer(owner) or any(k[0]==owner for k in COMPARISONS): raise ValueError('Wait for active operations')
        COMPARISONS[key]=True
    checks=[]
    def record(name,state,detail): checks.append(dict(name=name,state=state,detail=detail))
    try:
        sp,dp=connect(src),connect(dst)
        sl,dl=sp.library.section(q['al']),dp.library.section(q['bl'])
        record('Plex server access','pass','Both selected Plex servers and libraries responded.')
        si=sp.fetchItem(int(source['key']))
        if str(si.librarySectionID)!=str(sl.key) or not any(str(p.id)==f['part_id'] and p.file==f['plex_path'] for m in si.media for p in m.parts):
            raise ValueError('Source movie changed; compare again')
        record('Source movie','pass',f['filename'])
        if len(sl.locations)!=1 or len(dl.locations)!=1: raise ValueError('A single folder per library is required for this diagnostic')
        parts=relative_path(f['plex_path'],sl.locations[0])
        plex_path=diagnostic_path(str(dl.locations[0]).replace('\\','/').rstrip('/')+'/'+ '/'.join(parts))
        matches_by_path=[]
        for item in library_items(dl):
            if any(diagnostic_path(p.file)==plex_path for m in item.media for p in m.parts):
                matches_by_path.append(item)
        if len(matches_by_path)==1:
            di=dp.fetchItem(int(matches_by_path[0].ratingKey))
            record('Destination Plex recognition','pass',di.title)
            a,b=movie_metadata(si),movie_metadata(di)
            record('Date added','pass' if a['added'] is not None and a['added']==b['added'] else 'fail','Matches source' if a['added'] is not None and a['added']==b['added'] else 'Does not match source')
            record('Watched status','pass' if a['watched']==b['watched'] else 'fail','Matches source' if a['watched']==b['watched'] else 'Does not match source')
        else:
            record('Destination Plex recognition','fail','No unique Plex entry at the expected file path.')
            record('Movie metadata','not tested','A unique destination Plex entry is required.')
        config=SMB_DESTINATIONS.get(smb_key(owner,q))
        if config and config.get('source_id')==q['a'] and config.get('source_library')==q['al']:
            destination=config['destination']
            if not destination.exists(destination.root): raise ValueError('Destination folder is inaccessible; reconnect')
            path=destination.path(parts);size=destination.probe_file(path)
            hash_target=lambda:destination.digest(path)
        elif dst.get('root'):
            root=Path(dst['root']).resolve()
            if not root.is_dir(): raise ValueError('Mounted destination folder is inaccessible')
            path=mapped(f['plex_path'],{'prefix':sl.locations[0],'root':str(root)})
            try:
                info=path.stat();size=info.st_size if stat.S_ISREG(info.st_mode) else -1
            except FileNotFoundError: size=None
            hash_target=lambda:digest(path)
        else:
            record('Destination storage','not tested','Connect the destination folder first.')
            return jsonify(checks=checks)
        record('Destination storage','pass','Connected folder responded to a file check.')
        record('Physical file','pass' if size is not None and size>=0 else 'fail','File exists at expected path' if size is not None and size>=0 else 'No regular file at expected path')
        same_size=isinstance(size,int) and size>0 and size==f.get('size')
        record('File size','pass' if same_size else 'fail','Byte lengths match' if same_size else 'Missing or different byte length')
        if request.json.get('checksum') is True and same_size:
            h=hashlib.sha256(); count=0
            op={'rating_key':source['key'],'part_id':f['part_id'],'src':f['plex_path']}
            for chunk in original_stream(src,op): h.update(chunk);count+=len(chunk)
            same=count==size and h.hexdigest()==hash_target()
            record('SHA-256','pass' if same else 'fail','Identical original bytes' if same else 'File contents differ')
        else: record('SHA-256','not tested','Enable full checksum verification and ensure the file exists with matching size.')
        return jsonify(checks=checks)
    except Exception as e:
        record('Live diagnostic','fail',str(e) if isinstance(e,ValueError) else type(e).__name__)
        return jsonify(checks=checks)
    finally:
        with LOCK: COMPARISONS.pop(key,None)

@app.post('/diagnostics/test-plan')
def validate_live_test():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    if running_transfer(owner) or any(k[0]==owner for k in COMPARISONS): raise ValueError('Wait for active operations')
    source,f=diagnostic_fixture(rows,request.json.get('index'))
    if request.json.get('confirm') is not True: raise ValueError('Confirm the isolated test libraries')
    sp,dp=connect(src),connect(dst)
    sl,dl=sp.library.section(q['al']),dp.library.section(q['bl'])
    if sp.machineIdentifier==dp.machineIdentifier or not isolated_test_section(sl,sp.library.sections()) or not isolated_test_section(dl,dp.library.sections()):
        raise ValueError('Both servers must have an isolated movie library named PlexBridge Test, in a folder named plexbridge-test, not shared with any other library.')
    if not isinstance(f.get('size'),int) or not 0<f['size']<=100*1024*1024:
        raise ValueError('Use a small test movie (100 MiB maximum)')
    if not source.get('added'): raise ValueError('Test source has no date added')
    config=SMB_DESTINATIONS.get(smb_key(owner,q))
    if not config or config.get('source_id')!=q['a'] or config.get('source_library')!=q['al']:
        raise ValueError('Connect the dedicated destination test folder using SMB first')
    dest=config['destination']
    if dest.root.replace('\\','/').rstrip('/').split('/')[-1].casefold()!='plexbridge-test':
        raise ValueError('The connected SMB folder must also be named plexbridge-test')
    if diagnostic_path(config['source_prefix'])!=diagnostic_path(sl.locations[0]):
        raise ValueError('Source test folder mapping changed; reconnect SMB')
    if library_items(dl) or dest.client.listdir(dest.root,**dest.kw):
        raise ValueError('Use an empty destination test library and folder for the initial copy. Test files are retained after the run; empty the dedicated folder yourself for another run.')
    relative_path(f['plex_path'],sl.locations[0])
    return jsonify(ok=True,source_key=source['key'],filename=f['filename'])

@app.post('/compare/match-decision')
def review_movie_match():
    plan=request.json['id'];q,rows,src,dst=plan_owned(plan)
    owner=session['owner'];i=request.json.get('index'); decision=request.json.get('decision')
    if type(i) is not int or not 0<=i<len(rows) or decision not in ('separate','confirm'): raise ValueError('Invalid movie match decision')
    account=LOGIN.stable_account(owner)
    if not account: raise ValueError('Sign in to save movie match decisions')
    key=(owner,'match-decision')
    with LOCK:
        if running_transfer(owner) or running_comparison(owner): raise ValueError('Wait for active operations')
        COMPARISONS[key]=True
    try:
        row=rows[i];a,b=row.get('a'),row.get('b')
        if not a or not b or a.get('kind','movie')!='movie' or b.get('kind','movie')!='movie': raise ValueError('Select a matched movie row')
        if decision=='confirm' and not (row.get('identity_warning') and matches(a,b)): raise ValueError('Only a suspected Plex match can be confirmed')
        scope,sides=match_scope(q)
        comparison_store.save_match_decision(account,scope,match_pair(sides,a,b),decision)
        if decision=='separate':
            source=compare([a],[])[0]
            source.update(source_candidates=source_candidates(source),match_decision='separate')
            annotate_subtitles(source)
            rows[i]=source
            appended=[]
            if not any(r.get('b') and r['b']['key']==b['key'] for r in rows):
                dest=compare([],[b])[0];dest['match_decision']='separate'
                annotate_subtitles(dest);rows.append(dest);appended.append(dest)
        else:
            source=compare([a],[b],decide=lambda x,y:'confirm')[0]
            source['source_candidates']=source_candidates(source,bool(q.get('exact')))
            annotate_subtitles(source);rows[i]=source;appended=[]
        # A reviewed job must be recreated using the updated comparison.
        with LOCK:
            for j in JOBS.values():
                if j.get('plan_id')==plan and j.get('state')=='preview': j['state']='stale'
        update_saved_comparison(owner,plan,rows)
        return jsonify(index=i,row=source,appended=appended)
    finally:
        with LOCK: COMPARISONS.pop(key,None)

@app.post('/compare/verify')
def verify_comparison_row():
    q,rows,src,dst=plan_owned(request.json['id'])
    owner=session.get('owner')
    i=request.json.get('index')
    if type(i) is not int or not 0<=i<len(rows): raise ValueError('Invalid comparison row')
    row=rows[i]
    if not row['a'] or not row['b']: raise ValueError('Select a matched row')
    decide=match_decider(q,owner)
    if decide(row['a'],row['b'])=='separate': raise ValueError('This match was separated. Refresh comparison.')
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
        updated=compare([fresh[0]],[fresh[1]],decide=decide)[0]
        updated['source_candidates']=source_candidates(updated,True)
        updated['media_verified']=bool(fresh[0]['files'] and sorted(f['sha256'] for f in fresh[0]['files'])==sorted(f['sha256'] for f in fresh[1]['files']))
        if updated['a'].get('kind','movie')=='movie': mark_previous_transfers([updated],q,JOBS.values())
        annotate_subtitles(updated)
        rows[i]=updated
        return jsonify(index=i,row=updated)
    finally:
        with LOCK: COMPARISONS.pop(key,None)

def metadata_updated_row(row,live_a,live_b,q,decide=None):
    def same_files(old,new):
        def signature(f):
            return {k:v for k,v in f.items() if k not in ('sha256','path')}
        return [signature(f) for f in old['files']]==[signature(f) for f in new['files']]
    if same_files(row['a'],live_a) and same_files(row['b'],live_b):
        a=dict(live_a,files=row['a']['files']); b=dict(live_b,files=row['b']['files'])
        fresh=dict(row,a=a,b=b)
        if row['status'] in ('Identical','Probable match','Metadata differs'):
            fresh['status']=compare([a],[b],decide=decide)[0]['status']
        return fresh
    fresh=compare([live_a],[live_b],decide=decide)[0]
    fresh['source_candidates']=source_candidates(fresh)
    mark_previous_transfers([fresh],q,JOBS.values())
    annotate_subtitles(fresh)
    return fresh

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
        section=dp.library.section(q['bl']); source_section=sp.library.section(q['al'])
        # Do not evict the entire library cache for a one-movie metadata edit.
        invalidate_movie_cache(owner,[m['key'] for i in indices for m in (rows[i].get('a'),rows[i].get('b')) if m])
        if section.type!='movie' or source_section.type!='movie': raise ValueError('Metadata sync currently supports movies only')
        results=[];updates=[]
        decide=match_decider(q,owner)
        for i in dict.fromkeys(indices):
            r=rows[i];a,b=r.get('a'),r.get('b')
            if not a or not b or a.get('kind')!='movie' or r['status']=='Ambiguous' or r.get('identity_unconfirmed') or decide(a,b)=='separate':
                results.append('Skipped: select a verified or unambiguous matched movie');continue
            try:
                source=sp.fetchItem(int(a['key']))
                target=dp.fetchItem(int(b['key']))
                live_a=inventory(src,q['al'],source_section,items=[source],database_only=True)[0]
                live_b=inventory(dst,q['bl'],section,items=[target],database_only=True)[0]
                if not matches(a,live_a) or not matches(b,live_b) or not matches(live_a,live_b) or str(source.librarySectionID)!=str(source_section.key) or str(target.librarySectionID)!=str(section.key): raise ValueError('Movie identity changed')
                # Live Plex data may have changed after comparison. Preserve a
                # reviewed decision only for exactly the same record identities.
                checked=metadata_updated_row(r,live_a,live_b,q,decide)
                if decide(live_a,live_b)=='separate' or (decide(live_a,live_b)!='confirm' and movie_identity_warning(checked['a'],checked['b'])):
                    raise ValueError('Possible incorrect movie match; review before syncing')
                errors=sync_movie_metadata(source,target)
                target=dp.fetchItem(int(b['key']))
                live_b=inventory(dst,q['bl'],section,items=[target],database_only=True)[0]
                # Keep existing storage/checksum evidence when Plex still
                # reports the same files; metadata edits don't read media.
                fresh=metadata_updated_row(r,live_a,live_b,q,decide)
                rows[i]=fresh;updates.append({'index':i,'row':fresh})
                results.append(a['title']+': '+('; '.join(errors) if errors else 'Date added and watched status verified'))
            except Exception as e:
                results.append(a['title']+': metadata sync failed ('+type(e).__name__+')')
        update_saved_comparison(owner,request.json['id'],rows)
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
    SMB_DESTINATIONS[key]={'destination':config,'source_prefix':source.locations[0],'destination_prefix':target.locations[0],'source_id':q['a'],'source_library':q['al']}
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
    if not a or not b or a.get('kind')!='movie' or row['status']=='Ambiguous' or row.get('identity_warning'): return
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

def destination_parts_by_size(rows):
    index={}
    for row in rows:
        for f in (row.get('b') or {}).get('files',[]):
            if isinstance(f.get('size'),int) and f.get('plex_path'):
                index.setdefault(f['size'],set()).add(f['plex_path'])
    return index

def smb_preview(q,rows,src,dst,config):
    destination=config['destination']
    source_config=SMB_SOURCES.get(smb_source_key(session.get('owner'),q)) if request.json.get('include_subtitles') else None
    include_subtitles=request.json.get('include_subtitles',True)
    plex_source=connect(src) if include_subtitles and not source_config else None
    items={}
    indexed=destination_parts_by_size(rows)
    ops=[]; warnings=['Duplicate checks use expected paths and same-size Plex-indexed files; existing files are never overwritten.']
    if include_subtitles and not source_config: warnings.append('Source share is optional. Plex-exposed external SRT streams will be attempted; unexposed or unavailable subtitles cannot be copied without source storage.')
    if not include_subtitles: warnings.append('External subtitle copying disabled.')
    warnings.append('XMP sidecars are not yet supported in direct SMB mode.')
    for i in request.json['indices']:
        if type(i) is not int or not 0<=i<len(rows): raise ValueError('Invalid row selection')
        r=rows[i]; a=r['a']
        if not a or r.get('identity_warning') or r['status'] in ('Ambiguous','Unavailable file'): continue
        for fi,f in enumerate(a['files']):
            if 'files' in request.json and fi not in request.json['files'].get(str(i),[]): continue
            if f.get('size') is None: warnings.append('Unknown source size: '+f['filename']);continue
            target=destination.path(relative_path(f['plex_path'],config['source_prefix']))
            op={'src':f['plex_path'],'dst':target,'action':'verify or copy','rating_key':a['key'],'part_id':f['part_id'],'row_index':i,'file_index':fi,'size':f['size'],'subtitles':[]}
            op['duplicate_candidates']=[]
            for path in sorted(indexed.get(f['size'],())):
                try:
                    candidate=destination.path(relative_path(path,config['destination_prefix']))
                    if candidate.casefold()!=target.casefold(): op['duplicate_candidates'].append(candidate)
                except ValueError: continue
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
    if running_transfer(session.get('owner')) or running_comparison(session.get('owner')): raise ValueError('Wait for the active operation')
    decide=match_decider(q,session['owner'])
    for i in request.json['indices']:
        if type(i) is not int or not 0<=i<len(rows): raise ValueError('Invalid row selection')
        r=rows[i]
        if r.get('identity_warning'): raise ValueError('Review the possible incorrect movie match before copying')
        if r.get('a') and r.get('b') and decide(r['a'],r['b'])=='separate': raise ValueError('A movie match was separated. Refresh comparison.')
    config=SMB_DESTINATIONS.get(smb_key(session.get('owner'),q))
    if request.json.get('transport')=='smb':
        if not config: raise ValueError('Connect destination SMB storage first')
        if config.get('source_id')!=q['a'] or config.get('source_library')!=q['al']: raise ValueError('Source library changed; reconnect destination storage')
        return smb_preview(q,rows,src,dst,config)
    if not src.get('root') or not dst.get('root'): raise ValueError('Configure storage on both servers and compare again before file transfers')
    if any(f.get('path') is None for r in rows for side in ('a','b') if r[side] for f in r[side]['files']): raise ValueError('Run comparison again after configuring storage')
    indexed=destination_parts_by_size(rows)
    for i in request.json['indices']:
        r=rows[i]; a=r['a']; b=r['b']
        if not a or r.get('identity_warning') or r['status'] in ('Ambiguous','Unavailable file'): warnings.append('Skipped: '+(a or b)['title']+' — '+r['status']); continue
        for fi,f in enumerate(a['files']):
            if 'files' in request.json and fi not in request.json['files'].get(str(i),[]): continue
            p=mapped(f['plex_path'],src);
            if not p.is_file(): warnings.append('Source unavailable: '+str(p)); continue
            target=Path(dst['root']).resolve()/p.relative_to(Path(src['root']).resolve())
            if not target.exists():
                # Only check same-size Plex-indexed paths for the selected source;
                # never walk the entire destination filesystem.
                matches_=[]; checksum=None
                for path in sorted(indexed.get(f['size'],())):
                    candidate=mapped(path,dst)
                    if candidate.is_file() and candidate.stat().st_size==p.stat().st_size:
                        if checksum is None: checksum=digest(p)
                        if digest(candidate)==checksum: matches_.append(candidate)
                if len(matches_)>1: warnings.append('Multiple identical destinations: '+str(p)); continue
                if matches_: target=matches_[0]
            sidecars=subtitles(p) if a.get('kind','movie')=='movie' else ([x for x in p.parent.iterdir() if x.is_file() and x.suffix.lower()=='.xmp' and x.stem in (p.stem,p.name)] if a.get('kind')=='photo' else [])
            for x,y in [(p,target)]+[(x,target.with_name(target.stem+x.name[len(p.stem):])) for x in sidecars]:
                y=y.resolve()
                if not y.is_relative_to(Path(dst['root']).resolve()): raise ValueError('Destination path escapes root')
                if y.exists(): action='skip' if y.is_file() and x.stat().st_size==y.stat().st_size and digest(x)==digest(y) else 'conflict'
                else: action='copy'
                ops.append({'src':str(x),'dst':str(y),'action':action,'row_index':i,'file_index':fi,'sidecar':x!=p,'rating_key':a['key'],'part_id':f['part_id'],'plex_path':f['plex_path'],'size':x.stat().st_size})
    key=secrets.token_hex(12); JOBS[key]={'plan_id':request.json['id'],'ops':ops,'warnings':warnings,'state':'preview','q':q,'indices':request.json['indices'],'rows':rows,'log':[]}; return jsonify(id=key,ops=ops,warnings=warnings)
@app.post('/run')
def run():
    job=JOBS[request.json['id']]
    if any(SERVERS[job['q'][k]]['owner']!=session.get('owner') for k in ('a','b')): abort(403)
    if job.get('smb') and SMB_DESTINATIONS.get(smb_key(session.get('owner'),job['q'])) is not job['smb']: raise ValueError('Destination connection changed; preview again')
    if job.get('smb_source') and SMB_SOURCES.get(smb_source_key(session.get('owner'),job['q'])) is not job['smb_source']: raise ValueError('Source connection changed; preview again')
    connect(SERVERS[job['q']['a']]); connect(SERVERS[job['q']['b']])
    with LOCK:
        if job['state']!='preview' or running_transfer(session.get('owner')) or running_comparison(session.get('owner')): raise ValueError('Job already started or transfer active')
        q,rows=PLANS[job['plan_id']]
        decide=match_decider(q,session['owner'])
        for i in job['indices']:
            r=rows[i]
            if r.get('identity_warning') or (r.get('a') and r.get('b') and decide(r['a'],r['b'])=='separate'):
                raise ValueError('A movie match needs review; compare and preview again')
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
                    result,actual=destination.publish(op['dst'],original_stream(SERVERS[job['q']['a']],op),op['size'],progress=update,duplicate_candidates=op.get('duplicate_candidates',()))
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
        invalidate_movie_cache(SERVERS[job['q']['a']]['owner'])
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
        job['metadata_pending']=set(metadata_tasks)
        job['metadata_verified']=set()
        job['metadata_errors']={}
        if metadata_tasks:
            progress.update(phase='preserving date added and watched status',metadata_total=len(metadata_tasks),metadata_done=0,metadata_failed=0)
            deadline=time.monotonic()+180
            try:
                source_server=SERVERS[job['q']['a']];destination_server=SERVERS[job['q']['b']]
                sp=connect(source_server);source_section=sp.library.section(job['q']['al']);section=connect(destination_server).library.section(job['q']['bl'])
                job['recognized']={}
                metadata_decide=match_decider(job['q'],source_server['owner'])
                while metadata_tasks:
                    inventory_cache={}
                    for i,expected in list(metadata_tasks.items()):
                        a=plan_rows[i]['a']
                        try:
                            target=find_metadata_target(destination_server,section,a,expected,job,inventory_cache)
                            if target is None: continue
                            job['recognized'][i]=str(target.ratingKey)
                            source=sp.fetchItem(int(a['key']))
                            if str(source.librarySectionID)!=str(source_section.key): raise ValueError('Source library changed')
                            live_source=inventory(source_server,job['q']['al'],source_section,items=[source],database_only=True)[0]
                            if not matches(a,live_source): raise ValueError('Source movie identity changed')
                            live_target=inventory(destination_server,job['q']['bl'],section,items=[target],database_only=True)[0]
                            if metadata_decide(live_source,live_target)=='separate':
                                job['metadata_errors'][i]='Movie match was separated; correct the destination Plex match before syncing'
                                progress['metadata_failed']+=1;failed=True
                                job['log'].append('Metadata not copied: '+a['title']+' — rejected movie match')
                                metadata_tasks.pop(i);continue
                            errors=sync_movie_metadata(source,target,attempts=1)
                            if errors:
                                job['metadata_errors'][i]='; '.join(errors)
                                continue
                            job['metadata_verified'].add(i)
                            job['metadata_pending'].discard(i)
                            job['metadata_errors'].pop(i,None)
                            progress['metadata_done']+=1
                            job['log'].append('Metadata verified: '+a['title']+' — date added and watched status')
                            metadata_tasks.pop(i)
                        except Exception as e:
                            job['metadata_errors'][i]=type(e).__name__
                    if not metadata_tasks or time.monotonic()>=deadline: break
                    time.sleep(15)
            except Exception:
                job['log'].append('Unable to connect for metadata updates')
            for i in metadata_tasks:
                failed=True;progress['metadata_failed']+=1
                job['log'].append('Metadata pending: '+plan_rows[i]['a']['title']+' — '+job['metadata_errors'].get(i,'waiting for Plex recognition')+'; will retry during reconciliation')
        progress['phase']='completed with issues' if failed else 'completed'
        job['finished']=time.time()
        job['state']='completed with issues' if failed else 'completed'
    threading.Thread(target=worker,daemon=True).start(); return jsonify(ok=True)
def transfer_progress(job):
    """Summarize selected media items, not individual files or sidecars.

    Only use the existing transfer plan and verified file outcomes. No extra
    Plex queries, file reads or comparisons are needed to report progress.
    """
    if job.get('progress') is None:
        return None
    progress=dict(job['progress'])
    outcomes=dict(job.get('outcomes',{}))
    rows=job.get('rows',[])
    groups={}
    for index,op in enumerate(job['ops']):
        if op.get('sidecar'):
            continue
        row=op.get('row_index')
        key=('row',row) if row is not None else ('file',index)
        groups.setdefault(key,[]).append(outcomes.get(index,{}).get('result'))
    counts={}
    for (group,row),results in groups.items():
        source=(rows[row].get('a') or {}) if group=='row' and isinstance(row,int) and 0<=row<len(rows) else {}
        kind=source.get('kind','media')
        count=counts.setdefault(kind,dict(total=0,copied=0,identical=0,failed=0))
        count['total']+=1
        # A movie with several selected files is ready only when all of
        # those files have been copied or verified identical.
        if 'failed' in results:
            count['failed']+=1
        elif all(result in ('copied','identical') for result in results):
            count['copied' if 'copied' in results else 'identical']+=1
    progress['media_items']=counts
    return progress

@app.get('/job/<key>')
def job(key):
    j=JOBS[key]
    if SERVERS[j['q']['a']]['owner']!=session.get('owner'): abort(403)
    return jsonify(state=j['state'],log=j['log'],progress=transfer_progress(j),started=j.get('started'),finished=j.get('finished'))

@app.post('/transfer/reconcile')
def reconcile_transfer():
    owner=session['owner']
    j=JOBS[request.json['id']]
    if request.json.get('plan') and request.json['plan']!=j.get('plan_id'):
        raise ValueError('Transfer belongs to a different comparison')
    plan_owned(j.get('plan_id'))
    key=(owner,'reconcile')
    with LOCK:
        if running_transfer(owner) or running_comparison(owner): raise ValueError('Wait for active operations')
        COMPARISONS[key]=True
    try: return reconcile_transfer_request(j)
    finally:
        with LOCK: COMPARISONS.pop(key,None)

def reconcile_transfer_request(j):
    plan=j.get('plan_id')
    if not plan: raise ValueError('This transfer predates incremental comparison support')
    q,rows,src,dst=plan_owned(plan)
    if j['state'] in ('preview','running'): raise ValueError('Transfer is not complete')
    if q.get('exact') or any(rows[i]['a'].get('kind','movie')!='movie' for i in j['indices'] if rows[i]['a']):
        return jsonify(plan_id=plan,updates=[],pending=0,notice='Incremental refresh currently supports non-exact movie comparisons only.')
    section=connect(dst).library.section(q['bl'])
    updates=[]; pending=0; inventory_cache={}
    sp=connect(src); source_section=sp.library.section(q['al'])
    decide=match_decider(q,session['owner'])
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
            verified_key=j.get('recognized',{}).get(i)
            if verified_key:
                try:
                    m=section.fetchItem(int(verified_key))
                    found[str(m.ratingKey)]=m
                except Exception: pass
            if old['b']:
                try:
                    m=section.fetchItem(int(old['b']['key']))
                    found[str(m.ratingKey)]=m
                except Exception: pass
            expected={fi:(published_plex_path(j,dst,section,path),a['files'][fi]['size']) for fi,path in successes.items()}
            path_key=recognized_target_key(found.values(),list(expected.values()))
            if path_key is None:
                if 'items' not in inventory_cache: inventory_cache['items']=library_items(section)
                path_key=recognized_target_key(inventory_cache['items'],list(expected.values()))
            if path_key:
                target_item=section.fetchItem(int(path_key))
                if str(target_item.librarySectionID)!=str(section.key) or recognized_target_key([target_item],list(expected.values()))!=path_key:
                    path_key=None
                else:
                    # Recheck even previously verified metadata: a subsequent
                    # Plex scan may have overwritten the date after the edit.
                    source_item=sp.fetchItem(int(a['key']))
                    if str(source_item.librarySectionID)!=str(source_section.key): raise ValueError('Source library changed')
                    live_a=inventory(src,q['al'],source_section,items=[source_item],database_only=True)[0]
                    if not matches(a,live_a): raise ValueError('Source movie identity changed')
                    live_b=inventory(dst,q['bl'],section,items=[target_item],database_only=True)[0]
                    if decide(live_a,live_b)=='separate':
                        raise ValueError('Movie match was separated; correct the destination Plex match before syncing')
                    errors=sync_movie_metadata(source_item,target_item,attempts=1)
                    old_pending=j.setdefault('metadata_pending',set())
                    verified=j.setdefault('metadata_verified',set())
                    failures=j.setdefault('metadata_errors',{})
                    if errors:
                        old_pending.add(i);verified.discard(i);failures[i]='; '.join(errors)
                        if j['state']=='completed': j['state']='completed with issues';j['progress']['phase']='completed with issues'
                    else:
                        if i in old_pending: j['log'].append('Metadata verified on retry: '+a['title'])
                        old_pending.discard(i);verified.add(i);failures.pop(i,None)
                    target_item=section.fetchItem(int(path_key))
                    found[path_key]=target_item
                    invalidate_movie_cache(session['owner'])
            candidates=inventory(dst,q['bl'],section,items=list(found.values()),database_only=True)
            fresh=compare([a],candidates,decide=decide)[0]
            fresh['source_candidates']=source_candidates(fresh)
            target=next((c for c in candidates if c['key']==path_key),None)
            if target and decide(a,target)!='separate' and (fresh['b'] is None or fresh.get('identity_unconfirmed') or fresh['b']['key']!=path_key):
                status,_,details=media_evidence(a['files'],target['files'])
                if status in ('Probable match','Identical') and any(a.get(k)!=target.get(k) for k in ('added','watched','collections','summary')): status='Metadata differs'
                fresh=dict(a=a,b=target,status=status,file_differences=details,identity_unconfirmed=False,identity_warning=None,match_reason='Verified transferred file path and size')
                fresh['source_candidates']=source_candidates(fresh)
            confirmed={fi for fi,wanted in expected.items() if fresh['b'] and any(
                (diagnostic_path(f['plex_path']),f['size'])==wanted for f in fresh['b']['files'])}
            waiting=set(successes)-confirmed
            if waiting:
                pending+=1
                fresh['status']='Awaiting Plex library scan' if fresh['status']!='Ambiguous' else 'Ambiguous'
            fresh['source_candidates']=sorted((set(fresh['source_candidates'])-set(successes))|retry)
            fresh['awaiting_scan']=sorted(waiting)
            annotate_subtitles(fresh)
            rows[i]=fresh
            updates.append({'index':i,'row':fresh,'retry':sorted(retry),'confirmed':sorted(confirmed),'copied':sorted(successes)})
        except Exception:
            pending+=1
            fresh=dict(old,status='Awaiting Plex library scan',awaiting_scan=sorted(successes),
                       source_candidates=sorted((set(source_candidates(old))-set(successes))|retry))
            rows[i]=fresh
            updates.append({'index':i,'row':fresh,'retry':sorted(retry),'copied':sorted(successes)})
    # Count newly recognized records without counting duplicate matches twice.
    # Source count stays unchanged; destination count is a delta from the original snapshot.
    metadata_pending=len(j.get('metadata_pending',set()))
    progress=j.get('progress',{})
    progress.update(metadata_done=len(j.get('metadata_verified',set())),metadata_failed=len(j.get('metadata_pending',set())))
    if not pending and not metadata_pending and progress.get('failed',0)==0 and progress.get('scan')!='request failed':
        j['state']='completed';progress['phase']='completed'
    update_saved_comparison(session['owner'],plan,rows)
    return jsonify(plan_id=plan,updates=updates,pending=pending,metadata_pending=metadata_pending)

@app.get('/transfer/history')
def transfer_history():
    owner=session.get('owner')
    return jsonify([{'id':key,'state':j['state'],'progress':transfer_progress(j),'started':j.get('started'),'finished':j.get('finished')} for key,j in list(JOBS.items()) if j.get('started') and SERVERS.get(j['q']['a'],{}).get('owner')==owner][::-1])
@app.post('/collections')
def collections():
    q,rows,src,dst=plan_owned(request.json['id']); connect(src); section=connect(dst).library.section(q['bl']);
    decide=match_decider(q,session['owner'])
    if section.type!='movie': raise ValueError('Music collection and playlist migration is not yet supported')
    dest=inventory(SERVERS[q['b']],q['bl']); existing={c.title:c for c in section.collections()}; report=[]
    for i in request.json['indices']:
        row=rows[i];a=row['a']
        if not a: continue
        if row.get('identity_unconfirmed') or row['status']=='Ambiguous':
            report.append('Skipped pending movie match review: '+a['title']);continue
        candidates=[b for b in dest if decide(a,b)!='separate' and matches(a,b) and (decide(a,b)=='confirm' or not movie_identity_warning(a,b))]
        if len(candidates)!=1: report.append('Unmatched: '+a['title']); continue
        item=section._server.fetchItem(int(candidates[0]['key']))
        for name in a['collections']:
            c=existing.get(name)
            if c is None: existing[name]=section.createCollection(name,items=[item]); report.append('Created '+name)
            elif c.smart: report.append('Smart collection skipped: '+name)
            elif name not in candidates[0]['collections']: c.addItems([item]); report.append('Added '+a['title']+' to '+name)
    return jsonify(report)
if __name__=='__main__':
    from werkzeug.serving import make_server
    threading.Thread(target=reap_sessions,daemon=True).start()
    # The standalone single-process server can restart itself without sudo,
    # changing ports, or relying on an external service manager.
    while True:
        restart_to=[]
        port=int(os.environ.get('PLEXBRIDGE_PORT','8765'))
        server=make_server('127.0.0.1',port,app,threaded=True)
        def request_restart(interpreter):
            restart_to.append(interpreter)
            server.shutdown()
        UPDATE_RESTART=request_restart
        print(f'PlexBridge running at http://127.0.0.1:{port}',flush=True)
        try: server.serve_forever()
        finally:
            UPDATE_RESTART=None
            server.server_close()
        if not restart_to: break
        try:
            os.execv(restart_to[0],[restart_to[0],str(APP_ROOT/'app.py'),*sys.argv[1:]])
        except OSError:
            app.logger.exception('Update installed but automatic restart failed')
            with SESSION_LOCK:
                UPDATE_BUSY=False
                UPDATE_STATE.update(state='failed',error='Update installed, but automatic restart failed. Restart PlexBridge manually.')


