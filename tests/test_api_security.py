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
