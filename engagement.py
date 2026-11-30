"""Validate and summarize measured windows from an explicitly trusted collector.

These are received event counts, not an estimate of every event on TikTok.
A collector must deduplicate messages and count completed gift streaks before
submission. Null metrics are unmeasured, never zero.
"""
import re

METRICS = ("likes", "gifts", "comments", "shares", "follows")
MAX_WINDOWS = 20000
MAX_COUNT = 10**9


def validate_windows(rows, *, duration=None, expected_room=None):
    if not isinstance(rows, list) or len(rows) > MAX_WINDOWS:
        raise ValueError("Invalid engagement history length")
    previous = -1
    room = expected_room
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"start", "end", "room_id", *METRICS}:
            raise ValueError("Invalid engagement window fields")
        start, end = row["start"], row["end"]
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not 0 <= start < end <= 100*365*86400
                or duration is not None and end > duration+2):
            raise ValueError("Engagement intervals must be non-overlapping and 1–60 seconds long")
        # Check the same millisecond boundaries that will be persisted.
        # Independent rounding of the original scaled floats can disagree
        # with round(value, 3) at half-millisecond boundaries.
        start, end = round(start, 3), round(end, 3)
        if start < previous or not 1000 <= round(end*1000)-round(start*1000) <= 60000:
            raise ValueError("Engagement intervals must be non-overlapping and 1–60 seconds long")
        identity = row["room_id"]
        if not isinstance(identity, str) or not re.fullmatch(r"[1-9][0-9]{0,29}", identity):
            raise ValueError("Invalid room identity")
        if room is not None and identity != room:
            raise ValueError("Engagement room changed")
        room = identity
        counts = {metric: row[metric] for metric in METRICS}
        if all(n is None for n in counts.values()) or any(
                n is not None and (type(n) is not int or not 0 <= n <= MAX_COUNT)
                for n in counts.values()):
            raise ValueError("Invalid or entirely unmeasured engagement counts")
        result.append({"start": start, "end": end, "room_id": room, **counts})
        previous = end
    return result


def summarize(rows):
    stats = {}
    for metric in METRICS:
        measured = [r for r in rows if r[metric] is not None]
        seconds = sum(r["end"]-r["start"] for r in measured)
        total = sum(r[metric] for r in measured)
        peak = max(measured, key=lambda r:r[metric]*60/(r["end"]-r["start"]), default=None)
        stats[metric] = {"covered_seconds":round(seconds,3),
                         "total":total if measured else None,
                         "per_minute":total*60/seconds if seconds else None,
                         "peak_per_minute":peak[metric]*60/(peak["end"]-peak["start"]) if peak else None}
    return stats


def clip_windows(rows, start, end):
    # Never prorate counts for partially included intervals.
    # Translate both canonical boundaries by the same rounded offset so
    # a fully included 1-second window cannot shrink below 1 second.
    offset=round(start,3)
    return [{**r,"start":round(r["start"]-offset,3),"end":round(r["end"]-offset,3)}
            for r in rows if r["start"]>=start and r["end"]<=end]
