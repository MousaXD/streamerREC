"""Synthetic evidence comparison only; no cloud or filesystem mount access."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import shutil
import subprocess
import unittest

from scripts import check_encrypted_upload_evidence as evidence


class EncryptedUploadEvidenceTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.receipt = root / 'receipt.json'
        self.manifest = root / 'manifest.json'
        self.observation = root / 'observation.json'
        receipt_digest = self.write(self.receipt, {'media': 'fixture.mp4', 'md5': 'a' * 32, 'bytes': 10,
                    'metadata': 'fixture.json', 'metadata_md5': 'b' * 32, 'metadata_bytes': 20})
        def folder(name, parents):
            return {'id': name, 'name': name, 'mimeType': evidence.FOLDER, 'parents': parents, 'trashed': False, 'role': 'folder'}
        def blob(name, role, checksum):
            return {'id': name, 'name': name + '.c9r', 'mimeType': 'application/octet-stream', 'parents': ['nested'],
                    'trashed': False, 'role': role, 'headRevisionId': 'rev1', 'size': '50', 'sha256Checksum': checksum * 64}
        self.plan = {'schema': 1, 'receipt_sha256': receipt_digest, 'root_id': 'vault', 'completed_at': 1000,
                     'complete_object_set': True, 'objects': [folder('vault', []), folder('nested', ['vault']),
                         blob('video', 'media', 'a'), blob('sidecar', 'metadata', 'b'), blob('dirid', 'ancillary', 'c')]}
        self.seen = {'schema': 1, 'observed_at': 1010, 'files': [{k: v for k, v in row.items() if k != 'role'} for row in self.plan['objects']]}

    @staticmethod
    def write(path, data):
        raw = json.dumps(data).encode()
        path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def check(self, plan=None, seen=None, **overrides):
        plan = self.plan if plan is None else plan
        seen = copy.deepcopy(self.seen if seen is None else seen)
        manifest_digest = self.write(self.manifest, plan)
        seen['manifest_sha256'] = manifest_digest
        observed_digest = self.write(self.observation, seen)
        args = {'manifest_digest': manifest_digest, 'observation_digest': observed_digest, 'now': 1020, **overrides}
        return evidence.compare(self.receipt, self.manifest, self.observation, **args)

    def test_exact_metadata_match_never_authorizes_deletion(self):
        self.assertEqual(self.check(), {'comparison': 'matched_supplied_evidence', 'objects': 5,
                         'cloud_durability': 'unknown', 'deletion_authorized': False})

    def test_missing_or_changed_ciphertext_metadata(self):
        for fault in ('missing', 'duplicate', 'checksum', 'revision', 'size', 'trashed', 'parent', 'name', 'no_checksum'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                seen = copy.deepcopy(self.seen)
                row = seen['files'][2]
                if fault == 'missing': seen['files'].pop()
                elif fault == 'duplicate': seen['files'].append(row)
                elif fault == 'checksum': row['sha256Checksum'] = 'd' * 64
                elif fault == 'revision': row['headRevisionId'] = 'rev2'
                elif fault == 'size': row['size'] = '51'
                elif fault == 'trashed': row['trashed'] = True
                elif fault == 'parent': row['parents'] = ['vault']
                elif fault == 'name': row['name'] = 'different.c9r'
                else: row.pop('sha256Checksum')
                self.check(seen=seen)

    def test_exact_receipt_and_independently_supplied_digest(self):
        for digest in ('manifest_digest', 'observation_digest'):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                self.check(**{digest: '0' * 64})
        self.receipt.write_bytes(self.receipt.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            self.check()

    def test_stale_future_or_precompletion_observation_rejected(self):
        for observed_at in (999, 1021, 1000):
            with self.subTest(observed_at=observed_at), self.assertRaises(ValueError):
                self.check(seen={**self.seen, 'observed_at': observed_at}, max_age=15)

    def test_incomplete_manifest_and_broken_ancestry(self):
        for fault in ('not_complete', 'no_metadata', 'cycle', 'nonfolder_parent'):
            plan = copy.deepcopy(self.plan)
            if fault == 'not_complete': plan['complete_object_set'] = False
            elif fault == 'no_metadata': plan['objects'][3]['role'] = 'ancillary'
            elif fault == 'cycle': plan['objects'][1]['parents'] = ['nested']
            else: plan['objects'][4]['parents'] = ['video']
            seen = {**self.seen, 'files': [{k: v for k, v in row.items() if k != 'role'} for row in plan['objects']]}
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.check(plan=plan, seen=seen)

    @unittest.skipUnless(shutil.which('openssl'), 'OpenSSL CLI needed for independent signature fixture')
    def test_two_pinned_ed25519_producers_and_fresh_challenge(self):
        challenge = '7' * 64
        self.check()
        root = self.receipt.parent
        args = {'challenge': challenge, 'now': 1020}
        for role, path in (('manifest', self.manifest), ('observation', self.observation)):
            private = root / (role + '.pem')
            public = root / (role + '.der')
            signature = root / (role + '.sig')
            message = root / (role + '.message')
            def openssl(*values):
                subprocess.run(['openssl', *map(str, values)], check=True, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            openssl('genpkey', '-algorithm', 'ED25519', '-out', private)
            openssl('pkey', '-in', private, '-pubout', '-outform', 'DER', '-out', public)
            # Independent fixture encoding: do not call signature_message().
            message.write_bytes(b'StreamRec encrypted upload evidence v1\0' + role.encode() + b'\0'
                                + bytes.fromhex(challenge) + hashlib.sha256(path.read_bytes()).digest())
            openssl('pkeyutl', '-sign', '-inkey', private, '-rawin', '-in', message, '-out', signature)
            args.update({role + '_key': public, role + '_fingerprint': hashlib.sha256(public.read_bytes()).hexdigest(),
                         role + '_signature': signature})
        def verify(**overrides):
            return evidence.compare_authenticated(self.receipt, self.manifest, self.observation, **{**args, **overrides})
        self.assertEqual(verify(), {'comparison': 'matched_authenticated_statements', 'objects': 5,
                                   'cloud_durability': 'unknown', 'deletion_authorized': False})
        for overrides in ({'challenge': '8' * 64}, {'manifest_fingerprint': '0' * 64},
                          {'manifest_signature': args['observation_signature']},
                          {'observation_key': args['manifest_key'], 'observation_fingerprint': args['manifest_fingerprint']},
                          {'now': 2000}):
            with self.subTest(overrides=tuple(overrides)), self.assertRaises(ValueError):
                verify(**overrides)
        original = self.observation.read_bytes()
        self.observation.write_bytes(original + b' ')
        with self.assertRaises(ValueError):
            verify()
        self.observation.write_bytes(original)
        self.receipt.write_bytes(self.receipt.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            verify()

    def test_bounded_regular_file_reader(self):
        root = self.receipt.parent
        target = root / 'oversized'
        target.write_bytes(b'x' * 65)
        with self.assertRaises(ValueError):
            evidence.read_bytes(target, 64)
        if hasattr(target, 'symlink_to'):
            link = root / 'link'
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                return
            with self.assertRaises(ValueError):
                evidence.read_bytes(link, 128)
