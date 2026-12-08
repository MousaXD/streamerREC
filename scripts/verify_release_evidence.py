"""Bind manual publication to reviewed, complete canonical inventory evidence.

This compares bounded public inventory observations, not entire image layers.
It is not a signature, SBOM, security clearance or deployment authorization.
No registry, Docker or network operations occur here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fixed_curl_build import validate_receipt

KINDS = ('recorder', 'egress', 'ingress', 'signer')
REV = re.compile(r'[0-9a-f]{40}')
HASH = re.compile(r'[0-9a-f]{64}')
IMAGE = re.compile(r'sha256:[0-9a-f]{64}')
MAX_BYTES = 2 * 1024 * 1024
MAX_PACKAGES = 2000


def _file_stamp(info):
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _inventory_stamp(path):
    try:
        info=path.lstat()
    except OSError as exc:
        raise ValueError('Inventory file unavailable') from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Expected a regular inventory file')
    return _file_stamp(info)


def read_json(path):
    named=_inventory_stamp(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                 | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_BYTES:
            raise ValueError('Inventory size or file type outside limit')
        raw = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (len(raw) != before.st_size or named!=_file_stamp(before)
                or named!=_file_stamp(after) or named!=_inventory_stamp(path)):
            raise ValueError('Inventory changed during read')

    return strict_json(raw), raw


def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result

    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('Non-finite inventory number')
        return number

    return json.loads(raw, object_pairs_hook=unique, parse_constant=finite, parse_float=finite)


def validate(row, kind, revision, *, require_native=False, require_signer_native=False, require_curl_policy=False,
             require_fixed_native_zstd=False, require_curl_native_zstd=False):
    if (not isinstance(row, dict) or type(row.get('schema')) is not int
            or row['schema'] != 1 or row.get('kind') != kind
            or row.get('revision') != revision
            or not IMAGE.fullmatch(str(row.get('image_id', '')))):
        raise ValueError('Wrong canonical inventory identity')
    packages = row.get('public_package_versions')
    if (not isinstance(packages, list) or not 0 < len(packages) <= MAX_PACKAGES
            or any(not isinstance(p, list) or len(p) != 3 or
                   any(not isinstance(v, str) or not v for v in p) for p in packages)):
        raise ValueError('Invalid public package inventory')
    identities = set(map(tuple, packages))
    if len(identities) != len(packages):
        raise ValueError('Duplicate public package identity')
    python_names=set()
    debian_versions=set()
    for ecosystem,name,version in identities:
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}',name)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+:~!\-]{0,127}',version)):
            raise ValueError('Invalid public package identity')
        if ecosystem=='PyPI':
            normalized=re.sub(r'[-_.]+','-',name).lower()
            if name!=normalized or normalized in python_names:
                raise ValueError('Ambiguous Python distribution identity')
            python_names.add(normalized)
        elif re.fullmatch(r'Debian:[0-9]{1,2}',ecosystem):
            debian_versions.add(ecosystem)
        elif ecosystem not in ('crates.io','Go'):
            raise ValueError('Unsupported advisory ecosystem')
    if len(debian_versions)!=1:
        raise ValueError('Ambiguous Debian advisory release')
    os_packages = row.get('os_packages')
    if not isinstance(os_packages, list) or not 0 < len(os_packages) <= MAX_PACKAGES:
        raise ValueError('Missing OS inventory')
    names = set()
    observed_sources=set()
    debian_sources = {(n,v) for e,n,v in identities if e.startswith('Debian:')}
    for package in os_packages:
        if (not isinstance(package, dict) or set(package) != {'binary', 'version', 'source', 'source_version'}
                or any(not isinstance(v, str) or not v for v in package.values())
                or package['binary'] in names
                or (package['source'],package['source_version']) not in debian_sources):
            raise ValueError('OS package/source inventory inconsistent')
        names.add(package['binary'])
        observed_sources.add((package['source'],package['source_version']))
    if observed_sources!=debian_sources:
        raise ValueError('Unobserved Debian advisory identity')
    files = row.get('verified_file_sha256')
    required = {'recorder': {'/app/main.py', '/app/index.html', '/app/requirements.lock', '/usr/local/bin/yt-dlp'},
                'ingress': {'/app/ingress.py'}, 'egress': {'/etc/squid/squid.conf'},
                'signer': {'/usr/local/bin/ttl-live-api'}}[kind]
    if (not isinstance(files, dict) or not required <= set(files)
            or any(type(v) is not str or not HASH.fullmatch(v) for v in files.values())):
        raise ValueError('Missing verified file identity')
    if 'curl_content_policy' in row or ((require_curl_policy or require_fixed_native_zstd) and kind == 'recorder'):
        policy = row.get('curl_content_policy')
        source = files.get('/usr/local/lib/python3.12/site-packages/curl_cffi/requests/utils.py')
        policy_name = policy.get('policy') if isinstance(policy,dict) else None
        policies = {
            'identity-only-v1':(20,'6eca853b7fec5755a0f618abf9f5fc31e206a0c462acc07013bd92438880e432'),
            'identity-only-v2':(25,'7b714b04eb57dff91057427de87a62de65ac1e1b03aef3e030639945ea019483'),
            'identity-only-v3':(33,'713c47affd7394cdf9ad97cbae1eb9603df60f954fd19abce89f2ddcd9c7cfa4'),
        }
        if (kind != 'recorder' or '/app/curl_content_policy.py' not in files or not source
                or not isinstance(policy, dict) or type(policy.get('checks')) is not int
                or not isinstance(policy_name,str) or policy_name not in policies
                or (policy['checks'],source) != policies[policy_name]
                or policy != {'policy':policy_name,'checks':policies[policy_name][0],'source_sha256':source}):
            raise ValueError('Missing verified curl-cffi decoding policy evidence')
    if 'native_runtime_file_sha256' in row or (require_native and kind != 'signer'):
        native = row.get('native_runtime_file_sha256')
        keys = {'python', 'ssl_extension', 'sqlite_extension', 'zlib_extension'}
        if kind == 'recorder':
            keys.update(('curl_cffi_extension', 'lxml_etree_extension'))
        if (kind == 'signer' or not isinstance(native, dict) or set(native) != keys
                or any(not isinstance(value, str) or not HASH.fullmatch(value) for value in native.values())):
            raise ValueError('Incomplete native artifact identity')
    if 'native_runtime_versions' in row or (require_native and kind != 'signer'):
        native = row.get('native_runtime_versions')
        keys = {'python','python_ssl','python_sqlite','python_zlib'}
        if kind == 'recorder':
            keys.update(('curl_cffi','lxml_libxml','lxml_libxslt'))
        if (kind == 'signer' or not isinstance(native,dict) or set(native) != keys
                or any(not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._+:/()-]{0,511}',v)
                       for v in native.values())):
            raise ValueError('Incomplete native version identity')
    if 'curl_native_zstd' in row or ((require_fixed_native_zstd or require_curl_native_zstd) and kind=='recorder'):
        validate_curl_native_zstd(row,kind,require_fixed=require_fixed_native_zstd)
    if 'curl_build_provenance' in row or (require_fixed_native_zstd and kind=='recorder'):
        if (kind!='recorder' or not {'/app/fixed_curl_build.py','/app/fixed_curl_inputs.py'} <= set(files)
                or not isinstance(row.get('curl_native_zstd'),dict)):
            raise ValueError('Missing fixed-native build provenance')
        validate_receipt(row.get('curl_build_provenance'),row['curl_native_zstd']['extension_sha256'])
    if 'native_linked_library_sha256' in row or (require_native and kind != 'signer'):
        native = row.get('native_linked_library_sha256')
        required = {'libc','libcrypto','libssl','libpython','libsqlite3','libz'}
        if (kind == 'signer' or not isinstance(native,dict) or not required <= set(native) <= required | {'libzstd'}
                or any(not isinstance(v,str) or not HASH.fullmatch(v) for v in native.values())):
            raise ValueError('Incomplete mapped native library identity')
    if kind == 'signer':
        built = row.get('builder_file_sha256')
        if (not IMAGE.fullmatch(str(row.get('builder_image_id', '')))
                or not isinstance(built, dict)
                or type(built.get('/src/Cargo.lock')) is not str
                or not HASH.fullmatch(built['/src/Cargo.lock'])
                or built.get('/src/target/release/ttl-live-api') != files['/usr/local/bin/ttl-live-api']):
            raise ValueError('Signer executable not bound to builder')
        if require_signer_native or 'signer_native_source' in row or 'signer_notices' in row:
            native=row.get('signer_native_source')
            if not isinstance(native,dict) or set(native)!={'rquickjs-sys','aws-lc-sys'}:
                raise ValueError('Missing signer native source evidence')
            for name,component in native.items():
                if (not isinstance(component,dict) or set(component)!={'crate_version','crate_sha256','native_version','source_header_sha256'}
                        or not isinstance(component['crate_version'],str)
                        or ('crates.io',name,component['crate_version']) not in identities
                        or not isinstance(component['native_version'],str)
                        or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',component['native_version'])
                        or any(not isinstance(component[k],str) or not HASH.fullmatch(component[k]) for k in ('crate_sha256','source_header_sha256'))):
                    raise ValueError('Invalid signer native source evidence')
            registry_stems={n+'-'+v for e,n,v in identities if e=='crates.io'}
            notices=row.get('signer_notices')
            if (not isinstance(notices,dict) or set(notices)!={'index_sha256','registry_packages','notice_files','notice_bytes','notice_gaps','distribution_approved'}
                    or notices['distribution_approved'] is not False or type(notices['index_sha256']) is not str
                    or not HASH.fullmatch(notices['index_sha256'])
                    or any(type(notices[k]) is not int or not 0<notices[k]<=limit for k,limit in
                           (('registry_packages',MAX_PACKAGES),('notice_files',1000),('notice_bytes',8*1024*1024)))
                    or not isinstance(notices['notice_gaps'],list) or len(notices['notice_gaps'])>notices['registry_packages']
                    or any(not isinstance(g,str) or not re.fullmatch(r'[A-Za-z0-9_.+\-]{1,256}',g) for g in notices['notice_gaps'])
                    or len(set(notices['notice_gaps']))!=len(notices['notice_gaps'])
                    or not len({n+'-'+v['crate_version'] for n,v in native.items()} | set(notices['notice_gaps']))<=notices['registry_packages']<=len(registry_stems)
                    or not set(notices['notice_gaps'])<=registry_stems):
                raise ValueError('Missing or invalid signer notice evidence')
    elif 'signer_native_source' in row or 'signer_notices' in row:
        raise ValueError('Unexpected signer evidence on non-signer image')
    osv = row.get('osv')
    if (not isinstance(osv, dict) or set(osv)!={'complete','checked','total','matches'}
            or osv.get('complete') is not True
            or type(osv.get('checked')) is not int or type(osv.get('total')) is not int
            or osv['checked'] != len(packages) or osv['total'] != len(packages)
            or not isinstance(osv.get('matches'), list)):
        raise ValueError('Incomplete advisory coverage')
    matched = set()
    for match in osv['matches']:
        if (not isinstance(match, dict) or set(match) != {'ecosystem', 'name', 'version', 'advisories'}
                or any(not isinstance(match[k], str) for k in ('ecosystem', 'name', 'version'))):
            raise ValueError('Invalid advisory match')
        ident = tuple(match[k] for k in ('ecosystem', 'name', 'version'))
        ids = match['advisories']
        if (ident not in identities or ident in matched or not isinstance(ids, list) or not ids
                or any(type(v) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',v) for v in ids) or len(set(ids)) != len(ids)):
            raise ValueError('Invalid advisory association')
        matched.add(ident)


def validate_curl_native_zstd(row,kind,*,require_fixed=False):
    observed=row.get('curl_native_zstd')
    files=row.get('native_runtime_file_sha256')
    versions=row.get('native_runtime_versions')
    banner=versions.get('curl_cffi','') if isinstance(versions,dict) else ''
    match=re.findall(r'(?:^| )zstd/([0-9]{1,3})\.([0-9]{1,2})\.([0-9]{1,2})(?= |$)',banner) if isinstance(banner,str) else []
    if (kind!='recorder' or not isinstance(observed,dict)
            or set(observed)!={'schema','version_number','extension_sha256','symbol_owner','impersonation_exported'}
            or type(observed['schema']) is not int or observed['schema']!=1
            or type(observed['version_number']) is not int or not 0<observed['version_number']<10000000
            or not isinstance(observed['extension_sha256'],str) or not HASH.fullmatch(observed['extension_sha256'])
            or not isinstance(files,dict) or observed['extension_sha256']!=files.get('curl_cffi_extension')
            or observed['symbol_owner']!='curl_cffi_extension' or observed['impersonation_exported'] is not True
            or len(match)!=1 or 'IMPERSONATE' not in banner):
        raise ValueError('Missing or inconsistent bundled zstd symbol identity')
    major,minor,patch=map(int,match[0])
    if observed['version_number']!=major*10000+minor*100+patch:
        raise ValueError('Bundled zstd symbol version differs from curl banner')
    if require_fixed and observed['version_number']!=10600:
        raise ValueError('Verified fixed zstd 1.6.0 native candidate required')


def load_bundle(directory, revision, *, require_native=False, require_signer_native=False, require_curl_policy=False,
                require_fixed_native_zstd=False, require_curl_native_zstd=False):
    if not REV.fullmatch(revision):
        raise ValueError('Exact reviewed revision required')
    reports, digest = {}, hashlib.sha256()
    # Sample the whole four-row namespace before and after reading. This
    # refuses mixed observations during a concurrent directory/file replacement;
    # it is not an atomic snapshot of a hostile writable artifact directory.
    parent=directory.lstat()
    if not stat.S_ISDIR(parent.st_mode):
        raise ValueError('Expected an inventory directory')
    paths={kind:directory/(kind+'-inventory.json') for kind in KINDS}
    stamps={kind:_inventory_stamp(path) for kind,path in paths.items()}
    for kind in KINDS:
        row, raw = read_json(paths[kind])
        validate(row, kind, revision, require_native=require_native, require_signer_native=require_signer_native,
                 require_curl_policy=require_curl_policy,require_fixed_native_zstd=require_fixed_native_zstd,
                 require_curl_native_zstd=require_curl_native_zstd)
        reports[kind] = row
        # Domain-separated, length-framed exact bytes, including image IDs.
        digest.update(kind.encode('ascii') + b'\0' + len(raw).to_bytes(8, 'big') + raw)
    if (_file_stamp(directory.lstat())!=_file_stamp(parent)
            or any(_inventory_stamp(path)!=stamps[kind] for kind,path in paths.items())):
        raise ValueError('Inventory bundle changed during read')
    return reports, digest.hexdigest()


def compare(reviewed, actual, revision, approved, *, require_native=False, require_signer_native=False, require_curl_policy=False,
            require_fixed_native_zstd=False, require_curl_native_zstd=False):
    options=dict(require_native=require_native,require_signer_native=require_signer_native,
                 require_curl_policy=require_curl_policy,require_fixed_native_zstd=require_fixed_native_zstd,
                 require_curl_native_zstd=require_curl_native_zstd)
    prior, digest = load_bundle(reviewed, revision, **options)
    if not HASH.fullmatch(approved) or approved != digest:
        raise ValueError('Reviewed inventory bundle digest mismatch')
    current, current_digest = load_bundle(actual, revision, **options)
    for kind in KINDS:
        # OCI publication labels legitimately change image IDs. Compare all
        # observed evidence except image IDs; no claim of full layer equality.
        excluded = {'image_id', 'builder_image_id'}
        if ({k: v for k, v in prior[kind].items() if k not in excluded}
                != {k: v for k, v in current[kind].items() if k not in excluded}):
            raise ValueError('Publication inventory differs from reviewed evidence: ' + kind)
    return {'schema': 1, 'revision': revision, 'reviewed_inventory_sha256': digest,
            'publication_inventory_sha256': current_digest,
            'image_ids': {k: current[k]['image_id'] for k in KINDS}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reviewed', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--actual', type=Path)
    parser.add_argument('--approved-digest')
    parser.add_argument('--require-native', action='store_true', help='Require selected mapped libraries and native identities in new review bundles')
    parser.add_argument('--require-signer-native', action='store_true', help='Require new signer native source and notice identities')
    parser.add_argument('--require-curl-policy', action='store_true', help='Require recorder decoding policy source and successful isolated probe')
    parser.add_argument('--require-curl-native-zstd', action='store_true', help='Require recorder bundled symbol identity, not a fixed-version or security clearance claim')
    parser.add_argument('--require-fixed-native-zstd',action='store_true',help='Require exact 1.6.0 bundled symbol and build provenance evidence; not security clearance')
    args = parser.parse_args()
    try:
        if args.actual is None and args.approved_digest is None:
            print(load_bundle(args.reviewed, args.revision, require_native=args.require_native, require_signer_native=args.require_signer_native, require_curl_policy=args.require_curl_policy,require_fixed_native_zstd=args.require_fixed_native_zstd,require_curl_native_zstd=args.require_curl_native_zstd)[1])
        elif args.actual is not None and args.approved_digest is not None:
            print(json.dumps(compare(args.reviewed, args.actual, args.revision, args.approved_digest,
                                     require_native=args.require_native, require_signer_native=args.require_signer_native, require_curl_policy=args.require_curl_policy,require_fixed_native_zstd=args.require_fixed_native_zstd,require_curl_native_zstd=args.require_curl_native_zstd), sort_keys=True))
        else:
            raise ValueError('Actual bundle and approved digest must be supplied together')
    except (ValueError, OSError, TypeError, RecursionError) as error:
        parser.exit(2, f'Release evidence rejected: {error}\n')


if __name__ == '__main__':
    main()
