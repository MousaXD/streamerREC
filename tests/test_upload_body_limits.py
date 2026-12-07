"""Exercise bounded intake with raw ASGI messages and real multipart routing."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main


def scope(path='/api/platform-accounts/tiktok/upload', headers=()):
    return {'type':'http','asgi':{'version':'3.0','spec_version':'2.4'},
            'http_version':'1.1','method':'POST','scheme':'http','path':path,
            'raw_path':path.encode(),'query_string':b'','root_path':'',
            'headers':[(b'host',b'localhost'),*headers],
            'server':('localhost',80),'client':('127.0.0.1',1234)}


async def request(app, request_scope, chunks):
    messages=iter(chunks)
    sent=[]
    async def receive():
        return next(messages, {'type':'http.disconnect'})
    async def send(message):
        sent.append(message)
    await app(request_scope,receive,send)
    return sent


def chunk(data, more=False):
    return {'type':'http.request','body':data,'more_body':more}


class UploadBodyLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_model_body_is_bounded_before_parse(self):
        inner=AsyncMock(); middleware=main.UploadBodyLimitMiddleware(inner)
        with patch.object(main,'MAX_API_BODY',128):
            for headers, chunks in [([(b'content-type',b'application/json'),(b'content-length',b'129')],[]),
                                     ([(b'transfer-encoding',b'chunked')],[chunk(b'x'*128,True),chunk(b'y')])]:
                sent=await request(middleware,scope('/api/import',headers),chunks)
                self.assertEqual(sent[0]['status'],413)
        inner.assert_not_awaited()

    async def test_bodyless_stop_bypasses_busy_intake_and_json_releases_slot(self):
        observations=[]
        async def inner(s,r,send):
            observations.append((s['path'],middleware.active))
            await r()
        middleware=main.UploadBodyLimitMiddleware(inner,slots=1)
        middleware.active=1
        await request(middleware,scope('/api/channels/fixture/stop',[(b'content-length',b'0')]),[chunk(b'')])
        self.assertEqual(observations,[('/api/channels/fixture/stop',1)])
        self.assertEqual(middleware.active,1)
        middleware.active=0
        await request(middleware,scope('/api/import',[(b'content-type',b'application/json')]),[chunk(b'{}')])
        self.assertEqual(observations[-1],('/api/import',0))
        self.assertEqual(middleware.active,0)

    async def test_streaming_capability_precedes_read_and_deadline_is_absolute(self):
        # The real endpoint must reject an invalid pairing without reading.
        sent=await request(main.app,scope('/api/platform-accounts/connect',[(b'content-type',b'application/json')]),[])
        self.assertEqual(sent[0]['status'],401)
        from starlette.requests import Request
        async def stalled():
            await asyncio.Event().wait()
        with patch.object(main,'_API_BODY_TIMEOUT',.01):
            with self.assertRaises(main.HTTPException) as error:
                await main._bounded_request_body(Request(scope('/api/platform-accounts/connect'),stalled),128,'too large')
        self.assertEqual(error.exception.status_code,408)

    async def test_declared_oversize_and_ambiguous_framing_never_read(self):
        inner=AsyncMock(); middleware=main.UploadBodyLimitMiddleware(inner)
        for headers, status in [([(b'content-length',b'99999999')],413),
                                ([(b'content-length',b'3'),(b'content-length',b'3')],400),
                                ([(b'content-length',b'-1')],400),
                                ([(b'content-length',b'3'),(b'transfer-encoding',b'chunked')],400)]:
            with self.subTest(headers=headers):
                receive=AsyncMock(side_effect=AssertionError('must not read'))
                send=AsyncMock()
                await middleware(scope(headers=headers),receive,send)
                self.assertEqual(send.await_args_list[0].args[0]['status'],status)
                receive.assert_not_awaited()
        inner.assert_not_awaited()

    async def test_chunked_overflow_disconnect_and_mismatch_never_parse(self):
        inner=AsyncMock(); middleware=main.UploadBodyLimitMiddleware(inner)
        limit=main.MAX_PLATFORM_UPLOAD_SIZE+main._MULTIPART_OVERHEAD
        result=await request(middleware,scope(),[chunk(b'x'*limit,True),chunk(b'y')])
        self.assertEqual(result[0]['status'],413)
        self.assertEqual(await request(middleware,scope(),[chunk(b'x',True),{'type':'http.disconnect'}]),[])
        result=await request(middleware,scope(headers=[(b'content-length',b'2')]),[chunk(b'x')])
        self.assertEqual(result[0]['status'],400)
        self.assertEqual(middleware.active,0);inner.assert_not_awaited()

    async def test_admission_timeout_and_cancellation_release_slots(self):
        inner=AsyncMock(); middleware=main.UploadBodyLimitMiddleware(inner,slots=1,timeout=.05)
        started=asyncio.Event()
        async def stalled():
            started.set();await asyncio.Event().wait()
        send=AsyncMock()
        first=asyncio.create_task(middleware(scope(),stalled,send))
        await started.wait()
        result=await request(middleware,scope(),[chunk(b'x')])
        self.assertEqual(result[0]['status'],429)
        await first
        self.assertEqual(send.await_args_list[0].args[0]['status'],408)
        self.assertEqual(middleware.active,0)
        started.clear(); first=asyncio.create_task(middleware(scope(),stalled,send))
        await started.wait();first.cancel()
        with self.assertRaises(asyncio.CancelledError):await first
        self.assertEqual(middleware.active,0);inner.assert_not_awaited()

    async def test_real_cookie_upload_and_auth_before_intake(self):
        boundary=b'fixture-boundary'
        body=(b'--'+boundary+b'\r\nContent-Disposition: form-data; name="file"; filename="fixture.txt"\r\nContent-Type: text/plain\r\n\r\nfixture\r\n--'+boundary+b'--\r\n')
        headers=[(b'content-type',b'multipart/form-data; boundary='+boundary),
                 (b'content-length',str(len(body)).encode())]
        with tempfile.TemporaryDirectory() as directory,patch.object(main,'COOKIES_DIR',Path(directory)),patch.object(main,'_load_account',return_value={'username':'fixture'}),patch.object(main,'_is_valid_session',return_value=False):
            sent=await request(main.app,scope('/api/cookies/upload',headers),[chunk(body)])
            self.assertEqual(sent[0]['status'],401)
            self.assertEqual(list(Path(directory).iterdir()),[])
            with patch.object(main,'_is_valid_session',return_value=True):
                sent=await request(main.app,scope('/api/cookies/upload',headers),[chunk(body[:30],True),chunk(body[30:])])
                self.assertEqual(sent[0]['status'],200)
                self.assertEqual((Path(directory)/'fixture.txt').read_bytes(),b'fixture')
                sent=await request(main.app,scope('/api/cookies/upload',[(b'content-type',headers[0][1]),(b'content-length',b'99999999')]),[])
                self.assertEqual(sent[0]['status'],413)
                self.assertEqual(list(Path(directory).iterdir()),[Path(directory)/'fixture.txt'])
