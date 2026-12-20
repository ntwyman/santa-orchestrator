"""v3 synthetic workflow. Only preconfigured fixture workers can execute."""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from .task_contract import ACTIVITY, QUEUE, WALL, WORKFLOW, check_attempt, identity, permit, same, validate


@workflow.defn(name=WORKFLOW)
class Synthetic:
    def __init__(self):
        self.state = "initializing"
        self.scope = self.result = None
        self.reason = ""

    @workflow.query
    def status(self) -> dict:
        return dict(state=self.state, permit=self.scope, result=self.result, reason=self.reason)

    @workflow.signal
    def decide(self, message: dict):
        if type(message) is not dict:
            return
        if self.state == "awaiting_arm":
            try:
                scope = permit(self.spec, workflow.info().run_id, message.get("arm_id"),
                               workflow.info().workflow_id)
            except ValueError:
                return
            if same(message, dict(scope, role="operator", decision="arm")):
                self.scope, self.state = scope, "awaiting_approval"
        elif self.state == "awaiting_approval":
            for decision in ("approve", "deny"):
                if same(message, dict(self.scope, role="operator", decision=decision)):
                    self.state = "approved" if decision == "approve" else "denied"
        elif self.state == "awaiting_review":
            for decision in ("accept", "reject"):
                expected = dict(self.scope, role="reviewer", decision=decision,
                                receipt_sha256=self.result["receipt_sha256"])
                if same(message, expected):
                    self.state = "accepted" if decision == "accept" else "rejected"

    @workflow.run
    async def run(self, spec: dict) -> dict:
        try:
            identity(spec)
            check_attempt(workflow.info().workflow_id)
        except ValueError:
            self.state = "denied"
            return self.status()
        self.spec, self.state = spec, "awaiting_arm"
        try:
            await workflow.wait_condition(lambda: self.state in ("approved", "denied"),
                                          timeout=timedelta(minutes=10))
            if self.state == "denied":
                return self.status()
            self.state = "running"
            value = await workflow.execute_activity(
                ACTIVITY, self.scope, task_queue=QUEUE, activity_id=self.scope["attempt"],
                schedule_to_start_timeout=timedelta(seconds=10),
                start_to_close_timeout=timedelta(seconds=WALL+10),
                schedule_to_close_timeout=timedelta(seconds=WALL+20),
                heartbeat_timeout=timedelta(seconds=5),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                retry_policy=RetryPolicy(maximum_attempts=1))
            self.result = validate(value, self.scope)
            self.state = self.result["state"]
            if self.state == "awaiting_review":
                await workflow.wait_condition(lambda: self.state != "awaiting_review",
                                              timeout=timedelta(minutes=15))
            else:
                self.reason = self.result["reason"]
        except TimeoutError:
            self.reason = "review_timeout" if self.result else "approval_timeout"
            self.state = "hold"
        except (ActivityError, asyncio.CancelledError):
            self.state, self.reason = "hold", "reconcile"
        return self.status()
