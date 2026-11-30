"""Capture ownership regressions with synthetic local files and subprocesses."""
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main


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
                  patch.object(main, '_space_available', return_value=False), patch.object(main, '_send_webhook', AsyncMock()),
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

    async def test_yt_dlp_same_second_stems_are_distinct_and_public(self):
        paths=[]
        async def spawn(*cmd, **kwargs):
            self.assertIn('--no-overwrites',cmd)
            out=self.output(cmd); paths.append(out); out.write_bytes(b'owned fixture')
            self.assertEqual(out.parent.stat().st_mode & 0o777,0o700)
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
        self.assertTrue(own.parent.name.startswith('.capture-'))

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
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn):
            result=await main._remux_owned_capture(original,identity,workspace,'.mp4','1')
        self.assertIsNone(result);self.assertEqual(original.read_bytes(),b'owned')
        self.assertEqual(conflicts[0].read_bytes(),b'unrelated')

    async def test_stdout_path_without_owned_media_is_not_adopted(self):
        rec=self.record('spoof'); unrelated=self.media_root/'other.mp4';unrelated.write_bytes(b'foreign')
        with patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=FixtureProcess([str(unrelated)]))):
            await main._run_recording('spoof')
        self.assertEqual(rec['status'],'error');self.assertFalse(rec.get('filepath'))
        self.assertEqual(unrelated.read_bytes(),b'foreign');self.assertEqual(rec['bytes'],0)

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
        record={'id':'r','status':'recording','capture_path':str(capture),'capture_identity':identity,'bytes':size}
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
