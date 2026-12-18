"""Private, consistent SQLite snapshots for pre-deployment recovery.

The source is opened read-only and copied using SQLite's online backup API.
The CLI can stream the verified database to a private host file from a
container; never display or log that stream, since it may contain credentials.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path


def _regular(path: Path) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('Database must be a regular file, not a symlink')


def _read_only(path: Path):
    _regular(path)
    initial = path.lstat()
    connection = sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=3)
    try:
        named = path.lstat()
        if not stat.S_ISREG(named.st_mode) or (initial.st_dev, initial.st_ino) != (named.st_dev, named.st_ino):
            raise ValueError('Database identity changed at snapshot open')
        return connection
    except BaseException:
        connection.close()
        raise


def _summary(db: sqlite3.Connection) -> dict:
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('SQLite integrity check failed')
    for table, required in (('entities', {'kind', 'id', 'payload'}),
                            ('jobs', {'id', 'updated', 'payload'}),
                            ('revisions', {'id', 'saved'})):
        columns = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
        if not required <= columns:
            raise ValueError('Unexpected SQLite state schema')
    # Verify the expected schema and count receipts without emitting any
    # record payload, creator identity, setting, cookie or password hash.
    channels = total = active = receipts = 0
    for kind, payload in db.execute('SELECT kind,payload FROM entities'):
        if kind not in ('channels', 'recordings', 'settings'):
            raise ValueError('Unknown state entity kind')
        record = json.loads(payload)
        if kind in ('channels', 'recordings') and not isinstance(record, dict):
            raise ValueError('Invalid record in snapshot')
        if kind == 'channels':
            channels += 1
        elif kind == 'recordings':
            total += 1
            active += record.get('status') in ('starting', 'recording')
            receipts += bool(record.get('backup'))
    jobs = 0
    for job_id, payload in db.execute('SELECT id,payload FROM jobs'):
        job = json.loads(payload)
        if not isinstance(job, dict):
            raise ValueError('Invalid job in snapshot')
        if job.get('state') in ('running', 'pausing', 'cancelling', 'paused', 'interrupted'):
            ids = job.get('ids')
            done = job.get('done')
            if (job.get('id') != job_id or not isinstance(job.get('action'), str)
                or not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)
                or type(done) is not int or not 0 <= done <= len(ids)):
                raise ValueError('Incomplete resumable job in snapshot')
        jobs += 1
    revision = db.execute('SELECT saved FROM revisions WHERE id=1').fetchone()
    if revision is None:
        raise ValueError('No committed state revision')
    return {'integrity': 'ok', 'channels': channels, 'recordings': total,
            'active': active, 'backup_receipts': receipts, 'jobs': jobs}


def verify_snapshot(path: Path) -> dict:
    with contextlib.closing(_read_only(Path(path))) as db:
        return _summary(db)


def snapshot_database(source: Path, destination: Path, *, timeout: float = 30) -> dict:
    source, destination = Path(source), Path(destination)
    _regular(source)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Snapshot destination already exists')
    if destination.parent.is_symlink() or not destination.parent.is_dir():
        raise ValueError('Snapshot directory must already exist and not be a symlink')
    if shutil.disk_usage(destination.parent).free < source.stat().st_size + 2 * 1024 * 1024:
        raise OSError('Insufficient snapshot storage')
    deadline = time.monotonic() + timeout
    fd, tmp = tempfile.mkstemp(prefix='.snapshot-', dir=destination.parent)
    os.close(fd)
    temporary = Path(tmp)
    try:
        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError('SQLite backup deadline reached')
        with contextlib.closing(_read_only(source)) as src, contextlib.closing(sqlite3.connect(temporary, timeout=3)) as dst:
            src.backup(dst, pages=128, progress=progress, sleep=.05)
            summary = _summary(dst)
        with temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        # Atomic, no-overwrite publication on the same filesystem. A racing
        # existing destination is preserved; no replacement is attempted.
        os.link(temporary, destination)
        if os.name != 'nt':
            directory_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return summary
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', type=Path)
    mode.add_argument('--stream', action='store_true', help='Raw private database; redirect to a mode-0600 file, never a terminal')
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args()
    try:
        if args.check:
            print(json.dumps(verify_snapshot(args.source), sort_keys=True))
        elif args.output:
            print(json.dumps(snapshot_database(args.source, args.output), sort_keys=True))
        else:
            if sys.stdout.isatty():
                raise ValueError('Refusing to stream private database to a terminal')
            with tempfile.TemporaryDirectory(prefix='streamrec-snapshot-') as directory:
                path = Path(directory) / 'snapshot.sqlite3'
                snapshot_database(args.source, path)
                with path.open('rb') as stream:
                    shutil.copyfileobj(stream, sys.stdout.buffer, 64 * 1024)
                sys.stdout.buffer.flush()
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'Snapshot failed ({type(exc).__name__}); no database contents emitted by diagnostics', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
