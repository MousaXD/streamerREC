"""Synthetic evidence comparison only; no cloud or filesystem mount access."""
import copy
import hashlib
import json
import os
import socket
import sys
import time
from pathlib import Path
import tempfile
import shutil
import subprocess
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

from scripts import check_encrypted_upload_evidence as evidence
from scripts import upload_evidence_session as session
from scripts import collect_upload_observation as collector


class EncryptedUploadEvidenceTests(unittest.TestCase):
    def test_maximum_depth_ancestry_is_iterative_and_parent_first(self):
        root='f0'
        expected={f'f{i}':{'parents':[f'f{i-1}'] if i else [],
                           'mimeType':evidence.FOLDER}
                  for i in reversed(range(evidence.MAX_OBJECTS))}
        ordered=collector._parent_first(expected,root)
        self.assertEqual(ordered,[f'f{i}' for i in range(evidence.MAX_OBJECTS)])
        self.assertEqual(evidence.ancestry_depths(expected,root)[ordered[-1]],evidence.MAX_OBJECTS-1)
        for parent in ('f1023','missing'):
            expected['f1']['parents']=[parent]
            with self.assertRaises(ValueError):
                collector._parent_first(expected,root)
        expected['f1']['parents']=[root]
        expected['f1']['mimeType']='application/octet-stream'
        with self.assertRaises(ValueError):
            collector._parent_first(expected,root)

    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.receipt = root / 'receipt.json'
        self.manifest = root / 'manifest.json'
        self.observation = root / 'observation.json'
        receipt_digest = self.write(self.receipt, {'media': 'fixture.mp4', 'md5': 'a' * 32, 'bytes': 10,
                    'metadata': 'fixture.json', 'metadata_md5': 'b' * 32, 'metadata_bytes': 20})
        def folder(name, parents):
            return {'id': name, 'name': name, 'mimeType': evidence.FOLDER, 'parents': parents, 'trashed': False, 'role': 'folder'}
        def blob(name, role, checksum):
            return {'id': name, 'name': name + '.c9r', 'mimeType': 'application/octet-stream', 'parents': ['nested'],
                    'trashed': False, 'role': role, 'headRevisionId': 'rev1', 'size': '50', 'sha256Checksum': checksum * 64}
        self.plan = {'schema': 1, 'receipt_sha256': receipt_digest, 'root_id': 'vault', 'completed_at': 1000,
                     'complete_object_set': True, 'objects': [folder('vault', []), folder('nested', ['vault']),
                         blob('video', 'media', 'a'), blob('sidecar', 'metadata', 'b'), blob('dirid', 'ancillary', 'c')]}
        self.seen = {'schema': 1, 'observed_at': 1010, 'files': [{k: v for k, v in row.items() if k != 'role'} for row in self.plan['objects']]}

    @staticmethod
    def write(path, data):
        raw = json.dumps(data).encode()
        path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def check(self, plan=None, seen=None, **overrides):
        plan = self.plan if plan is None else plan
        seen = copy.deepcopy(self.seen if seen is None else seen)
        manifest_digest = self.write(self.manifest, plan)
        seen['manifest_sha256'] = manifest_digest
        observed_digest = self.write(self.observation, seen)
        args = {'manifest_digest': manifest_digest, 'observation_digest': observed_digest, 'now': 1020, **overrides}
        return evidence.compare(self.receipt, self.manifest, self.observation, **args)

    def test_exact_metadata_match_never_authorizes_deletion(self):
        self.assertEqual(self.check(), {'comparison': 'matched_supplied_evidence', 'objects': 5,
                         'cloud_durability': 'unknown', 'deletion_authorized': False})

    def test_evidence_json_rejects_nonfinite_nested_values(self):
        for raw in (b'{"nested":{"v":NaN}}', b'{"nested":{"v":1e999}}',
                    b'{"nested":{"v":-Infinity}}', b'{"nested":{"v":1,"v":2}}'):
            self.manifest.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                evidence.read(self.manifest)

    def test_independent_scope_binds_ancillary_objects_and_collector_pin(self):
        # Compute the independently approved commitment without relying on
        # the implementation under test. Object order is not an identity.
        normalized=sorted(self.plan['objects'],key=lambda row:row['id'])
        raw=json.dumps(normalized,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode('ascii')
        closure=hashlib.sha256(b'StreamRec scoped object set v1\0'+raw).hexdigest()
        scope={'schema':2,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector',
               'mapping_profile_sha256':'c'*64,'receipt_sha256':self.plan['receipt_sha256'],
               'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64},
               'object_set_sha256':closure,'collector_key_sha256':'b'*64}
        scope_path=self.receipt.parent/'scope-v2.json'
        scope_digest=self.write(scope_path,scope)
        plan={**self.plan,'schema':2,'scope_sha256':scope_digest,'namespace_id':scope['namespace_id'],
              'mapping_profile_sha256':scope['mapping_profile_sha256'],
              'mapping':[{'role':'media','plaintext_sha256':'d'*64,'plaintext_bytes':10,'object_ids':['video']},
                         {'role':'metadata','plaintext_sha256':'e'*64,'plaintext_bytes':20,'object_ids':['sidecar']}]}
        receipt,_=evidence.read(self.receipt)
        def validate(p):
            return evidence.validate_manifest(receipt,self.plan['receipt_sha256'],p,
                                              scope=scope,scope_digest=scope_digest)
        self.assertEqual(len(validate(plan)),5)
        self.assertEqual(validate({**plan,'objects':list(reversed(plan['objects']))}),validate(plan))
        for fault in ('omit','add','revision','checksum','name','role','parent'):
            changed=copy.deepcopy(plan)
            ancillary=changed['objects'][-1]
            if fault=='omit':changed['objects'].pop()
            elif fault=='add':changed['objects'].append({**ancillary,'id':'extra'})
            elif fault=='revision':ancillary['headRevisionId']='rev2'
            elif fault=='checksum':ancillary['sha256Checksum']='f'*64
            elif fault=='name':ancillary['name']='different.c9r'
            elif fault=='role':ancillary['role']='metadata';changed['mapping'][1]['object_ids'].append('dirid')
            elif fault=='parent':ancillary['parents']=['vault']
            with self.subTest(fault=fault),self.assertRaises(ValueError):validate(changed)
        ledger=self.receipt.parent/'independent.sqlite3'
        with self.assertRaises(ValueError):
            session.issue(ledger,self.receipt,'a'*64,'f'*64,now=1000,scope_path=scope_path)
        self.assertFalse(ledger.exists())
        self.assertIn('challenge',session.issue(ledger,self.receipt,'a'*64,'b'*64,now=1000,scope_path=scope_path))

    @unittest.skipUnless(shutil.which('openssl'), 'OpenSSL CLI needed for independent signature fixture')
    def test_reviewed_mapping_and_independent_final_claim_with_real_signatures(self):
        root=self.receipt.parent;scope_path=root/'scope-v3.json';ledger=root/'sessions.sqlite3'
        pins=[];keys={}
        def openssl(*args):
            subprocess.run(['openssl',*map(str,args)],check=True,timeout=5,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for role in ('manifest','observation'):
            private=root/(role+'.pem');public=root/(role+'.der');sig=root/(role+'.sig')
            openssl('genpkey','-algorithm','ED25519','-out',private)
            openssl('pkey','-in',private,'-pubout','-outform','DER','-out',public)
            pins.append(hashlib.sha256(public.read_bytes()).hexdigest())
            keys.update({role+'_key':public,role+'_signature':sig})
        plan=copy.deepcopy(self.plan)
        plan['objects'].append({**plan['objects'][2],'id':'video2','name':'video2.c9r'})
        plan['mapping']=[{'role':'media','plaintext_sha256':'d'*64,'plaintext_bytes':10,'object_ids':['video','video2']},
                         {'role':'metadata','plaintext_sha256':'e'*64,'plaintext_bytes':20,'object_ids':['sidecar']}]
        plan['ancillary_mapping']=[{'logical_id':'directory-metadata','plaintext_sha256':'f'*64,
                                    'plaintext_bytes':4,'object_ids':['dirid']}]
        # Compute the verifier's expected mapping independently; order within
        # a ciphertext group is significant, row order is not.
        encoded=json.dumps({'mapping':sorted(plan['mapping'],key=lambda r:r['role']),
                            'ancillary_mapping':plan['ancillary_mapping']},sort_keys=True,
                           ensure_ascii=True,separators=(',',':')).encode('ascii')
        mapping_hash=hashlib.sha256(b'StreamRec scoped encryption mapping v1\0'+encoded).hexdigest()
        scope={'schema':3,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector',
               'mapping_profile_sha256':'c'*64,'receipt_sha256':plan['receipt_sha256'],
               'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64},
               'object_set_sha256':evidence.object_set_commitment(plan['objects']),
               'collector_key_sha256':pins[1],'mapping_sha256':mapping_hash}
        scope_digest=self.write(scope_path,scope)
        plan.update(schema=2,scope_sha256=scope_digest,namespace_id=scope['namespace_id'],
                    mapping_profile_sha256=scope['mapping_profile_sha256'])
        receipt,receipt_digest=evidence.read(self.receipt)
        def validate(p,s=scope):
            return evidence.validate_manifest(receipt,receipt_digest,p,scope=s,scope_digest=scope_digest)
        self.assertEqual(len(validate(plan)),6)
        self.assertEqual(len(validate({**plan,'mapping':list(reversed(plan['mapping']))})),6)
        for fault in ('reorder','omit','plaintext','size','duplicate','wrong_role','unknown','label'):
            changed=copy.deepcopy(plan);ancillary=changed['ancillary_mapping']
            if fault=='reorder':changed['mapping'][0]['object_ids'].reverse()
            elif fault=='omit':ancillary.clear()
            elif fault=='plaintext':ancillary[0]['plaintext_sha256']='0'*64
            elif fault=='size':ancillary[0]['plaintext_bytes']=5
            elif fault=='duplicate':ancillary[0]['object_ids'].append('dirid')
            elif fault=='wrong_role':ancillary[0]['object_ids']=['video']
            elif fault=='unknown':ancillary[0]['object_ids']=['unknown']
            else:ancillary[0]['logical_id']='unreviewed'
            with self.subTest(fault=fault),self.assertRaises(ValueError):validate(changed)
        # Even a new trusted mapping hash cannot omit a declared ancillary
        # object or assign a folder/media/metadata ID to an ancillary group.
        for ids in ([],['vault']):
            changed=copy.deepcopy(plan)
            changed['ancillary_mapping']=[] if not ids else [{**plan['ancillary_mapping'][0],'object_ids':ids}]
            changed_scope={**scope,'mapping_sha256':evidence.mapping_commitment(changed['mapping'],changed['ancillary_mapping'])}
            with self.assertRaises(ValueError):validate(changed,changed_scope)
        with self.assertRaises(ValueError):session.issue(ledger,self.receipt,*pins,now=1000,scope_path=scope_path)
        self.assertFalse(ledger.exists())
        issued=session.issue(ledger,self.receipt,*pins,now=1000,ttl=60,scope_path=scope_path,require_independent_claim=True)
        challenge=issued['challenge'];snapshot=ledger.read_bytes()
        md=self.write(self.manifest,plan)
        observed={'schema':2,'scope_sha256':scope_digest,'manifest_sha256':md,
                  'namespace_id':scope['namespace_id'],'collector_principal':scope['collector_principal'],
                  'collection_method':'drive_v3_files_get','started_at':1005,'observed_at':1010,
                  'files':[dict(evidence.object_fields(row),requested_id=row['id'],http_status=200,observed_at=1007)
                           for row in plan['objects']]}
        self.write(self.observation,observed)
        for role,path in (('manifest',self.manifest),('observation',self.observation)):
            message=root/'message';message.write_bytes(evidence.signature_message(role,challenge,hashlib.sha256(path.read_bytes()).hexdigest()))
            openssl('pkeyutl','-sign','-inkey',root/(role+'.pem'),'-rawin','-in',message,'-out',keys[role+'_signature'])
        authority=root/'claims.sqlite3'
        with sqlite3.connect(authority) as db:db.execute('CREATE TABLE claims(challenge TEXT PRIMARY KEY)')
        def claim(value,commitment,manifest_pin,observation_pin,issued_at,expires,*,timeout):
            self.assertEqual((value,manifest_pin,observation_pin,issued_at,expires),(challenge,*pins,1000,1060))
            self.assertEqual(commitment,'v3:'+evidence.scoped_receipt_commitment(receipt_digest,scope_digest)[3:])
            self.assertTrue(0<timeout<=5)
            with sqlite3.connect(authority,timeout=timeout) as db:
                return db.execute('INSERT OR IGNORE INTO claims VALUES (?)',(value,)).rowcount==1
        def consume():
            return session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,
                                   now=1020,scope_path=scope_path,claim_final=claim,**keys)
        self.assertEqual(consume(),{'comparison':'matched_scoped_authenticated_statements','objects':6,
                                   'cloud_durability':'unknown','deletion_authorized':False})
        ledger.write_bytes(snapshot)
        with self.assertRaises(ValueError):consume()

    @unittest.skipUnless(shutil.which('openssl'),'OpenSSL CLI needed for separate transport signer fixture')
    def test_scope4_retains_and_independently_verifies_signed_transcript(self):
        from scripts import collector_transcript as transcript
        root=self.receipt.parent
        scope_path=root/'scope4.json';ledger=root/'scope4.sqlite3';trace_path=root/'trace.bin'
        keys={};pins={}
        def openssl(*args):
            subprocess.run(['openssl',*map(str,args)],check=True,timeout=5,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for role in ('manifest','observation','transport'):
            private=root/(role+'.pem');public=root/(role+'.der')
            openssl('genpkey','-algorithm','ED25519','-out',private)
            openssl('pkey','-in',private,'-pubout','-outform','DER','-out',public)
            keys[role]=public;pins[role]=hashlib.sha256(public.read_bytes()).hexdigest()
        plan={**self.plan,'schema':2,
              'mapping':[{'role':'media','plaintext_sha256':'d'*64,'plaintext_bytes':10,'object_ids':['video']},
                         {'role':'metadata','plaintext_sha256':'e'*64,'plaintext_bytes':20,'object_ids':['sidecar']}],
              'ancillary_mapping':[{'logical_id':'dir','plaintext_sha256':'f'*64,'plaintext_bytes':4,'object_ids':['dirid']}]}
        scope={'schema':4,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector','mapping_profile_sha256':'c'*64,
               'receipt_sha256':plan['receipt_sha256'],'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64},
               'object_set_sha256':evidence.object_set_commitment(plan['objects']),
               'collector_key_sha256':pins['observation'],'transport_key_sha256':pins['transport'],
               'mapping_sha256':evidence.mapping_commitment(plan['mapping'],plan['ancillary_mapping'])}
        scope_digest=self.write(scope_path,scope)
        plan.update(scope_sha256=scope_digest,namespace_id=scope['namespace_id'],mapping_profile_sha256=scope['mapping_profile_sha256'])
        md=self.write(self.manifest,plan)
        with self.assertRaises(ValueError):
            session.issue(ledger,self.receipt,pins['transport'],pins['observation'],scope_path=scope_path,
                          now=1000,require_independent_claim=True)
        self.assertFalse(ledger.exists())
        authority_private=root/'checkpoint.pem';authority_public=root/'checkpoint.der'
        openssl('genpkey','-algorithm','ED25519','-out',authority_private)
        openssl('pkey','-in',authority_private,'-pubout','-outform','DER','-out',authority_public)
        authority_pin=hashlib.sha256(authority_public.read_bytes()).hexdigest()
        claim_trust=dict(claim_authority_key=authority_public,claim_authority_fingerprint=authority_pin)
        with self.assertRaises(ValueError):
            session.issue(ledger,self.receipt,pins['manifest'],pins['observation'],scope_path=scope_path,
                          now=1000,require_independent_claim=True,claim_authority_fingerprint=pins['transport'])
        self.assertFalse(ledger.exists())
        challenge=session.issue(ledger,self.receipt,pins['manifest'],pins['observation'],scope_path=scope_path,
                                now=1000,ttl=60,require_independent_claim=True,
                                claim_authority_fingerprint=authority_pin)['challenge']
        def sign(role,message,*,timeout=5):
            path=root/'signed-message';path.write_bytes(message)
            return subprocess.check_output(['openssl','pkeyutl','-sign','-inkey',str(root/(role+'.pem')),
                                            '-rawin','-in',str(path)],timeout=timeout)
        manifest_sig=root/'manifest.sig';observation_sig=root/'observation.sig'
        manifest_sig.write_bytes(sign('manifest',evidence.signature_message('manifest',challenge,md)))
        identity={k:scope[k] for k in ('provider','namespace_id','collector_principal')}
        objects={r['id']:evidence.object_fields(r) for r in plan['objects']}
        class Adapter:
            def identity(self,*,timeout):return dict(identity)
            def metadata(self,oid,*,fields,timeout):
                return {'identity':dict(identity),'requested_id':oid,'http_status':200,
                        'redirected':False,'file':copy.deepcopy(objects[oid])}
        calls=[]
        def claim(*args,timeout):
            calls.append(args);return len(calls)==1
        common=dict(challenge=challenge,scope_digest=scope_digest,manifest_key=keys['manifest'],
                    manifest_fingerprint=pins['manifest'],manifest_signature=manifest_sig,
                    issued=1000,expires=1060,clock=lambda:1010)
        authority=collector.ScopedCollectorAuthority(self.receipt,self.manifest,scope_path,
                   adapter=Adapter(),claim_challenge=claim,sign=lambda m,timeout:sign('transport',m,timeout=timeout),**common)
        with self.assertRaises(ValueError):
            collector.collect_authenticated(self.receipt,self.manifest,scope_path,collector_key=keys['observation'],
                collector_fingerprint=pins['observation'],exchange=authority,**common)
        self.assertFalse(calls)
        observation,raw=collector.collect_authenticated_transcript(self.receipt,self.manifest,scope_path,
                 transport_key=keys['transport'],transport_fingerprint=pins['transport'],exchange=authority,**common)
        self.assertEqual(len(list(transcript.frames(raw))),13)
        self.assertEqual(len(calls),1)
        self.assertEqual(observation['transcript_sha256'],hashlib.sha256(raw).hexdigest())
        # Optional independently pinned collector claim: a separate challenge,
        # exact original manifest signature, and synthetic durable authority.
        signed_challenge='c'*64
        signed_manifest=root/'collector-claim-manifest.sig'
        signed_manifest.write_bytes(sign('manifest',evidence.signature_message('manifest',signed_challenge,md)))
        signed_common={**common,'challenge':signed_challenge,'manifest_signature':signed_manifest}
        claim_db=root/'collector-claim.sqlite3'
        with sqlite3.connect(claim_db) as db:
            db.execute('CREATE TABLE claims(challenge TEXT PRIMARY KEY, scope TEXT, manifest TEXT)')
        class Tracked(Adapter):
            def __init__(self):self.calls=[]
            def identity(self,*,timeout):
                self.calls.append('identity');return super().identity(timeout=timeout)
            def metadata(self,oid,*,fields,timeout):
                self.calls.append(oid);return super().metadata(oid,fields=fields,timeout=timeout)
        def service(adapter,callback,*,context=signed_common,**overrides):
            options=dict(require_signed_claim=True,claim_authority_key=authority_public,
                         claim_authority_fingerprint=authority_pin)
            return collector.ScopedCollectorAuthority(self.receipt,self.manifest,scope_path,
                adapter=adapter,claim_challenge=callback,sign=lambda m,timeout:sign('transport',m,timeout=timeout),
                **context,**{**options,**overrides})
        def collect_signed(exchange,context=signed_common):
            return collector.collect_authenticated_transcript(self.receipt,self.manifest,scope_path,
                transport_key=keys['transport'],transport_fingerprint=pins['transport'],
                exchange=exchange,**context)
        def signed_claim(*args,nonce,timeout):
            self.assertIn(args[0],(signed_challenge,'d'*64))
            self.assertEqual(args[1:],(scope_digest,md,1000,1060))
            with sqlite3.connect(claim_db,timeout=timeout) as db:
                db.execute('PRAGMA synchronous=FULL')
                if db.execute('INSERT OR IGNORE INTO claims VALUES (?,?,?)',args[:3]).rowcount!=1:
                    return None
            return sign('checkpoint',collector.collector_claim_message(*args,nonce),timeout=timeout)
        for callback in (lambda *a,**k:True,
                         lambda *a,nonce,timeout:sign('checkpoint',collector.collector_claim_message(*a,'0'*64),timeout=timeout),
                         lambda *a,nonce,timeout:sign('transport',collector.collector_claim_message(*a,nonce),timeout=timeout)):
            adapter=Tracked();refused=service(adapter,callback)
            with self.assertRaises(ValueError):collect_signed(refused)
            self.assertEqual(adapter.calls,[])
            self.assertIsNone(refused.claim_acknowledgement)
            with self.assertRaises(ValueError):collect_signed(refused)
        for bad in ({'claim_authority_key':None},{'require_signed_claim':False},
                    {'claim_authority_key':keys['transport'],'claim_authority_fingerprint':pins['transport']}):
            with self.assertRaises(ValueError):service(Tracked(),signed_claim,**bad)
        adapter=Tracked();signed_service=service(adapter,signed_claim)
        signed_observation,signed_trace=collect_signed(signed_service)
        self.assertEqual(len(adapter.calls),13)
        self.assertEqual(len(list(transcript.frames(signed_trace))),13)
        self.assertEqual(signed_observation['transcript_sha256'],hashlib.sha256(signed_trace).hexdigest())
        admission=signed_service.claim_acknowledgement
        evidence.verify_signature(authority_public.read_bytes(),bytes.fromhex(admission['signature']),
            collector.collector_claim_message(signed_challenge,scope_digest,md,1000,1060,admission['nonce']))
        for callback in (signed_claim,lambda *a,**k:bytes.fromhex(admission['signature'])):
            adapter=Tracked()
            with self.assertRaises(ValueError):collect_signed(service(adapter,callback))
            self.assertEqual(adapter.calls,[])
        lost_manifest=root/'collector-lost-claim-manifest.sig'
        lost_manifest.write_bytes(sign('manifest',evidence.signature_message('manifest','d'*64,md)))
        lost_context={**signed_common,'challenge':'d'*64,'manifest_signature':lost_manifest}
        def lost_claim(*args,**kwargs):
            self.assertEqual(len(signed_claim(*args,**kwargs)),64)
            raise OSError('fixture durable collector claim lost reply')
        adapter=Tracked()
        with self.assertRaises(OSError):
            collect_signed(service(adapter,lost_claim,context=lost_context),lost_context)
        self.assertEqual(adapter.calls,[])
        for _ in range(2):
            adapter=Tracked()
            with self.assertRaises(ValueError):
                collect_signed(service(adapter,signed_claim,context=lost_context),lost_context)
            self.assertEqual(adapter.calls,[])
        def publish_trace(data):
            trace_path.write_bytes(data)
            digest=self.write(self.observation,{**observation,'transcript_sha256':hashlib.sha256(data).hexdigest()})
            observation_sig.write_bytes(sign('observation',evidence.signature_message('observation',challenge,digest)))
        args=dict(challenge=challenge,manifest_key=keys['manifest'],manifest_fingerprint=pins['manifest'],
                  manifest_signature=manifest_sig,observation_key=keys['observation'],
                  observation_fingerprint=pins['observation'],observation_signature=observation_sig,
                  now=1020,not_before=1000,scope=scope,scope_digest=scope_digest,
                  transcript_path=trace_path,transport_key=keys['transport'])
        def compare(**overrides):
            return evidence.compare_authenticated(self.receipt,self.manifest,self.observation,**{**args,**overrides})
        original=list(transcript.frames(raw))
        # Even a valid final observation signature and a recomputed digest
        # cannot forge the separately pinned per-call transport signature.
        for fault in ('truncated','reordered','duplicate','extra','tampered','foreign_challenge'):
            changed=list(original)
            if fault=='truncated':changed.pop()
            elif fault=='reordered':changed[1],changed[2]=changed[2],changed[1]
            elif fault=='duplicate':changed[2]=changed[1]
            elif fault=='extra':changed.append(changed[-1])
            elif fault=='tampered':
                request,reply=changed[1];changed[1]=(request,reply[:1]+bytes([reply[1]^1])+reply[2:])
            else:
                request,reply=changed[0]
                altered=json.loads(request);altered['challenge']='0'*64
                request=json.dumps(altered,separators=(',',':')).encode()
                changed[0]=(request,sign('transport',collector.response_message(request,reply[64:]))+reply[64:])
            out=transcript.Transcript()
            for frame in changed:out.append(*frame)
            publish_trace(out.bytes())
            with self.subTest(fault=fault),self.assertRaises(ValueError):compare()
        publish_trace(raw)
        for overrides in ({'transport_key':keys['observation']},{'transcript_path':None}):
            with self.assertRaises(ValueError):compare(**overrides)
        expected={'comparison':'matched_scoped_transcript_authenticated_statements','objects':5,
                  'cloud_durability':'unknown','deletion_authorized':False}
        self.assertEqual(compare(),expected)
        snapshot=ledger.read_bytes()
        # Independent synthetic authority with separately committed issuance,
        # consumption and completion. SQLite is not rollback-proof by itself.
        authority_db=root/'authority.sqlite3'
        issued_commitment='v4:'+evidence.scoped_receipt_commitment(scope['receipt_sha256'],scope_digest)[3:]+':'+authority_pin
        issued_tuple=(challenge,issued_commitment,pins['manifest'],pins['observation'],1000,1060)
        with sqlite3.connect(authority_db) as db:
            db.execute('CREATE TABLE authority (challenge TEXT PRIMARY KEY, commitment TEXT, manifest TEXT, observation TEXT, issued INTEGER, expires INTEGER, claimed INTEGER, checkpoint BLOB)')
            db.execute('INSERT INTO authority VALUES (?,?,?,?,?,?,0,NULL)',issued_tuple)
        def final_claim(value,*args,timeout,nonce=None):
            with sqlite3.connect(authority_db) as db:
                accepted=db.execute('UPDATE authority SET claimed=1 WHERE challenge=? AND commitment=? AND manifest=? AND observation=? AND issued=? AND expires=? AND claimed=0',(value,*args)).rowcount==1
            if nonce is None:return accepted
            if not accepted:return b''
            return sign('checkpoint',session.final_claim_message(value,*args,nonce),timeout=timeout)
        def consume(**kwargs):
            options=dict(claim_final=final_claim,**(claim_trust if issued_commitment.startswith('v4:') else {}))
            options.update(kwargs)
            return session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,
                manifest_key=keys['manifest'],manifest_signature=manifest_sig,observation_key=keys['observation'],
                observation_signature=observation_sig,now=1020,scope_path=scope_path,
                transcript_path=trace_path,transport_key=keys['transport'],**options)
        # A signed-claim issuance cannot downgrade to the former boolean API.
        for changed in (dict(claim_authority_key=None,claim_authority_fingerprint=None),
                        dict(claim_final=lambda *a,**kw:True),
                        dict(claim_final=lambda *a,nonce,timeout:sign('checkpoint',session.final_claim_message(*a,'0'*64)))):
            with patch.object(evidence,'compare_authenticated') as verifier:
                with self.assertRaises(ValueError):consume(**changed)
                verifier.assert_not_called()
            ledger.write_bytes(snapshot)
        if os.name != 'posix':
            result=consume();self.assertEqual(result.pop('claim_ack')['authority_fingerprint'],authority_pin)
            self.assertEqual(result,expected)
            ledger.write_bytes(snapshot)
            with self.assertRaises(ValueError):consume()
            return

        from scripts import evidence_archive as archive
        destination=root/'retained';destination.mkdir(mode=0o700)
        def retain_final(statement,*,timeout):
            prefix=b'StreamRec retained evidence checkpoint v1\0'
            self.assertTrue(statement.startswith(prefix))
            parsed=archive.parse_checkpoint(statement)
            ctx=parsed['context']
            self.assertEqual((ctx['challenge'],parsed['issuance_commitment'],ctx['manifest_fingerprint'],
                              ctx['observation_fingerprint'],ctx['issued'],ctx['expires']),
                             (issued_tuple[0],'v3:'+issued_tuple[1].split(':')[1],*issued_tuple[2:]))
            self.assertEqual(ctx['scope_sha256'],scope_digest)
            self.assertEqual(ctx['receipt_sha256'],scope['receipt_sha256'])
            self.assertEqual(statement,archive.checkpoint_bytes(ctx,parsed['archive_sha256']))
            with sqlite3.connect(authority_db) as db:
                return db.execute('UPDATE authority SET checkpoint=? WHERE challenge=? AND claimed=1 AND checkpoint IS NULL',
                                  (statement,challenge)).rowcount==1
        def check_final(statement,*,timeout):
            prefix=b'StreamRec retained evidence checkpoint v1\0'
            self.assertTrue(statement.startswith(prefix))
            requested=evidence.strict_json(statement[len(prefix):])['context']['challenge']
            with sqlite3.connect(authority_db) as db:
                row=db.execute('SELECT checkpoint FROM authority WHERE challenge=? AND claimed=1',(requested,)).fetchone()
                return row is not None and row[0]==statement
        # Fourth, independently pinned key authenticates the completion
        # authority. Legacy boolean lookup is still separately exercised.
        trust_authority=dict(authority_key=authority_public,authority_fingerprint=authority_pin)
        def signed_retain(statement,*,nonce,purpose,timeout):
            self.assertEqual(purpose,'retain')
            self.assertTrue(retain_final(statement,timeout=timeout))
            return sign('checkpoint',archive.checkpoint_ack_message(statement,nonce,purpose=purpose),timeout=timeout)
        # A competing SQLite writer cannot revoke consumption in the short
        # durable publication window. The independent callback is not locked.
        real_link=archive.os.link; attempted=[]
        def competing_link(src,dst,*args,**kwargs):
            if dst==challenge+'.srev':
                attempted.append(dst)
                with sqlite3.connect(ledger,timeout=.02) as db:
                    with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):
                        db.execute('UPDATE sessions SET consumed=0 WHERE challenge=?',(challenge,))
            return real_link(src,dst,*args,**kwargs)
        def unlocked_retain(statement,*,nonce,purpose,timeout):
            with sqlite3.connect(ledger,timeout=.02) as db:
                db.execute('BEGIN IMMEDIATE');db.rollback()
            return signed_retain(statement,nonce=nonce,purpose=purpose,timeout=timeout)
        with patch.object(archive.os,'link',side_effect=competing_link):
            result=consume(archive_dir=destination,retain_final=unlocked_retain,**trust_authority)
        self.assertEqual(attempted,[challenge+'.srev'])
        claim_ack=result.pop('claim_ack')
        self.assertEqual(claim_ack['authority_fingerprint'],authority_pin)
        self.assertEqual(claim_ack['commitment'],issued_commitment)
        evidence.verify_signature(authority_public.read_bytes(),bytes.fromhex(claim_ack['signature']),
            session.final_claim_message(*issued_tuple,claim_ack['nonce']))
        ledger.write_bytes(snapshot)
        with patch.object(archive,'snapshot') as read:
            with self.assertRaises(ValueError):
                consume(archive_dir=destination,claim_final=lambda *a,**kw:bytes.fromhex(claim_ack['signature']))
            read.assert_not_called()
        publication=result.pop('archive')
        self.assertEqual(result.pop('archive_checkpoint'),'signed_completion_verified')
        completion_ack=result.pop('checkpoint_ack')
        self.assertEqual(completion_ack['authority_fingerprint'],authority_pin)
        self.assertEqual(completion_ack['purpose'],'retain')
        historical_statement=archive.checkpoint_bytes(publication['context'],publication['sha256'])
        historical_ack_args=dict(authority_key=authority_public,authority_fingerprint=authority_pin,
            expected_transport_fingerprint=pins['transport'],expected_nonce=completion_ack['nonce'],expected_purpose='retain')
        self.assertEqual(archive.verify_historical_ack(historical_statement,completion_ack,**historical_ack_args)['freshness'],'not_established')
        for changed in ({'expected_nonce':'0'*64},{'expected_purpose':'lookup'},
                        {'expected_transport_fingerprint':authority_pin}):
            with self.subTest(changed=changed),self.assertRaises(ValueError):
                archive.verify_historical_ack(historical_statement,completion_ack,**{**historical_ack_args,**changed})
        self.assertEqual(result,expected)
        retained=destination/publication['name']
        trusted=dict(expected_sha256=publication['sha256'],expected_context=publication['context'])
        saved=retained.read_bytes()
        self.assertEqual(archive.digest(saved),publication['sha256'])
        self.assertEqual(publication['context']['receipt_sha256'],evidence.read(self.receipt)[1])
        # The archive is independently re-verifiable after caller paths vanish.
        for path in (self.receipt,self.manifest,self.observation,trace_path,scope_path,
                     *keys.values(),manifest_sig,observation_sig):
            path.unlink()
        reviewed=archive.review(retained,**trusted,check_final=check_final)
        self.assertEqual(reviewed['archive_checkpoint'],'adapter_confirmed')
        self.assertEqual(reviewed['comparison'],'historical_signed_statements_verified')
        self.assertEqual(reviewed['freshness'],'not_established')
        self.assertFalse(reviewed['deletion_authorized'])
        self.assertEqual(reviewed['cloud_durability'],'unknown')
        self.assertEqual(reviewed['objects'],5)
        historical_claim=dict(claim_ack=claim_ack,claim_authority_key=authority_public,
                              claim_authority_fingerprint=authority_pin,expected_claim_nonce=claim_ack['nonce'])
        checked_claim=archive.review(retained,**trusted,**historical_claim)
        self.assertEqual(checked_claim['claim_checkpoint'],'historical_signed_claim_verified')
        self.assertFalse(checked_claim['deletion_authorized'])
        for change in ({'expected_claim_nonce':'0'*64},{'claim_authority_fingerprint':'0'*64},
                       {'claim_ack':{**claim_ack,'commitment':'v4:'+'0'*64+':'+authority_pin}},
                       {'claim_ack':{**claim_ack,'issued':True}},
                       {'claim_ack':{**claim_ack,'signature':'0'*128}}):
            with self.subTest(change=next(iter(change))),patch.object(evidence,'compare_authenticated') as verify:
                with self.assertRaises(ValueError):archive.review(retained,**trusted,**{**historical_claim,**change})
                verify.assert_not_called()
        acknowledgements=[]
        def signed_lookup(statement,*,nonce,purpose,timeout):
            self.assertEqual(purpose,'lookup')
            self.assertTrue(check_final(statement,timeout=timeout))
            signature=sign('checkpoint',archive.checkpoint_ack_message(statement,nonce,purpose=purpose),timeout=timeout)
            acknowledgements.append(signature)
            return signature
        signed=archive.review(retained,**trusted,check_final=signed_lookup,**trust_authority)
        self.assertEqual(signed['archive_checkpoint'],'signed_lookup_verified')
        self.assertEqual(signed['checkpoint_ack']['signature'],acknowledgements[0].hex())
        self.assertNotEqual(signed['checkpoint_ack']['nonce'],completion_ack['nonce'])
        self.assertFalse(signed['deletion_authorized'])
        for replay in (bytes.fromhex(completion_ack['signature']),acknowledgements[0],b'x'*64,True):
            with self.subTest(replay=type(replay)),self.assertRaises(ValueError):
                archive.review(retained,**trusted,check_final=lambda *a,**kw:replay,**trust_authority)
        # Even a correct signature on the wrong operation domain is rejected.
        def wrong_purpose(statement,*,nonce,purpose,timeout):
            return sign('checkpoint',archive.checkpoint_ack_message(statement,nonce,purpose='retain'),timeout=timeout)
        with self.assertRaises(ValueError):
            archive.review(retained,**trusted,check_final=wrong_purpose,**trust_authority)
        # A later trust policy must not silently substitute a rotated key.
        with self.assertRaises(ValueError):
            archive.review(retained,**{**trusted,'expected_context':{**publication['context'],'manifest_fingerprint':'0'*64}})
        context,parts=archive.decode(saved)
        # The authority key cannot be any of the three evidence signing keys.
        reused=root/'reused-key.der'
        for name in ('manifest_key','observation_key','transport_key'):
            reused.write_bytes(parts[name])
            with patch.object(archive,'checkpoint_ack_message',side_effect=AssertionError('must not reach signing')):
                with self.assertRaises(ValueError):
                    archive.review(retained,**trusted,check_final=signed_lookup,
                                   authority_key=reused,authority_fingerprint=archive.digest(parts[name]))
        with self.assertRaises(ValueError):
            archive.review(retained,**trusted,check_final=signed_lookup,
                           authority_key=authority_public,authority_fingerprint='0'*64)
        with self.assertRaises(ValueError):
            archive.review(retained,**trusted,**trust_authority)
        # A changed admission timestamp can still fit the signed observation
        # window. The independently recorded exact completion must reject it.
        altered={**context,'verified_at':context['verified_at']+1}
        replacement=archive.encode(altered,parts)
        retained.write_bytes(replacement)
        changed_trust=dict(expected_context=altered,expected_sha256=archive.digest(replacement))
        self.assertEqual(archive.review(retained,**changed_trust)['freshness'],'not_established')
        with self.assertRaises(ValueError):
            archive.review(retained,**changed_trust,check_final=check_final)
        self.assertFalse(retain_final(archive.checkpoint_bytes(altered,archive.digest(replacement)),timeout=5))
        retained.write_bytes(saved)
        for name in ('manifest','observation_signature','transport_key','transcript'):
            changed=dict(parts);data=parts[name]
            changed[name]=data[:-1]+bytes([data[-1]^1])
            replacement=archive.encode(context,changed)
            retained.write_bytes(replacement)
            with self.assertRaises(ValueError):archive.review(retained,**trusted)
            # Even an independently re-pinned byte digest cannot replace
            # the original signature/key/receipt/scope trust anchors.
            with self.assertRaises(ValueError):
                archive.review(retained,**{**trusted,'expected_sha256':archive.digest(replacement)})
        retained.write_bytes(saved)
        ledger.write_bytes(snapshot)
        with patch.object(archive,'confirm_checkpoint') as completion:
            with self.assertRaises(ValueError):consume(archive_dir=destination,retain_final=retain_final)
            completion.assert_not_called()
        self.assertEqual(retained.read_bytes(),saved)

        # Rotate all three real signing keys, keep the exact receipt and
        # mapping, issue a distinct challenge and collect a fresh transcript.
        old_pins=dict(pins)
        self.receipt.write_bytes(parts['receipt'])
        for role,public in keys.items():
            private=root/(role+'.pem')
            private.unlink()
            openssl('genpkey','-algorithm','ED25519','-out',private)
            openssl('pkey','-in',private,'-pubout','-outform','DER','-out',public)
            pins[role]=hashlib.sha256(public.read_bytes()).hexdigest()
            self.assertNotEqual(pins[role],old_pins[role])
        scope={**scope,'collector_key_sha256':pins['observation'],'transport_key_sha256':pins['transport']}
        scope_digest=self.write(scope_path,scope)
        plan={**plan,'scope_sha256':scope_digest,'completed_at':1001}
        md=self.write(self.manifest,plan)
        challenge=session.issue(ledger,self.receipt,pins['manifest'],pins['observation'],scope_path=scope_path,
                                now=1001,ttl=60,require_independent_claim=True)['challenge']
        self.assertNotEqual(challenge,context['challenge'])
        issued_commitment='v3:'+evidence.scoped_receipt_commitment(scope['receipt_sha256'],scope_digest)[3:]
        issued_tuple=(challenge,issued_commitment,pins['manifest'],pins['observation'],1001,1061)
        with sqlite3.connect(authority_db) as db:
            db.execute('INSERT INTO authority VALUES (?,?,?,?,?,?,0,NULL)',issued_tuple)
        manifest_sig.write_bytes(sign('manifest',evidence.signature_message('manifest',challenge,md)))
        common=dict(challenge=challenge,scope_digest=scope_digest,manifest_key=keys['manifest'],
                    manifest_fingerprint=pins['manifest'],manifest_signature=manifest_sig,
                    issued=1001,expires=1061,clock=lambda:1011)
        calls.clear()
        authority=collector.ScopedCollectorAuthority(self.receipt,self.manifest,scope_path,
                   adapter=Adapter(),claim_challenge=claim,sign=lambda m,timeout:sign('transport',m,timeout=timeout),**common)
        observation,raw=collector.collect_authenticated_transcript(self.receipt,self.manifest,scope_path,
                 transport_key=keys['transport'],transport_fingerprint=pins['transport'],exchange=authority,**common)
        publish_trace(raw)
        self.assertEqual(len(list(transcript.frames(raw))),13)
        before_second=ledger.read_bytes()
        def lost_ack(statement,*,timeout):
            self.assertTrue(retain_final(statement,timeout=timeout))
            raise OSError('fixture completion acknowledgement lost')
        with self.assertRaisesRegex(OSError,'acknowledgement lost'):
            consume(archive_dir=destination,retain_final=lost_ack)
        second=destination/(challenge+'.srev')
        self.assertTrue(second.is_file())
        # Independently recover the committed checkpoint, not the archive's
        # self-reported context. A failed session return is not a success.
        with sqlite3.connect(authority_db) as db:
            statement=db.execute('SELECT checkpoint FROM authority WHERE challenge=? AND claimed=1',(challenge,)).fetchone()[0]
        checkpoint=evidence.strict_json(statement.split(b'\0',1)[1])
        second_trust=dict(expected_context=checkpoint['context'],expected_sha256=checkpoint['archive_sha256'])
        self.assertEqual(archive.review(second,**second_trust,check_final=check_final)['archive_checkpoint'],'adapter_confirmed')
        self.assertEqual(archive.review(retained,**trusted,check_final=check_final)['archive_checkpoint'],'adapter_confirmed')
        self.assertEqual(archive.review(second,**second_trust,check_final=signed_lookup,**trust_authority)['archive_checkpoint'],'signed_lookup_verified')
        self.assertEqual(archive.review(retained,**trusted,check_final=signed_lookup,**trust_authority)['archive_checkpoint'],'signed_lookup_verified')
        # A missing authority record after rollback is not accepted by
        # replaying a formerly valid signed acknowledgement.
        with sqlite3.connect(authority_db) as db:
            db.execute('UPDATE authority SET checkpoint=NULL WHERE challenge=?',(challenge,))
        self.assertFalse(check_final(statement,timeout=5))
        with self.assertRaises(ValueError):
            archive.review(second,**second_trust,check_final=lambda *a,**kw:acknowledgements[-1],**trust_authority)
        with sqlite3.connect(authority_db) as db:
            db.execute('UPDATE authority SET checkpoint=? WHERE challenge=?',(statement,challenge))
        with self.assertRaises(ValueError):
            archive.review(second,**{**second_trust,'expected_context':{**checkpoint['context'],'manifest_fingerprint':old_pins['manifest']}},check_final=check_final)
        # Rotate the separately authorized lookup key as well. Historical
        # acknowledgement verification continues under the original pin.
        next_private=root/'checkpoint-next.pem';next_public=root/'checkpoint-next.der'
        openssl('genpkey','-algorithm','ED25519','-out',next_private)
        openssl('pkey','-in',next_private,'-pubout','-outform','DER','-out',next_public)
        next_pin=hashlib.sha256(next_public.read_bytes()).hexdigest()
        def rotated_lookup(statement,*,nonce,purpose,timeout):
            self.assertTrue(check_final(statement,timeout=timeout))
            return sign('checkpoint-next',archive.checkpoint_ack_message(statement,nonce,purpose=purpose),timeout=timeout)
        next_trust=dict(authority_key=next_public,authority_fingerprint=next_pin)
        self.assertEqual(archive.review(retained,**trusted,check_final=rotated_lookup,**next_trust)['checkpoint_ack']['authority_fingerprint'],next_pin)
        self.assertEqual(archive.review(second,**second_trust,check_final=rotated_lookup,**next_trust)['archive_checkpoint'],'signed_lookup_verified')
        reviewed_old_claim=archive.review(retained,**trusted,check_final=rotated_lookup,
                                          **next_trust,**historical_claim)
        self.assertEqual(reviewed_old_claim['claim_checkpoint'],'historical_signed_claim_verified')
        self.assertEqual(reviewed_old_claim['checkpoint_ack']['authority_fingerprint'],next_pin)
        with self.assertRaises(ValueError):
            archive.review(second,**second_trust,**historical_claim)
        with self.assertRaises(ValueError):
            archive.review(retained,**trusted,check_final=rotated_lookup,**trust_authority)
        self.assertFalse(archive.verify_historical_ack(historical_statement,completion_ack,**historical_ack_args)['deletion_authorized'])
        with self.assertRaises(ValueError):
            archive.verify_historical_ack(historical_statement,completion_ack,**{**historical_ack_args,**next_trust})
        second_raw=second.read_bytes()
        ledger.write_bytes(before_second)
        with self.assertRaises(ValueError):consume(archive_dir=destination,retain_final=retain_final)
        self.assertEqual(second.read_bytes(),second_raw)
        self.assertEqual(retained.read_bytes(),saved)

        # v5 retains the exact original signed claim inside the independently
        # stored completion, even when the consuming process gets no reply.
        # The archive framing and producer/collector transcript stay v1/v4.
        challenge=session.issue(ledger,self.receipt,pins['manifest'],pins['observation'],
            scope_path=scope_path,now=1002,ttl=60,require_independent_claim=True,
            claim_authority_fingerprint=next_pin,require_bound_completion=True)['challenge']
        issued_commitment='v5:'+evidence.scoped_receipt_commitment(scope['receipt_sha256'],scope_digest)[3:]+':'+next_pin
        issued_tuple=(challenge,issued_commitment,pins['manifest'],pins['observation'],1002,1062)
        with sqlite3.connect(authority_db) as db:
            db.execute('INSERT INTO authority VALUES (?,?,?,?,?,?,0,NULL)',issued_tuple)
        manifest_sig.write_bytes(sign('manifest',evidence.signature_message('manifest',challenge,md)))
        common.update(challenge=challenge,issued=1002,expires=1062)
        calls.clear()
        authority=collector.ScopedCollectorAuthority(self.receipt,self.manifest,scope_path,
            adapter=Adapter(),claim_challenge=claim,sign=lambda m,timeout:sign('transport',m,timeout=timeout),**common)
        observation,raw=collector.collect_authenticated_transcript(self.receipt,self.manifest,scope_path,
            transport_key=keys['transport'],transport_fingerprint=pins['transport'],exchange=authority,**common)
        publish_trace(raw)
        before_third=ledger.read_bytes()
        def bound_final(value,*args,nonce,timeout):
            with sqlite3.connect(authority_db) as db:
                accepted=db.execute('UPDATE authority SET claimed=1 WHERE challenge=? AND commitment=? AND manifest=? AND observation=? AND issued=? AND expires=? AND claimed=0',(value,*args)).rowcount==1
            return sign('checkpoint-next',session.final_claim_message(value,*args,nonce),timeout=timeout) if accepted else b''
        third_trust=dict(claim_final=bound_final,claim_authority_key=next_public,claim_authority_fingerprint=next_pin)
        with patch.object(evidence,'compare_authenticated') as verifier:
            with self.assertRaises(ValueError):consume(**third_trust)
            verifier.assert_not_called()
        ledger.write_bytes(before_third)
        def bound_lost(statement,*,nonce,purpose,timeout):
            self.assertEqual(purpose,'retain')
            value=archive.parse_checkpoint(statement)
            self.assertEqual(value['schema'],2)
            self.assertEqual(value['issuance_commitment'],issued_commitment)
            original=value['claim_ack']
            archive.verify_historical_claim(value['context'],original,authority_key=next_public,
                authority_fingerprint=next_pin,expected_nonce=original['nonce'],
                expected_transport_fingerprint=pins['transport'])
            with sqlite3.connect(authority_db) as db:
                self.assertEqual(db.execute('UPDATE authority SET checkpoint=? WHERE challenge=? AND commitment=? AND claimed=1 AND checkpoint IS NULL',(statement,challenge,issued_commitment)).rowcount,1)
            raise OSError('fixture bound completion lost')
        with self.assertRaisesRegex(OSError,'bound completion lost'):
            consume(archive_dir=destination,retain_final=bound_lost,**third_trust,**next_trust)
        third=destination/(challenge+'.srev')
        third_raw=third.read_bytes()
        with sqlite3.connect(authority_db) as db:
            committed=db.execute('SELECT checkpoint FROM authority WHERE challenge=? AND claimed=1',(challenge,)).fetchone()[0]
        bound=archive.parse_checkpoint(committed)
        original=bound['claim_ack']
        restored=dict(expected_context=bound['context'],expected_sha256=bound['archive_sha256'],
            claim_ack=original,claim_authority_key=next_public,claim_authority_fingerprint=next_pin,
            expected_claim_nonce=original['nonce'])
        def bound_lookup(statement,*,nonce,purpose,timeout):
            with sqlite3.connect(authority_db) as db:
                recorded=db.execute('SELECT checkpoint FROM authority WHERE challenge=? AND claimed=1',(challenge,)).fetchone()
            return sign('checkpoint-next',archive.checkpoint_ack_message(statement,nonce,purpose=purpose),timeout=timeout) if recorded==(statement,) else b''
        reviewed=archive.review(third,**restored,check_final=bound_lookup,**next_trust)
        self.assertEqual(reviewed['completion_statement_schema'],2)
        exact_trust=dict(expected_schema=2,check_final=bound_lookup,**next_trust,
                         claim_authority_key=next_public,claim_authority_fingerprint=next_pin,
                         expected_claim_nonce=original['nonce'])
        exact=archive.review_checkpoint(third,committed,**exact_trust)
        self.assertEqual(exact['checkpoint_statement_sha256'],archive.digest(committed))
        self.assertEqual(exact['completion_statement_schema'],2)
        downgrade=archive.checkpoint_bytes(bound['context'],bound['archive_sha256'])
        with patch.object(evidence,'compare_authenticated') as verify:
            for statement,change in ((downgrade,{}),(committed,{'expected_schema':1}),
                                     (committed,{'claim_authority_key':None}),
                                     (committed,{'expected_claim_nonce':'0'*64})):
                with self.assertRaises(ValueError):archive.review_checkpoint(third,statement,**{**exact_trust,**change})
            verify.assert_not_called()
        self.assertEqual(archive.review_checkpoint(retained,historical_statement,expected_schema=1,
            check_final=rotated_lookup,**next_trust)['checkpoint_statement_sha256'],archive.digest(historical_statement))
        self.assertEqual(reviewed['claim_checkpoint'],'historical_signed_claim_verified')
        self.assertFalse(reviewed['deletion_authorized'])
        self.assertEqual(reviewed['cloud_durability'],'unknown')
        with self.assertRaises(ValueError):
            archive.review(third,**restored)
        with self.assertRaises(ValueError):
            archive.review(third,expected_context=bound['context'],expected_sha256=bound['archive_sha256'],
                check_final=bound_lookup,**next_trust)
        with patch.object(evidence,'verify_signature',wraps=evidence.verify_signature):
            with self.assertRaises(ValueError):
                archive.review(third,**{**restored,'expected_claim_nonce':'0'*64},check_final=bound_lookup,**next_trust)
        ledger.write_bytes(before_third)
        with self.assertRaises(ValueError):
            consume(archive_dir=destination,retain_final=bound_lost,**third_trust,**next_trust)
        self.assertEqual(third.read_bytes(),third_raw)

    def test_missing_or_changed_ciphertext_metadata(self):
        for fault in ('missing', 'duplicate', 'checksum', 'revision', 'size', 'trashed', 'parent', 'name', 'no_checksum'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                seen = copy.deepcopy(self.seen)
                row = seen['files'][2]
                if fault == 'missing': seen['files'].pop()
                elif fault == 'duplicate': seen['files'].append(row)
                elif fault == 'checksum': row['sha256Checksum'] = 'd' * 64
                elif fault == 'revision': row['headRevisionId'] = 'rev2'
                elif fault == 'size': row['size'] = '51'
                elif fault == 'trashed': row['trashed'] = True
                elif fault == 'parent': row['parents'] = ['vault']
                elif fault == 'name': row['name'] = 'different.c9r'
                else: row.pop('sha256Checksum')
                self.check(seen=seen)

    def test_exact_receipt_and_independently_supplied_digest(self):
        for digest in ('manifest_digest', 'observation_digest'):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                self.check(**{digest: '0' * 64})
        self.receipt.write_bytes(self.receipt.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            self.check()

    def test_stale_future_or_precompletion_observation_rejected(self):
        for observed_at in (999, 1021, 1000):
            with self.subTest(observed_at=observed_at), self.assertRaises(ValueError):
                self.check(seen={**self.seen, 'observed_at': observed_at}, max_age=15)

    def test_incomplete_manifest_and_broken_ancestry(self):
        for fault in ('not_complete', 'no_metadata', 'cycle', 'nonfolder_parent'):
            plan = copy.deepcopy(self.plan)
            if fault == 'not_complete': plan['complete_object_set'] = False
            elif fault == 'no_metadata': plan['objects'][3]['role'] = 'ancillary'
            elif fault == 'cycle': plan['objects'][1]['parents'] = ['nested']
            else: plan['objects'][4]['parents'] = ['video']
            seen = {**self.seen, 'files': [{k: v for k, v in row.items() if k != 'role'} for row in plan['objects']]}
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.check(plan=plan, seen=seen)

    @unittest.skipUnless(shutil.which('openssl'), 'OpenSSL CLI needed for independent signature fixture')
    def test_two_pinned_ed25519_producers_and_fresh_challenge(self):
        challenge = '7' * 64
        self.check()
        root = self.receipt.parent
        args = {'challenge': challenge, 'now': 1020}
        for role, path in (('manifest', self.manifest), ('observation', self.observation)):
            private = root / (role + '.pem')
            public = root / (role + '.der')
            signature = root / (role + '.sig')
            message = root / (role + '.message')
            def openssl(*values):
                subprocess.run(['openssl', *map(str, values)], check=True, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            openssl('genpkey', '-algorithm', 'ED25519', '-out', private)
            openssl('pkey', '-in', private, '-pubout', '-outform', 'DER', '-out', public)
            # Independent fixture encoding: do not call signature_message().
            message.write_bytes(b'StreamRec encrypted upload evidence v1\0' + role.encode() + b'\0'
                                + bytes.fromhex(challenge) + hashlib.sha256(path.read_bytes()).digest())
            openssl('pkeyutl', '-sign', '-inkey', private, '-rawin', '-in', message, '-out', signature)
            args.update({role + '_key': public, role + '_fingerprint': hashlib.sha256(public.read_bytes()).hexdigest(),
                         role + '_signature': signature})
        def verify(**overrides):
            return evidence.compare_authenticated(self.receipt, self.manifest, self.observation, **{**args, **overrides})
        self.assertEqual(verify(), {'comparison': 'matched_authenticated_statements', 'objects': 5,
                                   'cloud_durability': 'unknown', 'deletion_authorized': False})
        # The real detached signatures above also drive a persisted, one-time
        # session. Two concurrent verifiers must not both report success.
        ledger = root / 'review.sqlite3'
        pins = (args['manifest_fingerprint'], args['observation_fingerprint'])
        with patch.object(session.secrets,'token_hex',return_value=challenge):
            issued = session.issue(ledger,self.receipt,*pins,now=1000,ttl=60)
        self.assertEqual(issued,{'challenge':challenge,'expires_at':1060})
        session_args={k:v for k,v in args.items() if k.endswith(('_key','_signature'))}
        def consume():
            return session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,now=1020,**session_args)
        barrier=threading.Barrier(2)
        def competitor():
            barrier.wait(3)
            try:return consume()
            except ValueError:return 'rejected'
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(competitor) for _ in range(2)]
            results=[future.result(10) for future in futures]
        self.assertEqual(results.count('rejected'),1)
        self.assertIn(verify(),results)
        with self.assertRaises(ValueError):consume()
        # A signed observation from before issuance fails, and the failed
        # attempt is consumed rather than available for another try.
        late_ledger=root/'late.sqlite3'
        with patch.object(session.secrets,'token_hex',return_value=challenge):
            session.issue(late_ledger,self.receipt,*pins,now=1011,ttl=60)
        for _ in range(2):
            with self.assertRaises(ValueError):
                session.consume(late_ledger,challenge,self.receipt,self.manifest,self.observation,now=1020,**session_args)
        for overrides in ({'challenge': '8' * 64}, {'manifest_fingerprint': '0' * 64},
                          {'manifest_signature': args['observation_signature']},
                          {'observation_key': args['manifest_key'], 'observation_fingerprint': args['manifest_fingerprint']},
                          {'now': 2000}):
            with self.subTest(overrides=tuple(overrides)), self.assertRaises(ValueError):
                verify(**overrides)
        original = self.observation.read_bytes()
        self.observation.write_bytes(original + b' ')
        with self.assertRaises(ValueError):
            verify()
        self.observation.write_bytes(original)
        self.receipt.write_bytes(self.receipt.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            verify()

    def test_bounded_regular_file_reader(self):
        root = self.receipt.parent
        target = root / 'oversized'
        target.write_bytes(b'x' * 65)
        with self.assertRaises(ValueError):
            evidence.read_bytes(target, 64)
        if hasattr(target, 'symlink_to'):
            link = root / 'link'
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                return
            with self.assertRaises(ValueError):
                evidence.read_bytes(link, 128)

    def test_session_ledger_bounds_expiry_and_foreign_database(self):
        root=self.receipt.parent; path=root/'sessions.sqlite3'; pins=('a'*64,'b'*64)
        with patch.object(session,'MAX_SESSIONS',2):
            first=session.issue(path,self.receipt,*pins,now=1000,ttl=10)
            second=session.issue(path,self.receipt,*pins,now=1001,ttl=10)
            self.assertNotEqual(first['challenge'],second['challenge'])
            with self.assertRaises(ValueError):session.issue(path,self.receipt,*pins,now=1002)
        dummy=dict(manifest_key=self.manifest,manifest_signature=self.manifest,
                   observation_key=self.observation,observation_signature=self.observation)
        for now in (999,1011):
            with self.assertRaises(ValueError):
                session.consume(path,first['challenge'],self.receipt,self.manifest,self.observation,now=now,**dummy)
        # No signature verification on expired/backward clock, nor mutation of
        # a different private database supplied accidentally.
        foreign=root/'foreign.sqlite3'
        with sqlite3.connect(foreign) as db:db.execute('CREATE TABLE fixture (id INTEGER)')
        foreign.chmod(0o600); before=foreign.read_bytes()
        with self.assertRaises(ValueError):session.issue(foreign,self.receipt,*pins,now=1000)
        self.assertEqual(foreign.read_bytes(),before)
        with self.assertRaises(ValueError):session.issue(path,self.receipt,pins[0],pins[0],now=1000)
        # Claim failures must consume a challenge even if verification never
        # finishes or the input files change.
        with patch.object(evidence,'compare_authenticated',side_effect=OSError('fixture')) as compare:
            with self.assertRaises(OSError):
                session.consume(path,second['challenge'],self.receipt,self.manifest,self.observation,now=1002,**dummy)
            with self.assertRaises(ValueError):
                session.consume(path,second['challenge'],self.receipt,self.manifest,self.observation,now=1002,**dummy)
            compare.assert_called_once()
            self.assertEqual(compare.call_args.kwargs['expected_receipt_digest'],hashlib.sha256(self.receipt.read_bytes()).hexdigest())

    def test_session_monotonic_deadline_burns_claim_even_if_wall_clock_stalls(self):
        path=self.receipt.parent/'elapsed.sqlite3'
        issued=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=10)
        dummy=dict(manifest_key=self.manifest,manifest_signature=self.manifest,
                   observation_key=self.observation,observation_signature=self.observation)
        elapsed=[0.]
        def slow_verify(*args,**kwargs):
            elapsed[0]=9.
            return {'comparison':'fixture'}
        with patch.object(session.time,'time',return_value=1002), \
             patch.object(session.time,'monotonic',side_effect=lambda:elapsed[0]), \
             patch.object(evidence,'compare_authenticated',side_effect=slow_verify) as compare:
            with self.assertRaises(ValueError):
                session.consume(path,issued['challenge'],self.receipt,self.manifest,self.observation,**dummy)
            with self.assertRaises(ValueError):
                session.consume(path,issued['challenge'],self.receipt,self.manifest,self.observation,**dummy)
            compare.assert_called_once()

    def test_independent_final_claim_survives_local_ledger_rollback(self):
        root=self.receipt.parent
        path=root/'local.sqlite3'; scope_path=root/'scope.json'
        scope={'schema':2,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector','mapping_profile_sha256':'c'*64,
               'receipt_sha256':self.plan['receipt_sha256'],'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64},
               'object_set_sha256':evidence.object_set_commitment(self.plan['objects']),'collector_key_sha256':'b'*64}
        self.write(scope_path,scope)
        pins=('a'*64,'b'*64)
        issued=session.issue(path,self.receipt,*pins,now=1000,ttl=30,scope_path=scope_path,
                             require_independent_claim=True)
        challenge=issued['challenge']; snapshot=path.read_bytes()
        dummy=dict(manifest_key=self.manifest,manifest_signature=self.manifest,
                   observation_key=self.observation,observation_signature=self.observation,
                   now=1010,scope_path=scope_path)
        authority=root/'independent.sqlite3'
        with sqlite3.connect(authority) as db:
            db.execute('CREATE TABLE claims(challenge TEXT PRIMARY KEY, commitment TEXT NOT NULL)')
        def claim(value,commitment,manifest_pin,observation_pin,issued_at,expires,*,timeout):
            self.assertEqual((value,manifest_pin,observation_pin,issued_at,expires),
                             (challenge,*pins,1000,1030))
            self.assertTrue(commitment.startswith('v3:'))
            self.assertGreater(timeout,0);self.assertLessEqual(timeout,5)
            with sqlite3.connect(authority) as db:
                return db.execute('INSERT OR IGNORE INTO claims VALUES (?,?)',(value,commitment)).rowcount==1
        def consume(**kw):
            return session.consume(path,challenge,self.receipt,self.manifest,self.observation,**{**dummy,**kw})
        with patch.object(evidence,'compare_authenticated',return_value={'comparison':'fixture'}) as verify:
            # No silent fallback if the caller forgets the external authority.
            with self.assertRaises(ValueError):consume()
            verify.assert_not_called()
            path.write_bytes(snapshot)
            self.assertEqual(consume(claim_final=claim),{'comparison':'fixture'})
            path.write_bytes(snapshot)
            with self.assertRaises(ValueError):consume(claim_final=claim)
            verify.assert_called_once()
            path.write_bytes(snapshot)
            # Even a truthy response is not an authenticated successful claim.
            with self.assertRaises(ValueError):consume(claim_final=lambda *a,**kw:1)
            verify.assert_called_once()
        with sqlite3.connect(authority) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM claims').fetchone(),(1,))

    @unittest.skipUnless(os.name=='posix','ledger inode replacement')
    def test_independent_claim_refuses_replaced_local_ledger(self):
        root=self.receipt.parent;path=root/'replace.sqlite3';scope_path=root/'scope.json'
        scope={'schema':2,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector','mapping_profile_sha256':'c'*64,
               'receipt_sha256':self.plan['receipt_sha256'],'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64},
               'object_set_sha256':evidence.object_set_commitment(self.plan['objects']),'collector_key_sha256':'b'*64}
        self.write(scope_path,scope)
        challenge=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=30,scope_path=scope_path,
                                require_independent_claim=True)['challenge']
        def claim(*args,timeout):
            copy_path=root/'replacement';copy_path.write_bytes(path.read_bytes())
            copy_path.chmod(0o600);copy_path.replace(path)
            return True
        with patch.object(evidence,'compare_authenticated',return_value={'comparison':'fixture'}) as verify:
            with self.assertRaises(ValueError):
                session.consume(path,challenge,self.receipt,self.manifest,self.observation,
                    manifest_key=self.manifest,manifest_signature=self.manifest,
                    observation_key=self.observation,observation_signature=self.observation,
                    now=1010,scope_path=scope_path,claim_final=claim)
            verify.assert_not_called()
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute('SELECT consumed FROM sessions').fetchone(),(1,))

    def test_same_inode_ledger_claim_rollback_is_rejected_before_evidence_reads(self):
        root=self.receipt.parent;path=root/'rollback.sqlite3';scope_path=root/'scope.json'
        scope={'schema':2,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector','mapping_profile_sha256':'c'*64,
               'receipt_sha256':self.plan['receipt_sha256'],'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64},
               'object_set_sha256':evidence.object_set_commitment(self.plan['objects']),'collector_key_sha256':'b'*64}
        self.write(scope_path,scope)
        challenge=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=30,scope_path=scope_path,
                                require_independent_claim=True)['challenge']
        inode=path.stat().st_ino
        claims=[]
        def claim(*args,timeout):
            claims.append(args)
            with sqlite3.connect(path) as db:
                db.execute('UPDATE sessions SET consumed=0 WHERE challenge=?',(challenge,))
            self.assertEqual(path.stat().st_ino,inode)
            return True
        with patch.object(evidence,'compare_authenticated',return_value={'comparison':'fixture'}) as verify:
            with self.assertRaises(ValueError):
                session.consume(path,challenge,self.receipt,self.manifest,self.observation,
                    manifest_key=self.manifest,manifest_signature=self.manifest,
                    observation_key=self.observation,observation_signature=self.observation,
                    now=1010,scope_path=scope_path,claim_final=claim)
            verify.assert_not_called()
        self.assertEqual(len(claims),1)

    def test_ledger_refuses_unexpected_schema_objects_before_claim_and_after_verification(self):
        dummy=dict(manifest_key=self.manifest,manifest_signature=self.manifest,
                   observation_key=self.observation,observation_signature=self.observation)
        for late in (False,True):
            with self.subTest(late=late):
                path=self.receipt.parent/('schema-'+str(late)+'.sqlite3')
                challenge=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=30)['challenge']
                def mutate():
                    with sqlite3.connect(path) as db:
                        db.execute("CREATE TRIGGER unexpected AFTER UPDATE ON sessions BEGIN SELECT 1; END")
                if not late:mutate()
                def compare(*args,**kw):
                    if late:mutate()
                    return {'comparison':'fixture'}
                with patch.object(evidence,'compare_authenticated',side_effect=compare) as verify:
                    with self.assertRaises(ValueError):
                        session.consume(path,challenge,self.receipt,self.manifest,self.observation,now=1010,**dummy)
                    self.assertEqual(verify.call_count,int(late))
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute('SELECT consumed FROM sessions').fetchone(),(int(late),))

    def test_ledger_journal_mode_change_during_verification_is_refused(self):
        path=self.receipt.parent/'mode.sqlite3'
        challenge=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=30)['challenge']
        def change(*args,**kwargs):
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(),('wal',))
            return {'comparison':'fixture'}
        with patch.object(evidence,'compare_authenticated',side_effect=change):
            with self.assertRaises(ValueError):
                session.consume(path,challenge,self.receipt,self.manifest,self.observation,
                    manifest_key=self.manifest,manifest_signature=self.manifest,
                    observation_key=self.observation,observation_signature=self.observation,now=1010)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute('SELECT consumed FROM sessions').fetchone(),(1,))

    def test_local_claim_revoked_during_verification_cannot_report_success(self):
        path=self.receipt.parent/'local.sqlite3'
        challenge=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=30)['challenge']
        def revoke(*args,**kwargs):
            with sqlite3.connect(path) as db:
                db.execute('UPDATE sessions SET consumed=0 WHERE challenge=?',(challenge,))
            return {'comparison':'fixture'}
        with patch.object(evidence,'compare_authenticated',side_effect=revoke):
            with self.assertRaises(ValueError):
                session.consume(path,challenge,self.receipt,self.manifest,self.observation,
                    manifest_key=self.manifest,manifest_signature=self.manifest,
                    observation_key=self.observation,observation_signature=self.observation,now=1010)

    def test_issue_and_claim_budget_includes_slow_durable_operations(self):
        root=self.receipt.parent;path=root/'deadline.sqlite3'
        elapsed=[0.]
        real_read=evidence.read
        def slow_read(*args):
            elapsed[0]=1.0
            return real_read(*args)
        with patch.object(session.time,'time',return_value=1000.5), \
             patch.object(session.time,'monotonic',side_effect=lambda:elapsed[0]), \
             patch.object(evidence,'read',side_effect=slow_read):
            with self.assertRaises(ValueError):
                session.issue(path,self.receipt,'a'*64,'b'*64,ttl=1)
        path=root/'consume.sqlite3'
        issued=session.issue(path,self.receipt,'a'*64,'b'*64,now=1000,ttl=10)
        dummy=dict(manifest_key=self.manifest,manifest_signature=self.manifest,
                   observation_key=self.observation,observation_signature=self.observation)
        elapsed[0]=0
        real_ledger=session.ledger
        from contextlib import contextmanager
        @contextmanager
        def slow_ledger(*args,**kw):
            with real_ledger(*args,**kw) as db:
                yield db
            elapsed[0]=1.0
        with patch.object(session.time,'time',return_value=1009.5), \
             patch.object(session.time,'monotonic',side_effect=lambda:elapsed[0]), \
             patch.object(session,'ledger',slow_ledger), \
             patch.object(evidence,'compare_authenticated') as compare:
            with self.assertRaises(ValueError):
                session.consume(path,issued['challenge'],self.receipt,self.manifest,self.observation,**dummy)
            compare.assert_not_called()
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute('SELECT consumed FROM sessions').fetchone(),(1,))

    @unittest.skipUnless(shutil.which('openssl'), 'OpenSSL CLI needed for independent signature fixture')
    def test_scoped_mapping_and_per_object_observations_fail_closed(self):
        root=self.receipt.parent; ledger=root/'scoped.sqlite3'; scope_path=root/'scope.json'
        scope={'schema':1,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector',
               'mapping_profile_sha256':'c'*64,'receipt_sha256':self.plan['receipt_sha256'],
               'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64}}
        scope_digest=self.write(scope_path,scope)
        plan={**self.plan,'schema':2,'scope_sha256':scope_digest,'namespace_id':scope['namespace_id'],
              'mapping_profile_sha256':scope['mapping_profile_sha256'],
              'mapping':[{'role':'media','plaintext_sha256':'d'*64,'plaintext_bytes':10,'object_ids':['video']},
                         {'role':'metadata','plaintext_sha256':'e'*64,'plaintext_bytes':20,'object_ids':['sidecar']}]}
        seen={**self.seen,'schema':2,'scope_sha256':scope_digest,'namespace_id':scope['namespace_id'],
              'collector_principal':scope['collector_principal'],'collection_method':'drive_v3_files_get',
              'started_at':1005,'files':[dict(row,requested_id=row['id'],http_status=200,observed_at=1007)
                                         for row in self.seen['files']]}
        keys={}; pins=[]
        def openssl(*values):
            subprocess.run(['openssl',*map(str,values)],check=True,timeout=5,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for role in ('manifest','observation'):
            priv=root/(role+'.pem'); pub=root/(role+'.der'); sig=root/(role+'.sig')
            openssl('genpkey','-algorithm','ED25519','-out',priv)
            openssl('pkey','-in',priv,'-pubout','-outform','DER','-out',pub)
            pins.append(hashlib.sha256(pub.read_bytes()).hexdigest())
            keys.update({role+'_key':pub,role+'_signature':sig})
        def attempt(p=plan,o=seen,*,fault=None,issue_scope=scope_path,consume_scope=scope_path):
            issued=session.issue(ledger,self.receipt,*pins,now=1000,ttl=60,scope_path=issue_scope)
            challenge=issued['challenge']; md=self.write(self.manifest,p)
            self.write(self.observation,{**o,'manifest_sha256':md})
            for role,path in (('manifest',self.manifest),('observation',self.observation)):
                message=root/'message'; message.write_bytes(b'StreamRec encrypted upload evidence v1\0'+role.encode()+b'\0'
                    +bytes.fromhex(challenge)+hashlib.sha256(path.read_bytes()).digest())
                openssl('pkeyutl','-sign','-inkey',root/(role+'.pem'),'-rawin','-in',message,'-out',keys[role+'_signature'])
            if fault=='scope':scope_path.write_bytes(scope_path.read_bytes()+b' ')
            try:
                return session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,now=1020,
                                       scope_path=consume_scope,**keys)
            finally:
                # Regardless of outcome, the same claimed session is unusable.
                self.write(scope_path,scope)
                with self.assertRaises(ValueError):
                    session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,now=1020,
                                    scope_path=consume_scope,**keys)
        self.assertEqual(attempt(),{'comparison':'matched_scoped_authenticated_statements','objects':5,
                                    'cloud_durability':'unknown','deletion_authorized':False})
        for fault in ('scope','missing_scope','downgrade','wrong_namespace','wrong_principal','mapping_profile',
                      'wrong_plain_hash','wrong_plain_size','swapped_ids','duplicate_ids','missing_id',
                      'stale_row','future_row','bad_status','wrong_requested_id','early_collection'):
            p=copy.deepcopy(plan);o=copy.deepcopy(seen); kw={}
            if fault=='scope':kw['fault']='scope'
            elif fault=='missing_scope':kw['consume_scope']=None
            elif fault=='downgrade':p['schema']=o['schema']=1
            elif fault=='wrong_namespace':o['namespace_id']='other'
            elif fault=='wrong_principal':o['collector_principal']='other'
            elif fault=='mapping_profile':p['mapping_profile_sha256']='0'*64
            elif fault=='wrong_plain_hash':p['mapping'][0]['plaintext_sha256']='0'*64
            elif fault=='wrong_plain_size':p['mapping'][0]['plaintext_bytes']=11
            elif fault=='swapped_ids':p['mapping'][0]['object_ids']=['sidecar']
            elif fault=='duplicate_ids':p['mapping'][0]['object_ids']=['video','video']
            elif fault=='missing_id':p['mapping'][0]['object_ids']=[]
            elif fault=='stale_row':o['files'][0]['observed_at']=1004
            elif fault=='future_row':o['files'][0]['observed_at']=1011
            elif fault=='bad_status':o['files'][0]['http_status']=403
            elif fault=='wrong_requested_id':o['files'][0]['requested_id']='other'
            elif fault=='early_collection':o['started_at']=999
            with self.subTest(fault=fault),self.assertRaises(ValueError):attempt(p,o,**kw)
        # Legacy session can't accept scoped input, even when signed correctly.
        with self.assertRaises(ValueError):attempt(issue_scope=None)

    @unittest.skipUnless(shutil.which('openssl'), 'OpenSSL CLI needed for independent signature fixture')
    def test_collector_adapter_authenticates_manifest_before_metadata_and_fences_identity(self):
        root=self.receipt.parent; scope_path=root/'scope.json'; ledger=root/'collector.sqlite3'
        scope={'schema':1,'provider':'google_drive_v3','namespace_id':'fixture_namespace',
               'root_id':'vault','collector_principal':'fixture_collector','mapping_profile_sha256':'c'*64,
               'receipt_sha256':self.plan['receipt_sha256'],'plaintext_sha256':{'media':'d'*64,'metadata':'e'*64}}
        scope_digest=self.write(scope_path,scope)
        plan={**self.plan,'schema':2,'scope_sha256':scope_digest,'namespace_id':scope['namespace_id'],
              'mapping_profile_sha256':scope['mapping_profile_sha256'],
              'mapping':[{'role':'media','plaintext_sha256':'d'*64,'plaintext_bytes':10,'object_ids':['video']},
                         {'role':'metadata','plaintext_sha256':'e'*64,'plaintext_bytes':20,'object_ids':['sidecar']}]}
        # Intentionally put a child before its ancestors in the signed file.
        plan['objects']=list(reversed(plan['objects'])); self.write(self.manifest,plan)
        keys={};pins=[]
        def openssl(*values):
            subprocess.run(['openssl',*map(str,values)],check=True,timeout=5,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for role in ('manifest','observation'):
            priv=root/(role+'.pem');pub=root/(role+'.der');sig=root/(role+'.sig')
            openssl('genpkey','-algorithm','ED25519','-out',priv);openssl('pkey','-in',priv,'-pubout','-outform','DER','-out',pub)
            pins.append(hashlib.sha256(pub.read_bytes()).hexdigest());keys.update({role+'_key':pub,role+'_signature':sig})
        challenge=session.issue(ledger,self.receipt,*pins,now=1000,ttl=60,scope_path=scope_path)['challenge']
        def sign(role,path):
            message=root/'message';message.write_bytes(b'StreamRec encrypted upload evidence v1\0'+role.encode()+b'\0'
                +bytes.fromhex(challenge)+hashlib.sha256(path.read_bytes()).digest())
            openssl('pkeyutl','-sign','-inkey',root/(role+'.pem'),'-rawin','-in',message,'-out',keys[role+'_signature'])
        sign('manifest',self.manifest)
        identity={k:scope[k] for k in ('provider','namespace_id','collector_principal')}
        objects={r['id']:evidence.object_fields(r) for r in plan['objects']}
        class Adapter:
            def __init__(self,fault=None):self.calls=[];self.identities=0;self.fault=fault
            def identity(self,*,timeout):
                self.identities+=1
                return {**identity,'collector_principal':'other'} if (self.fault=='identity' or self.fault=='final_identity' and self.identities==2) else dict(identity)
            def metadata(self,object_id,*,fields,timeout):
                self.calls.append(object_id)
                assert fields==collector.FIELDS and 0<timeout<=5
                row={'identity':dict(identity),'requested_id':object_id,'redirected':False,'http_status':200,'file':copy.deepcopy(objects[object_id])}
                if self.fault=='redirect':row['redirected']=True
                if self.fault=='status':row['http_status']=403
                if self.fault=='response_identity':row['identity']['namespace_id']='other'
                if self.fault=='requested_id':row['requested_id']='other'
                if self.fault=='root':row['file']['name']='foreign'
                return row
        def collect(adapter,**overrides):
            args=dict(challenge=challenge,scope_digest=scope_digest,manifest_key=keys['manifest_key'],manifest_fingerprint=pins[0],
                      manifest_signature=keys['manifest_signature'],issued=1000,expires=1060,adapter=adapter,clock=lambda:1010)
            return collector.collect(self.receipt,self.manifest,scope_path,**{**args,**overrides})
        for overrides in ({'manifest_fingerprint':'0'*64},{'challenge':'0'*64},{'scope_digest':'0'*64},{'clock':lambda:1061}):
            adapter=Adapter()
            with self.assertRaises(ValueError):collect(adapter,**overrides)
            self.assertEqual((adapter.identities,adapter.calls),(0,[]))
        for fault in ('identity','redirect','status','response_identity','requested_id','root','final_identity'):
            adapter=Adapter(fault)
            with self.subTest(fault=fault),self.assertRaises(ValueError):collect(adapter)
            self.assertEqual(len(adapter.calls),0 if fault=='identity' else 5 if fault=='final_identity' else 1)
        adapter=Adapter(); elapsed=[0]
        def slow_identity(*,timeout):
            elapsed[0]+=6
            return identity
        adapter.identity=slow_identity
        with self.assertRaises(ValueError):collect(adapter,monotonic=lambda:elapsed[0])
        self.assertEqual(adapter.calls,[])
        # A stalled wall clock must not round the final fractional second
        # up to an extra full second of metadata access.
        adapter=Adapter(); elapsed=[0]
        def fractional_identity(*,timeout):
            self.assertLess(timeout,0.11)
            elapsed[0]+=0.2
            return identity
        adapter.identity=fractional_identity
        with self.assertRaises(ValueError):collect(adapter,clock=lambda:1059.9,monotonic=lambda:elapsed[0])
        self.assertEqual(adapter.calls,[])
        adapter=Adapter();observation=collect(adapter)
        self.assertEqual(adapter.calls[:2],['vault','nested']);self.assertEqual(len(adapter.calls),5)
        self.assertEqual(adapter.identities,2)
        # An independent signing process authenticates every exact request
        # and response. The client possesses only the pinned public key.
        signed_calls=[]; previous=[]
        def exchange(request,*,timeout):
            self.assertTrue(0<timeout<=5)
            decoded=json.loads(request);signed_calls.append(decoded)
            self.assertEqual(decoded['challenge'],challenge);self.assertEqual(decoded['scope_sha256'],scope_digest)
            if decoded['method']=='identity':response=identity
            else:
                self.assertEqual(decoded['fields'],list(collector.FIELDS))
                oid=decoded['object_id'];response={'identity':identity,'requested_id':oid,'redirected':False,'http_status':200,'file':objects[oid]}
            raw=json.dumps(response,separators=(',',':')).encode()
            message=root/'transport-message';message.write_bytes(collector.response_message(request,raw))
            signature=root/'transport-signature'
            openssl('pkeyutl','-sign','-inkey',root/'observation.pem','-rawin','-in',message,'-out',signature)
            reply=signature.read_bytes()+raw;previous.append(reply);return reply
        def authenticated(transport=exchange,**overrides):
            args=dict(challenge=challenge,scope_digest=scope_digest,manifest_key=keys['manifest_key'],manifest_fingerprint=pins[0],
                      manifest_signature=keys['manifest_signature'],issued=1000,expires=1060,clock=lambda:1010,
                      collector_key=keys['observation_key'],collector_fingerprint=pins[1],exchange=transport)
            return collector.collect_authenticated(self.receipt,self.manifest,scope_path,**{**args,**overrides})
        # The authenticated wrapper's scope/key preflight must consume the
        # same elapsed-time budget as signature and provider work.
        elapsed=[0.]
        original_key=evidence.verified_key
        def late_key(*args):
            result=original_key(*args)
            elapsed[0]=.2
            return result
        with patch.object(evidence,'verified_key',side_effect=late_key), \
             patch.object(evidence,'verify_signature',wraps=evidence.verify_signature) as verify:
            with self.assertRaises(ValueError):
                authenticated(clock=lambda:1059.9,monotonic=lambda:elapsed[0])
            verify.assert_not_called()
        self.assertFalse(signed_calls)
        observation=authenticated()
        self.assertEqual(len(signed_calls),13)
        self.assertEqual(len({r['nonce'] for r in signed_calls}),13)
        self.assertEqual([r['object_id'] for r in signed_calls if r['method']=='metadata'][:2],['vault','nested'])
        for transport in (lambda req,timeout:previous[0],lambda req,timeout:exchange(req,timeout=timeout)[:-1]+b'!',
                          lambda req,timeout:b'x'*(collector.MAX_SIGNED_REPLY+65)):
            with self.assertRaises(ValueError):authenticated(transport)
        with self.assertRaises(ValueError):authenticated(collector_fingerprint=pins[0])
        with self.assertRaises(ValueError):authenticated(collector_fingerprint='0'*64)
        # The producer must also reject requests outside the independently
        # validated manifest, even if the caller can generate fresh nonces.
        claim_path=root/'authority-claims.sqlite3'
        with sqlite3.connect(claim_path) as db:
            db.execute('CREATE TABLE claims(challenge TEXT PRIMARY KEY, scope TEXT, manifest TEXT)')
        def claim(challenge_value,scope_value,digest,issued,expires,*,timeout):
            self.assertEqual((challenge_value,scope_value,issued,expires),(challenge,scope_digest,1000,1060))
            self.assertEqual(digest,hashlib.sha256(self.manifest.read_bytes()).hexdigest())
            with sqlite3.connect(claim_path,timeout=timeout) as db:
                db.execute('PRAGMA synchronous=FULL')
                return db.execute('INSERT OR IGNORE INTO claims VALUES (?,?,?)',(challenge_value,scope_value,digest)).rowcount==1
        signing_calls=[]
        def sign_response(message,*,timeout):
            self.assertTrue(message.startswith(b'StreamRec independent collector response v1\0'))
            signing_calls.append(message)
            path=root/'authority-message';path.write_bytes(message)
            return subprocess.check_output(['openssl','pkeyutl','-sign','-inkey',str(root/'observation.pem'),'-rawin','-in',str(path)],timeout=timeout)
        def authority(adapter,**overrides):
            args=dict(challenge=challenge,scope_digest=scope_digest,manifest_key=keys['manifest_key'],manifest_fingerprint=pins[0],
                      manifest_signature=keys['manifest_signature'],issued=1000,expires=1060,clock=lambda:1010,
                      adapter=adapter,claim_challenge=claim,sign=sign_response)
            return collector.ScopedCollectorAuthority(self.receipt,self.manifest,scope_path,**{**args,**overrides})
        elapsed[0]=0.
        with patch.object(evidence,'verified_key',side_effect=late_key), \
             patch.object(evidence,'verify_signature',wraps=evidence.verify_signature) as verify:
            with self.assertRaises(ValueError):
                authority(Adapter(),clock=lambda:1059.9,monotonic=lambda:elapsed[0])
            verify.assert_not_called()
        elapsed[0]=0.
        # A still-valid preflight receives only its remaining fractional
        # deadline, not the default five-second signature allowance.
        def timed_verify(*args,**kw):
            self.assertGreater(kw['timeout'],0)
            self.assertLess(kw['timeout'],.11)
            elapsed[0]=.2
        with patch.object(evidence,'verify_signature',side_effect=timed_verify):
            with self.assertRaises(ValueError):
                authority(Adapter(),clock=lambda:1059.9,monotonic=lambda:elapsed[0])
        for overrides in ({'manifest_fingerprint':'0'*64},{'scope_digest':'0'*64},{'clock':lambda:1061}):
            adapter=Adapter()
            with self.assertRaises(ValueError):authority(adapter,**overrides)
            self.assertEqual((adapter.identities,adapter.calls),(0,[]))
        adapter=Adapter();service=authority(adapter,claim_challenge=lambda *a,**k:False)
        with self.assertRaises(ValueError):authenticated(service)
        self.assertEqual((adapter.identities,adapter.calls,len(signing_calls)),(0,[],0))
        adapter=Adapter();service=authority(adapter,claim_challenge=lambda *a,**k:True)
        foreign=dict(schema=1,challenge=challenge,scope_sha256=scope_digest,nonce='1'*64,method='metadata',object_id='foreign',fields=list(collector.FIELDS))
        with self.assertRaises(ValueError):service(json.dumps(foreign).encode(),timeout=2)
        self.assertEqual((adapter.identities,adapter.calls,len(signing_calls)),(0,[],0))
        with self.assertRaises(ValueError):authenticated(service) # poisoned, no retry
        adapter=Adapter('redirect');service=authority(adapter,claim_challenge=lambda *a,**k:True)
        with self.assertRaises(ValueError):authenticated(service)
        self.assertEqual((adapter.identities,adapter.calls,len(signing_calls)),(1,['vault'],1))
        signing_calls.clear()
        adapter=Adapter();service=authority(adapter)
        observation=authenticated(service)
        self.assertEqual((adapter.identities,len(adapter.calls),len(signing_calls)),(3,10,13))
        # The same challenge cannot be reused after recreating the service.
        adapter=Adapter();restarted=authority(adapter)
        with self.assertRaises(ValueError):authenticated(restarted)
        self.assertEqual((adapter.identities,adapter.calls,len(signing_calls)),(0,[],13))
        # A signed 404 is still incomplete, even if visibility later recovers.
        # A mutation to an object read early is detected by the second sweep.
        for fault in ('missing','changed','late_identity'):
            calls=[]
            def faulty_exchange(request,*,timeout):
                decoded=json.loads(request);calls.append(decoded)
                reply=exchange(request,timeout=timeout)
                raw=json.loads(reply[64:]);changed=False
                if fault=='missing' and decoded.get('object_id')=='video':
                    raw['http_status']=404;changed=True
                if fault=='changed' and decoded.get('object_id')=='sidecar' and sum(r.get('object_id')=='sidecar' for r in calls)==2:
                    raw['file']['headRevisionId']='rev2';changed=True
                if fault=='late_identity' and decoded['method']=='identity' and len(calls)==13:
                    raw['collector_principal']='foreign';changed=True
                if not changed:return reply
                raw=json.dumps(raw).encode();message=root/'transport-message';message.write_bytes(collector.response_message(request,raw))
                signature=root/'transport-signature';openssl('pkeyutl','-sign','-inkey',root/'observation.pem','-rawin','-in',message,'-out',signature)
                return signature.read_bytes()+raw
            with self.subTest(fault=fault),self.assertRaises(ValueError):authenticated(faulty_exchange)
        # Exercise the exact same authenticated collection over a real local
        # IPC boundary. Only synthetic metadata is supplied to the child.
        if hasattr(socket,'SO_PEERCRED'):
            sock=root/'collector.sock';fixture=root/'transport-fixture.json'
            self.write(fixture,{'challenge':challenge,'scope_sha256':scope_digest,'identity':identity,'objects':objects})
            server=r'''
import hashlib,json,os,pathlib,socket,struct,subprocess,sys,tempfile
root=pathlib.Path(sys.argv[1]); data=json.loads((root/'transport-fixture.json').read_text()); nonces=set()
def read(c,n):
    b=bytearray()
    while len(b)<n:
        x=c.recv(n-len(b))
        if not x:raise EOFError()
        b.extend(x)
    return bytes(b)
with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
    server.bind(str(root/'collector.sock'));server.listen(2)
    for _ in range(13):
        with server.accept()[0] as c:
            c.settimeout(3);n=struct.unpack('!I',read(c,4))[0];assert 0<n<=4096
            request=read(c,n);r=json.loads(request)
            assert r['challenge']==data['challenge'] and r['scope_sha256']==data['scope_sha256'] and r['nonce'] not in nonces
            nonces.add(r['nonce']);identity=data['identity']
            if r['method']=='identity':response=identity
            else:
                assert r['method']=='metadata' and r['fields']==['id','name','parents','mimeType','trashed','size','headRevisionId','sha256Checksum']
                oid=r['object_id'];response={'identity':identity,'requested_id':oid,'redirected':False,'http_status':200,'file':data['objects'][oid]}
            raw=json.dumps(response,separators=(',',':')).encode()
            message=b'StreamRec independent collector response v1\0'+hashlib.sha256(request).digest()+hashlib.sha256(raw).digest()
            (root/'child-message').write_bytes(message)
            sig=subprocess.check_output(['openssl','pkeyutl','-sign','-inkey',str(root/'observation.pem'),'-rawin','-in',str(root/'child-message')],timeout=3)
            frame=sig+raw;c.sendall(struct.pack('!I',len(frame))+frame)
'''
            proc=subprocess.Popen([sys.executable,'-c',server,str(root)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+3
                while not sock.exists() and proc.poll() is None and time.monotonic()<deadline:time.sleep(.01)
                self.assertTrue(sock.exists())
                with self.assertRaises(ValueError):authenticated(collector.UnixCollectorExchange(sock,expected_uid=os.getuid()+1))
                observation=authenticated(collector.UnixCollectorExchange(sock,expected_uid=os.getuid()))
                self.assertEqual(proc.wait(timeout=3),0)
            finally:
                if proc.poll() is None:proc.kill();proc.wait(timeout=3)
        self.write(self.observation,observation);sign('observation',self.observation)
        result=session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,scope_path=scope_path,now=1020,**keys)
        self.assertEqual(result,{'comparison':'matched_scoped_authenticated_statements','objects':5,'cloud_durability':'unknown','deletion_authorized':False})
        with self.assertRaises(ValueError):session.consume(ledger,challenge,self.receipt,self.manifest,self.observation,scope_path=scope_path,now=1020,**keys)
