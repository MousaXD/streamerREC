"""Offline acceptance tests for exact-image and package advisory evidence."""
import json
import unittest
from unittest.mock import patch

from scripts import audit_runtime_inventory as audit


class RuntimeInventoryTests(unittest.TestCase):
    def test_dpkg_source_versions_deduplicate_binary_packages(self):
        rows = ('ii \tlibssl3t64:amd64\t3.5.10-1+b1\topenssl\t3.5.10-1\n'
                'ii \topenssl\t3.5.10-1\topenssl\t3.5.10-1\n'
                'rc \told\t1\told\t1\n')
        binaries, queries = audit.debian_inventory('ID=debian\nVERSION_ID="13"\n', rows)
        self.assertEqual(len(binaries), 2)
        self.assertEqual(queries, {('Debian:13', 'openssl', '3.5.10-1')})
        with self.assertRaises(ValueError):
            audit.debian_inventory('ID=other\nVERSION_ID=13\n', rows)

    def test_python_inventory_verifies_lock_and_includes_extra_installed_packages(self):
        installed = json.dumps([['Fast_API', '1.0'], ['pip', '2.0']])
        self.assertEqual(audit.python_inventory(installed, 'fast-api==1.0 \\\n'),
                         {('PyPI', 'fast-api', '1.0'), ('PyPI', 'pip', '2.0')})
        for lock in ('fast-api==2.0', 'missing==1.0', ''):
            with self.subTest(lock=lock), self.assertRaises(ValueError):
                audit.python_inventory(installed, lock)

    def test_partial_advisory_response_is_not_reported_as_complete(self):
        queries = [('PyPI', f'fixture-{i:02}', '1') for i in range(51)]
        responses = iter([{'results': [{'vulns': [{'id': 'FIXTURE-1'}]}] + [{}] * 49},
                          {'results': []}])
        report = audit.osv_query(queries, fetch=lambda _: next(responses))
        self.assertEqual((report['checked'], report['total'], report['complete']), (50, 51, False))
        self.assertEqual(report['matches'][0]['advisories'], ['FIXTURE-1'])
        for response in ({'results': [{'vulns': [{'id': 'bad\nlog'}]}]}, {'results': [None]}):
            self.assertFalse(audit.osv_query(queries[:1], fetch=lambda _: response)['complete'])
        complete = audit.osv_query(queries[:1], fetch=lambda _: {'results': [{}]})
        self.assertTrue(complete['complete']); self.assertEqual(complete['matches'], [])

    def test_image_identity_and_digest_checks_fail_closed(self):
        identity = 'sha256:' + '1' * 64
        with patch.object(audit, 'command', return_value=identity + '\n') as command:
            self.assertEqual(audit.immutable_id(identity), identity)
            with self.assertRaises(ValueError): audit.immutable_id('streamrec:latest')
            command.assert_called_once()
        with patch.object(audit, 'command', return_value='sha256:' + '2' * 64):
            with self.assertRaises(ValueError): audit.immutable_id(identity)
        with patch.object(audit, 'in_image', return_value='a' * 64 + '  /app/main.py\n'):
            self.assertEqual(audit.digest_files(identity, ['/app/main.py']), {'/app/main.py': 'a' * 64})
            with self.assertRaises(ValueError): audit.digest_files(identity, ['/app/main.py', '/app/index.html'])

    def test_rust_inventory_only_registry_packages(self):
        lock = '''[[package]]
name = "fixture"
version = "0.1.0"
[[package]]
name = "serde_json"
version = "1.0.157"
source = "registry+https://github.com/rust-lang/crates.io-index"
'''
        self.assertEqual(audit.rust_inventory(lock), {('crates.io', 'serde_json', '1.0.157')})
