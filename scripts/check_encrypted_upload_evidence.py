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
from pathlib import Path
import re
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


def read(path):
    require(not path.is_symlink() and path.is_file())
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    require(0 < len(raw) <= MAX_BYTES)

    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result)
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique), hashlib.sha256(raw).hexdigest()


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def timestamp(value):
    return type(value) is int and 0 < value < 2**53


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
    require(isinstance(receipt, dict))
    for name, digest, size in (('media', 'md5', 'bytes'), ('metadata', 'metadata_md5', 'metadata_bytes')):
        require(isinstance(receipt.get(name), str) and 0 < len(receipt[name]) <= 1024
                and isinstance(receipt.get(digest), str) and MD5.fullmatch(receipt[digest]) is not None
                and type(receipt.get(size)) is int and 0 < receipt[size] < 2**63)
    require(isinstance(manifest, dict) and type(manifest.get('schema')) is int and manifest['schema'] == 1
            and manifest.get('receipt_sha256') == receipt_digest and manifest.get('complete_object_set') is True
            and valid_id(manifest.get('root_id')) and timestamp(manifest.get('completed_at')))
    require(isinstance(observation, dict) and type(observation.get('schema')) is int and observation['schema'] == 1
            and observation.get('manifest_sha256') == manifest_digest and timestamp(observation.get('observed_at')))
    current = int(time.time()) if now is None else now
    require(timestamp(current) and manifest['completed_at'] <= observation['observed_at'] <= current
            and current - observation['observed_at'] <= max_age)
    expected, observed, roles = {}, {}, set()
    for bundle, key, target in ((manifest, 'objects', expected), (observation, 'files', observed)):
        rows = bundle.get(key)
        require(isinstance(rows, list) and 0 < len(rows) <= MAX_OBJECTS)
        for row in rows:
            entry = object_fields(row)
            require(entry['id'] not in target)
            target[entry['id']] = entry
            if key == 'objects':
                role = row.get('role')
                require(role in ('media', 'metadata', 'ancillary', 'folder'))
                require((role == 'folder') == (entry['mimeType'] == FOLDER))
                roles.add(role)
    require({'media', 'metadata', 'folder'} <= roles and expected == observed)
    root = manifest['root_id']
    require(root in expected and expected[root]['mimeType'] == FOLDER)
    require(not any(parent in expected for parent in expected[root]['parents']))
    # Every declared object must have a complete, acyclic folder chain to
    # the manifest root; never infer missing folders from a name match.
    for object_id in expected:
        visited = set()
        while object_id != root:
            require(object_id not in visited)
            visited.add(object_id)
            parents = expected[object_id]['parents']
            require(len(parents) == 1 and parents[0] in expected
                    and expected[parents[0]]['mimeType'] == FOLDER)
            object_id = parents[0]
    return {'comparison': 'matched_supplied_evidence', 'objects': len(expected),
            'cloud_durability': 'unknown', 'deletion_authorized': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--observation', type=Path, required=True)
    parser.add_argument('--manifest-digest', required=True)
    parser.add_argument('--observation-digest', required=True)
    parser.add_argument('--max-age', type=int, default=300)
    args = parser.parse_args()
    try:
        result = compare(args.receipt, args.manifest, args.observation,
                         manifest_digest=args.manifest_digest, observation_digest=args.observation_digest,
                         max_age=args.max_age)
    except (ValueError, OSError, TypeError, RecursionError):
        print(json.dumps({'comparison': 'unknown', 'cloud_durability': 'unknown', 'deletion_authorized': False}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
