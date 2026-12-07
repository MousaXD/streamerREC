"""Bind manual publication to reviewed, complete canonical inventory evidence.

This compares bounded public inventory observations, not entire image layers.
It is not a signature, SBOM, security clearance or deployment authorization.
No registry, Docker or network operations occur here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re

KINDS = ('recorder', 'egress', 'ingress', 'signer')
REV = re.compile(r'[0-9a-f]{40}')
HASH = re.compile(r'[0-9a-f]{64}')
IMAGE = re.compile(r'sha256:[0-9a-f]{64}')
MAX_BYTES = 2 * 1024 * 1024
MAX_PACKAGES = 2000


def read_json(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected a regular inventory file')
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError('Inventory size outside limit')

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique), raw


def validate(row, kind, revision, *, require_native=False):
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
    os_packages = row.get('os_packages')
    if not isinstance(os_packages, list) or not 0 < len(os_packages) <= MAX_PACKAGES:
        raise ValueError('Missing OS inventory')
    names = set()
    for package in os_packages:
        if (not isinstance(package, dict) or set(package) != {'binary', 'version', 'source', 'source_version'}
                or any(not isinstance(v, str) or not v for v in package.values())
                or package['binary'] in names
                or not any(e.startswith('Debian:') and n == package['source'] and v == package['source_version']
                           for e, n, v in identities)):
            raise ValueError('OS package/source inventory inconsistent')
        names.add(package['binary'])
    files = row.get('verified_file_sha256')
    required = {'recorder': {'/app/main.py', '/app/index.html', '/app/requirements.lock', '/usr/local/bin/yt-dlp'},
                'ingress': {'/app/ingress.py'}, 'egress': {'/etc/squid/squid.conf'},
                'signer': {'/usr/local/bin/ttl-live-api'}}[kind]
    if (not isinstance(files, dict) or not required <= set(files)
            or any(not HASH.fullmatch(str(v)) for v in files.values())):
        raise ValueError('Missing verified file identity')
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
                or not HASH.fullmatch(str(built.get('/src/Cargo.lock', '')))
                or built.get('/src/target/release/ttl-live-api') != files['/usr/local/bin/ttl-live-api']):
            raise ValueError('Signer executable not bound to builder')
    osv = row.get('osv')
    if (not isinstance(osv, dict) or osv.get('complete') is not True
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
                or any(not isinstance(v, str) or not v for v in ids) or len(set(ids)) != len(ids)):
            raise ValueError('Invalid advisory association')
        matched.add(ident)


def load_bundle(directory, revision, *, require_native=False):
    if not REV.fullmatch(revision):
        raise ValueError('Exact reviewed revision required')
    reports, digest = {}, hashlib.sha256()
    for kind in KINDS:
        row, raw = read_json(directory / (kind + '-inventory.json'))
        validate(row, kind, revision, require_native=require_native)
        reports[kind] = row
        # Domain-separated, length-framed exact bytes, including image IDs.
        digest.update(kind.encode('ascii') + b'\0' + len(raw).to_bytes(8, 'big') + raw)
    return reports, digest.hexdigest()


def compare(reviewed, actual, revision, approved, *, require_native=False):
    prior, digest = load_bundle(reviewed, revision, require_native=require_native)
    if not HASH.fullmatch(approved) or approved != digest:
        raise ValueError('Reviewed inventory bundle digest mismatch')
    current, current_digest = load_bundle(actual, revision, require_native=require_native)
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
    args = parser.parse_args()
    try:
        if args.actual is None and args.approved_digest is None:
            print(load_bundle(args.reviewed, args.revision, require_native=args.require_native)[1])
        elif args.actual is not None and args.approved_digest is not None:
            print(json.dumps(compare(args.reviewed, args.actual, args.revision, args.approved_digest,
                                     require_native=args.require_native), sort_keys=True))
        else:
            raise ValueError('Actual bundle and approved digest must be supplied together')
    except (ValueError, OSError, TypeError, RecursionError) as error:
        parser.exit(2, f'Release evidence rejected: {error}\n')


if __name__ == '__main__':
    main()
