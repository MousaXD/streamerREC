import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from scripts import check_signer_release_tree as policy


class SignerReleaseTreeTests(unittest.TestCase):
    def test_path_filter(self):
        for name in ('signer/Cargo.lock', 'signer/LICENSE', 'signer/crates/ttl-live-api/src/api/engagement.rs',
                     'signer/crates/ttl-live-native/examples/live',
                     'signer/crates/ttl-sign-core/src/cookie.rs',
                     'signer/scripts/bench/counting_allocator.rs',
                     'signer/scripts/collect_registry_notices.py',
                     'signer/crates/ttl-live-proto/LICENSE.upstream'):
            self.assertTrue(policy.allowed(name), name)
        for name in ('signer/fixtures/events/chat.pb', 'signer/android/gradle/wrapper/gradle-wrapper.jar',
                     'signer/crates/x/target/a.rs', 'signer/crates/x/session.json',
                     'signer/crates/x/fixtures/a.rs', 'signer/crates/x/webmssdk.js',
                     'signer/scripts/other.py'):
            self.assertFalse(policy.allowed(name), name)
        self.assertFalse(policy.allowed('signer/crates/x/lib.rs', '120000'))
        self.assertFalse(policy.allowed('signer/crates/x/lib.rs', '160000', 'commit'))

    @unittest.skipUnless(shutil.which("git"), "host Git fixture")
    def test_reachable_history_rejects_removed_fixture(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, stderr=subprocess.PIPE).decode().strip()
            def commit(message):
                git('add', '-A'); git('commit', '-qm', message); return git('rev-parse', 'HEAD')
            git('init', '-q'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
            (root / 'README.md').write_text('Synthetic test only\n'); base = commit('base')
            for name in ('Cargo.toml', 'Cargo.lock', 'Dockerfile', 'THIRD_PARTY_NOTICES.md', 'LICENSE',
                         'STREAMREC_INTEGRATION.md', 'crates/ttl-live-proto/LICENSE.upstream',
                         'crates/ttl-live-api/Cargo.toml'):
                p = root / 'signer' / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text('fixture\n')
            safe = commit('source only')
            self.assertEqual(policy.inspect(base, safe, root), (1, 8, set()))
            fixture = root / 'signer/fixtures/events/chat.pb'; fixture.parent.mkdir(parents=True); fixture.write_text('synthetic only')
            commit('excluded fixture'); fixture.unlink(); tip = commit('delete fixture')
            self.assertEqual(policy.inspect(base, tip, root), (3, 8, {'fixtures'}))


if __name__ == '__main__':
    unittest.main()
