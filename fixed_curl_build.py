"""Canonical Linux amd64 curl-cffi build, from pinned upstream source/native bytes.

Build stages only: download hash-pinned inputs, compile the small upstream
CFFI extension offline, then install the resulting wheel with all other
runtime dependency hashes unchanged. Never run install against a live host.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

from fixed_curl_inputs import ASSETS, SOURCE_ROOT, read_bytes, prepare, wheel_files
from curl_content_policy import MODULE, UPSTREAM_SHA256, native_zstd_identity

URLS = {
    'source': 'https://files.pythonhosted.org/packages/96/4c/69074f9797d83a5401b3c6bc58c5de5aad6d1a085d0497b87a093a152e87/curl_cffi-0.17.0.tar.gz',
    'native': 'https://github.com/lexiforest/curl-impersonate/releases/download/v2.4.2/libcurl-impersonate-v2.4.2.x86_64-linux-gnu.tar.gz',
    'cffi': 'https://files.pythonhosted.org/packages/b1/db/dceb9dd5b231e1da801793f8acc9f3c52a7e1afe40bb1aae37e02b0faad5/cffi-2.1.1-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl',
    'pycparser': 'https://files.pythonhosted.org/packages/b6/ae/315bbeee126a769cbde43cf4908acb4b40408d8bf8bbf334dd7368d8dadf/pycparser-3.12-py3-none-any.whl',
    'setuptools': 'https://files.pythonhosted.org/packages/9d/76/f789f7a86709c6b087c5a2f52f911838cad707cc613162401badc665acfe/setuptools-82.0.1-py3-none-any.whl',
    'wheel': 'https://files.pythonhosted.org/packages/87/22/b76d483683216dde3d67cba61fb2444be8d5be289bf628c13fc0fd90e5f9/wheel-0.46.3-py3-none-any.whl',
    'packaging': 'https://files.pythonhosted.org/packages/df/b2/87e62e8c3e2f4b32e5fe99e0b86d576da1312593b39f47d8ceef365e95ed/packaging-26.2-py3-none-any.whl',
}
PINS = {**ASSETS,
    'setuptools': (1006223, 'a59e362652f08dcd477c78bb6e7bd9d80a7995bc73ce773050228a348ce2e5bb'),
    'wheel': (30557, '4b399d56c9d9338230118d705d9737a2a468ccca63d5e813e2a4fc7815d8bc4d'),
    'packaging': (100195, '5fc45236b9446107ff2415ce77c807cee2862cb6fac22b8a73826d0693b0980e'),
}
NATIVE_SHA256 = '5827020bad480dba5e452d7b11ea0bb8906a829a2146e8188b97472957d6740a'
NOTICES = frozenset(('LICENSE', 'LICENSE_BORINGSSL', 'LICENSE_BROTLI', 'LICENSE_CARES',
    'LICENSE_CURL', 'LICENSE_NGHTTP2', 'LICENSE_NGHTTP3', 'LICENSE_NGTCP2',
    'LICENSE_ZLIB', 'LICENSE_ZSTD', 'LICENSE_LIBIDN2_GPL2', 'LICENSE_LIBIDN2_GPL3',
    'LICENSE_LIBIDN2_LGPL3', 'LICENSE_LIBIDN2_UNICODE'))
WHEEL = 'curl_cffi-0.17.0-cp310-abi3-linux_x86_64.whl'
RECEIPT = 'fixed-curl-build.json'
HASH = re.compile(r'[0-9a-f]{64}')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check_platform():
    if (platform.system(), platform.machine(), sys.version_info[:2]) != ('Linux', 'x86_64', (3, 12)):
        raise ValueError('Reviewed fixed-native build requires Linux x86-64 CPython 3.12')


def verified(path, name):
    size, digest = PINS[name]
    data = read_bytes(path, size)
    if len(data) != size or sha(data) != digest:
        raise ValueError('Unreviewed fixed-curl input: ' + name)
    return data


class HTTPSOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith('https://'):
            raise ValueError('Non-HTTPS redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(output):
    check_platform()
    output.mkdir()
    opener = urllib.request.build_opener(HTTPSOnly())
    for name, (size, digest) in PINS.items():
        with opener.open(URLS[name], timeout=30) as response:
            data = response.read(size + 1)
        if len(data) != size or sha(data) != digest:
            raise ValueError('Unexpected download: ' + name)
        (output/name).write_bytes(data)


def native_notices(raw):
    result = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
        for member in archive.getmembers():
            if member.name in NOTICES:
                if member.name in result or not member.isfile() or not 0 < member.size <= 64*1024:
                    raise ValueError('Unexpected native notice member')
                result[member.name] = archive.extractfile(member).read(member.size + 1)
                if len(result[member.name]) != member.size:
                    raise ValueError('Incomplete native notice member')
    if set(result) != NOTICES:
        raise ValueError('Incomplete native release notices')
    return result


def wheel_identity(path):
    raw = read_bytes(path, 64*1024**2)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        names = [m.filename for m in members]
        if (len(names) != len(set(names)) or len(names)>1000
                or sum(m.file_size for m in members)>128*1024**2):
            raise ValueError('Unexpected built wheel layout')
        extensions = [name for name in names if re.fullmatch(r'curl_cffi/_wrapper(?:\.[\w-]+)?\.so', name)]
        if len(extensions)!=1 or sha(archive.read(MODULE))!=UPSTREAM_SHA256:
            raise ValueError('Built wheel lacks exact upstream source or unique extension')
        metadata = archive.read('curl_cffi-0.17.0.dist-info/METADATA').decode()
        if not re.search(r'^Name: curl_cffi$',metadata,re.M) or not re.search(r'^Version: 0\.17\.0$',metadata,re.M):
            raise ValueError('Unexpected built wheel metadata')
        return sha(raw),sha(archive.read(extensions[0]))


def build(inputs, work, output):
    check_platform()
    raw = {name:verified(inputs/name,name) for name in PINS}
    notices = native_notices(raw['native'])
    prepare({name:inputs/name for name in ASSETS},work,patched=False)
    if sha(read_bytes(work/'native/libcurl-impersonate.a',128*1024**2))!=NATIVE_SHA256:
        raise ValueError('Unexpected extracted static archive')
    for name in ('setuptools','wheel','packaging'):
        for path,data in wheel_files(raw[name]).items():
            target=work.joinpath('deps',*path.parts)
            target.parent.mkdir(parents=True,exist_ok=True)
            with target.open('xb') as stream:
                stream.write(data)
    output.mkdir()
    env = {'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':str(work/'home'),'TMPDIR':str(work/'tmp'),
        'PYTHONPATH':str(work/'deps'),'IMPERSONATE_BUILD_DIR':str(work/'native'),
        'IMPERSONATE_LINK_TYPE':'static','PYTHONDONTWRITEBYTECODE':'1','LC_ALL':'C',
        'SOURCE_DATE_EPOCH':'315532800','CFLAGS':f'-g0 -ffile-prefix-map={work}=/streamrec-fixed-wrapper'}
    subprocess.run([sys.executable,'-B','setup.py','bdist_wheel','--dist-dir',str(output)],
                   cwd=work/'src'/SOURCE_ROOT,env=env,timeout=120,check=True)
    if list(output.glob('*.whl')) != [output/WHEEL]:
        raise ValueError('Unexpected canonical built wheel')
    wheel_hash, extension_hash = wheel_identity(output/WHEEL)
    (output/'notices').mkdir()
    for name,data in notices.items():
        (output/'notices'/name).write_bytes(data)
    receipt={'schema':1,'python_package':'curl-cffi==0.17.0','native_release':'2.4.2',
        'inputs':{name:digest for name,(_,digest) in PINS.items()},'static_sha256':NATIVE_SHA256,
        'wheel_sha256':wheel_hash,'extension_sha256':extension_hash,
        'notices':{name:sha(data) for name,data in notices.items()}}
    (output/RECEIPT).write_text(json.dumps(receipt,sort_keys=True,separators=(',',':'))+'\n')
    print('Built fixed-native wheel',wheel_hash,'extension',extension_hash,flush=True)


def validate_receipt(receipt, extension_hash):
    if (not isinstance(receipt,dict) or set(receipt)!={'schema','python_package','native_release','inputs',
            'static_sha256','wheel_sha256','extension_sha256','notices'}
            or type(receipt['schema']) is not int or receipt['schema']!=1
            or receipt['python_package']!='curl-cffi==0.17.0' or receipt['native_release']!='2.4.2'
            or receipt['inputs']!={name:digest for name,(_,digest) in PINS.items()}
            or receipt['static_sha256']!=NATIVE_SHA256
            or not isinstance(receipt['wheel_sha256'],str) or not HASH.fullmatch(receipt['wheel_sha256'])
            or not isinstance(extension_hash,str) or not HASH.fullmatch(extension_hash)
            or receipt['extension_sha256']!=extension_hash
            or not isinstance(receipt['notices'],dict) or set(receipt['notices'])!=NOTICES
            or any(not isinstance(value,str) or not HASH.fullmatch(value) for value in receipt['notices'].values())):
        raise ValueError('Incomplete fixed-native build provenance')


def runtime_lock(lock, wheel, digest):
    """Replace precisely the existing curl-cffi stanza, never relax other pins."""
    if not HASH.fullmatch(digest) or wheel.name!=WHEEL:
        raise ValueError('Unexpected local wheel identity')
    pattern=r'^curl-cffi==0\.17\.0 \\\n(?:    --hash=sha256:[0-9a-f]{64} \\\n)*    --hash=sha256:[0-9a-f]{64}\n'
    if len(re.findall(r'(?mi)^curl[-_.]cffi\b',lock))!=1:
        raise ValueError('Ambiguous curl-cffi lock identity')
    replaced,count=re.subn(pattern,lambda _:wheel.resolve().as_uri()+' --hash=sha256:'+digest+'\n',lock,flags=re.M)
    if count!=1:
        raise ValueError('Missing reviewed curl-cffi lock stanza')
    return replaced


def install(inputs, lock, output):
    # Intended only in the clean canonical Docker build.
    check_platform()
    wheel=inputs/WHEEL
    wheel_hash, extension_hash=wheel_identity(wheel)
    receipt=json.loads(read_bytes(inputs/RECEIPT,16384))
    validate_receipt(receipt,extension_hash)
    if receipt['wheel_sha256']!=wheel_hash:
        raise ValueError('Wheel digest differs from builder receipt')
    for name,digest in receipt['notices'].items():
        if sha(read_bytes(inputs/'notices'/name,64*1024))!=digest:
            raise ValueError('Native notice bytes changed')
    with tempfile.TemporaryDirectory(prefix='fixed-curl-lock-') as td:
        req=Path(td)/'requirements.lock'
        req.write_text(runtime_lock(lock.read_text(),wheel,wheel_hash))
        subprocess.run([sys.executable,'-m','pip','install','--no-cache-dir','--no-compile',
                        '--require-hashes','-r',str(req)],check=True,timeout=300)
    actual=native_zstd_identity()
    if actual['extension_sha256']!=extension_hash or actual['version_number']!=10600:
        raise ValueError('Installed extension is not the built fixed-native decoder')
    output.mkdir()
    shutil.copyfile(inputs/RECEIPT,output/RECEIPT)
    shutil.copytree(inputs/'notices',output/'notices')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    s=p.add_subparsers(dest='action',required=True)
    f=s.add_parser('fetch');f.add_argument('output',type=Path)
    b=s.add_parser('build');b.add_argument('inputs',type=Path);b.add_argument('work',type=Path);b.add_argument('output',type=Path)
    i=s.add_parser('install');i.add_argument('inputs',type=Path);i.add_argument('lock',type=Path);i.add_argument('output',type=Path)
    a=p.parse_args()
    if a.action=='fetch':fetch(a.output.resolve())
    elif a.action=='build':build(a.inputs.resolve(),a.work.resolve(),a.output.resolve())
    else:install(a.inputs.resolve(),a.lock.resolve(),a.output.resolve())


if __name__=='__main__':
    main()
