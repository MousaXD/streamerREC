"""Offline backup reliability fixtures, including a real worker and rclone."""
import asyncio
from contextlib import ExitStack
from copy import deepcopy
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

import backup_bridge
from backup_bridge import BackupOperationError, backup_failure_details, backup_retry_state
from backup_worker import BackupWorker, BoundedBackupServer, Handler, _failure_code
import main
import state_store


class BackupBackoffTests(unittest.IsolatedAsyncioTestCase):
    def test_retry_policy_is_bounded_and_worker_failure_diagnostics_are_redacted(self):
        failure = backup_failure_details(BackupOperationError(
            "server secret and /private/path", "object_missing", "sync_metadata"), "sync")
        self.assertNotIn("private", str(failure))
        self.assertEqual((failure["stage"], failure["code"]), ("metadata", "object_missing"))
        previous = None
        expected = (300, 600, 1200, 2400, None)
        for i, delay in enumerate(expected, 1):
            previous = backup_retry_state(previous, failure, key="same", now=0, interval=300, jitter=1)
            self.assertEqual(previous["attempts"], i)
            self.assertEqual(previous["retry_at"], delay)
        self.assertEqual(len(previous["history"]), 4)
        next_destination = backup_retry_state(previous, failure, key="changed", now=0, interval=300, jitter=1)
        self.assertEqual(next_destination["attempts"], 1)

    def test_host_only_bandwidth_limit_is_validated_and_applied_to_copy(self):
        with tempfile.TemporaryDirectory() as path:
            with patch.dict(os.environ, {"STREAMREC_BACKUP_LIMIT_KIB": "--arbitrary-flag"}):
                with self.assertRaisesRegex(ValueError, "STREAMREC_BACKUP_LIMIT_KIB"):
                    BackupWorker(path, path)
            with patch.dict(os.environ, {"STREAMREC_BACKUP_LIMIT_KIB": "4096"}):
                worker = BackupWorker(path, path)
            with patch.object(worker, "_stream_command") as command:
                worker.run("copyto", "--immutable", "--", "/synthetic/source", "/synthetic/target")
                self.assertEqual(command.call_args.args[0][1:3], ["--bwlimit", "4096K"])
                self.assertIsNone(worker.progress())

    async def test_permanent_file_failures_do_not_block_good_rows_or_come_back_after_reload(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            path = Path(directory) / "state.json"
            records = {f"r{i}": {"id": f"r{i}", "status": "completed", "bytes": 12,
                                  "backup": {"media": f"fixture:{i}", "md5": "a" * 32}}
                       for i in range(205)}
            for key, value in {"STATE_FILE": path, "RECORDINGS_DIR": Path(directory), "recordings": records,
                               "channels": {}, "settings": {"backup_destination": "archive:fixture"},
                               "_backup_progress": {}, "_backup_busy": set(), "_backup_operations": set(),
                               "_state_load_failed": False, "_state_owner_check": None, "_state_owner_revision": None,
                               "_state_export_current": False, "_state_export_proof": None}.items():
                stack.enter_context(patch.object(main, key, value))
            job = dict(id="isolated", state="running", action="sync", ids=list(records),
                       automatic_sync=True, destination="archive:fixture",
                       done=0, succeeded=0, failed={}, processed_bytes=0)
            stack.enter_context(patch.object(main, "_backup_job", job))

            async def perform(rec, *_args, **_kwargs):
                if int(rec["id"][1:]) in range(5):
                    raise BackupOperationError("fixture incompatible sidecar", "metadata_invalid", "sync_metadata")

            stack.enter_context(patch.object(main, "_backup_one", side_effect=perform))
            await main._run_backup(job)
            self.assertEqual((job["done"], job["succeeded"], job["outcome"]), (205, 200, "completed_with_failures"))
            self.assertEqual(set(job["failure_details"]), {f"r{i}" for i in range(5)})
            reloaded = state_store.load(path)["recordings"]
            self.assertEqual(set(reloaded), set(records))
            for rid in job["failed"]:
                self.assertIsNone(reloaded[rid]["backup_retry"]["retry_at"])
                self.assertFalse(main._sync_retry_ready(reloaded[rid], main._sync_retry_scope(), time.time()))
                self.assertEqual(reloaded[rid]["backup"], records[rid]["backup"])
            self.assertIn("r0", main._sync_queue())
            self.assertNotIn("r0", main._sync_queue(automatic=True))

    async def test_lost_reply_defers_automatic_destination_without_poisoning_rows(self):
        with ExitStack() as stack:
            records = {"r1": {"id": "r1"}, "r2": {"id": "r2"}}
            settings = {"backup_destination": "archive:fixture"}
            progress = {}
            job = dict(id="uncertain", state="running", action="sync", ids=list(records),
                       automatic_sync=True, destination="archive:fixture",
                       done=0, succeeded=0, failed={}, processed_bytes=0)
            for key, value in {"recordings": records, "settings": settings,
                               "_backup_progress": progress, "_backup_busy": set(),
                               "_backup_operations": set()}.items():
                stack.enter_context(patch.object(main, key, value))
            stack.enter_context(patch.object(main, "_journal_backup"))
            operation = stack.enter_context(patch.object(main, "_backup_one", AsyncMock(side_effect=
                BackupOperationError("reply lost", "reply_uncertain", "sync_metadata"))))
            await main._run_backup(job)
            self.assertEqual(operation.await_count, 1)
            self.assertEqual((job["state"], job["outcome"]), ("cancelled", "blocked"))
            self.assertNotIn("backup_retry", records["r1"])
            self.assertTrue(main._sync_destination_deferred())
            with patch.object(main.time, "time", return_value=progress["deferred"]["until"] + 1):
                self.assertFalse(main._sync_destination_deferred())
                self.assertTrue(main._backup_interval_elapsed())
            settings["backup_destination"] = "archive:different"
            self.assertFalse(main._sync_destination_deferred())

    async def test_automatic_sweep_admits_new_record_at_safe_boundary(self):
        with ExitStack() as stack:
            records = {f"r{i}": {"id": f"r{i}", "status": "completed", "bytes": 12} for i in range(20)}
            completed = []
            job = dict(id="sweep", state="running", action="sync", ids=list(records),
                       automatic_sync=True, destination="archive:fixture",
                       done=0, succeeded=0, failed={}, processed_bytes=0)
            for key, value in {"recordings": records, "settings": {"backup_auto": True,
                    "backup_destination": "archive:fixture"}, "_backup_progress": {},
                    "_backup_busy": set(), "_backup_operations": set()}.items():
                stack.enter_context(patch.object(main, key, value))
            stack.enter_context(patch.object(main, "_maintenance_enabled", return_value=False))
            stack.enter_context(patch.object(main, "_journal_backup"))
            stack.enter_context(patch.object(main, "_backup_eligible", return_value=True))
            stack.enter_context(patch.object(main, "_backup_record_status", return_value="pending"))

            async def finish(rec, *_args, **_kwargs):
                completed.append(rec["id"])
                if rec["id"] == "r1":
                    records["new"] = {"id": "new", "status": "completed", "bytes": 12}
                    held = records["held"] = {"id":"held", "status":"completed", "bytes":12}
                    held["backup_retry"] = {"key":main._sync_retry_key(held,main._sync_retry_scope()),
                                            "attempts":5, "retry_at":None}

            stack.enter_context(patch.object(main, "_backup_one", side_effect=finish))
            await main._run_backup(job)
            self.assertEqual(completed[:9], [*(f"r{i}" for i in range(8)), "new"])
            self.assertEqual(completed[9:], [f"r{i}" for i in range(8, 20)])
            self.assertEqual(job["done"], 21)


@unittest.skipUnless(shutil.which("rclone"), "local rclone fixture dependency unavailable")
class LocalBackupRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_mounted_backup_only_repair_and_replay_after_lost_reply(self):
        await self.exercise_local_repair(use_socket=False)

    async def test_mounted_backup_only_repair_over_real_socket(self):
        import socket
        try:
            with socket.socket(socket.AF_UNIX):
                pass
        except PermissionError:
            self.skipTest("runner denies UNIX sockets; run locally")
        await self.exercise_local_repair(use_socket=True)

    async def exercise_local_repair(self, *, use_socket):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory).resolve()
            source, destination, control = (root / name for name in ("source", "destination", "control"))
            for folder in (source, destination, control):
                folder.mkdir()
            config = root / "rclone.conf"
            config.touch(mode=0o600)
            stack.enter_context(patch("backup_worker.Path.home", return_value=root))
            stack.enter_context(patch.dict(os.environ, {"RCLONE_CONFIG": str(config)}))
            worker = BackupWorker(source, control)
            if use_socket:
                socket = control / "worker.sock"
                stack.enter_context(patch.object(backup_bridge, "SOCKET", socket))
                server = stack.enter_context(BoundedBackupServer(str(socket), Handler))
                server.worker = worker
                server_thread = threading.Thread(target=server.serve_forever, daemon=True)
                server_thread.start()
                stack.callback(server_thread.join, 5)
                stack.callback(server.shutdown)
                worker_call = backup_bridge.call_backup
            else:
                # Same production execution paths and real local rclone;
                # the alternate test also exercises the request framing.
                async def worker_call(op, timeout=120, **kwargs):
                    try:
                        return worker.execute({"op": op, **kwargs})
                    except (RuntimeError, ValueError, OSError) as exc:
                        raise BackupOperationError(str(exc), _failure_code(exc), op) from exc
                stack.enter_context(patch.object(main, "call_backup", worker_call))
            media = source / "fixture.mp4"
            media.write_bytes(b"synthetic checksum fixture")
            rec = {"id": "test", "platform": "tiktok", "filename": media.name, "filepath": str(media),
                   "bytes": media.stat().st_size, "status": "completed", "created_at": 1,
                   "account_username": "fixture", "account_display_name": "Fixture"}
            identity = worker.identity(str(destination))
            for key, value in {"STATE_FILE": source / "streamrec.json", "RECORDINGS_DIR": source,
                               "recordings": {"test": rec}, "channels": {},
                               "settings": {"backup_destination": str(destination), "backup_destination_identity": identity,
                                            "backup_destination_kind": "mounted_folder"},
                               "_backup_busy": set(), "_backup_operations": set(), "_state_load_failed": False,
                               "_state_owner_check": None, "_state_owner_revision": None,
                               "_state_export_current": False, "_state_export_proof": None}.items():
                stack.enter_context(patch.object(main, key, value))
            result = await worker_call("sync", destination=str(destination),
                destination_identity=identity, metadata=main._backup_metadata(rec), source=media.name)
            rec["backup"] = deepcopy(result["ref"])
            remote_media = destination / rec["backup"]["media"]
            # A surviving local copy can repair absent media via the usual
            # immutable path. A backup-only row retains its receipt for review.
            operation = {"action": "sync", "state": "running"}
            main.settings["backup_fast_mounted_checks"] = True
            remote_media.unlink()
            await main._backup_one(rec, str(destination), "sync", operation_job=operation)
            self.assertEqual(remote_media.read_bytes(), media.read_bytes())
            self.assertEqual(rec["backup"]["verification_method"], "size_and_metadata")
            self.assertNotIn("backup_error", rec)
            held = media.with_suffix(".held")
            saved = remote_media.with_suffix(".held")
            media.rename(held)
            remote_media.rename(saved)
            receipt = deepcopy(rec["backup"])
            with self.assertRaises(BackupOperationError) as missing:
                await main._backup_one(rec, str(destination), "sync", operation_job=operation)
            self.assertEqual(missing.exception.code, "media_missing")
            self.assertEqual(rec["backup"], receipt)
            self.assertFalse(remote_media.exists())
            saved.rename(remote_media)
            main.settings["backup_fast_mounted_checks"] = False
            prior_media = (remote_media.stat().st_ino, remote_media.read_bytes())
            (destination / rec["backup"]["metadata"]).unlink()
            old = deepcopy(rec["backup"])

            async def lose_once(op, **kwargs):
                response = await worker_call(op, **kwargs)
                if op == "sync_metadata":
                    raise BackupOperationError("synthetic reply loss", "reply_uncertain", op)
                return response

            operation = {"action": "sync", "state": "running"}
            with patch.object(main, "call_backup", side_effect=lose_once),                     patch.object(worker, "run", wraps=worker.run) as run:
                with self.assertRaisesRegex(BackupOperationError, "synthetic reply loss"):
                    await main._backup_one(rec, str(destination), "sync", operation_job=operation)
                self.assertEqual(rec["backup"], old)
                self.assertTrue(rec["backup_error"])
                self.assertTrue(rec["backup_checksum_required"])
                self.assertTrue((destination / old["metadata"]).exists())
                self.assertTrue(all(str(call.args[-1]).endswith(".json") for call in run.call_args_list
                                    if call.args[0] == "copyto"))
            with patch.object(worker, "run", wraps=worker.run) as run:
                await main._backup_one(rec, str(destination), "sync", operation_job=operation)
                self.assertFalse(any(call.args[0] == "copyto" for call in run.call_args_list))
            self.assertEqual(prior_media, (remote_media.stat().st_ino, remote_media.read_bytes()))
            self.assertNotIn("backup_error", rec)
            self.assertNotIn("backup_checksum_required", rec)
            self.assertFalse(media.exists())
            with self.assertRaises(BackupOperationError) as error:
                await worker_call("sync_metadata", ref=rec["backup"], metadata={"id": "foreign"})
            self.assertEqual(backup_failure_details(error.exception, "sync")["code"], "invalid_request")

            # A different existing object at the same hashed sidecar path is not safe to overwrite.
            sidecar = destination / rec["backup"]["metadata"]
            sidecar.write_bytes(b"conflicting bytes")
            before = deepcopy(rec["backup"])
            with self.assertRaises(BackupOperationError) as error:
                await main._backup_one(rec, str(destination), "sync", operation_job=operation)
            self.assertEqual(backup_failure_details(error.exception, "sync")["code"], "immutable_conflict")
            self.assertEqual(sidecar.read_bytes(), b"conflicting bytes")
            self.assertEqual(rec["backup"], before)
            self.assertIn("backup_error", rec)
