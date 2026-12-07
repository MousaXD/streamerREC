import json
from pathlib import Path
import tempfile
import unittest

from signer.scripts import collect_registry_notices as notices


class RegistryNoticeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root/'registry'/'index.crates.io-1234'
        self.cache.mkdir(parents=True)
        self.out = self.root/'out'

    def package(self, name, version='1.0.0', files=None, revision=None):
        root = self.cache/f'{name}-{version}'
        root.mkdir()
        (root/'Cargo.toml').write_text(f'[package]\nname="{name}"\nversion="{version}"\nlicense="MIT"\n')
        if revision:
            (root/'.cargo_vcs_info.json').write_text(json.dumps({'git':{'sha1':revision}}))
        for relative, content in (files or {}).items():
            path = root/relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        return root

    def collect(self, packages, normal=None):
        lock = '[[package]]\nname="ttl-live-api"\nversion="0.1.0"\n'
        for name, version in packages:
            lock += f'[[package]]\nname="{name}"\nversion="{version}"\nsource="{notices.REGISTRY}"\nchecksum="{"a"*64}"\n'
        def graph(rows):
            return 'ttl-live-api v0.1.0 (/src)|MIT\n' + ''.join(f'{n} v{v}|MIT\n' for n,v in rows)
        return notices.collect(lock.encode(), graph(packages), graph(packages if normal is None else normal),
                               self.cache.parent, self.out, 'x86_64-unknown-linux-gnu')

    def test_only_selected_notice_texts_preserve_nested_paths(self):
        self.package('native', files={'LICENSE':'MIT fixture', 'vendored/LICENSE':'native fixture', 'vendored/NOTICE.md':'notice fixture', 'src/private.rs':'synthetic non-notice'})
        self.package('unselected', files={'LICENSE':'not selected'})
        result = self.collect([('native','1.0.0')])
        self.assertEqual(result['notice_files'], 3)
        self.assertFalse(result['distribution_approved'])
        self.assertEqual(result['packages'][0]['files'][1]['sha256'], notices.sha(b'native fixture'))
        self.assertFalse((self.out/'unselected-1.0.0').exists())
        self.assertFalse((self.out/'native-1.0.0/src').exists())
        self.assertEqual((self.out/'native-1.0.0/vendored/NOTICE.md').read_text(), 'notice fixture')

    def test_unknown_root_gap_fails_even_with_nested_license(self):
        self.package('unknown', files={'vendored/LICENSE':'not a crate-root license'})
        with self.assertRaisesRegex(ValueError, 'Unreviewed missing'):
            self.collect([('unknown','1.0.0')])

    def test_build_only_protoc_gap_is_explicit(self):
        self.package('protoc-bin-vendored', '3.3.0')
        result = self.collect([('protoc-bin-vendored','3.3.0')], normal=[])
        self.assertEqual(result['notice_gaps'], ['protoc-bin-vendored-3.3.0'])
        self.assertEqual(result['notice_files'], 0)
        self.assertFalse(result['packages'][0]['normal_edge_graph'])

    def test_quickjs_shared_notice_requires_same_commit(self):
        self.package('rquickjs', '0.14.0', files={'LICENSE':'shared project text'}, revision='a'*40)
        self.package('rquickjs-core', '0.14.0', revision='a'*40)
        result = self.collect([('rquickjs','0.14.0'), ('rquickjs-core','0.14.0')])
        self.assertEqual(result['notice_gaps'], ['rquickjs-core-0.14.0'])
        self.assertIn('same upstream commit', result['packages'][1]['notice_gap'])

    def test_quickjs_new_exact_version_retains_provenance_gate(self):
        self.package('rquickjs','0.15.0',files={'LICENSE':'shared project text'},revision='a'*40)
        self.package('rquickjs-core','0.15.0',revision='a'*40)
        self.package('rquickjs-sys','0.15.0',files={'quickjs/LICENSE':'native notice'},revision='b'*40)
        with self.assertRaisesRegex(ValueError,'provenance mismatch'):
            self.collect([('rquickjs','0.15.0'),('rquickjs-core','0.15.0'),('rquickjs-sys','0.15.0')])

    def test_quickjs_new_notice_preserves_native_license(self):
        self.package('rquickjs','0.15.0',files={'LICENSE':'shared project text'},revision='a'*40)
        self.package('rquickjs-core','0.15.0',revision='a'*40)
        self.package('rquickjs-sys','0.15.0',files={'quickjs/LICENSE':'native notice'},revision='a'*40)
        result=self.collect([('rquickjs','0.15.0'),('rquickjs-core','0.15.0'),('rquickjs-sys','0.15.0')])
        self.assertEqual(result['notice_gaps'],['rquickjs-core-0.15.0','rquickjs-sys-0.15.0'])
        self.assertEqual((self.out/'rquickjs-sys-0.15.0/quickjs/LICENSE').read_text(),'native notice')

    def test_symlink_notice_rejected_without_reading(self):
        root = self.package('unsafe')
        (root/'LICENSE').symlink_to(self.root/'synthetic-outside')
        with self.assertRaisesRegex(ValueError, 'Invalid notice file'):
            self.collect([('unsafe','1.0.0')])
