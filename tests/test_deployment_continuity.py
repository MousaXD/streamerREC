import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.verify_continuity import compare


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.old=self.root/'old.sqlite3'
        self.new=self.root/'new.sqlite3'
        self.receipt={'destination':'fixture','media':'fixture.mp4','md5':'digest','bytes':100,'metadata':'fixture.json','metadata_md5':'sidecar','metadata_bytes':20}

    def write(self,path,channels,records):
        with sqlite3.connect(path) as db:
            db.executescript('CREATE TABLE entities(kind TEXT,id TEXT,payload TEXT); CREATE TABLE jobs(id TEXT,updated REAL,payload TEXT); CREATE TABLE revisions(id INTEGER,saved REAL); INSERT INTO revisions VALUES(1,1);')
            db.executemany('INSERT INTO entities VALUES(?,?,?)',[('channels',k,'{}') for k in channels]+[('recordings',k,json.dumps(v)) for k,v in records.items()])

    def test_identity_preserved_despite_new_record_and_receipt_timestamp(self):
        self.write(self.old,['fixture'],{'a':{'backup':self.receipt}})
        self.write(self.new,['fixture','new'],{'a':{'backup':{**self.receipt,'verified_at':42}},'b':{}})
        report=compare(self.old,self.new)
        self.assertTrue(report['identity_continuity_ok'])
        self.assertFalse(report['remote_integrity_verified'])
        self.assertEqual(report['after']['recordings'],2)

    def test_equal_counts_do_not_hide_missing_identity_or_changed_receipt(self):
        self.write(self.old,['fixture'],{'a':{'backup':self.receipt},'b':{}})
        self.write(self.new,['different'],{'a':{'backup':{**self.receipt,'metadata_md5':'changed'}},'c':{}})
        report=compare(self.old,self.new)
        self.assertFalse(report['identity_continuity_ok'])
        self.assertEqual((report['missing_channels'],report['missing_recordings'],report['missing_or_changed_receipts']),(1,1,1))

    def test_secondary_receipt_not_silently_lost(self):
        self.write(self.old,[],{'a':{'backup':self.receipt,'backup_copies':[{**self.receipt,'destination':'secondary'}]}})
        self.write(self.new,[],{'a':{'backup':self.receipt}})
        self.assertEqual(compare(self.old,self.new)['missing_or_changed_receipts'],1)
