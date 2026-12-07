"""A fixed-target TCP relay for publishing the isolated local dashboard.

No HTTP forwarding destinations are accepted from clients. The only upstream
is the recorder on the private Compose network. Preserve HTTP bodies, ranges,
streaming responses and Host headers without inspecting credentials.
"""
import asyncio

UPSTREAM = 'streamrec'
PORT = 8080
MAX_CONNECTIONS = 64
# Allow slow backup range reads (which can take up to five minutes), but do
# not let a completely idle or non-reading peer hold a relay slot forever.
IDLE_TIMEOUT = 600
WRITE_TIMEOUT = 120
CLOSE_TIMEOUT = 5


async def copy(reader, writer, activity):
    while data := await reader.read(65536):
        writer.write(data)
        async with asyncio.timeout(WRITE_TIMEOUT):
            await writer.drain()
        activity()
    if writer.can_write_eof():
        writer.write_eof()


async def close_connections(*connections):
    connections = [connection for connection in connections if connection is not None]
    for connection in connections:
        connection.close()
    try:
        async with asyncio.timeout(CLOSE_TIMEOUT):
            await asyncio.gather(*(connection.wait_closed() for connection in connections),
                                 return_exceptions=True)
    except asyncio.TimeoutError:
        for connection in connections:
            connection.transport.abort()
    except asyncio.CancelledError:
        for connection in connections:
            connection.transport.abort()
        raise


async def relay(reader, writer):
    upstream = None
    tasks = []
    try:
        async with asyncio.timeout(5):
            upstream_reader, upstream = await asyncio.open_connection(UPSTREAM, PORT)
        loop = asyncio.get_running_loop()
        last_activity = loop.time()

        def activity():
            nonlocal last_activity
            last_activity = loop.time()

        upload = asyncio.create_task(copy(reader, upstream, activity))
        download = asyncio.create_task(copy(upstream_reader, writer, activity))
        tasks = [upload, download]
        pending = set(tasks)
        while download in pending:
            remaining = IDLE_TIMEOUT - (loop.time() - last_activity)
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(pending, timeout=remaining,
                                               return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            # A client FIN may precede its response. An upstream FIN means
            # no further HTTP response is possible; stop the idle upload too.
    except (OSError, asyncio.TimeoutError):
        pass
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await close_connections(writer, upstream)


async def main():
    slots = asyncio.Semaphore(MAX_CONNECTIONS)

    async def handle(reader, writer):
        if slots.locked():
            await close_connections(writer)
            return
        async with slots:
            await relay(reader, writer)

    server = await asyncio.start_server(handle, '0.0.0.0', PORT, limit=65536)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(main())
