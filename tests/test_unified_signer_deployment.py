"""Offline deployment contract: Compose config and fixture Docker commands only."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
IMAGE_ID = 'sha256:' + 'a' * 64
SDK_SHA = 'dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac'


@unittest.skipUnless((ROOT / 'docker-compose.yml').is_file() and shutil.which('docker'),
                     'Compose configuration test requires source checkout and Docker CLI')
class ComposeContractTests(unittest.TestCase):
    def config(self, *args, images=None):
        env = dict(os.environ, COMPOSE_PROFILES='', STREAMREC_SIGNER_IMAGE='',
                   STREAMREC_EGRESS_IMAGE='', STREAMREC_RECORDER_IMAGE='', STREAMREC_INGRESS_IMAGE='')
        env.update(images or {})
        result = subprocess.run(
            ['docker', 'compose', '--env-file', '/dev/null', '-p', 'streamerrec',
             '-f', str(ROOT / 'docker-compose.yml'), *args, 'config', '--format', 'json'],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=15)
        if 'not a docker command' in result.stderr:
            self.skipTest('Docker Compose plugin unavailable')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_default_recorder_excludes_signer(self):
        config = self.config()
        self.assertEqual(set(config['services']), {'egress', 'streamrec', 'ingress'})
        self.assertEqual(set(config['services']['streamrec']['depends_on']), {'egress'})
        self.assertEqual(set(config['services']['streamrec']['networks']), {'isolated'})
        self.assertTrue(config['networks']['isolated']['internal'])

    def test_reviewed_local_image_ids_resolve_without_registry_lookup(self):
        names = ('egress', 'streamrec', 'ingress', 'local-signer')
        keys = ('STREAMREC_EGRESS_IMAGE', 'STREAMREC_RECORDER_IMAGE',
                'STREAMREC_INGRESS_IMAGE', 'STREAMREC_SIGNER_IMAGE')
        ids = ['sha256:' + c * 64 for c in 'abcd']
        config = self.config('--profile', 'signer', images=dict(zip(keys, ids)))
        self.assertEqual([config['services'][name]['image'] for name in names], ids)
        for mount in config['services']['streamrec']['volumes']:
            self.assertFalse(mount['bind']['create_host_path'])

    def test_profile_is_private_bounded_and_independent(self):
        default = self.config()
        config = self.config('--profile', 'signer')
        service = config['services']['local-signer']
        self.assertEqual({k: v for k, v in config['services'].items() if k != 'local-signer'},
                         default['services'])
        self.assertEqual(service['container_name'], 'streamrec-local-signer')
        self.assertEqual(service['restart'], 'no')
        self.assertEqual(service['pull_policy'], 'never')
        self.assertTrue(service['read_only'])
        self.assertEqual(service['user'], '999:999')
        self.assertEqual(service['cap_drop'], ['ALL'])
        self.assertIn('no-new-privileges:true', service['security_opt'])
        self.assertEqual(service['dns'], ['127.0.0.1'])
        self.assertEqual(set(service['networks']), {'isolated'})
        self.assertIn('local-signer', service['networks']['isolated']['aliases'])
        self.assertFalse(service.get('ports'))
        self.assertFalse(service.get('depends_on'))
        self.assertEqual(service['environment']['TTL_EVENT_PROXY'], 'egress:3128')
        self.assertEqual(service['environment']['MAX_ACTIVE_RELAYS'], '1')
        self.assertNotIn('TTL_SESSION_COOKIE', service['environment'])
        self.assertNotIn('API_KEYS', service['environment'])
        self.assertIn('/usr/local/bin/ttl-live-api', service['command'][0])
        mounts = {item['target']: item for item in service['volumes']}
        self.assertEqual(set(mounts), {'/signer/broker.key', '/signer/webmssdk.js', '/signer-state'})
        for target, mount in mounts.items():
            self.assertEqual(mount['type'], 'bind')
            self.assertFalse(mount['bind']['create_host_path'])
            self.assertEqual(mount.get('read_only', False), target != '/signer-state')

    def test_entrypoint_checks_fixture_assets_before_exec(self):
        # Compose config serializes the escaped dollars; creation passes the
        # unescaped command to the shell. Substitute only disposable fixture
        # paths and the fake SDK digest; never execute the actual broker.
        service = self.config('--profile', 'signer')['services']['local-signer']
        command = service['command'][0].replace('$$', '$')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            assets = root / 'assets'
            assets.mkdir()
            sdk = assets / 'webmssdk.js'
            sdk.write_bytes(b'fixture SDK')
            key = assets / 'broker.key'
            key.write_bytes(b'0' * 64 + b'\n')
            stub = root / 'broker'
            stub.write_text('#!/bin/sh\n'
                            'test -z "${TTL_SESSION_COOKIE:-}" && '
                            'test "$API_KEYS" = "$(printf "%064d" 0)=streamrec-local" && '
                            'printf "fixture executed\\n"\n')
            stub.chmod(0o700)
            # Shell-quote paths even though tempfile names are normally safe.
            import shlex
            command = (command.replace('/signer/broker.key', shlex.quote(str(key)))
                       .replace('/signer/webmssdk.js', shlex.quote(str(sdk)))
                       .replace('/usr/local/bin/ttl-live-api', shlex.quote(str(stub)))
                       .replace(SDK_SHA, hashlib.sha256(b'fixture SDK').hexdigest()))
            def invoke():
                return subprocess.run(['sh', '-ec', command],
                                      env=dict(os.environ, TTL_SESSION_COOKIE='fixture'),
                                      text=True, capture_output=True, timeout=5)
            accepted = invoke()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(accepted.stdout, 'fixture executed\n')
            key.write_bytes(b'not a key')
            self.assertNotEqual(invoke().returncode, 0)
            key.write_bytes(b'0' * 64 + b'\n')
            sdk.write_bytes(b'mismatch')
            rejected = invoke()
            self.assertNotEqual(rejected.returncode, 0)
            self.assertNotIn('fixture executed', rejected.stdout)


@unittest.skipUnless((ROOT / 'install.sh').is_file() and os.getuid() != 0,
                     'Source installer and non-root fixture operator required')
class InstallerFixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.script = self.root / 'install.sh'
        self.script.write_text((ROOT / 'install.sh').read_text())
        self.helper = self.root / 'scripts' / 'prepare_deployment_assets.py'
        self.helper.parent.mkdir()
        self.helper.write_text((ROOT / 'scripts' / self.helper.name).read_text().replace(
            SDK_SHA, hashlib.sha256(b'fixture SDK').hexdigest()).replace(
            'MIN_FREE = 20 * 1024**3', 'MIN_FREE = 0'))
        self.assets = self.root / '.local-signer'
        self.state = self.assets / 'state'
        self.control = self.root / 'backup-control'
        self.sdk = self.root / 'offline-sdk.js'
        self.sdk.write_bytes(b'fixture SDK')
        tool = self.root / 'docker'
        tool.write_text('''#!/bin/sh
printf '%s\\n' "$*" >> "$FIXTURE_LOG"
case "$1 $2" in
  "compose --env-file")
    case "$*" in
      *" config --hash "*) printf '%s %064d\\n' "${!#}" 0 ;;
      *" create "*)
        case "$*" in
          *" local-signer") touch "$FIXTURE_ROOT/signer-created" ;;
          *) touch "$FIXTURE_ROOT/base-created" ;;
        esac ;;
    esac ;;
  "context inspect") printf 'unix:///fixture/socket\\n' ;;
  "info --format") printf '%s\\n' "$FIXTURE_ROOT" ;;
  "network ls") printf 'streamerrec_isolated\\n' ;;
  "network inspect") printf '%s\\n' "${FIXTURE_NETWORK:-true bridge}" ;;
  "image inspect")
    test -z "${FIXTURE_MISSING_IMAGE:-}" || exit 1
    printf '%s\\n' "$FIXTURE_IMAGE_ID" ;;
  "container inspect") printf '%s\\n' "${FIXTURE_STAGED:-$FIXTURE_IMAGE_ID created $FIXTURE_HASH}" ;;
  "ps --all")
    case "$*" in
      *project=streamrec-signer*) printf '%s' "${FIXTURE_LEGACY:-}" ;;
      *name=*)
        if [ -f "$FIXTURE_ROOT/signer-created" ]; then
          printf 'streamerrec|local-signer|created'
        else printf '%s' "${FIXTURE_EXISTING:-}"; fi ;;
      *project=streamerrec*)
        if [ -f "$FIXTURE_ROOT/base-created" ]; then
          printf 'egress|aaaaaaaaaaaa\\nstreamrec|bbbbbbbbbbbb\\ningress|cccccccccccc\\n'
        else printf '%s' "${FIXTURE_BASE:-}"; fi ;;
      *) exit 97 ;;
    esac ;;
  *) exit 97 ;;
esac
'''.replace('"${!#}"', '"$last"').replace(
            'case "$1 $2" in', 'for last do :; done\ncase "$1 $2" in', 1))
        tool.chmod(0o700)
        for name, body in (
            ('df', 'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\nfixture 99999999 1 %s 1%% /\\n" "${FIXTURE_FREE:-99999999}"'),
            ('setfacl', 'exit 97'), ('getfacl', 'exit 97')):
            path = self.root / name
            path.write_text('#!/bin/sh\n' + body + '\n')
            path.chmod(0o700)
        self.log = self.root / 'calls'
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                        FIXTURE_LOG=str(self.log), FIXTURE_ROOT=str(self.root),
                        FIXTURE_IMAGE_ID=IMAGE_ID, FIXTURE_HASH='0' * 64,
                        COMPOSE_PROFILES='signer', STREAMREC_SIGNER_IMAGE='',
                        STREAMREC_HOST_UID=str(os.getuid()), DOCKER_HOST='unix:///fixture/socket')

    def invoke(self, *args, **overrides):
        result = subprocess.run(['bash', str(self.script), *args],
                                env={**self.env, **overrides}, capture_output=True,
                                text=True, timeout=10)
        # The helper never emits key contents (including generated fixture keys).
        for key in (self.assets / 'broker.key', self.control / 'local-signer.key'):
            if key.is_file() and not key.is_symlink():
                value = key.read_bytes().strip().decode('ascii', errors='ignore')
                if len(value) == 64:
                    self.assertNotIn(value, result.stdout + result.stderr)
        return result

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def assert_no_create(self):
        self.assertFalse(any(' create ' in command for command in self.calls()))

    def prepare(self):
        result = self.invoke('--prepare-recorder')
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.invoke('--prepare-signer', str(self.sdk))
        self.assertEqual(result.returncode, 0, result.stderr)

    def enroll(self):
        self.prepare()
        result = self.invoke('--enroll-first-signer', '--confirm-first-attempt')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_default_check_only_resolves_base_configuration(self):
        result = self.invoke('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [
            'compose --env-file /dev/null -p streamerrec -f docker-compose.yml config --quiet'])

    def test_base_staging_requires_reviewed_ids_and_is_repeatable(self):
        self.assertNotEqual(self.invoke('--install-recorder').returncode, 0)
        self.assertNotEqual(self.invoke('--install-recorder', *([IMAGE_ID] * 3)).returncode, 0)
        self.assert_no_create()
        self.prepare()
        args = ('--install-recorder', *([IMAGE_ID] * 3))
        self.assertNotEqual(self.invoke(*args, FIXTURE_BASE='streamrec|unknown').returncode, 0)
        self.assertNotEqual(self.invoke(*args, FIXTURE_FREE='1000').returncode, 0)
        self.assertNotEqual(self.invoke(*args, FIXTURE_FREE=str(19*1024*1024)).returncode, 0)
        self.assertNotEqual(self.invoke(*args, FIXTURE_NETWORK='false bridge').returncode, 0)
        self.assert_no_create()
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        creates = [c for c in self.calls() if ' create ' in c]
        self.assertEqual(len(creates), 1)
        self.assertTrue(creates[0].endswith('create --no-build --pull never --no-recreate egress streamrec ingress'))
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in self.calls() if ' create ' in c], creates)
        self.assertNotEqual(self.invoke(*args, FIXTURE_STAGED=IMAGE_ID + ' running ' + '0' * 64).returncode, 0)

    def test_private_assets_exclusive_and_repeatable(self):
        self.prepare()
        self.assertFalse(self.state.exists())
        broker = self.assets / 'broker.key'
        recorder = self.control / 'local-signer.key'
        self.assertEqual(broker.read_bytes(), recorder.read_bytes())
        self.assertRegex(broker.read_text(), r'^[0-9a-f]{64}\n$')
        self.assertEqual(broker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(recorder.stat().st_mode & 0o777, 0o600)
        before = {p: (p.read_bytes(), p.stat().st_ino) for p in (broker, recorder)}
        self.prepare()
        self.assertEqual({p: (p.read_bytes(), p.stat().st_ino) for p in (broker, recorder)}, before)
        self.assert_no_create()

    def test_bad_sdk_partial_keys_preserved(self):
        self.assertEqual(self.invoke('--prepare-recorder').returncode, 0)
        self.sdk.write_bytes(b'wrong')
        self.assertNotEqual(self.invoke('--prepare-signer', str(self.sdk)).returncode, 0)
        self.assertFalse(self.assets.exists())
        self.sdk.write_bytes(b'fixture SDK')
        partial = self.control / 'local-signer.key'
        partial.write_bytes(b'1' * 64 + b'\n')
        partial.chmod(0o600)
        self.assertNotEqual(self.invoke('--prepare-signer', str(self.sdk)).returncode, 0)
        self.assertFalse(self.assets.exists())
        self.assertEqual(partial.read_bytes(), b'1' * 64 + b'\n')
        self.assert_no_create()

    def test_symlink_and_hardlink_assets_fail_closed(self):
        self.prepare()
        broker = self.assets / 'broker.key'
        before = broker.read_bytes()
        linked = self.root / 'linked'
        os.link(broker, linked)
        self.assertNotEqual(self.invoke('--prepare-signer', str(self.sdk)).returncode, 0)
        self.assertEqual(linked.read_bytes(), before)
        # Preserve the hardlink and use a separate fixture path for a symlink.
        (self.root / 'symlink').symlink_to(self.sdk)
        self.assertNotEqual(self.invoke('--prepare-signer', str(self.root / 'symlink')).returncode, 0)
        self.assertEqual(broker.read_bytes(), before)
        self.assert_no_create()

    def test_asset_storage_preflight_before_creation(self):
        self.helper.write_text(self.helper.read_text().replace('MIN_FREE = 0', 'MIN_FREE = 2**80'))
        result = self.invoke('--prepare-recorder')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('free', result.stderr)
        self.assertFalse((self.root / 'recordings').exists())
        self.assertFalse(self.control.exists())

    @unittest.skipUnless(shutil.which('setfacl') and shutil.which('getfacl'),
                         'Actual ACL tools needed for mapped UID fixture')
    def test_mapped_uid_acl_grants_and_verification_without_rewrite(self):
        uid = os.getuid() + 1
        result = subprocess.run(['python3', str(self.helper), 'prepare-recorder', str(uid)],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        acl = subprocess.check_output(['getfacl', '-cpn', str(self.control)], text=True)
        self.assertIn(f'user:{uid}:r-x', acl)
        self.assertIn('other::---', acl)
        result = subprocess.run(['python3', str(self.helper), 'prepare-recorder', str(uid)],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(subprocess.check_output(['getfacl', '-cpn', str(self.control)], text=True), acl)
        # Existing inadequate ACL is rejected, not widened.
        subprocess.run(['setfacl', '-m', f'u:{uid}:---', str(self.control)], check=True)
        result = subprocess.run(['python3', str(self.helper), 'prepare-recorder', str(uid)],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'user:{uid}:---', subprocess.check_output(
            ['getfacl', '-cpn', str(self.control)], text=True))

    def test_enrollment_is_explicit_exclusive_and_never_rearms(self):
        self.prepare()
        self.assertNotEqual(self.invoke('--enroll-first-signer').returncode, 0)
        self.assertFalse(self.state.exists())
        self.assertNotEqual(self.invoke('--enroll-first-signer', '--confirm-first-attempt',
                                        FIXTURE_LEGACY='exited').returncode, 0)
        self.assertFalse(self.state.exists())
        self.enroll()
        permit = self.state / 'startup-permit'
        before = (permit.read_bytes(), permit.stat().st_ino)
        self.assertNotEqual(self.invoke('--enroll-first-signer', '--confirm-first-attempt').returncode, 0)
        self.assertEqual((permit.read_bytes(), permit.stat().st_ino), before)
        marker = self.state / 'startup-attempted'
        marker.touch()
        result = self.invoke('--upgrade-signer', IMAGE_ID)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already spent', result.stderr)
        self.assertEqual(marker.read_bytes(), b'')
        self.assert_no_create()

    def test_signer_staging_is_immutable_and_repeatable(self):
        self.enroll()
        checked = self.invoke('--check-signer', IMAGE_ID)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assert_no_create()
        self.assertNotEqual(self.invoke('--upgrade-signer', 'sha256:' + 'b' * 64).returncode, 0)
        self.assert_no_create()
        upgraded = self.invoke('--upgrade-signer', IMAGE_ID)
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        creates = [c for c in self.calls() if ' create ' in c]
        self.assertEqual(len(creates), 1)
        self.assertTrue(creates[0].endswith(
            '--profile signer create --no-build --pull never --no-recreate local-signer'))
        self.assertEqual(self.invoke('--upgrade-signer', IMAGE_ID).returncode, 0)
        self.assertEqual([c for c in self.calls() if ' create ' in c], creates)
        self.assertFalse(any(' up ' in command or ' start ' in command for command in self.calls()))
        self.assertNotEqual(self.invoke('--upgrade-signer', IMAGE_ID,
                                        FIXTURE_STAGED=IMAGE_ID + ' created ' + 'f' * 64).returncode, 0)

    def test_runtime_block_marker_blocks_even_without_startup_attempt(self):
        self.enroll()
        marker = self.state / 'runtime-blocked'
        marker.write_bytes(b'')
        result = self.invoke('--check-signer', IMAGE_ID)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('runtime admission is blocked', result.stderr)
        self.assertNotEqual(self.invoke('--upgrade-signer', IMAGE_ID).returncode, 0)
        self.assertNotEqual(self.invoke('--enroll-first-signer', '--confirm-first-attempt').returncode, 0)
        self.assertEqual(marker.read_bytes(), b'')
        self.assert_no_create()

    def test_conflicts_and_noninternal_network_block_staging(self):
        self.enroll()
        for overrides in (
            {'FIXTURE_NETWORK': 'false bridge'},
            {'FIXTURE_LEGACY': 'running'},
            {'FIXTURE_LEGACY': 'exited\npaused'},
            {'FIXTURE_EXISTING': 'streamrec-signer|local-signer|exited'},
            {'FIXTURE_EXISTING': 'streamerrec|local-signer|running'},
            {'FIXTURE_EXISTING': 'unknown|unknown|created'},
            {'FIXTURE_MISSING_IMAGE': 'yes'},
            {'DOCKER_HOST': 'tcp://fixture.invalid:1234'},
            {'STREAMREC_HOST_UID': ''},
        ):
            with self.subTest(overrides=overrides):
                self.assertNotEqual(self.invoke('--upgrade-signer', IMAGE_ID, **overrides).returncode, 0)
                self.assert_no_create()

    def test_key_mismatch_and_sdk_integrity_block(self):
        self.enroll()
        key = self.control / 'local-signer.key'
        key.write_bytes(b'1' * 64 + b'\n')
        self.assertNotEqual(self.invoke('--check-signer', IMAGE_ID).returncode, 0)
        key.write_bytes((self.assets / 'broker.key').read_bytes())
        sdk = self.assets / 'webmssdk.js'
        sdk.write_bytes(b'wrong SDK')
        self.assertNotEqual(self.invoke('--check-signer', IMAGE_ID).returncode, 0)
        self.assert_no_create()


if __name__ == '__main__':
    unittest.main()
