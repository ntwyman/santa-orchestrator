# Temporal portfolio spike (v1)

Extends the single-allocation Temporal experiment with an immutable, bounded
research portfolio. The SQLite prototype remains a reference, not an active
scheduler. Temporal maintains the durable state, dispatch and replay;
application logic controls allocation authorization.

## Run

Start the same localhost-only persistent Temporal development service described
in [Temporal spike](temporal-spike.md). Activate the optional SDK environment
and run from the repository root:

```sh
python -m temporal_spike.portfolio_demo
python -m temporal_spike.portfolio_demo --failure
```

The demo submits a synthetic plan, supplies a simulated operator approval,
and provides simulated reviewer responses. Inspect the histories in Temporal
Web UI at http://localhost:8233. No model requests, shell commands, repository
writes or live agents are involved. Each demo has a separate workflow ID.

Expected healthy run: two simultaneous independent allocations, then a
dependent follow-up, three accepted reports, 30 CPU-seconds reserved, peak
two concurrent activities. Expected failure run: synthetic solver exception,
solver held/quarantined, unaffected math task accepted, dependent follow-up
blocked, two attempts and 20 reserved CPU-seconds. Negative results can be
accepted reports; none is a claim about the Santa optimum.

## Policy

The operator approves the entire immutable plan with explicit limits on
portfolio wall duration, aggregate reserved CPU, attempts and parallel
activity count. Only tasks that fit all remaining limits may start. The
full CPU allowance is reserved before every dispatch and never refunded
or automatically renewed. The per-task validator checks result identity,
evidence presence and reported CPU. All dependencies must reference earlier
tasks in the ordered list; this guarantees an acyclic plan. The order is
the deterministic dispatch priority. A dependent task requires accepted
results from all predecessors.

At most one running Activity per role in this portfolio. A failed or
invalid result quarantines the role **within the portfolio**; independent
roles can continue. Every Activity has schedule/start-to-close limits and
maximum_attempts=1. A hold or rejected prerequisite blocks its dependents.
A valid result waits for approval by its designated distinct reviewer,
with a timeout that preserves evidence. No automatic retry on holds.
Late or duplicate review/approval signals are ignored. A deadline stops
new dispatch, timeouts are enforced by Temporal timers, and results after
the deadline cannot be accepted. Currently portfolio status
completed_with_holds covers any held, rejected or blocked task.

This version uses Activities in a single bounded Workflow instead of
adding child workflows per allocation. Temporal already exposes each
Activity in workflow history; there is no need for another task queue
or database. Planned task count is capped (30), and portfolio and
per-allocation budgets have hard maxima. Dynamic allocation and
long-running portfolio versioning/continue-as-new are not part of this spike.

## Verification (2026-12-19)

Python 3.12; Temporal SDK 1.38.0. Full suite: 58/58 passed (previous 45
plus 4 portfolio policy and 9 real Temporal integration tests).
Two CLI demos also passed on a full local development service (Temporal
CLI 1.11.0, Server 1.33.0). The integration tests include controller
replacement with history replay, parallel dispatch, one active Activity
per role, dependency and independent review gates, duplicate workflow
ID, CPU and attempt limits, unapproved plan expiry, worker quarantine
and review timeout. They do not assert heartbeat preservation on the
older lightweight Temporal test server.

```sh
TEMPORAL_INTEGRATION=1 TEMPORAL_PERSISTENCE=1 python -m unittest discover -v
```

## Before any live operation

- **One portfolio at a time:** accounting and role quarantine are scoped to
  this Workflow. Multiple overlapping portfolios or manual single-task
  workflows could bypass aggregate limits and role exclusivity. A durable
  organisation-wide dispatcher/authorization boundary is still required.
- This is an immutable, manually pre-approved simulated plan, not an
  autonomous director. Dynamic requests, cross-portfolio succession,
  reconciliation and cancellation need policy design.
- A reported budget is not OS-measured execution time; a role is not a
  verified worker identity. Review evidence is only a marker in the demo.
  The local development server is not authenticated.
- Before real subprocess execution, test a narrow, explicitly authorized
  runner with a dedicated worktree, process lifetime and output control,
  no automatic retry, stale-attempt fencing and parent-owned publication.
  Temporal's Activity completion does not establish external exactly-once
  effects. Use a separate independent validation and reconciliation gate.
- The existing agents, their repositories and launchers are unchanged.
  No actual LLM calls or budget/spending authorizations have been made.
