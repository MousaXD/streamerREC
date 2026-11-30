import json
import time
import unittest
from unittest.mock import patch
import main
import local_signer_events as ls

T=1800000000

def event(metric,count,msg,stamp=T+32,room='123',group=None):
    return {'room_id':room,'msg_id':str(msg),'timestamp':stamp,'metric':metric,'count':count,'group_id':group}

class SignerAccumulatorTests(unittest.TestCase):
    def test_real_units_and_duplicate_gifts(self):
        a=ls.SignerAccumulator('123',T,T+1)
        events=[event('likes',120,1),event('comments',1,2),event('gifts',5,3,group='100'),
                event('gifts',5,4,group='100'),event('shares',1,5),event('follows',1,6)]
        a.frame(json.dumps(events+events),T+33)
        self.assertEqual(a.drain(74,0),[])
        self.assertEqual(a.drain(75,0),[{'start':30,'end':45,'room_id':'123',
                                        'likes':120,'gifts':5,'comments':1,'shares':1,'follows':1}])
        self.assertTrue(a.verified)
    def test_no_fabricated_zeros_or_history(self):
        a=ls.SignerAccumulator('123',T,T+16)
        a.frame(json.dumps([event('comments',1,1,T+10),event('comments',1,2,(T+32)*1000)]),T+33)
        self.assertEqual(a.drain(80,0),[{'start':30,'end':45,'room_id':'123',
                                        'likes':None,'gifts':None,'comments':1,'shares':None,'follows':None}])
    def test_reject_invalid_room_and_counts(self):
        for row in [event('likes',1,1,room='456'),event('comments',2,1),event('gifts',1,1),
                    event('likes',True,1),event('shares',1,1,group='123'),{**event('likes',1,1),'extra':'text'}]:
            a=ls.SignerAccumulator('123',T,T+1)
            with self.assertRaises(ValueError):a.frame(json.dumps([row]),T+33)
    def test_reject_oversized_batch(self):
        a=ls.SignerAccumulator('123',T,T+1)
        with self.assertRaises(ValueError):a.frame(json.dumps([event('likes',1,1)]*8193),T+33)

class SignerBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_source_preferred_and_persisted(self):
        now=time.time();url='https://www.tiktok.com/@fixture/live'
        rec={'id':'r','status':'recording','url':url,'viewer_room_id':'123','media_started_at':now-100,'last_media_at':now,
             'viewer_samples':[{'seconds':99,'viewers':5,'room_id':'123','observed_at':now}]}
        row={'start':15,'end':30,'room_id':'123','likes':120,'gifts':3,'comments':None,'shares':None,'follows':None}
        async def mock_collect(handle,room,start,key,current,save,status,seen):
            self.assertEqual(handle,'fixture');self.assertEqual(room,'123')
            self.assertIsNotNone(current());status('receiving');save([row])
        with patch.object(main,'HARDENED',True),patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{'c':{'recording_id':'r','url':url}}),patch.object(main,'settings',{'signer_enabled':True,'euler_enabled':True,'engagement_input':True}),patch.object(main,'_signer_states',{}),patch.object(ls,'read_key',return_value='a'*64),patch.object(ls,'collect',side_effect=mock_collect),patch.object(main,'_save_state_sync',return_value=True):
            self.assertTrue(main._signer_target(rec));self.assertFalse(main._euler_target(rec))
            await main._signer_one(rec,'a'*64,{})
            self.assertEqual(rec['engagement_windows'],[row]);self.assertEqual(rec['engagement_source'],'local_signer')
            self.assertEqual(main._backup_metadata(rec)['engagement_source'],'local_signer')
            self.assertTrue((await main.signer_status())['configured'])
            self.assertNotIn('a'*64,repr(await main.signer_status()))
            with self.assertRaises(main.HTTPException):
                await main.ingest_engagement('r',main.EngagementInput(windows=[main.EngagementWindow(**row)]))
            rec['engagement_source']='euler_stream'
            self.assertFalse(main._signer_target(rec))
