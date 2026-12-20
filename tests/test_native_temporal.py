"""Opt in to a disposable SDK test server only. No deployment or vendor calls."""
import asyncio
import contextlib
import io
from types import SimpleNamespace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from temporal_spike.native_policy import CONTROL, FAKE, OPERATOR, QUEUE, REVIEWER, WORKFLOW

ENABLED = os.environ.get("TEMPORAL_INTEGRATION") == "1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker, Replayer
    from temporal_spike.native_workflow import NativePilot
    from worker_adapter.native_bridge import Bridge
    from worker_adapter.native_temporal import NativeAdapter, parse, start, verify_run


@unittest.skipUnless(ENABLED, "requires isolated Temporal test server")
class NativeIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        opts = {}
        if directory := os.getenv("TEMPORAL_TEST_SERVER_DIR"):
            os.makedirs(directory, exist_ok=True)
            opts["download_dest_dir"] = directory
        self.env = await WorkflowEnvironment.start_time_skipping(**opts)
        self.addAsyncCleanup(self.env.shutdown)
        self.client = self.env.client
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.receipt = self.root/FAKE/"status.json"
        self.handle = await start(self.client, FAKE)
        await verify_run(self.handle, self.handle.first_execution_run_id)
        self.bridge = Bridge(self.root, self.handle.first_execution_run_id)
        self.scope = self.bridge.expected
        guard = patch("worker_adapter.codex_pilot.check_cli", side_effect=AssertionError("live"))
        guard.start()
        self.addCleanup(guard.stop)

    def control(self):
        return Worker(self.client, task_queue=CONTROL, workflows=[NativePilot],
                      max_cached_workflows=0)

    def worker(self):
        return Worker(self.client, task_queue=QUEUE,
                      activities=[NativeAdapter(self.bridge).invoke], max_concurrent_activities=1)

    async def wait(self, state):
        for _ in range(150):
            value = await self.handle.query(NativePilot.status)
            if value["state"] == state:
                return value
            self.assertNotIn(value["state"], ("denied", "hold", "rejected"), value)
            await asyncio.sleep(.05)
        self.fail("did not reach "+state)

    async def signal(self, decision, role=OPERATOR):
        await self.handle.signal(NativePilot.decide, dict(self.scope, role=role, decision=decision))

    async def finish(self, expected, count=1, timeout=15):
        result = await asyncio.wait_for(self.handle.result(), timeout)
        self.assertEqual(result["state"], expected, result)
        events = (await self.handle.fetch_history()).events
        scheduled = [e.activity_task_scheduled_event_attributes for e in events
                     if e.HasField("activity_task_scheduled_event_attributes")]
        self.assertEqual(len(scheduled), count)
        for event in scheduled:
            self.assertEqual(event.retry_policy.maximum_attempts, 1)
            self.assertEqual(event.task_queue.name, QUEUE)
        return result

    async def test_restart_during_review(self):
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            await self.signal("accept", REVIEWER)
            await self.signal("approve")
            before = await self.wait("awaiting_review")
            saved = self.receipt.read_bytes()
        self.bridge = Bridge(self.root, self.handle.first_execution_run_id)
        async with self.control(), self.worker():
            self.assertEqual(await self.wait("awaiting_review"), before)
            await self.signal("approve")
            await self.signal("accept", OPERATOR)
            await self.wait("awaiting_review")
            await self.signal("accept", REVIEWER)
            result = await self.finish("accepted")
            self.assertEqual(result["result"]["answer"], 42)
            self.assertEqual(self.receipt.read_bytes(), saved)
        await Replayer(workflows=[NativePilot]).replay_workflow(await self.handle.fetch_history())

    async def test_denied(self):
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            await self.signal("deny")
            await self.finish("denied", 0)
            self.assertFalse(self.receipt.exists())

    async def test_quota(self):
        self.bridge.scenario = "quota"
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            await self.signal("approve")
            result = await self.finish("hold")
            self.assertEqual(result["reason"], "possible_provider_quota")
            self.assertEqual(json.loads(self.receipt.read_text())["reason"], "possible_provider_quota")

    async def test_cancel_child(self):
        self.bridge.scenario = "hang"
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            await self.signal("approve")
            for _ in range(100):
                if self.receipt.exists() and json.loads(self.receipt.read_text())["state"]=="running":
                    break
                await asyncio.sleep(.05)
            else:
                self.fail("child did not launch")
            await self.handle.cancel()
            await self.finish("hold")
            receipt = json.loads(self.receipt.read_text())
            self.assertEqual(receipt["reason"], "cancelled")
            self.assertTrue(receipt["direct_child_reaped"])

    async def test_approval_timeout(self):
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            result = await self.finish("hold", 0)
            self.assertEqual(result["reason"], "approval_timeout")
            self.assertFalse(self.receipt.exists())

    async def test_review_timeout_preserves_result(self):
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            await self.signal("approve")
            before = await self.wait("awaiting_review")
            result = await self.finish("hold")
            self.assertEqual(result["reason"], "review_timeout")
            self.assertEqual(result["result"], before["result"])

    async def test_queue_timeout_no_redispatch(self):
        async with self.control():
            await self.wait("awaiting_approval")
            await self.signal("approve")
            # The test service may use real time for pending Activity tasks.
            await self.finish("hold", timeout=115)
            self.assertFalse(self.receipt.exists())


@unittest.skipUnless(ENABLED, "optional SDK")
class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_local_authorization_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse(["serve"])

    async def test_wrong_or_retried_delivery_never_reaches_bridge(self):
        run = "38fde222-0502-4afe-90c3-37728309cd37"
        with tempfile.TemporaryDirectory() as root:
            bridge = Bridge(root, run)
            delivery = dict(workflow_namespace="default", workflow_type=WORKFLOW,
                            workflow_id=FAKE, activity_id=FAKE, workflow_run_id=run,
                            task_queue=QUEUE, attempt=1)
            for change in (dict(attempt=2), dict(workflow_run_id="other"),
                           dict(task_queue="other"), dict(activity_id="other")):
                info = SimpleNamespace(**{**delivery, **change})
                with patch("worker_adapter.native_temporal.activity.info", return_value=info):
                    reply = await NativeAdapter(bridge).invoke(bridge.expected)
                    self.assertEqual(reply["reason"], "wrong_delivery")
            self.assertFalse(list(Path(root).iterdir()))
