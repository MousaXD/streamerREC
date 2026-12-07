"""Live channel templates, scoped browser-session cookies and viewer analytics."""
from __future__ import annotations

import math
import re
import time
from bisect import bisect_left
from urllib.parse import urlsplit

PLATFORMS = {
    'tiktok': {'label': 'TikTok Live', 'url': 'https://www.tiktok.com/@{username}/live',
               'login': 'https://www.tiktok.com/login', 'domains': ('tiktok.com',),
               'pattern': r'[A-Za-z0-9_.]{1,64}'},
    'bigo': {'label': 'BIGO Live', 'url': 'https://www.bigo.tv/{username}',
             'login': 'https://www.bigo.tv/', 'domains': ('bigo.tv', 'bigo.sg'),
             'pattern': r'[A-Za-z0-9_.-]{2,128}'},
}
SAMPLE_INTERVAL = 30
SAMPLE_MAX_AGE = 60
MAX_SAMPLES = 24 * 60 * 60 // SAMPLE_INTERVAL * 14


def platform_key(url: str) -> str | None:
    try:
        host = (urlsplit(url).hostname or '').lower().rstrip('.')
    except ValueError:
        return None
    if host == 'tiktok.com' or host.endswith('.tiktok.com'):
        return 'tiktok'
    if host == 'bigo.tv' or host.endswith('.bigo.tv') or host == 'slink.bigovideo.tv':
        return 'bigo'
    return None


def channel_url(platform: str, username: str) -> str:
    p = PLATFORMS.get(platform.lower())
    if not p:
        raise ValueError('Choose TikTok Live or BIGO Live')
    name = username.strip().removeprefix('@')
    if not re.fullmatch(p['pattern'], name) or name in ('.', '..'):
        raise ValueError('Enter a valid username or BIGO ID, not a URL')
    return p['url'].format(username=name)


def viewer_count(value) -> int | None:
    # Never substitute cumulative view_count, likes, or room popularity.
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,15}', value):
        value = int(value)
    if isinstance(value, int) and 0 <= value <= 10**12:
        return value
    return None


def add_viewer_sample(rec: dict, count, observed_at: float, *, source: str | None = None, room_id: str | None = None) -> bool:
    count = viewer_count(count)
    start = rec.get('media_started_at')
    if count is None or not start or not math.isfinite(observed_at) or observed_at < start:
        return False
    seconds = round(observed_at - start, 1)
    samples = rec.setdefault('viewer_samples', [])
    if samples and seconds <= samples[-1]['seconds']:
        return False
    if len(samples) >= MAX_SAMPLES:
        return False
    point = {'seconds': seconds, 'viewers': count, 'observed_at': observed_at}
    if source:
        point['source'] = source
    if room_id:
        point['room_id'] = room_id
    samples.append(point)
    return True


def add_like_sample(rec: dict, total, observed_at, room_id: str, *, field: str = 'like_count') -> bool:
    """Store actual room totals independently of concurrent viewer availability."""
    total = viewer_count(total)
    start = rec.get('media_started_at')
    if (total is None or not room_id or not start or not isinstance(observed_at, (int, float))
            or not math.isfinite(observed_at) or observed_at < start):
        return False
    seconds = round(observed_at - start, 3)
    samples = rec.setdefault('like_samples', [])
    if len(samples) >= MAX_SAMPLES * 2 or (samples and seconds <= samples[-1]['seconds']):
        return False
    samples.append({'seconds': seconds, 'total': total, 'room_id': room_id, 'field': field})
    return True


def like_analytics(samples: list, interval: float) -> dict:
    """Rates are interval averages, not individual event timestamps.

    The first total is a baseline; resets and source changes start new baselines. Long
    missing intervals are not attributed to a particular moment.
    """
    windows = []
    covered_ms = 0
    for a, b in zip(samples, samples[1:]):
        # Like observations are stored on millisecond boundaries. Compare
        # those boundaries exactly so floating-point subtraction cannot turn
        # an interval at the coverage limit into a missing interval.
        elapsed_ms = round(b['seconds'] * 1000) - round(a['seconds'] * 1000)
        delta = b['total'] - a['total']
        if (a['room_id'] != b['room_id'] or a.get('field', 'like_count') != b.get('field', 'like_count')
                or not 0 < elapsed_ms <= interval * 2000 or delta < 0):
            continue
        elapsed = elapsed_ms / 1000
        covered_ms += elapsed_ms
        windows.append({'start': a['seconds'], 'end': b['seconds'], 'likes': delta,
                        'per_second': delta / elapsed, 'per_minute': delta * 60 / elapsed})
    covered = covered_ms / 1000
    likes = sum(w['likes'] for w in windows)
    peak = max(windows, key=lambda w: w['per_minute'], default=None)
    return {'observations': len(samples), 'windows': windows, 'covered_seconds': covered,
            'observed_likes': likes if windows else None,
            'average_per_minute': likes * 60 / covered if covered else None,
            'peak': peak, 'latest_total': samples[-1]['total'] if samples else None}


def viewer_summary(samples: list) -> dict:
    if not samples:
        return {'samples': 0, 'peak_viewers': None, 'peak_seconds': None, 'average_viewers': None, 'top_moments': []}
    ranked = sorted(samples, key=lambda x: (-x['viewers'], x['seconds']))
    top = []
    for point in ranked:
        if all(abs(point['seconds'] - other['seconds']) >= 60 for other in top):
            top.append({'seconds': point['seconds'], 'viewers': point['viewers']})
        if len(top) == 5:
            break
    return {'samples': len(samples), 'peak_viewers': ranked[0]['viewers'],
            'peak_seconds': ranked[0]['seconds'],
            'average_viewers': round(sum(x['viewers'] for x in samples) / len(samples)),
            'top_moments': top}


def compare_room_user_totals(samples: list, gauges: list) -> dict:
    """Compare independent native viewer observations to nearby wire gauges.

    A matched pair is evidence for review, not automatic semantic validation
    or permission to admit a room. Match only direct TikTok metadata, never
    externally submitted or inferred observations. Use each gauge at most once.
    """
    by_room = {}
    for g in gauges:
        if (g.get('source') != 'local_signer.room_user_total'
                or not isinstance(g.get('room_id'), str)
                or type(g.get('seconds')) not in (int, float)
                or not math.isfinite(g['seconds']) or g['seconds'] < 0
                or type(g.get('room_user_total')) is not int
                or not 0 <= g['room_user_total'] <= 10**9):
            continue
        by_room.setdefault(g['room_id'], []).append((g['seconds'], g['room_user_total']))
    for points in by_room.values():
        points.sort()
    times = {room: [p[0] for p in points] for room, points in by_room.items()}
    used = set()
    differences = []
    offsets = []
    for p in samples:
        room = p.get('room_id')
        if (p.get('source') not in ('tiktok-user-room', 'tiktok-room-info')
                or not isinstance(room, str) or room not in by_room
                or type(p.get('seconds')) not in (int, float)
                or not math.isfinite(p['seconds']) or p['seconds'] < 0
                or type(p.get('viewers')) is not int
                or viewer_count(p['viewers']) is None):
            continue
        seconds = p['seconds']
        index = bisect_left(times[room], seconds - 5)
        candidates = []
        while index < len(times[room]) and times[room][index] <= seconds + 5:
            if (room, index) not in used:
                candidates.append((abs(times[room][index] - seconds), index))
            index += 1
        if not candidates:
            continue
        offset, index = min(candidates)
        used.add((room, index))
        offsets.append(offset)
        differences.append(abs(by_room[room][index][1] - p['viewers']))
    count = len(differences)
    return {'semantics': 'unverified', 'max_pair_offset_seconds': 5,
            'matched_pairs': count, 'exact_matches': differences.count(0),
            'mean_absolute_difference': round(sum(differences) / count, 3) if count else None,
            'max_absolute_difference': max(differences, default=None),
            'mean_pair_offset_seconds': round(sum(offsets) / count, 3) if count else None}


def clip_samples(samples: list, start: float, end: float) -> list:
    # Shift every included observation by the same millisecond offset.
    # Rounding likes to tenths would distort rates and can collapse a gap
    # just beyond the coverage limit into an apparently measured interval.
    offset_ms = round(start * 1000)
    return [{**s, 'seconds': (round(s['seconds'] * 1000) - offset_ms) / 1000}
            for s in samples if start <= s['seconds'] <= end]


def scoped_cookie_text(platform: str, cookies: list[dict]) -> str:
    """Encode only the platform's explicit domain-scoped, unpartitioned cookies.

    Cookie values never appear in response bodies, process args or logs.
    """
    cfg = PLATFORMS.get(platform)
    if not cfg or not isinstance(cookies, list) or not 1 <= len(cookies) <= 500:
        raise ValueError('No supported platform cookies received')
    rows = []
    seen = set()
    for c in cookies:
        if not isinstance(c, dict) or c.get('partitionKey'):
            continue
        domain = str(c.get('domain', '')).lower()
        bare = domain.lstrip('.')
        if not any(bare == d or bare.endswith('.' + d) for d in cfg['domains']):
            continue
        if not re.fullmatch(r'[a-z0-9.-]+', domain):
            continue
        host_only = c.get('hostOnly') is True
        domain = bare if host_only else '.' + bare
        name, value, path = c.get('name'), c.get('value'), c.get('path') or '/'
        if not all(isinstance(x, str) and not any(ch in x for ch in '\t\r\n\x00') for x in (name, value, path)):
            continue
        if not name or not path.startswith('/') or len(name) > 512 or len(value) > 16384 or len(path) > 2048:
            continue
        expiry = c.get('expirationDate', 0)
        if not isinstance(expiry, (int, float)) or isinstance(expiry, bool) or not math.isfinite(expiry):
            continue
        expiry = int(expiry)
        if expiry and expiry <= time.time():
            continue
        key = (domain, path, name)
        if key in seen:
            continue
        seen.add(key)
        prefix = '#HttpOnly_' if c.get('httpOnly') is True else ''
        rows.append('\t'.join((prefix + domain, 'FALSE' if host_only else 'TRUE', path,
                               'TRUE' if c.get('secure') is True else 'FALSE', str(expiry), name, value)))
    if not rows:
        raise ValueError('No matching unexpired platform cookies received')
    result = '# Netscape HTTP Cookie File\n# StreamRec platform-scoped browser session\n' + '\n'.join(rows) + '\n'
    if len(result.encode()) > 1024 * 1024:
        raise ValueError('Cookie session is too large')
    return result


def parse_netscape_cookies(text: str) -> list[dict]:
    if len(text.encode()) > 1024 * 1024:
        raise ValueError('Cookie file is too large')
    cookies = []
    for line in text.splitlines():
        http_only = line.startswith('#HttpOnly_')
        if http_only:
            line = line[len('#HttpOnly_'):]
        elif not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) != 7:
            raise ValueError('Use a Netscape cookies.txt export')
        domain, subdomains, path, secure, expiry, name, value = parts
        try:
            expiry = int(expiry)
        except ValueError:
            raise ValueError('Invalid cookie expiration') from None
        cookies.append({'domain': domain, 'hostOnly': subdomains.upper() != 'TRUE', 'path': path,
                        'secure': secure.upper() == 'TRUE', 'expirationDate': expiry,
                        'name': name, 'value': value, 'httpOnly': http_only})
    return cookies


VIEWER_REFUSAL_CODES = (401, 403, 407, 429, 451)
VIEWER_REFUSAL_STAGES = ("profile", "live_page", "room_info", "user_room", "extractor")


def validate_viewer_refusal(value):
    """Only fixed categories and numeric status, never URLs or response content."""
    if (not isinstance(value, dict) or set(value) != {"origin", "stage", "status"}
            or value["origin"] not in ("proxy_connect", "upstream_http", "unknown")
            or value["stage"] not in VIEWER_REFUSAL_STAGES
            or not (value["status"] is None or
                    type(value["status"]) is int and value["status"] in VIEWER_REFUSAL_CODES)):
        raise ValueError("Invalid viewer refusal diagnostic")
    if value["origin"] != "unknown" and value["status"] is None:
        raise ValueError("Invalid viewer refusal diagnostic")
    return dict(value)


def extractor_viewer_refusal(stderr):
    """Conservative fixed-status detection, without retaining extractor output."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    match = re.search(r"\b(?:HTTP(?: Error| status(?: code)?|/\d(?:\.\d)?)[ :]+(401|403|407|429|451)|(401|403|407|429|451) (?:Client Error|Forbidden|Unauthorized|Too Many Requests|Proxy Authentication Required))\b", stderr or "", re.I)
    if match:
        # An extractor's error line does not prove which hop produced the status.
        return {"origin": "unknown", "stage": "extractor", "status": int(match[1] or match[2])}
    return None


def live_probe_status(url: str, data, returncode: int, stderr: bytes | str = '') -> tuple[str, str | None]:
    """Do not infer offline from failed extraction or missing metadata.

    TikTokLiveIE uses UserNotLive for both a missing room ID (including a
    challenge page) and a confirmed offline room. Its exit text alone cannot
    distinguish these cases. Only actual successful metadata can confirm state.
    Error messages are fixed strings: never expose raw network responses or URLs.
    """
    if returncode == 0 and isinstance(data, dict):
        if data.get('is_live') is True or data.get('live_status') == 'is_live':
            return 'live', None
        if data.get('is_live') is False or data.get('live_status') in ('not_live', 'was_live', 'post_live', 'is_upcoming'):
            return 'offline', None
    if isinstance(stderr, bytes):
        stderr = stderr.decode('utf-8', errors='replace')
    message = (stderr or '').lower()
    if platform_key(url) == 'tiktok':
        if extractor_viewer_refusal(message):
            return 'unknown', 'TikTok declined the automated live check. Open the official live page to verify availability.'
        if any(x in message for x in ('captcha', 'challenge', 'verification', 'access denied', 'http error 403', 'http error 429', 'login', 'sign in')):
            return 'unknown', 'TikTok declined the automated live check. Open the official live page to verify availability.'
        if 'not currently live' in message or 'not live' in message:
            return 'unknown', 'TikTok did not provide usable live-room information. The stream may be live or offline. Automatic checks will continue.'
    elif 'not currently live' in message or 'not live' in message or 'livestream has ended' in message:
        return 'offline', None
    return 'unknown', 'The recording engine could not verify live status. Automatic checks will continue.'
