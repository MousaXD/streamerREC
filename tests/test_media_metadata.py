"""Offline media metadata contract tests using only synthetic files."""
import asyncio
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import media_metadata as mm
from media_metadata import probe_media, validate_media_metadata
from recovery import recover_record


class MediaMetadataValidationTests(unittest.TestCase):
    def test_complete_and_partial_metadata(self):
        metadata = {
            'duration_seconds': 1.5, 'width': 64, 'height': 48,
            'video_codec': 'h264', 'audio_codec': 'aac', 'fps': 5,
            'bitrate_bps': 24000, 'container': 'mov,mp4,m4a,3gp,3g2,mj2',
        }
        self.assertEqual(validate_media_metadata(metadata), metadata)
        self.assertEqual(validate_media_metadata({'audio_codec': 'opus'}), {'audio_codec': 'opus'})
        self.assertEqual(validate_media_metadata({'duration_seconds': 2}), {'duration_seconds': 2})

    def test_rejects_unsafe_or_noncanonical_metadata(self):
        invalid = [
            None, [], 'metadata', {'unknown': 1},
            {'duration_seconds': True}, {'duration_seconds': '1'},
            {'duration_seconds': 0}, {'duration_seconds': math.inf},
            {'duration_seconds': math.nan}, {'duration_seconds': 10**1000},
            {'width': 64}, {'height': 48},
            {'width': True, 'height': 48}, {'width': 64.0, 'height': 48},
            {'width': 64, 'height': -1},
            {'fps': 0}, {'fps': '5'}, {'fps': False}, {'fps': math.nan},
            {'bitrate_bps': -1}, {'bitrate_bps': True}, {'bitrate_bps': 100.5},
            {'video_codec': 'H264'}, {'video_codec': 'h264\n'},
            {'audio_codec': 'aac/../../secret'}, {'audio_codec': 'áac'},
            {'container': 'mov,,mp4'}, {'container': 'mov, mp4'},
            {'container': 'http://example.invalid'},
            {'width': 32769, 'height': 48}, {'fps': 1001},
            {'bitrate_bps': 10**12+1}, {'video_codec': 'a'*49},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_media_metadata(value)

    def test_recovery_preserves_metadata_and_rejects_invalid_nested_fields(self):
        metadata = {'duration_seconds': 2, 'fps': 5, 'video_codec': 'h264', 'width': 64, 'height': 48}
        record = {'id': 'fixture', 'status': 'completed', 'created_at': 1,
                  'filename': 'fixture.mp4', 'bytes': 123, 'duration_seconds': 2,
                  'media_metadata': metadata}
        receipt = {'bytes': 123, 'verified_at': 2, 'media': 'fixture.mp4'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            recovered = recover_record({'recording': record, 'ref': receipt}, root)
            self.assertEqual(recovered['media_metadata'], metadata)
            self.assertEqual(json.dumps(recovered['media_metadata'], sort_keys=True),
                             json.dumps(metadata, sort_keys=True))
            for invalid in ({'width': 64}, {'audio_codec': 'https://example.invalid'}):
                with self.assertRaises(ValueError):
                    recover_record({'recording': {**record, 'media_metadata': invalid}, 'ref': receipt}, root)


class MediaMetadataProbeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    async def generate(self, filename, *args):
        path = self.root / filename
        process = await asyncio.create_subprocess_exec(
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            *args, '-threads', '1', str(path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            self.assertEqual(await asyncio.wait_for(process.wait(), 15), 0)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return path

    async def test_synthetic_video_and_audio_probe(self):
        path = await self.generate(
            'fixture.mp4', '-f', 'lavfi', '-i', 'color=c=black:s=64x48:r=5',
            '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono',
            '-t', '2', '-c:v', 'libx264', '-c:a', 'aac',
        )
        metadata = await probe_media(path)
        self.assertIsNotNone(metadata)
        self.assertEqual(metadata, validate_media_metadata(metadata))
        self.assertAlmostEqual(metadata['duration_seconds'], 2, places=1)
        self.assertEqual((metadata['width'], metadata['height']), (64, 48))
        self.assertEqual(metadata['video_codec'], 'h264')
        self.assertEqual(metadata['audio_codec'], 'aac')
        self.assertAlmostEqual(metadata['fps'], 5)
        self.assertGreater(metadata['bitrate_bps'], 0)

    async def test_synthetic_audio_only_has_no_guessed_video_fields(self):
        path = await self.generate(
            'fixture.wav', '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono',
            '-t', '1', '-c:a', 'pcm_s16le',
        )
        metadata = await probe_media(path)
        self.assertIsNotNone(metadata)
        self.assertEqual(metadata['audio_codec'], 'pcm_s16le')
        self.assertAlmostEqual(metadata['duration_seconds'], 1, places=1)
        self.assertTrue({'video_codec', 'width', 'height', 'fps'}.isdisjoint(metadata))

    async def test_corrupt_media_is_unavailable(self):
        path = self.root / 'corrupt.mp4'
        path.write_bytes(b'not a media file')
        self.assertIsNone(await probe_media(path))

    async def test_playlist_demuxer_is_not_allowed(self):
        # A synthetic playlist is rejected even when its segment is local.
        path = self.root / 'fixture.m3u8'
        path.write_text('#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nsegment.ts\n#EXT-X-ENDLIST\n')
        self.assertIsNone(await probe_media(path))

    async def test_nonlocal_and_nonregular_inputs_do_not_spawn_probe(self):
        target = self.root / 'missing.mp4'
        link = self.root / 'link.mp4'
        link.symlink_to(self.fixture_path())
        with patch('media_metadata.asyncio.create_subprocess_exec', new_callable=AsyncMock) as spawn:
            self.assertIsNone(await probe_media(target))
            self.assertIsNone(await probe_media(self.root))
            self.assertIsNone(await probe_media(Path('https://example.invalid/stream.mp4')))
            self.assertIsNone(await probe_media(link))
            spawn.assert_not_awaited()

    def mock_process(self, chunks, *, exit_code=0):
        proc = Mock(returncode=None)
        proc.stdout.read = AsyncMock(side_effect=chunks)
        async def wait():
            proc.returncode = exit_code
            return exit_code
        proc.wait = AsyncMock(side_effect=wait)
        proc.communicate = AsyncMock(side_effect=wait)
        return proc

    def fixture_path(self):
        path = self.root / 'fixture.mp4'
        path.write_bytes(b'synthetic fixture')
        return path

    async def test_probe_arguments_and_partial_adversarial_output(self):
        path = self.fixture_path()
        payload = {
            'format': {'duration': 'N/A', 'bit_rate': '0', 'format_name': 'mov,mp4'},
            'streams': [
                {'codec_type': 'video', 'codec_name': 'mjpeg', 'width': 99, 'height': 99,
                 'disposition': {'attached_pic': 1}},
                {'codec_type': 'video', 'codec_name': 'h264', 'width': 64,
                 'height': -1, 'avg_frame_rate': '0/0', 'r_frame_rate': '30/1'},
                {'codec_type': 'audio', 'codec_name': 'aac', 'tags': {'title': 'untrusted text'}},
            ],
        }
        proc = self.mock_process([json.dumps(payload).encode(), b''])
        with patch.object(mm.asyncio, 'create_subprocess_exec', new=AsyncMock(return_value=proc)) as spawn:
            self.assertEqual(await probe_media(path), {'container': 'mov,mp4', 'video_codec': 'h264', 'audio_codec': 'aac'})
        args = spawn.call_args.args
        self.assertEqual(args[args.index('-protocol_whitelist')+1], 'file')
        self.assertNotIn('hls', args[args.index('-format_whitelist')+1].split(','))
        input_arg = args[args.index('-i')+1]
        if sys.platform.startswith('linux'):
            fd, = spawn.call_args.kwargs['pass_fds']
            self.assertEqual(input_arg, f'/proc/self/fd/{fd}')
            with self.assertRaises(OSError):
                os.fstat(fd)
        else:
            self.assertEqual(input_arg, str(path.resolve()))
        self.assertEqual(spawn.call_args.kwargs['stdin'], asyncio.subprocess.DEVNULL)

    async def test_output_limit_kills_and_reaps_child(self):
        path = self.fixture_path()
        proc = self.mock_process([b'x'*33])
        with patch.object(mm, 'MAX_PROBE_BYTES', 32), patch.object(
                mm.asyncio, 'create_subprocess_exec', new=AsyncMock(return_value=proc)):
            self.assertIsNone(await probe_media(path))
        proc.kill.assert_called_once()
        proc.communicate.assert_awaited_once()
        self.assertEqual(proc.stdout.read.await_args.args, (33,))

    async def test_cancellation_kills_and_reaps_child(self):
        path = self.fixture_path()
        proc = self.mock_process([])
        entered = asyncio.Event()
        async def read(_):
            entered.set()
            await asyncio.Future()
        proc.stdout.read = AsyncMock(side_effect=read)
        with patch.object(mm.asyncio, 'create_subprocess_exec', new=AsyncMock(return_value=proc)):
            task = asyncio.create_task(probe_media(path))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        proc.kill.assert_called_once()
        proc.communicate.assert_awaited_once()

    async def test_timeout_kills_and_reaps_child(self):
        path = self.fixture_path()
        proc = self.mock_process([])
        async def read(_):
            await asyncio.Future()
        proc.stdout.read = AsyncMock(side_effect=read)
        with patch.object(mm, 'PROBE_TIMEOUT', 0.01), patch.object(
                mm.asyncio, 'create_subprocess_exec', new=AsyncMock(return_value=proc)):
            self.assertIsNone(await probe_media(path))
        proc.kill.assert_called_once()
        proc.communicate.assert_awaited_once()

    async def test_changed_file_does_not_publish_metadata(self):
        path = self.fixture_path()
        proc = self.mock_process([b'{"format":{"duration":"1"}}', b''])
        async def wait():
            path.write_bytes(b'changed synthetic fixture')
            proc.returncode = 0
            return 0
        proc.wait = AsyncMock(side_effect=wait)
        with patch.object(mm.asyncio, 'create_subprocess_exec', new=AsyncMock(return_value=proc)):
            self.assertIsNone(await probe_media(path))
