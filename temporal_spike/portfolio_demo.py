"""Run a synthetic multi-agent portfolio against an explicit local dev server."""
import argparse
import asyncio
import json
import uuid
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.worker import Worker
from .activities import simulated_research
from .policy import Allocation, Approval, Review, CONTROL_QUEUE, WORK_QUEUE
from .portfolio_policy import Portfolio, PlannedTask, portfolio_id
from .portfolio_workflow import PortfolioWorkflow

async def run(failure=False):
    c=await Client.connect("127.0.0.1:7233")
    def task(k,worker,reviewer,scenario="success",deps=()):
        return PlannedTask(Allocation(k,worker,reviewer,"demo:fixture-v1","Simulated experiment",
                                      10,20,review_wait_seconds=60,scenario=scenario),list(deps))
    p=Portfolio("demo-"+uuid.uuid4().hex,[
        task("solver","Codex","Bauhaus","transient" if failure else "success"),
        task("math","Braveheart","Bauhaus"),
        task("followup","Codex","Braveheart",deps=("solver","math")),
    ],30,3,2,90)
    async with Worker(c,task_queue=CONTROL_QUEUE,workflows=[PortfolioWorkflow]):
        async with Worker(c,task_queue=WORK_QUEUE,activities=[simulated_research]):
            h=await c.start_workflow(PortfolioWorkflow.run,p,id=portfolio_id(p.portfolio_id),
                       task_queue=CONTROL_QUEUE,id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
            print("Workflow:",h.id,flush=True)
            async def drive():
                approved=False; reviewed=set()
                by_id={t.allocation.allocation_id:t.allocation for t in p.tasks}
                while True:
                    s=await h.query(PortfolioWorkflow.status)
                    if s["state"]=="awaiting_approval" and not approved:
                        await h.signal(PortfolioWorkflow.approve,Approval(p.portfolio_id,"operator"))
                        approved=True
                    for k,row in s["tasks"].items():
                        if row["state"]=="awaiting_review" and k not in reviewed:
                            await h.signal(PortfolioWorkflow.submit_review,
                                           Review(k,by_id[k].reviewer,"accept","simulation:review"))
                            reviewed.add(k)
                    if s["state"] in ("completed","completed_with_holds","rejected","expired"):
                        return await h.result()
                    await asyncio.sleep(.05)
            result=await asyncio.wait_for(drive(),timeout=100)
            print(json.dumps(result,indent=2))
            assert result["state"]==("completed_with_holds" if failure else "completed")
            assert result["attempts"]==(2 if failure else 3)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--failure",action="store_true",help="simulate a failed solver worker")
    asyncio.run(run(p.parse_args().failure))
if __name__=="__main__":main()
