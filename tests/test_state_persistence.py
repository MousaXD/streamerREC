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
