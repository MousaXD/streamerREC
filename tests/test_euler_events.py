import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit,parse_qs
import main
import euler_events as eu

# Synthetic protocol fixtures only; no live provider payloads.
T=1800000000

def event(kind,msg,t=32,room='123',**data):
    return {'type':'Webcast'+kind+'Message','data':{'common':{'roomId':room,'msgId':str(msg),'createTime':str(T+t)},**data}}

def frame(*events):
    return json.dumps({'messages':events})

class EulerParserTests(unittest.TestCase):
    def test_aggregate_dedup_and_gift_completion(self):
        a=eu.Accumulator('123',T,T+1)
        events=[event('Like',1,likeCount=120,totalLikeCount=9000),
                event('Chat',2,comment='private comment should not persist'),
                event('Gift',3,giftDetails={'giftType':1},groupId='100',repeatEnd=0,repeatCount=2),
                event('Gift',4,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5),
                event('Gift',5,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5),
                event('Gift',6,giftDetails={'giftType':2},repeatCount=2),
                event('Social',7,action='1',followCount=100),
                event('Social',8,action='2',shareCount=3)]
        a.frame(frame(*events,*events),T+33)
        self.assertEqual(a.drain(74,0),[])
        self.assertEqual(a.drain(75,0),[{'start':30,'end':45,'room_id':'123','likes':120,'gifts':7,'comments':1,'shares':3,'follows':1}])
        self.assertTrue(a.verified)
        a.frame(frame(*events),T+34)
        self.assertEqual(a.drain(100,45),[])
        self.assertNotIn('private comment',repr(a.__dict__))

    def test_synthetic_gift_streak_units_and_replay_after_reconnect(self):
        seen={}
        a=eu.Accumulator('123',T,T+1,seen)
        a.frame(frame(
            event('Gift',1,giftDetails={'giftType':1},groupId='100',repeatEnd=0,repeatCount=2),
            event('Gift',2,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5,diamondCount=999),
            event('Gift',3,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5),
            event('Gift',4,giftDetails={'giftType':1},repeatEnd=1,repeatCount=8),
            event('Gift',5,giftDetails={'giftType':2},repeatCount=2),
            event('Gift',6,giftDetails={'giftType':2,'combo':True},groupId='101',repeatEnd=0,repeatCount=3),
            event('Gift',9,giftDetails={'giftType':1},groupId='102',repeatEnd=True,repeatCount=99),
            event('Gift',10,giftDetails={'giftType':2,'combo':'true'},groupId='103',repeatCount=99),
        ),T+33)
        self.assertEqual(seen,{})
        self.assertEqual(a.drain(75,0)[0]['gifts'],7)
        b=eu.Accumulator('123',T,T+76,seen)
        b.frame(frame(
            event('Gift',7,t=92,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5),
            event('Gift',8,t=92,giftDetails={'giftType':1},groupId='101',repeatEnd=1,repeatCount=4),
        ),T+93)
        self.assertEqual(b.drain(135,45)[0]['gifts'],4)

    def test_atomic_batch_on_room_change_capacity_and_volume(self):
        for bad,limit,error in (
            (event('Chat',3,room='456'),eu.MAX_SEEN,'Room changed'),
            (event('Chat',3),2,'deduplication capacity'),
            (event('Like',3,likeCount=eu.MAX_COUNT),eu.MAX_SEEN,'Invalid event volume'),
            ({'type':'tiktok.disconnect','data':{}},eu.MAX_SEEN,'interrupted'),
            (None,eu.MAX_SEEN,'Invalid event batch'),
        ):
            with self.subTest(error=error):
                seen={}
                a=eu.Accumulator('123',T,T+1,seen)
                a.frame(frame(event('Like',1,likeCount=5)),T+33)
                before=dict(a.pending)
                with patch.object(eu,'MAX_SEEN',limit),self.assertRaisesRegex(ValueError,error):
                    a.frame(frame(event('Chat',2),bad),T+33)
                self.assertEqual(seen,{})
                self.assertEqual(a.pending,before)
                self.assertEqual(a.drain(75,0)[0]['likes'],5)
                self.assertEqual(set(seen),{('msg','1')})

    def test_save_failure_or_refusal_does_not_publish_ids(self):
        seen={}
        a=eu.Accumulator('123',T,T+1,seen)
        a.frame(frame(event('Gift',1,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5)),T+33)
        def fail(_):
            raise RuntimeError('fixture write failed')
        with self.assertRaises(RuntimeError):
            a.drain(75,0,fail)
        self.assertEqual(a.drain(75,0,lambda _:False),[])
        self.assertEqual(seen,{})
        b=eu.Accumulator('123',T,T+76,seen)
        b.frame(frame(event('Gift',2,t=92,giftDetails={'giftType':1},groupId='100',repeatEnd=1,repeatCount=5)),T+93)
        self.assertEqual(b.drain(135,0)[0]['gifts'],5)
        self.assertIn(('gift','100'),seen)

    def test_already_persisted_interval_does_not_publish_new_ids(self):
        seen={}
        a=eu.Accumulator('123',T,T+1,seen)
        a.frame(frame(event('Chat',1)),T+33)
        self.assertEqual(a.drain(75,45),[])
        self.assertEqual(seen,{})
        self.assertEqual(a.pending,{})

    def test_unmeasured_wrong_room_history_and_reconnect(self):
        a=eu.Accumulator('123',T,T+16)
        a.frame(frame(event('Like',1,t=10,likeCount=1),event('Like',2,t=30,likeCount=True),
                      event('Like',3,t=31,likeCount=0),event('Chat',4,t=32)),T+33)
        self.assertEqual(a.drain(80,0),[{'start':30,'end':45,'room_id':'123','likes':None,'gifts':None,'comments':1,'shares':None,'follows':None}])
        with self.assertRaises(ValueError):a.frame(frame(event('Chat',5,room='456')),T+33)
        with self.assertRaises(ValueError):a.frame(frame({'type':'room.status','data':{'state':'reconnecting','roomId':'123'}}),T+33)
        with self.assertRaises(ValueError):a.frame(frame({'type':'workerInfo','data':{'isLoggedIn':True}}),T+33)

    def test_key_permissions_and_no_redirects(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'key';p.write_text('fixture-key-123\n');p.chmod(0o600)
            self.assertEqual(eu.read_key(p),'fixture-key-123')
            p.chmod(0o644);self.assertIsNone(eu.read_key(p));p.chmod(0o600)
            link=Path(d)/'link';link.symlink_to(p);self.assertIsNone(eu.read_key(link))
            p.write_text('x'*512+'\n');self.assertEqual(eu.read_key(p),'x'*512)
            p.write_text('x'*513+'\n');self.assertIsNone(eu.read_key(p))
        obj=object.__new__(eu.NoRedirect);exc=RuntimeError('redirect')
        self.assertIs(obj.process_redirect(exc),exc)

class EulerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_delayed_message_confirms_connection_but_not_initial_window(self):
        clock=[T+33]
        readings=iter([
            (T+33,frame(event('Chat',1,t=30))),
            (T+47,frame(event('Chat',2,t=45))),
            (T+91,frame({'type':'room.status','data':{'roomId':'123','state':'live'}})),
            (T+92,None),
        ])
        saved=[]
        class Socket:
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
            async def recv(self):
                clock[0],raw=next(readings)
                if raw is None:raise asyncio.TimeoutError
                return raw
        fake_time=SimpleNamespace(time=lambda:clock[0],monotonic=lambda:clock[0]-T)
        with patch.object(eu,'NoRedirect',return_value=Socket()),patch.object(eu,'time',fake_time):
            await eu.collect('fixture','123',T,'fixture-key',None,
                             lambda:None if clock[0]>T+91 else (clock[0]-T,0),
                             saved.extend,lambda _:None,{})
        self.assertEqual([(r['start'],r['comments']) for r in saved],[(45,1)])

    async def test_heartbeat_after_confirmation_timeout_cannot_publish_pending_counts(self):
        clock=[T+1]
        readings=iter([
            (T+1,frame({'type':'room.status','data':{'roomId':'123','state':'connected'}})),
            (T+33,frame(event('Chat',1))),
            (T+94,frame({'type':'room.status','data':{'roomId':'123','state':'live'}})),
        ])
        saved=[]
        seen={}
        class Socket:
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
            async def recv(self):
                clock[0],raw=next(readings)
                return raw
        fake_time=SimpleNamespace(time=lambda:clock[0],monotonic=lambda:clock[0]-T)
        with patch.object(eu,'NoRedirect',return_value=Socket()),patch.object(eu,'time',fake_time):
            await eu.collect('fixture','123',T,'fixture-key',None,lambda:(clock[0]-T,0),
                             saved.extend,lambda _:None,seen)
        self.assertEqual(saved,[])
        self.assertEqual(seen,{})

    async def test_coverage_requires_room_confirmation_and_never_fills_zeros(self):
        clock=[T+1]
        readings=iter([
            (T+1,frame({'type':'room.status','data':{'roomId':'123','state':'connected'}})),
            (T+33,frame(event('Chat',1))),
            (T+76,None),
            (T+77,frame()),
            (T+78,frame({'type':'workerInfo','data':{}})),
            (T+79,frame(event('Chat',2,t=10))),
            (T+80,frame({'type':'room.status','data':{'roomId':'123','state':'live'}})),
        ])
        saved=[]
        observed=[]
        class Socket:
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
            async def recv(self):
                observed.append(list(saved))
                clock[0],raw=next(readings)
                if raw is None:raise asyncio.TimeoutError
                return raw
        def current():
            return None if clock[0]>T+80 else (clock[0]-T,0)
        # Stop on the next read after the last synthetic room heartbeat.
        socket=Socket()
        original=socket.recv
        async def recv():
            if clock[0]==T+80:
                clock[0]=T+81
                raise asyncio.TimeoutError
            return await original()
        socket.recv=recv
        with patch.object(eu,'NoRedirect',return_value=socket),patch.object(eu.time,'time',side_effect=lambda:clock[0]):
            await eu.collect('fixture','123',T,'fixture-key',None,current,saved.extend,lambda _:None,{})
        self.assertTrue(all(not rows for rows in observed))
        self.assertEqual(saved,[{'start':30,'end':45,'room_id':'123','likes':None,'gifts':None,
                                'comments':1,'shares':None,'follows':None}])

    async def test_transport_sends_only_public_handle_and_euler_key(self):
        class Socket:
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
            async def recv(self):return frame(event('Chat',9))
        states=[];received=[]
        with patch.object(eu,'NoRedirect',return_value=Socket()) as connect,patch.object(eu.time,'time',return_value=T+33):
            await eu.collect('fixture','123',T,'fixture-key','http://egress:3128',lambda: None,received.extend,states.append,{})
        args,kwargs=connect.call_args
        url=urlsplit(args[0]);params=parse_qs(url.query)
        self.assertEqual((url.scheme,url.hostname),('wss','ws.eulerstream.com'))
        self.assertEqual(params['apiKey'],['fixture-key']);self.assertEqual(params['uniqueId'],['fixture'])
        self.assertFalse({'sessionId','ttTargetIdc','cookie'}&set(params))
        self.assertNotIn('additional_headers',kwargs);self.assertEqual(kwargs['proxy'],'http://egress:3128')
        self.assertEqual(states,['connecting','waiting_for_room_events']);self.assertEqual(received,[])

    async def test_backend_persists_only_aggregate_and_prevents_mixing(self):
        now=time.time();url='https://www.tiktok.com/@fixture/live'
        rec={'id':'r','status':'recording','url':url,'viewer_room_id':'123','media_started_at':now-100,'last_media_at':now,
             'viewer_samples':[{'seconds':99,'viewers':5,'room_id':'123','observed_at':now}]}
        row={'start':15,'end':30,'room_id':'123','likes':120,'gifts':3,'comments':None,'shares':None,'follows':None}
        async def mock_collect(handle,room,start,key,proxy,current,save,status,seen):
            self.assertEqual(handle,'fixture');self.assertEqual(room,'123')
            self.assertIsNotNone(current());status('receiving');save([row])
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'channels',{'c':{'recording_id':'r','url':url}}),patch.object(main,'settings',{'euler_enabled':True,'engagement_input':True}),patch.object(main,'_euler_states',{}),patch.object(eu,'read_key',return_value='fixture-key'),patch.object(eu,'collect',side_effect=mock_collect),patch.object(main,'_save_state_sync',return_value=True):
            await main._euler_one(rec,'fixture-key',{})
            self.assertEqual(rec['engagement_windows'],[row]);self.assertEqual(rec['engagement_source'],'euler_stream')
            self.assertEqual(main._backup_metadata(rec)['engagement_source'],'euler_stream')
            self.assertEqual((await main.euler_status())['configured'],True)
            self.assertNotIn('fixture-key',repr(await main.euler_status()))
            with self.assertRaises(main.HTTPException):
                await main.ingest_engagement('r',main.EngagementInput(windows=[main.EngagementWindow(**row)]))
