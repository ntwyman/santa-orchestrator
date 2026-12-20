import asyncio
import os
from pathlib import Path
import secrets
import tempfile
import unittest

from temporal_spike.task_contract import ANSWERS, CONTROL, QUEUE, task
from worker_adapter.task_fixture import Fixture

ENABLED = os.getenv("TEMPORAL_INTEGRATION") == "1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker, Replayer
    from temporal_spike.task_workflow import Synthetic
    from worker_adapter.task_activity import SyntheticActivity, start_attempt


@unittest.skipUnless(ENABLED, "isolated SDK only")
class SyntheticTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        opts = {}
        if directory := os.getenv("TEMPORAL_TEST_SERVER_DIR"):
            opts["download_dest_dir"] = directory
        env = await WorkflowEnvironment.start_time_skipping(**opts)
        self.addAsyncCleanup(env.shutdown)
        self.client = env.client
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def control(self):
        return Worker(self.client, task_queue=CONTROL, workflows=[Synthetic], max_cached_workflows=0)

    async def wait(self, state):
        for _ in range(100):
            status = await self.h.query(Synthetic.status)
            if status["state"] == state:
                return status
            await asyncio.sleep(0.03)
        self.fail(status)

    async def start(self, kind):
        spec = task(kind)
        self.h = await start_attempt(self.client, spec)
        await self.wait("awaiting_arm")
        self.fixture = Fixture(self.root, spec, self.h.first_execution_run_id, secrets.token_hex(16), self.h.id)
        self.scope = self.fixture.expected
        await self.signal("approve")
        await self.signal("arm")
        await self.signal("approve", arm_id="f"*32)
        await self.wait("awaiting_approval")

    async def signal(self, decision, role="operator", **changes):
        msg = dict(self.scope, decision=decision, role=role)
        await self.h.signal(Synthetic.decide, dict(msg, **changes))

    async def finish(self, state, count):
        result = await asyncio.wait_for(self.h.result(), 15)
        self.assertEqual(result["state"], state)
        history = await self.h.fetch_history()
        scheduled = [e.activity_task_scheduled_event_attributes for e in history.events
                     if e.HasField("activity_task_scheduled_event_attributes")]
        self.assertEqual(len(scheduled), count)
        for event in scheduled:
            self.assertEqual(event.retry_policy.maximum_attempts, 1)
            self.assertEqual(event.task_queue.name, QUEUE)
        await Replayer(workflows=[Synthetic]).replay_workflow(history)
        return result

    async def test_routes_restart_and_review(self):
        for kind in ("multiply", "count", "multiply"):
            answer = ANSWERS[kind]
            async with self.control():
                await self.start(kind)
                async with Worker(self.client, task_queue=QUEUE,
                                  activities=[SyntheticActivity(self.fixture).invoke]):
                    await self.signal("approve")
                    await self.signal("approve")
                    receipt = (await self.wait("awaiting_review"))["result"]
                    self.assertEqual(receipt["answer"], answer)
            async with self.control():
                await self.signal("accept", "reviewer", receipt_sha256="0"*64)
                await self.wait("awaiting_review")
                await self.signal("accept", "reviewer", receipt_sha256=receipt["receipt_sha256"])
                await self.finish("accepted", 1)

    async def test_hold_no_retry(self):
        async with self.control():
            await self.start("count")
            (self.root/self.scope["attempt"]).mkdir()
            async with Worker(self.client, task_queue=QUEUE, activities=[SyntheticActivity(self.fixture).invoke]):
                await self.signal("approve")
                self.assertEqual((await self.finish("hold", 1))["reason"], "already_reserved")

    async def test_no_dispatch(self):
        async with self.control():
            await self.start("multiply")
            await self.signal("deny")
            await self.finish("denied", 0)
            await self.start("count")
            self.assertEqual((await self.finish("hold", 0))["reason"], "approval_timeout")

    async def test_cancel(self):
        async with self.control():
            await self.start("count")
            await self.h.cancel()
            await self.finish("hold", 0)
