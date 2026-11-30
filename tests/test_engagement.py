import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import main
from engagement import validate_windows,summarize,clip_windows
from recovery import recover_record

def window(start=15,end=30,room='123',**kw):
    return {"start":start,"end":end,"room_id":room,"likes":None,"gifts":None,
            "comments":None,"shares":None,"follows":None,**kw}

class EngagementTests(unittest.TestCase):
    def test_missing_zero_gaps_and_rates(self):
        rows=validate_windows([window(gifts=3,likes=120),window(45,60,gifts=0,comments=10)])
        stats=summarize(rows)
        self.assertEqual(stats['gifts']['total'],3)
        self.assertEqual(stats['gifts']['covered_seconds'],30)
        self.assertEqual(stats['gifts']['per_minute'],6)
        self.assertEqual(stats['gifts']['peak_per_minute'],12)
        self.assertEqual(stats['likes']['per_minute'],480)
        self.assertIsNone(stats['shares']['total'])
        self.assertEqual(clip_windows(rows,15,45),[window(0,15,gifts=3,likes=120)])

    def test_validation(self):
        for rows in ([window(gifts=True)], [window(gifts=-1)], [window()], [window(gifts=1,end=100)],
                     [window(gifts=1),window(20,35,gifts=3)], [window(room='123',gifts=1),window(30,45,room='456',gifts=1)],
                     [window(start=float('nan'),gifts=1)], [window(gifts=1,room='wrong')]):
            with self.assertRaises(ValueError):validate_windows(rows)

    def test_rounding_and_unbounded_integer_validation(self):
        # The old scaled-float length check admitted a stored 999ms window.
        with self.assertRaises(ValueError):
            validate_windows([window(0.0025,1.0015,gifts=1)])
        with self.assertRaises(ValueError):
            validate_windows([window(0,10**1000,gifts=1)])
        rows=validate_windows([window(0.0025,1.004,gifts=1)])
        self.assertEqual(rows,validate_windows(rows))

    def test_fractional_clip_preserves_valid_window_length(self):
        rows=validate_windows([window(0.003,1.003,gifts=1)])
        clipped=clip_windows(rows,0.0005,1.5)
        self.assertEqual(clipped,validate_windows(clipped))
        self.assertEqual(summarize(clipped)['gifts']['per_minute'],60)

    def test_recovery_preserves_counts(self):
        with tempfile.TemporaryDirectory() as d:
            raw={'id':'r','status':'completed','created_at':1,'filename':'fixture.mp4','bytes':100,'platform':'TikTok','url':'https://www.tiktok.com/@fixture/live',
                 'engagement_windows':[window(gifts=3)],'duration_seconds':60}
            ref={'media':'fixture.mp4','bytes':100,'verified_at':100}
            rec=recover_record({'recording':raw,'ref':ref},Path(d))
            self.assertEqual(rec['engagement_windows'],raw['engagement_windows'])

class InputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        now=time.time()
        url='https://www.tiktok.com/@fixture/live'
        self.rec={'id':'r','status':'recording','url':url,'viewer_room_id':'123','media_started_at':now-60,'last_media_at':now,
                  'viewer_samples':[{'seconds':59,'viewers':5,'room_id':'123','observed_at':now}]}
        for name,val in [('recordings',{'r':self.rec}),('channels',{'c':{'recording_id':'r','url':url}}),('settings',{'engagement_input':True})]:
            p=patch.object(main,name,val);p.start();self.addCleanup(p.stop)
        p=patch.object(main,'_save_state_sync',return_value=True);self.save=p.start();self.addCleanup(p.stop)
    async def send(self,*rows):
        return await main.ingest_engagement('r',main.EngagementInput(windows=[main.EngagementWindow(**r) for r in rows]))
    async def test_targets_idempotence_and_room(self):
        self.assertEqual((await main.engagement_targets())['targets'][0]['room_id'],'123')
        first=window(gifts=4)
        self.assertEqual(await self.send(first),{'accepted':1,'duplicates':0})
        self.assertEqual(await self.send(first),{'accepted':0,'duplicates':1})
        with self.assertRaises(main.HTTPException):await self.send(window(gifts=5))
        with self.assertRaises(main.HTTPException):await self.send(window(30,45,room='456',gifts=1))
        with self.assertRaises(main.HTTPException):await self.send(window(30,100,gifts=1))
        with self.assertRaises(main.HTTPException):await self.send(window(20,40,gifts=1))
        self.assertEqual(await self.send(window(30,45,comments=0)),{'accepted':1,'duplicates':0})
        self.assertEqual((await main.recording_viewers('r'))['engagement']['summary']['gifts']['total'],4)
        self.assertEqual(main._backup_metadata(self.rec)['engagement_windows'],self.rec['engagement_windows'])
        self.assertNotIn('engagement_windows',main._public_recording(self.rec))
    async def test_stale_room_and_disabled(self):
        self.rec['viewer_samples'][-1]['observed_at']-=100
        self.assertEqual((await main.engagement_targets())['targets'],[])
        with self.assertRaises(main.HTTPException):await self.send(window(gifts=1))
        main.settings['engagement_input']=False
        with self.assertRaises(main.HTTPException) as err:await self.send(window(gifts=1))
        self.assertEqual(err.exception.status_code,403)
