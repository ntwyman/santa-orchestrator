"""Temporal owns replay, timers, queueing and state; domain logic is deterministic."""
from dataclasses import asdict
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError
from .policy import (
    Allocation, Approval, ResearchResult, Review, WORK_QUEUE, validate_allocation,
    validate_approval, validate_result, validate_review, workflow_id,
)

@workflow.defn(name="SantaResearchSpikeV1")
class ResearchWorkflow:
    def __init__(self):
        self.allocation: Allocation | None = None
        self.approval: Approval | None = None
        self.review: Review | None = None
        self.result: ResearchResult | None = None
        self.state = "initializing"
        self.reason = ""
        self.ignored_messages = 0
        self.reserved_cpu_seconds = 0

    @workflow.query
    def status(self) -> dict:
        return {
            "state": self.state, "reason": self.reason,
            "allocation": asdict(self.allocation) if self.allocation else None,
            "approval": asdict(self.approval) if self.approval else None,
            "result": asdict(self.result) if self.result else None,
            "review": asdict(self.review) if self.review else None,
            "reserved_cpu_seconds": self.reserved_cpu_seconds,
            "ignored_messages": self.ignored_messages,
            "simulated": True,
        }

    @workflow.signal
    def approve(self, msg: Approval) -> None:
        if (self.state != "awaiting_approval" or self.approval is not None
                or self.allocation is None or validate_approval(self.allocation, msg)):
            self.ignored_messages += 1
            return
        self.approval = msg

    @workflow.signal
    def submit_review(self, msg: Review) -> None:
        if (self.state != "awaiting_review" or self.review is not None
                or self.allocation is None or validate_review(self.allocation, msg)):
            self.ignored_messages += 1
            return
        self.review = msg

    @workflow.run
    async def run(self, a: Allocation) -> dict:
        self.allocation = a
        problem = validate_allocation(a)
        if not problem and workflow.info().workflow_id != workflow_id(a.allocation_id):
            problem = "workflow ID must match allocation ID"
        if problem:
            self.state, self.reason = "rejected", problem
            return self.status()
        self.state = "awaiting_approval"
        try:
            await workflow.wait_condition(lambda: self.approval is not None,
                                          timeout=timedelta(seconds=a.approval_wait_seconds))
        except TimeoutError:
            self.state, self.reason = "expired", "approval deadline expired; nothing dispatched"
            return self.status()

        # One conservative reservation per workflow; no automatic reallocation.
        self.reserved_cpu_seconds = a.cpu_seconds
        self.state = "running"
        try:
            self.result = await workflow.execute_activity(
                "santa-simulated-research-v1", a,
                result_type=ResearchResult, task_queue=WORK_QUEUE,
                schedule_to_close_timeout=timedelta(seconds=a.wall_seconds),
                start_to_close_timeout=timedelta(seconds=a.wall_seconds),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError:
            # A timeout or error does NOT prove a real external process stopped.
            self.state, self.reason = "hold", "activity failed or timed out; reconcile before any new allocation"
            return self.status()

        problem = validate_result(a, self.result)
        if problem:
            self.state, self.reason = "hold", problem
            return self.status()

        self.state = "awaiting_review"
        try:
            await workflow.wait_condition(lambda: self.review is not None,
                                          timeout=timedelta(seconds=a.review_wait_seconds))
        except TimeoutError:
            self.state, self.reason = "hold", "review deadline expired; preserve evidence, no redispatch"
            return self.status()

        self.state = "accepted" if self.review.decision == "accept" else "rejected"
        self.reason = "simulated review recorded; no scientific claim"
        return self.status()
