"""Real hardened startup/shutdown smoke for a disposable network-none image.

Run with an empty /tmp fixture and no production mounts. The only HTTP
request is to loopback; no credentials, recorded media or real provider calls.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request


def main() -> int:
    root = Path(os.environ.get('RECORDINGS_DIR', ''))
    if root != Path('/tmp/fixture') or root.is_symlink() or (root.exists() and any(root.iterdir())):
        raise RuntimeError('Candidate smoke requires an empty disposable /tmp/fixture')
    if os.environ.get('STREAMREC_HARDENED') != '1' or os.environ.get('STREAMREC_EGRESS_PROXY') != 'http://127.0.0.1:9':
        raise RuntimeError('Candidate smoke requires hardened mode and an unreachable fixture proxy')
    root.mkdir(mode=0o700, exist_ok=True)
    # /app is the image's runtime directory, not the host checkout.
    # The environment is inherited only from the disposable test container.
    with tempfile.TemporaryFile() as log:
        server = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1',
                                   '--port', '18080', '--lifespan', 'on', '--log-level', 'warning'],
                                  cwd='/app', stdout=log, stderr=subprocess.STDOUT)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    raise RuntimeError('Candidate failed during startup')
                try:
                    with opener.open('http://127.0.0.1:18080/api/health', timeout=1) as response:
                        data = json.load(response)
                        if response.status != 200 or data.get('ok') is not True or any(data.get(k) != 0 for k in ('channels','recordings','active')):
                            raise RuntimeError('Unexpected candidate fixture state')
                        print('Candidate hardened health: HTTP 200, empty fixture')
                        break
                except OSError:
                    time.sleep(.25)
            else:
                raise RuntimeError('Candidate startup deadline exceeded')
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
                    raise RuntimeError('Candidate graceful shutdown timed out')
        if server.returncode not in (0,-15):
            raise RuntimeError('Candidate exited unsuccessfully')
    db_path = root / 'state.sqlite3'
    with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('Candidate shutdown SQLite integrity failed')
        if db.execute("SELECT COUNT(*) FROM entities WHERE kind IN ('channels','recordings')").fetchone()[0] != 0:
            raise RuntimeError('Candidate unexpectedly created production-like data')
    print('Candidate graceful shutdown and SQLite integrity: PASS')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
