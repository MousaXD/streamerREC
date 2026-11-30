"""Rehearse legacy -> candidate -> legacy on an exclusively created fixture volume.

No production mounts, ports, images retagged, services stopped or user data read.
Only the uniquely named disposable volume created by this invocation is removed.
"""
import argparse
from pathlib import Path
import subprocess
import uuid

try:
    from . import build_candidate as images
except ImportError:
    import build_candidate as images

ROOT=Path(__file__).resolve().parents[1]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base-image',required=True);p.add_argument('--base-revision',required=True);p.add_argument('--candidate-revision',required=True)
    args=p.parse_args()
    if not images._TAG.fullmatch(args.base_image) or args.base_image==images.IMAGE+':latest':raise ValueError('Preserved base tag required')
    rev=images.revision(args.candidate_revision);base_rev=images.revision(args.base_revision)
    tag=images.IMAGE+':candidate-'+rev[:7]
    base,candidate=images.inspect(args.base_image),images.inspect(tag)
    if not base or not candidate:raise ValueError('Local verified images required')
    base_files,files=images.check_build_contract(base_rev,rev)
    images.verify_image_contract(base,candidate,rev)
    images.verify_files(args.base_image,base_rev,base_files);images.verify_files(tag,rev,files)
    nonce=uuid.uuid4().hex;volume='streamrec-upgrade-fixture-'+nonce
    if subprocess.run(['docker','volume','inspect',volume],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:raise RuntimeError('Unexpected existing fixture volume')
    subprocess.run(['docker','volume','create','--label','streamrec.disposable-upgrade='+nonce,volume],check=True,timeout=30,stdout=subprocess.DEVNULL)
    try:
        for phase,image in [('legacy',args.base_image),('candidate',tag),('rollback',args.base_image)]:
            subprocess.run(['docker','run','--rm','--pull=never','--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                            '--mount',f'type=volume,source={volume},target=/recordings','--mount',f'type=bind,source={ROOT / "scripts"},target=/validation,readonly',
                            '--tmpfs','/tmp:rw,exec,mode=1777,size=128m','-e','RECORDINGS_DIR=/recordings','-e','STREAMREC_HARDENED=1',
                            '-e','STREAMREC_EGRESS_PROXY=http://127.0.0.1:9','-e','PYTHONDONTWRITEBYTECODE=1','-e','STREAMREC_UPGRADE_FIXTURE='+nonce,
                            '--entrypoint','python',image,'/validation/upgrade_fixture.py',phase],check=True,timeout=90)
    finally:
        label=subprocess.check_output(['docker','volume','inspect',volume,'--format','{{index .Labels "streamrec.disposable-upgrade"}}'],timeout=15).decode().strip()
        if label!=nonce:raise RuntimeError('Fixture volume ownership changed; retained for inspection')
        subprocess.run(['docker','volume','rm',volume],check=True,timeout=30,stdout=subprocess.DEVNULL)
    print('Disposable cross-version upgrade and legacy rollback rehearsal PASS')


if __name__=='__main__':main()
