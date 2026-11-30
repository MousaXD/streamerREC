#!/usr/bin/env python3
"""Structural privacy-minimization check for a prospective public source branch.

This is NOT a license clearance, secret scanner, or a runtime test. Check all
new reachable commits, not only HEAD: deleting a captured fixture at the tip
would still expose it through history. No file contents or credentials logged.
"""
from __future__ import annotations

import argparse
from pathlib import PurePosixPath
import re
import subprocess

BASE = 'dc39037cc2a8b39a7012ad448822f72c4f7dd057'
ROOT_FILES = frozenset({'.dockerignore', '.gitattributes', '.gitignore',
                       'Cargo.toml', 'Cargo.lock', 'Dockerfile', 'README.md', 'LICENSE',
                       'THIRD_PARTY_NOTICES.md', 'STREAMREC_INTEGRATION.md'})
SOURCE_SUFFIXES = frozenset({'.rs', '.toml', '.proto', '.md', '.h', '.c', '.sh', '.js'})
SPECIAL = frozenset({'LICENSE', 'LICENSE.upstream', 'UPSTREAM', 'live'})


def allowed(path: str, mode: str = '100644', kind: str = 'blob') -> bool:
    parts = PurePosixPath(path).parts
    if len(parts) < 2 or parts[0] != 'signer' or mode not in ('100644', '100755') or kind != 'blob':
        return False
    if len(parts) == 2:
        return parts[1] in ROOT_FILES
    if path in ('signer/scripts/bench/counting_allocator.rs', 'signer/scripts/collect_registry_notices.py'):
        return True
    if len(parts) < 4 or parts[1] != 'crates':
        return False
    if any(p.startswith('.') or p.lower() in {'target', 'node_modules', 'fixtures', 'captures', 'secrets'} for p in parts[2:]):
        return False
    name = parts[-1]
    # Pinned Rust source module (not a runtime cookie file). Any other
    # credential-like filename needs a separate explicit path review.
    if path == 'signer/crates/ttl-sign-core/src/cookie.rs':
        return True
    if re.search(r'(^|[._-])(credential|session|cookie|secret|private[-_]?key|webmssdk)([._-]|$)', name, re.I):
        return False
    if name == 'live':
        return path == 'signer/crates/ttl-live-native/examples/live'
    return name in SPECIAL or PurePosixPath(name).suffix in SOURCE_SUFFIXES


def git(*args: str, cwd=None) -> bytes:
    return subprocess.check_output(['git', *args], cwd=cwd, stderr=subprocess.PIPE, timeout=20)


def revision(ref: str, cwd=None) -> str:
    sha = git('rev-parse', '--verify', '--end-of-options', ref + '^{commit}', cwd=cwd).decode().strip()
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('Unverified commit identity')
    return sha


def tree(ref: str, cwd=None):
    raw = git('ls-tree', '-r', '-z', ref, '--', 'signer', cwd=cwd)
    if len(raw) > 2_000_000:
        raise ValueError('Signer tree exceeds bounded review size')
    for row in raw.split(b'\0'):
        if not row:
            continue
        meta, name = row.split(b'\t', 1)
        mode, kind, _digest = meta.decode('ascii').split(' ')
        yield name.decode('utf-8', errors='strict'), mode, kind


def inspect(base: str, ref: str, cwd=None) -> tuple[int, int, set[str]]:
    base, ref = revision(base, cwd), revision(ref, cwd)
    git('merge-base', '--is-ancestor', base, ref, cwd=cwd)
    if list(tree(base, cwd)):
        raise ValueError('Expected source-free reviewed baseline')
    commits = git('rev-list', '--max-count=257', ref, '^' + base, cwd=cwd).decode().splitlines()
    if not commits or len(commits) > 256:
        raise ValueError('Expected bounded new release history')
    excluded = set()
    count = 0
    for commit in commits:
        rows = list(tree(commit, cwd))
        if len(rows) > 1500:
            raise ValueError('Signer tree exceeds review file limit')
        if commit == ref:
            count = len(rows)
        for path, mode, kind in rows:
            if not allowed(path, mode, kind):
                # Only show top-level group, never potentially sensitive filenames.
                group = PurePosixPath(path).parts[1] if len(PurePosixPath(path).parts) > 1 else 'unknown'
                excluded.add(group if group in {'android', 'fixtures', 'sdk', 'packages', 'scripts', 'examples', 'docs', 'spikes', 'fuzz', 'crates', '.github'} else 'other')
    current = {path for path, _, _ in tree(ref, cwd)}
    required = {'signer/Cargo.toml', 'signer/Cargo.lock', 'signer/Dockerfile',
                'signer/THIRD_PARTY_NOTICES.md', 'signer/STREAMREC_INTEGRATION.md', 'signer/LICENSE',
                'signer/crates/ttl-live-proto/LICENSE.upstream',
                'signer/crates/ttl-live-api/Cargo.toml'}
    if not required <= current:
        raise ValueError('Required source, lockfile or notices missing')
    return len(commits), count, excluded


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('ref', nargs='?', default='HEAD')
    p.add_argument('--base', default=BASE)
    args = p.parse_args()
    try:
        commits, files, excluded = inspect(args.base, args.ref)
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        print('FAIL: source provenance/history or required files could not be verified')
        return 1
    if excluded:
        print('FAIL: excluded signer paths occur in reachable history; groups: ' + ', '.join(sorted(excluded)))
        return 1
    print(f'PASS: {commits} new reachable commit(s), {files} signer source files at tip; structural check only')
    print('License, content privacy, dependency and runtime approval remain separate release gates.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
