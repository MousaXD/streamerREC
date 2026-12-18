"""Bounded advisory events; never a data, authority, or mutation channel."""
import asyncio
import time

from fastapi.responses import StreamingResponse


class DashboardEvents:
    """Single ASGI event-loop owner. A busy reader cannot accumulate a queue."""
    # Uvicorn drains HTTP responses before entering lifespan shutdown.
    # Leave the 40s container grace period available for monitor cancellation
    # (5s), recording finalization (25s) and flushing the last snapshot.
    def __init__(self, max_clients=8, interval=2, heartbeat=4, lifetime=6):
        self.max_clients = max_clients
        self.interval = interval
        self.heartbeat = heartbeat
        self.lifetime = lifetime
        self.active = 0

    def response(self, authorized, revision):
        if self.active >= self.max_clients:
            return None
        self.active += 1
        return _LeasedStream(self, self.events(authorized, revision))

    async def events(self, authorized, revision):
        # No client-supplied cursor: every (re)connection invalidates the
        # old view, including after process restart and lost notifications.
        previous = object()
        last = time.monotonic()
        deadline = last + self.lifetime
        while time.monotonic() < deadline:
            if not authorized():
                yield b"event: session-end\ndata: {}\n\n"
                return
            current = revision()
            now = time.monotonic()
            if previous != current:
                previous = current
                yield b"event: invalidate\ndata: {}\n\n"
                last = now
            elif now - last >= self.heartbeat:
                yield b": keepalive\n\n"
                last = now
            await asyncio.sleep(max(0, min(self.interval, deadline - time.monotonic())))

        yield b"event: renew\ndata: {}\n\n"


class _LeasedStream(StreamingResponse):
    def __init__(self, pool, body):
        self.pool = pool
        super().__init__(body, media_type="text/event-stream", headers={
            "Cache-Control": "private, no-store", "X-Accel-Buffering": "no",
        })

    async def __call__(self, scope, receive, send):
        try:
            # Includes stalled sends. Also bounds the life of an abandoned
            # tab and forces periodically renewed HTTP authentication.
            async with asyncio.timeout(self.pool.lifetime + 1):
                await super().__call__(scope, receive, send)
        except TimeoutError:
            # If a send is stalled, don't start another unbounded send.
            return
        finally:
            self.pool.active -= 1
