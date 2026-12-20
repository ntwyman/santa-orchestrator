"""Foreground, operator-started native transport for one pinned workflow run."""
import argparse
import asyncio
import fcntl
import json
import os
import threading

from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDReusePolicy
from temporalio.worker import Worker

from temporal_spike.native_policy import (
    ACTIVITY, CONTROL, LIVE, OPERATOR, QUEUE, REVIEWER, WORKFLOW, permit,
)
from temporal_spike.native_workflow import NativePilot
from .native_bridge import Bridge

ENDPOINT = "127.0.0.1:17233"


class NativeAdapter:
    def __init__(self, bridge):
        self.bridge = bridge

    @activity.defn(name=ACTIVITY)
    async def invoke(self, request: dict) -> dict:
        info = activity.info()
        expected = self.bridge.expected
        if (info.workflow_namespace != "default" or info.workflow_type != WORKFLOW
                or info.workflow_id != expected["attempt"] or info.activity_id != expected["attempt"]
                or info.workflow_run_id != expected["run_id"] or info.task_queue != QUEUE
                or info.attempt != 1):
            return {"state": "hold", "reason": "wrong_delivery"}
        stop = threading.Event()
        activity.heartbeat("checking_permit")
        task = asyncio.create_task(asyncio.to_thread(self.bridge.execute, request, stop.is_set))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.5)
                activity.heartbeat("waiting_for_receipt")
            return task.result()
        except Exception:
            # No adapter exception details or paths in Temporal failure payloads.
            return {"state": "hold", "reason": "adapter_failure"}
        finally:
            stop.set()
            if not task.done():
                await asyncio.shield(task)


async def start(client, attempt):
    return await client.start_workflow(
        NativePilot.run, id=attempt, task_queue=CONTROL,
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)


async def verify_run(handle, run_id):
    # Queue names in the SDK replayer differ. Verify placement outside workflow code.
    desc = await handle.describe()
    if (desc.run_id != run_id or desc.task_queue != CONTROL or desc.workflow_type != WORKFLOW
            or desc.status != WorkflowExecutionStatus.RUNNING):
        raise ValueError("expected the active pinned transport workflow")


async def main(args):
    client = await Client.connect(ENDPOINT, namespace="default")
    if args.action == "start":
        handle = await start(client, LIVE)
        print(handle.first_execution_run_id)
        return
    run_id = args.run_id
    scope = permit(LIVE, run_id)
    handle = client.get_workflow_handle(LIVE, run_id=run_id)
    if args.action == "serve":
        await verify_run(handle, run_id)
        os.umask(0o077)
        bridge = Bridge.authorized_mac(run_id)
        if bridge.root.is_symlink() or bridge.root.stat().st_uid != os.getuid() or bridge.root.stat().st_mode & 0o077:
            raise SystemExit("Private operator-owned state required")
        with (bridge.root/"worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            adapter = NativeAdapter(bridge)
            async with Worker(client, task_queue=CONTROL, workflows=[NativePilot]):
                async with Worker(client, task_queue=QUEUE, activities=[adapter.invoke],
                                  max_concurrent_activities=1):
                    print(json.dumps(await handle.result(follow_runs=False)))
    elif args.action == "status":
        print(json.dumps(await handle.query(NativePilot.status)))
    else:
        role = OPERATOR if args.action in ("approve", "deny") else REVIEWER
        await handle.signal(NativePilot.decide, dict(scope, role=role, decision=args.action))


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("start")
    for name in ("approve", "deny", "status", "accept", "reject"):
        commands.add_parser(name).add_argument("run_id")
    commands.add_parser("serve").add_argument("--authorize-one-live-run", dest="run_id",
                                              required=True, metavar="RUN_UUID")
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(main(parse()))
