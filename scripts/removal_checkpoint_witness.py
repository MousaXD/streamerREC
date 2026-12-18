"""Optional independently pinned current-tip lookup, not deletion authority.

An external authority must maintain its own authenticated, nonrollbackable
installation-specific current tip. The client never supplies a proposed tip to
sign. This library does not provision an authority, advance its state, or
integrate it with production removal decisions.
"""
import secrets
import struct
import time

from state_store import MAX_REMOVAL_CHECKPOINTS
from scripts import check_encrypted_upload_evidence as evidence


def current_tip_message(installation, nonce, anchor):
    """Canonical domain-separated bytes for an exact current-tip response."""
    evidence.require(all(type(v) is str and evidence.SHA.fullmatch(v) is not None
                         for v in (installation, nonce)))
    evidence.require(isinstance(anchor,dict) and set(anchor)=={'schema','sequence','sha256'}
                     and type(anchor['schema']) is int and anchor['schema']==1
                     and type(anchor['sequence']) is int and 1<=anchor['sequence']<=MAX_REMOVAL_CHECKPOINTS
                     and type(anchor['sha256']) is str and evidence.SHA.fullmatch(anchor['sha256']) is not None)
    return (b'StreamRec independent removal checkpoint current v1\0'
            +bytes.fromhex(installation)+bytes.fromhex(nonce)
            +struct.pack('!Q',anchor['sequence'])+bytes.fromhex(anchor['sha256']))


def require_signed_current_tip(checkpoint, *, installation, lookup, authority_key,
                               authority_fingerprint, timeout=5):
    """Check a fresh signed current tip from a separately governed authority.

    The installation identifier and public-key pin must be supplied through
    independently authenticated policy. The callback must enforce its timeout
    and return its own durable current tip, not an arbitrary caller proposal.
    No result grants removal, provider authentication, or remote durability.
    """
    evidence.require(type(timeout) in (int,float) and 0<timeout<=5 and callable(lookup)
                     and type(installation) is str and evidence.SHA.fullmatch(installation) is not None)
    deadline=time.monotonic()+timeout
    def remaining():
        left=deadline-time.monotonic()
        evidence.require(0<left<=timeout)
        return left
    original=checkpoint.tip()
    key=evidence.verified_key(authority_key,authority_fingerprint)
    nonce=secrets.token_hex(32)
    response=lookup(installation,nonce=nonce,timeout=remaining())
    evidence.require(isinstance(response,dict) and set(response)=={'anchor','signature'}
                     and isinstance(response['anchor'],dict)
                     and type(response['signature']) is bytes and len(response['signature'])==64)
    anchor=dict(response['anchor'])
    signature=response['signature']
    message=current_tip_message(installation,nonce,anchor)
    evidence.verify_signature(key,signature,message,timeout=remaining())
    remaining()
    checkpoint.require_current_anchor(anchor)
    evidence.require(checkpoint.tip()==original==anchor)
    remaining()
    return {'comparison':'signed_current_tip_matched','installation':installation,
            'authority_fingerprint':authority_fingerprint,'nonce':nonce,'anchor':anchor,
            'signature':signature.hex(),'cloud_durability':'unknown','deletion_authorized':False}
