"""Offline-testable metadata collector boundary; deliberately no network client.

The separately approved adapter must authenticate the actual provider principal
and namespace, enforce metadata-only calls and timeouts, and reject redirects.
No adapter, credentials, endpoint, key custody or signing service is bundled.
"""
from __future__ import annotations

import hmac
import hashlib
import json
import os
import secrets
import socket
import stat
import struct
import threading
import time

from scripts import check_encrypted_upload_evidence as evidence

FIELDS = ('id','name','parents','mimeType','trashed','size','headRevisionId','sha256Checksum')
MAX_SIGNED_REPLY = 64 * 1024


class UnixCollectorExchange:
    """Explicit local IPC to a separately managed collector, never a provider.

    One bounded length-framed exchange per connection. The peer UID is a
    supplementary local check, not a replacement for pinned signatures.
    No default path, credential, key or collector process is created.
    """
    def __init__(self, path, *, expected_uid):
        evidence.require(hasattr(socket, 'SO_PEERCRED') and type(expected_uid) is int and expected_uid >= 0)
        self.path = os.fspath(path)
        evidence.require(os.path.isabs(self.path))
        self.expected_uid = expected_uid

    def __call__(self, request, *, timeout):
        evidence.require(isinstance(request, bytes) and 0 < len(request) <= 4096
                         and type(timeout) in (int, float) and 0 < timeout <= 5)
        deadline = time.monotonic() + timeout
        before = os.lstat(self.path)
        evidence.require(stat.S_ISSOCK(before.st_mode) and before.st_uid == self.expected_uid)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            def remaining():
                seconds = deadline - time.monotonic()
                evidence.require(seconds > 0)
                client.settimeout(seconds)
            def read_exact(size):
                data = bytearray()
                while len(data) < size:
                    remaining()
                    block = client.recv(size - len(data))
                    evidence.require(bool(block))
                    data.extend(block)
                return bytes(data)
            remaining(); client.connect(self.path)
            _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
            evidence.require(uid == self.expected_uid)
            after = os.lstat(self.path)
            evidence.require((after.st_dev, after.st_ino, after.st_uid) == (before.st_dev, before.st_ino, before.st_uid))
            remaining(); client.sendall(struct.pack('!I', len(request)) + request)
            size = struct.unpack('!I', read_exact(4))[0]
            evidence.require(64 < size <= 64 + MAX_SIGNED_REPLY)
            result = read_exact(size)
            remaining()
            return result


def response_message(request, response):
    """Independent response signature binds the exact request and response bytes."""
    evidence.require(isinstance(request,bytes) and 0<len(request)<=4096
                     and isinstance(response,bytes) and 0<len(response)<=MAX_SIGNED_REPLY)
    return (b'StreamRec independent collector response v1\0'+hashlib.sha256(request).digest()
            +hashlib.sha256(response).digest())


class AuthenticatedCollectorAdapter:
    """Verify a separately pinned collector's per-call statements.

    The exchange transports bytes; it receives no private key, credentials or
    endpoint. It must enforce its timeout. The remote producer must enforce
    its own verifier-authorized scope and actual provider authentication.
    """
    def __init__(self, *, exchange, challenge, scope_digest, key, fingerprint, monotonic=time.monotonic):
        evidence.require(all(isinstance(v,str) and evidence.SHA.fullmatch(v) for v in (challenge,scope_digest)))
        self.key=evidence.verified_key(key,fingerprint)
        self.exchange=exchange
        self.challenge=challenge
        self.scope_digest=scope_digest
        self.monotonic=monotonic

    def _call(self, method, *, timeout, **args):
        evidence.require(type(timeout) in (int,float) and 0<timeout<=5)
        deadline=self.monotonic()+timeout
        request=json.dumps({'schema':1,'challenge':self.challenge,'scope_sha256':self.scope_digest,
                            'nonce':secrets.token_hex(32),'method':method,**args},
                           sort_keys=True,separators=(',',':')).encode('ascii')
        evidence.require(len(request)<=4096)
        remaining=deadline-self.monotonic()
        evidence.require(0<remaining<=timeout)
        reply=self.exchange(request,timeout=remaining)
        evidence.require(isinstance(reply,bytes) and 64<len(reply)<=64+MAX_SIGNED_REPLY
                         and self.monotonic()<deadline)
        raw=reply[64:]
        remaining=deadline-self.monotonic()
        evidence.require(0<remaining<=timeout)
        evidence.verify_signature(self.key,reply[:64],response_message(request,raw),timeout=remaining)
        result=evidence.strict_json(raw)
        evidence.require(isinstance(result,dict) and self.monotonic()<deadline)
        return result

    def identity(self, *, timeout):
        return self._call('identity',timeout=timeout)

    def metadata(self, object_id, *, fields, timeout):
        evidence.require(evidence.valid_id(object_id) and fields==FIELDS)
        return self._call('metadata',timeout=timeout,object_id=object_id,fields=fields)


def collect_authenticated(receipt_path, manifest_path, scope_path, *, collector_key,
                          collector_fingerprint, exchange, **kwargs):
    """Use only authenticated per-call evidence; no implicit unsigned fallback."""
    return _collect_authenticated(receipt_path,manifest_path,scope_path,collector_key=collector_key,
                                  collector_fingerprint=collector_fingerprint,exchange=exchange,
                                  transcript=None,**kwargs)


def collect_authenticated_transcript(receipt_path,manifest_path,scope_path,*,transport_key,
                                     transport_fingerprint,exchange,**kwargs):
    """Scope 4: return observation and exact signed transcript bytes together."""
    from scripts.collector_transcript import Transcript
    transcript=Transcript()
    return _collect_authenticated(receipt_path,manifest_path,scope_path,collector_key=transport_key,
                                  collector_fingerprint=transport_fingerprint,exchange=exchange,
                                  transcript=transcript,**kwargs)


def _collect_authenticated(receipt_path,manifest_path,scope_path,*,collector_key,
                           collector_fingerprint,exchange,transcript,**kwargs):
    evidence.require(collector_fingerprint!=kwargs.get('manifest_fingerprint') and 'adapter' not in kwargs
                     and 'recheck' not in kwargs and '_window' not in kwargs)
    clock=kwargs.get('clock',time.time)
    monotonic=kwargs.get('monotonic',time.monotonic)
    window=_collection_window(kwargs['issued'],kwargs['expires'],clock,monotonic)
    scope,actual_scope=evidence.read(scope_path)
    evidence.require(actual_scope==kwargs['scope_digest'] and isinstance(scope,dict))
    evidence.require((scope.get('schema')==4)==(transcript is not None))
    if scope.get('schema') in (2,3):
        evidence.require(scope.get('collector_key_sha256')==collector_fingerprint)
    if transcript is not None:
        evidence.require(scope.get('transport_key_sha256')==collector_fingerprint
                         and scope.get('collector_key_sha256')!=collector_fingerprint)
        original=exchange
        def exchange(request,*,timeout):
            reply=original(request,timeout=timeout)
            transcript.append(request,reply)
            return reply
    adapter=AuthenticatedCollectorAdapter(exchange=exchange,challenge=kwargs['challenge'],
        scope_digest=kwargs['scope_digest'],key=collector_key,fingerprint=collector_fingerprint,
        monotonic=monotonic)
    observation=_collect(receipt_path,manifest_path,scope_path,adapter=adapter,recheck=True,_window=window,
                         transcript=transcript,**kwargs)
    if transcript is None:
        return observation
    raw=transcript.bytes()
    _authorization_budget(window,kwargs['expires'],clock,monotonic)
    return observation,raw


def _collection_window(issued,expires,clock,monotonic):
    started=monotonic()
    wall_started=clock()
    evidence.require(evidence.timestamp(issued) and evidence.timestamp(expires)
                     and issued<=wall_started<expires and 1<=expires-issued<=3600)
    return wall_started,started


def _authorization_budget(window,expires,clock,monotonic):
    wall_started,started=window
    current=clock()
    elapsed=monotonic()-started
    left=expires-wall_started-elapsed
    evidence.require(wall_started<=current<expires and elapsed>=0 and left>0)
    return min(5,left,expires-current)


def _authorized_context(receipt_path, manifest_path, scope_path, *, challenge, scope_digest,
                        manifest_key, manifest_fingerprint, manifest_signature, remaining):
    remaining()
    evidence.require(isinstance(challenge,str) and evidence.SHA.fullmatch(challenge) is not None)
    receipt,receipt_digest=evidence.read(receipt_path)
    scope,actual_scope=evidence.read(scope_path)
    evidence.require(isinstance(scope_digest,str) and evidence.SHA.fullmatch(scope_digest) is not None
                     and hmac.compare_digest(scope_digest,actual_scope))
    evidence.validate_scope(scope,receipt_digest)
    if scope['schema']==4:
        evidence.require(manifest_fingerprint not in (scope['transport_key_sha256'],scope['collector_key_sha256']))
    manifest,digest=evidence.read(manifest_path)
    key=evidence.verified_key(manifest_key,manifest_fingerprint)
    evidence.verify_signature(key,evidence.read_bytes(manifest_signature,64),
                              evidence.signature_message('manifest',challenge,digest),timeout=remaining())
    expected=evidence.validate_manifest(receipt,receipt_digest,manifest,scope=scope,scope_digest=scope_digest)
    remaining()
    return receipt,receipt_digest,scope,manifest,digest,expected


def _parent_first(expected, root):
    depths=evidence.ancestry_depths(expected,root)
    return sorted(expected,key=lambda i:(depths[i],i))


def _checked_metadata(response, identity, object_id, expected):
    evidence.require(isinstance(response,dict) and response.get('identity')==identity
                     and response.get('requested_id')==object_id and response.get('redirected') is False
                     and type(response.get('http_status')) is int and response['http_status']==200)
    entry=evidence.object_fields(response.get('file'))
    evidence.require(entry==expected[object_id])
    return entry


def collector_claim_message(challenge, scope_digest, manifest_digest, issued, expires, nonce):
    """Signed admission is distinct from final verification and completion."""
    evidence.require(all(type(v) is str and evidence.SHA.fullmatch(v) is not None
                         for v in (challenge,scope_digest,manifest_digest,nonce))
                     and evidence.timestamp(issued) and evidence.timestamp(expires)
                     and 1<=expires-issued<=3600)
    return (b'StreamRec independent collector claim v1\0'
            +bytes.fromhex(challenge)+bytes.fromhex(scope_digest)+bytes.fromhex(manifest_digest)
            +struct.pack('!QQ',issued,expires)+bytes.fromhex(nonce))


class ScopedCollectorAuthority:
    """Server-side one-session authorization, with no built-in provider or key store.

    The operator supplies independently authenticated context, an adapter, an
    atomic durable challenge claim (outside a rollbackable local snapshot),
    and a separate signer. All callbacks must enforce their supplied timeout.
    A failed admitted request burns the session; no resume or unsigned fallback.
    """
    def __init__(self, receipt_path, manifest_path, scope_path, *, challenge, scope_digest,
                 manifest_key, manifest_fingerprint, manifest_signature, issued, expires,
                 adapter, claim_challenge, sign, clock=time.time, monotonic=time.monotonic,
                 require_signed_claim=False, claim_authority_key=None, claim_authority_fingerprint=None):
        window=_collection_window(issued,expires,clock,monotonic)
        wall_started,started=window
        self._deadline=started+(expires-wall_started)
        current=int(wall_started)
        _,_,scope,manifest,digest,expected=_authorized_context(receipt_path,manifest_path,scope_path,
            challenge=challenge,scope_digest=scope_digest,manifest_key=manifest_key,
            manifest_fingerprint=manifest_fingerprint,manifest_signature=manifest_signature,
            remaining=lambda:_authorization_budget(window,expires,clock,monotonic))
        evidence.require(manifest['completed_at'] <= current and callable(claim_challenge) and callable(sign))
        evidence.require(type(require_signed_claim) is bool
                         and (all(v is not None for v in (claim_authority_key,claim_authority_fingerprint))
                              if require_signed_claim else all(v is None for v in (claim_authority_key,claim_authority_fingerprint))))
        self._claim_key=None
        self._claim_pin=claim_authority_fingerprint
        self._claim_ack=None
        if require_signed_claim:
            evidence.require(scope['schema']==4 and claim_authority_fingerprint not in
                             (manifest_fingerprint,scope['collector_key_sha256'],scope['transport_key_sha256']))
            self._claim_key=evidence.verified_key(claim_authority_key,claim_authority_fingerprint)
            _authorization_budget(window,expires,clock,monotonic)
        self._identity={k:scope[k] for k in ('provider','namespace_id','collector_principal')}
        self._expected=expected
        sweep=[('metadata',i) for i in _parent_first(expected,manifest['root_id'])]+[('identity',None)]
        self._sequence=[('identity',None)]+sweep+sweep
        self._context=(challenge,scope_digest,digest,issued,expires)
        self._adapter=adapter; self._claim=claim_challenge; self._sign=sign
        self._clock=clock; self._monotonic=monotonic; self._last=wall_started
        self._lock=threading.Lock(); self._position=0; self._nonces=set(); self._failed=False

    @property
    def claim_acknowledgement(self):
        """Optional separately retainable original admission; not in transcript v1."""
        return None if self._claim_ack is None else dict(self._claim_ack)

    def __call__(self, request, *, timeout):
        started=self._monotonic()
        evidence.require(isinstance(request,bytes) and 0<len(request)<=4096
                         and type(timeout) in (int,float) and 0<timeout<=5)
        decoded=evidence.strict_json(request)
        evidence.require(isinstance(decoded,dict))
        challenge,scope,digest,issued,expires=self._context
        nonce=decoded.get('nonce'); method=decoded.get('method')
        evidence.require(type(decoded.get('schema')) is int and decoded['schema']==1
                         and decoded.get('challenge')==challenge and decoded.get('scope_sha256')==scope
                         and isinstance(nonce,str) and evidence.SHA.fullmatch(nonce) is not None)
        keys={'schema','challenge','scope_sha256','nonce','method'}
        if method=='metadata':
            keys|={'object_id','fields'}
            evidence.require(evidence.valid_id(decoded.get('object_id')) and decoded.get('fields')==list(FIELDS))
        else:
            evidence.require(method=='identity')
        evidence.require(set(decoded)==keys)
        evidence.require(self._lock.acquire(blocking=False))
        try:
            evidence.require(not self._failed and self._position<len(self._sequence) and nonce not in self._nonces
                             and (method,decoded.get('object_id'))==self._sequence[self._position])
            end=min(self._deadline,started+timeout)
            def remaining():
                current=self._clock(); left=end-self._monotonic()
                evidence.require(self._last<=current<expires and 0<left<=timeout)
                self._last=current
                return min(left,expires-current)
            # Claim before any adapter call. A restart cannot retry a claimed
            # challenge if the supplied durable authority really is independent.
            if self._position==0:
                if self._claim_key is None:
                    evidence.require(self._claim(challenge,scope,digest,issued,expires,timeout=remaining()) is True)
                else:
                    claim_nonce=secrets.token_hex(32)
                    signature=self._claim(challenge,scope,digest,issued,expires,
                                          nonce=claim_nonce,timeout=remaining())
                    evidence.require(type(signature) is bytes and len(signature)==64)
                    evidence.verify_signature(self._claim_key,signature,
                        collector_claim_message(challenge,scope,digest,issued,expires,claim_nonce),timeout=remaining())
                    remaining()
                    self._claim_ack=dict(challenge=challenge,scope_sha256=scope,manifest_sha256=digest,
                        issued=issued,expires=expires,nonce=claim_nonce,authority_fingerprint=self._claim_pin,
                        signature=signature.hex())
            self._nonces.add(nonce)
            if method=='identity':
                result=self._adapter.identity(timeout=remaining())
                evidence.require(result==self._identity)
                result=dict(self._identity)
            else:
                object_id=decoded['object_id']
                result=self._adapter.metadata(object_id,fields=FIELDS,timeout=remaining())
                entry=_checked_metadata(result,self._identity,object_id,self._expected)
                result={'identity':self._identity,'requested_id':object_id,'redirected':False,
                        'http_status':200,'file':entry}
            raw=json.dumps(result,ensure_ascii=True,separators=(',',':')).encode('ascii')
            signature=self._sign(response_message(request,raw),timeout=remaining())
            evidence.require(isinstance(signature,bytes) and len(signature)==64)
            remaining()
            self._position+=1
            return signature+raw
        except BaseException:
            self._failed=True
            raise
        finally:
            self._lock.release()


def collect(receipt_path, manifest_path, scope_path, *, challenge, scope_digest,
            manifest_key, manifest_fingerprint, manifest_signature, issued, expires,
            adapter, clock=time.time, monotonic=time.monotonic, recheck=False):
    """Return an unsigned schema-2 observation only after all checks pass.

    Adapter results are assertions of that trusted adapter, not independent
    provider signatures. It must actually enforce supplied timeout.
    """
    return _collect(receipt_path,manifest_path,scope_path,challenge=challenge,scope_digest=scope_digest,
                    manifest_key=manifest_key,manifest_fingerprint=manifest_fingerprint,
                    manifest_signature=manifest_signature,issued=issued,expires=expires,adapter=adapter,
                    clock=clock,monotonic=monotonic,recheck=recheck,
                    _window=_collection_window(issued,expires,clock,monotonic))


def _collect(receipt_path, manifest_path, scope_path, *, challenge, scope_digest,
             manifest_key, manifest_fingerprint, manifest_signature, issued, expires,
             adapter, _window, clock=time.time, monotonic=time.monotonic, recheck=False,transcript=None):
    wall_started,monotonic_started=_window
    receipt,receipt_digest,scope,manifest,digest,expected=_authorized_context(receipt_path,manifest_path,scope_path,
        challenge=challenge,scope_digest=scope_digest,manifest_key=manifest_key,
        manifest_fingerprint=manifest_fingerprint,manifest_signature=manifest_signature,
        remaining=lambda:_authorization_budget(_window,expires,clock,monotonic))
    evidence.require((scope['schema']==4)==(transcript is not None))
    # No adapter invocation before uploader authentication, scope and complete
    # declared ancestry validation. Parent-first reads stop on foreign roots.
    identity={k:scope[k] for k in ('provider','namespace_id','collector_principal')}
    last=wall_started
    def check_time():
        nonlocal last
        current=clock(); elapsed=monotonic()-monotonic_started
        remaining=expires-wall_started-elapsed
        evidence.require(last <= current < expires and elapsed>=0 and remaining>0)
        last=current
        return int(current),min(5,remaining,expires-current)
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
    ordered=_parent_first(expected,manifest['root_id'])
    # A second full observation under fresh per-call nonces detects a change
    # to an earlier object while later objects are being checked. It is NOT
    # an atomic provider snapshot, nor proof of future retention.
    for _ in range(2 if recheck else 1):
        files=[]
        for object_id in ordered:
            response,observed_at=checked_call(adapter.metadata,object_id,fields=FIELDS)
            entry=_checked_metadata(response,identity,object_id,expected)
            files.append(dict(entry,requested_id=object_id,http_status=200,observed_at=observed_at))
        actual,completed=checked_call(adapter.identity)
        evidence.require(actual==identity)
    observation={'schema':2,'scope_sha256':scope_digest,'manifest_sha256':digest,
                 'namespace_id':scope['namespace_id'],'collector_principal':scope['collector_principal'],
                 'collection_method':'drive_v3_files_get','started_at':started,'observed_at':completed,'files':files}
    if transcript is not None:
        observation['transcript_sha256']=transcript.digest()
    evidence.compare_values(receipt,receipt_digest,manifest,digest,observation,now=completed,
                            max_age=expires-issued,scope=scope,scope_digest=scope_digest,not_before=issued)
    evidence.require(len(json.dumps(observation,ensure_ascii=True,separators=(',',':')).encode('ascii'))<=evidence.MAX_BYTES)
    check_time()
    return observation
