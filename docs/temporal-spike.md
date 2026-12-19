# ADR 001 — Evaluate Temporal as the durable workflow engine

Status: accepted for a development spike, not a production deployment.

The project owner chose Temporal following a comparison with Dapr, Prefect,
and a custom local ledger. The SQLite prototype remains useful as an
executable reference for domain invariants; do not build a second distributed
workflow engine. Temporal owns workflow persistence, timers, task queues,
signals, queries, replay and Activity failure semantics. Application code
owns hypothesis selection, authorization, resource limits, provider adapters,
evidence validation and independent review.

## First vertical slice

The workflow is one synthetic allocation, uniquely identified by a namespaced
workflow ID. Starting a workflow does not start research. A matching operator
approval signal is required. The workflow reserves a single task-level CPU
amount, then dispatches precisely one simulated Activity on a separate queue.
It uses both schedule-to-close and start-to-close timeouts and explicitly
sets maximum_attempts=1. A retryable exception is deliberately not retried.
Failure, lost activity/queue timeout, invalid result or review timeout is
recorded as hold, preserving the result when present. No real model or shell
calls, external writes, quota probing, or background supervisor.

A valid submitted report waits for a distinct, designated reviewer. A
negative report can be accepted. Duplicate, early, malformed-role or
mismatched-allocation signals do not advance state. Review and approval
timeouts bound the wait. A completed workflow returns a structured status,
not a scientific proof. The provided client rejects reuse of its workflow ID.
A new Temporal namespace or manually chosen different IDs would evade that
client convention, so this is not a distributed authorization mechanism.

## Try locally

Requires Python 3.10+ and a local Temporal CLI. Follow
[Temporal installation](https://docs.temporal.io/cli) for the CLI.
On macOS with Homebrew, the documented CLI installation is
`brew install temporal`. In the repository root:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-temporal.txt
```

In a dedicated terminal, start a local development service, with a persistent
database in an ignored private directory. Do not expose it to a network.

```sh
mkdir -p .temporal-state
temporal server start-dev --ip 127.0.0.1 --db-filename .temporal-state/spike.db
```

In another terminal, activate the environment and run:

```sh
python -m temporal_spike.demo
python -m temporal_spike.demo --scenario quota
python -m temporal_spike.demo --scenario transient
python -m temporal_spike.demo --scenario over_budget
```

Open http://localhost:8233 to inspect histories, task queues, signals, timers,
timeouts and results in Temporal's own UI. The demo starts separate workflow
and activity workers in the same process and sends synthetic approvals and
reviews; it exits after completion, without a background process. Stop the
development server with Ctrl-C when finished. The persistent development
store is not a production or authenticated service. Do not bind it publicly
or give it real credentials.

## Tests

The original standard-library tests plus pure Temporal domain-policy tests
run without the SDK. Optional integration tests use the pinned Python SDK
and Temporal's real test services, which may download local server binaries
on first use.

```sh
python -m unittest discover -v
TEMPORAL_INTEGRATION=1 python -m unittest tests.test_temporal_integration -v
TEMPORAL_PERSISTENCE=1 python -m unittest tests.test_temporal_persistence -v
```

Time-skipping integration checks worker replacement, independent review,
workflow history replay, same-ID rejection, missing approval, missing worker,
quota/ordinary failure, reported budget violations and review timeout.
The full-service persistence test stops and restarts the actual local
development server using the same SQLite file and verifies one simulated
Activity was scheduled and its result survived. Tests set workflow caching
to zero to deliberately force replay and avoid sticky-query routing during
worker replacement in the lightweight test server. This is a test setting,
not a production tuning recommendation.

## Recorded validation (2026-12-19)

Python 3.12, SDK 1.38.0: 45/45 tests passed (31 prior prototype, 6
pure policy, 7 time-skipping, 1 full local server persistence test).
Full-service test used Temporal CLI 1.11.0 / Server 1.33.0. The initial
time-skipping worker-restart test hit a sticky-query timeout; with workflow
cache disabled in the tests, the replacement worker replayed successfully.
The lightweight time-skipping server warned that it lacks a newer heartbeat
failure capability; these tests do not assert heartbeat preservation. The
full-service restart test independently passed. No live LLM calls. No
production or network deployment was tested.

## Explicit limitations and next gates

- No aggregate portfolio/session budget across simultaneous workflows yet.
  Temporal's workflow history is canonical for this slice; do not use SQLite
  as a competing scheduler. Add one durable portfolio workflow that reserves
  aggregate authorization before launching child workflows.
- No real worker adapters or subprocess fencing. A timeout does not establish
  that an external process stopped; a human reconciles hold before a distinct
  new approved allocation. Never turn on automatic retry of real agent
  execution. Temporal Activity delivery is not an exactly-once guarantee.
- CPU budgets are reservation/report checks, not measured CPU enforcement.
- Role labels and signals are not authenticated human approvals. Dev server
  is local and unauthenticated. Before multi-host use, design authenticated
  service access, private transport, isolated worktrees and least privilege.
- The spike accepts only synthetic evidence. Real solver validation, proof
  review and independent reproduction need explicit acceptance gates.
- The current Santa research and both supervisors continue unchanged.
  Do not run a live worker adapter without a dedicated, bounded pilot and
  operator authorization. No API billing or credential changes.
- For actual production, assess a small self-hosted Temporal service and
  PostgreSQL, operator-approved host, backups, access control and recovery.
  Do not promote the development server to a production endpoint.

## Primary references

- https://docs.temporal.io/develop/python
- https://docs.temporal.io/develop/python/workflows/message-passing
- https://docs.temporal.io/develop/python/best-practices/testing-suite
- https://docs.temporal.io/encyclopedia/retry-policies
- https://docs.temporal.io/cli/command-reference/server
- https://docs.temporal.io/self-hosted-guide
