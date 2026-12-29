"""Automatic MKV preview and real FFmpeg streaming regressions."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app as pb


@unittest.skipUnless(shutil.which('node'), 'Node.js is optional for frontend regressions')
class PreviewUI(unittest.TestCase):
    def test_auto_mkv_uses_transcoding_and_falls_back(self):
        html=Path(__file__).with_name('index.html').read_text()
        player=html[html.index('let mediaBase=null'):html.index('function selectVisible()')]
        script="""
const assert=require('node:assert/strict');
const elements=new Map(), timers=new Map();let serial=0;
function setTimeout(fn,delay){timers.set(++serial,{fn,delay});return serial;}
function clearTimeout(id){timers.delete(id);}
const $=id=>{if(!elements.has(id))elements.set(id,{value:'auto',open:true,paused:true,
 currentTime:0,duration:10,volume:1,readyState:0,handlers:{},classList:{remove(){},add(){}},
 setAttribute(){},removeAttribute(k){delete this[k]},load(){},pause(){this.paused=true},
 play(){this.paused=false;return Promise.resolve()},addEventListener(name,fn){this.handlers[name]=fn},
 contains(){return false}});return elements.get(id)};
const document={};
""" + player + """
mediaBase='/media-preview/test/0/a/0';
const p=$('mediaPlayer');
mediaFile={filename:'Movie.MKV',codec:'hevc',audio:'dts'};loadMediaMode();
assert.deepEqual(playbackModes,['ffmpeg','transcode']);
assert.match(p.src,/mode=ffmpeg/);
assert.equal(p.preload,'auto');
p.handlers.loadedmetadata();
assert.equal(previewReady,false,'container metadata alone does not prove the first frame decoded');
const timer=timers.get(previewStartupTimer);assert.ok(timer.delay>45000);
previewResume=true;timer.fn();
assert.match(p.src,/mode=transcode/);assert.equal(previewResume,true);
p.handlers.loadeddata();assert.equal(previewReady,true);assert.equal(previewStartupTimer,null);
p.handlers.error();assert.match($('mediaMessage').textContent,/failed/);
assert.equal(p.src,undefined,'a terminal failure must release the stream');
mediaFile={filename:'Movie.unknown',container:'matroska',codec:'h264',audio:'aac'};loadMediaMode();
assert.match(p.src,/mode=ffmpeg/);
assert.deepEqual(playbackModes,['ffmpeg','transcode']);
const stale=timers.get(previewStartupTimer).fn;
p.handlers.error();assert.match(p.src,/mode=transcode/);
stale();assert.match(p.src,/mode=transcode/);
$('mediaMode').value='direct';loadMediaMode();assert.match(p.src,/mode=direct/);
$('mediaMode').value='auto';mediaFile={filename:'Movie.mp4',container:'mp4',codec:'h264',audio:'aac'};
loadMediaMode();assert.deepEqual(playbackModes,['direct','remux','transcode','ffmpeg']);
audioPreview=true;mediaFile={filename:'Music.mka',container:'matroska'};loadMediaMode();
assert.deepEqual(playbackModes,['direct','transcode','ffmpeg']);
audioPreview=false;mediaFile={filename:'Movie.mkv'};loadMediaMode();
const last=previewStartupTimer;assert.ok(timers.has(last));
$('mediaModal').handlers.close();assert.equal(timers.has(last),false);
"""
        result=subprocess.run(['node','-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and FFprobe are optional for media integration tests')
class PreviewStream(unittest.TestCase):
    def test_mkv_with_incompatible_codecs_is_transcoded_to_playable_mp4(self):
        # Synthetic video and silent audio: exercise Matroska demux and genuine re-encoding.
        with tempfile.TemporaryDirectory() as directory:
            original=Path(directory)/'source.mkv'
            output=Path(directory)/'preview.mp4'
            make=subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=24',
                '-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-t','3','-c:v','mpeg4',
                '-c:a','ac3','-threads','2',str(original)],capture_output=True,timeout=20)
            self.assertEqual(make.returncode,0,make.stderr)
            original_bytes=original.read_bytes()
            upstream=Mock(status_code=200)
            upstream.iter_content.side_effect=lambda chunk_size: (original_bytes[i:i+chunk_size] for i in range(0,len(original_bytes),chunk_size))
            part=SimpleNamespace(id=1,file='/movies/source.mkv',key='/library/parts/1/file.mkv')
            plex=SimpleNamespace(_token='test-token',url=Mock(return_value='http://plex/library/parts/1/file.mkv'),
                fetchItem=Mock(return_value=SimpleNamespace(media=[SimpleNamespace(parts=[part])])))
            owner='preview-test'
            servers={'a':dict(owner=owner,connection=plex)}
            movie=dict(key='1',kind='movie',files=[dict(part_id='1',plex_path=part.file,
                filename='source.mkv',codec='mpeg4',audio='ac3',duration=3000)])
            plans={'plan':(dict(a='a'),[dict(a=movie,b=None)])}
            with patch.dict(pb.SERVERS,servers,clear=True),patch.dict(pb.PLANS,plans,clear=True),patch.object(pb.LOGIN,'owns_session',return_value=True),patch.object(pb,'connect',return_value=plex),patch.object(pb.requests,'get',return_value=upstream) as get:
                client=pb.app.test_client()
                with client.session_transaction() as session: session.update(owner=owner,csrf='test')
                response=client.get('/media-preview/plan/0/a/0?mode=ffmpeg&offset=0',buffered=True)
                try:
                    self.assertEqual(response.status_code,200,response.data[:200])
                    self.assertEqual(response.mimetype,'video/mp4')
                    output.write_bytes(response.data)
                finally:
                    response.close()
                self.assertEqual(get.call_args.kwargs['headers']['X-Plex-Token'],'test-token')
                self.assertEqual(get.call_args.kwargs['allow_redirects'],False)
                plex.url.assert_called_once_with(part.key,includeToken=False)
                upstream.close.assert_called_once()
                self.assertFalse(pb.STREAMS.get(owner))
            probe=subprocess.run(['ffprobe','-v','error','-show_streams','-of','json',str(output)],
                capture_output=True,check=True,timeout=10)
            streams=json.loads(probe.stdout)['streams']
            self.assertEqual([s['codec_name'] for s in streams],['h264','aac'])
            self.assertEqual(streams[0]['pix_fmt'],'yuv420p')
            decoded=subprocess.run(['ffmpeg','-v','error','-i',str(output),'-f','null','-'],
                capture_output=True,timeout=15)
            self.assertEqual(decoded.returncode,0,decoded.stderr)
            self.assertEqual(original.read_bytes(),original_bytes)
