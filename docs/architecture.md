# Architecture and safety model

Separate control plane from intelligence: the director proposes experiments,
an operator approves bounded sessions, the ledger selects a compatible worker,
a future adapter runs the experiment, and an independent reviewer accepts or
rejects the report. A negative result can be valuable and accepted. Acceptance
of a report is distinct from accepting a new mathematical lower bound or
promoting an incumbent.

## State machine

proposed → queued → running → review → accepted/rejected.
running → hold on quota, deadline, lost heartbeat, pause or reported CPU
overspend. A hold fences the lease and quarantines the worker because remote
side effects may still exist. Operator reconciliation after inspecting
processes and artifacts → cancelled or proposed. No implicit retry. An
approved but budget-ineligible queued task remains queued; the status shows
the session balance. An operator can withdraw an unstarted task to proposed
for fresh approval, or explicitly cancel it. No automatic budget renewal. Rejected prerequisites cannot
unlock dependants. Do not change existing task specs; propose a new ID.

A task spec records input identity (prefer repository and exact commit/data
SHA), objective, acceptance criteria, required capability, priority,
dependencies and CPU/wall caps. Allocations consume the full reserved CPU
budget at claim time; actual usage may be lower. That conservative choice
prevents repeated releases from increasing authorized capacity.

The SQLite writer transaction is BEGIN IMMEDIATE. Claim selection, budget
reservation, lease creation and audit record commit atomically. The worker
must hold the current random token to update its attempted task. Tokens are
hashed at rest, not printed by the ledger snapshot or audit. The claim
response is sensitive. Lease fencing only fences ledger writes, not Git or
running commands. Past attempts and review evidence remain in the audit log.
Audit is application append-only, not tamper-proof against DB administrators.

## Future adapters

Use a narrow adapter boundary: claim -> preflight -> launch -> heartbeat ->
collect evidence -> submit/block. The preflight checks supported CLI and
authentication, dedicated clean worktree, immutable input pin, allowed output
paths, and operator-authorized budget. The runner should launch a single
process group; bound wall time, CPU and log size, persist child identity and
exit code, and avoid hidden permission escalations. On controller crash,
inspect the process and local output before reconciliation. Never rely on
token fencing alone to stop external effects. A simulated runner must pass
duplicate, crash, timeout, partial-output, quota, failed-push and recovery
tests before any live launch.

Codex adapter should reuse the already tested supervisor pattern in
santai/tools/director_watch.py, preserving parent-owned Git publication and
receipt checking. Claude Code adapter needs separate read-only CLI preflight
and verified supported non-interactive behavior on its actual installed
version. No assumptions about CLI authentication/quotas, session resumption
or API billing until tested and approved. Do not share credentials or launch
two agents in the same worktree. Each host should eventually run a
user-authorized worker connected to an authenticated controller service.

## Durable engine boundary

This prototype keeps ledger operations behind a small Python API. A later
Temporal workflow could persist events, dispatch adapters as activities and
receive completion signals; it must retain the same budget/reconciliation
rules. Disable implicit retries of side-effecting agent executions. Preserve
idempotent task/attempt IDs and a verifiable evidence trail. LangGraph could
implement the director reasoning loop, not operational authorization.

## Scientific gates

Separate feasible-solution validation (coverage, capacity, objective and
canonical input hash) from lower-bound proof review (valid witness relaxation,
exact tiny oracle challenge, independent numerical replay). Mere agreement of
models or tests is not a proof. A director/reviewer may accept a no-gain result
without altering the best known scores. Global optimality requires validated
feasible cost equal to a mathematically valid global lower bound.
