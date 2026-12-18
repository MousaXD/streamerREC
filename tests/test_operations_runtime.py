import asyncio
import json
import unittest
from unittest.mock import patch

from operations_runtime import OperationsRuntime


class RuntimeMetricsTests(unittest.TestCase):
    def test_state_write_failure_is_observed_without_changing_semantics(self):
        now = [10.]
        runtime = OperationsRuntime(clock=lambda: now[0])

        @runtime.track_write
        def save(committed):
            now[0] += .05
            return committed

        self.assertTrue(save(True))
        self.assertFalse(save(False))
        out = runtime.summary()
        self.assertEqual(out["last_state_save"], "failed")
        self.assertEqual(out["state_save_ms"], {"samples": 2, "p50": 50., "p95": None, "p99": None})

    def test_bounded_retention_and_quantiles(self):
        runtime = OperationsRuntime()
        runtime.lag_ms.extend(range(300))
        self.assertEqual(runtime.summary()["event_loop_lag_ms"],
                         {"samples": 256, "p50": 171., "p95": 287., "p99": 297.})


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_crash_loop_budget_and_redaction(self):
        runtime = OperationsRuntime()
        delays = []

        async def no_wait(delay):
            delays.append(delay)

        async def failing_service():
            raise ValueError("file:/private/secret/key")

        with patch("operations_runtime.asyncio.sleep", no_wait), self.assertLogs("streamrec.operations") as logs:
            await runtime.launch("fixture", failing_service)
        self.assertEqual(delays, [2, 4, 8, 16, 32])
        health = runtime.summary()["loops"]["fixture"]
        self.assertEqual((health["state"], health["restarts"], health["failures"]), ("crash_loop", 5, 6))
        self.assertNotIn("private", json.dumps([health, logs.output]))

    async def test_cancellation_does_not_restart_and_admission_is_exclusive(self):
        runtime = OperationsRuntime()
        entered = asyncio.Event()

        async def service():
            runtime.pulse("fixture")
            entered.set()
            await asyncio.Future()

        task = runtime.launch("fixture", service)
        await entered.wait()
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            runtime.launch("fixture", service)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        state = runtime.summary()["loops"]["fixture"]
        self.assertEqual((state["state"], state["restarts"]), ("stopped", 0))
        self.assertIsNotNone(state["progress_age_seconds"])
