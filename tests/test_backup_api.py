import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import main
from recording_library import build_library


class BackupApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.media=self.root/'test.mp4';self.media.write_bytes(b'fixture media')
        self.rec={'id':'r1','channel_id':'c1','url':'https://www.tiktok.com/@creator/live','platform':'TikTok','status':'completed','filepath':str(self.media),'filename':'test.mp4','bytes':self.media.stat().st_size,'created_at':100,'account_username':'creator','viewer_samples':[{'seconds':1,'viewers':9}],'like_samples':[{'seconds':1,'total':20,'room_id':'123'}]}
        self.channel={'id':'c1','url':self.rec['url'],'platform':'TikTok','display_name':'Creator','username':'creator'}
        for name,value in [('RECORDINGS_DIR',self.root),('STATE_FILE',self.root/'state.json'),('recordings',{'r1':self.rec}),('channels',{'c1':self.channel}),('settings',{'backup_destination':'gdrive:fixture','backup_auto':False}),('HARDENED',True),('_backup_busy',set())]:
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)
        self.meta=main._backup_metadata(self.rec)
        md5=hashlib.md5(self.media.read_bytes(),usedforsecurity=False).hexdigest()
        self.ref={'destination':'gdrive:fixture','media':'StreamRec/TikTok/creator/r1/'+md5+'/test.mp4','metadata':'StreamRec/TikTok/creator/r1/'+md5+'/recording.json','md5':md5,'bytes':self.media.stat().st_size,'verified_at':123,'signature':main._backup_signature(self.media)}
        payload=json.dumps({'schema':1,'media':self.ref['media'],'md5':md5,'bytes':self.ref['bytes'],'recording':self.meta},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode();self.ref.update(metadata_md5=hashlib.md5(payload,usedforsecurity=False).hexdigest(),metadata_bytes=len(payload))
        self.result={'ref':self.ref,'signature':main._backup_signature(self.media)}

    async def test_evict_preserves_recording_metadata_and_library(self):
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':True}])):
            await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertFalse(self.media.exists());self.assertIn('r1',main.recordings)
        self.assertEqual(self.rec['account_username'],'creator');self.assertEqual(self.rec['viewer_samples'][0]['viewers'],9);self.assertEqual(self.rec['like_samples'][0]['total'],20)
        state=json.loads(main.STATE_FILE.read_text());self.assertIn('backup',state['recordings']['r1'])
        result=await main.list_library();a=result['accounts'][0];self.assertEqual((a['recordings'],a['backup_only'],a['local_bytes']),(1,1,0))
        detail=await main.account_recordings(a['id']);self.assertFalse(detail['recordings'][0]['local_available']);self.assertEqual(detail['recordings'][0]['backup_status'],'backup_only')
        with self.assertRaises(main.HTTPException):await main.delete_recording('r1')

    async def test_failed_remote_verification_keeps_local(self):
        with patch.object(main,'call_backup',AsyncMock(side_effect=[self.result,{'verified':False}])):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())

    async def test_failed_state_save_keeps_local(self):
        with patch.object(main,'call_backup',AsyncMock(return_value=self.result)),patch.object(main,'_save_state_sync',return_value=False):
            with self.assertRaises(RuntimeError):await main._backup_one(self.rec,'gdrive:fixture','evict')
        self.assertTrue(self.media.exists())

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
