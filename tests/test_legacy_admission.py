"""Characterization tests for the exact pre-drain rollback image, not current main.

Run with STREAMREC_LEGACY_AUDIT=1 in the isolated rollback image. The hash
guard prevents accidental testing of a different implementation.
"""
import asyncio
import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(os.environ.get('STREAMREC_LEGACY_AUDIT') == '1', 'legacy rollback image only')
class LegacyAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import main
        self.main = main
        self.assertEqual(hashlib.sha256(Path(main.__file__).read_bytes()).hexdigest(),
                         '7bb2843754615651297f5c646a17fa35652745d055ec9d465b7780e36699dd72')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.channels = {'fixture': {'id': 'fixture', 'url': 'https://www.youtube.com/@fixture/live',
                                    'platform': 'YouTube', 'monitoring': True}}
        self.recordings = {}
        self.settings = dict(main.settings, record_on_add=False, auto_retry=True, minimum_free_gib=0)
        for key, value in [('channels', self.channels), ('recordings', self.recordings), ('settings', self.settings),
                           ('RECORDINGS_DIR', self.root), ('_recording_locks', {}), ('HARDENED', False),
                           ('_backup_task', None), ('_backup_job', None), ('_backup_progress', {'running': False, 'last_finished': 0}),
                           ('_finalizing_ids', set())]:
            p = patch.object(main, key, value); p.start(); self.addCleanup(p.stop)
        for p in [patch.object(main, '_save_state'), patch.object(main, 'run_recording', AsyncMock()),
                  patch.object(main, '_send_webhook', AsyncMock())]:
            p.start(); self.addCleanup(p.stop)

    async def test_completed_probe_admits_after_supported_pause(self):
        main = self.main
        entered = asyncio.Event(); release = asyncio.Event()
        async def probe(*args, **kwargs):
            entered.set(); await release.wait()
            return {'is_live': True, 'viewer_count': None, 'observed_at': time.time()}
        with patch.object(main, 'probe_live', side_effect=probe):
            task = asyncio.create_task(main._check_one_channel('fixture'))
            await asyncio.wait_for(entered.wait(), 2)
            await main.update_channel('fixture', main.UpdateChannelRequest(monitoring=False))
            await main.update_settings(main.UpdateSettingsRequest(record_on_add=False, auto_retry=False))
            self.assertEqual((await main.health())['active'], 0)
            release.set(); await asyncio.wait_for(task, 2)
        self.assertFalse(self.channels['fixture']['monitoring'])
        self.assertEqual((await main.health())['active'], 1)
        self.assertTrue(next(iter(self.recordings.values()))['auto'])

    async def test_manual_start_still_admitted_with_automation_disabled(self):
        main = self.main
        await main.update_channel('fixture', main.UpdateChannelRequest(monitoring=False))
        await main.update_settings(main.UpdateSettingsRequest(record_on_add=False, auto_retry=False))
        result = await main.record_channel('fixture')
        self.assertEqual(self.recordings[result['rec_id']]['status'], 'starting')
        self.assertFalse(self.channels['fixture']['monitoring'])

    async def test_backup_validation_falls_through_after_auto_sync_disabled(self):
        main = self.main
        socket = self.root / 'fixture.sock'; socket.touch()
        self.settings.update(backup_auto=True, backup_auto_cleanup=True, backup_destination='fixture:backup',
                             backup_destination_identity='fixture', backup_destination_kind='direct_cloud')
        self.recordings['fixture'] = {'id': 'fixture', 'status': 'completed'}
        entered = asyncio.Event(); release = asyncio.Event()
        async def validate(*args, **kwargs):
            entered.set(); await release.wait()
            return {'kind': 'direct_cloud', 'identity': 'fixture'}
        # Run one monitor iteration without a real 30-second sleep. The second
        # iteration terminates it; no worker RPC or transfer is performed.
        calls = 0
        async def tick(delay):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise asyncio.CancelledError
        with patch.object(main, 'BACKUP_SOCKET', socket), patch.object(main, '_space_available', return_value=False), \
             patch.object(main, 'call_backup', side_effect=validate), patch.object(main, '_backup_eligible', return_value=True), \
             patch.object(main, '_backup_record_status', return_value='pending'), patch.object(main, '_start_backup') as start, \
             patch.object(main.asyncio, 'sleep', side_effect=tick):
            task = asyncio.create_task(main._backup_monitor())
            await asyncio.wait_for(entered.wait(), 2)
            # Exact setting transition of PUT /api/backup/settings, isolated
            # here from its separate destination validation and save path.
            self.settings['backup_auto'] = False
            self.settings['backup_auto_cleanup'] = False
            release.set()
            with self.assertRaises(asyncio.CancelledError): await asyncio.wait_for(task, 2)
            start.assert_called_once_with('sync', ['fixture'])

    async def test_health_zero_does_not_report_finalization(self):
        main = self.main
        rec = {'id': 'fixture', 'status': 'completed'}
        self.recordings['fixture'] = rec
        main._finalizing_ids.add('fixture')
        self.assertTrue(main._recording_finalizing('fixture', rec))
        self.assertEqual((await main.health())['active'], 0)

