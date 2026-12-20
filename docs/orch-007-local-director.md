# ORCH-007 — Local durable director and agent handoffs (design)

Status: **PROPOSED, R1.** Braveheart's independent challenge has been
answered in [section 11](#11-r1-response-to-the-independent-challenge),
which supersedes earlier sections where they differ. Awaiting the Director's
decision. Documentation only. Nothing here authorizes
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

## 11. R1: response to the independent challenge

Braveheart's [report](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7893864388)
and [addendum](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7893881447)
were written independently of this design and reach the same core. Each point
is answered below.

| # | Challenge | Response | Change |
|---|---|---|---|
| 1 | Make the Coordinator one run per envelope, not permanent | **Accepted, with one adaptation.** It removes `continue_as_new` and workflow patching from the pilot: a policy change becomes a new envelope and a new run. Adaptation: an unreconciled hold must not vanish when a run ends. A new envelope run **refuses to start** while the previous run reports any unreconciled hold, and it takes the previous run's ID as input so the audit links up | D1 and D2 merge into **D1′** |
| 2 | Never retry turns on quota; enforce read-only with flags | **Accepted.** Quota marks the director or reviewer `unavailable` until reset, as for workers. Retry happens only on timeout or malformed output, capped per turn and per envelope. Read-only by flags: `--tools ""`, `--permission-prompts none`, `--no-session-persistence`, empty cwd, no `--bare`. Checked in 2.1.353 `--help`: those flags exist. `--max-turns` is hidden from 2.1.353's `--help` but documented in the [CLI reference](https://code.claude.com/docs/en/cli-reference) (print mode). The Activity's wall clock is the binding limit. `--max-turns` is a secondary bound only after its `-p` behaviour is tested | D3 amended |
| 3 | Envelope delegation for fake kinds only at first | **Accepted.** The pilot's envelope allows only fake kinds. The first live kind keeps per-attempt approval until its receipts give evidence | D1′ |
| 4 | Add a latency criterion | **Accepted.** It tests the actual problem in #10 | Acceptance 5 below |
| 5 | Cut the pilot | **Accepted.** Deferred: `manual` binding, `bind`/`disable`, `answer`, any CLI beyond `status`, the `NeedsOperator` search attribute (a server-side change; use the `board` query instead), stall timer, `continue_as_new` | Pilot scope below |
| 6 | Per-kind `params` validators are the security boundary; test injection through quoted text | **Accepted.** The registry stays tiny and closed, and each validator has a closed schema | Acceptance 6 below |
| 7 | D4 fences the same host only | Agreed, as stated | none |
| — | One portfolio workflow per plan, no child workflows | **Accepted.** Under D1′ there are no per-attempt arm and approve signals left for a child v3 workflow to wait on. Attempts become Activities in the Coordinator. They reuse the v3 `permit`, `same`, `decode_receipt`, `validate` and `hold` functions, not the v3 workflow, with `activity_id` = attempt UUID and one running Activity per role, as in the portfolio spike | Section 4.3 superseded |
| — | Borrow agent-bridge's quota checkpoint pattern | **Partly.** Checkpoint at a turn boundary and mark the task pending: yes. Automatic "resume at most once": **only for director and review turns**, after the reset time. Never for worker execution, which stays hold-and-reconcile | D3 |

**Revised decisions**

| ID | Decision |
|---|---|
| D1′ | Nick approves an envelope (fake kinds only for the pilot). Approval starts one Coordinator run with a fixed workflow ID and a conflict policy that fails. The run ends on expiry, exhaustion or `pause`. A new run refuses to start over unreconciled holds |
| D3′ | Director and review turns are read-only by flags, retried only on timeout or malformed output, capped per turn and per envelope. Quota means `unavailable` until reset. Worker execution is never retried |
| D4–D7 | Unchanged. D5 (manual binding) and D6 (no Schedule) are deferred with the pilot cuts |

**Revised pilot scope:** `coord_policy.py`, the Coordinator workflow, fake
director, fake reviewer, the existing fake worker (`task_fixture` or
`claude_fake`), `pause`, `reconcile` and a read-only `status`. Estimate well
under 400 lines plus tests.

**Acceptance additions**
5. After an accepted review, the next eligible dispatch happens within about
   5 s with no operator signal and no GitHub involvement (time-skipping
   excluded, so this is measured on the dev-server run).
6. A proposal that passes the schema but was steered by quoted agent text into
   an unregistered kind or out-of-schema params is rejected by policy.
7. Two concurrent proposals for one role give exactly one dispatch.
8. Director quota is non-retryable: the role becomes `unavailable` and the
   state is visible.

**Still Nick's decisions, unchanged and not blocking the fake pilot:** whether
unattended turns may use subscription logins (Codex docs recommend API keys for
automation, which would be new spend), and measuring how bounded turns report
quota exhaustion. Both need separate live authorization.

## 12. Fake-only pilot implementation (Director decision 20:37)

Authorization: [Director decision](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7894109901).
This is fake-only engineering test authorization. It does not cover live
providers, unattended subscription use, API spend, production Temporal or merging.

**Base.** #7 merged unchanged at `8729f749b297a15f620bccf81d2d29e687b8fd8a`.
`git diff 8729f74 -- temporal_spike/task_contract.py temporal_spike/task_workflow.py worker_adapter/task_activity.py worker_adapter/task_fixture.py`
is empty.

**Files.** All new; no shared file is edited.

| File | Lines | Role |
|---|---|---|
| `temporal_spike/coord_policy.py` | 389 | Pure board, envelope, proposal, review and reconcile policy. No SDK, clock or randomness |
| `temporal_spike/coord_workflow.py` | 188 | `SantaCoordinatorV1` on queue `santa-coord-v1`: event loop, Activities, `board` query, `pause`/`resume`/`reconcile` Updates |
| `temporal_spike/coord_status.py` | 19 | Read-only `status`: prints the `board` query as JSON |
| `worker_adapter/coord_agents.py` | 129 | Fake director, test-identity agents running the v3 local fixture, fake reviewer, same-host agent lock |
| `tests/test_coord_policy.py` | 296 | 24 pure tests (always run) |
| `tests/test_coord_temporal.py` | 336 | 15 time-skipping tests (`TEMPORAL_INTEGRATION=1`) and 2 real dev-server tests (`TEMPORAL_PERSISTENCE=1`) |

The code is larger than the R1 estimate ("well under 400 lines"): 596 lines
of policy, workflow and status, plus 129 lines of fakes. Most of the excess is
the explicit closed-schema checks.

**Exact semantics (as built)**
- **One envelope run.** The start helper uses the fixed workflow ID
  `santa-coord-v1-pilot` with `REJECT_DUPLICATE`. A second start is refused
  while the run is open and after it closes (test H4/H5). There is no
  predecessor input and no automatic next envelope. **Limit:** the reuse policy
  is chosen by the client. A client that deliberately passes a different
  policy, or uses a fresh namespace, could start another run. As with v3, this
  is a convention, not a server-side authorization boundary.
- **Identities.**
  - Workflow-generated: attempt = `workflow.uuid4()`, arm = 128 bits from
    `workflow.random()`, run = the actual run ID.
  - Callers never supply attempt IDs.
  - Test-only logical agents: `fake-alpha`, `fake-beta`, `fake-gamma` (all bound
    to `local-fixture-v3`) and `fake-director`. Each has its own queue
    `santa-coord-agent-<name>-v1`.
- **Dispatch.**
  - Policy order: admission order, at most one running Activity per agent.
  - The 5 CPU-s reservation and the task are recorded in the board before the
    Activity is scheduled, in the same workflow task, without yielding.
  - Dispatch happens only if at least the 60 s worker wall plus a 20 s margin
    remains before the envelope deadline (Codex point 4).
  - Every Activity, turns included, is `maximum_attempts=1` with a 10 s
    schedule-to-start limit.
- **Turns.**
  - A director turn runs only on a new event: start, attempt outcome, review
    outcome, reconcile. The director's own admissions do not re-trigger it.
  - `max_turns` counts every director and review invocation, including failed
    ones, and is charged before scheduling.
  - A completed but malformed, stale or failed turn may be followed by a fresh
    turn, up to `max_turn_retries` consecutive failures. After that the
    director is `unavailable: failure_cap`.
  - Quota marks the role `unavailable: quota` with no retry. Timeout or
    cancellation marks it `unavailable: timeout`, which is treated as uncertain.
  - A turn that may still be running is never retried before `reconcile`.
- **Proposals** are validated against the current board (§4.2), with these choices:
  - `params` must be `{}`, because inputs come only from the v3 registry.
  - An unavailable assignee or reviewer is rejected (`assignee_unavailable`).
  - A busy but available assignee is accepted and **queued**, one attempt at a
    time.
  - Over-envelope kinds, the task cap and CPU exhaustion are **escalations**;
    the rest are rejections. All use closed codes and are logged append-only
    (last 100 of each).
  - Director `notes` and `escalations` are stored as inert text and passed to
    the next turn only as the `quoted_notes` data field.
- **Attempts.**
  - The pilot binding (`FakeAgent.attempt`) checks namespace-independent
    delivery facts: workflow type and ID, run ID, queue, activity ID equal to
    the attempt, and delivery number 1. It then rebuilds the fixture permit
    through v3 `permit()`.
  - The Coordinator validates the returned body only against the **stored**
    permit with v3 `validate`. A returned agent name that differs from the
    binding gives hold `binding_mismatch`.
  - Schedule-to-start timeout gives `not_started`, which is terminal. The role
    becomes unavailable, nothing is re-offered, and later tasks for that role
    are never dispatched.
  - Heartbeat or other timeout, cancellation, or worker quota gives a hold
    (`reconcile` or `quota`). The role is quarantined until reconciled.
- **Review.**
  - Only `reviewing` tasks (a v3 `awaiting_review` result) are reviewable.
  - The verdict must come from the assigned reviewer and match the exact
    attempt and receipt digest. Otherwise the review counts as a failed review
    turn, retried up to the cap, then the task becomes `review_missing`.
  - Review quota leaves the task in review with the reviewer unavailable.
  - The fake reviewer independently compares the answer with the registry
    answer.
- **Dependency unblock** is deterministic and in the same workflow task as
  the accepting review: all dependencies `accepted` makes a task `ready`. A
  rejected, held, missing or otherwise terminal dependency makes it `blocked`.
- **`pause`** stops new turns and dispatch only. In-flight work completes and is
  recorded, holds stay visible and reconcilable, and the run stays open while
  paused. `resume` reverses it. Both are idempotent.
- **`reconcile {target, confirmed_stopped: true}`** applies only to a held task
  or an unavailable agent. Rejected Updates leave no history event. A task
  becomes `cancelled` and frees its assignee, and its dependents stay blocked.
  Nothing is re-executed.
- **Completion.**
  - The run closes only when nothing is in flight, it isn't paused, no held
    task or uncertain role remains, and either the envelope has expired or no
    open work or director event remains.
  - Expiry stops new work. A run with a hold stays open past expiry until the
    hold is reconciled.
- **Workflow cancellation** requests cancellation of every in-flight Activity
  and waits (`WAIT_CANCELLATION_COMPLETED`). It records each one as uncertain
  and returns the board with state `cancelled`. Not covered by a test yet.
- **`board` query** returns:
  - tasks, each with its permit, result, review and reason;
  - agents (state, reason, busy);
  - reserved CPU, turns, remaining tasks/turns/CPU;
  - version and a digest of tasks, agents and reserved CPU;
  - rejections, escalations, notes;
  - `needs_operator` (holds, unavailable roles, escalation count).

  `python -m temporal_spike.coord_status [address]` prints it.

**Matrix coverage** ([v1](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7894139156),
[v1.1](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7894250341)). Each test names its rows.

| Covered by | Rows |
|---|---|
| Time-skipping tests | I1, A1, A3, A4, A5, B1, B2, B7, B8, B9, C1, C2, C3, D2, D3, D5, E1, E2, F1, F3, F4, F5, G1, G2, G3, G4, H3, H4, H5 |
| Pure tests | A2, B3, B4, B5, B6, C5, D1, D6, D7, F2, H1, H2 |
| Dev server | J1, F6, F7 |
| Every SDK test | Invariants I1 (incl. turns), I2 and I6 replay |

Not covered by a dedicated test:
- C4 (late receipt): Temporal rejects completions after a timeout, and the
  pilot does not exercise this;
- K1 as a separate export step: replay runs inline instead;
- killing a worker *process* (the crash fake stops heartbeating inside the
  worker);
- workflow cancellation.

**Commands and results** (Mac Studio, Darwin arm64; standard Python 3.15.3;
SDK Python 3.14.11 with `temporalio 1.38.0` in the existing approved venv;
cached 1.38.0 test and dev server binaries via `TEMPORAL_TEST_SERVER_DIR`;
client connections on loopback; nothing installed).

**Listener confinement was not verified.** `start_time_skipping` in SDK 1.38.0
has no bind-IP option, so its server may have listened on all interfaces.
`start_local` defaults to `127.0.0.1` with the UI off, but its actual listeners
were not inspected. Server-enabled runs are paused until a loopback-bound
variant with checked listeners exists. See the [correction on
#10](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7894367940).


```sh
python3 -m unittest tests.test_coord_policy                    # 24/24 OK
python3 -m unittest discover                                    # 200 run, OK, 59 skipped (opt-in)
python3 -m examples.demo                                        # exit 0
TEMPORAL_INTEGRATION=1 "$SDK_PY" -m unittest tests.test_coord_temporal   # 15 OK, 2 skipped (dev server)
TEMPORAL_PERSISTENCE=1 "$SDK_PY" -m unittest tests.test_coord_temporal.DevServerTests -v
    # 2 OK; J1 review->dispatch: median 0.014 s, max 0.017 s over 10 runs (target <= 5 s)
TEMPORAL_INTEGRATION=1 TEMPORAL_PERSISTENCE=1 "$SDK_PY" -m unittest discover
    # 200 run, OK, 4 skipped (ORCH_COMBINED, Codex's harness)
```

**Review R1** (Braveheart's [review](https://github.com/ntwyman/santa-orchestrator/issues/10#issuecomment-7894384695) of `8b5d717`):
1. Liveness: fixed. A paused run can now complete after expiry, because
   `finished()` ignores `pause` once expired. There is a pure test. Two
   time-skipping tests were added and **not yet run** (server runs are paused):
   pause then expiry, and workflow cancellation.
2. **Stale-turn semantics, as built:** a turn is stale only if it does not echo
   the `turn_id` and `snapshot_version` it was given. A board that moved on
   during the turn does not make it stale, because every proposal is re-checked
   against the live board. This amends §4.1's "discarded if `snapshot_version`
   is no longer current", which could starve the director on a busy board.
3. Coverage: as listed above. Cancellation now has a test, not yet run.
4. Nit, deferred: a run whose director is unavailable still ends `done`. The
   reason shows in `needs_operator`.

**Not claimed:**
- exactly-once process execution: the tests show no duplicate *dispatch*;
- authenticated roles: signals, Updates and agent names are assertions on an
  unauthenticated local server;
- cross-host fencing: the agent lock is same-host only;
- CPU metering;
- any behaviour of real CLIs, subscription logins or quota reporting.
