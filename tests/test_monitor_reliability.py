"""Regression coverage for independent monitoring and private capture handoff."""
import asyncio
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import main
import tiktok_capture
from live_features import extractor_viewer_refusal, live_probe_status

URL = "https://www.tiktok.com/@fixture/live"
STREAM = {"type": "http", "method": "GET", "body": None,
          "url": "https://media.example/stream.flv?token=PRIVATE_FIXTURE",
          "headers": {"User-Agent": "Fixture", "Cookie": "private=COOKIE_FIXTURE"}}


class MonitorReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_disk_resume_hysteresis_and_zero_reserve_fails_closed(self):
        from types import SimpleNamespace
        ch={"id":"c","url":URL,"platform":"TikTok","monitoring":True}
        free=0
        with patch.object(main,"channels",{"c":ch}),patch.object(main,"recordings",{}), \
             patch.object(main,"_monitor_runtime",{}),patch.object(main,"_recording_locks",{}), \
             patch.object(main.shutil,"disk_usage",side_effect=lambda path:SimpleNamespace(free=free)), \
             patch.dict(main.settings,{"minimum_free_gib":0}),patch.object(main,"run_recording",AsyncMock()) as run:
            self.assertFalse(main._space_available())
            self.assertIsNone(await main._start_recording_for_channel("c",automatic=True))
            state=main._monitor_state("c",ch)
            self.assertTrue(state["storage_blocked"])
            self.assertFalse(main._automatic_capture_allowed("c",ch))
            self.assertFalse(main.recordings)
            state["storage_retry_until"]=0
            free=32*1024**2
            self.assertIsNone(await main._start_recording_for_channel("c",automatic=True))
            self.assertTrue(state["storage_blocked"]);self.assertFalse(main.recordings)
            state["storage_retry_until"]=0
            free=64*1024**2
            rid=await main._start_recording_for_channel("c",automatic=True)
            await asyncio.sleep(0)
            self.assertTrue(rid);run.assert_awaited_once()
            self.assertFalse(state["storage_blocked"])
            self.assertEqual(ch["recording_id"],rid)
        with patch.object(main.shutil,"disk_usage",side_effect=OSError("fixture unavailable")),patch.dict(main.settings,{"minimum_free_gib":0}):
            self.assertFalse(main._space_available())

    async def test_startup_watchdog_is_independent_of_optional_live_stall_policy(self):
        for pi,limit in ((False,300),(True,600)):
            self.assertIsNone(main._capture_watchdog_action(limit-1,False,False,pi))
            self.assertEqual(main._capture_watchdog_action(limit,False,False,pi),"startup_timeout")
            self.assertIsNone(main._capture_watchdog_action(3600,True,False,pi))
            self.assertEqual(main._capture_watchdog_action(240 if pi else 120,True,True,pi),"stalled")

    async def test_short_capture_failures_share_cooldown_and_reset_on_offline(self):
        ch={"id":"c","url":URL,"monitoring":True}
        with patch.object(main,"channels",{"c":ch}),patch.object(main,"_monitor_runtime",{}), \
             patch.object(main,"recordings",{}),patch.dict(main.settings,{"retry_delay":15}):
            state=main._monitor_state("c",ch)
            for i,delay in enumerate((15,30,60,120,240,300,300)):
                rec={"status":"error" if i%2 else "completed","started_at":100,"ended_at":102,"bytes":10}
                main._monitor_note_capture_end("c",ch,rec)
                self.assertAlmostEqual(state["capture_retry_until"]-time.monotonic(),delay,delta=0.1)
                main._monitor_request_recheck("c",ch)
                self.assertGreaterEqual(state["due"],state["capture_retry_until"])
                self.assertIsNone(await main._start_recording_for_channel("c",automatic=True))
            main._note_live_evidence("c",ch,{},"offline")
            self.assertEqual(state["capture_failures"],0)
            self.assertTrue(main._automatic_capture_allowed("c",ch))
            main._monitor_note_capture_end("c",ch,{"status":"error","started_at":100,"ended_at":101})
            main._monitor_note_capture_end("c",ch,{"status":"completed","started_at":100,"ended_at":250,"bytes":50})
            self.assertEqual(state["capture_retry_until"],0)

    async def test_long_idle_tail_does_not_reset_failure_streak(self):
        ch={"id":"c","url":URL,"monitoring":True}
        with patch.object(main,"channels",{"c":ch}),patch.object(main,"_monitor_runtime",{}),patch.dict(main.settings,{"retry_delay":15}):
            rec={"status":"error","started_at":100,"media_started_at":101,"last_media_at":102,"ended_at":900,"bytes":10}
            for delay in (15,30,60,120,240,300):
                main._monitor_note_capture_end("c",ch,rec)
                state=main._monitor_state("c",ch)
                self.assertAlmostEqual(state["capture_retry_until"]-time.monotonic(),delay,delta=.1)
            rec["last_media_at"]=250
            main._monitor_note_capture_end("c",ch,rec)
            self.assertEqual(state["capture_retry_until"],0)

    async def test_shutdown_and_failed_state_block_manual_and_auto_admission(self):
        ch={"id":"c","url":URL,"monitoring":True}
        with patch.object(main,"channels",{"c":ch}),patch.object(main,"recordings",{}),patch.object(main,"_monitor_runtime",{}):
            for name in ("_capture_shutdown","_state_load_failed"):
                with patch.object(main,name,True):
                    self.assertIsNone(await main._start_recording_for_channel("c"))
                    self.assertIsNone(await main._start_recording_for_channel("c",automatic=True))
            self.assertFalse(main.recordings)

    async def test_old_delayed_retry_cannot_start_after_newer_attempt(self):
        ch={"id":"c","url":URL,"monitoring":True}
        lock=asyncio.Lock();await lock.acquire()
        with patch.object(main,"channels",{"c":ch}),patch.object(main,"recordings",{}), \
             patch.object(main,"_monitor_runtime",{}),patch.object(main,"_recording_locks",{"c":lock}):
            state=main._monitor_state("c",ch);state["capture_attempt"]="old"
            task=asyncio.create_task(main._start_recording_for_channel("c",automatic=True,expected_capture_attempt="old"))
            await asyncio.sleep(0);state["capture_attempt"]="new";lock.release()
            self.assertIsNone(await task);self.assertFalse(main.recordings)

    async def test_slow_channel_does_not_block_next_channel_and_no_overlap(self):
        channels = {cid: {"id": cid, "url": URL, "monitoring": True}
                    for cid in ("slow", "fast", "next")}
        channels["paused"] = {"id": "paused", "url": URL, "monitoring": False}
        entered = asyncio.Event()
        completed_fast = asyncio.Event()
        release = asyncio.Event()
        calls = []
        active = set()
        peak = 0

        async def check(cid):
            nonlocal peak
            self.assertNotIn(cid, active)
            calls.append(cid)
            active.add(cid)
            peak = max(peak, len(active))
            try:
                if cid == "slow":
                    entered.set()
                    await release.wait()
                else:
                    await asyncio.sleep(.05)
                    if cid == "next":
                        completed_fast.set()
            finally:
                active.remove(cid)

        with patch.object(main, "channels", channels), patch.object(main, "_monitor_runtime", {}), \
                patch.object(main, "_MONITOR_CONCURRENCY", 2), \
                patch.object(main, "_maintenance_enabled", return_value=False), \
                patch.dict(main.settings, {"record_on_add": False, "monitor_interval": 30}), \
                patch.object(main, "_run_retention_cleanup", AsyncMock()), \
                patch.object(main, "_check_one_channel", side_effect=check):
            # Seed deadlines explicitly so slow and fast are first.
            for offset, cid in enumerate(("slow", "fast", "next", "paused")):
                main._monitor_state(cid, channels[cid])["due"] = time.monotonic() - 10 + offset
            task = asyncio.create_task(main.monitor_loop())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.wait_for(completed_fast.wait(), 4)
                self.assertIn("slow", active)
                self.assertEqual(calls, ["slow", "fast", "next"])
                self.assertLessEqual(peak, 2)
                self.assertTrue(main._public_channel(channels["slow"])["monitor_diagnostics"]["in_flight"])
                self.assertIsNotNone(main._public_channel(channels["fast"])["monitor_diagnostics"]["next_check_at"])
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertFalse(active)

    async def test_refusal_backoff_overrides_recheck_and_grows(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "_monitor_runtime", {}), \
                patch.dict(main.settings, {"monitor_interval": 30}):
            main._monitor_note_refusal("c", ch)
            state = main._monitor_state("c", ch)
            first = state["refusal_until"]
            self.assertGreaterEqual(first - time.monotonic(), 119)
            main._monitor_request_recheck("c", ch)
            self.assertEqual(state["due"], first)
            main._monitor_note_refusal("c", ch)
            self.assertGreater(state["refusal_until"] - first, 119)
            self.assertEqual(state["refusals"], 2)

    async def test_primary_refusal_does_not_try_secondary(self):
        proc = AsyncMock()
        proc.returncode = 1
        proc.communicate.return_value = (b"", b"HTTP Error 403: Forbidden")
        with patch("main.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)), \
                patch.object(main, "_probe_tiktok_streamlink", AsyncMock()) as fallback:
            result = await main.probe_live(URL)
        self.assertFalse(result["is_live"])
        self.assertTrue(result["live_check_refused"])
        fallback.assert_not_awaited()

    async def test_secondary_refusal_is_not_discarded(self):
        proc = AsyncMock()
        proc.returncode = 1
        proc.communicate.return_value = (b"", b"403 Client Error: Forbidden for url: PRIVATE_FIXTURE")
        with patch("main.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
            result = await main._probe_tiktok_streamlink(URL, "")
        self.assertTrue(result["live_check_refused"])
        self.assertNotIn("PRIVATE_FIXTURE", str(result))

    async def test_successful_handoff_is_private_and_bound_to_cookie_and_age(self):
        proc = AsyncMock()
        proc.returncode = 0
        proc.communicate.return_value = (json.dumps({"plugin": "tiktok", "streams": {
            "h264_hd": STREAM, "best": STREAM}, "metadata": {}}).encode(), b"")
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, "HARDENED", True), \
                patch.object(main, "EGRESS_PROXY", "http://egress:3128"), \
                patch("main.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
            cookie = Path(tmp) / "cookies.txt"
            cookie.write_text("fixture")
            result = await main._probe_tiktok_streamlink(URL, "", str(cookie), monitor=True)
            self.assertTrue(result["is_live"])
            self.assertNotIn("PRIVATE_FIXTURE", repr(result))
            self.assertNotIn("COOKIE_FIXTURE", repr(result))
            resolution = result["_streamlink_resolution"]
            self.assertEqual(main._resolved_streamlink_video(resolution, URL, "", str(cookie), "720p")["url"], STREAM["url"])
            self.assertIsNone(main._resolved_streamlink_video(resolution, URL + "other", "", str(cookie), "720p"))
            with patch("main.time.monotonic", return_value=resolution.observed_at + 21):
                self.assertIsNone(main._resolved_streamlink_video(resolution, URL, "", str(cookie), "720p"))
            cookie.write_text("changed")
            self.assertIsNone(main._resolved_streamlink_video(resolution, URL, "", str(cookie), "720p"))

    async def test_monitor_passes_resolution_to_start_without_storing_it(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        resolution = main._StreamlinkResolution(URL, "", b"", time.monotonic(), {"h264_hd": STREAM})
        observation = {"is_live": True, "viewer_count": None, "observed_at": time.time(),
                       "live_check_status": "live", "capture_engine": "streamlink",
                       "_streamlink_resolution": resolution}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "recordings", {}), \
                patch.object(main, "probe_live", AsyncMock(return_value=observation)), \
                patch.object(main, "_start_recording_for_channel", AsyncMock(return_value=None)) as start:
            await main._check_one_channel("c")
        start.assert_awaited_once_with("c", streamlink_resolution=resolution, automatic=True, expected_channel=ch, expected_generation=main._maintenance_state["generation"])
        self.assertNotIn("PRIVATE_FIXTURE", json.dumps(ch))
        self.assertNotIn("_streamlink_resolution", ch)


class PrivateCaptureTests(unittest.TestCase):
    def test_refusal_classification_handles_real_log_format(self):
        for error, code in (("403 Client Error: Forbidden", 403), ("HTTP Error 429", 429)):
            self.assertEqual(extractor_viewer_refusal(error)["status"], code)
            self.assertEqual(live_probe_status(URL, None, 1, error)[0], "unknown")

    def test_reject_private_insecure_and_non_get(self):
        self.assertIsNotNone(tiktok_capture.validate_stream(STREAM))
        for value in (
            {**STREAM, "url": "https://127.0.0.1/private"},
            {**STREAM, "url": "http://media.example/live"},
            {**STREAM, "url": "https://media.example:444/live"},
            {**STREAM, "method": "POST"},
            {**STREAM, "headers": {"Authorization": "secret"}},
            {**STREAM, "headers": {"Cookie": "a\r\nInjected: b"}},
        ):
            self.assertIsNone(tiktok_capture.validate_stream(value))

    def test_capture_valid_flv_through_only_configured_proxy(self):
        response = MagicMock()
        response.status_code = 200
        response.iter_content.return_value = iter([b"FL", b"V\x01\x05\x00\x00\x00\x09", b"fixture"])
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.return_value.__enter__.return_value = response
        with tempfile.TemporaryDirectory() as tmp, patch("tiktok_capture.requests.Session", return_value=session):
            dest = Path(tmp) / "output.flv"
            tiktok_capture.capture(STREAM, dest, "http://egress:3128")
            self.assertEqual(dest.read_bytes(), b"FLV\x01\x05\x00\x00\x00\x09fixture")
            self.assertFalse(session.trust_env)
            session.proxies.update.assert_called_once_with({"http":"http://egress:3128","https":"http://egress:3128"})
            self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
            self.assertEqual(session.get.call_args.args[0], STREAM["url"])

    def test_nonvideo_response_does_not_create_capture(self):
        response = MagicMock()
        response.status_code = 200
        response.iter_content.return_value = iter([b"<html>blocked</html>"])
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.return_value.__enter__.return_value = response
        with tempfile.TemporaryDirectory() as tmp, patch("tiktok_capture.requests.Session", return_value=session):
            dest = Path(tmp) / "output.flv"
            with self.assertRaises(ValueError):
                tiktok_capture.capture(STREAM, dest, "http://egress:3128")
            self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()


class StructuredStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_room_status_and_media_are_separate(self):
        for status, streams, expected, ready in (
            (4, {}, "offline", None),
            (2, {}, "live", False),
            (2, {"h264_hd": STREAM}, "live", True),
            (4, {"h264_hd": STREAM}, None, None),
            (None, {}, None, None),
            (True, {"h264_hd": STREAM}, None, None),
        ):
            proc = AsyncMock()
            proc.returncode = 0
            proc.communicate.return_value = (json.dumps({"plugin": "tiktok", "room_status": status,
                                                       "streams": streams}).encode(), b"")
            with patch("main.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
                out = await main._probe_tiktok_streamlink(URL, "")
            self.assertEqual(out.get("live_check_status") if out else None, expected)
            if out:
                self.assertEqual(out.get("capture_ready"), ready)

    async def test_refusal_precedes_offline_even_with_structured_payload(self):
        proc = AsyncMock()
        proc.returncode = 0
        proc.communicate.return_value = (json.dumps({"plugin": "tiktok", "room_status": 4, "streams": {},
            "refusal": {"origin": "unknown", "stage": "extractor", "status": 403}}).encode(), b"")
        with patch("main.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
            out = await main._probe_tiktok_streamlink(URL, "")
        self.assertEqual(out["live_check_status"], "unknown")
        self.assertTrue(out["live_check_refused"])

    async def test_monitor_retains_verified_history_without_starting_unplayable_capture(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        info = {"is_live": True, "live_check_status": "live", "capture_ready": False,
                "viewer_count": None, "observed_at": time.time(), "live_check_source": "streamlink-room"}
        unknown = {"is_live": False, "live_check_status": "unknown", "viewer_count": None,
                   "observed_at": time.time(), "live_check_source": "yt-dlp"}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "_monitor_runtime", {}), \
                patch.object(main, "recordings", {}), patch.object(main, "_maintenance_enabled", return_value=False), \
                patch.object(main, "probe_live", AsyncMock(side_effect=[info, unknown])), \
                patch.object(main, "_start_recording_for_channel", AsyncMock()) as start:
            await main._check_one_channel("c")
            self.assertEqual(main._public_channel(ch)["live_check_status"], "live")
            await main._check_one_channel("c")
            public = main._public_channel(ch)
            self.assertEqual(public["live_check_status"], "unknown")
            self.assertEqual(public["monitor_diagnostics"]["last_verified_status"], "live")
            start.assert_not_awaited()

    def test_actual_pinned_plugin_status_schema(self):
        from streamlink.session.http import HTTPSession
        for payload, expected in (
            ({"statusCode": 0, "data": {"liveRoom": {"status": 4, "title": ""}}}, 4),
            ({"statusCode": 0, "data": {"liveRoom": {"status": 2, "title": ""}}}, 2),
            ({"statusCode": 1, "message": "unavailable"}, None),
            ({"statusCode": 0, "data": {}}, None),
        ):
            def fake(session, url, **kwargs):
                return kwargs["schema"].validate(json.dumps(payload))
            with patch.object(HTTPSession, "get", fake):
                out = tiktok_capture.probe_streamlink(URL)
            self.assertEqual(out["room_status"], expected)
            self.assertEqual(out["streams"], {})


class AuditRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_during_probe_does_not_admit_auto_record(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        async def probe(*args, **kwargs):
            ch["monitoring"] = False
            return {"is_live": True, "live_check_status": "live", "viewer_count": None, "observed_at": time.time()}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "recordings", {}), \
                patch.object(main, "_monitor_runtime", {}), patch.dict(main.settings, {"record_on_add": False}), \
                patch.object(main, "probe_live", side_effect=probe), \
                patch.object(main, "_start_recording_for_channel", AsyncMock()) as start:
            await main._check_one_channel("c")
            start.assert_not_awaited()
            self.assertEqual(ch["live_check_status"], "live")

    async def test_auto_admission_rechecks_pause_after_lock_wait(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        lock = asyncio.Lock()
        await lock.acquire()
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "recordings", {}), \
                patch.object(main, "_monitor_runtime", {}), patch.object(main, "_recording_locks", {"c": lock}), \
                patch.dict(main.settings, {"record_on_add": False}), patch.object(main, "_space_available", return_value=True):
            task = asyncio.create_task(main._start_recording_for_channel("c", automatic=True, expected_channel=ch))
            await asyncio.sleep(0)
            ch["monitoring"] = False
            lock.release()
            self.assertIsNone(await task)
            self.assertFalse(main.recordings)

    async def test_backoff_blocks_automatic_admission_and_refresh(self):
        ch = {"id": "c", "url": URL, "monitoring": True, "live_check_status": "unknown", "last_checked": time.time()}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "recordings", {}), \
                patch.object(main, "_monitor_runtime", {}), patch.object(main, "fetch_metadata", AsyncMock()) as fetch:
            main._monitor_note_refusal("c", ch)
            self.assertIsNone(await main._start_recording_for_channel("c", automatic=True, expected_channel=ch))
            result = await main.refresh_channel("c")
            self.assertEqual(result["live_check_status"], "unknown")
            fetch.assert_not_awaited()

    async def test_old_probe_does_not_replace_newer_observation(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        async def probe(*args, **kwargs):
            ch.update(last_checked=time.time()+1, is_live=False, live_check_status="offline")
            return {"is_live": True, "live_check_status": "live", "viewer_count": None, "observed_at": time.time()}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "recordings", {}), \
                patch.object(main, "_monitor_runtime", {}), patch.object(main, "probe_live", side_effect=probe), \
                patch.object(main, "_start_recording_for_channel", AsyncMock()) as start:
            await main._check_one_channel("c")
            self.assertEqual(ch["live_check_status"], "offline")
            start.assert_not_awaited()

    async def test_drain_generation_change_invalidates_pending_auto_start(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "recordings", {}), \
                patch.object(main, "_monitor_runtime", {}), patch.object(main, "_maintenance_state", {"enabled": False, "generation": 4}):
            self.assertIsNone(await main._start_recording_for_channel("c", automatic=True, expected_channel=ch, expected_generation=2))

    async def test_retention_failure_does_not_stop_scheduler(self):
        ch = {"id": "c", "url": URL, "monitoring": True}
        checked = asyncio.Event()
        async def check(cid):
            checked.set()
        with patch.object(main, "channels", {"c": ch}), patch.object(main, "_monitor_runtime", {}), \
                patch.object(main, "_run_retention_cleanup", AsyncMock(side_effect=ValueError("fixture"))), \
                patch.object(main, "_check_one_channel", side_effect=check):
            task = asyncio.create_task(main.monitor_loop())
            try:
                await asyncio.wait_for(checked.wait(), 3)
                self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def test_invalid_legacy_monitor_intervals_are_bounded(self):
        for value, expected in [(None, 60), (float("inf"), 60), (-10, 10), (10**8, 3600)]:
            with patch.dict(main.settings, {"monitor_interval": value}):
                self.assertEqual(main._monitor_interval(), expected)
