"""Experimental standalone source build, not a curl-cffi replacement.

Run in a disposable, network-isolated, resource-limited development sandbox
with make, cc and ar available. No downloads, package installation or writes
outside a private temporary directory. The archive must match the previously
reviewed vendor bytes; no user-supplied build flags or build commands.
"""
import argparse
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile

from scripts.check_encrypted_upload_evidence import read_bytes
from scripts.prepare_curl_zstd_recipe import ARCHIVE_SHA256, ARCHIVE_SIZE


def probe(archive):
    raw=read_bytes(archive,ARCHIVE_SIZE)
    if len(raw)!=ARCHIVE_SIZE or hashlib.sha256(raw).hexdigest()!=ARCHIVE_SHA256:
        raise ValueError('Unreviewed zstd source archive')
    with tempfile.TemporaryDirectory(prefix='streamrec-zstd-source-') as folder:
        root=Path(folder)
        with tarfile.open(fileobj=io.BytesIO(raw),mode='r:gz') as source:
            members=source.getmembers()
            if (len(members)>8192 or sum(m.size for m in members)>64*1024**2
                    or any(not (m.isfile() or m.isdir() or m.issym()) for m in members)):
                raise ValueError('Unexpected source archive layout')
            source.extractall(root,members=members,filter='data')
        tree=root/'zstd-1.6.0'
        lib=tree/'lib'
        env={'PATH':os.defpath,'HOME':str(root),'TMPDIR':str(root),'LC_ALL':'C'}
        subprocess.run(['make','-C',str(lib),'-j1','libzstd.a','CC=cc','AR=ar'],
                       cwd=root,env=env,check=True,timeout=120)
        binary=root/'probe'
        subprocess.run(['cc','-std=c99','-Wall','-Wextra','-Werror','-I',str(lib),
                        str(Path(__file__).with_name('probe_zstd_native.c').resolve()),
                        str(lib/'libzstd.a'),'-o',str(binary)],
                       cwd=root,env=env,check=True,timeout=20)
        subprocess.run([str(binary)],cwd=root,env=env,check=True,timeout=5)
        print('static archive SHA-256',hashlib.sha256((lib/'libzstd.a').read_bytes()).hexdigest())
        print('probe executable SHA-256',hashlib.sha256(binary.read_bytes()).hexdigest())


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--zstd-archive',type=Path,required=True)
    probe(parser.parse_args().zstd_archive)


if __name__=='__main__':
    main()
