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

from live_features import viewer_count, VIEWER_REFUSAL_CODES

_ROOM_INFO = 'https://webcast.tiktok.com/webcast/room/info'
_SOURCE = 'tiktok-room-info'
_MAX_BODY = 4 * 1024 * 1024
_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:157.0) Gecko/20100101 Firefox/157.0'
_USER_ROOM = 'https://www.tiktok.com/api-live/user/room'
_USER_ROOM_SOURCE = 'tiktok-user-room'


class _Unavailable(Exception):
    pass


class _AccessRefused(_Unavailable):
    """An explicit HTTP access/rate-limit refusal; don't probe other paths."""
    def __init__(self, origin="unknown", status=None):
        super().__init__("Viewer access refused")
        self.origin = origin
        self.status = status

    def diagnostic(self, stage):
        return {"origin": self.origin, "stage": stage, "status": self.status}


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
        if not 0 < value < 10**30:
            return None
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,29}', value) else None


def _at(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _matching_identity(data, room_id):
    return isinstance(data, dict) and all(_room_id(data[k]) == room_id for k in ('id', 'id_str', 'roomId', 'room_id') if k in data)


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
    if not _matching_identity(data, room_id):
        return _result('error', room_id=room_id)
    status = data.get('status')
    if type(status) not in (int, str):
        return _result('error', room_id=room_id)
    if status in (4, '4'):
        return _result('offline', room_id=room_id, check='offline')
    if status not in (2, '2'):
        return _result('error', room_id=room_id)
    # A successful live status with an explicitly matching response identity
    # is room evidence even when this response omits both counters.
    verified = (any(k in data for k in ('id', 'id_str', 'roomId', 'room_id'))
                and all(not isinstance(data.get(k), dict) or _matching_identity(data[k], room_id)
                        for k in ('stats', 'liveRoomStats')))
    def live_result(status, **kwargs):
        result = _result(status, room_id=room_id, live=True, check='live', **kwargs)
        if verified:
            result['verified_room_observed_at'] = result['observed_at']
        return result
    # Room-level cumulative likes, never profile likes or individual gift values.
    likes = viewer_count(data.get('like_count'))
    like_field = 'like_count' if likes is not None else None
    if likes is None:
        stats = data.get('stats')
        # Nested stats may carry an independent room identity. Never accept
        # a contradictory ID even when the outer room is verified.
        if _matching_identity(stats, room_id):
            likes = viewer_count(stats.get('like_count'))
            if likes is not None:
                like_field = 'stats.like_count'
    nested = data.get('liveRoomStats')
    for field, raw in (('user_count', data.get('user_count')),
                       ('liveRoomStats.userCount', nested.get('userCount') if _matching_identity(nested, room_id) else None)):
        count = viewer_count(raw)
        if count is not None:
            return live_result('ok', count=count, field=field, likes=likes, like_field=like_field)
    return live_result('missing', likes=likes, like_field=like_field)


def parse_user_room(payload, handle, expected_room=None):
    """Accept concurrent counts only from a matching creator and room.
    The pinned Streamlink endpoint reports user.roomId, not liveRoom.streamId.
    """
    def result(status, **kw):
        return {**_result(status, **kw), 'viewer_source': _USER_ROOM_SOURCE}
    if not isinstance(payload,dict) or type(payload.get('statusCode')) is not int or payload['statusCode']!=0:
        return result('error',room_id=expected_room)
    data=payload.get('data')
    user=_at(data,'user')
    live=_at(data,'liveRoom')
    if not isinstance(user,dict) or not isinstance(live,dict):
        return result('error',room_id=expected_room)
    owner=user.get('uniqueId')
    if not isinstance(owner,str) or owner.casefold()!=handle.casefold():
        return result('error',room_id=expected_room)
    room=_room_id(user.get('roomId'))
    if not room or (expected_room and room!=expected_room):
        return result('room_changed' if room else 'missing',room_id=room)
    # The live room may include its own explicit room ID (not streamId).
    if any(_room_id(live[k]) != room for k in ('roomId', 'room_id') if k in live):
        return result('error',room_id=room)
    status=live.get('status')
    if type(status) is not int:
        return result('error',room_id=room)
    if status==4:
        return result('offline',room_id=room,check='offline')
    if status!=2:
        return result('error',room_id=room)
    stats=live.get('liveRoomStats')
    count=viewer_count(stats.get('userCount')) if _matching_identity(stats,room) else None
    # Never use enterCount, profile stats, streamId or inferred likes.
    observation = result('ok' if count is not None else 'missing',room_id=room,count=count,
                  field='liveRoom.liveRoomStats.userCount' if count is not None else None,live=True,check='live')
    if not isinstance(stats, dict) or _matching_identity(stats,room):
        observation['verified_room_observed_at'] = observation['observed_at']
    return observation


async def probe_tiktok_user_room(url,proxy='',cookie_path='',*,room_id=None,timeout=9):
    handle=_handle(url)
    expected=_room_id(room_id)
    if not handle or (room_id is not None and not expected):
        return {**_result('error'),'viewer_source':_USER_ROOM_SOURCE}
    endpoint=_USER_ROOM+'?'+urlencode({'aid':1988,'sourceType':54,'staleTime':600000,'uniqueId':handle.lower()})
    try:
        async with asyncio.timeout(timeout):
            raw=await _get(endpoint,proxy,cookie_path,'https://www.tiktok.com/@'+handle+'/live')
            return parse_user_room(json.loads(raw),handle,expected)
    except _AccessRefused as exc:
        return {**_result('access_refused',room_id=expected),'viewer_source':_USER_ROOM_SOURCE,
                'viewer_refusal':exc.diagnostic('user_room')}
    except (TimeoutError,OSError,ValueError,RecursionError,_Unavailable):
        return {**_result('unavailable',room_id=expected),'viewer_source':_USER_ROOM_SOURCE}


async def _get(url: str, proxy: str, cookie_path: str, referer: str) -> bytes:
    # Fixed HTTPS destinations only; no redirects, curl configuration or raw
    # responses/errors in logs. Respect the same isolated proxy/cookie snapshot
    # as the caller's other probes.
    args = ['curl', '-q', '--silent', '--fail', '--proto', '=https',
            '--connect-timeout', '5', '--max-time', '8', '--max-filesize', str(_MAX_BODY),
            '--user-agent', _USER_AGENT, '--referer', referer,
            '--write-out', '%{stderr}%{http_code} %{http_connect}']
    if proxy:
        args += ['--proxy', proxy, '--noproxy', '']
    if cookie_path:
        args += ['--cookie', cookie_path]
    proc = await asyncio.create_subprocess_exec(*args, '--', url,
                                               stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.PIPE)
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
            # Silent curl writes only bounded status codes, including CONNECT
            # failures from the proxy. Never log response bodies or headers.
            statuses = (await proc.stderr.read(8)).split()
            refused = [int(status) for status in statuses
                       if status in tuple(str(c).encode() for c in VIEWER_REFUSAL_CODES)]
            if refused:
                # curl reports the final HTTP status first and the CONNECT
                # status second. Never interpret malformed output as hop evidence.
                if len(statuses) == 2 and all(re.fullmatch(rb"[0-9]{3}", x) for x in statuses):
                    http, tunnel = map(int, statuses)
                    if tunnel in VIEWER_REFUSAL_CODES:
                        raise _AccessRefused("proxy_connect", tunnel)
                    if http in VIEWER_REFUSAL_CODES:
                        raise _AccessRefused("upstream_http" if http != 407 else "unknown", http)
                raise _AccessRefused("unknown", refused[0])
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
    stage = 'room_info'
    try:
        async with asyncio.timeout(timeout):
            if not known_room:
                for stage, page in (('profile', profile), ('live_page', live_page)):
                    try:
                        known_room = room_id_from_page(await _get(page, proxy, cookie_path, live_page), handle)
                    except _AccessRefused:
                        raise
                    except _Unavailable:
                        continue
                    if known_room:
                        break
            if not known_room:
                return _result('unavailable')
            stage = 'room_info'
            endpoint = _ROOM_INFO + '?' + urlencode({'aid': '1988', 'room_id': known_room})
            body = await _get(endpoint, proxy, cookie_path, live_page)
            return parse_room_viewers(json.loads(body), known_room)
    except TimeoutError:
        return _result('timeout', room_id=known_room)
    except _AccessRefused as exc:
        return {**_result('access_refused', room_id=known_room), 'viewer_refusal': exc.diagnostic(stage)}
    except (OSError, ValueError, RecursionError, _Unavailable):
        return _result('error', room_id=known_room)
