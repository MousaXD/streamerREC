"""Offline durability fixtures use real SQLite and disposable metadata only."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import state_bundle
import state_store


@unittest.skipUnless(os.name == 'posix', 'Uses application_owner POSIX directory lock')
class OfflineStateBundleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.path = self.source / 'state.json'
        self.database = self.path.with_suffix('.sqlite3')
        self.checkpoint = state_store.RemovalCheckpoint(self.path)
        self.data = {'channels': {'channel': {'name': 'private-channel-sentinel'}},
                     'settings': {'cookie': 'private-cookie-sentinel'},
                     'recordings': {'r': {'id': 'r', 'status': 'archived', 'filepath': '/never/read/me.mp4',
                                          'bytes': 128, 'backup_error': 'deferred',
                                          'viewer_room_id': '123', 'media_started_at': 1000,
                                          'signer_event_journal_revision': 'v1', 'signer_event_journal_count': 1}}}
        self.job = {'id': 'job-1', 'action': 'sync', 'state': 'paused', 'ids': ['r'], 'done': 0}
        with state_store.application_owner(self.path) as owner:
            self.saved = state_store.save(
                self.path, self.data, owner=owner, checkpoint=self.checkpoint,
                signer_append=('r', None, [{'event_key': 'b' * 64, 'room_id': '123',
                                            'seconds': 2, 'metric': 'likes', 'count': 1}]))
            state_store.write_job(self.path, self.job, owner=owner)
        self.path.touch(mode=0o600)
        with self.path.open('w') as out:
            state_store.write_snapshot_json(self.path, out, saved=self.saved)
        self.anchor = self.checkpoint.tip()
        self.bundle = self.root / 'backup'
        self.migrated = self.root / 'candidate'
        self.restored = self.root / 'restored'

    def test_readonly_dry_run_and_exact_coherent_roundtrip(self):
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.source.iterdir()}
        report = state_bundle.inspect(self.source, anchor=self.anchor)
        self.assertEqual(report['anchor_check'], 'supplied_tip_matches')
        self.assertEqual(report['sqlite_schema'], 0)
        self.assertEqual(report['paused_jobs'], 1)
        self.assertEqual(report['recordings'], 1)
        self.assertEqual(report['signer_events'], 1)
        self.assertTrue(report['rollback_export_matches_database'])
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.source.iterdir()})

        state_bundle.snapshot(self.source, self.bundle, anchor=self.anchor)
        self.assertEqual(report, state_bundle.verify(self.bundle, anchor=self.anchor))
        modified = state_bundle.migrate(self.bundle, self.migrated, anchor=self.anchor)
        self.assertEqual(modified['sqlite_schema'], 1)
        self.assertEqual(state_bundle.verify(self.migrated, anchor=self.anchor), modified)
        self.assertEqual(state_store.load(self.migrated / 'state.json'), self.data)
        self.assertEqual(state_store.job(self.migrated / 'state.json', 'job-1'), self.job)
        self.assertEqual(state_store.signer_event_page(self.migrated / 'state.json', 'r', '123', 1000, 'v1', 1, 0, 1),
                         [{'seconds': 2, 'metric': 'likes', 'count': 1, 'room_id': '123'}])
        with sqlite3.connect(self.migrated / 'state.sqlite3') as db:
            plan = db.execute("""EXPLAIN QUERY PLAN SELECT id FROM jobs
                WHERE json_extract(payload,'$.state') IN ('completed','cancelled')
                ORDER BY updated DESC,id DESC LIMIT 100""").fetchall()
            self.assertIn('jobs_v1_terminal', str(plan))
        state_bundle.restore(self.bundle, self.restored, anchor=self.anchor)
        for name in ('state.json', 'state.sqlite3', 'state.sqlite3.removals'):
            self.assertEqual((self.restored / name).read_bytes(), (self.source / name).read_bytes())
        self.assertEqual(state_bundle.verify(self.restored, anchor=self.anchor), report)
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.source.iterdir()})
        with self.assertRaises(FileExistsError):
            state_bundle.restore(self.bundle, self.restored, anchor=self.anchor)

    def test_live_owner_excludes_snapshot_and_preserves_source(self):
        with state_store.application_owner(self.path):
            with self.assertRaises(BlockingIOError):
                state_bundle.inspect(self.source)
            with self.assertRaises(BlockingIOError):
                state_bundle.snapshot(self.source, self.bundle)
        self.assertFalse(self.bundle.exists())

    def test_refuses_stale_anchor_truncation_hash_or_hot_journal(self):
        state_bundle.snapshot(self.source, self.bundle, anchor=self.anchor)
        with self.assertRaisesRegex(ValueError, 'authenticated current tip'):
            state_bundle.migrate(self.bundle, self.migrated)
        with self.assertRaises(state_store.SnapshotConflict):
            state_bundle.restore(self.bundle, self.restored, anchor={**self.anchor, 'sha256': 'f' * 64})
        self.assertFalse(self.migrated.exists())
        self.assertFalse(self.restored.exists())

        # The source checksum catches non-protected edits too, even if they do
        # not alter the removal projection and preserve valid JSON.
        rollback = self.bundle / 'state.json'
        rollback.write_bytes(rollback.read_bytes().replace(b'private-cookie-sentinel', b'changed-cookie-sentinel'))
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            state_bundle.verify(self.bundle, anchor=self.anchor)
        state = self.checkpoint.path.read_bytes()
        self.checkpoint.path.write_bytes(state[:-1])
        with self.assertRaisesRegex(state_store.SnapshotConflict, 'Incomplete'):
            state_bundle.inspect(self.source)
        self.checkpoint.path.write_bytes(state)

        hot = self.source / 'state.sqlite3-journal'
        hot.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, 'sidecar exists'):
            state_bundle.inspect(self.source)
        hot.unlink()
        with sqlite3.connect(self.database) as db:
            db.execute('PRAGMA journal_mode=WAL')
        with self.assertRaisesRegex(ValueError, 'rollback-mode'):
            state_bundle.inspect(self.source)

    def test_failed_or_interrupted_migration_unsealed_destination(self):
        state_bundle.snapshot(self.source, self.bundle, anchor=self.anchor)
        original = (self.bundle / 'state.sqlite3').read_bytes()
        with patch.object(state_bundle, '_migrate', side_effect=OSError('injected failure')):
            with self.assertRaises(OSError):
                state_bundle.migrate(self.bundle, self.migrated, anchor=self.anchor)
        self.assertTrue(self.migrated.is_dir())
        self.assertFalse((self.migrated / 'manifest.json').exists())
        with self.assertRaises(FileNotFoundError):
            state_bundle.verify(self.migrated, anchor=self.anchor)
        with self.assertRaises(FileExistsError):
            state_bundle.migrate(self.bundle, self.migrated, anchor=self.anchor)
        self.assertEqual(original, (self.bundle / 'state.sqlite3').read_bytes())
        state_bundle.migrate(self.bundle, self.restored, anchor=self.anchor)
        self.assertEqual(state_bundle.verify(self.restored, anchor=self.anchor)['sqlite_schema'], 1)

    def test_fsync_failure_cannot_publish_a_bundle(self):
        original = self.database.read_bytes()
        with patch.object(state_bundle.os, 'fsync', side_effect=OSError('simulated disk failure')):
            with self.assertRaises(OSError):
                state_bundle.snapshot(self.source, self.bundle, anchor=self.anchor)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertFalse((self.bundle / 'manifest.json').exists())
        with self.assertRaises(FileNotFoundError):
            state_bundle.verify(self.bundle)

    def test_late_directory_fsync_failure_withdraws_completion_marker(self):
        sync = state_bundle._sync_dir
        def fail_after_publication(directory):
            if (directory / 'manifest.json').is_file():
                raise OSError('injected final publication sync failure')
            sync(directory)
        original = self.database.read_bytes()
        with patch.object(state_bundle, '_sync_dir', side_effect=fail_after_publication):
            with self.assertRaises(state_bundle.BundlePublicationUncertain):
                state_bundle.snapshot(self.source, self.bundle, anchor=self.anchor)
        self.assertEqual(self.database.read_bytes(), original)
        with self.assertRaises(FileNotFoundError):
            state_bundle.verify(self.bundle)

    def test_cli_reports_aggregate_without_credentials(self):
        anchor_file = self.root / 'independent-anchor.json'
        anchor_file.touch(mode=0o600)
        anchor_file.write_text(json.dumps(self.anchor))
        args = [sys.executable, 'scripts/state_bundle.py', '--anchor', str(anchor_file)]
        done = subprocess.run([*args, 'snapshot', str(self.source), str(self.bundle)],
                              capture_output=True, check=True, text=True, timeout=15)
        self.assertEqual(json.loads(done.stdout)['recordings'], 1)
        done = subprocess.run([*args, 'verify', str(self.bundle)],
                              capture_output=True, check=True, text=True, timeout=15)
        self.assertNotIn('private-cookie-sentinel', done.stdout + done.stderr)

    def test_active_metadata_requires_a_real_drain(self):
        updated = copy.deepcopy(self.data)
        updated['recordings']['r']['status'] = 'recording'
        with state_store.application_owner(self.path) as owner:
            state_store.save(self.path, updated, owner=owner, checkpoint=self.checkpoint)
        summary = state_bundle.inspect(self.source, anchor=self.anchor)
        self.assertEqual(summary['active_recordings'], 1)
        self.assertFalse(summary['rollback_export_matches_database'])
        with self.assertRaisesRegex(ValueError, 'mutating work'):
            state_bundle.snapshot(self.source, self.bundle)

    def test_deleted_revision_refuses_legacy_fallback(self):
        with sqlite3.connect(self.database) as db:
            db.execute('DELETE FROM revisions')
        # No revision is different from an empty, not-yet-initialized index.
        with self.assertRaisesRegex(state_store.SnapshotConflict, 'no committed revision'):
            state_store.load(self.path)
        with self.assertRaisesRegex(ValueError, 'valid committed SQLite revision'):
            state_bundle.inspect(self.source)

    def test_orphaned_sqlite_sidecar_blocks_creating_a_new_index(self):
        empty = self.root / 'orphan'
        empty.mkdir()
        (empty / 'state.sqlite3-wal').touch()
        with self.assertRaisesRegex(state_store.SnapshotConflict, 'database missing'):
            state_store.load(empty / 'state.json')
        self.assertFalse((empty / 'state.sqlite3').exists())

    def test_stale_export_is_diagnosable_but_not_a_restorable_snapshot(self):
        updated = copy.deepcopy(self.data)
        updated['channels']['channel']['name'] = 'pending export'
        with state_store.application_owner(self.path) as owner:
            state_store.save(self.path, updated, owner=owner, checkpoint=self.checkpoint)
        summary = state_bundle.inspect(self.source, anchor=self.anchor)
        self.assertFalse(summary['rollback_export_matches_database'])
        with self.assertRaisesRegex(ValueError, 'Rollback JSON differs'):
            state_bundle.snapshot(self.source, self.bundle, anchor=self.anchor)
        self.assertFalse(self.bundle.exists())

    def test_recording_declared_signer_journal_cannot_go_missing(self):
        with sqlite3.connect(self.database) as db:
            db.execute('DELETE FROM signer_events')
            db.execute('DELETE FROM signer_event_journals')
        with self.assertRaisesRegex(ValueError, 'references an absent signer journal'):
            state_bundle.inspect(self.source, anchor=self.anchor)


class PlaybackDeltaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'state.json'
        self.data = {'channels': {}, 'settings': {'fixture_setting': True}, 'recordings': {
            'one': {'id': 'one', 'status': 'completed', 'backup_error': 'fixture', 'bytes': 100,
                    'metadata': {'unrelated': 'keep'}},
            'two': {'id': 'two', 'status': 'completed', 'playback_position': 5, 'playback_revision': 1}}}
        self.checkpoint = state_store.RemovalCheckpoint(self.path)
        self.saved = state_store.save(self.path, self.data, checkpoint=self.checkpoint)

    def change(self, revision, seconds):
        return dict(playback_revision=revision, playback_position=seconds, last_played_at=1234.0)

    def save(self, changes, **kwargs):
        with state_store.application_owner(self.path) as owner:
            return state_store.save_playback_positions(self.path, changes, owner=owner,
                                                       checkpoint=self.checkpoint, expected_revision=self.saved, **kwargs)

    def test_delta_only_updates_requested_playback_rows_and_revision(self):
        journal = self.checkpoint.path.read_bytes()
        first, second = self.change(1, 5), self.change(2, 7)
        rev = self.save([('one', {}, first), ('one', first, second)])
        self.assertGreater(rev, self.saved)
        self.assertEqual(journal, self.checkpoint.path.read_bytes())
        data = state_store.load(self.path)
        expected = copy.deepcopy(self.data)
        expected['recordings']['one'].update(second)
        self.assertEqual(data, expected)
        self.checkpoint.verify(data)
        with self.assertRaisesRegex(state_store.SnapshotConflict, 'revision changed'):
            self.save([('one', second, self.change(3, 20))])

    def test_delta_is_atomic_on_stale_preimage_or_forbidden_fields(self):
        first = self.change(1, 20)
        with self.assertRaisesRegex(state_store.SnapshotConflict, 'preimage'):
            self.save([('one', {}, first), ('two', {}, first)])
        self.assertEqual(state_store.load(self.path, with_revision=True), (self.data, self.saved))
        with self.assertRaisesRegex(ValueError, 'delta values'):
            self.save([('one', {}, {**first, 'backup_error': 'cannot change'})])
        self.assertEqual(state_store.load(self.path, with_revision=True), (self.data, self.saved))

    def test_delta_refuses_same_revision_protection_tampering(self):
        with sqlite3.connect(self.path.with_suffix('.sqlite3')) as db:
            db.execute("""UPDATE entities SET payload=json_remove(payload,'$.backup_error')
                          WHERE kind='recordings' AND id='one'""")
        with self.assertRaises(state_store.SnapshotConflict):
            self.save([('two', {'playback_position': 5, 'playback_revision': 1}, self.change(2, 5))])

    def test_capacity_report_refuses_tamper_and_warns_before_limit(self):
        with patch.object(state_store, 'MAX_REMOVAL_CHECKPOINTS', 1):
            report = self.checkpoint.capacity()
            self.assertEqual(report['checkpoint_capacity'], 'exhausted')
            self.assertEqual(report['checkpoint_remaining'], 0)
        raw = self.checkpoint.path.read_bytes()
        self.checkpoint.path.write_bytes(raw + b'x')
        with self.assertRaisesRegex(state_store.SnapshotConflict, 'changed'):
            self.checkpoint.capacity()

    def test_future_schema_refuses_snapshot_save_and_exact_job_read(self):
        with sqlite3.connect(self.path.with_suffix('.sqlite3')) as db:
            db.execute('PRAGMA user_version=2')
        for operation in (lambda: state_store.load(self.path),
                          lambda: state_store.save(self.path, self.data),
                          lambda: state_store.job(self.path, 'unknown')):
            with self.subTest(operation=operation), self.assertRaisesRegex(state_store.SnapshotConflict, 'schema version'):
                operation()


if __name__ == '__main__':
    unittest.main()
