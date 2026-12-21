# Santa Orchestrator — v0.1 (Frozen / Reference Only)

> **Status (2026-12-21): Frozen as a reference artifact.** Following a live
> proof-of-concept recorded in [ADR 002](docs/adr-002-paseo-decision.md)
> (resolving `#10` and `#12`), active multi-agent Santa research coordination
> is moving to **Paseo** (`paseo.sh`) paired with a deterministic Docker +
> exact-oracle verification gate. Temporal development in this repository is
> paused; existing branches and prototypes are preserved as reference.

A provider-independent, durable research control plane for Nick Twyman's
multi-agent Santa optimisation project. Existing workers use
[ntwyman/santai](https://github.com/ntwyman/santai) and
[ntwyman/santa](https://github.com/ntwyman/santa); neither is changed by this
prototype.

**Status: local prototype; no live autonomous dispatch.** No model calls,
network services, new API charges, credential changes or background processes
are required. The first phase implements the ledger, task protocol and a
synthetic end-to-end exercise. A read-only shadow adapter can interpret the
existing Codex handoff contract. A synthetic subprocess adapter and CLI inventory are available; real CLI
execution and an authenticated network control plane are next, after
operator approval and tests.

## Architecture direction: Temporal

The owner selected Temporal as the durable orchestration engine. The SQLite
implementation below remains an executable policy/reference model, not a
second production scheduler. The optional [Temporal development
spike](docs/temporal-spike.md) demonstrates an approved synthetic research
allocation, one non-retrying Activity, independent review, and durable
recovery. It uses Temporal's own dashboard and task queues. No live
research is dispatched. See that document for setup and tests. The
[portfolio spike](docs/temporal-portfolio.md) adds bounded multi-allocation
parallelism, dependencies, and aggregate reservation within a single
Temporal workflow; it remains synthetic. See the [worker adapter](docs/worker-adapter.md)
for process-level fixture tests and CLI preflight, and the [controller host
plan](docs/controller-host.md) for the Apple Silicon deployment gates.
A [local-only Docker deployment pilot](deployment/README.md) is prepared
for on-host validation, not yet certified for actual or remote workers.

The [ORCH-001 native transport](docs/native-codex-v2.md) is an optional
one-shot bridge on separate v2 queues. Its [engineering report](coordination/ORCH-001-report.md)
covers simulated providers only. A live test needs separate operator approval.

## Quick start (Python 3.10+, standard library only)

Run in the repository root:

```sh
python3 -m unittest discover -v
python3 -m examples.demo
```

Expected demo: two synthetic tasks accepted, dependency enforced, state
recovered after reopening the database, 2 attempts and 20 reserved CPU
seconds. The demo is not a solver benchmark or proof.

## Control plane

```sh
python3 -m orchestrator --db research.db init
python3 -m orchestrator --db research.db worker Codex simulated solver
python3 -m orchestrator --db research.db worker Bauhaus simulated review
python3 -m orchestrator --db research.db session pilot Nick --duration 600 --attempts 1 --cpu 15
python3 -m orchestrator --db research.db propose examples/task.json director
python3 -m orchestrator --db research.db approve DEMO-001 pilot Nick
python3 -m orchestrator --db research.db claim Codex
```

The claim returns a lease token, deadline and immutable spec. Do not publish or
commit the token. Claiming **does not launch anything**. For a simulated/manual
worker, heartbeat and submit read the token from stdin; the submit command is
`python3 -m orchestrator --db research.db submit DEMO-001 Codex examples/result.json`.
Use the actual worker's token securely on stdin. The example result is fake,
not evidence that an actual task has run.

An independent reviewer can then record the review, e.g.:

```sh
python3 -m orchestrator --db research.db review DEMO-001 Bauhaus accept demo:review "Synthetic exercise checked"
python3 -m orchestrator --db research.db status
python3 -m orchestrator --db research.db events
```

`status` sweeps expired leases and reports state without secret tokens.
`pause SESSION ACTOR` stops new claims and fences existing leases. It cannot
stop an external process. `sweep` records expired leases.
`reconcile TASK ACTOR cancel|requeue REASON --confirm-stopped` requires an
operator to verify the old process is no longer active; requeue returns the
task to proposed, requiring new approval and another reserved attempt.
A budget is never automatically refunded/renewed. An operator can withdraw an
unstarted queued task for fresh approval with `withdraw TASK ACTOR REASON`
(or add `--cancel` to cancel it). See `--help` on commands.

## Shadow existing research

Copy DIRECTOR.md, CROSS_REPO.md and CODEX.md from the **same pinned** santai
commit into a separate directory, then:

```sh
python3 -m orchestrator.shadow /path/to/pinned/coordination
```

Reports the most recent director allocation and exact matching receipts. It
does not claim work, create an allocation, fetch GitHub, or infer whether the
local supervisor is running. Partial or conflicting receipts are held for
manual review. This adapter is advisory; it is not a substitute for the
existing controller.

## What is enforced

- Atomic, concurrent-safe claims in one local SQLite database.
- Immutable task IDs/specifications, prerequisite acceptance and worker
  capability matching, priority ordering.
- Explicit time, attempt and CPU-reservation limits; one running task per
  worker; no automatic retries.
- Lease renewal capped by the wall deadline; stale tokens rejected.
- Persisted audit events, result manifests, and distinct registered reviewer.
- Expiry, reported over-budget execution and explicit blocks quarantine the
  worker; reconciliation is operator driven.

## What is *not* enforced yet

The CPU amount is a **reservation and self-reported usage check**, not a
process-level runtime limit. External actions, provider quota and spend are not
metered. The local CLI trusts the operator's asserted identity; it is not an
authentication or authorization service. Distinct registered reviewers are
not proof of independent people/models. Evidence references are required
but their contents are not checked by this prototype. SQLite is local storage,
not a multi-host shared filesystem database. Do not put its live WAL database
in Git or on an untested network drive. The orchestrator cannot continue if
the host is off. Expired leases do not kill already-running processes.
A wall-clock jump may delay or accelerate expiry; use a stable host clock.

See [architecture](docs/architecture.md) and [migration plan](docs/migration.md).
