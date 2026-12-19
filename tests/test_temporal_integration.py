"""Opt-in: TEMPORAL_INTEGRATION=1 python -m unittest tests.test_temporal_integration -v."""
import os
import unittest
import uuid
from dataclasses import replace
from datetime import timedelta

ENABLED = os.environ.get("TEMPORAL_INTEGRATION") == "1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker, Replayer
    from temporalio.exceptions import WorkflowAlreadyStartedError
    from temporal_spike.activities import simulated_research
    from temporal_spike.demo import start_allocation, wait_for_state
    from temporal_spike.workflows import ResearchWorkflow
    from temporal_spike.policy import Allocation, Approval, Review, CONTROL_QUEUE, WORK_QUEUE

@unittest.skipUnless(ENABLED, "opt-in Temporal server integration tests")
class TemporalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        options={}
        if os.environ.get("TEMPORAL_TEST_SERVER_DIR"):
            os.makedirs(os.environ["TEMPORAL_TEST_SERVER_DIR"],exist_ok=True)
            options["download_dest_dir"]=os.environ["TEMPORAL_TEST_SERVER_DIR"]
        self.env=await WorkflowEnvironment.start_time_skipping(**options)
        self.addAsyncCleanup(self.env.shutdown)
        self.client=self.env.client
        self.a=Allocation("test-"+uuid.uuid4().hex,"Codex","Bauhaus","demo:fixture",
                          "synthetic",10,5,approval_wait_seconds=20,review_wait_seconds=20)

    def control(self):
        return Worker(self.client,task_queue=CONTROL_QUEUE,workflows=[ResearchWorkflow],max_cached_workflows=0)
    def worker(self):
        return Worker(self.client,task_queue=WORK_QUEUE,activities=[simulated_research])
    async def start(self,a=None):
        h=await start_allocation(self.client,a or self.a)
        await wait_for_state(h,{"awaiting_approval"})
        return h
    async def approve(self,h):
        await h.signal(ResearchWorkflow.approve,Approval(self.a.allocation_id,"operator"))
    async def scheduled(self,h):
        history=await h.fetch_history()
        return [e.activity_task_scheduled_event_attributes for e in history.events
                if e.HasField("activity_task_scheduled_event_attributes")]
    async def test_restart_and_independent_review(self):
        async with self.control(), self.worker():
            h=await self.start()
            await h.signal(ResearchWorkflow.approve,Approval(self.a.allocation_id,"invalid"))
            s=await h.query(ResearchWorkflow.status)
            self.assertEqual(s["state"],"awaiting_approval")
            self.assertEqual(s["reserved_cpu_seconds"],0)
            await self.approve(h)
            await self.approve(h)
            s=await wait_for_state(h,{"awaiting_review"})
            self.assertEqual(s["reserved_cpu_seconds"],10)
        # Stop both workers, then re-create the control worker. Result already durable.
        async with self.control():
            s=await h.query(ResearchWorkflow.status)
            self.assertEqual(s["state"],"awaiting_review")
            await h.signal(ResearchWorkflow.submit_review, Review(self.a.allocation_id,"Codex","accept","demo:self"))
            s=await h.query(ResearchWorkflow.status)
            self.assertEqual(s["state"],"awaiting_review")
            await h.signal(ResearchWorkflow.submit_review, Review(self.a.allocation_id,"Bauhaus","accept","demo:review"))
            result=await h.result()
            self.assertEqual(result["state"],"accepted")
            self.assertEqual(result["ignored_messages"],3)
            self.assertEqual(len(await self.scheduled(h)),1)
            with self.assertRaises(WorkflowAlreadyStartedError):
                await start_allocation(self.client,self.a)
        await Replayer(workflows=[ResearchWorkflow]).replay_workflow(await h.fetch_history())

    async def test_no_approval_expires_without_activity(self):
        async with self.control():
            h=await self.start()
            r=await h.result()
            self.assertEqual(r["state"],"expired")
            self.assertEqual(r["reserved_cpu_seconds"],0)
            self.assertEqual(len(await self.scheduled(h)),0)

    async def test_transient_failure_no_retry(self):
        self.a=replace(self.a,scenario="transient")
        async with self.control(), self.worker():
            h=await self.start()
            await self.approve(h)
            r=await h.result()
            self.assertEqual(r["state"],"hold")
            events=await self.scheduled(h)
            self.assertEqual(len(events),1)
            self.assertEqual(events[0].retry_policy.maximum_attempts,1)
            history=await h.fetch_history()
            attempts=[e.activity_task_started_event_attributes.attempt for e in history.events
                if e.HasField("activity_task_started_event_attributes")]
            self.assertEqual(attempts,[1])

    async def test_quota_hold(self):
        self.a=replace(self.a,scenario="quota")
        async with self.control(), self.worker():
            h=await self.start()
            await self.approve(h)
            self.assertEqual((await h.result())["state"],"hold")

    async def test_overbudget_and_bad_evidence(self):
        async with self.control(), self.worker():
            for scenario in ("over_budget","bad_evidence"):
                self.a=replace(self.a,allocation_id="test-"+uuid.uuid4().hex,scenario=scenario)
                h=await self.start()
                await self.approve(h)
                self.assertEqual((await h.result())["state"],"hold")

    async def test_missing_worker_deadline(self):
        # Deliberately no polling activity worker.
        async with self.control():
            h=await self.start()
            await self.approve(h)
            r=await h.result()
            self.assertEqual(r["state"],"hold")
            self.assertEqual(len(await self.scheduled(h)),1)

    async def test_review_timeout_keeps_result(self):
        async with self.control(), self.worker():
            h=await self.start()
            await self.approve(h)
            await wait_for_state(h,{"awaiting_review"})
            r=await h.result()
            self.assertEqual(r["state"],"hold")
            self.assertTrue(r["result"]["evidence"])
            self.assertEqual(len(await self.scheduled(h)),1)
