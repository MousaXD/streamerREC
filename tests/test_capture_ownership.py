"""Capture ownership regressions with synthetic local files and subprocesses."""
import os
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import main
from capture_evidence import write_open_evidence, EVIDENCE_NAME


class FixtureProcess:
    pid = 123

    def __init__(self, lines=(), code=0):
        self.returncode = code
        async def stdout():
            for line in lines:
                yield (line + '\n').encode()
        self.stdout = stdout()

    async def wait(self):
        return self.returncode


class CaptureOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media_root = self.root / 'recordings'
        self.media_root.mkdir()
        self.records = {}
        self.channels = {}
        for key, value in [('RECORDINGS_DIR', self.media_root), ('STATE_FILE', self.root/'state.json'),
                           ('recordings', self.records), ('channels', self.channels),
                           ('HARDENED', False), ('_state_load_failed', False), ('_state_export_current', False)]:
            p = patch.object(main, key, value)
            p.start(); self.addCleanup(p.stop)
        for p in [patch.dict(main.settings, {'auto_retry':False,'auto_convert_mp4':False,'webhook_url':'','proxy':''}),
                  patch.object(main, '_save_state'), patch.object(main, '_measure_recording_duration', AsyncMock()),
                  patch.object(main, '_space_available', side_effect=lambda extra=0: extra == 0), patch.object(main, '_send_webhook', AsyncMock()),
                  patch.object(main, 'datetime')]:
            value = p.start(); self.addCleanup(p.stop)
        main.datetime.now.return_value = datetime(2026,1,1,12,0,0,tzinfo=timezone.utc)

    def record(self, rid, platform='YouTube'):
        url = 'https://www.bigo.tv/fixture' if platform == 'Bigo' else 'https://www.youtube.com/@fixture/live'
        rec = {'id':rid,'channel_id':rid,'url':url,'platform':platform,'quality':'best','format':'mp4',
               'status':'starting','created_at':time.time(),'log':[],'bytes':0}
        ch = {'id':rid,'url':url,'display_name':'Fixture','recording_id':rid,'monitoring':False}
        self.records[rid] = rec; self.channels[rid] = ch
        return rec

    def output(self, cmd):
        flag = '--output' if '--output' in cmd else '-o'
        return Path(cmd[cmd.index(flag)+1].replace('%(ext)s','mp4'))

    async def test_delayed_bigo_retry_yields_to_fresh_offline_observation(self):
        # Drive the actual failed capture and its delayed reconnect, without
        # waiting on wall-clock cooldown or contacting a provider.
        for fresh_offline in (True,False):
            with self.subTest(fresh_offline=fresh_offline):
                rid='retry-offline' if fresh_offline else 'retry-control'
                rec=self.record(rid,'Bigo');ch=self.channels[rid];ch['monitoring']=True
                resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
                entered=asyncio.Event();release=asyncio.Event();real_sleep=asyncio.sleep
                async def sleep(delay):
                    if delay>=15:
                        entered.set();await release.wait()
                    else:await real_sleep(0)
                with patch.object(main,'_monitor_runtime',{}),patch.dict(main.settings,{'auto_retry':True,'retry_delay':15}), \
                     patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=FixtureProcess(code=1))), \
                     patch.object(main.asyncio,'sleep',side_effect=sleep), \
                     patch.object(main,'_start_recording_for_channel',AsyncMock()) as start, \
                     patch.object(main,'probe_live',AsyncMock(return_value={'is_live':False,'live_check_status':'offline','viewer_count':None,'observed_at':time.time()})):
                    state=main._monitor_state(rid,ch);state['capture_attempt']=rid
                    task=asyncio.create_task(main._run_recording(rid,bigo_resolution=resolution))
                    try:
                        await asyncio.wait_for(entered.wait(),2)
                        self.assertIsNone(ch['recording_id'])
                        self.assertEqual(rec['status'],'error')
                        self.assertGreater(state['capture_retry_until'],time.monotonic())
                        if fresh_offline:
                            await main._check_one_channel(rid)
                            self.assertEqual(ch['live_check_status'],'offline')
                            self.assertEqual(state['capture_retry_until'],0)
                        else:state['capture_retry_until']=0
                        release.set();await asyncio.wait_for(task,2)
                        self.assertEqual(start.await_count,0 if fresh_offline else 1)
                    finally:
                        if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)

    async def test_silent_startup_releases_channel_without_enabling_post_media_stall_stop(self):
        rec=self.record('silent'); finished=asyncio.Event()
        proc=FixtureProcess();proc.returncode=None
        async def stdout():
            await finished.wait()
            if False:yield b''
        async def wait():
            await finished.wait()
            return proc.returncode
        proc.stdout=stdout();proc.wait=wait
        def kill(pid,force=False):
            self.assertEqual(pid,proc.pid);proc.returncode=-15;finished.set()
        with patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=proc)), \
             patch.object(main,'_kill_proc',side_effect=kill) as signal, \
             patch.object(main,'get_size_poll_interval',return_value=.005), \
             patch.object(main,'_CAPTURE_START_TIMEOUT',.02), \
             patch.object(main,'_monitor_runtime',{}),patch.dict(main.settings,{'auto_stop_stalled':False,'pi_mode':False}):
            await asyncio.wait_for(main._run_recording('silent'),2)
            state=main._monitor_state('silent',self.channels['silent'])
            self.assertGreater(state['capture_retry_until'],time.monotonic())
        signal.assert_called_once_with(proc.pid,force=False)
        self.assertEqual(rec['status'],'error')
        self.assertEqual(rec['capture_interruption'],'startup_timeout')
        self.assertIsNone(self.channels['silent']['recording_id'])
        self.assertFalse(rec.get('capture_journal'))

    async def test_private_tiktok_handoff_timeout_reaps_and_releases(self):
        rec=self.record('handoff','TikTok');ch=self.channels['handoff']
        rec['url']=ch['url']='https://www.tiktok.com/@fixture/live'
        proc=FixtureProcess();proc.returncode=None;proc.stdin=MagicMock()
        async def blocked():await asyncio.Event().wait()
        proc.stdin.drain=AsyncMock(side_effect=blocked)
        def kill(pid,force=False):
            self.assertEqual(pid,proc.pid);proc.returncode=-15
        stream={'type':'http','url':'https://media.invalid/fixture','headers':{},'method':'GET'}
        with patch.object(main,'_resolved_streamlink_video',return_value=stream), \
             patch.object(main,'_CAPTURE_HANDOFF_TIMEOUT',.02), \
             patch.object(main,'_monitor_runtime',{}), \
             patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=proc)), \
             patch.object(main,'_kill_proc',side_effect=kill) as signal:
            await asyncio.wait_for(main._run_recording('handoff'),2)
            self.assertGreater(main._monitor_state('handoff',ch)['handoff_block_until'],time.monotonic())
        proc.stdin.close.assert_called_once();signal.assert_called_once_with(proc.pid,force=False)
        self.assertEqual(rec['capture_interruption'],'startup_timeout')
        self.assertEqual(rec['status'],'error');self.assertIsNone(ch['recording_id'])

    async def test_missing_size_samples_do_not_refresh_media_growth(self):
        rec=self.record('missing-size','Bigo');ch=self.channels[rec['id']]
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        proc=FixtureProcess();proc.returncode=None;finished=asyncio.Event();path=None;polls=0;first_media=[]
        async def stdout():
            await finished.wait()
            if False:yield b''
        async def wait():await finished.wait();return proc.returncode
        proc.stdout=stdout();proc.wait=wait
        async def spawn(*cmd,**kwargs):
            nonlocal path
            path=self.output(cmd)
            with path.open('xb') as fd:
                write_open_evidence(path,fd.fileno(),cmd[cmd.index('--ownership-nonce')+1]);fd.write(b'owned fixture')
            return proc
        def interval():
            nonlocal polls
            polls+=1
            if polls==2:first_media.append(rec['last_media_at'])
            return .005
        real_info=main._capture_file_info
        def info(p,**kwargs):
            if p==path and polls in (2,4,6):return None
            return real_info(p,**kwargs)
        def action(idle,seen,auto,pi):
            return 'stalled' if polls>=7 and seen else None
        def kill(pid,force=False):proc.returncode=-15;finished.set()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_capture_file_info',side_effect=info), \
             patch.object(main,'get_size_poll_interval',side_effect=interval), \
             patch.object(main,'_capture_watchdog_action',side_effect=action), \
             patch.object(main,'_kill_proc',side_effect=kill):
            await asyncio.wait_for(main._run_recording(rec['id'],bigo_resolution=resolution),2)
        self.assertEqual(rec['last_media_at'],first_media[0]);self.assertEqual(rec['capture_interruption'],'stalled')
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned fixture');self.assertIsNone(ch['recording_id'])

    async def test_native_growth_clock_ignores_repeated_positive_size_regressions(self):
        rec=self.record('size-regression','Bigo');ch=self.channels[rec['id']]
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        proc=FixtureProcess();proc.returncode=None;finished=asyncio.Event();path=None;polls=0;observed=[]
        sizes=(100,80,100,120,90,120,90,120,90,120)
        async def stdout():
            await finished.wait()
            if False:yield b''
        async def wait():await finished.wait();return proc.returncode
        proc.stdout=stdout();proc.wait=wait
        async def spawn(*cmd,**kwargs):
            nonlocal path
            path=self.output(cmd)
            with path.open('xb') as fd:
                write_open_evidence(path,fd.fileno(),cmd[cmd.index('--ownership-nonce')+1]);fd.write(b'owned fixture')
            return proc
        def interval():
            nonlocal polls
            if polls:observed.append(rec['last_media_at'])
            polls+=1;return .005
        real_info=main._capture_file_info
        def info(p,**kwargs):
            result=real_info(p,**kwargs)
            if result and p==path and 1<=polls<=len(sizes):return result[0],sizes[polls-1]
            return result
        def action(idle,seen,auto,pi):return 'stalled' if polls>len(sizes) and seen else None
        def kill(pid,force=False):proc.returncode=-15;finished.set()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_capture_file_info',side_effect=info), \
             patch.object(main,'get_size_poll_interval',side_effect=interval), \
             patch.object(main,'_capture_watchdog_action',side_effect=action), \
             patch.object(main,'_kill_proc',side_effect=kill):
            await asyncio.wait_for(main._run_recording(rec['id'],bigo_resolution=resolution),2)
        # The watchdog may enter the next sleep once after signalling the
        # child's exit, before the stdout coroutine observes it.
        self.assertIn(len(observed),(10,11))
        self.assertEqual(observed[:3],[observed[0]]*3)
        self.assertGreater(observed[3],observed[0]);self.assertEqual(observed[3:],[observed[3]]*(len(observed)-3))
        self.assertEqual(rec['capture_interruption'],'stalled');self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned fixture')
        self.assertIsNone(ch['recording_id'])

    async def test_native_finalization_uses_identity_from_verified_observation(self):
        import capture_evidence
        rec=self.record('proof-race','Bigo')
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        path=None;proofs=0;armed=False;preserved=None
        real_proof=capture_evidence.read_open_evidence;real_info=main._capture_file_info
        async def spawn(*cmd,**kwargs):
            nonlocal path
            out=self.output(cmd)
            with out.open('xb') as fd:
                write_open_evidence(out,fd.fileno(),cmd[cmd.index('--ownership-nonce')+1]);fd.write(b'owned fixture')
            path=out
            return FixtureProcess()
        def proof(p,*args,**kwargs):
            nonlocal proofs,armed
            result=real_proof(p,*args,**kwargs)
            if p==path and result:
                proofs+=1
                if proofs==2:armed=True
            return result
        def info(p,**kwargs):
            nonlocal armed,preserved
            result=real_info(p,**kwargs)
            if armed and p==path and result:
                armed=False;preserved=path.with_name('preserved-owned.ts');path.rename(preserved);path.write_bytes(b'foreign replacement')
            return result
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(capture_evidence,'read_open_evidence',side_effect=proof),patch.object(main,'_capture_file_info',side_effect=info):
            await main._run_recording(rec['id'],bigo_resolution=resolution)
        self.assertIsNotNone(preserved)
        self.assertEqual(preserved.read_bytes(),b'owned fixture')
        self.assertEqual(path.read_bytes(),b'foreign replacement')
        self.assertFalse((path.parent.parent/path.name).exists())
        self.assertFalse(rec.get('filepath'));self.assertIn('capture_recovery_review',rec)
        self.assertEqual(rec['status'],'error')

    async def test_sustained_native_poll_uses_one_verified_observation_per_tick(self):
        import capture_evidence
        rec=self.record('sustained','Bigo');ch=self.channels[rec['id']]
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        proc=FixtureProcess();proc.returncode=None;finished=asyncio.Event();path=None;polls=0;counts={}
        real_proof=capture_evidence.read_open_evidence
        async def stdout():
            await finished.wait()
            if False:yield b''
        async def wait():await finished.wait();return proc.returncode
        proc.stdout=stdout();proc.wait=wait
        async def spawn(*cmd,**kwargs):
            nonlocal path
            path=self.output(cmd)
            with path.open('xb') as fd:
                write_open_evidence(path,fd.fileno(),cmd[cmd.index('--ownership-nonce')+1]);fd.write(b'owned fixture')
            return proc
        def interval():
            nonlocal polls
            polls+=1
            if polls%12==0 and polls<=120:
                with path.open('ab') as fd:fd.write(b'next segment')
            return .002
        def proof(p,*args,**kwargs):
            if p==path and not finished.is_set():counts[polls]=counts.get(polls,0)+1
            return real_proof(p,*args,**kwargs)
        def kill(pid,force=False):proc.returncode=-15;finished.set()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(capture_evidence,'read_open_evidence',side_effect=proof),patch.object(main,'get_size_poll_interval',side_effect=interval),patch.object(main,'_space_available',side_effect=lambda extra=0:not extra and polls<120),patch.object(main,'_kill_proc',side_effect=kill):
            await asyncio.wait_for(main._run_recording(rec['id'],bigo_resolution=resolution),4)
        self.assertEqual(sum(counts.get(i,0) for i in range(1,121)),120)
        self.assertTrue(all(counts.get(i)==1 for i in range(1,121)))
        self.assertTrue(rec['storage_stop']);self.assertIsNone(ch['recording_id'])
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned fixture'+b'next segment'*10)

    async def test_disk_pressure_during_capture_preserves_partial_owned_media(self):
        rec=self.record('lowdisk');finished=asyncio.Event();available=True
        proc=FixtureProcess();proc.returncode=None
        async def stdout():
            await finished.wait()
            if False:yield b''
        async def wait():
            await finished.wait()
            return proc.returncode
        proc.stdout=stdout();proc.wait=wait
        async def spawn(*cmd,**kwargs):
            nonlocal available
            self.output(cmd).write_bytes(b'owned partial media')
            available=False
            return proc
        def kill(pid,force=False):
            self.assertEqual(pid,proc.pid);proc.returncode=-15;finished.set()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_kill_proc',side_effect=kill) as signal, \
             patch.object(main,'_space_available',side_effect=lambda extra=0:available), \
             patch.object(main,'get_size_poll_interval',return_value=.005),patch.object(main,'_monitor_runtime',{}):
            await asyncio.wait_for(main._run_recording('lowdisk'),2)
            state=main._monitor_state('lowdisk',self.channels['lowdisk'])
            self.assertTrue(state['storage_blocked'])
            self.assertGreater(state['storage_retry_until'],time.monotonic())
        signal.assert_called_once_with(proc.pid,force=False)
        self.assertTrue(rec['storage_stop'])
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned partial media')
        self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['lowdisk']['filepath'],rec['filepath'])
        self.assertIsNone(self.channels['lowdisk']['recording_id'])

    async def test_reserve_loss_after_journal_commit_does_not_spawn(self):
        rec=self.record('before-spawn')
        commit=main._persist_capture_journal
        available=True
        def persist(*args,**kwargs):
            nonlocal available
            result=commit(*args,**kwargs);available=False;return result
        with patch.object(main,'_persist_capture_journal',side_effect=persist), \
             patch.object(main,'_space_available',side_effect=lambda extra=0:available), \
             patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn, \
             patch.object(main,'_monitor_runtime',{}):
            await main._run_recording('before-spawn')
        spawn.assert_not_awaited()
        self.assertEqual(rec['status'],'error');self.assertTrue(rec['storage_stop'])
        self.assertIsNone(self.channels['before-spawn']['recording_id'])
        self.assertFalse(list(self.media_root.rglob('.capture-*')))

    async def test_diagnostic_flood_does_not_starve_storage_watchdog(self):
        rec=self.record('flood-lowdisk');available=True;chunks=0
        proc=FixtureProcess();proc.returncode=None
        # A finite, continuously ready adapter models a backed-up diagnostic
        # pipe without depending on wall-clock timing or a real child.
        async def stdout():
            nonlocal chunks
            for _ in range(256):
                if proc.returncode is not None:break
                chunks+=1
                yield b'frame=123 bitrate=1000kbits/s size=1KiB\r'*256
            if proc.returncode is None:proc.returncode=0
        proc.stdout=stdout()
        async def spawn(*cmd,**kwargs):
            nonlocal available
            self.output(cmd).write_bytes(b'owned partial media')
            available=False
            return proc
        def kill(pid,force=False):
            self.assertEqual(pid,proc.pid);proc.returncode=-15
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_kill_proc',side_effect=kill) as signal, \
             patch.object(main,'_space_available',side_effect=lambda extra=0:available), \
             patch.object(main,'get_size_poll_interval',return_value=0),patch.object(main,'_monitor_runtime',{}):
            await asyncio.wait_for(main._run_recording(rec['id']),2)
            self.assertTrue(main._monitor_state(rec['id'],self.channels[rec['id']])['storage_blocked'])
        signal.assert_called_once_with(proc.pid,force=False)
        self.assertLess(chunks,256)
        self.assertTrue(rec['storage_stop'])
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned partial media')
        self.assertIsNone(self.channels[rec['id']]['recording_id'])

    async def test_yt_dlp_same_second_stems_are_distinct_and_public(self):
        paths=[]
        async def spawn(*cmd, **kwargs):
            self.assertIn('--no-overwrites',cmd)
            out=self.output(cmd); paths.append(out); out.write_bytes(b'owned fixture')
            self.assertEqual(out.parent.stat().st_mode & 0o777,0o700)
            snapshot=main.state_store.load(main.STATE_FILE)['recordings']
            rid=out.stem.rsplit('_',1)[-1]
            journal=snapshot[rid]['capture_journal']
            self.assertEqual(journal['workspace'],str(out.parent))
            self.assertEqual(journal['stem'],out.stem)
            self.assertEqual(journal['workspace_identity'],[out.parent.stat().st_dev,out.parent.stat().st_ino])
            return FixtureProcess()
        first,second=self.record('first'),self.record('second')
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            await main._run_recording('first'); await main._run_recording('second')
        self.assertNotEqual(first['filename'],second['filename'])
        for record in (first,second):
            path=Path(record['filepath'])
            self.assertEqual(path.read_bytes(),b'owned fixture')
            self.assertEqual(path.parent.name,'2026-01-01')
            self.assertTrue(record['filename'].endswith('_'+record['id']+'.mp4'))
            self.assertNotIn('capture_journal',record)
        self.assertEqual(len({p.parent for p in paths}),2)
        self.assertTrue(all(not p.exists() for p in paths))

    async def test_public_collision_during_capture_preserves_both_files(self):
        rec=self.record('collision'); public=[]
        async def spawn(*cmd,**kwargs):
            out=self.output(cmd); out.write_bytes(b'own media')
            other=out.parent.parent/out.name; other.write_bytes(b'unrelated media'); public.append(other)
            return FixtureProcess([str(other)])
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            await main._run_recording('collision')
        self.assertEqual(public[0].read_bytes(),b'unrelated media')
        own=Path(rec['filepath'])
        self.assertNotEqual(own,public[0]); self.assertEqual(own.read_bytes(),b'own media')
        self.assertEqual(own.parent, public[0].parent)
        self.assertTrue(own.stem.endswith('-recovered'))

    async def test_failed_json_export_preserves_staged_link(self):
        rec=self.record('exportfail');staged=[]
        async def spawn(*cmd,**kwargs):
            out=self.output(cmd);out.write_bytes(b'owned');staged.append(out)
            return FixtureProcess()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_export_state_json',side_effect=OSError('fixture export failure')):
            await main._run_recording('exportfail')
        public=Path(rec['filepath'])
        self.assertTrue(staged[0].samefile(public))
        self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['exportfail']['filepath'],str(public))

    async def test_remux_conflict_does_not_remove_existing_output(self):
        workspace=self.media_root/'workspace';workspace.mkdir()
        original=workspace/'fixture.ts';original.write_bytes(b'owned')
        identity=main._capture_file_info(original)[0];conflicts=[]
        async def spawn(*cmd,**kwargs):
            self.assertIn('-n',cmd);self.assertNotIn('-y',cmd)
            out=Path(cmd[-1]);out.write_bytes(b'unrelated');conflicts.append(out)
            return FixtureProcess(code=1)
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_space_available',return_value=True):
            result=await main._remux_owned_capture(original,identity,workspace,'.mp4','1')
        self.assertIsNone(result);self.assertEqual(original.read_bytes(),b'owned')
        self.assertEqual(conflicts[0].read_bytes(),b'unrelated')

    async def test_cancelled_remux_spawn_and_reap_keep_original_owned(self):
        workspace=self.media_root/'workspace';workspace.mkdir()
        original=workspace/'fixture.ts';original.write_bytes(b'owned')
        identity=main._capture_file_info(original)[0]
        entered=asyncio.Event();spawn_release=asyncio.Event();killed=asyncio.Event();reap_release=asyncio.Event()
        proc=FixtureProcess();proc.returncode=None
        def kill():killed.set()
        proc.kill=kill
        async def wait():
            await reap_release.wait();proc.returncode=-9;return -9
        proc.wait=wait
        async def spawn(*cmd,**kwargs):
            Path(cmd[-1]).write_bytes(b'partial remux')
            entered.set();await spawn_release.wait();return proc
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_space_available',return_value=True):
            task=asyncio.create_task(main._remux_owned_capture(original,identity,workspace,'.mp4','1'))
            try:
                await asyncio.wait_for(entered.wait(),2)
                task.cancel();await asyncio.sleep(0);await asyncio.sleep(0)
                self.assertFalse(task.done())
                spawn_release.set();await asyncio.wait_for(killed.wait(),2)
                task.cancel();await asyncio.sleep(0);await asyncio.sleep(0)
                self.assertFalse(task.done())
                reap_release.set()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
            finally:
                spawn_release.set();reap_release.set()
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(original.read_bytes(),b'owned')
        self.assertEqual(proc.returncode,-9)
        self.assertEqual([p.read_bytes() for p in workspace.glob('.remux-*/*.mp4')],[b'partial remux'])

    async def test_real_auxiliary_child_is_reaped_when_spawn_handle_is_delayed(self):
        import sys
        entered=asyncio.Event();release=asyncio.Event()
        actual_spawn=asyncio.create_subprocess_exec
        owned=[]
        async def delayed(*args,**kw):
            proc=await actual_spawn(*args,**kw)
            owned.append(proc);entered.set()
            await release.wait()
            return proc
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=delayed):
            task=asyncio.create_task(main._spawn_media_process(sys.executable,'-c','import time; time.sleep(30)',
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL))
            try:
                await asyncio.wait_for(entered.wait(),5)
                task.cancel();await asyncio.sleep(0)
                self.assertFalse(task.done())
                release.set()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,5)
                self.assertIsNotNone(owned[0].returncode)
            finally:
                release.set()
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                for proc in owned:
                    if proc.returncode is None:
                        proc.kill()
                        await asyncio.wait_for(proc.wait(),5)

    async def test_cancel_after_media_timeout_waits_for_reap_and_propagates(self):
        entered=asyncio.Event();release=asyncio.Event()
        proc=FixtureProcess();proc.returncode=None
        proc.kill=lambda:entered.set()
        async def wait():
            await release.wait();proc.returncode=-9;return -9
        proc.wait=wait
        task=asyncio.create_task(main._wait_media_process(proc,0))
        try:
            await asyncio.wait_for(entered.wait(),2)
            task.cancel();await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
            self.assertEqual(proc.returncode,-9)
        finally:
            release.set()
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)

    async def test_cancelled_finalizer_remux_releases_channel_and_preserves_original(self):
        rec=self.record('cancel-final-remux')
        entered=asyncio.Event()
        async def spawn(*cmd,**kwargs):
            self.output(cmd).write_bytes(b'owned original')
            return FixtureProcess()
        async def remux(*args,**kwargs):
            entered.set();await asyncio.Future()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_space_available',return_value=True),patch.object(main,'_remux_owned_capture',side_effect=remux):
            task=asyncio.create_task(main.run_recording(rec['id']))
            try:
                await asyncio.wait_for(entered.wait(),2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
            finally:
                if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.assertIsNone(self.channels[rec['id']]['recording_id'])
        self.assertNotIn('pid',rec)
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned original')
        self.assertFalse(main._recording_finalizing(rec['id'],rec))

    async def test_cancelled_remux_does_not_clear_replacement_channel_owner(self):
        rec=self.record('cancel-replaced-owner')
        entered=asyncio.Event()
        async def spawn(*cmd,**kwargs):
            self.output(cmd).write_bytes(b'owned original')
            return FixtureProcess()
        async def remux(*args,**kwargs):
            entered.set();await asyncio.Future()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_space_available',return_value=True),patch.object(main,'_remux_owned_capture',side_effect=remux):
            task=asyncio.create_task(main.run_recording(rec['id']))
            try:
                await asyncio.wait_for(entered.wait(),2)
                replacement={**self.channels[rec['id']],'recording_id':'new-attempt','is_live':True}
                self.channels[rec['id']]=replacement
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
                self.assertIs(self.channels[rec['id']],replacement)
                self.assertEqual(replacement['recording_id'],'new-attempt')
                self.assertTrue(replacement['is_live'])
            finally:
                if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.assertNotIn('pid',rec)
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned original')
        self.assertFalse(main._recording_finalizing(rec['id'],rec))

    async def test_remux_rechecks_space_without_discarding_source(self):
        workspace=self.media_root/'workspace';workspace.mkdir()
        original=workspace/'fixture.ts';original.write_bytes(b'owned')
        identity=main._capture_file_info(original)[0]
        with patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            result=await main._remux_owned_capture(original,identity,workspace,'.mp4','1')
            spawn.assert_not_awaited()
        self.assertIsNone(result)
        self.assertEqual(original.read_bytes(),b'owned')
        self.assertEqual(list(workspace.iterdir()),[original])

    async def test_remux_rechecks_source_and_reserve_after_codec_probe(self):
        workspace=self.media_root/'workspace';workspace.mkdir()
        original=workspace/'fixture.flv';original.write_bytes(b'owned')
        for fault in ('space','identity'):
            identity=main._capture_file_info(original)[0]
            async def probe(*args):
                if fault=='identity':
                    original.rename(workspace/'retained.flv')
                    original.write_bytes(b'foreign')
                return {'video_codec':'h264'}
            with self.subTest(fault=fault), \
                 patch.object(main,'probe_media',side_effect=probe), \
                 patch.object(main,'_space_available',side_effect=[True,fault!='space']), \
                 patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=FixtureProcess(code=1))) as spawn:
                result=await main._remux_owned_capture(original,identity,workspace,'.mp4','1',preserve_avc_config=True)
                self.assertIsNone(result)
                spawn.assert_not_awaited()
            self.assertFalse(list(workspace.glob('.remux-*')))
        self.assertEqual(original.read_bytes(),b'foreign')
        self.assertEqual((workspace/'retained.flv').read_bytes(),b'owned')

    async def test_stdout_path_without_owned_media_is_not_adopted(self):
        rec=self.record('spoof'); unrelated=self.media_root/'other.mp4';unrelated.write_bytes(b'foreign')
        with patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=FixtureProcess([str(unrelated)]))):
            await main._run_recording('spoof')
        self.assertEqual(rec['status'],'error');self.assertFalse(rec.get('filepath'))
        self.assertEqual(unrelated.read_bytes(),b'foreign');self.assertEqual(rec['bytes'],0)

    async def test_cr_only_progress_and_oversized_diagnostics_do_not_abort_capture(self):
        rec=self.record('long-progress')
        payload=(b'frame=123 bitrate=1000kbits/s size=1KiB\r'*5000+
                 b'x'*100000+b'\r\nlast diagnostic')
        async def spawn(*cmd,**kwargs):
            self.output(cmd).write_bytes(b'owned capture')
            proc=FixtureProcess()
            proc.stdout=asyncio.StreamReader(limit=65536)
            proc.stdout.feed_data(payload)
            proc.stdout.feed_eof()
            return proc
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            await main._run_recording(rec['id'])
        self.assertEqual(rec['status'],'completed')
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned capture')
        self.assertIn('[StreamRec] Oversized recorder diagnostic omitted',rec['log'])
        self.assertIn('last diagnostic',rec['log'])
        self.assertLessEqual(len(rec['log']),main.get_log_limits()[0])

    async def test_invalid_numeric_progress_does_not_abort_owned_capture(self):
        rec=self.record('progress-overflow')
        async def spawn(*cmd,**kwargs):
            self.output(cmd).write_bytes(b'owned capture')
            return FixtureProcess(['frame=123 bitrate=1000kbits/s size='+'9'*400+'GiB',
                                   '[download] '+'9'*400+'MiB at 1MiB/s',
                                   '[download] 1KiB at 1MiB/s'])
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            await main._run_recording(rec['id'])
        self.assertEqual(rec['status'],'completed')
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned capture')
        self.assertEqual(rec['bytes'],len(b'owned capture'))
        self.assertIsNone(self.channels[rec['id']]['recording_id'])

    async def test_cancelled_optional_duration_probe_releases_finished_capture(self):
        rec=self.record('cancel-duration')
        entered=asyncio.Event()
        async def spawn(*cmd,**kwargs):
            self.output(cmd).write_bytes(b'owned capture')
            return FixtureProcess()
        async def measure(*args):
            entered.set()
            await asyncio.Future()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_measure_recording_duration',side_effect=measure):
            task=asyncio.create_task(main.run_recording(rec['id']))
            try:
                await asyncio.wait_for(entered.wait(),2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
            finally:
                if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.assertIsNone(self.channels[rec['id']]['recording_id'])
        self.assertNotIn(rec['id'],main._finalizing_ids)
        self.assertEqual(rec['status'],'completed')
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned capture')

    async def test_diagnostic_parser_handles_split_utf8_delimiters_and_bounded_lines(self):
        reader=asyncio.StreamReader(limit=32)
        expected='fixture \u00e9'
        async def feed():
            for part in (expected.encode()[:-1],expected.encode()[-1:]+b'\r',b'\n',b'z'*30,b'Z'*30,b'\rOK'):
                reader.feed_data(part)
                await asyncio.sleep(0)
            reader.feed_eof()
        task=asyncio.create_task(feed())
        with patch.object(main,'_CAPTURE_DIAGNOSTIC_LIMIT',32):
            lines=[x async for x in main._capture_output_lines(reader)]
        await task
        self.assertEqual(lines,[expected,'[StreamRec] Oversized recorder diagnostic omitted','OK'])

    async def test_buffered_diagnostics_yield_to_other_tasks_without_dropping_lines(self):
        reader=asyncio.StreamReader(limit=65536)
        reader.feed_data(b'fixture diagnostic\r'*20000+b'HTTP Error 429\n')
        reader.feed_eof()
        seen=0;at_heartbeat=[];last=None
        async def heartbeat():at_heartbeat.append(seen)
        task=asyncio.create_task(heartbeat())
        async for line in main._capture_output_lines(reader):
            seen+=1;last=line
        await task
        self.assertGreater(at_heartbeat[0],0)
        self.assertLess(at_heartbeat[0],seen)
        self.assertEqual(seen,20001)
        self.assertEqual(last,'HTTP Error 429')

    async def test_bigo_partial_capture_refusal_survives_log_ring_and_blocks_retry(self):
        rec=self.record('refusal-partial','Bigo')
        ch=self.channels['refusal-partial'];ch['monitoring']=True
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        async def spawn(*cmd,**kwargs):
            out=self.output(cmd)
            with out.open('xb') as fd:
                write_open_evidence(out,fd.fileno(),cmd[cmd.index('--ownership-nonce')+1])
                fd.write(b'owned partial')
            return FixtureProcess(['[BIGO] HTTP Error 429']+['fixture progress']*160,code=0)
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn) as create,patch.object(main,'_monitor_runtime',{}),patch.dict(main.settings,{'auto_retry':True,'monitor_interval':60}):
            await main._run_recording(rec['id'],bigo_resolution=resolution)
            state=main._monitor_state(rec['id'],ch)
            self.assertEqual(state['last_refusal']['status'],429)
            self.assertGreater(state['refusal_until']-time.monotonic(),119)
            self.assertFalse(main._automatic_capture_allowed(rec['id'],ch))
        self.assertEqual(create.call_count,1)
        self.assertEqual(rec['status'],'error')
        self.assertEqual(rec['live_check_status'],'unknown')
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned partial')
        self.assertNotIn('[BIGO] HTTP Error 429',rec['log'])
        self.assertIsNone(ch['recording_id'])

    async def test_bigo_requires_exclusive_open_marker_even_on_stop(self):
        rec=self.record('bigo','Bigo'); seen=[]
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        async def spawn(*cmd,**kwargs):
            out=self.output(cmd);out.write_bytes(b'foreign');seen.append(out)
            rec['stopping']=True
            return FixtureProcess(code=1)
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_kill_proc'):
            await main._run_recording('bigo',bigo_resolution=resolution)
        self.assertFalse(rec.get('filepath'));self.assertEqual(seen[0].read_bytes(),b'foreign')

    async def test_symlink_and_hardlink_candidates_are_not_owned(self):
        rec=self.record('links'); unrelated=self.media_root/'foreign.mp4';unrelated.write_bytes(b'foreign')
        async def spawn(*cmd,**kwargs):
            out=self.output(cmd);out.symlink_to(unrelated)
            os.link(unrelated,out.with_suffix('.mkv'))
            return FixtureProcess()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            await main._run_recording('links')
        self.assertFalse(rec.get('filepath'));self.assertEqual(unrelated.read_bytes(),b'foreign')

    async def test_recovery_rejects_replaced_capture_identity(self):
        old=self.media_root/'capture.mp4';old.write_bytes(b'owned')
        identity=main._capture_file_info(old)[0]
        foreign=self.media_root/'foreign.mp4';foreign.write_bytes(b'foreign')
        foreign.replace(old)
        record={'id':'r','status':'recording','capture_path':str(old),'capture_identity':identity,'bytes':5}
        with patch.object(main.state_store,'load',return_value={'channels':{},'settings':{},'recordings':{'r':record}}):
            main._load_state()
        self.assertFalse(self.records['r'].get('filepath'));self.assertEqual(old.read_bytes(),b'foreign')
        self.assertNotIn('capture_path',self.records['r'])
        self.assertNotIn('capture_identity',self.records['r'])

    async def test_verified_recovery_retires_identity_before_eviction_and_restore(self):
        capture=self.media_root/'capture.mp4';capture.write_bytes(b'owned fixture')
        identity,size=main._capture_file_info(capture)
        record={'id':'r','status':'recording','capture_path':str(capture),'capture_identity':identity,'bytes':1}
        main.state_store.save(main.STATE_FILE,{'channels':{},'settings':{},'recordings':{'r':record}})
        main._load_state()
        recovered=self.records['r']
        self.assertEqual(recovered['status'],'error')
        self.assertEqual((recovered['filepath'],recovered['filename'],recovered['bytes']),(str(capture),capture.name,size))
        self.assertNotIn('capture_path',recovered)
        self.assertNotIn('capture_identity',recovered)
        # Simulate a backup-only transition without deleting the fixture. The
        # original inode remains allocated, so the restored copy is distinct.
        backup=self.root/'backup.media';capture.rename(backup)
        recovered['backup']={'bytes':size,'destination':'fixture:backup'}
        recovered['local_removed_at']=time.time()
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        evicted=self.records['r']
        self.assertEqual((evicted['filepath'],evicted['filename'],evicted['bytes']),(str(capture),capture.name,size))
        self.assertIsNone(main._library_media_path(evicted))
        self.assertTrue(main._backup_eligible(evicted))
        capture.write_bytes(backup.read_bytes())
        self.assertNotEqual(main._capture_file_info(capture)[0],identity)
        evicted.pop('local_removed_at')
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        restored=self.records['r']
        self.assertEqual((restored['filepath'],restored['filename'],restored['bytes']),(str(capture),capture.name,size))
        self.assertEqual(main._library_media_path(restored),capture)

    async def test_channel_api_exposes_current_recording_refusal(self):
        rec=self.record('refused');rec['viewer_miss_reasons']={'access_refused':1}
        self.channels['refused'].update(is_live=True,viewer_count=99,viewer_checked_at=time.time(),created_at=time.time())
        result=(await main.list_channels())[0]
        self.assertTrue(result['viewer_access_refused']);self.assertIsNone(result['viewer_count'])
        self.channels['refused']['recording_id']=None
        self.assertFalse((await main.list_channels())[0]['viewer_access_refused'])

    def journal_fixture(self, rid, engine='yt-dlp'):
        rec=self.record(rid)
        rec['status']='recording'
        date=self.media_root/'YouTube'/'Fixture'/'2026-01-01'
        date.mkdir(parents=True,exist_ok=True)
        workspace=Path(tempfile.mkdtemp(prefix='.capture-',dir=date))
        stem='Fixture_2026-01-01_12-00-00_'+rid
        journal=main._persist_capture_journal(rec,workspace,stem,engine)
        return rec,workspace,stem,journal

    async def test_failed_pre_spawn_commit_never_starts_child(self):
        rec=self.record('no-commit')
        with patch.object(main.state_store,'save',side_effect=OSError('fixture failure')),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            await main._run_recording(rec['id'])
        spawn.assert_not_awaited()
        self.assertEqual(rec['status'],'error')
        self.assertIn('Could not commit capture journal',rec['error'])
        self.assertNotIn('capture_journal',rec)

    async def test_cancel_during_spawn_retains_ownership_and_reaps_late_child(self):
        rec=self.record('cancel-spawn')
        entered=asyncio.Event();release=asyncio.Event()
        proc=FixtureProcess();proc.returncode=None
        def kill(pid,force=False):
            self.assertEqual(pid,proc.pid)
            proc.returncode=-15
        async def spawn(*cmd,**kwargs):
            # The child has started, but the spawning coroutine has not yet
            # returned its process handle to the recording task.
            self.output(cmd).write_bytes(b'owned late child capture')
            entered.set()
            await release.wait()
            return proc
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_kill_proc',side_effect=kill) as signal:
            task=asyncio.create_task(main.run_recording(rec['id']))
            try:
                await asyncio.wait_for(entered.wait(),2)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertEqual(self.channels[rec['id']]['recording_id'],rec['id'])
                self.assertIn('capture_journal',rec)
                release.set()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
                signal.assert_called_once_with(proc.pid,force=False)
            finally:
                release.set()
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertIsNone(self.channels[rec['id']]['recording_id'])
        self.assertNotIn('pid',rec)
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned late child capture')

    async def test_second_cancellation_during_reap_keeps_child_owned(self):
        rec=self.record('cancel-reap')
        started=asyncio.Event();reaping=asyncio.Event();release=asyncio.Event()
        proc=FixtureProcess();proc.returncode=None
        async def stdout():
            started.set()
            await asyncio.Future()
            if False:yield b''
        async def wait():
            reaping.set()
            await release.wait()
            proc.returncode=-15
            return -15
        proc.stdout=stdout();proc.wait=wait
        async def spawn(*cmd,**kwargs):
            self.output(cmd).write_bytes(b'owned bytes during reap')
            return proc
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn), \
             patch.object(main,'_kill_proc') as signal:
            task=asyncio.create_task(main.run_recording(rec['id']))
            try:
                await asyncio.wait_for(started.wait(),2)
                task.cancel()
                await asyncio.wait_for(reaping.wait(),2)
                task.cancel()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertEqual(self.channels[rec['id']]['recording_id'],rec['id'])
                self.assertIn('capture_journal',rec)
                release.set()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
                signal.assert_called_once_with(proc.pid,force=False)
            finally:
                release.set()
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertIsNone(self.channels[rec['id']]['recording_id'])
        self.assertNotIn('pid',rec)
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned bytes during reap')

    async def test_crash_before_first_poll_recovers_only_committed_workspace(self):
        rec,workspace,stem,journal=self.journal_fixture('early')
        media=workspace/(stem+'.mp4');media.write_bytes(b'owned early capture')
        public=workspace.parent/media.name;public.write_bytes(b'unrelated public file')
        (workspace/(stem+'.f140.m4a')).write_bytes(b'format fragment')
        self.records.clear();main._load_state()
        recovered=self.records['early']
        self.assertEqual(recovered['status'],'error')
        target = public.with_name(public.stem+'-recovered'+public.suffix)
        self.assertEqual((recovered['filepath'],recovered['bytes']),(str(target),len(b'owned early capture')))
        self.assertEqual(target.read_bytes(),b'owned early capture')
        self.assertFalse(media.exists())
        self.assertTrue((workspace/(stem+'.f140.m4a')).exists())
        self.assertNotIn('capture_journal',recovered)
        self.assertEqual(public.read_bytes(),b'unrelated public file')

    async def test_recovery_rejects_ambiguous_exact_stems_and_leaves_artifacts(self):
        rec,workspace,stem,journal=self.journal_fixture('ambiguous')
        paths=[workspace/(stem+ext) for ext in ('.mp4','.mkv')]
        for path in paths:path.write_bytes(b'preserve')
        self.records.clear();main._load_state()
        recovered=self.records['ambiguous']
        self.assertFalse(recovered.get('filepath'))
        self.assertEqual(recovered['bytes'],0)
        self.assertEqual(recovered['capture_recovery_review'],journal)
        self.assertNotIn('capture_recovery_review',main._public_recording(recovered))
        self.assertNotIn('capture_journal',recovered)
        self.assertTrue(all(path.read_bytes()==b'preserve' for path in paths))

    async def test_recovery_rejects_replaced_workspace(self):
        rec,workspace,stem,journal=self.journal_fixture('replaced')
        workspace.rename(workspace.with_name('.capture-old'))
        workspace.mkdir(mode=0o700)
        media=workspace/(stem+'.mp4');media.write_bytes(b'foreign')
        self.records.clear();main._load_state()
        self.assertFalse(self.records['replaced'].get('filepath'))
        self.assertEqual(media.read_bytes(),b'foreign')

    async def test_recovery_rejects_links_without_observed_identity(self):
        for rid,link in [('symlink',True),('hardlink',False)]:
            rec,workspace,stem,journal=self.journal_fixture(rid)
            foreign=self.media_root/(rid+'.mp4');foreign.write_bytes(b'foreign')
            media=workspace/(stem+'.mp4')
            if link:media.symlink_to(foreign)
            else:os.link(foreign,media)
        self.records.clear();main._load_state()
        for rid in ('symlink','hardlink'):
            self.assertFalse(self.records[rid].get('filepath'))
            self.assertEqual((self.media_root/(rid+'.mp4')).read_bytes(),b'foreign')

    async def test_bigo_recovery_requires_persisted_opened_inode(self):
        for rid,confirmed in [('unconfirmed',False),('confirmed',True)]:
            rec,workspace,stem,journal=self.journal_fixture(rid,'bigo')
            # Legacy journals predating the child evidence contract.
            journal.pop('evidence_nonce')
            media=workspace/(stem+'.ts');media.write_bytes(b'owned fixture')
            if confirmed:journal['opened_identity']=main._capture_file_info(media)[0]
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        self.assertFalse(self.records['unconfirmed'].get('filepath'))
        self.assertTrue(self.records['confirmed']['filepath'].endswith('_confirmed.ts'))

    async def test_bigo_child_evidence_recovers_before_parent_marker(self):
        rec,workspace,stem,journal=self.journal_fixture('early-bigo','bigo')
        media=workspace/(stem+'.ts')
        with media.open('xb') as stream:
            write_open_evidence(media,stream.fileno(),journal['evidence_nonce'])
            stream.write(b'owned before marker')
        self.assertIsNone(journal['opened_identity'])
        self.records.clear();main._load_state()
        recovered=self.records['early-bigo']
        target = workspace.parent/media.name
        self.assertEqual(recovered['filepath'],str(target))
        self.assertEqual(recovered['bytes'],len(b'owned before marker'))
        self.assertNotIn('capture_journal',recovered)
        self.assertFalse(workspace.exists())
        self.assertEqual(target.read_bytes(),b'owned before marker')
        self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['early-bigo']['filepath'],str(target))

    async def test_new_bigo_journal_never_falls_back_to_marker_inode(self):
        rec,workspace,stem,journal=self.journal_fixture('no-evidence','bigo')
        media=workspace/(stem+'.ts');media.write_bytes(b'unverified')
        journal['opened_identity']=main._capture_file_info(media)[0]
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        self.assertFalse(self.records['no-evidence'].get('filepath'))
        self.assertEqual(media.read_bytes(),b'unverified')

    async def test_bigo_child_evidence_rejects_replaced_media(self):
        rec,workspace,stem,journal=self.journal_fixture('bigo-replaced','bigo')
        media=workspace/(stem+'.ts')
        with media.open('xb') as stream:
            write_open_evidence(media,stream.fileno(),journal['evidence_nonce'])
            stream.write(b'owned')
        media.rename(workspace/'original.ts');media.write_bytes(b'foreign')
        self.records.clear();main._load_state()
        self.assertFalse(self.records['bigo-replaced'].get('filepath'))
        self.assertEqual(media.read_bytes(),b'foreign')

    async def test_bigo_child_evidence_publishes_without_marker(self):
        rec=self.record('no-marker','Bigo');seen=[]
        resolution=main._bigo_resolution(rec['url'],'','',{'alive':True,'hls_src':'https://cdn.invalid/fixture.m3u8'})
        async def spawn(*cmd,**kwargs):
            out=self.output(cmd);seen.append(out)
            nonce=cmd[cmd.index('--ownership-nonce')+1]
            saved=main.state_store.load(main.STATE_FILE)['recordings']['no-marker']['capture_journal']
            self.assertEqual(saved['evidence_nonce'],nonce)
            with out.open('xb') as stream:
                write_open_evidence(out,stream.fileno(),nonce)
                stream.write(b'owned fixture')
            return FixtureProcess()
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            await main._run_recording('no-marker',bigo_resolution=resolution)
        self.assertEqual(Path(rec['filepath']).read_bytes(),b'owned fixture')
        self.assertFalse((seen[0].parent/EVIDENCE_NAME).exists())
        self.assertNotIn('capture_journal',rec)

    async def test_rejected_journal_is_durably_retired_before_next_restart(self):
        rec,workspace,stem,journal=self.journal_fixture('retired')
        first=workspace/(stem+'.mp4');second=workspace/(stem+'.mkv')
        first.write_bytes(b'first');second.write_bytes(b'second')
        self.records.clear();main._load_state()
        self.assertFalse(self.records['retired'].get('filepath'))
        second.rename(workspace/'preserved.mkv')
        self.records.clear();main._load_state()
        self.assertFalse(self.records['retired'].get('filepath'))
        self.assertEqual(self.records['retired']['capture_recovery_review'],journal)
        self.assertEqual(first.read_bytes(),b'first')

    async def test_failed_recovery_checkpoint_preserves_original_journal_and_fails_closed(self):
        rec,workspace,stem,journal=self.journal_fixture('recovery-failure')
        media=workspace/(stem+'.mp4');media.write_bytes(b'owned')
        self.records.clear()
        with patch.object(main.state_store,'save',side_effect=OSError('fixture commit failure')):
            with self.assertRaisesRegex(RuntimeError,'Metadata database could not be loaded'):
                main._load_state()
        self.assertTrue(main._state_load_failed)
        self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['recovery-failure']['capture_journal'],journal)
        self.assertEqual(media.read_bytes(),b'owned')
        target=workspace.parent/media.name
        self.assertTrue(target.samefile(media))
        main._state_load_failed=False
        self.records.clear();main._load_state()
        self.assertEqual(self.records['recovery-failure']['filepath'],str(target))
        self.assertEqual(target.read_bytes(),b'owned')
        self.assertFalse(media.exists())

    async def test_resolved_tiktok_recovery_requires_child_evidence(self):
        for rid,confirmed in [('tiktok-unverified',False),('tiktok-confirmed',True)]:
            rec,workspace,stem,journal=self.journal_fixture(rid,'streamlink')
            journal['evidence_nonce']='f'*32
            media=workspace/(stem+'.flv')
            with media.open('xb') as stream:
                if confirmed:
                    write_open_evidence(media,stream.fileno(),journal['evidence_nonce'])
                stream.write(b'fixture FLV')
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        self.assertFalse(self.records['tiktok-unverified'].get('filepath'))
        recovered=Path(self.records['tiktok-confirmed']['filepath'])
        self.assertEqual(recovered.parent,workspace.parent)
        self.assertEqual(recovered.read_bytes(),b'fixture FLV')

    async def test_historical_publication_requires_explicit_confirmation_and_preserves_metadata(self):
        rec,workspace,stem,journal=self.journal_fixture('historical','streamlink')
        media=workspace/(stem+'.flv');media.write_bytes(b'fixture FLV')
        rec.update(status='completed',filepath=str(media),filename=media.name,bytes=11,
                   capture_stage_review=journal,viewer_samples=[{'seconds':0,'viewers':12}],is_favorite=True)
        rec.pop('capture_journal')
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        rec=self.records['historical']
        self.assertTrue(media.exists()) # no automatic migration of finished entries
        self.assertTrue(main._private_capture_indexed(rec))
        self.assertEqual(main._backup_record_status(rec),'unverified')
        with patch.object(main,'call_backup',new_callable=AsyncMock) as worker:
            for action in ('sync','check','evict','restore'):
                with self.assertRaisesRegex(RuntimeError,'Publish staged capture'):
                    await main._backup_one(rec,'fixture',action)
            worker.assert_not_awaited()
        items=(await main.capture_publication_candidates())['items']
        self.assertEqual(items,[{'id':'historical','filename':media.name,'bytes':11}])
        for confirm,size in [(False,11),(True,10)]:
            with self.assertRaises(main.HTTPException) as error:
                await main.publish_historical_capture('historical',main.CapturePublicationRequest(confirm=confirm,expected_bytes=size))
            self.assertIn(error.exception.status_code,(400,409))
        self.assertTrue(media.exists())
        with patch.object(main,'_maintenance_enabled',return_value=True):
            with self.assertRaises(main.HTTPException) as error:
                await main.publish_historical_capture('historical',main.CapturePublicationRequest(confirm=True,expected_bytes=11))
            self.assertEqual(error.exception.status_code,409)
        with patch.object(main,'_state_load_failed',True):
            with self.assertRaises(main.HTTPException) as error:
                await main.publish_historical_capture('historical',main.CapturePublicationRequest(confirm=True,expected_bytes=11))
            self.assertEqual(error.exception.status_code,503)
        self.assertFalse((workspace.parent/media.name).exists())
        result=await main.publish_historical_capture('historical',main.CapturePublicationRequest(confirm=True,expected_bytes=11))
        self.assertFalse(result['stage_retained'])
        target=workspace.parent/media.name
        self.assertEqual(rec['filepath'],str(target))
        self.assertFalse(main._private_capture_indexed(rec))
        self.assertEqual(target.read_bytes(),b'fixture FLV')
        self.assertTrue(rec['is_favorite'])
        self.assertEqual(rec['viewer_samples'],[{'seconds':0,'viewers':12}])
        self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['historical']['filepath'],str(target))

    async def test_finished_journal_never_publishes_on_startup(self):
        rec,workspace,stem,journal=self.journal_fixture('finished-journal','streamlink')
        media=workspace/(stem+'.flv');media.write_bytes(b'fixture FLV')
        rec.update(status='completed',filepath=str(media),filename=media.name,bytes=11)
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        target=workspace.parent/media.name
        self.assertFalse(target.exists())
        self.assertEqual(media.read_bytes(),b'fixture FLV')
        self.assertIn('capture_stage_review',self.records['finished-journal'])
        self.assertNotIn('capture_journal',self.records['finished-journal'])
        self.assertEqual((await main.capture_publication_candidates())['items'],[{'id':'finished-journal','filename':media.name,'bytes':11}])

    async def test_historical_publication_rejects_growth_between_review_and_link(self):
        rec,workspace,stem,journal=self.journal_fixture('historical-growth','streamlink')
        media=workspace/(stem+'.flv');media.write_bytes(b'fixture FLV')
        rec.update(status='completed',filepath=str(media),filename=media.name,bytes=11,capture_stage_review=journal)
        rec.pop('capture_journal')
        self.channels[rec['channel_id']]['recording_id']=None
        original=main.publish_recovered_capture
        def grow(source,identity,target,**proof):
            with source.open('ab') as output:output.write(b'late bytes')
            return original(source,identity,target,**proof)
        with patch.object(main,'publish_recovered_capture',side_effect=grow) as publish:
            with self.assertRaises(main.HTTPException) as error:
                await main.publish_historical_capture('historical-growth',main.CapturePublicationRequest(confirm=True,expected_bytes=11))
            publish.assert_called_once()
        self.assertEqual(error.exception.status_code,409)
        self.assertFalse((workspace.parent/media.name).exists())
        self.assertEqual(rec['filepath'],str(media))
        self.assertEqual(media.read_bytes(),b'fixture FLVlate bytes')

    async def test_observed_inode_mismatch_never_falls_back(self):
        rec,workspace,stem,journal=self.journal_fixture('observed')
        media=workspace/(stem+'.mp4');media.write_bytes(b'owned')
        rec.update(capture_path=str(media),capture_identity=main._capture_file_info(media)[0])
        self.assertTrue(main._save_state_sync(durable=True))
        media.rename(workspace/'old.mp4')
        media.write_bytes(b'foreign')
        self.records.clear();main._load_state()
        self.assertFalse(self.records['observed'].get('filepath'))
        self.assertEqual(media.read_bytes(),b'foreign')

    async def test_legacy_unverified_path_is_not_adopted(self):
        media=self.media_root/'legacy.mp4';media.write_bytes(b'unknown ownership')
        rec=self.record('legacy');rec.update(capture_path=str(media),status='recording',bytes=99)
        self.assertTrue(main._save_state_sync(durable=True))
        self.records.clear();main._load_state()
        recovered=self.records['legacy']
        self.assertFalse(recovered.get('filepath'))
        self.assertEqual(recovered['bytes'],0)
        self.assertEqual(media.read_bytes(),b'unknown ownership')
        self.assertEqual(recovered['capture_recovery_review'],{'legacy_path':str(media)})
