"""Durable child-created ownership evidence for an exclusive capture output."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

EVIDENCE_NAME = '.capture-opened.json'
MAX_EVIDENCE_BYTES = 4096
_WINDOWS_STAT = os.name == 'nt'


def _identity(info):
    return [info.st_dev, info.st_ino]


def _nonce_valid(nonce):
    return isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce) is not None


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _signature(info):
    # CPython 3.12 Windows lstat exposes creation time as legacy ctime,
    # whereas fstat exposes the actual change time. Compare the explicitly
    # named birth time across both APIs; descriptor-local ctime is checked
    # separately across the read. POSIX keeps its change-time comparison.
    timestamp = (getattr(info, 'st_birthtime_ns', info.st_ctime_ns)
                 if _WINDOWS_STAT else info.st_ctime_ns)
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, timestamp)


def _workspace(output):
    info = output.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or output.parent.resolve(strict=True) != output.parent.absolute():
        raise ValueError('Invalid capture workspace')
    if os.name != 'nt' and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError('Capture workspace is not private')
    return info


def _sync_directory(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_open_evidence(output: Path, fd: int, nonce: str):
    """Only call after exclusive media open, before the first media write."""
    output = Path(output)
    if not _nonce_valid(nonce):
        raise ValueError('Invalid capture evidence nonce')
    workspace = _workspace(output)
    opened = os.fstat(fd)
    current = output.lstat()
    if not _regular(opened) or not _regular(current) or _identity(opened) != _identity(current) or opened.st_size != 0:
        raise ValueError('Capture output ownership changed')
    payload = {'version': 1, 'nonce': nonce, 'filename': output.name,
               'identity': _identity(opened), 'workspace_identity': _identity(workspace)}
    data = json.dumps(payload, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    if len(data) > MAX_EVIDENCE_BYTES:
        raise ValueError('Capture evidence exceeds limit')
    # Sync the new media inode before committing the evidence referring to it.
    os.fsync(fd)
    path = output.parent / EVIDENCE_NAME
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(path, flags, 0o600), 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(output.parent)
    if read_open_evidence(output, nonce, _identity(workspace)) != _identity(opened):
        raise ValueError('Capture evidence could not be verified')


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError('Duplicate evidence key')
        out[key] = value
    return out


def _read_verified(output, nonce, workspace_identity, *, allow_links=False):
    output = Path(output)
    if not _nonce_valid(nonce) or _identity(_workspace(output)) != workspace_identity:
        return None
    path = output.parent / EVIDENCE_NAME
    before = path.lstat()
    if not _regular(before) or not 0 < before.st_size <= MAX_EVIDENCE_BYTES:
        return None
    if os.name != 'nt' and (before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) & 0o077):
        return None
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if not _regular(opened) or _signature(opened) != _signature(before):
            return None
        data = stream.read(MAX_EVIDENCE_BYTES+1)
        after = os.fstat(stream.fileno())
    if (len(data) > MAX_EVIDENCE_BYTES or _signature(opened) != _signature(after)
            or opened.st_ctime_ns != after.st_ctime_ns):
        return None
    evidence = json.loads(data, object_pairs_hook=_no_duplicate_keys)
    media = output.lstat()
    if not stat.S_ISREG(media.st_mode) or media.st_nlink not in ((1, 2) if allow_links else (1,)):
        return None
    expected = {'version':1,'nonce':nonce,'filename':output.name,'identity':_identity(media),'workspace_identity':workspace_identity}
    if evidence != expected or type(evidence.get('version')) is not int:
        return None
    for key in ('identity','workspace_identity'):
        if not isinstance(evidence[key], list) or len(evidence[key]) != 2 or any(type(x) is not int for x in evidence[key]):
            return None
    # Media can grow during capture, but its identity and link policy must
    # still hold after reading the sidecar. Never return a stale inode proof.
    current_media = output.lstat()
    if (not stat.S_ISREG(current_media.st_mode) or _identity(current_media) != _identity(media)
            or current_media.st_nlink not in ((1, 2) if allow_links else (1,))
            or _signature(path.lstat()) != _signature(opened) or _identity(_workspace(output)) != workspace_identity):
        return None
    return _identity(media), _signature(opened)


def read_open_evidence(output: Path, nonce: str, workspace_identity: list, *, allow_links=False):
    """Return the verified output identity, including an empty newly-opened file."""
    try:
        result = _read_verified(output, nonce, workspace_identity, allow_links=allow_links)
        return result[0] if result else None
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return None


def remove_open_evidence(output: Path, nonce: str, workspace_identity: list, *, media_identity=None):
    """Remove only a verified sidecar after durable publication, before source unlink."""
    try:
        result = _read_verified(output, nonce, workspace_identity, allow_links=True)
        path = Path(output).parent / EVIDENCE_NAME
        if result is None or (media_identity is not None and result[0] != media_identity) or _signature(path.lstat()) != result[1]:
            return False
        path.unlink()
        _sync_directory(path.parent)
        return True
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return False


def retire_published_capture(source, target, identity, workspace_identity, *, evidence_nonce=None):
    """Retire a verified staging link only after the caller commits its index.

    Retain the ownership evidence until the source link is removed durably.
    If retirement is interrupted, never sacrifice the staged source or an
    unverified sidecar merely to remove a leftover workspace.
    """
    source, target = Path(source), Path(target)
    if (not source.is_absolute() or not source.parent.name.startswith('.capture-')
            or target not in (source.parent.parent / source.name,
                              source.parent.parent / (source.stem + '-recovered' + source.suffix))):
        return False
    directory_fd = public_fd = None
    try:
        if _identity(_workspace(source)) != workspace_identity:
            return False
        evidence = None
        if evidence_nonce is not None:
            evidence = _read_verified(source, evidence_nonce, workspace_identity, allow_links=True)
            if evidence is None or evidence[0] != identity:
                return False

        if os.name != 'nt':
            flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
            directory_fd = os.open(source.parent, flags)
            public_fd = os.open(target.parent, flags)
            if (_identity(os.fstat(directory_fd)) != workspace_identity
                    or _identity(os.fstat(public_fd)) != _identity(target.parent.lstat())):
                return False

        def inspect(path, fd):
            return path.lstat() if fd is None else os.stat(path.name, dir_fd=fd, follow_symlinks=False)

        def verified(info):
            return stat.S_ISREG(info.st_mode) and info.st_nlink == 2 and _identity(info) == identity

        sidecar = source.parent / EVIDENCE_NAME
        if evidence is not None and _signature(inspect(sidecar, directory_fd)) != evidence[1]:
            return False
        # Recheck the public link immediately before unlinking the private
        # link, using the captured directory descriptors on POSIX.
        if (_identity(_workspace(source)) != workspace_identity
                or not verified(inspect(source, directory_fd))
                or not verified(inspect(target, public_fd))):
            return False
        if directory_fd is None:
            source.unlink()
        else:
            os.unlink(source.name, dir_fd=directory_fd)
            os.fsync(directory_fd)

        if evidence is not None:
            if _signature(inspect(sidecar, directory_fd)) != evidence[1]:
                return False
            if directory_fd is None:
                sidecar.unlink()
            else:
                os.unlink(sidecar.name, dir_fd=directory_fd)
                os.fsync(directory_fd)
        return True
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return False
    finally:
        if public_fd is not None:
            os.close(public_fd)
        if directory_fd is not None:
            os.close(directory_fd)
