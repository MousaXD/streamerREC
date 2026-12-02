"""TikTok concurrent viewers without resolving playable video formats.

The pinned yt-dlp 2026.11.23 TikTokLiveIE uses the room-info endpoint,
status 2 and user_count (or liveRoomStats.userCount). Its profile and
live-page room-ID paths are used here as well. Never use total views,
popularity or Streamlink's streamId as a room ID.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from live_features import viewer_count, VIEWER_REFUSAL_CODES

_ROOM_INFO = 'https://webcast.tiktok.com/webcast/room/info'
_SOURCE = 'tiktok-room-info'
_MAX_BODY = 4 * 1024 * 1024
_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:157.0) Gecko/20100101 Firefox/157.0'
_USER_ROOM = 'https://www.tiktok.com/api-live/user/room'
_USER_ROOM_SOURCE = 'tiktok-user-room'
_logger = logging.getLogger('streamrec.tiktok_viewers')
_trace = ContextVar('tiktok_viewer_probe_trace', default=None)
_CURL_WRITE_OUT = ('%{stderr}%{http_code} %{http_connect} '
                   '%{time_connect} %{time_appconnect} %{time_starttransfer}\n')


@contextmanager
def viewer_probe_diagnostics(enabled: bool):
    """Correlate the stages of an existing check without recording its target."""
    if not enabled or os.environ.get('STREAMREC_VIEWER_DIAGNOSTICS') != '1':
        yield
        return
    token = _trace.set(uuid4().hex)
    try:
        yield
    finally:
        _trace.reset(token)


def _diagnostic(event, **fields):
    if trace := _trace.get():
        _logger.info('TikTok viewer %s', json.dumps({'event': event, 'trace': trace, **fields}))


def note_viewer_observation(result):
    if _trace.get() is None:
        return
    now = time.time()
    observed = result.get('observed_at')
    verified = result.get('verified_room_observed_at')
    _diagnostic('observation', live_status=result.get('live_check_status', 'unknown'),
                viewer_status=result.get('viewer_status', 'missing'),
                source=result.get('viewer_source'), viewer_observed=result.get('viewer_count') is not None,
                room_verified=verified is not None,
                room_observation_age_ms=round((now - verified) * 1000) if verified is not None else None,
                status_age_ms=round((now - observed) * 1000) if observed is not None else None)


def note_viewer_extractor(started_at, started, proc, status, refusal):
    _diagnostic('request', stage='extractor', started_at=round(started_at, 3),
                duration_ms=round((time.monotonic() - started) * 1000),
                child_started=proc is not None, exit_code=proc.returncode if proc is not None else None,
                outcome='access_refused' if refusal else status,
                refusal_status=refusal['status'] if refusal else None)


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
            raw=await _get(endpoint,proxy,cookie_path,'https://www.tiktok.com/@'+handle+'/live',stage='user_room')
            return parse_user_room(json.loads(raw),handle,expected)
    except _AccessRefused as exc:
        return {**_result('access_refused',room_id=expected),'viewer_source':_USER_ROOM_SOURCE,
                'viewer_refusal':exc.diagnostic('user_room')}
    except TimeoutError:
        return {**_result('timeout',room_id=expected),'viewer_source':_USER_ROOM_SOURCE}
    except (OSError,ValueError,RecursionError,_Unavailable):
        return {**_result('unavailable',room_id=expected),'viewer_source':_USER_ROOM_SOURCE}


def _curl_outcome(raw):
    fields = raw.split()
    statuses = [int(value) if re.fullmatch(rb'[0-9]{3}', value) else None for value in fields[:2]]
    http, connect = statuses if len(statuses) == 2 else (None, None)
    if connect in VIEWER_REFUSAL_CODES:
        refusal = _AccessRefused('proxy_connect' if http is not None else 'unknown', connect)
    elif http in VIEWER_REFUSAL_CODES:
        refusal = _AccessRefused('upstream_http' if connect is not None and http != 407 else 'unknown', http)
    elif len(statuses) == 1 and statuses[0] in VIEWER_REFUSAL_CODES:
        refusal = _AccessRefused('unknown', statuses[0])
    else:
        refusal = None
    timings = {}
    if len(fields) == 5 and all(re.fullmatch(rb'[0-9]{1,3}\.[0-9]{6}', x) for x in fields[2:]):
        for name, value in zip(('tcp_ms', 'tls_ms', 'first_byte_ms'), fields[2:]):
            seconds = float(value)
            timings[name] = round(seconds * 1000) if seconds else None
    return http or None, connect or None, refusal, timings


async def _get(url: str, proxy: str, cookie_path: str, referer: str, *, stage: str) -> bytes:
    # Fixed HTTPS destinations only; no redirects, curl configuration or raw
    # responses/errors in logs. Respect the same isolated proxy/cookie snapshot
    # as the caller's other probes.
    args = ['curl', '-q', '--silent', '--fail', '--proto', '=https',
            '--connect-timeout', '5', '--max-time', '8', '--max-filesize', str(_MAX_BODY),
            '--user-agent', _USER_AGENT, '--referer', referer,
            '--write-out', _CURL_WRITE_OUT]
    if proxy:
        args += ['--proxy', proxy, '--noproxy', '']
    if cookie_path:
        args += ['--cookie', cookie_path]
    started_at = time.time()
    started = time.monotonic()
    proc = code = http = connect = None
    timings = {}
    outcome = 'unavailable'
    try:
        proc = await asyncio.create_subprocess_exec(*args, '--', url,
                                                   stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE)
        body = bytearray()
        while chunk := await proc.stdout.read(65536):
            body.extend(chunk)
            if len(body) > _MAX_BODY:
                outcome = 'body_too_large'
                raise _Unavailable()
        code = await proc.wait()
        http, connect, refusal, timings = _curl_outcome(await proc.stderr.read(96))
        # Explicit refusals take precedence even if curl also timed out or
        # exited successfully after receiving the response.
        if refusal:
            outcome = 'access_refused'
            raise refusal
        if code == 28:  # curl's operation timeout
            outcome = 'timeout'
            raise TimeoutError()
        if code != 0 or http is None or not 200 <= http < 300:
            raise _Unavailable()
        outcome = 'received'
        return bytes(body)
    except asyncio.CancelledError:
        outcome = 'cancelled'
        raise
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain a killed child's pipe before leaving the caller's scoped
            # cookie snapshot. Cancellation must not leave a probe running.
            await proc.communicate()
        _diagnostic('request', stage=stage, started_at=round(started_at, 3),
                    duration_ms=round((time.monotonic() - started) * 1000),
                    http_status=http, proxy_connect_status=connect,
                    curl_exit=proc.returncode if proc is not None else None,
                    proxy_configured=bool(proxy), cookie_snapshot=bool(cookie_path),
                    child_started=proc is not None, outcome=outcome, **timings)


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
                        body = await _get(page, proxy, cookie_path, live_page, stage=stage)
                        known_room = room_id_from_page(body, handle)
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
            body = await _get(endpoint, proxy, cookie_path, live_page, stage=stage)
            return parse_room_viewers(json.loads(body), known_room)
    except TimeoutError:
        return _result('timeout', room_id=known_room)
    except _AccessRefused as exc:
        return {**_result('access_refused', room_id=known_room), 'viewer_refusal': exc.diagnostic(stage)}
    except (OSError, ValueError, RecursionError, _Unavailable):
        return _result('error', room_id=known_room)
