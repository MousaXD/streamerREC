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


class EngagementTotals:
    """Incremental roll-up of validated, ordered interval counts.

    Feed each accepted interval once, by recording/collector, never cumulative
    counters. Memory is fixed for five metrics. This is a presentation
    projection only, not proof of source authority or complete broadcasts.
    """
    def __init__(self):
        self._seconds = dict.fromkeys(METRICS, 0)
        self._totals = dict.fromkeys(METRICS, 0)
        self._peaks = dict.fromkeys(METRICS)

    def extend(self, rows):
        for row in rows:
            elapsed = row["end"] - row["start"]
            for metric in METRICS:
                n = row[metric]
                if n is None:
                    continue
                self._seconds[metric] += elapsed
                self._totals[metric] += n
                rate = n * 60 / elapsed
                old = self._peaks[metric]
                if old is None or rate > old:
                    self._peaks[metric] = rate
        return self

    def summary(self):
        result = {}
        for metric in METRICS:
            seconds = self._seconds[metric]
            total = self._totals[metric] if seconds else None
            result[metric] = {"covered_seconds": round(seconds, 3), "total": total,
                              "per_minute": total * 60 / seconds if seconds else None,
                              "peak_per_minute": self._peaks[metric]}
        return result


def summarize(rows):
    return EngagementTotals().extend(rows).summary()


def clip_windows(rows, start, end):
    # Never prorate counts for partially included intervals.
    # Translate both canonical boundaries by the same rounded offset so
    # a fully included 1-second window cannot shrink below 1 second.
    offset=round(start,3)
    return [{**r,"start":round(r["start"]-offset,3),"end":round(r["end"]-offset,3)}
            for r in rows if r["start"]>=start and r["end"]<=end]


def viewer_coverage(samples, interval):
    """Describe observation spacing without claiming durations of visibility.

    Distinguish clock/order or room discontinuities. Do not interpolate,
    backfill a missed sample, or reinterpret cumulative engagement gauges.
    """
    valid_interval = type(interval) in (int, float) and 0 < interval <= 86400
    first = last = previous = previous_room = None
    observed = gaps = breaks = measured_zero = 0
    longest = None
    for row in samples:
        if not isinstance(row, dict):
            continue
        seconds, value = row.get("seconds"), row.get("viewers")
        if (type(seconds) not in (int, float) or not 0 <= seconds <= 100*365*86400
                or type(value) is not int or not 0 <= value <= 10**12):
            continue
        room = row.get("room_id")
        delta = None if previous is None else seconds - previous
        if delta is not None:
            if delta < 0 or previous_room != room:
                breaks += 1
            elif valid_interval:
                longest = delta if longest is None else max(delta, longest)
                if delta > interval * 1.5:
                    gaps += 1
        if first is None:
            first = seconds
        previous, previous_room, last = seconds, room, seconds
        observed += 1
        measured_zero += value == 0
    return {"observations": observed, "zero_observations": measured_zero,
            "first_seconds": first, "last_seconds": last,
            "spacing_gaps": gaps if valid_interval else None,
            "longest_spacing_seconds": longest, "discontinuities": breaks}


def observed_viewer_peak(samples):
    """Fast dashboard projection: only the measured concurrent-viewer field."""
    return max((v for p in samples if isinstance(p, dict)
                and type(v := p.get("viewers")) is int and 0 <= v <= 10**12),
               default=None)
