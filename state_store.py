"""Transactional metadata and job journal; legacy JSON remains a rollback export."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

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
        """)
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()

def save(state_file, data):
    with connect(state_file) as db:
        for kind in ('channels','settings','recordings'):
            rows = [(kind, str(k), _encode(v)) for k,v in data[kind].items()]
            # One transaction protects the complete index, including backup receipts.
            db.execute('DELETE FROM entities WHERE kind=?', (kind,))
            db.executemany('INSERT INTO entities VALUES(?,?,?)', rows)
        db.execute('INSERT OR REPLACE INTO revisions VALUES(1,?)', (time.time(),))

def load(state_file):
    path = Path(state_file)
    if not path.with_suffix('.sqlite3').exists():
        if not path.exists(): return None
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data,dict) or any(not isinstance(data.get(k,{}),dict) for k in ('channels','settings','recordings')):
            raise ValueError('Invalid legacy index')
        data = {k: data.get(k,{}) for k in ('channels','settings','recordings')}
        save(path,data)
        return data
    with connect(path) as db:
        if not db.execute('SELECT saved FROM revisions WHERE id=1').fetchone():
            if not path.exists(): return None
            # Job journal may exist before the first state save.
            data = json.loads(path.read_text(encoding='utf-8'))
        else:
            data = {k:{} for k in ('channels','settings','recordings')}
            for kind,key,payload in db.execute('SELECT kind,id,payload FROM entities'):
                data[kind][key] = json.loads(payload)
            return data
    save(path,data)
    return data

def write_job(state_file, job):
    with connect(state_file) as db:
        db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?)',(job['id'],time.time(),_encode(job)))
        # Retain the latest 100 jobs; unfinished jobs remain recoverable.
        db.execute("DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE json_extract(payload,'$.state') IN ('completed','cancelled') ORDER BY updated DESC LIMIT -1 OFFSET 100)")

def jobs(state_file, limit=100):
    if not Path(state_file).with_suffix('.sqlite3').exists(): return []
    with connect(state_file) as db:
        return [json.loads(row[0]) for row in db.execute('SELECT payload FROM jobs ORDER BY updated DESC LIMIT ?', (limit,))]
