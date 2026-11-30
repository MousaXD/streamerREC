import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.snapshot_database import snapshot_database, verify_snapshot


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'state.sqlite3'
        self.target = self.root / 'snapshot.sqlite3'
        with sqlite3.connect(self.source) as db:
            db.executescript('CREATE TABLE entities(kind TEXT,id TEXT,payload TEXT); CREATE TABLE jobs(id TEXT,updated REAL,payload TEXT); CREATE TABLE revisions(id INTEGER,saved REAL);')
            db.execute('INSERT INTO revisions VALUES(1,1)')
            db.execute('INSERT INTO entities VALUES(?,?,?)', ('channels','c','{}'))
            db.execute('INSERT INTO entities VALUES(?,?,?)', ('recordings','a',json.dumps({'status':'completed','backup':{'md5':'fixture'}})))
            db.execute('INSERT INTO entities VALUES(?,?,?)', ('recordings','b',json.dumps({'status':'recording'})))

    def test_consistent_private_copy(self):
        before = self.source.read_bytes()
        summary = snapshot_database(self.source, self.target)
        self.assertEqual(summary, {'integrity':'ok','channels':1,'recordings':2,'active':1,'backup_receipts':1,'jobs':0})
        self.assertEqual(verify_snapshot(self.target), summary)
        self.assertEqual(self.source.read_bytes(), before)
        if os.name != 'nt':
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)

    def test_existing_destination_and_race_are_never_overwritten(self):
        self.target.write_bytes(b'prior snapshot')
        with self.assertRaises(FileExistsError):
            snapshot_database(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b'prior snapshot')
        self.target.unlink()
        real_link = os.link
        def race(src, dst):
            Path(dst).write_bytes(b'racing snapshot')
            return real_link(src, dst)
        with patch('scripts.snapshot_database.os.link', side_effect=race), self.assertRaises(FileExistsError):
            snapshot_database(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b'racing snapshot')
        self.assertFalse(list(self.root.glob('.snapshot-*')))

    def test_invalid_schema_is_not_published(self):
        with sqlite3.connect(self.source) as db:
            db.execute('DROP TABLE jobs')
        with self.assertRaises((sqlite3.Error, ValueError)):
            snapshot_database(self.source, self.target)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob('.snapshot-*')))

    def test_invalid_entity_or_job_payload_is_not_published(self):
        with sqlite3.connect(self.source) as db:
            db.execute('INSERT INTO entities VALUES(?,?,?)', ('settings','x','not-json'))
        with self.assertRaises(ValueError):
            snapshot_database(self.source, self.target)
        self.assertFalse(self.target.exists())
        with sqlite3.connect(self.source) as db:
            db.execute("DELETE FROM entities WHERE kind='settings'")
            db.execute('INSERT INTO jobs VALUES(?,?,?)', ('bad',1,'[]'))
        with self.assertRaises(ValueError):
            snapshot_database(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_unknown_entity_and_incomplete_active_job_are_not_published(self):
        with sqlite3.connect(self.source) as db:
            db.execute('INSERT INTO entities VALUES(?,?,?)', ('unknown','x','{}'))
        with self.assertRaises(ValueError):
            snapshot_database(self.source, self.target)
        with sqlite3.connect(self.source) as db:
            db.execute("DELETE FROM entities WHERE kind='unknown'")
            db.execute('INSERT INTO jobs VALUES(?,?,?)', ('pending',1,'{"state":"paused"}'))
        with self.assertRaises(ValueError):
            snapshot_database(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_symlink_source_and_destination_are_rejected(self):
        if os.name == 'nt':
            self.skipTest('Symlink creation may require privileges on Windows')
        symlink = self.root / 'link.sqlite3'
        symlink.symlink_to(self.source)
        with self.assertRaises(ValueError):
            snapshot_database(symlink, self.target)
        self.target.symlink_to(self.root / 'absent.sqlite3')
        with self.assertRaises(FileExistsError):
            snapshot_database(self.source, self.target)
        self.assertTrue(self.target.is_symlink())
