"""Private, offline one-time verifier sessions for signed upload statements.

The operator must independently establish trusted producer key fingerprints and
use a private, local, non-rollbackable ledger directory. No provider access,
private signing keys, media reads or deletion authorization. Run as a module.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import subprocess
import time

from scripts import check_encrypted_upload_evidence as evidence

MAX_SESSIONS = 1024
APPLICATION_ID = 0x53524556  # SREV, a separate offline evidence ledger


@contextmanager
def ledger(path, *, create=False):
    path = Path(path).absolute()
    # The directory is an operator-provisioned local trust boundary, not a
    # mounted backup destination or a path received from an evidence producer.
    parent = path.parent
    info = parent.lstat()
    evidence.require(stat.S_ISDIR(info.st_mode) and not parent.is_symlink())
    if os.name != 'nt':
        evidence.require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    created = False
    if create:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            created = True
    info = path.lstat()
    evidence.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if os.name != 'nt':
        evidence.require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=3)
    try:
        # Refuse foreign SQLite files before any writable PRAGMA/schema step.
        # A failed initial creation leaves a private empty file, not a ledger
        # that may be silently reinitialized on verification.
        if not created:
            evidence.require(db.execute('PRAGMA application_id').fetchone() == (APPLICATION_ID,)
                             and db.execute('PRAGMA user_version').fetchone() == (1,)
                             and db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('sessions',)])
        db.execute('PRAGMA synchronous=FULL')
        evidence.require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',))
        if created:
            db.execute('BEGIN IMMEDIATE')
            db.execute(f'PRAGMA application_id={APPLICATION_ID}')
            db.execute('PRAGMA user_version=1')
            db.execute('''CREATE TABLE sessions (
                challenge TEXT PRIMARY KEY, receipt TEXT NOT NULL,
                manifest_pin TEXT NOT NULL, observation_pin TEXT NOT NULL,
                issued INTEGER NOT NULL, expires INTEGER NOT NULL,
                consumed INTEGER NOT NULL CHECK(consumed IN (0,1)))''')
            db.commit()
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def issue(path, receipt_path, manifest_fingerprint, observation_fingerprint, *, ttl=300, now=None, scope_path=None,
          require_independent_claim=False):
    started = time.monotonic()
    wall_started = time.time() if now is None else now
    current = int(wall_started) if now is None else now
    evidence.require(evidence.timestamp(current) and type(ttl) is int and 1 <= ttl <= 3600
                     and evidence.timestamp(current + ttl) and type(require_independent_claim) is bool)
    for pin in (manifest_fingerprint, observation_fingerprint):
        evidence.require(isinstance(pin, str) and evidence.SHA.fullmatch(pin) is not None)
    evidence.require(manifest_fingerprint != observation_fingerprint)
    _, receipt_digest = evidence.read(receipt_path)
    commitment = receipt_digest
    if scope_path is not None:
        scope, scope_digest = evidence.read(scope_path)
        evidence.validate_scope(scope,receipt_digest)
        if scope['schema']>=2:
            evidence.require(scope['collector_key_sha256']==observation_fingerprint)
        if scope['schema']>=3:
            evidence.require(require_independent_claim)
        if scope['schema']==4:
            evidence.require(scope['transport_key_sha256'] not in (manifest_fingerprint,observation_fingerprint))
        commitment = evidence.scoped_receipt_commitment(receipt_digest,scope_digest)
    if require_independent_claim:
        # Opt-in mode requires the independently reviewed full object set
        # and pin. Tag the existing ledger commitment, not a new DB schema.
        # Older verifier code cannot interpret this as an ordinary receipt.
        evidence.require(scope_path is not None and scope['schema']>=2)
        commitment='v3:'+commitment[3:]
    challenge = secrets.token_hex(32)
    with ledger(path, create=True) as db:
        db.execute('BEGIN IMMEDIATE')
        evidence.require(db.execute('SELECT count(*) FROM sessions').fetchone()[0] < MAX_SESSIONS)
        db.execute('INSERT INTO sessions VALUES (?,?,?,?,?,?,0)',
                   (challenge, commitment, manifest_fingerprint, observation_fingerprint, current, current + ttl))
    # Durable directory entry for a newly created ledger. If sync fails,
    # issue fails closed; a private ledger entry may remain unused.
    if os.name != 'nt':
        fd = os.open(Path(path).absolute().parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    final = time.time() if now is None else now
    elapsed = time.monotonic()-started
    evidence.require(wall_started <= final < current+ttl and 0<=elapsed<current+ttl-wall_started)
    return {'challenge': challenge, 'expires_at': current + ttl}


def consume(path, challenge, receipt_path, manifest_path, observation_path, *, manifest_key,
            manifest_signature, observation_key, observation_signature, now=None, scope_path=None,
            claim_final=None, transcript_path=None, transport_key=None, archive_dir=None, retain_final=None,
            authority_key=None, authority_fingerprint=None):
    started = time.monotonic()
    wall_started = time.time() if now is None else now
    current = int(wall_started) if now is None else now
    evidence.require(evidence.timestamp(current) and isinstance(challenge, str)
                     and evidence.SHA.fullmatch(challenge) is not None)
    # Claim the challenge in a committed transaction BEFORE expensive signature
    # verification. A failed/cancelled attempt burns it; concurrent processes
    # cannot both succeed. Never reset a used row or silently recreate a ledger.
    with ledger(path) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT receipt,manifest_pin,observation_pin,issued,expires,consumed '
                         'FROM sessions WHERE challenge=?', (challenge,)).fetchone()
        evidence.require(row is not None and row[5] == 0
                         and evidence.timestamp(row[3]) and evidence.timestamp(row[4])
                         and 1<=row[4]-row[3]<=3600 and row[3]<=wall_started<row[4])
        receipt, manifest_pin, observation_pin, issued, expires, _ = row
        evidence.require(isinstance(receipt, str))
        changed = db.execute('UPDATE sessions SET consumed=1 WHERE challenge=? AND consumed=0', (challenge,))
        evidence.require(changed.rowcount == 1)
    def remaining():
        final=time.time() if now is None else now
        elapsed=time.monotonic()-started
        budget=expires-wall_started-elapsed
        evidence.require(wall_started<=final<expires and 0<=elapsed and budget>0)
        return min(5,budget,expires-final)
    remaining()
    independent=receipt.startswith('v3:')
    evidence.require((callable(claim_final) if independent else claim_final is None))
    if independent:
        # Consume independently before any caller-controlled evidence file
        # read. The authority validates the exact ledger-bound tuple against
        # its own issued record. A malformed input cannot become reusable by
        # restoring only the local ledger.
        evidence.require(evidence.SHA.fullmatch(receipt[3:]) is not None
                         and all(isinstance(pin,str) and evidence.SHA.fullmatch(pin) for pin in (manifest_pin,observation_pin))
                         and manifest_pin!=observation_pin)
        evidence.require(claim_final(challenge,receipt,manifest_pin,observation_pin,
                                     issued,expires,timeout=remaining()) is True)
        remaining()
    evidence.require(retain_final is None or (independent and archive_dir is not None
                                               and callable(retain_final)))
    evidence.require((authority_key is None) == (authority_fingerprint is None)
                     and (authority_key is None or callable(retain_final)))
    # Snapshot AFTER the local claim, so malformed or unreadable retained
    # inputs still consume the attempt. Only scope 4 supports this extension.
    with ExitStack() as stack:
        parts = None
        if archive_dir is not None:
            from scripts import evidence_archive as archive
            evidence.require(receipt.startswith('v3:'))
            parts = archive.snapshot(dict(receipt=receipt_path, scope=scope_path,
                manifest=manifest_path, observation=observation_path, manifest_key=manifest_key,
                manifest_signature=manifest_signature, observation_key=observation_key,
                observation_signature=observation_signature, transcript=transcript_path,
                transport_key=transport_key), remaining)
            paths = stack.enter_context(archive.materialize(parts, remaining))
            receipt_path, scope_path = paths['receipt'], paths['scope']
            manifest_path, observation_path = paths['manifest'], paths['observation']
            manifest_key, manifest_signature = paths['manifest_key'], paths['manifest_signature']
            observation_key, observation_signature = paths['observation_key'], paths['observation_signature']
            transcript_path, transport_key = paths['transcript'], paths['transport_key']
        scoped = {}
        if independent or receipt.startswith('v2:'):
            evidence.require(scope_path is not None)
            scope, scope_digest = evidence.read(scope_path)
            _, receipt_digest = evidence.read(receipt_path)
            evidence.validate_scope(scope,receipt_digest)
            if parts is not None:
                evidence.require(scope['schema']==4)
            commitment=evidence.scoped_receipt_commitment(receipt_digest,scope_digest)
            if independent:
                evidence.require(scope['schema']>=2 and scope['collector_key_sha256']==observation_pin)
                commitment='v3:'+commitment[3:]
            else:
                evidence.require(scope['schema']<3)
            evidence.require(receipt == commitment)
            receipt = receipt_digest
            scoped = {'scope':scope,'scope_digest':scope_digest}
        else:
            evidence.require(scope_path is None)
        result = evidence.compare_authenticated(receipt_path, manifest_path, observation_path,
            challenge=challenge, manifest_key=manifest_key, manifest_fingerprint=manifest_pin,
            manifest_signature=manifest_signature, observation_key=observation_key,
            observation_fingerprint=observation_pin, observation_signature=observation_signature,
            expected_receipt_digest=receipt, not_before=issued, now=current, max_age=expires-issued,
            remaining=remaining, transcript_path=transcript_path,transport_key=transport_key, **scoped)
        # A real verification can cross the session deadline. Do not report a
        # successful result after it; deterministic fixture clocks are explicit.
        # A wall clock may stall or move back within the same integer second.
        # The elapsed budget covers lock acquisition, the durable claim and all
        # verification. It cannot prove clock/ledger integrity across restarts.
        remaining()
        if parts is not None:
            # Check that the exact snapshot verified is the one retained. The
            # archive remains metadata-only and outside the application receipt.
            evidence.require(archive.snapshot(paths, remaining) == parts)
            context = dict(schema=1, challenge=challenge, receipt_sha256=receipt,
                           scope_sha256=scope_digest, manifest_fingerprint=manifest_pin,
                           observation_fingerprint=observation_pin, issued=issued,
                           expires=expires, verified_at=current)
            result = {**result, 'archive': archive.publish(archive_dir, context, parts, remaining)}
    remaining()
    if retain_final is not None:
        publication = result['archive']
        ack = archive.confirm_checkpoint(Path(archive_dir) / publication['name'], publication['context'],
                                         publication['sha256'], retain_final, remaining,
                                         authority_key=authority_key, authority_fingerprint=authority_fingerprint,
                                         purpose='retain')
        result['archive_checkpoint'] = 'adapter_acknowledged' if ack is None else 'signed_completion_verified'
        if ack is not None:
            result['checkpoint_ack'] = ack
    remaining()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('issue', 'verify'):
        p = sub.add_parser(action)
        p.add_argument('--ledger', type=Path, required=True)
        p.add_argument('--receipt', type=Path, required=True)
        p.add_argument('--scope', type=Path, help='Verifier-owned scoped evidence context (optional v2 mode)')
        if action == 'issue':
            p.add_argument('--manifest-fingerprint', required=True)
            p.add_argument('--observation-fingerprint', required=True)
            p.add_argument('--ttl', type=int, default=300)
        else:
            p.add_argument('--challenge', required=True)
            p.add_argument('--manifest', type=Path, required=True)
            p.add_argument('--observation', type=Path, required=True)
            for role in ('manifest', 'observation'):
                p.add_argument('--'+role+'-key', type=Path, required=True)
                p.add_argument('--'+role+'-signature', type=Path, required=True)
    a = parser.parse_args()
    try:
        if a.action == 'issue':
            result = issue(a.ledger, a.receipt, a.manifest_fingerprint, a.observation_fingerprint, ttl=a.ttl, scope_path=a.scope)
        else:
            result = consume(a.ledger, a.challenge, a.receipt, a.manifest, a.observation,
                             manifest_key=a.manifest_key, manifest_signature=a.manifest_signature,
                             observation_key=a.observation_key, observation_signature=a.observation_signature, scope_path=a.scope)
    except (ValueError, OSError, TypeError, RecursionError, sqlite3.Error, subprocess.SubprocessError):
        print(json.dumps({'comparison':'unknown','cloud_durability':'unknown','deletion_authorized':False}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
