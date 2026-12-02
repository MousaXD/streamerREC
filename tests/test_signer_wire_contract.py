"""Consume actual Rust-generated synthetic frames, never a running provider broker."""
import asyncio
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import local_signer_events as signer


T = 1_800_000_000
FIXTURE_ROOT = os.environ.get('SIGNER_CONTRACT_FIXTURES')


@unittest.skipUnless(FIXTURE_ROOT, 'Requires Rust-generated synthetic contract fixture')
class SignerWireContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw = (Path(FIXTURE_ROOT) / 'engagement.ndjson').read_bytes()
        self.assertLess(len(self.raw), 4096)
        self.assertTrue(self.raw.endswith(b'\n'))
        self.frames = self.raw.splitlines(keepends=True)
        self.assertEqual(len(self.frames), 3)
        self.assertEqual([json.loads(frame) for frame in self.frames], [
            [{'room_id': '123', 'msg_id': '456', 'timestamp': T,
              'metric': 'comments', 'count': 1, 'group_id': None}],
            [{'room_id': '123', 'msg_id': '457', 'timestamp': T,
              'metric': 'gifts', 'count': 7, 'group_id': '789'}],
            [],
        ])

    async def test_rust_frames_preserve_measured_counts_and_unknown_metrics(self):
        acc = signer.SignerAccumulator('123', T - 32, T - 3)
        self.assertTrue(acc.frame(self.frames[0], T + 1))
        self.assertTrue(acc.frame(self.frames[1], T + 1))
        self.assertTrue(acc.frame(self.frames[1], T + 1))  # duplicate delivery
        self.assertFalse(acc.frame(self.frames[2], T + 1))
        self.assertEqual(acc.drain(74, 0), [])
        self.assertEqual(acc.drain(75, 0), [
            {'start': 30, 'end': 45, 'room_id': '123', 'comments': 1, 'gifts': 7,
             'likes': None, 'shares': None, 'follows': None},
        ])

    async def test_rust_v2_preserves_details_alongside_deduplicated_counts(self):
        raw = (Path(FIXTURE_ROOT) / 'engagement-v2.ndjson').read_bytes()
        self.assertLess(len(raw), 4096)
        self.assertTrue(raw.endswith(b'\n'))
        acc = signer.SignerAccumulator('123', T - 32, T - 3, details=True, journal=True)
        acc.frame(raw, T + 1)
        acc.frame(raw, T + 1)
        saved = []
        save = lambda windows, details: saved.append((windows, details))
        self.assertEqual(acc.drain(74, 0, save_details=save), [])
        self.assertEqual(saved, [])
        acc.drain(75, 0, save_details=save)
        self.assertEqual(len(saved), 1)
        windows, details = saved[0]
        self.assertEqual(windows, [
            {'start': 30, 'end': 45, 'room_id': '123', 'comments': 1, 'gifts': 8,
             'likes': 7, 'shares': None, 'follows': None},
        ])
        self.assertCountEqual(
            [{key: value for key, value in detail.items() if key != 'journal_event'} for detail in details],
            [{'seconds': 32, 'text': 'fixture comment'}, {'seconds': 32, 'total': 12345},
             {'seconds': 32}, {'seconds': 32}, {'seconds': 32, 'room_user_total': 0}],
        )
        events = [detail['journal_event'] for detail in details]
        self.assertEqual(len({event['event_key'] for event in events}), 5)
        self.assertCountEqual([(event['metric'], event['count']) for event in events],
                              [('comments', 1), ('likes', 7), ('gifts', 1), ('gifts', 7), ('room_user_total', 0)])

    async def test_authenticated_curl_consumes_actual_rust_serialization(self):
        requests = []
        saved = []
        statuses = []
        key = 'a' * 64  # synthetic local credential only

        async def serve(reader, writer):
            try:
                header = await reader.readuntil(b'\r\n\r\n')
                lines = header.split(b'\r\n')
                headers = dict((line.split(b':', 1)[0].lower(), line.split(b':', 1)[1].strip())
                               for line in lines[1:] if b':' in line)
                length = int(headers[b'content-length'])
                body = json.loads(await reader.readexactly(length))
                requests.append((lines[0], headers.get(b'authorization') == ('Bearer ' + key).encode(), body))
                authorized = requests[-1][1]
                payload = self.raw if authorized else b''
                status = '200 OK' if authorized else '401 Unauthorized'
                writer.write(f'HTTP/1.1 {status}\r\nContent-Type: application/x-ndjson\r\n'
                             f'Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n'.encode() + payload)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        async with server:
            endpoint = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/engagement'
            with patch.object(signer, 'ENDPOINT', endpoint), patch.object(signer.time, 'time', return_value=T + 1):
                await asyncio.wait_for(signer.collect('fixture', '123', T - 32, key,
                    lambda: (75, 0), saved.extend, statuses.append, {}), timeout=10)
        self.assertEqual(requests, [(b'POST /v1/engagement HTTP/1.1', True,
                                     {'uniqueId': 'fixture', 'roomId': '123'})])
        # An empty last frame/EOF never makes a pending interval measured.
        self.assertEqual(saved, [])
        self.assertIn('receiving', statuses)
