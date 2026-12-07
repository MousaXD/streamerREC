"""Offline lifecycle tests for the fixed-target TCP relay."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import ingress


class FixtureWriter:
    def __init__(self):
        self.data = bytearray()
        self.eof = asyncio.Event()
        self.closed = asyncio.Event()
        self.transport = Mock()
        self.drain = AsyncMock()
        self.wait_closed = AsyncMock()

    def write(self, data):
        self.data.extend(data)

    def can_write_eof(self):
        return True

    def write_eof(self):
        self.eof.set()

    def close(self):
        self.closed.set()


class IngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client_reader = asyncio.StreamReader()
        self.client_writer = FixtureWriter()
        self.upstream_reader = asyncio.StreamReader()
        self.upstream_writer = FixtureWriter()
        connect = patch.object(ingress.asyncio, 'open_connection', new_callable=AsyncMock,
                               return_value=(self.upstream_reader, self.upstream_writer))
        self.connect = connect.start()
        self.addCleanup(connect.stop)

    async def relay(self):
        await ingress.relay(self.client_reader, self.client_writer)

    async def test_upstream_eof_releases_relay_with_idle_client(self):
        self.upstream_reader.feed_data(b'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n')
        self.upstream_reader.feed_eof()
        await asyncio.wait_for(self.relay(), 1)
        self.assertTrue(self.client_writer.closed.is_set())
        self.assertTrue(self.upstream_writer.closed.is_set())
        self.assertTrue(self.client_writer.eof.is_set())
        self.assertFalse(self.client_reader.at_eof())

    async def test_half_close_preserves_request_and_response_bytes(self):
        request = (b'POST /fixture%2Fpart?mode=test HTTP/1.1\r\nHost: fixture.local\r\n'
                   b'Range: bytes=0-3\r\nContent-Length: 70000\r\n\r\n' + b'x' * 70000)
        response = b'HTTP/1.1 206 Partial Content\r\nContent-Length: 4\r\n\r\n\x00\x01\x02\xff'
        self.client_reader.feed_data(request)
        self.client_reader.feed_eof()
        task = asyncio.create_task(self.relay())
        try:
            await asyncio.wait_for(self.upstream_writer.eof.wait(), 1)
            self.assertFalse(task.done())
            self.assertEqual(self.upstream_writer.data, request)
            self.upstream_reader.feed_data(response)
            self.upstream_reader.feed_eof()
            await asyncio.wait_for(task, 1)
            self.assertEqual(self.client_writer.data, response)
            self.connect.assert_awaited_once_with(ingress.UPSTREAM, ingress.PORT)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_completely_idle_peers_are_closed(self):
        with patch.object(ingress, 'IDLE_TIMEOUT', 0.01):
            await asyncio.wait_for(self.relay(), 1)
        self.assertTrue(self.client_writer.closed.is_set())
        self.assertTrue(self.upstream_writer.closed.is_set())

    async def test_stalled_write_is_bounded(self):
        self.client_reader.feed_data(b'fixture')
        blocked = asyncio.Event()
        self.upstream_writer.drain.side_effect = blocked.wait
        with patch.object(ingress, 'WRITE_TIMEOUT', 0.01):
            await asyncio.wait_for(self.relay(), 1)
        self.assertTrue(self.client_writer.closed.is_set())
        self.assertTrue(self.upstream_writer.closed.is_set())
        self.upstream_writer.drain.assert_awaited_once()

    async def test_cancellation_closes_both_connections(self):
        self.client_reader.feed_data(b'fixture')
        entered = asyncio.Event()
        blocked = asyncio.Event()

        async def drain():
            entered.set()
            await blocked.wait()

        self.upstream_writer.drain.side_effect = drain
        task = asyncio.create_task(self.relay())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertTrue(self.client_writer.closed.is_set())
            self.assertTrue(self.upstream_writer.closed.is_set())
            self.client_writer.wait_closed.assert_awaited_once()
            self.upstream_writer.wait_closed.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_stalled_close_does_not_delay_closing_other_peer(self):
        blocked = asyncio.Event()

        async def wait_closed():
            self.assertTrue(self.upstream_writer.closed.is_set())
            await blocked.wait()

        self.client_writer.wait_closed.side_effect = wait_closed
        self.upstream_reader.feed_eof()
        with patch.object(ingress, 'CLOSE_TIMEOUT', 0.01):
            await asyncio.wait_for(self.relay(), 1)
        self.client_writer.transport.abort.assert_called_once()
        self.upstream_writer.wait_closed.assert_awaited_once()
