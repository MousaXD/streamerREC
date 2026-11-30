"""Read-only, bounded capture review API regressions using local fixtures."""
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from starlette.requests import Request
from starlette.responses import Response

import main


class CaptureReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.records = {}
        for key, value in [('RECORDINGS_DIR', self.root), ('recordings', self.records)]:
            p = patch.object(main, key, value)
            p.start(); self.addCleanup(p.stop)

    def workspace(self, rid):
        date = self.root/'Bigo'/'Fixture'/'2026-01-01'
        date.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix='.capture-', dir=date))
        stem = 'Fixture_2026-01-01_12-00-00_'+rid
        info = path.stat()
        review = {'version':1,'engine':'bigo','stem':stem,'workspace':str(path),
                  'workspace_identity':[info.st_dev,info.st_ino],'evidence_nonce':'a'*32}
        self.records[rid] = {'capture_recovery_review':review}
        return path, stem

    async def test_review_lists_only_safe_metadata_without_mutation(self):
        workspace, stem = self.workspace('r')
        first = workspace/(stem+'.ts'); first.write_bytes(b'fixture')
        second = workspace/(stem+'.mp4'); second.write_bytes(b'second')
        (workspace/'.capture-opened.json').write_text('private evidence fixture')
        (workspace/'private-unrelated.mp4').write_bytes(b'unrelated')
        original = copy.deepcopy(self.records)
        with patch.object(main,'_save_state_sync') as save:
            result = await main.capture_review()
        save.assert_not_called()
        self.assertEqual(self.records,original)
        self.assertEqual(result,{'items':[
            {'filename':second.name,'reason':'ambiguous_artifacts','bytes':6},
            {'filename':first.name,'reason':'ambiguous_artifacts','bytes':7}], 'total':2,'truncated':False})
        self.assertNotIn(str(workspace),repr(result)); self.assertNotIn('a'*32,repr(result))
        self.assertNotIn('private',repr(result))
        self.assertEqual(first.read_bytes(),b'fixture')

    async def test_replaced_workspace_and_links_are_not_followed(self):
        workspace, stem = self.workspace('links')
        foreign = self.root/'foreign.mp4'; foreign.write_bytes(b'foreign')
        (workspace/(stem+'.ts')).symlink_to(foreign)
        os.link(foreign,workspace/(stem+'.mp4'))
        result = await main.capture_review()
        self.assertEqual(len(result['items']),2)
        self.assertTrue(all(row['reason']=='media_unverified' and row['bytes'] is None for row in result['items']))
        workspace.rename(workspace.with_name('.capture-original'))
        workspace.mkdir(mode=0o700)
        (workspace/(stem+'.ts')).write_bytes(b'unrelated')
        self.assertEqual((await main.capture_review())['items'],[{'filename':None,'reason':'workspace_unverified','bytes':None}])

    async def test_legacy_path_outside_root_or_reserved_dir_is_redacted(self):
        reserved = self.root/'cookies'; reserved.mkdir(); media=reserved/'private.mp4'; media.write_bytes(b'fixture')
        self.records['legacy']={'capture_recovery_review':{'legacy_path':str(media)}}
        self.records['outside']={'capture_recovery_review':{'legacy_path':'/not-a-fixture/hidden.mp4'}}
        self.assertEqual((await main.capture_review())['items'],[{'filename':None,'reason':'legacy_unverified','bytes':None}]*2)

    async def test_bounded_listing_and_scan(self):
        workspace, stem = self.workspace('many')
        for i in range(5): (workspace/(stem+f'.f{i}.mp4')).write_bytes(b'x')
        with patch.object(main,'_CAPTURE_REVIEW_MAX_ROWS',2),patch.object(main,'_CAPTURE_REVIEW_MAX_ENTRIES',3):
            result = await main.capture_review()
        self.assertEqual(result['total'],2); self.assertTrue(result['truncated'])

    async def test_route_requires_session_in_hardened_mode(self):
        path = '/api/operations/capture-review'
        self.assertFalse(main._is_auth_exempt('GET',path))
        req = Request({'type':'http','method':'GET','path':path,'headers':[],'scheme':'http','server':('fixture',80)})
        handler = AsyncMock(return_value=Response())
        with patch.object(main,'HARDENED',True),patch.object(main,'_load_account',return_value={'username':'fixture'}):
            response = await main.AuthMiddleware(main.app).dispatch(req,handler)
        self.assertEqual(response.status_code,401); handler.assert_not_awaited()
