#!/usr/bin/env python3
"""Offline snapshot, audit and non-overwriting migration of StreamRec metadata.

Use only a stopped, drained recorder or a disposable copy. Bundles contain
private settings. A supplied anchor is assumed authenticated by the operator;
the file in the bundle is not an independent witness. Nothing is deployed.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile

# Direct CLI execution places scripts/ rather than the source root on sys.path.
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import state_store

_NAME = 'state.json'
_DATABASE = 'state.sqlite3'
_REMOVALS = 'state.sqlite3.removals'
_MANIFEST = 'manifest.json'
_NAMES = (_DATABASE, _NAME, _REMOVALS)
_BUNDLE_SCHEMA = 1
_DIGEST = re.compile(r'[a-f0-9]{64}\Z')
_ACTIVE_JOBS = ('running', 'pausing', 'cancelling')
_RESUMABLE_JOBS = ('paused', 'interrupted')
_INDEX_DDL = (
    'CREATE INDEX jobs_v1_recent ON jobs(updated DESC,id DESC)',
    "CREATE INDEX jobs_v1_terminal ON jobs(updated DESC,id DESC) "
    "WHERE json_extract(payload,'$.state') IN ('completed','cancelled')",
)


class BundlePublicationUncertain(OSError):
    """The final directory sync failed after the completion marker linked."""


def _fail(message):
    raise ValueError(message)


def _identity(path):
    return _identity_info(path.lstat())


def _identity_info(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        _fail('Metadata bundle requires private regular files with one link and the current owner')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, stat.S_IMODE(info.st_mode)


def _exists(path):
    return os.path.lexists(path)


@contextmanager
def _source_lock(root):
    # This uses the same non-blocking POSIX directory fence as application_owner,
    # but never creates the source lock name during check or snapshot.
    if os.name != 'posix':
        _fail('Stopped-state bundle tooling requires the POSIX directory owner fence')
    import fcntl
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    def check():
        opened, named = os.fstat(descriptor), root.lstat()
        if (not stat.S_ISDIR(named.st_mode) or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
            _fail('Metadata directory changed during the operation')
        if any(_exists(root / (_DATABASE + suffix)) for suffix in ('-journal', '-wal', '-shm')):
            _fail('SQLite journal or WAL sidecar exists; preserve it and resolve on a copy before proceeding')
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check()
        yield check
        check()
    finally:
        os.close(descriptor)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _digest_or_copy(source, destination=None):
    expected = _identity(source)
    digest = hashlib.sha256()
    count = 0
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if _identity_info(os.fstat(stream.fileno())) != expected:
            _fail('Metadata file changed before read')
        if destination is None:
            while chunk := stream.read(256 * 1024):
                count += len(chunk)
                digest.update(chunk)
        else:
            outfd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(outfd, 'wb') as out:
                while chunk := stream.read(256 * 1024):
                    count += len(chunk)
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
        if (count != expected[2] or _identity_info(os.fstat(stream.fileno())) != expected
                or _identity(source) != expected):
            _fail('Metadata file changed during read')
    return {'sha256': digest.hexdigest(), 'bytes': count}


def _files(root):
    paths = {name: _identity(root / name) for name in _NAMES if _exists(root / name)}
    if not {_DATABASE, _NAME} <= paths.keys():
        _fail('A committed SQLite database and rollback JSON must both exist')
    return paths


def _load_json(path):
    checked = _identity(path)
    # This helper only reads anchors and manifests; the legacy export has its own bound.
    if not 0 < checked[2] <= 16 * 1024:
        _fail('Bundle manifest or anchor outside size limit')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if _identity_info(os.fstat(stream.fileno())) != checked:
            _fail('Manifest or anchor changed at open')
        raw = stream.read(16 * 1024 + 1)
        if (len(raw) != checked[2] or _identity_info(os.fstat(stream.fileno())) != checked
                or _identity(path) != checked):
            _fail('Manifest or anchor changed during read')
    return state_store._strict_snapshot_json(raw)


def _logical_database(root):
    """Read and validate the complete logical DB under the directory fence."""
    # Immutable SQLite intentionally ignores journals. The source lock also
    # rejects sidecars, and the database header must show rollback mode even
    # when a WAL-mode connection has already removed its empty sidecars.
    descriptor = os.open(root / _DATABASE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as header_file:
        header = header_file.read(20)
    if header[:16] != b'SQLite format 3\0' or header[18:20] != b'\x01\x01':
        _fail('Expected a standalone SQLite rollback-mode database')
    uri = (root / _DATABASE).absolute().as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        state_store._require_safe_schema(db)
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            _fail('SQLite integrity check did not pass')
        if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            _fail('SQLite foreign key check did not pass')
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 1:
            indexes = {row[0]: row[1] for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='index'")}
            if tuple(indexes.get(name) for name in ('jobs_v1_recent', 'jobs_v1_terminal')) != _INDEX_DDL:
                _fail('Versioned SQLite job indexes are missing or incompatible')
        revision = db.execute('SELECT id,saved FROM revisions').fetchall()
        if (len(revision) != 1 or revision[0][0] != 1 or type(revision[0][1]) not in (float, int)
                or not math.isfinite(revision[0][1])):
            _fail('No valid committed SQLite revision')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        signer = {'signer_event_journals', 'signer_events'}
        if signer & tables and not signer <= tables:
            _fail('Incomplete signer storage schema')
        sql = {
            'entities': 'SELECT kind,id,payload FROM entities ORDER BY kind,id',
            'revisions': 'SELECT id,saved FROM revisions ORDER BY id',
            'jobs': 'SELECT id,updated,payload FROM jobs ORDER BY id',
            'signer_event_journals': 'SELECT recording_id,room_id,media_start,revision,event_count FROM signer_event_journals ORDER BY recording_id',
            'signer_events': 'SELECT recording_id,seq,event_key,payload FROM signer_events ORDER BY recording_id,seq',
        }
        counts, checked_jobs, digest = {}, {}, {}
        data = {'channels': {}, 'settings': {}, 'recordings': {}}
        known_journals = {}
        event_tails = {}
        for table, statement in sql.items():
            if table in signer and table not in tables:
                continue
            counts[table] = 0
            current = hashlib.sha256()
            for row in db.execute(statement):
                # Include encoding and exact field representation without emitting it.
                raw = json.dumps(row, separators=(',', ':'), allow_nan=False).encode('ascii')
                current.update(len(raw).to_bytes(8, 'big'))
                current.update(raw)
                counts[table] += 1
                if table == 'entities':
                    kind, key, encoded = row
                    if kind not in data:
                        _fail('Unexpected entity scope')
                    record = state_store._strict_snapshot_json(encoded)
                    if kind != 'settings' and not isinstance(record, dict):
                        _fail('Invalid channel or recording entity')
                    data[kind][key] = record
                elif table == 'jobs':
                    key, _, encoded = row
                    job = state_store._strict_snapshot_json(encoded)
                    if not isinstance(job, dict) or job.get('id') != key:
                        _fail('Invalid committed job')
                    name = job.get('state')
                    if not isinstance(name, str):
                        _fail('Job state is missing or invalid')
                    if name in (*_ACTIVE_JOBS, *_RESUMABLE_JOBS):
                        ids, done = job.get('ids'), job.get('done')
                        if (not isinstance(job.get('action'), str) or not isinstance(ids, list)
                                or not all(isinstance(item, str) for item in ids)
                                or type(done) is not int or not 0 <= done <= len(ids)):
                            _fail('Incomplete resumable backup job; preserve its evidence for review')
                        checked_jobs[name] = checked_jobs.get(name, 0) + 1
                    elif name not in ('completed', 'completed_with_failures', 'partial', 'blocked', 'cancelled', 'failed'):
                        _fail('Unknown job state; do not infer that the store is drained')
                elif table == 'signer_event_journals':
                    rid, room, start, journal_version, length = row
                    rec = data['recordings'].get(rid)
                    if (rec is None or type(length) is not int or not 0 < length <= state_store.MAX_SIGNER_EVENTS
                            or (room, start, journal_version, length) != (rec.get('viewer_room_id'),
                               rec.get('media_started_at'), rec.get('signer_event_journal_revision'),
                               rec.get('signer_event_journal_count'))):
                        _fail('Signer journal metadata does not match its recording')
                    known_journals[rid] = length
                elif table == 'signer_events':
                    rid, seq, key, encoded = row
                    index = event_tails.get(rid, 0)
                    payload = state_store._strict_snapshot_json(encoded)
                    if (rid not in known_journals or index != seq or seq >= known_journals[rid]
                            or not isinstance(key, str) or not _DIGEST.fullmatch(key)
                            or not isinstance(payload, dict)):
                        _fail('Signer journal event sequence or payload is invalid')
                    event_tails[rid] = index + 1
            digest[table] = current.hexdigest()
        if known_journals != event_tails:
            _fail('Signer journal rows are incomplete')
        for rid, record in data['recordings'].items():
            if any(key in record for key in ('signer_event_journal_count', 'signer_event_journal_revision')):
                if rid not in known_journals:
                    _fail('Committed recording references an absent signer journal')
        # Audit only status names from the implementation; unknown strings
        # might be user-controlled and must not be emitted by CLI diagnostics.
        active = sum(rec.get('status') in ('starting', 'recording') for rec in data['recordings'].values())
        mutating = sum(checked_jobs.get(name, 0) for name in _ACTIVE_JOBS)
        summary = {
            'sqlite_schema': version,
            'recordings': len(data['recordings']), 'channels': len(data['channels']),
            'jobs': counts['jobs'], 'active_recordings': active, 'mutating_jobs': mutating,
            'paused_jobs': checked_jobs.get('paused', 0), 'interrupted_jobs': checked_jobs.get('interrupted', 0),
            'signer_events': counts.get('signer_events', 0),
        }
        return data, summary, digest


def _inspect(root, supplied_anchor, check):
    initial = _files(root)
    data, summary, logical = _logical_database(root)
    checkpoint = state_store.RemovalCheckpoint(root / _NAME)
    checkpoint.verify(data)
    state_store.require_removal_continuity(root / _NAME, data, checkpoint=checkpoint)
    if supplied_anchor is not None:
        checkpoint.require_current_anchor(supplied_anchor)
    if not checkpoint.chain and any(
            state_store.has_backup_protection(rec) for rec in data['recordings'].values()):
        _fail('Protected records lack a removal journal; reconcile on a disposable copy before migration')
    summary.update(checkpoint.capacity())
    summary['anchor_check'] = 'supplied_tip_matches' if supplied_anchor is not None else 'local_only'
    exported = state_store._read_legacy(root / _NAME)
    # Compare types as well as values (e.g. true is not the integer 1),
    # without allocating two additional catalog-sized JSON strings.
    summary['rollback_export_matches_database'] = all(
        entries.keys() == exported[kind].keys()
        and all(state_store._exact_json(row) == state_store._exact_json(exported[kind][key])
                for key, row in entries.items()) for kind, entries in data.items())
    if _files(root) != initial:
        _fail('Metadata file set changed during inspection')
    check()
    return summary, logical, initial


def _ensure_drained(summary):
    if summary['active_recordings'] or summary['mutating_jobs']:
        _fail('Committed state still has capture or mutating work; do not migrate or replace it')
    if not summary['rollback_export_matches_database']:
        _fail('Rollback JSON differs from committed SQLite; do not seal this state set for restoration')


def inspect(root, *, anchor=None):
    root = Path(root).absolute()
    with _source_lock(root) as check:
        summary, _, _ = _inspect(root, anchor, check)
        return summary


def _create_destination(path, size):
    path = Path(path).absolute()
    if not path.parent.is_dir() or path.parent.is_symlink():
        _fail('Destination parent must already exist and not be a symlink')
    if shutil.disk_usage(path.parent).free < size + 2 * 1024 * 1024:
        raise OSError('Insufficient staging storage')
    path.mkdir(mode=0o700)  # no existing directory, even one from an interrupted attempt
    return path


def _write_manifest(root, manifest):
    # Files and directory entries are committed before the only completion marker.
    _sync_dir(root)
    _sync_dir(root.parent)
    with tempfile.NamedTemporaryFile(mode='w', prefix='.unsealed-', dir=root, delete=False) as out:
        pending = Path(out.name)
        json.dump(manifest, out, sort_keys=True)
        out.write('\n')
        out.flush()
        os.fsync(out.fileno())
    published = root / _MANIFEST
    os.link(pending, published, follow_symlinks=False)
    try:
        pending.unlink()
        _sync_dir(root)
    except OSError as exc:
        # A failure after publication is ambiguous, not an ordinary failed
        # copy. Stop using this candidate; withdraw its marker if possible.
        # The original is still untouched even if this cleanup also fails.
        try:
            published.unlink()
            _sync_dir(root)
        except OSError:
            pass
        raise BundlePublicationUncertain('Final manifest durability is uncertain; retain the candidate for review and use a fresh destination') from exc


def _manifest(root):
    manifest = _load_json(root / _MANIFEST)
    if (not isinstance(manifest, dict) or set(manifest) != {'format', 'sqlite_schema', 'files'}
            or type(manifest['format']) is not int or manifest['format'] != _BUNDLE_SCHEMA
            or type(manifest['sqlite_schema']) is not int
            or not 0 <= manifest['sqlite_schema'] <= state_store.MAX_METADATA_SCHEMA
            or not isinstance(manifest['files'], dict)
            or not {_DATABASE, _NAME} <= manifest['files'].keys() <= set(_NAMES)):
        _fail('Unsupported or incomplete metadata bundle manifest')
    for stamp in manifest['files'].values():
        if (not isinstance(stamp, dict) or set(stamp) != {'bytes', 'sha256'}
                or type(stamp['bytes']) is not int or stamp['bytes'] <= 0
                or not isinstance(stamp['sha256'], str) or not _DIGEST.fullmatch(stamp['sha256'])):
            _fail('Invalid metadata bundle manifest entry')
    return manifest


def _checked_bundle(root, anchor, check):
    manifest = _manifest(root)
    summary, logical, stamps = _inspect(root, anchor, check)
    if summary['sqlite_schema'] != manifest['sqlite_schema'] or stamps.keys() != manifest['files'].keys():
        _fail('Bundle state files or schema differ from manifest')
    if any(_digest_or_copy(root / name) != claimed for name, claimed in manifest['files'].items()):
        _fail('Bundle file hash mismatch')
    if _files(root) != stamps:
        _fail('Bundle file set changed while hashing')
    return manifest, summary, logical, stamps


def snapshot(root, destination, *, anchor=None):
    root = Path(root).absolute()
    with _source_lock(root) as check:
        summary, logical, initial = _inspect(root, anchor, check)
        _ensure_drained(summary)
        dest = _create_destination(destination, sum(row[2] for row in initial.values()))
        rows = {name: _digest_or_copy(root / name, dest / name) for name in initial}
        if _files(root) != initial:
            _fail('Metadata source changed during copy')
        check()
        with _source_lock(dest) as check_dest:
            copied, verified, _ = _inspect(dest, anchor, check_dest)
            if logical != verified or copied != summary:
                _fail('Metadata copy does not match inspected source')
            if any(_digest_or_copy(dest / name) != claimed for name, claimed in rows.items()):
                _fail('Copied state failed hash validation')
            _write_manifest(dest, {'format': _BUNDLE_SCHEMA, 'sqlite_schema': summary['sqlite_schema'],
                                   'files': rows})
        return summary


def verify(root, *, anchor=None):
    root = Path(root).absolute()
    with _source_lock(root) as check:
        _, summary, _, _ = _checked_bundle(root, anchor, check)
        return summary


def _migrate(root, source_version):
    if source_version == 1:
        return
    if source_version != 0:
        _fail('Unsupported source migration schema')
    db_path = root / _DATABASE
    with closing(sqlite3.connect(db_path.absolute().as_uri() + '?mode=rw', uri=True, timeout=3)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA synchronous=FULL')
        if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
            _fail('Offline migration supports the recorder DELETE journal mode only')
        db.execute('BEGIN IMMEDIATE')
        try:
            state_store._require_safe_schema(db)
            if db.execute('PRAGMA user_version').fetchone() != (source_version,):
                _fail('Metadata version changed before migration')
            for statement in _INDEX_DDL:
                db.execute(statement)
            db.execute('PRAGMA user_version=1')
            db.commit()
        except BaseException:
            db.rollback()
            raise
    fd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_bundle(bundle, destination, *, anchor, migrate):
    root = Path(bundle).absolute()
    with _source_lock(root) as check:
        manifest, summary, logical, stamps = _checked_bundle(root, anchor, check)
        if summary['checkpoint_entries'] and anchor is None:
            _fail('Restore or migration requires an independently authenticated current tip for a checkpoint-bearing bundle')
        _ensure_drained(summary)
        size = sum(row['bytes'] for row in manifest['files'].values())
        dest = _create_destination(destination, size * (2 if migrate else 1))
        for name, claimed in manifest['files'].items():
            if _digest_or_copy(root / name, dest / name) != claimed:
                _fail('Source hash changed during staging')
        if _files(root) != stamps:
            _fail('Bundle file set changed during staging')
        check()
        with _source_lock(dest) as check_dest:
            if migrate:
                _migrate(dest, summary['sqlite_schema'])
            result, after, _ = _inspect(dest, anchor, check_dest)
            if after != logical:
                _fail('Migration or restore changed committed SQLite content')
            rows = {name: _digest_or_copy(dest / name) for name in manifest['files']}
            if any(rows[name] != old for name, old in manifest['files'].items()
                   if not migrate or name != _DATABASE):
                _fail('Migration or restore changed rollback JSON or removal journal')
            _write_manifest(dest, {'format': _BUNDLE_SCHEMA, 'sqlite_schema': result['sqlite_schema'],
                                   'files': rows})
        return result


def restore(bundle, destination, *, anchor=None):
    return _copy_bundle(bundle, destination, anchor=anchor, migrate=False)


def migrate(bundle, destination, *, anchor=None):
    return _copy_bundle(bundle, destination, anchor=anchor, migrate=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--anchor', type=Path, help='Private JSON containing externally authenticated current tip')
    commands = parser.add_subparsers(dest='action', required=True)
    operations = {'inspect': inspect, 'verify': verify, 'snapshot': snapshot,
                  'restore': restore, 'migrate': migrate}
    for action in operations:
        command = commands.add_parser(action)
        command.add_argument('source', type=Path)
        if action in ('snapshot', 'restore', 'migrate'):
            command.add_argument('destination', type=Path)
    args = parser.parse_args()
    try:
        anchor = _load_json(args.anchor) if args.anchor else None
        if args.anchor and not isinstance(anchor, dict):
            _fail('Supplied anchor is not a checkpoint object')
        operands = [args.source]
        if hasattr(args, 'destination'):
            operands.append(args.destination)
        report = operations[args.action](*operands, anchor=anchor)
        print(json.dumps(report, sort_keys=True))
        return 0
    except (ValueError, OSError, sqlite3.Error) as err:
        # ValueError messages in this module are aggregate and fixed. Do not
        # log paths, SQL rows, injected SQLite text, or credentials on errors.
        detail = str(err) if type(err) in (ValueError, state_store.SnapshotConflict, BundlePublicationUncertain) else type(err).__name__
        if isinstance(err, BlockingIOError):
            detail = 'State directory is owned by a running recorder or another offline operation'
        print(f'State bundle operation refused: {detail}. Preserve original files; an unsealed destination is not restorable.',
              file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
