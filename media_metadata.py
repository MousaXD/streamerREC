"""Bounded, local-only technical metadata for completed recording files."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path


MAX_PROBE_BYTES = 128 * 1024
PROBE_TIMEOUT = 20
MAX_DURATION = 100 * 365 * 86400
MAX_THUMBNAIL_BYTES = 256 * 1024
THUMBNAIL_TIMEOUT = 12
MEDIA_FORMATS = 'mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav'
VIDEO_FORMATS = 'mov,matroska,webm,mpegts,flv'
MediaIdentity = tuple[int, int, int, int, int]
_FIELDS = frozenset({'duration_seconds', 'width', 'height', 'video_codec',
                     'audio_codec', 'fps', 'bitrate_bps', 'container'})
_SLUG = re.compile(r'[a-z0-9][a-z0-9_]{0,47}', re.ASCII)


def validate_media_metadata(value: dict) -> dict:
    """Validate persisted/remote metadata without inventing missing values."""
    if not isinstance(value, dict) or any(k not in _FIELDS for k in value):
        raise ValueError('Invalid media metadata fields')
    out = {}
    for key, item in value.items():
        if key in ('width', 'height', 'bitrate_bps'):
            limit = 32768 if key != 'bitrate_bps' else 10**12
            if type(item) is not int or not 0 < item <= limit:
                raise ValueError('Invalid media metadata integer')
        elif key in ('duration_seconds', 'fps'):
            limit = MAX_DURATION if key == 'duration_seconds' else 1000
            if type(item) not in (int, float) or not 0 < item < limit:
                raise ValueError('Invalid media metadata number')
        elif key == 'container':
            if not isinstance(item, str) or len(item) > 128 or not all(
                _SLUG.fullmatch(token) for token in item.split(',')
            ):
                raise ValueError('Invalid media container')
        elif not isinstance(item, str) or not _SLUG.fullmatch(item):
            raise ValueError('Invalid media codec')
        out[key] = item
    if ('width' in out) != ('height' in out):
        raise ValueError('Media dimensions must be paired')
    return out


def _integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,16}', value, re.ASCII):
        return int(value)
    return None


def _number(value):
    if type(value) in (int, float):
        return value
    if isinstance(value, str) and len(value) <= 40 and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value, re.ASCII):
        return float(value)
    return None


def _rate(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,12}/[0-9]{1,12}', value, re.ASCII):
        return None
    numerator, denominator = (int(x) for x in value.split('/'))
    return numerator / denominator if denominator else None


def _parse_probe(payload):
    if not isinstance(payload, dict):
        return None
    result = {}
    def add(**fields):
        try:
            result.update(validate_media_metadata(fields))
        except ValueError:
            pass  # an unavailable individual field is not a zero measurement
    fmt = payload.get('format')
    if isinstance(fmt, dict):
        add(container=fmt.get('format_name'))
        add(duration_seconds=_number(fmt.get('duration')))
        add(bitrate_bps=_integer(fmt.get('bit_rate')))
    streams = payload.get('streams')
    if isinstance(streams, list):
        video_seen = audio_seen = False
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            kind = stream.get('codec_type')
            disposition = stream.get('disposition')
            if kind == 'video' and not video_seen:
                if isinstance(disposition, dict) and disposition.get('attached_pic') == 1:
                    continue
                video_seen = True
                add(video_codec=stream.get('codec_name'))
                add(width=_integer(stream.get('width')), height=_integer(stream.get('height')))
                # avg_frame_rate is the reported average. r_frame_rate is a
                # nominal/base rate and must not stand in for measured FPS.
                add(fps=_rate(stream.get('avg_frame_rate')))
            elif kind == 'audio' and not audio_seen:
                audio_seen = True
                add(audio_codec=stream.get('codec_name'))
    return result or None


def _stamp(info: os.stat_result) -> MediaIdentity:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def media_identity(path: Path) -> MediaIdentity:
    """Observe a positive, regular pathname (not a checksum)."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise ValueError('Local media unavailable')
    return _stamp(info)


@contextmanager
def _local_media_input(path: Path, expected: MediaIdentity):
    """Expose a path compatible with FFmpeg, bound to a descriptor on Linux."""
    local = path.resolve(strict=True)
    if media_identity(local) != expected or media_identity(path) != expected:
        raise ValueError('Local media changed')
    fd = None
    try:
        if sys.platform.startswith('linux') and Path('/proc/self/fd').is_dir():
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or _stamp(opened) != expected:
                raise ValueError('Local media changed')
            yield f'/proc/self/fd/{fd}', {'pass_fds': (fd,)}
        else:
            # Other hosts retain the resolved path and check identity before
            # and after the subprocess; no descriptor-passing guarantee.
            yield str(local), {}
        if media_identity(path) != expected or (fd is not None and _stamp(os.fstat(fd)) != expected):
            raise ValueError('Local media changed')
    finally:
        if fd is not None:
            os.close(fd)


async def _drain_after_kill(proc) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        # The remaining pipe buffer is finite after kill. Always drain it so
        # the child can be reaped even after an output-limit failure.
        try:
            await asyncio.wait_for(proc.communicate(), timeout=3)
        except (OSError, ProcessLookupError, asyncio.TimeoutError):
            pass


async def _await_owned(task):
    """Drain an acquisition/reaping task even under repeated cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return task, cancelled


async def _bounded_command(argv: list[str], options: dict, *, limit: int, timeout: float) -> bytes | None:
    proc = None
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, **options,
    ))
    try:
        launch, cancelled = await _await_owned(launch)
        if cancelled:
            if not launch.cancelled() and launch.exception() is None:
                proc = launch.result()
            raise asyncio.CancelledError
        proc = launch.result()

        async def read_output():
            data = bytearray()
            while True:
                chunk = await proc.stdout.read(min(8192, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError('Media tool output exceeds limit')
            await proc.wait()
            return bytes(data)

        data = await asyncio.wait_for(read_output(), timeout=timeout)
        return data if proc.returncode == 0 else None
    finally:
        if proc is not None and proc.returncode is None:
            reap, cancelled = await _await_owned(asyncio.create_task(_drain_after_kill(proc)))
            reap.result()
            if cancelled:
                raise asyncio.CancelledError


async def probe_media(path: Path) -> dict | None:
    """Probe a stable, regular local file; bound protocols, time and output."""
    try:
        path = Path(path)
        with _local_media_input(path, media_identity(path)) as (input_path, options):
            data = await _bounded_command([
                'ffprobe', '-hide_banner', '-v', 'error',
                '-protocol_whitelist', 'file', '-format_whitelist', MEDIA_FORMATS,
                '-show_entries', 'format=format_name,duration,bit_rate:stream=codec_type,codec_name,width,height,avg_frame_rate:stream_disposition=attached_pic',
                '-of', 'json', '-i', input_path,
            ], options, limit=MAX_PROBE_BYTES, timeout=PROBE_TIMEOUT)
        return _parse_probe(json.loads(data)) if data is not None else None
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError, asyncio.TimeoutError):
        return None


async def _thumbnail(path: Path, identity: MediaIdentity, offset: int) -> bytes | None:
    try:
        with _local_media_input(path, identity) as (input_path, options):
            data = await _bounded_command([
                'ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
                '-format_whitelist', VIDEO_FORMATS, '-threads', '1', '-ss', str(offset),
                '-i', input_path, '-map', '0:V:0', '-frames:v', '1', '-filter_threads', '1',
                '-vf', 'scale=320:320:force_original_aspect_ratio=decrease',
                '-threads', '1', '-c:v', 'mjpeg', '-q:v', '5', '-f', 'image2pipe', 'pipe:1',
            ], options, limit=MAX_THUMBNAIL_BYTES, timeout=THUMBNAIL_TIMEOUT)
        if data and data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
            return data
    except (OSError, RuntimeError, ValueError, asyncio.TimeoutError):
        pass
    return None


class ThumbnailBusy(RuntimeError):
    pass


class ThumbnailCache:
    """Bound the decoder, queue, response memory and duplicate in-flight work."""

    def __init__(self, max_entries: int = 64, max_bytes: int = 4 * 1024**2, max_pending: int = 8):
        if min(max_entries, max_bytes, max_pending) <= 0:
            raise ValueError('Positive cache limits required')
        self._max_entries, self._max_bytes, self._max_pending = max_entries, max_bytes, max_pending
        self._cache = OrderedDict()
        self._size = 0
        self._pending = {}
        self._lock = asyncio.Lock()
        self._loop = None

    def _finished(self, key, task):
        if self._pending.get(key) is task:
            del self._pending[key]
        if not task.cancelled():
            task.exception()  # consume detached failures after a client timeout

    async def _fill(self, key):
        path, identity, offset = key
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=2)
        except asyncio.TimeoutError:
            raise ThumbnailBusy('Thumbnail generator busy') from None
        try:
            data = await _thumbnail(path, identity, offset)
            if data and len(data) <= self._max_bytes:
                self._cache[key] = data
                self._size += len(data)
                while len(self._cache) > self._max_entries or self._size > self._max_bytes:
                    _, value = self._cache.popitem(last=False)
                    self._size -= len(value)
            return data
        finally:
            self._lock.release()

    async def get(self, path: Path, identity: MediaIdentity, offset: int = 0) -> bytes | None:
        if type(offset) is not int or not 0 <= offset < MAX_DURATION:
            raise ValueError('Invalid thumbnail offset')
        path = Path(path)
        if media_identity(path) != identity:
            return None
        key = path, identity, offset
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            if self._pending:
                raise ThumbnailBusy('Thumbnail generator busy')
            self._lock = asyncio.Lock()
            self._loop = loop
        task = self._pending.get(key)
        if task is None:
            if len(self._pending) >= self._max_pending:
                raise ThumbnailBusy('Thumbnail generator busy')
            task = asyncio.create_task(self._fill(key))
            self._pending[key] = task
            task.add_done_callback(lambda done: self._finished(key, done))
        # Client disconnects never cancel another request's shared frame.
        # Pending jobs still finish within the finite queue/time/output bounds.
        data = await asyncio.shield(task)
        return data if media_identity(path) == identity else None


async def validate_media_sample(path: Path, *, at: int = 0) -> dict:
    """Read-only A/V decode of at most three seconds; not a whole-file check."""
    if type(at) is not int or not 0 <= at < MAX_DURATION:
        raise ValueError("Invalid media sample timestamp")
    path = Path(path)
    try:
        identity = media_identity(path)
        metadata = await probe_media(path)
        if (not metadata or media_identity(path) != identity
                or not (metadata.get('video_codec') or metadata.get('audio_codec'))):
            return {'state': 'probe_unavailable', 'metadata': None}
        if at and metadata.get('duration_seconds') is not None and at >= metadata['duration_seconds']:
            return {'state': 'sample_outside_duration', 'metadata': metadata}
        # FFmpeg's progress formatter is stable and tiny for a bounded sample.
        # A zero-packet exit is not success (e.g. seek past an unknown duration).
        with _local_media_input(path, identity) as (input_path, options):
            progress = await _bounded_command([
                'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file',
                '-format_whitelist', MEDIA_FORMATS, '-threads', '1', '-ss', str(at),
                '-i', input_path, '-map', '0:V:0?', '-map', '0:a:0?', '-t', '3',
                '-filter_threads', '1', '-threads', '1', '-progress', 'pipe:1', '-nostats',
                '-f', 'null', '-',
            ], options, limit=32 * 1024, timeout=15)
        if progress is not None:
            timestamps = re.findall(rb'^out_time_us=([0-9]{1,18})\r?$', progress, re.MULTILINE)
            if any(int(value) > 0 for value in timestamps):
                return {'state': 'sample_decoded', 'metadata': metadata, 'scope': 'sample_only'}
        return {'state': 'sample_unverified', 'metadata': metadata, 'scope': 'sample_only'}
    except (OSError, RuntimeError, ValueError, asyncio.TimeoutError):
        return {'state': 'sample_unverified', 'metadata': None, 'scope': 'sample_only'}


async def needs_flv_avc_compatibility() -> bool:
    """Older h264_mp4toannexb filters ignore new FLV packet extradata."""
    version = await _bounded_command(['ffmpeg', '-version'], {}, limit=16384, timeout=5)
    match = re.match(rb'ffmpeg version n?(\d+)\.', version or b'')
    # Unknown versions take the conservative path.
    return not match or int(match[1]) < 7


def _avc_parameters(config: bytes) -> tuple[int, bytes]:
    """Convert the SPS/PPS arrays in an AVCDecoderConfigurationRecord to NALs."""
    if len(config) < 7 or config[0] != 1:
        raise ValueError('Missing AVC configuration')
    width = 1 + (config[4] & 3)
    if width == 3:
        raise ValueError('Reserved AVC length width')
    pos = 5
    result = bytearray()
    for kind, mask in ((7, 31), (8, 255)):
        if pos >= len(config) or not config[pos] & mask:
            raise ValueError('Missing parameter sets')
        count = config[pos] & mask
        pos += 1
        for _ in range(count):
            size = int.from_bytes(config[pos:pos+2], 'big')
            pos += 2
            if (not size or pos + size > len(config) or size >= 1 << (8 * width)
                    or config[pos] & 31 != kind):
                raise ValueError('Invalid parameter set')
            result.extend(size.to_bytes(width, 'big'))
            result.extend(config[pos:pos+size])
            pos += size
    return width, bytes(result)


def flv_avc_chunks(path: Path, expected: MediaIdentity):
    """Stream FLV with changes to the AVC configuration also sent in-band.

    No decoding, seeking or scratch copy. Keep timestamps, audio and all
    original packets. Each FLV tag has a 24-bit size. Batch small packets to
    limit executor round trips. Reject ambiguous framing and keep the source.
    """
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _stamp(opened) != expected:
            raise ValueError('FLV identity changed')
        header = stream.read(13)
        if len(header) != 13 or header[:4] != b'FLV\x01' or header[5:] != b'\0\0\0\x09\0\0\0\0':
            raise ValueError('Invalid FLV header')
        batch = bytearray(header)
        width = None
        pending = b''
        while tag := stream.read(11):
            size = int.from_bytes(tag[1:4], 'big')
            body = stream.read(size)
            trailer = stream.read(4)
            if len(tag) != 11 or len(body) != size or trailer != (size+11).to_bytes(4, 'big'):
                raise ValueError('Truncated FLV packet')
            if tag[0] == 9 and len(body) >= 5 and body[0] & 15 == 7:
                if body[1] == 0:
                    new_width, params = _avc_parameters(body[5:])
                    if width is not None:
                        if new_width != width:
                            raise ValueError('AVC framing changed')
                        pending = params
                    width = new_width
                elif body[1] == 1 and pending:
                    size += len(pending)
                    if size >= 1 << 24:
                        raise ValueError('FLV packet too large')
                    tag = tag[:1] + size.to_bytes(3, 'big') + tag[4:]
                    body = body[:5] + pending + body[5:]
                    trailer = (size+11).to_bytes(4, 'big')
                    pending = b''
            batch.extend(tag)
            batch.extend(body)
            batch.extend(trailer)
            if len(batch) >= 256 * 1024:
                yield batch
                batch = bytearray()
        if _stamp(os.fstat(stream.fileno())) != expected or media_identity(path) != expected:
            raise ValueError('FLV changed during remux')
        if batch:
            yield batch
