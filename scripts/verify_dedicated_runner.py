#!/usr/bin/env python3
"""Verify a minimized, exact StreamRec revision on a preprovisioned offline runner."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
if __package__:
    from .signer_build_preflight import available_memory, canonical_dir, GIB
    from .audit_signer_licenses import audit
else:
    from signer_build_preflight import available_memory, canonical_dir, GIB
    from audit_signer_licenses import audit

MIN_MEMORY = 16 * GIB
MIN_DISK = 40 * GIB
MAX_SOURCE = 20 * 1024**2
SHA = re.compile(r'[0-9a-f]{40}')
HASH = re.compile(r'[0-9a-f]{64}')
IMAGE = re.compile(r'sha256:[0-9a-f]{64}')
ROLES = ('builder', 'recorder', 'runtime')
ENV = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/nonexistent',
       'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
       'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0',
       'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def command(args, cwd=None, timeout=30):
    return subprocess.check_output(args, cwd=cwd, env=ENV, stderr=subprocess.PIPE, timeout=timeout)


def git(root, *args):
    return command(['git', '-c', 'core.fsmonitor=false', '-C', str(root), *args])


def identity(machine_id, runner_id, protected_id):
    require(HASH.fullmatch(runner_id) and HASH.fullmatch(protected_id), 'invalid_host_fingerprints')
    require(runner_id != protected_id and sha256(machine_id) == runner_id, 'unapproved_or_protected_host')


def resources(scratch, docker_root=None):
    memory = available_memory()
    require(memory is not None and memory >= MIN_MEMORY, 'insufficient_available_memory')
    disks = [shutil.disk_usage(scratch).free]
    if docker_root is not None:
        disks.append(shutil.disk_usage(docker_root).free)
    require(min(disks) >= MIN_DISK, 'insufficient_free_disk')
    return {'available_memory_bytes': memory, 'free_disk_bytes': disks}


def exact_source(root, revision):
    """Verify actual bytes/modes, including ignored files and hidden index changes."""
    require(SHA.fullmatch(revision), 'full_revision_required')
    require(git(root, 'rev-parse', 'HEAD').decode().strip() == revision, 'revision_mismatch')
    require(Path(git(root, 'rev-parse', '--show-toplevel').decode().strip()).resolve() == root, 'not_checkout_root')
    require(not git(root, 'status', '--porcelain=v1', '--untracked-files=all'), 'dirty_checkout')
    raw = git(root, 'ls-tree', '-r', '-z', revision)
    require(len(raw) < 2_000_000, 'source_listing_too_large')
    expected = {}
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        meta, name = entry.split(b'\t', 1)
        mode, kind, digest = meta.split()
        path = Path(name.decode('utf-8'))
        require(kind == b'blob' and mode in (b'100644', b'100755') and not path.is_absolute()
                and '..' not in path.parts and '.git' not in path.parts and path not in expected,
                'unsupported_source_entry')
        expected[path] = mode, digest
    require(0 < len(expected) <= 2000, 'unexpected_source_size')
    snapshot = {}
    total = 0
    expected_dirs = {parent for path in expected for parent in path.parents}
    def walk_error(error):
        raise error
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        here = Path(directory)
        if here == root:
            if '.git' in dirs:
                dirs.remove('.git')
            if '.git' in files:
                files.remove('.git')
        for name in dirs:
            require((here/name).relative_to(root) in expected_dirs
                    and stat.S_ISDIR((here/name).lstat().st_mode), 'unexpected_source_directory')
        for name in files:
            full = here/name
            path = full.relative_to(root)
            require(path in expected, 'unexpected_source_file')
            mode, digest = expected[path]
            info = full.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_SOURCE
                    and bool(info.st_mode & stat.S_IXUSR) == (mode == b'100755'), 'source_mode_or_size_mismatch')
            data = full.read_bytes()
            total += len(data)
            require(total <= MAX_SOURCE and len(data) == info.st_size, 'source_size_mismatch')
            actual = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data,
                                  usedforsecurity=False).hexdigest().encode()
            require(actual == digest, 'source_bytes_mismatch')
            snapshot[path] = (data, 0o755 if mode == b'100755' else 0o644)
    require(snapshot.keys() == expected.keys(), 'missing_source_files')
    return snapshot


def recipe_inputs(snapshot, revision, manifest):
    names = {'signer_lock_sha256': 'signer/Cargo.lock', 'recorder_lock_sha256': 'requirements.lock',
             'signer_recipe_sha256': 'signer/Dockerfile', 'recorder_recipe_sha256': 'Dockerfile'}
    hashes = {key: sha256(snapshot[Path(path)][0]) for key, path in names.items()}
    require(isinstance(manifest, dict) and manifest.get('revision') == revision and all(manifest.get(k) == v for k, v in hashes.items()),
            'input_manifest_revision_or_recipe_mismatch')
    refs = []
    for path in ('signer/Dockerfile', 'Dockerfile'):
        refs.append(re.findall(r'^FROM ([^\s]+)(?: AS \w+)?$', snapshot[Path(path)][0].decode(), re.M))
    require(len(refs[0]) == 2 and len(refs[1]) == 1, 'unexpected_base_recipe')
    bases = dict(zip(ROLES, (refs[0][0], refs[1][0], refs[0][1])))
    require(all(re.fullmatch(r'(?:rust|python|debian):[\w.-]+@sha256:[0-9a-f]{64}', ref)
                for ref in bases.values()), 'base_digest_not_pinned')
    ids = manifest.get('images', {})
    require(isinstance(ids, dict) and set(ids) == set(ROLES)
            and all(isinstance(v, str) and IMAGE.fullmatch(v) for v in ids.values()), 'immutable_input_ids_required')
    return hashes, bases, ids


def verify_image(base, derived, reference, image_id):
    digest = reference.split('@')[1]
    repository = reference.split(':')[0]
    acceptable = {repository + '@' + digest, 'docker.io/library/' + repository + '@' + digest}
    require(acceptable.intersection(base.get('RepoDigests') or []), 'base_digest_evidence_missing')
    layers = base.get('RootFS', {}).get('Layers') or []
    actual = derived.get('RootFS', {}).get('Layers') or []
    require(layers and actual[:len(layers)] == layers, 'input_base_layer_mismatch')
    require(derived.get('Id') == image_id and derived.get('Os') == 'linux' and derived.get('Architecture') == 'amd64',
            'input_image_identity_or_platform_mismatch')
    require(not derived.get('Config', {}).get('Volumes'), 'input_image_declares_volumes')
    for setting in derived.get('Config', {}).get('Env') or []:
        name = setting.split('=', 1)[0]
        require(not re.search(r'(TOKEN|PASSWORD|CREDENTIAL|SESSION_COOKIE|PRIVATE_KEY|API_KEYS?|PROXY)', name, re.I),
                'input_image_has_sensitive_environment')
    return {'input_image_id': image_id, 'base_image_id': base['Id'], 'base_reference': reference,
            'base_layers': len(layers), 'input_layers': len(actual)}


class Docker:
    def __init__(self, output):
        self.output = output
        config = output/'docker-config'
        config.mkdir(mode=0o700)
        self.prefix = ['docker', '--config', str(config), '--host', 'unix:///var/run/docker.sock']

    def query(self, *args):
        return command([*self.prefix, *args])

    def preflight(self):
        require(stat.S_ISSOCK(Path('/var/run/docker.sock').stat().st_mode), 'local_docker_socket_required')
        require(not self.query('ps', '-aq').strip() and not self.query('volume', 'ls', '-q').strip(),
                'docker_daemon_not_dedicated_empty')
        networks = set(self.query('network', 'ls', '--format', '{{.Name}}').decode().splitlines())
        require(networks == {'bridge', 'host', 'none'}, 'docker_daemon_has_custom_networks')
        fields = self.query('info', '--format', '{{.OSType}}|{{.Architecture}}|{{.MemoryLimit}}|{{.SwapLimit}}|{{.PidsLimit}}|{{.NCPU}}|{{.MemTotal}}|{{.DockerRootDir}}').decode().strip().split('|')
        require(len(fields) == 8 and fields[:5] == ['linux', 'x86_64', 'true', 'true', 'true']
                and int(fields[5]) >= 4 and int(fields[6]) >= MIN_MEMORY, 'docker_resource_limits_unavailable')
        return canonical_dir(fields[7])

    def inspect(self, ref):
        return json.loads(self.query('image', 'inspect', ref))[0]

    def run(self, label, image, script, mounts, *, workdir, user, readonly, timeout):
        name = 'streamrec-verify-' + self.output.name.rsplit('-', 1)[-1] + '-' + label
        args = [*self.prefix, 'run', '--rm', '--name', name, '--pull', 'never', '--network', 'none',
                '--no-healthcheck', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                '--cpus', '4', '--memory', '12g', '--memory-swap', '12g', '--pids-limit', '512',
                '--tmpfs', '/tmp:rw,exec,mode=1777,size=1g', '--user', user, '-w', workdir]
        if readonly:
            args.append('--read-only')
        for source, target, ro in mounts:
            require(',' not in str(source), 'unsupported_mount_path')
            args.extend(['--mount', f'type=bind,source={source},target={target}' + (',readonly' if ro else '')])
        args.extend(['--entrypoint', '/usr/bin/env', image, '-i',
                     'PATH=/usr/local/cargo/bin:/usr/local/bin:/usr/bin:/bin', 'HOME=/tmp',
                     'LC_ALL=C', '/bin/sh', '-ec', script])
        with (self.output/(label + '.log')).open('xb') as log:
            try:
                subprocess.run(args, env=ENV, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                # Stop only our uniquely named disposable verification container.
                subprocess.run([*self.prefix, 'stop', '--time', '10', name], env=ENV,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
                raise


RUST = r'''
export CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup CARGO_TARGET_DIR=/work/target
export CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=2 CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0
for name in credentials credentials.toml config config.toml; do
  test ! -e "$CARGO_HOME/$name" && test ! -L "$CARGO_HOME/$name"
done
export SIGNER_POLICY_FIXTURES=$(mktemp -d) SIGNER_CONTRACT_FIXTURES=/work/contract
rustc --version
cargo --version
rustc --version | grep '^rustc 1\.97\.1 '
cargo --version | grep '^cargo 1\.97\.1 '
cargo fmt --all -- --check
cargo tree --locked --offline -p ttl-live-api -e normal,build --target x86_64-unknown-linux-gnu --prefix none --format '{p}|{l}' > /work/dependencies.txt
cargo build --locked --offline --release -p ttl-live-api --bin ttl-live-api
cargo test --locked --offline -p ttl-live-api --lib --bin ttl-live-api --test api
cargo test --locked --offline -p ttl-live-discovery --lib successful_http_envelope_with_refusal_is_not_a_missing_user
test -s /work/contract/engagement.ndjson
cp /work/target/release/ttl-live-api /work/ttl-live-api
chmod 755 /work/ttl-live-api
'''

RECORDER = '''
export PYTHONDONTWRITEBYTECODE=1 RECORDINGS_DIR=/tmp/fixture STATIC_DIR=/src SIGNER_CONTRACT_FIXTURES=/contract
python --version
python -m pip check
python - <<'PY'
import importlib.metadata as m, pathlib, re
for line in pathlib.Path('/src/requirements.lock').read_text().splitlines():
    match = re.match(r'^([\\w-]+)==([^\\s;]+)', line)
    if match:
        assert m.version(match[1]) == match[2], 'Installed dependency differs from lock'
PY
test -s /contract/engagement.ndjson
python -m unittest discover -s tests -p test_signer_wire_contract.py -v
python -m unittest discover -s tests -p 'test_*.py' -v
'''


def verify(args, report):
    require(sys.platform == 'linux' and args.confirm_dedicated_runner, 'dedicated_linux_runner_confirmation_required')
    identity(Path('/etc/machine-id').read_bytes(), args.runner_id, args.protected_host_id)
    report['runner_identity_verified'] = True
    root, scratch = canonical_dir(args.source), canonical_dir(args.scratch)
    require(not root.is_relative_to(scratch) and not scratch.is_relative_to(root), 'source_and_scratch_overlap')
    require(not any((parent/name).exists() for parent in (root, *root.parents)
                    for name in ('recordings', 'backup-control', '.local-signer', '.deployment-snapshots')),
            'production_asset_directory_present')
    report['resources'] = resources(scratch)
    snapshot = exact_source(root, args.revision)
    command([sys.executable, '-B', str(root/'scripts/check_signer_release_tree.py'), args.revision], cwd=root)
    report['revision'] = args.revision
    report['tree'] = git(root, 'rev-parse', 'HEAD^{tree}').decode().strip()
    report['signer_files'] = sum(path.parts[0] == 'signer' for path in snapshot)
    manifest_path = Path(args.inputs).resolve(strict=True)
    require(not manifest_path.is_relative_to(root) and manifest_path.is_file()
            and manifest_path.stat().st_size < 16384, 'invalid_input_manifest')
    manifest = json.loads(manifest_path.read_bytes())
    hashes, bases, ids = recipe_inputs(snapshot, args.revision, manifest)
    report['input_hashes'] = hashes
    output = Path(tempfile.mkdtemp(prefix='streamrec-run-', dir=scratch))
    report['report_directory'] = str(output)
    docker = Docker(output)
    docker_root = docker.preflight()
    report['resources'] = resources(scratch, docker_root)
    report['images'] = {role: verify_image(docker.inspect(bases[role]), docker.inspect(ids[role]), bases[role], ids[role])
                        for role in ROLES}
    report['preflight_passed'] = True
    if args.preflight_only:
        return
    source = output/'source'
    source.mkdir(mode=0o755)
    source.chmod(0o755)
    for path, (data, mode) in snapshot.items():
        dest = source/path
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        for parent in dest.parents:
            if parent == source:
                break
            parent.chmod(0o755)
        dest.write_bytes(data)
        dest.chmod(mode)
    work = output/'work'
    work.mkdir(mode=0o777)
    work.chmod(0o777)  # private parent, writable to capped container UID 0
    contract = work/'contract'
    contract.mkdir(mode=0o777)
    contract.chmod(0o777)
    report['build_started'] = True
    docker.run('rust', ids['builder'], RUST, [(source/'signer', '/src', True), (work, '/work', False)],
               workdir='/src', user='0:0', readonly=False, timeout=5400)
    report['rust_build_and_tests_passed'] = True
    binary = work/'ttl-live-api'
    require(stat.S_ISREG(binary.lstat().st_mode) and 0 < binary.stat().st_size < 256*1024**2, 'invalid_broker_binary')
    report['binary_sha256'] = sha256(binary.read_bytes())
    fixture = contract/'engagement.ndjson'
    require(stat.S_ISREG(fixture.lstat().st_mode) and 0 < fixture.stat().st_size < 4096, 'missing_synthetic_contract')
    report['contract_sha256'] = sha256(fixture.read_bytes())
    inventory = audit((source/'signer/Cargo.lock').read_bytes(), (work/'dependencies.txt').read_text())
    require(not inventory['unknown_metadata'], 'unknown_license_metadata')
    (output/'licenses.json').write_text(json.dumps(inventory, indent=2))
    require(min(shutil.disk_usage(p).free for p in (scratch, docker_root)) >= 8*GIB, 'disk_reserve_exhausted')
    docker.run('runtime', ids['runtime'], 'test "$(id -u)" = 999; test "$(id -g)" = 999; command -v curl; command -v sha256sum; /broker --help',
               [(binary, '/broker', True)], workdir='/tmp', user='999:999', readonly=True, timeout=30)
    report['runtime_cli_passed'] = True
    docker.run('recorder', ids['recorder'], RECORDER, [(source, '/src', True), (contract, '/contract', True)],
               workdir='/src', user='999:999', readonly=True, timeout=1800)
    report['recorder_tests_passed'] = True
    report['verification_passed'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'revision', 'scratch', 'inputs', 'runner-id', 'protected-host-id'):
        parser.add_argument('--'+name, required=True)
    parser.add_argument('--confirm-dedicated-runner', action='store_true')
    parser.add_argument('--preflight-only', action='store_true')
    args = parser.parse_args()
    report = {'preflight_passed': False, 'build_started': False, 'verification_passed': False,
              'canonical_image_built': False, 'distribution_approved': False, 'deployment_authorized': False}
    try:
        verify(args, report)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        report['blocker'] = str(exc) if type(exc) is ValueError and re.fullmatch(r'[a-z_]+', str(exc)) else type(exc).__name__
    if 'report_directory' in report:
        path = Path(report['report_directory'])/'report.json'
        path.write_text(json.dumps(report, indent=2, sort_keys=True)+'\n')
    print(json.dumps(report, sort_keys=True))
    return 0 if report['verification_passed'] or (args.preflight_only and report['preflight_passed']) else 2


if __name__ == '__main__':
    raise SystemExit(main())
