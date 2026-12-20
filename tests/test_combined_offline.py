"""Opt-in ORCH-004/005 disposable test overlay. No host or service entry point."""
import asyncio
from functools import partial
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from temporal_spike import task_contract as v3

ENABLED = os.getenv("ORCH_COMBINED") == "1" and os.getenv("TEMPORAL_INTEGRATION") == "1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
    from temporal_spike import task_workflow as wf
    from worker_adapter import claude_local as adapter
    from worker_adapter.task_activity import SyntheticActivity, start_attempt


@unittest.skipUnless(ENABLED, "requires disposable combined PR checkout")
class Combined(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertEqual(set(v3.REGISTRY), {v3.LOCAL})
        self.registry = adapter.claude_registry()
        # Keep both bindings test-local. Use the in-process runner so replay
        # sees these same overrides without edits to workflow or adapter.
        self.enterContext(patch.object(wf, "permit", partial(
            v3.permit, worker=adapter.WORKER, registry=self.registry)))
        self.enterContext(patch.object(wf, "validate", partial(v3.validate, registry=self.registry)))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = await WorkflowEnvironment.start_time_skipping(
            download_dest_dir=os.environ["TEMPORAL_TEST_SERVER_DIR"])
        self.addAsyncCleanup(env.shutdown)
        self.client = env.client
        await self.enterAsyncContext(Worker(
            self.client, task_queue=v3.CONTROL, workflows=[wf.Synthetic],
            workflow_runner=UnsandboxedWorkflowRunner(), max_cached_workflows=0))

    async def wait(self, state):
        for _ in range(150):
            status = await self.handle.query(wf.Synthetic.status)
            if status["state"] == state:
                return status
            await asyncio.sleep(.03)
        self.fail(status)

    async def run_case(self, scenario, expected, cancel=False):
        self.handle = h = await start_attempt(self.client, v3.task("multiply"))
        await self.wait("awaiting_arm")
        log = self.root/(h.id + ".log")
        fixture = adapter.ClaudeLocalAdapter(
            self.root, h.first_execution_run_id, secrets.token_hex(16), h.id, scenario,
            fake_log=log, fixture_wall=10 if cancel else 2)
        scope = fixture.expected
        arm = dict(scope, role="operator", decision="arm")
        for change in (dict(worker=v3.LOCAL), dict(worker_spec_sha256="0"*64), dict(simulated=False)):
            await h.signal(wf.Synthetic.decide, dict(arm, **change))
            self.assertEqual(fixture.execute(dict(scope, **change))["reason"], "permit_mismatch")
        await self.wait("awaiting_arm")
        self.assertFalse(log.exists())
        await h.signal(wf.Synthetic.decide, arm)
        await self.wait("awaiting_approval")
        async with Worker(self.client, task_queue=v3.QUEUE,
                          activities=[SyntheticActivity(fixture).invoke]):
            await h.signal(wf.Synthetic.decide, dict(arm, decision="approve"))
            if cancel:
                for _ in range(150):
                    if log.exists() and "run" in log.read_text().splitlines():
                        break
                    await asyncio.sleep(.03)
                else:
                    self.fail("child never started")
                await h.cancel()
            if expected == "accepted":
                receipt = (await self.wait("awaiting_review"))["result"]
                adapter.verify_local(self.root, receipt)
                await h.signal(wf.Synthetic.decide, dict(
                    scope, role="reviewer", decision="accept", receipt_sha256=receipt["receipt_sha256"]))
            final = await asyncio.wait_for(h.result(), 20)
        self.assertEqual(final["state"], expected)
        wire = adapter.read_wire(self.root, h.id)
        self.assertLessEqual(len(wire), 8192)
        value = v3.decode_receipt(wire)
        self.assertEqual(v3.receipt_bytes(value), wire)
        self.assertIs(v3.validate(value, scope, self.registry), value)
        adapter.verify_local(self.root, value)
        if cancel:
            self.assertEqual(value["reason"], "cancelled")
            self.assertTrue(value["execution"]["direct_child_reaped"])
        else:
            self.assertEqual(final["result"], value)
        if scenario == "quota":
            self.assertEqual(value["provider_reason"], "possible_provider_quota")
        if scenario == "hang" and not cancel:
            self.assertEqual(value["reason"], "wall_timeout")
        forged = dict(value, receipt_sha256="0"*64)
        self.assertEqual(v3.validate(forged, scope, self.registry)["reason"], "invalid_receipt")
        duplicate = fixture.execute(scope)
        self.assertEqual(duplicate["reason"], "already_reserved")
        self.assertEqual(v3.decode_receipt(v3.receipt_bytes(duplicate)), duplicate)
        self.assertEqual(log.read_text().splitlines().count("run"), 1)
        history = await h.fetch_history()
        scheduled = [e.activity_task_scheduled_event_attributes for e in history.events
                     if e.HasField("activity_task_scheduled_event_attributes")]
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0].retry_policy.maximum_attempts, 1)
        await Replayer(workflows=[wf.Synthetic], workflow_runner=UnsandboxedWorkflowRunner()
                       ).replay_workflow(history)
        self.assertEqual(set(v3.REGISTRY), {v3.LOCAL})
        return h.id

    async def test_repeat(self):
        first = await self.run_case("success", "accepted")
        self.assertNotEqual(first, await self.run_case("success", "accepted"))

    async def test_quota(self):
        await self.run_case("quota", "hold")

    async def test_timeout(self):
        await self.run_case("hang", "hold")

    async def test_cancel_active(self):
        await self.run_case("hang", "hold", cancel=True)
