# Parallel engineering plan

## Phase 1 — this release
Local SQLite ledger, manual CLI, synthetic workers, restart and concurrency
tests. No changes to existing Santa repositories, agent identities, budgets,
or scheduled tasks. Shadow handoff parser is read-only.

## Phase 2 — Temporal vertical slice and shadow adoption

Temporal was selected as the durable engine. Implement an optional single
allocation Workflow and simulated Activity; test replay, approvals and holds
against a real development server, then build a portfolio budget workflow (now implemented and tested in
[the portfolio spike](temporal-portfolio.md); cross-portfolio authorization
remains outstanding).
Keep SQLite as a reference model; do not build a second distributed engine.
See [Temporal spike](temporal-spike.md).
On a clean, separate checkout, read pinned current handoff files. Compare
each observed allocation and receipt with existing supervisor's ledger.
Record discrepancies, do not convert existing live allocations into runnable
tasks. Test shadow mode with real document snapshots and record fingerprints.

## Phase 3 — adapters and fault injection
The [synthetic subprocess adapter](worker-adapter.md) and read-only CLI
preflight are now implemented. Add provider-specific adapters only after
preflight and the remaining safety gates. The [controller deployment
plan](controller-host.md) targets an M1 Mac with Docker.
Validate crash before spawn, crash after spawn, quota, failed publication,
lease expiry, double receipt and budget exhaustion. Require explicit
operator approval for real model invocations; do not change auth or billing.
Introduce authenticated control service and remote workers on separate
machines if needed, not a shared SQLite file.

## Phase 4 — one small live pilot
Select a NEW research task with exact scope, accepted evidence format,
small CPU/wall cap and independent reviewer. Stop the old launcher for
that specific worker only, inspect lock and pending work, confirm no
overlap. No migration of a running task. One manually approved pilot
must complete, publish and reconcile before broader rollout.

## Phase 5 — director, scientific gates and operations
Structured research proposal and reviewer adapters, delegated pre-approved
work, quota-aware availability, durable status and dashboard. Measure
waiting time, task completion, actionable proof findings, duplication,
model/CPU consumption and operator intervention. Explicitly halt when
verified bounds match. Keep Git for durable artifacts, not operational
locks or secrets. Use Temporal for distributed recovery, subject to the production and security
gates in the spike's ADR.

## Success criteria
A worker crash or director quota outage never silently loses a research
handoff, starts a duplicate allocation, or spends beyond an approved budget.
Operational state is deterministic; scientific decisions are evidence-led.
The user is notified only for genuine blockers, meaningful results, or
approval decisions. No claims of operational autonomy until live tested.
