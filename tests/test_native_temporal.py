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

from temporal_spike.native_policy import CONTROL, FAKE, LIVE, OPERATOR, QUEUE, REVIEWER, WORKFLOW, permit

ENABLED = os.environ.get("TEMPORAL_INTEGRATION") == "1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker, Replayer
    from temporal_spike.native_workflow import NativePilot
    from worker_adapter.native_bridge import Bridge
    from worker_adapter.native_temporal import (
        NativeAdapter, arm, parse, require_unused, review_only, start, verified_review, verify_run,
    )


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
        await verify_run(self.handle, self.handle.first_execution_run_id, FAKE)
        self.bridge = Bridge(self.root, self.handle.first_execution_run_id)
        self.base = permit(FAKE, self.handle.first_execution_run_id)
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
        if state == "awaiting_approval":
            self.bridge.expected = self.scope = await arm(self.handle, self.base)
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

    async def test_queued_approval(self):
        await self.signal("approve")
        async with self.control():
            with self.assertRaisesRegex(ValueError, "Prior signal"):
                await arm(self.handle, self.base)
            await self.wait("awaiting_arm")
            await self.handle.cancel()
            await self.finish("hold", 0)

    async def test_racing_approval(self):
        async with self.control():
            original = self.handle.fetch_history

            async def race():
                history = await original()
                await self.signal("approve")
                return history

            with patch.object(self.handle, "fetch_history", race):
                await self.wait("awaiting_approval")
            await self.handle.signal(NativePilot.decide, dict(
                self.scope, arm_id="0"*32, decision="approve", role=OPERATOR))
            self.assertEqual((await self.handle.query(NativePilot.status))["state"], "awaiting_approval")
            await self.signal("deny")
            await self.finish("denied", 0)

    async def test_restart_during_review(self):
        async with self.control(), self.worker():
            await self.wait("awaiting_approval")
            await self.signal("accept", REVIEWER)
            await self.signal("approve")
            before = await self.wait("awaiting_review")
            saved = self.receipt.read_bytes()
        with (patch("subprocess.Popen", side_effect=AssertionError("unexpected spawn")) as spawn,
              patch.object(Bridge, "authorized_mac", side_effect=AssertionError("armed")) as armed,
              patch("worker_adapter.native_temporal.Worker", wraps=Worker) as registered):
            self.receipt.write_bytes(saved+b" ")
            with self.assertRaises(ValueError):
                async with review_only(self.client, self.handle, self.root, self.scope):
                    self.fail("tampered receipt allowed")
            registered.assert_not_called()
            self.receipt.write_bytes(saved)
            async with review_only(self.client, self.handle, self.root, self.scope) as receipt:
                self.assertEqual(receipt, before["result"])
                registered.assert_called_once_with(self.client, task_queue=CONTROL,
                                                   workflows=[NativePilot])
                self.assertEqual(await self.wait("awaiting_review"), before)
                await self.signal("approve")
                await self.signal("accept", OPERATOR)
                message = dict(self.scope, role=REVIEWER, decision="accept")
                await self.handle.signal(NativePilot.decide, dict(message, receipt_sha256="0"*64))
                await self.wait("awaiting_review")
                verified = await verified_review(self.handle, self.root, self.scope)
                message["receipt_sha256"] = verified["receipt_sha256"]
                await self.handle.signal(NativePilot.decide, message)
                result = await self.finish("accepted")
                self.assertEqual(result["result"]["answer"], 42)
                self.assertEqual(self.receipt.read_bytes(), saved)
            armed.assert_not_called()
            spawn.assert_not_called()
        await Replayer(workflows=[NativePilot]).replay_workflow(await self.handle.fetch_history())

    async def test_recovery_without_completed_activity_is_refused(self):
        async with self.control():
            await self.wait("awaiting_approval")
        with patch("worker_adapter.native_temporal.Worker") as registered:
            with self.assertRaises(ValueError):
                async with review_only(self.client, self.handle, self.root, self.scope):
                    self.fail("no completed activity")
            registered.assert_not_called()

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
    def test_live_serve_refuses_existing_marker(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            require_unused(root)
            (root/LIVE).mkdir()
            with self.assertRaises(ValueError):
                require_unused(root)
            status = root/LIVE/"status.json"
            status.write_text("existing")
            with self.assertRaises(ValueError):
                require_unused(root)
            self.assertEqual(status.read_text(), "existing")

    def test_local_authorization_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse(["serve"])

    async def test_serve_refuses_before_live_authorization(self):
        from worker_adapter.native_temporal import main
        from unittest.mock import AsyncMock
        run = "38fde222-0502-4afe-90c3-37728309cd37"
        with (tempfile.TemporaryDirectory() as root,
              patch("worker_adapter.native_temporal.Path.home", return_value=Path(root)),
              patch("worker_adapter.native_temporal.Client.connect", new_callable=AsyncMock) as connect,
              patch("worker_adapter.native_temporal.verify_run", new_callable=AsyncMock),
              patch.object(Bridge, "authorized_mac", side_effect=AssertionError("armed")) as armed):
            connect.return_value = SimpleNamespace(get_workflow_handle=lambda *a, **k: None)
            (Path(root)/".santa-orchestrator-native-v2"/LIVE).mkdir(parents=True, mode=0o700)
            (Path(root)/".santa-orchestrator-native-v2").chmod(0o700)
            old = os.umask(0o077)
            try:
                with self.assertRaisesRegex(ValueError, "Existing v2 marker"):
                    await main(parse(["serve", "--authorize-one-live-run", run]))
            finally:
                os.umask(old)
            armed.assert_not_called()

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
