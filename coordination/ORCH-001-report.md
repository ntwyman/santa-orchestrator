# ORCH-001 engineering handoff

2026-12-20 · [Allocation](ORCH-001.md) · [Operator procedure and threat model](../docs/native-codex-v2.md)

Branch `orch/001-native-codex-worker` from e8751f0. Work took place in
a separate checkout. RD-009 stayed paused. Neither solver checkout,
the prior pilot receipt, nor the running Temporal deployment was used
or changed. No real provider process, model call or background worker
was started. No live test is authorized by this report.

## Decisions

1. Keep scheduling, approval, timers and review in [Temporal](../temporal_spike/native_workflow.py).
   The [policy](../temporal_spike/native_policy.py) imports no SDK.
   A fixed workflow ID plus a run-bound permit prevents an approval from
   one run authorizing another. Worker registration and queue checks live
   outside replayable decisions. The local explicit opt-in is separate
   from the claimed signal role.
2. Keep the task and command local. The [native adapter](../worker_adapter/native_temporal.py)
   verifies delivery metadata, requests heartbeats and propagates cancellation
   to a stop flag. The [bridge](../worker_adapter/native_bridge.py) defaults
   to a packaged Python child with no login environment. Only the explicit
   Mac command arms the provider for one run. Both paths share the previous
   pilot's reservation, capture, parsing and sanitized receipt primitives.
3. One synced directory per attempt fences same-root duplicates including
   restarts. Temporal delivery count never changes the key. No retry on
   cancellation, worker loss, provider errors or uncertain publication.
   An approval timeout, review timeout or failed activity results in hold.
   The receipt records execution. A separate reviewer decides transport
   acceptance. There is no mathematical certification step here.

## Engineering findings

- Four baseline timeout and cleanup tests errored on Darwin arm64. After
  TERM, KILL could return EPERM for an exited leader. The runner now checks
  the direct child and re-raises if still running. It cannot prove that
  descendants stopped.
- The missing-worker test needed to wait for the actual 30-second queue
  deadline. The original 15-second harness wait expired first. Increasing
  the harness allowance left the workflow deadline unchanged.
- A fresh worker recovered review state, but explicit history replay initially
  failed because the SDK replayer uses a different queue. Moving the queue
  check into the host's pre-arm description check fixed replay.
- Standard discovery without the SDK caught an optional-import error in a
  test default argument. The policy constant now imports independently.

## Final checks

Status **READY_FOR_DIRECTOR_REVIEW**. Darwin arm64, standard Python 3.15.3.
The optional suite used Python 3.14.11 with the repository's pinned
temporalio 1.38.0 in an isolated virtual environment. Run from the root.

| Command | Result |
|---|---|
| `python3 -m unittest discover -v` | 107 discovered, 78 passed, 29 opt-in skips, 5.794 s |
| `python3 -m examples.demo` | PASS, two synthetic tasks accepted, dependency and restart checks passed |
| `TEMPORAL_INTEGRATION=1 TEMPORAL_PERSISTENCE=1 TEMPORAL_TEST_SERVER_DIR=/private/tmp/orch-001-testserver .venv/bin/python -m unittest discover -v` | 107 passed, zero skips, 51.041 s |

The SDK downloaded disposable test binaries. Its time-skipping server warned
that it did not advertise guaranteed heartbeat-detail preservation on failure.
No fence or recovery decision depends on heartbeat details. The existing
persistence test restarted a separate SDK development server on temporary
SQLite storage. The v2 tests restarted workers and replayed history on the
isolated test server. No test contacted the deployed loopback service.

[Bridge tests](../tests/test_native_bridge.py) exercise actual fake child
processes, interruption after spawn, racing and restarted deliveries, denied
input, bounded output, timeout, tools, quota, malformed responses and review.
[Temporal tests](../tests/test_native_temporal.py) check the activity count and
retry policy in history, cancellation of a sleeping child with confirmed
direct-child reaping, denial, deadlines, wrong delivery, restart during
review and deterministic replay. A crash marker was tested locally. Host
power loss, real quota, provider sandbox enforcement, remote authentication
and end-to-end native service recovery have not been demonstrated.

## Director decisions requested

- Is one trusted Mac account, one private root, one pinned run and locally
  asserted reviewer identity acceptable for the first transport test?
  Otherwise defer until authenticated delivery and review are available.
- Is the existing prompt and CLI restriction plus fail-closed event check
  sufficient for this fixed arithmetic task? It cannot prevent all tool use.
- Confirm the independent human reviewer, reconciliation owner and whether
  Nick should authorize a single CLI launch under the documented limits.
  No automatic next task or live launch follows PR creation.

## 2026-12-20 · ORCH-001-R1 · READY_FOR_DIRECTOR_REVIEW

This revision supersedes the initial review questions above. The Director
conditionally accepts a single trusted account for this arithmetic probe.
Nick owns operation and reconciliation. Director review of the evidence
precedes Nick's acceptance. Roles remain unauthenticated. The restrictions
and event checks are scoped only to this smoke test.

- M1 adds a fresh local arm ID, separate approval and matching local bridge
  check. A prior signal blocks arming. Tests inject a queued approval and
  another after the history snapshot, and verify zero activity schedules.
- M2 binds successes and closed hold codes to the armed permit. The pure
  workflow checks bounded metadata and reconstructs the receipt digest.
  Local review also requires exact file bytes. A failed publication holds.
- Recovery replays only control work after validating a single completion.
  Tests guard against subprocess launch and live authorization, check worker
  registration, corrupt the receipt and replay the recovered workflow.
  Ordinary serving refuses any existing marker. Concurrent reservation
  losers now report already_reserved.
- Keep CLI help inside the reservation to preserve the fence before any CLI
  subprocess. A failed preflight may consume the attempt. No automatic retry.
  Cancellation can overlap successful exit. Preserve both records and
  reconcile manually. Export history before retention expiry as documented.

Reproduced using the commands in the linked operator procedure. Standard
discovery ran 118 in 5.915 s, OK (34 skipped). The demo passed with two
accepted synthetic tasks and 14 audit events. With TEMPORAL_INTEGRATION=1,
TEMPORAL_PERSISTENCE=1 and TEMPORAL_TEST_SERVER_DIR pointing at cached
isolated binaries, full discovery ran 118 in 52.425 s, OK. The test server
warned that heartbeat details might be lost on failure. No decision relies
on retained heartbeat details. git diff --check passed.

Pending Bauhaus re-review of this revision and Director disposition.
No live authorization, merge, deployment change or solver work.
