import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from capture_evidence import EVIDENCE_NAME, write_open_evidence, read_open_evidence, remove_open_evidence


class CaptureEvidenceTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.output = self.root/'fixture.ts'
        self.sidecar = self.root/EVIDENCE_NAME
        self.nonce = 'a'*32
        info = self.root.stat()
        self.workspace = [info.st_dev,info.st_ino]

    def create(self):
        with self.output.open('xb',buffering=0) as f:
            write_open_evidence(self.output,f.fileno(),self.nonce)
            identity = read_open_evidence(self.output,self.nonce,self.workspace)
            self.assertEqual(identity,[os.fstat(f.fileno()).st_dev,os.fstat(f.fileno()).st_ino])
            f.write(b'fixture media')
        return identity

    def test_durable_evidence_matches_empty_then_growing_media(self):
        identity = self.create()
        self.assertEqual(read_open_evidence(self.output,self.nonce,self.workspace),identity)
        if os.name != 'nt': self.assertEqual(self.sidecar.stat().st_mode & 0o777,0o600)
        self.assertIsNone(read_open_evidence(self.output,'b'*32,self.workspace))
        self.assertIsNone(read_open_evidence(self.output,self.nonce,[0,0]))

    def test_existing_evidence_never_overwritten(self):
        self.sidecar.write_bytes(b'unrelated evidence')
        with self.output.open('xb',buffering=0) as f:
            with self.assertRaises(FileExistsError): write_open_evidence(self.output,f.fileno(),self.nonce)
        self.assertEqual(self.sidecar.read_bytes(),b'unrelated evidence')
        self.assertEqual(self.output.stat().st_size,0)

    def test_replaced_media_and_invalid_evidence_fail_closed(self):
        self.create()
        original = self.sidecar.read_bytes()
        self.sidecar.write_bytes(b'{' + b'x'*4096)
        self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace))
        self.sidecar.write_bytes(original)
        self.output.rename(self.root/'original.ts')
        self.output.write_bytes(b'other file')
        self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace))
        self.assertFalse(remove_open_evidence(self.output,self.nonce,self.workspace))
        self.assertTrue(self.sidecar.exists())

    def test_verified_evidence_removal_after_publication(self):
        identity = self.create()
        target = self.root/'published.ts'
        os.link(self.output,target)
        self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace))
        self.assertEqual(read_open_evidence(self.output,self.nonce,self.workspace,allow_links=True),identity)
        self.assertTrue(remove_open_evidence(self.output,self.nonce,self.workspace,media_identity=identity))
        self.assertEqual(target.read_bytes(),b'fixture media')
        self.assertFalse(self.sidecar.exists())

    def test_duplicate_keys_and_boolean_identity_rejected(self):
        self.create()
        original=self.sidecar.read_text()
        self.sidecar.write_text(original[:-1]+',"version":1}')
        self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace))
        value=json.loads(original); value['version']=True
        self.sidecar.write_text(json.dumps(value))
        self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace))

    def test_sync_failure_never_reports_success(self):
        with self.output.open('xb',buffering=0) as f, patch('capture_evidence.os.fsync',side_effect=OSError('fixture failure')):
            with self.assertRaises(OSError):write_open_evidence(self.output,f.fileno(),self.nonce)
        self.assertFalse(self.sidecar.exists())
