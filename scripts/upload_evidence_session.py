"""Private, offline one-time verifier sessions for signed upload statements.

The operator must independently establish trusted producer key fingerprints and
use a private, local, non-rollbackable ledger directory. No provider access,
private signing keys, media reads or deletion authorization. Run as a module.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import json
import hashlib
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
_SESSION_SCHEMA = """CREATE TABLE sessions (
                challenge TEXT PRIMARY KEY, receipt TEXT NOT NULL,
                manifest_pin TEXT NOT NULL, observation_pin TEXT NOT NULL,
                issued INTEGER NOT NULL, expires INTEGER NOT NULL,
                consumed INTEGER NOT NULL CHECK(consumed IN (0,1)))"""


def _require_schema(db):
    # Original v1 ledgers have exactly this table and its implicit primary
    # key index. No triggers, views, alternate schema or additional indexes
    # are authorized to affect durable challenge consumption.
    evidence.require(db.execute('PRAGMA application_id').fetchone()==(APPLICATION_ID,)
                     and db.execute('PRAGMA user_version').fetchone()==(1,))
    objects=db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name LIMIT 3").fetchall()
    evidence.require(len(objects)==2 and objects[0]==('index','sqlite_autoindex_sessions_1','sessions',None)
                     and objects[1][:3]==('table','sessions','sessions')
                     and isinstance(objects[1][3],str)
                     and objects[1][3].split()==_SESSION_SCHEMA.split())



def _ledger_identity(path):
    path=Path(path).absolute()
    parent=path.parent.lstat()
    info=path.lstat()
    evidence.require(stat.S_ISDIR(parent.st_mode) and stat.S_ISREG(info.st_mode)
                     and info.st_nlink==1)
    if os.name!='nt':
        evidence.require(parent.st_uid==info.st_uid==os.getuid()
                         and not parent.st_mode & 0o077 and not info.st_mode & 0o077)
    return (parent.st_dev,parent.st_ino,info.st_dev,info.st_ino)


@contextmanager
def ledger(path, *, create=False):
    path = Path(path).absolute()
    # The directory is an operator-provisioned local trust boundary.
    parent = path.parent.lstat()
    evidence.require(stat.S_ISDIR(parent.st_mode))
    if os.name!='nt':
        evidence.require(parent.st_uid==os.getuid() and not parent.st_mode & 0o077)
    created = False
    created_identity=None
    if create:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                info=os.fstat(fd)
                created_identity=(info.st_dev,info.st_ino)
            finally:
                os.close(fd)
            created = True
    identity=_ledger_identity(path)
    evidence.require(identity[:2]==(parent.st_dev,parent.st_ino)
                     and (not created or identity[2:]==created_identity))
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=3)
    try:
        evidence.require(_ledger_identity(path)==identity)
        # Refuse foreign SQLite files before any writable PRAGMA/schema step.
        # A failed initial creation leaves a private empty file, not a ledger
        # that may be silently reinitialized on verification.
        if not created:
            _require_schema(db)
        db.execute('PRAGMA synchronous=FULL')
        evidence.require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',))
        if created:
            db.execute('BEGIN IMMEDIATE')
            db.execute(f'PRAGMA application_id={APPLICATION_ID}')
            db.execute('PRAGMA user_version=1')
            db.execute(_SESSION_SCHEMA)
            db.commit()
        evidence.require(_ledger_identity(path)==identity)
        yield db
        evidence.require(_ledger_identity(path)==identity)
        db.commit()
        evidence.require(_ledger_identity(path)==identity)
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def _session_row_guard(path, identity, challenge, expected, remaining, *, writer_fence=False):
    """Sample the exact durable tuple, not only its pathname/inode.

    Reopening an existing database without CREATE avoids creating a replacement. This does
    not make a locally writable ledger rollback-resistant across calls.
    """
    timeout=remaining()
    evidence.require(_ledger_identity(path)==identity)
    mode='rw' if writer_fence else 'ro'
    db=sqlite3.connect(Path(path).absolute().as_uri()+'?mode='+mode,uri=True,timeout=min(3,timeout))
    try:
        evidence.require(_ledger_identity(path)==identity)
        db.execute('BEGIN IMMEDIATE' if writer_fence else 'BEGIN')
        evidence.require(db.execute('PRAGMA journal_mode').fetchone()==('delete',))
        _require_schema(db)
        row=db.execute('SELECT receipt,manifest_pin,observation_pin,issued,expires,consumed '
                       'FROM sessions WHERE challenge=?',(challenge,)).fetchone()
        evidence.require(row is not None and len(row)==len(expected)
                         and all(type(a) is type(b) and a==b for a,b in zip(row,expected)))
        evidence.require(_ledger_identity(path)==identity)
        remaining()
        yield
        evidence.require(_ledger_identity(path)==identity)
        remaining()
    finally:
        db.close()


def _require_session_row(path, identity, challenge, expected, remaining):
    with _session_row_guard(path,identity,challenge,expected,remaining):
        pass


def final_claim_message(challenge, commitment, manifest_pin, observation_pin, issued, expires, nonce):
    """Domain-separated signed acknowledgement of a durable final claim.

    The independently controlled authority must compare the exact issued
    tuple and consume it before signing. The message alone does not do that.
    """
    evidence.require(all(isinstance(v,str) and evidence.SHA.fullmatch(v) is not None
                         for v in (challenge,manifest_pin,observation_pin,nonce))
                     and isinstance(commitment,str) and commitment.startswith(('v4:', 'v5:')))
    fields=commitment.split(':')
    evidence.require(len(fields)==3 and all(evidence.SHA.fullmatch(v) is not None for v in fields[1:])
                     and len({manifest_pin,observation_pin,fields[2]})==3
                     and evidence.timestamp(issued) and evidence.timestamp(expires)
                     and 1<=expires-issued<=3600)
    raw=json.dumps([challenge,commitment,manifest_pin,observation_pin,issued,expires],
                   separators=(',',':')).encode('ascii')
    return (b'StreamRec final verification claim acknowledgement v1\0'
            +bytes.fromhex(nonce)+hashlib.sha256(raw).digest())


def issue(path, receipt_path, manifest_fingerprint, observation_fingerprint, *, ttl=300, now=None, scope_path=None,
          require_independent_claim=False, claim_authority_fingerprint=None, require_bound_completion=False):
    started = time.monotonic()
    wall_started = time.time() if now is None else now
    current = int(wall_started) if now is None else now
    evidence.require(evidence.timestamp(current) and type(ttl) is int and 1 <= ttl <= 3600
                     and evidence.timestamp(current + ttl) and type(require_independent_claim) is bool
                     and type(require_bound_completion) is bool
                     and (not require_bound_completion or claim_authority_fingerprint is not None))
    for pin in (manifest_fingerprint, observation_fingerprint):
        evidence.require(isinstance(pin, str) and evidence.SHA.fullmatch(pin) is not None)
    evidence.require(manifest_fingerprint != observation_fingerprint)
    if claim_authority_fingerprint is not None:
        evidence.require(require_independent_claim and isinstance(claim_authority_fingerprint,str)
                         and evidence.SHA.fullmatch(claim_authority_fingerprint) is not None
                         and claim_authority_fingerprint not in (manifest_fingerprint,observation_fingerprint))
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
            evidence.require(scope['transport_key_sha256'] not in (manifest_fingerprint,observation_fingerprint,claim_authority_fingerprint))
        commitment = evidence.scoped_receipt_commitment(receipt_digest,scope_digest)
    if require_independent_claim:
        # Opt-in mode requires the independently reviewed full object set
        # and pin. Tag the existing ledger commitment, not a new DB schema.
        # Older verifier code cannot interpret this as an ordinary receipt.
        evidence.require(scope_path is not None and scope['schema']>=2)
        commitment='v3:'+commitment[3:]
        if claim_authority_fingerprint is not None:
            # The existing ledger row durably opts into signed claims. An
            # older verifier or omitted key cannot downgrade this mode.
            if require_bound_completion:
                evidence.require(scope['schema']==4)
            commitment=('v5:' if require_bound_completion else 'v4:')+commitment[3:]+':'+claim_authority_fingerprint
    challenge = secrets.token_hex(32)
    with ledger(path, create=True) as db:
        identity=_ledger_identity(path)
        db.execute('BEGIN IMMEDIATE')
        _require_schema(db)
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
    def remaining():
        final=time.time() if now is None else now
        elapsed=time.monotonic()-started
        budget=current+ttl-wall_started-elapsed
        evidence.require(wall_started<=final<current+ttl and 0<=elapsed and budget>0)
        return min(5,budget,current+ttl-final)
    _require_session_row(path,identity,challenge,
        (commitment,manifest_fingerprint,observation_fingerprint,current,current+ttl,0),remaining)
    return {'challenge': challenge, 'expires_at': current + ttl}


def consume(path, challenge, receipt_path, manifest_path, observation_path, *, manifest_key,
            manifest_signature, observation_key, observation_signature, now=None, scope_path=None,
            claim_final=None, transcript_path=None, transport_key=None, archive_dir=None, retain_final=None,
            authority_key=None, authority_fingerprint=None, claim_authority_key=None,
            claim_authority_fingerprint=None):
    started = time.monotonic()
    wall_started = time.time() if now is None else now
    current = int(wall_started) if now is None else now
    evidence.require(evidence.timestamp(current) and isinstance(challenge, str)
                     and evidence.SHA.fullmatch(challenge) is not None)
    # Claim the challenge in a committed transaction BEFORE expensive signature
    # verification. A failed/cancelled attempt burns it; concurrent processes
    # cannot both succeed. Never reset a used row or silently recreate a ledger.
    with ledger(path) as db:
        identity=_ledger_identity(path)
        db.execute('BEGIN IMMEDIATE')
        _require_schema(db)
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
    consumed=(receipt,manifest_pin,observation_pin,issued,expires,1)
    def require_claim():
        _require_session_row(path,identity,challenge,consumed,remaining)
    require_claim()
    bound_completion=receipt.startswith('v5:')
    signed_claim=bound_completion or receipt.startswith('v4:')
    independent=signed_claim or receipt.startswith('v3:')
    evidence.require((callable(claim_final) if independent else claim_final is None))
    evidence.require((claim_authority_key is not None and claim_authority_fingerprint is not None)
                     if signed_claim else (claim_authority_key is None and claim_authority_fingerprint is None))
    # v5 issuance cannot be consumed without a signed completion adapter.
    evidence.require(not bound_completion or (archive_dir is not None and callable(retain_final)
                     and authority_key is not None and authority_fingerprint is not None))
    claim_ack=None
    if independent:
        # Consume independently before any caller-controlled evidence file
        # read. The authority validates the exact ledger-bound tuple.
        evidence.require(all(isinstance(pin,str) and evidence.SHA.fullmatch(pin) for pin in (manifest_pin,observation_pin))
                         and manifest_pin!=observation_pin)
        if signed_claim:
            nonce=secrets.token_hex(32)
            message=final_claim_message(challenge,receipt,manifest_pin,observation_pin,issued,expires,nonce)
            evidence.require(claim_authority_fingerprint==receipt.split(':')[2])
            key=evidence.verified_key(Path(claim_authority_key),claim_authority_fingerprint)
            signature=claim_final(challenge,receipt,manifest_pin,observation_pin,issued,expires,
                                  nonce=nonce,timeout=remaining())
            evidence.require(type(signature) is bytes and len(signature)==64)
            evidence.verify_signature(key,signature,message,timeout=remaining())
            claim_ack=dict(challenge=challenge,commitment=receipt,manifest_fingerprint=manifest_pin,
                           observation_fingerprint=observation_pin,issued=issued,expires=expires,
                           authority_fingerprint=claim_authority_fingerprint,nonce=nonce,signature=signature.hex())
        else:
            evidence.require(evidence.SHA.fullmatch(receipt[3:]) is not None)
            evidence.require(claim_final(challenge,receipt,manifest_pin,observation_pin,
                                         issued,expires,timeout=remaining()) is True)
        require_claim()
    evidence.require(retain_final is None or (independent and archive_dir is not None
                                               and callable(retain_final)))
    evidence.require((authority_key is None) == (authority_fingerprint is None)
                     and (authority_key is None or callable(retain_final)))
    # Snapshot AFTER the local claim, so malformed or unreadable retained
    # inputs still consume the attempt. Only scope 4 supports this extension.
    publication_identity=None
    with ExitStack() as stack:
        parts = None
        if archive_dir is not None:
            from scripts import evidence_archive as archive
            evidence.require(independent)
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
                if signed_claim:
                    evidence.require(scope.get('transport_key_sha256')!=claim_authority_fingerprint)
                    commitment=('v5:' if bound_completion else 'v4:')+commitment[3:]+':'+claim_authority_fingerprint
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
        require_claim()
        if parts is not None:
            # Check that the exact snapshot verified is the one retained. The
            # archive remains metadata-only and outside the application receipt.
            evidence.require(archive.snapshot(paths, remaining) == parts)
            context = dict(schema=1, challenge=challenge, receipt_sha256=receipt,
                           scope_sha256=scope_digest, manifest_fingerprint=manifest_pin,
                           observation_fingerprint=observation_pin, issued=issued,
                           expires=expires, verified_at=current)
            # Hold only a short local SQLite writer fence at the final
            # publication boundary; never across independent authority calls.
            publication, publication_identity=archive.publish(archive_dir,context,parts,remaining,with_identity=True,
                publication_guard=lambda:_session_row_guard(path,identity,challenge,consumed,remaining,writer_fence=True))
            result={**result,'archive':publication}
    require_claim()
    if retain_final is not None:
        publication = result['archive']
        bound_claim = dict(acknowledgement=claim_ack, authority_key=claim_authority_key,
                           authority_fingerprint=claim_authority_fingerprint, expected_nonce=claim_ack['nonce']) if bound_completion else None
        ack = archive.confirm_checkpoint(Path(archive_dir) / publication['name'], publication['context'],
                                         publication['sha256'], retain_final, remaining,
                                         authority_key=authority_key, authority_fingerprint=authority_fingerprint,
                                         purpose='retain',expected_identity=publication_identity,bound_claim=bound_claim)
        result['archive_checkpoint'] = 'adapter_acknowledged' if ack is None else 'signed_completion_verified'
        if ack is not None:
            result['checkpoint_ack'] = ack
        if bound_completion:
            result['completion_statement_schema']=2
    if publication_identity is not None:
        archive.require_archive_identity(Path(archive_dir)/result['archive']['name'],publication_identity)
    require_claim()
    # The final ledger sample can itself outlast or replace the retained
    # pathname. Re-sample the exact publication before returning success.
    if publication_identity is not None:
        archive.require_archive_identity(Path(archive_dir)/result['archive']['name'],publication_identity)
        remaining()
    if claim_ack is not None:
        result['claim_ack']=claim_ack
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
