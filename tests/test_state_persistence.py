"""State save coalescing must not starve under sustained recording activity."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import state_store


class TransactionalRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'state.json'
        self.snapshot = {'channels': {}, 'settings': {}, 'recordings': {'r': {'id': 'r'}}}

    def test_application_owner_excludes_child_and_releases_on_abrupt_exit(self):
        import subprocess,sys
        script = """
import os,sys
from pathlib import Path
from state_store import application_owner
try:
    with application_owner(Path(sys.argv[1])):
        os._exit(73)
except RuntimeError:
    os._exit(74)
"""
        def child():
            return subprocess.run([sys.executable,'-B','-c',script,str(self.path)],
                                  timeout=5,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        with state_store.application_owner(self.path) as check:
            check()
            blocked=child()
            self.assertEqual(blocked.returncode,74,blocked.stderr.decode(errors='replace'))
        released=child()
        self.assertEqual(released.returncode,73,released.stderr.decode(errors='replace'))
        # Abrupt process exit must release the OS lock, not the lock name.
        with state_store.application_owner(self.path) as check:check()
        self.assertTrue(self.path.with_suffix('.sqlite3.owner').is_file())

    @unittest.skipUnless(main.os.name=='posix','POSIX replaced lock name fixture')
    def test_application_owner_rejects_replaced_lock_inode(self):
        lock=self.path.with_suffix('.sqlite3.owner')
        with state_store.application_owner(self.path) as check:
            lock.rename(self.path.with_suffix('.original-owner'))
            lock.write_bytes(b'foreign')
            with self.assertRaisesRegex(RuntimeError,'changed'):check()
        self.assertEqual(lock.read_bytes(),b'foreign')

    @unittest.skipUnless(main.os.name=='posix','POSIX directory lock and inode semantics')
    def test_replaced_owner_name_cannot_admit_second_process(self):
        import subprocess,sys
        lock=self.path.with_suffix('.sqlite3.owner')
        with state_store.application_owner(self.path):
            lock.rename(self.path.with_suffix('.original-owner'))
            lock.write_bytes(b'foreign')
            with self.assertRaisesRegex(RuntimeError,'Another application owns'):
                with state_store.application_owner(self.path):
                    self.fail('replacement lock admitted a second owner')
            child=subprocess.run([sys.executable,'-B','-c',
                'from state_store import application_owner;import sys;\nwith application_owner(sys.argv[1]):pass',
                str(self.path)],timeout=5,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            self.assertNotEqual(child.returncode,0)
            self.assertIn(b'Another application owns',child.stderr)
        self.assertEqual(lock.read_bytes(),b'foreign')

    @unittest.skipUnless(main.os.name=='posix','POSIX owner permissions')
    def test_owner_refuses_permission_drift_on_held_lock(self):
        with state_store.application_owner(self.path) as owner:
            lock=self.path.with_suffix('.sqlite3.owner')
            lock.chmod(0o666)
            with self.assertRaises(state_store.OwnerConflict):owner()

    def test_committed_writer_guard_rejects_changed_journal_mode(self):
        import sqlite3
        saved=state_store.save(self.path,self.snapshot)
        with sqlite3.connect(self.path.with_suffix('.sqlite3')) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(),('wal',))
        with self.assertRaises(state_store.SnapshotConflict):
            with state_store.recording_snapshot_guard(self.path,'r',{'id':'r'},saved=saved,
                    field_names=('id',),writer_fence=True):
                self.fail('writer fence accepted WAL mode')

    @unittest.skipUnless(main.os.name=='posix','POSIX database inode replacement')
    def test_owner_rejects_same_revision_database_replacement(self):
        state_store.save(self.path,self.snapshot)
        db=self.path.with_suffix('.sqlite3')
        with state_store.application_owner(self.path) as check:
            check()
            replacement=db.with_suffix('.copy')
            replacement.write_bytes(db.read_bytes())
            replacement.replace(db)
            with self.assertRaises(state_store.OwnerConflict):
                check()

    def removal_fixture(self, phase='prepared'):
        import copy
        data=copy.deepcopy(self.snapshot)
        data['recordings']['r'].update(
            backup_removal=dict(schema=1,attempt='1'*32,mode='full',phase=phase,
                path=str(self.path.parent/'sample.mp4'),file=[1,2,13,4,5],parent=[1,7],
                receipt_sha256='2'*64,worker={'schema':1,'instance':'3'*32,'epoch':0},started=1000),
            backup_checksum_required=True)
        return data

    def test_third_checkpoint_detects_matching_rollback_and_independent_prefix(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        self.assertTrue(checkpoint.advance(self.snapshot))
        baseline=checkpoint.tip()
        old_journal=checkpoint.path.read_bytes()
        state_store.save(self.path,self.snapshot)
        self.path.write_text(json.dumps(self.snapshot))
        old_db=self.path.with_suffix('.sqlite3').read_bytes()
        old_export=self.path.read_bytes()
        data=self.removal_fixture()
        self.assertTrue(checkpoint.advance(data))
        state_store.save(self.path,data)
        self.path.write_text(json.dumps(data))
        current=checkpoint.tip()
        self.assertFalse(checkpoint.advance(data))
        reopened=state_store.RemovalCheckpoint(self.path)
        reopened.verify(data);reopened.require_anchor(baseline);reopened.require_anchor(current)
        new_journal=reopened.path.read_bytes()
        reopened.path.unlink()
        # A surviving DB tip cannot silently bootstrap a missing journal.
        with self.assertRaises(state_store.SnapshotConflict):
            state_store.load(self.path,verify=state_store.RemovalCheckpoint(self.path).verify)
        reopened.path.write_bytes(new_journal);reopened.path.chmod(0o600)
        reopened=state_store.RemovalCheckpoint(self.path)
        # Roll back both stores, keeping the distinct journal. Startup must
        # reject, not regenerate either representation or adopt old receipts.
        self.path.with_suffix('.sqlite3').write_bytes(old_db)
        self.path.write_bytes(old_export)
        with self.assertRaises(state_store.SnapshotConflict):
            state_store.load(self.path,verify=reopened.verify)
        self.assertEqual(self.path.read_bytes(),old_export)
        self.assertEqual(self.path.with_suffix('.sqlite3').read_bytes(),old_db)
        # If the third file is also rolled back, only an independent retained
        # anchor detects the lost suffix. This is not protected local storage.
        checkpoint.path.write_bytes(old_journal)
        rolled=state_store.RemovalCheckpoint(self.path)
        rolled.verify(self.snapshot)
        with self.assertRaises(state_store.SnapshotConflict):rolled.require_anchor(current)

    def test_current_anchor_refuses_stale_prefix_and_unconfirmed_suffix(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        baseline=checkpoint.tip()
        data=self.removal_fixture()
        checkpoint.advance(data)
        current=checkpoint.tip()
        for _ in range(2):
            reopened=state_store.RemovalCheckpoint(self.path)
            reopened.require_anchor(baseline)
            reopened.require_current_anchor(current)
            with self.assertRaises(state_store.SnapshotConflict):
                reopened.require_current_anchor(baseline)
        checkpoint.path.write_bytes(checkpoint.path.read_bytes()[:-state_store._REMOVAL_RECORD.size])
        with self.assertRaises(state_store.SnapshotConflict):
            state_store.RemovalCheckpoint(self.path).require_current_anchor(current)

    def test_startup_commits_initial_protected_tip_before_serving_receipts(self):
        data=self.removal_fixture()
        state_store.save(self.path,data)
        self.path.write_text(json.dumps(data))
        for _ in range(2):
            with state_store.application_owner(self.path) as owner:
                checkpoint=state_store.RemovalCheckpoint(self.path)
                with patch.object(main,'STATE_FILE',self.path),patch.object(main,'recordings',{}), \
                     patch.object(main,'channels',{}),patch.object(main,'settings',{}), \
                     patch.object(main,'_maintenance_state',{}),patch.object(main,'_signer_block',None), \
                     patch.object(main,'_state_load_failed',False),patch.object(main,'_state_owner_check',owner), \
                     patch.object(main,'_state_owner_revision',None),patch.object(main,'_state_removal_checkpoint',checkpoint):
                    main._load_state()
                    committed=state_store.load(self.path)
                    checkpoint.require_current_anchor(committed['settings'][state_store.REMOVAL_CHECKPOINT_KEY])
                    self.assertEqual(checkpoint.tip()['sequence'],1)
                    self.assertTrue(main.recordings['r']['backup_checksum_required'])

    def test_checkpoint_tracks_invalidations_before_any_removal_witness(self):
        import copy
        clean=copy.deepcopy(self.snapshot)
        clean['recordings']['r']['backup']={'destination':'fixture:remote','verified_at':1000}
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(clean)
        state_store.save(self.path,clean)
        old_db=self.path.with_suffix('.sqlite3').read_bytes()
        old_export=json.dumps(clean)
        changed=copy.deepcopy(clean)
        changed['recordings']['r'].update(backup_error='negative proof',backup_checksum_required=True)
        self.assertTrue(checkpoint.advance(changed))
        state_store.save(self.path,changed)
        self.path.write_text(json.dumps(changed))
        self.path.with_suffix('.sqlite3').write_bytes(old_db)
        self.path.write_text(old_export)
        with self.assertRaises(state_store.SnapshotConflict):
            state_store.load(self.path,verify=state_store.RemovalCheckpoint(self.path).verify)

    def test_checkpoint_export_must_match_exact_claimed_projection(self):
        import copy
        checkpoint=state_store.RemovalCheckpoint(self.path)
        before=self.removal_fixture()
        before['recordings']['r']['backup_error']='pending'
        checkpoint.advance(before)
        after=copy.deepcopy(before)
        after['recordings']['r']['backup_error']='revoked'
        checkpoint.advance(after)
        # A legitimate earlier export is an exact known prefix.
        self.path.write_text(json.dumps(before))
        state_store.require_removal_continuity(self.path,after,checkpoint=checkpoint)
        for snapshot in (before,after):
            substituted=copy.deepcopy(snapshot)
            substituted['recordings']['r'].pop('backup_checksum_required')
            for escaped in (False,True):
                raw=json.dumps(substituted)
                if escaped:
                    raw=raw.replace('"backup_removal"','"backup_\\u0072emoval"').replace('"_removal_checkpoint"','"_removal_\\u0063heckpoint"')
                self.path.write_text(raw)
                with self.subTest(escaped=escaped,tip=snapshot['settings']),self.assertRaises(state_store.SnapshotConflict):
                    state_store.require_removal_continuity(self.path,after,checkpoint=checkpoint)

    def test_v1_projection_migrates_without_rewriting_chain(self):
        import copy,hashlib
        data=self.removal_fixture()
        review=data['recordings']['r']
        fields=('backup_removal','backup_error','backup_checksum_required','local_removed_at','filepath','backup','backup_copies')
        row=json.dumps(['r',{k:review[k] for k in fields if k in review}],sort_keys=True,separators=(',',':')).encode('ascii')
        projection=hashlib.sha256(b'StreamRec removal projection v1\0'+len(row).to_bytes(4,'big')+row).digest()
        entry=state_store._REMOVAL_RECORD.pack(1,bytes(32),projection)
        old=state_store._REMOVAL_MAGIC+entry
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.path.write_bytes(old);checkpoint.path.chmod(0o600)
        checkpoint=state_store.RemovalCheckpoint(self.path)
        pin=checkpoint.tip()
        data['settings'][state_store.REMOVAL_CHECKPOINT_KEY]=pin
        state_store.save(self.path,data)
        self.path.write_text(json.dumps(data))
        checkpoint.verify(data)
        updated=copy.deepcopy(data)
        state_store.save(self.path,updated,checkpoint=checkpoint)
        self.assertTrue(checkpoint.path.read_bytes().startswith(old))
        self.assertEqual(checkpoint.tip()['sequence'],2)
        checkpoint.require_anchor(pin)
        state_store.require_removal_continuity(self.path,updated,checkpoint=checkpoint)
        state_store.RemovalCheckpoint(self.path).verify(updated)

    def test_checkpoint_bearing_export_does_not_recreate_missing_database(self):
        data=self.removal_fixture()
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(data)
        state_store.save(self.path,data)
        self.path.write_text(json.dumps(data))
        db=self.path.with_suffix('.sqlite3')
        db.unlink()
        with self.assertRaisesRegex(state_store.SnapshotConflict,'database missing'):
            state_store.load(self.path,verify=checkpoint.verify)
        self.assertFalse(db.exists())

    def test_checkpoint_save_refuses_same_revision_revocation_or_stale_cas(self):
        import copy,sqlite3
        data=copy.deepcopy(self.snapshot)
        data['recordings']['r']['backup']={'destination':'fixture:remote'}
        checkpoint=state_store.RemovalCheckpoint(self.path)
        revision=state_store.save(self.path,data,checkpoint=checkpoint)
        raw=checkpoint.path.read_bytes()
        updated=copy.deepcopy(data)
        updated['recordings']['r']['backup_error']='new attempt'
        with self.assertRaisesRegex(state_store.SnapshotConflict,'revision changed'):
            state_store.save(self.path,updated,checkpoint=checkpoint,expected_revision=revision-1)
        self.assertEqual(checkpoint.path.read_bytes(),raw)
        with sqlite3.connect(self.path.with_suffix('.sqlite3')) as db:
            revoked={**data['recordings']['r'],'backup_error':'external invalidation','backup_checksum_required':True}
            db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id='r'",(json.dumps(revoked),))
        with self.assertRaisesRegex(state_store.SnapshotConflict,'differs from metadata'):
            state_store.save(self.path,updated,checkpoint=checkpoint,expected_revision=revision)
        self.assertEqual(checkpoint.path.read_bytes(),raw)
        self.assertEqual(state_store.load(self.path)['recordings']['r'],revoked)

    def test_committed_receipt_comparison_rejects_type_aliases_and_duplicate_keys(self):
        import sqlite3
        data=self.removal_fixture()
        rev=state_store.save(self.path,data)
        rec=data['recordings']['r']
        fields=('backup_removal','backup_checksum_required')
        for changed in (json.dumps(rec).replace('"backup_checksum_required": true','"backup_checksum_required": 1'),
                        json.dumps(rec).replace('"backup_checksum_required": true','"backup_checksum_required": false,"backup_checksum_required": true')):
            with sqlite3.connect(self.path.with_suffix('.sqlite3')) as db:
                db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id='r'",(changed,))
            with self.subTest(changed=changed),self.assertRaises(state_store.SnapshotConflict):
                state_store.require_recording_snapshot(self.path,'r',{k:rec[k] for k in fields},saved=rev,field_names=fields)

    def test_checkpoint_process_exit_after_intent_before_metadata_commit(self):
        import subprocess,sys
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        state_store.save(self.path,self.snapshot)
        fixture=self.path.parent/'intended.json'
        fixture.write_text(json.dumps(self.removal_fixture()))
        script="""
import json,os,sys
from pathlib import Path
from state_store import RemovalCheckpoint,application_owner
p=Path(sys.argv[1])
with application_owner(p):
    c=RemovalCheckpoint(p)
    c.advance(json.loads(Path(sys.argv[2]).read_text()))
    os._exit(73)
"""
        result=subprocess.run([sys.executable,'-B','-c',script,str(self.path),str(fixture)],
                              timeout=5,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        self.assertEqual(result.returncode,73,result.stderr.decode(errors='replace'))
        raw=checkpoint.path.read_bytes()
        for _ in range(2):
            with state_store.application_owner(self.path):
                fresh=state_store.RemovalCheckpoint(self.path)
                with self.assertRaises(state_store.SnapshotConflict):
                    state_store.load(self.path,verify=fresh.verify)
            self.assertEqual(checkpoint.path.read_bytes(),raw)
            self.assertEqual(state_store.load(self.path),self.snapshot)

    def test_full_legacy_checkpoint_extends_without_losing_anchors(self):
        import hashlib
        checkpoint = state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        first = checkpoint.tip()
        previous = bytes.fromhex(first['sha256'])
        magic = state_store._REMOVAL_MAGIC
        with checkpoint.path.open('ab') as stream:
            for sequence in range(2, 65537):
                entry = state_store._REMOVAL_RECORD.pack(sequence, previous, checkpoint.projection)
                stream.write(entry)
                previous = hashlib.sha256(magic + entry).digest()
        full = state_store.RemovalCheckpoint(self.path)
        old = full.tip()
        self.assertEqual(old['sequence'], 65536)
        data = self.removal_fixture()
        self.assertTrue(full.advance(data))
        reopened = state_store.RemovalCheckpoint(self.path)
        reopened.verify(data)
        reopened.require_anchor(first)
        reopened.require_anchor(old)
        self.assertEqual(reopened.tip()['sequence'], 65537)

    def test_checkpoint_refuses_torn_chain_capacity_and_substitution(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        raw=checkpoint.path.read_bytes()
        with patch.object(state_store,'MAX_REMOVAL_CHECKPOINTS',1):
            with self.assertRaises(state_store.SnapshotConflict):
                checkpoint.advance(self.removal_fixture())
        self.assertEqual(checkpoint.path.read_bytes(),raw)
        checkpoint.path.write_bytes(raw+b'!')
        with self.assertRaises(state_store.SnapshotConflict):state_store.RemovalCheckpoint(self.path)
        checkpoint.path.write_bytes(raw)
        fresh=state_store.RemovalCheckpoint(self.path)
        fresh.advance(self.removal_fixture())
        changed=bytearray(fresh.path.read_bytes())
        # Change the first entry's projection; the second predecessor must fail.
        changed[len(raw)-1]^=1
        fresh.path.write_bytes(changed)
        with self.assertRaises(state_store.SnapshotConflict):state_store.RemovalCheckpoint(self.path)
        fresh.path.write_bytes(raw)
        fresh=state_store.RemovalCheckpoint(self.path)
        clone=self.path.parent/'clone'
        clone.write_bytes(raw);clone.chmod(0o600);clone.replace(fresh.path)
        with self.assertRaises(state_store.SnapshotConflict):fresh.check()

    @unittest.skipUnless(main.os.name=='posix','POSIX journal append lock')
    def test_checkpoint_refuses_concurrent_append_lock_without_changing_bytes(self):
        import fcntl
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        raw=checkpoint.path.read_bytes()
        with checkpoint.path.open('rb') as holder:
            fcntl.flock(holder,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(state_store.SnapshotConflict):
                checkpoint.advance(self.removal_fixture())
            self.assertEqual(checkpoint.path.read_bytes(),raw)
        fresh=state_store.RemovalCheckpoint(self.path)
        self.assertTrue(fresh.advance(self.removal_fixture()))

    def test_snapshot_refuses_unauthorized_trigger_before_save(self):
        import sqlite3
        state_store.save(self.path,self.snapshot)
        path=self.path.with_suffix('.sqlite3')
        with sqlite3.connect(path) as db:
            db.execute("CREATE TRIGGER unexpected AFTER INSERT ON entities BEGIN UPDATE entities SET payload='{}' WHERE kind='recordings'; END")
        before=path.read_bytes()
        data={**self.snapshot,'settings':{'fixture':True}}
        with self.assertRaises(state_store.SnapshotConflict):
            state_store.save(self.path,data)
        self.assertEqual(path.read_bytes(),before)

    def test_checkpoint_verification_refuses_replacement_during_projection(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        original=state_store.removal_projection
        raw=checkpoint.path.read_bytes()
        def project(*args,**kwargs):
            result=original(*args,**kwargs)
            clone=checkpoint.path.with_suffix('.clone')
            clone.write_bytes(raw);clone.chmod(0o600);clone.replace(checkpoint.path)
            return result
        with patch.object(state_store,'removal_projection',side_effect=project):
            with self.assertRaises(state_store.SnapshotConflict):
                checkpoint.verify(self.snapshot)

    def test_checkpoint_noop_refuses_changed_name_during_projection(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        original=state_store.removal_projection
        raw=checkpoint.path.read_bytes()
        def project(*args,**kwargs):
            result=original(*args,**kwargs)
            clone=checkpoint.path.with_suffix('.clone')
            clone.write_bytes(raw);clone.chmod(0o600);clone.replace(checkpoint.path)
            return result
        with patch.object(state_store,'removal_projection',side_effect=project):
            with self.assertRaises(state_store.SnapshotConflict):
                checkpoint.advance(self.snapshot)
        self.assertEqual(checkpoint.path.read_bytes(),raw)

    def test_checkpoint_append_refuses_changed_prefix_during_fsync(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        raw=checkpoint.path.read_bytes()
        fsync=state_store.os.fsync
        changed=False
        def corrupt(fd):
            nonlocal changed
            if not changed:
                changed=True
                with checkpoint.path.open('r+b') as stream:
                    stream.seek(len(raw)-1)
                    stream.write(bytes([raw[-1]^1]))
                    stream.flush()
                    fsync(stream.fileno())
            fsync(fd)
        with patch.object(state_store.os,'fsync',side_effect=corrupt):
            with self.assertRaises(state_store.SnapshotConflict):
                checkpoint.advance(self.removal_fixture())
        self.assertTrue(changed)
        self.assertTrue(checkpoint.failed)
        self.assertEqual(len(checkpoint.chain),1)
        damaged=checkpoint.path.read_bytes()
        for _ in range(2):
            with self.assertRaises(state_store.SnapshotConflict):
                state_store.RemovalCheckpoint(self.path)
            self.assertEqual(checkpoint.path.read_bytes(),damaged)

    def test_checkpoint_sync_failure_retains_ambiguous_bytes(self):
        checkpoint=state_store.RemovalCheckpoint(self.path)
        checkpoint.advance(self.snapshot)
        raw=checkpoint.path.read_bytes()
        with patch.object(state_store.os,'fsync',side_effect=OSError('fixture sync')):
            with self.assertRaises(state_store.SnapshotConflict):checkpoint.advance(self.removal_fixture())
        self.assertTrue(checkpoint.path.read_bytes().startswith(raw))
        self.assertGreater(checkpoint.path.stat().st_size,len(raw))
        with self.assertRaises(state_store.SnapshotConflict):checkpoint.advance(self.snapshot)
        with self.assertRaises(state_store.SnapshotConflict):
            state_store.RemovalCheckpoint(self.path).verify(self.snapshot)

    def test_newer_rollback_removal_witness_prevents_startup_overwrite(self):
        import copy
        review=dict(schema=1,attempt='1'*32,mode='full',phase='pending',path=str(self.path.parent/'sample.mp4'),
                    file=[1,2,13,4,5],parent=[1,7],receipt_sha256='2'*64,worker=None,started=1000)
        pending=copy.deepcopy(self.snapshot)
        pending['recordings']['r']['backup_removal']=review
        prepared=copy.deepcopy(pending)
        prepared['recordings']['r']['backup_removal']={**review,'phase':'prepared','worker':{'schema':1,'instance':'3'*32,'epoch':0}}
        state_store.save(self.path,pending)
        self.path.write_text(json.dumps(prepared))
        old=self.path.read_bytes()
        with patch.object(main,'STATE_FILE',self.path),patch.object(main,'recordings',{}),patch.object(main,'channels',{}),patch.object(main,'_state_load_failed',False):
            with self.assertRaisesRegex(RuntimeError,'Metadata database'):
                main._load_state()
            self.assertTrue(main._state_load_failed)
            self.assertEqual(main.recordings,{})
        self.assertEqual(self.path.read_bytes(),old)
        self.assertEqual(state_store.load(self.path),pending)
        # Normal crash ordering is the reverse: SQLite is ahead of export.
        state_store.save(self.path,prepared)
        self.path.write_text(json.dumps(pending))
        state_store.require_removal_continuity(self.path,state_store.load(self.path))
        # A missing recording/witness in an older DB cannot erase the export.
        state_store.save(self.path,self.snapshot)
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            state_store.require_removal_continuity(self.path,state_store.load(self.path))

    def test_migration_does_not_replace_a_concurrently_saved_snapshot(self):
        self.path.write_text(json.dumps(self.snapshot))
        newer = {**self.snapshot, 'recordings': {'new': {'id': 'new'}}}
        read_legacy = state_store._read_legacy

        def read_and_commit(path):
            result = read_legacy(path)
            # Another writer commits between the stable legacy read and migration.
            state_store.save(self.path, newer)
            return result

        with patch.object(state_store, '_read_legacy', side_effect=read_and_commit):
            self.assertEqual(state_store.load(self.path), newer)
        self.assertEqual(state_store.load(self.path), newer)

    def test_job_only_database_migrates_with_same_validation_and_defaults(self):
        job = {'id': 'pending', 'state': 'paused'}
        state_store.write_job(self.path, job)
        self.path.write_text(json.dumps({'recordings': {'r': None}}))
        with self.assertRaises(ValueError):
            state_store.load(self.path)
        with state_store.connect(self.path) as db:
            self.assertIsNone(db.execute('SELECT saved FROM revisions').fetchone())
        self.path.write_text(json.dumps({'recordings': self.snapshot['recordings']}))
        self.assertEqual(state_store.load(self.path), self.snapshot)
        self.assertEqual(state_store.jobs(self.path), [job])

    def test_failed_snapshot_write_preserves_previous_revision_and_jobs(self):
        state_store.save(self.path, self.snapshot)
        job = {'id': 'pending', 'state': 'interrupted'}
        state_store.write_job(self.path, job)
        invalid = {'channels': {'new': {'id': 'new'}}, 'settings': {}, 'recordings': {'r': object()}}
        with self.assertRaises(TypeError):
            state_store.save(self.path, invalid)
        self.assertEqual(state_store.load(self.path), self.snapshot)
        self.assertEqual(state_store.jobs(self.path), [job])

    def test_older_unfinished_jobs_remain_visible_after_history_fills(self):
        unfinished = [{'id': 'paused', 'state': 'paused'}, {'id': 'interrupted', 'state': 'interrupted'}]
        for job in unfinished:
            state_store.write_job(self.path, job)
        for i in range(102):
            state_store.write_job(self.path, {'id': f'finished-{i}', 'state': 'completed' if i % 2 else 'cancelled'})
        jobs = state_store.jobs(self.path)
        self.assertEqual(len(jobs), 102)
        self.assertEqual({j['id'] for j in jobs}, {j['id'] for j in unfinished} | {f'finished-{i}' for i in range(2, 102)})
        self.assertEqual(state_store.jobs(self.path, limit=1), [jobs[0], *jobs[-2:]])


class StatePersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.record = {"id": "r", "status": "recording", "viewer_samples": []}
        for name, value in (
            ("STATE_FILE", self.path),
            ("channels", {}),
            ("recordings", {"r": self.record}),
            ("settings", {}),
            ("_save_state_pending", False),
            ("_save_state_task", None),
            ("_state_export_current", False),
            ("_state_export_proof", None),
            ("_state_load_failed", False),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        task = main._save_state_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_owned_save_refuses_stale_snapshot_after_competing_commit(self):
        with state_store.application_owner(self.path) as owner:
            with patch.object(main, '_state_owner_check', owner), patch.object(main, '_state_owner_revision', None):
                self.assertTrue(main._save_state_sync(durable=True))
                snapshot, revision = state_store.load(self.path, with_revision=True)
                self.assertEqual(revision, main._state_owner_revision)
                snapshot['recordings']['r']['backup_error'] = 'external invalidation'
                state_store.save(self.path, snapshot, expected_revision=revision)
                self.record['backup_error'] = 'stale writer'
                self.assertFalse(main._save_state_sync(durable=True))
                self.assertTrue(main._state_load_failed)
                self.assertFalse(main._state_export_current)
                self.assertEqual(state_store.load(self.path)['recordings']['r']['backup_error'], 'external invalidation')
                with self.assertRaises(state_store.SnapshotConflict):
                    state_store.save(self.path, snapshot, expected_revision=revision)
        with self.assertRaises(state_store.OwnerConflict):
            owner()

    async def test_failed_commit_after_checkpoint_intent_disables_stale_saves(self):
        with state_store.application_owner(self.path) as owner:
            checkpoint=state_store.RemovalCheckpoint(self.path)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                before=state_store.load(self.path)
                self.record['backup_removal']=dict(schema=1,attempt='1'*32,mode='full',phase='pending',
                    path=str(self.path.parent/'sample.mp4'),file=[1,2,13,4,5],parent=[1,7],
                    receipt_sha256='2'*64,worker=None,started=1000)
                with patch.object(state_store,'_save_snapshot',side_effect=OSError('fixture disk failure')):
                    self.assertFalse(main._save_state_sync(durable=True))
                self.assertTrue(main._state_load_failed)
                self.assertFalse(main._save_state_sync(durable=True))
                self.assertEqual(state_store.load(self.path),before)
                with self.assertRaises(state_store.SnapshotConflict):
                    state_store.RemovalCheckpoint(self.path).verify(before)

    def sample(self, seconds):
        self.record["viewer_samples"].append({
            "seconds": seconds, "viewers": 42, "observed_at": 100 + seconds,
        })
        main._save_state()

    def persisted_samples(self):
        return json.loads(self.path.read_text())["recordings"]["r"]["viewer_samples"]

    async def test_compact_export_preserves_unicode_nested_metadata_and_legacy_load(self):
        self.record.update(account_display_name='\u0645\u0631\u062d\u0628\u0627',viewer_samples=[{'seconds':1,'viewers':0}],
                           tags=['quoted "tag"','\U0001f600'],backup={'destination':'fixture:local','signature':[12,34,56]})
        self.assertTrue(main._save_state_sync(durable=True))
        expected=state_store.load(self.path)
        self.assertEqual(json.loads(self.path.read_text(encoding='ascii')),expected)
        legacy=self.path.with_name('legacy.json');legacy.write_bytes(self.path.read_bytes())
        self.assertEqual(state_store.load(legacy),expected)

    async def test_partial_serialization_does_not_replace_previous_export(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old=self.path.read_bytes()
        with self.assertRaises(TypeError):
            main._export_state_json({'channels':{},'settings':{},'recordings':{'r':self.record,'bad':object()}},durable=True)
        self.assertEqual(self.path.read_bytes(),old)
        self.assertEqual(list(self.path.parent.glob('.state-export-*')),[])

    async def test_sqlite_commit_survives_export_failure_and_next_save_repairs_export(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old = self.path.read_bytes()
        self.record['viewer_samples'].append({'seconds': 30, 'viewers': 42})
        with patch.object(Path, 'replace', side_effect=OSError('fixture export failure')), self.assertLogs('streamrec', level='WARNING') as logs:
            self.assertTrue(main._save_state_sync(durable=True))
        self.assertIn('JSON rollback export may be stale', logs.output[0])
        self.assertFalse(main._state_export_current)
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(state_store.load(self.path)['recordings']['r'], self.record)
        self.assertEqual(list(self.path.parent.glob('.state-export-*')), [])
        self.assertTrue(main._save_state_sync(durable=True))
        self.assertTrue(main._state_export_current)
        self.assertEqual(json.loads(self.path.read_text()), state_store.load(self.path))

    async def test_export_replaced_after_rename_never_reports_current(self):
        replace=Path.replace
        def substitute(path,target):
            result=replace(path,target)
            if Path(target)==self.path:
                other=self.path.with_name('external.json')
                other.write_bytes(self.path.read_bytes())
                replace(other,self.path)
            return result
        with patch.object(Path,'replace',autospec=True,side_effect=substitute):
            self.assertTrue(main._save_state_sync(durable=True))
        self.assertFalse(main._state_export_current)
        self.assertIsNone(main._state_export_proof)
        self.assertEqual(state_store.load(self.path)['recordings']['r'],self.record)

    async def test_second_lifespan_refuses_before_loading_or_sweeping(self):
        with state_store.application_owner(self.path):
            with patch.object(main,'_load_state') as load,patch.object(main,'_sweep_orphan_recorders') as sweep:
                with self.assertRaisesRegex(RuntimeError,'Another application owns'):
                    async with main.lifespan(main.app):
                        self.fail('second owner entered lifespan')
            load.assert_not_called();sweep.assert_not_called()

    async def test_sqlite_failure_does_not_replace_export(self):
        self.assertTrue(main._save_state_sync())
        old = self.path.read_bytes()
        self.record['viewer_samples'].append({'seconds': 30, 'viewers': 42})
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')), patch.object(main, '_export_state_json') as export:
            self.assertFalse(main._save_state_sync(durable=True))
        export.assert_not_called()
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(state_store.load(self.path), json.loads(old))

    @unittest.skipIf(main.IS_WINDOWS, 'directory fsync is POSIX-only')
    async def test_directory_fsync_failure_is_not_a_sqlite_commit_failure(self):
        self.assertTrue(main._save_state_sync(durable=True))
        self.record['viewer_samples'].append({'seconds': 30, 'viewers': 42})
        with patch.object(main.os, 'fsync', side_effect=[None, OSError('fixture directory sync failure')]):
            self.assertTrue(main._save_state_sync(durable=True))
        self.assertFalse(main._state_export_current)
        self.assertEqual(state_store.load(self.path)['recordings']['r'], self.record)
        self.assertEqual(list(self.path.parent.glob('.state-export-*')), [])

    async def test_engagement_rolls_back_only_uncommitted_changes(self):
        row = {'start': 0, 'end': 15, 'room_id': '123', 'likes': 3}
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')):
            self.assertFalse(main._persist_engagement_windows(self.record, [row], 'local_signer'))
        self.assertNotIn('engagement_windows', self.record)
        self.assertNotIn('engagement_source', self.record)
        with patch.object(main, '_export_state_json', side_effect=OSError('fixture export failure')):
            self.assertTrue(main._persist_engagement_windows(self.record, [row], 'local_signer'))
        self.assertEqual(state_store.load(self.path)['recordings']['r'], self.record)
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')):
            self.assertFalse(main._persist_engagement_windows(self.record, [{**row, 'start': 15, 'end': 30}], 'local_signer'))
        self.assertEqual(self.record['engagement_windows'], [row])
        self.assertEqual(self.record['engagement_source'], 'local_signer')

    async def test_continuous_updates_cannot_postpone_first_save(self):
        windows = []
        async def sleep(delay):
            windows.append(delay)
            # Simulate more updates arriving during consecutive windows.
            # Finite on purpose: the old quiet-period loop terminates but
            # cannot pass the fixed deadline assertion.
            if len(windows) <= 3:
                self.sample(len(windows) * 30)

        with patch("main.asyncio.sleep", side_effect=sleep):
            self.sample(0)
            await main._save_state_task

        self.assertEqual(windows, [2])
        self.assertEqual([s["seconds"] for s in self.persisted_samples()], [0, 30])
        self.assertFalse(main._save_state_pending)

    async def test_coalesces_each_burst_and_saves_later_updates(self):
        with patch("main.asyncio.sleep") as sleep:
            self.sample(0)
            first_task = main._save_state_task
            self.sample(30)
            self.assertIs(main._save_state_task, first_task)
            await first_task
            self.assertEqual(sleep.await_count, 1)
            self.assertEqual(len(self.persisted_samples()), 2)

            self.sample(60)
            second_task = main._save_state_task
            self.assertIsNot(second_task, first_task)
            self.sample(90)
            await second_task

        self.assertEqual(sleep.await_count, 2)
        self.assertEqual([s["seconds"] for s in self.persisted_samples()], [0, 30, 60, 90])
        self.assertFalse(main._save_state_pending)

    async def test_transient_commit_and_export_failure_retry_latest_dirty_state(self):
        self.assertTrue(main._save_state_sync())
        original_save=state_store.save; original_export=main._export_state_json
        delays=[]; commits=0; exports=0
        def save(*args,**kw):
            nonlocal commits
            commits+=1
            if commits==1:raise OSError('fixture temporary storage failure')
            return original_save(*args,**kw)
        def export(*args,**kw):
            nonlocal exports
            exports+=1
            if exports==1:raise OSError('fixture temporary export failure')
            return original_export(*args,**kw)
        async def sleep(delay):
            delays.append(delay)
            if len(delays)==2:self.sample(30)
        with patch.object(state_store,'save',side_effect=save),patch.object(main,'_export_state_json',side_effect=export), \
             patch.object(main.asyncio,'sleep',side_effect=sleep):
            self.sample(0)
            await main._save_state_task
        self.assertEqual(delays,[2,4,8])
        self.assertEqual(commits,3)
        self.assertEqual(exports,2)
        self.assertEqual([s['seconds'] for s in self.persisted_samples()],[0,30])
        self.assertEqual(json.loads(self.path.read_text()),state_store.load(self.path))
        self.assertFalse(main._save_state_pending)

    async def test_persistent_failure_is_bounded_and_dirty_state_retries_on_next_update(self):
        self.assertTrue(main._save_state_sync())
        with patch.object(main.asyncio,'sleep') as sleep,patch.object(state_store,'save',side_effect=OSError('fixture full disk')) as save:
            self.sample(0)
            await main._save_state_task
            self.assertEqual(save.call_count,5)
            self.assertEqual([c.args[0] for c in sleep.await_args_list],[2,4,8,16,32])
            self.assertTrue(main._save_state_pending)
            self.assertEqual(self.persisted_samples(),[])
        with patch.object(main.asyncio,'sleep'):
            self.sample(30)
            await main._save_state_task
        self.assertEqual([s['seconds'] for s in self.persisted_samples()],[0,30])
        self.assertFalse(main._save_state_pending)

    async def test_unreadable_state_is_not_retried_or_replaced(self):
        with patch.object(main,'_state_load_failed',True),patch.object(main.asyncio,'sleep'), \
             patch.object(main,'_save_state_sync') as save:
            self.sample(0)
            await main._save_state_task
            save.assert_not_called()
        self.assertFalse(self.path.exists())

    @unittest.skipIf(main.IS_WINDOWS, 'local POSIX export identity optimization')
    async def test_redundant_save_reuses_only_exact_unchanged_export(self):
        import sqlite3
        self.assertTrue(main._save_state_sync(durable=True))
        proof=main._state_export_proof
        self.assertIsNotNone(proof)
        with patch.object(main,'_export_state_json',wraps=main._export_state_json) as export:
            self.assertTrue(main._save_state_sync())
            export.assert_not_called()
            self.assertEqual(main._state_export_proof,proof)
            # Dirty flags cannot substitute for comparing the actual snapshot.
            self.record['viewer_samples'].append({'seconds':1,'viewers':2})
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,1)
            self.assertNotEqual(main._state_export_proof[0],proof[0])
            self.assertEqual(json.loads(self.path.read_text()),state_store.load(self.path))
            # A durable request must always perform the established sync path.
            self.assertTrue(main._save_state_sync(durable=True))
            self.assertEqual(export.call_count,2)
            self.assertTrue(export.call_args.kwargs['durable'])
            # Same bytes, different inode; never trust the old export proof.
            clone=self.path.with_name('replacement.json'); clone.write_bytes(self.path.read_bytes());clone.replace(self.path)
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,3)
            self.path.unlink()
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,4)
            # A different DB revision even with equal data cannot be reused.
            data=state_store.load(self.path); state_store.save(self.path,data)
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,5)
            self.assertEqual(json.loads(self.path.read_text()),data)
            # A failed commit invalidates the in-process proof.
            with patch.object(state_store,'save',side_effect=sqlite3.OperationalError('fixture')):
                self.assertFalse(main._save_state_sync())
            self.assertIsNone(main._state_export_proof)
            self.assertTrue(main._save_state_sync())
            self.assertEqual(export.call_count,6)

    @unittest.skipIf(main.IS_WINDOWS, 'local POSIX export identity optimization')
    async def test_reuse_keeps_revision_fence_after_commit(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old=self.path.read_bytes(); original=state_store.save
        competing=state_store.load(self.path)
        competing['settings']['fixture']='competing revision'
        def save(*args,**kw):
            saved=original(*args,**kw)
            original(self.path,competing)
            return saved
        with patch.object(state_store,'save',side_effect=save), \
             patch.object(main,'_export_state_json',wraps=main._export_state_json) as export:
            self.assertTrue(main._save_state_sync())
            export.assert_not_called()
        self.assertFalse(main._state_export_current)
        self.assertIsNone(main._state_export_proof)
        self.assertEqual(self.path.read_bytes(),old)
        self.assertEqual(state_store.load(self.path),competing)
