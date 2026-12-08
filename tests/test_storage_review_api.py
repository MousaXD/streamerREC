"""Bounded, read-only storage diagnostics using disposable directories."""
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from starlette.requests import Request
from starlette.responses import Response

import main


class StorageReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name); self.records={}
        self.socket=self.root/'fixture.sock'
        for key,value in [('RECORDINGS_DIR',self.root),('recordings',self.records),('BACKUP_SOCKET',self.socket)]:
            p=patch.object(main,key,value);p.start();self.addCleanup(p.stop)

    def workspace(self,rid,key='capture_recovery_review'):
        date=self.root/'Bigo'/'Fixture'/'2026-01-01';date.mkdir(parents=True,exist_ok=True)
        workspace=Path(tempfile.mkdtemp(prefix='.capture-',dir=date));info=workspace.stat()
        stem='Fixture_2026-01-01_12-00-00_'+rid
        journal={'version':1,'engine':'bigo','workspace':str(workspace),'workspace_identity':[info.st_dev,info.st_ino],
                 'stem':stem,'evidence_nonce':'a'*32}
        self.records[rid]={'id':rid,'status':'error',key:journal}
        return workspace,stem,journal

    async def test_observed_sizes_and_hidden_evidence(self):
        workspace,stem,journal=self.workspace('review')
        media=workspace/(stem+'.ts');media.write_bytes(b'12345')
        remux=workspace/'.remux-fixture';remux.mkdir();(remux/(stem+'.mp4')).write_bytes(b'123')
        (workspace/'private-unrelated.mp4').write_bytes(b'not included')
        (workspace/'.capture-opened.json').write_bytes(b'private nonce')
        indexed=self.root/'indexed.mp4';indexed.write_bytes(b'1234567')
        self.records['local']={'status':'completed','filepath':str(indexed),'bytes':999}
        self.records['remote']={'status':'completed','filepath':str(self.root/'missing.mp4'),'backup':{'bytes':10}}
        self.records['unknown']={'status':'completed','backup':{'bytes':True}}
        before=copy.deepcopy(self.records)
        with patch.object(main,'_save_state_sync') as save:
            result=await main.storage_review()
        save.assert_not_called();self.assertEqual(self.records,before)
        self.assertEqual(result['indexed_local'],{'count':1,'known_bytes':7,'unknown_sizes':0})
        self.assertEqual(result['backup_only'],{'count':2,'known_bytes':10,'unknown_sizes':1})
        self.assertEqual(result['known_bytes'],5+3+len(b'private nonce'))
        self.assertEqual(result['unknown_sizes'],1)
        self.assertNotIn(str(self.root),repr(result));self.assertNotIn('a'*32,repr(result));self.assertNotIn('private-unrelated',repr(result))
        self.assertEqual(media.read_bytes(),b'12345');self.assertIsNone(result['worker'])
        self.assertEqual(result['scope']['backup_staging'],'unavailable')
        with patch.object(main,'_STORAGE_MAX_INDEXED',1):
            partial=await main.storage_review()
        self.assertTrue(partial['scope']['indexed_truncated'])

    async def test_replaced_workspace_and_linked_artifacts_are_not_measured(self):
        workspace,stem,journal=self.workspace('links')
        foreign=self.root/'foreign.mp4';foreign.write_bytes(b'foreign')
        (workspace/(stem+'.ts')).symlink_to(foreign)
        os.link(foreign,workspace/(stem+'.mp4'))
        (workspace/'.remux-link').symlink_to(self.root,target_is_directory=True)
        result=await main.storage_review()
        self.assertEqual(result['known_bytes'],0);self.assertEqual(result['unknown_sizes'],3)
        workspace.rename(workspace.with_name('.capture-original'));workspace.mkdir(mode=0o700)
        (workspace/(stem+'.ts')).write_bytes(b'not owned')
        result=await main.storage_review()
        self.assertEqual(result['items'],[{'kind':'recovery_review','filename':None,'reason':'workspace_unverified','bytes':None}])

    async def test_active_indexed_and_retained_distinct_and_bounded(self):
        active,stem,journal=self.workspace('active','capture_journal')
        self.records['active']['status']='recording';(active/(stem+'.ts')).write_bytes(b'abc')
        retained,stem,journal=self.workspace('retained','capture_stage_review')
        path=retained/(stem+'.ts');path.write_bytes(b'12345');self.records['retained']['filepath']=str(path)
        self.records['retained']['capture_recovery_review']=journal
        result=await main.storage_review()
        self.assertEqual(result['scope']['capture_workspaces'],2)
        self.assertEqual({r['reason'] for r in result['items']},{'active_capture','indexed_media'})
        self.assertNotIn('capture_stage_review',main._public_recording(self.records['retained']))
        with self.assertRaises(main.HTTPException) as error: await main.delete_recording('retained')
        self.assertEqual(error.exception.status_code,409);self.assertTrue(path.exists())
        with patch.object(main,'_STORAGE_MAX_ROWS',1):
            result=await main.storage_review()
        self.assertEqual(result['total'],1);self.assertTrue(result['truncated'])

    async def test_pending_path_is_reported_as_unknown_without_reading_foreign_file(self):
        foreign=self.root/'foreign.mp4';foreign.write_bytes(b'foreign')
        self.records['pending']={'id':'pending','status':'completed','filepath':str(foreign),
            'filename':'fixture.mp4','bytes':123,'backup_error':main._RECOVERY_PENDING}
        with patch.object(main,'_save_state_sync') as save:
            result=await main.storage_review()
        save.assert_not_called()
        self.assertEqual(result['indexed_local'],{'count':1,'known_bytes':0,'unknown_sizes':1})
        self.assertEqual(result['items'],[{'kind':'pathname_review','filename':'fixture.mp4',
            'reason':'pathname_requires_reconciliation','bytes':None}])
        self.assertNotIn(str(self.root),repr(result))
        self.assertEqual(foreign.read_bytes(),b'foreign')

    async def test_worker_status_whitelist_and_old_worker_fallback(self):
        self.socket.touch()
        raw={'protocol_version':1,'source_fingerprint':'f'*64,'busy':{'transfer':False,'transcription':False,'playback':True},
             'staging':{'state':'available','scanned':3,'truncated':False,'token_files':1,'token_bytes':20,
                        'workspaces':1,'workspace_files':1,'workspace_bytes':5,'unrecognized':0},'extra':'secret fixture'}
        capabilities={'worker_status_protocol':1}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[capabilities,raw])) as call:
            result=await main.storage_review()
        self.assertEqual([c.args for c in call.await_args_list],[('ping',),('worker_status',)])
        self.assertEqual([c.kwargs for c in call.await_args_list],[{'timeout':2},{'timeout':5}])
        self.assertEqual(result['worker'],{**{k:v for k,v in raw.items() if k!='extra'},'active_work_requests':None})
        self.assertEqual(result['scope']['backup_staging'],'available')
        for active in (2,True,-1,6,'0'):
            with patch.object(main,'call_backup',AsyncMock(side_effect=[capabilities,{**raw,'active_work_requests':active}])):
                observed=(await main.storage_review())['worker']
                self.assertEqual(observed['active_work_requests'],2 if type(active) is int and active==2 else None)
        raw['staging']['token_bytes']=True
        with patch.object(main,'call_backup',AsyncMock(side_effect=[capabilities,raw])):
            self.assertIsNone((await main.storage_review())['worker'])
        raw['staging']['token_bytes']=20;raw['staging']['scanned']=257
        with patch.object(main,'call_backup',AsyncMock(side_effect=[capabilities,raw])):
            self.assertIsNone((await main.storage_review())['worker'])
        with patch.object(main,'call_backup',AsyncMock(side_effect=RuntimeError('old worker'))):
            self.assertEqual((await main.storage_review())['scope']['backup_staging'],'unavailable')

    async def test_legacy_worker_never_receives_unknown_storage_operation(self):
        self.socket.touch()
        for capabilities in ({'busy':False,'transfer':None}, {'worker_status_protocol':True},
                             {'worker_status_protocol':'1'}, {'worker_status_protocol':2}, None):
            with self.subTest(capabilities=capabilities), patch.object(main,'call_backup',AsyncMock(return_value=capabilities)) as call:
                result=await main.storage_review()
                call.assert_awaited_once_with('ping',timeout=2)
                self.assertIsNone(result['worker'])
                self.assertEqual(result['scope']['backup_staging'],'unavailable')

    async def test_transcription_status_requires_safe_worker_protocol(self):
        for capabilities in ({}, {'worker_status_protocol':True}, {'worker_status_protocol':'1'}, None):
            with self.subTest(capabilities=capabilities), patch.object(main,'call_backup',AsyncMock(return_value=capabilities)) as call:
                with self.assertRaises(main.HTTPException) as error:
                    await main.transcription_status()
                self.assertEqual(error.exception.status_code,503)
                call.assert_awaited_once_with('ping',timeout=2)
        status={'configured':True,'busy':False}
        with patch.object(main,'call_backup',AsyncMock(side_effect=[{'worker_status_protocol':1},status])) as call:
            self.assertEqual(await main.transcription_status(),status)
            self.assertEqual([c.args for c in call.await_args_list],[('ping',),('transcription_status',)])

    async def test_auth_policy_and_no_write_method(self):
        path='/api/operations/storage-review'
        self.assertFalse(main._is_auth_exempt('GET',path))
        request=Request({'type':'http','method':'GET','path':path,'headers':[],'scheme':'http','server':('fixture',80)})
        handler=AsyncMock(return_value=Response())
        with patch.object(main,'HARDENED',True),patch.object(main,'_load_account',return_value={'username':'fixture'}):
            response=await main.AuthMiddleware(main.app).dispatch(request,handler)
        self.assertEqual(response.status_code,401);handler.assert_not_awaited()
        self.assertEqual([route.methods for route in main.app.routes if getattr(route,'path',None)==path],[{'GET'}])
