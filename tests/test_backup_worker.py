import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

HAS_WORKER=importlib.util.find_spec('backup_worker') is not None
if HAS_WORKER:
    from backup_worker import BackupWorker
    import backup_worker


@unittest.skipUnless(HAS_WORKER and hasattr(os,'O_NOFOLLOW') and hasattr(os,'O_DIRECTORY'),
                     'Host worker staging inventory requires Unix directory descriptors')
class WorkerDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        fixture=tempfile.TemporaryDirectory(prefix='streamrec-worker-status-')
        self.addCleanup(fixture.cleanup)
        self.base=Path(fixture.name).resolve()
        self.source=self.base/'recordings';self.source.mkdir()
        self.control=self.base/'control';self.control.mkdir()
        self.stage=self.control/'staging'
        self.worker=BackupWorker(self.source,self.control)

    def test_missing_and_unsafe_stage_never_created_or_followed(self):
        result=self.worker.staging_inventory()
        self.assertEqual(result['state'],'missing')
        self.assertEqual(result['scanned'],0)
        self.assertFalse(self.stage.exists())
        external=self.base/'external';external.mkdir()
        (external/('a'*32+'.media')).write_bytes(b'private fixture')
        self.stage.symlink_to(external,target_is_directory=True)
        result=self.worker.staging_inventory()
        self.assertEqual(result['state'],'unavailable')
        self.assertEqual(result['token_files'],0)
        self.assertTrue(self.stage.is_symlink())

    def test_inventory_aggregates_only_metadata_without_names_or_content(self):
        import time
        self.stage.mkdir()
        token=self.stage/('a'*32+'.media')
        token.write_bytes(b'1234')
        os.utime(token,(time.time()-999999,time.time()-999999))
        workspace=self.stage/'.restore-fixture';workspace.mkdir(mode=0o700)
        (workspace/'download.media').write_bytes(b'12345')
        (workspace/'partial.media').write_bytes(b'12')
        nested=workspace/'nested';nested.mkdir()
        (nested/'not-scanned').write_bytes(b'123456789')
        (workspace/'link').symlink_to(token)
        external=self.base/'external';external.write_bytes(b'private fixture')
        os.link(external,self.stage/('b'*32+'.media'))
        (self.stage/'unrecognized-private-name').write_bytes(b'unknown')
        os.mkfifo(self.stage/('d'*32+'.media'))
        public_workspace=self.stage/'.restore-not-private';public_workspace.mkdir(mode=0o755)
        public_workspace.chmod(0o755)
        (public_workspace/'not-scanned').write_bytes(b'123456789')
        with patch('backup_worker.digest',side_effect=AssertionError('must not hash staged media')),patch.object(Path,'open',side_effect=AssertionError('must not read staged media')):
            result=self.worker.staging_inventory()
        self.assertEqual(result,{'state':'available','scanned':10,'truncated':False,
                                 'token_files':1,'token_bytes':4,'workspaces':1,
                                 'workspace_files':2,'workspace_bytes':7,'unrecognized':6})
        self.assertNotIn('a'*32,json.dumps(result))
        self.assertNotIn('private',json.dumps(result))
        self.assertTrue(token.exists())
        self.assertTrue(external.exists())

    def test_inventory_cap_includes_nested_entries(self):
        self.stage.mkdir()
        workspace=self.stage/'.restore-fixture';workspace.mkdir(mode=0o700)
        for i in range(10):
            (workspace/f'fixture-{i}').write_bytes(b'x')
        with patch('backup_worker.STAGING_SCAN_LIMIT',4):
            result=self.worker.staging_inventory()
        self.assertEqual(result['state'],'available')
        self.assertTrue(result['truncated'])
        self.assertEqual(result['scanned'],4)
        self.assertEqual(result['workspaces'],1)
        self.assertEqual(result['workspace_files'],3)
        self.assertEqual(result['workspace_bytes'],3)

    def test_browse_scan_counts_irrelevant_entries_and_reports_truncation(self):
        with patch('backup_worker.Path.home',return_value=self.base):
            folder=self.base/'browse';folder.mkdir()
            for i in range(12):(folder/f'file-{i}').touch()
            with patch('backup_worker.BROWSE_SCAN_LIMIT',3):
                result=self.worker.browse(str(folder))
            self.assertTrue(result['truncated'])
            self.assertEqual(result['folders'],[])
            self.assertFalse(self.worker.browse(str(folder))['truncated'])

    def test_busy_reply_has_bounded_socket_timeout(self):
        from unittest.mock import Mock
        from backup_worker import BoundedBackupServer,Handler
        with BoundedBackupServer(str(self.control/'busy.sock'),Handler) as server:
            for _ in range(8):self.assertTrue(server.slots.acquire(blocking=False))
            request=Mock();request.sendall.side_effect=TimeoutError('synthetic slow peer')
            with patch.object(server,'shutdown_request') as shutdown:
                server.process_request(request,None)
            request.settimeout.assert_called_once_with(backup_worker.BUSY_REPLY_TIMEOUT)
            shutdown.assert_called_once_with(request)

    def test_response_utf8_frame_and_oversize_error(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'response.sock'
        def send():
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(2);client.connect(str(sock));client.sendall(b'{"op":"verify"}\n')
                with client.makefile('rb') as stream:return stream.readline()
        with BoundedBackupServer(str(sock),Handler) as server:
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                result={'fixture':'界'*60}
                self.assertGreater(len(json.dumps({'ok':True,**result}).encode()),256)
                with patch('backup_worker.MAX_RESPONSE',256),patch.object(self.worker,'execute',return_value=result):
                    line=send();self.assertLessEqual(len(line),256)
                    self.assertEqual(json.loads(line),{'ok':True,**result})
                with patch('backup_worker.MAX_RESPONSE',256),patch.object(self.worker,'execute',return_value={'fixture':'x'*300}):
                    self.assertFalse(json.loads(send())['ok'])
            finally:server.shutdown();thread.join(3)

    def test_worker_status_during_concurrent_activity_and_legacy_ping(self):
        import hashlib
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        expected=hashlib.sha256()
        for name in ('backup_worker.py','offline_transcription.py','recording_library.py','transcript_tools.py'):
            payload=(Path(backup_worker.__file__).resolve().parent/name).read_bytes()
            expected.update(name.encode('ascii')+b'\0'+len(payload).to_bytes(8,'big')+payload)
        release=threading.Event()
        entered=threading.Event()
        def blocked(*args):
            entered.set();release.wait(5)
            return {'data':'fixture'}
        self.worker.read_range=blocked
        sock=self.control/'status.sock'
        with BoundedBackupServer(str(sock),Handler) as server:
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def send(req):
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                    with client.makefile('rb') as stream:return json.loads(stream.readline())
            results=[]
            playback=threading.Thread(target=lambda:results.append(send({'op':'read_range','ref':{},'offset':0,'count':1})),daemon=True)
            server.transfer_lock.acquire()
            self.worker.transcription_lock.acquire()
            playback.start()
            try:
                self.assertTrue(entered.wait(2))
                with patch('backup_worker._source_fingerprint',side_effect=AssertionError('must use import-time fingerprint')):
                    result=send({'op':'worker_status'})
                self.assertEqual(result['protocol_version'],1)
                self.assertEqual(result['source_fingerprint'],expected.hexdigest())
                self.assertEqual(result['busy'],{'transfer':True,'transcription':True,'playback':True})
                self.assertEqual(result['active_work_requests'],1)
                self.assertEqual(result['staging']['state'],'missing')
                self.assertEqual(send({'op':'ping'}),{'ok':True,'busy':True,'transfer':None,'worker_status_protocol':1,'read_range_fast_protocol':1,'catalog_record_fast_protocol':1})
            finally:
                release.set();playback.join(5)
                server.transfer_lock.release();self.worker.transcription_lock.release()
                try:
                    self.assertEqual(send({'op':'worker_status'})['busy'],{'transfer':False,'transcription':False,'playback':False})
                finally:
                    server.shutdown();thread.join(5)
            self.assertEqual(results,[{'ok':True,'data':'fixture'}])

    def test_status_reports_discovery_and_response_delivery_as_active(self):
        import socket
        import threading
        import time
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'delivery.sock'
        entered=threading.Event();release=threading.Event()
        delivering=threading.Event();finish=threading.Event();results=[];errors=[]
        def browse(*args,**kwargs):
            entered.set()
            if not release.wait(5):raise RuntimeError('fixture deadline')
            return {'fixture_delivery':True}
        real_send=socket.socket.sendall
        def sendall(connection,payload,*args,**kwargs):
            if b'fixture_delivery' in payload:
                delivering.set()
                if not finish.wait(5):raise RuntimeError('fixture deadline')
            return real_send(connection,payload,*args,**kwargs)
        def send(req):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(6);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        def run():
            try:results.append(send({'op':'browse'}))
            except Exception as exc:errors.append(exc)
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch.object(self.worker,'browse',side_effect=browse),
              patch.object(socket.socket,'sendall',new=sendall)):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            client=threading.Thread(target=run,daemon=True);client.start()
            try:
                self.assertTrue(entered.wait(2))
                for phase in ('discovery','response'):
                    if phase=='response':
                        release.set();self.assertTrue(delivering.wait(2))
                    status=send({'op':'worker_status'})
                    self.assertEqual(status['busy'],{'transfer':False,'transcription':False,'playback':False})
                    self.assertEqual(status['active_work_requests'],1)
                finish.set();client.join(3)
                deadline=time.monotonic()+2
                while send({'op':'worker_status'})['active_work_requests'] and time.monotonic()<deadline:
                    time.sleep(.01)
                self.assertEqual(send({'op':'worker_status'})['active_work_requests'],0)
            finally:
                release.set();finish.set();client.join(3);server.shutdown();thread.join(3)
            self.assertFalse(errors);self.assertEqual(results,[{'ok':True,'fixture_delivery':True}])

    def test_status_capacity_survives_blocked_work_and_inventory(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'reserve.sock'
        release=threading.Event()
        entered=[threading.Event() for _ in range(6)]
        def blocked(index,result):
            entered[index].set()
            if not release.wait(8):raise RuntimeError('fixture deadline')
            return result
        def send(req):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        original_execute=self.worker.execute
        def execute(req):
            if req['op']=='discard_stage':return original_execute(req)
            return blocked(0 if req['op']=='sync' else 1,{'fixture':True})
        def read(ref,offset,count):return blocked(3+offset,{'data':'fixture'})
        results=[];errors=[];clients=[]
        def launch(req,index):
            def run():
                try:results.append(send(req))
                except Exception as exc:errors.append(exc)
            thread=threading.Thread(target=run,daemon=True);clients.append(thread);thread.start()
            self.assertTrue(entered[index].wait(2))
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch.object(self.worker,'execute',side_effect=execute),
              patch.object(self.worker,'browse',side_effect=lambda *args,**kwargs:blocked(2,{'folders':[]})),
              patch.object(self.worker,'read_range',side_effect=read),
              patch.object(self.worker,'staging_inventory',side_effect=lambda:blocked(5,{'state':'missing'})) as inventory):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                launch({'op':'sync'},0);launch({'op':'catalog'},1);launch({'op':'browse'},2)
                # Discovery cannot consume another work slot while browse is blocked.
                self.assertIn('discovery is already running',send({'op':'destinations'})['error'])
                launch({'op':'read_range','ref':{},'offset':0,'count':1},3)
                launch({'op':'read_range','ref':{},'offset':1,'count':1},4)
                launch({'op':'worker_status'},5)
                self.assertFalse(send({'op':'browse'})['ok'])
                # The explicitly named, regular single-link staged token is
                # reclaimable even with every ordinary work slot occupied.
                self.stage.mkdir();token='a'*32
                staged=self.stage/(token+'.media');staged.write_bytes(b'x'*4096)
                unrelated=self.stage/('b'*32+'.media');unrelated.write_bytes(b'keep')
                self.assertEqual(send({'op':'discard_stage','token':token}),{'ok':True})
                self.assertFalse(staged.exists());self.assertEqual(unrelated.read_bytes(),b'keep')
                for _ in range(3):
                    self.assertTrue(send({'op':'ping'})['ok'])
                    status=send({'op':'worker_status'})
                    self.assertTrue(status['ok']);self.assertTrue(status['busy']['transfer']);self.assertTrue(status['busy']['playback'])
                    self.assertEqual(status['staging']['state'],'unavailable');self.assertTrue(status['staging']['truncated'])
                self.assertEqual(status['active_work_requests'],5)
                inventory.assert_called_once()
            finally:
                release.set()
                for client in clients:client.join(3)
                server.shutdown();thread.join(3)
            self.assertFalse(errors);self.assertEqual(len(results),6)
            self.assertTrue(all(result['ok'] for result in results))

    def test_discard_stage_cannot_race_restore_and_retries_after_release(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'staging-lock.sock';token='c'*32
        self.stage.mkdir();path=self.stage/(token+'.media')
        started=threading.Event();release=threading.Event();results=[];errors=[]
        original=self.worker.execute
        def execute(req):
            if req['op']=='restore':
                started.set()
                if not release.wait(5):raise RuntimeError('fixture deadline')
                path.write_bytes(b'fixture media')
                return {'restored':True}
            return original(req)
        def send(req):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        def restore():
            try:results.append(send({'op':'restore','token':token}))
            except Exception as exc:errors.append(exc)
        with BoundedBackupServer(str(sock),Handler) as server,patch.object(self.worker,'execute',side_effect=execute):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            client=threading.Thread(target=restore,daemon=True);client.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertIn('staging is busy',send({'op':'discard_stage','token':token})['error'])
                self.assertFalse(path.exists())
                release.set();client.join(3)
                self.assertFalse(errors);self.assertEqual(results,[{'ok':True,'restored':True}])
                self.assertEqual(path.read_bytes(),b'fixture media')
                self.assertEqual(send({'op':'discard_stage','token':token}),{'ok':True})
                self.assertFalse(path.exists())
            finally:release.set();client.join(3);server.shutdown();thread.join(3)

    def test_staging_only_discard_reports_transfer_busy(self):
        import socket
        import threading
        import time
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'staging-busy.sock';token='d'*32
        self.stage.mkdir();path=self.stage/(token+'.media');path.write_bytes(b'fixture')
        started=threading.Event();release=threading.Event();results=[];errors=[]
        original=self.worker.execute
        def execute(req):
            if req['op']=='discard_stage':
                started.set()
                if not release.wait(5):raise RuntimeError('fixture deadline')
            return original(req)
        def send(req):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        def discard():
            try:results.append(send({'op':'discard_stage','token':token}))
            except Exception as exc:errors.append(exc)
        with BoundedBackupServer(str(sock),Handler) as server,patch.object(self.worker,'execute',side_effect=execute):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            client=threading.Thread(target=discard,daemon=True);client.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(server.transfer_lock.locked());self.assertTrue(server.staging_lock.locked())
                self.assertTrue(send({'op':'ping'})['busy'])
                self.assertEqual(send({'op':'worker_status'})['busy'],{'transfer':True,'transcription':False,'playback':False})
                self.assertTrue(path.exists())
                release.set();client.join(3)
                self.assertFalse(client.is_alive());self.assertFalse(errors);self.assertEqual(results,[{'ok':True}])
                deadline=time.monotonic()+2
                while server.staging_lock.locked() and time.monotonic()<deadline:time.sleep(.01)
                self.assertFalse(server.staging_lock.locked());self.assertFalse(path.exists())
                self.assertFalse(send({'op':'ping'})['busy'])
                self.assertFalse(send({'op':'worker_status'})['busy']['transfer'])
            finally:release.set();client.join(3);server.shutdown();thread.join(3)

    def test_playback_response_backpressure_does_not_starve_transfer(self):
        import socket
        import threading
        import time
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'backpressure.sock'
        payload='A'*1048576
        calls=[];clients=[]
        def read(*args):
            calls.append(1)
            return {'data':payload}
        def connect(req):
            client=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            client.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,4096)
            client.settimeout(2);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
            return client
        def send(req):
            with connect(req) as client,client.makefile('rb') as stream:
                return json.loads(stream.readline())
        request={'op':'read_range','ref':{},'offset':0,'count':1}
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch.object(self.worker,'read_range',side_effect=read),
              patch.object(self.worker,'read_range_fast',side_effect=read),
              patch.object(self.worker,'execute',return_value={'fixture':True}) as execute,
              patch('backup_worker.PLAYBACK_REPLY_TIMEOUT',.5)):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                for index,op in enumerate(('read_range','read_range_fast')):
                    clients.append(connect({**request,'op':op}))
                    deadline=time.monotonic()+1
                    while len(calls)<=index and time.monotonic()<deadline:time.sleep(.005)
                    self.assertEqual(len(calls),index+1)
                # Both workers have returned data; neither client has read it.
                self.assertEqual(server.playback_active,2)
                for _ in range(3):
                    result=send(request)
                    self.assertFalse(result['ok']);self.assertIn('playback busy',result['error'])
                self.assertEqual(len(calls),2)
                self.assertTrue(send({'op':'ping'})['ok'])
                self.assertTrue(send({'op':'worker_status'})['busy']['playback'])
                self.assertEqual(send({'op':'sync'}),{'ok':True,'fixture':True})
                execute.assert_called_once_with({'op':'sync'})
                # A peer disconnect and the other peer's send deadline both
                # release their reply slots without retaining any work slot.
                clients[0].close()
                deadline=time.monotonic()+2
                while server.playback_active and time.monotonic()<deadline:time.sleep(.01)
                self.assertEqual(server.playback_active,0)
                self.assertFalse(send({'op':'worker_status'})['busy']['playback'])
                self.assertEqual(send(request),{'ok':True,'data':payload})
                self.assertEqual(len(calls),3)
            finally:
                for client in clients:client.close()
                server.shutdown();thread.join(3)

    def test_slow_playback_reader_can_finish_within_reply_deadline(self):
        import socket
        import threading
        import time
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'slow-reader.sock';payload='A'*1048576
        request={'op':'read_range','ref':{},'offset':0,'count':1}
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch.object(self.worker,'read_range',return_value={'data':payload}),
              patch('backup_worker.PLAYBACK_REPLY_TIMEOUT',2)):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(request).encode()+b'\n')
                    deadline=time.monotonic()+1
                    while not server.playback_active and time.monotonic()<deadline:time.sleep(.005)
                    self.assertEqual(server.playback_active,1)
                    time.sleep(.05)
                    received=bytearray()
                    while not received.endswith(b'\n'):
                        block=client.recv(65536)
                        self.assertTrue(block);received.extend(block);time.sleep(.005)
                    self.assertEqual(json.loads(received),{'ok':True,'data':payload})
                deadline=time.monotonic()+1
                while server.playback_active and time.monotonic()<deadline:time.sleep(.005)
                self.assertEqual(server.playback_active,0)
            finally:server.shutdown();thread.join(3)

    def test_reply_serialization_rechecks_proof_epoch(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'proof-reply.sock'
        request=b'{"op":"read_range","ref":{},"offset":0,"count":1}\n'
        original=json.dumps
        def dumps(value,*args,**kwargs):
            raw=original(value,*args,**kwargs)
            if isinstance(value,dict) and value.get('data')=='fixture':
                self.worker.invalidate_playback_proofs()
            return raw
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch.object(self.worker,'read_range',return_value={'data':'fixture'}),
              patch('backup_worker.json.dumps',side_effect=dumps)):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(3);client.connect(str(sock));client.sendall(request)
                    with client.makefile('rb') as stream:result=json.loads(stream.readline())
                self.assertFalse(result['ok'])
                self.assertNotIn('data',result)
                self.assertIn('invalidated',result['error'])
            finally:server.shutdown();thread.join(3)

    def test_opt_in_proof_identity_socket_revocation_and_legacy_shape(self):
        import threading
        import socket
        from backup_worker import BoundedBackupServer,Handler,WORKER_INSTANCE
        sock=self.control/'proof-identity.sock'
        def request(op,**kw):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(3);client.connect(str(sock))
                client.sendall(json.dumps(dict(op=op,**kw)).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch.object(self.worker,'read_range',return_value={'data':'fixture'}),
              patch.object(self.worker,'_execute',return_value={'verified':False})):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                old=request('ping')
                self.assertNotIn('proof_identity',old)
                before=request('ping',proof_identity=True)['proof_identity']
                self.assertEqual(before,{'schema':1,'instance':WORKER_INSTANCE,'epoch':self.worker.proof_snapshot()})
                self.assertEqual(request('read_range',ref={},offset=0,count=1),{'ok':True,'data':'fixture'})
                self.assertEqual(request('read_range',ref={},offset=0,count=1,proof_identity=True),
                                 {'ok':True,'data':'fixture','proof_identity':before})
                negative=request('check_metadata',proof_identity=True)
                self.assertEqual(negative,{'ok':True,'verified':False})
                after=request('ping',proof_identity=True)['proof_identity']
                self.assertEqual(after,{**before,'epoch':before['epoch']+1})
                original=json.dumps
                def dumps(value,*args,**kwargs):
                    raw=original(value,*args,**kwargs)
                    if isinstance(value,dict) and value.get('ok') and 'proof_identity' in value:
                        self.worker.invalidate_playback_proofs()
                    return raw
                with patch('backup_worker.json.dumps',side_effect=dumps):
                    late=request('ping',proof_identity=True)
                self.assertFalse(late['ok']);self.assertNotIn('proof_identity',late)
            finally:server.shutdown();thread.join(3)

    def test_rclone_stdout_limit_and_deadline(self):
        import sys
        tool=self.base/'rclone-fixture'
        tool.write_text('#!'+sys.executable+'\nimport os,time\nos.write(2,b"x"*131072)\nos.write(1,b"x"*131072)\ntime.sleep(10)\n')
        tool.chmod(0o700)
        self.worker.executable=str(tool)
        with self.assertRaisesRegex(RuntimeError,'size limit'):
            self.worker._bounded_output(('fixture',),timeout=5,limit=64)
        tool.write_text('#!'+sys.executable+'\nimport time\ntime.sleep(10)\n')
        with self.assertRaisesRegex(RuntimeError,'timed out'):
            self.worker._bounded_output(('fixture',),timeout=.2,limit=64)

    def test_unreaped_command_quarantines_retries_and_reports_busy(self):
        import os
        import socket
        import subprocess
        import threading
        from unittest.mock import Mock
        from backup_worker import BoundedBackupServer,Handler
        # Model an owned child blocked in the kernel: the read deadline
        # expires, SIGKILL is delivered, but wait still cannot reap it.
        read_fd,write_fd=os.pipe();self.addCleanup(os.close,write_fd)
        proc=Mock();proc.pid=12345;proc.stdout=os.fdopen(read_fd,'rb')
        self.addCleanup(proc.stdout.close)
        proc.wait.side_effect=subprocess.TimeoutExpired('fixture',3)
        proc.poll.return_value=None
        sock=self.control/'quarantine.sock'
        def send(op):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(2);client.connect(str(sock));client.sendall(json.dumps({'op':op}).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch('backup_worker.subprocess.Popen',return_value=proc) as spawn,
              patch('backup_worker.os.killpg') as kill):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with self.assertRaisesRegex(RuntimeError,'timed out'):
                    self.worker._bounded_output(('fixture',),timeout=.01,limit=64)
                self.assertEqual(self.worker.command_active,0)
                self.assertEqual(self.worker.unreaped_commands,[proc])
                self.assertTrue(proc.stdout.closed)
                self.assertFalse(server.transfer_lock.locked())
                self.assertTrue(send('ping')['busy'])
                self.assertTrue(send('worker_status')['busy']['transfer'])
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError,'has not stopped'):
                        self.worker._bounded_output(('fixture',),timeout=.01,limit=64)
                spawn.assert_called_once();kill.assert_called_once_with(proc.pid,backup_worker.signal.SIGKILL)
                proc.poll.return_value=-9
                self.assertFalse(send('ping')['busy'])
                self.assertFalse(send('worker_status')['busy']['transfer'])
                self.assertEqual(self.worker.unreaped_commands,[])
                # A real subsequent command is safe only after poll proves
                # the old process has exited. Model an empty successful pipe.
                read_fd2,write_fd2=os.pipe();os.close(write_fd2)
                next_proc=Mock();next_proc.stdout=os.fdopen(read_fd2,'rb')
                self.addCleanup(next_proc.stdout.close);next_proc.wait.return_value=0
                spawn.return_value=next_proc
                self.assertEqual(self.worker._bounded_output(('fixture',),timeout=1,limit=64),b'')
                self.assertEqual(spawn.call_count,2)
                self.assertEqual(self.worker.command_active,0)
                self.assertFalse(self.worker.command_quarantined())
            finally:server.shutdown();thread.join(3)

    def test_command_admission_released_after_spawn_failure_and_bounded(self):
        with patch('backup_worker.subprocess.Popen',side_effect=OSError('fixture')):
            with self.assertRaisesRegex(RuntimeError,'operation failed'):
                self.worker._bounded_output(('fixture',),timeout=.1,limit=64)
        self.assertEqual(self.worker.command_active,0)
        self.assertFalse(self.worker.command_quarantined())
        with patch('backup_worker.MAX_RCLONE_COMMANDS',2):
            self.worker._admit_command();self.worker._admit_command()
            try:
                with patch('backup_worker.subprocess.Popen',side_effect=AssertionError('must not spawn')):
                    with self.assertRaisesRegex(RuntimeError,'capacity busy'):
                        self.worker._bounded_output(('fixture',),timeout=.1,limit=64)
            finally:
                self.worker._finish_command(None,False);self.worker._finish_command(None,False)
        self.assertEqual(self.worker.command_active,0)

    def test_interrupted_frame_never_dispatches_and_drip_feed_expires(self):
        import socket
        import threading
        import time
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'frames.sock'
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch('backup_worker.REQUEST_READ_TIMEOUT',.25),
              patch.object(self.worker,'execute',return_value={'fixture':True}) as execute):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def connect():
                client=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
                client.settimeout(2);client.connect(str(sock));return client
            try:
                with connect() as client:
                    client.sendall(b'{"op":"restore"}')
                    client.shutdown(socket.SHUT_WR)
                    self.assertFalse(json.loads(client.makefile('rb').readline())['ok'])
                execute.assert_not_called()
                with connect() as client:
                    client.sendall(b'{')
                    started=time.monotonic()
                    for _ in range(7):
                        time.sleep(.05)
                        try:client.sendall(b' ')
                        except BrokenPipeError:break
                    self.assertFalse(json.loads(client.makefile('rb').readline())['ok'])
                    self.assertLess(time.monotonic()-started,1)
                execute.assert_not_called()
                for payload in (b'{"op":"ping","op":"restore"}\n',
                                b'{"op":"restore","receipt":{"size":1,"size":2}}\n',
                                b'{"op":"restore","offset":NaN}\n',
                                b'{"op":"restore","offset":1e999}\n',
                                b'{"op":"restore","receipt":{"size":-1e999}}\n',
                                b'{"op":"restore"}\n{}\n'):
                    with connect() as client:
                        client.sendall(payload)
                        self.assertFalse(json.loads(client.makefile('rb').readline())['ok'])
                execute.assert_not_called()
                with connect() as client:
                    client.sendall(b'{"op":"restore"}\n')
                    self.assertEqual(json.loads(client.makefile('rb').readline()),{'ok':True,'fixture':True})
                execute.assert_called_once_with({'op':'restore'})
            finally:server.shutdown();thread.join(4)

    def test_slow_catalog_scan_does_not_block_backup_transfers(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer, Handler

        entered = threading.Event()
        release = threading.Event()

        def blocked_catalog(*args):
            entered.set()
            release.wait(5)
            return {'entries': []}

        sock = self.control / 'catalog.sock'
        with BoundedBackupServer(str(sock), Handler) as server:
            server.worker = self.worker
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def send(request):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(3)
                    client.connect(str(sock))
                    client.sendall(json.dumps(request).encode() + b'\n')
                    with client.makefile('rb') as stream:
                        return json.loads(stream.readline())

            request = {'op': 'catalog', 'destination': '/fixture'}
            results = []
            with (patch.object(self.worker, 'catalog', side_effect=blocked_catalog),
                  patch.object(self.worker, 'verify', return_value=True)):
                listing = threading.Thread(target=lambda: results.append(send(request)), daemon=True)
                listing.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertFalse(send({'op': 'ping'})['busy'])
                    self.assertTrue(send({'op': 'verify', 'ref': {}})['verified'])
                    self.assertIn('already running', send(request)['error'])
                finally:
                    release.set()
                    listing.join(4)
                    server.shutdown()
                    thread.join(4)
            self.assertEqual(results, [{'ok': True, 'entries': []}])

    def test_strict_stat_response_and_receipt_validation_before_remote_io(self):
        ref={'destination':'fixture:folder','media':'StreamRec/TikTok/user/r1/'+'a'*32+'/media.mp4',
             'metadata':'StreamRec/TikTok/user/r1/'+'a'*32+'/recording-'+'b'*32+'.json',
             'md5':'a'*32,'metadata_md5':'b'*32,'bytes':1,'metadata_bytes':1}
        for changed in ({'metadata_bytes':True},{'metadata_bytes':backup_worker.MAX_REQUEST+1},
                        {'media':'StreamRec/TikTok/user/other/'+'a'*32+'/media.mp4'},
                        {'md5':'c'*32},{'bytes':10**100}):
            with patch.object(self.worker,'checked_destination') as destination:
                with self.assertRaises(ValueError): self.worker.verify({**ref,**changed})
                destination.assert_not_called()
        good={'IsDir':False,'Size':1,'Hashes':{'MD5':'A'*32}}
        for value in (None, [], {'Size':1,'Hashes':{'MD5':'a'*32}},
                      {**good,'Size':True},{**good,'Size':1.0},{**good,'Hashes':None},
                      {**good,'Hashes':{'MD5':'a'*32,'md5':'b'*32}},good):
            with patch.object(self.worker,'run',return_value=json.dumps(value)):
                self.assertEqual(self.worker.stat_matches('fixture:folder',ref['media'],'a'*32,1),value is good)

    def test_playback_admission_is_shared_between_local_and_remote(self):
        import threading
        release=threading.Event()
        entered=threading.Barrier(3)
        def blocked(*args):
            entered.wait(timeout=3);release.wait(3)
            return {'data':'fixture'}
        self.worker.local_read=blocked
        self.worker.remote_read=blocked
        results=[]
        threads=[threading.Thread(target=lambda destination=destination:results.append(
            self.worker.read_range({'destination':destination},0,1))) for destination in ('/fixture','fixture:')]
        for thread in threads:thread.start()
        try:
            entered.wait(timeout=3)
            with self.assertRaisesRegex(RuntimeError,'playback busy'):
                self.worker.read_range({'destination':'/fixture'},0,1)
            with self.assertRaisesRegex(RuntimeError,'playback busy'):
                self.worker.read_range_fast({'destination':'/fixture'},0,1)
        finally:
            release.set()
            for thread in threads:thread.join(5)
        self.assertEqual(results,[{'data':'fixture'}]*2)
        with patch.object(self.worker,'remote_read',return_value={'data':'next'}):
            self.assertEqual(self.worker.read_range({'destination':'fixture:'},0,1),{'data':'next'})


@unittest.skipUnless(HAS_WORKER and hasattr(os,'pread') and hasattr(os,'O_NOFOLLOW'),
                     'Mounted fast playback requires Unix file descriptors')
class FastMountedPlaybackTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        import time
        fixture=tempfile.TemporaryDirectory(prefix='streamrec-fast-playback-')
        self.addCleanup(fixture.cleanup)
        self.base=Path(fixture.name).resolve()
        p=patch('backup_worker.Path.home',return_value=self.base);p.start();self.addCleanup(p.stop)
        self.source=self.base/'recordings';self.source.mkdir()
        self.control=self.base/'control';self.control.mkdir()
        self.dest=self.base/'destination';self.dest.mkdir()
        self.worker=BackupWorker(self.source,self.control)
        p=patch.object(self.worker,'run',side_effect=AssertionError('No rclone commands in fast playback'));p.start();self.addCleanup(p.stop)
        self.payload=b'fixture media'*50000
        md5=hashlib.md5(self.payload,usedforsecurity=False).hexdigest()
        relative='StreamRec/TikTok/fixture/r1/'+md5+'/sample.mp4'
        self.media=self.dest/relative;self.media.parent.mkdir(parents=True)
        self.media.write_bytes(self.payload)
        self.ref={'destination':str(self.dest),'destination_identity':self.worker.identity(str(self.dest)),
                  'media':relative,'md5':md5,'bytes':len(self.payload),
                  'verification_method':'size_and_metadata','quick_checked_at':time.time(),
                  'remote_mtime_ns':self.media.stat().st_mtime_ns}
        metadata=self.worker.metadata_payload(self.ref,{'id':'r1'})
        meta_md5=hashlib.md5(metadata,usedforsecurity=False).hexdigest()
        self.meta=self.media.parent/('recording-'+meta_md5+'.json');self.meta.write_bytes(metadata)
        self.ref.update(metadata=str(self.meta.relative_to(self.dest)),metadata_md5=meta_md5,metadata_bytes=len(metadata))

    def read(self, ref=None, offset=11, count=200):
        import base64
        result=self.worker.execute({'op':'read_range_fast','ref':self.ref if ref is None else ref,'offset':offset,'count':count})
        return base64.b64decode(result['data'],validate=True)

    def recover_fast(self, **changes):
        return self.worker.execute({'op':'catalog_record_fast','destination':str(self.dest),
                                    'destination_identity':self.ref['destination_identity'],
                                    'metadata':self.ref['metadata'],**changes})

    def test_removal_stage_is_never_a_worker_source(self):
        import hashlib,os
        public=self.source/'fixture.mp4';public.write_bytes(b'fixture')
        stage=self.source/('.streamrec-removal-'+hashlib.sha256(os.fsencode(public.name)).hexdigest()[:32])
        stage.mkdir();private=stage/public.name;private.write_bytes(b'foreign')
        for path in (public,private):
            with self.subTest(path=path.name),self.assertRaises(ValueError):
                self.worker.source(str(path.relative_to(self.source)))
        self.assertEqual(private.read_bytes(),b'foreign')
        self.assertEqual(public.read_bytes(),b'fixture')

    def test_catalog_fast_only_opens_metadata_and_returns_quick_receipt(self):
        import hashlib
        metadata=self.meta.read_bytes()
        original_open=os.open
        def metadata_only(path,*args,**kwargs):
            self.assertEqual(Path(path),self.meta)
            return original_open(path,*args,**kwargs)
        with (patch('backup_worker.os.open',side_effect=metadata_only) as opened,
              patch('backup_worker.hashlib.md5',wraps=hashlib.md5) as hashed,
              patch.object(self.worker,'verify',side_effect=AssertionError('unexpected full verification')),
              patch('backup_worker.bounded_digest',side_effect=AssertionError('unexpected digest stream'))):
            result=self.recover_fast()
            self.assertEqual(opened.call_count,1)
            hashed.assert_called_once_with(metadata,usedforsecurity=False)
        self.assertEqual(result['recording'],{'id':'r1'})
        ref=result['ref']
        self.assertEqual({k:v for k,v in ref.items() if k!='quick_checked_at'},
                         {k:v for k,v in self.ref.items() if k!='quick_checked_at'})
        self.assertGreaterEqual(ref['quick_checked_at'],self.ref['quick_checked_at'])
        self.assertNotIn('verified_at',ref)
        self.assertNotIn('signature',ref)
        self.assertEqual(self.read(ref),self.payload[11:211])

    def test_catalog_fast_requires_exact_mounted_identity_before_io(self):
        with patch.object(self.worker,'checked_destination',side_effect=AssertionError('unexpected destination access')):
            for changes in ({'destination_identity':None},{'destination_identity':{}},
                            {'destination_identity':{'device':True,'inode':1}},
                            {'destination_identity':{'device':1,'inode':-1}},
                            {'destination':'fixture:folder'},{'metadata':'../outside.json'}):
                with self.subTest(changes=changes),self.assertRaises(ValueError):self.recover_fast(**changes)
        wrong={**self.ref['destination_identity'],'inode':self.ref['destination_identity']['inode']+1}
        with self.assertRaisesRegex(RuntimeError,'filesystem changed'):self.recover_fast(destination_identity=wrong)

    def test_catalog_fast_allows_explicit_historical_nested_destination(self):
        nested=self.dest/'legacy';nested.mkdir()
        (self.dest/'StreamRec').rename(nested/'StreamRec')
        identity=self.worker.identity(str(nested))
        result=self.recover_fast(destination=str(nested),destination_identity=identity)
        self.assertEqual(result['ref']['destination'],str(nested))
        self.assertEqual(result['ref']['destination_identity'],identity)
        self.assertEqual(self.read(result['ref']),self.payload[11:211])

    def test_catalog_fast_rejects_bad_hash_schema_and_content_addressed_paths(self):
        import hashlib
        self.meta.write_bytes(b'wrong metadata')
        with self.assertRaisesRegex(ValueError,'checksum mismatch'):self.recover_fast()
        def recover_payload(payload):
            digest=hashlib.md5(payload,usedforsecurity=False).hexdigest()
            meta=self.meta.with_name('recording-'+digest+'.json');meta.write_bytes(payload)
            return self.recover_fast(metadata=str(meta.relative_to(self.dest)))
        for payload in (b'not JSON',b'[]',b'{"schema":2,"recording":{}}',
                        self.worker.metadata_payload({**self.ref,'media':self.ref['media'].replace('sample.mp4','../sample.mp4')},{'id':'r1'}),
                        self.worker.metadata_payload({**self.ref,'media':self.ref['media'].replace('sample.mp4','bad name.mp4')},{'id':'r1'}),
                        self.worker.metadata_payload({**self.ref,'bytes':2**63},{'id':'r1'}),
                        self.worker.metadata_payload(self.ref,{'id':'other'})):
            with self.subTest(payload=payload),self.assertRaises(ValueError):recover_payload(payload)
        valid=self.worker.metadata_payload(self.ref,{'id':'r1'})
        for payload in (valid.replace(b'"schema":1',b'"schema":true'),
                        valid.replace(b'"id":"r1"',b'"id":"other","id":"r1"'),
                        valid.replace(b'"id":"r1"',b'"id":"r1","value":1e999'),
                        valid.replace(b'"id":"r1"',b'"id":"r1","value":NaN')):
            with self.subTest(payload=payload),self.assertRaises(ValueError):recover_payload(payload)

    def test_provider_stat_rejects_ambiguous_json_even_if_last_values_match(self):
        raw=json.dumps({'IsDir':False,'Size':self.ref['bytes'],'Hashes':{'MD5':self.ref['md5']}})
        target='fixture:folder'
        with patch.object(self.worker,'run',return_value=raw):
            self.assertTrue(self.worker.stat_matches(target,self.ref['media'],self.ref['md5'],self.ref['bytes']))
        for data in (raw.replace('"IsDir": false','"IsDir": true, "IsDir": false'),
                     raw.replace('"MD5":','"MD5": "wrong", "MD5":'),
                     raw[:-1]+', "extra": 1e999}'):
            with self.subTest(data=data),patch.object(self.worker,'run',return_value=data):
                self.assertFalse(self.worker.stat_matches(target,self.ref['media'],self.ref['md5'],self.ref['bytes']))

    def test_catalog_fast_rejects_missing_wrong_size_and_symlink_media(self):
        self.media.unlink()
        with self.assertRaises(OSError):self.recover_fast()
        self.media.write_bytes(b'short')
        with self.assertRaisesRegex(RuntimeError,'size or timestamp invalid'):self.recover_fast()
        self.media.unlink()
        foreign=self.base/'foreign.mp4';foreign.write_bytes(self.payload)
        self.media.symlink_to(foreign)
        with self.assertRaisesRegex(ValueError,'symlink'):self.recover_fast()

    def test_catalog_fast_rejects_changes_after_first_media_stat(self):
        original=self.worker.checked_destination
        for mutation in ('timestamp','metadata','mount','size'):
            with self.subTest(mutation=mutation):
                metadata=self.meta.read_bytes()
                calls=0
                def changed(target,identity):
                    nonlocal calls
                    calls+=1
                    if calls==3:
                        if mutation=='timestamp':
                            info=self.media.stat();os.utime(self.media,ns=(info.st_atime_ns,info.st_mtime_ns+10**9))
                        elif mutation=='metadata': self.meta.write_bytes(b'x'*len(metadata))
                        elif mutation=='mount': identity_check.return_value={**self.ref['destination_identity'],'inode':self.ref['destination_identity']['inode']+1}
                        else: self.media.write_bytes(b'short')
                    return original(target,identity)
                with (patch.object(self.worker,'identity',wraps=self.worker.identity) as identity_check,
                      patch.object(self.worker,'checked_destination',side_effect=changed)):
                    with self.assertRaisesRegex(RuntimeError,'changed|size or timestamp invalid'):self.recover_fast()
                self.meta.write_bytes(metadata);self.media.write_bytes(self.payload)

    def test_full_catalog_rejects_replaced_sidecar_after_read_and_revokes_all_caches(self):
        raw=self.meta.read_bytes()
        self.worker.read_range(self.ref,0,1)
        self.worker.read_range_fast(self.ref,0,1)
        self.worker.remote_cache[('fixture',)]=100.
        epoch=self.worker.proof_snapshot()
        verify=self.worker.verify
        def replaced(ref):
            clone=self.meta.with_suffix('.clone');clone.write_bytes(raw);clone.replace(self.meta)
            return verify(ref)
        with patch.object(self.worker,'verify',side_effect=replaced), \
             patch.object(self.worker,'stat_matches',return_value=True):
            with self.assertRaisesRegex(RuntimeError,'metadata changed'):
                self.worker.execute({'op':'catalog_record','destination':str(self.dest),
                    'destination_identity':self.ref['destination_identity'],'metadata':self.ref['metadata']})
        self.assertGreater(self.worker.proof_snapshot(),epoch)
        self.assertFalse(self.worker.playback_cache)
        self.assertFalse(self.worker.fast_metadata_cache)
        self.assertFalse(self.worker.remote_cache)
        self.assertEqual(self.meta.read_bytes(),raw)

    def test_catalog_full_still_requires_verification(self):
        with patch.object(self.worker,'verify',return_value=False) as verify:
            with self.assertRaisesRegex(RuntimeError,'failed checksum verification'):
                self.worker.catalog_record(str(self.dest),self.ref['metadata'])
            verify.assert_called_once()
        with patch.object(self.worker,'verify',return_value=True):
            result=self.worker.catalog_record(str(self.dest),self.ref['metadata'])
        self.assertIn('verified_at',result['ref'])
        self.assertNotIn('quick_checked_at',result['ref'])

    def test_remount_between_approval_and_snapshot_is_not_adopted(self):
        old=self.ref['destination_identity'];new={**old,'inode':old['inode']+1}
        operations=(
            {'op':'verify','ref':self.ref},
            {'op':'check_fast','ref':self.ref},
            {'op':'restore','ref':self.ref,'token':'a'*32},
            {'op':'catalog_record','destination':str(self.dest),'destination_identity':old,'metadata':self.ref['metadata']},
            {'op':'read_range','ref':self.ref,'offset':0,'count':1},
            {'op':'check_metadata','ref':self.ref,'metadata':{'id':'r1'}},
            {'op':'sync_metadata_fast','ref':self.ref,'metadata':{'id':'r1'}},
        )
        for request in operations:
            with self.subTest(op=request['op']),patch.object(self.worker,'identity',side_effect=[old,new]), \
                    patch.object(self.worker,'_verify_target',side_effect=AssertionError('unexpected verification')), \
                    patch('backup_worker.pinned_file',side_effect=AssertionError('unexpected file open')):
                with self.assertRaisesRegex(RuntimeError,'filesystem changed'):self.worker.execute(request)
        self.assertFalse((self.control/'staging').exists())

    def test_sync_does_not_write_to_replacement_destination(self):
        source=self.source/'sample.mp4';source.write_bytes(self.payload)
        old=self.ref['destination_identity'];new={**old,'inode':old['inode']+1}
        for op in ('sync','sync_fast'):
            with self.subTest(op=op),patch.object(self.worker,'identity',side_effect=[old,new]), \
                    patch.object(self.worker,'copy_verified',side_effect=AssertionError('unexpected copy')), \
                    patch.object(self.worker,'copy_mounted_quick',side_effect=AssertionError('unexpected quick copy')):
                with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                    self.worker.execute({'op':op,'source':source.name,'destination':str(self.dest),
                                         'destination_identity':old,'metadata':{'id':'r1'}})

    def test_full_catalog_rejects_remount_after_metadata_read(self):
        old=self.ref['destination_identity'];new={**old,'inode':old['inode']+1}
        with patch.object(self.worker,'identity',side_effect=[old,old,new]), \
                patch.object(self.worker,'verify',side_effect=AssertionError('unexpected verification')):
            with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                self.worker.catalog_record(str(self.dest),self.ref['metadata'],old)

    def test_catalog_scan_and_metadata_check_reject_final_remount(self):
        old=self.ref['destination_identity'];new={**old,'inode':old['inode']+1}
        for request in ({'op':'catalog','destination':str(self.dest),'destination_identity':old},
                        {'op':'check_metadata','ref':self.ref,'metadata':{'id':'r1'}}):
            with self.subTest(op=request['op']),patch.object(self.worker,'identity',side_effect=[old,old,new]):
                with self.assertRaisesRegex(RuntimeError,'filesystem changed'):self.worker.execute(request)
        request={'op':'check_metadata','ref':self.ref,'metadata':{'id':'r1'}}
        self.assertEqual(self.worker.execute(request),{'verified':True})
        self.assertEqual(self.worker.execute({**request,'ref':{**self.ref,'metadata_bytes':self.ref['metadata_bytes']+1}}),{'verified':False})
        with self.assertRaises(ValueError):
            self.worker.execute({**request,'ref':{**self.ref,'metadata':'../foreign.json'}})

    def test_catalog_budget_rejects_partial_result_including_nonmatching_files(self):
        for i in range(12):(self.media.parent/f'irrelevant-{i}').touch()
        with patch('backup_worker.CATALOG_SCAN_LIMIT',6):
            with self.assertRaisesRegex(RuntimeError,'Catalog scan limit'):
                self.worker.catalog(str(self.dest),self.ref['destination_identity'])
        result=self.worker.catalog(str(self.dest),self.ref['destination_identity'])
        self.assertEqual(result['total'],1)

    def test_mounted_stat_rejects_checksum_report_after_file_changed(self):
        def run(*args,**kwargs):
            stamp=self.media.stat().st_mtime_ns
            self.media.write_bytes(b'!'*len(self.payload))
            os.utime(self.media,ns=(self.media.stat().st_atime_ns,stamp))
            return json.dumps({'IsDir':False,'Size':len(self.payload),'Hashes':{'MD5':self.ref['md5']}})
        with patch.object(self.worker,'run',side_effect=run):
            self.assertFalse(self.worker.stat_matches(str(self.dest),self.ref['media'],self.ref['md5'],len(self.payload)))

    def test_interrupted_immutable_copy_retry_does_not_rewrite_existing_file(self):
        source=self.source/'sample.mp4';source.write_bytes(self.payload)
        self.media.unlink()
        def interrupted(*args,**kwargs):
            Path(args[-1]).write_bytes(b'partial')
            raise RuntimeError('synthetic interruption')
        args=(source,str(self.dest),self.ref['media'],self.ref['md5'],len(self.payload))
        with patch.object(self.worker,'run',side_effect=interrupted) as run:
            with self.assertRaisesRegex(RuntimeError,'synthetic interruption'):self.worker.copy_verified(*args)
            with self.assertRaisesRegex(RuntimeError,'Existing immutable backup'):self.worker.copy_verified(*args)
        self.assertEqual(run.call_count,1)
        self.assertEqual(self.media.read_bytes(),b'partial')
        self.assertEqual(source.read_bytes(),self.payload)

    def test_verify_rejects_media_mutation_during_metadata_check(self):
        def stat_matches(destination,relative,md5,size):
            if relative==self.ref['metadata']:
                self.media.write_bytes(b'!'*len(self.payload))
            return True
        with patch.object(self.worker,'stat_matches',side_effect=stat_matches):
            self.assertFalse(self.worker.verify(self.ref))

    def test_explicit_failed_verify_revokes_inflight_and_warm_playback(self):
        self.worker.read_range(self.ref,0,1)
        self.worker.read_range_fast(self.ref,0,1)
        original=os.pread
        def read(fd,count,offset):
            with patch.object(self.worker,'stat_matches',return_value=False):
                self.assertFalse(self.worker.verify(self.ref))
            return original(fd,count,offset)
        with patch('backup_worker.os.pread',side_effect=read):
            with self.assertRaisesRegex(RuntimeError,'invalidated'):
                self.worker.read_range(self.ref,1,1)
        self.assertFalse(self.worker.playback_cache)
        self.assertFalse(self.worker.fast_metadata_cache)
        with patch('backup_worker.bounded_digest',return_value='0'*32):
            with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):
                self.worker.read_range_fast(self.ref,0,1)

    def test_remote_explicit_failed_verify_revokes_warm_range(self):
        ref={**self.ref,'destination':'fixture:folder','destination_identity':None}
        with (patch.object(self.worker,'checked_destination',return_value=ref['destination']),
              patch.object(self.worker,'checked_destination_snapshot',return_value=(ref['destination'],None)),
              patch.object(self.worker,'_verify_target',side_effect=[True,False,False]) as verify,
              patch.object(self.worker,'_bounded_output',return_value=self.payload[:1]) as read):
            self.worker.read_range(ref,0,1)
            self.assertFalse(self.worker.verify(ref))
            with self.assertRaisesRegex(RuntimeError,'failed verification'):
                self.worker.read_range(ref,0,1)
        self.assertEqual(verify.call_count,3)
        self.assertEqual(read.call_count,1)

    def test_failed_full_range_revokes_quick_and_remote_proofs(self):
        self.worker.read_range_fast(self.ref,0,1)
        self.worker.remote_cache[('fixture',)]=100.
        with patch('backup_worker.bounded_digest',return_value='0'*32):
            with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):
                self.worker.read_range(self.ref,0,1)
        self.assertFalse(self.worker.fast_metadata_cache)
        self.assertFalse(self.worker.remote_cache)

    def test_explicit_verify_cannot_publish_after_concurrent_negative(self):
        def verify(*args):
            with patch.object(self.worker,'_verify_target',return_value=False):
                self.assertFalse(self.worker.verify(self.ref))
            return True
        with patch.object(self.worker,'_verify_target',side_effect=verify):
            self.assertFalse(self.worker.verify(self.ref))

    def test_explicit_local_and_metadata_negative_revoke_all_proofs(self):
        source=self.source/'negative.mp4';source.write_bytes(b'foreign bytes')
        for op in ('check_local','check_metadata'):
            with self.subTest(op=op):
                self.worker.read_range(self.ref,0,1)
                self.worker.read_range_fast(self.ref,0,1)
                self.worker.remote_cache[('fixture',)]=100.
                before=self.worker.proof_snapshot()
                result=self.worker.execute({'op':op,'ref':self.ref,'source':source.name,
                                            'metadata':{'id':'changed','platform':'TikTok'}})
                self.assertIs(result['verified'],False)
                self.assertGreater(self.worker.proof_snapshot(),before)
                self.assertFalse(self.worker.playback_cache)
                self.assertFalse(self.worker.fast_metadata_cache)
                self.assertFalse(self.worker.remote_cache)

    def test_failed_preflight_revokes_all_warmed_proofs(self):
        self.worker.read_range(self.ref,0,1)
        self.worker.read_range_fast(self.ref,0,1)
        with patch.object(self.worker,'checked_destination_snapshot',side_effect=RuntimeError('fixture mount unavailable')):
            with self.assertRaisesRegex(RuntimeError,'mount unavailable'):
                self.worker.read_range(self.ref,0,1)
        self.assertFalse(self.worker.playback_cache)
        self.assertFalse(self.worker.fast_metadata_cache)

    def test_invalidated_preflight_never_repopulates_cache(self):
        original=self.worker.checked_destination_snapshot
        def snapshot(*args,**kwargs):
            self.worker.invalidate_playback_proofs()
            return original(*args,**kwargs)
        with patch.object(self.worker,'checked_destination_snapshot',side_effect=snapshot), \
             patch('backup_worker.bounded_digest') as digest:
            with self.assertRaisesRegex(RuntimeError,'invalidated'):
                self.worker.read_range(self.ref,0,1)
            digest.assert_not_called()
        self.assertFalse(self.worker.playback_cache)

    def test_quick_check_rejects_sidecar_replaced_after_checksum(self):
        real_stat=self.worker.mounted_media_stat
        def stat_media(*args):
            stamp=real_stat(*args)
            if len(args)==4 and stat_check.call_count==2:
                self.meta.write_bytes(b'!'*self.ref['metadata_bytes'])
            return stamp
        with patch.object(self.worker,'mounted_media_stat',side_effect=stat_media) as stat_check, \
             patch.object(self.worker,'stat_matches',return_value=True):
            with self.assertRaisesRegex(RuntimeError,'metadata changed'):
                self.worker.execute({'op':'check_fast','ref':self.ref})

    def test_remote_range_rejects_late_provider_read_even_with_fresh_proof(self):
        ref={**self.ref,'destination':'fixture:folder','destination_identity':None}
        elapsed=[100.]
        def verify(*args):
            elapsed[0]+=239
            return True
        def read(*args,**kwargs):
            elapsed[0]+=2
            return self.payload[:1]
        with (patch.object(self.worker,'checked_destination',return_value=ref['destination']),
              patch.object(self.worker,'_verify_target',side_effect=verify),
              patch.object(self.worker,'_bounded_output',side_effect=read),
              patch('backup_worker.time.monotonic',side_effect=lambda:elapsed[0])):
            with self.assertRaisesRegex(RuntimeError,'timed out'):
                self.worker.read_range(ref,0,1)
        self.assertFalse(self.worker.remote_cache)

    def test_metadata_sync_rejects_media_mutation_during_metadata_copy(self):
        for op in ('sync_metadata','sync_metadata_fast'):
            with self.subTest(op=op):
                self.media.write_bytes(self.payload)
                ref={**self.ref,'remote_mtime_ns':self.media.stat().st_mtime_ns}
                def copy(*args):
                    self.media.write_bytes(b'!'*len(self.payload))
                    os.utime(self.media,ns=(self.media.stat().st_atime_ns,ref['remote_mtime_ns']))
                with (patch.object(self.worker,'stat_matches',return_value=True),
                      patch.object(self.worker,'copy_verified',side_effect=copy)):
                    with self.assertRaisesRegex(RuntimeError,'Mounted backup changed'):
                        self.worker.execute({'op':op,'ref':ref,'metadata':{'id':'r1','revision':1}})

    def test_metadata_sync_rejects_replaced_sidecar_after_copy_verification(self):
        def copy(path,destination,relative,md5,size):
            target=Path(self.worker.target_file(destination,relative))
            target.write_bytes(path.read_bytes())
            identity=self.worker.mounted_object_identity(destination,relative,size)
            target.write_bytes(b'!'*size)
            return identity
        with patch.object(self.worker,'stat_matches',return_value=True), \
             patch.object(self.worker,'copy_verified',side_effect=copy):
            with self.assertRaisesRegex(RuntimeError,'metadata changed'):
                self.worker.execute({'op':'sync_metadata','ref':self.ref,'metadata':{'id':'r1','revision':2}})

    def test_quick_check_rejects_remount_during_final_media_stat(self):
        old=self.ref['destination_identity'];new={**old,'inode':old['inode']+1}
        original_stat=self.worker.mounted_media_stat
        with patch.object(self.worker,'identity',wraps=self.worker.identity) as identity, \
                patch.object(self.worker,'stat_matches',return_value=True):
            def stat_media(*args,**kwargs):
                stamp=original_stat(*args,**kwargs)
                if args[3]==self.ref['remote_mtime_ns'] and stat_check.call_count==2:identity.return_value=new
                return stamp
            with patch.object(self.worker,'mounted_media_stat',side_effect=stat_media) as stat_check:
                with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                    self.worker.execute({'op':'check_fast','ref':self.ref})

    def test_full_mounted_playback_rejects_remount_and_clears_cache(self):
        request={'op':'read_range','ref':self.ref,'offset':0,'count':1}
        self.worker.execute(request)
        self.assertTrue(self.worker.playback_cache)
        old=self.ref['destination_identity'];new={**old,'inode':old['inode']+1}
        with patch.object(self.worker,'identity',side_effect=[old,old,old,old,new]):
            with self.assertRaisesRegex(RuntimeError,'filesystem changed'):self.worker.execute(request)
        self.assertFalse(self.worker.playback_cache)

    def test_remote_read_cannot_bypass_mounted_playback_checks(self):
        with patch.object(self.worker,'checked_destination',side_effect=AssertionError('unexpected destination access')):
            with self.assertRaisesRegex(ValueError,'configured remote'):
                self.worker.remote_read(self.ref,0,1)

    def test_retry_rehashes_same_size_edit_with_restored_mtime(self):
        import hashlib
        source=self.source/'sample.mp4';source.write_bytes(self.payload)
        prior={**self.ref,'signature':backup_worker.signature(source)}
        stamp=source.stat().st_mtime_ns
        edited=b'!'*len(self.payload)
        source.write_bytes(edited)
        os.utime(source,ns=(source.stat().st_atime_ns,stamp))
        self.assertEqual(backup_worker.signature(source),prior['signature'])
        new_digest=hashlib.md5(edited,usedforsecurity=False).hexdigest()
        request={'op':'sync_fast','source':source.name,'destination':str(self.dest),
                 'destination_identity':self.ref['destination_identity'],'metadata':{'id':'r1','platform':'TikTok','account_username':'fixture'},'prior':prior}
        def copy(*args,**kwargs):
            target=Path(args[-1]);target.parent.mkdir(parents=True,exist_ok=True)
            self.assertFalse(target.exists())
            target.write_bytes(Path(args[-2]).read_bytes())
        def stat_matches(destination,relative,md5,size):
            self.assertTrue(relative.endswith('.json'),'unexpected remote media hash')
            target=Path(destination)/relative
            return target.exists() and target.stat().st_size==size and backup_worker.digest(target)==md5
        with (patch.object(self.worker,'run',side_effect=copy),
              patch.object(self.worker,'stat_matches',side_effect=stat_matches)):
            result=self.worker.execute(request)['ref']
        self.assertEqual(result['md5'],new_digest)
        self.assertNotEqual(result['media'],prior['media'])
        self.assertEqual((self.dest/result['media']).read_bytes(),edited)
        self.assertEqual(self.media.read_bytes(),self.payload)

    def test_sync_rejects_source_edit_during_media_copy_even_if_mtime_restored(self):
        source=self.source/'sample.mp4';source.write_bytes(self.payload)
        before=backup_worker.signature(source)
        request={'op':'sync_fast','source':source.name,'destination':str(self.dest),
                 'destination_identity':self.ref['destination_identity'],'metadata':{'id':'new','platform':'TikTok','account_username':'fixture'}}
        def copy(*args,**kwargs):
            target=Path(args[-1]);target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(source.read_bytes())
            source.write_bytes(b'!'*len(self.payload))
            os.utime(source,ns=(source.stat().st_atime_ns,before[1]))
        with (patch.object(self.worker,'run',side_effect=copy),
              patch.object(self.worker,'copy_verified',side_effect=AssertionError('must not publish metadata'))):
            with self.assertRaisesRegex(RuntimeError,'Recording changed'):
                self.worker.execute(request)
        self.assertEqual(backup_worker.signature(source),before)

    def test_remote_inflight_verification_cannot_restore_failed_cache(self):
        ref={**self.ref,'destination':'fixture:folder','destination_identity':None}
        calls=0
        def verify(*args):
            nonlocal calls
            calls+=1
            if calls==1:
                with self.assertRaisesRegex(RuntimeError,'failed verification'):
                    self.worker.read_range(ref,0,1)
                return True
            return False
        with (patch.object(self.worker,'checked_destination',return_value=ref['destination']),
              patch.object(self.worker,'_verify_target',side_effect=verify),
              patch.object(self.worker,'_bounded_output',return_value=self.payload[:1])):
            with self.assertRaisesRegex(RuntimeError,'invalidated'):
                self.worker.read_range(ref,0,1)
        self.assertEqual(calls,2)
        self.assertFalse(self.worker.remote_cache)

    def test_remote_range_expiring_during_read_rechecks_before_delivery(self):
        ref={**self.ref,'destination':'fixture:folder','destination_identity':None}
        elapsed=[100.]
        def read(*args,**kwargs):
            if elapsed[0]==159.:elapsed[0]=161.
            return self.payload[:1]
        with (patch.object(self.worker,'checked_destination',return_value=ref['destination']),
              patch.object(self.worker,'_verify_target',side_effect=[True,False]) as verify,
              patch.object(self.worker,'_bounded_output',side_effect=read),
              patch('backup_worker.time.monotonic',side_effect=lambda:elapsed[0])):
            self.worker.read_range(ref,0,1)
            elapsed[0]=159.
            with self.assertRaisesRegex(RuntimeError,'failed verification'):
                self.worker.read_range(ref,0,1)
        self.assertEqual(verify.call_count,2)
        self.assertFalse(self.worker.remote_cache)

    def test_remote_cache_only_publishes_after_successful_range(self):
        ref={**self.ref,'destination':'fixture:folder','destination_identity':None}
        def read(*args,**kwargs):
            self.assertFalse(self.worker.remote_cache)
            return self.payload[:1]
        with (patch.object(self.worker,'checked_destination',return_value=ref['destination']),
              patch.object(self.worker,'_verify_target',return_value=True),
              patch.object(self.worker,'_bounded_output',side_effect=read)):
            self.worker.read_range(ref,0,1)
        self.assertTrue(self.worker.remote_cache)

    def test_full_inflight_checksum_does_not_restore_invalidated_cache(self):
        import hashlib
        import threading
        # Warm a second metadata version. Its range can overlap a cold
        # verification once its own pinned preflight has completed.
        metadata=self.worker.metadata_payload(self.ref,{'id':'r1','revision':2})
        md5=hashlib.md5(metadata,usedforsecurity=False).hexdigest()
        meta=self.meta.with_name('recording-'+md5+'.json');meta.write_bytes(metadata)
        warm={**self.ref,'metadata':str(meta.relative_to(self.dest)),
              'metadata_md5':md5,'metadata_bytes':len(metadata)}
        self.worker.read_range(warm,0,1)
        original=backup_worker.bounded_digest
        real_read=os.pread
        reading=threading.Event();fail=threading.Event();failed=threading.Event()
        errors=[];results=[];calls=[]
        def read(fd,count,offset):
            if offset==1:
                reading.set()
                if not fail.wait(3):raise RuntimeError('fixture deadline')
                return b''
            return real_read(fd,count,offset)
        def warm_read():
            try:self.worker.read_range(warm,1,1)
            except Exception as exc:errors.append(str(exc))
            finally:failed.set()
        def digest_with_failed_read(stream,size,deadline):
            calls.append(size)
            if len(calls)==1:
                fail.set()
                if not failed.wait(3):raise RuntimeError('fixture deadline')
            return original(stream,size,deadline)
        with (patch('backup_worker.bounded_digest',side_effect=digest_with_failed_read),
              patch('backup_worker.os.pread',side_effect=read)):
            thread=threading.Thread(target=warm_read,daemon=True);thread.start()
            try:
                self.assertTrue(reading.wait(2))
                with self.assertRaisesRegex(RuntimeError,'invalidated'):
                    results.append(self.worker.read_range(self.ref,0,1))
            finally:fail.set();thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors,['Backup changed during playback'])
        self.assertEqual(calls,[self.ref['bytes'],self.ref['metadata_bytes']])
        self.assertEqual(len(results),0)
        self.assertFalse(self.worker.playback_cache)

    def test_cold_checksum_lane_rejects_duplicate_and_preserves_quick_and_status(self):
        import base64
        import socket
        import threading
        import time
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'cold-checksum.sock'
        original=backup_worker.bounded_digest
        entered=threading.Event();release=threading.Event();counts={'media':0,'metadata':0}
        results=[];errors=[]
        def hashed(stream,size,deadline):
            kind='media' if os.fstat(stream.fileno()).st_ino==self.media.stat().st_ino else 'metadata'
            counts[kind]+=1
            if kind=='media':
                entered.set()
                if not release.wait(5):raise RuntimeError('fixture deadline')
            return original(stream,size,deadline)
        def send(op,**payload):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps({'op':op,**payload}).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        def full():
            try:results.append(send('read_range',ref=self.ref,offset=0,count=1))
            except Exception as exc:errors.append(str(exc))
        with (BoundedBackupServer(str(sock),Handler) as server,
              patch('backup_worker.bounded_digest',side_effect=hashed)):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            client=threading.Thread(target=full,daemon=True);client.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(self.worker.playback_cache)
                start=time.monotonic()
                second=send('read_range',ref=self.ref,offset=1,count=1)
                self.assertLess(time.monotonic()-start,1)
                self.assertFalse(second['ok']);self.assertIn('playback busy',second['error'])
                quick=send('read_range_fast',ref=self.ref,offset=1,count=1)
                self.assertTrue(quick['ok']);self.assertEqual(base64.b64decode(quick['data']),self.payload[1:2])
                self.assertTrue(send('ping')['ok'])
                self.assertTrue(send('worker_status')['busy']['playback'])
                self.assertEqual(counts,{'media':1,'metadata':1})
                release.set();client.join(3)
                self.assertFalse(client.is_alive());self.assertFalse(errors)
                self.assertEqual(base64.b64decode(results[0]['data']),self.payload[:1])
                # Retried full range uses the completed proof. Fast metadata
                # evidence remains separate and did not substitute for it.
                retry=send('read_range',ref=self.ref,offset=1,count=1)
                self.assertTrue(retry['ok']);self.assertEqual(base64.b64decode(retry['data']),self.payload[1:2])
                self.assertEqual(counts,{'media':1,'metadata':2})
                self.assertEqual(len(self.worker.playback_cache),1)
                self.assertEqual(len(self.worker.fast_metadata_cache),1)
            finally:release.set();client.join(3);server.shutdown();thread.join(3)

    def test_checksum_lane_blocks_second_preflight_before_mount_io(self):
        import threading
        original=self.worker.checked_destination_snapshot
        entered=threading.Event();release=threading.Event();errors=[];results=[]
        def snapshot(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise RuntimeError('fixture deadline')
            return original(*args,**kwargs)
        def read():
            try:results.append(self.worker.read_range(self.ref,0,1))
            except Exception as exc:errors.append(str(exc))
        with patch.object(self.worker,'checked_destination_snapshot',side_effect=snapshot) as checked:
            thread=threading.Thread(target=read,daemon=True);thread.start()
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaisesRegex(RuntimeError,'playback busy'):
                    self.worker.read_range(self.ref,1,1)
                self.assertEqual(checked.call_count,1)
                self.assertEqual(self.read(),self.payload[11:211])
            finally:release.set();thread.join(4)
        self.assertFalse(thread.is_alive());self.assertFalse(errors);self.assertEqual(len(results),1)

    def test_warm_checksum_ranges_can_overlap_without_rehash(self):
        import threading
        self.worker.read_range(self.ref,0,1)
        real_read=os.pread
        both=threading.Barrier(2);results=[];errors=[]
        def read(fd,count,offset):
            both.wait(timeout=3)
            return real_read(fd,count,offset)
        def request(offset):
            try:results.append(self.worker.read_range(self.ref,offset,1))
            except Exception as exc:errors.append(str(exc))
        # Coordinate entry into the first range, rather than racing the
        # intentionally single-flight preflight portion of the request.
        entered=threading.Event()
        def coordinated(fd,count,offset):
            entered.set();return read(fd,count,offset)
        with (patch('backup_worker.os.pread',side_effect=coordinated),
              patch('backup_worker.bounded_digest',side_effect=AssertionError('warm range rehashed'))):
            threads=[threading.Thread(target=request,args=(i,),daemon=True) for i in (0,1)]
            threads[0].start()
            try:
                self.assertTrue(entered.wait(2));threads[1].start()
            finally:
                for thread in threads:
                    if thread.ident is not None:thread.join(4)
        self.assertFalse(errors);self.assertEqual(len(results),2)

    def test_failed_checksum_releases_lane_and_retry_rehashes(self):
        original=backup_worker.bounded_digest
        with patch('backup_worker.bounded_digest',return_value='0'*32):
            with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):
                self.worker.read_range(self.ref,0,1)
        self.assertFalse(self.worker.mounted_checksum_lane.locked())
        self.assertFalse(self.worker.playback_cache)
        with patch('backup_worker.bounded_digest',wraps=original) as hashed:
            self.worker.read_range(self.ref,0,1)
            self.worker.read_range(self.ref,1,1)
            self.assertEqual(hashed.call_count,2)
        self.assertFalse(self.worker.mounted_checksum_lane.locked())

    def test_full_checksum_cache_retains_fixed_ttl(self):
        original=backup_worker.bounded_digest
        with (patch('backup_worker.time.monotonic',return_value=100) as clock,
              patch('backup_worker.bounded_digest',wraps=original) as hashed):
            self.worker.read_range(self.ref,0,1)
            self.assertEqual(hashed.call_count,2)
            clock.return_value=399
            self.worker.read_range(self.ref,1,1)
            self.assertEqual(hashed.call_count,2)
            clock.return_value=400
            self.worker.read_range(self.ref,0,1)
            self.assertEqual(hashed.call_count,4)
        self.assertFalse(self.worker.mounted_checksum_lane.locked())

    def test_mounted_ranges_reject_expired_or_late_proof_before_delivery(self):
        original=os.pread
        for fast,ttl in ((False,300),(True,backup_worker.FAST_METADATA_CACHE_TTL)):
            read=self.worker.read_range_fast if fast else self.worker.read_range
            for fault in ('expiry','deadline'):
                self.worker.playback_cache.clear();self.worker.fast_metadata_cache.clear()
                elapsed=[100.]
                with patch('backup_worker.time.monotonic',side_effect=lambda:elapsed[0]):
                    read(self.ref,0,1)
                    elapsed[0]=100.+ttl-1 if fault=='expiry' else 101.
                    def slow(fd,count,offset):
                        data=original(fd,count,offset)
                        elapsed[0]+=2 if fault=='expiry' else 271
                        return data
                    with self.subTest(fast=fast,fault=fault),patch('backup_worker.os.pread',side_effect=slow):
                        with self.assertRaisesRegex(RuntimeError,'expired|timed out'):
                            read(self.ref,1,1)
                self.assertFalse(self.worker.fast_metadata_cache if fast else self.worker.playback_cache)
                self.assertFalse(self.worker.mounted_checksum_lane.locked())

    def test_restore_rejects_replacement_after_checksum(self):
        stage=self.control/'staging';token='c'*32
        def copy(*args,**kwargs):Path(args[-1]).write_bytes(self.payload)
        original=self.worker.identity
        calls=0
        def changed(path):
            nonlocal calls
            calls+=1
            if calls==4:
                private=next(stage.glob('.restore-*/download.media'))
                private.rename(private.with_name('verified.media'))
                private.write_bytes(b'!'*len(self.payload))
            return original(path)
        with (patch.object(self.worker,'run',side_effect=copy),
              patch.object(self.worker,'_verify_target',return_value=True),
              patch.object(self.worker,'identity',side_effect=changed)):
            with self.assertRaisesRegex(RuntimeError,'Restored file changed before publication'):
                self.worker.restore(self.ref,token)
        self.assertEqual(list(stage.iterdir()),[])

    def test_restore_checks_headroom_before_remote_io_and_again_before_copy(self):
        from collections import namedtuple
        Usage=namedtuple('Usage','total used free')
        required=self.ref['bytes']+backup_worker.RESTORE_HEADROOM_BYTES
        stage=self.control/'staging';token='e'*32
        with (patch('backup_worker.shutil.disk_usage',return_value=Usage(required,1,required-1)),
              patch.object(self.worker,'checked_destination_snapshot',side_effect=AssertionError('remote accessed before disk check'))):
            with self.assertRaisesRegex(RuntimeError,'restore headroom'):
                self.worker.restore(self.ref,token)
        self.assertFalse(stage.exists())
        with (patch('backup_worker.shutil.disk_usage',side_effect=[Usage(required,0,required),Usage(required,1,required-1)]) as usage,
              patch.object(self.worker,'_verify_target',return_value=True),
              patch.object(self.worker,'run',side_effect=AssertionError('copy started despite low space'))):
            with self.assertRaisesRegex(RuntimeError,'restore headroom'):
                self.worker.restore(self.ref,token)
        self.assertEqual([call.args[0] for call in usage.call_args_list],[self.control,stage])
        self.assertEqual(list(stage.iterdir()),[])

    def test_restore_rejects_token_replacement_during_workspace_cleanup(self):
        stage=self.control/'staging';token='e'*32;path=stage/(token+'.media')
        def copy(*args,**kwargs):Path(args[-1]).write_bytes(self.payload)
        real_cleanup=tempfile.TemporaryDirectory.cleanup
        replaced=False
        def cleanup(workspace):
            nonlocal replaced
            real_cleanup(workspace)
            if path.exists() and not replaced:
                replaced=True
                path.unlink();path.write_bytes(b'foreign')
        with (patch.object(self.worker,'run',side_effect=copy),
              patch.object(self.worker,'_verify_target',return_value=True),
              patch.object(tempfile.TemporaryDirectory,'cleanup',cleanup)):
            with self.assertRaisesRegex(RuntimeError,'workspace cleanup'):
                self.worker.restore(self.ref,token)
        self.assertTrue(replaced)
        self.assertEqual(path.read_bytes(),b'foreign')

    def test_restore_fsyncs_final_single_link_token_after_workspace_cleanup(self):
        import stat
        stage=self.control/'staging';token='f'*32;path=stage/(token+'.media')
        def copy(*args,**kwargs):Path(args[-1]).write_bytes(self.payload)
        real_fsync=os.fsync;observed=[]
        def fsync(fd):
            info=os.fstat(fd)
            if path.exists():
                observed.append((stat.S_ISDIR(info.st_mode),path.stat().st_nlink,
                                 any(stage.glob('.restore-*')),info.st_ino))
            real_fsync(fd)
        with (patch.object(self.worker,'run',side_effect=copy),
              patch.object(self.worker,'_verify_target',return_value=True),
              patch('backup_worker.os.fsync',side_effect=fsync)):
            self.assertEqual(self.worker.restore(self.ref,token),{'restored':True})
        self.assertIn((False,1,False,path.stat().st_ino),observed)
        self.assertEqual(observed[-2:],[(True,1,False,stage.stat().st_ino),
                                        (True,1,False,self.control.stat().st_ino)])
        self.assertEqual(path.read_bytes(),self.payload)

    def test_restore_late_fsync_cannot_publish_or_acknowledge_success(self):
        stage=self.control/'staging'
        real_fsync=os.fsync
        for late in ('private','published'):
            token=('a' if late=='private' else 'b')*32
            path=stage/(token+'.media')
            elapsed=[0.]
            def copy(*args,**kwargs):Path(args[-1]).write_bytes(self.payload)
            def fsync(fd):
                real_fsync(fd)
                if path.exists()==(late=='published'):
                    elapsed[0]=7451.
            with self.subTest(late=late), \
                 patch('backup_worker.time.monotonic',side_effect=lambda:elapsed[0]), \
                 patch.object(self.worker,'run',side_effect=copy), \
                 patch.object(self.worker,'_verify_target',return_value=True), \
                 patch('backup_worker.os.fsync',side_effect=fsync):
                with self.assertRaisesRegex(RuntimeError,'timed out'):
                    self.worker.restore(self.ref,token)
            self.assertEqual(path.exists(),late=='published')
            if path.exists():self.assertEqual(path.read_bytes(),self.payload)
            self.assertFalse(list(stage.glob('.restore-*')))

    def test_digest_rejects_deadline_crossed_during_last_read(self):
        import io
        elapsed=[0.]
        class SlowEOF(io.BytesIO):
            def read(self,size=-1):
                result=super().read(size)
                if not result:elapsed[0]=2.
                return result
        with patch('backup_worker.time.monotonic',side_effect=lambda:elapsed[0]):
            with self.assertRaisesRegex(RuntimeError,'timed out'):
                backup_worker.bounded_digest(SlowEOF(b'fixture'),7,1.)

    @unittest.skipUnless(__import__('sys').platform.startswith('linux'),'Linux descriptor publication')
    def test_restore_link_uses_verified_inode_not_replaced_path(self):
        stage=self.control/'staging';token='d'*32
        def copy(*args,**kwargs):Path(args[-1]).write_bytes(self.payload)
        real_link=os.link
        def replaced(source,destination,**kwargs):
            private=next(stage.glob('.restore-*/download.media'))
            private.rename(private.with_name('verified.media'))
            private.write_bytes(b'!'*len(self.payload))
            return real_link(source,destination,**kwargs)
        with (patch.object(self.worker,'run',side_effect=copy),
              patch.object(self.worker,'_verify_target',return_value=True),
              patch('backup_worker.os.link',side_effect=replaced)):
            self.assertEqual(self.worker.restore(self.ref,token),{'restored':True})
        path=stage/(token+'.media')
        self.assertEqual(path.read_bytes(),self.payload)
        self.assertEqual(path.stat().st_nlink,1)
        self.assertEqual(list(stage.iterdir()),[path])

    def test_replication_rejects_mount_change_during_source_verification(self):
        other=self.base/'secondary';other.mkdir()
        source_identity=self.ref['destination_identity'];target_identity=self.worker.identity(str(other))
        for changed in ('source','target'):
            with self.subTest(changed=changed):
                state={str(self.dest):source_identity,str(other):target_identity}
                def verify_source(*args):
                    path=str(self.dest if changed=='source' else other)
                    state[path]={**state[path],'inode':state[path]['inode']+1}
                    return True
                with patch.object(self.worker,'identity',side_effect=lambda path:state[path]), \
                        patch.object(self.worker,'_verify_target',side_effect=verify_source), \
                        patch.object(self.worker,'stat_matches',side_effect=AssertionError('unexpected secondary I/O')):
                    with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                        self.worker.replicate(self.ref,str(other),target_identity)

    def test_replication_rejects_changed_secondary_media_during_metadata_copy(self):
        import hashlib
        other=self.base/'secondary';other.mkdir();media=other/self.ref['media'];copies=[];hashes=[]
        def run(*args,**kwargs):
            path=Path(args[-1])
            if args[0]=='lsjson':
                hashes.append(path);data=path.read_bytes()
                return json.dumps({'IsDir':False,'Size':len(data),'Hashes':{'MD5':hashlib.md5(data,usedforsecurity=False).hexdigest()}})
            self.assertEqual(args[0],'copyto');copies.append(path)
            path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(Path(args[-2]).read_bytes())
            if path.suffix=='.json':
                before=media.stat();media.write_bytes(b'!'*before.st_size)
                os.utime(media,ns=(before.st_atime_ns,before.st_mtime_ns))
            return ''
        with patch.object(self.worker,'run',side_effect=run):
            with self.assertRaisesRegex(RuntimeError,'Secondary backup changed'):
                self.worker.replicate(self.ref,str(other))
        self.assertEqual(copies,[media,other/self.ref['metadata']])
        self.assertEqual(hashes,[self.media,self.meta,media,other/self.ref['metadata']])
        self.assertEqual(self.media.read_bytes(),self.payload)
        self.assertEqual(media.read_bytes(),b'!'*len(self.payload))

    def test_replication_rejects_changed_source_before_metadata_copy(self):
        import hashlib
        other=self.base/'secondary';other.mkdir();copies=[]
        def run(*args,**kwargs):
            path=Path(args[-1])
            if args[0]=='lsjson':
                data=path.read_bytes()
                return json.dumps({'IsDir':False,'Size':len(data),'Hashes':{'MD5':hashlib.md5(data,usedforsecurity=False).hexdigest()}})
            self.assertEqual(args[0],'copyto');copies.append(path)
            path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(Path(args[-2]).read_bytes())
            before=self.meta.stat();self.meta.write_bytes(b'!'*before.st_size)
            os.utime(self.meta,ns=(before.st_atime_ns,before.st_mtime_ns))
            return ''
        with patch.object(self.worker,'run',side_effect=run):
            with self.assertRaisesRegex(RuntimeError,'Source backup changed'):
                self.worker.replicate(self.ref,str(other))
        self.assertEqual(copies,[other/self.ref['media']])
        self.assertFalse((other/self.ref['metadata']).exists())

    def test_replication_never_retries_over_unverified_immutable_secondary(self):
        import hashlib
        other=self.base/'secondary';other.mkdir();media=other/self.ref['media'];media.parent.mkdir(parents=True)
        for data in (b'partial',b'!'*len(self.payload)):
            with self.subTest(size=len(data)):
                media.write_bytes(data)
                def run(*args,**kwargs):
                    self.assertEqual(args[0],'lsjson','must not attempt a copy over existing object')
                    payload=Path(args[-1]).read_bytes()
                    return json.dumps({'IsDir':False,'Size':len(payload),'Hashes':{'MD5':hashlib.md5(payload,usedforsecurity=False).hexdigest()}})
                with patch.object(self.worker,'run',side_effect=run):
                    with self.assertRaises(RuntimeError):self.worker.replicate(self.ref,str(other))
                self.assertEqual(media.read_bytes(),data)
                self.assertFalse((other/self.ref['metadata']).exists())
        # A valid existing pair is rechecked, not copied or hashed twice.
        media.write_bytes(self.payload);(other/self.ref['metadata']).write_bytes(self.meta.read_bytes())
        with patch.object(self.worker,'run',side_effect=run) as commands:
            receipt=self.worker.replicate(self.ref,str(other))['ref']
        self.assertEqual(receipt['destination'],str(other))
        self.assertEqual(commands.call_count,4)

    def test_catalog_fast_socket_capability_and_transfer_lock(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'catalog-fast.sock'
        request={'op':'catalog_record_fast','destination':str(self.dest),
                 'destination_identity':self.ref['destination_identity'],'metadata':self.ref['metadata']}
        def send(req):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        with BoundedBackupServer(str(sock),Handler) as server:
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                self.assertEqual(send({'op':'ping'})['catalog_record_fast_protocol'],1)
                server.transfer_lock.acquire()
                try:
                    with patch.object(self.worker,'catalog_record_fast',side_effect=AssertionError('must respect transfer lock')):
                        blocked=send(request)
                    self.assertFalse(blocked['ok'])
                    self.assertIn('transfer already running',blocked['error'])
                finally:server.transfer_lock.release()
                result=send(request)
                self.assertTrue(result['ok'])
                self.assertEqual(result['recording'],{'id':'r1'})
                self.assertEqual(result['ref']['verification_method'],'size_and_metadata')
            finally:server.shutdown();thread.join(4)

    def test_only_metadata_is_hashed_and_exact_media_range_is_read(self):
        original_digest=backup_worker.bounded_digest
        def metadata_only(stream,size,deadline):
            self.assertEqual(os.fstat(stream.fileno()).st_ino,self.meta.stat().st_ino)
            self.assertEqual(size,self.ref['metadata_bytes'])
            return original_digest(stream,size,deadline)
        with (patch('backup_worker.bounded_digest',side_effect=metadata_only) as hashed,
              patch('backup_worker.os.pread',wraps=os.pread) as read):
            self.assertEqual(self.read(),self.payload[11:211])
            self.assertEqual(self.read(offset=len(self.payload)-3),self.payload[-3:])
            self.assertEqual([call.args[1:] for call in read.call_args_list],[(200,11),(3,len(self.payload)-3)])
            self.assertEqual(hashed.call_count,1)
        self.assertEqual(len(self.worker.fast_metadata_cache),1)
        self.assertFalse(self.worker.playback_cache)
        self.assertFalse(self.worker.remote_cache)

    def test_metadata_cache_expiry_is_not_extended_by_hits(self):
        with (patch('backup_worker.time.monotonic',return_value=100) as clock,
              patch('backup_worker.bounded_digest',wraps=backup_worker.bounded_digest) as hashed):
            self.read()
            clock.return_value=159
            self.read()
            self.assertEqual(hashed.call_count,1)
            clock.return_value=160
            self.read()
            self.assertEqual(hashed.call_count,2)
        self.assertEqual(len(self.worker.fast_metadata_cache),1)
        self.assertFalse(self.worker.playback_cache)

    def test_metadata_cache_rechecks_replaced_inode_and_rejects_mutation(self):
        with patch('backup_worker.bounded_digest',wraps=backup_worker.bounded_digest) as hashed:
            self.read()
            # Replace with identical contents but a new inode, so a fresh
            # digest must be calculated even though the receipt is unchanged.
            original=self.meta.read_bytes()
            self.meta.rename(self.meta.with_name('old.json'))
            self.meta.write_bytes(original)
            self.read()
            self.assertEqual(hashed.call_count,2)
            self.assertEqual(len(self.worker.fast_metadata_cache),1)
            self.meta.write_bytes(b'x'*len(original))
            with self.assertRaisesRegex(RuntimeError,'metadata checksum mismatch'):self.read()
            self.assertEqual(hashed.call_count,3)
            self.assertFalse(self.worker.fast_metadata_cache)
            self.meta.write_bytes(original)
            self.read()
            self.assertEqual(hashed.call_count,4)
        self.assertFalse(self.worker.playback_cache)

    def test_failed_cached_range_invalidates_metadata_proof(self):
        with patch('backup_worker.bounded_digest',wraps=backup_worker.bounded_digest) as hashed:
            self.read()
            self.assertTrue(self.worker.fast_metadata_cache)
            with patch('backup_worker.os.pread',return_value=b''):
                with self.assertRaisesRegex(RuntimeError,'Backup changed during playback'):self.read()
            self.assertEqual(hashed.call_count,1)
            self.assertFalse(self.worker.fast_metadata_cache)
            self.read()
            self.assertEqual(hashed.call_count,2)
        self.assertFalse(self.worker.playback_cache)

    def test_failed_uncached_range_never_commits_metadata_proof(self):
        with patch('backup_worker.os.pread',return_value=b''):
            with self.assertRaisesRegex(RuntimeError,'Backup changed during playback'):self.read()
        self.assertFalse(self.worker.fast_metadata_cache)
        self.assertFalse(self.worker.playback_cache)

    def test_fast_metadata_cache_is_bounded(self):
        import hashlib
        with patch('backup_worker.FAST_METADATA_CACHE_LIMIT',2):
            for i in range(3):
                metadata=self.worker.metadata_payload(self.ref,{'id':'r1','revision':i})
                digest=hashlib.md5(metadata,usedforsecurity=False).hexdigest()
                meta=self.meta.with_name('recording-'+digest+'.json')
                meta.write_bytes(metadata)
                self.read({**self.ref,'metadata':str(meta.relative_to(self.dest)),
                           'metadata_md5':digest,'metadata_bytes':len(metadata)})
                self.assertLessEqual(len(self.worker.fast_metadata_cache),2)
        self.assertEqual(len(self.worker.fast_metadata_cache),2)

    def test_inflight_success_does_not_restore_invalidated_cache(self):
        original_read=os.pread
        def interleaved(fd,count,offset):
            # A second admitted request fails while the first is still in
            # flight, after its metadata digest and before its post-checks.
            with self.assertRaises(ValueError):self.read(offset=-1)
            return original_read(fd,count,offset)
        with patch('backup_worker.os.pread',side_effect=interleaved):
            with self.assertRaisesRegex(RuntimeError,'invalidated'):self.read()
        self.assertFalse(self.worker.fast_metadata_cache)
        self.assertFalse(self.worker.playback_cache)

    def test_invalid_quick_receipt_rejected_before_destination_access(self):
        import time
        changes=({'destination':'fixture:folder'},{'destination_identity':None},{'destination_identity':{}},
                 {'destination_identity':{'device':True,'inode':1}},{'verification_method':'checksum'},
                 {'remote_mtime_ns':None},{'remote_mtime_ns':True},{'remote_mtime_ns':1.0},
                 {'quick_checked_at':None},{'quick_checked_at':True},{'quick_checked_at':0},
                 {'quick_checked_at':float('inf')},{'quick_checked_at':float('nan')},
                 {'quick_checked_at':time.time()+3600},{'metadata':'../outside.json'})
        with patch.object(self.worker,'checked_destination',side_effect=AssertionError('unexpected destination access')):
            for change in changes:
                with self.subTest(change=change),self.assertRaises(ValueError):self.read({**self.ref,**change})
            for offset,count in ((True,1),(0,True),(-1,1),(0,0),(0,512*1024+1),(len(self.payload),1)):
                with self.subTest(offset=offset,count=count),self.assertRaises(ValueError):self.read(offset=offset,count=count)

    def test_changed_mount_size_timestamp_and_metadata_fail_without_media_read(self):
        with patch('backup_worker.os.pread',side_effect=AssertionError('must fail before reading media')):
            wrong={**self.ref['destination_identity'],'inode':self.ref['destination_identity']['inode']+1}
            with self.assertRaisesRegex(RuntimeError,'filesystem changed'):self.read({**self.ref,'destination_identity':wrong})
            with self.assertRaisesRegex(RuntimeError,'Invalid backup file'):self.read({**self.ref,'bytes':self.ref['bytes']+1})
            with self.assertRaisesRegex(RuntimeError,'timestamp changed'):self.read({**self.ref,'remote_mtime_ns':self.ref['remote_mtime_ns']+1})
            self.meta.write_bytes(b'x'*self.ref['metadata_bytes'])
            with self.assertRaisesRegex(RuntimeError,'metadata checksum mismatch'):self.read()
        self.assertFalse(self.worker.playback_cache)

    def test_mutation_during_media_read_invalidates_pinned_files(self):
        self.read()
        original_read=os.pread
        def changed(fd,count,offset):
            result=original_read(fd,count,offset)
            self.meta.write_bytes(b'x'*self.ref['metadata_bytes'])
            return result
        with patch('backup_worker.os.pread',side_effect=changed):
            with self.assertRaisesRegex(RuntimeError,'Backup file changed'):self.read()
        self.assertFalse(self.worker.fast_metadata_cache)

    def test_mount_identity_rechecked_after_read(self):
        self.read()
        original_read=os.pread
        with patch.object(self.worker,'identity',wraps=self.worker.identity) as identity:
            def changed(fd,count,offset):
                result=original_read(fd,count,offset)
                identity.return_value={**self.ref['destination_identity'],'inode':self.ref['destination_identity']['inode']+1}
                return result
            with patch('backup_worker.os.pread',side_effect=changed):
                with self.assertRaisesRegex(RuntimeError,'filesystem changed'):self.read()
        self.assertFalse(self.worker.fast_metadata_cache)

    def test_fast_is_explicit_and_does_not_claim_media_checksum(self):
        # A same-size modification with restored mtime is outside the quick
        # check's integrity guarantee. Ordinary playback must still hash it.
        self.media.write_bytes(b'!'*self.ref['bytes'])
        os.utime(self.media,ns=(self.media.stat().st_atime_ns,self.ref['remote_mtime_ns']))
        self.assertEqual(self.read(),b'!'*200)
        self.assertFalse(self.worker.playback_cache)
        with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):
            self.worker.execute({'op':'read_range','ref':self.ref,'offset':11,'count':200})

    def test_fast_socket_dispatch_shares_playback_activity_not_transfer_lock(self):
        import base64
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'fast.sock'
        entered=threading.Event();release=threading.Event()
        original_read=os.pread
        def blocked(fd,count,offset):
            entered.set();release.wait(3)
            return original_read(fd,count,offset)
        def send(req):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(4);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                with client.makefile('rb') as stream:return json.loads(stream.readline())
        results=[]
        request={'op':'read_range_fast','ref':self.ref,'offset':11,'count':200}
        with BoundedBackupServer(str(sock),Handler) as server,patch('backup_worker.os.pread',side_effect=blocked):
            server.worker=self.worker
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            playback=threading.Thread(target=lambda:results.append(send(request)),daemon=True)
            server.transfer_lock.acquire();playback.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(send({'op':'ping'})['read_range_fast_protocol'],1)
                self.assertEqual(send({'op':'worker_status'})['busy'],{'transfer':True,'transcription':False,'playback':True})
            finally:
                release.set();playback.join(4);server.transfer_lock.release()
                try:self.assertFalse(send({'op':'worker_status'})['busy']['playback'])
                finally:server.shutdown();thread.join(4)
        self.assertEqual(results,[{'ok':True,'data':base64.b64encode(self.payload[11:211]).decode('ascii')}])

@unittest.skipUnless(HAS_WORKER and shutil.which('rclone'),'Host worker integration requires rclone and host source')
class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='streamrec-backup-test-');self.addCleanup(self.tmp.cleanup);self.base=Path(self.tmp.name).resolve()
        p=patch('backup_worker.Path.home',return_value=self.base);p.start();self.addCleanup(p.stop)
        config=self.base/'rclone.conf';config.touch(mode=0o600)
        p=patch.dict(os.environ,{'RCLONE_CONFIG':str(config)});p.start();self.addCleanup(p.stop)
        self.source=self.base/'recordings';self.source.mkdir();self.control=self.base/'control';self.control.mkdir();self.dest=self.base/'destination';self.dest.mkdir()
        self.media=self.source/'sample.mp4';self.media.write_bytes(b'fixture media'*1024);self.worker=BackupWorker(self.source,self.control)
        self.meta={'id':'r1','platform':'TikTok','account_username':'creator','viewer_samples':[{'seconds':1,'viewers':9}]}
    def sync(self):return self.worker.execute({'op':'sync','source':self.media.name,'destination':str(self.dest),'metadata':self.meta})['ref']
    def test_cryptomator_enrollment_and_remount_keep_logical_identity(self):
        from recording_library import same_persistent_mount
        target=str(self.dest)
        request={'op':'validate','destination':target}
        marker=self.dest/backup_worker.VAULT_MARKER
        with patch.object(self.worker,'vault_mount_instance',return_value=11) as mount:
            initial=self.worker.execute(request)['identity']
            self.assertFalse(marker.exists())
            enrolled=self.worker.execute({**request,'enroll_mount':True,'expected_identity':initial})['identity']
            token=enrolled['marker']
            self.assertEqual(enrolled['mount_id'],11)
            self.assertEqual(marker.read_text(),token+'\n')
            self.assertEqual(self.worker.execute(request)['identity'],enrolled)
            # Real folder renaming/recreation simulates an inode change;
            # copying only the fixture marker models an unlocked same vault.
            old=self.base/'old-mount'
            self.dest.rename(old);self.dest.mkdir()
            shutil.copyfile(old/backup_worker.VAULT_MARKER,marker)
            mount.return_value=22
            refreshed=self.worker.execute(request)['identity']
            self.assertNotEqual(refreshed,enrolled)
            self.assertTrue(same_persistent_mount(enrolled,refreshed))
            with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                self.worker.checked_destination(target,enrolled)
            self.assertEqual(self.worker.checked_destination(target,refreshed),target)
            with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                self.worker.execute({**request,'enroll_mount':True,'expected_identity':enrolled})
            # Same device/inode and mount ID cannot approve a different marker.
            marker.write_text('b'*64+'\n' if token!='b'*64 else 'c'*64+'\n')
            other=self.worker.execute(request)['identity']
            self.assertFalse(same_persistent_mount(enrolled,other))
            with self.assertRaisesRegex(RuntimeError,'marker is missing or different'):
                self.worker.execute({**request,'enroll_mount':True,'expected_identity':other,'expected_marker':token})
            self.assertNotEqual(marker.read_text(),token+'\n')
            marker.unlink()
            self.assertNotIn('marker',self.worker.execute(request)['identity'])
            self.assertFalse(marker.exists())
            # A copied marker outside a mounted vault cannot be trusted.
            marker.write_text(token+'\n');mount.return_value=None
            self.assertNotIn('marker',self.worker.execute(request)['identity'])

    def test_cryptomator_marker_no_symlink_or_overwrite_and_mount_fenced(self):
        target=str(self.dest); marker=self.dest/backup_worker.VAULT_MARKER
        original=self.worker.identity(target)
        external=self.base/'external';external.write_text('a'*64+'\n')
        with patch.object(self.worker,'vault_mount_instance',return_value=11):
            marker.symlink_to(external)
            with self.assertRaises(RuntimeError):self.worker.identity(target)
            self.assertEqual(external.read_text(),'a'*64+'\n')
            marker.unlink()
            with patch.object(self.worker,'vault_mount_instance',side_effect=[11,22]):
                with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                    self.worker.enroll_vault_destination(target,original)
            self.assertFalse(marker.exists())

    def test_enrolled_quick_receipts_still_require_current_mount_instance(self):
        target=str(self.dest)
        with patch.object(self.worker,'vault_mount_instance',return_value=11) as mount:
            identity=self.worker.enroll_vault_destination(target,self.worker.identity(target))
            ref=self.worker.execute({'op':'sync_fast','source':self.media.name,'destination':target,
                                     'destination_identity':identity,'metadata':self.meta})['ref']
            self.assertEqual(ref['destination_identity'],identity)
            self.assertEqual(self.worker.execute({'op':'check_fast','ref':ref})['ref']['destination_identity'],identity)
            self.assertEqual(self.worker.execute({'op':'catalog_record_fast','destination':target,
                'destination_identity':identity,'metadata':ref['metadata']})['ref']['destination_identity'],identity)
            self.assertTrue(self.worker.execute({'op':'read_range_fast','ref':ref,'offset':0,'count':5})['data'])
            mount.return_value=22
            with self.assertRaisesRegex(RuntimeError,'filesystem changed'):
                self.worker.execute({'op':'read_range_fast','ref':ref,'offset':0,'count':5})
            current=self.worker.identity(target)
            candidate={**ref,'destination_identity':current}
            checked=self.worker.execute({'op':'check_fast','ref':candidate})['ref']
            self.assertTrue(self.worker.execute({'op':'read_range_fast','ref':checked,'offset':0,'count':5})['data'])

    def test_fast_mounted_sync_does_not_hash_remote_video(self):
        target=str(self.dest); identity=self.worker.identity(target)
        request={'op':'sync_fast','source':self.media.name,'destination':target,'destination_identity':identity,'metadata':self.meta}
        real_stat=self.worker.stat_matches
        def metadata_only(destination,relative,md5,size):
            self.assertTrue(relative.endswith('.json'),'remote video hash requested')
            return real_stat(destination,relative,md5,size)
        with patch.object(self.worker,'stat_matches',side_effect=metadata_only):
            ref=self.worker.execute(request)['ref']
            self.assertEqual(ref['verification_method'],'size_and_metadata');self.assertNotIn('verified_at',ref)
            checked=self.worker.execute({'op':'check_fast','ref':ref})['ref']
            self.assertEqual(checked['verification_method'],'size_and_metadata');self.assertNotIn('verified_at',checked)
            self.assertEqual((self.dest/ref['media']).read_bytes(),self.media.read_bytes())
            # A missing database receipt is recoverable without another video copy.
            with patch.object(self.worker,'run',wraps=self.worker.run) as run:
                again=self.worker.execute(request)['ref']
                self.assertFalse(any(c.args[0]=='copyto' for c in run.call_args_list))
            self.assertEqual(again['media'],ref['media'])
            self.meta['is_favorite']=True
            updated=self.worker.execute({'op':'sync_metadata_fast','ref':ref,'metadata':self.meta})['ref']
            self.assertEqual(updated['verification_method'],'size_and_metadata');self.assertNotIn('verified_at',updated)
            self.assertNotEqual(updated['metadata'],ref['metadata'])
            (self.dest/updated['metadata']).unlink()
            with patch.object(self.worker,'run',wraps=self.worker.run) as run:
                recovered=self.worker.execute({'op':'sync_metadata_fast','ref':updated,'metadata':self.meta})['ref']
                self.assertTrue(all(c.args[-1].endswith('.json') for c in run.call_args_list if c.args[0]=='copyto'))
            self.assertEqual(recovered['metadata'],updated['metadata'])
            remote=self.dest/ref['media'];os.utime(remote,ns=(remote.stat().st_atime_ns,ref['remote_mtime_ns']+10**9))
            with self.assertRaisesRegex(RuntimeError,'timestamp changed'):
                self.worker.execute({'op':'sync_metadata_fast','ref':ref,'metadata':self.meta})
            with self.assertRaisesRegex(RuntimeError,'timestamp changed'):
                self.worker.execute({'op':'check_fast','ref':ref})
        self.assertTrue(self.worker.verify(updated))
        (self.dest/ref['media']).write_bytes(b'X'*ref['bytes'])
        self.assertFalse(self.worker.verify(updated))

    def test_fast_mounted_sync_reuses_nested_copy_and_rejects_wrong_size(self):
        nested=self.dest/'StreamRec';nested.mkdir()
        old=self.worker.execute({'op':'sync','source':self.media.name,'destination':str(nested),'metadata':self.meta})['ref']
        request={'op':'sync_fast','source':self.media.name,'destination':str(self.dest),'destination_identity':self.worker.identity(str(self.dest)),
                 'legacy':{'destination':str(nested),'identity':self.worker.identity(str(nested))},'metadata':self.meta}
        real_stat=self.worker.stat_matches
        def metadata_only(destination,relative,md5,size):
            self.assertTrue(relative.endswith('.json'))
            return real_stat(destination,relative,md5,size)
        with patch.object(self.worker,'stat_matches',side_effect=metadata_only):
            result=self.worker.execute(request)['ref']
            self.assertEqual(result['destination'],str(nested));self.assertFalse((self.dest/old['media']).exists())
            (nested/old['media']).write_bytes(b'incomplete')
            with self.assertRaisesRegex(RuntimeError,'size differs'):self.worker.execute(request)
            self.assertFalse((self.dest/old['media']).exists())
    def test_fast_retry_preserves_known_timestamp_for_existing_media(self):
        nested=self.dest/'StreamRec';nested.mkdir()
        target=str(self.dest); identity=self.worker.identity(target)
        real_stat=self.worker.stat_matches
        def metadata_only(destination,relative,md5,size):
            self.assertTrue(relative.endswith('.json'),'remote video hash requested')
            return real_stat(destination,relative,md5,size)
        with patch.object(self.worker,'stat_matches',side_effect=metadata_only):
            for location in (self.dest,nested):
                with self.subTest(location=location.name):
                    self.meta['id']='r1' if location==self.dest else 'r2'
                    request={'op':'sync_fast','source':self.media.name,'destination':str(location),
                             'destination_identity':self.worker.identity(str(location)),'metadata':self.meta}
                    ref=self.worker.execute(request)['ref']
                    remote=location/ref['media']
                    os.utime(self.media,ns=(self.media.stat().st_atime_ns,self.media.stat().st_mtime_ns+10**9))
                    self.assertNotEqual(backup_worker.signature(self.media),ref['signature'])
                    retry={**request,'destination':target,'destination_identity':identity,'prior':ref}
                    if location==nested:
                        retry['legacy']={'destination':str(nested),'identity':self.worker.identity(str(nested))}
                    unchanged=self.worker.execute(retry)['ref']
                    self.assertEqual(unchanged['remote_mtime_ns'],ref['remote_mtime_ns'])
                    os.utime(remote,ns=(remote.stat().st_atime_ns,ref['remote_mtime_ns']+10**9))
                    with patch.object(self.worker,'run',wraps=self.worker.run) as run:
                        with self.assertRaisesRegex(RuntimeError,'timestamp changed'):
                            self.worker.execute(retry)
                        run.assert_not_called()
                    # Historical receipts without a stamp remain recoverable.
                    historical={k:v for k,v in ref.items() if k!='remote_mtime_ns'}
                    recovered=self.worker.execute({**retry,'prior':historical})['ref']
                    self.assertEqual(recovered['remote_mtime_ns'],remote.stat().st_mtime_ns)
                    # A missing object can be safely copied from the local file.
                    remote.unlink()
                    restored=self.worker.execute(retry)['ref']
                    self.assertEqual((Path(restored['destination'])/restored['media']).read_bytes(),self.media.read_bytes())
                    self.assertEqual(restored['verification_method'],'size_and_metadata')
                    self.assertNotIn('verified_at',restored)
    def test_sync_reuses_existing_nested_media_without_copying_it(self):
        nested=self.dest/'StreamRec';nested.mkdir()
        old=self.worker.execute({'op':'sync','source':self.media.name,'destination':str(nested),'metadata':self.meta})['ref']
        request={'op':'sync_reuse','source':self.media.name,'destination':str(self.dest),'destination_identity':self.worker.identity(str(self.dest)),
                 'legacy':{'destination':str(nested),'identity':self.worker.identity(str(nested))},'metadata':self.meta}
        with patch.object(self.worker,'copy_verified',wraps=self.worker.copy_verified) as copy:
            result=self.worker.execute(request)['ref']
        self.assertEqual(result['destination'],str(nested));self.assertEqual(result['media'],old['media'])
        self.assertEqual(copy.call_count,1);self.assertTrue(copy.call_args.args[2].endswith('.json'))
        self.assertFalse((self.dest/old['media']).exists());self.assertTrue(self.worker.verify(result))
        self.meta['id']='r2';fresh=self.worker.execute(request)['ref']
        self.assertEqual(fresh['destination'],str(self.dest));self.assertTrue(self.worker.verify(fresh))
        self.meta['id']='r1';(nested/old['media']).write_bytes(b'corrupt')
        with self.assertRaisesRegex(RuntimeError,'no duplicate media uploaded'):self.worker.execute(request)
        self.assertFalse((self.dest/old['media']).exists())
    def test_real_copy_check_update_restore_and_corruption(self):
        ref=self.sync();self.assertTrue(self.worker.verify(ref));self.assertEqual(self.sync()['media'],ref['media'])
        side=json.loads((self.dest/ref['metadata']).read_text());self.assertEqual(side['recording'],self.meta)
        self.assertTrue(self.worker.execute({'op':'check_local','source':self.media.name,'ref':ref,'metadata':self.meta})['verified'])
        self.meta['is_favorite']=True;self.assertFalse(self.worker.execute({'op':'check_metadata','ref':ref,'metadata':self.meta})['verified'])
        self.assertEqual(self.worker.execute({'op':'check_local','source':self.media.name,'ref':ref,'metadata':self.meta}),{'media_verified':True,'verified':False})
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

    def test_restore_historical_mtime_survives_other_requests(self):
        import threading
        import time
        old=time.time()-7*86400
        os.utime(self.media,(old,old))
        ref=self.sync();token='b'*32
        self.worker.execute({'op':'restore','ref':ref,'token':token})
        path=self.control/'staging'/(token+'.media')
        self.assertLess(path.stat().st_mtime,time.time()-86400)
        inventory=self.worker.staging_inventory()
        self.assertEqual((inventory['token_files'],inventory['token_bytes']),(1,self.media.stat().st_size))
        errors=[]
        def other_request():
            try:
                self.worker.execute({'op':'transcription_status'})
                self.worker.execute({'op':'verify','ref':ref})
            except Exception as exc:errors.append(exc)
        thread=threading.Thread(target=other_request);thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive());self.assertFalse(errors)
        self.assertEqual(path.read_bytes(),self.media.read_bytes())
        self.worker.execute({'op':'discard_stage','token':token})
        self.assertFalse(path.exists())
        self.assertEqual(self.worker.staging_inventory()['token_files'],0)

    def test_restore_racing_token_preserved_and_partial_workspace_cleaned(self):
        ref=self.sync();token='c'*32
        stage=self.control/'staging';path=stage/(token+'.media')
        real_run=self.worker.run
        def race(*args,**kwargs):
            result=real_run(*args,**kwargs)
            if args[0]=='copyto':
                self.assertNotEqual(Path(args[-1]),path)
                path.write_bytes(b'unrelated fixture')
            return result
        with patch.object(self.worker,'run',side_effect=race),self.assertRaises(FileExistsError):
            self.worker.execute({'op':'restore','ref':ref,'token':token})
        self.assertEqual(path.read_bytes(),b'unrelated fixture')
        self.assertEqual(list(stage.iterdir()),[path])

    def test_restore_failed_transfer_never_publishes(self):
        ref=self.sync();token='d'*32
        real_run=self.worker.run
        def fail(*args,**kwargs):
            if args[0]=='copyto':
                Path(args[-1]).write_bytes(b'partial fixture')
                raise RuntimeError('synthetic interruption')
            return real_run(*args,**kwargs)
        with patch.object(self.worker,'run',side_effect=fail),self.assertRaisesRegex(RuntimeError,'synthetic interruption'):
            self.worker.execute({'op':'restore','ref':ref,'token':token})
        self.assertEqual(list((self.control/'staging').iterdir()),[])
        self.assertTrue(self.worker.verify(ref))
        self.worker.execute({'op':'restore','ref':ref,'token':token})
        self.assertEqual((self.control/'staging'/(token+'.media')).read_bytes(),self.media.read_bytes())

    def test_restore_and_discard_reject_symlink_staging(self):
        ref=self.sync();token='e'*32
        stage=self.control/'staging'
        foreign=self.dest/(token+'.media');foreign.write_bytes(b'foreign')
        stage.symlink_to(self.dest,target_is_directory=True)
        for op in ('restore','discard_stage'):
            with self.assertRaises(ValueError):
                self.worker.execute({'op':op,'ref':ref,'token':token})
        self.assertEqual(foreign.read_bytes(),b'foreign')

    def test_existing_dangling_token_is_never_replaced_or_discarded(self):
        ref=self.sync();token='f'*32
        stage=self.control/'staging';stage.mkdir()
        path=stage/(token+'.media');path.symlink_to(self.base/'missing')
        with self.assertRaises(RuntimeError):
            self.worker.execute({'op':'restore','ref':ref,'token':token})
        with self.assertRaises(ValueError):
            self.worker.execute({'op':'discard_stage','token':token})
        self.assertTrue(path.is_symlink())

    def test_long_media_name_still_recoverable_and_metadata_limit(self):
        self.media=self.source/('x'*150+'.mp4');self.media.write_bytes(b'fixture')
        ref=self.sync()
        self.assertTrue(ref['media'].endswith('.mp4'))
        recovered=self.worker.catalog_record(str(self.dest),ref['metadata'])
        self.assertEqual(recovered['recording'],self.meta)
        self.meta['stream_title']='x'*1024
        with patch('backup_worker.MAX_REQUEST',128),self.assertRaises(ValueError):
            self.worker.execute({'op':'sync_metadata','ref':ref,'metadata':self.meta})
        self.assertTrue(self.worker.verify(ref))

    def test_browse_only_visible_writable_directories_in_allowed_locations(self):
        nested=self.dest/'Folder with spaces';nested.mkdir()
        (self.dest/'ordinary.txt').write_text('not a folder')
        (self.dest/'.private').mkdir()
        (self.dest/'linked').symlink_to(self.source, target_is_directory=True)
        roots=self.worker.execute({'op':'browse'})
        self.assertIsNone(roots['path']);self.assertFalse(roots['selectable'])
        self.assertIn({'name':'Home','path':str(self.base)},roots['folders'])
        home=self.worker.execute({'op':'browse','path':str(self.base)})
        self.assertFalse(home['selectable'])
        self.assertEqual([f['name'] for f in home['folders']],['destination'])
        row=self.worker.execute({'op':'browse','path':str(self.dest)})
        self.assertTrue(row['selectable']);self.assertEqual(row['parent'],str(self.base))
        self.assertEqual(row['folders'],[{'name':nested.name,'path':str(nested)}])
        self.assertTrue(self.worker.execute({'op':'browse','path':str(nested)})['selectable'])
        for bad in ('/','/etc',str(self.source),str(self.control),str(self.dest/'.private'),str(self.dest/'linked'),str(self.dest/'ordinary.txt')):
            with self.subTest(bad=bad),self.assertRaises((ValueError,OSError)):
                self.worker.execute({'op':'browse','path':bad})

    def test_hidden_folder_opt_in_preserves_path_restrictions(self):
        hidden=self.base/'.local';hidden.mkdir();(hidden/'share').mkdir();(hidden/'link').symlink_to(self.control,target_is_directory=True)
        visible=self.worker.browse(str(self.base));self.assertNotIn('.local',[f['name'] for f in visible['folders']])
        with self.assertRaises(ValueError):self.worker.browse(str(hidden))
        shown=self.worker.execute({'op':'browse','path':str(self.base),'show_hidden':True})
        self.assertIn('.local',[f['name'] for f in shown['folders']])
        folder=self.worker.browse(str(hidden),True);self.assertTrue(folder['selectable']);self.assertEqual([f['name'] for f in folder['folders']],['share'])
        for bad in ('/etc',str(self.control),str(self.source),str(hidden/'link')):
            with self.assertRaises((ValueError,OSError)):self.worker.browse(bad,True)

    def test_replicate_catalog_and_mounted_range(self):
        import base64
        ref=self.sync()
        other=self.base/'second';other.mkdir()
        copied=self.worker.execute({'op':'replicate','ref':ref,'destination':str(other)})['ref']
        self.assertTrue(self.worker.verify(ref));self.assertTrue(self.worker.verify(copied))
        self.assertEqual((other/copied['media']).read_bytes(),self.media.read_bytes())
        catalog=self.worker.execute({'op':'catalog','destination':str(other)})
        self.assertEqual(catalog['total'],1);self.assertEqual(catalog['entries'][0]['id'],'r1')
        recovered=self.worker.execute({'op':'catalog_record','destination':str(other),'metadata':catalog['entries'][0]['metadata']})
        self.assertEqual(recovered['recording'],self.meta)
        self.assertEqual(recovered['ref']['md5'],ref['md5'])
        data=self.worker.execute({'op':'read_range','ref':copied,'offset':10,'count':100})
        self.assertEqual(base64.b64decode(data['data']),self.media.read_bytes()[10:110])
        (other/copied['media']).write_bytes(b'!'*self.media.stat().st_size)
        with self.assertRaises(RuntimeError):self.worker.execute({'op':'read_range','ref':copied,'offset':10,'count':100})
        with self.assertRaises(ValueError):self.worker.execute({'op':'catalog_record','destination':str(other),'metadata':'../outside.json'})
        self.assertTrue(self.worker.verify(ref))

    def test_worker_ping_and_browser_during_transfer(self):
        import socket
        import threading
        from backup_worker import BoundedBackupServer,Handler
        sock=self.control/'test.sock'
        started=threading.Event();release=threading.Event()
        original=self.worker.execute
        def blocked(req):
            if req.get('op')=='sync':
                started.set();release.wait(5);return {'fixture':True}
            return original(req)
        with BoundedBackupServer(str(sock),Handler) as server:
            server.worker=self.worker;self.worker.execute=blocked
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def send(req):
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(3);client.connect(str(sock));client.sendall(json.dumps(req).encode()+b'\n')
                    with client.makefile('rb') as stream:return json.loads(stream.readline())
            results=[]
            transfer=threading.Thread(target=lambda:results.append(send({'op':'sync'})),daemon=True);transfer.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(send({'op':'ping'})['busy'])
                self.assertTrue(send({'op':'browse'})['ok'])
                self.assertFalse(send({'op':'verify'})['ok'])
            finally:
                release.set();transfer.join(5);server.shutdown();thread.join(5)
            self.assertTrue(results[0]['fixture'])

    def test_remote_range_on_disposable_configured_alias(self):
        import base64
        import os
        import uuid
        name='fixture'+uuid.uuid4().hex
        prefix='RCLONE_CONFIG_'+name.upper()
        with patch.dict(os.environ,{prefix+'_TYPE':'alias',prefix+'_REMOTE':str(self.dest)}):
            remote=name+':test'
            ref=self.worker.execute({'op':'sync','source':self.media.name,'destination':remote,'metadata':self.meta})['ref']
            self.assertTrue(self.worker.verify(ref))
            response=self.worker.execute({'op':'read_range','ref':ref,'offset':11,'count':200})
            self.assertEqual(base64.b64decode(response['data']),self.media.read_bytes()[11:211])
            response=self.worker.execute({'op':'read_range','ref':ref,'offset':ref['bytes']-3,'count':200})
            self.assertEqual(base64.b64decode(response['data']),self.media.read_bytes()[-3:])
            self.assertTrue(self.worker.remote_cache)
            # The cached provider stat does not prove a partial range. A
            # complete small object can nevertheless be hashed independently.
            (self.dest/'test'/ref['media']).write_bytes(b'!'*self.media.stat().st_size)
            with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):
                self.worker.execute({'op':'read_range','ref':ref,'offset':0,'count':ref['bytes']})
            self.assertFalse(self.worker.remote_cache)
            self.worker.remote_cache.clear()
            with self.assertRaises(RuntimeError):
                self.worker.execute({'op':'read_range','ref':ref,'offset':11,'count':200})
            with self.assertRaises(ValueError):
                self.worker.execute({'op':'read_range','ref':ref,'offset':0,'count':5*1024*1024})

    def test_alias_restore_rejects_size_or_checksum_change_after_verification(self):
        import uuid
        name='fixture'+uuid.uuid4().hex
        prefix='RCLONE_CONFIG_'+name.upper()
        with patch.dict(os.environ,{prefix+'_TYPE':'alias',prefix+'_REMOTE':str(self.dest)}):
            ref=self.worker.execute({'op':'sync','source':self.media.name,'destination':name+':test','metadata':self.meta})['ref']
            backup=self.dest/'test'/ref['media']
            original=self.media.read_bytes()
            real_run=self.worker.run
            for data in (b'x'*(len(original)+65536),b'y'*len(original)):
                backup.write_bytes(original)
                def changed(*args,**kwargs):
                    if args[0]=='copyto':
                        backup.write_bytes(data)
                        self.assertEqual(kwargs['file_limit'],ref['bytes'])
                        self.assertIn('--max-transfer',args)
                    return real_run(*args,**kwargs)
                with patch.object(self.worker,'run',side_effect=changed),self.assertRaises(RuntimeError):
                    self.worker.execute({'op':'restore','ref':ref,'token':'e'*32})
                self.assertEqual(list((self.control/'staging').iterdir()),[])
                self.assertEqual(backup.read_bytes(),data)
                self.assertEqual(self.media.read_bytes(),original)
            backup.write_bytes(original)
            self.worker.execute({'op':'restore','ref':ref,'token':'e'*32})
            self.assertEqual((self.control/'staging'/('e'*32+'.media')).read_bytes(),original)

    @unittest.skipUnless(shutil.which('prlimit'),'Bounded restore needs prlimit')
    def test_real_rclone_private_output_file_limit(self):
        target=self.dest/'bounded-fixture.mp4'
        with self.assertRaises(RuntimeError):
            self.worker.run('copyto','--immutable','--',str(self.media),str(target),timeout=5,file_limit=32)
        for entry in self.dest.iterdir():
            if entry.is_file():self.assertLessEqual(entry.stat().st_size,32)
        self.assertTrue(self.media.exists())

    def test_real_rclone_numeric_transfer_progress(self):
        import threading
        import time
        src=self.source/'large.mp4';src.write_bytes(b'x'*(3*1024*1024))
        dst=self.dest/'copy.mp4';errors=[]
        def copy():
            try:self.worker.run('copyto','--bwlimit','1M','--',str(src),str(dst),timeout=15)
            except Exception as e:errors.append(e)
        worker=threading.Thread(target=copy);worker.start()
        seen=[]
        try:
            deadline=time.monotonic()+12
            while worker.is_alive() and time.monotonic()<deadline:
                status=self.worker.progress()
                if status and status.get('total_bytes'):seen.append(status)
                time.sleep(.1)
        finally:worker.join(16)
        self.assertFalse(worker.is_alive());self.assertFalse(errors)
        self.assertTrue(seen);self.assertTrue(any(s.get('bytes',0)>0 for s in seen))
        self.assertEqual(set(seen[0]),{'bytes','total_bytes','speed','eta_seconds','updated_at'})
        self.assertEqual(src.read_bytes(),dst.read_bytes());self.assertIsNone(self.worker.progress())

    def test_optional_offline_transcription_adapter(self):
        import os
        import subprocess
        media=self.source/'audio.wav'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=440:duration=2',
                        '-ar','16000',str(media)],check=True,timeout=10)
        model=self.base/'model.bin';model.write_bytes(b'test stub')
        cli=self.base/'whisper-stub'
        cli.write_text("#!/usr/bin/env python3\nimport pathlib,sys,wave\nargs=sys.argv\nwith wave.open(args[args.index('-f')+1]) as f: assert f.getframerate()==16000 and f.getnchannels()==1\npathlib.Path(args[args.index('-of')+1]+'.vtt').write_text('WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\nSynthetic fixture\\n')\n")
        cli.chmod(0o700)
        with patch.dict(os.environ,{'STREAMREC_WHISPER_CLI':str(cli),'STREAMREC_WHISPER_MODEL':str(model)}):
            self.assertTrue(self.worker.execute({'op':'transcription_status'})['configured'])
            result=self.worker.execute({'op':'transcribe','source':media.name,'language':'ar'})
            self.assertEqual(result['cues'],[{'start':0.,'end':1.,'text':'Synthetic fixture'}])
        self.assertTrue(media.exists());self.assertFalse(self.worker.transcription_lock.locked())
