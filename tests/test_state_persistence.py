"""State save coalescing must not starve under sustained recording activity."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import state_store


class TransactionalRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'state.json'
        self.snapshot = {'channels': {}, 'settings': {}, 'recordings': {'r': {'id': 'r'}}}

    def test_migration_does_not_replace_a_concurrently_saved_snapshot(self):
        self.path.write_text(json.dumps(self.snapshot))
        newer = {**self.snapshot, 'recordings': {'new': {'id': 'new'}}}
        read_text = Path.read_text

        def read_and_commit(path, *args, **kwargs):
            result = read_text(path, *args, **kwargs)
            # Another writer commits between the legacy read and migration.
            state_store.save(self.path, newer)
            return result

        with patch.object(Path, 'read_text', autospec=True, side_effect=read_and_commit):
            self.assertEqual(state_store.load(self.path), newer)
        self.assertEqual(state_store.load(self.path), newer)

    def test_job_only_database_migrates_with_same_validation_and_defaults(self):
        job = {'id': 'pending', 'state': 'paused'}
        state_store.write_job(self.path, job)
        self.path.write_text(json.dumps({'recordings': {'r': None}}))
        with self.assertRaises(ValueError):
            state_store.load(self.path)
        with state_store.connect(self.path) as db:
            self.assertIsNone(db.execute('SELECT saved FROM revisions').fetchone())
        self.path.write_text(json.dumps({'recordings': self.snapshot['recordings']}))
        self.assertEqual(state_store.load(self.path), self.snapshot)
        self.assertEqual(state_store.jobs(self.path), [job])

    def test_failed_snapshot_write_preserves_previous_revision_and_jobs(self):
        state_store.save(self.path, self.snapshot)
        job = {'id': 'pending', 'state': 'interrupted'}
        state_store.write_job(self.path, job)
        invalid = {'channels': {'new': {'id': 'new'}}, 'settings': {}, 'recordings': {'r': object()}}
        with self.assertRaises(TypeError):
            state_store.save(self.path, invalid)
        self.assertEqual(state_store.load(self.path), self.snapshot)
        self.assertEqual(state_store.jobs(self.path), [job])

    def test_older_unfinished_jobs_remain_visible_after_history_fills(self):
        unfinished = [{'id': 'paused', 'state': 'paused'}, {'id': 'interrupted', 'state': 'interrupted'}]
        for job in unfinished:
            state_store.write_job(self.path, job)
        for i in range(102):
            state_store.write_job(self.path, {'id': f'finished-{i}', 'state': 'completed' if i % 2 else 'cancelled'})
        jobs = state_store.jobs(self.path)
        self.assertEqual(len(jobs), 102)
        self.assertEqual({j['id'] for j in jobs}, {j['id'] for j in unfinished} | {f'finished-{i}' for i in range(2, 102)})
        self.assertEqual(state_store.jobs(self.path, limit=1), [jobs[0], *jobs[-2:]])


class StatePersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.record = {"id": "r", "status": "recording", "viewer_samples": []}
        for name, value in (
            ("STATE_FILE", self.path),
            ("channels", {}),
            ("recordings", {"r": self.record}),
            ("settings", {}),
            ("_save_state_pending", False),
            ("_save_state_task", None),
            ("_state_export_current", False),
            ("_state_export_proof", None),
            ("_state_load_failed", False),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        task = main._save_state_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def sample(self, seconds):
        self.record["viewer_samples"].append({
            "seconds": seconds, "viewers": 42, "observed_at": 100 + seconds,
        })
        main._save_state()

    def persisted_samples(self):
        return json.loads(self.path.read_text())["recordings"]["r"]["viewer_samples"]

    async def test_compact_export_preserves_unicode_nested_metadata_and_legacy_load(self):
        self.record.update(account_display_name='\u0645\u0631\u062d\u0628\u0627',viewer_samples=[{'seconds':1,'viewers':0}],
                           tags=['quoted "tag"','\U0001f600'],backup={'destination':'fixture:local','signature':[12,34,56]})
        self.assertTrue(main._save_state_sync(durable=True))
        expected=state_store.load(self.path)
        self.assertEqual(json.loads(self.path.read_text(encoding='ascii')),expected)
        legacy=self.path.with_name('legacy.json');legacy.write_bytes(self.path.read_bytes())
        self.assertEqual(state_store.load(legacy),expected)

    async def test_partial_serialization_does_not_replace_previous_export(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old=self.path.read_bytes()
        with self.assertRaises(TypeError):
            main._export_state_json({'channels':{},'settings':{},'recordings':{'r':self.record,'bad':object()}},durable=True)
        self.assertEqual(self.path.read_bytes(),old)
        self.assertEqual(list(self.path.parent.glob('.state-export-*')),[])

    async def test_sqlite_commit_survives_export_failure_and_next_save_repairs_export(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old = self.path.read_bytes()
        self.record['viewer_samples'].append({'seconds': 30, 'viewers': 42})
        with patch.object(Path, 'replace', side_effect=OSError('fixture export failure')), self.assertLogs('streamrec', level='WARNING') as logs:
            self.assertTrue(main._save_state_sync(durable=True))
        self.assertIn('JSON rollback export may be stale', logs.output[0])
        self.assertFalse(main._state_export_current)
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(state_store.load(self.path)['recordings']['r'], self.record)
        self.assertEqual(list(self.path.parent.glob('.state-export-*')), [])
        self.assertTrue(main._save_state_sync(durable=True))
        self.assertTrue(main._state_export_current)
        self.assertEqual(json.loads(self.path.read_text()), state_store.load(self.path))

    async def test_sqlite_failure_does_not_replace_export(self):
        self.assertTrue(main._save_state_sync())
        old = self.path.read_bytes()
        self.record['viewer_samples'].append({'seconds': 30, 'viewers': 42})
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')), patch.object(main, '_export_state_json') as export:
            self.assertFalse(main._save_state_sync(durable=True))
        export.assert_not_called()
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(state_store.load(self.path), json.loads(old))

    @unittest.skipIf(main.IS_WINDOWS, 'directory fsync is POSIX-only')
    async def test_directory_fsync_failure_is_not_a_sqlite_commit_failure(self):
        self.assertTrue(main._save_state_sync(durable=True))
        self.record['viewer_samples'].append({'seconds': 30, 'viewers': 42})
        with patch.object(main.os, 'fsync', side_effect=[None, OSError('fixture directory sync failure')]):
            self.assertTrue(main._save_state_sync(durable=True))
        self.assertFalse(main._state_export_current)
        self.assertEqual(state_store.load(self.path)['recordings']['r'], self.record)
        self.assertEqual(list(self.path.parent.glob('.state-export-*')), [])

    async def test_engagement_rolls_back_only_uncommitted_changes(self):
        row = {'start': 0, 'end': 15, 'room_id': '123', 'likes': 3}
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')):
            self.assertFalse(main._persist_engagement_windows(self.record, [row], 'local_signer'))
        self.assertNotIn('engagement_windows', self.record)
        self.assertNotIn('engagement_source', self.record)
        with patch.object(main, '_export_state_json', side_effect=OSError('fixture export failure')):
            self.assertTrue(main._persist_engagement_windows(self.record, [row], 'local_signer'))
        self.assertEqual(state_store.load(self.path)['recordings']['r'], self.record)
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')):
            self.assertFalse(main._persist_engagement_windows(self.record, [{**row, 'start': 15, 'end': 30}], 'local_signer'))
        self.assertEqual(self.record['engagement_windows'], [row])
        self.assertEqual(self.record['engagement_source'], 'local_signer')

    async def test_continuous_updates_cannot_postpone_first_save(self):
        windows = []
        async def sleep(delay):
            windows.append(delay)
            # Simulate more updates arriving during consecutive windows.
            # Finite on purpose: the old quiet-period loop terminates but
            # cannot pass the fixed deadline assertion.
            if len(windows) <= 3:
                self.sample(len(windows) * 30)

        with patch("main.asyncio.sleep", side_effect=sleep):
            self.sample(0)
            await main._save_state_task

        self.assertEqual(windows, [2])
        self.assertEqual([s["seconds"] for s in self.persisted_samples()], [0, 30])
        self.assertFalse(main._save_state_pending)

    async def test_coalesces_each_burst_and_saves_later_updates(self):
        with patch("main.asyncio.sleep") as sleep:
            self.sample(0)
            first_task = main._save_state_task
            self.sample(30)
            self.assertIs(main._save_state_task, first_task)
            await first_task
            self.assertEqual(sleep.await_count, 1)
            self.assertEqual(len(self.persisted_samples()), 2)

            self.sample(60)
            second_task = main._save_state_task
            self.assertIsNot(second_task, first_task)
            self.sample(90)
            await second_task

        self.assertEqual(sleep.await_count, 2)
        self.assertEqual([s["seconds"] for s in self.persisted_samples()], [0, 30, 60, 90])
        self.assertFalse(main._save_state_pending)

    async def test_transient_commit_and_export_failure_retry_latest_dirty_state(self):
        self.assertTrue(main._save_state_sync())
        original_save=state_store.save; original_export=main._export_state_json
        delays=[]; commits=0; exports=0
        def save(*args,**kw):
            nonlocal commits
            commits+=1
            if commits==1:raise OSError('fixture temporary storage failure')
            return original_save(*args,**kw)
        def export(*args,**kw):
            nonlocal exports
            exports+=1
            if exports==1:raise OSError('fixture temporary export failure')
            return original_export(*args,**kw)
        async def sleep(delay):
            delays.append(delay)
            if len(delays)==2:self.sample(30)
        with patch.object(state_store,'save',side_effect=save),patch.object(main,'_export_state_json',side_effect=export), \
             patch.object(main.asyncio,'sleep',side_effect=sleep):
            self.sample(0)
            await main._save_state_task
        self.assertEqual(delays,[2,4,8])
        self.assertEqual(commits,3)
        self.assertEqual(exports,2)
        self.assertEqual([s['seconds'] for s in self.persisted_samples()],[0,30])
        self.assertEqual(json.loads(self.path.read_text()),state_store.load(self.path))
        self.assertFalse(main._save_state_pending)

    async def test_persistent_failure_is_bounded_and_dirty_state_retries_on_next_update(self):
        self.assertTrue(main._save_state_sync())
        with patch.object(main.asyncio,'sleep') as sleep,patch.object(state_store,'save',side_effect=OSError('fixture full disk')) as save:
            self.sample(0)
            await main._save_state_task
            self.assertEqual(save.call_count,5)
            self.assertEqual([c.args[0] for c in sleep.await_args_list],[2,4,8,16,32])
            self.assertTrue(main._save_state_pending)
            self.assertEqual(self.persisted_samples(),[])
        with patch.object(main.asyncio,'sleep'):
            self.sample(30)
            await main._save_state_task
        self.assertEqual([s['seconds'] for s in self.persisted_samples()],[0,30])
        self.assertFalse(main._save_state_pending)

    async def test_unreadable_state_is_not_retried_or_replaced(self):
        with patch.object(main,'_state_load_failed',True),patch.object(main.asyncio,'sleep'), \
             patch.object(main,'_save_state_sync') as save:
            self.sample(0)
            await main._save_state_task
            save.assert_not_called()
        self.assertFalse(self.path.exists())

    @unittest.skipIf(main.IS_WINDOWS, 'local POSIX export identity optimization')
    async def test_redundant_save_reuses_only_exact_unchanged_export(self):
        import sqlite3
        self.assertTrue(main._save_state_sync(durable=True))
        proof=main._state_export_proof
        self.assertIsNotNone(proof)
        with patch.object(main,'_export_state_json',wraps=main._export_state_json) as export:
            self.assertTrue(main._save_state_sync())
            export.assert_not_called()
            self.assertEqual(main._state_export_proof,proof)
            # Dirty flags cannot substitute for comparing the actual snapshot.
            self.record['viewer_samples'].append({'seconds':1,'viewers':2})
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,1)
            self.assertNotEqual(main._state_export_proof[0],proof[0])
            self.assertEqual(json.loads(self.path.read_text()),state_store.load(self.path))
            # A durable request must always perform the established sync path.
            self.assertTrue(main._save_state_sync(durable=True))
            self.assertEqual(export.call_count,2)
            self.assertTrue(export.call_args.kwargs['durable'])
            # Same bytes, different inode; never trust the old export proof.
            clone=self.path.with_name('replacement.json'); clone.write_bytes(self.path.read_bytes());clone.replace(self.path)
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,3)
            self.path.unlink()
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,4)
            # A different DB revision even with equal data cannot be reused.
            data=state_store.load(self.path); state_store.save(self.path,data)
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,5)
            self.assertEqual(json.loads(self.path.read_text()),data)
            # A failed commit invalidates the in-process proof.
            with patch.object(state_store,'save',side_effect=sqlite3.OperationalError('fixture')):
                self.assertFalse(main._save_state_sync())
            self.assertIsNone(main._state_export_proof)
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,6)

    @unittest.skipIf(main.IS_WINDOWS, 'local POSIX export identity optimization')
    async def test_reuse_keeps_revision_fence_after_commit(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old=self.path.read_bytes(); original=state_store.save
        competing=state_store.load(self.path)
        competing['settings']['fixture']='competing revision'
        def save(*args,**kw):
            saved=original(*args,**kw)
            original(self.path,competing)
            return saved
        with patch.object(state_store,'save',side_effect=save), \
             patch.object(main,'_export_state_json',wraps=main._export_state_json) as export:
            self.assertTrue(main._save_state_sync())
            export.assert_not_called()
        self.assertFalse(main._state_export_current)
        self.assertIsNone(main._state_export_proof)
        self.assertEqual(self.path.read_bytes(),old)
        self.assertEqual(state_store.load(self.path),competing)
