"""Run a synthetic workflow against a local, explicitly started dev server."""
import argparse
import asyncio
import json
import uuid
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.worker import Worker
from .activities import simulated_research
from .policy import Allocation, Approval, Review, CONTROL_QUEUE, WORK_QUEUE, workflow_id
from .workflows import ResearchWorkflow

async def wait_for_state(handle, wanted, timeout=15):
    async def wait():
        while True:
            s = await handle.query(ResearchWorkflow.status)
            if s["state"] in wanted:
                return s
            if s["state"] in ("hold", "rejected", "expired", "accepted"):
                raise RuntimeError(f"Unexpected terminal state: {s}")
            await asyncio.sleep(0.05)
    return await asyncio.wait_for(wait(),timeout)

async def start_allocation(client, a):
    return await client.start_workflow(
        ResearchWorkflow.run, a, id=workflow_id(a.allocation_id),
        task_queue=CONTROL_QUEUE, id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
    )

async def run(scenario):
    # No remote endpoints or credentials accepted by this demonstration.
    client = await Client.connect("127.0.0.1:7233")
    a = Allocation("demo-"+uuid.uuid4().hex, "Codex", "Bauhaus",
                   "demo:fixture-v1","Simulated no-gain experiment",10,30,
                   scenario=scenario)
    async with Worker(client,task_queue=CONTROL_QUEUE,workflows=[ResearchWorkflow]):
        async with Worker(client,task_queue=WORK_QUEUE,activities=[simulated_research]):
            handle=await start_allocation(client,a)
            print("Workflow:",handle.id,flush=True)
            await wait_for_state(handle,{"awaiting_approval"})
            await handle.signal(ResearchWorkflow.approve,Approval(a.allocation_id,"operator"))
            if scenario=="success":
                await wait_for_state(handle,{"awaiting_review"})
                await handle.signal(ResearchWorkflow.submit_review,Review(a.allocation_id,a.reviewer,"accept","simulation:review-v1"))
            result=await asyncio.wait_for(handle.result(),timeout=45)
            print(json.dumps(result,indent=2))
            expected="accepted" if scenario=="success" else "hold"
            if result["state"]!=expected:
                raise RuntimeError(f"expected {expected}")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--scenario",choices=("success","quota","transient","over_budget","bad_evidence"),default="success")
    args=p.parse_args()
    asyncio.run(run(args.scenario))
if __name__=="__main__":main()
