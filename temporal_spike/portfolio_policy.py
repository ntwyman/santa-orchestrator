"""Research portfolio policy. Temporal owns orchestration and persistence."""
from dataclasses import dataclass, field
from .policy import Allocation, validate_allocation

MAX_TASKS = 30
MAX_PORTFOLIO_CPU = 3600
MAX_PORTFOLIO_ATTEMPTS = 30
MAX_PORTFOLIO_WALL = 14400
MAX_PARALLEL = 3

@dataclass(frozen=True)
class PlannedTask:
    allocation: Allocation
    depends_on: list[str] = field(default_factory=list)

@dataclass(frozen=True)
class Portfolio:
    portfolio_id: str
    tasks: list[PlannedTask]
    max_cpu_seconds: int
    max_attempts: int
    max_parallel: int
    wall_seconds: int
    approval_wait_seconds: int = 60

def validate_portfolio(p: Portfolio) -> str:
    if not p.portfolio_id or len(p.portfolio_id)>48 or not all(
        c.isascii() and (c.isalnum() or c in "-_") for c in p.portfolio_id
    ):
        return "invalid portfolio ID"
    for v,cap in [(p.max_cpu_seconds,MAX_PORTFOLIO_CPU),(p.max_attempts,MAX_PORTFOLIO_ATTEMPTS),
                  (p.max_parallel,MAX_PARALLEL),(p.wall_seconds,MAX_PORTFOLIO_WALL),
                  (p.approval_wait_seconds,900)]:
        if type(v) is not int or not 0<v<=cap:
            return "invalid portfolio budget"
    if not 0<len(p.tasks)<=MAX_TASKS:
        return "invalid portfolio task count"
    seen=set()
    for t in p.tasks:
        a=t.allocation
        problem=validate_allocation(a)
        if problem: return problem
        if a.allocation_id in seen:
            return "duplicate allocation ID"
        if len(set(t.depends_on))!=len(t.depends_on) or any(d not in seen for d in t.depends_on):
            return "dependencies must be unique and precede task (acyclic)"
        seen.add(a.allocation_id)
    return ""

def portfolio_id(p: str) -> str:
    return "santa-portfolio-v1-"+p
