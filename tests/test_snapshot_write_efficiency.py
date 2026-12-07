"""A full logical snapshot must not rewrite unchanged historical rows."""
import sqlite3
import io
import json
import tempfile
import tracemalloc
import unittest
from pathlib import Path

import state_store


class SnapshotWriteEfficiencyTests(unittest.TestCase):
    def test_committed_export_reuses_payloads_and_preserves_legacy_ascii(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            snapshot = {'channels': {'قناة': {'name': '日本語\n"quoted"'}},
                        'settings': {'tag': '\x7f café 😀 \\u1234'},
                        'recordings': {'r': {'viewer_samples': [{'seconds': 1, 'viewers': 0}],
                                             'tags': ['é', '😀'], 'nested': {'ключ': None}}}}
            saved = state_store.save(path, snapshot)
            out = io.StringIO()
            state_store.write_snapshot_json(path, out, saved=saved)
            exported = out.getvalue().encode('ascii')
            self.assertEqual(json.loads(exported), snapshot)
            self.assertEqual(state_store.load(path), snapshot)
            path.write_bytes(exported)
            legacy = path.with_name('legacy.json')
            legacy.write_bytes(exported)
            self.assertEqual(state_store.load(legacy), snapshot)

    def test_export_rejects_changed_snapshot_revision_before_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            saved = state_store.save(path, {'channels': {}, 'settings': {}, 'recordings': {}})
            with sqlite3.connect(path.with_suffix('.sqlite3')) as db:
                db.execute('UPDATE revisions SET saved=?', (saved+1,))
            out = io.StringIO()
            with self.assertRaisesRegex(ValueError, 'revision changed'):
                state_store.write_snapshot_json(path, out, saved=saved)
            self.assertEqual(out.getvalue(), '')

    def test_large_snapshot_does_not_duplicate_all_serialized_payloads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            history = 'x' * (16 * 1024)
            snapshot = {'channels': {}, 'settings': {},
                        'recordings': {str(i): {'history': history, 'size': i} for i in range(128)}}
            state_store.save(path, snapshot)
            snapshot['recordings']['0']['size'] = 200
            tracemalloc.start()
            try:
                state_store.save(path, snapshot)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            # Measure Python's extra allocations during save, independent of
            # the existing in-memory library or SQLite's native page cache.
            self.assertLess(peak, len(history) * len(snapshot['recordings']) // 2)
            self.assertEqual(state_store.load(path), snapshot)

    def test_late_encoding_failure_rolls_back_streamed_changes_and_deletions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            original = {'channels': {}, 'settings': {},
                        'recordings': {'keep': {'size': 1}, 'remove': {'size': 2}}}
            state_store.save(path, original)
            changed = {'channels': {'new': {'name': 'channel'}}, 'settings': {},
                       'recordings': {'keep': {'size': 3}, 'add': {'size': 4}, 'bad': object()}}
            with self.assertRaises(TypeError):
                state_store.save(path, changed)
            self.assertEqual(state_store.load(path), original)

    def test_only_changed_added_and_removed_entities_are_written(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            snapshot = {'channels': {'c': {'name': 'channel'}}, 'settings': {},
                        'recordings': {str(i): {'size': i} for i in range(100)}}
            state_store.save(path, snapshot)
            # Measure entity mutations independently of the implementation.
            with sqlite3.connect(path.with_suffix('.sqlite3')) as db:
                db.executescript('''CREATE TABLE mutations(op TEXT);
                    CREATE TRIGGER record_insert AFTER INSERT ON entities
                      BEGIN INSERT INTO mutations VALUES ('insert'); END;
                    CREATE TRIGGER record_update AFTER UPDATE ON entities
                      BEGIN INSERT INTO mutations VALUES ('update'); END;
                    CREATE TRIGGER record_delete AFTER DELETE ON entities
                      BEGIN INSERT INTO mutations VALUES ('delete'); END;''')
            state_store.save(path, snapshot)
            with sqlite3.connect(path.with_suffix('.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT op FROM mutations').fetchall(), [])
            snapshot['recordings']['0']['size'] = 200
            del snapshot['recordings']['1']
            snapshot['recordings']['new'] = {'size': 500}
            state_store.save(path, snapshot)
            self.assertEqual(state_store.load(path), snapshot)
            with sqlite3.connect(path.with_suffix('.sqlite3')) as db:
                self.assertCountEqual(db.execute('SELECT op FROM mutations').fetchall(),
                                      [('insert',), ('update',), ('delete',)])

    def test_failed_event_append_rolls_back_entity_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            original = {'channels': {}, 'settings': {}, 'recordings': {'r': {'size': 1}}}
            state_store.save(path, original)
            changed = {'channels': {}, 'settings': {}, 'recordings': {'r': {'size': 2}}}
            with self.assertRaises(KeyError):
                state_store.save(path, changed, signer_append=('missing', None, []))
            self.assertEqual(state_store.load(path), original)
