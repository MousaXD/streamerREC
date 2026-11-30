"""API wiring regressions for bounded library pages and broker refusal state."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main


class LibraryPaginationApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.channels={'a':{'platform':'TikTok','url':'https://www.tiktok.com/@one/live','display_name':'One'},
                       'b':{'platform':'TikTok','url':'https://www.tiktok.com/@two/live','display_name':'Two'}}
        self.records={}
        for i in range(7):
            channel='a' if i<5 else 'b'
            path=root/f'{i}.mp4';path.write_bytes(b'fixture')
            self.records[str(i)]={'id':str(i),'channel_id':channel,'platform':'TikTok','url':self.channels[channel]['url'],
                                  'status':'completed','filepath':str(path),'filename':path.name,'created_at':i+1,
                                  'tags':['odd' if i%2 else 'even'],'collections':['fixture'], 'log':['private fixture log'],
                                  'duration_seconds':float(i+1),'bytes':7}
        self.records['missing']={'id':'missing','status':'completed','filepath':str(root/'missing.mp4'),'created_at':99}
        self.records['active']={**self.records['0'],'id':'active','status':'recording'}
        self.records['backup']={**self.records['0'],'id':'backup','filepath':str(root/'backup.mp4'),'created_at':8,'backup':{'bytes':7,'destination':'fixture:backup'}}
        for key,value in [('RECORDINGS_DIR',root),('HARDENED',True),('channels',self.channels),('recordings',self.records)]:
            p=patch.object(main,key,value);p.start();self.addCleanup(p.stop)

    async def test_page_serializes_only_slice_and_matches_legacy_scope(self):
        legacy=await main.all_library_recordings()
        with patch.object(main,'_public_recording',wraps=main._public_recording) as serialize:
            result=await main.library_page(page_size=3,page=1)
        self.assertEqual(serialize.call_count,3)
        self.assertEqual(result['total'],len(legacy['recordings']))
        self.assertEqual(result['recordings'],legacy['recordings'][3:6])
        self.assertIsNone(result['account'])
        self.assertTrue(all('log' not in row for row in result['recordings']))

    async def test_account_filter_sort_facets_and_clamp(self):
        accounts=(await main.list_library())['accounts']
        account=next(a for a in accounts if a['name']=='One')
        page=await main.library_page(account_id=account['id'],q='one',tag='even',day_start=2,day_end=9,sort='duration',page_size=1,page=99)
        self.assertEqual(page['account'],account)
        self.assertEqual((page['total'],page['pages'],page['page']),(3,3,2))
        self.assertEqual(page['recordings'][0]['id'],'backup')
        self.assertEqual(page['facets'],{'tags':['even','odd'],'collections':['fixture']})

    async def test_invalid_parameters_and_unknown_account(self):
        for kwargs in ({'page':-1},{'page_size':101},{'sort':'unknown'},{'day_start':1},{'account_id':'bad'}):
            with self.subTest(kwargs=kwargs),self.assertRaises(main.HTTPException) as error:
                await main.library_page(**kwargs)
            self.assertEqual(error.exception.status_code,400)
        with self.assertRaises(main.HTTPException) as error:
            await main.library_page(account_id='0'*24)
        self.assertEqual(error.exception.status_code,404)


class SignerRefusalApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_refusal_latches_even_after_toggle_and_is_distinct_from_upstream(self):
        now=time.time();url='https://www.tiktok.com/@fixture/live'
        rec={'id':'r','status':'recording','url':url,'viewer_room_id':'123','media_started_at':now-100,'last_media_at':now,
             'viewer_samples':[{'seconds':99,'viewers':5,'room_id':'123','observed_at':now}]}
        settings={'signer_enabled':True}
        with patch.object(main,'HARDENED',True),patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{'c':{'recording_id':'r','url':url}}),patch.object(main,'settings',settings),patch.object(main,'_signer_states',{}),patch.object(main.local_signer_events,'read_key',return_value='fixture-key'),patch.object(main.local_signer_events,'collect',AsyncMock(side_effect=main.local_signer_events.BrokerRefusal(429))) as collect,patch.object(main,'_save_state_sync',return_value=True) as save:
            self.assertTrue(main._signer_target(rec))
            await main._signer_one(rec,'fixture-key',{})
            collect.assert_awaited_once();save.assert_called_once_with(durable=True)
            self.assertEqual(rec['signer_refusal'],'broker_rate_limited')
            settings['signer_enabled']=False;main._signer_states.clear()
            settings['signer_enabled']=True
            self.assertFalse(main._signer_target(rec))
            self.assertEqual((await main.signer_status())['states'],{'r':'broker_rate_limited'})
            self.assertEqual((await main.recording_viewers('r'))['engagement']['signer_status'],'broker_rate_limited')
