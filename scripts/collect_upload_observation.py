"""Offline-testable metadata collector boundary; deliberately no network client.

The separately approved adapter must authenticate the actual provider principal
and namespace, enforce metadata-only calls and timeouts, and reject redirects.
No adapter, credentials, endpoint, key custody or signing service is bundled.
"""
from __future__ import annotations

import hmac
import json
import time

from scripts import check_encrypted_upload_evidence as evidence

FIELDS = ('id','name','parents','mimeType','trashed','size','headRevisionId','sha256Checksum')


def collect(receipt_path, manifest_path, scope_path, *, challenge, scope_digest,
            manifest_key, manifest_fingerprint, manifest_signature, issued, expires,
            adapter, clock=time.time, monotonic=time.monotonic):
    """Return an unsigned schema-2 observation only after all checks pass.

    Challenge, scope digest, pins and window must arrive via a trusted verifier
    channel. Adapter results are assertions of that trusted adapter, not
    independent provider signatures. It must actually enforce supplied timeout.
    """
    current=int(clock())
    evidence.require(evidence.timestamp(issued) and evidence.timestamp(expires)
                     and issued <= current <= expires and 1 <= expires-issued <= 3600)
    deadline=monotonic()+max(0,expires-current)
    receipt,receipt_digest=evidence.read(receipt_path)
    scope,actual_scope=evidence.read(scope_path)
    evidence.require(isinstance(scope_digest,str) and evidence.SHA.fullmatch(scope_digest) is not None
                     and hmac.compare_digest(scope_digest,actual_scope))
    evidence.validate_scope(scope,receipt_digest)
    manifest,digest=evidence.read(manifest_path)
    key=evidence.verified_key(manifest_key,manifest_fingerprint)
    evidence.verify_signature(key,evidence.read_bytes(manifest_signature,64),
                              evidence.signature_message('manifest',challenge,digest))
    expected=evidence.validate_manifest(receipt,receipt_digest,manifest,scope=scope,scope_digest=scope_digest)
    # No adapter invocation before uploader authentication, scope and complete
    # declared ancestry validation. Parent-first reads stop on foreign roots.
    identity={k:scope[k] for k in ('provider','namespace_id','collector_principal')}
    last=current
    def check_time():
        nonlocal last
        current=int(clock()); remaining=deadline-monotonic()
        evidence.require(last <= current <= expires and remaining > 0)
        last=current
        return current,min(5,remaining)
    def checked_call(call, *args, **kwargs):
        _,timeout=check_time()
        end=monotonic()+timeout
        response=call(*args,timeout=timeout,**kwargs)
        evidence.require(monotonic() <= end)
        observed_at,_=check_time()
        return response,observed_at
    started,_=check_time()
    evidence.require(started >= manifest['completed_at'])
    actual,_=checked_call(adapter.identity)
    evidence.require(actual==identity)
    root=manifest['root_id']
    def depth(object_id):
        count=0
        while object_id!=root:
            object_id=expected[object_id]['parents'][0];count+=1
        return count
    files=[]
    for object_id in sorted(expected,key=lambda i:(depth(i),i)):
        response,observed_at=checked_call(adapter.metadata,object_id,fields=FIELDS)
        evidence.require(isinstance(response,dict) and response.get('identity')==identity
                         and response.get('requested_id')==object_id and response.get('redirected') is False
                         and type(response.get('http_status')) is int and response['http_status']==200)
        entry=evidence.object_fields(response.get('file'))
        evidence.require(entry==expected[object_id])
        files.append(dict(entry,requested_id=object_id,http_status=200,observed_at=observed_at))
    actual,completed=checked_call(adapter.identity)
    evidence.require(actual==identity)
    observation={'schema':2,'scope_sha256':scope_digest,'manifest_sha256':digest,
                 'namespace_id':scope['namespace_id'],'collector_principal':scope['collector_principal'],
                 'collection_method':'drive_v3_files_get','started_at':started,'observed_at':completed,'files':files}
    evidence.compare_values(receipt,receipt_digest,manifest,digest,observation,now=completed,
                            max_age=expires-issued,scope=scope,scope_digest=scope_digest,not_before=issued)
    evidence.require(len(json.dumps(observation,ensure_ascii=True,separators=(',',':')).encode('ascii'))<=evidence.MAX_BYTES)
    return observation
