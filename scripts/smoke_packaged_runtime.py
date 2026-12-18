#!/usr/bin/env python3
"""Smoke the Docker COPY manifest as a standalone source package, not an OCI build.

Run only through run_offline_fixture.py or an equivalent loopback-only namespace.
Use a synthetic account created inside a new temporary directory.
"""
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def smoke(tree: Path):
    if {line.partition(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]} != {'lo'}:
        raise SystemExit('requires a loopback-only test namespace')
    rows = [line for line in (tree/'Dockerfile').read_text().splitlines() if line.startswith('COPY main.py ')]
    assert len(rows) == 1
    parts = shlex.split(rows[0])
    assert parts[-1] == './'
    for name in parts[1:-1]:
        assert Path(name).name == name and (tree/name).is_file() and not (tree/name).is_symlink()
    with tempfile.TemporaryDirectory(prefix='streamrec-packaged-') as tmp:
        root = Path(tmp); runtime = root/'runtime'; runtime.mkdir()
        records = root/'recordings'; records.mkdir()
        for name in parts[1:-1]:
            shutil.copy2(tree/name, runtime/name)
        # Avoid checkout source on the process import path. Include dependency
        # directories if explicit PYTHONPATH supplied them separately.
        pkg_paths = [str(Path(p).resolve()) for p in os.environ.get('PYTHONPATH','').split(os.pathsep) if p]
        pkg_paths = [p for p in pkg_paths if Path(p) != tree and not (Path(p)/'main.py').exists()]
        env = dict(os.environ, RECORDINGS_DIR=str(records), PYTHONPATH=os.pathsep.join(pkg_paths),
                   STREAMREC_HARDENED='1', STREAMREC_EGRESS_PROXY='http://127.0.0.1:9',
                   STREAMREC_BACKUP_SOCKET=str(root/'worker-disconnected.sock'))
        with socket.socket() as listener, tempfile.TemporaryFile() as log:
            listener.bind(('127.0.0.1', 0)); listener.listen(16)
            host = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = subprocess.Popen([sys.executable, '-m', 'uvicorn','main:app','--fd',str(listener.fileno()),
                                       '--lifespan','on','--log-level','warning'],
                                      cwd=runtime, env=env, stdout=log, stderr=log, pass_fds=(listener.fileno(),))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

            def api(path, payload=None):
                req = urllib.request.Request(host+path, None if payload is None else json.dumps(payload).encode(),
                                             {'Content-Type':'application/json','Origin':host})
                with opener.open(req, timeout=2) as response:
                    return response.status, json.load(response)

            try:
                deadline = time.monotonic() + 15
                while True:
                    try:
                        status, data = api('/api/health')
                        break
                    except OSError:
                        if time.monotonic() >= deadline or server.poll() is not None:
                            log.seek(0)
                            raise RuntimeError(log.read().decode('utf-8','replace')[-2500:]) from None
                        time.sleep(.2)
                assert status == 200 and data['ok'] is True and data['recordings'] == data['channels'] == 0
                try:
                    api('/api/operations/readiness')
                except urllib.error.HTTPError as err:
                    assert err.code == 401
                else:
                    raise AssertionError('readiness exposed without account')
                password = secrets.token_urlsafe(18)
                status, _ = api('/api/account', {'username': 'offline-fixture','password':password,
                                                 'confirm_password':password})
                assert status == 200
                status, body = api('/api/operations/readiness')
                assert status == 200 and body['ready'] and body['metadata']['owner_current']
                assert body['batch']['backup_worker'] == 'socket_absent'
                assert body['loops']['channel_monitor']['state'] == 'running'
                print('Standalone runtime files, hardened health, readiness auth and login: PASS')
                # Uvicorn drains streams before invoking shutdown. A connected
                # dashboard must leave time to finalize active recordings.
                with opener.open(host+'/api/operations/events', timeout=10) as feed:
                    assert feed.readline().strip() == b'event: invalidate'
                    server.terminate()
                    server.wait(timeout=10)
                print('Graceful shutdown with an open dashboard: PASS')
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=35)
                    except subprocess.TimeoutExpired:
                        server.kill(); server.wait(timeout=5)
                        raise
        assert server.returncode in (0, -15)
        with sqlite3.connect((records/'state.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
            assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            assert db.execute("SELECT count(*) FROM entities WHERE kind IN ('channels','recordings')").fetchone() == (0,)
        print('Graceful shutdown and persisted SQLite integrity: PASS')


if __name__ == '__main__':
    smoke(Path(__file__).resolve().parents[1])
