"""Exercise the installer using fixture commands; never contact Docker or TikTok."""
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
        shutil.copyfile(ROOT / self.script.name, self.script)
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
        self.stub('sha256sum', 'exit 0')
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
        self.assertEqual(self.calls()[len(before):], ['docker', 'docker', 'docker'])
        self.assertNotEqual(self.run_installer('--check', FIXTURE_MISSING_IMAGE='1').returncode, 0)
        self.assert_no_staging()
