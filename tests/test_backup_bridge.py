"""Synthetic interruption tests for the one-shot backup socket protocol."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backup_bridge


class BackupBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture=tempfile.TemporaryDirectory(prefix='streamrec-bridge-')
        self.addCleanup(self.fixture.cleanup)
        self.socket=Path(self.fixture.name)/'worker.sock'
        patcher=patch.object(backup_bridge,'SOCKET',self.socket)
        patcher.start();self.addCleanup(patcher.stop)
        self.peers=[]

    async def listen(self,handler):
        async def peer(reader,writer):
            self.peers.append(writer)
            try:await handler(reader,writer)
            finally:writer.transport.abort()
        server=await asyncio.start_unix_server(peer,path=str(self.socket))
        self.addAsyncCleanup(self.close_server,server)

    async def close_server(self,server):
        server.close()
        for writer in self.peers:writer.transport.abort()
        await server.wait_closed()

    async def test_valid_response_and_worker_error(self):
        async def handler(reader,writer):
            request=json.loads(await reader.readline())
            response={'ok':True,'fixture':1} if request['op']=='ping' else {'ok':False,'error':'worker fixture error'}
            writer.write(json.dumps(response).encode()+b'\n');await writer.drain()
        await self.listen(handler)
        self.assertEqual(await backup_bridge.call_backup('ping'),{'ok':True,'fixture':1})
        with self.assertRaisesRegex(RuntimeError,'worker fixture error'):
            await backup_bridge.call_backup('verify')

    async def test_incomplete_or_invalid_response_is_not_success(self):
        responses=iter((b'{"ok":true}',b'[]\n',b'{"ok":"true"}\n',
                        b'{"ok":false,"ok":true}\n',
                        b'{"ok":true,"nested":{"size":1,"size":2}}\n',
                        b'{"ok":true,"size":NaN}\n',
                        b'{"ok":true,"size":1e999}\n'))
        async def handler(reader,writer):
            await reader.readline()
            writer.write(next(responses));await writer.drain()
        await self.listen(handler)
        for _ in range(7):
            with self.assertRaisesRegex(RuntimeError,'unavailable or timed out'):
                await backup_bridge.call_backup('ping')

    async def test_oversized_request_fails_before_connecting(self):
        with (patch.object(backup_bridge,'MAX_REQUEST',64),
              patch('backup_bridge.asyncio.open_unix_connection',side_effect=AssertionError('unexpected connect'))):
            with self.assertRaisesRegex(RuntimeError,'unavailable or timed out'):
                await backup_bridge.call_backup('sync',fixture='x'*64)

    async def test_synchronous_response_parse_cannot_outlive_deadline(self):
        import time
        async def handler(reader,writer):
            await reader.readline()
            writer.write(b'{"ok":true,"verified":true}\n')
            await writer.drain()
        await self.listen(handler)
        original=backup_bridge.json.loads
        def parse(*args,**kwargs):
            result=original(*args,**kwargs)
            time.sleep(.06)
            return result
        with patch.object(backup_bridge.json,'loads',side_effect=parse):
            with self.assertRaisesRegex(RuntimeError,'timed out'):
                await backup_bridge.call_backup('verify',timeout=.04)

    async def test_timeout_and_cancellation_do_not_flush_blocked_send(self):
        # Pause the receiving transport so the kernel buffer fills and drain
        # blocks. Old wait_closed() attempted to flush that same pending data.
        accepted=asyncio.Event();release=asyncio.Event()
        async def handler(reader,writer):
            writer.transport.pause_reading();accepted.set()
            await release.wait()
        await self.listen(handler)
        try:
            for cancelled in (False,True):
                accepted.clear()
                task=asyncio.create_task(backup_bridge.call_backup('sync',timeout=5 if cancelled else .1,fixture='x'*(2*1024*1024)))
                try:
                    await asyncio.wait_for(accepted.wait(),1)
                    if cancelled:task.cancel()
                    done,_=await asyncio.wait({task},timeout=1)
                    self.assertIn(task,done,'client cleanup blocked after timeout/cancellation')
                    with self.assertRaises(asyncio.CancelledError if cancelled else RuntimeError):await task
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task,return_exceptions=True)
        finally:release.set()
