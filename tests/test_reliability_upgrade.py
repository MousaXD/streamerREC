import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import main
import state_store

class TransactionalStoreTests(unittest.TestCase):
    def test_migrate_reload_and_journal(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json'
            snapshot={'channels':{'a':{'id':'a'}},'settings':{'backup_auto':False},'recordings':{'r':{'id':'r','backup':{'md5':'fixture'},'viewer_samples':[{'seconds':1,'viewers':8}]}}}
            path.write_text(json.dumps(snapshot))
            self.assertEqual(state_store.load(path),snapshot)
            self.assertTrue(path.with_suffix('.sqlite3').is_file())
            job={'id':'job','state':'paused','ids':['r'],'done':0}
            state_store.write_job(path,job)
            path.write_text('invalid JSON')
            self.assertEqual(state_store.load(path),snapshot)
            snapshot['recordings']['r']['status']='completed'
            state_store.save(path,snapshot)
            self.assertEqual(state_store.load(path),snapshot)
            self.assertEqual(state_store.jobs(path),[job])

    def test_bad_legacy_not_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';path.write_text('invalid JSON')
            with self.assertRaises(ValueError):state_store.load(path)
            self.assertFalse(path.with_suffix('.sqlite3').exists())
            self.assertEqual(path.read_text(),'invalid JSON')

class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_playback_range_validation_and_pinned_identity(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); path=root/'fixture.mp4';path.write_bytes(b'0123456789')
            rec={'id':'r','filepath':str(path),'status':'completed'}
            with patch.object(main,'RECORDINGS_DIR',root),patch.object(main,'HARDENED',True),patch.object(main,'recordings',{'r':rec}):
                for header in ('0-2','bytes=bytes=0-2','bytes=+0-2','bytes=0-1,3-4','bytes=-0','bytes=10-','bytes='+'9'*21+'-',''):
                    with self.subTest(header=header),self.assertRaises(main.HTTPException) as err:
                        await main.preview_recording('r',SimpleNamespace(headers={'range':header}))
                    self.assertEqual(err.exception.status_code,416)
                    self.assertEqual(err.exception.headers['Content-Range'],'bytes */10')
                for header,expected in [('bytes=2-4',b'234'),('bytes=-3',b'789'),('bytes=7-',b'789')]:
                    response=await main.preview_recording('r',SimpleNamespace(headers={'range':header}))
                    self.assertEqual(response.status_code,206)
                    self.assertEqual(b''.join([chunk async for chunk in response.body_iterator]),expected)
                response=await main.preview_recording('r',SimpleNamespace(headers={'range':'bytes=0-2'}))
                path.rename(root/'original.mp4');path.write_bytes(b'private!!!')
                with self.assertRaises(OSError):
                    async for chunk in response.body_iterator:
                        self.fail('Replaced file must not be streamed')
                path.unlink();path.mkdir()
                with self.assertRaises(main.HTTPException) as err:
                    await main.preview_recording('r',SimpleNamespace(headers={'range':'bytes=0-2'}))
                self.assertEqual(err.exception.status_code,404)

    async def test_full_preview_and_download_use_same_pinned_media_and_release_on_disconnect(self):
        from types import SimpleNamespace
        import os
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); path=root/'fixture.mp4'; payload=b'0123456789'*100
            path.write_bytes(payload)
            rec={'id':'r','filepath':str(path),'filename':'fixture.mp4','status':'completed'}
            with patch.object(main,'RECORDINGS_DIR',root),patch.object(main,'HARDENED',True),patch.object(main,'recordings',{'r':rec}),patch.object(main,'PREVIEW_READ_CHUNK',32):
                for endpoint in (main.preview_recording,main.download_recording):
                    response=await endpoint('r',SimpleNamespace(headers={}))
                    self.assertEqual(response.status_code,200)
                    self.assertEqual(response.headers['content-length'],str(len(payload)))
                    self.assertEqual(b''.join([chunk async for chunk in response.body_iterator]),payload)
                    response=await endpoint('r',SimpleNamespace(headers={'range':'bytes=10-19'}))
                    self.assertEqual(response.status_code,206)
                    self.assertEqual(b''.join([chunk async for chunk in response.body_iterator]),payload[10:20])
                    response=await endpoint('r',SimpleNamespace(headers={'range':'bytes=0-2','if-range':'"stale"'}))
                    self.assertEqual(response.status_code,200)
                    self.assertEqual(b''.join([chunk async for chunk in response.body_iterator]),payload)
                    response=await endpoint('r',SimpleNamespace(headers={}))
                    path.rename(root/'old.mp4');path.write_bytes(b'x'*len(payload))
                    with self.assertRaises(OSError):
                        async for _ in response.body_iterator:self.fail('replacement was served')
                    path.unlink();(root/'old.mp4').rename(path)
                response=await main.download_recording('r',SimpleNamespace(headers={}))
                self.assertIn('attachment',response.headers['content-disposition'])
                closed=[]; original_close=os.close
                def close(fd):closed.append(fd);original_close(fd)
                async def send(message):
                    if message['type']=='http.response.body':raise OSError('client disconnected')
                with patch.object(main.os,'close',side_effect=close):
                    with self.assertRaisesRegex(OSError,'client disconnected'):
                        await response.stream_response(send)
                self.assertEqual(len(closed),1)
                response=await main.preview_recording('r',SimpleNamespace(headers={}))
                self.assertEqual(await anext(response.body_iterator),payload[:32])
                path.write_bytes(b'x'*len(payload))
                with self.assertRaisesRegex(OSError,'changed or truncated'):
                    await anext(response.body_iterator)
                path.unlink();path.mkdir()
                with self.assertRaises(main.HTTPException) as err:
                    await main.download_recording('r',SimpleNamespace(headers={}))
                self.assertEqual(err.exception.status_code,404)

    async def test_parallel_local_downloads_preserve_multipart_and_close_on_send_failure(self):
        from types import SimpleNamespace
        import os
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);path=root/'fixture.mp4';payload=bytes(range(100));path.write_bytes(payload)
            rec={'id':'r','filepath':str(path),'filename':'fixture.mp4','status':'completed'}
            with patch.object(main,'recordings',{'r':rec}),patch.object(main,'HARDENED',True),patch.object(main,'RECORDINGS_DIR',root):
                response=await main.download_recording('r',SimpleNamespace(headers={'range':'bytes=0-3,2-5,90-'}))
                self.assertEqual(response.status_code,206)
                body=b''.join([part async for part in response.body_iterator])
                self.assertEqual(len(body),int(response.headers['content-length']))
                self.assertIn(b'Content-Range: bytes 0-5/100',body)
                self.assertIn(payload[:6],body);self.assertIn(payload[90:],body)
                self.assertEqual(body.count(b'Content-Range:'),2)
                self.assertTrue(response.headers['content-type'].startswith('multipart/byteranges; boundary='))
                with self.assertRaises(main.HTTPException):
                    await main.download_recording('r',SimpleNamespace(headers={'range':'bytes='+','.join(['0-1']*17)}))
                opened=[];open_media=main._open_local_media
                def remember(*args):
                    fd,info=open_media(*args);opened.append(fd);return fd,info
                async def client(fail):
                    response=await main.download_recording('r',SimpleNamespace(headers={}))
                    received=[]
                    async def send(message):
                        if message['type']=='http.response.body':
                            if fail:raise OSError('fixture disconnect')
                            received.append(message.get('body',b''))
                    if fail:
                        with self.assertRaises(OSError):await response.stream_response(send)
                    else:
                        await response.stream_response(send)
                        self.assertEqual(b''.join(received),payload)
                with patch.object(main,'_open_local_media',side_effect=remember):
                    await asyncio.gather(*(client(i%2==0) for i in range(12)))
                self.assertEqual(len(opened),12)
                for fd in set(opened):
                    with self.assertRaises(OSError):os.fstat(fd)

    async def test_backup_read_rechecks_receipt_after_await_and_before_first_body(self):
        from types import SimpleNamespace
        import base64
        ref={'destination':'/mnt/fixture','bytes':4}
        rec={'id':'r','status':'completed','filename':'fixture.mp4','backup':ref}
        async def stale(*args,**kwargs):
            rec['backup']={**ref}
            return {'data':base64.b64encode(b'abcd').decode()}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}):
            with patch.object(main,'call_backup',side_effect=stale):
                with self.assertRaises(main.HTTPException) as error:
                    await main._backup_preview(rec,SimpleNamespace(headers={}))
                self.assertEqual(error.exception.status_code,503)
            rec['backup']=ref
            with patch.object(main,'call_backup',AsyncMock(return_value={'data':base64.b64encode(b'abcd').decode()})):
                response=await main._backup_preview(rec,SimpleNamespace(headers={}))
            rec['backup']={**ref}
            with self.assertRaises(RuntimeError):await anext(response.body_iterator)

    async def test_backup_preview_refuses_in_place_receipt_mutation_between_chunks(self):
        import base64
        from types import SimpleNamespace
        ref={'destination':'/mnt/fixture','bytes':1024*1024,'media':'fixture/a.mp4',
             'destination_identity':{'device':1,'inode':2}}
        rec={'id':'r','status':'completed','filename':'fixture.mp4','backup':ref}
        calls=[]
        async def read(op,**kw):
            calls.append(kw['ref'])
            self.assertIsNot(kw['ref'],ref)
            if kw['offset']:
                ref['destination_identity']['inode']=3
            return {'data':base64.b64encode(b'x'*kw['count']).decode()}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}),patch.object(main,'call_backup',side_effect=read):
            response=await main._backup_preview(rec,SimpleNamespace(headers={}))
            self.assertEqual(len(await anext(response.body_iterator)),512*1024)
            with self.assertRaisesRegex(RuntimeError,'receipt changed'):await anext(response.body_iterator)
        self.assertEqual(len(calls),2)
        self.assertEqual([x['destination_identity']['inode'] for x in calls],[2,2])

    async def test_buffered_backup_range_rejects_revoked_or_restarted_worker(self):
        from types import SimpleNamespace
        import base64
        ref={'destination':'/mnt/fixture','bytes':4}
        rec={'id':'r','status':'completed','filename':'fixture.mp4','backup':ref}
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for changed in ({**ticket,'epoch':4},{**ticket,'instance':'2'*32},None):
            with self.subTest(changed=changed):
                async def call(op,**kw):
                    if op=='read_range':return {'data':base64.b64encode(b'abcd').decode(),'proof_identity':ticket}
                    self.assertEqual(op,'ping')
                    return {'proof_identity':changed} if changed is not None else {}
                with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}),patch.object(main,'call_backup',side_effect=call):
                    response=await main._backup_preview(rec,SimpleNamespace(headers={}))
                    with self.assertRaisesRegex(RuntimeError,'proof'):
                        await anext(response.body_iterator)

    async def test_worker_proof_stays_bound_across_delivered_chunks(self):
        from types import SimpleNamespace
        import base64
        ref={'destination':'/mnt/fixture','bytes':512*1024+4}
        rec={'id':'r','status':'completed','filename':'fixture.mp4','backup':ref}
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for mode in ('current','missing','restart','revoked_after_read'):
            with self.subTest(mode=mode):
                pings=[]
                async def call(op,**kw):
                    self.assertIs(kw.get('proof_identity'),True)
                    if op=='ping':
                        pings.append(op)
                        return {'proof_identity':{**ticket,'epoch':4} if mode=='revoked_after_read' and len(pings)==2 else ticket}
                    self.assertEqual(op,'read_range')
                    result={'data':base64.b64encode(b'x'*kw['count']).decode(),'proof_identity':ticket}
                    if kw['offset'] and mode=='missing':result.pop('proof_identity')
                    if kw['offset'] and mode=='restart':result['proof_identity']={**ticket,'instance':'2'*32}
                    return result
                with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}),patch.object(main,'call_backup',side_effect=call):
                    response=await main._backup_preview(rec,SimpleNamespace(headers={}))
                    self.assertEqual(len(await anext(response.body_iterator)),512*1024)
                    if mode=='current':
                        self.assertEqual(await anext(response.body_iterator),b'xxxx')
                        with self.assertRaises(StopAsyncIteration):await anext(response.body_iterator)
                    else:
                        with self.assertRaisesRegex(RuntimeError,'proof'):await anext(response.body_iterator)
                self.assertEqual(len(pings),2 if mode in ('current','revoked_after_read') else 1)

    def test_worker_proof_identity_strict_types(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        self.assertEqual(main._worker_proof_identity({'proof_identity':ticket}),ticket)
        self.assertIsNone(main._worker_proof_identity({}))
        for bad in (None,{},dict(ticket,schema=True),dict(ticket,epoch=True),dict(ticket,epoch=-1),
                    dict(ticket,epoch=1.0),dict(ticket,instance='g'*32),dict(ticket,extra=0)):
            with self.subTest(bad=bad),self.assertRaisesRegex(RuntimeError,'proof'):
                main._worker_proof_identity({'proof_identity':bad})

    async def test_buffered_backup_range_cannot_wait_indefinitely_before_delivery(self):
        from types import SimpleNamespace
        import base64
        ref={'destination':'/mnt/fixture','bytes':4}
        rec={'id':'r','status':'completed','filename':'fixture.mp4','backup':ref}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}), \
             patch.object(main,'call_backup',AsyncMock(return_value={'data':base64.b64encode(b'abcd').decode()})), \
             patch.object(main.time,'monotonic',return_value=100.) as clock:
            response=await main._backup_preview(rec,SimpleNamespace(headers={}))
            clock.return_value=105.
            with self.assertRaisesRegex(RuntimeError,'expired'):
                await anext(response.body_iterator)

    async def test_backup_preview_rejects_invalid_worker_data_shape_before_decode(self):
        from types import SimpleNamespace
        ref={'destination':'/mnt/fixture','bytes':4}
        rec={'id':'r','status':'completed','filename':'fixture.mp4','backup':ref}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}):
            for payload in (None,[],{'data':123},{'data':[]},{'data':'AAAA'*10000}):
                with self.subTest(payload_type=type(payload)), \
                     patch.object(main,'call_backup',AsyncMock(return_value=payload)), \
                     patch.object(main.base64,'b64decode',side_effect=AssertionError('must not decode invalid payload')):
                    with self.assertRaises(main.HTTPException) as error:
                        await main._backup_preview(rec,SimpleNamespace(headers={}))
                    self.assertEqual(error.exception.status_code,503)

    async def test_unreaped_child_preserves_active_ownership_until_exit(self):
        from types import SimpleNamespace
        release=asyncio.Event(); waiting=asyncio.Event()
        rec={'id':'r','status':'error','capture_journal':{'fixture':True},'pid':12345}
        proc=SimpleNamespace(pid=12345,returncode=None)
        async def wait():
            waiting.set();await release.wait();proc.returncode=-9
        proc.wait=wait
        async def timeout_wait(coro,timeout):
            coro.close();raise asyncio.TimeoutError
        with patch.object(main.asyncio,'wait_for',side_effect=timeout_wait), \
             patch.object(main,'_kill_proc') as kill,patch.object(main,'_save_state_sync') as save:
            task=asyncio.create_task(main._reap_capture_process(proc,rec))
            await waiting.wait()
            self.assertEqual(rec['status'],'recording');self.assertTrue(rec['stopping'])
            self.assertEqual(rec['pid'],12345);self.assertIn('capture_journal',rec)
            save.assert_called_once_with(durable=True)
            self.assertFalse(task.done())
            release.set();await task
        self.assertEqual(rec['status'],'error');self.assertEqual(proc.returncode,-9)
        self.assertEqual(kill.call_count,2)

    async def test_silent_capture_stop_escalates_once(self):
        from types import SimpleNamespace
        proc=SimpleNamespace(pid=12345,returncode=None)
        rec={'stopping':True,'log':[]}
        with patch.object(main,'_CAPTURE_STOP_GRACE',.01),patch.object(main,'_kill_proc') as kill:
            await asyncio.wait_for(main._watch_capture_stop(proc,rec),1)
        kill.assert_called_once_with(12345,force=True)
        self.assertIn('grace period',rec['log'][0])
        self.assertTrue(rec['stopping'])

    async def test_watchdog_never_signals_exited_child(self):
        from types import SimpleNamespace
        proc=SimpleNamespace(pid=12345,returncode=None)
        rec={'stopping':True,'log':[]}
        with patch.object(main,'_CAPTURE_STOP_GRACE',.01),patch.object(main,'_kill_proc') as kill:
            task=asyncio.create_task(main._watch_capture_stop(proc,rec))
            await asyncio.sleep(.02);proc.returncode=0
            await asyncio.wait_for(task,1)
        kill.assert_not_called()

    @unittest.skipUnless(__import__('sys').platform.startswith('linux'),'POSIX process group fixture')
    async def test_silent_real_child_ignoring_graceful_stop_is_reaped(self):
        import sys
        proc=await asyncio.create_subprocess_exec(sys.executable,'-c',
            'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print("ready",flush=True);time.sleep(20)',
            stdout=asyncio.subprocess.PIPE,**main._subprocess_kwargs())
        rec={'id':'fixture','pid':proc.pid,'log':[]}
        try:
            self.assertEqual(await asyncio.wait_for(proc.stdout.readline(),2),b'ready\n')
            main._stop_rec(rec)
            with patch.object(main,'_CAPTURE_STOP_GRACE',.01):
                await asyncio.wait_for(main._watch_capture_stop(proc,rec),1)
            await asyncio.wait_for(proc.wait(),2)
            self.assertIsNotNone(proc.returncode)
            self.assertIn('grace period',rec['log'][0])
        finally:
            if proc.returncode is None:
                proc.kill();await proc.wait()

    async def test_cancelled_provider_start_releases_only_owned_pointer(self):
        rec={'id':'r','channel_id':'c','url':'https://www.bigo.tv/fixture','status':'starting'}
        channel={'id':'c','recording_id':'r'}
        async def blocked(*args,**kwargs):
            await asyncio.Event().wait()
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{'c':channel}), \
             patch.object(main,'_cookie_snapshot',return_value=__import__('contextlib').nullcontext('')), \
             patch.object(main,'_run_recording',side_effect=blocked),patch.object(main,'_save_state') as save:
            task=asyncio.create_task(main.run_recording('r'));await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(rec['status'],'error')
        self.assertIsNone(channel['recording_id']);save.assert_called_once()

    async def test_already_stopped_start_never_calls_provider(self):
        rec={'id':'r','channel_id':'c','url':'https://www.bigo.tv/fixture','status':'starting','stopping':True}
        channel={'id':'c','recording_id':'r'}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{'c':channel}), \
             patch.object(main,'_bigo_info',AsyncMock()) as probe,patch.object(main,'_save_state'):
            await main._run_recording('r')
        probe.assert_not_awaited();self.assertIsNone(channel['recording_id']);self.assertEqual(rec['status'],'completed')

    async def test_timed_out_media_child_is_reaped(self):
        proc=await asyncio.create_subprocess_exec(__import__('sys').executable,'-c','import time;time.sleep(30)')
        with self.assertRaises(asyncio.TimeoutError):await main._wait_media_process(proc,0.05)
        self.assertIsNotNone(proc.returncode)

    async def test_reserve_blocks_recording_and_manual_action(self):
        ch={'id':'c','recording_id':None}
        with patch.object(main,'channels',{'c':ch}),patch.object(main,'recordings',{}),patch.object(main,'_space_available',return_value=False):
            self.assertIsNone(await main._start_recording_for_channel('c'))
            self.assertIsNone(ch['recording_id'])
            with self.assertRaises(main.HTTPException) as err:await main.record_channel('c')
            self.assertEqual(err.exception.status_code,507)

    async def test_finalizing_media_not_eligible(self):
        rec={'id':'r','status':'completed','filepath':'fixture'}
        with patch.object(main,'_finalizing_ids',{'r'}),patch.object(main,'channels',{}),patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}),patch.object(main,'_library_media_path',return_value=Path('fixture')):
            self.assertFalse(main._backup_eligible(rec))
            with self.assertRaises(main.HTTPException) as e:await main.delete_recording('r')
            self.assertEqual(e.exception.status_code,409)

    async def test_persistent_pause_resume_and_bulk_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';socket=Path(d)/'worker.sock';socket.touch()
            recs={k:{'id':k,'status':'completed','bytes':100,'filename':k+'.mp4'} for k in ('r1','r2')}
            progress={'running':False}
            async def copy(rec,dest,action,*,operation_job=None):
                if rec['id']=='r1':main._backup_job['state']='pausing'
            with patch.object(main,'STATE_FILE',path),patch.object(main,'BACKUP_SOCKET',socket),patch.object(main,'recordings',recs),patch.object(main,'settings',{'backup_destination':'gdrive:fixture'}),patch.object(main,'_backup_progress',progress),patch.object(main,'_backup_job',None),patch.object(main,'_backup_task',None),patch.object(main,'_backup_busy',set()),patch.object(main,'_backup_one',AsyncMock(side_effect=copy)) as transfer,patch.object(main,'_save_state_sync',return_value=True):
                main._start_backup('sync',['r1','r2']);await main._backup_task
                job=state_store.jobs(path)[0];self.assertEqual((job['state'],job['done'],job['succeeded']),('paused',1,1))
                await main.backup_job_control(job['id'],main.BackupJobControl(action='resume'));await main._backup_task
                self.assertEqual([call.args[0]['id'] for call in transfer.await_args_list],['r1','r2'])
                job=state_store.jobs(path)[0];self.assertEqual((job['state'],job['done'],job['succeeded']),('completed',2,2))
                with self.assertRaises(main.HTTPException):await main.backup_bulk(main.BackupBulkRequest(ids=['r1'],action='evict'))

    async def test_interrupted_job_requires_explicit_resume(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json'
            job={'id':'job','state':'running','ids':['r'],'done':0,'action':'evict','destination':'gdrive:fixture'}
            state_store.write_job(path,job)
            with patch.object(main,'STATE_FILE',path),patch.object(main,'_backup_job',None),patch.object(main,'_backup_progress',{}):
                main._recover_backup_jobs()
                self.assertEqual(main._backup_job['state'],'interrupted')
                self.assertFalse(main._backup_progress['running'])

    async def test_auto_backup_waits_for_all_pending_jobs_and_readable_journal(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';socket=Path(d)/'worker.sock';socket.touch()
            older={'id':'older','state':'paused'}
            latest={'id':'latest','state':'completed'}
            state_store.write_job(path,older);state_store.write_job(path,latest)
            with patch.object(main,'STATE_FILE',path),patch.object(main,'BACKUP_SOCKET',socket),patch.object(main,'_backup_job',latest),patch.object(main,'_backup_task',None),patch.object(main,'_backup_progress',{}),patch.object(main,'settings',{'backup_destination':'gdrive:fixture','backup_auto':True}):
                self.assertFalse(main._automatic_backup_ready())
                state_store.write_job(path,{**older,'state':'cancelled'})
                self.assertTrue(main._automatic_backup_ready())
                with patch.object(state_store,'jobs',side_effect=sqlite3.OperationalError('fixture journal failure')):
                    self.assertFalse(main._automatic_backup_ready())

    async def test_new_finished_recordings_bypass_cooldown_but_not_safety_gates(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';socket=Path(d)/'worker.sock';socket.touch()
            media=Path(d)/'sample.mp4';media.write_bytes(b'fixture')
            records={key:{'id':key,'status':status,'filepath':str(media)} for key,status in
                     [('finished','completed'),('disconnected','error'),('live','recording'),('finalizing','completed'),('failed','completed')]}
            records['failed']['backup_error']='Remote unavailable'
            records['backed']={'id':'backed','status':'completed','filepath':str(media),'backup':{'verified_at':1}}
            now=__import__('time').time()
            settings={'backup_destination':'gdrive:fixture','backup_auto':True,'backup_interval_minutes':30}
            with patch.object(main,'STATE_FILE',path),patch.object(main,'BACKUP_SOCKET',socket),patch.object(main,'_backup_job',None),patch.object(main,'_backup_task',None),patch.object(main,'_backup_progress',{'last_finished':now}),patch.object(main,'settings',settings),patch.object(main,'recordings',records),patch.object(main,'channels',{}),patch.object(main,'_finalizing_ids',{'finalizing'}),patch.object(main,'HARDENED',False),patch.object(main,'_start_backup') as start:
                async def tick():
                    with patch.object(main.asyncio,'sleep',side_effect=[None,asyncio.CancelledError]):
                        with self.assertRaises(asyncio.CancelledError):
                            await main._backup_monitor()
                with patch.object(main,'_backup_record_status',wraps=main._backup_record_status) as status:
                    await tick()
                    self.assertEqual([call.args[0]['id'] for call in status.call_args_list],['finished','disconnected'])
                start.assert_called_once_with('sync',['finished','disconnected'],automatic_sync=True,fresh_only=True)
                start.reset_mock()
                state_store.write_job(path,{'id':'paused','state':'paused'})
                await tick()
                start.assert_not_called()
                state_store.write_job(path,{'id':'paused','state':'cancelled'})
                settings['backup_auto']=False
                await tick()
                start.assert_not_called()
                settings['backup_auto']=True
                main._backup_progress['last_periodic_finished']=now-3600
                await tick()
                start.assert_called_once_with('sync',['finished','disconnected','failed','backed'],automatic_sync=True,fresh_only=False)

    async def test_quick_upload_does_not_postpone_periodic_retries(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';socket=Path(d)/'worker.sock';socket.touch()
            rec={'id':'r','status':'completed','bytes':100}
            before=__import__('time').time()-60
            progress={'last_finished':before}
            with patch.object(main,'STATE_FILE',path),patch.object(main,'BACKUP_SOCKET',socket),patch.object(main,'_backup_job',None),patch.object(main,'_backup_task',None),patch.object(main,'_backup_progress',progress),patch.object(main,'_backup_busy',set()),patch.object(main,'settings',{'backup_destination':'gdrive:fixture'}),patch.object(main,'recordings',{'r':rec}),patch.object(main,'_backup_one',AsyncMock(side_effect=RuntimeError('Remote unavailable'))),patch.object(main,'_save_state'),patch.object(main,'_save_state_sync',return_value=True):
                main._start_backup('sync',['r'],automatic_sync=True,fresh_only=True)
                await main._backup_task
                self.assertEqual(progress['last_periodic_finished'],before)
                self.assertGreater(progress['last_finished'],before)
                self.assertEqual(state_store.jobs(path)[0]['failed']['r'],'Remote unavailable')
                self.assertFalse(main._backup_interval_elapsed())

    async def test_auto_backup_rechecks_pending_jobs_after_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';socket=Path(d)/'worker.sock';socket.touch()
            settings={'backup_destination':'gdrive:fixture','backup_auto':True,'backup_auto_cleanup':True,'backup_destination_kind':'direct_cloud'}
            async def validate(*args,**kwargs):
                state_store.write_job(path,{'id':'paused-during-validation','state':'paused'})
                return {'kind':'direct_cloud','identity':None}
            with patch.object(main,'STATE_FILE',path),patch.object(main,'BACKUP_SOCKET',socket),patch.object(main,'_backup_job',None),patch.object(main,'_backup_task',None),patch.object(main,'_backup_progress',{}),patch.object(main,'settings',settings),patch.object(main,'_space_available',return_value=False),patch.object(main,'_cleanup_candidates',return_value=[{'id':'r'}]),patch.object(main,'call_backup',side_effect=validate),patch.object(main,'_start_backup') as start,patch.object(main.asyncio,'sleep',side_effect=[None,asyncio.CancelledError]):
                with self.assertRaises(asyncio.CancelledError):
                    await main._backup_monitor()
                start.assert_not_called()

    async def test_bigo_same_second_capture_uses_recording_id_and_rejects_existing_stem(self):
        from datetime import datetime, timezone
        url='https://www.bigo.tv/fixture'
        fixed=datetime(2026,1,1,12,0,0,tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            channel={'id':'c','url':url,'display_name':'Fixture','recording_id':'r1'}
            rec={'id':'r1','channel_id':'c','url':url,'platform':'Bigo','quality':'best','format':'ts','status':'starting','log':[]}
            resolution=main._bigo_resolution(url,'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
            occupied=root/'Bigo'/'Fixture'/'2026-01-01'/'Fixture_2026-01-01_12-00-00_r1.ts'
            occupied.parent.mkdir(parents=True);occupied.write_bytes(b'original fixture')
            with patch.object(main,'RECORDINGS_DIR',root),patch.object(main,'HARDENED',False),patch.object(main,'channels',{'c':channel}),patch.object(main,'recordings',{'r1':rec}),patch.object(main,'settings',{'auto_retry':False,'proxy':''}),patch.object(main,'datetime') as clock,patch.object(main,'_save_state'),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
                clock.now.return_value=fixed
                await main.run_recording('r1',bigo_resolution=resolution)
                spawn.assert_not_awaited()
            self.assertEqual(rec['status'],'error')
            self.assertIn('Capture destination already exists',rec['error'])
            self.assertNotIn('filepath',rec)
            self.assertEqual(occupied.read_bytes(),b'original fixture')

    async def test_mounted_backup_http_range(self):
        import base64
        from types import SimpleNamespace
        rec={'id':'r','status':'completed','filename':'test.mp4','backup':{'destination':'/mnt/fixture','bytes':100}}
        raw=b'0123456789'*10
        async def read(op,**kw):
            self.assertEqual(op,'read_range')
            return {'data':base64.b64encode(raw[kw['offset']:kw['offset']+kw['count']]).decode()}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'call_backup',side_effect=read):
            response=await main._backup_preview(rec,SimpleNamespace(headers={'range':'bytes=10-19'}))
            self.assertEqual(response.status_code,206)
            self.assertEqual(response.headers['content-range'],'bytes 10-19/100')
            self.assertEqual(b''.join([chunk async for chunk in response.body_iterator]),raw[10:20])
            with self.assertRaises(main.HTTPException):await main._backup_preview(rec,SimpleNamespace(headers={'range':'bytes=100-110'}))

    async def test_backup_stream_retries_only_explicit_busy_with_response_wide_budget(self):
        import base64
        from types import SimpleNamespace
        size = 2 * 512 * 1024 + 1
        rec = {'id':'r','status':'completed','filename':'fixture.mp4','backup':{'destination':'/mnt/fixture','bytes':size}}
        ref = rec['backup']; calls = []; delays = []; failures = {0:1, 512*1024:1, 1024*1024:1}
        async def read(op, **kw):
            self.assertEqual(op, 'read_range')
            self.assertEqual(kw['ref'], ref)
            self.assertIsNot(kw['ref'], ref)
            offset = kw['offset']; calls.append(offset)
            if failures[offset]:
                failures[offset] -= 1
                raise RuntimeError('Backup playback busy; retry')
            return {'data':base64.b64encode(b'x'*kw['count']).decode()}
        async def sleep(delay): delays.append(delay)
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}), \
             patch.object(main,'call_backup',side_effect=read),patch.object(main.asyncio,'sleep',side_effect=sleep):
            response = await main._backup_preview(rec,SimpleNamespace(headers={}))
            self.assertEqual(len(await anext(response.body_iterator)),512*1024)
            self.assertEqual(len(await anext(response.body_iterator)),512*1024)
            with self.assertRaisesRegex(RuntimeError,'busy'):
                await anext(response.body_iterator)
            self.assertEqual(calls,[0,0,512*1024,512*1024,1024*1024])
            self.assertEqual(delays,[.5,1.5])

    async def test_backup_retry_rechecks_policy_and_never_retries_ambiguous_failure(self):
        from types import SimpleNamespace
        rec = {'id':'r','status':'completed','filename':'fixture.mp4','backup':{'destination':'/mnt/fixture','bytes':4}}
        ref = rec['backup']; request=SimpleNamespace(headers={})
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',{}):
            for error in ('Host backup worker is unavailable or timed out','Backup checksum mismatch'):
                with patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError(error))) as call:
                    with self.assertRaises(main.HTTPException):await main._backup_preview(rec,request)
                    self.assertEqual(call.await_count,1)
            async def changed(delay): rec['backup']={**ref}
            with patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError('Backup playback busy; retry'))) as call, \
                 patch.object(main.asyncio,'sleep',side_effect=changed):
                with self.assertRaises(main.HTTPException):await main._backup_preview(rec,request)
                self.assertEqual(call.await_count,1)
            rec['backup']=ref
            with patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError('Backup playback busy; retry'))) as call, \
                 patch.object(main.asyncio,'sleep',AsyncMock()):
                with self.assertRaises(main.HTTPException) as error:await main._backup_preview(rec,request)
                self.assertEqual(call.await_count,3)
                self.assertEqual(error.exception.headers['Retry-After'],'2')

    async def test_mounted_quick_playback_never_falls_back_to_full_video_check(self):
        import base64
        from types import SimpleNamespace
        root='/mnt/fixture'; identity={'device':1,'inode':2}
        ref={'destination':root,'destination_identity':identity,'bytes':100,'verification_method':'size_and_metadata','remote_mtime_ns':123,'quick_checked_at':1}
        rec={'id':'r','status':'completed','filename':'test.mp4','backup':ref}
        settings={'backup_destination':root,'backup_destination_identity':identity,'backup_destination_kind':'mounted_folder','backup_fast_mounted_checks':True}
        request=SimpleNamespace(headers={'range':'bytes=10-19'})
        async def read(op,**kw):
            if op=='ping':return {'read_range_fast_protocol':1}
            self.assertEqual(op,'read_range_fast')
            self.assertEqual((kw['offset'],kw['count']),(10,10))
            return {'data':base64.b64encode(b'0123456789').decode()}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'settings',settings),patch.object(main,'call_backup',AsyncMock(side_effect=read)) as worker:
            self.assertEqual(main._backup_playback_policy(rec),('mounted_quick',None))
            response=await main._backup_preview(rec,request)
            self.assertEqual(b''.join([chunk async for chunk in response.body_iterator]),b'0123456789')
            self.assertEqual([c.args[0] for c in worker.await_args_list],['ping','read_range_fast'])
            worker.reset_mock();worker.side_effect=None;worker.return_value={}
            with self.assertRaises(main.HTTPException) as error:await main._backup_preview(rec,request)
            self.assertEqual(error.exception.status_code,503)
            self.assertEqual([c.args[0] for c in worker.await_args_list],['ping'])
            worker.reset_mock();ref.pop('remote_mtime_ns')
            self.assertFalse(main._mounted_backup_available(rec))
            with self.assertRaises(main.HTTPException) as error:await main._backup_preview(rec,request)
            self.assertEqual(error.exception.status_code,409);worker.assert_not_awaited()

    async def test_recovered_metadata_preserves_identity_and_rejects_unsafe_paths(self):
        from recovery import recover_record
        with tempfile.TemporaryDirectory() as d:
            raw={'id':'r1','status':'completed','filename':'test.mp4','created_at':123,'bytes':100,'platform':'TikTok','account_username':'creator','url':'https://www.tiktok.com/@creator/live','viewer_samples':[{'seconds':1,'viewers':9}],'like_samples':[{'seconds':1,'total':25,'room_id':'123'}]}
            ref={'destination':'/mnt/fixture','media':'StreamRec/TikTok/creator/r1/hash/test.mp4','bytes':100,'verified_at':1000}
            rec=recover_record({'recording':raw,'ref':ref},Path(d))
            self.assertEqual(rec['account_username'],'creator');self.assertEqual(rec['viewer_samples'],raw['viewer_samples']);self.assertEqual(rec['like_samples'],raw['like_samples']);self.assertFalse(Path(rec['filepath']).exists())
            with self.assertRaises(ValueError):recover_record({'recording':{**raw,'filename':'../test.mp4'},'ref':ref},Path(d))

    async def test_mirrors_preserved_and_failed_mirror_prevents_removal(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'test.mp4';path.write_bytes(b'fixture')
            rec={'id':'r','status':'completed','filepath':str(path),'filename':'test.mp4','account_display_name':'creator','account_username':'creator','bytes':7}
            import hashlib
            digest=hashlib.md5(b'fixture',usedforsecurity=False).hexdigest()
            receipt={'destination':'gdrive:primary','destination_identity':None,'bytes':7,'md5':digest,
                     'media':'StreamRec/Other/creator/r/'+digest+'/test.mp4',
                     'verified_at':123,'signature':main._backup_signature(path)}
            settings={'backup_destination':'gdrive:primary','backup_mirrors':[{'destination':'gdrive:secondary','identity':None}]}
            old={'destination':'gdrive:old','bytes':7}
            rec['backup']=old
            with patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{}),patch.object(main,'settings',settings),patch.object(main,'RECORDINGS_DIR',Path(d)),patch.object(main,'_save_state_sync',return_value=True),patch.object(main,'_state_export_current',True),patch.object(main,'HARDENED',False),patch.object(main,'call_backup',AsyncMock(side_effect=[{'ref':receipt,'signature':main._backup_signature(path)},RuntimeError('Secondary unavailable')])):
                raw=json.dumps({'schema':1,'media':receipt['media'],'md5':digest,'bytes':7,'recording':main._backup_metadata(rec)},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
                receipt.update(metadata_md5=hashlib.md5(raw,usedforsecurity=False).hexdigest(),metadata_bytes=len(raw))
                receipt['metadata']=receipt['media'].rsplit('/',1)[0]+'/recording-'+receipt['metadata_md5']+'.json'
                with self.assertRaises(RuntimeError):await main._backup_one(rec,'gdrive:primary','evict')
                self.assertTrue(path.exists());self.assertEqual(rec['backup']['destination'],'gdrive:primary')
                self.assertIn(old,rec['backup_copies'])
