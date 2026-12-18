"""Transactional metadata and job journal; legacy JSON remains a rollback export."""
import json
import os
import sqlite3
import stat
import hashlib
import struct
import time
import re
import math
import sys
import threading
from collections import OrderedDict
from functools import lru_cache
from contextlib import contextmanager
from pathlib import Path

MAX_SIGNER_EVENTS = 250_000
MAX_METADATA_SCHEMA = 1
_UNSPECIFIED_REVISION = object()


class SnapshotConflict(ValueError):
    """A previously observed authoritative snapshot no longer owns the state."""


class OwnerConflict(RuntimeError):
    """The application owner lock is no longer valid."""


class PlaybackDeltaUnavailable(ValueError):
    """A playback row is not yet in the durable recording catalog."""


# Cache only exact, immutable SQLite recording payloads, never a mutable
# recording object or a dirty-state inference. The compatibility export is
# still streamed, revision-fenced and durably published on every durable save.
_EXPORT_CACHE_LIMIT = 16 * 1024 * 1024
_EXPORT_CACHE_ENTRIES = 512
_EXPORT_CACHE_ROW_LIMIT = 32 * 1024
_export_cache = OrderedDict()
_export_cache_bytes = 0
_export_cache_lock = threading.Lock()


def _escape_recording_payload(payload, escape_match):
    global _export_cache_bytes
    if len(payload) > _EXPORT_CACHE_ROW_LIMIT:
        return re.sub(r'[^\x00-\x7e]+', escape_match, payload)
    with _export_cache_lock:
        cached = _export_cache.get(payload)
        if cached is not None:
            _export_cache.move_to_end(payload)
            return cached[0]
    escaped = re.sub(r'[^\x00-\x7e]+', escape_match, payload)
    # Include key/value allocation sizes and a conservative per-entry charge.
    charge = sys.getsizeof(payload) + sys.getsizeof(escaped) + 256
    with _export_cache_lock:
        if payload not in _export_cache and charge <= _EXPORT_CACHE_LIMIT:
            while _export_cache and (_export_cache_bytes + charge > _EXPORT_CACHE_LIMIT
                                     or len(_export_cache) >= _EXPORT_CACHE_ENTRIES):
                _, (_, size) = _export_cache.popitem(last=False)
                _export_cache_bytes -= size
            _export_cache[payload] = (escaped, charge)
            _export_cache_bytes += charge
    return escaped

def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

def _strict_snapshot_json(raw):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:
                raise SnapshotConflict('Duplicate committed metadata field')
            result[key]=value
        return result
    def finite(value):
        number=float(value)
        if not math.isfinite(number):
            raise SnapshotConflict('Non-finite committed metadata field')
        return number
    try:
        return json.loads(raw,object_pairs_hook=unique,parse_constant=finite,parse_float=finite)
    except (json.JSONDecodeError,UnicodeError,RecursionError) as exc:
        raise SnapshotConflict('Invalid committed metadata JSON') from exc


def _exact_json(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)

def _require_safe_schema(db):
    # StreamRec has no views or triggers in any supported metadata schema.
    # Reject executable schema additions before any mutation. This is not
    # a complete authentication of a locally writable database.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view') LIMIT 1").fetchone():
        raise SnapshotConflict('Unauthorized metadata schema object')
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if not 0 <= version <= MAX_METADATA_SCHEMA:
        raise SnapshotConflict('Unsupported metadata schema version; use the corresponding binary or verified snapshot')


@contextmanager
def connect(state_file, *, owner=None):
    path = Path(state_file).with_suffix('.sqlite3')
    # Do not follow a symlink to an unrelated database.
    if path.is_symlink():
        raise OSError('Unsafe database path')
    # Do not hold/close an extra descriptor for an existing SQLite inode:
    # POSIX process-scoped record locks can be released by any close. Create
    # new files privately; reject unsafe existing names rather than chmod a
    # possibly substituted pathname. SQLite opens by name, so this is sampled.
    if owner is not None:
        owner()
    try:
        opened = path.lstat()
    except FileNotFoundError:
        try:
            fd = os.open(path,os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         getattr(os,'O_NOFOLLOW',0),0o600)
        except FileExistsError:
            opened = path.lstat()
        else:
            try:
                opened = os.fstat(fd)
            finally:
                os.close(fd)
    def check():
        named = path.lstat()
        if (not stat.S_ISREG(named.st_mode) or named.st_nlink!=1
                or (os.name=='posix' and (named.st_uid!=os.getuid() or named.st_mode & 0o077))
                or (opened.st_dev,opened.st_ino)!=(named.st_dev,named.st_ino)):
            raise OwnerConflict('Unsafe or changed metadata database identity')
        if owner is not None:
            owner()
    db = None
    try:
        check()
        db = sqlite3.connect(path, timeout=5)
        check()
        _require_safe_schema(db)
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA journal_mode=DELETE')
        db.executescript("""
        CREATE TABLE IF NOT EXISTS entities(kind TEXT NOT NULL, id TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(kind,id));
        CREATE TABLE IF NOT EXISTS revisions(id INTEGER PRIMARY KEY CHECK(id=1), saved REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, updated REAL NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS signer_event_journals(
            recording_id TEXT PRIMARY KEY, room_id TEXT NOT NULL,
            media_start REAL NOT NULL, revision TEXT NOT NULL, event_count INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS signer_events(
            recording_id TEXT NOT NULL, seq INTEGER NOT NULL, event_key TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(recording_id,seq), UNIQUE(recording_id,event_key));
        """)
        check()
        _require_safe_schema(db)
        yield db
        check()
        _require_safe_schema(db)
        db.commit()
        check()
    except BaseException:
        if db is not None:
            db.rollback()
        raise
    finally:
        if db is not None:
            db.close()

@contextmanager
def application_owner(state_file):
    """Cooperating local owners: lock the directory and compatibility name.

    The POSIX directory lock survives replacement of the lock filename.
    Neither lock excludes an uncooperative writer or directory replacement.
    Pin the observed DB inode as well as the directory through the lifetime.
    """
    path = Path(state_file).absolute().with_suffix('.sqlite3.owner')
    database = Path(state_file).absolute().with_suffix('.sqlite3')
    parent = path.parent.stat()
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    directory_fd = fd = None
    database_identity = None
    held = False
    def identity(info):
        return (info.st_dev,info.st_ino)
    def lock_posix(handle):
        import fcntl
        try:
            fcntl.flock(handle,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another application owns this metadata directory') from None
    def check_database():
        nonlocal database_identity
        try:
            named = database.lstat()
        except FileNotFoundError:
            if database_identity is not None:
                raise OwnerConflict('Metadata database disappeared')
            return
        if (not stat.S_ISREG(named.st_mode) or named.st_nlink != 1
                or (os.name=='posix' and (named.st_uid!=os.getuid() or named.st_mode & 0o077))):
            raise OwnerConflict('Unsafe metadata database identity')
        if database_identity is None:
            database_identity = identity(named)
        elif database_identity != identity(named):
            raise OwnerConflict('Metadata database identity changed')
    try:
        if os.name == 'posix':
            directory_fd = os.open(path.parent,os.O_RDONLY | os.O_DIRECTORY)
            if identity(os.fstat(directory_fd)) != identity(parent):
                raise OwnerConflict('Metadata directory changed')
            lock_posix(directory_fd)
        if path.is_symlink():
            raise OSError('Unsafe metadata owner lock')
        fd = os.open(path, flags, 0o600)
        opened = os.fstat(fd)
        def check_name():
            try:
                named = path.lstat()
                current = path.parent.stat()
                live = os.fstat(fd)
                if (not stat.S_ISREG(named.st_mode) or named.st_nlink != 1
                        or identity(named) != identity(opened)
                        or identity(live) != identity(opened)
                        or identity(current) != identity(parent)
                        or (os.name=='posix' and (named.st_uid!=os.getuid() or named.st_mode&0o077))):
                    raise OwnerConflict('Metadata owner lock changed')
                check_database()
            except OSError:
                raise OwnerConflict('Metadata owner lock unavailable') from None
        def require_owner():
            if not held:
                raise OwnerConflict('Metadata owner lock no longer held')
            check_name()
        check_name()
        if os.name == 'nt':
            import msvcrt
            os.lseek(fd,0,os.SEEK_SET)
            try:
                msvcrt.locking(fd,msvcrt.LK_NBLCK,1)
            except OSError:
                raise RuntimeError('Another application owns this metadata directory') from None
        else:
            lock_posix(fd)
        held = True
        require_owner()
        yield require_owner
    finally:
        held = False
        if fd is not None:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)


def _save_snapshot(db, data, *, reuse_revision=None):
    before_changes = db.total_changes
    for kind in ('channels','settings','recordings'):
        # Keep the full-snapshot contract, but avoid dirtying pages for every
        # historical recording when only an active recording has changed.
        entities = data[kind]
        current_ids = {str(key) for key in entities}
        previous_ids = {row[0] for row in db.execute('SELECT id FROM entities WHERE kind=?', (kind,))}
        db.executemany('DELETE FROM entities WHERE kind=? AND id=?',
                       ((kind, key) for key in previous_ids - current_ids))
        # Bind one encoded entity at a time. Holding all serialized recording
        # histories at once duplicates the entire library in Python memory.
        # A late encoding failure still rolls back the surrounding transaction.
        db.executemany('''INSERT INTO entities VALUES(?,?,?)
            ON CONFLICT(kind,id) DO UPDATE SET payload=excluded.payload
            WHERE entities.payload != excluded.payload''',
                       ((kind, str(key), _encode(value)) for key,value in entities.items()))
    return _advance_revision(db, reuse_revision=reuse_revision if db.total_changes == before_changes else None)


def _advance_revision(db, *, reuse_revision=None):
    # This legacy REAL timestamp is also the compatibility-export snapshot
    # identity. Clock rollback or two saves within the same representable
    # tick must not let an old export accept a different committed snapshot.
    saved = time.time()
    previous = db.execute('SELECT saved FROM revisions WHERE id=1').fetchone()
    if previous is not None:
        prior = previous[0]
        if type(prior) not in (int, float) or not math.isfinite(prior):
            raise ValueError('Invalid persisted snapshot revision')
        # The snapshot caller only supplies a reuse candidate after a full
        # comparison found no changes under the writer lock.
        if reuse_revision == prior:
            return prior
        if saved <= prior:
            saved = math.nextafter(prior, math.inf)
    if not math.isfinite(saved):
        raise ValueError('Snapshot revision exhausted')
    db.execute('INSERT OR REPLACE INTO revisions VALUES(1,?)', (saved,))
    return saved

def _append_signer_events(db, data, append):
    rid, previous_revision, rows = append
    rec = data['recordings'][rid]
    room, start = rec['viewer_room_id'], rec['media_started_at']
    revision = rec['signer_event_journal_revision']
    expected = rec['signer_event_journal_count']
    prior = db.execute(
        'SELECT room_id,media_start,revision,event_count FROM signer_event_journals WHERE recording_id=?',
        (rid,)).fetchone()
    old_count = prior[3] if prior else 0
    if ((prior and prior[:3] != (room,start,previous_revision))
            or (not prior and previous_revision is not None)
            or expected != old_count+len(rows) or expected > MAX_SIGNER_EVENTS
            or not rows):
        raise ValueError('Signer journal revision or capacity mismatch')
    # The indexed high-water must agree with the journal metadata. Do not
    # append after a missing tail or an undeclared row, even if its key differs.
    tail = db.execute('SELECT MAX(seq) FROM signer_events WHERE recording_id=?',
                      (rid,)).fetchone()[0]
    if tail != (old_count-1 if old_count else None):
        raise ValueError('Signer journal high-water mismatch')
    inserts = []
    for seq,row in enumerate(rows,old_count):
        if (set(row) != {'event_key','seconds','metric','count','room_id'}
                or row['room_id'] != room
                or not isinstance(row['event_key'],str)
                or not re.fullmatch(r'[0-9a-f]{64}',row['event_key'])
                or type(row['seconds']) not in (int,float)
                or not math.isfinite(row['seconds']) or row['seconds'] < 0
                or row['metric'] not in ('likes','comments','gifts','shares','follows','room_user_total')
                or type(row['count']) is not int
                or not (0 if row['metric']=='room_user_total' else 1)<=row['count']<=10**9):
            raise ValueError('Invalid normalized signer journal event')
        inserts.append((rid,seq,row['event_key'],_encode({k:v for k,v in row.items() if k!='event_key'})))
    # An already committed identity aborts the whole transaction instead of
    # allowing the aggregate count to silently double count it.
    db.executemany('INSERT INTO signer_events VALUES(?,?,?,?)',inserts)
    db.execute('INSERT OR REPLACE INTO signer_event_journals VALUES(?,?,?,?,?)',
               (rid,room,start,revision,expected))


def _require_policy(db, policy):
    if policy is not None:
        names, expected = policy
        actual = {name:_strict_snapshot_json(payload) for name,payload in db.execute(
            "SELECT id,payload FROM entities WHERE kind='settings' AND id IN ("+
            ','.join('?' for _ in names)+')', tuple(names))}
        if _exact_json(actual)!=_exact_json(expected):
            raise SnapshotConflict('Committed backup policy changed')


def _require_exclusive_path(db, rid, target, path_key):
    # Inspect every decoded filepath occurrence, including escaped keys.
    for value, kind in db.execute(
            "SELECT j.value, j.type FROM entities, json_each(entities.payload) j "
            "WHERE entities.kind='recordings' AND entities.id<>? AND j.key='filepath'",(rid,)):
        if kind=='null' or value=='':
            continue
        if kind!='text' or path_key(value)==target:
            raise SnapshotConflict('Shared or invalid committed recording pathname')


def _require_recording_preimage(db, rid, fields, field_names, path_key=None):
    row = db.execute("SELECT payload FROM entities WHERE kind='recordings' AND id=?", (rid,)).fetchone()
    if row is None:
        raise SnapshotConflict('Removal recording missing from committed snapshot')
    rec = _strict_snapshot_json(row[0])
    if not isinstance(rec,dict) or _exact_json({k:rec[k] for k in field_names if k in rec}) != _exact_json(fields):
        raise SnapshotConflict('Removal evidence changed in committed snapshot')
    if path_key is not None:
        _require_exclusive_path(db,rid,path_key(rec['filepath']),path_key)


def _verify_committed_checkpoint(db, checkpoint):
    # Keep the existing, full protection scan: a same-revision local edit
    # does not get to erase receipts or revoke evidence unnoticed.
    old = {'settings': {}, 'recordings': {}}
    marker = db.execute("SELECT payload FROM entities WHERE kind='settings' AND id=?",
                        (REMOVAL_CHECKPOINT_KEY,)).fetchone()
    if marker is not None:
        old['settings'][REMOVAL_CHECKPOINT_KEY] = _strict_snapshot_json(marker[0])
    placeholders = ','.join('?' for _ in _PROTECTED_BACKUP_FIELDS)
    predicate = "EXISTS (SELECT 1 FROM json_each(entities.payload) WHERE key IN (" + placeholders + "))"
    for rid, payload in db.execute("SELECT id,payload FROM entities WHERE kind='recordings' AND (" + predicate + ")",
                                   _PROTECTED_BACKUP_FIELDS):
        old['recordings'][rid] = _strict_snapshot_json(payload)
    checkpoint.verify(old)


def save(state_file, data, *, signer_append=None, reuse_revision=None,
         expected_revision=_UNSPECIFIED_REVISION, owner=None, checkpoint=None,
         backup_policy=None, new_record=None, recording_precondition=None):
    with connect(state_file,owner=owner) as db:
        # Acquire the writer lock before reading the previous snapshot IDs.
        db.execute('BEGIN IMMEDIATE')
        _require_safe_schema(db)
        if expected_revision is not _UNSPECIFIED_REVISION:
            current = db.execute('SELECT saved FROM revisions WHERE id=1').fetchone()
            if current != (None if expected_revision is None else (expected_revision,)):
                raise SnapshotConflict('Snapshot revision changed before save')
        _require_policy(db,backup_policy)
        if recording_precondition is not None:
            revision,rid,fields,names,path_key=recording_precondition
            if db.execute('SELECT saved FROM revisions WHERE id=1').fetchone() != (revision,):
                raise SnapshotConflict('Publication revision changed before completion')
            _require_recording_preimage(db,rid,fields,names,path_key)
        if new_record is not None:
            rid,path_key=new_record
            if db.execute("SELECT 1 FROM entities WHERE kind='recordings' AND id=?",(rid,)).fetchone():
                raise SnapshotConflict('Recovered recording ID is already committed')
            _require_exclusive_path(db,rid,path_key(data['recordings'][rid]['filepath']),path_key)
        if checkpoint is not None:
            # Validate the previously committed protection projection under
            # the same writer transaction, before appending any new intent.
            # SQLite-only edits that did not advance the revision cannot
            # silently erase committed revocations.
            _verify_committed_checkpoint(db, checkpoint)
            checkpoint.advance(data)
        saved = _save_snapshot(db, data, reuse_revision=reuse_revision if signer_append is None else None)
        if signer_append is not None:
            _append_signer_events(db,data,signer_append)
        # Match the lifecycle of the recording; do not retain orphaned events.
        db.execute("""DELETE FROM signer_events WHERE recording_id IN (
            SELECT recording_id FROM signer_event_journals j WHERE NOT EXISTS
            (SELECT 1 FROM entities e WHERE e.kind='recordings' AND e.id=j.recording_id))""")
        db.execute("""DELETE FROM signer_event_journals WHERE NOT EXISTS
            (SELECT 1 FROM entities e WHERE e.kind='recordings' AND e.id=signer_event_journals.recording_id)""")
    return saved


_PLAYBACK_FIELDS = frozenset(('playback_position', 'last_played_at', 'playback_revision'))


def save_playback_positions(state_file, changes, *, expected_revision, owner, checkpoint):
    """Commit up to 16 playback-only changes without serializing the library.

    Each change is (recording ID, exact prior playback subset, new subset).
    Playback fields are not part of the removal projection. Keep the existing
    committed protection check and full export; never infer deletion authority
    from this operation. The caller still publishes JSON and checks identity.
    """
    if not callable(owner) or checkpoint is None:
        raise ValueError('Playback delta requires the authoritative owner and protection checkpoint')
    if type(expected_revision) not in (int, float) or not -math.inf < expected_revision < math.inf:
        raise PlaybackDeltaUnavailable('Initial metadata snapshot is not committed')
    if not 1 <= len(changes) <= 16:
        raise ValueError('Invalid playback delta size')
    with connect(state_file, owner=owner) as db:
        db.execute('BEGIN IMMEDIATE')
        _require_safe_schema(db)
        if db.execute('SELECT saved FROM revisions WHERE id=1').fetchone() != (expected_revision,):
            raise SnapshotConflict('Playback metadata revision changed before save')
        _verify_committed_checkpoint(db, checkpoint)
        for rid, before, after in changes:
            if not isinstance(rid, str) or not rid or not isinstance(before, dict) or not isinstance(after, dict):
                raise ValueError('Invalid playback delta shape')
            prior_revision = before.get('playback_revision', 0)
            revision = after.get('playback_revision')
            seconds, played_at = after.get('playback_position'), after.get('last_played_at')
            if (not before.keys() <= _PLAYBACK_FIELDS or after.keys() != _PLAYBACK_FIELDS
                    or type(prior_revision) is not int or type(revision) is not int
                    or not 0 <= prior_revision < revision < 2**53
                    or type(seconds) not in (int, float) or not 0 <= seconds <= 100 * 365 * 86400
                    or type(played_at) not in (int, float) or not 0 <= played_at <= 1e12):
                raise ValueError('Invalid playback delta values')
            row = db.execute("SELECT payload FROM entities WHERE kind='recordings' AND id=?", (rid,)).fetchone()
            if row is None:
                raise PlaybackDeltaUnavailable('Playback recording not yet committed')
            rec = _strict_snapshot_json(row[0])
            if not isinstance(rec, dict) or rec.get('status') not in ('completed', 'archived', 'error'):
                raise PlaybackDeltaUnavailable('Playback recording completion not yet committed')
            if _exact_json({key: rec[key] for key in _PLAYBACK_FIELDS if key in rec}) != _exact_json(before):
                raise SnapshotConflict('Playback recording preimage changed before save')
            rec.update(after)
            db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id=?", (_encode(rec), rid))
        checkpoint.check()
        return _advance_revision(db)


@contextmanager
def _committed_snapshot(state_file, saved, *, timeout=5, writer_fence=False):
    path = Path(state_file).with_suffix('.sqlite3')
    if path.is_symlink():
        raise OSError('Unsafe database path')
    opened=path.lstat()
    def check():
        named=path.lstat()
        if (not stat.S_ISREG(named.st_mode) or named.st_nlink!=1
                or (os.name=='posix' and (named.st_uid!=os.getuid() or named.st_mode & 0o077))
                or (opened.st_dev,opened.st_ino)!=(named.st_dev,named.st_ino)):
            raise SnapshotConflict('Committed database identity changed')
    check()
    mode='rw' if writer_fence else 'ro'
    db = sqlite3.connect(path.absolute().as_uri()+'?mode='+mode, uri=True, timeout=timeout)
    try:
        check()
        # Hold a reserved SQLite writer lock across the short irreversible
        # local namespace operation; never create a missing database.
        db.execute('BEGIN IMMEDIATE' if writer_fence else 'BEGIN')
        if db.execute('PRAGMA journal_mode').fetchone()!=('delete',):
            raise SnapshotConflict('Committed metadata journal mode changed')
        _require_safe_schema(db)
        if db.execute('SELECT saved FROM revisions WHERE id=1').fetchone() != (saved,):
            raise SnapshotConflict('Snapshot revision changed before export')
        yield db
        check()
    finally:
        db.close()


def require_snapshot_revision(state_file, *, saved):
    """Same revision guard for reuse of an existing compatibility export."""
    with _committed_snapshot(state_file,saved):
        pass


@contextmanager
def recording_snapshot_guard(state_file, rid, fields, *, saved, field_names,
                             checkpoint_tip=None, timeout=5, writer_fence=False, path_key=None,
                             policy=None):
    """Check exact committed fields; optionally exclude SQLite writers until exit.

    This is not a filesystem lease. Callers must not await remote work or
    invoke another state write while holding the short writer fence.
    """
    with _committed_snapshot(state_file,saved,timeout=timeout,writer_fence=writer_fence) as db:
        _require_recording_preimage(db,rid,fields,field_names,path_key)
        if checkpoint_tip is not None:
            marker=db.execute("SELECT payload FROM entities WHERE kind='settings' AND id=?",
                              (REMOVAL_CHECKPOINT_KEY,)).fetchone()
            if marker is None or _exact_json(_strict_snapshot_json(marker[0]))!=_exact_json(checkpoint_tip):
                raise SnapshotConflict('Removal checkpoint changed in committed snapshot')
        _require_policy(db,policy)
        yield


def require_recording_snapshot(state_file, rid, fields, *, saved, field_names, checkpoint_tip=None, timeout=5):
    with recording_snapshot_guard(state_file,rid,fields,saved=saved,field_names=field_names,
                                  checkpoint_tip=checkpoint_tip,timeout=timeout):
        pass


def require_export_recording(state_file, rid, fields, *, field_names, checkpoint=None, path_key=None, policy=None):
    """Validate the protected rollback content, not just its sampled inode."""
    data=_read_legacy(state_file)
    rec=data['recordings'].get(rid)
    if not isinstance(rec,dict) or _exact_json({k:rec[k] for k in field_names if k in rec})!=_exact_json(fields):
        raise SnapshotConflict('Rollback export recording differs from committed removal')
    if policy is not None:
        names, expected = policy
        actual={name:data['settings'][name] for name in names if name in data['settings']}
        if _exact_json(actual)!=_exact_json(expected):
            raise SnapshotConflict('Rollback export removal policy differs')
    if path_key is not None:
        target=path_key(rec['filepath'])
        for other_id, other in data['recordings'].items():
            value=other.get('filepath')
            if other_id!=rid and value not in (None,'') and (not isinstance(value,str) or path_key(value)==target):
                raise SnapshotConflict('Shared or invalid rollback recording pathname')
    if checkpoint is not None:
        checkpoint.verify(data)


def write_snapshot_json(state_file, out, *, saved):
    """Stream the committed payloads into an ASCII legacy JSON export.

    Reuse SQLite's JSON encoding rather than serializing the entire library
    twice. A read transaction keeps the revision and all rows consistent.
    The caller owns the temporary file, fsync and atomic publication.
    """
    # Per-export cache, bounded in both entry count and key length. Repeated
    # Unicode account labels and event strings otherwise invoke json.dumps
    # once per non-ASCII run, even for identical text. No cross-export state.
    @lru_cache(maxsize=512)
    def escape_run(value):
        return json.dumps(value)[1:-1]

    def escape_match(match):
        value = match.group()
        return escape_run(value) if len(value) <= 128 else json.dumps(value)[1:-1]
    with _committed_snapshot(state_file,saved) as db:
        out.write('{')
        for section_index, kind in enumerate(('channels', 'settings', 'recordings')):
            if section_index:
                out.write(',')
            out.write('\n'+json.dumps(kind)+':{')
            rows = db.execute('SELECT id,payload FROM entities WHERE kind=?', (kind,))
            for row_index, (key, payload) in enumerate(rows):
                if row_index:
                    out.write(',')
                # Non-ASCII characters can occur only inside JSON strings in
                # our encoded payloads. Preserve legacy ASCII escaping without
                # reparsing or reserializing ASCII-only history.
                if not payload.isascii() or '\x7f' in payload:
                    payload = (_escape_recording_payload(payload, escape_match) if kind == 'recordings'
                               else re.sub(r'[^\x00-\x7e]+', escape_match, payload))
                out.write('\n'+json.dumps(key)+':')
                out.write(payload)
            out.write('\n}')
        out.write('\n}\n')


def signer_event_page(state_file, rid, room, start, revision, count, offset, limit):
    """Read an indexed immutable prefix without creating or modifying a DB."""
    if (type(count) is not int or not 0 <= count <= MAX_SIGNER_EVENTS
            or type(offset) is not int or offset < 0
            or type(limit) is not int or not 1 <= limit <= 500
            or (count and not revision)):
        raise ValueError('Invalid signer journal page')
    if not revision and not count:
        return []
    path=Path(state_file).with_suffix('.sqlite3')
    if path.is_symlink():
        raise OSError('Unsafe database path')
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)
    try:
        db.execute('BEGIN')
        meta=db.execute('SELECT room_id,media_start,revision,event_count FROM signer_event_journals WHERE recording_id=?',
                        (rid,)).fetchone()
        if meta != (room,start,revision,count):
            raise ValueError('Signer journal snapshot changed')
        # Avoid binding unbounded user offsets to SQLite's signed 64-bit int.
        # Constrain the range to the declared snapshot, not a LIMIT that
        # could silently substitute a later row for a missing sequence.
        if offset >= count:
            return []
        end = min(count, offset+limit)
        rows = db.execute(
            'SELECT seq,payload FROM signer_events WHERE recording_id=? AND seq>=? AND seq<? ORDER BY seq',
            (rid,offset,end)).fetchall()
        if len(rows) != end-offset or any(seq != offset+i for i,(seq,_) in enumerate(rows)):
            raise ValueError('Signer journal incomplete')
        return [json.loads(payload) for _,payload in rows]
    finally:
        db.close()

def _read_legacy(path):
    """Read one stable bounded JSON name, rejecting duplicate/escaped aliases."""
    path=Path(path)
    if path.is_symlink():
        raise OSError('Unsafe rollback export path')
    fd=os.open(path,os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) |
               getattr(os,'O_NONBLOCK',0) | getattr(os,'O_BINARY',0))
    with os.fdopen(fd,'rb') as stream:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0<before.st_size<=MAX_ROLLBACK_EXPORT_BYTES:
            raise OSError('Rollback export type or size outside limit')
        raw=stream.read(before.st_size+1)
        if len(raw)!=before.st_size:
            raise OSError('Rollback export changed during continuity check')
        data=_strict_snapshot_json(raw)
        identity=lambda st:(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        if identity(before)!=identity(os.fstat(stream.fileno())) or identity(before)!=identity(path.lstat()):
            raise OSError('Rollback export changed during continuity check')
    if not isinstance(data, dict) or any(not isinstance(data.get(k, {}), dict) for k in ('channels','settings','recordings')):
        raise ValueError('Invalid legacy index')
    if any(not isinstance(value, dict) for kind in ('channels','recordings') for value in data.get(kind, {}).values()):
        raise ValueError('Invalid legacy index entity')
    return {k: data.get(k, {}) for k in ('channels','settings','recordings')}

def load(state_file, *, with_revision=False, owner=None, verify=None):
    path = Path(state_file)
    database = path.with_suffix('.sqlite3')
    removal_journal = path.with_suffix('.sqlite3.removals')
    legacy = None
    def result(data,revision=None):
        if verify is not None:
            verify(data)
        return (data,revision) if with_revision else data
    def verify_legacy(data):
        # A checkpoint-bearing export is not a complete SQLite backup:
        # job and signer journals may have no equivalent JSON rows.
        if REMOVAL_CHECKPOINT_KEY in data['settings']:
            raise SnapshotConflict('Authoritative database missing; checkpoint-bearing export requires review')
        if verify is not None:
            verify(data)
    if not database.exists():
        if database.is_symlink():
            raise OSError('Unsafe database path')
        if os.path.lexists(removal_journal) or any(os.path.lexists(str(database) + suffix)
                                                  for suffix in ('-journal', '-wal', '-shm')):
            raise SnapshotConflict('Authoritative database missing; preserve existing checkpoint or SQLite sidecars for review')
        if not path.exists() and not path.is_symlink(): return result(None)
        # Validate before creating a database for an invalid legacy index.
        legacy = _read_legacy(path)
        verify_legacy(legacy)
    with connect(path,owner=owner) as db:
        # Check the revision and migrate under the same lock: a concurrent
        # writer may have committed a snapshot since the existence check.
        db.execute('BEGIN IMMEDIATE')
        _require_safe_schema(db)
        revision = db.execute('SELECT saved FROM revisions WHERE id=1').fetchone()
        if revision:
            data = {k:{} for k in ('channels','settings','recordings')}
            for kind,key,payload in db.execute('SELECT kind,id,payload FROM entities'):
                data[kind][key] = _strict_snapshot_json(payload)
            return result(data,revision[0])
        # A genuinely new database or pre-index job journal may have no
        # revision. Never treat unexplained committed entity or event rows
        # without a revision as empty, or overwrite them from the export.
        for table in ('entities', 'signer_event_journals', 'signer_events'):
            if db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() is not None:
                raise SnapshotConflict('Metadata rows have no committed revision; preserve the complete state set')
        if os.path.lexists(removal_journal):
            raise SnapshotConflict('Removal history exists without a committed revision; preserve it for review')
        # A job journal may exist before the first state save. Apply the same
        # validation and defaults as migration into a brand new database.
        if legacy is None:
            if not path.exists() and not path.is_symlink(): return result(None)
            legacy = _read_legacy(path)
        verify_legacy(legacy)
        revision = _save_snapshot(db, legacy)
        return result(legacy,revision)

REMOVAL_ACTIVE = ('pending','prepared')
REMOVAL_TERMINAL = ('completed','reconciled_present','reconciled_absent','restored')


def valid_removal_review(review):
    """Validate the bounded local observation, not its authorization."""
    try:
        base={'schema','attempt','mode','phase','path','file','parent','receipt_sha256','worker','started'}
        if not isinstance(review,dict) or type(review.get('schema')) is not int:
            return False
        if review['schema']==1:
            if set(review)!=base or review['mode'] not in ('full','quick') or review['phase'] not in REMOVAL_ACTIVE+REMOVAL_TERMINAL:
                return False
        elif review['schema']==2:
            if (set(review)!=base|{'previous'} or review['mode']!='restore'
                    or review['phase'] not in ('restore_prepared','restored')):
                return False
            previous=review['previous']
            if previous is not None and (not isinstance(previous,dict) or previous.get('schema')!=1
                    or not valid_removal_review(previous)):
                return False
        else:
            return False
        if (not isinstance(review['attempt'],str) or not re.fullmatch(r'[0-9a-f]{32}',review['attempt'])
                or not isinstance(review['receipt_sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',review['receipt_sha256'])
                or not isinstance(review['file'],list) or len(review['file']) != 5
                or not isinstance(review['parent'],list) or len(review['parent']) != 2
                or any(type(x) is not int for x in review['file']+review['parent'])
                or not isinstance(review['path'],str) or not 0<len(review['path'])<=32768
                or type(review['started']) not in (int,float) or not math.isfinite(review['started'])):
            return False
        worker=review['worker']
        return worker is None or (isinstance(worker,dict) and set(worker)=={'schema','instance','epoch'}
            and type(worker['schema']) is int and worker['schema']==1
            and isinstance(worker['instance'],str) and re.fullmatch(r'[0-9a-f]{32}',worker['instance']) is not None
            and type(worker['epoch']) is int and worker['epoch']>=0)
    except (TypeError,ValueError,OverflowError):
        return False


# Bounded append-only *local* high-water, separate from both rollback stores.
# Every entry commits the entire removal projection, not the full library.
_REMOVAL_MAGIC = b'StreamRec local removal checkpoint v1\0'
_REMOVAL_RECORD = struct.Struct('!Q32s32s')
# Large remount reconciliations can append several intents per recording.
# Keep the v1 chain intact and bounded at 72 MiB plus its header.
MAX_REMOVAL_CHECKPOINTS = 1_048_576
REMOVAL_CHECKPOINT_KEY = "_removal_checkpoint"


_PROTECTED_BACKUP_FIELDS = ('backup','backup_copies','backup_removal','backup_error',
                            'backup_checksum_required','local_removed_at')
MAX_ROLLBACK_EXPORT_BYTES = 128*1024*1024


def has_backup_protection(rec):
    """Invalidation alone is protected, even with no surviving receipt."""
    return any(k in rec for k in _PROTECTED_BACKUP_FIELDS)


def removal_projection(data, *, version=2):
    """V1 covers old removal witnesses; V2 also covers all receipt invalidation.

    Keep the exact V1 domain/encoding for historical entries. A V2 digest
    cannot be downgraded to a V1 projection without finding a collision.
    """
    if version not in (1,2):
        raise ValueError('Unknown removal projection version')
    digest = hashlib.sha256(('StreamRec removal projection v%d\0' % version).encode('ascii'))
    recordings=(data or {}).get('recordings',{})
    if version==1:
        reviews=((rid,rec) for rid,rec in recordings.items() if 'backup_removal' in rec)
    else:
        reviews=((rid,rec) for rid,rec in recordings.items() if any(k in rec for k in _PROTECTED_BACKUP_FIELDS))
    for rid, rec in sorted(reviews):
        if 'backup_removal' in rec and not valid_removal_review(rec['backup_removal']):
            raise SnapshotConflict('Invalid local removal witness')
        if version==1:
            fields = ('backup_removal','backup_error','backup_checksum_required','local_removed_at','filepath')
            if rec['backup_removal']['phase'] in REMOVAL_ACTIVE:
                fields += ('backup','backup_copies')
        else:
            fields = _PROTECTED_BACKUP_FIELDS + ('filepath','id','bytes')
        raw = json.dumps([rid,{k:rec[k] for k in fields if k in rec}],sort_keys=True,
                         separators=(',',':'),allow_nan=False).encode('ascii')
        if len(raw)>256*1024:
            raise SnapshotConflict('Local removal projection exceeds bound')
        digest.update(struct.pack('!I',len(raw)))
        digest.update(raw)
    return digest.digest()


class _DigestSequence:
    """Compact fixed-width digests without discarding historical anchors."""

    def __init__(self):
        self._packed = bytearray()

    def __len__(self):
        return len(self._packed) // 32

    def __getitem__(self, index):
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        start = index * 32
        return bytes(self._packed[start:start + 32])

    def append(self, digest):
        if type(digest) is not bytes or len(digest) != 32:
            raise ValueError('Invalid removal checkpoint digest width')
        self._packed.extend(digest)


class RemovalCheckpoint:
    """Local crash/rollback tripwire, never an independent deletion grant.

    Append the intended projection before the authoritative commit. A crash
    leaving the journal ahead requires review; do not truncate or adopt it.
    Keep an independently retained tip to detect rollback of this file too.
    """
    def __init__(self,state_file):
        self.path = Path(state_file).absolute().with_suffix('.sqlite3.removals')
        parent=self.path.parent.stat()
        self.parent=(parent.st_dev,parent.st_ino)
        self.stamp=None
        self.chain=_DigestSequence()
        self.projections=_DigestSequence()
        self.projection=None
        self._journal_hash=hashlib.sha256()
        self.failed=False
        try:
            self.path.lstat()
        except FileNotFoundError:
            return
        with self._open(os.O_RDONLY) as stream:
            before=self._identity(os.fstat(stream.fileno()))
            maximum=len(_REMOVAL_MAGIC)+MAX_REMOVAL_CHECKPOINTS*_REMOVAL_RECORD.size
            if not len(_REMOVAL_MAGIC)<before[2]<=maximum:
                raise SnapshotConflict('Invalid removal checkpoint length')
            if stream.read(len(_REMOVAL_MAGIC)) != _REMOVAL_MAGIC:
                raise SnapshotConflict('Invalid removal checkpoint header')
            remaining = before[2] - len(_REMOVAL_MAGIC)
            if remaining % _REMOVAL_RECORD.size:
                raise SnapshotConflict('Incomplete removal checkpoint')
            self._journal_hash.update(_REMOVAL_MAGIC)
            previous = bytes(32)
            # Stream aligned blocks so startup never holds two full file copies.
            while remaining:
                size = min(remaining, 1024 * _REMOVAL_RECORD.size)
                block = stream.read(size)
                if len(block) != size:
                    raise SnapshotConflict('Incomplete removal checkpoint')
                self._journal_hash.update(block)
                remaining -= size
                for offset in range(0, size, _REMOVAL_RECORD.size):
                    entry = block[offset:offset + _REMOVAL_RECORD.size]
                    sequence, predecessor, projection = _REMOVAL_RECORD.unpack(entry)
                    if sequence != len(self.chain) + 1 or predecessor != previous:
                        raise SnapshotConflict('Invalid removal checkpoint chain')
                    previous = hashlib.sha256(_REMOVAL_MAGIC + entry).digest()
                    self.chain.append(previous)
                    self.projections.append(projection)
                    self.projection = projection
            if stream.read(1) or before != self._identity(os.fstat(stream.fileno())):
                raise SnapshotConflict('Removal checkpoint changed during read')
            self.stamp=before
            self.check()

    def capacity(self):
        """A checked, aggregate diagnostic; never an authorization to prune."""
        self.check()
        used = len(self.chain)
        limit = MAX_REMOVAL_CHECKPOINTS
        remaining = max(0, limit - used)
        level = ('exhausted' if not remaining else 'critical' if used * 10 >= limit * 9
                 else 'warning' if used * 4 >= limit * 3 else 'ok')
        return {'checkpoint_entries': used, 'checkpoint_limit': limit,
                'checkpoint_remaining': remaining, 'checkpoint_bytes': self.stamp[2] if self.stamp else 0,
                'checkpoint_capacity': level}

    @staticmethod
    def _identity(st):
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or
                (os.name=='posix' and (st.st_uid!=os.getuid() or st.st_mode & 0o077))):
            raise SnapshotConflict('Unsafe removal checkpoint file')
        return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)

    def _open(self, flags):
        if self.path.is_symlink():
            raise SnapshotConflict('Unsafe removal checkpoint path')
        fd=os.open(self.path,flags | getattr(os,'O_NOFOLLOW',0) |
                   getattr(os,'O_NONBLOCK',0) | getattr(os,'O_BINARY',0),0o600)
        return os.fdopen(fd,'rb' if flags==os.O_RDONLY else 'r+b')

    def check(self):
        if self.failed:
            raise SnapshotConflict('Removal checkpoint requires reconciliation')
        parent=self.path.parent.stat()
        if (parent.st_dev,parent.st_ino)!=self.parent:
            raise SnapshotConflict('Removal checkpoint directory changed')
        try:
            current=self._identity(self.path.lstat())
        except FileNotFoundError:
            current=None
        if current!=self.stamp:
            raise SnapshotConflict('Removal checkpoint changed')

    def verify(self,data):
        self.check()
        marker=(data or {}).get('settings',{}).get(REMOVAL_CHECKPOINT_KEY)
        if marker is not None:
            self.require_anchor(marker)
            if marker!=self.tip():
                raise SnapshotConflict('Metadata removal checkpoint is not the current tip')
        elif len(self.chain)>1 or REMOVAL_CHECKPOINT_KEY in (data or {}).get('settings',{}):
            raise SnapshotConflict('Metadata removal checkpoint missing')
        if self.chain:
            self._require_projection(data,len(self.chain))

    def _require_projection(self,data,sequence):
        expected=self.projections[sequence-1]
        if (removal_projection(data)!=expected and removal_projection(data,version=1)!=expected):
            raise SnapshotConflict('Removal checkpoint differs from metadata; manual review required')
        self.check()

    def verify_export(self,data):
        """An export may lag, but must be the exact projection at its own tip."""
        self.check()
        settings=data.get('settings',{})
        if REMOVAL_CHECKPOINT_KEY in settings:
            marker=settings[REMOVAL_CHECKPOINT_KEY]
            self.require_anchor(marker)
            self._require_projection(data,marker['sequence'])
        elif self.chain:
            # Only the initial unmarked legacy baseline is eligible.
            self._require_projection(data,1)

    def _bind(self,data):
        # No marker is needed for an empty initial projection. Once removal
        # history exists, the DB/export must reference the exact current tip.
        if data is not None and (len(self.chain)>1 or any(
                any(k in rec for k in _PROTECTED_BACKUP_FIELDS) for rec in data['recordings'].values())):
            data['settings'][REMOVAL_CHECKPOINT_KEY]=self.tip()

    def tip(self):
        self.check()
        if not self.chain:
            raise SnapshotConflict('Removal checkpoint not initialized')
        return {'schema':1,'sequence':len(self.chain),'sha256':self.chain[-1].hex()}

    def require_anchor(self,anchor):
        """Require an independently retained, authenticated minimum tip.

        No network or authority integration. The caller owns pin provenance,
        monotonic storage and freshness; this is only a chain-prefix check.
        """
        self.check()
        if (not isinstance(anchor,dict) or set(anchor)!={'schema','sequence','sha256'}
                or type(anchor['schema']) is not int or anchor['schema']!=1
                or type(anchor['sequence']) is not int or not 1<=anchor['sequence']<=len(self.chain)
                or anchor['sha256']!=self.chain[anchor['sequence']-1].hex()):
            raise SnapshotConflict('Independent removal checkpoint not in local chain')

    def require_current_anchor(self,anchor):
        """Compare a caller-authenticated current tip, not merely a prefix.

        The caller must obtain this exact tip independently and establish its
        freshness. Neither this method nor a local journal authenticates it.
        """
        self.require_anchor(anchor)
        if anchor!=self.tip():
            raise SnapshotConflict('Independent current removal checkpoint differs')

    def advance(self,data):
        """Persist the next intent before metadata commit. Return whether appended."""
        try:
            self.check()
            projected=removal_projection(data)
            if self.chain and projected==self.projection:
                self.check()
                self._bind(data)
                self.check()
                return False
            if len(self.chain)>=MAX_REMOVAL_CHECKPOINTS:
                raise SnapshotConflict('Removal checkpoint capacity exhausted; retain SQLite, rollback JSON and full removal journal for offline review')
            previous=self.chain[-1] if self.chain else bytes(32)
            entry=_REMOVAL_RECORD.pack(len(self.chain)+1,previous,projected)
            creating=not self.chain
            expected_hash=self._journal_hash.copy()
            if creating:
                expected_hash.update(_REMOVAL_MAGIC)
            expected_hash.update(entry)
            flags=os.O_RDWR | os.O_APPEND | (os.O_CREAT | os.O_EXCL if creating else 0)
            with self._open(flags) as stream:
                # Cooperating appenders must never interleave records. Fail
                # rather than wait while the SQLite writer is held.
                if os.name=='posix':
                    import fcntl
                    fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                before=self._identity(os.fstat(stream.fileno()))
                if (creating and before[2]!=0) or (not creating and before!=self.stamp):
                    raise SnapshotConflict('Removal checkpoint replaced before append')
                if creating:
                    stream.write(_REMOVAL_MAGIC)
                stream.write(entry)
                stream.flush()
                os.fsync(stream.fileno())
                after=self._identity(os.fstat(stream.fileno()))
                if after[:2]!=before[:2] or after[2]!=before[2]+len(entry)+(len(_REMOVAL_MAGIC) if creating else 0):
                    raise SnapshotConflict('Removal checkpoint changed during append')
                # The tail alone cannot establish prefix continuity during
                # append. Hash the complete bounded journal on this same
                # descriptor, with a stable identity sample around the read.
                stream.seek(0)
                observed=hashlib.sha256()
                remaining=after[2]
                while remaining:
                    block=stream.read(min(remaining,256*1024))
                    if not block:
                        raise SnapshotConflict('Incomplete removal checkpoint reread')
                    observed.update(block)
                    remaining-=len(block)
                if (observed.digest()!=expected_hash.digest()
                        or self._identity(os.fstat(stream.fileno()))!=after):
                    raise SnapshotConflict('Removal checkpoint append mismatch')
                self.stamp=after
            if creating and os.name=='posix':
                fd=os.open(self.path.parent,os.O_RDONLY | os.O_DIRECTORY)
                try:
                    parent=os.fstat(fd)
                    if (parent.st_dev,parent.st_ino)!=self.parent:
                        raise SnapshotConflict('Removal checkpoint directory changed')
                    os.fsync(fd)
                finally:
                    os.close(fd)
            self.check()
            self._journal_hash=expected_hash
            self.chain.append(hashlib.sha256(_REMOVAL_MAGIC+entry).digest())
            self.projections.append(projected)
            self.projection=projected
            self._bind(data)
            return True
        except Exception as exc:
            self.failed=True
            if isinstance(exc, SnapshotConflict):
                raise
            raise SnapshotConflict('Removal checkpoint publication failed; manual review required') from exc


def require_removal_continuity(state_file, data, *, checkpoint=None):
    """Refuse to overwrite a newer/conflicting removal witness on startup.

    SQLite remains authoritative. The rollback export is a second local
    observation, not an authority from which to silently import receipts.
    Legacy files without removal witnesses retain their existing behavior.
    """
    for rec in data['recordings'].values():
        if 'backup_removal' in rec and not valid_removal_review(rec['backup_removal']):
            raise ValueError('Invalid local removal witness')
    path = Path(state_file)
    if not path.exists() and not path.is_symlink():
        return
    # Parse property names, not a lexical needle. Escaped keys are valid JSON.
    data_export=_read_legacy(path)
    exported=data_export['recordings']
    export_settings=data_export['settings']
    if checkpoint is not None:
        checkpoint.verify_export(data_export)
    if REMOVAL_CHECKPOINT_KEY in export_settings:
        old_tip=export_settings[REMOVAL_CHECKPOINT_KEY]
        new_tip=data.get('settings',{}).get(REMOVAL_CHECKPOINT_KEY)
        if not isinstance(old_tip,dict) or not isinstance(new_tip,dict):
            raise SnapshotConflict('Conflicting rollback checkpoint marker')
        if (type(old_tip.get('sequence')) is not int or type(new_tip.get('sequence')) is not int
                or old_tip['sequence']>new_tip['sequence']
                or (old_tip['sequence']==new_tip['sequence'] and old_tip!=new_tip)):
            raise SnapshotConflict('Rollback export checkpoint is newer or conflicting')
    active = REMOVAL_ACTIVE
    terminal = REMOVAL_TERMINAL
    for rid, rec in exported.items():
        if 'backup_removal' not in rec:
            continue
        old = rec['backup_removal']
        current = data['recordings'].get(rid,{}).get('backup_removal')
        if not valid_removal_review(old) or not valid_removal_review(current):
            raise ValueError('Conflicting local removal rollback evidence')
        if old.get('attempt') != current.get('attempt'):
            # Expected only if a fresh unresolved admission committed to
            # SQLite before replacing an older terminal JSON witness.
            if old['phase'] in terminal and current['phase'] in active:
                continue
            raise ValueError('Conflicting local removal rollback attempt')
        if any(old.get(k) != current.get(k) for k in ('schema','mode','path','file','parent','started')):
            raise ValueError('Conflicting local removal rollback identity')
        if ((old['phase'] == 'prepared' and current['phase'] == 'pending')
                or (old['phase'] in terminal and current['phase'] in active)
                or (old['phase'] in terminal and current['phase'] in terminal and old != current
                    and not (old['phase'] in ('completed','reconciled_absent') and current=={**old,'phase':'restored'}))):
            raise ValueError('Local removal rollback state may be newer than SQLite')
        if old['phase'] == current['phase'] == 'prepared' and old != current:
            raise ValueError('Conflicting prepared local removal evidence')


def write_job(state_file, job, *, owner=None):
    with connect(state_file,owner=owner) as db:
        db.execute('BEGIN IMMEDIATE')
        _require_safe_schema(db)
        db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?)',(job['id'],time.time(),_encode(job)))
        # Retain the latest 100 terminal jobs; unfinished jobs remain recoverable.
        db.execute("DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE json_extract(payload,'$.state') IN ('completed','cancelled') ORDER BY updated DESC, id DESC LIMIT -1 OFFSET 100)")

def jobs(state_file, limit=100):
    if not Path(state_file).with_suffix('.sqlite3').exists(): return []
    with connect(state_file) as db:
        # History is bounded independently of unfinished jobs. Otherwise older
        # paused/interrupted jobs remain on disk but cannot be found or resumed.
        return [json.loads(row[0]) for row in db.execute("""
            SELECT payload FROM jobs
            WHERE COALESCE(json_extract(payload,'$.state'), '') NOT IN ('completed','cancelled')
               OR id IN (SELECT id FROM jobs WHERE json_extract(payload,'$.state') IN ('completed','cancelled')
                         ORDER BY updated DESC, id DESC LIMIT ?)
            ORDER BY updated DESC, id DESC
        """, (limit,))]


def job(state_file, job_id, *, timeout=1):
    """Read one exact job by primary key without mutating the database."""
    if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
        return None
    path = Path(state_file).with_suffix('.sqlite3').absolute()
    try:
        opened = path.lstat()
    except FileNotFoundError:
        return None
    def identity(info):
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise SnapshotConflict('Unsafe job database identity')
        return info.st_dev, info.st_ino
    expected = identity(opened)
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=timeout)
    try:
        db.execute('BEGIN')
        _require_safe_schema(db)
        row = db.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
        if identity(path.lstat()) != expected:
            raise SnapshotConflict('Job database identity changed')
        if row is None:
            return None
        data = _strict_snapshot_json(row[0])
        if not isinstance(data, dict) or data.get('id') != job_id:
            raise SnapshotConflict('Invalid committed job')
        return data
    finally:
        db.close()
