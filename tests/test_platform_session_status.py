import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main

URL = "https://www.tiktok.com/@fixture/live"

def cookie(name="sessionid", expiry=0, domain=".tiktok.com"):
    return {"domain":domain,"name":name,"value":"PRIVATE_FIXTURE","path":"/",
            "secure":True,"hostOnly":False,"httpOnly":True,"expirationDate":expiry}

class PlatformStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        for key,value in (("COOKIES_DIR",self.root),("_platform_probe_evidence",{}),
                          ("channels",{"a":{"url":URL},"b":{"url":URL,"cookies_file":"other.txt"},
                                       "c":{"url":"https://www.bigo.tv/fixture"}})):
            p=patch.object(main,key,value);p.start();self.addCleanup(p.stop)

    async def status(self):
        result=(await main.platform_accounts())[0]
        self.assertNotIn("PRIVATE_FIXTURE",json.dumps(result))
        self.assertNotIn("revision",json.dumps(result))
        return result

    async def test_missing_ready_and_expired_are_not_verified_login(self):
        self.assertEqual((await self.status())["local_status"],"not_connected")
        main._store_platform_session("tiktok",[cookie(expiry=time.time()+60)])
        d=await self.status()
        self.assertEqual((d["local_status"],d["login_status"],d["usable_cookies"]),("ready","unverified",1))
        self.assertTrue(d["login_cookie_hint"])
        self.assertEqual((d["default_channels"],d["override_channels"]),(1,1))
        with patch("live_features.time.time",return_value=time.time()+120):
            d=await self.status()
        self.assertEqual(d["local_status"],"refresh_needed")
        self.assertFalse(d["session_available"])
        main._store_platform_session("tiktok",[cookie(name="guest")])
        d=await self.status()
        self.assertTrue(d["session_available"])
        self.assertFalse(d["login_cookie_hint"])

    async def test_corrupt_file_not_valid(self):
        (self.root/"platform-tiktok.txt").write_text("bad PRIVATE_FIXTURE")
        d=await self.status()
        self.assertTrue(d["session_stored"])
        self.assertFalse(d["session_available"])
        self.assertEqual(d["local_status"],"refresh_needed")

    async def test_actual_normal_probe_evidence_and_reconnect_invalidation(self):
        main._store_platform_session("tiktok",[cookie()])
        refusal={"origin":"upstream_http","stage":"user_room","status":403}
        async def respond(url,proxy,path,**kw):
            self.assertTrue(Path(path).is_file())
            return {"is_live":False,"viewer_status":"access_refused","viewer_refusal":refusal}
        with patch.object(main,"_probe_live_with_cookie",AsyncMock(side_effect=respond)) as probe:
            await main.probe_live(URL,viewer_only=True)
            probe.assert_awaited_once()
        with patch.object(main,"_probe_live_with_cookie",AsyncMock(return_value={"is_live":True})):
            await main.probe_live(URL)
        d=await self.status()
        self.assertEqual(d["last_checks"]["viewer"]["refusal"],refusal)
        self.assertEqual(d["last_checks"]["monitor"]["status"],"metadata_received")
        self.assertEqual(d["login_status"],"unverified")
        main._store_platform_session("tiktok",[cookie()])
        self.assertEqual((await self.status())["last_checks"],{})

    async def test_other_cookie_file_or_changed_revision_not_attributed(self):
        main._store_platform_session("tiktok",[cookie()])
        (self.root/"other.txt").write_text(main.scoped_cookie_text("tiktok",[cookie()]))
        with patch.object(main,"_probe_live_with_cookie",AsyncMock(return_value={"is_live":True})):
            await main.probe_live(URL,cookies_file="other.txt")
        self.assertEqual((await self.status())["last_checks"],{})
        async def replace(*args,**kw):
            main._store_platform_session("tiktok",[cookie()])
            return {"is_live":True}
        with patch.object(main,"_probe_live_with_cookie",AsyncMock(side_effect=replace)):
            await main.probe_live(URL)
        self.assertEqual((await self.status())["last_checks"],{})
