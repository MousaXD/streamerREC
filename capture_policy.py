"""Bounded monitor and recorder policies, independent of network and storage.

The summaries produced here describe observations, never authorization to
capture a provider, merge media, publish a file, or remove a local copy.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import math
from typing import Literal

from live_features import platform_key

Evidence = Literal["verified_live", "verified_offline", "unknown", "stale", "rate_limited",
                   "session_required", "session_expired", "unavailable", "refused"]


def integer_limit(value: str | None, default: int, minimum: int, maximum: int) -> int:
    """Only absent config means default; malformed bounds never remove a cap."""
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 5:
        raise ValueError(f"Expected integer from {minimum} to {maximum}")
    result = int(value)
    if not minimum <= result <= maximum:
        raise ValueError(f"Expected integer from {minimum} to {maximum}")
    return result


def provider_group(url: str) -> str:
    return platform_key(url) or "other"


@dataclass(frozen=True, slots=True)
class DueProbe:
    channel: str
    provider: str
    due: float


def select_probes(candidates: Iterable[DueProbe], in_flight: Mapping[str, str],
                  total_limit: int, provider_limit: int) -> list[str]:
    """Choose oldest eligible channels under two budgets without queueing tasks.

    Storing provider at dispatch time (rather than rereading an edited channel)
    keeps accounting valid while a probe is winding down. Ties are deterministic.
    """
    remaining = total_limit - len(in_flight)
    if remaining <= 0:
        return []
    selected: list[str] = []
    known = set(in_flight)
    counts = Counter(in_flight.values())
    for candidate in sorted(candidates, key=lambda c: (c.due, c.channel)):
        if candidate.channel in known or counts[candidate.provider] >= provider_limit:
            continue
        selected.append(candidate.channel)
        known.add(candidate.channel)
        counts[candidate.provider] += 1
        if len(selected) == remaining:
            break
    return selected


def observation(status: str, info: Mapping) -> Evidence:
    """Classify confirmed evidence only. 401/407 alone do not prove session expiry."""
    if info.get("live_check_refused") or info.get("viewer_status") == "access_refused":
        refusal = info.get("live_check_refusal") or info.get("viewer_refusal")
        return "rate_limited" if isinstance(refusal, dict) and refusal.get("status") == 429 else "refused"
    explicit = info.get("provider_condition")
    if explicit in ("session_required", "session_expired", "unavailable", "refused"):
        return explicit
    if status == "live":
        return "verified_live"
    if status == "offline":
        return "verified_offline"
    return "unknown"


def fresh_observation(value: str | None, checked: float | None, now: float,
                      max_age: float) -> str:
    if not isinstance(checked, (int, float)) or isinstance(checked, bool) or not math.isfinite(checked):
        return "unknown"
    if not 0 <= now - checked <= max_age:
        return "stale"
    return value or "unknown"


def capture_summary(rec: Mapping, *, finalizing: bool, local: bool) -> dict:
    """Separate attempt outcome, observed progress and file availability."""
    declared = rec.get("capture_outcome")
    interruption = rec.get("capture_interruption")
    if finalizing:
        outcome = "finalizing"
    elif declared in {"restart_interrupted", "probe_unknown", "verified_offline", "no_playable_media",
                      "provider_refused", "session_required", "unavailable", "writer_needs_review"}:
        outcome = declared
    elif rec.get("storage_stop"):
        outcome = "storage_stop"
    elif interruption in {"source", "startup_timeout", "stalled"}:
        outcome = interruption
    elif rec.get("status") in {"recording", "starting"}:
        outcome = "stopping" if rec.get("stopping") else rec["status"]
    elif rec.get("status") == "error":
        outcome = "capture_error"
    elif rec.get("stopping"):
        outcome = "stopped"
    elif rec.get("status") in {"completed", "archived"}:
        outcome = "finished"
    else:
        outcome = "unknown"
    attempt = rec.get("_retry_attempt")
    last_growth = rec.get("last_media_at")
    return {"outcome": outcome, "last_media_growth_at": last_growth if type(last_growth) in (int, float)
            and math.isfinite(last_growth) and last_growth >= 0 else None,
            "exit_code": rec.get("capture_exit_code") if type(rec.get("capture_exit_code")) is int else None,
            "retry_attempt": attempt if type(attempt) is int and attempt >= 0 else 0,
            "local_media_available": bool(local),
            "has_backup_reference": bool(rec.get("backup")),
            # None explicitly denotes unmeasured, rather than no drops.
            "dropped_segments": None}


async def shared_refresh(state: dict, factory):
    """Concurrent HTTP refreshes for the *same channel object* share a result.

    One cancelled HTTP client must not cancel another's probe. The last client
    cancels unfinished work; there is no detached queue or cross-account cache.
    """
    import asyncio

    flight = state.get("refresh_flight")
    if flight is None or flight["task"].done():
        flight = {"task": asyncio.create_task(factory()), "clients": 0}
        state["refresh_flight"] = flight
    flight["clients"] += 1
    try:
        return await asyncio.shield(flight["task"])
    finally:
        flight["clients"] -= 1
        if flight["clients"] == 0:
            if state.get("refresh_flight") is flight:
                state.pop("refresh_flight")
            if not flight["task"].done():
                flight["task"].cancel()
                await asyncio.gather(flight["task"], return_exceptions=True)


WRITER_GUARD = "linux_directory_flock_v1"


def open_writer_guard(workspace):
    """Linux: pre-spawn lock inherited across recorder exec, released on exit.

    This is an extra positive writer signal, not media ownership proof. Legacy
    journals and other systems retain their pre-existing evidence requirements.
    """
    import os
    import sys
    if not sys.platform.startswith("linux"):
        return None
    import fcntl
    fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def writer_condition(workspace, journal):
    """Read-only nonblocking check after validating the private namespace."""
    import os
    import sys
    if not isinstance(journal, dict) or "writer_guard" not in journal:
        return "legacy"
    if workspace is None or not sys.platform.startswith("linux") or journal["writer_guard"] != WRITER_GUARD:
        return "unconfirmed"
    import fcntl
    try:
        fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino] != journal.get("workspace_identity"):
                return "unconfirmed"
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "writer_present"
            return "released"
        finally:
            os.close(fd)
    except OSError:
        return "unconfirmed"


@dataclass(frozen=True, slots=True, repr=False)
class ProbeRequest:
    """Private request spanning exactly one validated cookie-snapshot context."""
    url: str
    proxy: str
    cookie_path: str
    allow_fallback: bool
    viewer_only: bool
    room_id: str | None
    monitor: bool
    handoff: bool


async def dispatch_probe(request: ProbeRequest, *, is_bigo, bigo, tiktok, other):
    """One adapter per request. A denial is never retried on a second adapter."""
    if is_bigo(request.url):
        adapter = bigo
    elif platform_key(request.url) == "tiktok":
        adapter = tiktok
    else:
        adapter = other
    return await adapter(request)
