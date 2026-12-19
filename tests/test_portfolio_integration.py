"""Opt-in Temporal portfolio workflow tests using actual test server."""
import asyncio
import os
import unittest
import uuid

ENABLED=os.environ.get("TEMPORAL_INTEGRATION")=="1"
if ENABLED:
    from dataclasses import replace
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker,Replayer
    from temporalio.common import WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError
    from temporal_spike.portfolio_policy import Portfolio,PlannedTask,portfolio_id
    from temporal_spike.portfolio_workflow import PortfolioWorkflow
    from temporal_spike.policy import Approval,Review,CONTROL_QUEUE,WORK_QUEUE
    from temporal_spike.activities import simulated_research
    from tests.test_portfolio_policy import alloc

@unittest.skipUnless(ENABLED,"opt-in Temporal portfolio test server")
class PortfolioTemporalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        opts={}
        if os.environ.get("TEMPORAL_TEST_SERVER_DIR"):
            opts["download_dest_dir"]=os.environ["TEMPORAL_TEST_SERVER_DIR"]
            os.makedirs(opts["download_dest_dir"],exist_ok=True)
        self.env=await WorkflowEnvironment.start_time_skipping(**opts)
        self.addAsyncCleanup(self.env.shutdown)
        self.c=self.env.client
    def control(self):
        return Worker(self.c,task_queue=CONTROL_QUEUE,workflows=[PortfolioWorkflow],max_cached_workflows=0)
    def worker(self):
        return Worker(self.c,task_queue=WORK_QUEUE,activities=[simulated_research])
    def plan(self,tasks,cpu=30,attempts=3,parallel=2):
        return Portfolio("test-"+uuid.uuid4().hex,tasks,cpu,attempts,parallel,90)
    async def wait(self,h,predicate):
        async def query():
            while True:
                s=await h.query(PortfolioWorkflow.status)
                if predicate(s): return s
                if s["state"] in ("completed","completed_with_holds","rejected","expired"):
                    self.fail(f"unexpected terminal state {s}")
                await asyncio.sleep(.02)
        return await asyncio.wait_for(query(),timeout=10)
    async def start(self,p):
        h=await self.c.start_workflow(PortfolioWorkflow.run,p,id=portfolio_id(p.portfolio_id),
                       task_queue=CONTROL_QUEUE,id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        await self.wait(h,lambda s:s["state"]=="awaiting_approval")
        return h
    async def approve(self,h,p): await h.signal(PortfolioWorkflow.approve,Approval(p.portfolio_id,"operator"))
    async def review(self,h,k,reviewer="Bauhaus",decision="accept"):
        await h.signal(PortfolioWorkflow.submit_review,Review(k,reviewer,decision,"simulation:review"))
    async def scheduled(self,h):
        history=await h.fetch_history()
        return [e.activity_task_scheduled_event_attributes for e in history.events if e.HasField("activity_task_scheduled_event_attributes")]

    async def test_parallel_dependency_restart_and_replay(self):
        p=self.plan([PlannedTask(alloc("a")),PlannedTask(alloc("b","Braveheart")),
                    PlannedTask(alloc("c"),["a","b"])])
        async with self.control():
            h=await self.start(p)
            await self.approve(h,p)
            await self.approve(h,p)
            s=await self.wait(h,lambda s:s["attempts"]==2)
            self.assertEqual(s["peak_running"],2)
            self.assertEqual(s["tasks"]["c"]["state"],"queued")
            self.assertEqual(s["reserved_cpu_seconds"],20)
        # Restart the controller before the activity worker begins polling.
        async with self.control(),self.worker():
            await self.wait(h,lambda s:all(s["tasks"][k]["state"]=="awaiting_review" for k in ("a","b")))
            await self.review(h,"a","Codex") # self-review rejected
            await self.review(h,"a")
            s=await self.wait(h,lambda s:s["tasks"]["a"]["state"]=="accepted")
            self.assertEqual(s["tasks"]["c"]["state"],"queued")
            await self.review(h,"b")
            await self.wait(h,lambda s:s["tasks"]["c"]["state"]=="awaiting_review")
            await self.review(h,"c")
            result=await h.result()
            self.assertEqual(result["state"],"completed")
            self.assertEqual(result["attempts"],3)
            self.assertEqual(result["reserved_cpu_seconds"],30)
            self.assertEqual(result["ignored_messages"],2)
            self.assertEqual(len(await self.scheduled(h)),3)
            with self.assertRaises(WorkflowAlreadyStartedError):
                await self.c.start_workflow(PortfolioWorkflow.run,p,id=portfolio_id(p.portfolio_id),
                    task_queue=CONTROL_QUEUE,id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        await Replayer(workflows=[PortfolioWorkflow]).replay_workflow(await h.fetch_history())

    async def test_aggregate_cpu_limit(self):
        p=self.plan([PlannedTask(alloc("a")),PlannedTask(alloc("b","Braveheart"))],cpu=10,attempts=2)
        async with self.control(),self.worker():
            h=await self.start(p);await self.approve(h,p)
            await self.wait(h,lambda s:s["tasks"]["a"]["state"]=="awaiting_review")
            await self.review(h,"a")
            r=await h.result()
            self.assertEqual(r["tasks"]["b"]["state"],"blocked")
            self.assertEqual(r["reserved_cpu_seconds"],10)
            self.assertEqual(len(await self.scheduled(h)),1)

    async def test_aggregate_attempt_limit(self):
        p=self.plan([PlannedTask(alloc("a")),PlannedTask(alloc("b","Braveheart"))],cpu=30,attempts=1)
        async with self.control(),self.worker():
            h=await self.start(p);await self.approve(h,p)
            await self.wait(h,lambda s:s["tasks"]["a"]["state"]=="awaiting_review")
            await self.review(h,"a")
            r=await h.result()
            self.assertEqual(r["attempts"],1)
            self.assertEqual(r["tasks"]["b"]["state"],"blocked")

    async def test_failure_quarantines_and_unrelated_work_continues(self):
        p=self.plan([PlannedTask(alloc("a",scenario="transient")),
                    PlannedTask(alloc("b")),PlannedTask(alloc("c","Braveheart")),
                    PlannedTask(alloc("d","Bauhaus","Braveheart"),["a"])],cpu=40,attempts=4)
        async with self.control(),self.worker():
            h=await self.start(p);await self.approve(h,p)
            await self.wait(h,lambda s:s["tasks"]["c"]["state"]=="awaiting_review")
            await self.review(h,"c")
            r=await h.result()
            self.assertEqual(r["tasks"]["a"]["state"],"hold")
            self.assertEqual(r["tasks"]["b"]["state"],"blocked")
            self.assertEqual(r["tasks"]["d"]["state"],"blocked")
            self.assertEqual(r["tasks"]["c"]["state"],"accepted")
            self.assertEqual(r["quarantined_workers"],["Codex"])
            self.assertEqual(r["attempts"],2)
            self.assertEqual(len(await self.scheduled(h)),2)

    async def test_no_approval(self):
        p=self.plan([PlannedTask(alloc("a"))])
        async with self.control():
            h=await self.start(p)
            r=await h.result()
            self.assertEqual(r["state"],"expired")
            self.assertEqual(r["attempts"],0)
            self.assertEqual(len(await self.scheduled(h)),0)

    async def test_review_rejection_blocks_dependants(self):
        p=self.plan([PlannedTask(alloc("a")),PlannedTask(alloc("b","Braveheart"),["a"])])
        async with self.control(),self.worker():
            h=await self.start(p);await self.approve(h,p)
            await self.wait(h,lambda s:s["tasks"]["a"]["state"]=="awaiting_review")
            await self.review(h,"a",decision="reject")
            r=await h.result()
            self.assertEqual(r["tasks"]["a"]["state"],"rejected")
            self.assertEqual(r["tasks"]["b"]["state"],"blocked")

    async def test_insufficient_wall_budget(self):
        p=replace(self.plan([PlannedTask(alloc("a"))]),wall_seconds=5)
        async with self.control():
            h=await self.start(p);await self.approve(h,p)
            r=await h.result()
            self.assertEqual(r["tasks"]["a"]["state"],"blocked")
            self.assertEqual(r["attempts"],0)

    async def test_role_exclusivity_and_parallel_limit(self):
        p=self.plan([PlannedTask(alloc("a")),PlannedTask(alloc("b")),
                    PlannedTask(alloc("c","Braveheart"))],parallel=2)
        async with self.control():
            h=await self.start(p);await self.approve(h,p)
            s=await self.wait(h,lambda s:s["attempts"]==2)
            self.assertEqual(s["tasks"]["a"]["state"],"running")
            self.assertEqual(s["tasks"]["b"]["state"],"queued")
            self.assertEqual(s["tasks"]["c"]["state"],"running")
        async with self.control(),self.worker():
            await self.wait(h,lambda s:s["tasks"]["b"]["state"]=="awaiting_review")
            for k in ("a","b","c"):
                await self.wait(h,lambda s:s["tasks"][k]["state"]=="awaiting_review")
                await self.review(h,k)
            r=await h.result()
            self.assertEqual(r["state"],"completed")
            self.assertEqual(r["peak_running"],2)

    async def test_review_expiry_preserves_evidence(self):
        p=self.plan([PlannedTask(alloc("a"))])
        async with self.control(),self.worker():
            h=await self.start(p);await self.approve(h,p)
            await self.wait(h,lambda s:s["tasks"]["a"]["state"]=="awaiting_review")
            r=await h.result()
            self.assertEqual(r["tasks"]["a"]["state"],"hold")
            self.assertTrue(r["tasks"]["a"]["result"]["evidence"])
            self.assertEqual(r["attempts"],1)
