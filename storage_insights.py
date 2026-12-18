"""Read-only, bounded recording-volume diagnostics. Never a deletion gate."""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_GIB = 1024 ** 3
_MAX_SAFE_JSON = (1 << 53) - 1


@dataclass(frozen=True, slots=True)
class VolumeSample:
    total: int
    used: int
    free: int
    recordings_bytes: int
    entries_examined: int
    inventory_partial: bool


def sample_volume(root: Path, *, max_entries: int = 20_000, budget_seconds: float = .20) -> VolumeSample:
    """Sample capacity and logical file sizes, not allocated/reclaimable bytes.

    On descriptor-capable systems, descend with O_NOFOLLOW relative to an
    already-opened directory. Don't follow symlinks or walk other devices.
    A root configured as a symlink is allowed, as with recording admission.
    Any exhaustion/race/I/O failure declares the aggregate partial.
    """
    root = Path(root).resolve(strict=True)
    root_stat = root.lstat()
    if not stat.S_ISDIR(root_stat.st_mode):
        raise OSError("Recording root is not a directory")
    usage = shutil.disk_usage(root)
    deadline = time.monotonic() + budget_seconds
    size = seen = 0
    partial = False
    stop = False
    descriptor_walk = (os.name == "posix" and os.scandir in os.supports_fd
                       and os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"))
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    device = root_stat.st_dev
    counted = set()

    def same(left, right):
        return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)

    def walk(path: Path, expected, level: int, parent_fd=None):
        nonlocal size, seen, partial, stop
        if stop:
            return
        if time.monotonic() >= deadline or seen >= max_entries:
            partial = stop = True
            return
        if level >= 32:
            partial = True
            return
        fd = None
        try:
            if descriptor_walk:
                fd = os.open(path if parent_fd is None else path.name, flags, dir_fd=parent_fd)
                if not same(os.fstat(fd), expected):
                    partial = True
                    return
            elif path.resolve(strict=True) != path or not same(path.lstat(), expected):
                partial = True
                return
            with os.scandir(fd if fd is not None else path) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline or seen >= max_entries:
                        partial = stop = True
                        return
                    seen += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        partial = True
                        continue
                    if info.st_dev != device:
                        partial = True
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        walk(path / entry.name, info, level + 1, parent_fd=fd)
                        if stop:
                            return
                    elif stat.S_ISREG(info.st_mode) and entry.name != "state.json":
                        # Same inode under two names uses one set of blocks.
                        # A symlink is never counted (or followed).
                        key = (info.st_dev, info.st_ino)
                        if info.st_nlink <= 1 or key not in counted:
                            size += info.st_size
                            if info.st_nlink > 1:
                                counted.add(key)
            # On all platforms, don't present an inventory from a displaced
            # directory as complete, even if the old descriptor stayed valid.
            if not same(path.lstat(), expected):
                partial = True
        except OSError:
            partial = True
        finally:
            if fd is not None:
                os.close(fd)

    walk(root, root_stat, 0)
    if not same(root.lstat(), root_stat):
        raise OSError("Recording root changed during volume sample")
    return VolumeSample(usage.total, usage.used, usage.free, size, seen, partial)


class CaptureForecast:
    """Estimate time to reserve from sampled growth and net free-space use.

    Absence of growth is not evidence of unlimited space. Concurrent jobs'
    bytes are not added to capture progress twice: use the larger of observed
    capture growth and observed net loss of free bytes. Estimates are advisory
    and cannot account for unsampled bursts, in-flight merges or future jobs.
    """

    def __init__(self):
        self._previous: tuple[float, int, dict[str, int]] | None = None

    def observe(self, *, at: float, free: int, reserve: int, captures: Mapping[str, int],
                other_writers_active: bool = False) -> dict:
        current = {rid: size for rid, size in captures.items()
                   if type(size) is int and 0 <= size <= _MAX_SAFE_JSON}
        remaining = max(0, free - max(1, reserve))
        result = {
            "headroom_bytes": remaining,
            "active_captures": len(captures),
            "observed_captures": 0,
            "capture_bytes_per_second": None,
            "net_use_bytes_per_second": None,
            "seconds_to_reserve": 0 if not remaining else None,
            "confidence": "at_reserve" if not remaining else "insufficient_samples",
            "other_writers_active": other_writers_active,
            "warning": "reserve_reached" if not remaining else None,
        }
        if self._previous is None:
            self._previous = at, free, current
            return result
        previous_at, previous_free, previous = self._previous
        interval = at - previous_at
        if interval < 0 or interval > 180:
            self._previous = at, free, current
            return result
        # Keep the last accepted sample over fast or duplicate requests.
        if interval < 5:
            return result
        self._previous = at, free, current
        deltas = [size - previous[rid] for rid, size in current.items()
                  if rid in previous and size > previous[rid]]
        result["observed_captures"] = len(deltas)
        if not captures:
            if remaining:
                result["confidence"] = "idle"
            return result
        net = max(0, round((previous_free - free) / interval))
        rate = round(sum(deltas) / interval)
        result["capture_bytes_per_second"] = rate if deltas else None
        result["net_use_bytes_per_second"] = net
        if not remaining:
            return result
        if not deltas:
            # Net usage alone (e.g. a backup staging file or quota change)
            # isn't enough to project the active recording workload.
            result["confidence"] = "insufficient_growth"
            return result
        if rate <= 0 and net <= 0:
            return result
        result["seconds_to_reserve"] = min(_MAX_SAFE_JSON, int(remaining / max(rate, net)))
        result["confidence"] = ("low" if other_writers_active or len(deltas) != len(captures) or len(previous) != len(captures)
                                else "observed_all_captures")
        if result["seconds_to_reserve"] <= 30 * 60:
            result["warning"] = "headroom_30_minutes_or_less"
        elif remaining < _GIB:
            result["warning"] = "headroom_below_1_gib"
        return result


def retention_timestamp(recording: Mapping) -> float | int | None:
    stamp = recording.get("created_at")
    return stamp if type(stamp) in (float, int) and 0 < stamp < 10**12 else None


def cleanup_protected(recording: Mapping) -> bool:
    """Honor existing favorite and opt-in pin markers without creating a pin."""
    return bool(recording.get("is_favorite")) or any(recording.get(key) is True for key in ("is_pinned", "pinned"))


class VolumeTelemetry:
    """One cached, off-loop volume sample; never launch competing scans."""

    def __init__(self):
        self._task = None
        self._last_started = float("-inf")
        self._cache = None
        self._root = None
        self._forecast = CaptureForecast()

    async def _collect(self, root, reserve, captures, other_writers):
        try:
            volume = await asyncio.to_thread(sample_volume, root)
        except (OSError, ValueError, RuntimeError):
            return
        at = time.monotonic()
        forecast = self._forecast.observe(at=at, free=volume.free, reserve=reserve,
                                          captures=captures, other_writers_active=other_writers)
        self._cache = (root, at, volume, reserve, set(captures), forecast)

    async def get(self, root: Path, *, ttl: int, reserve: int, captures: Mapping[str, int],
                  other_writers: bool = False) -> dict:
        root = Path(root)
        cached = self._cache
        if self._root != root and (self._task is None or self._task.done()):
            self._root = root
            self._cache = cached = None
            self._last_started = float("-inf")
            self._forecast = CaptureForecast()
        now = time.monotonic()
        if (cached is None or cached[0] != root or now - cached[1] >= ttl) and self._root == root:
            if (self._task is None or self._task.done()) and now - self._last_started >= min(5, ttl):
                self._last_started = now
                self._task = asyncio.create_task(self._collect(root, reserve, dict(captures), other_writers))
            if self._task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self._task), timeout=1)
                except asyncio.TimeoutError:
                    pass
            cached = self._cache
        if cached is None or cached[0] != root or time.monotonic() - cached[1] > 180:
            return {"total": 0, "used": 0, "free": 0, "recordings_bytes": 0,
                    "available": False, "reserve_bytes": reserve, "reserve_reached": None,
                    "capture_forecast": None, "recordings_bytes_partial": True}
        _, sampled, v, sampled_reserve, sampled_ids, forecast = cached
        age = max(0, time.monotonic() - sampled)
        stale = age >= ttl
        if (stale or reserve != sampled_reserve or set(captures) != sampled_ids
                or other_writers != forecast["other_writers_active"]):
            # A projection at another threshold, with another set of writers
            # or from a stale availability reading is not a current ETA.
            forecast = None
        return {"total": v.total, "used": v.used, "free": v.free,
                "recordings_bytes": v.recordings_bytes, "inventory_entries_examined": v.entries_examined,
                "recordings_bytes_partial": v.inventory_partial, "available": True,
                "stale": stale, "sample_age_seconds": round(age, 2),
                "reserve_bytes": reserve, "reserve_reached": v.free < max(1, reserve),
                "capture_forecast": dict(forecast) if forecast is not None else None}
