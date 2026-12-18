import os
from collections import namedtuple
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import main
from storage_insights import VolumeTelemetry


class StorageMediaApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.rows = {}
        self.settings = {'backup_keep_local_days': 7, 'backup_destination_kind': 'mounted_folder'}
        for key, value in [('RECORDINGS_DIR', self.root), ('recordings', self.rows),
                           ('settings', self.settings), ('channels', {}), ('_backup_busy', set()),
                           ('_volume_telemetry', VolumeTelemetry()), ('HARDENED', True)]:
            patcher = patch.object(main, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make(self, rid, **updates):
        path = self.root / (rid + '.mp4')
        path.write_bytes(b'fixture')
        self.rows[rid] = {'id': rid, 'status': 'completed', 'created_at': 1,
                          'filepath': str(path), 'filename': path.name, 'backup': {'bytes': 7},
                          **updates}
        return path

    async def test_mount_plan_is_observational_protects_pins_and_shared_path(self):
        known = self.make('eligible')
        favorite = self.make('favorite', is_favorite=True)
        pinned = self.make('pinned', pinned=True)
        shared = self.make('shared')
        duplicate = self.make('duplicate', filepath=str(shared))
        sole = self.make('sole', backup=None)
        fresh = self.make('fresh', created_at=main.time.time())
        unknown_age = self.make('unknown', created_at='not-a-date')
        volume = namedtuple('Usage', ['total', 'used', 'free'])(100, 100, 0)
        with patch.object(main.shutil, 'disk_usage', return_value=volume), \
                patch.object(main, '_reserve_bytes', return_value=20), \
                patch.object(main, '_backup_record_status', return_value='verified'), \
                patch.object(main, 'call_backup', new=AsyncMock()) as worker, \
                patch.object(main, '_save_state_sync') as save:
            plan = await main.backup_cleanup_plan()
        worker.assert_not_awaited()
        save.assert_not_called()
        self.assertFalse(plan['automatic_allowed'])
        self.assertEqual(plan['automatic_blocked_reason'], 'requires_direct_cloud')
        self.assertTrue(plan['estimate_only'])
        self.assertEqual(plan['bytes'], 7)
        self.assertEqual(plan['remaining_target_bytes'], 33)
        self.assertEqual([r['id'] for r in plan['recordings']], ['eligible'])
        self.assertEqual(plan['skipped'], {'favorite_or_pin': 2, 'path_not_exclusive': 2,
                                          'no_verified_copy': 1, 'retention_window': 1,
                                          'retention_age_unknown': 1})
        self.assertTrue(all(path.is_file() for path in (known, favorite, pinned, shared, duplicate, sole, fresh, unknown_age)))

    async def test_single_removal_rechecks_favorites_and_pins(self):
        path = self.make('single')
        job = {'state': 'running', 'destination': 'fixture:backup', 'verified_only': False}
        self.settings['backup_destination'] = job['destination']
        for flag in ('pinned', 'is_favorite', 'is_pinned'):
            with self.subTest(flag=flag), patch.dict(self.rows['single'], {flag: True}), \
                    patch.object(main, '_start_backup') as start:
                with self.assertRaises(main.HTTPException) as refused:
                    await main.backup_evict('single')
                self.assertEqual(refused.exception.status_code, 409)
                start.assert_not_called()
                with self.assertRaises(main.EvictionPolicyChanged):
                    main._check_eviction_policy(self.rows['single'], job)
                self.assertTrue(path.is_file())

    async def test_changed_pin_and_destination_block_queued_automatic_eviction(self):
        self.make('eviction')
        rec = self.rows['eviction']
        job = {'state': 'running', 'destination': 'fixture:backup', 'automatic_cleanup': True,
               'verified_only': True, 'mirrors': []}
        self.settings.update(backup_destination='fixture:backup', backup_auto=True,
                             backup_auto_cleanup=True, backup_destination_kind='direct_cloud')
        rec['pinned'] = True
        with self.assertRaises(main.EvictionPolicyChanged) as pinned:
            main._check_eviction_policy(rec, job)
        self.assertFalse(pinned.exception.stop)
        rec['pinned'] = False
        self.settings['backup_destination_kind'] = 'mounted_folder'
        with patch.object(main, '_reserve_bytes', return_value=5):
            with self.assertRaises(main.EvictionPolicyChanged):
                main._check_eviction_policy(rec, job)
        self.assertTrue(Path(rec['filepath']).is_file())

    async def test_disk_reports_cached_free_and_sample_scope(self):
        media = self.make('available')
        disk = await main.disk_usage()
        self.assertTrue(disk['available'])
        self.assertFalse(disk['stale'])
        self.assertEqual(disk['recordings_bytes'], media.stat().st_size)
        self.assertEqual(disk['capture_forecast']['active_captures'], 0)
        self.assertIsNone(disk['capture_forecast']['seconds_to_reserve'])

    async def test_thumbnail_never_returns_frame_for_changed_name(self):
        path = self.make('frame', duration_seconds=8)
        async def changed(*_):
            before = path.stat()
            replacement = path.with_suffix('.tmp')
            replacement.write_bytes(b'changed')
            os.utime(replacement, ns=(before.st_mtime_ns, before.st_mtime_ns))
            replacement.replace(path)
            return b'frame'
        with patch.object(main._thumbnail_cache, 'get', new=AsyncMock(side_effect=changed)):
            with self.assertRaises(main.HTTPException) as stale:
                await main.recording_thumbnail('frame', at=1)
        self.assertEqual(stale.exception.status_code, 404)
        with self.assertRaises(main.HTTPException) as range_error:
            await main.recording_thumbnail('frame', at=8)
        self.assertEqual(range_error.exception.status_code, 400)
