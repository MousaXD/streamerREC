import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest.mock import patch
import main
import state_store
from recovery import recover_record
from library_annotations import normalize_labels


class AnnotationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.path=self.root/'fixture.mp4'
        self.path.write_bytes(b'fixture')
        self.rec={'id':'fixture','status':'completed','filepath':str(self.path),
                  'filename':self.path.name,'bytes':7,'created_at':123,'duration_seconds':20,
                  'platform':'TikTok','url':'https://www.tiktok.com/@fixture/live','account_username':'fixture'}
        for name,value in [('RECORDINGS_DIR',self.root),('STATE_FILE',self.root/'state.json'),('recordings',{'fixture':self.rec}),('channels',{}),('settings',{}),('_backup_busy',set()),('HARDENED',True)]:
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)

    async def test_labels_persist_backup_recovery_and_playback_exclusion(self):
        result=await main.recording_labels('fixture',main.RecordingLabelsRequest(tags=[' Music ','music','Live'],collections=['Favorites']))
        self.assertEqual(result['tags'],['Music','Live'])
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['fixture']['collections'],['Favorites'])
        await main.recording_playback('fixture',main.PlaybackPositionRequest(seconds=11.5))
        self.assertEqual((await main.recording_viewers('fixture'))['playback_position'],11.5)
        meta=main._backup_metadata(self.rec)
        self.assertNotIn('playback_position',meta);self.assertNotIn('last_played_at',meta)
        self.assertEqual(meta['tags'],['Music','Live'])
        recovered=recover_record({'recording':meta,'ref':{'media':'fixture.mp4','bytes':7,'verified_at':99}},self.root)
        self.assertEqual(recovered['collections'],['Favorites'])
        self.assertEqual(recovered['tags'],['Music','Live'])

    async def test_invalid_labels_and_position(self):
        for tags in (['x'*65],['bad\ntext'],[' '],['x']*21):
            with self.assertRaises(main.HTTPException):
                await main.recording_labels('fixture',main.RecordingLabelsRequest(tags=tags,collections=[]))
        for seconds in (-1,float('nan'),float('inf'),22):
            with self.assertRaises(main.HTTPException):
                await main.recording_playback('fixture',main.PlaybackPositionRequest(seconds=seconds))
        self.assertNotIn('tags',self.rec);self.assertNotIn('playback_position',self.rec)

    async def test_label_edit_rejected_during_backup(self):
        main._backup_busy.add('fixture')
        with self.assertRaises(main.HTTPException) as error:
            await main.recording_labels('fixture',main.RecordingLabelsRequest(tags=['test'],collections=[]))
        self.assertEqual(error.exception.status_code,409)

    async def test_thumbnail_real_video_and_cached_frame(self):
        subprocess.run(['ffmpeg','-y','-v','error','-f','lavfi','-i','color=c=blue:s=160x240:r=5',
                        '-t','1','-threads','1','-c:v','libx264',str(self.path)],check=True,timeout=10)
        response=await main.recording_thumbnail('fixture')
        self.assertEqual(response.media_type,'image/jpeg')
        self.assertTrue(response.body.startswith(b'\xff\xd8'))
        self.assertLessEqual(len(response.body),256*1024)
        self.assertEqual((await main.recording_thumbnail('fixture')).body,response.body)
        self.path.unlink()
        with self.assertRaises(main.HTTPException):
            await main.recording_thumbnail('fixture')
