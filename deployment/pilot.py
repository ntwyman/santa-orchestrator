"""Persistent synthetic-only Temporal worker and manually triggered smoke test."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import uuid

from temporalio.client import Client
from temporalio.worker import Worker
from temporal_spike.demo import start_allocation, wait_for_state
from temporal_spike.policy import Allocation, Approval, Review, CONTROL_QUEUE, WORK_QUEUE
from temporal_spike.workflows import ResearchWorkflow
from worker_adapter.temporal_fixture import FixtureAdapter

async def serve(client, root):
    adapter = FixtureAdapter(root)
    async with Worker(client, task_queue=CONTROL_QUEUE, workflows=[ResearchWorkflow], max_cached_workflows=0):
        async with Worker(client, task_queue=WORK_QUEUE, activities=[adapter.research],
                          max_concurrent_activities=1):
            print("Synthetic worker listening; no provider CLI execution enabled.", flush=True)
            await asyncio.Event().wait()

async def prepare(client):
    a = Allocation("pilot-" + uuid.uuid4().hex, "Codex", "Bauhaus",
                   "synthetic:deployment", "Deployment smoke test", 5, 30,
                   approval_wait_seconds=900, review_wait_seconds=900)
    h = await start_allocation(client, a)
    await wait_for_state(h, {"awaiting_approval"}, timeout=30)
    await h.signal(ResearchWorkflow.approve, Approval(a.allocation_id, "operator"))
    await wait_for_state(h, {"awaiting_review"}, timeout=45)
    print(h.id)
    return h.id

async def finish(client, workflow_id):
    if not workflow_id.startswith("santa-spike-v1-pilot-"):
        raise ValueError("not a pilot workflow ID")
    h = client.get_workflow_handle(workflow_id)
    s = await asyncio.wait_for(h.query(ResearchWorkflow.status), 30)
    if not s["simulated"] or s["allocation"]["input_ref"] != "synthetic:deployment":
        raise ValueError("not a synthetic deployment allocation")
    if s["state"] == "awaiting_review":
        await h.signal(ResearchWorkflow.submit_review,
                       Review(s["allocation"]["allocation_id"], "Bauhaus", "accept",
                              "synthetic:deployment-review"))
    result = await asyncio.wait_for(h.result(), 45)
    if result["state"] != "accepted":
        raise RuntimeError("pilot not accepted: " + result["state"])
    print(json.dumps(result, indent=2))
    return result

async def run(args):
    endpoint = os.environ.get("SANTA_TEMPORAL_ADDRESS", "temporal:7233")
    client = await asyncio.wait_for(Client.connect(endpoint), 30)
    if args.command == "serve":
        root = Path(os.environ.get("SANTA_STATE_DIR", "/state"))
        if not root.is_dir() or root.stat().st_mode & 0o077:
            raise RuntimeError("private receipt volume required")
        await serve(client, root)
    elif args.command == "prepare":
        await prepare(client)
    else:
        await finish(client, args.workflow_id)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    sub.add_parser("prepare")
    sub.add_parser("finish").add_argument("workflow_id")
    asyncio.run(run(parser.parse_args()))

if __name__ == "__main__":
    main()
