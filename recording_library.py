"""Account-first recording library and actual media-duration measurement."""
from __future__ import annotations

import asyncio
import hashlib
import heapq
from itertools import chain, islice
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

MEDIA_SUFFIXES = frozenset({'.mp4', '.mkv', '.ts', '.mp3', '.flv', '.webm', '.m4a', '.aac', '.mov', '.ogg', '.opus', '.wav', '.m4v'})
FINISHED = frozenset({'completed', 'archived', 'error'})


def valid_mounted_identity(value):
    """Legacy stat identity or a stat identity bound to a persistent vault marker."""
    if not isinstance(value, dict):
        return False
    fields = set(value)
    if fields not in ({'device','inode'}, {'device','inode','mount_id','marker'}):
        return False
    if any(type(value[key]) is not int or value[key] < 0 for key in ('device','inode')):
        return False
    return ('marker' not in value or
            (type(value['mount_id']) is int and value['mount_id'] > 0
             and isinstance(value['marker'], str) and re.fullmatch(r'[0-9a-f]{64}', value['marker']) is not None))


def same_persistent_mount(previous, current):
    """A durable authorization, never a substitute for per-operation stat checks."""
    return (valid_mounted_identity(previous) and valid_mounted_identity(current)
            and 'marker' in previous and 'marker' in current
            and previous['marker'] == current['marker'])


def media_duration(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and 0 < n < 100 * 365 * 86400 else None


async def probe_duration(path: Path) -> float | None:
    """Probe local media only, never a URL or a playlist; bound process lifetime."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            'ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
            '-format_whitelist', 'mov,matroska,webm,mpegts,flv,mp3,aac,ogg,wav',
            '-show_entries', 'format=duration', '-of', 'json', str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        if proc.returncode == 0:
            return media_duration(json.loads(stdout).get('format', {}).get('duration'))
    except (OSError, ValueError, TypeError, asyncio.TimeoutError):
        pass
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except (ProcessLookupError, OSError):
                pass
    return None


def _identity(platform: str, url: str, fallback: str) -> str:
    # Group re-added channels by their original account URL. Preserve the query
    # for generic sources: it may be the only channel identifier.
    try:
        p = urlsplit(url)
        host = (p.hostname or '').lower().rstrip('.')
        if host and p.scheme in ('http', 'https'):
            path = p.path.rstrip('/') or '/'
            if platform.lower() == 'tiktok' and path.startswith('/@'):
                path = '/@' + path.split('/')[1][1:].lower() + '/live'
                host = 'www.tiktok.com'
                url = urlunsplit(('https', host, path, '', ''))
            elif platform.lower() == 'bigo' and host in ('www.bigo.tv', 'bigo.tv'):
                url = urlunsplit(('https', 'www.bigo.tv', path, '', ''))
            else:
                url = urlunsplit((p.scheme, p.netloc.lower(), path, p.query, ''))
        else:
            url = fallback
    except (ValueError, TypeError):
        url = fallback
    return hashlib.sha256((platform.lower() + '\0' + url).encode()).hexdigest()[:24]


def broadcast_key(record):
    """Conservatively associate TikTok fragments with the same observed room.
    No time-proximity guessing, no cross-creator merge, and no clip grouping.
    """
    if record.get('is_clip') or record.get('clip_duration_seconds') is not None:
        return None
    url=record.get('url')
    if not isinstance(url,str) or str(record.get('platform','')).lower()!='tiktok':
        return None
    try:
        parsed=urlsplit(url)
        if parsed.hostname not in ('tiktok.com','www.tiktok.com') or not re.fullmatch(r'/@[A-Za-z0-9_.]{1,64}(?:/live)?/?',parsed.path):
            return None
    except ValueError:
        return None
    rooms=set()
    for sample in chain(record.get('viewer_samples',[]),record.get('like_samples',[])):
        room=sample.get('room_id')
        if isinstance(room,str) and re.fullmatch(r'[1-9][0-9]{0,29}',room):
            rooms.add(room)
    if len(rooms)!=1:
        return None
    account=_identity('TikTok',url,'')
    return hashlib.sha256((account+'\0'+next(iter(rooms))).encode()).hexdigest()[:24]


def _fallback_name(url: str, default: str) -> str:
    try:
        p = urlsplit(url)
        parts = [x for x in p.path.split('/') if x]
        return (parts[0] if parts else p.hostname) or default
    except (ValueError, TypeError):
        return default


def new_capture_outcomes():
    """Counts, not guessed lost broadcasts. Computed from existing rows only."""
    return {"terminal_started": 0, "completed_with_media": 0, "error_with_media": 0,
            "terminal_without_media": 0, "unclassified_pre_start": 0,
            "recent_peak": None, "previous_peak": None,
            "recent_sampled_files": 0, "previous_sampled_files": 0}


def note_capture_outcome(history, record, has_media, peak, as_of_day):
    """One update per non-clip terminal row; no I/O or retained row history.

    The comparison uses two complete UTC 7-day periods, excluding today.
    A segment is one recording file, not a unique/potential live broadcast.
    """
    if record.get("is_clip") or record.get("clip_duration_seconds") is not None:
        return
    status = record.get("status")
    if status not in ("error", "completed", "archived"):
        return
    started = record.get("started_at") or record.get("media_started_at")
    if not has_media and not (type(started) in (int, float) and 0 < started < 1e12):
        history["unclassified_pre_start"] += 1
        return
    history["terminal_started"] += 1
    key = ("terminal_without_media" if not has_media else
           "error_with_media" if status == "error" else "completed_with_media")
    history[key] += 1
    created = record.get("created_at")
    if (has_media and peak is not None and type(created) in (int, float)
            and 0 <= created < 1e12):
        days_ago = as_of_day - int(created // 86400)
        period = "recent" if 1 <= days_ago <= 7 else "previous" if 8 <= days_ago <= 14 else None
        if period:
            history[period+"_sampled_files"] += 1
            prior = history[period+"_peak"]
            history[period+"_peak"] = peak if prior is None else max(prior, peak)


def build_library(channels: dict, recordings: dict, media_exists=None, *, local_exists=None) -> tuple[list, dict]:
    """Return compact groups and account->recordings index (no large logs).

    When only local_exists is supplied, admit local media or a backup receipt
    from one fresh filesystem observation per finished recording.
    """
    groups, members = {}, {}

    def group(platform, url, fallback, name='', handle='', monitored=False):
        platform = str(platform or 'Unknown')
        key = _identity(platform, url or '', str(fallback))
        if key not in groups:
            groups[key] = {'id': key, 'platform': platform, 'name': name or handle or _fallback_name(url or '', 'Unknown account'),
                           'handle': handle or _fallback_name(url or '', ''), 'monitoring': False,
                           'recordings': 0, 'live_recordings': 0, 'clips': 0, 'duration_seconds': 0.0,
                           'unknown_durations': 0, 'bytes': 0, 'local_bytes': 0, 'backup_only': 0, 'latest_at': None, 'peak_viewers': None, 'live_peak_viewers': None,
                           'sampled_live_recordings': 0, 'live_viewer_samples': 0, 'known_live_seconds': 0.0,
                           'unknown_live_durations': 0, 'identified_broadcasts': 0, 'unidentified_live_recordings': 0}
            members[key] = []
        g = groups[key]
        if monitored:
            g['monitoring'] = True
        return g

    outcomes = {}
    as_of_day = int(time.time() // 86400)
    broadcast_ids = {}
    channel_groups = {}
    for cid, c in channels.items():
        g = group(c.get('platform'), c.get('url'), cid, c.get('display_name'), c.get('username'), c.get('monitoring', True))
        channel_groups[cid] = g['id']
    for rid, r in recordings.items():
        if r.get('status') not in FINISHED:
            continue
        cid = r.get('channel_id')
        gid = channel_groups.get(cid)
        if gid is None or (r.get('url') and r.get('platform')):
            gid = _identity(str(r.get('platform') or 'Unknown'),r.get('url') or '',str(cid or rid))
        g = groups.get(gid)
        if media_exists is None:
            local = bool(local_exists(r))
            admitted = local or bool(r.get('backup'))
        else:
            admitted = bool(media_exists(r))
            local = bool(local_exists(r)) if admitted and local_exists else admitted
        if not admitted:
            if gid not in outcomes:
                outcomes[gid] = new_capture_outcomes()
            note_capture_outcome(outcomes[gid], r, False, None, as_of_day)
            continue
        if g is None:
            g = group(r.get('platform'), r.get('url'), cid or rid, r.get('account_display_name'), r.get('account_username'))
        members[g['id']].append(r)
        g['recordings'] += 1
        is_clip=bool(r.get('is_clip') or r.get('clip_duration_seconds') is not None)
        if is_clip:
            g['clips'] += 1
        else:
            g['live_recordings'] += 1
        peak = None
        observed = 0
        for sample in r.get('viewer_samples', []):
            n = sample.get('viewers')
            if type(n) is int and n >= 0:
                observed += 1
                peak = n if peak is None else max(peak, n)
        if peak is not None:
            g['peak_viewers'] = max(g['peak_viewers'] or 0, peak)
        if gid not in outcomes:
            outcomes[gid] = new_capture_outcomes()
        note_capture_outcome(outcomes[gid], r, True, peak, as_of_day)
        duration = media_duration(r.get('duration_seconds'))
        if not is_clip:
            key=broadcast_key(r)
            if key:
                broadcast_ids.setdefault(g['id'],set()).add(key)
            else:
                g['unidentified_live_recordings']+=1
            if duration is None: g['unknown_live_durations']+=1
            else: g['known_live_seconds']+=duration
            if observed:
                g['sampled_live_recordings']+=1
                g['live_viewer_samples']+=observed
                g['live_peak_viewers']=max(g['live_peak_viewers'] or 0,peak)
        if duration is None:
            g['unknown_durations'] += 1
        else:
            g['duration_seconds'] += duration
        if not local and r.get('backup'):
            g['backup_only'] += 1
        size = r.get('bytes') if local or not r.get('backup') else r['backup'].get('bytes')
        if isinstance(size, (int, float)) and not isinstance(size, bool) and math.isfinite(size) and size >= 0:
            g['bytes'] += size
            if local: g['local_bytes'] += size
        created = r.get('created_at') or 0
        g['latest_at'] = max(g['latest_at'] or 0, created)
    rows = sorted(groups.values(), key=lambda g: (g['platform'].casefold(), -(g['latest_at'] or 0), g['name'].casefold()))
    for g in rows:
        g['capture_outcomes'] = outcomes.get(g['id']) or new_capture_outcomes()
        g['capture_outcomes']['as_of_utc_day'] = as_of_day
        g['duration_seconds'] = round(g['duration_seconds'], 3)
        g['known_live_seconds'] = round(g['known_live_seconds'],3)
        g['identified_broadcasts'] = len(broadcast_ids.get(g['id'],set()))
    return rows, members


LIBRARY_PAGE_SIZE = 48
MAX_LIBRARY_PAGE_SIZE = 100
LIBRARY_SORTS = frozenset({'recent', 'peak', 'played', 'duration', 'broadcast'})


def _query_number(value, default=0):
    # Avoid float conversion of arbitrary-sized integers or malformed state.
    return value if type(value) in (int, float) and -1e18 <= value <= 1e18 else default


def _query_labels(record, field):
    labels = record.get(field)
    if not isinstance(labels, list):
        return ()
    return tuple(label for label in labels if isinstance(label, str) and label)


def _query_peak(record):
    # Ranking needs only the observed maximum, not a full viewer summary.
    samples = record.get('viewer_samples')
    if isinstance(samples, list):
        return max((s['viewers'] for s in samples if isinstance(s, dict)
                    and type(s.get('viewers')) is int and 0 <= s['viewers'] <= 1e18),
                   default=-1)
    summary = record.get('viewer_summary')
    return _query_number(summary.get('peak_viewers'), -1) if isinstance(summary, dict) else -1


def _query_duration(record):
    metadata = record.get('media_metadata')
    for value in (metadata.get('duration_seconds') if isinstance(metadata, dict) else None,
                  record.get('media_duration_seconds')):
        # Match the browser's Number.isFinite check for nested metadata.
        if type(value) in (int, float) and 0 < value < 100 * 365 * 86400:
            return value
    duration = media_duration(record.get('duration_seconds'))
    return duration if duration is not None else -1


def query_library(rows, *, q='', tag='', collection='', day_start=None, day_end=None,
                  sort='recent', page=0, page_size=LIBRARY_PAGE_SIZE, display_name=None):
    """Filter/sort/page a pre-scoped iterable of recording dicts without mutation.

    Date bounds are epoch seconds [day_start, day_end), calculated from local
    midnight by the client. Facets describe the entire eligible scope, not
    merely the filtered page. Broadcast groups are ordered by their newest
    matching member; counts include all matching members across pages.
    The caller serializes only the returned page of original record objects.
    """
    if (type(page) is not int or page < 0 or type(page_size) is not int
            or not 1 <= page_size <= MAX_LIBRARY_PAGE_SIZE):
        raise ValueError('Invalid library page')
    if not isinstance(sort, str) or sort not in LIBRARY_SORTS:
        raise ValueError('Invalid library sort')
    if any(not isinstance(value, str) or len(value) > limit
           for value, limit in ((q, 256), (tag, 64), (collection, 64))):
        raise ValueError('Invalid library filter')
    if (day_start is None) != (day_end is None) or (
            day_start is not None and (
                type(day_start) not in (int, float) or type(day_end) not in (int, float)
                or not -1e12 <= day_start < day_end <= 1e12)):
        raise ValueError('Invalid library date bounds')

    # Preserve the existing browser's lowercase substring matching rather
    # than changing its semantics with accent stripping or case folding.
    needle = q.lower()
    tags, collections = set(), set()
    total = 0
    def matches():
        nonlocal total
        for record in rows:
            row_tags = _query_labels(record, 'tags')
            row_collections = _query_labels(record, 'collections')
            tags.update(row_tags)
            collections.update(row_collections)
            if day_start is not None and not day_start <= _query_number(record.get('created_at')) < day_end:
                continue
            if tag and tag not in row_tags or collection and collection not in row_collections:
                continue
            if needle:
                name = display_name(record) if display_name is not None else (
                    record.get('channel_display_name') or record.get('account_display_name'))
                searchable = (record.get('filename'), name, record.get('account_username'),
                              record.get('platform'), record.get('stream_title'), *row_tags, *row_collections)
                if needle not in ' '.join(value if isinstance(value, str) else ''
                                          for value in searchable).lower():
                    continue
            total += 1
            yield record

    def recent_key(record):
        # IDs break timestamp ties deterministically across calls and pages.
        return -_query_number(record.get('created_at')), str(record.get('id', ''))

    if sort == 'peak':
        rank = lambda row: (-_query_peak(row), *recent_key(row))
    elif sort == 'played':
        rank = lambda row: (-_query_number(row.get('last_played_at')), *recent_key(row))
    elif sort == 'duration':
        rank = lambda row: (-_query_duration(row), *recent_key(row))
    else:
        rank = recent_key
    # Consume once: exact totals/facets across all rows, stable tie behavior
    # identical to sorted(), but keep only the needed prefix on early pages.
    # Broadcast ranking needs complete groups. Deep offsets use TimSort rather
    # than retaining a large prefix; both paths clamp out-of-range pages as before.
    take = (page + 1) * page_size
    if sort == 'recent' and take <= 2048:
        # Recordings usually arrive oldest first, the worst order for a
        # smallest-k heap. Sort bounded runs and retain only the prefix.
        # Earlier matches stay first on ties, even across run boundaries.
        remaining = matches()
        matching = []
        while batch := list(islice(remaining, 4096)):
            matching.extend(batch)
            matching.sort(key=rank)
            del matching[take:]
    elif sort != 'broadcast' and take <= 2048:
        # Peak and duration can be expensive to compute. Rank each row once.
        matching = heapq.nsmallest(take, matches(), key=rank)
    else:
        matching = sorted(matches(), key=rank)

    broadcast_counts = {}
    group_keys = {}
    if sort == 'broadcast':
        groups = {}
        for record in matching:
            key = broadcast_key(record)
            # Every unidentified recording is a separate group, even if
            # timestamps or creator names are identical.
            key = key if key is not None else 'single:' + str(record.get('id', ''))
            groups.setdefault(key, []).append(record)
            group_keys[id(record)] = key
        matching = [record for group in groups.values() for record in group]
        broadcast_counts = {key: len(group) for key, group in groups.items()}

    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages - 1)
    result = matching[page * page_size:(page + 1) * page_size]
    if broadcast_counts:
        # Do not send a potentially large group map when only one page is
        # returned. Counts themselves still span the full filtered scope.
        keys = {group_keys[id(row)] for row in result}
        broadcast_counts = {key: broadcast_counts[key] for key in keys}
    label_key = lambda label: (label.casefold(), label)
    return {'recordings': result, 'total': total, 'page': page, 'page_size': page_size,
            'pages': pages, 'facets': {'tags': sorted(tags, key=label_key),
                                      'collections': sorted(collections, key=label_key)},
            'broadcast_counts': broadcast_counts}
