"""Closed v3 wire schema. Local registry is the only source of task inputs."""
import hashlib
import json
from typing import Literal, TypedDict
from uuid import UUID

from .native_policy import CAPTURE_LIMIT, WALL, _execution, armed, matches

CONTROL = "santa-control-v3"
QUEUE = "santa-fixtures-v3"
WORKFLOW = "SantaSyntheticV3"
ACTIVITY = "santa-synthetic-v3"
INPUTS = {"multiply": (6, 7), "count": ("red", "blue", "red")}
ANSWERS = {"multiply": 42, "count": 3}
REASONS = frozenset(("cancelled", "wall_timeout", "output_limit", "already_reserved",
                     "wrong_delivery", "permit_mismatch", "invalid_output",
                     "launch_or_io_failure", "invalid_receipt", "storage_failure"))


class Task(TypedDict):
    version: Literal[3]
    kind: Literal["multiply", "count"]
    input_sha256: str


class Permit(TypedDict):
    task: Task
    run_id: str
    attempt: str
    worker: str
    arm_id: str
    wall_seconds: int
    capture_bytes: int
    reserved_cpu_seconds: int


class Success(TypedDict):
    permit: Permit
    state: Literal["awaiting_review"]
    answer: int
    execution: dict
    receipt_sha256: str


class Hold(TypedDict):
    permit: Permit
    state: Literal["hold"]
    reason: str


def digest(data):
    return hashlib.sha256(data).hexdigest()


def task(kind: str) -> Task:
    if type(kind) is not str or kind not in INPUTS:
        raise ValueError("unknown task")
    raw = json.dumps(INPUTS[kind], separators=(",", ":")).encode()
    return Task(version=3, kind=kind, input_sha256=digest(raw))


def identity(spec):
    if type(spec) is not dict or not matches(spec, task(spec.get("kind"))):
        raise ValueError("unregistered task")
    return "fixture-v3-" + spec["kind"]


def permit(spec: Task, run_id: str, arm_id: str) -> Permit:
    attempt = identity(spec)
    if type(run_id) is not str or str(UUID(run_id)) != run_id or not UUID(run_id).int:
        raise ValueError("invalid run")
    return armed(dict(task=task(spec["kind"]), run_id=run_id, attempt=attempt,
                      worker="local-fixture-v3", wall_seconds=WALL,
                      capture_bytes=CAPTURE_LIMIT, reserved_cpu_seconds=5), arm_id)


def same(value, expected):
    return (matches(value, expected) and matches(value["task"], expected["task"]))


def hold(scope, reason) -> Hold:
    if type(reason) is not str or reason not in REASONS:
        reason = "invalid_receipt"
    return Hold(permit=scope, state="hold", reason=reason)


def receipt_bytes(scope, answer, execution):
    # Reconstruct the shared one-shot runner's successful local report.
    report = dict(execution, permit=scope, attempt=scope["attempt"], simulated=True,
                  state="awaiting_review", reason="", wall_limit_seconds=WALL,
                  sandbox_requested="read-only", result={"answer": answer})
    return (json.dumps(report, sort_keys=True, indent=2)+"\n").encode()


def validate(value, expected: Permit) -> Success | Hold:
    if type(value) is not dict or not same(value.get("permit"), expected):
        return hold(expected, "invalid_receipt")
    if value.keys() == Hold.__annotations__.keys() and value["state"] == "hold":
        return hold(expected, value["reason"])
    if (value.keys() != Success.__annotations__.keys() or value["state"] != "awaiting_review"
            or type(value["answer"]) is not int or value["answer"] != ANSWERS[expected["task"]["kind"]]
            or not _execution(value["execution"])
            or value["receipt_sha256"] != digest(receipt_bytes(expected, value["answer"], value["execution"]))):
        return hold(expected, "invalid_receipt")
    return value
