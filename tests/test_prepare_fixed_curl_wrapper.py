"""Synthetic offline fixture admission tests; no actual compiler or network."""
import hashlib
import io
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import prepare_fixed_curl_wrapper as fixture


def tar_bytes(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for name, data, kind in entries:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def wheel_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, data, mode in entries:
            member = zipfile.ZipInfo(name)
            member.external_attr = mode << 16
            archive.writestr(member, data)
    return buffer.getvalue()


class FixedWrapperFixtureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.output = self.root / 'fixture'
        root = fixture.SOURCE_ROOT
        self.source_entries = [
            (f'{root}/{name}', b'fixture', tarfile.REGTYPE)
            for name in (fixture.MODULE, 'scripts/build.py', 'ffi/shim.c', 'LICENSE')
        ]
        self.native = b'!<arch>\nfixture'
        self.raw = {
            'source': tar_bytes(self.source_entries),
            'native': tar_bytes([('libcurl-impersonate.a', self.native, tarfile.REGTYPE)]),
            'cffi': wheel_bytes([('cffi/', b'', stat.S_IFDIR | 0o755),
                                 ('cffi/__init__.py', b'fixture', stat.S_IFREG | 0o644)]),
            'pycparser': wheel_bytes([('pycparser/__init__.py', b'fixture', stat.S_IFREG | 0o644)]),
        }

    def prepare(self, raw=None, output=None):
        raw = self.raw if raw is None else raw
        paths = {}
        for name, data in raw.items():
            path = self.root / name
            path.write_bytes(data)
            paths[name] = path
        pins = {k: (len(v), hashlib.sha256(v).hexdigest()) for k, v in raw.items()}
        with patch.object(fixture, 'ASSETS', pins), patch.object(fixture, 'transform', return_value=b'patched'):
            return fixture.prepare(paths, self.output if output is None else output)

    def test_exact_inputs_prepare_only_new_tree(self):
        self.assertEqual(self.prepare(), hashlib.sha256(self.native).hexdigest())
        self.assertEqual((self.output/'native/libcurl-impersonate.a').read_bytes(), self.native)
        self.assertEqual((self.output/'src'/fixture.SOURCE_ROOT/fixture.MODULE).read_bytes(), b'patched')
        self.assertEqual((self.output/'deps/cffi/__init__.py').read_bytes(), b'fixture')
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual((self.output/'native/libcurl-impersonate.a').read_bytes(), self.native)

    def test_invalid_pin_before_output_creation(self):
        paths = {}
        for name, data in self.raw.items():
            path = self.root/name
            path.write_bytes(data)
            paths[name] = path
        pins = {k: (len(v), hashlib.sha256(v).hexdigest()) for k, v in self.raw.items()}
        pins['native'] = (pins['native'][0], '0'*64)
        with patch.object(fixture, 'ASSETS', pins), self.assertRaises(ValueError):
            fixture.prepare(paths, self.output)
        self.assertFalse(self.output.exists())

    def test_source_refuses_path_alias_special_file_and_duplicate(self):
        root = fixture.SOURCE_ROOT
        additions = [
            (f'{root}/../outside', b'fixture', tarfile.REGTYPE),
            (f'{root}/symlink', b'', tarfile.SYMTYPE),
            self.source_entries[0],
            (f'{root}/C:escape', b'fixture', tarfile.REGTYPE),
        ]
        for entry in additions:
            with self.subTest(entry=entry[0]), self.assertRaises(ValueError):
                self.prepare({**self.raw, 'source': tar_bytes(self.source_entries + [entry])})
            self.assertFalse(self.output.exists())

    def test_native_requires_unique_regular_static_archive(self):
        for entries in (
            [('libcurl-impersonate.a', b'not ar', tarfile.REGTYPE)],
            [('libcurl-impersonate.a', b'', tarfile.SYMTYPE)],
            [('other/libcurl-impersonate.a', self.native, tarfile.REGTYPE)],
            [('libcurl-impersonate.a', self.native, tarfile.REGTYPE),
             ('other/libcurl-impersonate.a', self.native, tarfile.REGTYPE)],
        ):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.prepare({**self.raw, 'native': tar_bytes(entries)})
            self.assertFalse(self.output.exists())

    def test_wheel_refuses_unsafe_members_and_cross_wheel_collision(self):
        for name, mode in (('../outside', stat.S_IFREG), ('/outside', stat.S_IFREG),
                           ('cffi\\escape', stat.S_IFREG), ('link', stat.S_IFLNK),
                           ('cffi/__init__.py', stat.S_IFREG)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare({**self.raw, 'pycparser': wheel_bytes([(name, b'fixture', mode)])})
            self.assertFalse(self.output.exists())

    def test_build_dependency_pins_exist_in_current_lock(self):
        lock = Path(__file__).resolve().parents[1].joinpath('requirements.lock').read_text()
        for name in ('cffi', 'pycparser'):
            self.assertIn('sha256:' + fixture.ASSETS[name][1], lock)


if __name__ == '__main__':
    unittest.main()
