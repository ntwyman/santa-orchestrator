"""Opt-in: Temporal dispatches actual synthetic subprocess, local receipts."""
import os
from pathlib import Path
import tempfile
import unittest
import uuid

ENABLED=os.environ.get("TEMPORAL_INTEGRATION")=="1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from temporal_spike.policy import Allocation,Approval,Review,CONTROL_QUEUE,WORK_QUEUE
    from temporal_spike.workflows import ResearchWorkflow
    from temporal_spike.demo import start_allocation,wait_for_state
    from worker_adapter.temporal_fixture import FixtureAdapter

@unittest.skipUnless(ENABLED,"opt-in Temporal subprocess fixture")
class WorkerTemporalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        options={}
        if os.environ.get("TEMPORAL_TEST_SERVER_DIR"):
            options["download_dest_dir"]=os.environ["TEMPORAL_TEST_SERVER_DIR"]
            os.makedirs(options["download_dest_dir"],exist_ok=True)
        self.env=await WorkflowEnvironment.start_time_skipping(**options)
        self.addAsyncCleanup(self.env.shutdown)
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
    async def run_case(self,scenario):
        a=Allocation("fixture-"+uuid.uuid4().hex,"Codex","Bauhaus",
            "demo:fixture","process integration",10,30,scenario=scenario)
        adapter=FixtureAdapter(self.root)
        async with Worker(self.env.client,task_queue=CONTROL_QUEUE,workflows=[ResearchWorkflow],max_cached_workflows=0):
            async with Worker(self.env.client,task_queue=WORK_QUEUE,activities=[adapter.research]):
                h=await start_allocation(self.env.client,a)
                await wait_for_state(h,{"awaiting_approval"})
                await h.signal(ResearchWorkflow.approve,Approval(a.allocation_id,"operator"))
                if scenario=="success":
                    await wait_for_state(h,{"awaiting_review"})
                    await h.signal(ResearchWorkflow.submit_review,Review(a.allocation_id,"Bauhaus","accept","fake:review"))
                result=await h.result()
                history=await h.fetch_history()
                self.assertEqual(sum(e.HasField("activity_task_scheduled_event_attributes") for e in history.events),1)
                self.assertEqual(len(list(self.root.iterdir())),1)
                return result
    async def test_success_receipt_and_review(self):
        r=await self.run_case("success")
        self.assertEqual(r["state"],"accepted")
        self.assertTrue(r["result"]["evidence"].startswith("synthetic-receipt:"))
    async def test_quota_has_no_retry(self):
        r=await self.run_case("quota")
        self.assertEqual(r["state"],"hold")
