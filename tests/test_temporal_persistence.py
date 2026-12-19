"""Opt-in full local Temporal dev-server restart with a persistent SQLite store."""
import os
import tempfile
import unittest
import uuid
from pathlib import Path

ENABLED = os.environ.get("TEMPORAL_PERSISTENCE") == "1"
if ENABLED:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from temporal_spike.activities import simulated_research
    from temporal_spike.demo import start_allocation, wait_for_state
    from temporal_spike.workflows import ResearchWorkflow
    from temporal_spike.policy import Allocation, Approval, Review, CONTROL_QUEUE, WORK_QUEUE, workflow_id

@unittest.skipUnless(ENABLED,"opt-in full Temporal development server test")
class PersistentServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_server_and_workers_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)/"temporal.db"
            options={"dev_server_database_filename":str(p)}
            if os.environ.get("TEMPORAL_TEST_SERVER_DIR"):
                options["download_dest_dir"]=os.environ["TEMPORAL_TEST_SERVER_DIR"]
                os.makedirs(options["download_dest_dir"],exist_ok=True)
            a=Allocation("persist-"+uuid.uuid4().hex,"Codex","Bauhaus","demo:fixture",
                         "persisted synthetic result",10,30,review_wait_seconds=120)
            async with await WorkflowEnvironment.start_local(**options) as env:
                async with Worker(env.client,task_queue=CONTROL_QUEUE,workflows=[ResearchWorkflow],max_cached_workflows=0):
                    async with Worker(env.client,task_queue=WORK_QUEUE,activities=[simulated_research]):
                        h=await start_allocation(env.client,a)
                        await wait_for_state(h,{"awaiting_approval"})
                        await h.signal(ResearchWorkflow.approve,Approval(a.allocation_id,"operator"))
                        before=await wait_for_state(h,{"awaiting_review"})
                        self.assertEqual(before["reserved_cpu_seconds"],10)
            # Restart the actual local dev server on the same database and a fresh worker.
            self.assertTrue(p.exists())
            async with await WorkflowEnvironment.start_local(**options) as env:
                async with Worker(env.client,task_queue=CONTROL_QUEUE,workflows=[ResearchWorkflow],max_cached_workflows=0):
                    h=env.client.get_workflow_handle(workflow_id(a.allocation_id))
                    after=await wait_for_state(h,{"awaiting_review"})
                    self.assertEqual(after["result"],before["result"])
                    await h.signal(ResearchWorkflow.submit_review,Review(a.allocation_id,"Bauhaus","accept","simulation:review"))
                    r=await h.result()
                    self.assertEqual(r["state"],"accepted")
                    history=await h.fetch_history()
                    self.assertEqual(sum(e.HasField("activity_task_scheduled_event_attributes") for e in history.events),1)
