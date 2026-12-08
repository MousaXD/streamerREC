"""Offline comparison of an independently supplied encrypted upload manifest
and Drive v3 metadata observations. No network, credentials, media or deletion.

The digests must come from separately trusted channels. Matching input bytes
does NOT authenticate either producer, prove object-set completeness or prove
durability. The current plaintext mount cannot produce these inputs reliably.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import os
import stat
import subprocess
import tempfile
import time

MAX_BYTES = 2 * 1024 * 1024
MAX_OBJECTS = 1024
SHA = re.compile(r'[0-9a-f]{64}')
MD5 = re.compile(r'[0-9a-f]{32}')
ID = re.compile(r'[A-Za-z0-9_-]{1,256}')
FOLDER = 'application/vnd.google-apps.folder'


def require(condition):
    if not condition:
        # No private file names, IDs, hashes, paths or values in diagnostics.
        raise ValueError('Incomplete or mismatching evidence')


def read_bytes(path, limit):
    named = path.lstat()
    require(stat.S_ISREG(named.st_mode))
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                 getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit)
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        # A renamed parent can preserve the opened inode and its ctime
        # while substituting the public pathname. Sample both names.
        final=path.lstat()
        require(stat.S_ISREG(final.st_mode) and len(raw) == before.st_size
                and identity(named)==identity(before)==identity(after)==identity(final))
    return raw


def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result)
            result[key] = value
        return result

    def finite(value):
        number = float(value)
        require(math.isfinite(number))
        return number
    return json.loads(raw, object_pairs_hook=unique, parse_constant=finite, parse_float=finite)


def read(path):
    raw = read_bytes(path, MAX_BYTES)
    return strict_json(raw), hashlib.sha256(raw).hexdigest()


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def timestamp(value):
    return type(value) is int and 0 < value < 2**53


def validate_scope(scope, receipt_digest):
    """Verifier-owned context, not a claim obtained from either producer."""
    require(isinstance(scope, dict) and type(scope.get('schema')) is int and scope['schema'] in (1,2,3,4))
    fields = {
        'schema', 'provider', 'namespace_id', 'root_id', 'collector_principal',
        'mapping_profile_sha256', 'receipt_sha256', 'plaintext_sha256'}
    if scope['schema'] >= 2:
        fields |= {'object_set_sha256','collector_key_sha256'}
    if scope['schema']>=3:
        fields.add('mapping_sha256')
    if scope['schema']==4:
        fields.add('transport_key_sha256')
    require(set(scope)==fields)
    if scope['schema'] >= 2:
        require(all(isinstance(scope[k],str) and SHA.fullmatch(scope[k]) is not None
                    for k in ('object_set_sha256','collector_key_sha256')))
    if scope['schema']>=3:
        require(isinstance(scope['mapping_sha256'],str) and SHA.fullmatch(scope['mapping_sha256']) is not None)
    if scope['schema']==4:
        require(isinstance(scope['transport_key_sha256'],str)
                and SHA.fullmatch(scope['transport_key_sha256']) is not None
                and scope['transport_key_sha256']!=scope['collector_key_sha256'])
    require(scope['provider'] == 'google_drive_v3'
            and all(valid_id(scope[k]) for k in ('namespace_id','root_id','collector_principal'))
            and scope['receipt_sha256'] == receipt_digest
            and isinstance(scope['mapping_profile_sha256'], str)
            and SHA.fullmatch(scope['mapping_profile_sha256']) is not None)
    plain = scope['plaintext_sha256']
    require(isinstance(plain, dict) and set(plain) == {'media','metadata'}
            and all(isinstance(d, str) and SHA.fullmatch(d) is not None for d in plain.values()))


def scoped_receipt_commitment(receipt_digest, scope_digest):
    require(all(isinstance(d, str) and SHA.fullmatch(d) is not None for d in (receipt_digest,scope_digest)))
    # The v1 ledger treats this tagged commitment as an invalid receipt hash
    # and fails closed. No schema migration or silent fallback to v1.
    return 'v2:' + hashlib.sha256(b'StreamRec scoped evidence v2\0' + bytes.fromhex(receipt_digest)
                                  + bytes.fromhex(scope_digest)).hexdigest()


def mapping_commitment(mapping, ancillary):
    """Commit reviewed plaintext groups and ordered ciphertext object IDs."""
    require(isinstance(mapping,list) and len(mapping)==2
            and isinstance(ancillary,list) and len(ancillary)<=MAX_OBJECTS)
    roles=set()
    logical=set()
    used=set()
    for rows,field,seen in ((mapping,'role',roles),(ancillary,'logical_id',logical)):
        for row in rows:
            require(isinstance(row,dict) and set(row)=={field,'plaintext_sha256','plaintext_bytes','object_ids'})
            label=row[field]
            require(valid_id(label) and label not in seen)
            seen.add(label)
            require(isinstance(row['plaintext_sha256'],str) and SHA.fullmatch(row['plaintext_sha256']) is not None
                    and type(row['plaintext_bytes']) is int and 0<=row['plaintext_bytes']<2**63)
            ids=row['object_ids']
            require(isinstance(ids,list) and 0<len(ids)<=MAX_OBJECTS)
            for oid in ids:
                require(valid_id(oid) and oid not in used and len(used)<MAX_OBJECTS)
                used.add(oid)
    require(roles=={'media','metadata'})
    raw=json.dumps({'mapping':sorted(mapping,key=lambda r:r['role']),
                    'ancillary_mapping':sorted(ancillary,key=lambda r:r['logical_id'])},
                   ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False).encode('ascii')
    require(len(raw)<=MAX_BYTES)
    return hashlib.sha256(b'StreamRec scoped encryption mapping v1\0'+raw).hexdigest()


def validate_mapping(receipt, manifest, expected, scope, scope_digest):
    require(isinstance(scope_digest,str) and SHA.fullmatch(scope_digest) is not None)
    require(manifest.get('scope_sha256') == scope_digest
            and manifest.get('namespace_id') == scope['namespace_id'])
    require(manifest['root_id'] == scope['root_id']
            and manifest.get('mapping_profile_sha256') == scope['mapping_profile_sha256'])
    mapping = manifest.get('mapping')
    require(isinstance(mapping,list) and len(mapping) == 2)
    roles = {row['id']:row['role'] for row in manifest['objects']}
    used_roles = set()
    for row in mapping:
        require(isinstance(row,dict) and set(row) == {'role','plaintext_sha256','plaintext_bytes','object_ids'})
        role = row['role']
        require(isinstance(role,str) and role in ('media','metadata') and role not in used_roles)
        used_roles.add(role)
        require(row['plaintext_sha256'] == scope['plaintext_sha256'][role]
                and type(row['plaintext_bytes']) is int
                and row['plaintext_bytes'] == receipt['bytes' if role == 'media' else 'metadata_bytes'])
        ids = row['object_ids']
        require(isinstance(ids,list) and 0 < len(ids) <= MAX_OBJECTS and all(valid_id(i) for i in ids))
        require(len(set(ids)) == len(ids) and set(ids) == {i for i in expected if roles[i] == role})
    if scope['schema']>=3:
        ancillary=manifest.get('ancillary_mapping')
        require(hmac.compare_digest(scope['mapping_sha256'],mapping_commitment(mapping,ancillary)))
        require({oid for row in ancillary for oid in row['object_ids']}
                == {oid for oid,role in roles.items() if role=='ancillary'})


def validate_collection(manifest, observation, scope, scope_digest, *, not_before):
    require(timestamp(not_before) and observation.get('scope_sha256') == scope_digest
            and observation.get('namespace_id') == scope['namespace_id'])
    require(observation.get('collector_principal') == scope['collector_principal']
            and observation.get('collection_method') == 'drive_v3_files_get'
            and timestamp(observation.get('started_at'))
            and max(not_before,manifest['completed_at']) <= observation['started_at'] <= observation['observed_at'])
    if scope['schema']==4:
        require(isinstance(observation.get('transcript_sha256'),str)
                and SHA.fullmatch(observation['transcript_sha256']) is not None)
    # Every observation is explicitly tied to an exact requested provider ID
    # and its own collection time, not just a batch-completion timestamp.
    for row in observation['files']:
        require(row.get('requested_id') == row['id'] and type(row.get('http_status')) is int
                and row['http_status'] == 200 and timestamp(row.get('observed_at'))
                and observation['started_at'] <= row['observed_at'] <= observation['observed_at'])


def object_fields(row):
    require(isinstance(row, dict))
    require(valid_id(row.get('id')) and isinstance(row.get('name'), str)
            and 0 < len(row['name']) <= 1024 and row.get('trashed') is False)
    parents = row.get('parents')
    require(isinstance(parents, list) and len(parents) <= 1 and all(valid_id(p) for p in parents))
    mime = row.get('mimeType')
    require(isinstance(mime, str) and 0 < len(mime) <= 256)
    base = {k: row[k] for k in ('id', 'name', 'parents', 'mimeType', 'trashed')}
    if mime != FOLDER:
        require(not mime.startswith('application/vnd.google-apps.'))
        size = row.get('size')
        require(isinstance(size, str) and re.fullmatch(r'(0|[1-9][0-9]{0,19})', size) is not None
                and int(size) < 2**63 and valid_id(row.get('headRevisionId'))
                and isinstance(row.get('sha256Checksum'), str) and SHA.fullmatch(row['sha256Checksum']) is not None)
        base.update({k: row[k] for k in ('size', 'headRevisionId', 'sha256Checksum')})
    return base


def object_set_commitment(rows):
    """Bind the complete independently reviewed normalized object set and roles.

    This is an offline commitment, not a way to discover missing vault objects
    or to infer encryption correctness from a producer-supplied list.
    """
    require(isinstance(rows,list) and 0<len(rows)<=MAX_OBJECTS)
    objects={}
    for row in rows:
        entry=object_fields(row)
        role=row.get('role')
        require(role in ('media','metadata','ancillary','folder')
                and (role=='folder')==(entry['mimeType']==FOLDER)
                and entry['id'] not in objects)
        objects[entry['id']]={**entry,'role':role}
    raw=json.dumps([objects[i] for i in sorted(objects)],sort_keys=True,
                   ensure_ascii=True,separators=(',',':'),allow_nan=False).encode('ascii')
    require(len(raw)<=MAX_BYTES)
    return hashlib.sha256(b'StreamRec scoped object set v1\0'+raw).hexdigest()


def compare(receipt_path, manifest_path, observation_path, *, manifest_digest, observation_digest,
            now=None, max_age=300):
    require(isinstance(manifest_digest, str) and SHA.fullmatch(manifest_digest) is not None
            and isinstance(observation_digest, str) and SHA.fullmatch(observation_digest) is not None
            and type(max_age) is int and 1 <= max_age <= 3600)
    receipt, receipt_digest = read(receipt_path)
    manifest, actual_manifest_digest = read(manifest_path)
    observation, actual_observation_digest = read(observation_path)
    require(hmac.compare_digest(actual_manifest_digest, manifest_digest)
            and hmac.compare_digest(actual_observation_digest, observation_digest))
    return compare_values(receipt, receipt_digest, manifest, manifest_digest, observation,
                          now=now, max_age=max_age)


def ancestry_depths(expected, root):
    """Validate each parent edge once; iterative even at maximum depth."""
    require(root in expected and expected[root]['mimeType']==FOLDER
            and not any(parent in expected for parent in expected[root]['parents']))
    depths={root:0}
    for object_id in expected:
        trail=[]
        visiting=set()
        while object_id not in depths:
            require(object_id not in visiting)
            visiting.add(object_id)
            trail.append(object_id)
            parents=expected[object_id]['parents']
            require(len(parents)==1 and parents[0] in expected
                    and expected[parents[0]]['mimeType']==FOLDER)
            object_id=parents[0]
        depth=depths[object_id]
        for child in reversed(trail):
            depth+=1
            depths[child]=depth
    return depths


def validate_manifest(receipt, receipt_digest, manifest, *, scope=None, scope_digest=None):
    require(isinstance(receipt, dict))
    for name, digest, size in (('media', 'md5', 'bytes'), ('metadata', 'metadata_md5', 'metadata_bytes')):
        require(isinstance(receipt.get(name), str) and 0 < len(receipt[name]) <= 1024
                and isinstance(receipt.get(digest), str) and MD5.fullmatch(receipt[digest]) is not None
                and type(receipt.get(size)) is int and 0 < receipt[size] < 2**63)
    schema = 2 if scope is not None else 1
    require(isinstance(manifest, dict) and type(manifest.get('schema')) is int and manifest['schema'] == schema
            and manifest.get('receipt_sha256') == receipt_digest and manifest.get('complete_object_set') is True
            and valid_id(manifest.get('root_id')) and timestamp(manifest.get('completed_at')))
    expected, roles = {}, set()
    rows = manifest.get('objects')
    require(isinstance(rows,list) and 0 < len(rows) <= MAX_OBJECTS)
    for row in rows:
        entry=object_fields(row)
        require(entry['id'] not in expected)
        expected[entry['id']]=entry
        role=row.get('role')
        require(role in ('media','metadata','ancillary','folder'))
        require((role=='folder') == (entry['mimeType']==FOLDER))
        roles.add(role)
    require({'media','metadata','folder'} <= roles)
    root = manifest['root_id']
    # Every declared object must have a complete, acyclic folder chain to
    # the manifest root; never infer missing folders from a name match.
    ancestry_depths(expected,root)
    if scope is not None:
        validate_scope(scope,receipt_digest)
        validate_mapping(receipt,manifest,expected,scope,scope_digest)
        if scope['schema']>=2:
            require(hmac.compare_digest(scope['object_set_sha256'],object_set_commitment(rows)))
    return expected


def compare_values(receipt, receipt_digest, manifest, manifest_digest, observation, *, now, max_age,
                   scope=None, scope_digest=None, not_before=None):
    expected = validate_manifest(receipt,receipt_digest,manifest,scope=scope,scope_digest=scope_digest)
    schema = 2 if scope is not None else 1
    require(isinstance(observation,dict) and type(observation.get('schema')) is int and observation['schema']==schema
            and observation.get('manifest_sha256')==manifest_digest and timestamp(observation.get('observed_at')))
    current=int(time.time()) if now is None else now
    require(timestamp(current) and manifest['completed_at'] <= observation['observed_at'] <= current
            and current-observation['observed_at']<=max_age)
    rows=observation.get('files'); observed={}
    require(isinstance(rows,list) and 0<len(rows)<=MAX_OBJECTS)
    for row in rows:
        entry=object_fields(row)
        require(entry['id'] not in observed)
        observed[entry['id']]=entry
    require(expected==observed)
    if scope is not None:
        validate_collection(manifest,observation,scope,scope_digest,not_before=not_before)
    return {'comparison': 'matched_supplied_evidence', 'objects': len(expected),
            'cloud_durability': 'unknown', 'deletion_authorized': False}


# RFC 8410 Ed25519 SubjectPublicKeyInfo: exact DER header and 32-byte key.
ED25519_SPKI_PREFIX = bytes.fromhex('302a300506032b6570032100')


def signature_message(role, challenge, digest):
    require(role in ('manifest', 'observation') and isinstance(challenge, str)
            and SHA.fullmatch(challenge) is not None and isinstance(digest, str)
            and SHA.fullmatch(digest) is not None)
    return (b'StreamRec encrypted upload evidence v1\0' + role.encode('ascii') + b'\0'
            + bytes.fromhex(challenge) + bytes.fromhex(digest))


def verified_key(path, fingerprint):
    require(isinstance(fingerprint, str) and SHA.fullmatch(fingerprint) is not None)
    key = read_bytes(path, 44)
    require(len(key) == 44 and key.startswith(ED25519_SPKI_PREFIX)
            and hmac.compare_digest(hashlib.sha256(key).hexdigest(), fingerprint))
    return key


def verify_signature(key, signature, message, *, timeout=5):
    require(len(signature) == 64 and type(timeout) in (int,float) and 0<timeout<=5)
    deadline=time.monotonic()+timeout
    # Use an existing trusted OpenSSL 3 CLI, not custom cryptography. Private
    # scratch contains only public keys, detached signatures and short messages.
    with tempfile.TemporaryDirectory(prefix='streamrec-evidence-') as folder:
        root = Path(folder)
        (root / 'key.der').write_bytes(key)
        (root / 'signature').write_bytes(signature)
        (root / 'message').write_bytes(message)
        left=deadline-time.monotonic()
        require(0<left<=timeout)
        result = subprocess.run(['openssl', 'pkeyutl', '-verify', '-pubin', '-keyform', 'DER',
                                 '-inkey', str(root / 'key.der'), '-rawin', '-in', str(root / 'message'),
                                 '-sigfile', str(root / 'signature')],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=left, check=False)
        require(result.returncode == 0 and time.monotonic()<deadline)


def compare_authenticated(receipt_path, manifest_path, observation_path, *, challenge,
                          manifest_key, manifest_fingerprint, manifest_signature,
                          observation_key, observation_fingerprint, observation_signature,
                          now=None, max_age=300, expected_receipt_digest=None, not_before=None,
                          scope=None, scope_digest=None, remaining=None,
                          transcript_path=None, transport_key=None):
    """Verify two independently pinned producer keys and verifier challenge.

    A successful comparison authenticates the supplied statements under those
    keys, not their truth or the provider's current durable state. The caller
    owns challenge freshness/one-time consumption and producer key custody.
    """
    require(type(max_age) is int and 1 <= max_age <= 3600)
    deadline=time.monotonic()+max_age
    def budget():
        left=deadline-time.monotonic()
        require(left>0)
        result=min(5,left) if remaining is None else min(5,left,remaining())
        require(result>0)
        return result
    budget()
    receipt, receipt_digest = read(receipt_path)
    if expected_receipt_digest is not None:
        require(isinstance(expected_receipt_digest, str) and SHA.fullmatch(expected_receipt_digest) is not None
                and hmac.compare_digest(receipt_digest, expected_receipt_digest))
    manifest, manifest_digest = read(manifest_path)
    observation, observation_digest = read(observation_path)
    first = verified_key(manifest_key, manifest_fingerprint)
    second = verified_key(observation_key, observation_fingerprint)
    require(first != second)
    if scope is not None:
        validate_scope(scope,receipt_digest)
        if scope['schema']>=2:
            require(hmac.compare_digest(scope['collector_key_sha256'],observation_fingerprint))
    transcript_required=scope is not None and scope['schema']==4
    require((transcript_path is not None and transport_key is not None) if transcript_required
            else (transcript_path is None and transport_key is None))
    verify_signature(first, read_bytes(manifest_signature, 64),
                     signature_message('manifest', challenge, manifest_digest), timeout=budget())
    verify_signature(second, read_bytes(observation_signature, 64),
                     signature_message('observation', challenge, observation_digest), timeout=budget())
    budget()
    result = compare_values(receipt, receipt_digest, manifest, manifest_digest, observation,
                            now=now, max_age=max_age, scope=scope, scope_digest=scope_digest, not_before=not_before)
    if transcript_required:
        from scripts import collector_transcript
        pin=scope['transport_key_sha256']
        require(pin not in (manifest_fingerprint,observation_fingerprint))
        third=verified_key(transport_key,pin)
        require(third not in (first,second))
        raw=read_bytes(transcript_path,collector_transcript.MAX_BYTES)
        require(hmac.compare_digest(hashlib.sha256(raw).hexdigest(),observation['transcript_sha256']))
        expected=validate_manifest(receipt,receipt_digest,manifest,scope=scope,scope_digest=scope_digest)
        collector_transcript.verify(raw,key=third,challenge=challenge,scope=scope,scope_digest=scope_digest,
                                    expected=expected,remaining=budget)
    if not_before is not None:
        require(timestamp(not_before) and observation['observed_at'] >= not_before)
    result['comparison'] = ('matched_scoped_transcript_authenticated_statements' if transcript_required
                            else 'matched_scoped_authenticated_statements' if scope is not None
                            else 'matched_authenticated_statements')
    budget()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--observation', type=Path, required=True)
    parser.add_argument('--manifest-digest')
    parser.add_argument('--observation-digest')
    parser.add_argument('--challenge')
    for role in ('manifest', 'observation'):
        parser.add_argument('--' + role + '-key', type=Path)
        parser.add_argument('--' + role + '-fingerprint')
        parser.add_argument('--' + role + '-signature', type=Path)
    parser.add_argument('--max-age', type=int, default=300)
    args = parser.parse_args()
    try:
        signed = ('challenge', 'manifest_key', 'manifest_fingerprint', 'manifest_signature',
                  'observation_key', 'observation_fingerprint', 'observation_signature')
        if any(getattr(args, name) is not None for name in signed):
            require(all(getattr(args, name) is not None for name in signed)
                    and args.manifest_digest is None and args.observation_digest is None)
            result = compare_authenticated(args.receipt, args.manifest, args.observation,
                                           **{name: getattr(args, name) for name in signed}, max_age=args.max_age)
        else:
            result = compare(args.receipt, args.manifest, args.observation,
                             manifest_digest=args.manifest_digest, observation_digest=args.observation_digest,
                             max_age=args.max_age)
    except (ValueError, OSError, TypeError, RecursionError, subprocess.SubprocessError):
        print(json.dumps({'comparison': 'unknown', 'cloud_durability': 'unknown', 'deletion_authorized': False}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
