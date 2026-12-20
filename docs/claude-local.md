# Local Claude Code adapter (ORCH-005, fake-only)

Status: READY_FOR_DIRECTOR_REVIEW (revision R1, answering the Director's
review of `7628a59`; the shared v3 interface is still pending from ORCH-004). Allocation: [ORCH-005](../coordination/ORCH-004-006.md),
issue #3. Author: Braveheart, 2026-12-20.

Code: `worker_adapter/claude_local.py` (adapter), `worker_adapter/claude_fake.py`
(SYNTHETIC CLI stand-in), `tests/test_claude_local.py`. It builds on the merged
ORCH-003 contract (`claude_contract.py`, [contract doc](claude-adapter-contract.md))
and the reviewed ORCH-001 runner primitives (`_capture`, `_stop_group`,
`_write_json`). No shared file is modified.

**No provider was contacted.** The live entry point
`ClaudeLocalAdapter.authorized_mac` always raises, `LIVE_ENABLED` is false, and
the module contains no code that resolves a real `claude` executable. Every
test spawns only `claude_fake.py`.

## What one execution does

1. **Authorization** (`execute(request, cancelled)`). The request must equal,
   key for key and type for type, the authorization the adapter built at
   construction: attempt, run UUID, 128-bit arm nonce, task name, task
   digest, worker label, 60 s wall limit and the simulation flag. The run ID
   must be a canonical, non-nil UUID. A missing request holds as
   `not_authorized`, any difference as `authorization_mismatch`, and a state
   root that isn't private as `unsafe_state_root`. None of these reserves or
   spawns anything, so they carry no receipt.
2. **Task digest.** SHA-256 over the canonical task spec: the full ORCH-003
   argv tail (fixed prompt and JSON schema included), the environment key set,
   expected answer, wall and capture limits, and the minimum CLI version. Any
   change to the contract changes the digest, so an old authorization no longer
   matches.
3. **Reservation.** Exclusive `mkdir` of `<root>/<attempt>` (mode 0700, root
   fsynced) **before** any process starts, including `--version`/`--help`. The
   root must be operator-owned and not group- or world-accessible. An existing
   directory, with or without a status file, holds as `already_reserved` and is
   never read, changed or deleted. The live root is a distinct
   `~/.santa-orchestrator-claude-local-v1`, apart from both Codex roots.
4. **Preflight.** `--version` and `--help` in an empty temporary working
   directory, each capped at 5 s and 256 KiB **inside one shared wall
   deadline** that also covers the main run, so the whole execution never
   exceeds 60 s plus cleanup. Cancellation is checked before each spawn.
   Preflight is, judged by `claude_contract.preflight`: at least
   version 2.1.259 and all 11 required flags, with no fallback. Failure holds as
   `preflight_version_below_minimum`, `preflight_required_flags_missing` or
   `cli_help_failed` (or `wall_timeout` / `cancelled` / `cleanup_overrun`),
   without starting the real run.
5. **Run.** The exact ORCH-003 argv with the reduced `contract_env()`
   environment (no API key, OAuth token, base URL or config override; any
   ambient key is dropped). New session and process group, stdin closed,
   empty temporary cwd. Capture is bounded to 256 KiB combined and to the wall
   limit. On timeout, overflow or cancellation, SIGTERM then SIGKILL go to the
   group. If the direct child isn't reaped, or the run outlives the deadline
   by more than a 2 s cleanup allowance, the receipt sets
   `cleanup_overrun: true`. It never claims the whole process tree stopped.
6. **Parse.** `claude_contract.interpret` fails closed (closed reason codes,
   never raises). Success requires `structured_output == {"answer": 42}`.
7. **Receipt.** `status.json` is replaced atomically through every state
   (`reserved`, `running`, `awaiting_review` or `hold`), written with sorted
   keys. It holds the authorization, preflight verdict (version and problems
   only), execution metadata (elapsed, return code, direct-child reaping,
   `process_tree_proven_stopped: false`, stream byte counts and SHA-256), the
   checked result, a static guarantees table, a count of unknown top-level
   result fields, and `security_fields_verified`. It **never** holds stdout or
   stderr text, model text, session IDs, paths or environment values.
8. **Summary.** `execute` returns `{authorization, state, reason,
   receipt_sha256, result}`. A storage fault after reservation holds as
   `storage_failure`, and a failure to re-read the finished receipt as
   `receipt_read_failed`. In both cases the reservation directory and whatever
   it holds are left in place.
9. **Verification.** `verify_receipt(root, summary)` first checks the summary
   shape and re-derives the authorization from its own identity fields. The
   attempt must be one of the two closed names, so a traversal, absolute or
   malformed name raises **before any path is built**. Only then does it
   re-read the receipt (no symlinks, single link, owner-only, ≤ 16 KiB) and
   compare digest and content. Every failure raises `RunnerError`; reconcile
   manually.

## Unverified is not verified

The CLI's json output doesn't document `num_turns`, `permission_denials` or
`type`. When the parser doesn't see them, it lists them under
`result.unverified`, and the receipt sets `security_fields_verified: false`.
The run still reaches `awaiting_review`, because a human reviews every run,
but the receipt never implies that one turn or no tool use was observed.
Present but malformed fields hold the run. Unknown fields (the real CLI adds
several) are ignored for validation, counted, and never copied.

## Guarantees (static in every receipt)

| Claim | Value | Why |
|---|---|---|
| `tools_removed_by_cli_flags` | true | `--tools ""`, `--restricted`, `--safe-mode`, `--strict-mcp-config`: enforced inside the CLI process, trusted, not verified by us |
| `os_sandbox` | false | no OS-level sandbox; the CLI runs as the operator |
| `egress_limited` | false | nothing restricts network access |
| `process_tree_proven_stopped` | false | group signals don't reach processes that left the group |
| `budget_ceiling_guaranteed` | false | `--max-budget-usd` is a client-side estimate the docs say can be exceeded |
| `exactly_once_provider_request` | false | one CLI launch may make several requests; a lost acknowledgement can't be resolved locally |
| `cross_host_fencing` | false | the reservation directory fences one host and one home directory only |

The subscription-login rationale from ORCH-003 is unchanged: no `--bare`, no
key supplied, no settings changed.

## Recovery

- **Duplicate or replayed delivery**: `already_reserved`, nothing spawned, the
  original receipt untouched (tested).
- **Adapter crash mid-run**: the group is signalled, the exception propagates,
  and the receipt stays `running` for manual reconciliation. A later delivery
  gets `already_reserved` (tested by raising inside the cancellation callback).
- **Cancellation**: before launch, a hold with no run; during a run, the group
  is stopped and the run held as `cancelled` (both tested).
- Never delete a reservation, retry a held attempt or infer termination from a
  timeout. A recorded PID may be stale.

## Tests

Darwin arm64, Python 3.15.3, base `37e797b`:

    python3 -m unittest tests.test_claude_local -v   # 31 tests, all pass
    python3 -m unittest discover -v                   # full suite: see the PR
    python3 -m examples.demo

The fake CLI checks that it received exactly the contract argv, the reduced
environment (traffic switch set, no API key or OAuth token) and an empty cwd,
otherwise it exits 2. Covered: success; minimal documented fields (unverified);
unknown fields; refusal; quota; auth; quota warning on stderr; tool denial;
wrong answer; malformed optional field; malformed and oversized output; SIGTERM
exit 143; SIGSEGV crash; nonexistent scenario; hang and orphaned descendant
(timeout, group stop); old version and missing flag (preflight blocks the
run); argv drift; missing, mismatched (10 variants) and replayed
authorization; bad identities; interrupted reservations with and without a
status file; cancellation before and during the run; adapter crash; receipt and
summary tampering (6 variants); symlinked and group-readable receipts; shared
state root; live entry disabled.

R1 added: nil and non-string run IDs; cancellation before `--version` and
between `--version` and `--help`; one shared deadline (a 3 s `--help` under a
1 s wall holds as `wall_timeout` within 2.5 s); cleanup overrun; storage faults
on the reservation write and on the running write (child stopped); post-run
receipt read failure; path safety (7 unsafe attempt names and 4 malformed
authorizations raise with `os.open` and `Path.lstat` patched to fail, plus a
control showing a valid summary does reach them); malformed summaries.

## ORCH-004 integration plan

Codex's proposed seam (issue #5) differs from this adapter in shape, not in
substance:

| ORCH-004 proposal | This adapter | Plan |
|---|---|---|
| `task: {version: 3, kind, input_sha256}` | `task` string + `task_digest` over the provider spec | map `kind: "multiply"`, input `[6, 7]` to this fixed task; hold any other kind as unsupported. Director decision: the provider-spec digest goes in the permit (`worker_spec_sha256`) |
| permit adds `capture_bytes`, `reserved_cpu_seconds` | fixed 256 KiB, no CPU reservation | adopt both; check `capture_bytes` equals 262144 |
| no `simulated` field | `simulated` in the authorization | Director decision: explicit `simulated` in the permit |
| success `{permit, state, answer, execution, receipt_sha256}` | adds `result` | Director decision: bounded provider evidence kept with the digest and checked by a provider-specific validator, never re-serialized in the Codex receipt layout; size and encoding to be agreed with PRs #7 and #8 |
| hold `{permit, state, reason}` | adds `receipt_sha256: null`, `result: null` | drop them in the mapping |
| v2 execution fields | the same five keys | no change |

Once ORCH-004 merges, a thin `execute(permit, cancelled)` mapping in this
module is the only integration change. No Temporal worker is registered until
then and until separate review.

## Not done, by design

No live call (not even a test call), no runner shared with Codex, no Temporal
registration, no change to shared files, keys, settings, solvers or deployment.
