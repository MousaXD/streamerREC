"""Internal disposable-volume fixture used by rehearse_upgrade.py only."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

from snapshot_database import snapshot_database
from verify_continuity import compare

ROOT=Path('/recordings')
MARKER=ROOT/'.upgrade-fixture'
MEDIA=ROOT/'fixture.mp4'
PASSWORD='disposable-upgrade-fixture-only'


def seed(nonce):
    if any(ROOT.iterdir()):
        raise RuntimeError('Expected empty disposable fixture volume')
    MARKER.write_text(nonce,encoding='ascii')
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc=size=160x90:rate=5',
                    '-t','2','-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-n',str(MEDIA)],check=True,timeout=20)
    sys.path.insert(0,'/app')
    import main
    channel={'id':'fixture-channel','url':'https://www.tiktok.com/@fixture/live','platform':'TikTok',
             'display_name':'Fixture','username':'fixture','monitoring':False,'created_at':100}
    main.channels[channel['id']]=channel
    main.settings.update(record_on_add=False,backup_auto=False,retention_days=0)
    raw=MEDIA.read_bytes(); digest=hashlib.md5(raw,usedforsecurity=False).hexdigest()
    common={'channel_id':channel['id'],'url':channel['url'],'platform':'TikTok','status':'completed',
            'created_at':100,'started_at':100,'ended_at':102,'duration_seconds':2,'bytes':len(raw),
            'account_username':'fixture','account_display_name':'Fixture','viewer_samples':[{'seconds':1,'viewers':9}],
            'tags':['fixture-tag'],'collections':['fixture-collection'],'transcript':[{'start':0,'end':1,'text':'fixture transcript'}]}
    local={**common,'id':'fixture-local','filepath':str(MEDIA),'filename':MEDIA.name}
    remote={**common,'id':'fixture-remote','filepath':str(ROOT/'remote.mp4'),'filename':'remote.mp4'}
    for rec in (local,remote):
        metadata=main._backup_metadata(rec)
        base='StreamRec/TikTok/fixture/'+rec['id']+'/'+digest
        ref={'destination':'fixture:synthetic','media':base+'/'+rec['filename'],'metadata':base+'/recording.json',
             'md5':digest,'bytes':len(raw),'verified_at':1}
        body=json.dumps({'schema':1,'media':ref['media'],'md5':digest,'bytes':len(raw),'recording':metadata},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
        ref.update(metadata_md5=hashlib.md5(body,usedforsecurity=False).hexdigest(),metadata_bytes=len(body))
        rec['backup']=ref
        rec['backup_copies']=[{**ref,'destination':'fixture:secondary'}]
        main.recordings[rec['id']]=rec
    if not main._save_state_sync(durable=True): raise RuntimeError('Fixture seed state failed')
    (ROOT/'fixture.sha256').write_text(hashlib.sha256(raw).hexdigest(),encoding='ascii')


def exercise(phase):
    # The volume contains only generated media and fixture credentials. All
    # requests use the private loopback interface inside network-none Docker.
    server=subprocess.Popen([sys.executable,'-m','uvicorn','main:app','--host','127.0.0.1','--port','18765','--log-level','warning'],cwd='/app',stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    token=None
    def req(path, *, method='GET', body=None, expected=200, raw=False, auth=True):
        headers={'Content-Type':'application/json'}
        if auth and token: headers['Authorization']='Bearer '+token
        if raw: headers['Range']='bytes=0-63'
        request=urllib.request.Request('http://127.0.0.1:18765'+path,method=method,headers=headers,data=json.dumps(body).encode() if body is not None else None)
        try:
            with opener.open(request,timeout=5) as response: status=response.status;data=response.read()
        except urllib.error.HTTPError as exc: status=exc.code;data=exc.read()
        if status!=expected: raise RuntimeError(f'Unexpected fixture HTTP status {status} for {path}')
        return data if raw else json.loads(data)
    try:
        for _ in range(80):
            if server.poll() is not None: raise RuntimeError('Fixture server exited')
            try: health=req('/api/health',auth=False);break
            except OSError: time.sleep(.15)
        else: raise RuntimeError('Fixture server did not start')
        assert health['ok'] and health['active']==0 and health['channels']==1 and health['recordings']==2
        req('/api/recordings',expected=401,auth=False)
        body={'username':'fixture','password':PASSWORD}
        route='/api/account/login'
        if phase=='legacy': route='/api/account';body['confirm_password']=PASSWORD
        token=req(route,method='POST',body=body,auth=False)['token']
        rows=req('/api/recordings');assert {r['id'] for r in rows}=={'fixture-local','fixture-remote'}
        channels=req('/api/channels');assert len(channels)==1 and not channels[0]['monitoring']
        library=req('/api/library')['accounts'];assert sum(a['recordings'] for a in library)==2 and sum(a['backup_only'] for a in library)==1
        assert req('/api/preview/fixture-local',expected=206,raw=True)==MEDIA.read_bytes()[:64]
        assert not (ROOT/'remote.mp4').exists()
        if phase=='candidate':
            page=req('/api/library/page?page_size=1');assert page['total']==2 and len(page['recordings'])==1
            gate=req('/api/operations/maintenance');assert not gate['enabled']
            gate=req('/api/operations/maintenance',method='POST',body={'enabled':True,'confirm':True,'expected_generation':gate['generation']})
            assert gate['enabled'] and gate['ready']
            gate=req('/api/operations/maintenance',method='POST',body={'enabled':False,'confirm':True,'expected_generation':gate['generation']})
            assert not gate['enabled']
        print(f'{phase}: authenticated library, receipt entries and local playback PASS',flush=True)
    finally:
        server.terminate()
        try: server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill();server.wait();raise RuntimeError('Fixture shutdown timed out')
    if server.returncode not in (0,-15):raise RuntimeError('Fixture shutdown failed')
    assert hashlib.sha256(MEDIA.read_bytes()).hexdigest()==(ROOT/'fixture.sha256').read_text(encoding='ascii')
    summary=snapshot_database(ROOT/'state.sqlite3',ROOT/(phase+'.sqlite3'))
    assert summary['recordings']==2 and summary['backup_receipts']==2 and summary['active']==0
    if phase!='legacy':
        result=compare(ROOT/'legacy.sqlite3',ROOT/(phase+'.sqlite3'))
        assert result['identity_continuity_ok'],result
        print(f'{phase}: SQLite and all original receipt identities preserved; media SHA256 unchanged',flush=True)


if __name__=='__main__':
    phase=sys.argv[1];nonce=os.environ.get('STREAMREC_UPGRADE_FIXTURE','')
    if phase not in ('legacy','candidate','rollback') or len(nonce)!=32 or os.environ.get('RECORDINGS_DIR')!=str(ROOT) or os.environ.get('STREAMREC_EGRESS_PROXY')!='http://127.0.0.1:9':
        raise RuntimeError('Disposable isolated fixture required')
    if phase=='legacy':seed(nonce)
    elif not MARKER.is_file() or MARKER.read_text(encoding='ascii')!=nonce:raise RuntimeError('Fixture ownership not established')
    exercise(phase)
