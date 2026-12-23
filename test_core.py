import ast, unittest, tempfile, pathlib, hashlib, os, shutil, re, logging
from types import SimpleNamespace
from xml.etree import ElementTree as ET
app=SimpleNamespace(logger=logging.getLogger('test'))
from pathlib import Path
# Extract dependency-free functions so core tests can run before Flask installation.
source=ast.parse(Path(__file__).with_name('app.py').read_text())
exec(compile(ast.Module(body=[n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in ('library_items','comparison_movie_details','digest','mapped','subtitles','copy_verified','movie_file_key','movie_file_match','matches','match_index_keys','normalized_attribute','file_evidence','media_evidence','possible_movie_file','source_candidates','compare','apply_verified_destinations','check_destination_paths')],type_ignores=[]),'core','exec'))
class Core(unittest.TestCase):
 def test_copy_skip_conflict(self):
  with tempfile.TemporaryDirectory() as d:
   a,b=Path(d)/'a',Path(d)/'b'; a.write_bytes(b'movie'); self.assertEqual(copy_verified(a,b),'copied'); self.assertEqual(copy_verified(a,b),'identical'); a.write_bytes(b'other'); self.assertRaises(FileExistsError,copy_verified,a,b); self.assertEqual(b.read_bytes(),b'movie')
 def test_subtitles(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'Movie.mkv'; p.touch(); (p.parent/'Movie.en.forced.srt').touch(); (p.parent/'Movie2.srt').touch(); self.assertEqual([x.name for x in subtitles(p)],['Movie.en.forced.srt'])
 def test_mapping(self):
  with tempfile.TemporaryDirectory() as d:
   s={'prefix':'/movies','root':d}; self.assertEqual(mapped('/movies/a.mkv',s),Path(d)/'a.mkv'); self.assertRaises(ValueError,mapped,'/movies/../escape',s)
 def test_matching(self):
  a={'edition':'','ids':['imdb://1'],'title':'A','year':2000}; b=dict(a,title='Renamed'); self.assertTrue(matches(a,b)); self.assertFalse(matches(a,dict(b,edition='Extended'))); self.assertFalse(matches(a,dict(b,ids=['imdb://2'])))
 def test_direction(self):
  a={'edition':'','ids':['imdb://1'],'title':'A','year':2000,'key':'1','files':[],'collections':[],'summary':''}; b=dict(a,ids=['imdb://2'],key='2'); self.assertEqual([r['status'] for r in compare([a],[b])],['Source only','Destination only'])
 def test_indexed_matching(self):
  a={'edition':'','ids':['imdb://1'],'title':'A','year':2000,'key':'1','files':[],'collections':[],'summary':''}
  renamed=dict(a,title='Renamed',key='2')
  unrelated=dict(a,ids=['imdb://2'],key='3')
  fallback=dict(a,ids=[],key='4')
  extended=dict(a,edition='Extended',key='5')
  for source,dest,expected in [(a,renamed,'Probable match'),(a,unrelated,'Source only'),(a,fallback,'Probable match'),(fallback,a,'Probable match'),(a,extended,'Source only')]:
   with self.subTest(source=source,dest=dest):
    self.assertEqual(compare([source],[dest])[0]['status'],expected)
  self.assertEqual(compare([a],[renamed,fallback])[0]['status'],'Ambiguous')
 def test_indexed_track_and_photo(self):
  a={'kind':'track','artist':'Artist','album_artist':'Artist','album':'Album','title':'Track','disc':1,'track':2,'year':2000,'key':'1','files':[],'collections':[],'summary':''}
  self.assertEqual(compare([a],[dict(a,key='2')])[0]['status'],'Probable match')
  self.assertEqual(compare([a],[dict(a,key='2',track=3)])[0]['status'],'Source only')
  p=dict(a,kind='photo',files=[{'sha256':'abc','size':1,'resolution':None,'codec':None}])
  self.assertEqual(compare([p],[dict(p,key='2',title='Renamed')])[0]['status'],'Identical')
  self.assertEqual(compare([p],[dict(p,key='2',files=[{'sha256':'def','size':1,'resolution':None,'codec':None}])])[0]['status'],'Source only')
 def test_media_evidence(self):
  a={'size':100,'resolution':'1080p','codec':'H.264','audio':'aac','bitrate':1000}
  b=dict(a,resolution='1080',codec='avc',bitrate=None)
  self.assertEqual(file_evidence(a,b),('Probable match',[]))
  self.assertEqual(file_evidence(a,dict(b,bitrate=1100)),('Needs verification',['bitrate']))
  self.assertEqual(file_evidence(a,dict(b,size=101)),('Different files',['size']))
  self.assertEqual(file_evidence(dict(a,sha256='a'),dict(b,sha256='a',bitrate=1100)),('Identical',[]))
  self.assertEqual(file_evidence(dict(a,sha256='a'),dict(b,sha256='b'))[0],'Different files')
  self.assertEqual(media_evidence([a],[dict(b,bitrate=1100)])[0:2],('Needs verification',[]))
  self.assertEqual(media_evidence([a,a],[b])[0:2],('Different files',[1]))
 def test_comparison_verification_status(self):
  f={'size':100,'resolution':'1080','codec':'h264','bitrate':1000}
  a={'edition':'','ids':['imdb://1'],'title':'A','year':2000,'key':'1','files':[f],'collections':[],'summary':''}
  b=dict(a,key='2',files=[dict(f,bitrate=1100)])
  row=compare([a],[b])[0]
  self.assertEqual(row['status'],'Needs verification')
  self.assertEqual(source_candidates(row),[])
  self.assertEqual(row['file_differences'][0]['fields'],['bitrate'])
  a['files'][0]['sha256']='a';b['files'][0]['sha256']='a'
  self.assertEqual(compare([a],[b])[0]['status'],'Identical')
 def test_movie_file_identity_fallback(self):
  f={'filename':'300 (Extended).mp4','size':1610612736,'resolution':'1080','codec':'h264'}
  a={'edition':'Extended','ids':['imdb://old'],'title':'300','year':2007,'key':'1','files':[f],'collections':[],'summary':'','added':'2020-04-26'}
  b=dict(a,key='2',edition='',ids=['tmdb://new'],year=2006,files=[dict(f,filename='300 (Extended).MP4')],added='2026-12-18')
  row=compare([a],[b])[0]
  self.assertEqual(row['b']['key'],'2')
  self.assertEqual(row['status'],'Metadata differs')
  self.assertEqual(source_candidates(row),[])
  self.assertEqual(len(compare([a],[b])),1)
  self.assertTrue(matches(a,b))
  for other in (dict(b,files=[dict(f,size=f['size']+1)]),dict(b,title='Unrelated'),dict(b,edition='Theatrical'),dict(b,files=[dict(f,filename='Other.mp4')])):
   self.assertFalse(matches(a,other))
   row=compare([a],[other])[0]
   if other['files'][0]['filename'].casefold()==f['filename'].casefold() and other['files'][0]['size']==f['size']:
    self.assertEqual(row['status'],'Needs verification')
    self.assertTrue(row['identity_unconfirmed'])
    self.assertEqual(source_candidates(row),[])
   else: self.assertEqual(row['status'],'Source only')
  self.assertEqual(compare([a],[b,dict(b,key='3')])[0]['status'],'Ambiguous')
 def test_movie_file_identity_with_checksums(self):
  f={'filename':'Movie.mp4','size':100,'sha256':'same'}
  a={'edition':'Extended','ids':['imdb://1'],'title':'Old title','year':2007,'key':'1','files':[f],'collections':[],'summary':''}
  b=dict(a,key='2',title='New title',edition='Other',ids=['imdb://2'],files=[dict(f,filename='Renamed.mp4')])
  self.assertTrue(matches(a,b))
  self.assertEqual(compare([a],[b])[0]['status'],'Identical')
  different=dict(a,key='3',edition='',ids=['imdb://2'],files=[dict(f,sha256='different')])
  self.assertFalse(matches(a,different))
 def test_movie_edition_in_title_from_plex(self):
  f={'filename':'300 (Extended).mp4','size':1610612736,'resolution':'1080','codec':'h264'}
  source={'edition':'','ids':['imdb://source'],'title':'300','year':2007,'key':'1','files':[f],'collections':[],'summary':'','added':'2020-04-26'}
  dest=dict(source,key='2',title='300 Extended',year=None,ids=[],added='2026-12-14')
  for title in ('300 Extended','300 (Extended)','300 - Extended Cut','300: Extended Edition'):
   candidate=dict(dest,title=title)
   with self.subTest(title=title):
    rows=compare([source],[candidate])
    self.assertEqual(len(rows),1)
    self.assertEqual(rows[0]['b']['key'],'2')
    self.assertEqual(rows[0]['status'],'Metadata differs')
    self.assertEqual(source_candidates(rows[0]),[])
  for candidate in (dict(dest,title='300 Rise of an Empire'),dict(dest,files=[dict(f,size=f['size']+1)]),dict(dest,files=[dict(f,filename='Other.mp4')])):
   row=compare([source],[candidate])[0]
   self.assertEqual(row['status'],'Needs verification' if candidate['title']=='300 Rise of an Empire' else 'Source only')
  self.assertFalse(matches(dict(source,edition='Extended',files=[dict(f,sha256='original')]),dict(dest,edition='Theatrical',files=[dict(f,sha256='other')])))
  self.assertFalse(matches(dict(source,files=[dict(f,sha256='original')]),dict(dest,files=[dict(f,sha256='other')])) )
  self.assertEqual(compare([source],[dest,dict(dest,key='3')])[0]['status'],'Ambiguous')
 def test_previously_verified_unindexed_file(self):
  f={'filename':'Aladdin.mkv','size':100,'part_id':'9','plex_path':'/movies/Aladdin.mkv'}
  a={'edition':'','ids':['imdb://1'],'title':'Aladdin','year':1992,'key':'1','files':[f],'collections':[],'summary':''}
  q=dict(a='src',b='dst',al='Movies',bl='Movies')
  dest=SimpleNamespace(exists=lambda p:True,size=lambda p:100)
  config={'destination':dest}
  op=dict(rating_key='1',part_id='9',src=f['plex_path'],size=100)
  job=dict(smb=config,state='completed with issues',q=q,ops=[op],outcomes={0:dict(result='identical',actual='destination')})
  def rows():
   result=compare([a],[])
   result[0]['source_candidates']=source_candidates(result[0])
   return result
  result=rows();apply_verified_destinations(result,q,config,[job])
  self.assertEqual(result[0]['status'],'Awaiting Plex library scan')
  self.assertEqual(result[0]['source_candidates'],[])
  dest.size=lambda p:101
  result=rows();apply_verified_destinations(result,q,config,[job])
  self.assertEqual(result[0]['source_candidates'],[0])
  self.assertEqual(result[0]['status'],'Source only')
 def test_destination_path_present_not_verified(self):
  f={'filename':'Aladdin.mkv','size':100,'plex_path':'/movies/Aladdin.mkv'}
  row={'a':{'files':[f]},'b':None,'status':'Source only','source_candidates':[0]}
  ns=check_destination_paths.__globals__
  ns['relative_path']=lambda path,prefix: ['Aladdin.mkv']
  dest=SimpleNamespace(root='share',path=lambda parts:parts[0],exists=lambda path:True,probe_file=lambda path:100)
  check_destination_paths([row],{'destination':dest,'source_prefix':'/movies'})
  self.assertEqual(row['status'],'Destination file present')
  self.assertEqual(row['present_unverified'],[0])
  self.assertEqual(row['source_candidates'],[])
 def test_comparison_classifies_missing_conflict_and_unchecked(self):
  files=[{'filename':name,'size':100,'plex_path':'/movies/'+name} for name in ('present.mkv','missing.mkv','conflict.mkv','denied.mkv','after.mkv')]
  def row(): return {'a':{'files':files},'b':None,'status':'Source only','source_candidates':list(range(len(files)))}
  r=row()
  summary=check_destination_paths([r])
  self.assertEqual(r['status'],'Storage not checked')
  self.assertEqual(r['source_candidates'],[])
  self.assertEqual(r['unchecked_candidates'],list(range(5)))
  self.assertFalse(summary['connected'])
  calls=[]
  def inspect(f):
   name=f['filename'];calls.append(name)
   if name=='denied.mkv': raise PermissionError()
   return {'present.mkv':100,'missing.mkv':None,'conflict.mkv':99}[name]
  r=row()
  summary=check_destination_paths([r],inspect=inspect)
  self.assertEqual(r['source_candidates'],[1])
  self.assertEqual(r['present_unverified'],[0])
  self.assertEqual(r['conflict_candidates'],[2])
  self.assertEqual(r['unchecked_candidates'],[3,4])
  self.assertEqual(calls,['present.mkv','missing.mkv','conflict.mkv','denied.mkv'])
  self.assertTrue(summary['interrupted'])
  self.assertEqual(summary['unchecked'],2)
 def test_conflicting_file_is_not_missing(self):
  f={'filename':'movie.mkv','size':100,'plex_path':'/movies/movie.mkv'}
  r={'a':{'files':[f]},'b':None,'status':'Source only','source_candidates':[0]}
  check_destination_paths([r],inspect=lambda f:99)
  self.assertEqual(r['status'],'Destination file conflict')
  self.assertEqual(r['source_candidates'],[])
  self.assertEqual(r['conflict_candidates'],[0])
 def test_smb_probe_missing_vs_permission(self):
  tree=ast.parse(Path(__file__).with_name('smb_storage.py').read_text())
  cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and any(isinstance(m,ast.FunctionDef) and m.name=='probe_file' for m in n.body))
  method=next(m for m in cls.body if isinstance(m,ast.FunctionDef) and m.name=='probe_file')
  import errno,stat
  ns={'errno':errno,'stat':stat}
  exec(compile(ast.Module(body=[method],type_ignores=[]),'probe_file','exec'),ns)
  def missing(*args,**kw): raise FileNotFoundError(errno.ENOENT,'missing')
  def denied(*args,**kw): raise PermissionError(errno.EACCES,'denied')
  obj=SimpleNamespace(client=SimpleNamespace(stat=missing),kw={})
  self.assertIsNone(ns['probe_file'](obj,'missing'))
  obj.client.stat=denied
  with self.assertRaises(PermissionError): ns['probe_file'](obj,'denied')
  obj.client.stat=lambda *a,**k:SimpleNamespace(st_mode=stat.S_IFREG,st_size=100)
  self.assertEqual(ns['probe_file'](obj,'existing'),100)
 def test_smb_existing_target_no_write(self):
  tree=ast.parse(Path(__file__).with_name('smb_storage.py').read_text())
  cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and any(isinstance(m,ast.FunctionDef) and m.name=='publish' for m in n.body))
  method=next(m for m in cls.body if isinstance(m,ast.FunctionDef) and m.name=='publish')
  ns={'hashlib':hashlib}
  exec(compile(ast.Module(body=[method],type_ignores=[]),'publish','exec'),ns)
  publish=ns['publish']
  data=b'movie';target=SimpleNamespace(exists=lambda p:True,size=lambda p:len(data),digest=lambda p:hashlib.sha256(data).hexdigest())
  phases=[]
  self.assertEqual(publish(target,'existing',[data],len(data),progress=lambda p,n:phases.append(p)),('identical','existing'))
  self.assertIn('verifying existing file (no copy)',phases)
  self.assertEqual(publish(target,'existing',[data],len(data),sidecar=True),'identical')
  with self.assertRaises(FileExistsError): publish(target,'existing',[b'other'],len(data))
  with self.assertRaises(ValueError): publish(target,'existing',[b'mo'],len(data))
 def test_batched_movie_inventory(self):
  def item(n,detail=False):
   raw=ET.fromstring(f'<Video ratingKey="{n}" title="Movie {n}" addedAt="123" viewCount="1"><Guid id="imdb://{n}"/><Media id="1" videoCodec="h264"><Part id="1" file="/movies/{n}.mkv" size="100"/></Media></Video>')
   if detail: raw.append(ET.Element('Collection',tag='Favorites'))
   return SimpleNamespace(ratingKey=n,_data=raw,_autoReload=True)
  items=[item(n) for n in range(1,86)]
  class Section:
   type='movie'
   def __init__(self): self.calls=[]
   def all(self,**kwargs): self.page=kwargs['container_size'];return items
   def fetchItems(self,keys,**kwargs):
    self.calls.append(keys)
    return [item(n,True) for n in reversed(keys)]
  section=Section()
  self.assertEqual(library_items(section),items)
  self.assertEqual(section.page,200)
  result=comparison_movie_details(section,items)
  self.assertEqual([len(c) for c in section.calls],[40,40,5])
  self.assertEqual([x.ratingKey for x in result],list(range(1,86)))
  self.assertTrue(all(not x._autoReload and x._data.find('Collection') is not None for x in result))
  self.assertTrue(all(x._autoReload for x in items))
 def test_batch_detail_compatibility_fallback(self):
  raw=ET.fromstring('<Video ratingKey="1" title="One" addedAt="123" viewCount="1"><Media id="1"><Part id="1" file="/movie.mp4" size="100"/></Media></Video>')
  original=SimpleNamespace(ratingKey=1,_data=raw,_autoReload=True)
  class Section:
   def fetchItems(self,keys,**kwargs): return [SimpleNamespace(ratingKey=1,_data=ET.fromstring('<Video ratingKey="1" title="One"/>'),_autoReload=True)]
  self.assertIs(comparison_movie_details(Section(),[original])[0],original)
  class Unsupported:
   def fetchItems(self,keys,**kwargs): raise ValueError('not supported')
  self.assertEqual(comparison_movie_details(Unsupported(),[original]),[original])
if __name__=='__main__': unittest.main()

