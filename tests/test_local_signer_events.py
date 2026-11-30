import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
import main
import local_signer_events as ls
from euler_events import MAX_SEEN

# Synthetic normalized broker fixtures; they cannot establish live gift delivery.
T=1800000000

def event(metric,count,msg,stamp=T+32,room='123',group=None):
    return {'room_id':room,'msg_id':str(msg),'timestamp':stamp,'metric':metric,'count':count,'group_id':group}

class SignerAccumulatorTests(unittest.TestCase):
    def test_synthetic_units_and_duplicate_gifts(self):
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

    def test_empty_batch_is_not_room_confirmation(self):
        a=ls.SignerAccumulator('123',T,T+1)
        self.assertFalse(a.frame(b'[]',T+33))
        self.assertFalse(a.verified)
        self.assertEqual(a.buckets,{})

    def test_invalid_batch_does_not_consume_dedup_ids(self):
        seen={}
        a=ls.SignerAccumulator('123',T,T+1,seen)
        valid=event('likes',120,1)
        with self.assertRaises(ValueError):
            a.frame(json.dumps([valid,event('likes',1,2,room='456')]),T+33)
        self.assertEqual(seen,{})
        self.assertEqual(a.buckets,{})
        self.assertFalse(a.verified)
        a.frame(json.dumps([valid]),T+33)
        self.assertEqual(a.drain(75,0)[0]['likes'],120)

    def test_expired_dedup_capacity_is_reclaimed_before_first_event(self):
        seen={('msg',str(i)):T-200 for i in range(MAX_SEEN)}
        a=ls.SignerAccumulator('123',T,T+1,seen)
        a.frame(json.dumps([event('likes',120,1)]),T+33)
        self.assertEqual(seen,{})
        self.assertEqual(a.drain(75,0)[0]['likes'],120)
        self.assertEqual(seen,{('msg','1'):T+33})

    def test_capacity_overflow_and_invalid_timestamp_are_atomic(self):
        for bad,limit,error in (
            (event('gifts',5,3,group='100'),2,'deduplication capacity'),
            (event('likes',ls.MAX_COUNT,3),MAX_SEEN,'Invalid event volume'),
            (event('likes',1,3,stamp=False),MAX_SEEN,'Invalid broker timestamp'),
        ):
            with self.subTest(error=error):
                seen={}
                a=ls.SignerAccumulator('123',T,T+1,seen)
                a.frame(json.dumps([event('likes',5,1)]),T+33)
                before=dict(a.pending)
                with patch('euler_events.MAX_SEEN',limit),self.assertRaisesRegex(ValueError,error):
                    a.frame(json.dumps([event('comments',1,2),bad]),T+33)
                self.assertEqual(a.pending,before)
                self.assertEqual(seen,{})
                self.assertEqual(a.drain(75,0)[0]['likes'],5)
                self.assertEqual(set(seen),{('msg','1')})

class SignerTransportTests(unittest.IsolatedAsyncioTestCase):
    async def collect_frames(self,frames):
        clock=[T+1]
        saved=[]
        async def readline():
            clock[0],frame=next(frames)
            if frame is None:
                raise asyncio.TimeoutError
            return frame
        proc=Mock(returncode=0)
        proc.stdin.drain=AsyncMock()
        proc.stdout.readline=AsyncMock(side_effect=readline)
        proc.wait=AsyncMock(return_value=0)
        with patch.object(ls.asyncio,'create_subprocess_exec',new=AsyncMock(return_value=proc)),patch.object(ls.time,'time',side_effect=lambda:clock[0]):
            await ls.collect('fixture','123',T,'a'*64,lambda:(clock[0]-T,0),saved.extend,lambda _:None,{})
        return saved

    async def test_silent_connection_does_not_mature_pending_window(self):
        first=(json.dumps([event('comments',1,9,stamp=T+1)])+'\n').encode()
        payload=(json.dumps([event('likes',120,1)])+'\n').encode()
        self.assertEqual(await self.collect_frames(iter([
            (T+1,first),(T+33,payload),(T+80,None),(T+81,b'')
        ])),[])

    async def test_new_complete_frame_confirms_mature_window(self):
        first=(json.dumps([event('comments',1,9,stamp=T+1)])+'\n').encode()
        payload=(json.dumps([event('likes',120,1)])+'\n').encode()
        confirmed=(json.dumps([event('comments',1,10,stamp=T+80)])+'\n').encode()
        self.assertEqual(await self.collect_frames(iter([
            (T+1,first),(T+33,payload),(T+80,None),(T+81,confirmed),(T+82,b'')
        ])),[{'start':30,'end':45,'room_id':'123','likes':120,'gifts':None,
              'comments':None,'shares':None,'follows':None}])

    async def test_empty_transport_frame_cannot_mature_room_window(self):
        first=(json.dumps([event('comments',1,9,stamp=T+1)])+'\n').encode()
        payload=(json.dumps([event('likes',120,1)])+'\n').encode()
        self.assertEqual(await self.collect_frames(iter([
            (T+1,first),(T+33,payload),(T+80,b'[]\n'),(T+81,b'')
        ])),[])

    async def test_exact_broker_payload_limit_excludes_newline(self):
        maximum=b'[]'+b' '*(ls.MAX_FRAME-2)+b'\n'
        self.assertEqual(await self.collect_frames(iter([(T+1,maximum),(T+2,b'')])),[])
        with self.assertRaisesRegex(ValueError,'Broker batch exceeds limit'):
            await self.collect_frames(iter([(T+1,maximum[:-1]+b' \n')]))

    async def test_stale_only_batch_does_not_confirm_coverage(self):
        first=(json.dumps([event('comments',1,9,stamp=T+1)])+'\n').encode()
        payload=(json.dumps([event('likes',120,1)])+'\n').encode()
        stale=(json.dumps([event('comments',1,2,stamp=T+10)])+'\n').encode()
        self.assertEqual(await self.collect_frames(iter([
            (T+1,first),(T+33,payload),(T+80,stale),(T+81,b'')
        ])),[])

    async def test_unterminated_broker_batch_rejected(self):
        with self.assertRaisesRegex(ValueError,'Incomplete broker batch'):
            await self.collect_frames(iter([(T+1,b'[]')]))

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
