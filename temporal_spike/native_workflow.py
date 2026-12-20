"""One fixed transport workflow. Only the Activity may invoke the bridge."""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from .native_policy import ACTIVITY, QUEUE, WALL, WORKFLOW, Gate, permit


@workflow.defn(name=WORKFLOW)
class NativePilot:
    def __init__(self):
        self.gate = None

    @workflow.query
    def status(self) -> dict:
        return self.gate.status() if self.gate else {"state": "initializing"}

    @workflow.signal
    def decide(self, message: dict):
        if self.gate:
            self.gate.decide(message)

    @workflow.run
    async def run(self) -> dict:
        info = workflow.info()
        try:
            scope = permit(info.workflow_id, info.run_id)
        except ValueError:
            return {"state": "denied", "reason": "invalid_identity"}
        gate = self.gate = Gate(scope)
        try:
            await workflow.wait_condition(lambda: gate.approval is not None,
                                          timeout=timedelta(minutes=10))
            if gate.state != "approved":
                return gate.status()
            gate.state = "running"
            receipt = await workflow.execute_activity(
                ACTIVITY, gate.expected, activity_id=scope["attempt"], task_queue=QUEUE,
                schedule_to_start_timeout=timedelta(seconds=30),
                start_to_close_timeout=timedelta(seconds=WALL+10),
                schedule_to_close_timeout=timedelta(seconds=WALL+40),
                heartbeat_timeout=timedelta(seconds=5),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            gate.receive(receipt)
            if gate.state == "awaiting_review":
                await workflow.wait_condition(lambda: gate.review is not None,
                                              timeout=timedelta(minutes=15))
        except TimeoutError:
            gate.hold("approval_timeout" if gate.approval is None else "review_timeout")
        except (ActivityError, asyncio.CancelledError):
            gate.hold("cancelled_or_activity_failed_reconcile")
        return gate.status()
