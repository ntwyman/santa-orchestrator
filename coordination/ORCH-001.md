# ORCH-001 — Native Codex worker integration

**Owner:** Codex (engineering). **Director:** ChatGPT. **Operator:** Nick.
**Status:** allocated for implementation and offline/synthetic tests only.
**Research:** RD-009 remains paused; neither Santa solver repository is in scope.

## Starting point

* Mac Studio (Apple Silicon): native Codex 0.179.0, ChatGPT login, Docker-hosted
  Temporal/PostgreSQL/UI/controller. The local endpoint is 127.0.0.1:17233.
* The isolated Docker pilot reached accepted state after the operator's restart
  exercise. Health-check fix bc7f644 is already on main.
* Local real Codex pilot codex-readonly-v1 reached awaiting_review, answer 42,
  return code 0, 3.843 seconds, input tokens 10124 (8064 cached), output tokens 9.
  This is evidence of local transport only, not a real Temporal-controlled job.
* Read AGENTS.md, deployment/README.md, docs/worker-adapter.md,
  docs/codex-pilot.md, temporal_spike/ and worker_adapter/ before changing code.

## Outcome

Build a small deterministic Temporal workflow plus native worker bridge
for a **new** one-shot, fixed-task Codex transport pilot. Keep the current
synthetic deployment and SQL reference model intact. The actual real
provider path must be disabled by default and must remain uninvoked in this
allocation. Deliver an integration test using an actual controlled fake
subprocess through the same bridge; document a separately approved Mac test.

## Required engineering gates

1. Use new versioned workflow/activity/task queue names. Never consume
   the existing synthetic queues as a live worker. Keep Temporal as the
   durable scheduler; do not invent another scheduling engine.
2. Native macOS worker connects to the published loopback endpoint. Do not
   expose Temporal or PostgreSQL to the LAN or change existing Docker services.
   Document that local unauthenticated endpoints trust the local operator;
   no production/remote worker security claim.
3. Design a deterministic approval gate and a uniquely scoped one-shot
   permit, with a fixed task, attempt ID, wall limit and expected worker.
   A workflow signal's asserted role is NOT authentication. Real invocation
   requires separate local operator opt-in; no task-supplied commands,
   credentials, arbitrary paths, prompts or sandbox escalation.
4. Preserve explicit read-only sandbox, no tools, isolated temporary
   workspace, existing local authentication, bounded capture and safe receipt
   metadata. Keep the prior pilot's receipt intact; do not recycle its marker.
   Provider invocations must never occur during automated tests.
5. No automatic activity retry or ambiguous re-launch. Stable attempt
   identity independent of delivery count; durable exclusive reservation
   before spawn, receipt and reconciliation after failure. Demonstrate
   duplicate delivery on the same native host, even after worker restart.
   Describe what is not fenced across multiple hosts. Until globally fenced,
   enforce/document exactly one authorized native worker and state directory.
6. Handle cancellation, timeout, quota-like failures and malformed output as
   hold/reconcile, not successful execution. Exercise actual child termination
   and persistent reservation. Never claim process-tree termination or
   CPU/provider spend enforcement beyond measured capabilities.
7. Record result and usage and require independent/manual review; never
   treat a model result as scientific proof. Temporal history must contain
   enough sanitized metadata to inspect approval, result and disposition.
8. Tests: pure policy, fake subprocess success, approval denial/no launch,
   duplicate delivery, crash/restart ambiguity, cancellation/timeout,
   quota/nonzero/malformed result, and review gate. A restart while awaiting
   review must not launch another process. Run full existing standard library
   suite and opt-in Temporal integration tests where available. Clearly state
   anything untested; no live model calls or deployment changes.

## Workflow and handoff

- Work in a separate checkout of ntwyman/santa-orchestrator; branch
  `orch/001-native-codex-worker`. Do not modify ntwyman/santa,
  ntwyman/santai, running solver processes, existing receipt files or research
  supervisor.
- Prefer a narrow implementation reusing existing policy and subprocess
  primitives. Follow repo instructions; if a gate cannot be met in scope,
  stop and report rather than silently weakening it.
- Commit the engineering changes and open a PR against main. Include a
  report with tests/commands/results, known limitations, threat model,
  deployment/test instructions, and specific questions for director review.
  Link ORCH-001. Do not merge, start a new background worker or run the
  real provider integration without explicit operator approval.
- At a stopping point, push work and post a clear PR status:
  READY_FOR_DIRECTOR_REVIEW or BLOCKED (with precise blocker).
  If PR creation is unavailable, push branch and report its head SHA and
  compare URL. No further autonomous task selection.
