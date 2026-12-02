import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

import tiktok_viewers as tv


ROOM = '7210809319192726273'
URL = 'https://www.tiktok.com/@fixture/live'


def script(name, data):
    return f'<script id="{name}" type="application/json">{json.dumps(data)}</script>'.encode()


def profile(room_id=ROOM, handle='fixture'):
    return script('__UNIVERSAL_DATA_FOR_REHYDRATION__', {
        '__DEFAULT_SCOPE__': {'webapp.user-detail': {'userInfo': {'user': {
            'uniqueId': handle, 'roomId': room_id}}}}})


def room(**fields):
    return {'status_code': 0, 'data': {'status': 2, 'id_str': ROOM, **fields}}


class RoomParsingTests(unittest.TestCase):
    def test_primary_count_zero_and_nested_fallback(self):
        for fields, count, field in [
            ({'user_count': 0, 'view_count': 9999}, 0, 'user_count'),
            ({'user_count': '123', 'liveRoomStats': {'userCount': 45}}, 123, 'user_count'),
            ({'liveRoomStats': {'userCount': '24'}}, 24, 'liveRoomStats.userCount'),
            ({'user_count': False, 'liveRoomStats': {'userCount': 12}}, 12, 'liveRoomStats.userCount'),
        ]:
            with self.subTest(fields=fields):
                out = tv.parse_room_viewers(room(**fields), ROOM)
                self.assertEqual(out['viewer_count'], count)
                self.assertEqual(out['viewer_field'], field)
                self.assertEqual(out['viewer_status'], 'ok')
                self.assertEqual(out['viewer_source'], 'tiktok-room-info')
                self.assertEqual(out['room_id'], ROOM)
                self.assertTrue(out['is_live'])

    def test_missing_or_invalid_count_never_uses_totals_or_guesses(self):
        for value in (None, True, -1, '1.2K', '1,000', 2.0, {}, [], float('inf')):
            with self.subTest(value=value):
                out = tv.parse_room_viewers(room(user_count=value, view_count=987,
                    total_user_count=321, like_count=1234, popularity=12345), ROOM)
                self.assertIsNone(out['viewer_count'])
                self.assertEqual(out['viewer_status'], 'missing')
                self.assertTrue(out['is_live'])

    def test_room_evidence_requires_explicit_matching_live_identity(self):
        result=tv.parse_room_viewers(room(),ROOM)
        self.assertEqual(result['verified_room_observed_at'],result['observed_at'])
        self.assertIsNone(result['viewer_count'])
        for payload in ({'status_code':0,'data':{'status':2}},room(id_str='123'),
                        room(status=4),room(stats={'room_id':'123'})):
            self.assertNotIn('verified_room_observed_at',tv.parse_room_viewers(payload,ROOM))

    def test_wrong_room_error_status_and_ended_room_never_emit_count(self):
        invalid = [None, {}, {'status_code': 1, 'data': room(user_count=80)['data']},
                   room(id_str='99', user_count=80), room(id=99, user_count=80),
                   room(status=True, user_count=80), room(status=2.0, user_count=80),
                   room(status=4.0, user_count=80), room(status=0, user_count=80)]
        for payload in invalid:
            with self.subTest(payload=payload):
                out = tv.parse_room_viewers(payload, ROOM)
                self.assertIsNone(out['viewer_count'])
                self.assertEqual(out['live_check_status'], 'unknown')
        out = tv.parse_room_viewers(room(status=4, user_count=80), ROOM)
        self.assertEqual(out['viewer_status'], 'offline')
        self.assertIsNone(out['viewer_count'])
        self.assertFalse(out['is_live'])

    def test_nested_identity_mismatch_never_attributes_foreign_counts(self):
        result = tv.parse_room_viewers(room(liveRoomStats={'roomId':'123','userCount':99},
                                           stats={'room_id':'123','like_count':88}), ROOM)
        self.assertIsNone(result['viewer_count'])
        self.assertIsNone(result['like_total'])
        self.assertEqual(result['live_check_status'], 'live')
        self.assertEqual(tv.parse_room_viewers(room(room_id='123',user_count=99), ROOM)['live_check_status'], 'unknown')
        self.assertIsNone(tv._room_id(10**5000))

    def test_discover_only_confirmed_handle_in_pinned_paths(self):
        self.assertEqual(tv.room_id_from_page(profile(), 'FIXTURE'), ROOM)
        self.assertIsNone(tv.room_id_from_page(profile(handle='different'), 'fixture'))
        self.assertIsNone(tv.room_id_from_page(profile(room_id='0'), 'fixture'))
        self.assertIsNone(tv.room_id_from_page(b'{"roomId":"123"}', 'fixture'))
        self.assertIsNone(tv.room_id_from_page(script('unrelated', {'roomId': ROOM}), 'fixture'))
        sigi = script('SIGI_STATE', {'UserModule': {'users': {
            'a': {'uniqueId': 'other', 'roomId': '123'},
            'b': {'uniqueId': 'fixture', 'roomId': ROOM}}}})
        self.assertEqual(tv.room_id_from_page(sigi, 'fixture'), ROOM)
        sigi = script('sigi-persisted-data', {'LiveRoom': {'liveRoomUserInfo': {'user': {
            'uniqueId': 'fixture', 'roomId': ROOM}}}})
        self.assertEqual(tv.room_id_from_page(sigi, 'fixture'), ROOM)


class CountProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_room_skips_discovery_and_passes_proxy_and_cookies(self):
        with patch.object(tv, '_get', AsyncMock(return_value=json.dumps(room(user_count=42)).encode())) as get:
            out = await tv.probe_tiktok_viewers(URL, 'http://proxy:3128', '/tmp/snapshot.txt', room_id=ROOM)
        self.assertEqual(out['viewer_count'], 42)
        get.assert_awaited_once_with(tv._ROOM_INFO + '?aid=1988&room_id=' + ROOM,
                                    'http://proxy:3128', '/tmp/snapshot.txt', URL, stage='room_info')

    async def test_discovery_fallback_and_no_guess_for_missing_room(self):
        with patch.object(tv, '_get', AsyncMock(side_effect=[b'<html/>', profile(), json.dumps(room(user_count=2)).encode()])) as get:
            out = await tv.probe_tiktok_viewers(URL)
        self.assertEqual(out['viewer_count'], 2)
        self.assertEqual([c.args[0] for c in get.await_args_list], [URL.removesuffix('/live'), URL,
            tv._ROOM_INFO + '?aid=1988&room_id=' + ROOM])
        with patch.object(tv, '_get', AsyncMock(return_value=b'<html/>')) as get:
            out = await tv.probe_tiktok_viewers(URL)
        self.assertEqual(out['viewer_status'], 'unavailable')
        self.assertIsNone(out['viewer_count'])
        self.assertEqual(get.await_count, 2)

    async def test_bad_urls_and_room_ids_never_fetch(self):
        with patch.object(tv, '_get', AsyncMock()) as get:
            for url, rid in [(URL, '0'), (URL, '1&room_id=2'), ('https://tiktok.com.evil/@fixture/live', ROOM),
                             ('https://www.tiktok.com/@fixture/video/1', ROOM),
                             ('https://www.tiktok.com@evil.test/@fixture/live', ROOM)]:
                out = await tv.probe_tiktok_viewers(url, room_id=rid)
                self.assertEqual(out['viewer_status'], 'error')
            get.assert_not_awaited()

    async def test_timeout_error_malformed_response_and_cancellation(self):
        async def stalled(*args, **kwargs):
            await asyncio.sleep(60)
        with patch.object(tv, '_get', stalled):
            out = await tv.probe_tiktok_viewers(URL, room_id=ROOM, timeout=0.01)
            user_room = await tv.probe_tiktok_user_room(URL, room_id=ROOM, timeout=0.01)
        self.assertEqual(out['viewer_status'], 'timeout')
        self.assertEqual(user_room['viewer_status'], 'timeout')
        self.assertIsNone(out['viewer_count'])
        with patch.object(tv, '_get', AsyncMock(return_value=b'<challenge/>')):
            out = await tv.probe_tiktok_viewers(URL, room_id=ROOM)
        self.assertEqual(out['viewer_status'], 'error')
        with patch.object(tv, '_get', AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await tv.probe_tiktok_viewers(URL, room_id=ROOM)

    async def test_curl_is_config_free_bounded_and_proxy_enforced(self):
        proc = AsyncMock()
        proc.stdout.read.side_effect = [b'{}', b'']
        proc.stderr.read.return_value = b'200 200 0.001000 0.002000 0.003000'
        proc.wait.return_value = 0
        proc.returncode = 0
        with patch.object(tv.asyncio, 'create_subprocess_exec', AsyncMock(return_value=proc)) as start:
            self.assertEqual(await tv._get(tv._ROOM_INFO, 'http://proxy:3128', '/tmp/scoped.txt', URL, stage='room_info'), b'{}')
        args = start.await_args.args
        self.assertEqual(args[:2], ('curl', '-q'))
        self.assertNotIn('--location', args)
        self.assertEqual(args[args.index('--proto') + 1], '=https')
        self.assertEqual(args[args.index('--noproxy') + 1], '')
        self.assertEqual(args[args.index('--cookie') + 1], '/tmp/scoped.txt')
        self.assertEqual(args[-2:], ('--', tv._ROOM_INFO))

    async def test_transport_timeout_kills_and_drains_child(self):
        proc = AsyncMock()
        proc.kill = unittest.mock.Mock()
        proc.returncode = None
        proc.stdout.read.side_effect = asyncio.CancelledError
        with patch.object(tv.asyncio, 'create_subprocess_exec', AsyncMock(return_value=proc)):
            with self.assertRaises(asyncio.CancelledError):
                await tv._get(tv._ROOM_INFO, '', '', URL, stage='room_info')
        proc.kill.assert_called_once()
        proc.communicate.assert_awaited_once()

    async def test_access_refusal_ends_discovery_without_alternate_request(self):
        with patch.object(tv, '_get', AsyncMock(side_effect=tv._AccessRefused)) as get:
            result = await tv.probe_tiktok_viewers(URL)
            self.assertEqual(result['viewer_status'], 'access_refused')
            self.assertEqual(result['live_check_status'], 'unknown')
            self.assertIsNone(result['viewer_count'])
            get.assert_awaited_once()
            get.reset_mock()
            result = await tv.probe_tiktok_user_room(URL, room_id=ROOM)
            self.assertEqual(result['viewer_status'], 'access_refused')
            self.assertEqual(result['room_id'], ROOM)
            get.assert_awaited_once()

    async def test_curl_http_and_connect_refusals_are_distinguished(self):
        for code, status in ((22,b'403 200'),(22,b'429 000'),(56,b'000 407'),(22,b'404 200'),
                             (28,b'403 200'),(0,b'403 200'),(0,b'302 200')):
            proc = AsyncMock()
            proc.stdout.read.return_value = b''
            proc.stderr.read.return_value = status
            proc.wait.return_value = code
            proc.returncode = code
            with patch.object(tv.asyncio, 'create_subprocess_exec', AsyncMock(return_value=proc)):
                if status.startswith((b'302', b'404')):
                    with self.assertRaises(tv._Unavailable) as exc:
                        await tv._get(tv._ROOM_INFO, 'http://proxy:3128', '', URL, stage='room_info')
                    self.assertNotIsInstance(exc.exception,tv._AccessRefused)
                else:
                    with self.assertRaises(tv._AccessRefused) as exc:
                        await tv._get(tv._ROOM_INFO, 'http://proxy:3128', '', URL, stage='room_info')
                    origin,expected={b'403 200':('upstream_http',403),b'429 000':('upstream_http',429),b'000 407':('proxy_connect',407)}[status]
                    self.assertEqual(exc.exception.diagnostic('room_info'),{'origin':origin,'stage':'room_info','status':expected})

    async def test_diagnostics_correlate_request_stages_without_private_data(self):
        def process(body):
            proc = AsyncMock(returncode=0)
            proc.stdout.read.side_effect = [body, b'']
            proc.stderr.read.return_value = b'200 200 0.001000 0.002000 0.003000'
            proc.wait.return_value = 0
            return proc

        responses = [process(profile()), process(json.dumps(room(user_count=42)).encode())]
        with (patch.dict(os.environ, {'STREAMREC_VIEWER_DIAGNOSTICS': '1'}),
              patch.object(tv.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=responses)),
              self.assertLogs('streamrec.tiktok_viewers', 'INFO') as captured,
              tv.viewer_probe_diagnostics(True)):
            result = await tv.probe_tiktok_viewers(URL, 'http://private-proxy:3128', '/tmp/private-cookie.txt')
            tv.note_viewer_observation(result)
        logs = [json.loads(record.getMessage().removeprefix('TikTok viewer ')) for record in captured.records]
        self.assertEqual([event['event'] for event in logs], ['request', 'request', 'observation'])
        self.assertEqual([event['stage'] for event in logs[:2]], ['profile', 'room_info'])
        self.assertEqual(len({event['trace'] for event in logs}), 1)
        self.assertEqual(logs[1]['http_status'], 200)
        self.assertEqual(logs[1]['proxy_connect_status'], 200)
        self.assertEqual(logs[1]['tls_ms'], 2)
        self.assertTrue(logs[2]['room_verified'])
        self.assertTrue(logs[2]['viewer_observed'])
        for private in (URL, ROOM, 'private-proxy', 'private-cookie', 'user_count'):
            self.assertNotIn(private, ' '.join(captured.output))

    async def test_refusal_phase_is_bounded_and_stops_requests(self):
        refusal=tv._AccessRefused('proxy_connect',403)
        for replies,stage,attempts in [
            ([refusal],'profile',1),
            ([b'<html/>',refusal],'live_page',2),
            ([profile(),refusal],'room_info',2),
        ]:
            with patch.object(tv,'_get',AsyncMock(side_effect=replies)) as get:
                result=await tv.probe_tiktok_viewers(URL)
                self.assertEqual(result['viewer_refusal'],{'origin':'proxy_connect','stage':stage,'status':403})
                self.assertEqual(get.await_count,attempts)
        with patch.object(tv,'_get',AsyncMock(side_effect=refusal)) as get:
            result=await tv.probe_tiktok_user_room(URL,room_id=ROOM)
            self.assertEqual(result['viewer_refusal']['stage'],'user_room')
            get.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()

class UserRoomFallbackTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, count=42, handle='fixture', room_id=ROOM):
        return {'statusCode':0,'data':{'user':{'uniqueId':handle,'roomId':room_id},
                'liveRoom':{'status':2,'streamId':'999','liveRoomStats':{'userCount':count,'enterCount':9999}}}}

    def test_only_matching_room_owner_and_concurrent_count(self):
        for count in (42,0):
            out=tv.parse_user_room(self.fixture(count), 'FIXTURE', ROOM)
            self.assertEqual(out['viewer_count'],count)
            self.assertEqual(out['room_id'],ROOM)
            self.assertEqual(out['viewer_source'],'tiktok-user-room')
            self.assertIsNone(out['like_total'])
        for data in (self.fixture(None),self.fixture(handle='other'),self.fixture(room_id='123'),self.fixture(True)):
            self.assertIsNone(tv.parse_user_room(data,'fixture',ROOM)['viewer_count'])

    def test_countless_user_room_still_confirms_identity(self):
        result=tv.parse_user_room(self.fixture(None),'fixture',ROOM)
        self.assertEqual(result['verified_room_observed_at'],result['observed_at'])
        self.assertIsNone(result['viewer_count'])
        for data in (self.fixture(None,handle='other'),self.fixture(None,room_id='123')):
            self.assertNotIn('verified_room_observed_at',tv.parse_user_room(data,'fixture',ROOM))
        data=self.fixture(None)
        data['data']['liveRoom']['liveRoomStats']['roomId']='123'
        self.assertNotIn('verified_room_observed_at',tv.parse_user_room(data,'fixture',ROOM))

    async def test_probe_fetches_fixed_endpoint(self):
        with patch.object(tv,'_get',AsyncMock(return_value=json.dumps(self.fixture()).encode())) as get:
            out=await tv.probe_tiktok_user_room(URL,room_id=ROOM)
        self.assertEqual(out['viewer_count'],42)
        self.assertTrue(get.await_args.args[0].startswith(tv._USER_ROOM+'?'))

    def test_nested_room_identity_conflicts_are_rejected(self):
        data=self.fixture()
        data['data']['liveRoom']['liveRoomStats']['roomId']='123'
        self.assertIsNone(tv.parse_user_room(data,'fixture',ROOM)['viewer_count'])
        data=self.fixture()
        data['data']['liveRoom']['room_id']='123'
        self.assertEqual(tv.parse_user_room(data,'fixture',ROOM)['live_check_status'],'unknown')
