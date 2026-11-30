"""Maintenance admission and durable state, using disposable fixtures only."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

import main


class MaintenanceDrainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.channels = {'c': {'id':'c','url':'https://www.bigo.tv/fixture','platform':'Bigo','monitoring':True,'recording_id':None}}
        self.records = {}
        for key, value in [('STATE_FILE',self.root/'state.json'),('RECORDINGS_DIR',self.root),
                           ('channels',self.channels),('recordings',self.records),('settings',dict(main.settings)),
                           ('_maintenance_state',{'enabled':False,'generation':0}),('_state_load_failed',False),
                           ('_state_export_current',False),('HARDENED',False),('_recording_locks',{}),
                           ('_finalizing_ids',set()),('_clip_busy',set()),('_metadata_backfill_busy',set()),
                           ('_backup_task',None),('_backup_busy',set()),('_backup_progress',{'running':False}),
                           ('_backup_job',None),('_transcription_task',None),('_transcription_busy',set())]:
            p=patch.object(main,key,value);p.start();self.addCleanup(p.stop)
        for p in [patch.object(main,'_load_account',return_value={'username':'fixture'}),
                  patch.object(main,'_is_valid_session',side_effect=lambda token:token=='fixture-session'),
                  patch.object(main,'_save_state'),patch.object(main,'_space_available',return_value=True)]:
            p.start();self.addCleanup(p.stop)
        self.request=Request({'type':'http','headers':[(b'authorization',b'Bearer fixture-session')]})

    async def control(self, enabled, generation=None, confirm=True):
        return await main.maintenance_control(main.MaintenanceDrainRequest(enabled=enabled,confirm=confirm,
            expected_generation=main._maintenance_state['generation'] if generation is None else generation),self.request)

    async def test_durable_gate_survives_restart_and_stale_release_is_rejected(self):
        before=copy.deepcopy(self.channels)
        status=await self.control(True)
        self.assertTrue(status['ready']);self.assertEqual(status['generation'],1)
        self.assertEqual(self.channels,before)
        self.assertNotIn(main._MAINTENANCE_KEY,(await main.export_config())['settings'])
        main._maintenance_state.update(enabled=False,generation=0)
        self.channels.clear();main._load_state()
        self.assertTrue((await main.maintenance_status(self.request))['enabled'])
        with self.assertRaises(main.HTTPException) as error: await self.control(False,0)
        self.assertEqual(error.exception.status_code,409)
        # A generic configuration import cannot disable the gate.
        await main.import_config(main.ImportRequest(settings={main._MAINTENANCE_KEY:{'enabled':False,'generation':0}}))
        self.assertTrue(main._maintenance_enabled())
        status=await self.control(False,1)
        self.assertFalse(status['enabled']);self.assertFalse(status['ready']);self.assertEqual(status['generation'],2)
        main._load_state();self.assertFalse(main._maintenance_enabled())

    async def test_confirmation_auth_and_commit_failure(self):
        with self.assertRaises(main.HTTPException) as error: await self.control(True,confirm=False)
        self.assertEqual(error.exception.status_code,400)
        with patch.object(main,'_load_account',return_value=None):
            with self.assertRaises(main.HTTPException) as error: await self.control(True)
        self.assertEqual(error.exception.status_code,401)
        with patch.object(main.state_store,'save',side_effect=OSError('fixture failure')):
            with self.assertRaises(main.HTTPException) as error: await self.control(True)
        self.assertEqual(error.exception.status_code,507);self.assertFalse(main._maintenance_enabled())
        await self.control(True)
        with patch.object(main.state_store,'save',side_effect=OSError('fixture failure')):
            with self.assertRaises(main.HTTPException): await self.control(False)
        self.assertTrue(main._maintenance_enabled());self.assertEqual(main._maintenance_state['generation'],1)

    async def test_admission_and_readiness_leave_existing_work_untouched(self):
        self.records['active']={'id':'active','status':'recording','pid':42,'channel_id':'c'}
        self.channels['c']['recording_id']='active'
        before=copy.deepcopy(self.records)
        with patch.object(main,'_stop_rec') as stop:
            state=await self.control(True)
            stop.assert_not_called()
        self.assertEqual(self.records,before);self.assertFalse(state['ready']);self.assertEqual(state['active_recordings'],1)
        self.assertIsNone(await main._start_recording_for_channel('c'))
        for operation in (main.record_channel('c'),main.bulk_action(main.BulkActionRequest(ids=['c'],action='record')),
                          main.start_transcription('active',main.TranscriptionRequest())):
            with self.assertRaises(main.HTTPException) as error: await operation
            self.assertEqual(error.exception.status_code,409)
        self.records['active']['status']='completed'
        self.channels['c']['recording_id']=None
        for busy in (main._finalizing_ids,main._backup_busy,main._transcription_busy,main._clip_busy,main._metadata_backfill_busy):
            busy.add('active');self.assertFalse(main._maintenance_status()['ready']);busy.clear()
        self.assertTrue(main._maintenance_status()['ready'])
        self.assertTrue(self.channels['c']['monitoring'])

    async def test_start_resolution_in_flight_is_deferred_before_spawn(self):
        rec={'id':'r','status':'starting','channel_id':'c','url':self.channels['c']['url'],'platform':'Bigo','log':[]}
        self.records['r']=rec;self.channels['c']['recording_id']='r'
        entered=asyncio.Event();release=asyncio.Event()
        async def resolve(*args,**kwargs):
            entered.set();await release.wait();return {'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'}
        with patch.object(main,'_bigo_info',side_effect=resolve),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            task=asyncio.create_task(main._run_recording('r'))
            await entered.wait()
            status=await self.control(True)
            self.assertEqual(status['in_flight_starts'],1);self.assertFalse(status['ready'])
            release.set();await task
            spawn.assert_not_awaited()
        self.assertIsNone(self.channels['c']['recording_id']);self.assertEqual(rec['status'],'error')
        self.assertIn('maintenance drain',rec['error']);self.assertTrue(main._maintenance_status()['ready'])

    async def test_transcription_rechecks_after_status_await_and_backup_resume_is_gated(self):
        media=self.root/'fixture.mp4';media.write_bytes(b'fixture')
        rec={'id':'r','status':'completed','filepath':str(media),'duration_seconds':10}
        self.records['r']=rec
        entered=asyncio.Event();release=asyncio.Event()
        async def status():
            entered.set();await release.wait();return {'configured':True,'busy':False}
        with patch.object(main,'transcription_status',side_effect=status),patch.object(main,'_run_transcription',AsyncMock()) as run:
            task=asyncio.create_task(main.start_transcription('r',main.TranscriptionRequest()))
            await entered.wait();await self.control(True);release.set()
            with self.assertRaises(main.HTTPException) as error: await task
            self.assertEqual(error.exception.status_code,409);run.assert_not_awaited()
        self.assertNotIn('transcript_status',rec)
        job={'id':'backup','state':'paused'}
        with self.assertRaises(main.HTTPException): main._launch_backup(job)
        self.assertEqual(job['state'],'paused')
        self.assertFalse(main._automatic_backup_ready())
        with self.assertRaises(main.HTTPException): main._start_backup('sync')

    async def test_monitor_check_does_not_probe_during_drain(self):
        await self.control(True)
        with patch.object(main,'probe_live',AsyncMock()) as probe:
            await main._check_one_channel('c')
        probe.assert_not_awaited()

    async def test_capture_rechecks_disk_reserve_after_provider_resolution(self):
        rec={'id':'r','status':'starting','channel_id':'c','url':self.channels['c']['url'],'platform':'Bigo','log':[]}
        self.records['r']=rec;self.channels['c']['recording_id']='r'
        async def resolve(*args,**kwargs):
            main._space_available.return_value=False
            return {'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'}
        with patch.object(main,'_bigo_info',side_effect=resolve),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            await main._run_recording('r')
            spawn.assert_not_awaited()
        self.assertEqual(rec['status'],'error')
        self.assertIn('disk space',rec['error'])
        self.assertIsNone(self.channels['c']['recording_id'])
        self.assertFalse(list(self.root.rglob('.capture-*')))

    async def test_transcription_rechecks_disk_and_local_media_after_worker_status(self):
        media=self.root/'fixture.mp4';media.write_bytes(b'fixture')
        rec={'id':'r','status':'completed','filepath':str(media),'duration_seconds':10}
        self.records['r']=rec
        async def status():
            main._space_available.return_value=False
            return {'configured':True,'busy':False}
        with patch.object(main,'transcription_status',side_effect=status),patch.object(main,'_run_transcription',AsyncMock()) as run:
            with self.assertRaises(main.HTTPException) as error:
                await main.start_transcription('r',main.TranscriptionRequest())
            self.assertEqual(error.exception.status_code,409)
            run.assert_not_awaited()
        self.assertNotIn('transcript_status',rec)
        main._space_available.return_value=True
        async def removed():
            media.unlink()
            return {'configured':True,'busy':False}
        with patch.object(main,'transcription_status',side_effect=removed),patch.object(main,'_run_transcription',AsyncMock()) as run:
            with self.assertRaises(main.HTTPException) as error:
                await main.start_transcription('r',main.TranscriptionRequest())
            self.assertEqual(error.exception.status_code,409)
            run.assert_not_awaited()
        self.assertNotIn('transcript_status',rec)

    async def test_queued_clip_rechecks_space_before_spawning(self):
        media=self.root/'fixture.mp4';media.write_bytes(b'fixture')
        self.records['r']={'id':'r','status':'completed','filepath':str(media),'duration_seconds':10}
        semaphore=asyncio.Semaphore(0)
        with patch.object(main,'_proc_semaphore',semaphore),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            task=asyncio.create_task(main.cut_recording('r',main.CutRecordingRequest(start_time=1,end_time=2)))
            await asyncio.sleep(0)
            self.assertIn('r',main._clip_busy)
            await self.control(True)
            self.assertFalse(main._maintenance_status()['ready'])
            main._space_available.return_value=False
            semaphore.release()
            with self.assertRaises(main.HTTPException) as error: await task
            self.assertEqual(error.exception.status_code,507)
            spawn.assert_not_awaited()
        self.assertEqual(media.read_bytes(),b'fixture')
        self.assertFalse(main._clip_busy)
        self.assertTrue(main._maintenance_status()['ready'])
