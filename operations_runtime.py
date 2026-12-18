"""Bounded, privacy-safe runtime telemetry; no authority to resume jobs or delete."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps

log = logging.getLogger("streamrec.operations")


@dataclass(slots=True)
class LoopHealth:
    state: str = "starting"
    last_progress: float | None = None
    restarts: int = 0
    failures: int = 0
    last_error: str | None = None
    retry_at: float | None = None


class OperationsRuntime:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.loops: dict[str, LoopHealth] = {}
        self.lag_ms: deque[float] = deque(maxlen=256)
        self.last_write: float | None = None
        self.write_outcome = "not_observed"
        self.write_ms: deque[float] = deque(maxlen=128)
        self.worker_observation: tuple[float, str, bool] | None = None

    def note_worker(self, status: str, supports_status: bool = False) -> None:
        if status not in ("reachable", "unreachable", "socket_absent"):
            raise ValueError("Invalid worker observation")
        self.worker_observation = self.clock(), status, supports_status

    def worker_summary(self) -> dict:
        if self.worker_observation is None:
            return {"state": "not_observed", "observed_age_seconds": None, "status_v1": None}
        observed, status, version = self.worker_observation
        age = max(0., self.clock() - observed)
        return {"state": status if age <= 60 else "stale",
                "observed_age_seconds": round(age, 1),
                "status_v1": version if status == "reachable" and age <= 60 else None}

    def launch(self, name: str, run: Callable[[], Awaitable[None]]) -> asyncio.Task:
        if name in self.loops and self.loops[name].state not in ("stopped", "crash_loop"):
            raise RuntimeError("Duplicate supervisor")
        health = self.loops[name] = LoopHealth()
        return asyncio.create_task(self._supervise(name, health, run), name=f"streamrec:{name}")

    async def _supervise(self, name: str, health: LoopHealth,
                         run: Callable[[], Awaitable[None]]) -> None:
        consecutive = 0
        try:
            while True:
                started = self.clock()
                health.state, health.retry_at = "running", None
                try:
                    await run()
                    category = "unexpected_exit"
                except Exception:
                    # Never export or print exception text: provider/OS errors may
                    # include credentials, pathnames, or raw remote response bodies.
                    category = "task_error"
                if self.clock() - started >= 300:
                    consecutive = 0
                consecutive += 1
                health.failures += 1
                health.last_error = category
                if consecutive >= 6:
                    health.state = "crash_loop"
                    log.error("event=supervisor_crash_loop component=%s", name)
                    return
                delay = min(60, 2 ** consecutive)
                health.state, health.retry_at = "backoff", self.clock() + delay
                log.warning("event=supervisor_retry component=%s category=%s delay_s=%d",
                            name, category, delay)
                await asyncio.sleep(delay)
                health.restarts += 1
        finally:
            if health.state != "crash_loop":
                health.state, health.retry_at = "stopped", None

    def pulse(self, name: str) -> None:
        if name in self.loops:
            self.loops[name].last_progress = self.clock()

    async def lag_sampler(self) -> None:
        while True:
            start = self.clock()
            await asyncio.sleep(.5)
            self.lag_ms.append(max(0., (self.clock() - start - .5) * 1000))
            self.pulse("event_loop")

    def record_write(self, started: float, committed: bool) -> None:
        self.last_write = self.clock()
        self.write_outcome = "committed" if committed else "failed"
        self.write_ms.append(max(0., (self.last_write - started) * 1000))

    def track_write(self, save):
        @wraps(save)
        def observed(*args, **kwargs):
            start = self.clock()
            committed = False
            try:
                committed = save(*args, **kwargs)
                return committed
            finally:
                self.record_write(start, bool(committed))
        return observed

    @staticmethod
    def _distribution(values: deque[float]) -> dict:
        rows = sorted(values)
        stats = {"samples": len(rows)}
        for label, percentile, minimum in (("p50", .5, 1), ("p95", .95, 20), ("p99", .99, 100)):
            stats[label] = round(rows[math.ceil(len(rows) * percentile) - 1], 3) if len(rows) >= minimum else None
        return stats

    def summary(self) -> dict:
        now = self.clock()
        return {
            "schema": 1,
            "loops": {name: {
                "state": health.state,
                "progress_age_seconds": None if health.last_progress is None else round(max(0., now - health.last_progress), 1),
                "restarts": health.restarts,
                "failures": health.failures,
                "last_error": health.last_error,
                "retry_in_seconds": None if health.retry_at is None else round(max(0., health.retry_at - now), 1),
            } for name, health in self.loops.items()},
            "event_loop_lag_ms": self._distribution(self.lag_ms),
            "state_save_ms": self._distribution(self.write_ms),
            "last_state_save": self.write_outcome,
            "last_state_save_age_seconds": None if self.last_write is None else round(max(0., now - self.last_write), 1),
        }
