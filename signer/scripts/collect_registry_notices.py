#!/usr/bin/env python3
"""Package selected locked registry license files; not a legal compliance audit."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tomllib

NAME = re.compile(r'[A-Za-z0-9_-]+')
VERSION = re.compile(r'[A-Za-z0-9.+-]+')
NOTICE = re.compile(r'^(licen[cs]e|copying|copyright|notice|third[-_ ]?party|unlicense|authors)([._ -]|$)', re.I)
LICENSE = re.compile(r'^(licen[cs]e|copying|unlicense)([._ -]|$)', re.I)
REGISTRY = 'registry+https://github.com/rust-lang/crates.io-index'
MAX_FILE = 512 * 1024
MAX_TOTAL = 8 * 1024 * 1024
MAX_FILES = 1000
# Published 3.3.0 packages omit standalone license files. These are build
# tools, not runtime dependencies according to the normal-edge graph.
PROTOC_GAPS = frozenset(('protoc-bin-vendored', *('protoc-bin-vendored-' + name for name in (
    'linux-aarch_64', 'linux-ppcle_64', 'linux-s390_64', 'linux-x86_32', 'linux-x86_64',
    'macos-aarch_64', 'macos-x86_64', 'win32'))))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def graph(raw, locked):
    result = {}
    for row in raw.splitlines():
        if not row.strip():
            continue
        m = re.fullmatch(r'([\w-]+) v([^\s|]+)(?: [^|]+)?\|(.*)', row)
        if not m:
            raise ValueError('Unexpected cargo tree row')
        name, version, expression = m.groups()
        key = (name, version)
        expression = expression.removesuffix(' (*)').strip()
        if key not in locked or (key in result and result[key] != expression):
            raise ValueError('Inconsistent locked graph')
        result[key] = expression
    if ('ttl-live-api', '0.1.0') not in result:
        raise ValueError('Broker missing from graph')
    return result


def read_text(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE:
        raise ValueError('Invalid notice file type/size')
    data = path.read_bytes()
    data.decode('utf-8')
    if b'\0' in data or len(data) != info.st_size:
        raise ValueError('Invalid notice text')
    return data


def notices(root, declared):
    paths = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        here = Path(directory)
        dirs[:] = sorted(name for name in dirs if not name.startswith('.') and not (here/name).is_symlink())
        for name in files:
            if NOTICE.match(name):
                paths.add((here/name).relative_to(root))
    if declared:
        path = Path(declared)
        if path.is_absolute() or '..' in path.parts or not path.parts or any((root/parent).is_symlink() for parent in path.parents):
            raise ValueError('Invalid declared license path')
        paths.add(path)
    return sorted(paths)


def collect(lock_bytes, all_tree, normal_tree, registry_src, out, target):
    locked = {}
    for row in tomllib.loads(lock_bytes.decode())['package']:
        key = row['name'], row['version']
        if key in locked or not NAME.fullmatch(key[0]) or not VERSION.fullmatch(key[1]):
            raise ValueError('Invalid/ambiguous locked package')
        if 'source' in row and (row['source'] != REGISTRY or not re.fullmatch(r'[0-9a-f]{64}', row.get('checksum', ''))):
            raise ValueError('Unreviewed registry source or checksum')
        locked[key] = row
    selected = graph(all_tree, locked)
    normal = graph(normal_tree, locked)
    if not normal.keys() <= selected.keys():
        raise ValueError('Inconsistent normal/build graphs')
    roots = [p for p in registry_src.iterdir() if p.is_dir() and not p.is_symlink() and re.fullmatch(r'index\.crates\.io-[0-9a-f]+', p.name)]
    if len(roots) != 1:
        raise ValueError('Expected one crates.io registry cache')
    root = roots[0]
    entries = []
    total = count = 0
    gaps = []
    out.mkdir(mode=0o755)
    for (name, version), expression in sorted(selected.items()):
        row = locked[(name, version)]
        if 'source' not in row:
            continue  # workspace MIT and schema notices supplied separately
        dirname = f'{name}-{version}'
        package = root/dirname
        if not package.is_dir() or package.is_symlink():
            raise ValueError(f'Missing selected registry package: {dirname}')
        manifest = tomllib.loads(read_text(package/'Cargo.toml').decode())['package']
        if (manifest['name'], manifest['version']) != (name, version) or manifest.get('license', '') != expression:
            raise ValueError(f'Package metadata mismatch: {dirname}')
        vcs = package/'.cargo_vcs_info.json'
        revision = json.loads(read_text(vcs)).get('git', {}).get('sha1') if vcs.exists() else None
        if revision is not None and not re.fullmatch(r'[0-9a-f]{40}', revision):
            raise ValueError('Invalid registry VCS revision')
        entry = {'package': name, 'version': version, 'license_metadata': expression,
                 'normal_edge_graph': (name, version) in normal, 'registry_checksum': row['checksum'],
                 'source': f'https://crates.io/crates/{name}/{version}', 'upstream_revision': revision, 'files': []}
        paths = notices(package, manifest.get('license-file'))
        for relative in paths:
            data = read_text(package/relative)
            count += 1
            total += len(data)
            if count > MAX_FILES or total > MAX_TOTAL:
                raise ValueError('Notice package exceeds bounded size')
            dest = out/dirname/relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            dest.chmod(0o644)
            entry['files'].append({'path': str(relative), 'sha256': sha(data), 'bytes': len(data)})
        has_root = any(len(path.parts) == 1 and LICENSE.match(path.name) for path in paths) or bool(manifest.get('license-file'))
        if not has_root:
            # Exact published versions share a repository commit with the
            # selected umbrella crate; do not fabricate a missing license.
            if name in ('rquickjs-core', 'rquickjs-sys') and version in ('0.14.0', '0.15.0'):
                sibling = root/f'rquickjs-{version}'
                other = json.loads(read_text(sibling/'.cargo_vcs_info.json'))['git']['sha1']
                if ('rquickjs', version) not in selected or revision is None or revision != other or expression != 'MIT':
                    raise ValueError('QuickJS shared project notice provenance mismatch')
                read_text(sibling/'LICENSE')
                entry['notice_gap'] = f'No crate-root license text; shared project MIT text in selected rquickjs-{version}/LICENSE (same upstream commit); review scope independently.'
            elif name in PROTOC_GAPS and version == '3.3.0' and not entry['normal_edge_graph'] and not paths:
                entry['notice_gap'] = 'Published build-only crate has no standalone license text; metadata only; independent review required.'
            else:
                raise ValueError(f'Unreviewed missing crate-root license notice: {dirname}')
            gaps.append(dirname)
        entries.append(entry)
    index = {'scope': 'selected broker normal/build Cargo graph, not proof of final linkage',
             'target': target, 'lock_sha256': sha(lock_bytes), 'registry_packages': len(entries),
             'notice_files': count, 'notice_bytes': total, 'notice_gaps': gaps,
             'source_repository': 'https://github.com/MousaXD/streamerREC',
             'source_revision_evidence': 'Use image OCI source/revision labels and matching Cargo.lock; local unlabelled builds are not source attestations.',
             'distribution_approved': False, 'packages': entries}
    (out/'INDEX.json').write_text(json.dumps(index, indent=2, sort_keys=True)+'\n')
    return index


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    target = next(line.split(': ', 1)[1] for line in subprocess.check_output(['rustc', '-vV'], text=True).splitlines() if line.startswith('host: '))
    def tree(edges):
        return subprocess.check_output(['cargo', 'tree', '--locked', '--offline', '-p', 'ttl-live-api', '-e', edges,
                                        '--target', target, '--prefix', 'none', '--format', '{p}|{l}'], text=True)
    result = collect(Path('Cargo.lock').read_bytes(), tree('normal,build'), tree('normal'),
                     Path(os.environ.get('CARGO_HOME', str(Path.home()/'.cargo')))/'registry/src', args.output, target)
    print(f"Collected {result['notice_files']} notice files ({result['notice_bytes']} bytes) from {result['registry_packages']} selected registry packages; {len(result['notice_gaps'])} explicit gaps; no legal clearance.")


if __name__ == '__main__':
    main()
