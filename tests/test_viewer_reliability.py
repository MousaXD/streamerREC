"""Regressions for recording viewer freshness, attribution and scheduling."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main
from tiktok_viewers import parse_room_viewers

URL = 'https://www.tiktok.com/@fixture/live'


class ViewerReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ch = {'url': URL, 'recording_id': 'r', 'viewer_count': 99,
                   'viewer_checked_at': time.time() - 10, 'created_at': time.time() - 100}
        self.rec = {'status': 'recording', 'url': URL, 'media_started_at': time.time() - 60,
                    'last_media_at': time.time(), 'viewer_samples': []}
        for name, value in [('channels', {'c': self.ch}), ('recordings', {'r': self.rec}),
                            ('_viewer_slots', asyncio.Semaphore(2)), ('HARDENED', False)]:
            p = patch.object(main, name, value); p.start(); self.addCleanup(p.stop)
        p = patch.object(main, '_save_state'); self.save = p.start(); self.addCleanup(p.stop)

    def observation(self, count, **kw):
        return {'is_live': True, 'viewer_count': count, 'observed_at': time.time(),
                'room_id': '123', 'viewer_source': 'tiktok-room-info', **kw}

    async def test_missing_and_exception_are_diagnostics_not_zero(self):
        with patch.object(main, 'probe_live', AsyncMock(side_effect=[self.observation(None), OSError()])):
            await main._sample_recording_viewers('c', 'r')
            await main._sample_recording_viewers('c', 'r')
        self.assertEqual(self.rec['viewer_samples'], [])
        self.assertIsNone(self.ch['viewer_count'])
        self.assertEqual(self.rec['viewer_attempts'], 2)
        self.assertEqual(self.rec['viewer_misses'], 2)
        self.assertEqual(self.rec['viewer_miss_reasons'], {'count_unavailable': 1, 'provider_error': 1})

    async def test_zero_source_and_room_are_preserved(self):
        with patch.object(main, 'probe_live', AsyncMock(return_value=self.observation(0))):
            await main._sample_recording_viewers('c', 'r')
        self.assertEqual(self.rec['viewer_samples'][0]['viewers'], 0)
        self.assertEqual(self.rec['viewer_samples'][0]['source'], 'tiktok-room-info')
        self.assertEqual(self.rec['viewer_room_id'], '123')
        self.assertTrue(self.ch['is_live'])
        self.assertEqual(self.ch['viewer_count'], 0)

    async def test_confirmed_offline_revokes_prior_room_evidence_without_stopping_media(self):
        stamp=time.time()
        self.rec.update(viewer_room_id='123',_verified_room_observation=('123',stamp),
                        viewer_samples=[{'room_id':'123','viewers':5,'seconds':10,'observed_at':stamp}])
        self.assertTrue(main._engagement_room_fresh(self.rec))
        response=self.observation(None,live_check_status='offline')
        response.update(is_live=False)
        with patch.object(main,'probe_live',AsyncMock(return_value=response)) as probe:
            await main._sample_recording_viewers('c','r')
            await main._sample_recording_viewers('c','r')
        probe.assert_awaited_once()
        self.assertEqual(self.rec['status'],'recording')
        self.assertEqual(self.rec['viewer_miss_reasons'],{'offline':1})
        self.assertFalse(main._engagement_room_fresh(self.rec))
        self.assertEqual(main._signer_recording_status(self.rec),'room_offline')

    async def test_access_refusal_is_recorded_as_a_miss(self):
        self.rec['viewer_room_id']='123'
        response=self.observation(None,viewer_status='access_refused')
        response.update(is_live=False,room_id='')
        async def refuse(*args,**kwargs):
            self.rec['last_media_at']=time.time()-1000
            return response
        with patch.object(main,'probe_live',AsyncMock(side_effect=refuse)) as probe:
            await main._sample_recording_viewers('c','r')
            self.rec['last_media_at']=time.time()
            await main._sample_recording_viewers('c','r')
        probe.assert_awaited_once()
        self.assertEqual(self.rec['viewer_miss_reasons'],{'access_refused':1})
        self.assertEqual((self.rec['viewer_attempts'],self.rec['viewer_misses']),(1,1))
        self.assertEqual(self.rec['viewer_samples'],[])

    async def test_monitor_skips_refused_recording_but_schedules_new_one(self):
        self.rec['viewer_miss_reasons']={'access_refused':1}
        ticks=0
        async def tick(_):
            nonlocal ticks
            ticks+=1
            if ticks==1:
                sample.assert_not_called()
                self.ch['recording_id']='next'
                main.recordings['next']={'status':'recording','url':URL,'media_started_at':time.time()-1}
            else:
                raise asyncio.CancelledError
        with patch.object(main,'_sample_recording_viewers',AsyncMock()) as sample,patch.object(main.asyncio,'sleep',side_effect=tick):
            with self.assertRaises(asyncio.CancelledError):
                await main._viewer_monitor()
        sample.assert_called_once_with('c','next')

    async def test_mismatched_room_and_stopped_capture(self):
        self.rec['viewer_room_id'] = '456'
        with patch.object(main, 'probe_live', AsyncMock(return_value=self.observation(10))) as probe:
            await main._sample_recording_viewers('c', 'r')
            self.rec['stopping'] = True
            await main._sample_recording_viewers('c', 'r')
        self.assertEqual(probe.await_count, 1)
        self.assertEqual(self.rec['viewer_samples'], [])
        self.assertEqual(self.rec['viewer_miss_reasons'], {'room_changed': 1})

    async def test_stall_does_not_poll_or_attribute_count(self):
        self.rec['last_media_at'] = time.time() - 90
        with patch.object(main, 'probe_live', AsyncMock()) as probe:
            await main._sample_recording_viewers('c', 'r')
        probe.assert_not_awaited()
        self.assertEqual(self.rec['viewer_miss_reasons'], {'media_stalled': 1})
        self.assertIsNone(self.ch['viewer_count'])

    async def test_queue_deadline(self):
        with patch.object(main, '_viewer_slots', asyncio.Semaphore(0)), patch.object(main, '_VIEWER_QUEUE_TIMEOUT', .01), patch.object(main, 'probe_live', AsyncMock()) as probe:
            await main._sample_recording_viewers('c', 'r')
        probe.assert_not_awaited()
        self.assertEqual(self.rec['viewer_miss_reasons'], {'queue_busy': 1})

    async def test_slow_recording_does_not_block_other_channel(self):
        slow = asyncio.Event(); fast_twice = asyncio.Event(); counts = {'slow': 0, 'fast': 0}
        now = time.time()
        channels = {k: {'url': f'https://www.tiktok.com/@{k}/live', 'recording_id': k} for k in counts}
        records = {k: {'status': 'recording', 'url': channels[k]['url'], 'media_started_at': now-1,
                       'last_media_at': now, 'viewer_samples': [], 'viewer_target_interval_seconds': .02} for k in counts}
        async def probe(url, **kw):
            key = 'slow' if '@slow/' in url else 'fast'; counts[key] += 1
            if key == 'slow': await slow.wait()
            if counts['fast'] >= 2: fast_twice.set()
            return self.observation(12)
        with patch.object(main, 'channels', channels), patch.object(main, 'recordings', records), patch.object(main, 'SAMPLE_INTERVAL', .02), patch.object(main, 'probe_live', side_effect=probe):
            task = asyncio.create_task(main._viewer_monitor())
            try:
                await asyncio.wait_for(fast_twice.wait(), 1)
                self.assertEqual(counts['slow'], 1)
            finally:
                task.cancel(); await asyncio.gather(task, return_exceptions=True)

    async def test_finalizing_does_not_offer_unfinished_media(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'fixture.mp4'; file.write_bytes(b'fixture')
            self.rec.update(status='completed', filepath=str(file), duration_seconds=42, viewer_attempts=3, viewer_misses=2)
            result = await main.recording_viewers('r')
            self.assertEqual(result['status'], 'finalizing'); self.assertFalse(result['playable'])
            self.ch['recording_id'] = None
            result = await main.recording_viewers('r')
            self.assertTrue(result['playable']); self.assertEqual(result['media_duration_seconds'], 42)
            self.assertEqual(result['viewer_misses'], 2)

    async def test_direct_count_avoids_extractor_process(self):
        with patch.object(main, 'probe_tiktok_viewers', AsyncMock(return_value=self.observation(25))) as direct, patch.object(main.asyncio, 'create_subprocess_exec', AsyncMock()) as spawn:
            result = await main.probe_live(URL, viewer_only=True, allow_fallback=False, room_id='123')
        self.assertEqual(result['viewer_count'], 25)
        direct.assert_awaited_once(); spawn.assert_not_awaited()

    async def test_direct_refusal_stops_viewer_probe(self):
        refusal=self.observation(None,viewer_status='access_refused')
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=refusal)),patch.object(main,'probe_tiktok_user_room',AsyncMock()) as alternate,patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn,patch.object(main,'_probe_tiktok_streamlink',AsyncMock()) as fallback:
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=True,room_id='123')
        self.assertEqual(result,refusal)
        alternate.assert_not_awaited();spawn.assert_not_awaited();fallback.assert_not_awaited()

    async def test_alternate_refusal_stops_viewer_probe(self):
        refusal=self.observation(None,viewer_status='access_refused')
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=self.observation(None))),patch.object(main,'probe_tiktok_user_room',AsyncMock(return_value=refusal)) as alternate,patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn,patch.object(main,'_probe_tiktok_streamlink',AsyncMock()) as fallback:
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=True,room_id='123')
        self.assertEqual(result,refusal)
        alternate.assert_awaited_once();spawn.assert_not_awaited();fallback.assert_not_awaited()

    async def test_stale_count_expires_from_api(self):
        self.ch.update(id='c', is_live=True, viewer_checked_at=time.time()-61)
        result = (await main.list_channels())[0]
        self.assertIsNone(result['viewer_count']); self.assertGreaterEqual(result['viewer_age_seconds'], 60)

    async def test_user_room_fallback_preserves_verified_like_sample(self):
        direct=self.observation(None,like_total=75,like_field='like_count',like_observed_at=1)
        alternate={**self.observation(42),'viewer_source':'tiktok-user-room'}
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=direct)), patch.object(main,'probe_tiktok_user_room',AsyncMock(return_value=alternate)), patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=False,room_id='123')
        self.assertEqual(result['viewer_count'],42)
        self.assertEqual(result['like_total'],75)
        spawn.assert_not_awaited()


    async def test_alternate_room_change_stops_old_room_probe(self):
        changed=self.observation(None,viewer_status='room_changed')
        changed.update(is_live=False,room_id='456')
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=self.observation(None))),patch.object(main,'probe_tiktok_user_room',AsyncMock(return_value=changed)),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=False,room_id='123')
        self.assertEqual(result,changed)
        spawn.assert_not_awaited()

    async def test_explicit_room_change_latches_without_stored_room(self):
        changed=self.observation(None,viewer_status='room_changed')
        changed.update(is_live=False,room_id='456')
        with patch.object(main,'probe_live',AsyncMock(return_value=changed)):
            await main._sample_recording_viewers('c','r')
        self.assertEqual(self.rec['viewer_miss_reasons'],{'room_changed':1})
        self.assertNotIn('viewer_room_id',self.rec)
        self.assertEqual(self.rec['viewer_samples'],[])
        stamp=time.time()
        self.rec.update(viewer_room_id='456',_verified_room_observation=('456',stamp))
        self.assertFalse(main._engagement_room_fresh(self.rec))

    async def test_unverified_direct_room_keeps_verified_alternate_count(self):
        direct = self.observation(None)
        alternate = self.observation(42, verified_room_observed_at=time.time())
        with (patch.object(main, 'probe_tiktok_viewers', AsyncMock(return_value=direct)),
              patch.object(main, 'probe_tiktok_user_room', AsyncMock(return_value=alternate)) as fallback,
              patch.object(main.asyncio, 'create_subprocess_exec', AsyncMock()) as spawn):
            result = await main.probe_live(URL, viewer_only=True, allow_fallback=False, room_id='123')
        self.assertEqual(result, alternate)
        fallback.assert_awaited_once()
        spawn.assert_not_awaited()

    async def test_verified_alternate_room_survives_extractor_failure(self):
        unknown=self.observation(None)
        unknown.update(is_live=False,room_id='')
        alternate=self.observation(None)
        alternate['viewer_source']='tiktok-user-room'
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=unknown)),patch.object(main,'probe_tiktok_user_room',AsyncMock(return_value=alternate)),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(side_effect=OSError)):
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=False,room_id='123')
        self.assertEqual(result,alternate)

    async def test_verified_live_room_does_not_fabricate_counts(self):
        direct = parse_room_viewers({'status_code': 0, 'data': {
            'id_str': '123', 'status': 2, 'like_count': 75}}, '123')
        stamp = direct['verified_room_observed_at']
        with (patch.object(main, 'probe_tiktok_viewers', AsyncMock(return_value=direct)),
              patch.object(main, 'probe_tiktok_user_room', AsyncMock()) as fallback,
              patch.object(main.asyncio, 'create_subprocess_exec', AsyncMock()) as spawn):
            await main._sample_recording_viewers('c','r')
        fallback.assert_not_awaited()
        spawn.assert_not_awaited()
        self.assertEqual(self.rec['viewer_samples'],[])
        self.assertIsNone(self.ch['viewer_count'])
        self.assertEqual(self.rec['viewer_miss_reasons'],{'count_unavailable':1})
        self.assertEqual(self.rec['viewer_room_id'],'123')
        self.assertEqual(self.rec['_verified_room_observation'], ('123', stamp))
        self.assertEqual(self.rec['like_samples'][0]['total'], 75)
        self.assertTrue(main._engagement_room_fresh(self.rec))
        self.assertNotIn('_verified_room_observation',main._public_recording(self.rec))
        for reason in ('access_refused','room_changed'):
            self.rec['viewer_miss_reasons']={reason:1}
            self.assertFalse(main._engagement_room_fresh(self.rec))
        self.rec['viewer_miss_reasons']={}
        self.rec['like_samples'] = []  # Isolate the room timestamp from independent like evidence.
        for evidence in (('123',stamp-120),('456',stamp),('123',stamp+120),['123',stamp]):
            self.rec['_verified_room_observation']=evidence
            self.assertFalse(main._engagement_room_fresh(self.rec))

    async def test_alternate_offline_does_not_carry_live_likes(self):
        direct=self.observation(None,like_total=75,like_field='like_count',like_observed_at=1)
        alternate=self.observation(None,live_check_status='offline')
        alternate['is_live']=False
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=direct)),patch.object(main,'probe_tiktok_user_room',AsyncMock(return_value=alternate)):
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=False,room_id='123')
        self.assertFalse(result['is_live'])
        self.assertIsNone(result.get('like_total'))

    async def test_extractor_refusal_terminates_even_after_verified_alternate_room(self):
        direct = self.observation(None)
        alternate = self.observation(None, verified_room_observed_at=time.time())
        proc=AsyncMock();proc.returncode=1
        proc.communicate.return_value=(b'',b'ERROR: HTTP Error 429 token=PRIVATE_FIXTURE')
        with patch.object(main,'probe_tiktok_viewers',AsyncMock(return_value=direct)),patch.object(main,'probe_tiktok_user_room',AsyncMock(return_value=alternate)),patch.object(main.asyncio,'create_subprocess_exec',AsyncMock(return_value=proc)),patch.object(main,'_probe_tiktok_streamlink',AsyncMock()) as fallback:
            result=await main.probe_live(URL,viewer_only=True,allow_fallback=True,room_id='123')
        self.assertEqual(result['viewer_status'],'access_refused')
        self.assertEqual(result['viewer_refusal'],{'origin':'unknown','stage':'extractor','status':429})
        self.assertNotIn('PRIVATE_FIXTURE',str(result))
        fallback.assert_not_awaited()

    async def test_refusal_diagnostics_preserved_without_resuming_collection(self):
        detail={'origin':'proxy_connect','stage':'profile','status':403}
        response=self.observation(None,viewer_status='access_refused',viewer_refusal=detail)
        with patch.object(main,'probe_live',AsyncMock(return_value=response)) as probe:
            await main._sample_recording_viewers('c','r')
            await main._sample_recording_viewers('c','r')
        probe.assert_awaited_once()
        self.assertEqual((await main.recording_viewers('r'))['viewer_refusal'],detail)
        self.assertEqual((await main.list_channels())[0]['viewer_refusal'],detail)
        self.assertEqual(main._backup_metadata(self.rec)['viewer_refusal'],detail)
        self.assertFalse(main._engagement_room_fresh(self.rec))
        self.rec['viewer_refusal']={**detail,'url':'PRIVATE_FIXTURE'}
        self.assertIsNone(main._public_recording(self.rec)['viewer_refusal'])
        self.assertNotIn('viewer_refusal',main._backup_metadata(self.rec))
