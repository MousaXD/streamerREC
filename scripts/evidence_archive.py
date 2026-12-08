"""Private, immutable-name scope-4 evidence bundles (local POSIX filesystems).

Retain exact verified bytes, not a new backup receipt or provider attestation.
A historical review is deliberately not a new session claim or freshness proof.
Only the caller's independently retained context and digest anchor that review.
"""
from contextlib import contextmanager, nullcontext
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import sys
import tempfile
import time

from scripts import check_encrypted_upload_evidence as evidence
from scripts import collector_transcript

MAGIC = b'StreamRec retained upload evidence v1\0'
LIMITS = {
    'receipt': evidence.MAX_BYTES, 'scope': evidence.MAX_BYTES,
    'manifest': evidence.MAX_BYTES, 'observation': evidence.MAX_BYTES,
    'manifest_key': 44, 'observation_key': 44, 'transport_key': 44,
    'manifest_signature': 64, 'observation_signature': 64,
    'transcript': collector_transcript.MAX_BYTES,
}
HEADER_LIMIT = 4096
MAX_BYTES = len(MAGIC) + 4 * (len(LIMITS) + 1) + HEADER_LIMIT + sum(LIMITS.values())


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def validate_context(context):
    fields = {'schema', 'challenge', 'receipt_sha256', 'scope_sha256',
              'manifest_fingerprint', 'observation_fingerprint', 'issued', 'expires', 'verified_at'}
    evidence.require(isinstance(context, dict) and set(context) == fields
                     and type(context['schema']) is int and context['schema'] == 1)
    for name in ('challenge', 'receipt_sha256', 'scope_sha256', 'manifest_fingerprint', 'observation_fingerprint'):
        evidence.require(isinstance(context[name], str) and evidence.SHA.fullmatch(context[name]) is not None)
    evidence.require(context['manifest_fingerprint'] != context['observation_fingerprint']
                     and all(evidence.timestamp(context[k]) for k in ('issued', 'expires', 'verified_at'))
                     and context['issued'] <= context['verified_at'] < context['expires']
                     and 1 <= context['expires'] - context['issued'] <= 3600)


def encode(context, parts):
    validate_context(context)
    evidence.require(set(parts) == set(LIMITS))
    header = json.dumps(context, sort_keys=True, separators=(',', ':')).encode('ascii')
    chunks = [MAGIC, struct.pack('!I', len(header)), header]
    for name, limit in LIMITS.items():
        raw = parts[name]
        evidence.require(isinstance(raw, bytes) and 0 < len(raw) <= limit)
        chunks.extend((struct.pack('!I', len(raw)), raw))
    return b''.join(chunks)


def decode(raw):
    evidence.require(isinstance(raw, bytes) and len(MAGIC) < len(raw) <= MAX_BYTES and raw.startswith(MAGIC))
    pos = len(MAGIC)
    def take(limit):
        nonlocal pos
        evidence.require(len(raw) - pos >= 4)
        size = struct.unpack_from('!I', raw, pos)[0]
        pos += 4
        evidence.require(0 < size <= limit and size <= len(raw) - pos)
        value = raw[pos:pos+size]
        pos += size
        return value
    header = take(HEADER_LIMIT)
    context = evidence.strict_json(header)
    validate_context(context)
    # Historical encode() always emitted this exact canonical header.
    # Keep the signed payload bytes untouched; reject alternate framing.
    evidence.require(header==json.dumps(context,sort_keys=True,separators=(',',':')).encode('ascii'))
    parts = {name: take(limit) for name, limit in LIMITS.items()}
    evidence.require(pos == len(raw))
    return context, parts


@contextmanager
def materialize(parts, remaining):
    """Verify a single private snapshot, never re-read caller-owned paths."""
    with tempfile.TemporaryDirectory(prefix='streamrec-evidence-snapshot-') as folder:
        paths = {}
        for name in LIMITS:
            remaining()
            path = Path(folder) / name
            with path.open('xb') as stream:
                stream.write(parts[name])
            if os.name != 'nt':
                path.chmod(0o600)
            paths[name] = path
        remaining()
        yield paths


def snapshot(inputs, remaining):
    evidence.require(set(inputs) == set(LIMITS))
    parts = {}
    evidence.require(all(inputs[name] is not None for name in LIMITS))
    paths={name:Path(inputs[name]) for name in LIMITS}
    def stamp(path):
        info=path.lstat()
        evidence.require(stat.S_ISREG(info.st_mode))
        return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
    remaining()
    stamps={name:stamp(path) for name,path in paths.items()}
    for name, limit in LIMITS.items():
        remaining()
        evidence.require(stamp(paths[name])==stamps[name])
        parts[name] = evidence.read_bytes(paths[name], limit)
    evidence.require(all(stamp(path)==stamps[name] for name,path in paths.items()))
    remaining()
    return parts


def identity(info):
    return (info.st_dev, info.st_ino)


def private_dir(info):
    evidence.require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                     and not info.st_mode & 0o077)


@contextmanager
def directory(path):
    # The independent authority provisions this private LOCAL directory.
    # Fail closed where no pinned dirfd and directory fsync are available.
    evidence.require(os.name == 'posix' and hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY'))
    path = Path(path).absolute()
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        private_dir(info)
        def current():
            observed = path.lstat()
            private_dir(observed)
            evidence.require(identity(info) == identity(observed))
        current()
        yield fd, current
    finally:
        os.close(fd)


def private_file(info):
    evidence.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                     and not info.st_mode & 0o077 and info.st_nlink == 1)


def publish(root, context, parts, remaining, *, with_identity=False, publication_guard=None):
    """One no-replace publication, with file and directory durability fences.

    Any error after linking is ambiguous: retain the file, report no success.
    Never overwrite or delete an existing evidence bundle on retry.
    """
    remaining()
    # Freeze the context before encoding and reject drift at publication.
    encoded_context = dict(context)
    raw = encode(encoded_context, parts)
    checksum = digest(raw)
    name = encoded_context['challenge'] + '.srev'
    def require_context():
        validate_context(context)
        evidence.require(context==encoded_context)
    with directory(root) as (fd, current):
        temporary = '.srev-' + secrets.token_hex(16)
        output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        owns_temp = True
        created = None
        try:
            with os.fdopen(output, 'wb') as stream:
                created = identity(os.fstat(stream.fileno()))
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                info = os.fstat(stream.fileno())
                private_file(info)
                evidence.require(info.st_size == len(raw))
                with (publication_guard() if publication_guard is not None else nullcontext()):
                    remaining()
                    require_context()
                    current()
                    evidence.require(identity(os.stat(temporary, dir_fd=fd, follow_symlinks=False)) == identity(info))
                    if sys.platform.startswith('linux'):
                        # Link the exact fsynced descriptor, not a possibly
                        # substituted source pathname at the last syscall.
                        os.link(f'/proc/self/fd/{stream.fileno()}',name,dst_dir_fd=fd,follow_symlinks=True)
                    else:
                        os.link(temporary,name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
                    linked=os.stat(name,dir_fd=fd,follow_symlinks=False)
                    evidence.require(identity(linked)==created and linked.st_nlink==2)
                    evidence.require(identity(os.stat(temporary, dir_fd=fd, follow_symlinks=False)) == created)
                    os.unlink(temporary, dir_fd=fd)
                    owns_temp = False
                    os.fsync(stream.fileno())
                    os.fsync(fd)
                    current()
                    final = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    private_file(final)
                    evidence.require(identity(final) == identity(info) and final.st_size == len(raw)
                                     and final.st_mtime_ns == info.st_mtime_ns)
                    # Re-read the exact bounded public inode. Link/unlink legitimately
                    # changes ctime, but replacement or modified bytes cannot be
                    # acknowledged as the snapshot we verified.
                    retained, observed = read_pinned(fd, name)
                    evidence.require(retained == raw and identity(observed) == identity(info))
                    current()
                    remaining()
                    published_identity=archive_identity(fd,observed)
            # The publication guard may itself perform durable checks on
            # exit. Sample the exact public inode again afterwards.
            remaining()
            current()
            final=os.stat(name,dir_fd=fd,follow_symlinks=False)
            private_file(final)
            evidence.require(archive_identity(fd,final)==published_identity)
        finally:
            if owns_temp and created is not None:
                # Do not remove a substituted name even on a failed attempt.
                # The trusted private directory is still a prerequisite; this
                # check is not atomic against a malicious same-UID writer.
                try:
                    if identity(os.stat(temporary, dir_fd=fd, follow_symlinks=False)) == created:
                        os.unlink(temporary, dir_fd=fd)
                except FileNotFoundError:
                    pass
    require_context()
    result={'name': name, 'sha256': checksum, 'context': encoded_context}
    return (result,published_identity) if with_identity else result


def archive_identity(fd, info):
    return (identity(os.fstat(fd)),identity(info),info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def require_archive_identity(path, expected_identity):
    path=Path(path).absolute()
    with directory(path.parent) as (fd,current):
        info=os.stat(path.name,dir_fd=fd,follow_symlinks=False)
        private_file(info)
        evidence.require(archive_identity(fd,info)==expected_identity)
        current()


def read_pinned(fd, name):
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file_fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        private_file(before)
        evidence.require(0 < before.st_size <= MAX_BYTES)
        raw = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
        stamp = lambda st: (identity(st), st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        final = os.stat(name, dir_fd=fd, follow_symlinks=False)
        private_file(final)
        evidence.require(len(raw) == before.st_size and stamp(before) == stamp(after) == stamp(final))
        return raw, final


def read_archive(path, *, with_identity=False):
    path = Path(path).absolute()
    with directory(path.parent) as (fd, current):
        raw, info = read_pinned(fd, path.name)
        current()
        return (raw,archive_identity(fd,info)) if with_identity else raw


def checkpoint_bytes(context, archive_sha256, *, claim_ack=None):
    """Canonical commitment; v2 retains the original v5 signed claim.

    Structure alone is not signature verification or independent custody.
    Existing v1 bytes and signature messages remain unchanged.
    """
    validate_context(context)
    evidence.require(isinstance(archive_sha256, str)
                     and evidence.SHA.fullmatch(archive_sha256) is not None)
    commitment = evidence.scoped_receipt_commitment(context['receipt_sha256'], context['scope_sha256'])
    payload = {'schema': 1, 'context': dict(context), 'archive_sha256': archive_sha256,
               'issuance_commitment': 'v3:' + commitment[3:]}
    if claim_ack is not None:
        evidence.require(isinstance(claim_ack,dict))
        commitment, _ = _claim_fields(context,claim_ack,claim_ack.get('authority_fingerprint'),
                                       claim_ack.get('nonce'),version=5)
        payload.update(schema=2,issuance_commitment=commitment,claim_ack=dict(claim_ack))
    prefix = b'StreamRec retained evidence checkpoint v2\0' if claim_ack is not None else b'StreamRec retained evidence checkpoint v1\0'
    raw=prefix+json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('ascii')
    evidence.require(len(raw)<=HEADER_LIMIT)
    return raw


def parse_checkpoint(statement):
    """Strict bounded decoding; the authority must verify its issued tuple."""
    evidence.require(type(statement) is bytes and 0<len(statement)<=HEADER_LIMIT)
    prefix,sep,body=statement.partition(b'\0')
    evidence.require(sep==b'\0' and prefix in (b'StreamRec retained evidence checkpoint v1',
                                                  b'StreamRec retained evidence checkpoint v2'))
    bound=prefix.endswith(b'v2')
    value=evidence.strict_json(body)
    fields={'schema','context','archive_sha256','issuance_commitment'}
    evidence.require(isinstance(value,dict) and set(value)==fields|({'claim_ack'} if bound else set())
                     and type(value['schema']) is int and value['schema']==(2 if bound else 1))
    evidence.require(checkpoint_bytes(value['context'],value['archive_sha256'],
                     claim_ack=value.get('claim_ack'))==statement)
    return value


def checkpoint_ack_message(statement, nonce, *, purpose):
    """Domain-separate completion from historical lookup and bind a fresh nonce."""
    parse_checkpoint(statement)
    evidence.require(type(nonce) is str and evidence.SHA.fullmatch(nonce) is not None
                     and purpose in ('retain', 'lookup'))
    return (b'StreamRec evidence checkpoint acknowledgement v1\0' +
            purpose.encode('ascii') + b'\0' + bytes.fromhex(nonce) +
            hashlib.sha256(statement).digest())


def verify_historical_ack(statement, acknowledgement, *, authority_key,
                          authority_fingerprint, expected_transport_fingerprint,
                          expected_nonce, expected_purpose, timeout=5):
    """Verify a separately retained acknowledgement under its original pin.

    Neither the signed nonce nor this offline check establishes current
    authority state. Fresh review must use a fresh challenge/lookup.
    """
    parsed = parse_checkpoint(statement)
    evidence.require(isinstance(acknowledgement,dict) and set(acknowledgement)==
                     {'authority_fingerprint','nonce','purpose','signature'})
    evidence.require(acknowledgement['authority_fingerprint']==authority_fingerprint
                     and acknowledgement['nonce']==expected_nonce
                     and acknowledgement['purpose']==expected_purpose
                     and type(acknowledgement['signature']) is str
                     and len(acknowledgement['signature'])==128
                     and all(c in '0123456789abcdef' for c in acknowledgement['signature']))
    evidence.require(isinstance(authority_fingerprint,str) and evidence.SHA.fullmatch(authority_fingerprint) is not None
                     and isinstance(expected_transport_fingerprint,str)
                     and evidence.SHA.fullmatch(expected_transport_fingerprint) is not None
                     and len({authority_fingerprint,expected_transport_fingerprint,
                              parsed['context']['manifest_fingerprint'],parsed['context']['observation_fingerprint']})==4)
    if parsed['schema']==2:
        evidence.require(parsed['claim_ack']['authority_fingerprint']!=expected_transport_fingerprint)
    key=evidence.verified_key(Path(authority_key),authority_fingerprint)
    evidence.verify_signature(key,bytes.fromhex(acknowledgement['signature']),
                              checkpoint_ack_message(statement,expected_nonce,purpose=expected_purpose),
                              timeout=timeout)
    return {'comparison':'historical_checkpoint_signature_verified','freshness':'not_established',
            'cloud_durability':'unknown','deletion_authorized':False}


def confirm_checkpoint(path, context, archive_sha256, adapter, remaining, *,
                       authority_key=None, authority_fingerprint=None, purpose='lookup', expected_identity=None, bound_claim=None):
    """Check exact bytes around a bounded, independently trusted callback.

    Optional separately pinned Ed25519 authority must sign a fresh nonce;
    a previously captured acknowledgement is not a live lookup response.
    """
    evidence.require(callable(adapter) and purpose in ('retain','lookup')
                     and (authority_key is None) == (authority_fingerprint is None))
    evidence.require(bound_claim is None or (authority_key is not None and isinstance(bound_claim,dict)
                     and set(bound_claim)=={'acknowledgement','authority_key','authority_fingerprint','expected_nonce'}))
    if bound_claim is not None:
        evidence.require(isinstance(bound_claim['acknowledgement'],dict))
        bound_claim={**bound_claim,'acknowledgement':dict(bound_claim['acknowledgement'])}
    statement = checkpoint_bytes(context, archive_sha256, claim_ack=None if bound_claim is None else bound_claim['acknowledgement'])
    remaining()
    path=Path(path).absolute()
    with directory(path.parent) as (fd,current):
        raw, before = read_pinned(fd,path.name)
        evidence.require(expected_identity is None or archive_identity(fd,before)==expected_identity)
        evidence.require(hmac.compare_digest(digest(raw), archive_sha256))
        retained_context, parts = decode(raw)
        evidence.require(retained_context == context)
        if authority_key is not None:
            key = evidence.verified_key(Path(authority_key), authority_fingerprint)
            # A collector/uploader key cannot be its own independent authority.
            evidence.require(authority_fingerprint not in
                             {digest(parts[name]) for name in ('manifest_key', 'observation_key', 'transport_key')})
        if bound_claim is not None:
            verify_historical_claim(retained_context, expected_transport_fingerprint=digest(parts['transport_key']),
                                    timeout=remaining(), **bound_claim)
        del raw, parts
        ack = None
        if authority_key is None:
            evidence.require(adapter(statement, timeout=remaining()) is True)
        else:
            nonce = secrets.token_hex(32)
            signature = adapter(statement, nonce=nonce, purpose=purpose, timeout=remaining())
            evidence.require(type(signature) is bytes and len(signature) == 64)
            evidence.verify_signature(key, signature, checkpoint_ack_message(statement, nonce, purpose=purpose),
                                      timeout=remaining())
            ack = dict(authority_fingerprint=authority_fingerprint, nonce=nonce,
                       purpose=purpose, signature=signature.hex())
        remaining()
        # Replacing the archive with identical bytes or replacing its directory
        # during acknowledgement is not continuity of this publication.
        retained, after = read_pinned(fd,path.name)
        stamp=lambda st:(identity(st),st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        evidence.require(stamp(before)==stamp(after)
                         and hmac.compare_digest(digest(retained),archive_sha256))
        remaining()
        current()
        final=os.stat(path.name,dir_fd=fd,follow_symlinks=False)
        private_file(final)
        evidence.require(stamp(after)==stamp(final))
        evidence.require(retained_context==context)
        return ack


def _claim_fields(context, acknowledgement, authority_fingerprint, expected_nonce, *, version):
    validate_context(context)
    evidence.require(version in (4,5) and all(isinstance(pin,str) and evidence.SHA.fullmatch(pin) is not None
                         for pin in (authority_fingerprint,expected_nonce))
                     and len({authority_fingerprint,context['manifest_fingerprint'],context['observation_fingerprint']})==3)
    commitment=f'v{version}:'+evidence.scoped_receipt_commitment(context['receipt_sha256'],context['scope_sha256'])[3:]+':'+authority_fingerprint
    expected={k:context[k] for k in ('challenge','manifest_fingerprint','observation_fingerprint','issued','expires')}
    expected.update(commitment=commitment,authority_fingerprint=authority_fingerprint,nonce=expected_nonce)
    evidence.require(isinstance(acknowledgement,dict) and set(acknowledgement)==set(expected)|{'signature'}
                     and all(type(acknowledgement[k]) is type(v) and acknowledgement[k]==v for k,v in expected.items()))
    signature=acknowledgement['signature']
    evidence.require(type(signature) is str and len(signature)==128
                     and all(c in '0123456789abcdef' for c in signature))
    return commitment,bytes.fromhex(signature)


def verify_historical_claim(context, acknowledgement, *, authority_key, authority_fingerprint,
                            expected_nonce, expected_transport_fingerprint, timeout=5):
    """Verify the original signed issuance/claim, not fresh authority state."""
    from scripts.upload_evidence_session import final_claim_message
    evidence.require(isinstance(acknowledgement,dict) and isinstance(acknowledgement.get('commitment'),str))
    version=5 if acknowledgement['commitment'].startswith('v5:') else 4
    commitment,signature=_claim_fields(context,acknowledgement,authority_fingerprint,expected_nonce,version=version)
    evidence.require(isinstance(expected_transport_fingerprint,str) and evidence.SHA.fullmatch(expected_transport_fingerprint) is not None
                     and expected_transport_fingerprint not in (authority_fingerprint,context['manifest_fingerprint'],context['observation_fingerprint']))
    key=evidence.verified_key(Path(authority_key),authority_fingerprint)
    evidence.verify_signature(key,signature,
        final_claim_message(context['challenge'],commitment,context['manifest_fingerprint'],
                            context['observation_fingerprint'],context['issued'],context['expires'],expected_nonce),
        timeout=timeout)
    return {'comparison':'historical_signed_claim_verified','freshness':'not_established',
            'cloud_durability':'unknown','deletion_authorized':False}


def review(path, *, expected_sha256, expected_context, timeout=300, check_final=None,
           authority_key=None, authority_fingerprint=None, claim_ack=None,
           claim_authority_key=None, claim_authority_fingerprint=None, expected_claim_nonce=None):
    """Recheck historical signed statements against independently retained pins.

    This does not consume a challenge again or establish present-day freshness.
    The optional trusted lookup checks the independent completion commitment;
    without it authority acceptance is not established. Neither mode authorizes
    mutation/deletion.
    """
    evidence.require(type(timeout) is int and 1 <= timeout <= 3600)
    evidence.require((authority_key is None) == (authority_fingerprint is None)
                     and (authority_key is None or callable(check_final)))
    claim_requested=any(v is not None for v in (claim_ack,claim_authority_key,claim_authority_fingerprint,expected_claim_nonce))
    evidence.require(not claim_requested or all(v is not None for v in
        (claim_ack,claim_authority_key,claim_authority_fingerprint,expected_claim_nonce)))
    deadline = time.monotonic() + timeout
    def remaining():
        left = deadline - time.monotonic()
        evidence.require(left > 0)
        return min(5, left)
    validate_context(expected_context)
    evidence.require(isinstance(expected_sha256, str) and evidence.SHA.fullmatch(expected_sha256) is not None)
    raw, opened_identity = read_archive(path,with_identity=True)
    evidence.require(hmac.compare_digest(digest(raw), expected_sha256))
    context, parts = decode(raw)
    evidence.require(context == expected_context)
    evidence.require(digest(parts['receipt']) == context['receipt_sha256']
                     and digest(parts['scope']) == context['scope_sha256'])
    scope = evidence.strict_json(parts['scope'])
    evidence.require(isinstance(scope, dict) and scope.get('schema') == 4)
    if claim_requested:
        evidence.validate_scope(scope,context['receipt_sha256'])
        verify_historical_claim(context,claim_ack,authority_key=claim_authority_key,
            authority_fingerprint=claim_authority_fingerprint,expected_nonce=expected_claim_nonce,
            expected_transport_fingerprint=scope['transport_key_sha256'],timeout=remaining())
    bound_claim=None
    if claim_requested and claim_ack['commitment'].startswith('v5:'):
        evidence.require(callable(check_final) and authority_key is not None)
        bound_claim=dict(acknowledgement=dict(claim_ack),authority_key=claim_authority_key,
                         authority_fingerprint=claim_authority_fingerprint,expected_nonce=expected_claim_nonce)
    with materialize(parts, remaining) as paths:
        result = evidence.compare_authenticated(paths['receipt'], paths['manifest'], paths['observation'],
            challenge=context['challenge'], manifest_key=paths['manifest_key'],
            manifest_fingerprint=context['manifest_fingerprint'], manifest_signature=paths['manifest_signature'],
            observation_key=paths['observation_key'], observation_fingerprint=context['observation_fingerprint'],
            observation_signature=paths['observation_signature'], scope=scope, scope_digest=context['scope_sha256'],
            expected_receipt_digest=context['receipt_sha256'], now=context['verified_at'],
            not_before=context['issued'], max_age=context['expires']-context['issued'], remaining=remaining,
            transcript_path=paths['transcript'], transport_key=paths['transport_key'])
    remaining()
    reviewed = {**result, 'comparison': 'historical_signed_statements_verified',
                'freshness': 'not_established', 'archive_sha256': expected_sha256}
    if claim_requested:
        reviewed['claim_checkpoint']='historical_signed_claim_verified'
    if check_final is not None:
        ack = confirm_checkpoint(path, context, expected_sha256, check_final, remaining,
                                 authority_key=authority_key, authority_fingerprint=authority_fingerprint,
                                 expected_identity=opened_identity,bound_claim=bound_claim)
        reviewed['archive_checkpoint'] = 'adapter_confirmed' if ack is None else 'signed_lookup_verified'
        if ack is not None:
            reviewed['checkpoint_ack'] = ack
        if bound_claim is not None:
            reviewed['completion_statement_schema']=2
    require_archive_identity(path,opened_identity)
    remaining()
    return reviewed


def review_checkpoint(path, statement, *, expected_schema, check_final, authority_key, authority_fingerprint,
                      claim_authority_key=None, claim_authority_fingerprint=None, expected_claim_nonce=None,
                      timeout=300):
    """Recover from independently retained exact checkpoint bytes and policy.

    The caller must establish the required schema and trusted pins independently.
    A fresh signed lookup of these exact bytes is mandatory. This API neither
    establishes current provider durability nor grants deletion authority.
    """
    parsed=parse_checkpoint(statement)
    evidence.require(type(expected_schema) is int and expected_schema in (1,2)
                     and parsed['schema']==expected_schema and callable(check_final)
                     and authority_key is not None and authority_fingerprint is not None)
    pins=(claim_authority_key,claim_authority_fingerprint,expected_claim_nonce)
    evidence.require(all(v is not None for v in pins) if expected_schema==2 else all(v is None for v in pins))
    def lookup(exact, *, nonce, purpose, timeout):
        evidence.require(hmac.compare_digest(exact,statement) and purpose=='lookup')
        return check_final(exact,nonce=nonce,purpose=purpose,timeout=timeout)
    result=review(path,expected_sha256=parsed['archive_sha256'],expected_context=parsed['context'],
                  timeout=timeout,check_final=lookup,authority_key=authority_key,authority_fingerprint=authority_fingerprint,
                  claim_ack=parsed.get('claim_ack'),claim_authority_key=claim_authority_key,
                  claim_authority_fingerprint=claim_authority_fingerprint,expected_claim_nonce=expected_claim_nonce)
    return {**result,'checkpoint_statement_sha256':digest(statement)}
