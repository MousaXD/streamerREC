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
