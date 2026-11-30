"""Bounded, local-only technical metadata for completed recording files."""
from __future__ import annotations

import asyncio
import json
import re
import stat
from pathlib import Path


MAX_PROBE_BYTES = 128 * 1024
PROBE_TIMEOUT = 20
MAX_DURATION = 100 * 365 * 86400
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
            item = float(item)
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


async def probe_media(path: Path) -> dict | None:
    """Probe a stable, regular local file; limit protocols, demuxers, time and output."""
    proc = None
    try:
        path = Path(path)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or not before.st_size:
            return None
        local = path.resolve(strict=True)
        if local.lstat() != before:
            return None
        proc = await asyncio.create_subprocess_exec(
            'ffprobe', '-hide_banner', '-v', 'error',
            '-protocol_whitelist', 'file',
            '-format_whitelist', 'mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav',
            '-show_entries', 'format=format_name,duration,bit_rate:stream=codec_type,codec_name,width,height,avg_frame_rate:stream_disposition=attached_pic',
            '-of', 'json', '-i', str(local),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        async def read_output():
            data = bytearray()
            while True:
                chunk = await proc.stdout.read(min(8192, MAX_PROBE_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_PROBE_BYTES:
                    raise ValueError('Media probe output exceeds limit')
            await proc.wait()
            return data

        data = await asyncio.wait_for(read_output(), timeout=PROBE_TIMEOUT)
        if proc.returncode != 0:
            return None
        after = path.lstat()
        # atime can change during a probe. File identity/content indicators may not.
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ) or not stat.S_ISREG(after.st_mode):
            return None
        return _parse_probe(json.loads(data))
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError, asyncio.TimeoutError):
        return None
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # After kill the remaining pipe buffer is finite. Drain it so the
            # child can be reaped even after an output-limit failure.
            try:
                await asyncio.wait_for(proc.communicate(), timeout=3)
            except (OSError, ProcessLookupError, asyncio.TimeoutError):
                pass
