"""Synthetic-only status stream, observer and historical aggregation regressions."""
import asyncio
import contextlib
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory

from engagement import EngagementTotals, observed_viewer_peak, viewer_coverage
from dashboard_updates import DashboardEvents
from recording_library import query_library, build_library, new_capture_outcomes, note_capture_outcome


class Analytics(unittest.TestCase):
    def test_streaming_top_k_matches_stable_full_rank_deep_clamp_and_facets(self):
        # Duplicate sort keys as well as IDs: stably preserve underlying order.
        rows=[{"id":str(i%17),"created_at":i%11, "seq":i, "tags":["all" if i%3 else "extra"],
               "last_played_at": i%7, "duration_seconds": i%5} for i in range(10000)]
        for kind,field in (("recent",None),("played","last_played_at"),("duration","duration_seconds")):
            rank=lambda r: ((-(r[field] or -1),) if field=="duration_seconds" else
                            (-r[field],) if field else ()) + (-r["created_at"],r["id"])
            full=sorted((row for row in rows if row["tags"]==["all"]),key=rank)
            for page in (0,8,41,42,900):
                result=query_library(iter(rows),sort=kind,page=page,page_size=48,tag="all")
                actual=min(page,(len(full)-1)//48)
                self.assertEqual(result["recordings"],full[actual*48:(actual+1)*48])
                self.assertEqual(result["total"],len(full))
                self.assertEqual(result["facets"]["tags"],["all","extra"])

    def test_incremental_engagement_and_missing_are_not_replaced_by_zero(self):
        blank={"likes":None, "gifts":None, "comments":None, "shares":None, "follows":None}
        first={**blank,"start":5,"end":10,"likes":0}
        second={**blank,"start":20,"end":22,"likes":7,"shares":0}
        totals=EngagementTotals().extend(iter([first]))
        before=totals.summary()
        self.assertEqual(before["likes"]["per_minute"],0)
        self.assertIsNone(before["shares"]["total"])
        stats=totals.extend([second]).summary()
        self.assertEqual(stats["likes"],{"covered_seconds":7,"total":7,"per_minute":60,
                                         "peak_per_minute":210})
        self.assertEqual(stats["shares"]["total"],0)
        self.assertIsNone(stats["comments"]["peak_per_minute"])
        self.assertEqual(before["likes"]["total"],0)

    def test_discontinuous_samples_are_not_interpolated(self):
        points = [{"viewers": 0, "seconds": 0, "room_id": "101"},
                  {"viewers": 4, "seconds": 30, "room_id": "101"},
                  {"viewers": 9, "seconds": 200, "room_id": "101"},
                  {"viewers": 0, "seconds": 1, "room_id": "102"},
                  {"total": 999, "seconds": 2}, {"viewers": True, "seconds": 3}]
        self.assertEqual(viewer_coverage(points, 30), {
            "observations": 4, "zero_observations": 2, "first_seconds": 0,
            "last_seconds": 1, "spacing_gaps": 1, "longest_spacing_seconds": 170,
            "discontinuities": 1})
        self.assertEqual(observed_viewer_peak(points), 9)
        self.assertIsNone(observed_viewer_peak([None, {"viewers": False}, {"viewers": -1},
                                                {"total": 1000}, {"viewers": "1"}]))
        self.assertEqual(observed_viewer_peak([{"viewers": 0}]), 0)
        self.assertIsNone(viewer_coverage([], 0)["spacing_gaps"])

    def test_live_capture_denominator_no_clips_probes_or_unknown_as_zero(self):
        group = new_capture_outcomes()
        def add(status, days_ago, media=True, peak=None, **extra):
            record = {"status": status, "created_at": (100-days_ago)*86400, **extra}
            note_capture_outcome(group, record, media, peak, 100)
        add("completed", 1, peak=0)
        add("archived", 8, peak=6)
        add("completed", 9, peak=10, is_clip=True)
        add("recording", 2, peak=100)
        add("error", 4, media=False)
        add("error", 5, media=False, started_at=123)
        add("error", 15, peak=12)
        self.assertEqual(group, {"terminal_started":4,"completed_with_media":2,
             "error_with_media":1,"terminal_without_media":1,"unclassified_pre_start":1,
             "recent_peak":0,"previous_peak":6,"recent_sampled_files":1,"previous_sampled_files":1})

    def test_library_keeps_membership_and_authority_unchanged(self):
        rows = {i:dict(id=i, channel_id="c", status=status, **extra) for i,status,extra in [
            ("a","completed",{"local": True, "viewer_samples": [{"viewers": 0}]}),
            ("b","archived",{"backup": {"bytes": 3}}),
            ("c","error",{}),("d","error",{"started_at": 30}),
            ("e","completed",{"is_clip":True,"local":True}),
            ("f","recording",{"local":True})]}
        groups,members=build_library({"c":{"platform":"TikTok","url":"https://www.tiktok.com/@a/live"}},
                                      rows,local_exists=lambda r:r.get("local"))
        g=groups[0]; self.assertEqual([x["id"] for x in members[g["id"]]],["a","b","e"])
        self.assertEqual(g["capture_outcomes"]["terminal_started"],3)
        self.assertEqual(g["capture_outcomes"]["completed_with_media"],2)
        self.assertEqual(g["capture_outcomes"]["unclassified_pre_start"],1)


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_dedup_heartbeat_revision_revocation_no_payload(self):
        pool=DashboardEvents(interval=.001, heartbeat=.01, lifetime=2)
        state=["secret-revision",True]
        gen=pool.events(lambda:state[1],lambda:state[0])
        self.assertEqual(await anext(gen),b"event: invalidate\ndata: {}\n\n")
        self.assertEqual(await asyncio.wait_for(anext(gen),.3),b": keepalive\n\n")
        state[0]="different-secret"
        self.assertEqual(await anext(gen),b"event: invalidate\ndata: {}\n\n")
        state[1]=False
        self.assertEqual(await anext(gen),b"event: session-end\ndata: {}\n\n")
        with self.assertRaises(StopAsyncIteration):
            await anext(gen)

    async def test_lease_renews_before_shutdown_budget(self):
        pool = DashboardEvents()
        self.assertLess(pool.lifetime + 1 + 25 + 5, 40)
        pool.lifetime = .01
        events = [event async for event in pool.events(lambda: True, lambda: 1)]
        self.assertEqual(events[-1], b"event: renew\ndata: {}\n\n")

    async def test_response_reclaims_slots_on_completion_cancel_and_slow_reader(self):
        # http.disconnect is handled by ASGI 2.4 servers as a failed send.
        scope={"type":"http","asgi":{"spec_version":"2.4"}}
        async def receive(): await asyncio.sleep(10)
        async def send(msg): pass
        pool=DashboardEvents(max_clients=1,interval=.001,heartbeat=.001,lifetime=.01)
        response=pool.response(lambda:True,lambda:1)
        self.assertIsNone(pool.response(lambda:True,lambda:1))
        await response(scope,receive,send);self.assertEqual(pool.active,0)
        started=asyncio.Event()
        async def stuck(msg):
            started.set()
            await asyncio.sleep(100)
        task=asyncio.create_task(pool.response(lambda:True,lambda:1)(scope,receive,stuck))
        await asyncio.wait_for(started.wait(),1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(pool.active,0)

    async def test_channel_projection_scans_only_once_and_ties_stable(self):
        import main
        class Rows(dict):
            visits=0
            def values(self):
                self.visits+=1;return super().values()
        channels={x:{"id":x,"created_at":30} for x in ["a","b","c"]}
        rows=Rows({i:{"id":i,"channel_id":"a","status":"completed","created_at":10}
                   for i in ["first","second"]})
        with patch.object(main,"channels",channels),patch.object(main,"recordings",rows):
            got=await main.list_channels()
            self.assertEqual(got[0]["last_rec_id"],"first");self.assertEqual(rows.visits,1)
            self.assertNotIn("last_rec_id",got[1])
            for ch in channels.values():ch["recording_id"]="first"
            self.assertEqual(len(await main.list_channels()),3)
            self.assertEqual(rows.visits,1)

    async def test_authenticated_stream_through_actual_ingress(self):
        import socket, uvicorn, main, ingress
        with TemporaryDirectory() as d:
            account=Path(d)/"account.json";account.write_text('{"username":"fixture"}')
            sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen();sock.setblocking(False)
            server=uvicorn.Server(uvicorn.Config(main.app,log_config=None,access_log=False,
                                                  lifespan="off",host="127.0.0.1"))
            pool=DashboardEvents(max_clients=1,interval=.01,heartbeat=.04,lifetime=2)
            with (patch.object(main,"ACCOUNT_FILE",account),
                  patch.object(main,"_dashboard_events",pool),
                  patch.object(main,"_active_sessions",{"fixture-token":time.time()}),
                  patch.object(ingress,"UPSTREAM","127.0.0.1"),
                  patch.object(ingress,"PORT",sock.getsockname()[1])):
                task=asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    for _ in range(100):
                        if server.started:break
                        await asyncio.sleep(.01)
                    self.assertTrue(server.started)
                    relay=await asyncio.start_server(ingress.relay,"127.0.0.1",0)
                    port=relay.sockets[0].getsockname()[1]
                    async def open_feed(cookie=False):
                        reader,writer=await asyncio.open_connection("127.0.0.1",port)
                        cookie_header=b"Cookie: streamrec_session=fixture-token\r\n" if cookie else b""
                        writer.write(b"GET /api/operations/events HTTP/1.1\r\nHost: localhost\r\n"+
                                     cookie_header+b"Connection: close\r\n\r\n")
                        await writer.drain()
                        hdr=await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"),2)
                        return reader,writer,hdr
                    async with relay:
                        r0,w0,h0=await open_feed();self.assertIn(b" 401 ",h0);w0.close();await w0.wait_closed()
                        r,w,h=await open_feed(True)
                        try:
                            self.assertIn(b" 200 ",h);self.assertIn(b"text/event-stream",h)
                            self.assertIn(b"no-store",h)
                            first=await asyncio.wait_for(r.readuntil(b"data: {}\n\n"),2)
                            self.assertIn(b"event: invalidate",first)
                            r2,w2,h2=await open_feed(True)
                            self.assertIn(b" 429 ",h2);w2.close();await w2.wait_closed()
                            main._active_sessions.clear()
                            end=await asyncio.wait_for(r.read(),2)
                            self.assertIn(b"event: session-end",end);self.assertNotIn(b"fixture-token",end)
                        finally:
                            w.close();await w.wait_closed()
                finally:
                    server.should_exit=True
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(task,4)
                    sock.close()
            self.assertEqual(pool.active,0)
