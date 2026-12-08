"""Record canonical build identities and bounded advisory evidence, not clearance.

Run on hosted CI or a dedicated runner against already built, immutable local
image IDs. No pulls, publication, service startup, mounts or host configuration.
Only validated public package/version pairs are sent to OSV when requested.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time
import tomllib
import urllib.request
import urllib.error

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fixed_curl_build import validate_receipt, RECEIPT

try:
    from . import build_candidate as images
    from .verify_release_evidence import strict_json
except ImportError:
    import build_candidate as images
    from verify_release_evidence import strict_json

ID = re.compile(r'sha256:[0-9a-f]{64}')
SHA = re.compile(r'[0-9a-f]{64}')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}')
VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.+:~!\-]{0,127}')
MAX_OUTPUT = 2 * 1024**2
MAX_PACKAGES = 2000
DPKG_FORMAT = '${db:Status-Abbrev}\t${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n'


def command(*args, timeout=30):
    raw = subprocess.check_output(args, cwd=images.ROOT, stderr=subprocess.PIPE, timeout=timeout)
    if len(raw) > MAX_OUTPUT:
        raise ValueError('Inventory output exceeds limit')
    return raw.decode('utf-8', errors='strict')


def immutable_id(image):
    if not ID.fullmatch(image) or command('docker', 'image', 'inspect', '--format', '{{.Id}}', image).strip() != image:
        raise ValueError('Exact existing local image ID required')
    return image


def in_image(image, executable, *args):
    return command('docker', 'run', '--rm', '--pull=never', '--network', 'none', '--read-only',
                   '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--cpus', '1',
                   '--memory', '512m', '--pids-limit', '64', '--entrypoint', executable, image, *args)


def package(ecosystem, name, version):
    if not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError('Invalid public package identity')
    if ecosystem not in ('PyPI', 'crates.io', 'Go') and not re.fullmatch(r'Debian:[0-9]{1,2}', ecosystem):
        raise ValueError('Unsupported advisory ecosystem')
    return ecosystem, name, version


def debian_inventory(os_release, dpkg):
    fields = dict(line.split('=', 1) for line in os_release.splitlines() if '=' in line)
    version = fields.get('VERSION_ID', '').strip('"')
    if fields.get('ID', '').strip('"') != 'debian' or not re.fullmatch(r'[0-9]{1,2}', version):
        raise ValueError('Expected versioned Debian image')
    rows = dpkg.splitlines()
    if not rows or len(rows) > MAX_PACKAGES:
        raise ValueError('Invalid dpkg inventory size')
    binaries, queries = [], set()
    for row in rows:
        status, binary, binary_version, source, source_version = row.split('\t')
        if not status.startswith('ii'):
            continue
        binary_name = binary.split(':', 1)[0]
        package('Debian:' + version, binary_name, binary_version)
        query = package('Debian:' + version, source or binary_name, source_version or binary_version)
        queries.add(query)
        binaries.append({'binary': binary, 'version': binary_version, 'source': query[1], 'source_version': query[2]})
    if not queries:
        raise ValueError('No installed Debian packages observed')
    return sorted(binaries, key=lambda r: r['binary']), queries


def digest_files(image, paths):
    rows = in_image(image, 'sha256sum', *paths).splitlines()
    result = {}
    for line in rows:
        digest, path = line.split('  ', 1)
        if not SHA.fullmatch(digest) or path not in paths or path in result:
            raise ValueError('Invalid image digest observation')
        result[path] = digest
    if set(result) != set(paths):
        raise ValueError('Incomplete image digest observation')
    return result


def python_inventory(raw, lock=None):
    normalize = lambda value: re.sub(r'[-_.]+', '-', value).lower()
    installed = {}
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows or len(rows) > MAX_PACKAGES:
        raise ValueError('Invalid Python inventory')
    for name, version in rows:
        _, name, version = package('PyPI', name, version)
        name = normalize(name)
        if name in installed:
            raise ValueError('Ambiguous installed Python distribution identity')
        installed[name] = version
    if lock is not None:
        # Extras are requested features of the same installed distribution;
        # uvicorn[standard], for example, must still verify uvicorn's version.
        expected = {}
        for n, v in re.findall(r'^([\w.-]+)(?:\[[\w.,-]+\])?==([^\s]+)', lock, re.M):
            name = normalize(n)
            package('PyPI', name, v)
            if name in expected and expected[name] != v:
                raise ValueError('Conflicting locked Python versions')
            expected[name] = v
        if not expected or any(installed.get(n) != v for n, v in expected.items()):
            raise ValueError('Installed Python packages do not match lock')
    return {package('PyPI', n, v) for n, v in installed.items()}


def native_python_inventory(image, *, recorder=False):
    """Observe selected loaded native library versions, not a complete SBOM.

    PyPI versions do not describe all code shipped in binary wheels or the
    interpreter. Keep these public observations separate from OSV queries:
    native library names/versions are not necessarily Debian source packages.
    """
    probe = '''import json, platform, ssl, sqlite3, zlib
data = {'python': platform.python_version(), 'python_ssl': ssl.OPENSSL_VERSION,
        'python_sqlite': sqlite3.sqlite_version, 'python_zlib': zlib.ZLIB_RUNTIME_VERSION}
'''
    keys = {'python', 'python_ssl', 'python_sqlite', 'python_zlib'}
    if recorder:
        probe += '''from curl_cffi import Curl
from lxml import etree
c = Curl()
try:
    data['curl_cffi'] = c.version().decode('ascii')
finally:
    c.close()
data['lxml_libxml'] = '.'.join(map(str, etree.LIBXML_VERSION))
data['lxml_libxslt'] = '.'.join(map(str, etree.LIBXSLT_VERSION))
'''
        keys.update(('curl_cffi', 'lxml_libxml', 'lxml_libxslt'))
    raw = in_image(image, 'python', '-B', '-c', probe + 'print(json.dumps(data))\n')
    result = json.loads(raw)
    if (not isinstance(result, dict) or set(result) != keys or
            any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._+:/()-]{0,511}', value)
                for value in result.values())):
        raise ValueError('Invalid native runtime version observation')
    return result


def native_python_file_inventory(image, *, recorder=False):
    """Bind selected imported extension binaries, including backported wheels.

    Version banners can remain identical after a security backport. Record
    bounded exact hashes by public component name, never by runtime path.
    This is not a complete dynamic dependency closure or a native SBOM.
    """
    probe = '''import hashlib, json, pathlib, stat, sys, _ssl, _sqlite3, zlib
paths = {'python': sys.executable, 'ssl_extension': _ssl.__file__,
         'sqlite_extension': _sqlite3.__file__, 'zlib_extension': zlib.__file__}
'''
    keys = {'python', 'ssl_extension', 'sqlite_extension', 'zlib_extension'}
    if recorder:
        probe += '''from curl_cffi import _wrapper
from lxml import etree
paths.update(curl_cffi_extension=_wrapper.__file__, lxml_etree_extension=etree.__file__)
'''
        keys.update(('curl_cffi_extension', 'lxml_etree_extension'))
    probe += '''result = {}
for name, filename in paths.items():
    path = pathlib.Path(filename).resolve(strict=True)
    with path.open('rb') as stream:
        import os
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 64*1024*1024:
            raise ValueError('Invalid native artifact size/type')
        remaining = before.st_size
        digest = hashlib.sha256()
        while remaining:
            block = stream.read(min(1024*1024, remaining))
            if not block: raise ValueError('Incomplete native artifact')
            digest.update(block)
            remaining -= len(block)
        after = os.fstat(stream.fileno())
        if stream.read(1) or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('Native artifact changed')
        result[name] = digest.hexdigest()
print(json.dumps(result))
'''
    result = json.loads(in_image(image, 'python', '-B', '-c', probe))
    if (not isinstance(result, dict) or set(result) != keys or
            any(not isinstance(value, str) or not SHA.fullmatch(value) for value in result.values())):
        raise ValueError('Invalid native artifact digest observation')
    return result


def native_linked_library_inventory(image):
    """Hash selected libraries actually mapped by the canonical Python runtime.

    Extension hashes alone do not bind dynamically linked crypto/SQLite/zlib
    code. This Linux image-only probe exports public component names, not paths.
    Static libraries (e.g. curl-cffi's bundled zstd) remain separate evidence.
    """
    probe = '''import hashlib, json, os, pathlib, re, ssl, sqlite3, stat, zlib
patterns = {'libc': r'libc\\.so\\.6', 'libcrypto': r'libcrypto\\.so\\.3',
            'libssl': r'libssl\\.so\\.3', 'libpython': r'libpython3\\.12\\.so\\.1\\.0',
            'libsqlite3': r'libsqlite3\\.so\\.0(?:\\.[0-9]+)*',
            'libz': r'libz\\.so\\.1(?:\\.[0-9]+)*',
            'libzstd': r'libzstd\\.so\\.1(?:\\.[0-9]+)*'}
mapped = {}
with open('/proc/self/maps', encoding='utf-8') as stream:
    for i, line in enumerate(stream):
        if i >= 4096: raise ValueError('Too many mappings')
        fields = line.rstrip('\\n').split(None, 5)
        if len(fields) != 6 or not fields[5].startswith('/'): continue
        path = pathlib.Path(fields[5].removesuffix(' (deleted)'))
        for name, pattern in patterns.items():
            if not re.fullmatch(pattern,path.name): continue
            if fields[5].endswith(' (deleted)'): raise ValueError('Deleted native mapping')
            device = tuple(int(p,16) for p in fields[3].split(':'))
            entry = (path, device, int(fields[4]))
            if name in mapped and mapped[name] != entry: raise ValueError('Ambiguous native mapping')
            mapped[name] = entry
required = set(patterns)-{'libzstd'}
if not required <= set(mapped): raise ValueError('Missing expected mapped libraries')
result = {}
total = 0
for name, (path, device, inode) in mapped.items():
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        total += before.st_size
        if ((os.major(before.st_dev),os.minor(before.st_dev)) != device or before.st_ino != inode
                or not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 64*1024*1024
                or total > 128*1024*1024): raise ValueError('Invalid mapped native artifact')
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            block = stream.read(min(1024*1024,remaining))
            if not block: raise ValueError('Incomplete mapped native artifact')
            digest.update(block); remaining -= len(block)
        if stream.read(1) or identity(before) != identity(os.fstat(stream.fileno())):
            raise ValueError('Mapped native artifact changed')
        result[name] = digest.hexdigest()
print(json.dumps(result))
'''
    result = json.loads(in_image(image, 'python', '-B', '-c', probe))
    required = {'libc','libcrypto','libssl','libpython','libsqlite3','libz'}
    if (not isinstance(result,dict) or not required <= set(result) <= required | {'libzstd'}
            or any(not isinstance(v,str) or not SHA.fullmatch(v) for v in result.values())):
        raise ValueError('Invalid mapped library identity')
    return result


def rust_inventory(lock):
    entries = tomllib.loads(lock)['package']
    if not entries or len(entries) > MAX_PACKAGES:
        raise ValueError('Invalid Cargo lock inventory')
    return {package('crates.io', p['name'], p['version']) for p in entries
            if p.get('source', '').startswith('registry+https://github.com/rust-lang/crates.io-index')}


SIGNER_NATIVE_HEADERS = {'rquickjs-sys': 'quickjs/quickjs.h',
                         'aws-lc-sys': 'aws-lc/include/openssl/base.h'}


def signer_native_source_inventory(builder, lock):
    """Bind actual builder registry archives and extracted native headers.

    These are source observations, not proof of final linkage or of a complete
    build-input closure. The canonical executable hash is separate evidence.
    """
    selected = {}
    for p in tomllib.loads(lock.decode())['package']:
        name = p['name']
        if name not in SIGNER_NATIVE_HEADERS:
            continue
        if (name in selected or p.get('source') != 'registry+https://github.com/rust-lang/crates.io-index'
                or not SHA.fullmatch(p.get('checksum', ''))):
            raise ValueError('Ambiguous native crate lock')
        package('crates.io', name, p['version'])
        selected[name] = {'version':p['version'], 'checksum':p['checksum'], 'header':SIGNER_NATIVE_HEADERS[name]}
    if set(selected) != set(SIGNER_NATIVE_HEADERS):
        raise ValueError('Missing locked native crates')
    probe = '''import hashlib, json, os, pathlib, re, stat, sys, tarfile
registry=pathlib.Path(os.environ.get('CARGO_HOME',str(pathlib.Path.home()/'.cargo')))/'registry'
def read(path, limit):
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=limit: raise ValueError('Invalid native source input')
    with path.open('rb') as f: raw=f.read(limit+1)
    if len(raw)!=info.st_size: raise ValueError('Native source input changed')
    return raw
result={}
for name,p in json.loads(sys.argv[1]).items():
    stem=name+'-'+p['version']
    archives=list((registry/'cache').glob('index.crates.io-*/'+stem+'.crate'))
    if len(archives)!=1: raise ValueError('Ambiguous native crate archive')
    archive=archives[0]
    checksum=hashlib.sha256(read(archive,32*1024*1024)).hexdigest()
    if checksum!=p['checksum']: raise ValueError('Native crate checksum differs from lock')
    header=None;total=0
    with tarfile.open(archive,'r|gz') as t:
        for i,member in enumerate(t):
            total+=member.size
            if i>=30000 or total>256*1024*1024: raise ValueError('Native crate exceeds bounds')
            if member.name==stem+'/'+p['header']:
                if header is not None or not member.isfile() or not 0<member.size<=512*1024: raise ValueError('Invalid native header')
                header=t.extractfile(member).read()
    extracted=registry/'src'/archive.parent.name/stem/p['header']
    if header is None or read(extracted,512*1024)!=header: raise ValueError('Extracted native header differs from archive')
    text=header.decode('utf-8')
    if name=='rquickjs-sys':
        version='.'.join(re.search(r'^#define QJS_VERSION_'+part+r' ([0-9]+)$',text,re.M)[1] for part in ('MAJOR','MINOR','PATCH'))
    else:
        version=re.search(r'^#define AWSLC_VERSION_NUMBER_STRING "([0-9.]+)"$',text,re.M)[1]
    result[name]={'crate_version':p['version'],'crate_sha256':checksum,'native_version':version,'source_header_sha256':hashlib.sha256(header).hexdigest()}
print(json.dumps(result))
'''
    result = json.loads(in_image(builder, 'python3', '-B', '-c', probe, json.dumps(selected)))
    if not isinstance(result, dict) or set(result) != set(selected):
        raise ValueError('Incomplete signer native source evidence')
    for name, row in result.items():
        if (not isinstance(row, dict) or set(row) != {'crate_version','crate_sha256','native_version','source_header_sha256'}
                or row['crate_version'] != selected[name]['version'] or row['crate_sha256'] != selected[name]['checksum']
                or not isinstance(row['native_version'], str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', row['native_version'])
                or not isinstance(row['source_header_sha256'],str) or not SHA.fullmatch(row['source_header_sha256'])):
            raise ValueError('Invalid signer native source evidence')
    return result


def signer_notice_inventory(builder, image, lock):
    """Check every indexed notice hash in builder AND runtime, not just presence."""
    source='/src/registry-notices/'
    destination='/usr/share/doc/ttl-live-api/registry-notices/'
    raw=in_image(builder,'cat',source+'INDEX.json').encode('utf-8')
    def unique(pairs):
        result={}
        for k,v in pairs:
            if k in result:raise ValueError('Duplicate signer notice index field')
            result[k]=v
        return result
    index=json.loads(raw,object_pairs_hook=unique)
    locked={(p['name'],p['version']):p.get('checksum') for p in tomllib.loads(lock.decode())['package']}
    rows=index.get('packages')
    if (index.get('distribution_approved') is not False or index.get('lock_sha256')!=hashlib.sha256(lock).hexdigest()
            or not isinstance(rows,list) or not 0<len(rows)<=MAX_PACKAGES):
        raise ValueError('Invalid signer notice index')
    paths={'INDEX.json':hashlib.sha256(raw).hexdigest()}; seen=set();total=0;gaps=[]
    for row in rows:
        name,version=row['package'],row['version'];package('crates.io',name,version)
        key=(name,version);checksum=locked.get(key)
        if key in seen or not checksum or row.get('registry_checksum')!=checksum:
            raise ValueError('Signer notice package differs from lock')
        seen.add(key);stem=name+'-'+version
        if 'notice_gap' in row:
            if not isinstance(row['notice_gap'],str) or not row['notice_gap'].strip() or len(row['notice_gap'])>1024:
                raise ValueError('Invalid signer notice gap')
            gaps.append(stem)
        if (not isinstance(row.get('files'),list)
                or (not row['files'] and 'notice_gap' not in row)):
            raise ValueError('Invalid signer notice files')
        for file in row['files']:
            relative=file['path'];path=PurePosixPath(relative)
            if (not relative or not path.parts or path.is_absolute() or str(path)!=relative or '..' in path.parts
                    or any(not re.fullmatch(r'[A-Za-z0-9_.+ -]+',p) for p in path.parts)
                    or not SHA.fullmatch(file['sha256']) or type(file['bytes']) is not int or not 0<file['bytes']<=512*1024):
                raise ValueError('Invalid signer notice path or digest')
            key=stem+'/'+relative
            if key in paths:raise ValueError('Duplicate signer notice path')
            paths[key]=file['sha256'];total+=file['bytes']
            if len(paths)>1001 or total>8*1024*1024:raise ValueError('Signer notices exceed bounds')
    # The index selects a build graph, not the whole lockfile. However,
    # independently inventoried native crates must be in that selection.
    if not {key for key in locked if key[0] in SIGNER_NATIVE_HEADERS} <= seen:
        raise ValueError('Missing signer native crate notice row')
    count=len(paths)-1
    if (index.get('registry_packages')!=len(seen) or index.get('notice_files')!=count
            or index.get('notice_bytes')!=total or index.get('notice_gaps')!=gaps):
        raise ValueError('Signer notice totals differ from index')
    for ident,root in ((builder,source),(image,destination)):
        expected={root+p:h for p,h in paths.items()}
        # Chunk arguments so the OS command-line bound is respected.
        names=list(expected)
        for offset in range(0,len(names),100):
            batch=names[offset:offset+100]
            if digest_files(ident,batch)!={p:expected[p] for p in batch}:
                raise ValueError('Signer notice differs from indexed bytes')
    return {'index_sha256':paths['INDEX.json'],'registry_packages':len(seen),'notice_files':count,
            'notice_bytes':total,'notice_gaps':gaps,'distribution_approved':False}


def osv_query(queries, *, fetch=None):
    """Report checked count and matches even if a later batch is unavailable."""
    queries = sorted(set(queries))
    if len(queries) > MAX_PACKAGES:
        raise ValueError('Advisory inventory exceeds limit')
    if fetch is None:
        def fetch(batch):
            body = {'queries': [{'package': {'ecosystem': e, 'name': n}, 'version': v} for e, n, v in batch]}
            req = urllib.request.Request('https://api.osv.dev/v1/querybatch', json.dumps(body).encode(),
                                         {'Content-Type': 'application/json'})
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs):
                    raise ValueError('Unexpected advisory redirect')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('Advisory deadline elapsed')
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=min(6, remaining)) as response:
                raw = response.read(MAX_OUTPUT + 1)
            if len(raw) > MAX_OUTPUT:
                raise ValueError('Advisory response exceeds limit')
            return strict_json(raw)
    checked, matches = 0, []
    deadline = time.monotonic() + 75
    for i in range(0, len(queries), 50):
        batch = queries[i:i + 50]
        try:
            if time.monotonic() >= deadline:
                break
            # Retry only a transient transport failure, never malformed,
            # redirected or paginated evidence. Keep one global deadline and
            # commit matches only after validating the complete batch.
            for attempt in range(3):
                try:
                    response = fetch(batch)
                    break
                except OSError as exc:
                    if isinstance(exc,urllib.error.HTTPError) and exc.code not in (408,429,500,502,503,504):
                        raise
                    if attempt==2 or time.monotonic()>=deadline:
                        raise
            if not isinstance(response, dict) or set(response) != {'results'}:
                raise ValueError('Invalid advisory batch envelope')
            rows = response['results']
            if not isinstance(rows, list) or len(rows) != len(batch):
                raise ValueError('Incomplete advisory response')
            pending = []
            for (ecosystem, name, version), result in zip(batch, rows):
                if (not isinstance(result, dict) or not set(result) <= {'vulns', 'next_page_token'}
                        or result.get('next_page_token', '') != ''):
                    raise ValueError('Incomplete advisory page')
                vulns = result.get('vulns', [])
                if (not isinstance(vulns,list) or any(not isinstance(v,dict) or not set(v)<={'id','modified'}
                        or type(v.get('id')) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',v['id'])
                        or ('modified' in v and (type(v['modified']) is not str or not 0<len(v['modified'])<=64))
                        for v in vulns) or len({v['id'] for v in vulns})!=len(vulns)):
                    raise ValueError('Invalid advisory response')
                if vulns:
                    pending.append({'ecosystem': ecosystem, 'name': name, 'version': version,
                                    'advisories': sorted({v['id'] for v in vulns})})
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            break
        if time.monotonic() >= deadline:
            break
        checked += len(batch)
        matches.extend(pending)
    return {'checked': checked, 'total': len(queries), 'complete': checked == len(queries), 'matches': matches}


def inspect(kind, image, revision, builder=None, *, audit=False):
    if images.revision(revision) != revision or images.git('rev-parse', 'HEAD').decode().strip() != revision:
        raise ValueError('Exact checked-out revision required')
    image = immutable_id(image)
    binaries, queries = debian_inventory(in_image(image, 'cat', '/etc/os-release'),
                                         in_image(image, 'dpkg-query', '-W', '-f=' + DPKG_FORMAT))
    report = {'schema': 1, 'kind': kind, 'revision': revision, 'image_id': image, 'os_packages': binaries}
    if kind == 'recorder':
        dockerfile = images.source(revision, 'Dockerfile')
        files, _ = images.manifest(dockerfile)
        files.append('requirements.lock')
        expected = {'/app/' + name: hashlib.sha256(images.source(revision, name)).hexdigest() for name in files}
        pin = re.search(rb'^ARG YTDLP_SHA256=([0-9a-f]{64})$', dockerfile, re.M)
        version = re.search(rb'^ARG YTDLP_VERSION=([0-9.]+)$', dockerfile, re.M)
        if not pin or not version:
            raise ValueError('Missing standalone yt-dlp pin')
        expected['/usr/local/bin/yt-dlp'] = pin[1].decode()
        # The dependency version/banner alone cannot establish the applied
        # HTTP decoding mitigation. Bind exact patched source and exercise it
        # against the actual pinned yt-dlp asset inside the isolated image.
        if 'curl_content_policy.py' in files:
            policy = images.source(revision, 'curl_content_policy.py')
            patched = re.search(rb"^PATCHED_SHA256 = '([0-9a-f]{64})'$", policy, re.M)
            if not patched:
                raise ValueError('Missing reviewed curl-cffi policy hash')
            expected['/usr/local/lib/python3.12/site-packages/curl_cffi/requests/utils.py'] = patched[1].decode()
        if digest_files(image, list(expected)) != expected:
            raise ValueError('Recorder image source or standalone binary differs from committed inputs')
        report['verified_file_sha256'] = expected
        if 'curl_content_policy.py' in files:
            observation = json.loads(in_image(image, 'python', '-B', '/app/curl_content_policy.py', '--probe'))
            # Bind the probe version to the exact reviewed source. Historical
            # v1 revisions did not declare these constants.
            name = re.search(rb"^POLICY_NAME = '(identity-only-v[123])'$", policy, re.M)
            checks = re.search(rb'^POLICY_CHECKS = ([0-9]+)$', policy, re.M)
            if bool(name) != bool(checks):
                raise ValueError('Incomplete reviewed curl-cffi probe version')
            expected_name = name[1].decode() if name else 'identity-only-v1'
            expected_checks = int(checks[1]) if checks else 20
            if (expected_checks != {'identity-only-v1':20,'identity-only-v2':25,'identity-only-v3':33}[expected_name]
                    or observation != {'policy':expected_name,'checks':expected_checks,'source_sha256':patched[1].decode()}):
                raise ValueError('Missing successful curl-cffi policy behavior evidence')
            report['curl_content_policy'] = observation
        raw = in_image(image, 'python', '-c', 'import importlib.metadata as m,json; print(json.dumps([(d.metadata["Name"],d.version) for d in m.distributions()]))')
        queries |= python_inventory(raw, images.source(revision, 'requirements.lock').decode())
        queries.add(package('PyPI', 'yt-dlp', version[1].decode()))
        report['native_runtime_versions'] = native_python_inventory(image, recorder=True)
        report['native_runtime_file_sha256'] = native_python_file_inventory(image, recorder=True)
        report['native_linked_library_sha256'] = native_linked_library_inventory(image)
        # Historical exact revisions did not expose this observation.
        if 'curl_content_policy.py' in files and b'def native_zstd_identity():' in policy:
            try:
                from .verify_release_evidence import validate_curl_native_zstd
            except ImportError:
                from verify_release_evidence import validate_curl_native_zstd
            report['curl_native_zstd'] = json.loads(in_image(image,'python','-B','/app/curl_content_policy.py','--native-zstd-probe'))
            validate_curl_native_zstd(report,'recorder')
        if 'fixed_curl_build.py' in files:
            provenance='/app/fixed-curl-provenance/'
            receipt=strict_json(in_image(image,'cat',provenance+RECEIPT))
            validate_receipt(receipt,report['curl_native_zstd']['extension_sha256'])
            expected_notices={provenance+'notices/'+name:digest for name,digest in receipt['notices'].items()}
            if digest_files(image,list(expected_notices))!=expected_notices:
                raise ValueError('Fixed-native notice bytes differ from build receipt')
            validate_curl_native_zstd(report,'recorder',require_fixed=True)
            report['curl_build_provenance']=receipt
    elif kind == 'signer':
        builder = immutable_id(builder or '')
        lock = images.source(revision, 'signer/Cargo.lock')
        binary = '/src/target/release/ttl-live-api'
        built = digest_files(builder, ['/src/Cargo.lock', binary])
        if built['/src/Cargo.lock'] != hashlib.sha256(lock).hexdigest():
            raise ValueError('Signer builder lock differs from committed inputs')
        installed = digest_files(image, ['/usr/local/bin/ttl-live-api'])
        if installed['/usr/local/bin/ttl-live-api'] != built[binary]:
            raise ValueError('Signer runtime binary differs from verified builder output')
        report.update(builder_image_id=builder, verified_file_sha256=installed, builder_file_sha256=built)
        report['signer_native_source'] = signer_native_source_inventory(builder, lock)
        report['signer_notices'] = signer_notice_inventory(builder, image, lock)
        queries |= rust_inventory(lock.decode())
    elif kind in ('ingress', 'egress'):
        source, destination = (('ingress.py', '/app/ingress.py') if kind == 'ingress'
                               else ('squid.conf', '/etc/squid/squid.conf'))
        expected = {destination: hashlib.sha256(images.source(revision, source)).hexdigest()}
        if digest_files(image, list(expected)) != expected:
            raise ValueError('Proxy image source differs from committed input')
        report['verified_file_sha256'] = expected
        raw = in_image(image, 'python', '-c', 'import importlib.metadata as m,json; print(json.dumps([(d.metadata["Name"],d.version) for d in m.distributions()]))')
        queries |= python_inventory(raw)
        report['native_runtime_versions'] = native_python_inventory(image)
        report['native_runtime_file_sha256'] = native_python_file_inventory(image)
        report['native_linked_library_sha256'] = native_linked_library_inventory(image)
    else:
        raise ValueError('Unknown image kind')
    report['public_package_versions'] = sorted(queries)
    report['osv'] = osv_query(queries) if audit else {'checked': 0, 'total': len(queries), 'complete': False, 'matches': []}
    report['limitations'] = 'Not a full SBOM, signature, reproducible-build proof, registry manifest digest, or security clearance. Cargo lock includes non-runtime crates; bundled native components and reachability need separate review.'
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kind', choices=('recorder', 'signer', 'ingress', 'egress'), required=True)
    p.add_argument('--image', required=True)
    p.add_argument('--revision', required=True)
    p.add_argument('--builder-image')
    p.add_argument('--osv', action='store_true')
    args = p.parse_args()
    print(json.dumps(inspect(args.kind, args.image, args.revision, args.builder_image, audit=args.osv),
                     ensure_ascii=True, sort_keys=True))


if __name__ == '__main__':
    main()
