"""Exercise item-level counts and the shared inline/modal progress renderer."""
from pathlib import Path
import shutil
import subprocess
import unittest

import app as pb


class ItemProgressTests(unittest.TestCase):
    def test_counts_media_items_not_files_or_subtitles(self):
        job = {
            'progress': {'total': 7},
            'rows': [{'a': {'kind': k}} for k in ['movie', 'movie', 'movie', 'track', 'photo']],
            'ops': [
                {'row_index': 0}, {'row_index': 0}, {'row_index': 0, 'sidecar': True},
                {'row_index': 1, 'subtitles': [{}]}, {'row_index': 2},
                {'row_index': 3}, {'row_index': 4},
            ],
            'outcomes': {
                0: {'result': 'copied'}, 2: {'result': 'failed'},
                3: {'result': 'identical'}, 4: {'result': 'failed'},
                5: {'result': 'copied'}, 6: {'result': 'identical'},
            },
        }
        counts = pb.transfer_progress(job)['media_items']
        self.assertEqual(counts['movie'], dict(total=3, copied=0, identical=1, failed=1))
        self.assertEqual(counts['track'], dict(total=1, copied=1, identical=0, failed=0))
        self.assertEqual(counts['photo'], dict(total=1, copied=0, identical=1, failed=0))
        job['outcomes'][1] = {'result': 'identical'}
        self.assertEqual(pb.transfer_progress(job)['media_items']['movie'],
                         dict(total=3, copied=1, identical=1, failed=1))
        self.assertEqual(job['progress'], {'total': 7})  # read-only summary

    def test_partial_multi_file_failure_is_not_transferred(self):
        job = dict(progress={}, rows=[{'a': {'kind': 'video'}}],
                   ops=[{'row_index': 0}, {'row_index': 0}],
                   outcomes={0: {'result': 'copied'}, 1: {'result': 'failed'}})
        self.assertEqual(pb.transfer_progress(job)['media_items']['video'],
                         dict(total=1, copied=0, identical=0, failed=1))
        self.assertIsNone(pb.transfer_progress({'ops': []}))


@unittest.skipUnless(shutil.which('node'), 'Node.js is optional for frontend regression tests')
class ProgressRendererTests(unittest.TestCase):
    def test_inline_and_modal_share_live_progress(self):
        html = Path(__file__).with_name('index.html').read_text()
        funcs = html[html.index('function formatBytes('):html.index('async function refreshTransferredRows(')]
        ids = ['State', 'Items', 'Current', 'FileBar', 'FileText', 'TotalBar', 'TotalText',
               'Rate', 'Counts', 'Subs', 'Scan', 'Metadata']
        for prefix in ['transfer', 'inlineTransfer']:
            for suffix in ids:
                self.assertIn(f'id="{prefix}{suffix}"', html)
        script = """
const assert=require('node:assert/strict');
const elements=new Map(), $=id=>{if(!elements.has(id))elements.set(id,{});return elements.get(id)};
let inlineTransferId=null;
function showActivity(){inlineTransferId=null;$('inlineTransferProgress').hidden=true;}
""" + funcs + """
const j={state:'running',progress:{phase:'copying',current:'movie.mp4',index:2,
 total:3,media_total:2,subtitle_total:1,bytes:250,size:500,finished_bytes:500,
 total_bytes:1000,copied:1,skipped:0,failed:0,media_items:{movie:{total:2,copied:1,identical:0,failed:0}}}};
showInlineTransfer('active',j);
renderTransfer(j);
assert.equal($('inlineTransferProgress').hidden,false);
assert.equal($('transferSection').hidden,false);
assert.equal($('inlineTransferFileBar').value,50);
assert.equal($('inlineTransferTotalBar').value,75);
assert.match($('inlineTransferItems').textContent,/Movies: 1 of 2 ready · 1 transferred/);
assert.equal($('transferItems').textContent,$('inlineTransferItems').textContent);
assert.equal($('transferTotalBar').value,$('inlineTransferTotalBar').value);
// Viewing a previous job does not override the active inline progress.
renderTransfer({state:'completed',progress:{total:1,skipped:1,media_items:{track:{total:1,copied:0,identical:1,failed:0}}}});
assert.match($('transferItems').textContent,/Music tracks: 1 of 1 ready · 0 transferred · 1 already present/);
assert.equal($('inlineTransferTotalBar').value,75);
// File work can finish while Plex is still preserving metadata.
Object.assign(j.progress,{phase:'preserving date added and watched status',current:'',bytes:0,finished_bytes:1000,skipped:2,metadata_total:2,metadata_done:1});
showInlineTransfer('active',j);
assert.equal($('inlineTransferFileBar').value,100);
assert.equal($('inlineTransferTotalBar').value,100);
assert.match($('inlineTransferState').textContent,/In progress/);
assert.match($('inlineTransferMetadata').textContent,/1 of 2 verified/);
assert.match(formatTransferItems({media_items:{video:{total:2,copied:1,identical:0,failed:1}}}),/Videos: 1 of 2 ready.*1 need attention/);
assert.match(formatTransferItems({media_items:{photo:{total:1,copied:1,identical:0,failed:0}}}),/Photos: 1 of 1 ready/);
"""
        result = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
