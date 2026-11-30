import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit,parse_qs
import main
import euler_events as eu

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
