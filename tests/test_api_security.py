import copy
import time
import unittest
from unittest.mock import AsyncMock, patch

from starlette.requests import Request
from starlette.responses import Response

import main


def request(headers):
    return Request({"type": "http", "headers": headers})


class ApiSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_origins_fail_closed_in_hardened_middleware(self):
        for origin in (b'http://[', b'null', b'ftp://localhost', b'http://evil.example', b'http://localhost:99999', b'http://user@localhost'):
            with self.subTest(origin=origin):
                req = Request({'type':'http','method':'POST','path':'/api/account/logout','headers':[(b'host',b'localhost'),(b'origin',origin)],'scheme':'http','server':('localhost',80)})
                handler=AsyncMock(return_value=Response())
                with patch.object(main,'HARDENED',True):
                    response=await main.AuthMiddleware(main.app).dispatch(req,handler)
                self.assertEqual(response.status_code,403)
                handler.assert_not_awaited()

    async def test_trusted_authority_accepts_tls_termination_and_native_clients(self):
        for headers in ([],[(b'origin',b'https://localhost:8080')],[(b'referer',b'https://localhost:8080/settings')]):
            req=Request({'type':'http','method':'POST','path':'/api/account/logout','headers':[(b'host',b'localhost:8080'),*headers],'scheme':'http','server':('localhost',8080)})
            handler=AsyncMock(return_value=Response())
            with patch.object(main,'HARDENED',True):
                response=await main.AuthMiddleware(main.app).dispatch(req,handler)
            self.assertEqual(response.status_code,200)
            handler.assert_awaited_once()

    async def test_upload_endpoints_bound_read_before_rejecting_oversized_file(self):
        for endpoint,limit in ((main.upload_cookies,main.MAX_COOKIES_SIZE),(main.upload_avatar,main.MAX_AVATAR_SIZE)):
            file=AsyncMock()
            file.read.return_value=b'x'*(limit+1)
            with patch.object(main,'_load_account',return_value={'username':'fixture'}), patch.object(main,'_save_account') as save:
                with self.assertRaises(main.HTTPException) as error:
                    await endpoint(file)
            self.assertEqual(error.exception.status_code,413)
            file.read.assert_awaited_once_with(limit+1)
            save.assert_not_called()

    async def test_operations_status_is_protected_and_contains_only_summary(self):
        path = "/api/operations/status"
        self.assertFalse(main._is_auth_exempt("GET", path))
        records = {"r": {"capture_recovery_review": {"legacy_path": "/fixture/private"}}, "s": {}}
        with patch.object(main, "recordings", records), patch.object(main, "_state_export_current", False), patch.object(main, "_state_load_failed", True):
            self.assertEqual(await main.operations_status(), {"state_export_current": False, "state_load_failed": True, "capture_recovery_review_count": 1})
        req = Request({"type": "http", "method": "GET", "path": path, "headers": [], "scheme": "http", "server": ("fixture", 80)})
        next_handler = AsyncMock(return_value=Response())
        with patch.object(main, "HARDENED", True), patch.object(main, "_load_account", return_value={"username": "fixture"}):
            response = await main.AuthMiddleware(main.app).dispatch(req, next_handler)
            self.assertEqual(response.status_code, 401)
            next_handler.assert_not_awaited()

    async def test_channel_capture_status_uses_observed_timestamps(self):
        channel = {"id": "fixture", "recording_id": "r", "is_live": True, "created_at": 1}
        rec = {"status": "recording", "media_started_at": 123, "last_media_at": 456, "stopping": True}
        with patch.object(main, "channels", {"fixture": channel}), patch.object(main, "recordings", {"r": rec}):
            row = (await main.list_channels())[0]
            self.assertEqual((row["rec_media_started_at"], row["rec_last_media_at"], row["rec_stopping"]), (123, 456, True))
            channel["recording_id"] = None
            row = (await main.list_channels())[0]
            self.assertEqual((row["rec_media_started_at"], row["rec_last_media_at"], row["rec_stopping"]), (None, None, False))

    async def test_logout_revokes_bearer_and_cookie_sessions(self):
        with patch.object(main, "_active_sessions", {}), patch.object(main, "_load_account", return_value={"username": "fixture"}):
            for header, prefix in ((b"authorization", b"Bearer "), (b"cookie", b"streamrec_session=")):
                with self.subTest(header=header):
                    token = main._create_session_token("fixture")
                    other = main._create_session_token("fixture")
                    req = request([(header, prefix + token.encode())])
                    self.assertTrue(main.require_auth(req))
                    response = Response()
                    self.assertEqual(await main.logout(req, response), {"ok": True})
                    with self.assertRaises(main.HTTPException) as error:
                        main.require_auth(req)
                    self.assertEqual(error.exception.status_code, 401)
                    self.assertTrue(main._is_valid_session(other))
                    self.assertIn("Max-Age=0", response.headers["set-cookie"])

    async def test_channel_responses_redact_password_without_mutating_state(self):
        cid = "deadbeef"
        channel = {"id": cid, "url": "https://example.com/live", "platform": "Unknown", "created_at": time.time(), "monitoring": False, "ch_password": "fixture-old"}
        with patch.object(main, "channels", {cid: channel}), patch.object(main, "recordings", {}), patch.object(main, "_save_state"), patch.object(main, "fetch_metadata", AsyncMock(return_value={"is_live": False})):
            result = await main.update_channel(cid, main.UpdateChannelRequest(password="fixture-new"))
            self.assertNotIn("ch_password", result)
            self.assertEqual(channel["ch_password"], "fixture-new")
            self.assertNotIn("ch_password", await main.refresh_channel(cid))
            self.assertNotIn("ch_password", (await main.list_channels())[0])
            self.assertNotIn("ch_password", (await main.export_config())["channels"][cid])
            self.assertEqual(channel["ch_password"], "fixture-new")

    async def test_import_rejects_active_replacement_atomically(self):
        cid = "deadbeef"
        idle = "cafebabe"
        for status, pointer in (("starting", "rec"), ("recording", "rec"), ("completed", "rec"), ("recording", None)):
            with self.subTest(status=status, pointer=pointer):
                channels = {cid: {"id": cid, "url": "https://example.com/old", "recording_id": pointer}, idle: {"id": idle, "url": "https://example.com/idle"}}
                recordings = {"rec": {"channel_id": cid, "status": status}}
                settings = {"monitor_interval": 60}
                original = copy.deepcopy((channels, recordings, settings))
                req = main.ImportRequest(channels={idle: {"url": "https://example.com/new-idle"}, cid: {"url": "https://example.com/replacement"}}, settings={"monitor_interval": 5}, merge=False)
                with patch.object(main, "channels", channels), patch.object(main, "recordings", recordings), patch.object(main, "settings", settings), patch.object(main, "_save_state") as save:
                    with self.assertRaises(main.HTTPException) as error:
                        await main.import_config(req)
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertEqual((channels, recordings, settings), original)
                    save.assert_not_called()

    async def test_import_allows_merge_skip_and_idle_replacement(self):
        cid = "deadbeef"
        idle = "cafebabe"
        active = {"id": cid, "url": "https://example.com/old", "recording_id": "rec"}
        channels = {cid: active}
        recordings = {"rec": {"channel_id": cid, "status": "recording"}}
        with patch.object(main, "channels", channels), patch.object(main, "recordings", recordings), patch.object(main, "_save_state"):
            result = await main.import_config(main.ImportRequest(channels={cid: {"url": "https://example.com/replacement"}, idle: {"url": "https://example.com/idle"}}, merge=True))
            self.assertEqual(result["imported_channels"], 1)
            self.assertIs(channels[cid], active)
            result = await main.import_config(main.ImportRequest(channels={idle: {"url": "https://example.com/new"}}, merge=False))
            self.assertEqual(result["imported_channels"], 1)
            self.assertEqual(channels[idle]["url"], "https://example.com/new")
            self.assertIs(channels[cid], active)
