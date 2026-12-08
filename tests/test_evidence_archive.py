"""No provider, production paths or credentials; only private temp fixtures."""
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import evidence_archive as archive
from scripts import upload_evidence_session as session
from scripts import check_encrypted_upload_evidence as evidence
import json


def context():
    return dict(schema=1, challenge='1'*64, receipt_sha256='2'*64, scope_sha256='3'*64,
                manifest_fingerprint='4'*64, observation_fingerprint='5'*64,
                issued=1000, expires=1060, verified_at=1010)


def fixture():
    return {name: b'fixture' for name in archive.LIMITS}


class FramingTests(unittest.TestCase):
    def test_checkpoint_parser_rejects_noncanonical_or_unbound_statement(self):
        statement=archive.checkpoint_bytes(context(),'6'*64)
        parsed=archive.parse_checkpoint(statement)
        self.assertEqual(parsed['context'],context())
        prefix,body=statement.split(b'\0',1)
        for changed in (statement+b' ',prefix+b'\0'+body.replace(b'"schema":1',b'"schema":true',1),
                        prefix+b'\0'+body.replace(b'"archive_sha256":',b'"schema":1,"archive_sha256":',1),
                        prefix+b'\0'+body.replace(parsed['issuance_commitment'].encode(),b'v3:'+b'0'*64),
                        b'foreign'+body):
            with self.subTest(changed=changed[:40]),self.assertRaises(ValueError):
                archive.parse_checkpoint(changed)
            with self.assertRaises(ValueError):
                archive.checkpoint_ack_message(changed,'9'*64,purpose='lookup')

    def test_archive_header_requires_exact_canonical_encoding(self):
        raw=archive.encode(context(),fixture())
        pos=len(archive.MAGIC);size=struct.unpack_from('!I',raw,pos)[0]
        tail=raw[pos+4+size:]
        for header in (json.dumps(context()).encode('ascii'),
                       json.dumps(context(),sort_keys=True,separators=(',',':')).encode('utf-16')):
            changed=archive.MAGIC+struct.pack('!I',len(header))+header+tail
            with self.subTest(header=header[:20]),self.assertRaises(ValueError):
                archive.decode(changed)
        self.assertEqual(archive.decode(raw),(context(),fixture()))

    def test_framing_limits_and_trailing_bytes(self):
        raw=archive.encode(context(),fixture())
        self.assertEqual(archive.decode(raw),(context(),fixture()))
        for bad in (raw[:-1],raw+b'!',b'foreign',
                    archive.MAGIC+struct.pack('!I',archive.HEADER_LIMIT+1)):
            with self.subTest(bad=len(bad)),self.assertRaises(ValueError):archive.decode(bad)
        for value in (True,1000.5,1060):
            with self.assertRaises(ValueError):archive.encode({**context(),'verified_at':value},fixture())
        with self.assertRaises(ValueError):archive.encode(context(),{**fixture(),'manifest_key':b'x'*45})


@unittest.skipUnless(os.name=='posix','pinned local POSIX publication')
class ArchivePublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.ctx=context();self.parts=fixture()
        self.path=self.root/(self.ctx['challenge']+'.srev')
    def publish(self,remaining=lambda:5):
        return archive.publish(self.root,self.ctx,self.parts,remaining)

    def test_invalid_checkpoint_purpose_never_calls_authority(self):
        from unittest.mock import Mock
        publication=self.publish()
        adapter=Mock(return_value=True)
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,self.ctx,publication['sha256'],adapter,lambda:5,purpose='unknown')
        adapter.assert_not_called()

    def test_publication_rejects_context_drift_during_guard(self):
        from contextlib import contextmanager
        @contextmanager
        def guard():
            self.ctx['verified_at']+=1
            yield
        with self.assertRaises(ValueError):
            archive.publish(self.root,self.ctx,self.parts,lambda:5,publication_guard=guard)
        self.assertFalse(self.path.exists())

    def test_snapshot_rejects_earlier_input_replaced_during_later_read(self):
        paths={}
        for name in archive.LIMITS:
            paths[name]=self.root/name;paths[name].write_bytes(b'fixture')
        first=paths[next(iter(paths))]
        original=evidence.read_bytes
        def read(path,limit):
            if path!=first:
                clone=self.root/'clone';clone.write_bytes(b'fixture');clone.replace(first)
            return original(path,limit)
        with patch.object(evidence,'read_bytes',side_effect=read):
            with self.assertRaises(ValueError):archive.snapshot(paths,lambda:5)

    def test_immutable_name_permissions_and_no_overwrite(self):
        result=self.publish()
        raw=archive.read_archive(self.path)
        self.assertEqual(archive.digest(raw),result['sha256'])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o600)
        self.assertEqual(list(self.root.iterdir()),[self.path])
        with self.assertRaises(FileExistsError):self.publish()
        self.assertEqual(archive.read_archive(self.path),raw)
        alias=self.root/'alias'
        os.link(self.path,alias)
        with self.assertRaises(ValueError):archive.read_archive(self.path)
        alias.unlink()
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):archive.read_archive(self.path)

    def test_symlink_and_foreign_file_never_replaced(self):
        foreign=self.root/'foreign';foreign.write_bytes(b'keep')
        self.path.symlink_to(foreign)
        with self.assertRaises(FileExistsError):self.publish()
        with self.assertRaises(OSError):archive.read_archive(self.path)
        self.assertEqual(foreign.read_bytes(),b'keep')
        self.path.unlink()
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):self.publish()
        self.root.chmod(0o700)

    def test_fsync_and_deadline_fences(self):
        fsync=os.fsync
        def fail_file(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):raise OSError('fixture file sync failure')
            fsync(fd)
        with patch.object(archive.os,'fsync',side_effect=fail_file),self.assertRaises(OSError):self.publish()
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.root.iterdir()),[])
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):raise OSError('fixture directory sync failure')
            fsync(fd)
        with patch.object(archive.os,'fsync',side_effect=fail_directory),self.assertRaises(OSError):self.publish()
        self.assertEqual(archive.decode(archive.read_archive(self.path)),(self.ctx,self.parts))
        # A durable-name retry cannot silently overwrite an ambiguous outcome.
        with self.assertRaises(FileExistsError):self.publish()
        self.path.unlink()
        elapsed=[False]
        def late_directory(fd):
            fsync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):elapsed[0]=True
        def remaining():
            if elapsed[0]:raise ValueError('fixture elapsed deadline')
            return 5
        with patch.object(archive.os,'fsync',side_effect=late_directory),self.assertRaises(ValueError):self.publish(remaining)
        self.assertTrue(self.path.exists())

    def test_directory_replacement_during_publication_fails_closed(self):
        # The output is anchored to the opened directory, not the new path.
        original=self.root/'retention';original.mkdir(mode=0o700)
        displaced=self.root/'displaced'
        fsync=os.fsync
        def swap(fd):
            fsync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                original.rename(displaced);original.mkdir(mode=0o700)
        with patch.object(archive.os,'fsync',side_effect=swap),self.assertRaises(ValueError):
            archive.publish(original,self.ctx,self.parts,lambda:5)
        self.assertEqual(list(original.iterdir()),[])
        self.assertTrue((displaced/self.path.name).exists())

    @unittest.skipUnless(sys.platform.startswith('linux'),'Linux descriptor link')
    def test_final_link_cannot_publish_substituted_stage_bytes(self):
        real_link=os.link
        displaced=self.root/'original-stage'
        def substitute(src,dst,*args,**kwargs):
            stage,=self.root.glob('.srev-*')
            stage.rename(displaced)
            stage.write_bytes(b'foreign')
            return real_link(src,dst,*args,**kwargs)
        with patch.object(archive.os,'link',side_effect=substitute),self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(displaced.read_bytes(),archive.encode(self.ctx,self.parts))
        self.assertEqual(next(self.root.glob('.srev-*')).read_bytes(),b'foreign')
        # A failure may leave an ambiguous hardlink, but it must never
        # publish the unrelated substituted inode under the immutable name.
        if self.path.exists():
            self.assertEqual(self.path.read_bytes(),displaced.read_bytes())
            self.assertEqual(self.path.stat().st_ino,displaced.stat().st_ino)

    def test_publication_guard_exit_cannot_acknowledge_replaced_archive(self):
        from contextlib import contextmanager
        @contextmanager
        def guard():
            yield
            clone=self.root/'clone'
            clone.write_bytes(self.path.read_bytes());clone.chmod(0o600);clone.replace(self.path)
        with self.assertRaises(ValueError):
            archive.publish(self.root,self.ctx,self.parts,lambda:5,publication_guard=guard)
        self.assertEqual(self.path.read_bytes(),archive.encode(self.ctx,self.parts))
        with self.assertRaises(FileExistsError):self.publish()

    def test_replaced_staging_name_is_not_removed(self):
        displaced=self.root/'original-stage'
        count=0
        def replace_stage():
            nonlocal count
            count+=1
            if count==2:
                stage,=self.root.glob('.srev-*')
                stage.rename(displaced)
                stage.write_bytes(b'foreign')
            return 5
        with self.assertRaises(ValueError):self.publish(replace_stage)
        foreign,=self.root.glob('.srev-*')
        self.assertEqual(foreign.read_bytes(),b'foreign')
        self.assertTrue(displaced.is_file())
        self.assertFalse(self.path.exists())

    def test_checkpoint_rejects_ambiguous_acknowledgement_or_changed_archive(self):
        published=self.publish()
        sha=published['sha256'];raw=self.path.read_bytes()
        calls=[]
        def adapter(statement,*,timeout):
            calls.append(statement)
            self.assertGreater(timeout,0)
            return True
        archive.confirm_checkpoint(self.path,self.ctx,sha,adapter,lambda:5)
        self.assertEqual(calls,[archive.checkpoint_bytes(self.ctx,sha)])
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,{**self.ctx,'verified_at':1011},sha,adapter,lambda:5)
        self.assertEqual(len(calls),1)
        for bad in (False,1,None,'true'):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                archive.confirm_checkpoint(self.path,self.ctx,sha,lambda *a,**kw:bad,lambda:5)
            self.assertEqual(self.path.read_bytes(),raw)
        # A committed independent checkpoint may lose its acknowledgement.
        committed=[]
        def lost(statement,*,timeout):
            committed.append(statement)
            raise OSError('fixture lost acknowledgement')
        with self.assertRaises(OSError):
            archive.confirm_checkpoint(self.path,self.ctx,sha,lost,lambda:5)
        self.assertEqual(committed,calls)
        self.assertEqual(self.path.read_bytes(),raw)
        elapsed=False
        def remaining():
            if elapsed:raise ValueError('fixture deadline')
            return 5
        def late(*args,**kw):
            nonlocal elapsed
            elapsed=True
            return True
        with self.assertRaisesRegex(ValueError,'deadline'):
            archive.confirm_checkpoint(self.path,self.ctx,sha,late,remaining)
        def tamper(*args,**kw):
            self.path.write_bytes(raw+b'!')
            return True
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,self.ctx,sha,tamper,lambda:5)
        self.assertEqual(self.path.read_bytes(),raw+b'!')
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,self.ctx,sha,adapter,lambda:5)
        self.assertEqual(len(calls),1)

    def test_checkpoint_final_budget_callback_cannot_replace_archive(self):
        publication=self.publish()
        raw=self.path.read_bytes()
        calls=0
        # Final budget callback follows the last pinned archive read.
        def remaining():
            nonlocal calls
            calls+=1
            if calls==4:
                clone=self.root/'clone';clone.write_bytes(raw);clone.chmod(0o600);clone.replace(self.path)
            return 5
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,self.ctx,publication['sha256'],lambda *a,**k:True,remaining)
        self.assertEqual(calls,4)

    def test_checkpoint_rejects_identical_replacement_during_ack(self):
        publication=self.publish()
        raw=self.path.read_bytes()
        replacement=self.root/'replacement'
        def substitute(*args,**kwargs):
            replacement.write_bytes(raw)
            replacement.chmod(0o600)
            replacement.replace(self.path)
            return True
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,self.ctx,publication['sha256'],substitute,lambda:5)
        self.assertEqual(self.path.read_bytes(),raw)

    def test_published_identity_binds_later_completion_admission(self):
        publication,opened=archive.publish(self.root,self.ctx,self.parts,lambda:5,with_identity=True)
        raw=self.path.read_bytes()
        clone=self.root/'copy';clone.write_bytes(raw);clone.chmod(0o600);clone.replace(self.path)
        from unittest.mock import Mock
        adapter=Mock(return_value=True)
        with self.assertRaises(ValueError):
            archive.confirm_checkpoint(self.path,self.ctx,publication['sha256'],adapter,lambda:5,
                                       expected_identity=opened,purpose='retain')
        adapter.assert_not_called()
        with self.assertRaises(ValueError):archive.require_archive_identity(self.path,opened)

    def test_review_rejects_replaced_archive_between_verification_and_lookup(self):
        from unittest.mock import Mock
        parts={**self.parts,'receipt':b'{}','scope':b'{"schema":4}'}
        ctx={**self.ctx,'receipt_sha256':archive.digest(parts['receipt']),
             'scope_sha256':archive.digest(parts['scope'])}
        result=archive.publish(self.root,ctx,parts,lambda:5)
        raw=self.path.read_bytes()
        def verify(*args,**kwargs):
            clone=self.root/'clone';clone.write_bytes(raw);clone.chmod(0o600);clone.replace(self.path)
            return {'cloud_durability':'unknown','deletion_authorized':False}
        lookup=Mock(return_value=True)
        with patch.object(evidence,'compare_authenticated',side_effect=verify):
            with self.assertRaises(ValueError):
                archive.review(self.path,expected_sha256=result['sha256'],expected_context=ctx,check_final=lookup)
        lookup.assert_not_called()
        self.assertEqual(self.path.read_bytes(),raw)

    def test_crash_between_file_sync_and_link_or_link_and_cleanup(self):
        script="""
import os,sys
from pathlib import Path
from scripts import evidence_archive as a
from unittest.mock import patch
root=Path(sys.argv[1])
ctx=dict(schema=1,challenge='1'*64,receipt_sha256='2'*64,scope_sha256='3'*64,
manifest_fingerprint='4'*64,observation_fingerprint='5'*64,issued=1000,expires=1060,verified_at=1010)
link=os.link
def crash(*args,**kwargs):
    if sys.argv[2]=='after':link(*args,**kwargs)
    os._exit(73)
with patch.object(a.os,'link',side_effect=crash):
    a.publish(root,ctx,{name:b'fixture' for name in a.LIMITS},lambda:5)
"""
        for phase in ('before','after'):
            directory=self.root/phase;directory.mkdir(mode=0o700)
            result=subprocess.run([sys.executable,'-B','-c',script,str(directory),phase],timeout=5)
            self.assertEqual(result.returncode,73)
            final=directory/self.path.name
            self.assertEqual(final.exists(),phase=='after')
            self.assertEqual(len(list(directory.glob('.srev-*'))),1)
            if phase=='after':
                # Two-link interrupted publication must not be reported
                # as a completed durable archive. Retain for manual review.
                with self.assertRaises(ValueError):archive.read_archive(final)

    def test_malformed_snapshot_burns_independent_claim_even_after_ledger_rollback(self):
        receipt=self.root/'receipt';receipt.write_text('{}')
        scope=self.root/'scope'
        scope.write_text(json.dumps(dict(schema=4,provider='google_drive_v3',namespace_id='fixture',
            root_id='root',collector_principal='collector',mapping_profile_sha256='1'*64,
            receipt_sha256=evidence.read(receipt)[1],plaintext_sha256={'media':'2'*64,'metadata':'3'*64},
            object_set_sha256='4'*64,collector_key_sha256='5'*64,mapping_sha256='6'*64,
            transport_key_sha256='7'*64)))
        ledger=self.root/'ledger';challenge=session.issue(ledger,receipt,'8'*64,'5'*64,now=1000,
            ttl=60,scope_path=scope,require_independent_claim=True)['challenge']
        snapshot=ledger.read_bytes();claims=set()
        def claim(value,*args,timeout):
            if value in claims:return False
            claims.add(value);return True
        absent=self.root/'absent';completed=[]
        def retain(*args,**kwargs):
            completed.append(args);return True
        def consume():
            return session.consume(ledger,challenge,receipt,absent,absent,manifest_key=absent,
                manifest_signature=absent,observation_key=absent,observation_signature=absent,now=1010,
                scope_path=scope,claim_final=claim,transcript_path=absent,transport_key=absent,
                archive_dir=self.root,retain_final=retain)
        with self.assertRaises((ValueError,OSError)):consume()
        self.assertEqual(claims,{challenge})
        ledger.write_bytes(snapshot)
        with patch.object(archive,'snapshot') as read:
            with self.assertRaises(ValueError):consume()
            read.assert_not_called()
        self.assertFalse(list(self.root.glob('*.srev')))
        self.assertFalse(completed)

    def test_evidence_input_refuses_identical_path_replacement_during_read(self):
        directory=self.root/'inputs';directory.mkdir()
        part=directory/'part';part.write_bytes(b'fixture')
        clone=self.root/'clone';clone.mkdir();(clone/'part').write_bytes(b'fixture')
        original=os.fstat
        changed=[]
        def sample(fd):
            info=original(fd)
            if not changed:
                directory.rename(self.root/'displaced');clone.rename(directory);changed.append(True)
            return info
        with patch.object(evidence.os,'fstat',side_effect=sample):
            with self.assertRaises(ValueError):evidence.read_bytes(part,64)
        self.assertTrue(changed)
        self.assertEqual(part.read_bytes(),b'fixture')

    def test_consume_refuses_archive_replacement_during_final_ledger_sample(self):
        receipt=self.root/'receipt';receipt.write_text('{}')
        scope=self.root/'scope'
        scope.write_text(json.dumps(dict(schema=4,provider='google_drive_v3',namespace_id='fixture',
            root_id='root',collector_principal='collector',mapping_profile_sha256='1'*64,
            receipt_sha256=evidence.read(receipt)[1],plaintext_sha256={'media':'2'*64,'metadata':'3'*64},
            object_set_sha256='4'*64,collector_key_sha256='5'*64,mapping_sha256='6'*64,
            transport_key_sha256='7'*64)))
        ledger=self.root/'ledger'
        challenge=session.issue(ledger,receipt,'8'*64,'5'*64,now=1000,
            ttl=60,scope_path=scope,require_independent_claim=True)['challenge']
        part=self.root/'part';part.write_bytes(b'fixture')
        final=self.root/(challenge+'.srev')
        retained=[];replaced=[]
        original=session._require_session_row
        def retain(*args,**kwargs):
            retained.append(final.read_bytes());return True
        def guard(*args,**kwargs):
            original(*args,**kwargs)
            if retained and not replaced:
                clone=self.root/'replacement';clone.write_bytes(retained[0]);clone.chmod(0o600)
                old=final.stat().st_ino;os.replace(clone,final)
                replaced.append((old,final.stat().st_ino))
        # Isolate publication; real signatures are covered by scope-4 integration.
        with patch.object(evidence,'compare_authenticated',return_value={'comparison':'fixture'}), \
             patch.object(session,'_require_session_row',side_effect=guard):
            with self.assertRaises((ValueError,OSError)):
                session.consume(ledger,challenge,receipt,part,part,manifest_key=part,
                    manifest_signature=part,observation_key=part,observation_signature=part,
                    now=1010,scope_path=scope,claim_final=lambda *a,**k:True,
                    transcript_path=part,transport_key=part,archive_dir=self.root,retain_final=retain)
        self.assertEqual(len(replaced),1)
        self.assertNotEqual(*replaced[0])
        self.assertEqual(final.read_bytes(),retained[0])
