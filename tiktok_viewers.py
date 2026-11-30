"""TikTok concurrent viewers without resolving playable video formats.

The pinned yt-dlp 2026.11.23 TikTokLiveIE uses the room-info endpoint,
status 2 and user_count (or liveRoomStats.userCount). Its profile and
live-page room-ID paths are used here as well. Never use total views,
popularity or Streamlink's streamId as a room ID.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

from live_features import viewer_count

_ROOM_INFO = 'https://webcast.tiktok.com/webcast/room/info'
_SOURCE = 'tiktok-room-info'
_MAX_BODY = 4 * 1024 * 1024
_USER_AGENT = 'Mozilla/5.0'


class _Unavailable(Exception):
    pass


def _handle(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or parsed.netloc.lower() not in ('tiktok.com', 'www.tiktok.com'):
        return None
    match = re.fullmatch(r'/@([A-Za-z0-9_.]{1,64})(?:/live)?/?', parsed.path)
    return match[1] if match and match[1] not in ('.', '..') else None


def _room_id(value) -> str | None:
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,29}', value) else None


def _at(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


class _RoomScripts(HTMLParser):
    """Read only the JSON script elements used by TikTokLiveIE."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts = {}
        self._name = None
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            name = dict(attrs).get('id')
            self._name = name if name in ('__UNIVERSAL_DATA_FOR_REHYDRATION__', 'SIGI_STATE', 'sigi-persisted-data') else None
            self._parts = []

    def handle_data(self, data):
        if self._name:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self._name:
            try:
                self.scripts[self._name] = json.loads(''.join(self._parts))
            except (ValueError, RecursionError):
                pass
            self._name = None
            self._parts = []


def _user_room(user, handle: str) -> str | None:
    owner = _at(user, 'uniqueId')
    if isinstance(owner, str) and owner.casefold() == handle.casefold():
        return _room_id(_at(user, 'roomId'))
    return None


def room_id_from_page(body: bytes, handle: str) -> str | None:
    parser = _RoomScripts()
    parser.feed(body.decode('utf-8', errors='replace'))
    parser.close()
    universal = parser.scripts.get('__UNIVERSAL_DATA_FOR_REHYDRATION__')
    user = _at(universal, '__DEFAULT_SCOPE__', 'webapp.user-detail', 'userInfo', 'user')
    if room := _user_room(user, handle):
        return room
    for name in ('SIGI_STATE', 'sigi-persisted-data'):
        state = parser.scripts.get(name)
        if room := _user_room(_at(state, 'LiveRoom', 'liveRoomUserInfo', 'user'), handle):
            return room
        users = _at(state, 'UserModule', 'users')
        if isinstance(users, dict):
            for user in users.values():
                if room := _user_room(user, handle):
                    return room
    return None


def _result(status: str, *, room_id=None, count=None, field=None, likes=None, like_field=None, live=False, check='unknown') -> dict:
    observed_at = time.time()
    return {'is_live': live, 'viewer_count': count, 'observed_at': observed_at,
            'live_check_status': check, 'viewer_status': status,
            'viewer_source': _SOURCE, 'viewer_field': field, 'room_id': room_id,
            'like_total': likes, 'like_field': like_field,
            'like_observed_at': observed_at if likes is not None else None}


def parse_room_viewers(payload, room_id: str) -> dict:
    """Validate the requested room and accept only explicit concurrent counts."""
    room_id = _room_id(room_id)
    data = _at(payload, 'data')
    if not room_id or not isinstance(data, dict):
        return _result('error', room_id=room_id)
    if 'status_code' in payload and (type(payload['status_code']) is not int or payload['status_code'] != 0):
        return _result('error', room_id=room_id)
    # If the service returns a room identity, reject contradictions instead of
    # attributing another room's audience to this recording.
    for key in ('id', 'id_str'):
        if key in data and _room_id(data[key]) != room_id:
            return _result('error', room_id=room_id)
    status = data.get('status')
    if type(status) not in (int, str):
        return _result('error', room_id=room_id)
    if status in (4, '4'):
        return _result('offline', room_id=room_id, check='offline')
    if status not in (2, '2'):
        return _result('error', room_id=room_id)
    # Room-level cumulative likes, never profile likes or individual gift values.
    likes = viewer_count(data.get('like_count'))
    like_field = 'like_count' if likes is not None else None
    if likes is None:
        stats = data.get('stats')
        # Nested stats may carry an independent room identity. Never accept
        # a contradictory ID even when the outer room is verified.
        if isinstance(stats, dict) and all(_room_id(stats[k]) == room_id for k in ('id', 'id_str') if k in stats):
            likes = viewer_count(stats.get('like_count'))
            if likes is not None:
                like_field = 'stats.like_count'
    for field, raw in (('user_count', data.get('user_count')),
                       ('liveRoomStats.userCount', _at(data, 'liveRoomStats', 'userCount'))):
        count = viewer_count(raw)
        if count is not None:
            return _result('ok', room_id=room_id, count=count, field=field, likes=likes, like_field=like_field, live=True, check='live')
    return _result('missing', room_id=room_id, likes=likes, like_field=like_field, live=True, check='live')


async def _get(url: str, proxy: str, cookie_path: str, referer: str) -> bytes:
    # Fixed HTTPS destinations only; no redirects, curl configuration or raw
    # responses/errors in logs. Respect the same isolated proxy/cookie snapshot
    # as the caller's other probes.
    args = ['curl', '-q', '--silent', '--fail', '--proto', '=https',
            '--connect-timeout', '5', '--max-time', '8', '--max-filesize', str(_MAX_BODY),
            '--user-agent', _USER_AGENT, '--referer', referer]
    if proxy:
        args += ['--proxy', proxy, '--noproxy', '']
    if cookie_path:
        args += ['--cookie', cookie_path]
    proc = await asyncio.create_subprocess_exec(*args, '--', url,
                                               stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.DEVNULL)
    try:
        body = bytearray()
        while chunk := await proc.stdout.read(65536):
            body.extend(chunk)
            if len(body) > _MAX_BODY:
                raise _Unavailable()
        code = await proc.wait()
        if code == 28:  # curl's operation timeout
            raise TimeoutError()
        if code != 0:
            raise _Unavailable()
        return bytes(body)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain a killed child's pipe before leaving the caller's scoped
            # cookie snapshot. Cancellation must not leave a probe running.
            await proc.communicate()


async def probe_tiktok_viewers(url: str, proxy: str = '', cookie_path: str = '', *,
                              room_id: str | None = None, timeout: float = 18) -> dict:
    """Return an observation; unknown/missing counts never imply zero.

    room_id may be supplied from a confirmed TikTok room lookup (not a
    Streamlink stream ID). Otherwise use the pinned extractor's discovery
    paths. A timeout covers discovery and the room request together.
    """
    handle = _handle(url)
    known_room = _room_id(room_id)
    if not handle or (room_id is not None and not known_room):
        return _result('error')
    profile = f'https://www.tiktok.com/@{handle}'
    live_page = profile + '/live'
    try:
        async with asyncio.timeout(timeout):
            if not known_room:
                for page in (profile, live_page):
                    try:
                        known_room = room_id_from_page(await _get(page, proxy, cookie_path, live_page), handle)
                    except _Unavailable:
                        continue
                    if known_room:
                        break
            if not known_room:
                return _result('unavailable')
            endpoint = _ROOM_INFO + '?' + urlencode({'aid': '1988', 'room_id': known_room})
            body = await _get(endpoint, proxy, cookie_path, live_page)
            return parse_room_viewers(json.loads(body), known_room)
    except TimeoutError:
        return _result('timeout', room_id=known_room)
    except (OSError, ValueError, RecursionError, _Unavailable):
        return _result('error', room_id=known_room)
