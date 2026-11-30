"""State save coalescing must not starve under sustained recording activity."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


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
