import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import state_store
from highlight_suggestions import suggestions


class HighlightTests(unittest.TestCase):
    def test_real_peaks_and_rates_not_gaps(self):
        rec={'duration_seconds':600,'viewer_target_interval_seconds':15,
             'viewer_samples':[{'seconds':10,'viewers':10},{'seconds':25,'viewers':40},
                               {'seconds':200,'viewers':100},{'seconds':590,'viewers':1000}],
             'like_samples':[{'seconds':300,'room_id':'123','total':10},
                             {'seconds':315,'room_id':'123','total':40},
                             {'seconds':500,'room_id':'123','total':4000}]}
        out=suggestions(rec,30)
        self.assertTrue(any(r['metric']=='viewer_growth' and r['moment']==25 and r['value']==30 for r in out))
        self.assertTrue(any(r['metric']=='viewer_peak' and r['value']==1000 for r in out))
        self.assertTrue(any(r['metric']=='like_rate' and r['value']==120 for r in out))
        self.assertTrue(all(0<=r['start']<r['end']<=600 for r in out))
        self.assertTrue(all(a['end']<=b['start'] for a,b in zip(out,out[1:])))
        self.assertFalse(any(r['metric']=='viewer_growth' and r['moment'] in (200,590) for r in out))
        self.assertFalse(any(r['metric']=='like_rate' and r['moment']>315 for r in out))
        self.assertEqual(suggestions({'viewer_samples':rec['viewer_samples']}),[])
        self.assertEqual(suggestions({'duration_seconds':100}),[])

    def test_source_and_room_change_not_growth(self):
        rec={'duration_seconds':100,'viewer_samples':[{'seconds':10,'viewers':1,'room_id':'1','source':'a'},
              {'seconds':20,'viewers':99,'room_id':'2','source':'a'},
              {'seconds':30,'viewers':999,'room_id':'2','source':'b'}]}
        self.assertFalse(any(r['metric']=='viewer_growth' for r in suggestions(rec,15)))


class ClipIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_clip_preserves_source_and_durable_index(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);path=root/'source.mp4'
            proc=await asyncio.create_subprocess_exec('ffmpeg','-v','error','-f','lavfi','-i','color=c=blue:s=64x64:r=10',
                '-t','4','-c:v','libx264','-threads','1','-g','10',str(path))
            self.assertEqual(await proc.wait(),0)
            original=path.read_bytes()
            rec={'id':'source','status':'completed','filename':path.name,'filepath':str(path),'bytes':len(original),'created_at':123,
                 'duration_seconds':4,'url':'https://www.tiktok.com/@fixture/live','platform':'TikTok',
                 'viewer_samples':[{'seconds':2,'viewers':8}]}
            with patch.object(main,'RECORDINGS_DIR',root),patch.object(main,'STATE_FILE',root/'state.json'),patch.object(main,'recordings',{'source':rec}),patch.object(main,'channels',{}),patch.object(main,'settings',{}),patch.object(main,'HARDENED',True),patch.object(main,'_clip_busy',set()),patch.object(main,'_backup_busy',set()):
                out=await main.cut_recording('source',main.CutRecordingRequest(start_time=1,end_time=3,title='Fixture clip'))
                self.assertEqual(path.read_bytes(),original)
                clip=main.recordings[out['clip_id']]
                self.assertEqual(clip['source_recording_id'],'source')
                self.assertTrue(clip['is_favorite'])
                self.assertEqual(clip['viewer_samples'],[{'seconds':1,'viewers':8}])
                self.assertTrue(Path(clip['filepath']).is_file())
                self.assertGreater(clip['duration_seconds'],0)
                self.assertIn(out['clip_id'],state_store.load(main.STATE_FILE)['recordings'])
                self.assertFalse(main._clip_busy)
                main._clip_busy.add('source')
                with self.assertRaises(main.HTTPException) as error:
                    await main.delete_recording('source')
                self.assertEqual(error.exception.status_code,409)
                self.assertTrue(path.exists())
