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
