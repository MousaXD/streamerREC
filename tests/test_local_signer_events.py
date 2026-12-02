import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
import main
import local_signer_events as ls
from euler_events import MAX_SEEN

# Synthetic normalized broker fixtures; they cannot establish live gift delivery.
T=1800000000

def event(metric,count,msg,stamp=T+32,room='123',group=None):
    return {'room_id':room,'msg_id':str(msg),'timestamp':stamp,'metric':metric,'count':count,'group_id':group}

class SignerAccumulatorTests(unittest.TestCase):
    def test_standalone_gift_is_v2_only_and_deduplicated_by_message(self):
        single=dict(event('gifts',1,1),gift_kind='standalone')
        with self.assertRaises(ValueError):
            ls.SignerAccumulator('123',T,T+1).frame(json.dumps([single]),T+33)
        a=ls.SignerAccumulator('123',T,T+1,details=True)
        for bad in (dict(single,count=2),dict(single,group_id='55'),
                    dict(single,gift_kind='unknown'),dict(single,metric='likes')):
            with self.assertRaises(ValueError):
                a.frame(json.dumps([single,bad]),T+33)
            self.assertEqual(a.pending,{})
        a.frame(json.dumps([single,single,dict(single,msg_id='2'),
                            event('gifts',7,3,group='99'),
                            event('gifts',7,4,group='99')]),T+33)
        self.assertEqual(a.drain(75,0)[0]['gifts'],9)

    def test_journal_includes_only_deduplicated_mature_events(self):
        a=ls.SignerAccumulator('123',T,T+1,details=True,journal=True)
        rows=[event('likes',7,1),dict(event('gifts',1,2),gift_kind='standalone'),
              event('gifts',4,3,group='99'),event('gifts',4,4,group='99'),
              event('room_user_total',0,5),event('likes',8,6,T+10)]
        a.frame(json.dumps(rows+rows),T+33)
        self.assertEqual(a.drain(74,0,save_details=lambda *_:self.fail('premature')),[])
        self.assertEqual(a.drain(75,0,save_details=lambda *_:False),[])
        saved=[]
        a.drain(75,0,save_details=lambda rows,details:saved.extend(details))
        journal=[d['journal_event'] for d in saved]
        self.assertEqual(sorted((r['metric'],r['count']) for r in journal),
                         [('gifts',1),('gifts',4),('likes',7),('room_user_total',0)])
        self.assertEqual(len({r['event_key'] for r in journal}),4)
        self.assertTrue(all(len(r['event_key'])==64 for r in journal))
        self.assertEqual(a.pending_details,{})
        self.assertEqual(a.pending_gauges,{})

    def test_wire_gauge_only_is_not_an_additive_count_and_retries_atomically(self):
        rows=[event('room_user_total',0,1),event('room_user_total',80,2,T+38)]
        with self.assertRaises(ValueError):
            ls.SignerAccumulator('123',T,T+1).frame(json.dumps(rows),T+39)
        a=ls.SignerAccumulator('123',T,T+1,details=True)
        self.assertTrue(a.frame(json.dumps(rows+rows),T+39))
        self.assertEqual(a.buckets,{})
        self.assertEqual(a.drain(74,0,save_details=lambda *_: self.fail('premature save')),[])
        self.assertEqual(a.drain(75,0,save_details=lambda *_:False),[])
        self.assertEqual(len(a.pending_gauges),2)
        saved=[]
        self.assertEqual(a.drain(75,0,save_details=lambda rows,details:saved.append((rows,details))),[])
        self.assertEqual(saved,[([], [{'seconds':32,'room_user_total':0},
                                      {'seconds':38,'room_user_total':80}])])
        self.assertEqual(a.pending_gauges,{})
        self.assertFalse(a.frame(json.dumps(rows),T+39))

    def test_wire_gauge_validation_and_mixed_commit(self):
        a=ls.SignerAccumulator('123',T,T+1,details=True)
        gauge=event('room_user_total',42,2)
        chat=event('comments',1,1)
        for bad in (dict(gauge,count=True),dict(gauge,count=-1),dict(gauge,room_id='456'),
                    dict(gauge,group_id='12'),dict(gauge,comment_text='wrong'),
                    dict(gauge,msg_id='1'),dict(gauge,count=43)):
            with self.assertRaises(ValueError):
                a.frame(json.dumps([chat,gauge,bad]),T+33)
            self.assertEqual(a.pending,{})
            self.assertEqual(a.pending_gauges,{})
        a.frame(json.dumps([chat,gauge]),T+33)
        saved=[]
        a.drain(75,0,save_details=lambda rows,details:saved.append((rows,details)))
        self.assertEqual(saved[0][0][0]['comments'],1)
        self.assertEqual(saved[0][1],[{'seconds':32,'room_user_total':42}])
        self.assertEqual(a.pending_gauges,{})

    def test_wire_gauge_storage_is_separate_bounded_and_not_admission(self):
        rec={'viewer_room_id':'123','media_started_at':T,
             'viewer_samples':[{'seconds':32,'room_id':'123','viewers':7,'observed_at':T+32}]}
        details=[{'seconds':32,'room_user_total':0},{'seconds':33,'room_user_total':100},
                 {'seconds':38,'room_user_total':9}]
        original=dict(rec)
        with patch.object(main,'_save_state_sync',return_value=False):
            self.assertFalse(main._persist_signer_details(rec,[],details,75))
        self.assertEqual(rec,original)
        with patch.object(main,'_save_state_sync',return_value=True):
            self.assertTrue(main._persist_signer_details(rec,[],details,75))
        self.assertEqual(rec['viewer_samples'],original['viewer_samples'])
        self.assertNotIn('engagement_windows',rec)
        self.assertNotIn('engagement_source',rec)
        self.assertEqual([p['room_user_total'] for p in rec['signer_room_user_samples']],[0,9])
        rec.pop('viewer_samples')
        with patch.object(main.time,'time',return_value=T+40):
            self.assertFalse(main._engagement_room_fresh(rec))

    def test_rich_details_are_opt_in_and_committed_with_windows(self):
        events=[dict(event('comments',1,1),comment_text='fixture text'),
                dict(event('likes',7,2),total_likes=12345)]
        with self.assertRaises(ValueError):
            ls.SignerAccumulator('123',T,T+1).frame(json.dumps(events),T+33)
        seen={}
        a=ls.SignerAccumulator('123',T,T+1,seen,details=True)
        a.frame(json.dumps(events+events),T+33)
        self.assertEqual(a.drain(75,0,save_details=lambda *_:False),[])
        self.assertEqual(seen,{})
        self.assertEqual(len(a.pending_details),2)
        saved=[]
        a.drain(75,0,save_details=lambda rows,details:saved.append((rows,details)))
        self.assertEqual(saved[0][0][0]['comments'],1)
        self.assertEqual(saved[0][0][0]['likes'],7)
        self.assertEqual(saved[0][1],[{'seconds':32,'text':'fixture text'},{'seconds':32,'total':12345}])
        self.assertEqual(a.pending_details,{})

    def test_rich_invalid_or_conflicting_batch_is_atomic(self):
        a=ls.SignerAccumulator('123',T,T+1,details=True)
        first=dict(event('comments',1,1),comment_text='fixture')
        for bad in (dict(first,comment_text='different'),
                    dict(event('likes',1,2),total_likes=True),
                    dict(event('comments',1,3),comment_text='\x00'),
                    dict(event('comments',1,4,room='456'),comment_text='wrong room')):
            with self.assertRaises(ValueError):
                a.frame(json.dumps([first,bad]),T+33)
            self.assertEqual(a.pending,{})
            self.assertEqual(a.pending_details,{})

    def test_rich_recorder_storage_is_atomic_and_preserves_imported_chat(self):
        rec={'viewer_room_id':'123','media_started_at':T,
             'like_samples':[{'seconds':50,'room_id':'123','total':20000,'field':'like_count'}]}
        row={'start':30,'end':45,'room_id':'123','likes':7,'comments':1,'gifts':None,'shares':None,'follows':None}
        details=[{'seconds':32,'text':'fixture text'},{'seconds':32,'total':12345}]
        original=dict(rec)
        with patch.object(main,'_save_state_sync',return_value=False):
            self.assertFalse(main._persist_signer_details(rec,[row],details,75))
        self.assertEqual(rec,original)
        with patch.object(main,'_save_state_sync',return_value=True):
            self.assertTrue(main._persist_signer_details(rec,[row],details,75))
        self.assertEqual(rec['chat_replay'],[{'seconds':32,'text':'fixture text'}])
        self.assertEqual(main._chat_replay_source(rec),'local_signer')
        self.assertEqual([p['field'] for p in rec['like_samples']],['local_signer.total_likes','like_count'])
        rec['chat_replay_source']='imported_local'
        old=rec['chat_replay']
        with patch.object(main,'_save_state_sync',return_value=True):
            self.assertTrue(main._persist_signer_details(rec,[dict(row,start=45,end=60)],[{'seconds':49,'text':'new'}],75))
        self.assertEqual(rec['chat_replay'],old)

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
    async def test_event_journal_atomic_persistence_pagination_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'state.json'
            rec={'id':'r','status':'recording','viewer_room_id':'123','media_started_at':T,
                 'backup':{'fixture':'keep'}}
            recs={'r':rec,'s':{'id':'s','status':'completed'}}
            a=ls.SignerAccumulator('123',T,T+1,details=True,journal=True)
            a.frame(json.dumps([event('likes',5,1),event('room_user_total',42,2)]),T+33)
            with patch.object(main,'STATE_FILE',path),patch.object(main,'recordings',recs), \
                    patch.object(main,'channels',{}),patch.object(main,'settings',{}), \
                    patch.object(main,'_require_maintenance_auth'):
                a.drain(75,0,save_details=lambda rows,details:main._persist_signer_details(rec,rows,details,75))
                self.assertEqual(rec['signer_event_journal_count'],2)
                first=json.loads((await main.recording_analytics_page('r',None,kind='events',limit=1)).body)
                second=json.loads((await main.recording_analytics_page('r',None,kind='events',
                    offset=1,limit=1,snapshot=first['snapshot'])).body)
                self.assertEqual({first['rows'][0]['metric'],second['rows'][0]['metric']},{'likes','room_user_total'})
                self.assertNotIn('event_key',first['rows'][0])
                self.assertEqual(json.loads((await main.recording_analytics_page('s',None,kind='events')).body)['total'],0)
                before=json.loads(json.dumps(rec))
                duplicate=a._journal_row('likes',5,'1',None,47)
                with self.assertLogs('streamrec',level='WARNING'):
                    self.assertFalse(main._persist_signer_details(rec,[],[{'seconds':47,'journal_event':duplicate}],90))
                self.assertEqual(rec,before)
                self.assertEqual(main.state_store.load(path)['recordings']['r'],before)
                third=a._journal_row('comments',1,'3',None,47)
                with patch.object(main.state_store,'MAX_SIGNER_EVENTS',2):
                    self.assertTrue(main._persist_signer_details(rec,[],[{'seconds':47,'journal_event':third}],90))
                self.assertEqual(rec['signer_event_journal_dropped'],1)
                with self.assertRaises(main.HTTPException) as err:
                    await main.recording_analytics_page('r',None,kind='events',snapshot=first['snapshot'])
                self.assertEqual(err.exception.status_code,409)
                self.assertEqual(rec['backup'],{'fixture':'keep'})
                del recs['r']
                self.assertTrue(main._save_state_sync(durable=True))
                with main.state_store.connect(path) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM signer_events').fetchone()[0],0)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM signer_event_journals').fetchone()[0],0)

    async def test_room_user_comparison_uses_only_same_room_native_observations(self):
        def gauge(t,n,room='123'):
            return {'seconds':t,'room_user_total':n,'room_id':room,
                    'source':'local_signer.room_user_total'}
        def viewer(t,n,room='123',source='tiktok-user-room'):
            return {'seconds':t,'viewers':n,'room_id':room,'source':source}
        rec={'signer_room_user_samples':[gauge(32,42),gauge(42,100),gauge(70,3,'456')],
             'viewer_samples':[viewer(30,42),viewer(33,1),viewer(40,96),
                               viewer(70,3),viewer(70,3,'456','trusted_local_collector')]}
        with patch.object(main,'recordings',{'r':rec}),patch.object(main,'_require_maintenance_auth') as auth:
            result=json.loads((await main.room_user_validation('r',None)).body)
            self.assertEqual(result['matched_pairs'],2)
            self.assertEqual(result['exact_matches'],1)
            self.assertEqual(result['mean_absolute_difference'],2)
            self.assertEqual(result['max_absolute_difference'],4)
            self.assertEqual(result['semantics'],'unverified')
            auth.assert_called_once_with(None)
        self.assertEqual(len(rec['viewer_samples']),5)

    async def test_wire_gauge_pages_are_separate_and_snapshot_bound(self):
        row={'seconds':32,'room_user_total':42,'room_id':'123','source':'local_signer.room_user_total'}
        records={'r':{'signer_room_user_samples':[row]},'s':{'signer_room_user_samples':[row]}}
        with patch.object(main,'recordings',records),patch.object(main,'_require_maintenance_auth'):
            page=json.loads((await main.recording_analytics_page('r',None,kind='room-user-total')).body)
            self.assertEqual(page['rows'],[row])
            self.assertEqual(page['measurement_semantics'],'unverified_room_user_wire_total')
            viewers=json.loads((await main.recording_analytics_page('r',None,kind='viewers')).body)
            self.assertEqual(viewers['rows'],[])
            with self.assertRaises(main.HTTPException) as err:
                await main.recording_analytics_page('s',None,kind='room-user-total',snapshot=page['snapshot'])
            self.assertEqual(err.exception.status_code,409)

    async def test_local_analytics_pages_are_authenticated_and_room_isolated(self):
        records={'r':{'engagement_windows':[{'start':15},{'start':30}], 'engagement_source':'local_signer'},
                 's':{'engagement_windows':[{'start':90}]}}
        with patch.object(main,'recordings',records),patch.object(main,'_require_maintenance_auth') as auth:
            page=json.loads((await main.recording_analytics_page('r',None,limit=1)).body)
            self.assertEqual(page['rows'],[{'start':15}])
            self.assertEqual(page['next_offset'],1)
            self.assertEqual(page['source'],'local_signer')
            next_page=json.loads((await main.recording_analytics_page('r',None,offset=1,snapshot=page['snapshot'])).body)
            self.assertEqual(next_page['rows'],[{'start':30}])
            other=json.loads((await main.recording_analytics_page('s',None)).body)
            self.assertEqual(other['rows'],[{'start':90}])
            records['r']['engagement_windows'].append({'start':45})
            with self.assertRaises(main.HTTPException) as err:
                await main.recording_analytics_page('r',None,offset=1,snapshot=page['snapshot'])
            self.assertEqual(err.exception.status_code,409)
            auth.side_effect=main.HTTPException(401,'Authentication required')
            with self.assertRaises(main.HTTPException) as err:
                await main.recording_analytics_page('r',None)
            self.assertEqual(err.exception.status_code,401)

    async def collect_frames(self,frames,headers=None,returncode=0):
        clock=[T+1]
        saved=[]
        headers=iter(headers if headers is not None else (
            b'HTTP/1.1 200 OK\r\n', b'Content-Type: application/x-ndjson\r\n', b'\r\n'))
        async def readline():
            header=next(headers,None)
            if header is not None:
                return header
            clock[0],frame=next(frames)
            if frame is None:
                raise asyncio.TimeoutError
            return frame
        proc=Mock(returncode=returncode)
        proc.stdin.drain=AsyncMock()
        proc.stdout.readline=AsyncMock(side_effect=readline)
        proc.wait=AsyncMock(return_value=returncode)
        with patch.object(ls.asyncio,'create_subprocess_exec',new=AsyncMock(return_value=proc)),patch.object(ls.time,'time',side_effect=lambda:clock[0]):
            await ls.collect('fixture','123',T,'a'*64,lambda:(clock[0]-T,0),saved.extend,lambda _:None,{})
        return saved

    async def test_explicit_refusal_is_typed_and_does_not_read_body(self):
        for code in (401,403,429):
            with self.subTest(code=code):
                with self.assertRaises(ls.BrokerRefusal) as error:
                    await self.collect_frames(iter([]),[f'HTTP/1.1 {code} fixture-private-reason\r\n'.encode()])
                self.assertEqual(error.exception.status_code,code)
                self.assertNotIn('fixture-private-reason',str(error.exception))

    async def test_non_success_and_bad_headers_fail_before_body(self):
        for headers in (
            [b'HTTP/1.1 302 Found\r\n'],
            [b'HTTP/1.1 503 Unavailable\r\n'],
            [b'HTTP/1.1 409 Conflict\r\n'],
            [b'HTTP/1.1 200 OK\r\n',b'Content-Type: text/html\r\n',b'\r\n'],
            [b'HTTP/1.1 200 OK\r\n',b'Content-Type: application/x-ndjson\r\n',
             b'Content-Type: application/x-ndjson\r\n',b'\r\n'],
            [b'HTTP/1.1 200 OK\r\n',b'X-Filler: '+b'x'*ls.MAX_RESPONSE_HEADERS+b'\r\n'],
            [b'HTTP/1.1 200 OK\r\n',b''],
            [b''],
        ):
            with self.subTest(headers=headers[:1]):
                with self.assertRaises(RuntimeError) as error:
                    await self.collect_frames(iter([]),headers)
                self.assertNotIsInstance(error.exception,ls.BrokerRefusal)

    async def test_transport_failure_after_success_headers_is_not_refusal(self):
        with self.assertRaisesRegex(RuntimeError,'connection unavailable') as error:
            await self.collect_frames(iter([(T+1,b'')]),returncode=18)
        self.assertNotIsInstance(error.exception,ls.BrokerRefusal)

    async def test_real_curl_local_http_status_and_no_redirect(self):
        # Loopback-only server; no external provider or real credentials.
        for code in (200,302,403,429,503):
            requests=[]
            async def serve(reader,writer):
                try:
                    header=await reader.readuntil(b'\r\n\r\n')
                    requests.append(header.split(b'\r\n',1)[0])
                    length=next(int(line.split(b':',1)[1]) for line in header.split(b'\r\n')
                                if line.lower().startswith(b'content-length:'))
                    await reader.readexactly(length)
                    # A large refusal body must not block subprocess cleanup.
                    body=b'x'*(3*ls.MAX_FRAME) if code==403 else b'[]\n'
                    writer.write(f'HTTP/1.1 {code} Fixture\r\nContent-Type: application/x-ndjson\r\n'
                                 f'Content-Length: {len(body)}\r\nLocation: /must-not-follow\r\n'
                                 'Connection: close\r\n\r\n'.encode()+body)
                    await writer.drain()
                except ConnectionError:
                    pass
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except ConnectionError:
                        pass
            server=await asyncio.start_server(serve,'127.0.0.1',0)
            async with server:
                endpoint=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/fixture'
                saved=[]
                with patch.object(ls,'ENDPOINT',endpoint):
                    call=ls.collect('fixture','123',T,'a'*64,lambda:(100,0),saved.extend,lambda _:None,{})
                    if code in (403,429):
                        with self.assertRaises(ls.BrokerRefusal) as error:
                            await call
                        self.assertEqual(error.exception.status_code,code)
                    elif code!=200:
                        with self.assertRaises(RuntimeError) as error:
                            await call
                        self.assertNotIsInstance(error.exception,ls.BrokerRefusal)
                    else:
                        await call
                self.assertEqual(requests,[b'POST /fixture HTTP/1.1'])
                self.assertEqual(saved,[])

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
        async def mock_collect(handle,room,start,key,current,save,status,seen,accepted=None):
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


class SignerAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        now=time.time()
        url='https://www.tiktok.com/@fixture/live'
        self.rec={'id':'r','status':'recording','url':url,'viewer_room_id':'123',
                  'media_started_at':now-60,'last_media_at':now,
                  'viewer_samples':[{'room_id':'123','observed_at':now,'seconds':60,'viewers':5}]}
        self.other={**self.rec,'id':'other'}
        for name,value in [('HARDENED',True),('_state_load_failed',False),('_state_export_current',False),
                           ('_signer_block',None),('_signer_states',{}),('_maintenance_state',{'enabled':False,'generation':0}),
                           ('recordings',{'r':self.rec,'other':self.other}),
                           ('channels',{'c':{'recording_id':'r','url':url},'other':{'recording_id':'other','url':url}}),
                           ('settings',{'signer_enabled':True,'engagement_input':True}),
                           ('STATE_FILE',Path(directory.name)/'state.json')]:
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)
        p=patch.object(ls,'read_key',return_value='a'*64);p.start();self.addCleanup(p.stop)

    async def test_refusal_blocks_other_recordings_and_survives_load(self):
        self.assertTrue(main._signer_target(self.other))
        with patch.object(ls,'collect',AsyncMock(side_effect=ls.BrokerRefusal(403))) as collect:
            await main._signer_one(self.rec,'a'*64,{})
            await main._signer_one(self.other,'a'*64,{})
            collect.assert_awaited_once()
        self.assertEqual((await main.signer_status())['blocked'],'broker_refused')
        self.assertEqual(self.rec['status'],'recording')
        main.settings.update(signer_enabled=False,euler_enabled=True)
        self.assertFalse(main._euler_target(self.rec))
        self.assertNotIn('r',[r['recording_id'] for r in (await main.engagement_targets())['targets']])
        main.settings['signer_enabled']=True
        self.assertFalse(main._signer_target(self.other))
        # Refusal metadata survives even independently of recording rows.
        main.recordings.clear()
        self.assertTrue(main._save_state_sync(durable=True))
        main._signer_block=None
        main.settings['signer_enabled']=False
        main._load_state()
        self.assertIs(main.settings['signer_enabled'],True)
        self.assertEqual(main._signer_block,'broker_refused')
        self.assertNotIn(main._SIGNER_BLOCK_KEY,await main.get_settings())

    async def test_refusal_save_failure_still_blocks_in_memory(self):
        with patch.object(ls,'collect',AsyncMock(side_effect=ls.BrokerRefusal(429))),patch.object(main,'_save_state_sync',return_value=False):
            await main._signer_one(self.rec,'a'*64,{})
        self.assertEqual(main._signer_block,'broker_rate_limited')
        self.assertFalse(main._signer_target(self.other))

    async def test_stale_or_refused_room_cannot_start_collector(self):
        self.assertTrue(main._signer_target(self.rec))
        for reasons in ({'access_refused':1},{'room_changed':1}):
            self.rec['viewer_miss_reasons']=reasons
            with patch.object(ls,'collect',AsyncMock()) as collect:
                await main._signer_one(self.rec,'a'*64,{})
                collect.assert_not_awaited()
            self.assertFalse(main._engagement_room_fresh(self.rec))
            self.assertEqual(main._signer_states['r'],'stopped')
        self.rec.pop('viewer_miss_reasons')
        self.rec['viewer_samples']=[{'room_id':'123','observed_at':self.rec['media_started_at']-1}]
        self.assertFalse(main._signer_target(self.rec))

    async def test_configured_key_is_not_opt_in_and_malformed_block_fails_closed(self):
        main.settings['signer_enabled']=False
        self.assertFalse(main._signer_target(self.rec))
        self.assertTrue((await main.signer_status())['configured'])
        data={'channels':{},'recordings':{},'settings':{main._SIGNER_BLOCK_KEY:None}}
        with patch.object(main.state_store,'load',return_value=data):
            main._load_state()
        self.assertEqual(main._signer_block,'broker_blocked_unknown')
        main.settings['signer_enabled']=True
        self.assertFalse(main._signer_target(self.rec))

    async def test_import_preserves_explicit_collection_settings_and_block(self):
        main.settings.update(signer_enabled=False,euler_enabled=False,engagement_input=True)
        main._signer_block='broker_refused'
        with patch.object(main,'_save_state'):
            result=await main.import_config(main.ImportRequest(settings={
                'signer_enabled':True,'euler_enabled':True,'engagement_input':False,
                main._SIGNER_BLOCK_KEY:None}))
        self.assertEqual(result['skipped_settings'],['engagement_input','euler_enabled','signer_enabled'])
        self.assertIs(main.settings['signer_enabled'],False)
        self.assertIs(main.settings['euler_enabled'],False)
        self.assertIs(main.settings['engagement_input'],True)
        self.assertEqual(main._signer_block,'broker_refused')
        self.assertNotIn(main._SIGNER_BLOCK_KEY,(await main.export_config())['settings'])

    async def test_status_does_not_report_receiving_after_eligibility_is_lost(self):
        main._signer_states['r']='receiving'
        self.assertEqual((await main.signer_status())['states']['r'],'receiving')
        self.rec['last_media_at']-=100
        self.assertEqual((await main.signer_status())['states']['r'],'stopped')
        self.rec['viewer_miss_reasons']={'access_refused':1}
        self.assertEqual((await main.recording_viewers('r'))['engagement']['signer_status'],'room_access_refused')
        self.rec['status']='completed'
        self.assertNotIn('r',(await main.signer_status())['states'])
        self.assertEqual((await main.recording_viewers('r'))['engagement']['signer_status'],'not_recording')
