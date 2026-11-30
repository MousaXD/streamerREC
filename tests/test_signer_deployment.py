"""Exercise the installer using fixture commands; never contact Docker or TikTok."""
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless((ROOT / 'install-local-signer.sh').is_file(),
                     'Deployment tests require the source checkout, not the runtime image')
class SignerDeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tools = self.root / 'tools'
        self.tools.mkdir()
        self.builds = self.root / 'builds'
        self.builds.mkdir()
        (self.root / 'backup-control').mkdir()
        (self.root / '.local-signer').mkdir()
        self.script = self.root / 'install-local-signer.sh'
        # Pin the synthetic SDK bytes in the copied installer so the tests
        # exercise the real checksum command without fetching the actual SDK.
        script = (ROOT / self.script.name).read_text()
        fixture_sha = hashlib.sha256(b'fixture SDK').hexdigest()
        script = script.replace('dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac',
                                fixture_sha)
        self.script.write_text(script)
        self.env = dict(os.environ, PATH=str(self.tools) + os.pathsep + os.environ['PATH'],
                        TMPDIR=str(self.builds), CARGO_HOME=str(self.builds),
                        STREAMREC_HOST_UID='999', FIXTURE_LOG=str(self.root / 'calls'))
        self.stub('docker', '''
case "$1 $2" in
  "network inspect") printf '%s\n' "${FIXTURE_NETWORK:-true bridge}" ;;
  "compose -p") ;;
  "image inspect") test -z "${FIXTURE_MISSING_IMAGE:-}" ;;
  "ps --all") printf '%s' "${FIXTURE_STATE:-exited}" ;;
  *) exit 97 ;;
esac
''')
        self.stub('df', '''
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
printf 'fixture 10000000 1 %s 1%% /\n' "${FIXTURE_FREE:-9999999}"
''')
        self.stub('git', '''
case "$3" in
  rev-parse) printf '%s\n' e7866d477bc169b63354e20fd22a6db24e64bb22 ;;
esac
''')
        self.stub('cargo', '''
test -z "${FIXTURE_FAIL_BUILD:-}" || exit 42
mkdir -p "$CARGO_TARGET_DIR/debug"
printf 'fixture binary' > "$CARGO_TARGET_DIR/debug/ttl-live-api"
''')
        self.stub('curl', '''
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; printf 'fixture SDK' > "$1"; exit 0; fi
  shift
done
exit 97
''')
        self.stub('setfacl', '''
test -z "${FIXTURE_FAIL_ACL:-}" || exit 43
''')
        self.stub('getfacl', 'exit 97')
        # Dummy bytes only. Neither the real signer nor any live key is used.
        self.key = self.root / '.local-signer/broker.key'
        self.key.write_text('0' * 64 + '\n')
        self.key.chmod(0o600)

    def stub(self, name, body):
        path = self.tools / name
        path.write_text('#!/bin/sh\nprintf "%s\\n" ' + name + ' >> "$FIXTURE_LOG"\n' + body)
        path.chmod(0o700)

    def run_installer(self, *args, **env):
        return subprocess.run(['bash', str(self.script), *args],
                              env={**self.env, **env}, text=True,
                              capture_output=True, timeout=15)

    def calls(self):
        return (self.root / 'calls').read_text().splitlines()

    def assert_no_staging(self):
        self.assertEqual(list(self.builds.iterdir()), [])
        self.assertEqual(list((self.root / '.local-signer').glob('.install.*')), [])
        self.assertEqual(list((self.root / 'backup-control').glob('.local-signer-key.*')), [])

    def test_noninternal_network_rejected_before_build(self):
        result = self.run_installer(FIXTURE_NETWORK='false bridge')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('internal streamerrec_isolated', result.stderr)
        self.assertNotIn('git', self.calls())
        self.assert_no_staging()

    def test_low_disk_space_rejected_before_build(self):
        result = self.run_installer(FIXTURE_FREE='1000')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('5 GiB', result.stderr)
        self.assertNotIn('git', self.calls())
        self.assert_no_staging()

    def test_running_or_restarting_signer_rejected_before_build(self):
        for state in ('running', 'restarting', 'paused'):
            with self.subTest(state=state):
                result = self.run_installer(FIXTURE_STATE=state)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Stop only the local signer', result.stderr)
                self.assertNotIn('git', self.calls())
                self.assert_no_staging()

    def test_failed_build_reclaims_temporary_checkout(self):
        result = self.run_installer(FIXTURE_FAIL_BUILD='1')
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertIn('cargo', self.calls())
        self.assert_no_staging()

    def test_failed_staging_retains_existing_assets(self):
        binary = self.root / '.local-signer/ttl-live-api'
        binary.write_text('old binary')
        result = self.run_installer(FIXTURE_FAIL_ACL='1')
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertEqual(binary.read_text(), 'old binary')
        self.assert_no_staging()

    def test_success_reclaims_checkout_and_manual_check_is_read_only(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_staging()
        self.assertEqual((self.root / '.local-signer/ttl-live-api').read_text(), 'fixture binary')
        self.assertEqual((self.root / 'backup-control/local-signer.key').read_text(), self.key.read_text())
        before = self.calls()
        checked = self.run_installer('--check')
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotIn('unverified', checked.stderr)
        self.assertEqual(self.calls()[len(before):], ['docker', 'docker', 'docker'])
        self.assertEqual(self.run_installer('--check-strict').returncode, 0)
        self.assertNotEqual(self.run_installer('--check', FIXTURE_MISSING_IMAGE='1').returncode, 0)
        self.assert_no_staging()

    def test_binary_digest_is_verified_without_enrolling_legacy_assets(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        signer = self.root / '.local-signer'
        marker = signer / 'revision'
        binary = signer / 'ttl-live-api'
        installed = marker.read_bytes()
        digest = hashlib.sha256(binary.read_bytes()).hexdigest().encode()
        self.assertEqual(installed.splitlines()[1], b'binary_sha256=' + digest)
        binary.write_bytes(b'changed binary')
        for option in ('--check', '--check-strict'):
            result = self.run_installer(option)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('binary checksum', result.stderr)
        binary.write_bytes(b'fixture binary')
        marker.write_bytes(installed.splitlines()[0] + b'\nbinary_sha256=bad\n')
        self.assertIn('Invalid signer binary digest', self.run_installer('--check').stderr)
        legacy = installed.splitlines()[0] + b'\n'
        marker.write_bytes(legacy)
        result = self.run_installer('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('binary digest is unverified', result.stderr)
        result = self.run_installer('--check-strict')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('strict check requires', result.stderr)
        self.assertEqual(marker.read_bytes(), legacy)
        self.assert_no_staging()

    def test_check_rejects_missing_or_inconsistent_assets(self):
        installed = self.run_installer()
        self.assertEqual(installed.returncode, 0, installed.stderr)
        signer = self.root / '.local-signer'
        binary = signer / 'ttl-live-api'
        revision = signer / 'revision'
        sdk = signer / 'webmssdk.js'
        recorder_key = self.root / 'backup-control/local-signer.key'
        for asset, replacement, message in (
            (revision, None, 'Missing or invalid signer asset'),
            (revision, b'old revision\n', 'pinned revision'),
            (sdk, b'changed SDK', 'SDK checksum'),
            (recorder_key, b'1' * 64 + b'\n', 'key files'),
            (recorder_key, b'not a key', 'key files'),
            (self.key, b'0' * 66, 'key files'),
        ):
            with self.subTest(asset=asset.name, message=message):
                original, mode = asset.read_bytes(), asset.stat().st_mode & 0o777
                if replacement is None:
                    asset.unlink()
                else:
                    asset.write_bytes(replacement)
                result = self.run_installer('--check')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn('0' * 64, result.stdout + result.stderr)
                self.assertNotIn('1' * 64, result.stdout + result.stderr)
                asset.write_bytes(original)
                asset.chmod(mode)
        binary.chmod(0o600)
        result = self.run_installer('--check')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not executable', result.stderr)
        binary.chmod(0o700)
        recorder_key.chmod(0o644)
        result = self.run_installer('--check')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('key files', result.stderr)
        recorder_key.chmod(0o600)
        self.assertEqual(self.run_installer('--check').returncode, 0)
        self.assert_no_staging()

    def test_interrupted_asset_replacement_invalidates_revision(self):
        installed = self.run_installer()
        self.assertEqual(installed.returncode, 0, installed.stderr)
        real_mv = shutil.which('mv')
        self.stub('mv', f'''
case "$3" in
  .local-signer/webmssdk.js) exit 44 ;;
esac
exec "{real_mv}" "$@"
''')
        interrupted = self.run_installer()
        self.assertEqual(interrupted.returncode, 44, interrupted.stderr)
        self.assertFalse((self.root / '.local-signer/revision').exists())
        self.assertNotEqual(self.run_installer('--check').returncode, 0)
        self.assert_no_staging()
