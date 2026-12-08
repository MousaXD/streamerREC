"""Transactional metadata and job journal; legacy JSON remains a rollback export."""
import json
import os
import sqlite3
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

@contextmanager
def connect(state_file):
    path = Path(state_file).with_suffix('.sqlite3')
    # Do not follow a symlink to an unrelated database.
    if path.is_symlink():
        raise OSError('Unsafe database path')
    db = sqlite3.connect(path, timeout=5)
    try:
        if os.name != 'nt':
            os.chmod(path, 0o600)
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
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()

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
    # This legacy REAL timestamp is also the compatibility-export snapshot
    # identity. Clock rollback or two saves within the same representable
    # tick must not let an old export accept a different committed snapshot.
    saved = time.time()
    previous = db.execute('SELECT saved FROM revisions WHERE id=1').fetchone()
    if previous is not None:
        prior = previous[0]
        if type(prior) not in (int, float) or not math.isfinite(prior):
            raise ValueError('Invalid persisted snapshot revision')
        # Only an explicitly identified, already exported revision can be
        # reused, and only after a complete comparison under the writer lock.
        if reuse_revision == prior and db.total_changes == before_changes:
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


def save(state_file, data, *, signer_append=None, reuse_revision=None):
    with connect(state_file) as db:
        # Acquire the writer lock before reading the previous snapshot IDs.
        db.execute('BEGIN IMMEDIATE')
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


@contextmanager
def _committed_snapshot(state_file, saved):
    path = Path(state_file).with_suffix('.sqlite3')
    if path.is_symlink():
        raise OSError('Unsafe database path')
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=5)
    try:
        db.execute('BEGIN')
        if db.execute('SELECT saved FROM revisions WHERE id=1').fetchone() != (saved,):
            raise ValueError('Snapshot revision changed before export')
        yield db
    finally:
        db.close()


def require_snapshot_revision(state_file, *, saved):
    """Same revision guard for reuse of an existing compatibility export."""
    with _committed_snapshot(state_file,saved):
        pass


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
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or any(not isinstance(data.get(k, {}), dict) for k in ('channels','settings','recordings')):
        raise ValueError('Invalid legacy index')
    if any(not isinstance(value, dict) for kind in ('channels','recordings') for value in data.get(kind, {}).values()):
        raise ValueError('Invalid legacy index entity')
    return {k: data.get(k, {}) for k in ('channels','settings','recordings')}

def load(state_file):
    path = Path(state_file)
    legacy = None
    if not path.with_suffix('.sqlite3').exists():
        if not path.exists(): return None
        # Validate before creating a database for an invalid legacy index.
        legacy = _read_legacy(path)
    with connect(path) as db:
        # Check the revision and migrate under the same lock: a concurrent
        # writer may have committed a snapshot since the existence check.
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT saved FROM revisions WHERE id=1').fetchone():
            data = {k:{} for k in ('channels','settings','recordings')}
            for kind,key,payload in db.execute('SELECT kind,id,payload FROM entities'):
                data[kind][key] = json.loads(payload)
            return data
        # A job journal may exist before the first state save. Apply the same
        # validation and defaults as migration into a brand new database.
        if legacy is None:
            if not path.exists(): return None
            legacy = _read_legacy(path)
        _save_snapshot(db, legacy)
        return legacy

def write_job(state_file, job):
    with connect(state_file) as db:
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
