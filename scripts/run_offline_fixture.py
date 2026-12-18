#!/usr/bin/env python3
"""Linux-only disposable test runner: empty HOME, empty state, loopback only.

Run from the source checkout with the intended Python and dependencies active.
Examples: python scripts/run_offline_fixture.py -- python -m unittest discover -s tests
          python scripts/run_offline_fixture.py -- node tests/smoke_frontend_design.mjs
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def inside(original_identity, command):
    import fcntl
    import socket
    import struct
    if os.readlink('/proc/self/ns/net') == original_identity:
        raise RuntimeError('Network namespace did not change')
    if {line.partition(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]} != {'lo'}:
        raise RuntimeError('Fixture namespace must contain only loopback')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as fd:
        data = fcntl.ioctl(fd, 0x8913, struct.pack('16sh', b'lo', 0))
        flags = struct.unpack_from('h', data, 16)[0]
        fcntl.ioctl(fd, 0x8914, struct.pack('16sh', b'lo', flags | 1))
    # Refuse any shell evaluation of an argument.
    os.execvp(command[0], command)


def main(args):
    if len(args) >= 3 and args[0] == '--in-netns':
        inside(args[1], args[2:])
    if len(args) < 2 or args[0] != '--':
        raise SystemExit(__doc__)
    if not sys.platform.startswith('linux') or not shutil.which('unshare'):
        raise SystemExit('Linux unshare is needed; use the existing Docker network-none CI instructions instead')
    cwd = Path.cwd()
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix='streamrec-offline-') as tmp:
        root = Path(tmp)
        for name in ('home', 'recordings', 'tmp'):
            (root / name).mkdir(mode=0o700)
        (root / 'rclone.conf').touch(mode=0o600)
        safe = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'PYTHONPATH', 'CHROME_BIN') if key in os.environ}
        safe.update(HOME=str(root/'home'), TMPDIR=str(root/'tmp'),
                    RECORDINGS_DIR=str(root/'recordings'), RCLONE_CONFIG=str(root/'rclone.conf'),
                    STREAMREC_BACKUP_SOCKET=str(root/'worker-disconnected.sock'),
                    PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1')
        return subprocess.run([
            'unshare', '--user', '--map-root-user', '--net',
            sys.executable, str(script), '--in-netns', os.readlink('/proc/self/ns/net'), *args[1:],
        ], cwd=cwd, env=safe).returncode


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
