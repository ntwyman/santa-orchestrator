"""SDK binding for a single locally armed fixture, with no host entry point."""
import asyncio
import threading

from temporalio import activity

from temporal_spike.task_contract import ACTIVITY, QUEUE, WORKFLOW, hold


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
