"""Offline monitor/capture integration. No credentials, destinations, or network."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import capture_policy as policy
import main


class PolicyTests(unittest.TestCase):
    def test_only_explicit_provider_evidence_and_stale_never_live(self):
        for status, data, expected in (
            ("unknown", {}, "unknown"), ("live", {}, "verified_live"),
            ("offline", {}, "verified_offline"),
            ("unknown", {"provider_condition":"session_required"}, "session_required"),
            ("unknown", {"provider_condition":"session_expired"}, "session_expired"),
            ("unknown", {"provider_condition":"unavailable"}, "unavailable"),
            ("live", {"live_check_refused": True, "live_check_refusal":{"status":429}}, "rate_limited"),
            ("unknown", {"live_check_refused": True, "live_check_refusal":{"status":401}}, "refused"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(policy.observation(status, data), expected)
        self.assertEqual(policy.fresh_observation("verified_live", 2, 1000, 120), "stale")
        self.assertEqual(policy.fresh_observation("verified_live", None, 1000, 120), "unknown")
        self.assertEqual(policy.fresh_observation("verified_live", 1500, 1000, 120), "stale")

    def test_scheduler_accounts_for_occupied_slots_and_oldest_due(self):
        jobs = [policy.DueProbe("t2", "tiktok", 2), policy.DueProbe("t1", "tiktok", 1),
                policy.DueProbe("b1", "bigo", 3), policy.DueProbe("o1", "other", 4)]
        self.assertEqual(policy.select_probes(jobs, {}, 2, 1), ["t1", "b1"])
        self.assertEqual(policy.select_probes(jobs, {"t0": "tiktok"}, 4, 1), ["b1", "o1"])
        self.assertEqual(policy.select_probes(jobs, {"t2": "tiktok"}, 1, 2), [])
        self.assertEqual(policy.select_probes(jobs, {"t1": "tiktok"}, 3, 2), ["t2","b1"])

    def test_invalid_config_fails_closed(self):
        for value in ("-1", "junk", "999", " 1", "٠", ""):
            with self.assertRaises(ValueError):
                policy.integer_limit(value, 0, 0, 256)
        self.assertEqual(policy.integer_limit(None, 0, 0, 256), 0)
        self.assertEqual(policy.integer_limit("4", 0, 0, 256), 4)

    def test_diagnostics_do_not_invent_media_or_segment_counts(self):
        rec = {"id":"r", "status":"error", "bytes":452, "error":"token=FIXTURE",
               "capture_exit_code":13, "capture_outcome":"provider_refused", "backup":{"secret":"FIXTURE"}}
        report = policy.capture_summary(rec, finalizing=False, local=False)
        self.assertFalse(report["local_media_available"])
        self.assertTrue(report["has_backup_reference"])
        self.assertEqual(report["outcome"], "provider_refused")
        self.assertEqual(report["exit_code"], 13)
        self.assertIsNone(report["last_media_growth_at"])
        self.assertIsNone(report["dropped_segments"])
        self.assertNotIn("FIXTURE", json.dumps(report))


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cross_channel_limit_and_manual_stop_on_full_disk_during_drain(self):
        channels = {key: {"id":key,"url":"https://www.tiktok.com/@"+key+"/live","platform":"TikTok"}
                    for key in ("one","two")}
        with patch.object(main, "_CAPTURE_LIMIT", 1), patch.object(main, "_capture_admissions", set()), \
             patch.object(main,"_finalizing_ids",set()), patch.object(main, "recordings", {}), \
             patch.object(main, "channels", channels), patch.object(main,"_recording_locks",{}), \
             patch.object(main,"_monitor_runtime",{}), patch.object(main,"_space_available",return_value=True), \
             patch.object(main,"run_recording", AsyncMock()):
            results = await asyncio.gather(main.record_channel("one"), main.record_channel("two"),
                                           return_exceptions=True)
            self.assertEqual(len(main.recordings),1)
            self.assertEqual({item.status_code for item in results if isinstance(item,main.HTTPException)}, {409})
            admitted = next(iter(main.recordings.values()))["channel_id"]
            with patch.object(main, "_maintenance_enabled",return_value=True), \
                 patch.object(main,"_space_available", return_value=False):
                self.assertEqual(await main.stop_channel(admitted), {"ok":True})
                self.assertTrue(next(iter(main.recordings.values()))["stopping"])
            await asyncio.sleep(0)

    async def test_refresh_singleflight_one_cancelled_waiter_does_not_cancel_other(self):
        entry, release = asyncio.Event(), asyncio.Event()
        channel = {"id":"c", "url":"https://www.tiktok.com/@fixture/live","platform":"TikTok"}
        async def metadata(*_args,**_kwargs):
            entry.set()
            await release.wait()
            return {"is_live":False, "live_check_status":"offline","viewer_count":None}
        with patch.object(main,"channels",{"c":channel}),patch.object(main,"_monitor_runtime",{}), \
             patch.object(main,"fetch_metadata",side_effect=metadata) as fetch,patch.object(main,"_save_state"):
            a=asyncio.create_task(main.refresh_channel("c")); await asyncio.wait_for(entry.wait(),1)
            b=asyncio.create_task(main.refresh_channel("c")); await asyncio.sleep(0)
            a.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await a
            release.set()
            result = await asyncio.wait_for(b,1)
            self.assertEqual(result["provider_state"], "verified_offline")
            fetch.assert_awaited_once()
            self.assertNotIn("refresh_flight",main._monitor_runtime["c"])

    async def test_cancel_last_refresh_reaps_work(self):
        state = {}; entry, cancelled = asyncio.Event(), asyncio.Event()
        async def runner():
            entry.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        call = asyncio.create_task(policy.shared_refresh(state,runner))
        await asyncio.wait_for(entry.wait(),1); call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        self.assertTrue(cancelled.is_set())
        self.assertNotIn("refresh_flight", state)

    async def test_provider_unavailable_and_login_required_retain_unknown_live_status(self):
        for error, kind in [(main.BigoTransportError, "unavailable"),
                            (main.BigoLoginRequired, "session_required"),
                            (main.BigoVerificationError, "refused")]:
            c = {"id":"c", "url":"https://www.bigo.tv/fixture","platform":"Bigo","monitoring":True}
            with patch.object(main,"channels",{"c":c}),patch.object(main,"_monitor_runtime",{}), \
                 patch.object(main,"probe_live",side_effect=error("FIXTURE_SECRET")):
                await main._check_one_channel("c")
                public=main._public_channel(c)
                self.assertEqual(public["provider_state"],kind)
                self.assertEqual(public["live_check_status"],"unknown")
                self.assertIsNone(public["viewer_count"])
                self.assertNotIn("FIXTURE_SECRET", json.dumps(public))
                if kind in {"refused","session_required"}:
                    self.assertFalse(main._automatic_capture_allowed("c", c))


class WriterGuardTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(__import__("sys").platform.startswith("linux"), "Linux writer descriptor contract")
    async def test_process_survives_parent_fd_close_and_restart_never_publishes_live_writer(self):
        import os
        from pathlib import Path
        import tempfile
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            root = base/"media"
            folder = root/"YouTube"/"Fixture"/"2026-01-01"
            folder.mkdir(parents=True)
            workspace = Path(tempfile.mkdtemp(prefix=".capture-",dir=folder))
            rid, cid = "guard", "channel"
            ch = {"id":cid, "platform":"YouTube", "url":"https://www.youtube.com/@fixture/live",
                  "monitoring":True, "recording_id":rid}
            rec = {"id":rid,"channel_id":cid,"url":ch["url"],"platform":ch["platform"],
                   "status":"recording", "created_at":1000, "bytes":10, "log":[]}
            with patch.object(main,"RECORDINGS_DIR",root),patch.object(main,"STATE_FILE",base/"state.json"), \
                 patch.object(main,"channels",{cid:ch}),patch.object(main,"recordings",{rid:rec}), \
                 patch.object(main,"_monitor_runtime",{}),patch.object(main,"_recording_locks",{}), \
                 patch.object(main,"_state_load_failed",False),patch.object(main,"_state_export_current",False):
                fd = policy.open_writer_guard(workspace)
                try:
                    j = main._persist_capture_journal(rec, workspace, "fixture_guard", "yt-dlp", writer_fd=fd)
                    # The synthetic child appends to its own generated media, keeps
                    # the inherited lock and exits only on stdin EOF. No process IDs
                    # from journal state are trusted, signalled, or even required.
                    media = workspace/"fixture_guard.mp4"
                    program = ("import os,sys; "
                               "f=open(sys.argv[1],'xb'); f.write(b'initial'); f.flush(); "
                               "print('ready', flush=True); sys.stdin.buffer.read(1); "
                               "f.write(b'-finished'); f.close()")
                    child = subprocess.Popen([sys.executable, "-c", program, str(media)], pass_fds=(fd,),
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=False)
                finally:
                    os.close(fd)
                try:
                    ready = await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), 3)
                    self.assertEqual(ready.strip(), b"ready")
                    self.assertEqual(policy.writer_condition(workspace,j), "writer_present")
                    self.assertIsNone(main._recover_capture_journal(rid, rec))
                    main.recordings.clear(); main.channels.clear()
                    main._load_state()
                    restored = main.recordings[rid]
                    self.assertEqual(restored["capture_outcome"],"writer_needs_review")
                    self.assertFalse(restored.get("filepath"))
                    self.assertEqual(media.read_bytes(), b"initial")
                    self.assertFalse((folder/media.name).exists())
                    with self.assertRaisesRegex(main.HTTPException, "offline review"):
                        await main.record_channel(cid)
                    self.assertTrue(main._monitor_state(cid, main.channels[cid])["orphan_writer_hold"])
                finally:
                    child.stdin.close()
                    try:
                        await asyncio.wait_for(asyncio.to_thread(child.wait, timeout=3), 4)
                    finally:
                        if child.poll() is None:
                            child.terminate(); child.wait(timeout=2)
                        child.stdout.close()
                self.assertEqual(policy.writer_condition(workspace,j), "released")
                main.recordings.clear(); main.channels.clear(); main._monitor_runtime.clear()
                main._load_state()
                self.assertFalse(main._monitor_state(cid,main.channels[cid]).get("orphan_writer_hold"))
                self.assertEqual(media.read_bytes(), b"initial-finished")
                self.assertFalse((folder/media.name).exists()) # manual review once quarantined
                self.assertNotIn("filepath", main.recordings[rid])
                self.assertEqual(main.recordings[rid]["capture_outcome"], "restart_interrupted")
                # Quarantine review is preserved after release; relocating that
                # reviewed private staging copy is not a new live writer.
                workspace.rename(workspace.with_name(".operator-reviewed"))
                main.recordings.clear(); main.channels.clear(); main._monitor_runtime.clear()
                main._load_state()
                self.assertFalse(main._monitor_state(cid,main.channels[cid]).get("orphan_writer_hold"))

    def test_unknown_protocol_and_replacement_never_count_as_release(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            self.assertEqual(policy.writer_condition(root,{"writer_guard":"future"}), "unconfirmed")
            self.assertEqual(policy.writer_condition(root,{"writer_guard":policy.WRITER_GUARD,
                                                         "workspace_identity":[0,0]}), "unconfirmed")
            self.assertEqual(policy.writer_condition(root,{}),"legacy")

    def test_restart_orphan_hook_is_readonly_independent_of_platform(self):
        # No real process scans, signals or reaping of arbitrary tasks.
        import sys
        from types import SimpleNamespace
        from unittest.mock import Mock
        ps = SimpleNamespace(process_iter=Mock(side_effect=AssertionError("process scan")))
        with patch.dict(sys.modules, {"psutil":ps}), patch.object(main.subprocess,"run") as run, \
             patch.object(main,"_kill_proc") as kill, patch.object(main,"_monitor_runtime",
                 {"one":{"orphan_writer_hold":True}, "two":{}}):
            for windows in (False,True):
                with patch.object(main,"IS_WINDOWS",windows):
                    self.assertEqual(main._sweep_orphan_recorders(),1)
            ps.process_iter.assert_not_called(); run.assert_not_called(); kill.assert_not_called()
