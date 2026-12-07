"""Read-only release checks; never activate maintenance, stop, deploy or retag.

Even a passing check is advisory. Authenticated runtime maintenance status and
operator coordination are required immediately before any service replacement.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess

try:
    from . import build_candidate as images
except ImportError:
    import build_candidate as images

ROOT = Path(__file__).resolve().parents[1]
STATE_PROBE = r'''
import json, sqlite3, urllib.request
from pathlib import Path
p = Path('/recordings/state.sqlite3')
if p.is_symlink() or not p.is_file(): raise ValueError('Unsafe database')
db = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True, timeout=3)
db.execute('BEGIN')
integrity = db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
active = receipts = recordings = 0
for (payload,) in db.execute("SELECT payload FROM entities WHERE kind='recordings'"):
    r = json.loads(payload)
    recordings += 1
    active += r.get('status') in ('starting', 'recording')
    receipts += bool(r.get('backup'))
pending = sum(json.loads(p[0]).get('state') not in ('completed','cancelled') for p in db.execute('SELECT payload FROM jobs'))
row = db.execute("SELECT payload FROM entities WHERE kind='settings' AND id='_maintenance_drain'").fetchone()
gate = json.loads(row[0]) if row else None
drain = isinstance(gate,dict) and gate.get('enabled') is True and type(gate.get('generation')) is int and gate['generation'] >= 0
db.close()
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8080/api/health', timeout=3) as response:
    health = json.load(response)
print(json.dumps({'integrity':integrity,'db_active':active,'recordings':recordings,'receipts':receipts,'pending_jobs':pending,'durable_drain':drain,'runtime_healthy':health.get('ok') is True,'runtime_active':health.get('active')}))
'''


def command_json(*args):
    result = subprocess.run(args, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=True, timeout=30)
    return json.loads(result.stdout)


def worker_response(op):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(str(ROOT/'backup-control'/'worker.sock'))
        client.sendall(json.dumps({'op':op}).encode()+b'\n')
        with client.makefile('rb') as stream:
            data = json.loads(stream.readline(65537))
    if not isinstance(data,dict) or data.get('ok') is not True:
        raise ValueError('Worker response unavailable')
    return data


def worker_capability(data):
    """Only the legacy-safe ping may discover the worker protocol."""
    return isinstance(data,dict) and type(data.get('worker_status_protocol')) is int and data['worker_status_protocol']==1


WORKER_SOURCES=('backup_worker.py','offline_transcription.py','recording_library.py','transcript_tools.py')


def expected_worker_fingerprint(revision):
    checksum=hashlib.sha256()
    for name in WORKER_SOURCES:
        payload=images.source(revision,name)
        if not 0<len(payload)<=1024*1024:
            raise ValueError('Unexpected worker source size')
        checksum.update(name.encode('ascii')+b'\0')
        checksum.update(len(payload).to_bytes(8,'big'))
        checksum.update(payload)
    return checksum.hexdigest()


def assess_worker(data, expected):
    if not isinstance(data,dict) or type(data.get('protocol_version')) is not int or data['protocol_version']!=1:
        return 'unavailable',None
    digest=data.get('source_fingerprint')
    if not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):
        return 'unavailable',None
    busy=data.get('busy')
    if not isinstance(busy,dict) or any(type(busy.get(k)) is not bool for k in ('transfer','transcription','playback')):
        return 'unavailable',None
    source='matches_candidate' if digest==expected else 'different_source'
    active=data.get('active_work_requests')
    # Older workers report only three lock states, not a blocked discovery,
    # catalog, or response send. An idle-looking legacy sample is unknown.
    if any(busy[k] for k in ('transfer','transcription','playback')):
        return source,False
    if type(active) is not int or not 0<=active<=5:
        return source,None
    return source,active==0


def probe_worker(rev):
    # Old workers execute age-based staging deletion before dispatching
    # unknown operations and transcription_status. Never probe either on an
    # unidentified worker. Legacy ping bypasses that dispatcher entirely.
    transfer_idle=False
    transcription_idle=None
    identity,all_idle='unavailable',None
    try:
        ping=worker_response('ping')
        transfer_idle=ping.get('busy') is False
        if worker_capability(ping):
            status=worker_response('worker_status')
            identity,all_idle=assess_worker(status,expected_worker_fingerprint(rev))
            if identity!='unavailable':
                transfer_idle=transfer_idle and status['busy']['transfer'] is False
                transcription_idle=status['busy']['transcription'] is False
    except (OSError,ValueError,TypeError,subprocess.SubprocessError):
        pass
    return transfer_idle,transcription_idle,identity,all_idle


def recorder_isolation(container, networks, root=ROOT):
    host = container.get('HostConfig') or {}
    mounts = {m.get('Destination'):m for m in container.get('Mounts',[])}
    return (host.get('ReadonlyRootfs') is True and 'ALL' in (host.get('CapDrop') or [])
            and any(opt in ('no-new-privileges:true','no-new-privileges') for opt in (host.get('SecurityOpt') or []))
            and not host.get('Privileged') and not host.get('CapAdd') and not host.get('PortBindings')
            and len(networks)==1 and networks[0].get('Internal') is True and networks[0].get('Driver')=='bridge'
            and set(mounts)=={'/recordings','/backup-control'}
            and all(m.get('Type')=='bind' for m in mounts.values())
            and mounts['/recordings'].get('RW') is True and mounts['/backup-control'].get('RW') is False
            and Path(mounts['/recordings'].get('Source','')).resolve()==(root/'recordings').resolve()
            and Path(mounts['/backup-control'].get('Source','')).resolve()==(root/'backup-control').resolve())


def blockers(state, *, isolated, rollback_matches, candidate_verified, disk_free, backup_idle, transcription_idle):
    reasons=[]
    if not isolated: reasons.append('recorder_isolation_unverified')
    if not rollback_matches: reasons.append('running_image_not_preserved_rollback')
    if not candidate_verified: reasons.append('candidate_unverified')
    if disk_free < images.MIN_FREE_BYTES: reasons.append('disk_headroom_below_20_gib')
    if state.get('integrity') is not True or state.get('runtime_healthy') is not True:
        reasons.append('state_or_health_unverified')
    if type(state.get('runtime_active')) is not int or state['runtime_active'] != 0 or type(state.get('db_active')) is not int or state['db_active'] != 0:
        reasons.append('active_or_unverified_recordings')
    if type(state.get('pending_jobs')) is not int or state['pending_jobs'] != 0:
        reasons.append('pending_or_unverified_backup_jobs')
    if not backup_idle: reasons.append('backup_worker_busy_or_unavailable')
    if not transcription_idle: reasons.append('transcription_busy_or_unavailable')
    if state.get('durable_drain') is not True: reasons.append('durable_drain_not_confirmed')
    return reasons


def check(candidate_revision, rollback_image, rollback_revision):
    rev = images.revision(candidate_revision)
    base_rev = images.revision(rollback_revision)
    if not images._TAG.fullmatch(rollback_image) or rollback_image==images.IMAGE+':latest':
        raise ValueError('Explicit preserved rollback tag required')
    candidate_tag = images.IMAGE+':candidate-'+rev[:7]
    base = images.inspect(rollback_image)
    candidate = images.inspect(candidate_tag)
    candidate_verified=False
    if base and candidate:
        try:
            base_files, files = images.check_build_contract(base_rev,rev)
            images.verify_image_contract(base,candidate,rev)
            images.verify_files(rollback_image,base_rev,base_files)
            images.verify_files(candidate_tag,rev,files)
            candidate_verified=True
        except (ValueError,OSError,subprocess.SubprocessError):
            pass
    container=command_json('docker','inspect','streamrec')[0]
    names=list((container.get('NetworkSettings') or {}).get('Networks') or {})
    networks=command_json('docker','network','inspect',*names) if names else []
    isolation=recorder_isolation(container,networks)
    rollback_matches=bool(base and base.get('Id')==container.get('Image'))
    state=command_json('docker','exec','streamrec','python','-c',STATE_PROBE)
    transfer_idle,transcription_idle,identity,all_idle=probe_worker(rev)
    free=shutil.disk_usage(ROOT).free
    reasons=blockers(state,isolated=isolation,rollback_matches=rollback_matches,candidate_verified=candidate_verified,
                     disk_free=free,backup_idle=transfer_idle,transcription_idle=transcription_idle)
    if identity!='matches_candidate': reasons.append('host_worker_candidate_source_not_confirmed')
    if all_idle is not True: reasons.append('all_host_worker_activity_not_confirmed_idle')
    # Persisted gate alone cannot prove the running image enforces it; nor
    # does this sample lock out authenticated mutations or host-worker calls.
    return {'candidate':candidate_tag,'candidate_verified':candidate_verified,'rollback_matches':rollback_matches,
            'isolation_verified':isolation,'disk_free_bytes':free,'state':state,'backup_idle':transfer_idle,
            'transcription_idle':transcription_idle,'worker_source_status':identity,
            'worker_all_activity_idle':all_idle,'blockers':reasons,
            'deployment_authorized':False,'requires_runtime_gate_and_operator_confirmation':True}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-revision',required=True)
    parser.add_argument('--rollback-image',required=True)
    parser.add_argument('--rollback-revision',required=True)
    args=parser.parse_args()
    try:
        report=check(args.candidate_revision,args.rollback_image,args.rollback_revision)
        print(json.dumps(report,sort_keys=True))
        return 2 if report['blockers'] else 0
    except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError):
        print(json.dumps({'deployment_authorized':False,'blockers':['preflight_unverified']}))
        return 2


if __name__=='__main__':
    raise SystemExit(main())
