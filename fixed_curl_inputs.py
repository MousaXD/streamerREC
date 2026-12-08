"""Prepare an offline experimental stable-Python/fixed-native curl fixture.

This is NOT a wheel installer, canonical build, release gate override or
deployment tool. Supply the reviewed upstream archives; only a new disposable
directory may be written. Build the small CFFI wrapper separately with no
network, and test it by an explicit read-only Python path in an isolated image.
The stable Python release normally uses curl-impersonate 2.3.1; the newer
2.4.2 archive is an experimental compatibility combination.
"""
from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path, PurePosixPath
import stat
import tarfile
import zipfile

from curl_content_policy import MODULE, transform
import os


SOURCE_ROOT = 'curl_cffi-0.17.0'
ASSETS = {
    'source': (282294, '31ee8500d06d6502ce1ec0b7ded1c5aa8e8f3401bbe37ccd78d6153d859d8f3c'),
    'native': (27197479, '41ef1eabf946270ba55056f5e1505ce28728fc736371a6d1c8810ad6ad2c8dba'),
    'cffi': (221822, 'c1453022f490d2459a11819d83ad1d586e9ff65a12ac3e705ffebd46d3685dcf'),
    'pycparser': (62600, 'a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e'),
}


def read_bytes(path, limit):
    """Bounded, regular named input; the pinned digest authenticates bytes."""
    named = path.lstat()
    if not stat.S_ISREG(named.st_mode):
        raise ValueError('Regular fixture input required')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                 | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise ValueError('Unexpected fixture input size')
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if len(data) != before.st_size or not identity(named)==identity(before)==identity(after)==identity(path.lstat()):
            raise ValueError('Fixture input changed during read')
        return data


def verified_inputs(paths):
    if set(paths) != set(ASSETS):
        raise ValueError('Exactly four reviewed fixture archives required')
    result = {}
    for name, (size, digest) in ASSETS.items():
        raw = read_bytes(paths[name], size)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Unreviewed wrapper fixture input: ' + name)
        result[name] = raw
    return result


def member_path(name):
    # Reject alternate separators, drives, dot segments and aliases before
    # creating anything. All these upstream archives have ordinary POSIX names.
    parts = name.rstrip('/').split('/')
    if not parts or any(not p or p in ('.', '..') or '\\' in p or ':' in p or '\x00' in p for p in parts):
        raise ValueError('Unsafe archive member name')
    return PurePosixPath(*parts)


def bounded_members(members, count, total, size):
    if len(members) > count or sum(size(m) for m in members) > total:
        raise ValueError('Archive fixture exceeds layout bounds')


def source_files(raw, *, patched=True):
    result = {}
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
        members = archive.getmembers()
        bounded_members(members, 1000, 8 * 1024**2, lambda m: m.size)
        for member in members:
            path = member_path(member.name)
            if path.parts[0] != SOURCE_ROOT or path in seen or not (member.isfile() or member.isdir()):
                raise ValueError('Unexpected stable source archive member')
            seen.add(path)
            if member.isfile():
                if len(path.parts) < 2:
                    raise ValueError('Unexpected source root file')
                with archive.extractfile(member) as stream:
                    payload = stream.read(member.size + 1)
                if len(payload) != member.size:
                    raise ValueError('Incomplete source member')
                result[path] = payload
    policy = PurePosixPath(SOURCE_ROOT, MODULE)
    for required in (policy, PurePosixPath(SOURCE_ROOT, 'scripts/build.py'),
                     PurePosixPath(SOURCE_ROOT, 'ffi/shim.c'),
                     PurePosixPath(SOURCE_ROOT, 'LICENSE')):
        if required not in result:
            raise ValueError('Required stable source fixture member absent')
    transformed = transform(result[policy])
    if patched:
        result[policy] = transformed
    return result


def native_archive(raw):
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
        members = archive.getmembers()
        bounded_members(members, 4096, 256 * 1024**2, lambda m: m.size)
        matches = [m for m in members if PurePosixPath(m.name).name == 'libcurl-impersonate.a']
        if (len(matches) != 1 or matches[0].name != 'libcurl-impersonate.a'
                or not matches[0].isfile() or not 0 < matches[0].size <= 128 * 1024**2):
            raise ValueError('Unexpected native static archive layout')
        with archive.extractfile(matches[0]) as stream:
            payload = stream.read(matches[0].size + 1)
        if len(payload) != matches[0].size or not payload.startswith(b'!<arch>\n'):
            raise ValueError('Incomplete or invalid native static archive')
        return payload


def wheel_files(raw):
    result = {}
    seen = set()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        bounded_members(members, 1000, 16 * 1024**2, lambda m: m.file_size)
        for member in members:
            path = member_path(member.filename)
            mode = stat.S_IFMT(member.external_attr >> 16)
            if path in seen or mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError('Ambiguous or nonregular build wheel member')
            seen.add(path)
            if (member.is_dir() and mode == stat.S_IFREG
                    or not member.is_dir() and mode == stat.S_IFDIR):
                raise ValueError('Conflicting wheel member type')
            if not member.is_dir():
                with archive.open(member) as stream:
                    payload = stream.read(member.file_size + 1)
                if len(payload) != member.file_size:
                    raise ValueError('Incomplete build wheel member')
                result[path] = payload
    return result


def prepare(paths, output, *, patched=True):
    raw = verified_inputs(paths)
    sources = source_files(raw['source'], patched=patched)
    native = native_archive(raw['native'])
    deps = wheel_files(raw['cffi'])
    parser = wheel_files(raw['pycparser'])
    if deps.keys() & parser.keys():
        raise ValueError('Build wheel file collision')
    deps.update(parser)
    files = {PurePosixPath('src', p): data for p, data in sources.items()}
    files.update({PurePosixPath('deps', p): data for p, data in deps.items()})
    files[PurePosixPath('native/libcurl-impersonate.a')] = native
    if any(parent in files for path in files for parent in path.parents):
        raise ValueError('Archive file/directory collision')
    # A caller-owned, newly created scratch parent is required. Never merge
    # into an existing fixture, checkout, interpreter or installation tree.
    output.mkdir(mode=0o755)
    for folder in ('build', 'home', 'tmp'):
        (output / folder).mkdir(mode=0o755)
    for path, data in files.items():
        target = output.joinpath(*path.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(data)
    return hashlib.sha256(native).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ASSETS:
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        digest = prepare({name: getattr(args, name) for name in ASSETS}, args.output)
    except (ValueError, OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        parser.exit(2, f'Experimental wrapper fixture rejected: {type(error).__name__}\n')
    print('Prepared experimental static native archive SHA-256:', digest)


if __name__ == '__main__':
    main()
