#!/usr/bin/env python3
"""Synthetic loopback stress smoke. Run with scripts/run_offline_fixture.py.

Three clips are paused just before exec of real FFmpeg. With the clip lane full,
a real recorder child writes generated video while authenticated range, thumbnail,
readiness and stop routes are exercised. The deadline is a liveness assertion,
not a production latency target. No worker, cloud backend or real URL is used.
"""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

TREE = Path(__file__).resolve().parents[1]
CLIP = {'start_time': 0, 'end_time': 1.5, 'title': 'sample'}
CLIP_LIMIT = 3


def run():
    if {row.partition(':')[0].strip() for row in Path('/proc/net/dev').read_text().splitlines()[2:]} != {'lo'}:
        raise SystemExit('Requires loopback-only namespace or network-none container')
    real_ffmpeg = shutil.which('ffmpeg')
    if not real_ffmpeg or not shutil.which('ffprobe'):
        raise SystemExit('FFmpeg with libx264 and ffprobe required')
    with tempfile.TemporaryDirectory(prefix='streamrec-concurrent-') as folder:
        root = Path(folder)
        record = root/'recordings'; record.mkdir()
        tools = root/'bin'; tools.mkdir()
        os.environ['STREAMREC_WORKLOAD_FIXTURE'] = str(root)
        home = root/'home'; home.mkdir()
        gate = root/'release'
        for tool, program in {
            'yt-dlp': """
import json, os, pathlib, sys
args=sys.argv[1:]
if '-o' not in args:
    print(json.dumps({'is_live':False})); raise SystemExit(0)
out=args[args.index('-o')+1].replace('%(ext)s','mp4')
ffmpeg=os.environ['FIXTURE_FFMPEG']
os.execv(ffmpeg,[ffmpeg,'-nostdin','-v','error','-re','-f','lavfi','-i','testsrc=size=192x108:rate=8','-t','30','-c:v','libx264','-threads','1','-g','4','-pix_fmt','yuv420p','-movflags','frag_keyframe+empty_moov','-flush_packets','1','-n',out])
""",
            'ffmpeg': """
import os, pathlib, sys, time
args=sys.argv[1:]
root=pathlib.Path(os.environ['STREAMREC_WORKLOAD_FIXTURE'])
if '-ss' in args and '-c' in args and args[args.index('-c')+1]=='copy':
    (root/('clip-'+str(os.getpid()))).touch()
    limit=time.monotonic()+20
    while not (root/'release').exists() and time.monotonic()<limit: time.sleep(.01)
    if not (root/'release').exists(): raise SystemExit(90)
ffmpeg=os.environ['FIXTURE_FFMPEG']; os.execv(ffmpeg,[ffmpeg,*args])
""",
        }.items():
            path = tools/tool
            path.write_text('#!'+sys.executable+'\n'+program)
            path.chmod(0o700)
        # Generate once, then copy bytes (never hardlink). Retain/check every original.
        src = root/'seed.mp4'
        subprocess.run([real_ffmpeg,'-nostdin','-v','error','-f','lavfi','-i','testsrc=size=192x108:rate=8',
                        '-t','3','-c:v','libx264','-threads','1','-g','4','-pix_fmt','yuv420p',
                        '-movflags','+faststart','-n',str(src)], check=True, timeout=15)
        data = src.read_bytes(); digest = hashlib.sha256(data).digest()
        now = time.time()
        channel = {'id':'fixture','url':'https://www.youtube.com/@fixture/live','platform':'YouTube',
                   'monitoring':False,'created_at':now,'display_name':'local fixture'}
        rows = {}
        for i in range(5):
            rid = 'row'+str(i)
            fp = record/(rid+'.mp4'); fp.write_bytes(data)
            rows[rid] = dict(id=rid,channel_id='fixture',url=channel['url'],platform='YouTube',status='completed',
                             filename=fp.name,filepath=str(fp),bytes=len(data),created_at=now,duration_seconds=3.0)
        state = record/'state.json'
        state.write_text(json.dumps({'channels':{'fixture':channel},'recordings':rows,
                                     'settings':{'auto_retry':False,'minimum_free_gib':0,'pi_mode':False}}))
        state.chmod(0o600)
        env = {**os.environ,'RECORDINGS_DIR':str(record),'HOME':str(home),'STATIC_DIR':str(TREE),
               'STREAMREC_BACKUP_SOCKET':str(root/'nonexistent.sock'),'STREAMREC_HARDENED':'1',
               'STREAMREC_EGRESS_PROXY':'http://127.0.0.1:9','FIXTURE_FFMPEG':real_ffmpeg,
               'PATH':str(tools)+os.pathsep+os.environ['PATH']}
        token = ''
        with socket.socket() as listener, tempfile.TemporaryFile() as log:
            listener.bind(('127.0.0.1',0)); listener.listen(16)
            origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = subprocess.Popen([sys.executable,'-m','uvicorn','main:app','--fd',str(listener.fileno()),
                                       '--lifespan','on','--log-level','warning'],cwd=TREE,env=env,
                                      pass_fds=(listener.fileno(),),stdout=log,stderr=log)

            def req(path, method='GET', payload=None, *, expect=200, raw=False, headers=None):
                hdr = {'Origin': origin, **(headers or {})}
                if token:
                    hdr['Authorization'] = 'Bearer '+token
                if payload is not None:
                    hdr['Content-Type'] = 'application/json'
                request = urllib.request.Request(origin+path,None if payload is None else json.dumps(payload).encode(),
                                                 hdr,method=method)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    result = opener.open(request,timeout=25)
                except urllib.error.HTTPError as error:
                    result = error
                with result:
                    body = result.read()
                    if result.status != expect:
                        raise AssertionError((path,expect,result.status,body[:160]))
                    return body if raw else json.loads(body)

            def wait_for(operation, deadline, label):
                end = time.monotonic()+deadline
                while time.monotonic() < end:
                    if operation():
                        return
                    time.sleep(.075)
                raise RuntimeError('Timed out waiting for '+label)

            try:
                def started():
                    if server.poll() is not None:
                        raise RuntimeError('Fixture startup failed')
                    try:
                        return req('/api/health')['ok']
                    except OSError:
                        return False
                wait_for(started,15,'loopback startup')
                password = secrets.token_urlsafe(18)
                token = req('/api/account','POST',{'username':'workload-fixture','password':password,
                                                   'confirm_password':password})['token']
                live_id = req('/api/channels/fixture/record','POST')['rec_id']
                # Growth must be observed in the private staging tree before issuing stop.
                wait_for(lambda: any(p.is_file() and p.stat().st_size > 2000 and p.name not in {r['filename'] for r in rows.values()}
                                     for p in record.rglob('*.mp4')),12,'written live media')
                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                    cuts = [pool.submit(req,f'/api/recordings/row{i}/cut','POST',CLIP) for i in range(CLIP_LIMIT)]
                    try:
                        wait_for(lambda: len(list(root.glob('clip-*'))) == CLIP_LIMIT,10,'three concurrent clip processes')
                        before = req('/api/operations/readiness')
                        assert before['batch']['clips_active'] == CLIP_LIMIT and before['ready'], before
                        req('/api/recordings/row3/cut','POST',CLIP,expect=429)
                        reads = [pool.submit(req,'/api/preview/row4',expect=206,raw=True,
                                             headers={'Range':'bytes=0-127'}) for _ in range(3)]
                        images = [pool.submit(req,'/api/recordings/row4/thumbnail',raw=True) for _ in range(3)]
                        start = time.monotonic()
                        assert req('/api/channels/fixture/stop','POST')['ok']
                        stop_ms = (time.monotonic()-start)*1000
                        assert stop_ms < 5000, 'Stop blocked by clip lane'
                        assert not any(f.done() for f in cuts), 'Clip overlap barrier failed'
                        for f in reads:
                            assert f.result(timeout=8) == data[:128]
                        frames = [f.result(timeout=12) for f in images]
                        assert frames[0].startswith(b'\xff\xd8') and all(x==frames[0] for x in frames)
                    finally:
                        gate.touch()
                    outputs = [f.result(timeout=15)['clip_id'] for f in cuts]
                    assert len(set(outputs)) == CLIP_LIMIT
                wait_for(lambda: req('/api/operations/maintenance')['finalizing_recordings']==0 and
                         req('/api/health')['active']==0,15,'capture finalization')
                view = req('/api/recordings/'+live_id+'/viewers')
                assert view['playable'], view['status']
                assert all(hashlib.sha256(Path(row['filepath']).read_bytes()).digest()==digest for row in rows.values())
                report = dict(result='pass', held_clips=CLIP_LIMIT, clip_overflow_http=429,
                              range_requests=len(reads), thumbnail_requests=len(images),
                              identical_frames=True, stop_response_ms=round(stop_ms,2),
                              capture_playable_after_stop=True, unchanged_originals=len(rows))
            finally:
                gate.touch()
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=35)
                    except subprocess.TimeoutExpired:
                        server.kill(); server.wait(timeout=5)
                        raise
        with sqlite3.connect((record/'state.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
            ids={row[0] for row in db.execute("SELECT id FROM entities WHERE kind='recordings'")}
            assert ids == set(rows)|set(outputs)|{live_id}, 'Lost or duplicate rows after shutdown'
            assert db.execute('PRAGMA integrity_check').fetchall()==[('ok',)]
        print(json.dumps({**report,'persisted_rows':len(ids)}))


if __name__ == '__main__':
    run()
