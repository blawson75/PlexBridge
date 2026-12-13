import ast, unittest, tempfile, pathlib, hashlib, os, shutil
from pathlib import Path
# Extract dependency-free functions so core tests can run before Flask installation.
source=ast.parse(Path(__file__).with_name('app.py').read_text())
exec(compile(ast.Module(body=[n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in ('digest','mapped','subtitles','copy_verified','matches','match_index_keys','compare')],type_ignores=[]),'core','exec'))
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
  self.assertEqual(compare([p],[dict(p,key='2',title='Renamed')])[0]['status'],'Probable match')
  self.assertEqual(compare([p],[dict(p,key='2',files=[{'sha256':'def','size':1,'resolution':None,'codec':None}])])[0]['status'],'Source only')
if __name__=='__main__': unittest.main()
