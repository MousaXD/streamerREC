import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from storage_insights import CaptureForecast, VolumeSample, VolumeTelemetry, cleanup_protected, sample_volume


class InventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_size_skips_symlinks_and_state_and_counts_links_once(self):
        folder = self.root / 'rec'
        folder.mkdir()
        (folder / 'one.mp4').write_bytes(b'abc')
        os.link(folder / 'one.mp4', self.root / 'another.mp4')
        (self.root / 'state.json').write_bytes(b'metadata')
        (self.root / 'directory_alias').symlink_to(folder, target_is_directory=True)
        (folder / 'file_alias').symlink_to(self.root / 'state.json')
        result = sample_volume(self.root, budget_seconds=5)
        self.assertEqual(result.recordings_bytes, 3)
        self.assertEqual(result.entries_examined, 6)
        self.assertFalse(result.inventory_partial)

    def test_bound_and_unknown_root(self):
        for i in range(10):
            (self.root / str(i)).write_bytes(b'x')
        result = sample_volume(self.root, max_entries=3, budget_seconds=5)
        self.assertEqual(result.entries_examined, 3)
        self.assertEqual(result.recordings_bytes, 3)
        self.assertTrue(result.inventory_partial)
        with self.assertRaises(OSError):
            sample_volume(self.root / 'missing')

    def test_favorite_and_opt_in_pin_are_protected(self):
        self.assertTrue(cleanup_protected({'is_favorite': 1}))
        self.assertTrue(cleanup_protected({'is_pinned': True}))
        self.assertTrue(cleanup_protected({'pinned': True}))
        self.assertFalse(cleanup_protected({'pinned': False}))


class ForecastTests(unittest.TestCase):
    def test_concurrent_captures_and_untracked_writes_not_double_counted(self):
        f = CaptureForecast()
        first = f.observe(at=1, free=10000, reserve=1000, captures={'a': 100, 'b': 200})
        self.assertIsNone(first['seconds_to_reserve'])
        latest = f.observe(at=11, free=9600, reserve=1000, captures={'a': 200, 'b': 400},
                           other_writers_active=True)
        self.assertEqual(latest['capture_bytes_per_second'], 30)
        self.assertEqual(latest['net_use_bytes_per_second'], 40)
        self.assertEqual(latest['seconds_to_reserve'], 215)
        self.assertEqual(latest['confidence'], 'low')

    def test_missing_and_stale_samples_are_not_zero_rate(self):
        f = CaptureForecast()
        f.observe(at=1, free=10000, reserve=1000, captures={'a': 100})
        unchanged = f.observe(at=11, free=9900, reserve=1000, captures={'a': 100})
        self.assertEqual(unchanged['confidence'], 'insufficient_growth')
        self.assertIsNone(unchanged['capture_bytes_per_second'])
        self.assertIsNone(unchanged['seconds_to_reserve'])
        stale = f.observe(at=300, free=5000, reserve=1000, captures={'a': 5000})
        self.assertIsNone(stale['seconds_to_reserve'])
        self.assertEqual(f.observe(at=310, free=500, reserve=1000, captures={'a': 6000})['seconds_to_reserve'], 0)


class TelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_offloop_sample_survives_a_cancelled_client(self):
        started, release = threading.Event(), threading.Event()
        main_thread = threading.get_ident()
        def sample(_):
            self.assertNotEqual(threading.get_ident(), main_thread)
            started.set()
            if not release.wait(2):
                raise OSError('test timeout')
            return VolumeSample(50, 10, 40, 25, 1, True)
        telemetry = VolumeTelemetry()
        async def get():
            return await telemetry.get(Path('fixture'), ttl=30, reserve=5, captures={'capture': 10})
        with patch('storage_insights.sample_volume', side_effect=sample) as spy:
            original = asyncio.create_task(get())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                waiter = asyncio.create_task(get())
                await asyncio.sleep(0)
                original.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await original
            finally:
                release.set()
            result = await waiter
            self.assertEqual(result['free'], 40)
            self.assertTrue(result['recordings_bytes_partial'])
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(await get(), result)

    async def test_unavailable_volume_keeps_reserve_unknown(self):
        t = VolumeTelemetry()
        with patch('storage_insights.sample_volume', side_effect=OSError) as spy:
            for _ in range(2):
                result = await t.get(Path('fixture'), ttl=30, reserve=100, captures={})
                self.assertFalse(result['available'])
                self.assertIsNone(result['reserve_reached'])
            self.assertEqual(spy.call_count, 1)
