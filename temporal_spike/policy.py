"""Pure domain policy: no clocks, persistence, queues, or agent execution."""
from dataclasses import dataclass

CONTROL_QUEUE = "santa-spike-control-v1"
WORK_QUEUE = "santa-spike-simulated-v1"
ROLES = ("Codex", "Braveheart", "Bauhaus")
MAX_CPU_SECONDS = 600
MAX_WALL_SECONDS = 900
MAX_WAIT_SECONDS = 900

@dataclass(frozen=True)
class Allocation:
    allocation_id: str
    worker: str
    reviewer: str
    input_ref: str
    objective: str
    cpu_seconds: int
    wall_seconds: int
    approval_wait_seconds: int = 60
    review_wait_seconds: int = 60
    scenario: str = "success"

@dataclass(frozen=True)
class Approval:
    allocation_id: str
    actor: str

@dataclass(frozen=True)
class ResearchResult:
    allocation_id: str
    worker: str
    outcome: str
    cpu_seconds: int
    evidence: str

@dataclass(frozen=True)
class Review:
    allocation_id: str
    reviewer: str
    decision: str
    evidence: str

def validate_allocation(a: Allocation) -> str:
    if not a.allocation_id or len(a.allocation_id)>64 or not all(
        c.isascii() and (c.isalnum() or c in "-_") for c in a.allocation_id
    ):
        return "invalid allocation ID"
    if a.worker not in ROLES or a.reviewer not in ROLES or a.worker == a.reviewer:
        return "worker and reviewer must be different known roles"
    if not a.input_ref.strip() or not a.objective.strip():
        return "input and objective required"
    for value, cap in [(a.cpu_seconds, MAX_CPU_SECONDS), (a.wall_seconds, MAX_WALL_SECONDS),
                        (a.approval_wait_seconds, MAX_WAIT_SECONDS), (a.review_wait_seconds, MAX_WAIT_SECONDS)]:
        if type(value) is not int or not 0 < value <= cap:
            return "invalid budget or timeout"
    if a.scenario not in ("success", "quota", "transient", "over_budget", "bad_evidence"):
        return "unknown simulation scenario"
    return ""

def validate_approval(a: Allocation, msg: Approval) -> str:
    if msg.allocation_id != a.allocation_id or msg.actor != "operator":
        return "approval requires matching allocation and operator role"
    return ""

def validate_result(a: Allocation, r: ResearchResult) -> str:
    if r.allocation_id != a.allocation_id or r.worker != a.worker:
        return "result identity mismatch"
    if r.outcome not in ("gain", "no_gain", "inconclusive") or not r.evidence.strip():
        return "missing or invalid result evidence"
    if type(r.cpu_seconds) is not int or not 0 <= r.cpu_seconds <= a.cpu_seconds:
        return "reported CPU outside approved budget"
    return ""

def validate_review(a: Allocation, msg: Review) -> str:
    if msg.allocation_id != a.allocation_id or msg.reviewer != a.reviewer or msg.reviewer == a.worker:
        return "requires designated independent reviewer"
    if msg.decision not in ("accept", "reject") or not msg.evidence.strip():
        return "review requires decision and evidence"
    return ""

def workflow_id(allocation_id: str) -> str:
    return "santa-spike-v1-" + allocation_id
