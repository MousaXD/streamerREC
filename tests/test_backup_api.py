import hashlib
import asyncio
import json
import threading
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import main
import state_store
from recording_library import build_library


class BackupApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.media=self.root/'test.mp4';self.media.write_bytes(b'fixture media')
        self.rec={'id':'r1','channel_id':'c1','url':'https://www.tiktok.com/@creator/live','platform':'TikTok','status':'completed','filepath':str(self.media),'filename':'test.mp4','bytes':self.media.stat().st_size,'created_at':100,'account_username':'creator','viewer_samples':[{'seconds':1,'viewers':9}],'like_samples':[{'seconds':1,'total':20,'room_id':'123'}]}
        self.channel={'id':'c1','url':self.rec['url'],'platform':'TikTok','display_name':'Creator','username':'creator'}
        for name,value in [('RECORDINGS_DIR',self.root),('STATE_FILE',self.root/'state.json'),('recordings',{'r1':self.rec}),('channels',{'c1':self.channel}),('settings',{'backup_destination':'gdrive:fixture','backup_auto':False}),('HARDENED',True),('_backup_busy',set()),('_state_load_failed',False),('_state_export_current',False),('_state_export_proof',None)]:
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)
        self.meta=main._backup_metadata(self.rec)
        md5=hashlib.md5(self.media.read_bytes(),usedforsecurity=False).hexdigest()
        self.ref={'destination':'gdrive:fixture','media':'StreamRec/TikTok/creator/r1/'+md5+'/test.mp4','metadata':'StreamRec/TikTok/creator/r1/'+md5+'/recording.json','md5':md5,'bytes':self.media.stat().st_size,'verified_at':123,'signature':main._backup_signature(self.media)}
        payload=json.dumps({'schema':1,'media':self.ref['media'],'md5':md5,'bytes':self.ref['bytes'],'recording':self.meta},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode();self.ref.update(metadata_md5=hashlib.md5(payload,usedforsecurity=False).hexdigest(),metadata_bytes=len(payload))
        self.ref['metadata']=self.ref['media'].rsplit('/',1)[0]+'/recording-'+self.ref['metadata_md5']+'.json'
        self.result={'ref':self.ref,'signature':main._backup_signature(self.media)}

    def mounted_sync_job(self):
        root='/mnt/vault/rec'; identity={'device':64,'inode':2}
        main.settings.update(backup_destination=root, backup_destination_identity=identity,
                             backup_destination_kind='mounted_folder')
        return {'id':'job','action':'sync','state':'running','ids':['r1','r2','r3'],
                'destination':root,'destination_identity':identity,'done':0,'succeeded':0,
                'failed':{},'processed_bytes':0,'mirrors':[]}

    async def test_changed_mount_cancels_before_admitting_any_recording(self):
        job=self.mounted_sync_job()
        for reply in ({'destination':job['destination'],'identity':{'device':64,'inode':88}},
                      RuntimeError('Backup operation failed')):
            with self.subTest(reply=reply):
                job.update(state='running',error=None)
                self.rec['backup']=self.ref
                old=self.rec.copy()
                with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
                     patch.object(main,'call_backup',AsyncMock(side_effect=[reply])) as call, \
                     patch.object(main,'_backup_one',AsyncMock()) as backup:
                    await main._run_backup(job)
                    call.assert_awaited_once_with('validate',timeout=5,destination=job['destination'])
                    backup.assert_not_awaited()
                    self.assertEqual(job['state'],'cancelled')
                    self.assertEqual((job['done'],job['succeeded'],job['failed']), (0,0,{}))
                    self.assertIn('destination',job['error'])
                    self.assertEqual(main._backup_progress['error'],job['error'])
                    self.assertFalse(main._backup_progress['running'])
                self.assertEqual(self.rec,old)
                self.assertTrue(self.media.exists())

    async def test_mid_job_remount_stops_remaining_files_but_file_failure_does_not(self):
        for changed in (True,False):
            with self.subTest(changed=changed):
                job=self.mounted_sync_job()
                main.recordings.update(r2={**self.rec,'id':'r2'},r3={**self.rec,'id':'r3'})
                valid={'destination':job['destination'],'identity':job['destination_identity']}
                after={**valid,'identity':{'device':64,'inode':88}} if changed else valid
                with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
                     patch.object(main,'call_backup',AsyncMock(side_effect=[valid,after])), \
                     patch.object(main,'_backup_one',AsyncMock(side_effect=[None,RuntimeError('File error'),None])) as backup:
                    await main._run_backup(job)
                self.assertEqual(backup.await_count,2 if changed else 3)
                self.assertEqual(job['state'],'cancelled' if changed else 'completed')
                self.assertEqual((job['done'],job['succeeded']), (2,1) if changed else (3,2))
                self.assertEqual(job['failed'],{'r2':'File error'})
                if changed:self.assertEqual(job['error'],main._MOUNT_CHANGED)

    async def test_automatic_sync_does_not_create_jobs_against_changed_mount(self):
        job=self.mounted_sync_job()
        main.settings.update(backup_auto=True)
        with patch.object(main,'_backup_task',None),patch.object(main,'_automatic_backup_ready',return_value=True), \
             patch.object(main,'_backup_interval_elapsed',return_value=True), \
             patch.object(main,'_backup_record_status',return_value='pending'), \
             patch.object(main,'_start_backup') as start, \
             patch.object(main,'call_backup',AsyncMock(return_value={'destination':job['destination'],'identity':{'device':64,'inode':88}})) as call, \
             patch.object(main.asyncio,'sleep',side_effect=[None,None,asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await main._backup_monitor()
            start.assert_not_called()
            self.assertEqual(call.await_count,2)
        # A later healthy validation allows automatic sync without changing
        # authorization or waiting for a failed job to be cleared.
        with patch.object(main,'_backup_task',None),patch.object(main,'_automatic_backup_ready',return_value=True), \
             patch.object(main,'_backup_interval_elapsed',return_value=True), \
             patch.object(main,'_backup_record_status',return_value='pending'), \
             patch.object(main,'_start_backup') as start, \
             patch.object(main,'call_backup',AsyncMock(return_value={'destination':job['destination'],'identity':job['destination_identity']})), \
             patch.object(main.asyncio,'sleep',side_effect=[None,asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await main._backup_monitor()
            start.assert_called_once_with('sync',['r1'],automatic_sync=True,fresh_only=False)

    async def test_mount_warning_clears_only_after_validation_or_configuration_change(self):
        job=self.mounted_sync_job(); current={'device':64,'inode':88}
        valid={'destination':job['destination'],'identity':current}
        with patch.object(main,'_backup_task',None),patch.object(main,'call_backup',AsyncMock(side_effect=[
                valid,RuntimeError('Backup transfer already running; retry after current file'),valid])) as call:
            self.assertEqual(await main.backup_attention(),{'checked':True,'error':main._MOUNT_CHANGED})
            self.assertEqual(await main.backup_attention(),{'checked':False,'error':None})
            main.settings['backup_destination_identity']=current
            self.assertEqual(await main.backup_attention(),{'checked':True,'error':None})
            self.assertEqual(call.await_count,3)
        # A late response to a different saved destination cannot report success.
        async def change_policy(*args,**kwargs):
            main.settings['backup_destination']='/mnt/new-vault'
            return valid
        with patch.object(main,'_backup_task',None),patch.object(main,'call_backup',side_effect=change_policy):
            self.assertEqual(await main.backup_attention(),{'checked':False,'error':None})

    async def test_persistent_vault_refresh_rebinds_mount_not_receipts(self):
        from copy import deepcopy
        job=self.mounted_sync_job()
        old={**job['destination_identity'],'mount_id':11,'marker':'a'*64}
        new={'device':65,'inode':88,'mount_id':22,'marker':'a'*64}
        nested=job['destination']+'/StreamRec'
        old_nested={**old,'inode':3,'marker':'b'*64}
        new_nested={**new,'inode':89,'marker':'b'*64}
        main.settings.update(backup_destination_identity=old,
                             backup_legacy_nested_destination={'destination':nested,'identity':old_nested})
        self.rec['backup']={**self.ref,'destination':nested,'destination_identity':old_nested}
        before=deepcopy(self.rec)
        responses=[{'destination':job['destination'],'identity':new},{'destination':nested,'identity':new_nested}]
        with patch.object(main,'_backup_task',None),patch.object(main,'_backup_operations',set()), \
             patch.object(main,'_backup_progress',{'last_periodic_finished':123}), \
             patch.object(main,'call_backup',AsyncMock(side_effect=responses)):
            self.assertIsNone(await main._refresh_persistent_mount())
            self.assertIsNone(main._backup_progress['last_periodic_finished'])
        self.assertEqual(main.settings['backup_destination_identity'],new)
        self.assertEqual(main.settings['backup_legacy_nested_destination']['identity'],new_nested)
        self.assertEqual(state_store.load(main.STATE_FILE)['settings']['backup_destination_identity'],new)
        self.assertEqual(self.rec,before)
        self.assertEqual(main._backup_record_status(self.rec),'different_destination')
        self.assertTrue(self.media.exists())

    async def test_persistent_vault_rejects_wrong_or_missing_marker_and_nested_swap(self):
        from copy import deepcopy
        job=self.mounted_sync_job()
        old={**job['destination_identity'],'mount_id':11,'marker':'a'*64}
        new={**old,'inode':88,'mount_id':22}
        nested=job['destination']+'/StreamRec'
        old_nested={**old,'inode':3,'marker':'b'*64}
        main.settings.update(backup_destination_identity=old,
                             backup_legacy_nested_destination={'destination':nested,'identity':old_nested})
        before=deepcopy(main.settings)
        for replies in (
            [{'destination':job['destination'],'identity':{**new,'marker':'c'*64}}],
            [{'destination':job['destination'],'identity':{'device':64,'inode':88}}],
            [{'destination':job['destination'],'identity':new},{'destination':nested,'identity':{**new,'marker':'b'*64,'mount_id':23}}],
        ):
            with self.subTest(replies=replies),patch.object(main,'_backup_task',None), \
                 patch.object(main,'_backup_operations',set()),patch.object(main,'_save_state_sync') as save, \
                 patch.object(main,'call_backup',AsyncMock(side_effect=replies)):
                self.assertEqual(await main._refresh_persistent_mount(),main._MOUNT_WRONG_VAULT)
                save.assert_not_called()
                self.assertEqual(main.settings,before)
        self.assertTrue(self.media.exists())

    async def test_shutdown_only_marks_active_automatic_sync_for_retry(self):
        main.settings.update(backup_auto=True)
        socket = self.root / 'worker.sock'
        socket.touch()
        with patch.multiple(main, BACKUP_SOCKET=socket, _backup_task=None, _backup_job=None,
                            _backup_progress={'running':False}, _capture_shutdown=True):
            for state in ('running', 'pausing', 'cancelling'):
                job = self.mounted_sync_job()
                job.update(automatic_sync=True)
                main._backup_job = job
                async def shutdown(*args, **kwargs):
                    job['state'] = state
                    raise asyncio.CancelledError
                with patch.object(main, '_mounted_sync_problem', AsyncMock(return_value=None)), \
                     patch.object(main, '_backup_one', shutdown), self.assertRaises(asyncio.CancelledError):
                    await main._run_backup(job)
                main._backup_job = None
                main._recover_backup_jobs()
                self.assertEqual(main._automatic_backup_ready(), state == 'running')

    async def test_sync_now_and_dashboard_share_incremental_queue(self):
        socket = self.root / 'worker.sock'
        socket.touch()
        current = dict(self.rec, backup=self.ref)
        failed = dict(self.rec, id='failed', backup_error='Offline')
        fresh = dict(self.rec, id='fresh')
        review = dict(self.rec, id='review', backup=self.ref, backup_error=main._UNMANAGED_DELETE_PENDING)
        changed = dict(self.rec, id='changed', backup=self.ref)
        records = {r['id']: r for r in (current, changed, failed, review, fresh)}
        with patch.multiple(main, BACKUP_SOCKET=socket, _backup_task=None, _backup_job=None,
                            recordings=records, _backup_progress={'running':False}), \
             patch.object(main, 'call_backup', AsyncMock(return_value={})), \
             patch.object(main, '_start_backup') as start:
            status = await main.backup_status()
            self.assertEqual([r['sync_category'] for r in status['recordings']],
                             ['current', 'update', 'retry', 'review', 'new'])
            self.assertEqual(main._sync_queue(fresh_only=True), ['fresh'])
            self.assertEqual((await main.backup_sync())['queued'], 3)
            start.assert_called_once_with('sync', ['fresh', 'failed', 'changed'])
            start.reset_mock()
            with patch.object(main, 'recordings', {'r1': current}):
                self.assertEqual((await main.backup_sync())['queued'], 0)
                start.assert_not_called()
            state_store.write_job(main.STATE_FILE, {'id':'older', 'state':'paused'})
            main._backup_job = {'id':'newer', 'state':'completed'}
            self.assertEqual((await main.backup_status())['blocker'], 'review')
            with self.assertRaises(main.HTTPException):
                await main.backup_sync()
            start.assert_not_called()

    async def test_quick_copies_only_skip_sync_in_quick_mode(self):
        self.assertEqual(main._sync_category(self.rec, 'quick_checked', True), 'current')
        self.assertEqual(main._sync_category(self.rec, 'quick_checked', False), 'update')
        self.assertEqual(main._sync_category(self.rec, 'working', True), 'working')
        self.assertEqual(main._sync_category(dict(self.rec, backup_removal={}), 'unverified', True), 'review')

    async def test_restart_replans_automatic_sync_from_live_receipts(self):
        job = self.mounted_sync_job()
        old = {**job['destination_identity'], 'mount_id':11, 'marker':'a'*64}
        new = {**old, 'inode':88, 'mount_id':22}
        main.settings.update(backup_destination_identity=new, backup_auto=True)
        job.update(destination_identity=old, state='interrupted', error=main._RESTART_REVIEW, done=1)
        socket = self.root / 'worker.sock'
        socket.touch()
        with patch.multiple(main, BACKUP_SOCKET=socket, _backup_task=None, _backup_job=None,
                            _backup_progress={'running':False}, _backup_operations=set()), \
             patch.object(main, 'call_backup', AsyncMock(return_value={'destination':job['destination'], 'identity':new})), \
             patch.object(main, '_backup_one', AsyncMock()) as transfer:
            for row in (job, dict(job, automatic_sync=True, state='running'),
                        dict(job, automatic_sync=True, restart_pending=True)):
                state_store.write_job(main.STATE_FILE, row)
                main._backup_job = None
                main._recover_backup_jobs()
                self.assertTrue(main._automatic_backup_ready())
                self.assertEqual(state_store.jobs(main.STATE_FILE)[0]['state'], 'cancelled')
                with patch.object(main.asyncio, 'sleep', side_effect=[None, asyncio.CancelledError]):
                    with self.assertRaises(asyncio.CancelledError):
                        await main._backup_monitor()
                await main._backup_task
                self.assertTrue(main._backup_job['automatic_sync'])
                self.assertEqual(main._backup_job['ids'], ['r1'])
                self.assertEqual(main._backup_job['destination_identity'], new)
            self.assertEqual(transfer.await_count, 3)

    async def test_restart_keeps_review_gates_across_repeated_boots(self):
        job = self.mounted_sync_job()
        identity = {**job['destination_identity'], 'mount_id':11, 'marker':'a'*64}
        main.settings.update(backup_destination_identity=identity, backup_auto=True)
        job.update(destination_identity=identity, automatic_sync=True)
        with patch.multiple(main, _backup_job=None, _backup_progress={}):
            for changes in (dict(state='paused'), dict(state='pausing'), dict(state='cancelling'),
                            dict(automatic_sync=False), dict(action='evict'), dict(action='check'),
                            dict(destination_identity={**identity, 'marker':'b'*64}),
                            dict(mirrors=['other']), dict(state='interrupted', error='journal failed')):
                state_store.write_job(main.STATE_FILE, {**job, **changes})
                for _ in range(2):
                    main._backup_job = None
                    main._recover_backup_jobs()
                    self.assertIn(main._backup_job['state'], ('paused', 'interrupted'))
            main.settings['backup_auto'] = False
            self.assertFalse(main._replan_sync_after_restart(job))

    async def test_persistent_mount_automatic_monitor_reconnects_and_reconciles(self):
        job=self.mounted_sync_job()
        old={**job['destination_identity'],'mount_id':11,'marker':'a'*64}
        new={**old,'inode':88,'mount_id':22}
        main.settings.update(backup_destination_identity=old,backup_auto=True)
        with patch.object(main,'_backup_task',None),patch.object(main,'_backup_operations',set()), \
             patch.object(main,'_backup_progress',{'last_periodic_finished':__import__('time').time()}), \
             patch.object(main,'_automatic_backup_ready',return_value=True), \
             patch.object(main,'_backup_record_status',return_value='different_destination'), \
             patch.object(main,'_start_backup') as start, \
             patch.object(main,'call_backup',AsyncMock(return_value={'destination':job['destination'],'identity':new})), \
             patch.object(main.asyncio,'sleep',side_effect=[None,asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await main._backup_monitor()
            start.assert_called_once_with('sync',['r1'],automatic_sync=True,fresh_only=False)
        self.assertEqual(main.settings['backup_destination_identity'],new)

    async def test_save_destination_enrolls_once_and_preserves_marker_on_subsequent_saves(self):
        job=self.mounted_sync_job(); root=job['destination'];raw=job['destination_identity']
        identity={**raw,'mount_id':11,'marker':'a'*64}
        valid={'destination':root,'identity':raw,'kind':'mounted_folder'}
        enrolled={**valid,'identity':identity}
        with patch.object(main,'_backup_task',None),patch.object(main,'call_backup',AsyncMock(side_effect=[valid,enrolled])) as call:
            with patch.object(main,'backup_status',AsyncMock(return_value={})):
                await main.backup_settings(main.BackupSettingsRequest(destination=root))
            call.assert_any_await('validate',timeout=20,destination=root,enroll_mount=True,expected_identity=raw)
        self.assertEqual(main.settings['backup_destination_identity'],identity)
        wrong={**enrolled,'identity':{**identity,'marker':'b'*64}}
        with patch.object(main,'_backup_task',None),patch.object(main,'call_backup',AsyncMock(side_effect=[wrong,wrong])) as call:
            with self.assertRaises(main.HTTPException):
                await main.backup_settings(main.BackupSettingsRequest(destination=root))
            call.assert_any_await('validate',timeout=20,destination=root,enroll_mount=True,expected_identity=wrong['identity'],expected_marker=identity['marker'])
        self.assertEqual(main.settings['backup_destination_identity'],identity)

    async def test_evict_preserves_recording_metadata_and_library(self):
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertFalse(self.media.exists());self.assertIn('r1',main.recordings)
        self.assertEqual(self.rec['account_username'],'creator');self.assertEqual(self.rec['viewer_samples'][0]['viewers'],9);self.assertEqual(self.rec['like_samples'][0]['total'],20)
        state=json.loads(main.STATE_FILE.read_text());self.assertIn('backup',state['recordings']['r1'])
        result=await main.list_library();a=result['accounts'][0];self.assertEqual((a['recordings'],a['backup_only'],a['local_bytes']),(1,1,0))
        detail=await main.account_recordings(a['id']);self.assertFalse(detail['recordings'][0]['local_available']);self.assertEqual(detail['recordings'][0]['backup_status'],'backup_only')
        with self.assertRaises(main.HTTPException):await main.delete_recording('r1')

    async def test_full_eviction_rejects_worker_restart_or_revocation_after_verification(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        async def call(op,**kw):
            if op=='sync':return self.result
            if op=='verify':return {'verified':True,'proof_identity':ticket}
            self.assertEqual(op,'ping')
            return {'proof_identity':{**ticket,'epoch':4}}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'proof'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())

    async def test_eviction_revoked_during_durable_publication_retains_local(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for quick in (False,True):
            with self.subTest(quick=quick):
                if not self.media.exists():
                    self.media.write_bytes(b'fixture media')
                    self.ref['signature']=main._backup_signature(self.media)
                    self.result['signature']=self.ref['signature']
                self.rec.pop('local_removed_at',None)
                self.rec.pop('backup_checksum_required',None)
                self.rec.pop('backup_error',None)
                if quick:
                    self.assertTrue(main._removal_unresolved(self.rec))
                    self.rec.pop('backup_removal')
                if quick:
                    dest,ref,job=self.quick_removal_fixture()
                    responses={'check_local':{'verified':True,'proof_identity':ticket},'check_fast':{'ref':ref,'proof_identity':ticket}}
                else:
                    dest,job='gdrive:fixture',None
                    responses={'sync':self.result,'verify':{'verified':True,'proof_identity':ticket}}
                revoked=False; pings=[]
                original=main._save_state_sync
                def save(*args,**kwargs):
                    nonlocal revoked
                    result=original(*args,**kwargs)
                    if pings:revoked=True
                    return result
                async def call(op,**kw):
                    if op!='ping':return responses[op]
                    pings.append(op)
                    return {'proof_identity':{**ticket,'epoch':4} if revoked else ticket}
                with patch.object(main,'call_backup',side_effect=call),patch.object(main,'_save_state_sync',side_effect=save):
                    with self.assertRaisesRegex(RuntimeError,'proof'):
                        await main._backup_one(self.rec,dest,'evict',eviction_job=job)
                self.assertTrue(self.media.exists())
                self.assertEqual(len(pings),2)
                state=state_store.load(main.STATE_FILE)['recordings']['r1']
                self.assertTrue(state.get('backup_error') or state.get('backup_checksum_required'))

    async def test_cancelled_eviction_after_publication_persists_unresolved_proof(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        pings=0;entered=asyncio.Event()
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return self.result
            if op=='verify':return {'verified':True,'proof_identity':ticket}
            self.assertEqual(op,'ping')
            pings+=1
            if pings==1:return {'proof_identity':ticket}
            entered.set();await asyncio.Future()
        with patch.object(main,'call_backup',side_effect=call):
            task=asyncio.create_task(main._backup_one(self.rec,'gdrive:fixture','evict'))
            try:
                await asyncio.wait_for(entered.wait(),2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
            finally:
                if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.assertTrue(self.media.exists())
        state=state_store.load(main.STATE_FILE)['recordings']['r1']
        self.assertTrue(state['backup_checksum_required'])
        self.assertIn('proof',state['backup_error'])

    async def test_post_publication_revocation_does_not_invalidate_replacement_receipt(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        pings=0;replacement={**self.ref,'verified_at':999}
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return self.result
            if op=='verify':return {'verified':True,'proof_identity':ticket}
            self.assertEqual(op,'ping')
            pings+=1
            if pings==1:return {'proof_identity':ticket}
            self.rec['backup']=replacement
            return {'proof_identity':{**ticket,'epoch':4}}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'proof'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())
        self.assertIs(self.rec['backup'],replacement)
        self.assertNotIn('backup_error',self.rec)

    async def test_final_eviction_sample_keeps_durable_unresolved_marker(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for quick in (False,True):
            with self.subTest(quick=quick):
                if not self.media.exists():
                    self.media.write_bytes(b'fixture media')
                    self.ref['signature']=main._backup_signature(self.media)
                    self.result['signature']=self.ref['signature']
                self.rec.pop('backup_checksum_required',None)
                self.rec.pop('backup_error',None)
                self.rec.pop('local_removed_at',None)
                if quick:
                    self.assertEqual(self.rec.pop('backup_removal')['phase'],'completed')
                if quick:
                    dest,ref,job=self.quick_removal_fixture()
                    responses={'check_local':{'verified':True,'proof_identity':ticket},'check_fast':{'ref':ref,'proof_identity':ticket}}
                else:
                    dest,job='gdrive:fixture',None
                    responses={'sync':self.result,'verify':{'verified':True,'proof_identity':ticket}}
                pings=0
                async def call(op,**kw):
                    nonlocal pings
                    if op!='ping':return responses[op]
                    pings+=1
                    if pings==2:
                        # Read both persisted representations during the final
                        # await, before any exception/finally cleanup can run.
                        for state in (state_store.load(main.STATE_FILE),json.loads(main.STATE_FILE.read_text())):
                            saved=state['recordings']['r1']
                            self.assertTrue(saved.get('backup_checksum_required') or saved.get('backup_error'))
                            self.assertNotIn('local_removed_at',saved)
                        self.assertTrue(self.media.exists())
                        self.assertFalse(main._quick_removal_ready(self.rec))
                    return {'proof_identity':ticket}
                with patch.object(main,'call_backup',side_effect=call):
                    await main._backup_one(self.rec,dest,'evict',eviction_job=job)
                self.assertFalse(self.media.exists())
                self.assertEqual(pings,2)
                self.assertNotIn('backup_checksum_required',self.rec)
                self.assertNotIn('backup_error',self.rec)
                self.assertIn('local_removed_at',self.rec)

    async def test_eviction_completion_commit_failure_keeps_durable_fence(self):
        original=main._save_state_sync
        def save(*args,**kwargs):
            if not self.media.exists():return False
            return original(*args,**kwargs)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])),patch.object(main,'_save_state_sync',side_effect=save):
            with self.assertRaisesRegex(RuntimeError,'persist'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertFalse(self.media.exists())
        for state in (state_store.load(main.STATE_FILE),json.loads(main.STATE_FILE.read_text())):
            self.assertIs(state['recordings']['r1']['backup_checksum_required'],True)
            self.assertNotIn('local_removed_at',state['recordings']['r1'])
        self.assertIs(self.rec['backup_checksum_required'],True)
        self.assertIsNone(main._backup_playback_policy(self.rec)[0])

    async def test_concurrent_backup_operation_cannot_enter_eviction(self):
        entered=asyncio.Event();release=asyncio.Event()
        async def call(op,**kw):
            if op=='sync':
                entered.set();await release.wait();return self.result
            return {'verified':True}
        with patch.object(main,'call_backup',side_effect=call) as worker:
            task=asyncio.create_task(main._backup_one(self.rec,'gdrive:fixture','evict'))
            try:
                await asyncio.wait_for(entered.wait(),2)
                with self.assertRaisesRegex(RuntimeError,'already owns'):
                    await asyncio.wait_for(main._backup_one(self.rec,'gdrive:fixture','evict'),.2)
                self.assertEqual(worker.await_count,1)
                release.set();await asyncio.wait_for(task,2)
            finally:
                release.set()
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertFalse(self.media.exists())

    @unittest.skipUnless(main.os.name=='posix','POSIX directory durability')
    async def test_eviction_parent_fsync_failure_keeps_unresolved_marker(self):
        import stat
        fsync=main.os.fsync
        def fault(fd):
            if not self.media.exists() and stat.S_ISDIR(main.os.fstat(fd).st_mode):
                raise OSError('fixture removal sync failed')
            return fsync(fd)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])),patch.object(main.os,'fsync',side_effect=fault):
            with self.assertRaisesRegex(OSError,'removal sync failed'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertFalse(self.media.exists())
        self.assertIs(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_checksum_required'],True)
        self.assertNotIn('local_removed_at',self.rec)

    async def test_quick_removal_rejects_mixed_worker_identity_before_publication(self):
        root,ref,job=self.quick_removal_fixture()
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for other in (None,{**ticket,'epoch':4},{**ticket,'instance':'2'*32}):
            with self.subTest(other=other):
                if not self.media.exists():
                    self.media.write_bytes(b'fixture media')
                    self.ref['signature']=main._backup_signature(self.media)
                    root,ref,job=self.quick_removal_fixture()
                self.rec['backup']=ref
                self.rec.pop('backup_error',None)
                self.rec.pop('local_removed_at',None)
                if 'backup_removal' in self.rec:
                    self.assertTrue(main._removal_unresolved(self.rec))
                    self.rec.pop('backup_removal')
                local={'verified':True,'proof_identity':ticket}
                remote={'ref':{**ref,'quick_checked_at':999}}
                replies=[local,remote]
                if other is not None:
                    remote['proof_identity']=other
                    replies.extend([{'proof_identity':other}]*2)
                with patch.object(main,'call_backup',AsyncMock(side_effect=replies)):
                    with self.assertRaisesRegex(RuntimeError,'proof'):
                        await main._backup_one(self.rec,root,'evict',eviction_job=job)
                self.assertTrue(self.media.exists())
                self.assertIs(self.rec['backup'],ref)
                self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_error'],main._EVICTION_PENDING)

    async def test_eviction_crash_before_final_sample_or_completion_keeps_durable_fence(self):
        import copy,subprocess,sys
        script = """
import asyncio,json,os,sys
from pathlib import Path
from unittest.mock import patch
import main
root=Path(sys.argv[1]);phase=sys.argv[2]
fixture=json.loads((root/'fixture.json').read_text())
rec=fixture['record'];ref=fixture['ref'];job=fixture['job'];media=root/'test.mp4'
rec['filepath']=str(media);ref['signature']=main._backup_signature(media)
if job:rec['backup']=ref
main.RECORDINGS_DIR=root;main.STATE_FILE=root/'state.json'
main.recordings={'r1':rec};main.channels={'c1':fixture['channel']};main.settings=fixture['settings'];main.HARDENED=True
main._state_load_failed=False
ticket={'schema':1,'instance':'1'*32,'epoch':3};pings=0
async def call(op,**kw):
    global pings
    if op=='sync':return {'ref':ref,'signature':ref['signature']}
    if op in ('verify','check_local'):return {'verified':True,'proof_identity':ticket}
    if op=='check_fast':return {'ref':ref,'proof_identity':ticket}
    assert op=='ping';pings+=1
    if pings==2 and phase=='sample':os._exit(73)
    return {'proof_identity':ticket}
save=main._save_state_sync
def commit(*args,**kwargs):
    if phase=='completion' and not media.exists():os._exit(74)
    return save(*args,**kwargs)
with main.state_store.application_owner(main.STATE_FILE) as owner:
    main._state_owner_check=owner
    main._state_removal_checkpoint=main.state_store.RemovalCheckpoint(main.STATE_FILE)
    assert main._save_state_sync(durable=True)
    with patch.object(main,'call_backup',side_effect=call),patch.object(main,'_save_state_sync',side_effect=commit):
        asyncio.run(main._backup_one(rec,fixture['destination'],'evict',eviction_job=job))
raise AssertionError('crash point was not reached')
"""
        for quick in (False,True):
            if quick:
                dest,ref,job=self.quick_removal_fixture()
            else:
                dest,ref,job='gdrive:fixture',self.ref,None
            for phase,code in (('sample',73),('completion',74)):
                with self.subTest(quick=quick,phase=phase):
                    root=self.root/('crash-'+str(quick)+'-'+phase);root.mkdir()
                    media=root/'test.mp4';media.write_bytes(b'fixture media')
                    fixture=dict(record=copy.deepcopy(self.rec),ref=ref,job=job,channel=self.channel,
                                 settings=main.settings,destination=dest)
                    (root/'fixture.json').write_text(json.dumps(fixture))
                    child=subprocess.run([sys.executable,'-B','-c',script,str(root),phase],
                                         timeout=10,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                    self.assertEqual(child.returncode,code,child.stderr.decode(errors='replace')[-2000:])
                    self.assertEqual(media.exists(),phase=='sample')
                    for state in (state_store.load(root/'state.json'),json.loads((root/'state.json').read_text())):
                        saved=state['recordings']['r1']
                        self.assertTrue(saved.get('backup_checksum_required') or saved.get('backup_error'))
                        self.assertNotIn('local_removed_at',saved)
                        self.assertEqual(saved['backup']['media'],ref['media'])
                        self.assertEqual(saved['backup_removal']['phase'],'prepared')
                        self.assertEqual(saved['backup_removal']['mode'],'quick' if quick else 'full')
                        self.assertEqual(saved['backup_removal']['worker']['instance'],'1'*32)
                    reconcile = """
import asyncio,json,sys
from pathlib import Path
from unittest.mock import patch
import main,state_store
root=Path(sys.argv[1]);phase=sys.argv[2]
main.RECORDINGS_DIR=root;main.STATE_FILE=root/'state.json'
main.recordings={};main.channels={};main.settings=json.loads((root/'fixture.json').read_text())['settings']
main.HARDENED=True;main._state_load_failed=False
with state_store.application_owner(main.STATE_FILE) as owner:
    main._state_owner_check=owner
    main._state_removal_checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
    main._load_state();rec=main.recordings['r1']
    if phase=='reconciled':
        assert rec['backup_removal']['phase'] in ('reconciled_present','reconciled_absent')
        assert not main._removal_unresolved(rec)
        sys.exit(0)
    assert rec['backup_removal']['phase']=='prepared'
    ticket={'schema':1,'instance':'2'*32,'epoch':0}
    main.settings['backup_fast_mounted_checks']=False
    assert main._save_state_sync(durable=True)
    async def call(op,**kw):
        assert op in ('verify','check_local','check_metadata','ping'),op
        return {'verified':True,'proof_identity':ticket}
    with patch.object(main,'call_backup',side_effect=call):
        asyncio.run(main._backup_one(rec,main.settings['backup_destination'],'check'))
    assert rec['backup_removal']['phase']=='reconciled_'+('present' if (root/'test.mp4').exists() else 'absent')
    assert 'local_removed_at' not in rec
"""
                    for restart in ('fresh','reconciled'):
                        child=subprocess.run([sys.executable,'-B','-c',reconcile,str(root),restart],
                                             timeout=10,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                        self.assertEqual(child.returncode,0,child.stderr.decode(errors='replace')[-2000:])
                        self.assertEqual(media.exists(),phase=='sample')

    @unittest.skipUnless(main.os.name=='posix','checkpoint inode substitution')
    async def test_final_eviction_rejects_replaced_removal_checkpoint(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3};pings=0
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            async def call(op,**kw):
                nonlocal pings
                if op=='sync':return self.result
                if op=='verify':return {'verified':True,'proof_identity':ticket}
                self.assertEqual(op,'ping');pings+=1
                if pings==2:
                    clone=self.root/'checkpoint-copy'
                    clone.write_bytes(checkpoint.path.read_bytes());clone.chmod(0o600);clone.replace(checkpoint.path)
                return {'proof_identity':ticket}
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'call_backup',side_effect=call):
                self.assertTrue(main._save_state_sync(durable=True))
                with self.assertRaises(RuntimeError):
                    await main._backup_one(self.rec,'gdrive:fixture','evict')
                self.assertEqual(pings,2)
                self.assertTrue(main._state_load_failed)
                self.assertFalse(main._save_state_sync(durable=True))
                self.assertIsNone(main._backup_playback_policy(self.rec)[0])
                # Even if the in-memory receipt/index were lost, stale
                # ownership must not permit unrelated destructive cleanup.
                self.rec.pop('backup',None);self.rec.pop('backup_removal',None)
                main.settings.update(backup_destination='',retention_days=1)
                with self.assertRaises(main.HTTPException) as exc:
                    await main.delete_recording('r1')
                self.assertEqual(exc.exception.status_code,503)
                await main._run_retention_cleanup()
                self.assertTrue(self.media.exists())
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        saved=state_store.load(main.STATE_FILE)
        self.assertEqual(saved['recordings']['r1']['backup_removal']['phase'],'prepared')
        state_store.RemovalCheckpoint(main.STATE_FILE).verify(saved)

    async def test_final_eviction_rejects_replaced_rollback_export(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3};pings=0
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return self.result
            if op=='verify':return {'verified':True,'proof_identity':ticket}
            self.assertEqual(op,'ping');pings+=1
            if pings==2:
                # Same content is not the same durable export identity.
                clone=self.root/'external-state.json'
                clone.write_bytes(main.STATE_FILE.read_bytes());clone.replace(main.STATE_FILE)
            return {'proof_identity':ticket}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'rollback export'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(pings,2)
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_verified_eviction_refuses_shared_indexed_path(self):
        main.recordings['other']={**self.rec,'id':'other'}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])) as worker:
            with self.assertRaisesRegex(RuntimeError,'shared'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        worker.assert_not_awaited()
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    @unittest.skipUnless(main.os.name=='posix','hardlink fixture')
    async def test_verified_eviction_refuses_multiple_links(self):
        alias=self.root/'other.mp4';main.os.link(self.media,alias)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])) as worker:
            with self.assertRaisesRegex(RuntimeError,'private regular file'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        worker.assert_not_awaited()
        self.assertEqual(self.media.read_bytes(),alias.read_bytes())

    async def test_final_eviction_refuses_committed_policy_change_at_same_revision(self):
        import sqlite3
        original=main._require_removal_export
        def conflict(*args):
            original(*args)
            with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                db.execute("UPDATE entities SET payload=? WHERE kind='settings' AND id='backup_destination'",
                           (json.dumps('different:fixture'),))
        with patch.object(main,'_require_removal_export',side_effect=conflict), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'Committed removal evidence'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        self.assertEqual(state_store.load(main.STATE_FILE)['settings']['backup_destination'],'different:fixture')
        self.assertTrue(main._state_load_failed)

    async def test_final_eviction_refuses_late_committed_path_alias(self):
        import sqlite3
        original=main._require_removal_export
        def conflict(*args):
            original(*args)
            with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                db.execute("INSERT INTO entities(kind,id,payload) VALUES('recordings','other',?)",
                           (json.dumps({'id':'other','filepath':str(self.media)}),))
        with patch.object(main,'_require_removal_export',side_effect=conflict), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'Committed removal evidence'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        self.assertIn('other',state_store.load(main.STATE_FILE)['recordings'])
        self.assertTrue(main._state_load_failed)

    async def test_final_eviction_refuses_shared_rollback_path(self):
        import io
        original=state_store.write_snapshot_json
        def conflict(state_file,out,*,saved):
            buf=io.StringIO();original(state_file,buf,saved=saved)
            data=json.loads(buf.getvalue())
            if data['recordings']['r1'].get('backup_removal',{}).get('phase')=='prepared':
                data['recordings']['other']={'id':'other','filepath':str(self.media)}
            json.dump(data,out)
        with patch.object(state_store,'write_snapshot_json',side_effect=conflict), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'rollback export'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_queued_eviction_fsync_failure_does_not_claim_retained_media(self):
        import stat
        fsync=main.os.fsync
        def fault(fd):
            if not self.media.exists() and stat.S_ISDIR(main.os.fstat(fd).st_mode):
                raise OSError('fixture removal sync failed')
            return fsync(fd)
        job={'id':'job','state':'running','action':'evict','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])), \
             patch.object(main.os,'fsync',side_effect=fault):
            await main._run_backup(job)
        self.assertFalse(self.media.exists())
        self.assertEqual(job['succeeded'],0)
        self.assertNotIn('local media retained',job['failed']['r1'])
        self.assertIn('reconciliation',job['failed']['r1'])
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'prepared')

    async def test_final_eviction_refuses_same_revision_change_after_export_check(self):
        import sqlite3
        original=main._require_removal_export
        def revoke(*args):
            original(*args)
            with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                saved=json.loads(db.execute("SELECT payload FROM entities WHERE kind='recordings' AND id='r1'").fetchone()[0])
                saved['backup_error']='fixture late revocation'
                db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id='r1'",(json.dumps(saved),))
        with patch.object(main,'_require_removal_export',side_effect=revoke), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'Committed removal evidence'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_error'],'fixture late revocation')
        self.assertTrue(main._state_load_failed)

    async def test_removal_refuses_wrong_export_bytes_from_successful_writer(self):
        original=state_store.write_snapshot_json
        def corrupt(state_file,out,*,saved):
            import io
            buf=io.StringIO();original(state_file,buf,saved=saved)
            data=json.loads(buf.getvalue())
            rec=data['recordings']['r1']
            if rec.get('backup_removal',{}).get('phase')=='prepared':
                rec.pop('backup_checksum_required',None)
            json.dump(data,out)
        with patch.object(state_store,'write_snapshot_json',side_effect=corrupt), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'rollback export'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'prepared')

    @unittest.skipUnless(main.os.name=='posix','POSIX private database mode')
    async def test_eviction_refuses_database_permission_drift_before_unlink(self):
        original=main._require_removal_export
        db=main.STATE_FILE.with_suffix('.sqlite3')
        def exposed(*args,**kwargs):
            original(*args,**kwargs)
            db.chmod(0o666)
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint), \
                 patch.object(main,'_require_removal_export',side_effect=exposed), \
                 patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
                self.assertTrue(main._save_state_sync(durable=True))
                try:
                    with self.assertRaises(RuntimeError):
                        await main._backup_one(self.rec,'gdrive:fixture','evict')
                    self.assertTrue(self.media.exists())
                    self.assertTrue(main._state_load_failed)
                    self.assertEqual(db.stat().st_mode & 0o777,0o666)
                finally:db.chmod(0o600)
                self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'prepared')

    async def test_eviction_intermediate_publication_refuses_committed_alias(self):
        import sqlite3
        async def call(op,**kw):
            if op=='sync':
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    db.execute("INSERT INTO entities(kind,id,payload) VALUES('recordings','other',?)",
                               (json.dumps({'id':'other','filepath':str(self.media),'status':'completed'}),))
                return self.result
            self.assertEqual(op,'verify')
            return {'verified':True}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'call_backup',side_effect=call):
                self.assertTrue(main._save_state_sync(durable=True))
                with self.assertRaises(RuntimeError):
                    await main._backup_one(self.rec,'gdrive:fixture','evict')
                self.assertTrue(main._state_load_failed)
                self.assertIn('other',state_store.load(main.STATE_FILE)['recordings'])
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_eviction_admission_refuses_committed_policy_before_worker(self):
        import sqlite3
        self.rec['backup']=self.ref
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint), \
                 patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])) as call:
                self.assertTrue(main._save_state_sync(durable=True))
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    db.execute("UPDATE entities SET payload=? WHERE kind='settings' AND id='backup_destination'",
                               (json.dumps('independent:fixture'),))
                with self.assertRaises(RuntimeError):
                    await main._backup_one(self.rec,'gdrive:fixture','evict')
                call.assert_not_awaited()
                self.assertEqual(state_store.load(main.STATE_FILE)['settings']['backup_destination'],'independent:fixture')
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_queued_check_revoked_during_publication_keeps_pending_across_restart(self):
        self.media.unlink();self.rec['backup']=self.ref
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        job={'id':'job','state':'running','action':'check','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        pings=0
        async def call(op,**kw):
            nonlocal pings
            if op in ('verify','check_metadata'):return {'verified':True,'proof_identity':ticket}
            self.assertEqual(op,'ping');pings+=1
            return {'proof_identity':ticket if pings==1 else {**ticket,'epoch':4}}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'_journal_backup'), \
                 patch.object(main,'_backup_progress',{}),patch.object(main,'call_backup',side_effect=call):
                self.assertTrue(main._save_state_sync(durable=True))
                await main._run_backup(job)
                self.assertEqual(job['succeeded'],0)
                self.assertEqual(pings,2)
                self.assertIsNone(main._backup_playback_policy(self.rec)[0])
        for _ in range(2):
            with state_store.application_owner(main.STATE_FILE) as owner:
                fresh=state_store.RemovalCheckpoint(main.STATE_FILE)
                data=state_store.load(main.STATE_FILE,owner=owner,verify=fresh.verify)
                state_store.require_removal_continuity(main.STATE_FILE,data,checkpoint=fresh)
                self.assertTrue(data['recordings']['r1']['backup_error'])
                self.assertIs(data['recordings']['r1']['backup_checksum_required'],True)

    async def test_eviction_completion_preserves_post_unlink_committed_conflict(self):
        import sqlite3
        from contextlib import contextmanager
        original=main._removal_writer_fence
        @contextmanager
        def conflict(*args,**kw):
            with original(*args,**kw):
                yield
            self.assertFalse(self.media.exists())
            with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                db.execute("INSERT INTO entities(kind,id,payload) VALUES('recordings','other',?)",
                           (json.dumps({'id':'other','filepath':str(self.media),'status':'completed'}),))
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint), \
                 patch.object(main,'_removal_writer_fence',side_effect=conflict), \
                 patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
                self.assertTrue(main._save_state_sync(durable=True))
                with self.assertRaisesRegex(RuntimeError,'persist backup receipt'):
                    await main._backup_one(self.rec,'gdrive:fixture','evict')
                self.assertTrue(main._state_load_failed)
                self.assertEqual(self.rec['backup_removal']['phase'],'prepared')
                saved=state_store.load(main.STATE_FILE)
                self.assertIn('other',saved['recordings'])
                self.assertEqual(saved['recordings']['r1']['backup_removal']['phase'],'prepared')
                checkpoint.verify(saved)
        for _ in range(2):
            with state_store.application_owner(main.STATE_FILE) as owner:
                fresh=state_store.RemovalCheckpoint(main.STATE_FILE)
                data=state_store.load(main.STATE_FILE,owner=owner,verify=fresh.verify)
                state_store.require_removal_continuity(main.STATE_FILE,data,checkpoint=fresh)
                self.assertEqual(data['recordings']['r1']['backup_removal']['phase'],'prepared')
                self.assertIn('other',data['recordings'])
        self.assertFalse(self.media.exists())

    async def test_eviction_completion_refuses_export_replaced_during_final_write(self):
        original=state_store.write_snapshot_json
        replacement=b'{"fixture":"replacement during completion export"}'
        def conflict(state_file,out,*,saved):
            original(state_file,out,saved=saved)
            rec=state_store.load(state_file)['recordings']['r1']
            if rec.get('backup_removal',{}).get('phase')=='completed':
                path=main.STATE_FILE.with_name('replacement.json')
                path.write_bytes(replacement);path.replace(main.STATE_FILE)
        with patch.object(state_store,'write_snapshot_json',side_effect=conflict), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'reconciliation'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(main._state_load_failed)
        self.assertEqual(main.STATE_FILE.read_bytes(),replacement)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'completed')
        self.assertFalse(self.media.exists())

    async def test_eviction_completion_preserves_replaced_export_after_unlink(self):
        from contextlib import contextmanager
        original=main._removal_writer_fence
        replacement=b'{"fixture":"independent export replacement"}'
        @contextmanager
        def conflict(*args,**kw):
            with original(*args,**kw):
                yield
            self.assertFalse(self.media.exists())
            path=main.STATE_FILE.with_name('replacement.json')
            path.write_bytes(replacement);path.replace(main.STATE_FILE)
        with patch.object(main,'_removal_writer_fence',side_effect=conflict), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaisesRegex(RuntimeError,'reconciliation'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(main._state_load_failed)
        self.assertEqual(main.STATE_FILE.read_bytes(),replacement)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'prepared')

    async def test_final_removal_holds_sqlite_writer_fence_through_unlink(self):
        import sqlite3
        unlink=main.os.unlink
        attempts=[]
        def competing(path,*args,**kw):
            if path==self.media.name and kw.get('dir_fd') is not None:
                attempts.append(path)
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3'),timeout=.02) as db:
                    with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):
                        db.execute("UPDATE entities SET payload=payload WHERE kind='recordings' AND id='r1'")
            return unlink(path,*args,**kw)
        with patch.object(main.os,'unlink',side_effect=competing), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertFalse(self.media.exists())
        if main.os.name=='posix':self.assertEqual(attempts,[self.media.name])
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'completed')

    async def test_final_eviction_rejects_competing_committed_revision(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3};pings=0
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return self.result
            if op=='verify':return {'verified':True,'proof_identity':ticket}
            self.assertEqual(op,'ping');pings+=1
            if pings==2:
                other=state_store.load(main.STATE_FILE)
                other['recordings']['r1']['backup_error']='independent fixture revocation'
                state_store.save(main.STATE_FILE,other)
            return {'proof_identity':ticket}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'Committed removal evidence'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(pings,2)
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        self.assertTrue(main._state_load_failed)
        self.assertFalse(main._save_state_sync(durable=True))
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_error'],'independent fixture revocation')
        with patch.object(main,'call_backup',AsyncMock()) as worker:
            with self.assertRaisesRegex(RuntimeError,'ownership requires reconciliation'):
                await main._backup_one(self.rec,'gdrive:fixture','check')
            worker.assert_not_awaited()

    @unittest.skipUnless(main.os.name=='posix','fixture symlink and directory semantics')
    async def test_eviction_rejects_indexed_symlink_to_other_local_file(self):
        target=self.root/'other.mp4';self.media.rename(target);self.media.symlink_to(target.name)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])) as worker:
            with self.assertRaisesRegex(RuntimeError,'pathname'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        worker.assert_not_awaited()
        self.assertTrue(self.media.is_symlink())
        self.assertEqual(target.read_bytes(),b'fixture media')

    async def test_interrupted_eviction_rejects_replacement_after_reload(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        replies=[self.result,{'verified':True,'proof_identity':ticket},
                 {'proof_identity':ticket},{'proof_identity':{**ticket,'epoch':4}}]
        with patch.object(main,'call_backup',AsyncMock(side_effect=replies)):
            with self.assertRaisesRegex(RuntimeError,'proof'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        old=self.root/'retained-original.mp4';self.media.rename(old)
        self.media.write_bytes(b'fixture media')
        signature=main._backup_signature(self.media)
        replacement_ref={**self.ref,'signature':signature}
        result={'ref':replacement_ref,'signature':signature}
        with patch.object(main,'recordings',{'r1':saved}),patch.object(main,'call_backup',AsyncMock(side_effect=[result,{'verified':True}])) as worker:
            with self.assertRaisesRegex(RuntimeError,'identity changed'):
                await main._backup_one(saved,'gdrive:fixture','evict')
        worker.assert_not_awaited()
        self.assertEqual(old.read_bytes(),b'fixture media')
        self.assertEqual(self.media.read_bytes(),b'fixture media')
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1'],saved)

    @unittest.skipUnless(main.os.name=='posix','fixture directory identity')
    async def test_interrupted_eviction_rejects_moved_original_parent(self):
        folder=self.root/'media';folder.mkdir()
        new=folder/'test.mp4';self.media.rename(new);self.media=new
        self.rec['filepath']=str(new)
        self.ref['signature']=main._backup_signature(new);self.result['signature']=self.ref['signature']
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        pings=0
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return self.result
            if op=='verify':return {'verified':True,'proof_identity':ticket}
            pings+=1
            if pings==2:
                # Move the *same inode* into a replacement parent. Its ctime
                # can change on rename, so also assert the original parent
                # commitment in the persisted witness.
                old=self.root/'old-media';folder.rename(old);folder.mkdir()
                (old/'test.mp4').rename(new)
            return {'proof_identity':ticket}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'changed'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        self.assertEqual(saved['backup_removal']['phase'],'prepared')
        self.assertNotEqual(saved['backup_removal']['parent'],[folder.stat().st_dev,folder.stat().st_ino])
        self.assertEqual(new.read_bytes(),b'fixture media')
        with patch.object(main,'recordings',{'r1':saved}),patch.object(main,'call_backup',AsyncMock()) as worker:
            with self.assertRaisesRegex(RuntimeError,'identity changed'):
                await main._backup_one(saved,'gdrive:fixture','check')
        worker.assert_not_awaited()

    async def test_absent_interrupted_removal_requires_fresh_check_not_automatic_sync(self):
        original=main._save_state_sync
        def save(*args,**kwargs):
            if not self.media.exists():return False
            return original(*args,**kwargs)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])),patch.object(main,'_save_state_sync',side_effect=save):
            with self.assertRaisesRegex(RuntimeError,'persist'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        review=saved['backup_removal']
        self.assertEqual(review['phase'],'prepared')
        self.assertEqual(main._removal_observation(saved,review),'absent')
        with patch.object(main,'recordings',{'r1':saved}),patch.object(main,'call_backup',AsyncMock()) as worker:
            with self.assertRaisesRegex(RuntimeError,'explicit backup check'):
                await main._backup_one(saved,'gdrive:fixture','sync')
            worker.assert_not_awaited()
            with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True}]*2)):
                await main._backup_one(saved,'gdrive:fixture','check')
        self.assertEqual(saved['backup_removal'],{**review,'phase':'reconciled_absent'})
        self.assertNotIn('local_removed_at',saved)
        self.assertNotIn('backup_checksum_required',saved)
        self.assertFalse(self.media.exists())
        self.media.write_bytes(b'external replacement')
        with patch.object(main,'recordings',{'r1':saved}),patch.object(main,'call_backup',AsyncMock()) as worker:
            with self.assertRaisesRegex(RuntimeError,'reappeared'):
                await main._backup_one(saved,'gdrive:fixture','evict')
        worker.assert_not_awaited()
        self.assertEqual(self.media.read_bytes(),b'external replacement')

    async def test_restore_reconciles_exact_absent_removal_and_retains_witness(self):
        payload=self.media.read_bytes()
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            await main._backup_one(self.rec,'gdrive:fixture','evict')
        witness=self.rec['backup_removal']
        self.assertEqual(witness['phase'],'completed')
        stage=self.root/'staging';stage.mkdir()
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            self.assertEqual(op,'discard_stage');p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
            await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual(self.media.read_bytes(),payload)
        restored=self.rec['backup_removal']
        self.assertEqual(restored['schema'],2)
        self.assertEqual(restored['phase'],'restored')
        self.assertEqual(restored['previous'],witness)
        self.assertEqual(restored['file'],list(main._local_media_identity(self.media)))
        self.assertNotIn('local_removed_at',self.rec)
        state_store.require_removal_continuity(main.STATE_FILE,state_store.load(main.STATE_FILE))
        self.assertFalse(main._removal_unresolved(self.rec))

    async def test_full_eviction_accepts_current_worker_proof(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True,'proof_identity':ticket},{'proof_identity':ticket},{'proof_identity':ticket}])) as call:
            await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertFalse(self.media.exists())
        self.assertNotIn('backup_checksum_required',self.rec)
        self.assertEqual([c.args[0] for c in call.await_args_list],['sync','verify','ping','ping'])

    async def test_explicit_check_does_not_publish_mixed_worker_proofs(self):
        self.rec['backup']=self.ref
        original=self.rec['backup']
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for changed in ({**ticket,'instance':'2'*32},None):
            with self.subTest(changed=changed):
                local={'verified':True}
                if changed is not None:local['proof_identity']=changed
                with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True,'proof_identity':ticket},local])):
                    with self.assertRaisesRegex(RuntimeError,'proof'):
                        await main._backup_one(self.rec,'gdrive:fixture','check')
                self.assertIs(self.rec['backup'],original)
                self.assertTrue(self.media.exists())

    async def test_nested_destination_receipt_is_reused_without_video_copy(self):
        root='/mnt/vault/rec'; nested=root+'/StreamRec'; identity={'device':1,'inode':2}
        main.settings.update(backup_destination=root,backup_destination_identity={'device':1,'inode':1},
                             backup_legacy_nested_destination={'destination':nested,'identity':identity})
        ref={**self.ref,'destination':nested,'destination_identity':identity}
        self.rec['backup']=ref
        self.assertEqual(main._backup_record_status(self.rec),'verified')
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True},{'ref':ref}])) as call:
            await main._backup_one(self.rec,root,'sync')
            self.assertEqual([c.args[0] for c in call.await_args_list],['check_local','sync_metadata'])
        self.assertEqual(self.rec['backup']['destination'],nested)

    async def test_fast_mounted_reconciliation_does_not_verify_remote_video(self):
        root='/mnt/vault/rec'; identity={'device':1,'inode':1}
        main.settings.update(backup_destination=root,backup_destination_identity=identity,backup_destination_kind='mounted_folder',backup_fast_mounted_checks=True)
        ref={**self.ref,'destination':root,'destination_identity':{'device':9,'inode':9}}
        self.rec['backup']=ref;self.rec['backup_error']='Destination filesystem changed'
        updated={**ref,'destination_identity':identity,'verification_method':'size_and_metadata','quick_checked_at':456,'remote_mtime_ns':789}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'media_verified':True,'verified':False},{'ref':updated}])) as call:
            await main._backup_one(self.rec,root,'sync')
            self.assertEqual([c.args[0] for c in call.await_args_list],['check_local','sync_metadata_fast'])
        self.assertEqual(main._backup_record_status(self.rec),'quick_checked')
        self.assertEqual(self.rec['backup']['verified_at'],123);self.assertTrue(self.media.exists())
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'ref':updated},{'verified':True}])) as call:
            await main._backup_one(self.rec,root,'check')
            self.assertEqual([c.args[0] for c in call.await_args_list],['check_fast','check_local'])
        self.assertEqual(main._backup_record_status(self.rec),'quick_checked')
        with patch.object(main,'call_backup',AsyncMock()) as call:
            with self.assertRaisesRegex(RuntimeError,'Explicit mounted removal confirmation required'):
                await main._backup_one(self.rec,root,'evict')
            call.assert_not_awaited()
        self.assertTrue(self.media.exists())
        self.rec['backup']={**updated,'destination':'/mnt/unapproved'}
        with patch.object(main,'call_backup',AsyncMock()) as call:
            with self.assertRaisesRegex(RuntimeError,'outside approved'):
                await main._backup_one(self.rec,root,'check')
            call.assert_not_awaited()

    def quick_removal_fixture(self, nested=False):
        root='/mnt/vault/rec'; identity={'device':1,'inode':1}; legacy={'destination':root+'/StreamRec','identity':{'device':1,'inode':2}}
        main.settings.update(backup_destination=root,backup_destination_identity=identity,backup_destination_kind='mounted_folder',backup_fast_mounted_checks=True,backup_legacy_nested_destination=legacy)
        ref={**self.ref,'destination':legacy['destination'] if nested else root,'destination_identity':legacy['identity'] if nested else identity,
             'verification_method':'size_and_metadata','quick_checked_at':456,'remote_mtime_ns':789}
        self.rec['backup']=ref
        job={'state':'running','destination':root,'destination_identity':identity,'mirrors':[],'verified_only':True,'automatic_cleanup':False,'quick_remove':True,'legacy_nested_destination':legacy}
        return root,ref,job

    async def test_status_reuses_observations_only_for_one_response(self):
        self.quick_removal_fixture()
        with patch.object(main,'BACKUP_SOCKET',self.root/'absent.sock'), \
             patch.object(main,'_library_media_path',wraps=main._library_media_path) as paths, \
             patch.object(main,'_backup_metadata',wraps=main._backup_metadata) as metadata:
            first=await main.backup_status()
            self.assertEqual(paths.call_count,1)
            self.assertEqual(metadata.call_count,1)
            self.assertEqual(first['counts']['quick_checked'],1)
            self.assertTrue(first['recordings'][0]['quick_removal_ready'])
            main._backup_busy.add('r1')
            working=await main.backup_status()
            self.assertEqual(working['counts']['working'],1)
            self.assertFalse(working['recordings'][0]['quick_removal_ready'])
            main._backup_busy.clear()
            self.rec['tags']=['new metadata']
            changed=await main.backup_status()
            self.assertEqual(changed['counts']['outdated'],1)
            self.assertFalse(changed['recordings'][0]['quick_removal_ready'])
            self.assertEqual(paths.call_count,3)
            self.assertEqual(metadata.call_count,3)
            self.assertFalse(main._quick_removal_ready(self.rec))

    async def test_status_uses_current_policy_after_worker_ping(self):
        self.quick_removal_fixture()
        async def change_policy(*args,**kwargs):
            main.settings['backup_destination']='/mnt/different'
            return {}
        with patch.object(main,'BACKUP_SOCKET',self.media), \
             patch.object(main,'call_backup',side_effect=change_policy):
            result=await main.backup_status()
        self.assertEqual(result['destination'],'/mnt/different')
        self.assertEqual(result['counts']['different_destination'],1)
        self.assertFalse(result['recordings'][0]['quick_removal_ready'])

    async def test_quick_catalog_recovery_binds_nested_receipt_and_skips_duplicates(self):
        root,ref,job=self.quick_removal_fixture(nested=True)
        target=main._catalog_location(True)
        job.update(quick_recover=True,catalog_legacy=True,catalog_target=target)
        ref={k:v for k,v in ref.items() if k not in ('verified_at','signature')}
        ref['media']=ref['media'].replace('/r1/','/r2/')
        ref['metadata']=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        payload={'ref':ref,'recording':{**self.meta,'id':'r2'}}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'catalog_record_fast_protocol':1},payload])) as call:
            self.assertEqual(await main._recover_one(ref['metadata'],job),0)
            self.assertEqual(await main._recover_one(ref['metadata'],job),0)
            self.assertEqual([c.args[0] for c in call.await_args_list],['ping','catalog_record_fast'])
            self.assertEqual(call.await_args.kwargs['destination'],target['destination'])
        recovered=state_store.load(main.STATE_FILE)['recordings']['r2']
        self.assertEqual(recovered['backup'],ref)
        self.assertEqual(recovered['catalog_recovered_at'],456)
        self.assertNotIn('local_removed_at',recovered)
        self.assertFalse(Path(recovered['filepath']).exists())
        self.assertTrue(self.media.exists())

    async def test_catalog_recovery_rechecks_worker_before_index_publication(self):
        root,ref,job=self.quick_removal_fixture(nested=True)
        job.update(quick_recover=True,catalog_legacy=True,catalog_target=main._catalog_location(True))
        ref={k:v for k,v in ref.items() if k not in ('verified_at','signature')}
        ref['media']=ref['media'].replace('/r1/','/r2/')
        ref['metadata']=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        payload={'ref':ref,'recording':{**self.meta,'id':'r2'},'proof_identity':ticket}
        for changed in ({**ticket,'epoch':4},{**ticket,'instance':'2'*32},None):
            main.recordings.pop('r2',None)
            async def call(op,**kw):
                if op=='catalog_record_fast':return payload
                self.assertEqual(op,'ping')
                if not kw.get('proof_identity'):return {'catalog_record_fast_protocol':1}
                return {'proof_identity':changed} if changed is not None else {}
            with self.subTest(changed=changed),patch.object(main,'call_backup',side_effect=call):
                with self.assertRaisesRegex(RuntimeError,'proof'):
                    await main._recover_one(ref['metadata'],job)
                self.assertNotIn('r2',main.recordings)
        main.recordings.pop('r2',None)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'catalog_record_fast_protocol':1},payload,{'proof_identity':ticket},{'proof_identity':ticket}])):
            self.assertEqual(await main._recover_one(ref['metadata'],job),0)
        self.assertEqual(main.recordings['r2']['backup'],ref)

    async def test_catalog_recovery_post_publication_revocation_leaves_unverified_index(self):
        root,ref,job=self.quick_removal_fixture(nested=True)
        job.update(quick_recover=True,catalog_legacy=True,catalog_target=main._catalog_location(True))
        ref={k:v for k,v in ref.items() if k not in ('verified_at','signature')}
        ref['media']=ref['media'].replace('/r1/','/r2/')
        ref['metadata']=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        payload={'ref':ref,'recording':{**self.meta,'id':'r2'},'proof_identity':ticket}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[
                {'catalog_record_fast_protocol':1},payload,{'proof_identity':ticket},
                {'proof_identity':{**ticket,'epoch':4}}])):
            with self.assertRaisesRegex(RuntimeError,'proof'):
                await main._recover_one(ref['metadata'],job)
        recovered=state_store.load(main.STATE_FILE)['recordings']['r2']
        self.assertTrue(recovered['backup_error'])
        self.assertIsNone(main._backup_playback_policy(main.recordings['r2'])[0])
        with patch.object(main,'call_backup',AsyncMock()) as call:
            with self.assertRaisesRegex(RuntimeError,'check'):
                await main._recover_one(ref['metadata'],job)
            call.assert_not_awaited()
        # An occupied path is not exposed as recovered local media; retry
        # must neither read it nor clear the pending marker.
        rec=main.recordings['r2'];path=Path(rec['filepath'])
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'unrelated')
        self.assertIsNone(main._library_media_path(rec))
        with patch.object(main,'call_backup',AsyncMock()) as call:
            with self.assertRaises((RuntimeError,ValueError)):
                await main._backup_one(rec,ref['destination'],'check')
            call.assert_not_awaited()
        self.assertEqual(path.read_bytes(),b'unrelated')
        path.unlink()
        with patch.object(main,'call_backup',AsyncMock(side_effect=[
                {'ref':ref,'proof_identity':ticket},{'proof_identity':ticket},{'proof_identity':ticket}])):
            await main._backup_one(rec,ref['destination'],'check')
        self.assertNotIn('backup_error',state_store.load(main.STATE_FILE)['recordings']['r2'])

    async def test_catalog_recovery_refuses_late_committed_index_conflict(self):
        import sqlite3
        root,ref,job=self.quick_removal_fixture(nested=True)
        job.update(quick_recover=True,catalog_legacy=True,catalog_target=main._catalog_location(True))
        ref={k:v for k,v in ref.items() if k not in ('verified_at','signature')}
        ref['media']=ref['media'].replace('/r1/','/r2/')
        ref['metadata']=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        payload={'ref':ref,'recording':{**self.meta,'id':'r2'},'proof_identity':ticket}
        path=self.root/'_recovered'/'r2'/self.meta['filename']
        for conflict in ('r2','other'):
            with self.subTest(conflict=conflict):
                main.recordings.pop('r2',None);main._state_load_failed=False
                async def call(op,**kw):
                    if op=='catalog_record_fast':return payload
                    if not kw.get('proof_identity'):return {'catalog_record_fast_protocol':1}
                    with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                        db.execute("INSERT INTO entities(kind,id,payload) VALUES('recordings',?,?)",
                            (conflict,json.dumps({'id':conflict,'filepath':str(path),'status':'completed'})))
                    return {'proof_identity':ticket}
                with state_store.application_owner(main.STATE_FILE) as owner:
                    with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None):
                        _,main._state_owner_revision=state_store.load(main.STATE_FILE,with_revision=True)
                        self.assertTrue(main._save_state_sync(durable=True))
                        with patch.object(main,'call_backup',side_effect=call):
                            with self.assertRaisesRegex(RuntimeError,'persist recovered index'):
                                await main._recover_one(ref['metadata'],job)
                        self.assertTrue(main._state_load_failed)
                        self.assertEqual(state_store.load(main.STATE_FILE)['recordings'][conflict]['filepath'],str(path))
                        self.assertNotIn('backup',state_store.load(main.STATE_FILE)['recordings'][conflict])
                self.assertNotIn('r2',main.recordings)
                self.assertFalse(path.exists())

    async def test_catalog_recovery_refuses_path_occupied_during_final_ping(self):
        root,ref,job=self.quick_removal_fixture(nested=True)
        job.update(quick_recover=True,catalog_legacy=True,catalog_target=main._catalog_location(True))
        ref={k:v for k,v in ref.items() if k not in ('verified_at','signature')}
        ref['media']=ref['media'].replace('/r1/','/r2/')
        ref['metadata']=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        payload={'ref':ref,'recording':{**self.meta,'id':'r2'},'proof_identity':ticket}
        path=self.root/'_recovered'/'r2'/self.meta['filename']
        async def call(op,**kw):
            if op=='catalog_record_fast':return payload
            if not kw.get('proof_identity'):return {'catalog_record_fast_protocol':1}
            path.parent.mkdir(parents=True);path.write_bytes(b'unrelated')
            return {'proof_identity':ticket}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'Recovery path'):
                await main._recover_one(ref['metadata'],job)
        self.assertNotIn('r2',main.recordings)
        self.assertEqual(path.read_bytes(),b'unrelated')

    async def test_catalog_recovery_rejects_mode_drift_and_wrong_receipt(self):
        root,ref,job=self.quick_removal_fixture()
        job.update(quick_recover=True,catalog_legacy=False,catalog_target=main._catalog_location())
        relative=ref['media'].replace('/r1/','/r2/').rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        with patch.object(main,'call_backup',AsyncMock()) as call:
            with self.assertRaisesRegex(RuntimeError,'mode changed'):
                await main._recover_one(relative,{**job,'quick_recover':'true'})
            with self.assertRaisesRegex(RuntimeError,'Invalid catalog'):
                await main._recover_one('../metadata.json',job)
            call.assert_not_awaited()
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'catalog_record_fast_protocol':1},{'ref':{**ref,'metadata':relative,'destination':'/wrong'}}])):
            with self.assertRaisesRegex(RuntimeError,'invalid or unsupported'):
                await main._recover_one(relative,job)
        async def changed(op,**kwargs):
            main.settings['backup_fast_mounted_checks']=False
            return {'catalog_record_fast_protocol':1}
        with patch.object(main,'call_backup',AsyncMock(side_effect=changed)) as call:
            with self.assertRaisesRegex(RuntimeError,'mode changed'):
                await main._recover_one(relative,job)
            self.assertEqual(call.await_count,1)
        self.assertNotIn('r2',main.recordings)

    async def test_quick_catalog_confirmation_and_worker_capability(self):
        root,ref,job=self.quick_removal_fixture(nested=True)
        relative=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        req=main.BackupCatalogRequest(metadata=[relative],legacy=True,confirm_mounted_recovery=True)
        with patch.object(main,'_start_backup') as start,patch.object(main,'call_backup',AsyncMock(return_value={})) as call:
            with self.assertRaises(main.HTTPException) as rejected:
                await main.backup_catalog_recover(main.BackupCatalogRequest(metadata=[relative]))
            self.assertEqual(rejected.exception.status_code,409)
            call.assert_not_awaited()
            with self.assertRaises(main.HTTPException) as unsupported:
                await main.backup_catalog_recover(req)
            self.assertEqual(unsupported.exception.status_code,503)
            start.assert_not_called()
            call.return_value={'catalog_record_fast_protocol':1}
            await main.backup_catalog_recover(req)
            start.assert_called_once_with('recover',[relative],quick_recover=True,catalog_legacy=True)
        with patch.object(main,'call_backup',AsyncMock(return_value={'entries':[]})) as call,patch.object(main,'_backup_progress',{'running':False}):
            await main.backup_catalog(legacy=True)
            self.assertEqual(call.await_args.kwargs['destination'],root+'/StreamRec')

    async def test_full_catalog_legacy_job_without_saved_mount_identity(self):
        root='/mnt/vault/rec'
        main.settings.update(backup_destination=root,backup_destination_identity=None)
        ref={**self.ref,'destination':root,'destination_identity':{'device':1,'inode':2},'media':self.ref['media'].replace('/r1/','/r2/')}
        ref['metadata']=ref['media'].rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        job={'destination':root,'destination_identity':None,'mirrors':[]}
        with patch.object(main,'call_backup',AsyncMock(return_value={'ref':ref,'recording':{**self.meta,'id':'r2'}})) as call:
            self.assertEqual(await main._recover_one(ref['metadata'],job),ref['bytes'])
            self.assertEqual(call.await_args.args[0],'catalog_record')
        self.assertEqual(main.recordings['r2']['backup'],ref)

    async def test_quick_removal_checks_local_bytes_and_remote_metadata_preserves_receipt(self):
        root,ref,job=self.quick_removal_fixture(nested=True)
        self.assertTrue(main._quick_removal_ready(self.rec))
        updated={**ref,'quick_checked_at':999}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True},{'ref':updated}])) as call:
            await main._backup_one(self.rec,root,'evict',eviction_job=job)
            self.assertEqual([c.args[0] for c in call.await_args_list],['check_local','check_fast'])
            self.assertEqual(call.await_args.kwargs['ref'],ref)
        self.assertFalse(self.media.exists())
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup'],updated)
        self.assertEqual(self.rec['viewer_samples'],[{'seconds':1,'viewers':9}])

    async def test_quick_removal_accepts_current_worker_proof_after_publication(self):
        root,ref,job=self.quick_removal_fixture()
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        updated={**ref,'quick_checked_at':999}
        replies=[{'verified':True,'proof_identity':ticket},{'ref':updated,'proof_identity':ticket},
                 {'proof_identity':ticket},{'proof_identity':ticket}]
        with patch.object(main,'call_backup',AsyncMock(side_effect=replies)) as call:
            await main._backup_one(self.rec,root,'evict',eviction_job=job)
        self.assertEqual([c.args[0] for c in call.await_args_list],['check_local','check_fast','ping','ping'])
        self.assertFalse(self.media.exists())
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup'],updated)

    async def test_quick_removal_failure_and_changed_policy_retain_local(self):
        root,ref,job=self.quick_removal_fixture()
        with patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError('size differs'))):
            with self.assertRaisesRegex(RuntimeError,'size differs'):
                await main._backup_one(self.rec,root,'evict',eviction_job=job)
        self.assertTrue(self.media.exists())
        self.assertFalse(main._quick_removal_ready(self.rec))
        # A failed admission requires an actual explicit check before retry.
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'ref':ref},{'verified':True}])):
            await main._backup_one(self.rec,root,'check')
        self.assertTrue(main._quick_removal_ready(self.rec))
        async def cancel(op,**kwargs):
            if op=='check_local':return {'verified':True}
            self.assertEqual(op,'check_fast');job['state']='cancelling';return {'ref':ref}
        with patch.object(main,'call_backup',side_effect=cancel):
            with self.assertRaisesRegex(RuntimeError,'Eviction policy changed'):
                await main._backup_one(self.rec,root,'evict',eviction_job=job)
        self.assertTrue(self.media.exists())
        job['state']='running'; main.settings['backup_fast_mounted_checks']=False
        with patch.object(main,'call_backup',AsyncMock()) as call:
            with self.assertRaisesRegex(RuntimeError,'Explicit mounted removal confirmation'):
                await main._backup_one(self.rec,root,'evict',eviction_job=job)
            call.assert_not_awaited()
        self.assertTrue(self.media.exists())

    async def test_quick_removal_requires_explicit_confirmation_and_eligible_selection(self):
        root,ref,job=self.quick_removal_fixture()
        with patch.object(main,'_start_backup') as start:
            with self.assertRaises(main.HTTPException):
                await main.backup_bulk(main.BackupBulkRequest(ids=['r1'],action='evict',confirm_remove=True))
            start.assert_not_called()
            await main.backup_bulk(main.BackupBulkRequest(ids=['r1'],action='evict',confirm_remove=True,confirm_mounted_remove=True))
            start.assert_called_once_with('evict',['r1'],verified_only=True,quick_remove=True)
            start.reset_mock()
            self.rec['is_favorite']=True
            self.assertFalse(main._quick_removal_ready(self.rec))
            with self.assertRaises(main.HTTPException):
                await main.backup_evict('r1',confirm_mounted_remove=True)
            start.assert_not_called()
        self.assertTrue(self.media.exists())

    async def test_quick_removal_export_failure_keeps_local(self):
        root,ref,job=self.quick_removal_fixture()
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True},{'ref':ref}])),patch.object(main,'_export_state_json',side_effect=OSError('fixture export failure')):
            with self.assertRaisesRegex(RuntimeError,'JSON rollback export unavailable'):
                await main._backup_one(self.rec,root,'evict',eviction_job=job)
        self.assertTrue(self.media.exists())

    async def test_preserved_mtime_edit_cannot_be_quick_removed(self):
        import os
        root,ref,job=self.quick_removal_fixture()
        stamp=self.media.stat().st_mtime_ns; edited=b'x'*ref['bytes']
        self.media.write_bytes(edited);os.utime(self.media,ns=(self.media.stat().st_atime_ns,stamp))
        self.assertEqual(main._backup_signature(self.media),ref['signature'])
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':False,'media_verified':False}])) as call:
            with self.assertRaisesRegex(RuntimeError,'Local media or metadata differs'):
                await main._backup_one(self.rec,root,'evict',eviction_job=job)
            self.assertEqual([c.args[0] for c in call.await_args_list],['check_local'])
        self.assertEqual(self.media.read_bytes(),edited)

    async def test_preserved_mtime_edit_after_worker_sync_is_rejected(self):
        import os
        stamp=self.media.stat().st_mtime_ns;edited=b'x'*self.ref['bytes']
        async def mutate(op,**kwargs):
            self.assertEqual(op,'sync')
            self.media.write_bytes(edited);os.utime(self.media,ns=(self.media.stat().st_atime_ns,stamp))
            self.assertEqual(main._backup_signature(self.media),self.ref['signature'])
            return self.result
        with patch.object(main,'call_backup',side_effect=mutate):
            with self.assertRaisesRegex(RuntimeError,'Recording changed'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),edited);self.assertNotIn('backup',self.rec)

    async def test_metadata_reuse_requires_local_media_match_and_old_worker_cannot_reuse_digest(self):
        root,ref,job=self.quick_removal_fixture()
        result={**self.result,'ref':ref}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'media_verified':False,'verified':False},result])) as call:
            await main._backup_one(self.rec,root,'sync')
            self.assertEqual([c.args[0] for c in call.await_args_list],['check_local','sync_fast'])
            prior=call.await_args.kwargs['prior'];self.assertNotIn('signature',prior)
            self.assertEqual(prior['remote_mtime_ns'],ref['remote_mtime_ns'])

    async def test_remounted_backup_is_rebound_only_after_hash_verification(self):
        root='/mnt/vault/rec'; identity={'device':1,'inode':1}
        main.settings.update(backup_destination=root,backup_destination_identity=identity,
                             backup_legacy_nested_destination={'destination':root+'/StreamRec','identity':{'device':1,'inode':2}})
        ref={**self.ref,'destination':root,'destination_identity':{'device':9,'inode':9}}
        self.rec['backup']=ref; self.rec['backup_error']='Destination filesystem changed'
        self.media.unlink()
        with patch.object(main,'call_backup',AsyncMock(return_value={'verified':False})) as call:
            with self.assertRaisesRegex(RuntimeError,'no duplicate media uploaded'):
                await main._backup_one(self.rec,root,'sync')
            self.assertEqual([c.args[0] for c in call.await_args_list],['verify'])
        self.assertEqual(self.rec['backup'],ref)
        candidate={**ref,'destination_identity':identity}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True},{'ref':candidate}])) as call:
            await main._backup_one(self.rec,root,'sync')
            self.assertEqual([c.args[0] for c in call.await_args_list],['verify','sync_metadata'])
        self.assertEqual(self.rec['backup']['destination_identity'],identity)
        self.assertNotIn('backup_error',self.rec)

    async def test_selecting_managed_nested_folder_is_rejected(self):
        root='/mnt/vault/rec'; nested=root+'/StreamRec'; identity={'device':1,'inode':2}
        self.rec['backup']={**self.ref,'destination':root}
        with patch.object(main,'call_backup',AsyncMock(return_value={'destination':nested,'identity':identity,'kind':'mounted_folder'})):
            with self.assertRaises(main.HTTPException) as error:
                await main.backup_settings(main.BackupSettingsRequest(destination=nested,auto_sync=True))
        self.assertIn('parent backup folder',error.exception.detail)

    async def test_failed_remote_verification_keeps_local(self):
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':False}])):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())

    async def test_automatic_cleanup_rechecks_policy_after_remote_verification(self):
        main.settings.update(backup_auto=True, backup_auto_cleanup=True,
                             backup_destination_kind='direct_cloud', minimum_free_gib=1)
        job={'state':'running','destination':'gdrive:fixture','mirrors':[],
             'verified_only':True,'automatic_cleanup':True}
        async def change_policy(op, **kwargs):
            if op=='sync':return self.result
            main.settings['backup_auto_cleanup']=False
            return {'verified':True}
        with patch.object(main,'call_backup',side_effect=change_policy),patch.object(main.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(RuntimeError,'cleanup policy changed'):
                await main._backup_one(self.rec,'gdrive:fixture','evict',eviction_job=job)
        self.assertTrue(self.media.exists())

    async def test_automatic_cleanup_stops_when_disk_target_is_met(self):
        main.settings.update(backup_auto=True,backup_auto_cleanup=True,
                             backup_destination_kind='direct_cloud',minimum_free_gib=1)
        job={'state':'running','destination':'gdrive:fixture','mirrors':[],
             'verified_only':True,'automatic_cleanup':True}
        with patch.object(main,'call_backup',AsyncMock()) as call,patch.object(main.shutil,'disk_usage',return_value=SimpleNamespace(free=2*1024**3)):
            with self.assertRaisesRegex(RuntimeError,'space target reached'):
                await main._backup_one(self.rec,'gdrive:fixture','evict',eviction_job=job)
            call.assert_not_awaited()
        self.assertTrue(self.media.exists())

    async def test_queued_eviction_cancelled_during_verification_keeps_local(self):
        job={'state':'running','destination':'gdrive:fixture','mirrors':[]}
        async def cancel_job(op,**kwargs):
            if op=='sync':return self.result
            job['state']='cancelling'
            return {'verified':True}
        with patch.object(main,'call_backup',side_effect=cancel_job):
            with self.assertRaisesRegex(RuntimeError,'Eviction policy changed'):
                await main._backup_one(self.rec,'gdrive:fixture','evict',eviction_job=job)
        self.assertTrue(self.media.exists())

    async def test_paused_eviction_retries_current_recording_on_resume(self):
        self.rec['backup']=self.ref
        job={'id':'job','state':'running','action':'evict','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture',
             'mirrors':[],'verified_only':True,'automatic_cleanup':False}
        async def pause_job(op,**kwargs):
            if op=='sync':return self.result
            job['state']='pausing'
            return {'verified':True}
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}):
            with patch.object(main,'call_backup',side_effect=pause_job):
                await main._run_backup(job)
            self.assertEqual((job['state'],job['done'],job['succeeded']),('paused',0,0))
            self.assertNotIn('backup_error',self.rec)
            self.assertTrue(self.media.exists())
            job.update(state='running',error=None)
            with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
                await main._run_backup(job)
            self.assertEqual((job['state'],job['done'],job['succeeded']),('completed',1,1))
            self.assertFalse(self.media.exists())

    async def test_cleanup_space_target_stops_without_invalidating_receipt(self):
        self.rec['backup']=self.ref
        main.settings.update(backup_auto=True,backup_auto_cleanup=True,
                             backup_destination_kind='direct_cloud',minimum_free_gib=1)
        job={'id':'job','state':'running','action':'evict','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture',
             'mirrors':[],'verified_only':True,'automatic_cleanup':True}
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}),patch.object(main.shutil,'disk_usage',return_value=SimpleNamespace(free=2*1024**3)):
            await main._run_backup(job)
        self.assertEqual((job['state'],job['done'],job['failed']),('cancelled',0,{}))
        self.assertNotIn('backup_error',self.rec)
        self.assertEqual(main._backup_record_status(self.rec),'verified')
        self.assertTrue(self.media.exists())

    async def test_interrupted_check_persists_unavailable_receipt_before_worker(self):
        self.media.unlink();self.rec['backup']=self.ref
        job={'id':'job','state':'running','action':'check','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        entered=asyncio.Event()
        async def verify(*args,**kwargs):
            entered.set()
            await asyncio.Future()
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',side_effect=verify):
            task=asyncio.create_task(main._run_backup(job))
            try:
                await asyncio.wait_for(entered.wait(),2)
                self.assertIsNone(main._backup_playback_policy(self.rec)[0])
                persisted=state_store.load(main.STATE_FILE)['recordings']['r1']
                self.assertTrue(persisted.get('backup_error'))
                self.assertIs(persisted.get('backup_checksum_required'),True)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
            finally:
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertTrue(self.rec.get('backup_error'))
        self.assertIsNone(main._backup_playback_policy(self.rec)[0])
        self.assertEqual(job['state'],'interrupted')

    async def test_cancelled_sync_job_durably_invalidates_existing_receipt_before_worker(self):
        self.media.unlink();self.rec['backup']=self.ref
        self.assertTrue(main._save_state_sync(durable=True))
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        entered=asyncio.Event()
        async def transfer(*args,**kwargs):
            entered.set()
            await asyncio.Future()
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',side_effect=transfer):
            task=asyncio.create_task(main._run_backup(job))
            try:
                await asyncio.wait_for(entered.wait(),2)
                persisted=state_store.load(main.STATE_FILE)['recordings']['r1']
                self.assertTrue(persisted.get('backup_error'))
                self.assertIs(persisted.get('backup_checksum_required'),True)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(job['state'],'interrupted')
        self.assertIsNone(main._backup_playback_policy(self.rec)[0])
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup'],self.ref)

    async def test_sync_crash_and_lost_final_reply_require_fresh_proof_after_restart(self):
        import subprocess,sys
        fixture=dict(record=self.rec,ref=self.ref,channel=self.channel,settings={**main.settings,
                     'backup_mirrors':[{'destination':'mirror:fixture'}]})
        (self.root/'fixture.json').write_text(json.dumps(fixture))
        script="""
import asyncio,copy,json,os,sys
from pathlib import Path
from unittest.mock import patch
import main,state_store
root=Path(sys.argv[1]);phase=sys.argv[2];fixture=json.loads((root/'fixture.json').read_text())
main.RECORDINGS_DIR=root;main.STATE_FILE=root/'state.json';main.HARDENED=True
main.settings=fixture['settings'];main.recordings={};main.channels={}
main._state_load_failed=False;main._backup_job=None
ticket={'schema':1,'instance':('1' if phase=='crash' else '2' if phase=='lost' else '3')*32,'epoch':0}
ref=fixture['ref'];pings=0
async def call(op,**kw):
    global pings
    if op=='sync':return {'ref':copy.deepcopy(ref),'signature':ref['signature'],'proof_identity':ticket}
    if op=='replicate':
        if phase=='crash':os._exit(73)
        return {'ref':{**ref,'destination':'mirror:fixture'},'proof_identity':ticket}
    if op=='verify':return {'verified':True,'proof_identity':ticket}
    assert op=='ping',op
    pings+=1
    if phase=='lost' and pings==3:raise RuntimeError('fixture final reply lost')
    return {'proof_identity':ticket}
with state_store.application_owner(main.STATE_FILE) as owner:
    main._state_owner_check=owner
    main._state_removal_checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
    if phase=='crash':
        main.recordings={'r1':fixture['record']};main.channels={'c1':fixture['channel']}
        assert main._save_state_sync(durable=True)
    else:
        main._load_state()
        assert not main._state_load_failed
        rec=main.recordings['r1']
        if phase=='review':
            assert 'backup_error' not in rec and 'backup_checksum_required' not in rec
            assert rec['backup_copies'][0]['destination']=='mirror:fixture'
            sys.exit(0)
        assert rec['backup_error']==main._SYNC_PENDING and rec['backup_checksum_required'] is True
        main._recover_backup_jobs()
        if phase=='lost':assert main._backup_job['state']=='interrupted'
    job={'id':phase,'state':'running','action':'sync','ids':['r1'],'done':0,'succeeded':0,
         'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
    main._backup_job=job
    with patch.object(main,'call_backup',side_effect=call):
        asyncio.run(main._run_backup(job))
    assert phase!='crash'
    assert pings==3,pings
    if phase=='lost':
        assert job['succeeded']==0 and 'lost' in job['failed']['r1']
        assert main.recordings['r1']['backup_error']==main._SYNC_PENDING
    else:assert job['succeeded']==1,job
"""
        for phase,code in (('crash',73),('lost',0),('success',0),('review',0)):
            with self.subTest(phase=phase):
                result=subprocess.run([sys.executable,'-B','-c',script,str(self.root),phase],
                    timeout=10,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                self.assertEqual(result.returncode,code,result.stderr.decode(errors='replace')[-2000:])
                saved=state_store.load(main.STATE_FILE)['recordings']['r1']
                if phase in ('crash','lost'):
                    self.assertEqual(saved['backup_error'],main._SYNC_PENDING)
                    self.assertIs(saved['backup_checksum_required'],True)
                else:
                    self.assertNotIn('backup_error',saved)
                    self.assertNotIn('backup_checksum_required',saved)
                self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_first_sync_interrupted_after_primary_publication_is_not_usable(self):
        import copy
        main.settings['backup_mirrors']=[{'destination':'mirror:fixture'}]
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        entered=asyncio.Event()
        async def call(op,**kw):
            if op=='sync':return {**self.result,'ref':copy.deepcopy(self.ref)}
            self.assertEqual(op,'replicate');entered.set();await asyncio.Future()
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',side_effect=call):
            task=asyncio.create_task(main._run_backup(job))
            try:await asyncio.wait_for(entered.wait(),2)
            finally:
                task.cancel();await asyncio.gather(task,return_exceptions=True)
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        self.assertIn('backup',saved)
        self.assertEqual(saved.get('backup_error'),main._SYNC_PENDING)
        self.assertIs(saved.get('backup_checksum_required'),True)
        self.assertEqual(job['state'],'interrupted')
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_sync_final_sample_rejects_local_identity_change(self):
        self.rec['backup']=self.ref
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        pings=0
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return {**self.result,'proof_identity':ticket}
            self.assertEqual(op,'ping');pings+=1
            if pings==2:self.media.write_bytes(b'changed media')
            return {'proof_identity':ticket}
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',side_effect=call):
            await main._run_backup(job)
        self.assertEqual(job['succeeded'],0)
        self.assertTrue(state_store.load(main.STATE_FILE)['recordings']['r1'].get('backup_checksum_required'))
        self.assertEqual(self.media.read_bytes(),b'changed media')

    async def test_sync_admission_cannot_invalidate_another_operation(self):
        self.rec['backup']=self.ref
        self.assertTrue(main._save_state_sync(durable=True))
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        with patch.object(main,'_backup_operations',{'r1'}),patch.object(main,'_backup_busy',{'r1'}),patch.object(main,'_journal_backup'), \
             patch.object(main,'_backup_progress',{}),patch.object(main,'call_backup',AsyncMock()) as call:
            await main._run_backup(job)
            call.assert_not_awaited()
            self.assertEqual(main._backup_busy,{'r1'})
        self.assertEqual(job['succeeded'],0)
        self.assertNotIn('backup_error',state_store.load(main.STATE_FILE)['recordings']['r1'])
        self.assertNotIn('backup_checksum_required',self.rec)

    async def test_sync_completion_refuses_changed_committed_record_after_sample(self):
        import sqlite3
        self.rec['backup']=self.ref
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        pings=0
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return {**self.result,'proof_identity':ticket}
            self.assertEqual(op,'ping');pings+=1
            return {'proof_identity':ticket}
        original=main._require_committed_backup_state
        def compete(rec):
            original(rec)
            if pings==2:
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    row=json.loads(db.execute("SELECT payload FROM entities WHERE kind='recordings' AND id='r1'").fetchone()[0])
                    row['status']='error'
                    db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id='r1'",(json.dumps(row),))
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'_journal_backup'), \
                 patch.object(main,'_backup_progress',{}),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_require_committed_backup_state',side_effect=compete):
                self.assertTrue(main._save_state_sync(durable=True))
                await main._run_backup(job)
                self.assertEqual(job['succeeded'],0)
                self.assertTrue(main._state_load_failed)
                saved=state_store.load(main.STATE_FILE)['recordings']['r1']
                self.assertEqual(saved['status'],'error')
                self.assertEqual(saved['backup_error'],main._SYNC_PENDING)
                self.assertIs(saved['backup_checksum_required'],True)
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_sync_final_sample_preserves_committed_policy_change(self):
        import sqlite3
        self.rec['backup']=self.ref
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        pings=0
        async def call(op,**kw):
            nonlocal pings
            if op=='sync':return {**self.result,'proof_identity':ticket}
            self.assertEqual(op,'ping');pings+=1
            if pings==2:
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    db.execute("UPDATE entities SET payload=? WHERE kind='settings' AND id='backup_destination'",
                               (json.dumps('different:fixture'),))
            return {'proof_identity':ticket}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'_journal_backup'), \
                 patch.object(main,'_backup_progress',{}),patch.object(main,'call_backup',side_effect=call):
                self.assertTrue(main._save_state_sync(durable=True))
                await main._run_backup(job)
                self.assertEqual(job['succeeded'],0)
                self.assertTrue(main._state_load_failed)
                self.assertEqual(state_store.load(main.STATE_FILE)['settings']['backup_destination'],'different:fixture')
                self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_error'],main._SYNC_PENDING)

    async def test_sync_job_requires_one_current_primary_and_mirror_proof(self):
        import copy
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        changed={**ticket,'epoch':4}
        for fault in ('epoch','legacy','after_publication','success'):
            with self.subTest(fault=fault):
                self.rec['backup']=copy.deepcopy(self.ref)
                self.rec['backup_copies']=[{**self.ref,'destination':'mirror:fixture'}]
                self.rec.pop('backup_error',None);self.rec.pop('backup_checksum_required',None)
                main.settings['backup_mirrors']=[{'destination':'mirror:fixture'}]
                self.assertTrue(main._save_state_sync(durable=True))
                job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
                     'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
                current=ticket;pings=0
                async def call(op,**kw):
                    nonlocal current,pings
                    if op=='sync':return {**self.result,'ref':copy.deepcopy(self.ref),'proof_identity':ticket}
                    if op=='verify':
                        if fault=='epoch':current=changed
                        return {'verified':True,**({} if fault=='legacy' else {'proof_identity':current})}
                    self.assertEqual(op,'ping');pings+=1
                    if fault=='after_publication' and pings==3:current=changed
                    return {'proof_identity':current}
                with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
                     patch.object(main,'call_backup',side_effect=call):
                    await main._run_backup(job)
                saved=state_store.load(main.STATE_FILE)['recordings']['r1']
                if fault=='success':
                    self.assertEqual(job['succeeded'],1)
                    self.assertNotIn('backup_error',saved)
                    self.assertNotIn('backup_checksum_required',saved)
                    self.assertEqual(pings,3)
                else:
                    self.assertEqual(job['succeeded'],0)
                    self.assertIn('proof',job['failed']['r1'])
                    self.assertTrue(saved.get('backup_error'))
                    self.assertIs(saved.get('backup_checksum_required'),True)
                    self.assertIsNone(main._backup_playback_policy(self.rec)[0])
                self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_sync_job_pending_marker_survives_primary_publication_and_mirror_cancellation(self):
        self.media.unlink();self.rec['backup']=self.ref
        main.settings['backup_mirrors']=[{'destination':'mirror:fixture'}]
        self.assertTrue(main._save_state_sync(durable=True))
        job={'id':'job','state':'running','action':'sync','ids':['r1'],'done':0,
             'succeeded':0,'failed':{},'processed_bytes':0,'destination':'gdrive:fixture','mirrors':[]}
        entered=asyncio.Event()
        async def call(op,**kw):
            if op=='sync_metadata':return {'ref':{**self.ref,'verified_at':999}}
            self.assertEqual(op,'replicate')
            entered.set()
            await asyncio.Future()
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',side_effect=call):
            task=asyncio.create_task(main._run_backup(job))
            try:
                await asyncio.wait_for(entered.wait(),2)
                persisted=state_store.load(main.STATE_FILE)['recordings']['r1']
                self.assertEqual(persisted['backup']['verified_at'],999)
                self.assertTrue(persisted.get('backup_error'))
                self.assertIs(persisted.get('backup_checksum_required'),True)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertIsNone(main._backup_playback_policy(self.rec)[0])
        self.assertEqual(job['state'],'interrupted')

    async def test_failed_checksum_cannot_be_downgraded_to_quick_removal(self):
        root,ref,job=self.quick_removal_fixture()
        main.settings['backup_fast_mounted_checks']=False
        job.update(id='check',action='check',ids=['r1'],done=0,succeeded=0,failed={},processed_bytes=0,verified_only=False)
        with patch.object(main,'_journal_backup'),patch.object(main,'_backup_progress',{}), \
             patch.object(main,'call_backup',AsyncMock(return_value={'verified':False})):
            await main._run_backup(job)
        self.assertIs(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_checksum_required'],True)
        main.settings['backup_fast_mounted_checks']=True
        # Even clearing an ordinary error must not erase the checksum fence.
        self.rec.pop('backup_error',None)
        self.assertFalse(main._quick_removal_ready(self.rec))
        for action in ('check','sync','evict'):
            with patch.object(main,'call_backup',AsyncMock()) as call:
                with self.assertRaisesRegex(RuntimeError,'Full checksum verification required'):
                    await main._backup_one(self.rec,root,action)
                call.assert_not_awaited()
        self.assertTrue(self.media.exists())
        main.settings['backup_fast_mounted_checks']=False
        with patch.object(main,'call_backup',AsyncMock(return_value={'verified':True})):
            await main._backup_one(self.rec,root,'check')
        self.assertNotIn('backup_checksum_required',self.rec)
        self.assertNotIn('backup_checksum_required',state_store.load(main.STATE_FILE)['recordings']['r1'])

    async def test_import_cannot_change_backup_authorization(self):
        main.settings.update(backup_auto_cleanup=False,backup_auto=False,minimum_free_gib=5)
        result=await main.import_config(main.ImportRequest(settings={'backup_destination':'other:fixture','backup_auto_cleanup':True,'backup_auto':True,'minimum_free_gib':10**10}))
        self.assertEqual(result['skipped_settings'],['backup_auto','backup_auto_cleanup','backup_destination','minimum_free_gib'])
        self.assertEqual(main.settings['backup_destination'],'gdrive:fixture')
        self.assertFalse(main.settings['backup_auto_cleanup'])
        self.assertFalse(main.settings['backup_auto'])
        self.assertEqual(main.settings['minimum_free_gib'],5)

    async def test_legacy_verified_eviction_requires_fresh_confirmation(self):
        job={'id':'legacy','state':'paused','action':'evict','verified_only':True,'destination':'gdrive:fixture'}
        with patch.object(main,'_backup_progress',{'running':False}),patch.object(main,'_backup_job',None),patch.object(main.state_store,'jobs',return_value=[job]):
            with self.assertRaises(main.HTTPException) as exc:
                await main.backup_job_control('legacy',main.BackupJobControl(action='resume'))
        self.assertEqual(exc.exception.status_code,409)
        self.assertIn('ambiguous',exc.exception.detail)

    async def test_failed_state_save_keeps_local(self):
        with patch.object(main,'call_backup',AsyncMock(return_value=self.result)),patch.object(main,'_save_state_sync',return_value=False):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())

    async def test_json_export_failure_keeps_local_and_committed_receipt(self):
        self.assertTrue(main._save_state_sync(durable=True))
        old = main.STATE_FILE.read_bytes()
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])),patch.object(Path,'replace',side_effect=OSError('fixture export failure')):
            with self.assertRaisesRegex(RuntimeError,'JSON rollback export unavailable'):
                await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())
        self.assertEqual(self.rec['backup'],self.ref)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup'],self.ref)
        self.assertEqual(main.STATE_FILE.read_bytes(),old)

    async def test_backup_settings_remain_committed_when_export_fails(self):
        with patch.object(main,'call_backup',AsyncMock(return_value={'destination':'gdrive:fixture','identity':None})),patch.object(main,'_export_state_json',side_effect=OSError('fixture export failure')):
            await main.backup_settings(main.BackupSettingsRequest(destination='gdrive:fixture',auto_sync=True,interval_minutes=15))
        self.assertTrue(main.settings['backup_auto'])
        self.assertEqual(state_store.load(main.STATE_FILE)['settings'],main.settings)

    async def test_changed_metadata_or_media_keeps_local(self):
        async def changed(op,**kw):
            if op=='sync':return self.result
            self.rec['is_favorite']=True
            return {'verified':True}
        with patch.object(main,'call_backup',side_effect=changed):
            with self.assertRaisesRegex(RuntimeError,'metadata changed'):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())
        self.rec.pop('is_favorite',None)
        async def change_file(op,**kw):
            if op=='sync':return self.result
            self.media.write_bytes(b'changed content')
            return {'verified':True}
        with patch.object(main,'call_backup',side_effect=change_file):
            with self.assertRaisesRegex(RuntimeError,'Recording changed'):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(self.media.read_bytes(),b'changed content')

    async def test_active_excluded_and_permanent_delete_blocked(self):
        self.channel['recording_id']='r1'
        self.assertFalse(main._backup_eligible(self.rec))
        with self.assertRaises(main.HTTPException):await main.backup_evict('r1')
        with self.assertRaises(main.HTTPException):await main.delete_recording('r1')
        self.assertTrue(self.media.exists())

    async def test_restore_never_overwrites_and_checks_checksum(self):
        stage=self.root/'stage.media';stage.write_bytes(self.media.read_bytes());dest=self.root/'restored.mp4'
        main._restore_backup_file(stage,dest,self.ref);self.assertEqual(dest.read_bytes(),stage.read_bytes())
        with self.assertRaises(RuntimeError):main._restore_backup_file(stage,dest,self.ref)
        stage.write_bytes(b'corrupt')
        with self.assertRaises(RuntimeError):main._restore_backup_file(stage,self.root/'bad.mp4',self.ref)
        self.assertFalse((self.root/'bad.mp4').exists())

    async def test_failed_worker_restore_never_discards_unowned_stage(self):
        self.rec['backup']=self.ref
        self.media.unlink()
        with patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError('Stage occupied'))) as call:
            with self.assertRaisesRegex(RuntimeError,'Stage occupied'):
                await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual([c.args[0] for c in call.await_args_list],['restore'])

    async def test_restore_rechecks_reserve_after_staging(self):
        self.rec['backup']=self.ref
        self.media.unlink()
        with patch.object(main,'_space_available',side_effect=[True,False]) as space,patch.object(main,'call_backup',AsyncMock(return_value={'restored':True})) as call,patch.object(main,'_prepare_restore_async') as restore:
            with self.assertRaisesRegex(RuntimeError,'reserve for restore output'):
                await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual([c.args[0] for c in call.await_args_list],['restore','discard_stage'])
        self.assertEqual([c.args[0] for c in space.call_args_list],[2*self.ref['bytes'],self.ref['bytes']])
        restore.assert_not_called()
        self.assertFalse(self.media.exists())

    async def test_restore_requires_explicit_worker_success_before_owning_stage(self):
        self.rec['backup']=self.ref
        self.media.unlink()
        for response in ({},{'restored':False},{'restored':1}):
            with self.subTest(response=response),patch.object(main,'_space_available',return_value=True), \
                 patch.object(main,'call_backup',AsyncMock(return_value=response)) as call, \
                 patch.object(main,'_prepare_restore_async') as prepare:
                with self.assertRaisesRegex(RuntimeError,'restore'):
                    await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertEqual([c.args[0] for c in call.await_args_list],['restore'])
                prepare.assert_not_called()
        self.assertFalse(self.media.exists())

    async def test_backup_only_sync_fences_in_place_receipt_and_metadata_changes(self):
        import copy
        self.media.unlink()
        for mutation in ('receipt','metadata','replacement'):
            rec=self.rec
            rec['backup']=copy.deepcopy(self.ref);rec['viewer_samples']=[{'seconds':1,'viewers':9}]
            main.recordings['r1']=rec
            prior=rec['backup']; candidate={**prior,'verified_at':999}
            async def call(op,**kw):
                self.assertEqual(op,'sync_metadata')
                if mutation=='receipt':prior['verified_at']=456
                elif mutation=='metadata':rec['viewer_samples'][0]['viewers']=10
                else:main.recordings['r1']=dict(rec)
                return {'ref':candidate}
            with self.subTest(mutation=mutation),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_save_state_sync') as save:
                with self.assertRaisesRegex(RuntimeError,'Recording changed'):
                    await main._backup_one(rec,'gdrive:fixture','sync')
                save.assert_not_called()
                self.assertIs(rec['backup'],prior)

    async def test_sync_receipt_publication_refuses_revoked_worker_proof(self):
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        for kind in ('local','backup_only','mirror'):
            with self.subTest(kind=kind):
                self.rec['backup']=self.ref
                self.rec.pop('backup_copies',None)
                main.settings['backup_mirrors']=[]
                if kind=='backup_only':self.media.unlink()
                if kind=='mirror':main.settings['backup_mirrors']=[{'destination':'mirror:fixture'}]
                ops=[]
                async def call(op,**kw):
                    ops.append((op,kw))
                    if op=='ping':return {'proof_identity':{**ticket,'epoch':4}}
                    if op=='sync':return {**self.result,'proof_identity':ticket}
                    return {'ref':{**self.ref,'verified_at':999,
                                  **({'destination':'mirror:fixture'} if kind=='mirror' else {})},'proof_identity':ticket}
                with patch.object(main,'call_backup',side_effect=call),patch.object(main,'_save_state_sync') as save:
                    with self.assertRaisesRegex(RuntimeError,'proof'):
                        if kind=='mirror':await main._sync_mirrors(self.rec,self.ref)
                        else:await main._backup_one(self.rec,'gdrive:fixture','sync')
                    save.assert_not_called()
                self.assertEqual([op for op,kw in ops],[{'local':'sync','backup_only':'sync_metadata','mirror':'replicate'}[kind],'ping'])
                self.assertTrue(all(kw.get('proof_identity') is True for op,kw in ops))
                self.assertIs(self.rec['backup'],self.ref)
                self.assertNotIn('backup_copies',self.rec)

    async def test_buffered_backup_playback_refuses_committed_same_revision_revocation(self):
        import base64,sqlite3
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                async def call(op,**kw):
                    if op=='read_range':return {'data':base64.b64encode(payload).decode(),'proof_identity':ticket}
                    self.assertEqual(op,'ping')
                    # Non-cooperating writer invalidates the record without
                    # changing the revision or journal pathname.
                    with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                        revoked={**self.rec,'backup_error':'fixture revocation','backup_checksum_required':True}
                        db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id='r1'",(json.dumps(revoked),))
                    return {'proof_identity':ticket}
                with patch.object(main,'call_backup',side_effect=call):
                    response=await main._backup_preview(self.rec,SimpleNamespace(headers={}))
                    with self.assertRaisesRegex(RuntimeError,'Committed backup'):
                        await anext(response.body_iterator)
                self.assertTrue(main._state_load_failed)
                self.assertFalse(main._save_state_sync(durable=True))
                self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_error'],'fixture revocation')

    async def test_buffered_playback_rejects_same_revision_checkpoint_marker_change(self):
        import sqlite3,base64
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                async def call(op,**kw):
                    if op=='read_range':return {'data':base64.b64encode(payload).decode(),'proof_identity':ticket}
                    with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                        db.execute("DELETE FROM entities WHERE kind='settings' AND id=?",(state_store.REMOVAL_CHECKPOINT_KEY,))
                    return {'proof_identity':ticket}
                with patch.object(main,'call_backup',side_effect=call):
                    response=await main._backup_preview(self.rec,SimpleNamespace(headers={}))
                    with self.assertRaisesRegex(RuntimeError,'Committed backup'):
                        await anext(response.body_iterator)
                self.assertTrue(main._state_load_failed)

    async def test_backup_only_sync_rollback_preserves_receipt_after_failed_commit(self):
        self.media.unlink();self.rec['backup']=self.ref
        other={**self.ref,'destination':'other:fixture'}
        self.rec['backup_copies']=[other]
        with patch.object(main,'call_backup',AsyncMock(return_value={'ref':{**self.ref,'verified_at':999}})), \
             patch.object(main,'_save_state_sync',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'persist'):
                await main._backup_one(self.rec,'gdrive:fixture','sync')
        self.assertIs(self.rec['backup'],self.ref)
        self.assertEqual(self.rec['backup_copies'],[other])

    async def test_quick_check_rejects_stale_or_mismatched_receipt_and_failed_commit(self):
        for fault in ('receipt','metadata','policy','wrong_media','commit'):
            self.rec['viewer_samples']=[{'seconds':1,'viewers':9}]
            root,ref,_=self.quick_removal_fixture()
            updated={**ref,'quick_checked_at':999}
            async def call(op,**kw):
                if op=='check_local':
                    return {'verified':True}
                self.assertEqual(op,'check_fast')
                if fault=='receipt':ref['verified_at']=999
                elif fault=='metadata':self.rec['viewer_samples'][0]['viewers']+=1
                elif fault=='policy':main.settings['backup_fast_mounted_checks']=False
                elif fault=='wrong_media':updated['media']='unrelated'
                return {'ref':updated}
            with self.subTest(fault=fault),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_save_state_sync',return_value=False):
                with self.assertRaises(RuntimeError):await main._backup_one(self.rec,root,'check')
            self.assertIs(self.rec['backup'],ref)
            self.assertTrue(self.media.exists())

    async def test_nested_sync_does_not_publish_after_policy_or_metadata_change(self):
        for fault in ('receipt','metadata','policy','wrong_media'):
            self.rec['viewer_samples']=[{'seconds':1,'viewers':9}]
            root,ref,_=self.quick_removal_fixture(nested=True)
            updated={**ref,'quick_checked_at':999}
            async def call(op,**kw):
                if op=='check_local':return {'verified':True}
                self.assertEqual(op,'sync_metadata_fast')
                if fault=='receipt':ref['verified_at']=999
                elif fault=='metadata':self.rec['viewer_samples'][0]['viewers']+=1
                elif fault=='policy':main.settings['backup_legacy_nested_destination']['identity']['inode']=77
                elif fault=='wrong_media':updated['media']='unrelated'
                return {'ref':updated}
            with self.subTest(fault=fault),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_save_state_sync') as save:
                with self.assertRaises(RuntimeError):await main._backup_one(self.rec,root,'sync')
                save.assert_not_called()
            self.assertIs(self.rec['backup'],ref)

    async def test_evict_rejects_unrelated_sync_result_before_publication(self):
        for changes in ({'destination':'other:fixture'},{'bytes':1},
                        {'media':self.ref['media'].replace('/r1/','/other/')},
                        {'metadata_md5':'0'*32},{'signature':[1,2,3]},
                        {'verification_method':'size_and_metadata'}):
            candidate={**self.ref,**changes}
            with self.subTest(changes=changes),patch.object(main,'call_backup',AsyncMock(side_effect=[
                    {**self.result,'ref':candidate},{'verified':True}])) as call, \
                 patch.object(main,'_save_state_sync',return_value=True) as save:
                with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
                save.assert_not_called()
                self.assertEqual(call.await_count,1)
            self.assertTrue(self.media.exists())
            self.assertNotIn('backup',self.rec)

    async def test_full_check_failed_commit_does_not_publish_new_proof(self):
        import copy
        self.media.unlink();self.rec['backup']=self.ref
        before=copy.deepcopy(self.rec)
        with patch.object(main,'call_backup',AsyncMock(return_value={'verified':True})), \
             patch.object(main,'_save_state_sync',return_value=False):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','check')
        self.assertEqual(self.rec,before)

    async def test_catalog_recovery_rejects_cancelled_job_before_publishing(self):
        root,ref,job=self.quick_removal_fixture()
        job.update(quick_recover=True,catalog_legacy=False,catalog_target=main._catalog_location())
        relative=ref['media'].replace('/r1/','/r2/').rsplit('/',1)[0]+'/recording-'+ref['metadata_md5']+'.json'
        candidate={**ref,'media':ref['media'].replace('/r1/','/r2/')}
        candidate.pop('signature',None)
        candidate.pop('verified_at',None)
        data={**self.meta,'id':'r2'}
        raw=json.dumps({'schema':1,'media':candidate['media'],'md5':candidate['md5'],'bytes':candidate['bytes'],'recording':data},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
        candidate.update(metadata_md5=hashlib.md5(raw,usedforsecurity=False).hexdigest(),metadata_bytes=len(raw))
        relative=candidate['media'].rsplit('/',1)[0]+'/recording-'+candidate['metadata_md5']+'.json'
        candidate['metadata']=relative
        async def call(op,**kw):
            if op=='ping':return {'catalog_record_fast_protocol':1}
            job['state']='cancelling'
            return {'ref':candidate,'recording':{**self.meta,'id':'r2'}}
        with patch.object(main,'call_backup',side_effect=call),patch.object(main,'_save_state_sync') as save:
            with self.assertRaises(RuntimeError):await main._recover_one(relative,job)
            save.assert_not_called()
        self.assertNotIn('r2',main.recordings)

    async def test_mirror_sync_rejects_stale_primary_or_target_and_rolls_back_failed_commit(self):
        import copy
        target={'destination':'mirror:fixture','identity':None}
        for fault in ('primary','target','commit','wrong_receipt','success'):
            primary=copy.deepcopy(self.ref)
            self.rec['backup']=primary
            self.rec.pop('backup_copies',None)
            main.settings['backup_mirrors']=[dict(target)]
            mirror={**primary,'destination':target['destination']}
            async def call(op,**kw):
                self.assertEqual(op,'replicate')
                if fault=='primary':primary['verified_at']=999
                elif fault=='target':main.settings['backup_mirrors'][0]['destination']='changed:fixture'
                elif fault=='wrong_receipt':mirror['md5']='0'*32
                return {'ref':mirror}
            with self.subTest(fault=fault),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_save_state_sync',return_value=fault!='commit') as save:
                if fault=='success':
                    await main._sync_mirrors(self.rec,primary)
                    self.assertEqual(self.rec['backup_copies'],[mirror])
                else:
                    with self.assertRaises(RuntimeError):
                        await main._sync_mirrors(self.rec,primary)
                    self.assertNotIn('backup_copies',self.rec)
                    if fault!='commit':save.assert_not_called()

    async def test_full_check_does_not_refresh_any_receipt_if_later_mirror_fails(self):
        import copy
        self.media.unlink()
        primary=copy.deepcopy(self.ref);self.rec['backup']=primary
        first={**primary,'destination':'mirror:first'}
        second={**primary,'destination':'mirror:second'}
        self.rec['backup_copies']=[first,second]
        main.settings['backup_mirrors']=[{'destination':v['destination']} for v in (first,second)]
        before=copy.deepcopy(self.rec)
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'verified':True}]*3+[{'verified':False}])), \
             patch.object(main,'_save_state') as save:
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','check')
            self.assertEqual(self.rec,before)
            save.assert_not_called()

    async def test_eviction_rejects_expired_final_proof_after_commit(self):
        for quick in (False,True):
            # Independent scenario, not permission to downgrade a failed full proof.
            if quick:
                self.assertIs(self.rec['backup_checksum_required'],True)
                self.rec.pop('backup_checksum_required')
                self.assertTrue(main._removal_unresolved(self.rec))
                self.rec.pop('backup_removal')
            self.rec.pop('backup',None)
            self.rec.pop('backup_copies',None)
            if quick:
                dest,ref,job=self.quick_removal_fixture()
                responses=[{'verified':True},{'ref':{**ref,'quick_checked_at':999}}]
            else:
                dest,job='gdrive:fixture',None
                responses=[self.result,{'verified':True}]
            clock=[0]
            real_save=main._save_state_sync
            def save(*args,**kwargs):
                result=real_save(*args,**kwargs)
                clock[0]+=301
                return result
            with self.subTest(quick=quick),patch.object(main,'call_backup',AsyncMock(side_effect=responses)), \
                 patch.object(main.time,'monotonic',side_effect=lambda:clock[0]), \
                 patch.object(main,'_save_state_sync',side_effect=save):
                with self.assertRaisesRegex(RuntimeError,'expired|changed before removal'):
                    await main._backup_one(self.rec,dest,'evict',eviction_job=job)
            self.assertTrue(self.media.exists())

    async def test_evict_rejects_receipt_changed_during_final_verification(self):
        self.rec['backup']=self.ref
        async def call(op,**kw):
            if op=='sync':return self.result
            self.assertEqual(op,'verify')
            self.rec['backup']={**self.ref,'md5':'0'*32}
            return {'verified':True}
        with patch.object(main,'call_backup',side_effect=call):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())

    async def test_eviction_freezes_nested_metadata_across_worker_calls(self):
        for quick in (False,True):
            # Independent scenarios: the preceding rejected full check
            # now leaves a durable checksum-required marker and review.
            self.rec.pop('backup_checksum_required',None)
            if quick:
                self.assertTrue(main._removal_unresolved(self.rec))
                self.rec.pop('backup_removal')
            self.rec['viewer_samples']=[{'seconds':1,'viewers':9}]
            if quick:
                destination,ref,job=self.quick_removal_fixture()
            else:
                destination,ref,job='gdrive:fixture',self.ref,None
                self.rec['backup']=ref
            async def call(op,**kw):
                if op=='sync':return self.result
                if op=='check_local':return {'verified':True}
                self.rec['viewer_samples'][0]['viewers']=10
                return {'ref':ref} if quick else {'verified':True}
            with self.subTest(quick=quick),patch.object(main,'call_backup',side_effect=call):
                with self.assertRaisesRegex(RuntimeError,'metadata changed|Recording or backup changed'):
                    await main._backup_one(self.rec,destination,'evict',eviction_job=job)
            self.assertTrue(self.media.exists())

    async def test_backup_only_migration_rechecks_policy_and_preserves_committed_metadata(self):
        self.media.unlink()
        for failure in ('policy', 'commit', 'success'):
            self.rec['backup']=self.ref
            self.rec.pop('backup_copies',None)
            main.settings['backup_destination']='gdrive:next'
            updated={**self.ref,'verified_at':999}
            migrated={**updated,'destination':'gdrive:next'}
            async def call(op,**kw):
                if op=='sync_metadata':return {'ref':updated}
                self.assertEqual(op,'replicate')
                if failure=='policy':main.settings['backup_destination']='gdrive:changed'
                return {'ref':migrated}
            with self.subTest(failure=failure),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_save_state_sync',side_effect=[True,failure!='commit']) as save, \
                 patch.object(main,'_sync_mirrors',AsyncMock()),patch.object(main,'_save_state'):
                if failure=='success':
                    await main._backup_one(self.rec,'gdrive:next','sync')
                    self.assertIs(self.rec['backup'],migrated)
                else:
                    with self.assertRaisesRegex(RuntimeError,'Recording changed|persist'):
                        await main._backup_one(self.rec,'gdrive:next','sync')
                    self.assertIs(self.rec['backup'],updated)
                self.assertEqual(save.call_count,1 if failure=='policy' else 2)

    async def test_restore_rechecks_reserve_after_local_copy(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();ops=[]
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',side_effect=[True,True,False]) as space,patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'reserve exhausted'):await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual([c.args for c in space.call_args_list],[(2*self.ref['bytes'],),(self.ref['bytes'],),()])
        self.assertEqual(ops,['restore','discard_stage']);self.assertFalse(self.media.exists());self.assertFalse(list(self.root.glob('.streamrec-restore-*')))

    async def test_restore_revoked_after_preparation_retains_unpublished_output(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();ops=[]
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        async def call(op,**kw):
            ops.append(op)
            if op=='ping':return {'proof_identity':{**ticket,'epoch':4}}
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True,'proof_identity':ticket}
            self.assertEqual(op,'discard_stage');p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'proof'):
                await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertFalse(self.media.exists())
        self.assertEqual(ops,['restore','ping','discard_stage'])
        self.assertFalse(list(self.root.glob('.streamrec-restore-*')))
        self.assertFalse(list(stage.iterdir()))

    async def test_restore_refuses_late_committed_path_alias(self):
        import sqlite3
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        async def call(op,**kw):
            if op=='ping':
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    db.execute("INSERT INTO entities(kind,id,payload) VALUES('recordings','other',?)",
                               (json.dumps({'id':'other','filepath':str(self.media)}),))
                return {'proof_identity':ticket}
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True,'proof_identity':ticket}
            self.assertEqual(op,'discard_stage');p.unlink();return {}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
                 patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
                self.assertTrue(main._save_state_sync(durable=True))
                with self.assertRaisesRegex(RuntimeError,'Committed backup evidence'):
                    await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertTrue(main._state_load_failed)
                self.assertIn('other',state_store.load(main.STATE_FILE)['recordings'])
        self.assertFalse(self.media.exists())
        self.assertFalse(list(stage.iterdir()))

    async def test_restore_completion_preserves_post_publication_committed_conflict(self):
        import sqlite3
        from contextlib import contextmanager
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            self.assertEqual(op,'discard_stage');p.unlink();return {}
        original=main._committed_backup_guard
        @contextmanager
        def conflict(rec,**kw):
            with original(rec,**kw):
                yield
            if kw.get('writer_fence'):
                self.assertEqual(self.media.read_bytes(),payload)
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    db.execute("UPDATE entities SET payload=? WHERE kind='settings' AND id='backup_destination'",
                               (json.dumps('independent:fixture'),))
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
                 patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_committed_backup_guard',side_effect=conflict):
                self.assertTrue(main._save_state_sync(durable=True))
                old=json.loads(json.dumps(self.ref))
                with self.assertRaisesRegex(RuntimeError,'metadata commit failed'):
                    await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertTrue(main._state_load_failed)
                saved=state_store.load(main.STATE_FILE)
                self.assertEqual(saved['settings']['backup_destination'],'independent:fixture')
                self.assertEqual(saved['recordings']['r1']['backup'],old)
                self.assertEqual(self.rec['backup'],old)
                checkpoint.verify(saved)
        self.assertEqual(self.media.read_bytes(),payload)
        self.assertFalse(list(stage.iterdir()))

    async def test_restore_fences_competing_metadata_writer_through_publication(self):
        import sqlite3
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        publish=main._publish_prepared_restore
        def compete(prepared,target):
            with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3'),timeout=.01) as db:
                with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):
                    db.execute("UPDATE entities SET payload=payload WHERE kind='recordings' AND id='r1'")
            return publish(prepared,target)
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
                 patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_publish_prepared_restore',side_effect=compete):
                self.assertTrue(main._save_state_sync(durable=True))
                await main._backup_one(self.rec,'gdrive:fixture','restore')
            self.assertEqual(self.media.read_bytes(),payload)
            checkpoint.verify(state_store.load(main.STATE_FILE))
        self.assertFalse(list(stage.iterdir()))

    @unittest.skipUnless(main.os.name=='posix','checkpoint inode replacement')
    async def test_restore_rejects_replaced_checkpoint_during_final_worker_sample(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();ops=[]
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            checkpoint.advance({'channels':{},'settings':{},'recordings':{'r1':self.rec}})
            async def call(op,**kw):
                ops.append(op)
                if op=='ping':
                    clone=self.root/'checkpoint-copy';clone.write_bytes(checkpoint.path.read_bytes())
                    clone.chmod(0o600);clone.replace(checkpoint.path)
                    return {'proof_identity':ticket}
                p=stage/(kw['token']+'.media')
                if op=='restore':p.write_bytes(payload);return {'restored':True,'proof_identity':ticket}
                self.assertEqual(op,'discard_stage');p.unlink();return {}
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
                 patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
                with self.assertRaisesRegex(RuntimeError,'ownership'):
                    await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertTrue(main._state_load_failed)
            self.assertEqual(ops,['restore','ping','discard_stage'])
            self.assertFalse(self.media.exists())
            self.assertFalse(list(stage.iterdir()))

    @unittest.skipUnless(main.os.name=='posix','pinned directory displacement')
    async def test_final_removal_checks_parent_after_owner_sample(self):
        folder=self.root/'media';folder.mkdir()
        media=folder/'test.mp4';self.media.rename(media);self.rec['filepath']=str(media)
        self.rec['backup']=self.ref
        identity=main._local_media_identity(media)
        review={**main._new_removal_review(self.rec,media,identity,quick=False),'phase':'prepared'}
        self.rec['backup_removal']=review
        self.rec['backup_checksum_required']=True
        self.assertTrue(main._save_state_sync(durable=True))
        original=main._metadata_owner_current
        displaced=self.root/'displaced'
        def owner():
            folder.rename(displaced);folder.mkdir()
            (folder/'test.mp4').write_bytes(b'foreign')
            return original()
        with patch.object(main,'_require_removal_export'),patch.object(main,'_metadata_owner_current',side_effect=owner):
            with self.assertRaisesRegex(RuntimeError,'parent changed'):
                main._complete_local_eviction(self.rec,media,identity,deadline=main.time.monotonic()+5,
                    expected_review=review,expected_export=main._state_export_proof)
        self.assertEqual((displaced/'test.mp4').read_bytes(),b'fixture media')
        self.assertEqual(media.read_bytes(),b'foreign')
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'prepared')

    async def test_paused_restore_does_not_publish_after_local_copy(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();ops=[]
        job={'state':'running'}
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        original=main._prepare_restore_async
        async def prepare(*args):
            result=await original(*args)
            job['state']='pausing'
            return result
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
             patch.object(main,'_space_available',return_value=True), \
             patch.object(main,'call_backup',side_effect=call), \
             patch.object(main,'_prepare_restore_async',side_effect=prepare):
            with self.assertRaisesRegex(main.EvictionPolicyChanged,'paused'):
                await main._backup_one(self.rec,'gdrive:fixture','restore',operation_job=job)
        self.assertFalse(self.media.exists())
        self.assertEqual(ops,['restore','discard_stage'])
        self.assertFalse(list(self.root.glob('.streamrec-restore-*')))

    @unittest.skipUnless(main.sys.platform.startswith('linux'),'pinned Linux final-link durability')
    async def test_restore_fsync_failure_after_unlink_retains_output_without_commit(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();ops=[];observations=[]
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        real_fsync=main.os.fsync
        def fail_final(fd):
            if self.media.exists():
                observations.append((self.media.stat().st_nlink,list(self.root.glob('.streamrec-restore-*'))))
                if not observations[-1][1]:raise OSError('fixture final link sync failure')
            return real_fsync(fd)
        before=dict(self.ref)
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call),patch.object(main.os,'fsync',side_effect=fail_final),patch.object(main,'_save_state_sync',wraps=main._save_state_sync) as save:
            with self.assertRaisesRegex(OSError,'final link sync failure'):await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual(observations,[(1,[])]);self.assertEqual(self.media.read_bytes(),payload)
        self.assertEqual(self.ref,before);self.assertEqual(save.call_count,1)
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        self.assertEqual(saved['backup'],before)
        self.assertEqual(saved['backup_removal']['phase'],'restore_prepared')
        self.assertTrue(saved['backup_checksum_required'])
        self.assertIsNone(main._library_media_path(saved))
        self.assertEqual(ops,['restore','discard_stage'])

    async def test_cancelled_restore_waits_for_copy_and_never_publishes(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();entered=threading.Event();release=threading.Event();ops=[]
        original=main._prepare_restore_backup_file
        def prepare(staged,target,ref,cancelled):
            # Model a blocked local read; the copy may finish even after
            # cancellation. Publication must remain on the event loop.
            result=original(staged,target,ref)
            entered.set()
            if not release.wait(3):raise RuntimeError('fixture timeout')
            return result
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            self.assertTrue(release.is_set());p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call),patch.object(main,'_prepare_restore_backup_file',side_effect=prepare):
            task=asyncio.create_task(main._backup_one(self.rec,'gdrive:fixture','restore'))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait,2))
                task.cancel();await asyncio.sleep(.02);task.cancel();await asyncio.sleep(.02)
                self.assertFalse(task.done());self.assertEqual(ops,['restore']);self.assertFalse(self.media.exists())
                release.set()
                with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
            finally:
                release.set();await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(ops,['restore','discard_stage']);self.assertFalse(self.media.exists());self.assertFalse(list(self.root.glob('.streamrec-restore-*')))

    async def test_restore_rechecks_receipt_and_path_after_local_copy(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir();ops=[]
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        original=main._prepare_restore_async
        for mutation in ('receipt','path','record'):
            self.rec['backup']=self.ref;self.rec['filepath']=str(self.media);main.recordings['r1']=self.rec
            async def prepare(*args):
                result=await original(*args)
                if mutation=='receipt':self.rec['backup']={**self.ref,'verified_at':456}
                elif mutation=='path':self.rec['filepath']=str(self.root/'other.mp4')
                else:main.recordings['r1']=dict(self.rec)
                return result
            with self.subTest(mutation=mutation),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call),patch.object(main,'_prepare_restore_async',side_effect=prepare):
                with self.assertRaisesRegex(RuntimeError,'Recording changed'):await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertFalse(self.media.exists());self.assertFalse(list(self.root.glob('.streamrec-restore-*')))
        self.assertEqual(ops,['restore','discard_stage']*3)

    async def test_restore_verified_temporary_replacement_is_never_published_or_removed(self):
        stage=self.root/'stage.media';stage.write_bytes(self.media.read_bytes());target=self.root/'restored.mp4'
        prepared=main._prepare_restore_backup_file(stage,target,self.ref)
        tmp=prepared[0];owned=tmp.with_suffix('.owned');tmp.rename(owned);tmp.write_bytes(b'foreign')
        try:
            with self.assertRaisesRegex(RuntimeError,'changed'):main._publish_prepared_restore(prepared,target)
        finally:main._discard_prepared_restore(prepared)
        self.assertFalse(target.exists());self.assertEqual(tmp.read_bytes(),b'foreign');self.assertEqual(owned.read_bytes(),stage.read_bytes())

    async def test_restore_refuses_worker_revocation_during_admission_save(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        ticket={'schema':1,'instance':'1'*32,'epoch':3}
        original=main._save_state_sync
        revoked=False;ops=[]
        def save(*args,**kwargs):
            nonlocal revoked
            result=original(*args,**kwargs)
            if self.rec.get('backup_removal',{}).get('phase')=='restore_prepared':
                revoked=True
            return result
        async def call(op,**kw):
            ops.append(op)
            if op=='ping':return {'proof_identity':{**ticket,'epoch':4} if revoked else ticket}
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True,'proof_identity':ticket}
            self.assertEqual(op,'discard_stage');p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call),patch.object(main,'_save_state_sync',side_effect=save):
            with self.assertRaisesRegex(RuntimeError,'proof'):
                await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertFalse(self.media.exists())
        self.assertEqual(ops,['restore','ping','ping','discard_stage'])
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        self.assertEqual(saved['backup_removal']['phase'],'restore_prepared')
        self.assertTrue(saved['backup_checksum_required'])
        self.assertFalse(list(stage.iterdir()))

    async def test_restore_refuses_wrong_admission_export_bytes(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        original=main._export_state_json
        def export(*args,**kwargs):
            identity=original(*args,**kwargs)
            if self.rec.get('backup_removal',{}).get('phase')=='restore_prepared':
                data=json.loads(main.STATE_FILE.read_bytes())
                data['recordings']['r1'].pop('backup_checksum_required')
                main.STATE_FILE.write_text(json.dumps(data))
                return main._state_export_identity()
            return identity
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            self.assertEqual(op,'discard_stage');p.unlink();return {}
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
                 patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_export_state_json',side_effect=export):
                self.assertTrue(main._save_state_sync(durable=True))
                with self.assertRaisesRegex(RuntimeError,'export'):
                    await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertFalse(main._state_export_current)
                saved=state_store.load(main.STATE_FILE)
                self.assertTrue(saved['recordings']['r1']['backup_checksum_required'])
                self.assertEqual(saved['recordings']['r1']['backup_removal']['phase'],'restore_prepared')
                checkpoint.verify(saved)
        self.assertFalse(self.media.exists())
        self.assertFalse(list(stage.iterdir()))

    async def test_restore_refuses_path_replacement_during_stage_cleanup(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        displaced=self.root/'verified-displaced.mp4'
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            self.assertEqual(op,'discard_stage')
            p.unlink()
            self.media.rename(displaced);self.media.write_bytes(b'foreign')
            return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
            with self.assertRaisesRegex(RuntimeError,'changed'):
                await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertIsNone(main._library_media_path(self.rec))
        self.assertEqual(self.media.read_bytes(),b'foreign')
        self.assertEqual(displaced.read_bytes(),payload)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup_removal']['phase'],'restored')

    async def test_restore_refuses_replacement_after_verified_publication(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        original=main._publish_prepared_restore
        def publish(*args):
            result=original(*args)
            self.media.rename(self.root/'verified-original.mp4')
            self.media.write_bytes(b'foreign')
            return result
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint),patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'), \
                 patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call), \
                 patch.object(main,'_publish_prepared_restore',side_effect=publish):
                self.assertTrue(main._save_state_sync(durable=True))
                with self.assertRaisesRegex(RuntimeError,'changed'):
                    await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertIsNone(main._library_media_path(self.rec))
                saved=state_store.load(main.STATE_FILE)
                self.assertEqual(saved['recordings']['r1']['backup_removal']['phase'],'restore_prepared')
                checkpoint.verify(saved)
        self.assertEqual(self.media.read_bytes(),b'foreign')
        self.assertEqual((self.root/'verified-original.mp4').read_bytes(),payload)

    async def test_restored_witness_refuses_later_reused_path(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        stage=self.root/'staging';stage.mkdir()
        async def call(op,**kw):
            p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
            await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual(main._library_media_path(self.rec),self.media)
        self.media.rename(self.root/'original.mp4');self.media.write_bytes(payload)
        saved=state_store.load(main.STATE_FILE)['recordings']['r1']
        with patch.object(main,'recordings',{'r1':saved}),patch.object(main,'call_backup',AsyncMock()) as worker:
            self.assertIsNone(main._library_media_path(saved))
            with self.assertRaises(main.HTTPException) as exc:
                await main.download_recording('r1',SimpleNamespace(headers={}))
            self.assertEqual(exc.exception.status_code,409)
            with self.assertRaises(RuntimeError):await main._backup_one(saved,'gdrive:fixture','sync')
            worker.assert_not_awaited()

    async def test_legacy_restored_witness_preserves_valid_signature_but_refuses_reuse(self):
        self.rec['backup']=self.ref
        ident=main._local_media_identity(self.media)
        witness=main._new_removal_review(self.rec,self.media,ident,quick=False)
        self.rec['backup_removal']={**witness,'phase':'restored'}
        self.assertEqual(main._library_media_path(self.rec),self.media)
        self.media.rename(self.root/'legacy-original.mp4')
        self.media.write_bytes(b'fixture media')
        self.assertIsNone(main._library_media_path(self.rec))
        with patch.object(main,'call_backup',AsyncMock()) as worker:
            with self.assertRaises(RuntimeError):
                await main._backup_one(self.rec,'gdrive:fixture','sync')
            worker.assert_not_awaited()

    @unittest.skipUnless(main.sys.platform.startswith('linux'),'Linux restore publication')
    async def test_restore_admission_crash_keeps_review_across_two_restarts(self):
        import subprocess,sys
        script="""
import asyncio,json,os,sys
from pathlib import Path
from unittest.mock import patch
import main,state_store
root=Path(sys.argv[1]);phase=sys.argv[2];media=root/'fixture.mp4'
main.RECORDINGS_DIR=root;main.STATE_FILE=root/'state.json';main.HARDENED=True
main.BACKUP_SOCKET=root/'worker.sock'
main.recordings={};main.channels={};main.settings={'backup_destination':'gdrive:fixture'}
main._state_load_failed=False;main._state_owner_revision=None
with state_store.application_owner(main.STATE_FILE) as owner:
    main._state_owner_check=owner;main._state_removal_checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
    if phase=='restart':
        main._load_state();assert not main._state_load_failed
        rec=main.recordings['r1'];witness=rec['backup_removal']
        assert witness['schema']==2 and witness['phase']=='restore_prepared'
        assert rec['backup_checksum_required'] is True
        assert main._library_media_path(rec) is None
        assert main._backup_playback_policy(rec)[0] is None
        async def forbidden(*args,**kw):raise AssertionError('unexpected worker operation')
        with patch.object(main,'call_backup',side_effect=forbidden):
            for action in ('check','restore','evict','sync'):
                try:asyncio.run(main._backup_one(rec,'gdrive:fixture',action))
                except RuntimeError:pass
                else:raise AssertionError('interrupted restore adopted')
        main._state_removal_checkpoint.verify(state_store.load(main.STATE_FILE))
        sys.exit(0)
    ref=json.loads(sys.argv[3])
    rec={'id':'r1','status':'completed','filepath':str(media),'bytes':ref['bytes'],
         'filename':media.name,'created_at':100,'backup':ref,'local_removed_at':125}
    main.recordings={'r1':rec}
    assert main._save_state_sync(durable=True)
    stage=root/'staging';stage.mkdir()
    async def call(op,**kw):
        assert op=='restore'
        (stage/(kw['token']+'.media')).write_bytes(b'fixture media')
        return {'restored':True}
    publish=main._publish_prepared_restore
    def crash(*args):
        if phase=='after':publish(*args)
        os._exit(75)
    with patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call),patch.object(main,'_publish_prepared_restore',side_effect=crash):
        asyncio.run(main._backup_one(rec,'gdrive:fixture','restore'))
raise AssertionError('restore crash point not reached')
"""
        for phase in ('before','after'):
            with self.subTest(phase=phase):
                root=self.root/('restore-crash-'+phase);root.mkdir()
                media=root/'fixture.mp4'
                def run(mode):
                    return subprocess.run([sys.executable,'-B','-c',script,str(root),mode,json.dumps(self.ref)],timeout=12,capture_output=True)
                result=run(phase)
                self.assertEqual(result.returncode,75,result.stderr.decode(errors='replace')[-2000:])
                if phase=='after':
                    self.assertEqual(media.read_bytes(),b'fixture media')
                else:
                    self.assertFalse(media.exists())
                    self.assertEqual(len(list(root.glob('.streamrec-restore-*'))),1)
                state=state_store.load(root/'state.json')['recordings']['r1']
                self.assertEqual(state['backup_removal']['phase'],'restore_prepared')
                retained=list((root/'staging').glob('*.media'))
                self.assertEqual(len(retained),1)
                for reused in (False,True):
                    if reused:
                        if media.exists():media.rename(root/'retained-output.mp4')
                        media.write_bytes(b'foreign')
                    result=run('restart')
                    self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace')[-2000:])
                    self.assertEqual(retained[0].read_bytes(),b'fixture media')
                    if reused:self.assertEqual(media.read_bytes(),b'foreign')
                    elif phase=='after':self.assertEqual(media.read_bytes(),b'fixture media')
                    else:self.assertFalse(media.exists())
                if phase=='after':
                    self.assertEqual((root/'retained-output.mp4').read_bytes(),b'fixture media')
                else:
                    self.assertEqual(next(root.glob('.streamrec-restore-*')).read_bytes(),b'fixture media')

    @unittest.skipUnless(main.sys.platform.startswith('linux'),'Linux staged namespace')
    async def test_second_stage_move_refuses_substituted_private_name(self):
        original_move=main._move_removal_name;original_unlink=main.os.unlink
        swapped=[];displaced=self.root/'displaced.mp4'
        def replace(stage_fd,name):
            stage=Path(main.os.readlink(f'/proc/self/fd/{stage_fd}'))
            (stage/name).rename(displaced);(stage/name).write_bytes(b'foreign')
            swapped.append(stage)
        def move(src,name,dst):
            if Path(main.os.readlink(f'/proc/self/fd/{src}')).name.startswith('.streamrec-removal-'):
                replace(src,name)
            return original_move(src,name,dst)
        def unlink(name,*args,**kw):
            fd=kw.get('dir_fd')
            if name==self.media.name and fd is not None and not swapped:
                replace(fd,name)
            return original_unlink(name,*args,**kw)
        with patch.object(main,'_move_removal_name',side_effect=move),patch.object(main.os,'unlink',side_effect=unlink), \
             patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertEqual(displaced.read_bytes(),b'fixture media')
        files=list(self.root.glob('.streamrec-removal-*/**/test.mp4'))
        self.assertEqual(len(files),1);self.assertEqual(files[0].read_bytes(),b'foreign')
        self.assertEqual(main._removal_observation(self.rec,self.rec['backup_removal']),'changed')

    async def test_channel_pruning_rechecks_policy_after_yield(self):
        main.settings['backup_destination']=''
        self.channel['max_streams']=1
        self.rec['created_at']=500
        for i in range(3):
            rid=f'older{i}';path=self.root/(rid+'.mp4');path.write_bytes(b'fixture')
            main.recordings[rid]={**self.rec,'id':rid,'filepath':str(path),'created_at':i}
        done=asyncio.Event();original=main._remove_unmanaged_media
        def remove(rec):
            original(rec);done.set()
        async def change():
            await done.wait();self.channel['max_streams']=0
        task=asyncio.create_task(change())
        try:
            with patch.object(main,'_remove_unmanaged_media',side_effect=remove):
                result=main._prune_channel_recordings('c1')
                if asyncio.iscoroutine(result):await result
            await task
        finally:
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(len(main.recordings),3)
        self.assertIn('r1',main.recordings)

    async def test_restore_publishes_verified_output_and_only_committed_receipt(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        self.rec['local_removed_at']=125;self.rec['backup_error']='previous error'
        stage=self.root/'staging';stage.mkdir();ops=[]
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        before=dict(self.ref)
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
            original=main._save_state_sync
            def save(*args,**kwargs):
                if self.media.exists():return False
                return original(*args,**kwargs)
            with patch.object(main,'_save_state_sync',side_effect=save) as saved:
                with self.assertRaisesRegex(RuntimeError,'metadata commit failed'):await main._backup_one(self.rec,'gdrive:fixture','restore')
                self.assertEqual(saved.call_count,2)
            self.assertEqual(self.media.read_bytes(),payload);self.assertEqual(self.ref,before)
            self.assertEqual(self.rec['local_removed_at'],125);self.assertEqual(self.rec['backup_error'],'previous error')
            persisted=state_store.load(main.STATE_FILE)['recordings']['r1']
            self.assertEqual(persisted['backup'],before)
            self.assertEqual(persisted['backup_removal']['phase'],'restore_prepared')
            self.assertTrue(persisted['backup_checksum_required'])
            # Interrupted admission must not adopt or remove even the exact output.
            with patch.object(main,'call_backup',AsyncMock()) as worker:
                for action in ('check','sync','evict','restore'):
                    with self.assertRaises(RuntimeError):
                        await main._backup_one(self.rec,'gdrive:fixture',action)
                worker.assert_not_awaited()
            self.assertIsNone(main._library_media_path(self.rec))
        self.assertEqual(self.media.read_bytes(),payload)
        self.assertEqual(ops,['restore','discard_stage'])

    async def test_restore_success_commits_new_identity_and_receipt(self):
        payload=self.media.read_bytes();self.media.unlink();self.rec['backup']=self.ref
        self.rec['local_removed_at']=125;self.rec['backup_error']='previous error'
        stage=self.root/'staging';stage.mkdir();ops=[]
        async def call(op,**kw):
            ops.append(op);p=stage/(kw['token']+'.media')
            if op=='restore':p.write_bytes(payload);return {'restored':True}
            p.unlink();return {}
        with patch.object(main,'BACKUP_SOCKET',self.root/'worker.sock'),patch.object(main,'_space_available',return_value=True),patch.object(main,'call_backup',side_effect=call):
            await main._backup_one(self.rec,'gdrive:fixture','restore')
        self.assertEqual(self.media.read_bytes(),payload);self.assertNotIn('local_removed_at',self.rec)
        self.assertEqual(self.rec['backup']['signature'],main._backup_signature(self.media))
        self.assertEqual(self.rec['backup_removal']['file'],list(main._local_media_identity(self.media)))
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup'],self.rec['backup'])
        self.assertEqual(ops,['restore','discard_stage'])

    @unittest.skipUnless(main.os.name=='posix','synthetic pathname alias')
    async def test_unmanaged_deletion_and_retention_never_follow_recording_alias(self):
        target=self.root/'other.mp4'
        self.media.rename(target);self.media.symlink_to(target)
        main.settings.update(backup_destination='',retention_days=1)
        self.channel['max_streams']=1
        main.recordings['newer']={'id':'newer','channel_id':'c1','status':'completed','created_at':200}
        with patch.object(main,'_save_state'):
            await main._prune_channel_recordings('c1')
            self.assertEqual(target.read_bytes(),b'fixture media')
            self.assertIn('r1',main.recordings)
            await main._run_retention_cleanup()
            self.assertEqual(target.read_bytes(),b'fixture media')
            self.assertIn('r1',main.recordings)
            with self.assertRaises(main.HTTPException):
                await main.delete_recording('r1')
        self.assertEqual(target.read_bytes(),b'fixture media')
        self.assertTrue(self.media.is_symlink())

    async def test_unmanaged_deletion_protects_invalidation_without_receipt(self):
        self.rec['backup_checksum_required']=True
        self.rec['backup_error']='fixture interrupted proof'
        main.settings.update(backup_destination='',retention_days=1)
        self.channel['max_streams']=1
        main.recordings['newer']={'id':'newer','channel_id':'c1','status':'completed','created_at':200}
        with patch.object(main,'_save_state'):
            await main._prune_channel_recordings('c1')
            await main._run_retention_cleanup()
            with self.assertRaises(main.HTTPException) as exc:
                await main.delete_recording('r1')
        self.assertEqual(exc.exception.status_code,409)
        self.assertIn('r1',main.recordings)
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_unmanaged_delete_crash_keeps_review_through_two_process_restarts(self):
        import subprocess,sys
        script = """
import asyncio,os,sys
from pathlib import Path
from unittest.mock import patch
import main,state_store
root=Path(sys.argv[1]);phase=sys.argv[2];media=root/'test.mp4'
main.RECORDINGS_DIR=root;main.STATE_FILE=root/'state.json'
main.recordings={};main.channels={};main.settings={'backup_destination':''}
main.HARDENED=True;main._state_load_failed=False
with state_store.application_owner(main.STATE_FILE) as owner:
    main._state_owner_check=owner
    main._state_removal_checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
    if phase=='restart':
        main._load_state()
        rec=main.recordings['r1']
        assert rec['backup_error']==main._UNMANAGED_DELETE_PENDING
        assert main._library_media_path(rec) is None
        try:asyncio.run(main.delete_recording('r1'))
        except main.HTTPException as exc:assert exc.status_code==409
        else:raise AssertionError('ambiguous removal retried')
        sys.exit(0)
    main.recordings['r1']={'id':'r1','status':'completed','filepath':str(media),
        'filename':media.name,'bytes':13,'created_at':100}
    assert main._save_state_sync(durable=True)
    unlink=main._unlink_admitted_unmanaged_media
    def crash(*args,**kwargs):
        if phase=='after':unlink(*args,**kwargs)
        os._exit(73)
    with patch.object(main,'_unlink_admitted_unmanaged_media',side_effect=crash):
        asyncio.run(main.delete_recording('r1'))
raise AssertionError('crash point not reached')
"""
        for phase in ('before','after'):
            with self.subTest(phase=phase):
                root=self.root/phase;root.mkdir()
                path=root/'test.mp4';path.write_bytes(b'fixture media')
                child=subprocess.run([sys.executable,'-B','-c',script,str(root),phase],
                                     timeout=10,capture_output=True)
                self.assertEqual(child.returncode,73,child.stderr.decode(errors='replace')[-2000:])
                self.assertEqual(path.exists(),phase=='before')
                for state in (state_store.load(root/'state.json'),json.loads((root/'state.json').read_text())):
                    self.assertEqual(state['recordings']['r1']['backup_error'],main._UNMANAGED_DELETE_PENDING)
                if phase=='after':path.write_bytes(b'foreign')
                for _ in range(2):
                    child=subprocess.run([sys.executable,'-B','-c',script,str(root),'restart'],
                                         timeout=10,capture_output=True)
                    self.assertEqual(child.returncode,0,child.stderr.decode(errors='replace')[-2000:])
                    self.assertEqual(path.read_bytes(),b'fixture media' if phase=='before' else b'foreign')

    async def test_unmanaged_delete_success_is_committed_and_rollback_guarded(self):
        main.settings['backup_destination']=''
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                self.assertEqual(await main.delete_recording('r1'),{'ok':True})
                self.assertFalse(self.media.exists())
                self.assertNotIn('r1',main.recordings)
                self.assertNotIn('r1',json.loads(main.STATE_FILE.read_text())['recordings'])
                data=state_store.load(main.STATE_FILE,owner=owner,verify=checkpoint.verify)
                self.assertNotIn('r1',data['recordings'])
                self.assertEqual(len(checkpoint.chain),3)

    async def test_removal_witness_quarantines_reused_local_path(self):
        self.rec['backup']=self.ref
        review=main._new_removal_review(self.rec,self.media,main._local_media_identity(self.media),quick=False)
        self.media.rename(self.root/'original.mp4')
        self.media.write_bytes(b'foreign media')
        for phase in ('pending','prepared','completed','reconciled_absent','reconciled_present'):
            with self.subTest(phase=phase):
                self.rec['backup_removal']={**review,'phase':phase}
                self.assertIsNone(main._library_media_path(self.rec))
                for endpoint in (main.download_recording,main.preview_recording):
                    with self.assertRaises(main.HTTPException) as exc:
                        await endpoint('r1',SimpleNamespace(headers={}))
                    self.assertEqual(exc.exception.status_code,409)
                with patch.object(main,'_space_available',return_value=False) as space:
                    with self.assertRaises(main.HTTPException) as exc:
                        await main.cut_recording('r1',main.CutRecordingRequest(start_time=0,end_time=1))
                    self.assertEqual(exc.exception.status_code,409)
                    space.assert_not_called()
        self.assertEqual(self.media.read_bytes(),b'foreign media')

    async def test_buffered_local_read_refuses_record_replacement_before_delivery(self):
        response=await main.download_recording('r1',SimpleNamespace(headers={}))
        original=main._owned_media_io
        async def io(fn,*args,**kwargs):
            result=await original(fn,*args,**kwargs)
            if isinstance(result,bytes):
                main.recordings['r1']={**self.rec,'backup_error':main._RECOVERY_PENDING}
            return result
        with patch.object(main,'_owned_media_io',side_effect=io):
            try:
                with self.assertRaises((RuntimeError,OSError)):
                    await anext(response.body_iterator)
            finally:await response.body_iterator.aclose()
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_unmanaged_admission_refuses_replaced_prior_export(self):
        main.settings['backup_destination']=''
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                before=state_store.load(main.STATE_FILE)
                replacement={**before,'recordings':{**before['recordings'],'other':{'id':'other','filepath':str(self.media)}}}
                clone=self.root/'clone.json';clone.write_text(json.dumps(replacement));clone.replace(main.STATE_FILE)
                raw=main.STATE_FILE.read_bytes()
                with self.assertRaises(main.HTTPException):await main.delete_recording('r1')
                self.assertTrue(self.media.exists())
                self.assertEqual(main.STATE_FILE.read_bytes(),raw)
                self.assertEqual(state_store.load(main.STATE_FILE),before)

    @unittest.skipUnless(main.sys.platform.startswith('linux'),'Linux rename boundary')
    async def test_removal_preserves_foreign_inode_swapped_at_namespace_operation(self):
        import os
        original_unlink=os.unlink
        original_move=getattr(main,'_move_removal_name',None)
        parent=self.root.stat()
        for ordinary in (True,False):
            with self.subTest(ordinary=ordinary):
                self.rec.pop('backup_error',None);self.rec.pop('backup_removal',None)
                self.rec.pop('backup_checksum_required',None);self.rec.pop('backup',None)
                self.media.write_bytes(b'fixture media')
                main.recordings['r1']=self.rec
                main.settings['backup_destination']='' if ordinary else 'gdrive:fixture'
                displaced=self.root/('displaced-'+str(ordinary)+'.mp4')
                swapped=[]
                def swap():
                    self.media.rename(displaced);self.media.write_bytes(b'foreign media');swapped.append(True)
                def unlink(path,*args,**kwargs):
                    fd=kwargs.get('dir_fd')
                    if path==self.media.name and fd is not None and os.fstat(fd).st_ino==parent.st_ino and not swapped:swap()
                    return original_unlink(path,*args,**kwargs)
                def move(*args,**kwargs):
                    swap()
                    return original_move(*args,**kwargs)
                with patch.object(main.os,'unlink',side_effect=unlink),patch.object(main,'_move_removal_name',side_effect=move,create=True), \
                     patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
                    if ordinary:
                        with self.assertRaises(main.HTTPException):await main.delete_recording('r1')
                    else:
                        self.ref['signature']=main._backup_signature(self.media);self.result['signature']=self.ref['signature']
                        with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
                self.assertTrue(swapped)
                self.assertEqual(displaced.read_bytes(),b'fixture media')
                candidates=list(self.root.glob('.streamrec-removal-*/test.mp4'))
                self.assertEqual(len(candidates),1)
                self.assertEqual(candidates[0].read_bytes(),b'foreign media')
                saved=state_store.load(main.STATE_FILE)['recordings']['r1']
                self.assertTrue(saved.get('backup_error') or saved.get('backup_checksum_required'))
                if not ordinary:self.assertEqual(main._removal_observation(self.rec,saved['backup_removal']),'changed')
                # Fixture-only cleanup; no automatic adoption of the staged name.
                candidates[0].unlink();candidates[0].parent.rmdir()

    async def test_retention_yields_and_honors_policy_change_between_durable_deletions(self):
        main.settings.update(backup_destination='',retention_days=1)
        for i in range(3):
            rid=f'old{i}';path=self.root/(rid+'.mp4');path.write_bytes(b'fixture')
            main.recordings[rid]={**self.rec,'id':rid,'filepath':str(path),'filename':path.name,'bytes':7}
        finished=asyncio.Event()
        original=main._remove_unmanaged_media
        def remove(rec):
            original(rec)
            finished.set()
        async def change_policy():
            await finished.wait()
            main.settings['retention_days']=0
        task=asyncio.create_task(change_policy())
        try:
            with patch.object(main,'_remove_unmanaged_media',side_effect=remove):
                await main._run_retention_cleanup()
            await task
        finally:
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(set(main.recordings),{'old0','old1','old2'})
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings'].keys(),main.recordings.keys())

    @unittest.skipUnless(main.sys.platform.startswith('linux'),'Linux removal staging')
    async def test_staged_removal_crash_refuses_reconciliation_across_restarts(self):
        import subprocess,sys
        script="""
import asyncio,os,sys,json
from pathlib import Path
from unittest.mock import patch
import main,state_store
root=Path(sys.argv[1]);phase=sys.argv[2];media=root/'fixture.mp4'
main.RECORDINGS_DIR=root;main.STATE_FILE=root/'state.json';main.HARDENED=True
main.recordings={};main.channels={};main.settings={'backup_destination':'gdrive:fixture'}
main._state_load_failed=False
with state_store.application_owner(main.STATE_FILE) as owner:
    main._state_owner_check=owner;main._state_removal_checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
    if phase=='restart':
        main._load_state();rec=main.recordings['r1']
        assert rec['backup_removal']['phase']=='prepared'
        assert main._removal_observation(rec,rec['backup_removal'])=='changed'
        assert main._library_media_path(rec) is None
        async def forbidden(*args,**kw):raise AssertionError('unexpected worker operation')
        with patch.object(main,'call_backup',side_effect=forbidden):
            for action in ('check','restore','evict','sync'):
                try:asyncio.run(main._backup_one(rec,'gdrive:fixture',action))
                except RuntimeError:pass
                else:raise AssertionError('staged removal adopted')
        sys.exit(0)
    rec={'id':'r1','status':'completed','filepath':str(media),'bytes':7,'filename':media.name,'created_at':100}
    rec['backup']={'fixture':True}
    main.recordings={'r1':rec}
    ident=main._local_media_identity(media)
    review={**main._new_removal_review(rec,media,ident,quick=False),'phase':'prepared'}
    rec['backup_removal']=review;rec['backup_checksum_required']=True
    assert main._save_state_sync(durable=True)
    move=main._move_removal_name
    def crash(*args):
        move(*args)
        os._exit(73)
    with patch.object(main,'_move_removal_name',side_effect=crash):
        main._complete_local_eviction(rec,media,ident,deadline=main.time.monotonic()+5,expected_review=review,expected_export=main._state_export_proof)
raise AssertionError('crash point not reached')
"""
        root=self.root/'stage-crash';root.mkdir()
        media=root/'fixture.mp4';media.write_bytes(b'fixture')
        result=subprocess.run([sys.executable,'-B','-c',script,str(root),'crash'],timeout=10,capture_output=True)
        self.assertEqual(result.returncode,73,result.stderr.decode(errors='replace')[-2000:])
        staged=list(root.glob('.streamrec-removal-*/fixture.mp4'))
        self.assertEqual(len(staged),1)
        self.assertFalse(media.exists())
        self.assertEqual(staged[0].read_bytes(),b'fixture')
        for recreated in (False,True):
            if recreated:media.write_bytes(b'foreign')
            result=subprocess.run([sys.executable,'-B','-c',script,str(root),'restart'],timeout=10,capture_output=True)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace')[-2000:])
            self.assertEqual(staged[0].read_bytes(),b'fixture')
            if recreated:self.assertEqual(media.read_bytes(),b'foreign')
            else:self.assertFalse(media.exists())

    async def test_unmanaged_delete_requires_durable_pending_before_unlink(self):
        main.settings['backup_destination']=''
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                with patch.object(state_store,'save',side_effect=OSError('fixture disk full')), \
                     patch.object(main,'_schedule_save_state'):
                    with self.assertRaises(main.HTTPException):
                        await main.delete_recording('r1')
                self.assertEqual(self.media.read_bytes(),b'fixture media')
                self.assertIs(main.recordings['r1'],self.rec)

    async def test_unmanaged_delete_preserves_post_unlink_conflict_and_restart_review(self):
        import os,sqlite3
        main.settings['backup_destination']=''
        unlink=os.unlink
        removed=False
        def conflict(path,*args,**kw):
            nonlocal removed
            result=unlink(path,*args,**kw)
            if str(path)==self.media.name:removed=True
            return result
        # Change the committed row after the short unlink writer fence exits.
        original=main._unmanaged_writer_fence
        from contextlib import contextmanager
        @contextmanager
        def fence(rec):
            with original(rec):yield
            if removed:
                with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                    value=json.loads(db.execute("SELECT payload FROM entities WHERE kind='recordings' AND id='r1'").fetchone()[0])
                    value['is_favorite']=True
                    db.execute("UPDATE entities SET payload=? WHERE kind='recordings' AND id='r1'",(json.dumps(value),))
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.assertTrue(main._save_state_sync(durable=True))
                with patch.object(main.os,'unlink',side_effect=conflict), \
                     patch.object(main,'_unmanaged_writer_fence',side_effect=fence),patch.object(main,'_schedule_save_state'):
                    with self.assertRaises(main.HTTPException):await main.delete_recording('r1')
                self.assertTrue(removed)
                self.assertFalse(self.media.exists())
                self.assertIn('r1',main.recordings)
        for _ in range(2):
            with state_store.application_owner(main.STATE_FILE) as owner:
                fresh=state_store.RemovalCheckpoint(main.STATE_FILE)
                data=state_store.load(main.STATE_FILE,owner=owner,verify=fresh.verify)
                state_store.require_removal_continuity(main.STATE_FILE,data,checkpoint=fresh)
                self.assertTrue(data['recordings']['r1']['backup_error'])
                self.assertIs(data['recordings']['r1']['is_favorite'],True)

    async def test_pending_recovery_blocks_direct_local_media_entrypoints(self):
        self.rec['backup_error']=main._RECOVERY_PENDING
        request=SimpleNamespace(headers={})
        for endpoint in (main.download_recording,main.preview_recording):
            with self.subTest(endpoint=endpoint.__name__),patch.object(main,'_local_media_response') as response:
                with self.assertRaises(main.HTTPException) as exc:await endpoint('r1',request)
                self.assertEqual(exc.exception.status_code,409)
                response.assert_not_called()
        with patch.object(main,'_space_available',return_value=False) as space:
            with self.assertRaises(main.HTTPException) as exc:
                await main.cut_recording('r1',main.CutRecordingRequest(start_time=0,end_time=1))
            self.assertEqual(exc.exception.status_code,409)
            space.assert_not_called()
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_unmanaged_deletion_refuses_committed_path_alias_and_policy(self):
        import sqlite3
        for fault in ('alias','policy'):
            with self.subTest(fault=fault):
                if not self.media.exists():self.media.write_bytes(b'fixture media')
                main.recordings['r1']=self.rec
                main.settings['backup_destination']=''
                main._state_load_failed=False
                with state_store.application_owner(main.STATE_FILE) as owner:
                    with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None):
                        _,main._state_owner_revision=state_store.load(main.STATE_FILE,with_revision=True)
                        self.assertTrue(main._save_state_sync(durable=True))
                        with sqlite3.connect(main.STATE_FILE.with_suffix('.sqlite3')) as db:
                            if fault=='alias':
                                db.execute("INSERT INTO entities(kind,id,payload) VALUES('recordings','other',?)",
                                           (json.dumps({'id':'other','filepath':str(self.media)}),))
                            else:
                                db.execute("UPDATE entities SET payload=? WHERE kind='settings' AND id='backup_destination'",
                                           (json.dumps('new:fixture'),))
                        with self.assertRaises(main.HTTPException):await main.delete_recording('r1')
                        self.assertTrue(main._state_load_failed)
                        self.assertEqual(self.media.read_bytes(),b'fixture media')
                        self.assertIn('r1',main.recordings)

    async def test_unmanaged_deletion_refuses_stale_memory_after_committed_backup(self):
        main.settings['backup_destination']=''
        with state_store.application_owner(main.STATE_FILE) as owner:
            checkpoint=state_store.RemovalCheckpoint(main.STATE_FILE)
            with patch.object(main,'_state_owner_check',owner),patch.object(main,'_state_owner_revision',None), \
                 patch.object(main,'_state_removal_checkpoint',checkpoint):
                self.rec['backup']=self.ref
                self.assertTrue(main._save_state_sync(durable=True))
                self.rec.pop('backup')
                with self.assertRaises(main.HTTPException):
                    await main.delete_recording('r1')
                self.assertTrue(main._state_load_failed)
                self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['r1']['backup'],self.ref)
        self.assertEqual(self.media.read_bytes(),b'fixture media')

    async def test_capture_review_index_survives_retention_and_explicit_delete(self):
        self.rec['capture_recovery_review']={'legacy_path':str(self.media)}
        self.channel['max_streams']=1
        main.recordings['newer']={'id':'newer','channel_id':'c1','status':'completed','created_at':200}
        main.settings.update(backup_destination='',retention_days=1)
        with patch.object(main,'_save_state'):
            await main._prune_channel_recordings('c1')
            await main._run_retention_cleanup()
            with self.assertRaises(main.HTTPException) as exc:
                await main.delete_recording('r1')
        self.assertEqual(exc.exception.status_code,409)
        self.assertIn('r1',main.recordings)
        self.assertTrue(self.media.exists())

    async def test_restore_rejects_symlink_stage_and_destination(self):
        stage=self.root/'stage.media';stage.symlink_to(self.media)
        with self.assertRaises(RuntimeError):main._restore_backup_file(stage,self.root/'new.mp4',self.ref)
        self.assertTrue(self.media.exists())
        stage.unlink();stage.write_bytes(self.media.read_bytes())
        dest=self.root/'dangling.mp4';dest.symlink_to(self.root/'missing')
        with self.assertRaises(RuntimeError):main._restore_backup_file(stage,dest,self.ref)
        self.assertTrue(dest.is_symlink())

    async def test_metadata_excludes_credentials_and_old_account_is_preserved(self):
        self.rec.update(url='https://www.tiktok.com/@creator/live?token=secret',log=['secret'],ch_password='secret',capture_path='/secret')
        meta=main._backup_metadata(self.rec);self.assertNotIn('secret',json.dumps(meta));self.assertEqual(meta['account_username'],'creator')
        self.channel.update(url='https://www.tiktok.com/@different/live',display_name='Different',username='different')
        groups,members=build_library(main.channels,main.recordings,lambda r:True)
        group=next(g for g in groups if g['recordings']);self.assertEqual(group['handle'],'creator')

    async def test_backup_settings_require_explicit_target_and_validation(self):
        with self.assertRaises(main.HTTPException):await main.backup_settings(main.BackupSettingsRequest(destination='',auto_sync=True))
        with patch.object(main,'call_backup',AsyncMock(return_value={'destination':'gdrive:fixture','identity':None})):
            await main.backup_settings(main.BackupSettingsRequest(destination='gdrive:fixture',auto_sync=False,interval_minutes=15))
        self.assertFalse(main.settings['backup_auto']);self.assertEqual(main.settings['backup_interval_minutes'],15)

    async def test_folder_browser_delegates_to_restricted_worker(self):
        data={'path':None,'parent':None,'selectable':False,'folders':[{'name':'Home','path':'/home/fixture'}]}
        with patch.object(main,'call_backup',AsyncMock(return_value=data)) as call:
            self.assertEqual(await main.backup_folders(),data)
            call.assert_awaited_once_with('browse',timeout=15,path=None,show_hidden=False)
            await main.backup_folders('/home/fixture',show_hidden=True)
            call.assert_awaited_with('browse',timeout=15,path='/home/fixture',show_hidden=True)
        with patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError('Folder is outside the allowed locations'))):
            with self.assertRaises(main.HTTPException) as exc:
                await main.backup_folders('/etc')
            self.assertEqual(exc.exception.status_code,400)
