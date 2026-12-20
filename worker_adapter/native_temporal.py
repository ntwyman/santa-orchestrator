"""Foreground, operator-started native transport for one pinned workflow run."""
import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
import fcntl
import json
import os
from pathlib import Path
import threading
import secrets

from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDReusePolicy
from temporalio.worker import Worker

from temporal_spike.native_policy import (
    ACTIVITY, CONTROL, LIVE, OPERATOR, QUEUE, REVIEWER, WORKFLOW, armed, hold_receipt, matches, permit,
)
from temporal_spike.native_workflow import NativePilot
from .native_bridge import Bridge, require_private, verify_local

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
            return hold_receipt(expected, "wrong_delivery")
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
            return hold_receipt(expected, "adapter_failure")
        finally:
            stop.set()
            if not task.done():
                await asyncio.shield(task)


async def start(client, attempt):
    return await client.start_workflow(
        NativePilot.run, id=attempt, task_queue=CONTROL,
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)


async def verify_run(handle, run_id, attempt=LIVE):
    # Queue names in the SDK replayer differ. Verify placement outside workflow code.
    desc = await handle.describe()
    if (desc.id != attempt or desc.run_id != run_id or desc.task_queue != CONTROL or desc.workflow_type != WORKFLOW
            or desc.status != WorkflowExecutionStatus.RUNNING):
        raise ValueError("expected the active pinned transport workflow")


@contextmanager
def exclusive(root):
    require_private(root)
    fd = os.open(root/"worker.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def require_unused(root):
    # A dangling symlink and an empty crash directory both fence the attempt.
    try:
        (root/LIVE).lstat()
    except FileNotFoundError:
        return
    raise ValueError("Existing v2 marker. Do not serve again. Reconcile first.")


async def arm(handle, scope):
    history = await handle.fetch_history()
    if any(e.HasField("workflow_execution_signaled_event_attributes")
           or e.HasField("activity_task_scheduled_event_attributes") for e in history.events):
        raise ValueError("Prior signal or dispatch. Reconcile manually.")
    status = await handle.query(NativePilot.status)
    if status.get("state") != "awaiting_arm" or not matches(status.get("permit"), scope):
        raise ValueError("Expected unarmed workflow")
    local = armed(scope, secrets.token_hex(16))
    await handle.signal(NativePilot.decide, dict(local, role=OPERATOR, decision="arm"))
    status = await handle.query(NativePilot.status)
    if status.get("state") != "awaiting_approval" or not matches(status.get("permit"), local):
        raise ValueError("Arm race. Reconcile manually.")
    return local


async def verified_review(handle, root, scope):
    status = await handle.query(NativePilot.status)
    if (status.get("state") != "awaiting_review" or status.get("approval") != "approve"
            or status.get("review") is not None or not matches(status.get("permit"), scope)):
        raise ValueError("Not awaiting review for the pinned permit")
    verify_local(root, scope, status.get("result"))
    return status["result"]


@asynccontextmanager
async def review_only(client, handle, root, scope):
    """Validate the durable activity completion before allowing control-only replay."""
    await verify_run(handle, scope["run_id"], scope["attempt"])
    with exclusive(root):
        history = await handle.fetch_history()
        scheduled = [e for e in history.events if e.HasField("activity_task_scheduled_event_attributes")]
        completed = [e.activity_task_completed_event_attributes for e in history.events
                     if e.HasField("activity_task_completed_event_attributes")]
        if len(scheduled) != 1 or len(completed) != 1:
            raise ValueError("Expected a single completed activity")
        spec = scheduled[0].activity_task_scheduled_event_attributes
        if (spec.activity_id != scope["attempt"] or spec.activity_type.name != ACTIVITY
                or spec.task_queue.name != QUEUE or completed[0].scheduled_event_id != scheduled[0].event_id):
            raise ValueError("Unexpected activity identity")
        result, = await client.data_converter.decode(completed[0].result.payloads)
        verify_local(root, scope, result)
        async with Worker(client, task_queue=CONTROL, workflows=[NativePilot]):
            if await verified_review(handle, root, scope) != result:
                raise ValueError("Workflow and activity receipts differ")
            yield result


async def main(args):
    client = await Client.connect(ENDPOINT, namespace="default")
    if args.action == "start":
        handle = await start(client, LIVE)
        print(handle.first_execution_run_id)
        return
    run_id = args.run_id
    scope = permit(LIVE, run_id)
    handle = client.get_workflow_handle(LIVE, run_id=run_id)
    root = Path.home()/".santa-orchestrator-native-v2"
    if args.action not in ("serve", "status"):
        scope = armed(scope, args.arm_id)
    if args.action == "review-only":
        async with review_only(client, handle, root, scope) as result:
            print(json.dumps(result), flush=True)
            print(json.dumps(await handle.result(follow_runs=False)))
    elif args.action == "serve":
        await verify_run(handle, run_id)
        os.umask(0o077)
        root.mkdir(mode=0o700, exist_ok=True)
        with exclusive(root):
            require_unused(root)
            async with Worker(client, task_queue=CONTROL, workflows=[NativePilot]):
                local = await arm(handle, scope)
                adapter = NativeAdapter(Bridge.authorized_mac(run_id, local["arm_id"]))
                async with Worker(client, task_queue=QUEUE, activities=[adapter.invoke],
                                  max_concurrent_activities=1):
                    print(json.dumps(local), flush=True)
                    print(json.dumps(await handle.result(follow_runs=False)))
    elif args.action == "status":
        print(json.dumps(await handle.query(NativePilot.status)))
    else:
        role = OPERATOR if args.action in ("approve", "deny") else REVIEWER
        message = dict(scope, role=role, decision=args.action)
        if role == REVIEWER:
            result = await verified_review(handle, root, scope)
            message["receipt_sha256"] = result["receipt_sha256"]
        await handle.signal(NativePilot.decide, message)


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("start")
    for name in ("approve", "deny", "status", "accept", "reject", "review-only"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
        if name != "status":
            command.add_argument("arm_id")
    commands.add_parser("serve").add_argument("--authorize-one-live-run", dest="run_id",
                                              required=True, metavar="RUN_UUID")
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(main(parse()))
