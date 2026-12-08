"""Conditional playback writes are atomic with the authoritative snapshot."""
import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
import main
import state_store


class PlaybackOrderingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'fixture.mp4'
        self.path.write_bytes(b'fixture')
        self.rec={'id':'fixture','status':'completed','filepath':str(self.path),
                  'filename':self.path.name,'bytes':7,'created_at':123,'duration_seconds':100,
                  'platform':'Bigo','url':'https://www.bigo.tv/fixture','account_username':'fixture'}
        for name,value in [('RECORDINGS_DIR',self.root),('STATE_FILE',self.root/'state.json'),
                           ('recordings',{'fixture':self.rec}),('channels',{}),('settings',{}),
                           ('_backup_busy',set()),('_state_load_failed',False),
                           ('_save_state_pending',False),('_save_state_task',None),('_state_export_current',False)]:
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)

    async def write(self, seconds, **kwargs):
        return await main.recording_playback('fixture',main.PlaybackPositionRequest(seconds=seconds,**kwargs))

    async def test_compare_and_swap_and_legacy_invalidation(self):
        self.assertEqual((await main.recording_viewers('fixture'))['playback_revision'],0)
        first=await self.write(80,expected_revision=0)
        self.assertEqual(first['playback_revision'],1)
        with self.assertRaises(main.HTTPException) as error:
            await self.write(20,expected_revision=0)
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(self.rec['playback_position'],80)
        second=await self.write(20,expected_revision=1)
        self.assertEqual(second['playback_revision'],2)
        legacy=await self.write(45)
        self.assertEqual(legacy['playback_revision'],3)
        with self.assertRaises(main.HTTPException) as error:
            await self.write(25,expected_revision=2)
        self.assertEqual(error.exception.status_code,409)
        persisted=state_store.load(main.STATE_FILE)['recordings']['fixture']
        self.assertEqual(persisted['playback_position'],45)
        self.assertEqual(persisted['playback_revision'],3)
        self.assertNotIn('playback_revision',main._backup_metadata(self.rec))

    async def test_two_competing_tabs_only_one_wins(self):
        results=await asyncio.gather(self.write(10,expected_revision=0),
                                     self.write(30,expected_revision=0),return_exceptions=True)
        successes=[x for x in results if isinstance(x,dict)]
        conflicts=[x for x in results if isinstance(x,main.HTTPException)]
        self.assertEqual(len(successes),1)
        self.assertEqual([x.status_code for x in conflicts],[409])
        self.assertEqual(self.rec['playback_position'],successes[0]['seconds'])
        self.assertEqual(self.rec['playback_revision'],1)

    async def test_independent_viewers_share_one_durable_commit(self):
        for i in range(8):
            main.recordings[str(i)]={**self.rec,'id':str(i)}
        main.settings['pending']='preserved'
        with patch.object(main,'_save_state_sync',wraps=main._save_state_sync) as save:
            replies=await asyncio.gather(*(main.recording_playback(str(i),main.PlaybackPositionRequest(
                seconds=i,expected_revision=0)) for i in range(8)))
            save.assert_called_once_with(durable=True)
        self.assertEqual([r['seconds'] for r in replies],list(range(8)))
        committed=state_store.load(main.STATE_FILE)
        self.assertEqual(committed['settings']['pending'],'preserved')
        self.assertEqual(json.loads(main.STATE_FILE.read_text()),committed)
        self.assertTrue(all(committed['recordings'][str(i)]['playback_revision']==1 for i in range(8)))

    async def test_batch_failure_undoes_multiple_tentative_revisions(self):
        await self.write(10,expected_revision=0)
        before=dict(self.rec);old_export=main.STATE_FILE.read_bytes()
        # Connection-local fault injection, not an unauthorized persistent schema.
        connect=sqlite3.connect
        def aborting_connect(*args,**kwargs):
            db=connect(*args,**kwargs)
            db.execute("CREATE TEMP TRIGGER fail_batch BEFORE UPDATE ON main.entities WHEN NEW.kind='recordings' BEGIN SELECT RAISE(ABORT,'fixture'); END")
            return db
        with patch.object(state_store.sqlite3,'connect',side_effect=aborting_connect):
            results=await asyncio.gather(self.write(20,expected_revision=1),self.write(30,expected_revision=2),
                                         self.write(40,expected_revision=1),return_exceptions=True)
        self.assertEqual([r.status_code for r in results],[507,507,507])
        self.assertEqual(self.rec,before)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['fixture'],before)
        self.assertEqual(main.STATE_FILE.read_bytes(),old_export)

    async def test_batch_fences_replaced_record_and_cancelled_request(self):
        first=asyncio.create_task(self.write(25,expected_revision=0))
        cancelled=asyncio.create_task(self.write(35,expected_revision=0))
        await asyncio.sleep(0)
        cancelled.cancel()
        replacement={**self.rec}
        main.recordings['fixture']=replacement
        with self.assertRaises(main.HTTPException) as error:await first
        self.assertEqual(error.exception.status_code,404)
        with self.assertRaises(asyncio.CancelledError):await cancelled
        self.assertNotIn('playback_revision',replacement)
        self.assertNotIn('playback_revision',self.rec)
        self.assertFalse(main.STATE_FILE.exists())
        self.assertEqual((await self.write(50,expected_revision=0))['playback_revision'],1)

    async def test_batch_capacity_and_legacy_order(self):
        with patch.object(main,'_PLAYBACK_BATCH_LIMIT',3),patch.object(main,'_save_state_sync',wraps=main._save_state_sync) as save:
            replies=await asyncio.gather(*(self.write(i) for i in range(8)))
            self.assertEqual(save.call_count,3)
        self.assertEqual([r['playback_revision'] for r in replies],list(range(1,9)))
        self.assertEqual([r['seconds'] for r in replies],list(range(8)))
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['fixture']['playback_position'],7)

    async def test_concurrent_cas_with_slow_durable_export(self):
        # Inject a small deterministic storage stall without changing actual
        # durability or relying on slow physical storage in hosted CI.
        self.assertTrue(main._save_state_sync(durable=True))
        main.settings['fixture_setting']='pending'
        calls=[]
        fsync=main.os.fsync
        def slow_sync(fd):
            calls.append(fd)
            time.sleep(.025)
            return fsync(fd)
        with patch.object(main.os,'fsync',side_effect=slow_sync):
            results=await asyncio.gather(*(self.write(i,expected_revision=0) for i in range(8)),return_exceptions=True)
        wins=[r for r in results if isinstance(r,dict)]
        errors=[r for r in results if isinstance(r,main.HTTPException)]
        self.assertEqual(len(wins),1)
        self.assertEqual([e.status_code for e in errors],[409]*7)
        self.assertEqual(len(calls),1 if main.IS_WINDOWS else 2)
        committed=state_store.load(main.STATE_FILE)
        self.assertEqual(committed['recordings']['fixture']['playback_revision'],1)
        self.assertEqual(committed['recordings']['fixture']['playback_position'],wins[0]['seconds'])
        self.assertEqual(committed['settings']['fixture_setting'],'pending')
        self.assertEqual(json.loads(main.STATE_FILE.read_text()),committed)

    async def test_failed_persistence_restores_absent_and_existing_fields(self):
        for initial in ({},{'playback_position':30,'last_played_at':100,'playback_revision':2}):
            self.rec.update(initial)
            before=dict(self.rec)
            with patch.object(main,'_save_state_sync',return_value=False) as save:
                with self.assertRaises(main.HTTPException) as error:
                    await self.write(15,expected_revision=initial.get('playback_revision',0))
                self.assertEqual(error.exception.status_code,507)
                save.assert_called_once_with(durable=True)
            self.assertEqual(self.rec,before)

    async def test_strict_revision_validation(self):
        for revision in (True,1.5,'1',-1,2**53):
            with self.subTest(revision=revision),self.assertRaises(ValidationError):
                main.PlaybackPositionRequest(seconds=1,expected_revision=revision)
        self.assertEqual((await self.write(1,expected_revision=None))['playback_revision'],1)

    async def test_failed_sqlite_save_preserves_committed_revision(self):
        await self.write(25,expected_revision=0)
        before=state_store.load(main.STATE_FILE)
        with patch.object(state_store,'save',side_effect=OSError('fixture failure')):
            with self.assertRaises(main.HTTPException) as error:
                await self.write(65,expected_revision=1)
        self.assertEqual(error.exception.status_code,507)
        self.assertEqual(self.rec,before['recordings']['fixture'])
        self.assertEqual(state_store.load(main.STATE_FILE),before)
        self.assertEqual((await self.write(65,expected_revision=1))['playback_revision'],2)

    async def test_failed_compatibility_export_does_not_undo_committed_revision(self):
        with patch.object(main,'_export_state_json',side_effect=OSError('fixture export failure')):
            result=await self.write(35,expected_revision=0)
        self.assertEqual(result['playback_revision'],1)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['fixture'],self.rec)
        with self.assertRaises(main.HTTPException) as error:
            await self.write(20,expected_revision=0)
        self.assertEqual(error.exception.status_code,409)

    async def test_cas_flushes_other_pending_metadata_without_losing_later_saves(self):
        self.assertTrue(main._save_state_sync(durable=True))
        main.settings['fixture_setting']='pending'
        self.rec['tags']=['pending annotation']
        main._save_state()
        task=main._save_state_task
        try:
            self.assertTrue(main._save_state_pending)
            await self.write(25,expected_revision=0)
            snapshot=state_store.load(main.STATE_FILE)
            self.assertEqual(snapshot['settings']['fixture_setting'],'pending')
            self.assertEqual(snapshot['recordings']['fixture']['tags'],['pending annotation'])
            self.assertEqual(snapshot['recordings']['fixture']['playback_revision'],1)
            self.assertEqual(json.loads(main.STATE_FILE.read_text()),snapshot)
            self.assertTrue(main._save_state_pending)
            self.assertIs(main._save_state_task,task)
            main.settings['fixture_setting']='later'
            main._save_state()
            with patch('main.asyncio.sleep',return_value=None):
                await task
            snapshot=state_store.load(main.STATE_FILE)
            self.assertEqual(snapshot['settings']['fixture_setting'],'later')
            self.assertEqual(snapshot['recordings']['fixture']['playback_revision'],1)
            self.assertEqual(json.loads(main.STATE_FILE.read_text()),snapshot)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)

    async def test_real_sqlite_transaction_abort_preserves_pending_changes_and_export(self):
        await self.write(25,expected_revision=0)
        before=state_store.load(main.STATE_FILE)
        old_export=main.STATE_FILE.read_bytes()
        main.settings['fixture_setting']='pending'
        connect=sqlite3.connect
        def aborting_connect(*args,**kwargs):
            db=connect(*args,**kwargs)
            db.execute("""CREATE TEMP TRIGGER fail_playback BEFORE UPDATE ON main.entities
                WHEN NEW.kind='recordings' BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
            return db
        with patch.object(state_store.sqlite3,'connect',side_effect=aborting_connect):
            with self.assertRaises(main.HTTPException) as error:
                await self.write(65,expected_revision=1)
        self.assertEqual(error.exception.status_code,507)
        self.assertEqual(self.rec,before['recordings']['fixture'])
        self.assertEqual(main.settings['fixture_setting'],'pending')
        self.assertEqual(state_store.load(main.STATE_FILE),before)
        self.assertEqual(main.STATE_FILE.read_bytes(),old_export)
        self.assertEqual((await self.write(65,expected_revision=1))['playback_revision'],2)
        self.assertEqual(state_store.load(main.STATE_FILE)['settings']['fixture_setting'],'pending')

    async def test_partial_committed_export_failure_keeps_old_export_then_repairs(self):
        await self.write(25,expected_revision=0)
        old_export=main.STATE_FILE.read_bytes()
        def fail_after_partial_write(state_file,out,*,saved):
            out.write('{"partial":')
            raise OSError('fixture export failure')
        with patch.object(state_store,'write_snapshot_json',side_effect=fail_after_partial_write):
            result=await self.write(65,expected_revision=1)
        self.assertEqual(result['playback_revision'],2)
        self.assertEqual(main.STATE_FILE.read_bytes(),old_export)
        self.assertFalse(main._state_export_current)
        self.assertEqual(list(self.root.glob('.state-export-*')),[])
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['fixture'],self.rec)
        self.assertTrue(main._save_state_sync(durable=True))
        self.assertTrue(main._state_export_current)
        self.assertEqual(json.loads(main.STATE_FILE.read_text()),state_store.load(main.STATE_FILE))
