"""Local-only authenticated signer lifecycle, with synthetic NDJSON and media.

Run in a network-none container: only the fixture listens on loopback.
The real recorder subprocess is substituted with a local FFmpeg test source.
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import main
import local_signer_events as ls

T = 1800000000
KEY = 'a' * 64  # fixture only


async def eventually(predicate, timeout=4):
    async def wait():
        while not predicate():
            await asyncio.sleep(.01)
    await asyncio.wait_for(wait(), timeout)


async def reply(writer, code, body, headers=''):
    writer.write(f'HTTP/1.1 {code} Fixture\r\nContent-Length: {len(body)}\r\nConnection: close\r\n{headers}\r\n'.encode()+body)
    await writer.drain()


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_get_bounded_and_no_redirect_or_auth(self):
        for code, body, expected in (
            (200,b'{"status":"ok"}','startup_ready'),
            (503,b'{"status":"unknown"}','not_ready'),
            (302,b'','unexpected_response'),
            (200,b'not json','unexpected_response'),
            (200,b'x'*2048,'unavailable'),
        ):
            with self.subTest(code=code, expected=expected):
                requests=[]
                async def serve(reader,writer):
                    try:
                        raw=await reader.readuntil(b'\r\n\r\n')
                        requests.append(raw)
                        await reply(writer,code,body,'Location: /must-not-follow\r\n')
                    except ConnectionError:
                        pass
                    finally:
                        writer.close()
                        await writer.wait_closed()
                server=await asyncio.start_server(serve,'127.0.0.1',0)
                async with server:
                    endpoint=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/readyz'
                    with patch.object(ls,'READY_ENDPOINT',endpoint):
                        self.assertEqual(await ls.probe_readiness(),expected)
                self.assertEqual(len(requests),1)
                self.assertTrue(requests[0].startswith(b'GET /readyz HTTP/1.1\r\n'))
                self.assertNotIn(b'authorization:',requests[0].lower())

    async def test_local_timeout_is_unknown(self):
        entered=asyncio.Event()
        finished=asyncio.Event()
        async def serve(reader,writer):
            try:
                await reader.readuntil(b'\r\n\r\n')
                entered.set()
                await reader.read()  # remain silent until the bounded client closes
            finally:
                writer.close(); await writer.wait_closed(); finished.set()
        server=await asyncio.start_server(serve,'127.0.0.1',0)
        async with server:
            endpoint=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/readyz'
            with patch.object(ls,'READY_ENDPOINT',endpoint):
                self.assertEqual(await asyncio.wait_for(ls.probe_readiness(),4),'unavailable')
        self.assertTrue(entered.is_set())
        await asyncio.wait_for(finished.wait(),1)


class SignerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def use(self,obj,name,value):
        p=patch.object(obj,name,value); p.start(); self.addCleanup(p.stop)

    async def asyncSetUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root=Path(directory.name)
        self.clock=T+1
        self.records={}
        self.channels={}
        for name,value in (
            ('HARDENED',True),('EGRESS_PROXY','http://127.0.0.1:9'),
            ('RECORDINGS_DIR',self.root),('STATE_FILE',self.root/'state.json'),
            ('settings',{**main.settings,'signer_enabled':False,'euler_enabled':False,
                         'engagement_input':False,'auto_retry':False,'auto_convert_mp4':False,
                         'delete_original':False,'webhook_url':'','retention_days':0}),
            ('recordings',self.records),('channels',self.channels),('_signer_block',None),
            ('_state_load_failed',False),('_state_export_current',False),('_signer_states',{}),
            ('_signer_last_accepted',{}),('_signer_health',None),('_signer_slots',None),
            ('_signer_attempted',set()),('_SIGNER_POLL_SECONDS',.02),('_finalizing_ids',set()),
            ('_active_sessions',{}),('_maintenance_state',{'enabled':False,'generation':0}),
            ('_load_account',lambda:{'username':'fixture'}),
            ('_space_available',lambda extra=0:True),('get_size_poll_interval',lambda:.05),
            ('_send_webhook',AsyncMock()),('_save_state',main._save_state_sync),
            ('probe_live',AsyncMock(side_effect=AssertionError('Provider requests forbidden'))),
        ): self.use(main,name,value)
        self.use(time,'time',lambda:self.clock)
        self.use(ls,'read_key',lambda:KEY)
        self.token=main._create_session_token('fixture')

    async def api(self,path,body=None,*,authenticated=True):
        payload=json.dumps(body).encode() if body is not None else b''
        headers=[(b'host',b'localhost'),(b'content-type',b'application/json')]
        if authenticated:
            headers.append((b'authorization',('Bearer '+self.token).encode()))
        scope={'type':'http','asgi':{'version':'3.0','spec_version':'2.4'},
               'http_version':'1.1','method':'GET' if body is None else 'PATCH',
               'scheme':'http','path':path,'raw_path':path.encode(),'query_string':b'',
               'headers':headers,'server':('localhost',80),'client':('127.0.0.1',1234),'root_path':''}
        sent=[]; received=False
        async def receive():
            nonlocal received
            if not received:
                received=True
                return {'type':'http.request','body':payload,'more_body':False}
            await asyncio.Event().wait()
        async def send(message): sent.append(message)
        await asyncio.wait_for(main.app(scope,receive,send),3)
        code=next(m['status'] for m in sent if m['type']=='http.response.start')
        return code,json.loads(b''.join(m.get('body',b'') for m in sent if m['type']=='http.response.body'))

    def add(self,rid,room=None):
        url=f'https://www.tiktok.com/@{rid}/live'
        rec={'id':rid,'channel_id':rid,'url':url,'platform':'TikTok','format':'mp4',
             'quality':'best','status':'starting','created_at':self.clock,'log':[],'bytes':0}
        self.records[rid]=rec
        self.channels[rid]={'id':rid,'url':url,'display_name':rid,'recording_id':rid,
                            'capture_engine':'streamlink','engine_checked_at':self.clock,'monitoring':False}
        if room is not None:
            rec.update(status='recording',viewer_room_id=room,media_started_at=T,last_media_at=self.clock,
                       viewer_samples=[{'room_id':room,'viewers':5,'seconds':self.clock-T,'observed_at':self.clock}])
        return rec

    def advance(self,seconds):
        self.clock=T+seconds
        for rec in self.records.values():
            if rec.get('viewer_room_id'):
                rec['last_media_at']=self.clock
                rec['viewer_samples'].append({'room_id':rec['viewer_room_id'],'viewers':5,
                    'seconds':seconds,'observed_at':self.clock})

    async def test_push_first_reduces_polling_only_during_fresh_admitted_feed(self):
        rec=self.add('first','123')
        rec['viewer_target_interval_seconds']=15
        self.advance(60)
        main.settings['signer_enabled']=True
        task=Mock()
        task.done.return_value=False
        main._signer_slots={'first':task}
        main._signer_states['first']='receiving'
        main._signer_last_accepted['first']=self.clock
        rec['signer_room_user_samples']=[{'seconds':25,'room_id':'123',
              'room_user_total':599,'source':'local_signer.room_user_total'}]
        with patch.dict(os.environ,{'STREAMREC_SIGNER_DETAILS':'1','STREAMREC_SIGNER_PUSH_FIRST':'1'}):
            self.assertEqual(main._viewer_probe_interval(rec),45)
            self.assertEqual(main.viewer_summary(rec['viewer_samples'])['peak_viewers'],5)
            # Model 15s and 45s scheduler ticks. Keep the same real
            # viewer-monitor scheduling path and mock only the upstream call.
            rec['_viewer_probe_at']=100
            mono=[115]
            ticks=0
            async def tick(_):
                nonlocal ticks
                ticks+=1
                if ticks==1:
                    sample.assert_not_called()
                    mono[0]=145
                else:
                    raise asyncio.CancelledError
            with patch.object(main.time,'monotonic',side_effect=lambda:mono[0]), \
                    patch.object(main,'_sample_recording_viewers',AsyncMock()) as sample, \
                    patch.object(main.asyncio,'sleep',side_effect=tick):
                with self.assertRaises(asyncio.CancelledError):
                    await main._viewer_monitor()
            sample.assert_called_once_with('first','first')
            self.assertTrue(rec['viewer_adaptive_sampling'])
            # No new room admission or extended freshness when pushed
            # events are present. Old independent evidence still expires.
            main._signer_last_accepted['first']=self.clock-31
            self.assertEqual(main._viewer_probe_interval(rec),15)
            main._signer_last_accepted['first']=self.clock
            task.done.return_value=True
            self.assertEqual(main._viewer_probe_interval(rec),15)
            task.done.return_value=False
            rec['viewer_miss_reasons']={'access_refused':1}
            self.assertFalse(main._signer_target(rec))
            self.assertEqual(main._viewer_probe_interval(rec),15)
            del rec['viewer_miss_reasons']
            self.clock=T+151
            rec['last_media_at']=self.clock
            main._signer_last_accepted['first']=self.clock
            rec['signer_room_user_samples'][0]['seconds']=140
            self.assertFalse(main._engagement_room_fresh(rec))
            self.assertEqual(main._viewer_probe_interval(rec),15)
        with patch.dict(os.environ,{'STREAMREC_SIGNER_DETAILS':'1','STREAMREC_SIGNER_PUSH_FIRST':'0'}):
            self.assertEqual(main._viewer_probe_interval(rec),15)

    async def test_rich_push_stream_collects_all_metrics_over_one_local_connection(self):
        rec=self.add('first','123')
        rec['viewer_target_interval_seconds']=15
        main.settings['signer_enabled']=True
        requests=[]; writers=[]; frames=[]
        stop=asyncio.Event()
        async def serve(reader,writer):
            try:
                raw=await reader.readuntil(b'\r\n\r\n')
                requests.append(raw)
                length=next(int(line.split(b':',1)[1]) for line in raw.split(b'\r\n') if line.lower().startswith(b'content-length:'))
                body=json.loads(await reader.readexactly(length))
                self.assertEqual(body['roomId'],'123')
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nConnection: close\r\n\r\n[]\n')
                await writer.drain()
                writers.append(writer)
                await stop.wait()
            finally:
                writer.close(); await writer.wait_closed()
        server=await asyncio.start_server(serve,'127.0.0.1',0)
        async with server:
            self.use(ls,'ENDPOINT',f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/engagement')
            original=ls.SignerAccumulator.frame
            def frame(acc,raw,now):
                result=original(acc,raw,now);frames.append(now);return result
            self.use(ls.SignerAccumulator,'frame',frame)
            def event(metric,count,msg,stamp,group=None,**extra):
                return {'room_id':'123','metric':metric,'count':count,'msg_id':str(msg),
                        'timestamp':T+stamp,'group_id':group,**extra}
            async def send(rows):
                before=len(frames)
                writers[0].write((json.dumps(rows)+'\n').encode());await writers[0].drain()
                await eventually(lambda:len(frames)>before)
            with patch.dict(os.environ,{'STREAMREC_SIGNER_DETAILS':'1','STREAMREC_SIGNER_PUSH_FIRST':'1'}):
                task=asyncio.create_task(main._signer_one(rec,KEY,{}))
                main._signer_slots={'first':task}
                try:
                    await eventually(lambda:bool(frames))
                    self.advance(2)
                    await send([event('comments',1,1,2)])
                    self.advance(33)
                    batch=[event('comments',1,2,32,comment_text='fixture chat'),
                           event('likes',7,3,32,total_likes=800),
                           event('gifts',4,4,32,'1234'),
                           event('gifts',1,5,32,gift_kind='standalone'),
                           event('room_user_total',599,6,32)]
                    await send(batch+batch)
                    self.advance(76)
                    await send([event('room_user_total',601,7,76)])
                    await eventually(lambda:rec.get('signer_event_journal_count')==5)
                    self.assertEqual(rec['engagement_windows'][0]['comments'],1)
                    self.assertEqual(rec['engagement_windows'][0]['likes'],7)
                    self.assertEqual(rec['engagement_windows'][0]['gifts'],5)
                    self.assertEqual(rec['chat_replay'][0]['text'],'fixture chat')
                    self.assertEqual(rec['like_samples'][0]['total'],800)
                    self.assertEqual(rec['signer_room_user_samples'][0]['room_user_total'],599)
                    self.assertEqual(main._viewer_probe_interval(rec),45)
                    self.assertEqual(len(requests),1)
                    self.assertIn(b'x-streamrec-event-schema: 2',requests[0].lower())
                    main.probe_live.assert_not_awaited()
                    rec['viewer_miss_reasons']={'access_refused':1}
                    self.assertFalse(main._signer_target(rec))
                finally:
                    stop.set()
                    await asyncio.wait_for(task,4)
            self.assertEqual(len(requests),1)

    async def test_authenticated_lifecycle_and_recorder_independence(self):
        first=self.add('first','123'); second=self.add('second','456')
        requests=[]; writers=[]; end_stream=asyncio.Event(); handlers=[]
        ready=False
        async def serve(reader,writer):
            handlers.append(asyncio.current_task())
            try:
                raw=await reader.readuntil(b'\r\n\r\n')
                request=raw.split(b'\r\n',1)[0]
                if request==b'GET /readyz HTTP/1.1':
                    requests.append(('GET',None))
                    self.assertNotIn(b'authorization:',raw.lower())
                    await reply(writer,200 if ready else 503,b'{"status":"ok"}' if ready else b'{}')
                else:
                    self.assertEqual(request,b'POST /v1/engagement HTTP/1.1')
                    self.assertIn(('Authorization: Bearer '+KEY).encode().lower(),raw.lower())
                    length=next(int(line.split(b':',1)[1]) for line in raw.split(b'\r\n') if line.lower().startswith(b'content-length:'))
                    data=json.loads(await reader.readexactly(length))
                    requests.append(('POST',data['roomId']))
                    if data['roomId']=='123':
                        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nConnection: close\r\n\r\n[]\n')
                        await writer.drain(); writers.append(writer)
                        await end_stream.wait()
                    else:
                        self.assertEqual(data['roomId'],'456')
                        await reply(writer,403,b'fixture refusal')
            finally:
                writer.close(); await writer.wait_closed()

        server=await asyncio.start_server(serve,'127.0.0.1',0)
        async with server:
            origin=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
            self.use(ls,'ENDPOINT',origin+'/v1/engagement')
            self.use(ls,'READY_ENDPOINT',origin+'/readyz')
            spawn=asyncio.create_subprocess_exec
            async def local_spawn(*cmd,**kw):
                if cmd[0]=='streamlink':
                    path=cmd[cmd.index('--output')+1]
                    return await spawn('ffmpeg','-nostdin','-v','error','-re','-f','lavfi','-i','testsrc2=size=160x90:rate=10',
                                       '-t','4','-threads','1','-c:v','libx264','-preset','ultrafast','-flush_packets','1','-f','flv',path,**kw)
                self.assertIn(cmd[0],('curl','ffmpeg','ffprobe'))
                return await spawn(*cmd,**kw)
            self.use(asyncio,'create_subprocess_exec',local_spawn)
            # Track complete-frame parsing without changing the accumulator.
            frames=[]; original=ls.SignerAccumulator.frame
            def observed(acc,raw,now):
                result=original(acc,raw,now); frames.append(now); return result
            self.use(ls.SignerAccumulator,'frame',observed)
            monitor=asyncio.create_task(main._local_signer_monitor())
            health=asyncio.create_task(main._signer_health_monitor())
            capture=None
            try:
                await eventually(lambda:main._signer_health is not None)
                endpoint='/api/engagement/signer/status'
                self.assertEqual((await self.api(endpoint,authenticated=False))[0],401)
                self.assertEqual((await self.api('/api/recordings/first/viewers',authenticated=False))[0],401)
                code,status=await self.api(endpoint)
                self.assertEqual(code,200);self.assertFalse(status['enabled'])
                self.assertEqual(status['readiness'],'not_ready');self.assertTrue(status['reachable'])
                self.assertIsNone(status['scheduler']['eligible_waiting'])
                self.assertEqual((await self.api('/api/settings',{'signer_enabled':True}))[0],200)
                await eventually(lambda:main._signer_recording_status(first)=='waiting_broker')
                self.assertEqual(requests,[('GET',None)])  # status polls never touch the broker
                main._signer_health=('startup_ready',self.clock,time.monotonic()-36)
                _,status=await self.api(endpoint)
                self.assertEqual(status['readiness'],'stale');self.assertIsNone(status['reachable'])
                self.assertEqual(status['states']['first'],'waiting_broker')
                # Refresh using the same bounded probe after simulated local readiness.
                ready=True
                main._signer_health=(await ls.probe_readiness(),self.clock,time.monotonic())
                await eventually(lambda:bool(writers))
                await eventually(lambda:main._signer_states.get('first')=='waiting_for_room_events')
                _,status=await self.api(endpoint)
                self.assertEqual(status['scheduler'],{'limit':1,'occupied':1,'eligible_waiting':1})
                self.assertEqual(status['states']['second'],'waiting_capacity')
                self.assertIsNone(status['last_accepted_at']['first'])
                self.assertNotIn(KEY,json.dumps(status))
                # A failed readiness check must not cancel an established stream.
                main._signer_health=('not_ready',self.clock,time.monotonic())

                def event(metric,count,msg,stamp,group=None):
                    return {'room_id':'123','metric':metric,'count':count,'msg_id':str(msg),'timestamp':T+stamp,'group_id':group}
                async def frame(rows):
                    n=len(frames);writers[0].write((json.dumps(rows)+'\n').encode());await writers[0].drain()
                    await eventually(lambda:len(frames)>n)
                await frame([event('comments',1,1,1)])  # initial partial interval
                self.assertIsNone(main._signer_last_accepted.get('first'))
                self.advance(33)
                gifts=[event('gifts',3,2,32,'100'),event('gifts',3,3,32,'100')]
                await frame(gifts)
                self.assertEqual(main._signer_last_accepted['first'],T+33)
                self.advance(40);await frame([]);await frame(gifts)
                self.assertEqual(main._signer_last_accepted['first'],T+33)
                self.advance(81);await frame([event('comments',1,4,80)])
                await eventually(lambda:bool(first.get('engagement_windows')))
                _,view=await self.api('/api/recordings/first/viewers')
                e=view['engagement'];self.assertEqual(e['summary']['gifts']['total'],3)
                self.assertIsNone(e['summary']['likes']['total']);self.assertIsNone(e['summary']['comments']['total'])
                self.assertEqual(e['signer_last_accepted_at'],T+81)
                self.assertEqual(main.state_store.load(main.STATE_FILE)['recordings']['first']['engagement_windows'],e['windows'])
                self.assertEqual(e['signer_diagnostics']['readiness'],'not_ready')
                self.assertEqual(e['signer_diagnostics']['scheduler']['occupied'],1)
                main._signer_health=(await ls.probe_readiness(),self.clock,time.monotonic())

                # A real local synthetic recording starts before the next broker refusal.
                media=self.add('media')
                capture=asyncio.create_task(main._run_recording('media'))
                await eventually(lambda:media.get('bytes',0)>0)
                end_stream.set()
                await eventually(lambda:main._signer_block=='broker_refused')
                _,status=await self.api(endpoint)
                self.assertEqual(status['blocked'],'broker_refused')
                self.assertEqual(status['states']['second'],'broker_refused')
                self.assertEqual(second['status'],'recording')
                self.assertEqual(media['status'],'recording')
                before=media['bytes'];await eventually(lambda:media['bytes']>before)
                self.assertEqual((await self.api('/api/settings',{'signer_enabled':False}))[0],200)
                self.assertEqual((await self.api('/api/settings',{'signer_enabled':True}))[0],200)
                self.add('third','789')
                await asyncio.wait_for(capture,8)
                self.assertEqual(media['status'],'completed');self.assertGreater(media['bytes'],before)
                self.assertTrue(Path(media['filepath']).is_file())
                self.assertEqual([room for method,room in requests if method=='POST'],['123','456'])
                self.assertEqual(main.state_store.load(main.STATE_FILE)['settings'][main._SIGNER_BLOCK_KEY],'broker_refused')
                main.probe_live.assert_not_awaited()
            finally:
                end_stream.set()
                for task in (monitor,health,capture):
                    if task is not None and not task.done(): task.cancel()
                await asyncio.gather(*(t for t in (monitor,health,capture) if t is not None),return_exceptions=True)
                await asyncio.gather(*handlers)
