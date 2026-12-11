import ast, unittest, tempfile, pathlib, hashlib, os, shutil
from pathlib import Path
# Extract dependency-free functions so core tests can run before Flask installation.
source=ast.parse(Path(__file__).with_name('app.py').read_text())
exec(compile(ast.Module(body=[n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in ('digest','mapped','subtitles','copy_verified','matches','compare')],type_ignores=[]),'core','exec'))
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
if __name__=='__main__': unittest.main()
