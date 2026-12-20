"""ORCH-007 fake-only agents: scripted director, test-identity workers and reviewers.

No provider, prompt, shell or path ever comes from an Activity input. Workers
run the reviewed v3 local fixture; the director and reviewer are deterministic
scripts. Scenario names exist for tests only.
"""
import asyncio
import fcntl
import os
import threading
from contextlib import contextmanager

from temporalio import activity
from temporalio.exceptions import ApplicationError

from temporal_spike.coord_policy import (ATTEMPT, DIRECTOR, DIRECTOR_TURN, REVIEW_TURN, WORKFLOW,
                                         WORKFLOW_ID, queue)
from temporal_spike.task_contract import ANSWERS, hold
from .task_fixture import Fixture


@contextmanager
def agent_lock(root, name):
    """One worker process per logical agent on this host. Same-host only."""
    fd = os.open(os.path.join(root, f"{name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RuntimeError(f"agent {name} already has a worker on this host") from None
    try:
        yield
    finally:
        os.close(fd)


def _delivered(agent):
    info = activity.info()
    return (info.workflow_type == WORKFLOW and info.workflow_id == WORKFLOW_ID
            and info.task_queue == queue(agent) and info.attempt == 1)


def _quota():
    raise ApplicationError("simulated quota", type="Quota", non_retryable=True)


async def _hang(release):
    await release.wait()  # set by the test harness; nothing heartbeats meanwhile


class FakeDirector:
    """Returns scripted turns. A dict step is merged over a well-formed reply."""

    def __init__(self, script=()):
        self.script, self.release = list(script), asyncio.Event()

    @activity.defn(name=DIRECTOR_TURN)
    async def turn(self, snap: dict) -> dict:
        if not _delivered(DIRECTOR):
            raise ApplicationError("wrong delivery", type="WrongDelivery", non_retryable=True)
        step = self.script.pop(0) if self.script else {}
        if step == "quota":
            _quota()
        if step == "hang":
            await _hang(self.release)
            step = {}  # a late reply; the Coordinator has already timed this turn out
        if step == "malformed":
            return {"not": "a turn"}
        if type(step) is tuple:  # ("wait", reply): block until the test releases, then reply
            await _hang(self.release)
            step = step[1]
        if callable(step):
            return step(snap)
        return dict(dict(turn_id=snap["turn_id"], snapshot_version=snap["snapshot_version"],
                         proposals=[], escalations=[], notes=""), **step)


class FakeAgent:
    """One logical test agent: executes attempts with the v3 fixture and reviews others' work."""

    def __init__(self, name, root, attempt="ok", reviews=()):
        self.name, self.root, self.mode, self.reviews = name, root, attempt, list(reviews)
        self.release = asyncio.Event()

    @activity.defn(name=ATTEMPT)
    async def attempt(self, scope: dict) -> dict:
        info = activity.info()
        if not _delivered(self.name) or info.activity_id != scope.get("attempt") \
                or info.workflow_run_id != scope.get("run_id"):
            return dict(agent=self.name, result=hold(scope, "wrong_delivery"))
        if self.mode == "quota":
            _quota()
        if self.mode == "crash":
            await _hang(self.release)  # no heartbeat: the Coordinator sees a heartbeat timeout
        name = "fake-impostor" if self.mode == "impostor" else self.name
        try:
            fixture = Fixture(self.root, scope["task"], scope["run_id"], scope["arm_id"], scope["attempt"])
        except (KeyError, TypeError, ValueError):
            return dict(agent=name, result=hold(scope, "permit_mismatch"))
        stop = threading.Event()
        job = asyncio.create_task(asyncio.to_thread(fixture.execute, scope, stop.is_set))
        try:
            while not job.done():
                activity.heartbeat(self.name)
                await asyncio.wait({job}, timeout=0.25)
            return dict(agent=name, result=job.result())
        finally:
            stop.set()
            if not job.done():
                await asyncio.shield(job)

    @activity.defn(name=REVIEW_TURN)
    async def review(self, req: dict) -> dict:
        if not _delivered(self.name):
            raise ApplicationError("wrong delivery", type="WrongDelivery", non_retryable=True)
        mode = self.reviews.pop(0) if self.reviews else "check"
        if mode == "quota":
            _quota()
        if mode == "hang":
            await _hang(self.release)
        if mode == "malformed":
            return dict(agent=self.name, review="looks fine")
        ok = type(req.get("answer")) is int and req["answer"] == ANSWERS.get(req.get("kind"))
        verdict = dict(attempt=req["attempt"], receipt_sha256=req["receipt_sha256"],
                       disposition="accept" if ok and mode != "reject" else "reject",
                       reason_code="answer_ok" if ok else "answer_wrong")
        if mode == "wrong_digest":
            verdict["receipt_sha256"] = "0" * 64
        return dict(agent=self.name, review=verdict)
