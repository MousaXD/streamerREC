"""Real signatures, disposable local journal, no provider or production I/O."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import state_store
from scripts import removal_checkpoint_witness as witness


@unittest.skipUnless(shutil.which('openssl'),'OpenSSL signature fixture')
class RemovalCheckpointWitnessTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.checkpoint=state_store.RemovalCheckpoint(self.root/'state.json')
        self.data={'settings':{},'channels':{},'recordings':{}}
        self.checkpoint.advance(self.data)
        self.installation='a'*64
        self.private,self.public,self.pin=self.key('original')
        self.remote=self.checkpoint.tip()

    def key(self,name):
        private=self.root/(name+'.pem');public=self.root/(name+'.der')
        subprocess.run(['openssl','genpkey','-algorithm','ED25519','-out',str(private)],check=True,timeout=5)
        subprocess.run(['openssl','pkey','-in',str(private),'-pubout','-outform','DER','-out',str(public)],check=True,timeout=5)
        return private,public,hashlib.sha256(public.read_bytes()).hexdigest()

    def sign(self,installation,nonce,anchor,private=None):
        message=self.root/'message'
        message.write_bytes(witness.current_tip_message(installation,nonce,anchor))
        return subprocess.check_output(['openssl','pkeyutl','-sign','-inkey',str(private or self.private),
                                        '-rawin','-in',str(message)],timeout=5)

    def lookup(self,installation,*,nonce,timeout):
        self.assertEqual(installation,self.installation)
        self.assertGreater(timeout,0);self.assertLessEqual(timeout,5)
        return {'anchor':dict(self.remote),'signature':self.sign(installation,nonce,self.remote)}

    def require(self,lookup=None,**kwargs):
        options=dict(installation=self.installation,lookup=lookup or self.lookup,
                     authority_key=self.public,authority_fingerprint=self.pin)
        return witness.require_signed_current_tip(self.checkpoint,**{**options,**kwargs})

    def advance(self):
        self.data['recordings']['r']={'id':'r','filepath':'fixture.mp4','bytes':13,'backup_error':'pending'}
        self.checkpoint.advance(self.data)

    def test_fresh_signature_scope_and_replay(self):
        accepted=self.require()
        self.assertEqual(accepted['anchor'],self.remote)
        self.assertIs(accepted['deletion_authorized'],False)
        self.assertEqual(accepted['cloud_durability'],'unknown')
        captured={'anchor':self.remote,'signature':bytes.fromhex(accepted['signature'])}
        with self.assertRaises(ValueError):self.require(lambda *a,**k:captured)
        def wrong_scope(installation,*,nonce,timeout):
            return {'anchor':self.remote,'signature':self.sign('b'*64,nonce,self.remote)}
        with self.assertRaises(ValueError):self.require(wrong_scope)
        for bad in (True,{'anchor':{**self.remote,'sequence':True},'signature':b'x'*64},
                    {'anchor':self.remote,'signature':b'x'*63}):
            with self.assertRaises(ValueError):self.require(lambda *a,**k:bad)

    def test_current_tip_refuses_prefix_and_local_rollback_across_reopens(self):
        original=self.checkpoint.path.read_bytes()
        self.advance()
        with self.assertRaises(state_store.SnapshotConflict):self.require()
        self.remote=self.checkpoint.tip()
        self.require()
        self.checkpoint.path.write_bytes(original)
        for _ in range(2):
            self.checkpoint=state_store.RemovalCheckpoint(self.root/'state.json')
            with self.assertRaises(state_store.SnapshotConflict):self.require()
            self.assertEqual(self.checkpoint.path.read_bytes(),original)

    def test_key_rotation_lost_reply_deadline_and_concurrent_advance(self):
        other,public,pin=self.key('rotated')
        with self.assertRaises(ValueError):self.require(authority_key=public,authority_fingerprint=pin)
        def rotated(installation,*,nonce,timeout):
            return {'anchor':self.remote,'signature':self.sign(installation,nonce,self.remote,other)}
        self.require(rotated,authority_key=public,authority_fingerprint=pin)
        def lost(*args,**kwargs):raise OSError('fixture lost reply')
        with self.assertRaises(OSError):self.require(lost)
        self.require()
        elapsed=[0.0]
        def late(*args,**kwargs):
            result=self.lookup(*args,**kwargs);elapsed[0]=6.0;return result
        with patch.object(witness.time,'monotonic',side_effect=lambda:elapsed[0]),self.assertRaises(ValueError):
            self.require(late)
        def concurrent(*args,**kwargs):
            result=self.lookup(*args,**kwargs);self.advance();return result
        with self.assertRaises(state_store.SnapshotConflict):self.require(concurrent)
