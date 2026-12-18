import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from media_metadata import (ThumbnailBusy, ThumbnailCache, media_identity, probe_media,
                            validate_media_sample)


class ThumbnailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_media(self, name, *arguments):
        path = self.root / name
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', *arguments, '-threads', '1',
                        str(path)], check=True, timeout=15)
        return path

    async def test_real_timed_thumbnail_and_raw_flv_quality_probe(self):
        file = await asyncio.to_thread(
            self.make_media, 'fixture.flv', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=5',
            '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=44100', '-t', '3',
            '-c:v', 'libx264', '-c:a', 'aac', '-f', 'flv',
        )
        original = file.read_bytes()
        cache = ThumbnailCache()
        stamp = media_identity(file)
        first = await cache.get(file, stamp)
        second = await cache.get(file, stamp, 1)
        self.assertTrue(first.startswith(b'\xff\xd8'))
        self.assertTrue(second.startswith(b'\xff\xd8'))
        self.assertNotEqual(first, second)
        self.assertEqual(first, await cache.get(file, stamp))
        self.assertEqual((await probe_media(file))['container'], 'flv')
        result = await validate_media_sample(file, at=1)
        self.assertEqual(result['state'], 'sample_decoded')
        self.assertEqual(result['scope'], 'sample_only')
        self.assertEqual(file.read_bytes(), original)

    async def test_audio_only_and_corrupt_file_read_only(self):
        audio = await asyncio.to_thread(
            self.make_media, 'fixture.wav', '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=16000',
            '-t', '1', '-c:a', 'pcm_s16le',
        )
        self.assertEqual((await validate_media_sample(audio))['state'], 'sample_decoded')
        self.assertIsNone(await ThumbnailCache().get(audio, media_identity(audio)))
        self.assertEqual((await validate_media_sample(audio, at=2))['state'], 'sample_outside_duration')
        corrupt = self.root / 'bad.mp4'
        corrupt.write_bytes(b'truncated fake media')
        self.assertEqual((await validate_media_sample(corrupt))['state'], 'probe_unavailable')
        self.assertEqual(corrupt.read_bytes(), b'truncated fake media')

    async def test_one_inflight_job_per_identity_and_offset(self):
        path = self.root / 'fixture.mp4'
        path.write_bytes(b'placeholder')
        cache = ThumbnailCache(max_pending=1)
        stamp = media_identity(path)
        started, complete = asyncio.Event(), asyncio.Event()
        async def generate(*_):
            started.set()
            await complete.wait()
            return b'abc'
        with patch('media_metadata._thumbnail', new=AsyncMock(side_effect=generate)) as generate:
            first = asyncio.create_task(cache.get(path, stamp))
            await asyncio.wait_for(started.wait(), 2)
            second = asyncio.create_task(cache.get(path, stamp))
            try:
                with self.assertRaises(ThumbnailBusy):
                    await cache.get(path, stamp, 1)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
            finally:
                complete.set()
            self.assertEqual(await second, b'abc')
            self.assertEqual(await cache.get(path, stamp), b'abc')
            generate.assert_awaited_once()

    async def test_same_size_and_mtime_replacement_misses_old_cache(self):
        path = self.root / 'fixture.mp4'
        path.write_bytes(b'original')
        cache = ThumbnailCache()
        stamp = media_identity(path)
        with patch('media_metadata._thumbnail', new=AsyncMock(side_effect=[b'one', b'two'])) as make:
            self.assertEqual(await cache.get(path, stamp), b'one')
            replacement = self.root / 'replacement.mp4'
            replacement.write_bytes(b'replaced')
            os.utime(replacement, ns=(stamp[3], stamp[3]))
            replacement.replace(path)
            self.assertIsNone(await cache.get(path, stamp))
            self.assertEqual(await cache.get(path, media_identity(path)), b'two')
            self.assertEqual(make.await_count, 2)
