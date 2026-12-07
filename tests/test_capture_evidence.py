import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from capture_evidence import EVIDENCE_NAME, write_open_evidence, read_open_evidence, remove_open_evidence, retire_published_capture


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

    def test_windows_stat_creation_and_change_time_are_not_interchangeable(self):
        from capture_evidence import _signature
        common = dict(st_dev=3, st_ino=10, st_mode=0o100666, st_uid=0,
                      st_nlink=1, st_size=128, st_mtime_ns=300, st_birthtime_ns=100)
        path_info = SimpleNamespace(**common, st_ctime_ns=100)
        descriptor_info = SimpleNamespace(**common, st_ctime_ns=200)
        with patch('capture_evidence._WINDOWS_STAT', True):
            self.assertEqual(_signature(path_info), _signature(descriptor_info))
            for field in ('st_ino', 'st_size', 'st_mtime_ns', 'st_birthtime_ns', 'st_nlink'):
                changed = SimpleNamespace(**vars(descriptor_info))
                setattr(changed, field, getattr(changed, field) + 1)
                self.assertNotEqual(_signature(path_info), _signature(changed))
        with patch('capture_evidence._WINDOWS_STAT', False):
            self.assertNotEqual(_signature(path_info), _signature(descriptor_info))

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

    def test_sidecar_changed_after_parse_is_not_accepted(self):
        self.create()
        loads=json.loads
        def mutate(*args,**kwargs):
            result=loads(*args,**kwargs)
            self.sidecar.write_bytes(b'changed evidence')
            return result
        with patch('capture_evidence.json.loads',side_effect=mutate):
            self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace))

    def test_more_than_two_media_links_rejected(self):
        self.create()
        os.link(self.output,self.root/'one.ts')
        os.link(self.output,self.root/'two.ts')
        self.assertIsNone(read_open_evidence(self.output,self.nonce,self.workspace,allow_links=True))

    def publication_fixture(self):
        workspace=self.root/'.capture-fixture'
        workspace.mkdir(mode=0o700)
        source=workspace/'fixture.ts'
        with source.open('xb',buffering=0) as stream:
            write_open_evidence(source,stream.fileno(),self.nonce)
            stream.write(b'fixture media')
        target=self.root/source.name
        os.link(source,target)
        info=source.stat()
        directory=workspace.stat()
        return source,target,[info.st_dev,info.st_ino],[directory.st_dev,directory.st_ino]

    def test_retirement_preserves_evidence_when_public_link_missing(self):
        source,target,identity,workspace=self.publication_fixture()
        target.unlink()
        self.assertFalse(retire_published_capture(source,target,identity,workspace,evidence_nonce=self.nonce))
        self.assertEqual(read_open_evidence(source,self.nonce,workspace),identity)
        self.assertEqual(source.read_bytes(),b'fixture media')

    def test_retirement_preserves_evidence_when_source_unlink_fails(self):
        source,target,identity,workspace=self.publication_fixture()
        with patch('capture_evidence.os.unlink',side_effect=OSError('fixture unlink failure')):
            self.assertFalse(retire_published_capture(source,target,identity,workspace,evidence_nonce=self.nonce))
        self.assertEqual(read_open_evidence(source,self.nonce,workspace,allow_links=True),identity)
        self.assertTrue(source.samefile(target))

    def test_retirement_unlinks_verified_source_before_sidecar(self):
        source,target,identity,workspace=self.publication_fixture()
        self.assertTrue(retire_published_capture(source,target,identity,workspace,evidence_nonce=self.nonce))
        self.assertFalse(source.exists())
        self.assertFalse((source.parent/EVIDENCE_NAME).exists())
        self.assertEqual(target.read_bytes(),b'fixture media')

    @unittest.skipIf(os.name=='nt','Directory fsync is POSIX-only')
    def test_retirement_sync_failure_retains_evidence(self):
        source,target,identity,workspace=self.publication_fixture()
        with patch('capture_evidence.os.fsync',side_effect=OSError('fixture sync failure')):
            self.assertFalse(retire_published_capture(source,target,identity,workspace,evidence_nonce=self.nonce))
        self.assertTrue((source.parent/EVIDENCE_NAME).exists())
        self.assertEqual(target.read_bytes(),b'fixture media')
