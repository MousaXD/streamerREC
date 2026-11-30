"""Capture ownership regressions with synthetic local files and subprocesses."""
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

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
        with patch.object(main.asyncio,'create_subprocess_exec',side_effect=spawn),patch.object(main,'_space_available',return_value=True):
            result=await main._remux_owned_capture(original,identity,workspace,'.mp4','1')
        self.assertIsNone(result);self.assertEqual(original.read_bytes(),b'owned')
        self.assertEqual(conflicts[0].read_bytes(),b'unrelated')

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

    async def test_crash_before_first_poll_recovers_only_committed_workspace(self):
        rec,workspace,stem,journal=self.journal_fixture('early')
        media=workspace/(stem+'.mp4');media.write_bytes(b'owned early capture')
        public=workspace.parent/media.name;public.write_bytes(b'unrelated public file')
        (workspace/(stem+'.f140.m4a')).write_bytes(b'format fragment')
        self.records.clear();main._load_state()
        recovered=self.records['early']
        self.assertEqual(recovered['status'],'error')
        self.assertEqual((recovered['filepath'],recovered['bytes']),(str(media),len(media.read_bytes())))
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
        self.assertEqual(recovered['filepath'],str(media))
        self.assertEqual(recovered['bytes'],len(b'owned before marker'))
        self.assertNotIn('capture_journal',recovered)
        self.assertTrue((workspace/EVIDENCE_NAME).exists())
        self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['early-bigo']['filepath'],str(media))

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
