import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request
import main
import state_store
from chat_replay import validate_chat, MAX_CHAT_BYTES

ROWS = [{"seconds": 0, "text": "مرحبا"}, {"seconds": 2.5, "text": "<img src=x onerror=alert(1)>"}]


def request(data=None, authenticated=True):
    body = json.dumps(data).encode() if data is not None else b""
    headers = [(b"content-type", b"application/json")]
    if authenticated:
        headers.append((b"authorization", b"Bearer fixture-session"))
    async def receive():
        return {"type":"http.request", "body": body, "more_body": False}
    return Request({"type":"http","method":"PUT","path":"/","headers":headers}, receive)


class ChatValidationTests(unittest.TestCase):
    def test_accepts_literal_text_equal_timestamps_and_unicode(self):
        rows = ROWS + [{"seconds": 2.5, "text": "same time"}]
        self.assertEqual(validate_chat(rows, 10), rows)
    def test_rejects_unknown_fields_unordered_invalid_or_overlong_data(self):
        for rows in ([], [{"seconds": True, "text": "x"}],
                     [{"seconds": float("nan"), "text": "x"}],
                     [{"seconds": 11, "text": "x"}],
                     [{"seconds": 0, "text": "x", "user_id": "private"}],
                     [{"seconds": 0, "text": "\x00"}],
                     [{"seconds": 0, "text": "x"*1001}],
                     [{"seconds": 2, "text": "x"}, {"seconds": 1, "text": "y"}],
                     [{"seconds": 0, "text": "a"*1000}]*1100):
            with self.subTest(length=len(rows)), self.assertRaises(ValueError):
                validate_chat(rows, 10)
        with self.assertRaises(ValueError):
            validate_chat(ROWS, None)


class ChatApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root=Path(directory.name)
        media=root/"fixture.mp4";media.write_bytes(b"fixture")
        self.rec={"id":"r","status":"completed","filename":media.name,"filepath":str(media),
                  "bytes":7,"created_at":123,"duration_seconds":10,"url":"https://www.tiktok.com/@fixture/live"}
        for name,value in (("RECORDINGS_DIR",root),("STATE_FILE",root/"state.json"),
                           ("recordings",{"r":self.rec}),("channels",{}),("settings",{}),
                           ("_backup_busy",set()),("_maintenance_state",{"enabled":False,"generation":0}),
                           ("_active_sessions",{"fixture-session":time.time()})):
            p=patch.object(main,name,value);p.start();self.addCleanup(p.stop)
        p=patch.object(main,"_load_account",return_value={"username":"fixture"});p.start();self.addCleanup(p.stop)

    async def put(self, rows=ROWS, revision=None, confirm=True, authenticated=True):
        return await main.import_chat_replay("r",request({"confirm":confirm,"expected_revision":revision,"comments":rows},authenticated))

    async def test_import_read_delete_persistence_and_privacy(self):
        result=await self.put()
        rev=result["revision"]
        self.assertEqual(result["count"],2)
        self.assertEqual(state_store.load(main.STATE_FILE)["recordings"]["r"]["chat_replay"],ROWS)
        response=await main.get_chat_replay("r",request())
        self.assertEqual(response.headers["cache-control"],"private, no-store")
        self.assertEqual(json.loads(response.body)["comments"],ROWS)
        self.assertNotIn("chat_replay",main._public_recording(self.rec))
        self.assertNotIn("chat_replay",main._backup_metadata(self.rec))
        self.assertNotIn("chat_replay_revision",main._backup_metadata(self.rec))
        view=await main.recording_viewers("r")
        self.assertEqual(view["chat_replay_count"],2)
        self.assertNotIn("chat_replay",view)
        self.assertIsNone(view["engagement"]["summary"]["comments"]["total"])
        with self.assertRaises(main.HTTPException) as error:
            await self.put()
        self.assertEqual(error.exception.status_code,409)
        await main.delete_chat_replay("r",request(),rev,True)
        self.assertNotIn("chat_replay",self.rec)
        self.assertNotIn("chat_replay",state_store.load(main.STATE_FILE)["recordings"]["r"])

    async def test_auth_confirmation_maintenance_and_atomic_failure(self):
        for call,code in [(lambda:self.put(authenticated=False),401),
                          (lambda:main.get_chat_replay("r",request(authenticated=False)),401),
                          (lambda:self.put(confirm=False),400),
                          (lambda:self.put(rows=[{"seconds":11,"text":"secret fixture"}]),400)]:
            with self.assertRaises(main.HTTPException) as error: await call()
            self.assertEqual(error.exception.status_code,code)
            self.assertNotIn("secret fixture",str(error.exception.detail))
        main._maintenance_state["enabled"]=True
        with self.assertRaises(main.HTTPException):await self.put()
        main._maintenance_state["enabled"]=False
        with patch.object(main,"_save_state_sync",return_value=False):
            with self.assertRaises(main.HTTPException) as error:await self.put()
            self.assertEqual(error.exception.status_code,507)
        self.assertNotIn("chat_replay",self.rec)
        self.assertNotIn("chat_replay_revision",self.rec)
        with self.assertRaises(main.HTTPException) as error:
            await self.put(rows=[{"seconds":0,"text":"x"*MAX_CHAT_BYTES}])
        self.assertEqual(error.exception.status_code,413)


class TrustedChatTests(ChatApiTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        now = time.time()
        self.rec.update(status="recording", media_started_at=now-60, last_media_at=now,
                        viewer_room_id="123", _verified_room_observation=("123", now))
        self.other = dict(self.rec, id="s", url="https://www.tiktok.com/@other/live",
                          viewer_room_id="456", _verified_room_observation=("456", now))
        main.recordings["s"] = self.other
        main.channels.update(c={"recording_id":"r", "url":self.rec["url"]},
                             d={"recording_id":"s", "url":self.other["url"]})
        main.settings["engagement_input"] = True
        for name, value in (("_state_load_failed", False), ("_signer_block", None)):
            p = patch.object(main, name, value); p.start(); self.addCleanup(p.stop)

    async def append(self, rid="r", room="123", revision=None, rows=None, confirm=True, authenticated=True):
        return await main.append_chat_events(rid, request({
            "confirm":confirm, "room_id":room, "expected_revision":revision,
            "comments":rows if rows is not None else [{"seconds":45,"text":"fixture comment"}]
        }, authenticated))

    async def test_import_read_delete_persistence_and_privacy(self):
        # Import remains finished-only; live collector events use the append endpoint.
        with self.assertRaises(main.HTTPException) as err:
            await self.put()
        self.assertEqual(err.exception.status_code,404)

    async def test_auth_confirmation_maintenance_and_atomic_failure(self):
        # Exercise the live append interface independently of finished imports.
        for call,code in [(lambda:self.append(authenticated=False),401),
                          (lambda:self.append(confirm=False),400),
                          (lambda:self.append(room="456"),409)]:
            with self.assertRaises(main.HTTPException) as err: await call()
            self.assertEqual(err.exception.status_code,code)
        main._maintenance_state["enabled"]=True
        with self.assertRaises(main.HTTPException):await self.append()
        main._maintenance_state["enabled"]=False
        with patch.object(main,"_save_state_sync",return_value=False):
            with self.assertRaises(main.HTTPException) as err:await self.append()
            self.assertEqual(err.exception.status_code,507)
        self.assertNotIn("chat_replay", self.rec)
        self.assertNotIn("chat_replay_source", self.rec)

    async def test_parallel_rooms_replay_cas_and_counts(self):
        import asyncio
        a,b=await asyncio.gather(self.append(), self.append("s","456",rows=[{"seconds":44,"text":"other room"}]))
        self.assertEqual((a["count"],b["count"]),(1,1))
        # The already supported counts route can accept both independently
        # verified rooms as well. No signer concurrency or refusal change.
        for rid, room, gifts in (("r","123",2),("s","456",5)):
            window=main.EngagementWindow(start=30,end=45,room_id=room,gifts=gifts,likes=10)
            self.assertEqual(await main.ingest_engagement(rid,main.EngagementInput(windows=[window])),
                             {"accepted":1,"duplicates":0})
        self.assertEqual((await main.recording_viewers("r"))["engagement"]["summary"]["gifts"]["total"],2)
        self.assertEqual((await main.recording_viewers("s"))["engagement"]["summary"]["gifts"]["total"],5)
        self.assertNotEqual(a["revision"],b["revision"])
        with self.assertRaises(main.HTTPException) as err: await self.append()
        self.assertEqual(err.exception.status_code,409)
        await self.append(revision=a["revision"],rows=[{"seconds":46,"text":"second comment"}])
        saved=state_store.load(main.STATE_FILE)["recordings"]
        self.assertEqual(len(saved["r"]["chat_replay"]),2)
        self.assertEqual(saved["s"]["chat_replay"],[{"seconds":44,"text":"other room"}])
        self.assertNotIn("chat_replay_source",main._backup_metadata(self.rec))
        self.assertNotIn("chat_replay",main._backup_metadata(self.rec))
        response=json.loads((await main.get_chat_replay("r",request())).body)
        self.assertEqual(response["source"],"trusted_local_collector")
        self.assertEqual(len(response["comments"]),2)
        self.assertNotIn("chat_replay",await main.recording_viewers("r"))
        self.assertIsNone((await main.recording_viewers("r"))["engagement"]["summary"]["comments"]["total"])
        self.rec.update(status="completed",duration_seconds=60)
        self.assertEqual(json.loads((await main.get_chat_replay("r",request())).body)["source"],"trusted_local_collector")

    async def test_no_ingest_after_refusal_or_conflicting_source(self):
        for name,value in (("viewer_miss_reasons",{"access_refused":1}),
                           ("viewer_miss_reasons",{"room_changed":1}),
                           ("signer_refusal","broker_refused"),
                           ("engagement_source","local_signer"),
                           ("last_media_at",time.time()-61)):
            old=self.rec.get(name)
            self.rec[name]=value
            with self.assertRaises(main.HTTPException) as err:await self.append()
            self.assertEqual(err.exception.status_code,409)
            if old is None:self.rec.pop(name)
            else:self.rec[name]=old
        for name,value in (("signer_enabled",True),("euler_enabled",True),("engagement_input",False)):
            old=main.settings.get(name)
            main.settings[name]=value
            with self.assertRaises(main.HTTPException) as err:await self.append()
            self.assertIn(err.exception.status_code,(403,409))
            if old is None:main.settings.pop(name)
            else:main.settings[name]=old
        with patch.object(main,"_signer_block","fixture"):
            with self.assertRaises(main.HTTPException):await self.append()
        self.assertNotIn("chat_replay",self.rec)

    async def audience(self, rid="r", room="123", rows=None, confirm=True, authenticated=True):
        req=main.AudienceInput(confirm=confirm,room_id=room,observations=rows if rows is not None else [
            {"seconds":30,"viewers":0,"total_likes":100},
            {"seconds":45,"viewers":12,"total_likes":125}])
        return await main.ingest_audience(rid,request(req.model_dump(),authenticated=authenticated))

    async def test_audience_gauges_keep_sources_rooms_and_units_separate(self):
        self.assertEqual(await self.audience(),{"accepted":4,"duplicates":0})
        self.assertEqual(await self.audience(),{"accepted":0,"duplicates":4})
        self.assertEqual(await self.audience("s","456",rows=[{"seconds":44,"viewers":90}]),
                         {"accepted":1,"duplicates":0})
        self.assertEqual([p["viewers"] for p in self.rec["viewer_samples"]],[0,12])
        self.assertEqual([p["viewers"] for p in self.other["viewer_samples"]],[90])
        view=await main.recording_viewers("r")
        self.assertEqual(view["summary"]["peak_viewers"],12)
        self.assertEqual(view["likes"]["observed_likes"],25)
        self.assertIsNone(view["engagement"]["summary"]["likes"]["total"])
        self.assertEqual(view["samples"][0]["source"],"trusted_local_collector")
        saved=state_store.load(main.STATE_FILE)["recordings"]
        self.assertEqual(saved["r"]["viewer_samples"],self.rec["viewer_samples"])
        self.assertEqual(saved["r"]["like_samples"],self.rec["like_samples"])
        self.assertEqual(main._backup_metadata(self.rec)["viewer_samples"],self.rec["viewer_samples"])
        self.rec.pop("_verified_room_observation")
        self.assertFalse(main._engagement_room_fresh(self.rec),
                         "Collector gauges must never independently authorize admission")
        with self.assertRaises(main.HTTPException):await self.audience()

    async def test_audience_atomic_validation_and_auth(self):
        for kwargs,code in [
            ({"authenticated":False},401),({"confirm":False},400),({"room":"456"},409),
            ({"rows":[{"seconds":40,"viewers":1},{"seconds":39,"viewers":2}]},400),
            ({"rows":[{"seconds":30,"viewers":1},{"seconds":900,"viewers":2}]},409),
            ({"rows":[{"seconds":30.03,"viewers":1}]},400),
            ({"rows":[{"seconds":30}]},400)]:
            with self.subTest(kwargs=kwargs),self.assertRaises(main.HTTPException) as err:
                await self.audience(**kwargs)
            self.assertEqual(err.exception.status_code,code)
            self.assertNotIn("viewer_samples",self.rec)
            self.assertNotIn("like_samples",self.rec)
        with patch.object(main,"_save_state_sync",return_value=False):
            with self.assertRaises(main.HTTPException) as err:await self.audience()
            self.assertEqual(err.exception.status_code,507)
        self.assertNotIn("viewer_samples",self.rec)
        with self.assertRaises(main.HTTPException) as err:
            await main.ingest_audience("r",request({"extra":"x"*65536}))
        self.assertEqual(err.exception.status_code,413)
        with self.assertRaises(main.HTTPException) as err:
            await main.ingest_audience("r",request({"confirm":True,"room_id":"123","observations":[{"seconds":1,"viewers":"PRIVATE_FIXTURE"}]}))
        self.assertEqual(err.exception.status_code,400)
        self.assertNotIn("PRIVATE_FIXTURE",err.exception.detail)
        await self.audience()
        for rows in [[{"seconds":30,"viewers":999}],[{"seconds":40,"viewers":2}]]:
            with self.assertRaises(main.HTTPException) as err:await self.audience(rows=rows)
            self.assertEqual(err.exception.status_code,409)
        self.assertEqual(len(self.rec["viewer_samples"]),2)

    async def test_audience_and_count_paths_share_refusal_and_maintenance_gates(self):
        win=main.EngagementInput(windows=[main.EngagementWindow(start=30,end=45,room_id="123",likes=1)])
        for flag,value in (("_signer_block","broker_refused"),("_state_load_failed",True),
                           ("_maintenance_state",{"enabled":True,"generation":1})):
            with patch.object(main,flag,value):
                self.assertEqual((await main.engagement_targets())["targets"],[])
                for call in (lambda:self.audience(),lambda:self.append(),lambda:main.ingest_engagement("r",win)):
                    with self.assertRaises(main.HTTPException) as err:await call()
                    self.assertEqual(err.exception.status_code,409)
        self.rec["viewer_miss_reasons"]={"access_refused":1}
        self.assertNotIn("r",[d["recording_id"] for d in (await main.engagement_targets())["targets"]])
        for call in (lambda:self.audience(),lambda:self.append(),lambda:main.ingest_engagement("r",win)):
            with self.assertRaises(main.HTTPException):await call()
        self.assertNotIn("viewer_samples",self.rec)

    async def test_audience_strict_schema(self):
        from pydantic import ValidationError
        for obs in ({"seconds":True,"viewers":1},{"seconds":1,"viewers":True},
                    {"seconds":1,"total_likes":-1},{"seconds":float("inf"),"viewers":1},
                    {"seconds":1,"viewers":1,"user_id":"not accepted"}):
            with self.subTest(obs=obs),self.assertRaises(ValidationError):
                main.AudienceInput(confirm=True,room_id="123",observations=[obs])

    async def test_authenticated_asgi_pipeline_for_two_rooms(self):
        # Real app routing and authentication; no network or upstream provider.
        import asyncio
        async def call(path, data=None, token=True):
            payload=json.dumps(data).encode() if data is not None else b""
            headers=[(b"host",b"localhost"),(b"content-type",b"application/json")]
            if token:
                headers.append((b"authorization",b"Bearer fixture-session"))
            scope={"type":"http","asgi":{"version":"3.0","spec_version":"2.4"},
                   "http_version":"1.1","method":"POST" if data is not None else "GET",
                   "scheme":"http","path":path,"raw_path":path.encode(),"query_string":b"",
                   "headers":headers,"server":("localhost",80),"client":("127.0.0.1",1234),"root_path":""}
            sent=[];received=False
            async def receive():
                nonlocal received
                if not received:
                    received=True
                    return {"type":"http.request","body":payload,"more_body":False}
                await asyncio.Event().wait()
            async def send(message): sent.append(message)
            await asyncio.wait_for(main.app(scope,receive,send),3)
            code=next(m["status"] for m in sent if m["type"]=="http.response.start")
            return code,json.loads(b"".join(m.get("body",b"") for m in sent if m["type"]=="http.response.body"))
        with patch.object(main,"HARDENED",True):
            for rid,room,count in (("r","123",11),("s","456",21)):
                base="/api/recordings/"+rid
                gauges={"confirm":True,"room_id":room,"observations":[
                    {"seconds":30,"viewers":count,"total_likes":100},
                    {"seconds":45,"viewers":count+1,"total_likes":120}]}
                counts={"windows":[{"start":30,"end":45,"room_id":room,"likes":10,
                                   "gifts":count,"comments":1}]}
                chat={"confirm":True,"room_id":room,"expected_revision":None,
                      "comments":[{"seconds":40,"text":"room "+room}]}
                for suffix,data in (("/audience-observations",gauges),("/engagement",counts),("/chat-replay/events",chat)):
                    self.assertEqual((await call(base+suffix,data,token=False))[0],401)
                    self.assertEqual((await call(base+suffix,data))[0],200)
                code,view=await call(base+"/viewers")
                self.assertEqual(code,200)
                self.assertEqual(view["summary"]["peak_viewers"],count+1)
                self.assertEqual(view["likes"]["observed_likes"],20)
                self.assertEqual(view["engagement"]["summary"]["gifts"]["total"],count)
                self.assertEqual(view["engagement"]["summary"]["likes"]["total"],10)
                self.assertEqual(view["engagement"]["summary"]["comments"]["total"],1)
                code,replay=await call(base+"/chat-replay")
                self.assertEqual(code,200)
                self.assertEqual(replay["comments"],chat["comments"])
            self.rec["viewer_miss_reasons"]={"access_refused":1}
            self.assertEqual((await call("/api/recordings/r/audience-observations",{
                "confirm":True,"room_id":"123","observations":[{"seconds":50,"viewers":30}]}))[0],409)
            self.assertEqual([p["viewers"] for p in self.rec["viewer_samples"]],[11,12])

    async def test_audience_sampling_budget_and_cadence(self):
        with self.assertRaises(main.HTTPException) as err:
            await self.audience(rows=[{"seconds":30,"viewers":1},{"seconds":31,"viewers":2}])
        self.assertEqual(err.exception.status_code,409)
        self.assertNotIn("viewer_samples",self.rec)
        with patch.object(main,"LOCAL_AUDIENCE_MAX_SAMPLES",1):
            await self.audience(rows=[{"seconds":30,"viewers":1}])
            self.assertEqual(await self.audience(rows=[{"seconds":30,"viewers":1}]),{"accepted":0,"duplicates":1})
            with self.assertRaises(main.HTTPException) as err:
                await self.audience(rows=[{"seconds":40,"viewers":2}])
            self.assertEqual(err.exception.status_code,409)
            self.assertTrue(main.add_viewer_sample(self.rec,3,self.rec["media_started_at"]+50,source="tiktok-room-info",room_id="123"))
        self.assertEqual([p["viewers"] for p in self.rec["viewer_samples"]],[1,3])

    async def test_collector_http_requires_account_and_caps_counts_body(self):
        with patch.object(main,"HARDENED",False),patch.object(main,"_load_account",return_value=None):
            for fn in (lambda:main.engagement_targets_http(request()),lambda:main.ingest_engagement_http("r",request({"windows":[]}))):
                with self.assertRaises(main.HTTPException) as err:await fn()
                self.assertEqual(err.exception.status_code,401)
        with self.assertRaises(main.HTTPException) as err:
            await main.ingest_engagement_http("r",request({"windows":[],"extra":"x"*65536}))
        self.assertEqual(err.exception.status_code,413)
        with self.assertRaises(main.HTTPException) as err:
            await main.ingest_engagement_http("r",request({"windows":[{"private":"PRIVATE_FIXTURE"}]}))
        self.assertEqual(err.exception.status_code,400)
        self.assertNotIn("PRIVATE_FIXTURE",err.exception.detail)
        self.assertNotIn("engagement_windows",self.rec)
