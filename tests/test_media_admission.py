"""Bound media preflight and slow-client lifetime, not just disk read calls."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import main


def scope(path, *, root='', method='GET'):
    return {'type': 'http', 'method': method, 'path': path, 'root_path': root,
            'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'http_version': '1.1',
            'headers': [], 'query_string': b''}


async def receive():
    await asyncio.Event().wait()


class MediaAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_open_holds_admission_until_thread_drains(self):
        import os
        import threading
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fixture.mp4';path.write_bytes(b'fixture bytes')
            entered=threading.Event();release=threading.Event();opened=[]
            original=main._open_local_media
            def blocked(*args):
                result=original(*args);opened.append(result[0]);entered.set()
                if not release.wait(3):os.close(result[0]);raise RuntimeError('fixture timeout')
                return result
            async def inner(s,r,send):
                await main._local_media_response(path,path.stat(),SimpleNamespace(headers={}))(s,r,send)
            middleware=main.MediaAdmissionMiddleware(inner,slots=1)
            async def discard(message):pass
            with patch.object(main,'_open_local_media',side_effect=blocked):
                task=asyncio.create_task(middleware(scope('/api/preview/r'),receive,discard))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait,2))
                    task.cancel();await asyncio.sleep(.02);task.cancel();await asyncio.sleep(.02)
                    self.assertFalse(task.done());self.assertEqual(middleware.active,1)
                    messages=[]
                    async def collect(m):messages.append(m)
                    await middleware(scope('/api/download/r'),receive,collect)
                    self.assertEqual(messages[0]['status'],503);self.assertEqual(len(opened),1)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
                finally:
                    release.set();await asyncio.gather(task,return_exceptions=True)
            self.assertEqual(middleware.active,0)
            with self.assertRaises(OSError):os.fstat(opened[0])

    async def test_cancelled_read_does_not_close_descriptor_before_thread_exits(self):
        import os
        import threading
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fixture.mp4';path.write_bytes(b'fixture bytes')
            entered=threading.Event();release=threading.Event();opened=[];observed=[]
            original=main._open_local_media;read=os.read
            def remember(*args):
                result=original(*args);opened.append(result[0]);return result
            def blocked(fd,count):
                if fd not in opened:return read(fd,count)
                entered.set()
                if not release.wait(3):raise RuntimeError('fixture timeout')
                observed.append(os.fstat(fd).st_ino)
                return read(fd,count)
            response=main._local_media_response(path,path.stat(),SimpleNamespace(headers={}))
            with patch.object(main,'_open_local_media',side_effect=remember),patch.object(main.os,'read',side_effect=blocked):
                task=asyncio.create_task(anext(response.body_iterator))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait,2))
                    task.cancel();await asyncio.sleep(.02)
                    self.assertFalse(task.done());self.assertEqual(os.fstat(opened[0]).st_ino,path.stat().st_ino)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):await asyncio.wait_for(task,2)
                finally:release.set();await asyncio.gather(task,return_exceptions=True);await response.body_iterator.aclose()
            self.assertEqual(observed,[path.stat().st_ino])
            with self.assertRaises(OSError):os.fstat(opened[0])

    async def test_slow_streams_reserve_capacity_and_reclaim_descriptors(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fixture.mp4'
            path.write_bytes(b'x' * 4096)
            opened = []
            active = 0
            held = asyncio.Event()
            release = asyncio.Event()
            open_media = main._open_local_media

            def remember(*args):
                fd, info = open_media(*args)
                opened.append(fd)
                return fd, info

            async def inner(s, r, send):
                if s['path'] == '/api/health':
                    await main.JSONResponse({'ok': True})(s, r, send)
                    return
                response = main._local_media_response(path, path.stat(), SimpleNamespace(headers={}), download=True)
                await response(s, r, send)

            middleware = main.MediaAdmissionMiddleware(inner)

            async def slow_send(message):
                nonlocal active
                if message['type'] == 'http.response.body' and message.get('body'):
                    active += 1
                    if active == 12:
                        held.set()
                    await release.wait()

            async def request(s):
                sent = []
                async def send(message):
                    sent.append(message)
                await middleware(s, receive, send)
                return sent

            with patch.object(main, '_open_local_media', side_effect=remember):
                tasks = [asyncio.create_task(middleware(scope('/api/download/fixture' if i % 2 else '/api/preview/fixture'), receive, slow_send))
                         for i in range(12)]
                try:
                    await asyncio.wait_for(held.wait(), 5)
                    self.assertEqual(middleware.active, 12)
                    self.assertEqual(len(opened), 12)
                    rejected = await asyncio.gather(*(request(scope('/api/preview/fixture')) for _ in range(12)))
                    self.assertTrue(all(result[0]['status'] == 503 for result in rejected))
                    self.assertTrue(all((b'retry-after', b'2') in result[0]['headers'] for result in rejected))
                    self.assertEqual(len(opened), 12)
                    self.assertEqual((await request(scope('/api/health')))[0]['status'], 200)
                    tasks[0].cancel()
                    await asyncio.gather(tasks[0], return_exceptions=True)
                    self.assertEqual(middleware.active, 11)
                    result = await request(scope('/api/download/fixture'))
                    self.assertEqual(result[0]['status'], 200)
                    self.assertEqual(len(opened), 13)
                finally:
                    release.set()
                    await asyncio.gather(*tasks, return_exceptions=True)
                self.assertEqual(middleware.active, 0)
                for fd in set(opened):
                    with self.assertRaises(OSError):
                        os.fstat(fd)

    async def test_prefetch_and_send_failure_release_admission(self):
        entered = asyncio.Event()
        calls = []
        async def inner(s, r, send):
            calls.append(s['path'])
            entered.set()
            if len(calls) == 1:
                await asyncio.Event().wait()
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            raise OSError('fixture failure')
        middleware = main.MediaAdmissionMiddleware(inner, slots=1)
        async def discard(message):
            pass
        task = asyncio.create_task(middleware(scope('/prefix/api/preview/r', root='/prefix'), receive, discard))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            messages = []
            async def collect(message):
                messages.append(message)
            await middleware(scope('/api/download/r'), receive, collect)
            self.assertEqual(messages[0]['status'], 503)
            self.assertEqual(calls, ['/prefix/api/preview/r'])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(middleware.active, 0)
        with self.assertRaises(OSError):
            await middleware(scope('/api/preview/r'), receive, discard)
        self.assertEqual(middleware.active, 0)

    async def test_bulk_downloads_leave_playback_capacity_and_stalled_send_expires(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fixture.mp4';path.write_bytes(b'x'*4096)
            held=asyncio.Event();opened=[];active=0
            original=main._open_local_media
            def remember(*args):
                fd,info=original(*args);opened.append(fd);return fd,info
            async def inner(s,r,send):
                response=main._local_media_response(path,path.stat(),SimpleNamespace(headers={}),download=True)
                await response(s,r,send)
            middleware=main.MediaAdmissionMiddleware(inner,send_timeout=.5)
            async def slow(message):
                nonlocal active
                if message['type']=='http.response.body' and message.get('body'):
                    active+=1
                    if active==8:held.set()
                    await asyncio.Event().wait()
            async def request(path):
                messages=[]
                async def send(message):messages.append(message)
                await middleware(scope(path),receive,send)
                return messages
            with patch.object(main,'_open_local_media',side_effect=remember):
                tasks=[asyncio.create_task(middleware(scope('/api/download/r'),receive,slow)) for _ in range(8)]
                try:
                    await asyncio.wait_for(held.wait(),2)
                    self.assertEqual(middleware.download_active,8)
                    self.assertEqual((await request('/api/download/r'))[0]['status'],503)
                    self.assertEqual((await request('/api/preview/r'))[0]['status'],200)
                    results=await asyncio.wait_for(asyncio.gather(*tasks,return_exceptions=True),3)
                    # Starlette may translate a send OSError (TimeoutError
                    # is an OSError subclass) to ClientDisconnect, or wrap
                    # the timeout in its older task-group response path.
                    from starlette.requests import ClientDisconnect
                    def timed_out(result):
                        if isinstance(result,BaseExceptionGroup):
                            return bool(result.exceptions) and all(timed_out(e) for e in result.exceptions)
                        return isinstance(result,TimeoutError) or (isinstance(result,ClientDisconnect)
                            and isinstance(result.__context__,TimeoutError))
                    self.assertTrue(all(timed_out(result) for result in results),repr(results))
                    self.assertEqual(middleware.active,0)
                    self.assertEqual(middleware.download_active,0)
                    for fd in set(opened):
                        with self.assertRaises(OSError):os.fstat(fd)
                    self.assertEqual((await request('/api/download/r'))[0]['status'],200)
                finally:
                    for task in tasks:task.cancel()
                    await asyncio.gather(*tasks,return_exceptions=True)
