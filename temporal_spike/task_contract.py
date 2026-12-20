"""Closed v3 wire schema. Local registry is the only source of task inputs."""
import hashlib
import json
import math
import re
from typing import Callable, Literal, NamedTuple, TypedDict
from uuid import UUID

from .native_policy import CAPTURE_LIMIT, WALL, EXECUTION, _digest, _execution, armed, matches

CONTROL = "santa-control-v3"
QUEUE = "santa-fixtures-v3"
WORKFLOW = "SantaSyntheticV3"
ACTIVITY = "santa-synthetic-v3"
INPUTS = {"multiply": (6, 7), "count": ("red", "blue", "red")}
ANSWERS = {"multiply": 42, "count": 3}
REASONS = frozenset(("cancelled", "wall_timeout", "output_limit", "already_reserved",
                     "wrong_delivery", "permit_mismatch", "invalid_output",
                     "launch_or_io_failure", "invalid_receipt", "storage_failure", "provider_hold"))


class Task(TypedDict):
    version: Literal[3]
    kind: Literal["multiply", "count"]
    input_sha256: str


class Permit(TypedDict):
    task: Task
    run_id: str
    attempt: str
    worker: str
    simulated: bool
    worker_spec_sha256: str
    arm_id: str
    wall_seconds: int
    capture_bytes: int
    reserved_cpu_seconds: int


class Success(TypedDict):
    permit: Permit
    state: Literal["awaiting_review"]
    answer: int
    evidence: dict
    execution: dict
    receipt_sha256: str


class Hold(TypedDict):
    permit: Permit
    state: Literal["hold"]
    reason: str
    provider_reason: str | None
    execution: dict | None
    evidence: dict | None
    receipt_sha256: str | None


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
    return spec["kind"]


class WorkerSpec(NamedTuple):
    spec_sha256: str
    kinds: frozenset[str]
    provider_reasons: frozenset[str]
    verify: Callable[[dict], bool]


MAX_RECEIPT = 8192
LOCAL = "local-fixture-v3"
PROGRAMS = {"multiply": "import json,sys; a,b=json.loads(sys.argv[1]); print(a*b)",
            "count": "import json,sys; print(len(json.loads(sys.argv[1])))"}
FLAGS = ("-I", "-S", "-c")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("utf-8")


def verify_fixture(body):
    if not matches(body["evidence"], {"simulated": True}):
        return False
    if body["state"] == "hold":
        return body["reason"] != "provider_hold"
    streams = body["execution"]["streams"]
    stdout = f'{body["answer"]}\n'.encode()
    return (streams["stdout"] == {"bytes": len(stdout), "sha256": digest(stdout)}
            and streams["stderr"]["bytes"] == 0)


REGISTRY = {LOCAL: WorkerSpec(
    digest(canonical(dict(programs=PROGRAMS, flags=FLAGS, env={}, inputs=INPUTS))),
    frozenset(INPUTS), frozenset(), verify_fixture)}


def check_attempt(attempt):
    if type(attempt) is not str or str(UUID(attempt)) != attempt or UUID(attempt).version != 4:
        raise ValueError("invalid controller attempt")


def permit(spec: Task, run_id: str, arm_id: str, attempt: str,
           worker=LOCAL, registry=REGISTRY) -> Permit:
    kind = identity(spec)
    check_attempt(attempt)
    if type(run_id) is not str or str(UUID(run_id)) != run_id or not UUID(run_id).int:
        raise ValueError("invalid run")
    if type(worker) is not str or worker not in registry:
        raise ValueError("unregistered worker")
    entry = registry[worker]
    if kind not in entry.kinds or not _digest(entry.spec_sha256):
        raise ValueError("unsupported worker contract")
    return armed(dict(task=task(kind), run_id=run_id, attempt=attempt, simulated=True,
                      worker=worker, worker_spec_sha256=entry.spec_sha256, wall_seconds=WALL,
                      capture_bytes=CAPTURE_LIMIT, reserved_cpu_seconds=5), arm_id)


def same(value, expected):
    return matches(value, expected) and matches(value["task"], expected["task"])


def hold(scope, reason) -> Hold:
    if type(reason) is not str or reason not in REASONS:
        reason = "invalid_receipt"
    return Hold(permit=scope, state="hold", reason=reason, provider_reason=None,
                execution=None, evidence=None, receipt_sha256=None)


def _json_shape(value, depth=0):
    if depth > 32:
        return False
    if type(value) is dict:
        return all(type(k) is str and _json_shape(v, depth+1) for k, v in value.items())
    if type(value) is list:
        return all(_json_shape(v, depth+1) for v in value)
    return value is None or type(value) in (str, int, float, bool)


def receipt_bytes(result):
    if type(result) is not dict or not _json_shape(result):
        raise ValueError("invalid JSON shape")
    raw = canonical({k: v for k, v in result.items() if k != "receipt_sha256"})
    if len(raw) > MAX_RECEIPT:
        raise ValueError("oversize receipt")
    return raw


def decode_receipt(raw):
    """Reject duplicate keys, non-canonical forms and trailing bytes before validation."""
    if type(raw) is not bytes or len(raw) > MAX_RECEIPT:
        raise ValueError("invalid receipt bytes")
    try:
        body = json.loads(raw.decode("ascii"))
    except RecursionError as exc:
        raise ValueError("excessive nesting") from exc
    if type(body) is not dict or receipt_bytes(body) != raw:
        raise ValueError("noncanonical receipt")
    # A transport always hashes raw bytes separately. A receiptless hold
    # asserts no execution evidence. Call validate with the controller pin
    # and trusted registry before using any decoded message.
    if (body.keys() == Hold.__annotations__.keys() - {"receipt_sha256"}
            and body["state"] == "hold" and body["evidence"] is None
            and body["execution"] is None):
        return dict(body, receipt_sha256=None)
    return dict(body, receipt_sha256=digest(raw))


def _held_execution(meta):
    if meta is None:
        return True
    if type(meta) is not dict or meta.keys() != EXECUTION:
        return False
    elapsed, code, streams = meta["elapsed_seconds"], meta["returncode"], meta["streams"]
    if (type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0
            or (code is not None and type(code) is not int)
            or type(meta["direct_child_reaped"]) is not bool
            or meta["process_tree_proven_stopped"] is not False
            or type(streams) is not dict or streams.keys() != {"stdout", "stderr"}):
        return False
    total = 0
    for item in streams.values():
        if (type(item) is not dict or item.keys() != {"bytes", "sha256"}
                or type(item["bytes"]) is not int or item["bytes"] < 0
                or not _digest(item["sha256"])):
            return False
        total += item["bytes"]
    return total <= CAPTURE_LIMIT


def _valid(value, expected, registry):
    pinned = permit(expected["task"], expected["run_id"], expected["arm_id"],
                    expected["attempt"], expected["worker"], registry)
    if not same(expected, pinned) or type(value) is not dict or not same(value.get("permit"), pinned):
        return False
    entry = registry[pinned["worker"]]
    if value.keys() == Hold.__annotations__.keys() and value["state"] == "hold":
        code = value["provider_reason"]
        if (type(value["reason"]) is not str or value["reason"] not in REASONS
                or (code is not None and (type(code) is not str or not re.fullmatch("[a-z_]{1,48}", code)
                                          or code not in entry.provider_reasons))
                or (value["reason"] == "provider_hold" and code is None)):
            return False
        if value["receipt_sha256"] is None:
            return value["execution"] is None and value["evidence"] is None
        if not _held_execution(value["execution"]):
            return False
    elif (value.keys() != Success.__annotations__.keys() or value["state"] != "awaiting_review"
          or type(value["answer"]) is not int or value["answer"] != ANSWERS[pinned["task"]["kind"]]
          or not _execution(value["execution"])):
        return False
    if type(value["evidence"]) is not dict or not _digest(value["receipt_sha256"]):
        return False
    raw = receipt_bytes(value)
    if digest(raw) != value["receipt_sha256"]:
        return False
    body = json.loads(raw)
    return entry.verify(body) is True


def validate(value, expected: Permit, registry=REGISTRY) -> Success | Hold:
    try:
        if _valid(value, expected, registry):
            return value
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError, AttributeError):
        pass
    return hold(expected, "invalid_receipt")
