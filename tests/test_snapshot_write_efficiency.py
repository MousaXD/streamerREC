"""A full logical snapshot must not rewrite unchanged historical rows."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import state_store


class SnapshotWriteEfficiencyTests(unittest.TestCase):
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
