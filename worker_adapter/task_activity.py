"""SDK binding for a single locally armed fixture, with no host entry point."""
import asyncio
import threading
from uuid import uuid4

from temporalio.common import WorkflowIDReusePolicy

from temporalio import activity

from temporal_spike.task_contract import ACTIVITY, CONTROL, QUEUE, WORKFLOW, hold, identity
from temporal_spike.task_workflow import Synthetic


async def start_attempt(client, spec):
    """Explicit new allocation only. Never call to recover an ambiguous start."""
    identity(spec)
    attempt = str(uuid4())
    return await client.start_workflow(
        Synthetic.run, spec, id=attempt, task_queue=CONTROL,
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)


class SyntheticActivity:
    def __init__(self, fixture):
        self.fixture = fixture

    @activity.defn(name=ACTIVITY)
    async def invoke(self, request: dict) -> dict:
        info, scope = activity.info(), self.fixture.expected
        if (info.workflow_namespace != "default" or info.workflow_type != WORKFLOW
                or info.workflow_id != scope["attempt"] or info.activity_id != scope["attempt"]
                or info.workflow_run_id != scope["run_id"] or info.task_queue != QUEUE
                or info.attempt != 1):
            return hold(scope, "wrong_delivery")
        stop = threading.Event()
        job = asyncio.create_task(asyncio.to_thread(self.fixture.execute, request, stop.is_set))
        try:
            while not job.done():
                activity.heartbeat("fixture")
                await asyncio.wait({job}, timeout=0.25)
            return job.result()
        except Exception:
            return hold(scope, "storage_failure")
        finally:
            stop.set()
            if not job.done():
                await asyncio.shield(job)
