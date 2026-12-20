"""ORCH-007 fake-only Coordinator: one envelope run, event-driven bounded turns.

Temporal owns persistence, timers and delivery. coord_policy owns every
decision. Activities are never retried by Temporal (maximum_attempts=1).
"""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError, TimeoutError as TTimeout

from .coord_policy import (ATTEMPT, DIRECTOR, DIRECTOR_TURN, REVIEW_TURN, WORKFLOW, WORKFLOW_ID,
                           Board, classify, envelope, queue)
from .task_contract import WALL, permit, task

ONCE = RetryPolicy(maximum_attempts=1)
START = timedelta(seconds=10)  # schedule-to-start: past this, the Activity was never delivered


def _outcome(err):
    cause = err.cause
    if isinstance(cause, TTimeout):
        return classify(None, cause.type.name if cause.type else "UNSPECIFIED")
    if isinstance(cause, CancelledError):
        return classify("cancelled")
    return classify(cause.type if isinstance(cause, ApplicationError) else None)


@workflow.defn(name=WORKFLOW)
class Coordinator:
    def __init__(self):
        self.b = None
        self.wake = 0
        self.flight = {}  # key -> asyncio.Task; "director", attempt UUID or review key

    @workflow.query
    def board(self) -> dict:
        return self.b.view() if self.b else dict(state="initializing")

    @workflow.update
    def pause(self) -> dict:
        """Stops new turns and dispatch only. Running attempts finish and stay visible."""
        self.b.paused = True
        self._kick()
        return self.b.view()

    @pause.validator
    def _pause(self):
        if self.b is None:
            raise ValueError("not started")

    @workflow.update
    def resume(self) -> dict:
        self.b.paused = False
        self._kick()
        return self.b.view()

    @resume.validator
    def _resume(self):
        if self.b is None or self.b.state != "active":
            raise ValueError("not active")

    @workflow.update
    def reconcile(self, msg: dict) -> dict:
        self.b.reconcile(msg)
        self._kick()
        return self.b.view()

    @reconcile.validator
    def _reconcile(self, msg: dict):
        if self.b is None:
            raise ValueError("not started")
        self.b.check_reconcile(msg)  # rejected updates leave no history event

    def _kick(self):
        self.wake += 1

    def _spawn(self, key, coro):
        async def run():
            try:
                await coro
            finally:
                self.flight.pop(key, None)
                self._kick()
        self.flight[key] = asyncio.create_task(run())

    async def _call(self, name, arg, agent, activity_id, close):
        return await workflow.execute_activity(
            name, arg, task_queue=queue(agent), activity_id=activity_id, retry_policy=ONCE,
            schedule_to_start_timeout=START, start_to_close_timeout=close,
            heartbeat_timeout=timedelta(seconds=5) if name == ATTEMPT else None,
            cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED)

    async def _director(self):
        turn_id, snap = self.b.begin_director_turn()
        try:
            out = await self._call(DIRECTOR_TURN, snap, DIRECTOR, turn_id,
                                   timedelta(seconds=self.b.env["turn_seconds"]))
        except ActivityError as err:
            self.b.director_failed(_outcome(err))
        except asyncio.CancelledError:
            self.b.director_failed("timeout")  # cancelled: cannot prove it stopped
            raise
        else:
            self.b.end_director_turn(turn_id, out)

    async def _attempt(self, tid, scope):
        try:
            out = await self._call(ATTEMPT, scope, self.b.tasks[tid]["assignee"], scope["attempt"],
                                   timedelta(seconds=WALL+10))
        except ActivityError as err:
            self.b.attempt_failed(tid, _outcome(err))
        except asyncio.CancelledError:
            self.b.attempt_failed(tid, "timeout")
            raise
        else:
            self.b.attempt_done(tid, out)

    async def _review(self, tid):
        key, req = self.b.begin_review(tid)
        try:
            out = await self._call(REVIEW_TURN, req, self.b.tasks[tid]["reviewer"], key,
                                   timedelta(seconds=self.b.env["turn_seconds"]))
        except ActivityError as err:
            self.b.review_failed(tid, _outcome(err))
        except asyncio.CancelledError:
            self.b.review_failed(tid, "timeout")
            raise
        else:
            self.b.review_done(tid, out)

    def _launch(self, left):
        b = self.b
        # Dispatch only if the worker's whole wall allowance fits before the envelope deadline.
        for tid in (b.dispatchable() if left >= WALL + 20 else []):
            attempt = str(workflow.uuid4())  # workflow-generated; callers never supply attempt IDs
            arm = f"{workflow.random().getrandbits(128):032x}"
            scope = permit(task(b.tasks[tid]["kind"]), b.run_id, arm, attempt)
            if b.reserve(tid, scope):
                self._spawn(attempt, self._attempt(tid, scope))
        in_review = {k.split(":", 1)[1] for k in self.flight if k.startswith("review:")}
        b.settle(in_review)
        for tid in b.reviewable():
            if tid not in in_review:
                self._spawn(f"review:{tid}", self._review(tid))
        if b.wants_director() and "director" not in self.flight:
            self._spawn("director", self._director())

    @workflow.run
    async def run(self, env: dict) -> dict:
        info = workflow.info()
        try:
            envelope(env)
        except ValueError:
            return dict(state="refused", reason="invalid_envelope")
        if info.workflow_id != WORKFLOW_ID:
            return dict(state="refused", reason="workflow_id")
        self.b = Board(env, info.run_id)
        deadline = workflow.now() + timedelta(seconds=env["duration_seconds"])
        try:
            while True:
                if self.b.state == "active" and workflow.now() >= deadline:
                    self.b.state = "expired"  # no new turns or dispatch; in-flight work continues
                    self.b.version += 1
                if self.b.state == "active":
                    self._launch((deadline - workflow.now()).total_seconds())
                if self.b.finished(self.b.state == "expired", bool(self.flight)):
                    break
                seen = self.wake
                left = (deadline - workflow.now()).total_seconds()
                try:
                    await workflow.wait_condition(lambda: self.wake != seen,
                                                  timeout=left if self.b.state == "active" and left > 0 else None)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            # Workflow cancellation: request activity cancellation, wait for each to settle as a hold.
            self.b.paused = True
            tasks = list(self.flight.values())
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.b.state = "cancelled"
            return self.b.view()
        if self.b.state == "active":
            self.b.state = "done"
        return self.b.view()
