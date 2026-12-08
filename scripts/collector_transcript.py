"""Bounded, independently re-verifiable metadata-only collector transcript.

These signed statements authenticate a separately pinned transport signer.
They do not authenticate Google to this verifier, prove encryption, or grant
deletion authority. No provider client or private key is included.
"""
import hashlib
import struct

from scripts import check_encrypted_upload_evidence as evidence

MAGIC=b'StreamRec collector transcript v1\0'
MAX_BYTES=16*1024*1024
MAX_FRAMES=2*evidence.MAX_OBJECTS+3
MAX_REQUEST=4096
MAX_REPLY=64+64*1024


class Transcript:
    def __init__(self):
        self._raw=bytearray(MAGIC)
        self._count=0

    def append(self,request,reply):
        evidence.require(isinstance(request,bytes) and 0<len(request)<=MAX_REQUEST
                         and isinstance(reply,bytes) and 64<len(reply)<=MAX_REPLY
                         and self._count<MAX_FRAMES
                         and len(self._raw)+8+len(request)+len(reply)<=MAX_BYTES)
        self._raw.extend(struct.pack('!II',len(request),len(reply)))
        self._raw.extend(request);self._raw.extend(reply)
        self._count+=1

    def bytes(self):
        return bytes(self._raw)

    def digest(self):
        return hashlib.sha256(self._raw).hexdigest()


def frames(raw):
    evidence.require(isinstance(raw,bytes) and len(MAGIC)<len(raw)<=MAX_BYTES
                     and raw.startswith(MAGIC))
    pos=len(MAGIC);count=0
    while pos<len(raw):
        evidence.require(count<MAX_FRAMES and len(raw)-pos>=8)
        a,b=struct.unpack_from('!II',raw,pos);pos+=8
        evidence.require(0<a<=MAX_REQUEST and 64<b<=MAX_REPLY and a+b<=len(raw)-pos)
        yield raw[pos:pos+a],raw[pos+a:pos+a+b]
        pos+=a+b;count+=1


def verify(raw, *, key, challenge, scope, scope_digest, expected, remaining):
    # Local import avoids a module cycle: the collector uses Transcript.
    from scripts.collect_upload_observation import FIELDS,response_message,_checked_metadata
    evidence.require(scope['schema']==4 and isinstance(challenge,str)
                     and evidence.SHA.fullmatch(challenge) is not None)
    identity={k:scope[k] for k in ('provider','namespace_id','collector_principal')}
    depths=evidence.ancestry_depths(expected,scope['root_id'])
    ordered=sorted(expected,key=lambda oid:(depths[oid],oid))
    sweep=[('metadata',oid) for oid in ordered]+[('identity',None)]
    sequence=[('identity',None)]+sweep+sweep
    nonces=set()
    iterator=iter(frames(raw))
    for method,oid in sequence:
        remaining()
        frame=next(iterator,None)
        evidence.require(frame is not None)
        request,reply=frame
        decoded=evidence.strict_json(request)
        fields={'schema','challenge','scope_sha256','nonce','method'}
        if method=='metadata':fields|={'object_id','fields'}
        evidence.require(isinstance(decoded,dict) and set(decoded)==fields
                         and type(decoded['schema']) is int and decoded['schema']==1
                         and decoded['challenge']==challenge and decoded['scope_sha256']==scope_digest
                         and decoded['method']==method and isinstance(decoded['nonce'],str)
                         and evidence.SHA.fullmatch(decoded['nonce']) is not None
                         and decoded['nonce'] not in nonces)
        nonces.add(decoded['nonce'])
        if method=='metadata':
            evidence.require(decoded['object_id']==oid and decoded['fields']==list(FIELDS))
        response=reply[64:]
        evidence.verify_signature(key,reply[:64],response_message(request,response),timeout=remaining())
        result=evidence.strict_json(response)
        if method=='identity':
            evidence.require(result==identity)
        else:
            _checked_metadata(result,identity,oid,expected)
        remaining()
    evidence.require(next(iterator,None) is None)
    remaining()
