import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

HAS_WORKER=importlib.util.find_spec('backup_worker') is not None
if HAS_WORKER:
    from backup_worker import BackupWorker

@unittest.skipUnless(HAS_WORKER and shutil.which('rclone'),'Host worker integration requires rclone and host source')
class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='streamrec-backup-test-');self.addCleanup(self.tmp.cleanup);self.base=Path(self.tmp.name).resolve()
        p=patch('backup_worker.Path.home',return_value=self.base);p.start();self.addCleanup(p.stop)
        self.source=self.base/'recordings';self.source.mkdir();self.control=self.base/'control';self.control.mkdir();self.dest=self.base/'destination';self.dest.mkdir()
        self.media=self.source/'sample.mp4';self.media.write_bytes(b'fixture media'*1024);self.worker=BackupWorker(self.source,self.control)
        self.meta={'id':'r1','platform':'TikTok','account_username':'creator','viewer_samples':[{'seconds':1,'viewers':9}]}
    def sync(self):return self.worker.execute({'op':'sync','source':self.media.name,'destination':str(self.dest),'metadata':self.meta})['ref']
    def test_real_copy_check_update_restore_and_corruption(self):
        ref=self.sync();self.assertTrue(self.worker.verify(ref));self.assertEqual(self.sync()['media'],ref['media'])
        side=json.loads((self.dest/ref['metadata']).read_text());self.assertEqual(side['recording'],self.meta)
        self.assertTrue(self.worker.execute({'op':'check_local','source':self.media.name,'ref':ref,'metadata':self.meta})['verified'])
        self.meta['is_favorite']=True;self.assertFalse(self.worker.execute({'op':'check_metadata','ref':ref,'metadata':self.meta})['verified'])
        updated=self.worker.execute({'op':'sync_metadata','ref':ref,'metadata':self.meta})['ref'];self.assertTrue(self.worker.verify(updated));self.assertNotEqual(updated['metadata'],ref['metadata'])
        token='a'*32;self.worker.execute({'op':'restore','ref':updated,'token':token});self.assertEqual((self.control/'staging'/(token+'.media')).read_bytes(),self.media.read_bytes());self.worker.execute({'op':'discard_stage','token':token})
        (self.dest/ref['media']).write_bytes(b'corrupt');self.assertFalse(self.worker.verify(ref));self.assertTrue(self.media.exists())
    def test_path_escape_and_destination_identity(self):
        outside=self.base/'outside.mp4';outside.write_bytes(b'private');(self.source/'link.mp4').symlink_to(outside)
        for p in ('../outside.mp4','link.mp4','/etc/passwd'):
            with self.assertRaises(ValueError):self.worker.source(p)
        for p in (str(self.source),str(self.base),str(self.control)):
            with self.assertRaises(ValueError):self.worker.destination(p)
        ref=self.sync();self.dest.rename(self.base/'old');self.dest.mkdir()
        with self.assertRaises(RuntimeError):self.worker.verify(ref)
