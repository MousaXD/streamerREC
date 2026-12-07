"""Conditional playback writes are atomic with the authoritative snapshot."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
import main
import state_store


class PlaybackOrderingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'fixture.mp4'
        self.path.write_bytes(b'fixture')
        self.rec={'id':'fixture','status':'completed','filepath':str(self.path),
                  'filename':self.path.name,'bytes':7,'created_at':123,'duration_seconds':100,
                  'platform':'Bigo','url':'https://www.bigo.tv/fixture','account_username':'fixture'}
        for name,value in [('RECORDINGS_DIR',self.root),('STATE_FILE',self.root/'state.json'),
                           ('recordings',{'fixture':self.rec}),('channels',{}),('settings',{}),
                           ('_backup_busy',set()),('_state_load_failed',False)]:
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)

    async def write(self, seconds, **kwargs):
        return await main.recording_playback('fixture',main.PlaybackPositionRequest(seconds=seconds,**kwargs))

    async def test_compare_and_swap_and_legacy_invalidation(self):
        self.assertEqual((await main.recording_viewers('fixture'))['playback_revision'],0)
        first=await self.write(80,expected_revision=0)
        self.assertEqual(first['playback_revision'],1)
        with self.assertRaises(main.HTTPException) as error:
            await self.write(20,expected_revision=0)
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(self.rec['playback_position'],80)
        second=await self.write(20,expected_revision=1)
        self.assertEqual(second['playback_revision'],2)
        legacy=await self.write(45)
        self.assertEqual(legacy['playback_revision'],3)
        with self.assertRaises(main.HTTPException) as error:
            await self.write(25,expected_revision=2)
        self.assertEqual(error.exception.status_code,409)
        persisted=state_store.load(main.STATE_FILE)['recordings']['fixture']
        self.assertEqual(persisted['playback_position'],45)
        self.assertEqual(persisted['playback_revision'],3)
        self.assertNotIn('playback_revision',main._backup_metadata(self.rec))

    async def test_two_competing_tabs_only_one_wins(self):
        results=await asyncio.gather(self.write(10,expected_revision=0),
                                     self.write(30,expected_revision=0),return_exceptions=True)
        successes=[x for x in results if isinstance(x,dict)]
        conflicts=[x for x in results if isinstance(x,main.HTTPException)]
        self.assertEqual(len(successes),1)
        self.assertEqual([x.status_code for x in conflicts],[409])
        self.assertEqual(self.rec['playback_position'],successes[0]['seconds'])
        self.assertEqual(self.rec['playback_revision'],1)

    async def test_failed_persistence_restores_absent_and_existing_fields(self):
        for initial in ({},{'playback_position':30,'last_played_at':100,'playback_revision':2}):
            self.rec.update(initial)
            before=dict(self.rec)
            with patch.object(main,'_save_state_sync',return_value=False) as save:
                with self.assertRaises(main.HTTPException) as error:
                    await self.write(15,expected_revision=initial.get('playback_revision',0))
                self.assertEqual(error.exception.status_code,507)
                save.assert_called_once_with(durable=True)
            self.assertEqual(self.rec,before)

    async def test_strict_revision_validation(self):
        for revision in (True,1.5,'1',-1,2**53):
            with self.subTest(revision=revision),self.assertRaises(ValidationError):
                main.PlaybackPositionRequest(seconds=1,expected_revision=revision)
        self.assertEqual((await self.write(1,expected_revision=None))['playback_revision'],1)

    async def test_failed_sqlite_save_preserves_committed_revision(self):
        await self.write(25,expected_revision=0)
        before=state_store.load(main.STATE_FILE)
        with patch.object(state_store,'save',side_effect=OSError('fixture failure')):
            with self.assertRaises(main.HTTPException) as error:
                await self.write(65,expected_revision=1)
        self.assertEqual(error.exception.status_code,507)
        self.assertEqual(self.rec,before['recordings']['fixture'])
        self.assertEqual(state_store.load(main.STATE_FILE),before)
        self.assertEqual((await self.write(65,expected_revision=1))['playback_revision'],2)

    async def test_failed_compatibility_export_does_not_undo_committed_revision(self):
        with patch.object(main,'_export_state_json',side_effect=OSError('fixture export failure')):
            result=await self.write(35,expected_revision=0)
        self.assertEqual(result['playback_revision'],1)
        self.assertEqual(state_store.load(main.STATE_FILE)['recordings']['fixture'],self.rec)
        with self.assertRaises(main.HTTPException) as error:
            await self.write(20,expected_revision=0)
        self.assertEqual(error.exception.status_code,409)
