#!/usr/bin/env python3
"""Run the existing account-changing browser fixture on a wholly new test account."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def wait_for(url, process, opener):
    for _ in range(60):
        if process.poll() is not None:
            break
        try:
            with opener.open(url, timeout=1) as response:
                return json.load(response)
        except OSError:
            time.sleep(.2)
    raise RuntimeError('Disposable server did not become available')


def main():
    interfaces = {line.partition(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]}
    if interfaces != {'lo'}:
        raise SystemExit('Use the loopback-only run_offline_fixture.py wrapper')
    with tempfile.TemporaryDirectory(prefix='streamrec-account-fixture-') as work, tempfile.TemporaryFile() as server_log, tempfile.TemporaryFile() as browser_log:
        root = Path(work)
        state = root/'recordings'
        state.mkdir()
        env = dict(os.environ, RECORDINGS_DIR=str(state), STREAMREC_HARDENED='1',
                   STREAMREC_EGRESS_PROXY='http://127.0.0.1:9',
                   STREAMREC_BACKUP_SOCKET=str(root/'worker-disconnected.sock'))
        server = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--host','127.0.0.1',
                                   '--port','18080','--log-level','warning'], cwd=ROOT,env=env,
                                  stdout=server_log, stderr=server_log)
        browser = None
        try:
            origin = 'http://127.0.0.1:18080'
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            assert wait_for(origin+'/api/health', server, opener)['recordings'] == 0
            req = urllib.request.Request(origin+'/api/account',data=json.dumps({
                'username':'fixture', 'password':'fixture-passphrase-123',
                'confirm_password':'fixture-passphrase-123',
            }).encode(), headers={'Content-Type':'application/json','Origin':origin})
            with opener.open(req, timeout=5) as response:
                assert response.status == 200
            with socket.socket() as next_port:
                next_port.bind(('127.0.0.1', 0))
                port = next_port.getsockname()[1]
            browser = subprocess.Popen([os.environ.get('CHROME_BIN','google-chrome'), '--headless',
                                        '--disable-background-networking','--disable-gpu','--no-sandbox',
                                        '--no-first-run','--no-default-browser-check',
                                        '--remote-debugging-address=127.0.0.1',
                                        f'--remote-debugging-port={port}',f'--user-data-dir={root/"browser"}','about:blank'],
                                        stdout=browser_log, stderr=browser_log)
            wait_for(f'http://127.0.0.1:{port}/json/list', browser, opener)
            subprocess.run(['node',str(ROOT/'tests/smoke_account_browser.mjs'),str(port)],cwd=ROOT,check=True,timeout=90)
        finally:
            for proc in (browser, server):
                if proc and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        proc.kill(); proc.wait(timeout=5)


if __name__ == '__main__':
    main()
