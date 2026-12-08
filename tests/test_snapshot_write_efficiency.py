"""A full logical snapshot must not rewrite unchanged historical rows."""
import sqlite3
import io
import json
import tempfile
import tracemalloc
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import state_store


class SnapshotWriteEfficiencyTests(unittest.TestCase):
    def test_journal_page_cannot_substitute_later_rows_for_missing_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            data = {'channels': {}, 'settings': {}, 'recordings': {'r': {
                'viewer_room_id': '123', 'media_started_at': 1000,
                'signer_event_journal_revision': 'r1', 'signer_event_journal_count': 3}}}
            rows = [{'event_key': str(i)*64, 'seconds': i, 'metric': 'likes',
                     'count': 1, 'room_id': '123'} for i in range(3)]
            state_store.save(path, data, signer_append=('r', None, rows))
            page = lambda offset, limit: state_store.signer_event_page(
                path, 'r', '123', 1000, 'r1', 3, offset, limit)
            self.assertEqual([r['seconds'] for r in page(0, 2)], [0, 1])
            self.assertEqual(page(3, 1), [])
            self.assertEqual(page(10**30, 1), [])
            with state_store.connect(path) as db:
                db.execute("DELETE FROM signer_events WHERE recording_id='r' AND seq=1")
            with self.assertRaisesRegex(ValueError, 'journal incomplete'):
                page(0, 2)
            with state_store.connect(path) as db:
                db.execute("UPDATE signer_events SET seq=3 WHERE recording_id='r' AND seq=2")
            data['recordings']['r'].update(signer_event_journal_revision='r2', signer_event_journal_count=4)
            with self.assertRaises(ValueError):
                state_store.save(path, data, signer_append=('r', 'r1', [
                    {'event_key':'3'*64,'seconds':3,'metric':'likes','count':1,'room_id':'123'}]))
            self.assertEqual(state_store.load(path)['recordings']['r']['signer_event_journal_revision'], 'r1')

    def test_snapshot_identity_changes_even_if_wall_clock_stalls_or_reverses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            snapshot = {'channels': {}, 'settings': {}, 'recordings': {'r': {'position': 1}}}
            with patch('state_store.time.time', return_value=1000):
                first = state_store.save(path, snapshot)
                snapshot['recordings']['r']['position'] = 2
                second = state_store.save(path, snapshot)
            with patch('state_store.time.time', return_value=900):
                snapshot['recordings']['r']['position'] = 3
                third = state_store.save(path, snapshot)
            self.assertLess(first, second)
            self.assertLess(second, third)
            for stale in (first, second):
                out = io.StringIO()
                with self.assertRaisesRegex(ValueError, 'revision changed'):
                    state_store.write_snapshot_json(path, out, saved=stale)
                self.assertEqual(out.getvalue(), '')
            out = io.StringIO()
            state_store.write_snapshot_json(path, out, saved=third)
            self.assertEqual(json.loads(out.getvalue()), snapshot)

    def test_slow_export_keeps_consistent_read_snapshot_during_competing_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            before = {'channels': {}, 'settings': {'generation': 1},
                      'recordings': {str(i): {'position': 1} for i in range(64)}}
            after = {'channels': {}, 'settings': {'generation': 2},
                     'recordings': {str(i): {'position': 2} for i in range(64)}}
            saved = state_store.save(path, before)
            reading, resume, writer_started, writer_finished = (threading.Event() for _ in range(4))
            errors = []

            class SlowOutput(io.StringIO):
                def write(self, value):
                    if not reading.is_set():
                        reading.set()
                        if not resume.wait(3):
                            raise TimeoutError('fixture read gate')
                    return super().write(value)

            output = SlowOutput()
            def export():
                try:
                    state_store.write_snapshot_json(path, output, saved=saved)
                except BaseException as exc:
                    errors.append(exc)
            def write():
                try:
                    # Hold a real competing SQLite transaction; signal once
                    # changes are staged but before commit, which must wait
                    # for the compatibility export's consistent read lock.
                    with state_store.connect(path) as db:
                        db.execute('BEGIN IMMEDIATE')
                        state_store._save_snapshot(db, after)
                        writer_started.set()
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    writer_finished.set()
            reader = threading.Thread(target=export)
            writer = threading.Thread(target=write)
            reader.start()
            try:
                self.assertTrue(reading.wait(2))
                writer.start()
                self.assertTrue(writer_started.wait(2))
                self.assertFalse(writer_finished.wait(.05))
            finally:
                resume.set()
                reader.join(5)
                if writer.ident is not None:
                    writer.join(5)
            self.assertFalse(reader.is_alive())
            self.assertFalse(writer.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(json.loads(output.getvalue()), before)
            self.assertEqual(state_store.load(path), after)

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

    def test_unicode_export_cache_handles_eviction_large_runs_and_ascii_escapes(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'state.json'
            labels=[chr(0x400+i)+'😀' for i in range(600)]
            snapshot={'channels':{},'settings':{'labels':labels},'recordings':{
                str(i):{'name':'مرحبا 😀 日本語','text':label+'\x7f\\u1234\n"'+('日'*200)}
                for i,label in enumerate(labels)}}
            saved=state_store.save(path,snapshot)
            out=io.StringIO();state_store.write_snapshot_json(path,out,saved=saved)
            self.assertTrue(out.getvalue().isascii())
            self.assertEqual(json.loads(out.getvalue()),snapshot)
            self.assertEqual(state_store.load(path),snapshot)

    def test_cached_recording_payloads_follow_exact_committed_content(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'state.json'
            data={'channels':{},'settings':{},'recordings':{'r':{'events':['日 😀']*100,'position':1}}}
            saved=state_store.save(path,data)
            with patch.object(state_store,'_export_cache',state_store.OrderedDict()),patch.object(state_store,'_export_cache_bytes',0):
                first=io.StringIO();state_store.write_snapshot_json(path,first,saved=saved)
                self.assertEqual(len(state_store._export_cache),1)
                with patch.object(state_store.re,'sub',side_effect=AssertionError('unexpected second escape')):
                    second=io.StringIO();state_store.write_snapshot_json(path,second,saved=saved)
                self.assertEqual(first.getvalue(),second.getvalue())
                data['recordings']['r']['events'][0]='مرحبا'
                data['recordings']['r']['position']=True
                saved=state_store.save(path,data)
                out=io.StringIO();state_store.write_snapshot_json(path,out,saved=saved)
                self.assertEqual(json.loads(out.getvalue()),data)
                self.assertIs(json.loads(out.getvalue())['recordings']['r']['position'],True)
                with patch.object(state_store,'_EXPORT_CACHE_LIMIT',1000),patch.object(state_store,'_EXPORT_CACHE_ENTRIES',2):
                    for i in range(10):
                        value='"日本語'+str(i)+'"'
                        self.assertEqual(state_store._escape_recording_payload(value,lambda m:json.dumps(m.group())[1:-1]),json.dumps(json.loads(value)))
                    self.assertLessEqual(state_store._export_cache_bytes,1000)
                    self.assertLessEqual(len(state_store._export_cache),2)
                before=state_store._export_cache_bytes
                state_store._escape_recording_payload('日'*40000,lambda m:json.dumps(m.group())[1:-1])
                self.assertEqual(state_store._export_cache_bytes,before)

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
                db.execute('CREATE TABLE mutations(op TEXT)')
            connect=sqlite3.connect
            def instrumented_connect(*args,**kwargs):
                db=connect(*args,**kwargs)
                # TEMP triggers are installed only by this fixture on the
                # actual writer connection, leaving the persistent schema clean.
                db.executescript('''CREATE TEMP TRIGGER record_insert AFTER INSERT ON main.entities
                      BEGIN INSERT INTO mutations VALUES ('insert'); END;
                    CREATE TEMP TRIGGER record_update AFTER UPDATE ON main.entities
                      BEGIN INSERT INTO mutations VALUES ('update'); END;
                    CREATE TEMP TRIGGER record_delete AFTER DELETE ON main.entities
                      BEGIN INSERT INTO mutations VALUES ('delete'); END;''')
                return db
            with patch.object(state_store.sqlite3,'connect',side_effect=instrumented_connect):
                state_store.save(path, snapshot)
            with sqlite3.connect(path.with_suffix('.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT op FROM mutations').fetchall(), [])
            snapshot['recordings']['0']['size'] = 200
            del snapshot['recordings']['1']
            snapshot['recordings']['new'] = {'size': 500}
            with patch.object(state_store.sqlite3,'connect',side_effect=instrumented_connect):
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
