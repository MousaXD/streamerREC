"""Linux-only, explicitly scoped worker identity observation; never deploys.

Only legacy-safe ping and kernel peer credentials, process start ticks and
the exact opened executable are observed. No cmdline, environment, service
configuration, mount, media or database reads. Run with a bounded outer
deadline in an independently approved local review window. A matching result
does not attest loaded Python bytecode, all shared libraries, or configuration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time

SHA = re.compile(r'[0-9a-f]{64}')
INSTANCE = re.compile(r'[0-9a-f]{32}')
MAX_EXE = 64 * 1024 * 1024
MAX_REPLY = 65536


def require(condition):
    if not condition:
        raise ValueError('Worker identity not verified')


def file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def start_ticks(pid):
    with open(f'/proc/{pid}/stat','rb') as stream:
        raw=stream.read(4097)
    require(len(raw)<=4096 and raw.startswith(str(pid).encode()+b' ('))
    fields=raw.rsplit(b')',1)[1].split()
    require(len(fields)>=20 and fields[0] not in (b'Z',b'X') and fields[19].isdigit())
    ticks=int(fields[19]);require(ticks>0)
    return ticks


def ping(path, uid, deadline):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        def timeout():
            remaining=deadline-time.monotonic();require(remaining>0)
            client.settimeout(min(3,remaining))
        timeout();client.connect(str(path))
        pid,peer_uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize('3i')))
        require(pid>0 and peer_uid==uid)
        ticks=start_ticks(pid)
        timeout();client.sendall(b'{"op":"ping","identity":true}\n')
        data=bytearray()
        while b'\n' not in data:
            timeout();chunk=client.recv(min(4096,MAX_REPLY+1-len(data)))
            require(bool(chunk));data.extend(chunk);require(len(data)<=MAX_REPLY)
        require(data.endswith(b'\n') and data.count(b'\n')==1)
        def unique(pairs):
            row={}
            for k,v in pairs:
                require(k not in row);row[k]=v
            return row
        response=json.loads(data,object_pairs_hook=unique)
        require(isinstance(response,dict) and response.get('ok') is True)
        identity=response.get('worker_identity')
        require(isinstance(identity,dict) and set(identity)=={'schema','instance','source_fingerprint'}
                and type(identity['schema']) is int and identity['schema']==1
                and isinstance(identity['instance'],str) and INSTANCE.fullmatch(identity['instance'])
                and isinstance(identity['source_fingerprint'],str) and SHA.fullmatch(identity['source_fingerprint']))
        require(start_ticks(pid)==ticks)
        return pid,ticks,identity


def inspect(path, *, expected_uid, expected_source, expected_executable, seconds=10):
    require(hasattr(socket,'SO_PEERCRED') and type(expected_uid) is int and expected_uid>=0
            and isinstance(expected_source,str) and SHA.fullmatch(expected_source)
            and isinstance(expected_executable,str) and SHA.fullmatch(expected_executable)
            and type(seconds) is int and 1<=seconds<=30)
    path=Path(path).absolute();before=path.lstat()
    require(stat.S_ISSOCK(before.st_mode) and before.st_uid==expected_uid)
    deadline=time.monotonic()+seconds
    pid,ticks,identity=ping(path,expected_uid,deadline)
    require(identity['source_fingerprint']==expected_source)
    exe=Path(f'/proc/{pid}/exe')
    with exe.open('rb') as stream:
        info=os.fstat(stream.fileno());require(stat.S_ISREG(info.st_mode) and 0<info.st_size<=MAX_EXE)
        remaining=info.st_size;digest=hashlib.sha256()
        while remaining:
            require(time.monotonic()<deadline)
            block=stream.read(min(1024*1024,remaining));require(bool(block))
            digest.update(block);remaining-=len(block)
        require(not stream.read(1) and file_identity(info)==file_identity(os.fstat(stream.fileno())))
        require(file_identity(exe.stat())==file_identity(info) and start_ticks(pid)==ticks)
    require(digest.hexdigest()==expected_executable)
    require(ping(path,expected_uid,deadline)==(pid,ticks,identity))
    require(file_identity(exe.stat())==file_identity(info) and start_ticks(pid)==ticks
            and file_identity(path.lstat())==file_identity(before) and time.monotonic()<deadline)
    return {'schema':1,'observation':'peer_and_executable_matched','source_fingerprint':expected_source,
            'executable_sha256':expected_executable,'peer_uid':expected_uid,'pid':pid,'start_ticks':ticks,
            'instance':identity['instance'],'loaded_python_provenance':'unknown','deployment_authorized':False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--socket',type=Path,required=True)
    p.add_argument('--expected-uid',type=int,required=True)
    p.add_argument('--expected-source-sha256',required=True)
    p.add_argument('--expected-executable-sha256',required=True)
    a=p.parse_args()
    try:
        result=inspect(a.socket,expected_uid=a.expected_uid,expected_source=a.expected_source_sha256,
                       expected_executable=a.expected_executable_sha256)
    except (OSError,ValueError,TypeError,KeyError,IndexError,RecursionError):
        print(json.dumps({'observation':'unknown','deployment_authorized':False}));return 2
    print(json.dumps(result,sort_keys=True));return 0


if __name__=='__main__':
    raise SystemExit(main())
