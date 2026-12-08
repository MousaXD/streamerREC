"""Build-time policy rejects unreviewed inputs; never modifies installed packages."""
import base64
import csv
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import curl_content_policy as policy


class CurlPolicyTests(unittest.TestCase):
    def test_unknown_source_and_already_patched_source_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Unexpected curl-cffi source'):
            policy.transform(b'not the reviewed wheel source')

    def test_record_and_source_are_both_bound_before_writing(self):
        class Distribution:
            version = '0.17.0'
            files = [policy.MODULE, 'curl_cffi-0.17.0.dist-info/RECORD']
            def locate_file(self, name):
                return root / name

        def record_hash(raw):
            return 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = Distribution()
            source, record = map(dist.locate_file, dist.files)
            source.parent.mkdir(parents=True); record.parent.mkdir()
            raw = b'original fixture'; transformed = b'transformed fixture'
            source.write_bytes(raw)
            for recorded in ('wrong', record_hash(raw)):
                with record.open('w', newline='') as stream:
                    csv.writer(stream).writerow([policy.MODULE, recorded, str(len(raw))])
                with patch.object(policy, 'transform', return_value=transformed):
                    if recorded == 'wrong':
                        with self.assertRaisesRegex(ValueError, 'RECORD'):
                            policy.apply_to_distribution(dist)
                        self.assertEqual(source.read_bytes(), raw)
                    else:
                        cache=source.parent/'__pycache__';cache.mkdir()
                        bytecode=cache/'utils.cpython-312.pyc';bytecode.write_bytes(b'fixture')
                        with self.assertRaisesRegex(ValueError, 'compiled'):
                            policy.apply_to_distribution(dist)
                        self.assertEqual(source.read_bytes(), raw)
                        bytecode.unlink()
                        self.assertEqual(policy.apply_to_distribution(dist), source)
                        self.assertEqual(source.read_bytes(), transformed)
                        with record.open(newline='') as stream:
                            self.assertEqual(list(csv.reader(stream)), [[policy.MODULE, record_hash(transformed), str(len(transformed))]])


if __name__ == '__main__':
    unittest.main()
