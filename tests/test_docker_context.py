"""The closed Docker build context must include every explicit COPY input."""
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DockerContextTests(unittest.TestCase):
    def test_recorder_and_proxy_copy_inputs_are_allowlisted(self):
        rules = [line.strip() for line in (ROOT / '.dockerignore').read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith('#')]
        self.assertEqual(rules[0], '*')
        allowed = {rule[1:] for rule in rules if rule.startswith('!')}
        # Keep this a flat, explicit allowlist: credentials, recordings and
        # deployment snapshots must never enter the build context by glob.
        for name in allowed:
            self.assertEqual(Path(name).name, name)
            self.assertFalse(any(char in name for char in '*?[]/\\'))
            self.assertTrue((ROOT / name).is_file(), name)
        for recipe in ('Dockerfile', 'Dockerfile.ingress', 'Dockerfile.egress'):
            for line in (ROOT / recipe).read_text().splitlines():
                if not line.startswith('COPY '):
                    continue
                inputs = shlex.split(line)[1:-1]
                self.assertTrue(inputs, (recipe,line))
                for name in inputs:
                    self.assertIn(name, allowed, f'{recipe}: missing context input {name}')
                    self.assertTrue((ROOT / name).is_file(), name)

    @unittest.skipUnless(shutil.which('dpkg') and Path('/bin/sh').is_file(),
                         'Debian version comparison requires dpkg and POSIX shell')
    def test_proxy_security_floors_fail_closed_without_host_package_changes(self):
        floors = {
            'libzstd1': '1.5.7+dfsg-1+deb13u1',
            'libssl3t64': '3.5.10-1~deb13u1',
            'openssl': '3.5.10-1~deb13u1',
            'openssl-provider-legacy': '3.5.10-1~deb13u1',
            'login.defs': '1:4.17.4-2+deb13u1',
            'passwd': '1:4.17.4-2+deb13u1',
        }
        upgrade = 'install -y --no-install-recommends --only-upgrade ' + ' '.join(floors)
        with tempfile.TemporaryDirectory() as folder:
            bindir = Path(folder)

            def stub(name, code):
                path = bindir / name
                path.write_text('#!/bin/sh\nset -eu\n' + code + '\n')
                path.chmod(0o700)

            # All modifying commands are fake, with a PATH containing only
            # these stubs. The real dpkg is used solely as a version comparator.
            stub('apt-get', f'case "$*" in update|"{upgrade}"|'
                 '"install -y --no-install-recommends squid") '
                 'test "${FAIL_APT:-0}" = 0 ;; *) exit 99 ;; esac')
            stub('rm', 'test "$1" = -rf && test "$2" = "/var/lib/apt/lists/*" '
                 '&& test "$#" = 2')
            stub('dpkg', 'test "$#" = 4 && test "$1" = --compare-versions '
                 '&& test "$3" = ge\nexec ' + shlex.quote(shutil.which('dpkg')) + ' "$@"')
            stub('dpkg-query', 'test "$#" = 3 && test "$1" = -W '
                 '&& test "$2" = \'-f=${Version}\'\n'
                 'if [ "$3" = "${FAULT_PACKAGE:-}" ]; then\n'
                 '    if [ "$FAULT_KIND" = missing ]; then exit 1; fi\n'
                 '    printf 0; exit 0\nfi\ncase "$3" in\n' +
                 '\n'.join(f'    {name}) printf "%s%s" {shlex.quote(version)} "${{NEWER:-}}" ;;'
                           for name, version in floors.items()) + '\n    *) exit 99 ;;\nesac')

            def run(command, **env):
                # Disable pathname expansion so the fake cleanup never even
                # enumerates host APT lists.
                return subprocess.run(['/bin/sh', '-fec', command], cwd=folder,
                                      env={'PATH': folder, **env},
                                      capture_output=True, timeout=5).returncode

            for recipe in ('Dockerfile.ingress', 'Dockerfile.egress'):
                commands = (ROOT / recipe).read_text().replace('\\\n', ' ').splitlines()
                upgrades = [line[4:] for line in commands
                            if line.startswith('RUN ') and '--only-upgrade' in line]
                self.assertEqual(len(upgrades), 1, recipe)
                command = upgrades[0]
                with self.subTest(recipe=recipe):
                    for name, version in floors.items():
                        self.assertIn(f'{name}={version}', command)
                    self.assertEqual(run(command), 0)
                    self.assertEqual(run(command, NEWER='+fixture1'), 0)
                    self.assertNotEqual(run(command, FAIL_APT='1'), 0)
                for name in floors:
                    for fault in ('missing', 'old'):
                        with self.subTest(recipe=recipe, package=name, fault=fault):
                            self.assertNotEqual(run(command, FAULT_PACKAGE=name,
                                                    FAULT_KIND=fault), 0)
