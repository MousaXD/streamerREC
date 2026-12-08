"""Exercise real legacy/candidate worker processes on disposable local data.

Requires Git history and host rclone; never contacts the production socket.
The historical worker deliberately receives unsupported/status requests only
inside the temporary fixture, where its legacy age-reaper is safe to expose.
"""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LEGACY = 'd18984c804a6b769f9f04f9abaed6c6aadba464d'
FILES = ('backup_worker.py', 'offline_transcription.py',
         'recording_library.py', 'transcript_tools.py')


def historical_source_available():
    if not shutil.which('git'):
        return False
    return subprocess.run(['git','cat-file','-e',LEGACY+':backup_worker.py'],
                          cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                          timeout=5).returncode == 0


@unittest.skipUnless(hasattr(socket,'AF_UNIX') and shutil.which('rclone')
                     and historical_source_available(), 'Requires host rclone and legacy Git source')
class ReleaseWorkerCompatibilityTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='sr-worker-release-')
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.recordings = self.root/'media'
        self.control = self.root/'control'
        self.destination = self.root/'destination'
        self.legacy = self.root/'legacy'
        self.candidate = self.root/'candidate'
        for directory in (self.recordings,self.control,self.destination,self.legacy,self.candidate):
            directory.mkdir()
        for name in FILES:
            (self.legacy/name).write_bytes(subprocess.check_output(
                ['git','show',LEGACY+':'+name],cwd=ROOT,timeout=5))
            (self.candidate/name).write_bytes((ROOT/name).read_bytes())
        self.config = self.root/'rclone.conf'
        self.config.touch(mode=0o600)
        self.sock = self.control/'worker.sock'
        self.media = self.recordings/'fixture.mp4'
        self.media.write_bytes(b'synthetic release fixture'*1024)
        self.metadata = {'id':'fixture','platform':'TikTok','account_username':'fixture'}

    @contextmanager
    def worker(self, source):
        env = {'PATH':os.defpath,'HOME':str(self.root),'RCLONE_CONFIG':str(self.config),
               'PYTHONDONTWRITEBYTECODE':'1','LANG':'C.UTF-8'}
        # CLI entry point, exact exported source, no inherited configuration.
        proc = subprocess.Popen([sys.executable,str(source/'backup_worker.py'),
                                 '--recordings',str(self.recordings),'--control',str(self.control)],
                                cwd=source,env=env,stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic()+5
            while time.monotonic()<deadline:
                if proc.poll() is not None:
                    self.fail('Disposable worker exited before readiness')
                try:
                    if self.request('ping')['ok']:
                        break
                except OSError:
                    pass
                time.sleep(.05)
            else:
                self.fail('Disposable worker did not start')
            yield
        finally:
            proc.terminate()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill();proc.wait(timeout=5)

    def request(self, op, **kwargs):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(15)
            client.connect(str(self.sock))
            client.sendall(json.dumps({'op':op,**kwargs}).encode()+b'\n')
            with client.makefile('rb') as stream:
                return json.loads(stream.readline(1024*1024))

    def success(self, op, **kwargs):
        result = self.request(op,**kwargs)
        self.assertTrue(result.get('ok'),op)
        return result

    def test_actual_legacy_candidate_and_rollback_receipt_compatibility(self):
        with self.worker(self.legacy):
            ping = self.success('ping')
            self.assertEqual(ping,{'ok':True,'busy':False,'transfer':None})
            receipt = self.success('sync',source=self.media.name,
                                   destination=str(self.destination),metadata=self.metadata)['ref']
            self.assertTrue(self.success('verify',ref=receipt)['verified'])
            self.assertFalse(self.success('transcription_status')['busy'])
        with self.worker(self.candidate):
            ping = self.success('ping')
            self.assertEqual(ping['worker_status_protocol'],1)
            status = self.success('worker_status')
            expected = hashlib.sha256()
            for name in FILES:
                payload = (self.candidate/name).read_bytes()
                expected.update(name.encode('ascii')+b'\0'+len(payload).to_bytes(8,'big')+payload)
            self.assertEqual(status['source_fingerprint'],expected.hexdigest())
            self.assertEqual(status['busy'],{'transfer':False,'transcription':False,'playback':False})
            self.assertTrue(self.success('verify',ref=receipt)['verified'])
            result = self.success('read_range',ref=receipt,offset=5,count=100)
            self.assertEqual(base64.b64decode(result['data']),self.media.read_bytes()[5:105])
            token = 'a'*32
            self.assertIs(self.success('restore',ref=receipt,token=token)['restored'],True)
            self.assertEqual((self.control/'staging'/(token+'.media')).read_bytes(),self.media.read_bytes())
            self.assertEqual(self.success('worker_status')['staging']['token_files'],1)
            self.success('discard_stage',token=token)
            self.metadata['is_favorite'] = True
            updated = self.success('sync_metadata',ref=receipt,metadata=self.metadata)['ref']
            self.assertNotEqual(receipt['metadata'],updated['metadata'])
        with self.worker(self.legacy):
            self.assertTrue(self.success('verify',ref=updated)['verified'])
            recovered = self.success('catalog_record',destination=str(self.destination),metadata=updated['metadata'])
            self.assertEqual(recovered['recording'],self.metadata)
            self.assertIs(self.success('restore',ref=updated,token='b'*32)['restored'],True)
            self.assertEqual((self.control/'staging'/('b'*32+'.media')).read_bytes(),self.media.read_bytes())

    def test_safe_ping_discovery_and_legacy_status_side_effect(self):
        stage = self.control/'staging';stage.mkdir()
        token = stage/('c'*32+'.media')
        def historical_fixture():
            token.write_bytes(b'synthetic historical media')
            old = time.time()-7*86400
            os.utime(token,(old,old))
        historical_fixture()
        with self.worker(self.legacy):
            self.assertNotIn('worker_status_protocol',self.success('ping'))
            self.assertTrue(token.exists(),'legacy ping must not reap stages')
            # This would be unsafe on production; prove the side effect on
            # an explicitly disposable synthetic stage only.
            self.assertFalse(self.request('worker_status')['ok'])
            self.assertFalse(token.exists())
            historical_fixture()
            self.success('transcription_status')
            self.assertFalse(token.exists())
        historical_fixture()
        with self.worker(self.candidate):
            self.assertEqual(self.success('ping')['worker_status_protocol'],1)
            self.assertEqual(self.success('worker_status')['staging']['token_files'],1)
            self.success('transcription_status')
            self.assertFalse(self.request('unsupported_fixture_operation')['ok'])
            self.assertTrue(token.exists())
