import unittest

from scripts.audit_signer_licenses import audit


LOCK = b'''
version = 4
[[package]]
name = "ttl-live-api"
version = "0.1.0"
[[package]]
name = "ttl-live-proto"
version = "0.1.0"
[[package]]
name = "example"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
'''
TREE = '''ttl-live-api v0.1.0 (/src/crates/ttl-live-api)|MIT
ttl-live-proto v0.1.0 (/src/crates/ttl-live-proto)|
example v1.0.0|MIT OR Apache-2.0
example v1.0.0|MIT OR Apache-2.0 (*)
'''


class SignerLicenseInventoryTests(unittest.TestCase):
    def test_inventory_reports_schema_exception_without_approval(self):
        result = audit(LOCK, TREE)
        self.assertEqual(result['selected_packages'], 3)
        self.assertFalse(result['distribution_approved'])
        self.assertEqual(result['unknown_metadata'], [])
        schema = next(row for row in result['packages'] if row['name'] == 'ttl-live-proto')
        self.assertIn('Modified-AGPL', schema['license'])
        self.assertNotIn('/src', str(result))

    def test_unrecognized_license_needs_review(self):
        result = audit(LOCK, TREE.replace('MIT OR Apache-2.0', 'Unknown'))
        self.assertEqual(result['unknown_metadata'], ['example 1.0.0'])

    def test_source_and_missing_dependency_rejected(self):
        with self.assertRaises(ValueError):
            audit(LOCK.replace(b'registry+https://github.com/rust-lang/crates.io-index', b'git+https://example.invalid'), TREE)
        with self.assertRaises(ValueError):
            audit(LOCK, TREE.replace('example v1.0.0', 'example v2.0.0'))
        with self.assertRaises(ValueError):
            audit(LOCK, 'ttl-live-api v0.1.0|MIT')
