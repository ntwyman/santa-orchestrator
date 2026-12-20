# ORCH-007 — Local durable director and agent handoffs (design)

Status: **PROPOSED, pending independent challenge** (Braveheart, #10) and the
Director's decision. Documentation only. Nothing here authorizes
implementation, installs, provider calls, watcher or service changes, or merges.
Author: Bauhaus, 2026-12-20. Base: main `0f48e8e`. Allocation: [#10](https://github.com/ntwyman/santa-orchestrator/issues/10).

## 1. Problem and minimum scope

The current handoff loop is: an agent posts on GitHub, a watcher or scheduled
review notices it some time later, and often a human prompts the next agent.
Agents sit idle and the cycle depends on chat sessions staying alive.

The goal is one unattended, inspectable cycle that survives any session ending:

> director turn → allocation → worker attempt → receipt → independent review → dependent task unblocked

The minimum first slice is **all local on the Mac Studio, fake agents only**.
Out of scope: a general agent platform, a second scheduler or queue, remote
workers (ORCH-006 is deferred), live provider calls, and research.

## 2. Recommendation in one paragraph

Add **one long-lived Temporal workflow, the Coordinator**, that holds the
project board: tasks, role bindings, budgets and holds. It is the single
dispatch and authorization point that [the portfolio
spike](temporal-portfolio.md) says is still missing. The director is **not a
running session**. The Coordinator invokes a **bounded, stateless director turn**
as an Activity only when something actionable has happened. The turn returns
structured JSON proposals, and deterministic policy code in the workflow
validates them. Each accepted task runs as a **child workflow built on the
existing v3 contract** (`task_contract.permit`/`validate`/`hold`), on the
assigned agent's own task queue, with `maximum_attempts=1`. Review is a second
bounded turn by a different role, also validated deterministically. Anything
uncertain becomes a hold that an operator reconciles. No GitHub polling sits in
the control path, nothing injects into an interactive CLI, and no new service or
database is added.

## 3. Roles and resources are separate records

| Concept | What it is | Example | Where it lives |
|---|---|---|---|
| Logical agent | Identity, capabilities, reviewer eligibility | `Bauhaus`: design, review | Coordinator registry (versioned, operator-edited) |
| Runtime binding | How the role is executed right now | `fake`, `claude-cli 2.1.353 -p`, `codex exec 0.179.0`, or `manual` (an interactive session) | Registry entry; one binding per role at a time |
| CLI host | Machine and OS user holding the provider login | Mac Studio, Nick's user | Registry entry (host label only, no paths or secrets) |
| Workspace | Where an attempt runs | Fresh clone or `git worktree` per attempt, under the agent's private root | Created by the adapter, named by attempt UUID |
| Compute | CPU and wall reservation (a label, not a meter) | 5 CPU-s, 60 s wall | Permit, as in v3 |

A role can be moved to a new runtime or host by editing its binding. History
and identity stay the same. This is how this morning's migration would have
worked without checkpoints.

## 4. The cycle

```
            ┌──────────── Coordinator workflow (singleton ID santa-coord-v1) ────────────┐
 operator ─▶│ envelope · registry · board · holds · audit (Temporal history)             │
 (Update)   │                                                                            │
            │ actionable event? ──▶ DirectorTurn activity (read-only, JSON out)          │
            │        ▲                         │ proposals                               │
            │        │                         ▼                                         │
            │        │              policy.validate (deterministic, in-workflow)         │
            │        │                         │ accepted tasks                          │
            │        │                         ▼                                         │
            │        │      child: Attempt workflow (v3 permit) ──▶ agent queue ──▶ adapter
            │        │                         │ receipt (v3 decode/validate)            │
            │        │                         ▼                                         │
            │        │              ReviewTurn activity (distinct role, JSON out)        │
            │        │                         │ validate disposition vs receipt_sha256  │
            │        └──── accepted / rejected / hold ──▶ unblock dependents ────────────┘
            └────────────────────────────────────────────────────────────────────────────┘
```

**Actionable events:** a receipt or hold arrives; a review disposition or review
timeout; a dependency becomes eligible; an operator message; an agent becomes
available again; a stall timer (for example 6 h with no progress and open
work) to catch anything missed. With no actionable event there is no director
turn and no spend. This answers the challenge brief's question: **a continuously
running director session is not needed.**

### 4.1 Director turn

- **Invocation.** A Temporal Activity on the director's queue. The adapter runs
  one bounded non-interactive CLI call (`claude -p … --output-format json
  --json-schema …` or `codex exec … --output-schema …`) in an empty scratch
  directory, with write and shell tools disallowed. In the pilot it calls a
  deterministic fake.
- **Trusted inputs only:** a snapshot the Coordinator builds deterministically.
  It holds board state, events since the last turn, remaining envelope, role
  availability, the registry of allowed task kinds, and `snapshot_version`. No
  raw GitHub text, issue bodies or model output from other agents goes in as
  instructions. Free text from agents is passed only as quoted, bounded data
  fields.
- **Structured output** (JSON Schema, closed keys):
  `turn_id`, `snapshot_version`, `proposals[]` (each: new `task_id`, registered
  `kind`, `params`, `assignee`, `reviewer`, `depends_on[]`, `cpu_s`, `wall_s`),
  `escalations[]` (questions for the operator), `notes` (bounded text, display
  only).
- **Retry-safe by construction.** A director turn has no side effects, because
  it has no write tools and its output only becomes real after validation. So a
  failed, timed-out or quota-limited turn **may** be retried with bounded
  backoff (for example 3 attempts, then `director_unavailable`). Output is
  applied once, keyed by `turn_id`. It is discarded if `snapshot_version` is no
  longer current. This is the only place a model call is retried, and only
  because it is an observation.

### 4.2 Deterministic authorization (policy, not a model)

Workflow code accepts a proposal only if all of these hold:
1. `kind` is in the registry and `params` pass that kind's validator. Unknown
   kinds or versions are rejected, as in v3.
2. The `assignee` binding is enabled, has the capability, is `available`, and
   holds no running attempt (one attempt per role).
3. The `reviewer` is a different logical agent from the assignee. Preferred:
   a different provider, which is policy-configurable.
4. `depends_on` refers only to existing tasks, with no cycles. The task stays
   `blocked` until every dependency is `accepted`. A rejected or held dependency
   blocks it.
5. CPU, wall, task-count and per-turn limits fit the **operator envelope**: a
   signed-off record with allowed kinds, a maximum number of tasks, total
   reserved CPU, and an expiry. Reservations are never refunded or renewed
   automatically, as in v3 and the portfolio spike.
6. `task_id` is new, and specs are immutable (a revision is a new ID).

A rejected proposal is recorded with a closed reason code and shown to the next
director turn. A proposal that is valid except for exceeding the envelope
becomes an **operator escalation**. This is the only routine point that needs a
human, and it is a real approval.

**Pending decision D1:** today v3 requires operator `arm` and `approve` signals
per attempt. In this design the operator approves the envelope, and the
Coordinator issues each attempt's permit within it. That **delegates per-attempt
approval to the envelope**. The alternative keeps per-attempt approval, which
puts the operator back in every cycle.

### 4.3 Worker attempt

- A child workflow per task attempt, with a fresh UUIDv4 attempt ID as
  workflow ID and the ID-conflict policy set to fail. Dispatch happens once, and
  a duplicate start is refused by Temporal.
- One Activity on the assignee's **own task queue** (`agent-<name>-v1`), with
  `maximum_attempts=1`, schedule-to-start, start-to-close and heartbeat timeouts,
  and the existing adapter (fixture, `claude_local`, or the native Codex bridge)
  in a fresh per-attempt workspace.
- The receipt is decoded and validated against the original permit with the
  v3 `decode_receipt` and `validate`. Every non-success becomes a v3 hold with
  its closed reason.

### 4.4 Review turn

- A bounded turn for the reviewer role, with read-only tools, the task spec,
  the receipt and evidence references as data. Output: `{attempt,
  receipt_sha256, disposition: accept|reject, reason_code, notes}`.
- Accepted only if the attempt, digest and reviewer binding match exactly. This
  is the same check the v3 `reviewer` signal makes today.
- **Malformed or missing review:** the turn may be retried up to its bound
  (review is an observation). After that the task goes to
  `review_missing`, the director sees it, and it may propose a **different
  reviewer**. The attempt is never re-executed.

### 4.5 Dependent unblock

This is pure workflow logic. When a task is accepted, every task whose
dependencies are now all accepted becomes eligible. Pre-planned dependent tasks
dispatch without a director turn if they are still inside the envelope.
Otherwise the eligibility event triggers a turn.

## 5. Availability, acknowledgement and recovery

| Situation | Detection | Coordinator response | Automatic? |
|---|---|---|---|
| Worker never picks up | schedule-to-start timeout (the task was never delivered) | Attempt `not_started`. Role marked `unavailable`. Director may propose a **new** attempt, possibly to another role | Yes for marking; the new attempt comes via policy |
| Worker ack | First heartbeat with the worker's identity, checked against the registered binding | Mismatch leads to hold `binding_mismatch` | Yes |
| Worker quota | Adapter hold with `provider_reason` quota | Attempt held. Role `unavailable` until operator-set or provider-hinted time. No retry of that attempt | Hold yes, retry never |
| Worker crash, host reboot | Heartbeat timeout; Temporal persists the Coordinator | Hold `reconcile`. Operator runs the adapter's read-only `inspect` on the attempt and records `confirmed_stopped` before any new attempt | Reconcile is manual |
| Director quota, failure, timeout | Activity failure | Bounded retry (section 4.1), then `director_unavailable` alert. Board keeps running pre-planned work | Yes, bounded |
| Malformed director output | Schema or policy failure | Turn rejected with reasons, counted as a director failure. Repeated failures alert | Yes |
| Stale or duplicate handoff | `snapshot_version` mismatch, repeated `turn_id` or `task_id`, duplicate child ID | Ignored and recorded | Yes |
| Interrupted interactive session (manual binding) | Handoff unacknowledged past a deadline | Role `unavailable`, operator alert | Alert only |
| Coordinator history grows | Event count threshold | `continue_as_new` carrying the board | Yes |

**No duplicate role holders.** There is one binding per role in the registry,
and one task queue per role. Temporal cannot limit a queue to one poller, so
(a) each worker process takes an exclusive OS lock in its agent root and
refuses to start if the lock is held (same-host only, stated honestly). (b) The
Coordinator checks each attempt's worker identity against the binding. (c) A
`manual` binding means an interactive session holds the role, and no automated
worker may poll for it. Switching a binding is an operator Update that is
refused while the role has an unreconciled attempt.

## 6. Interactive sessions versus bounded CLI calls

| Option | Fit | Problem |
|---|---|---|
| Keep long-lived interactive sessions plus watchers (today) | Context stays in the chat | Idle gaps, quota and session death break the chain, no durable state, automation cannot inject a prompt (stated in santai `director_watch.md`) |
| `--resume` a session non-interactively | Reuses context | Unsafe if the interactive session is still open (two writers). Session files are local runtime state, not a durable record |
| **Fresh bounded call per turn (proposed)** | Durable state lives in Temporal and the repository, so each turn is stateless and restartable. Same subscription login as the CLI | Each turn re-reads context, so prompts must carry a compact snapshot. Non-interactive auth, quota signals and flags must be verified per CLI version. ORCH-003 and ORCH-005 already cover Claude |

Interactive sessions remain useful for design work like this. They participate
through a `manual` binding: the Coordinator shows the handoff, and the session
submits its receipt through the operator CLI.

Notes from help-only inspection (not tested): Claude Code 2.1.353 offers
`-p`, `--output-format json`, `--json-schema`, `--no-session-persistence`,
`--permission-mode` and `--disallowedTools`. `--bare` skips keychain reads, so
it is likely **incompatible with subscription login**: avoid it until tested.
`--max-budget-usd` applies to API billing, not subscription quota. Codex CLI
0.179.0 offers `codex exec` with `--json`, `--output-schema`, `--ephemeral`,
`--sandbox` and `exec resume`.

## 7. Operator visibility and control

- **See:** Temporal UI (already deployed locally) shows the Coordinator, each
  attempt and its history. A `board` query, plus a read-only
  `python3 -m orchestrator.coord status`, print tasks, roles, holds, envelope
  and alerts. A search attribute `NeedsOperator=true` gives one filter for
  everything waiting on Nick.
- **Act**, all as Temporal Updates (validated and acknowledged synchronously),
  from one small CLI:
  - `approve-envelope`, `pause` (stops new turns and dispatch), `resume`;
  - `bind ROLE RUNTIME`, `disable ROLE`;
  - `reconcile ATTEMPT --confirmed-stopped cancel|requeue`;
  - `answer ESCALATION`.
- **Stop everything:** `pause`. Terminating the Coordinator is the last resort;
  its history remains.
- **Publication:** an optional later Activity mirrors key events to GitHub for
  people. It is output only and never read back as control. Not in the pilot.

## 8. Fake-only pilot (proposed, not authorized)

**Build** (estimate 400–600 lines plus tests; standard library plus the
already pinned `temporalio 1.38.0`; no new dependency):
- `temporal_spike/coord_policy.py`: pure validation (section 4.2), unit-testable without the SDK.
- `temporal_spike/coord_workflow.py`: Coordinator, with the v3 attempt as a child workflow (v3 files unchanged).
- `worker_adapter/fake_turns.py`: deterministic fake director and reviewer, with
  scenarios for valid, malformed, quota, timeout, over-envelope, duplicate,
  stale snapshot and wrong digest.
- `tests/test_coord_policy.py` (always runs) and `tests/test_coord_temporal.py` (opt-in, `TEMPORAL_INTEGRATION=1`, time-skipping plus one full dev-server restart, the existing patterns).

**Acceptance evidence**, mapped to #10:
1. The fake director sees a receipt event, proposes one valid task, policy
   accepts it, and it dispatches once. Starting the same child ID twice is refused.
2. The fake worker returns a v3 receipt. A distinct fake reviewer accepts it with
   the matching digest. The dependent task unblocks and runs **without any
   operator signal**.
3. Each fault is injected separately:
   - director quota and timeout give a bounded retry, then an alert;
   - malformed director output is rejected;
   - a stale or duplicate turn is ignored;
   - an over-envelope proposal becomes an escalation;
   - an inactive worker gives `not_started`;
   - a worker crash mid-attempt gives hold `reconcile` and no new attempt until
     reconciled;
   - a wrong reviewer, wrong digest or missing review gives `review_missing`;
   - a binding mismatch is held;
   - Coordinator restart and replay preserve the board.
4. In every fault case: zero duplicate dispatch, a visible `NeedsOperator`
   state for real blockers only, and v1, v2 and v3 tests unchanged and passing.

**Falsifiers.** Any of these would send the design back for revision: a single
case of a second execution of one attempt; an unsafe state reachable without an
operator; a replay non-determinism error; or a Coordinator that cannot be
expressed without its own persistence outside Temporal.

## 9. Build versus adopt, and what not to build

| Alternative | Verdict (to be tested by the challenger) |
|---|---|
| Do nothing; tune watcher intervals | Cheapest, but it does not remove the idle gaps or session-lifetime dependence that #10 describes |
| GitHub Actions on issue events plus CLI | Event-driven, but needs runners holding subscription logins on the Mac Studio, splits state between GitHub and Temporal, and uses public text as the control path |
| Temporal Schedule to a short director workflow | Viable. Workflow timers inside the Coordinator already cover the stall check, so a Schedule adds a component. Drop-in later (overlap SKIP) if the Director wants a fixed cadence |
| Temporal Claude Agent SDK / OpenAI Agents SDK integrations (AC-001) | Worth the challenger's evaluation. They likely need API-key auth rather than subscription login, and they repeat interrupted turns, which is fine for director and review turns but not for worker execution |
| LangGraph or another agent framework | Reasoning-loop tooling, not operational authorization (docs/architecture.md). Not needed |
| **Coordinator on existing Temporal (proposed)** | Reuses the deployed engine, the v3 contract and the adapters. New code is policy plus one workflow |

**Do not build:** a second scheduler, queue or database; a GitHub poller in the
control path; a continuously running director chat; prompt injection into
interactive sessions; custom authentication; a general agent platform; remote
transport; a Schedule unless the Director asks for one; automatic retry of any
worker execution.

## 10. Decisions pending challenge and Director

| ID | Proposed decision | Reversal cost |
|---|---|---|
| D1 | The operator approves an envelope. The Coordinator issues per-attempt permits within it | Low: re-enable per-attempt signals |
| D2 | One singleton Coordinator workflow is the authorization boundary (replacing one-portfolio-at-a-time) | Medium |
| D3 | Director and review turns are stateless, bounded, read-only and retry-limited. Worker attempts are never retried | Low |
| D4 | One task queue and one binding per logical agent; OS lock plus identity check against duplicates | Low |
| D5 | Interactive sessions join through a `manual` binding, never by injection | Low |
| D6 | No Temporal Schedule in the pilot | Trivial |
| D7 | GitHub is publication-only, not control | Medium: changes human habits |

**Revisit triggers:** a second host joins (reopen ORCH-006); more than one
project is coordinated; history size forces frequent continue-as-new; or the
pilot hits a falsifier.

**Unresolved gaps:** signals and Updates are unauthenticated on the local dev
server, so roles are assertions (same as v3). Same-host locks do not fence
another host. Non-interactive subscription auth and quota signalling for
director and review turns are verified only for Claude's worker contract. CPU
remains a reservation label.
