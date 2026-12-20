# Local Claude Code adapter (ORCH-005, fake-only)

Status: READY_FOR_DIRECTOR_REVIEW (revision R3: the Director's two verifier
fixes from the 16:18 review of R2, on top of Codex's decoder fix `8729f74`;
R2 integrated the frozen ORCH-004 contract at `a574e06`). Allocation: [ORCH-005](../coordination/ORCH-004-006.md), issue #3.
Author: Braveheart, 2026-12-20.

Code: `worker_adapter/claude_local.py` (adapter), `worker_adapter/claude_fake.py`
(SYNTHETIC CLI stand-in), `tests/test_claude_local.py`. It builds on the merged
ORCH-003 contract (`claude_contract.py`, [contract doc](claude-adapter-contract.md)),
the reviewed ORCH-001 runner primitives (`_capture`, `_stop_group`,
`_write_json`) and Codex's frozen `temporal_spike/task_contract.py`, which this
branch merges unchanged. **No shared file is modified.**

**No provider was contacted.** The live entry point
`ClaudeLocalAdapter.authorized_mac` always raises, `LIVE_ENABLED` is false, and
the module contains no code that resolves a real `claude` executable. Every
test spawns only `claude_fake.py`.

## The seam

    ClaudeLocalAdapter(root, run_id, arm_id, attempt, scenario, registry=None)
        .execute(permit, cancelled) -> v3 Success | v3 Hold

- **Registry entry `claude-fixture-v3`** (`claude_registry()`): kinds
  `{"multiply"}` only, `simulated=True` only, `worker_spec_sha256 =
  TASK_DIGEST`, the closed `PROVIDER_REASONS` set and the `verify_claude`
  callback. It is built in **test scope** on top of a copy of the default
  registry. `v3.REGISTRY` is never modified and still holds only
  `local-fixture-v3`, so a permit for the Claude worker can't be issued
  without the explicit extended registry.
- **Worker spec digest** (`TASK_DIGEST`): SHA-256 over the canonical task
  spec. That spec covers the v3 task, the full ORCH-003 argv tail (fixed prompt
  and JSON schema included), the environment key set, expected answer, wall
  and capture limits, and the minimum CLI version 2.1.259. Any contract change
  changes the digest, so an old permit no longer matches.
- **Pinned permit.** The constructor builds the expected permit with
  `v3.permit(...)` from the controller-issued run ID, arm ID and UUIDv4
  attempt. `execute` compares the request with `v3.same`; any difference
  returns the receiptless `v3.hold(permit, "permit_mismatch")` with nothing
  reserved or spawned.

## What one execution does

1. **Permit check** as above. A state root that isn't private, owner-only
   and a real directory then holds as receiptless `storage_failure`, still
   before reserving.
2. **Reservation.** Exclusive `mkdir` of `<root>/<attempt>` (mode 0700, root
   fsynced) **before** any process starts, including `--version`/`--help`.
   The attempt is re-validated as a canonical UUIDv4 before the path is
   built. An existing directory, with or without a status file, holds as
   `already_reserved` and is never read, changed or deleted.
3. **Preflight.** `--version` and `--help` in an empty temporary working
   directory, each capped at 5 s and 256 KiB **inside one shared wall
   deadline** that also covers the main run. Preflight requires at least
   version 2.1.259 and all required flags, with no fallback.
4. **Deadline before every spawn** (the Director's 13:57 edge case). The
   remaining wall time is checked immediately before `--version`, before
   `--help` and before the main `Popen`. No process starts on an expired
   deadline; the attempt holds as `wall_timeout`.
5. **Run.** The exact ORCH-003 argv with the reduced `contract_env()`
   environment (no API key, OAuth token, base URL or config override). New
   session and process group, stdin closed, empty temporary cwd, capture
   bounded to 256 KiB and the wall limit. On timeout, overflow or
   cancellation, SIGTERM then SIGKILL go to the group.
6. **Cleanup overrun is never a success.** If the direct child isn't reaped,
   or the run outlives the deadline by more than a 2 s allowance, the
   evidence sets `cleanup_overrun: true`. A run that would otherwise have
   succeeded becomes `provider_hold` / `cleanup_overrun`, and `verify_claude`
   rejects any success whose evidence says otherwise.
7. **Parse.** `claude_contract.interpret` fails closed and never raises.
8. **Local status.** Private `status.json`, replaced atomically through
   `reserved`, `running` and the final state. It holds the full local record:
   preflight verdict, execution metadata, checked result and guarantees.
   Never stdout/stderr text, model text, session IDs, paths or environment
   values.
9. **Wire receipt.** The v3 result body is built, encoded with
   `v3.receipt_bytes` (canonical, ≤ 8192 bytes), written once with
   `O_EXCL | O_NOFOLLOW` to `receipt.json`, fsynced, read back byte for byte,
   and then **self-checked with the controller's own
   `v3.validate(v3.decode_receipt(wire), permit, registry)`** before
   `execute` returns it. If the receipt can't be built, written or read back,
   `execute` returns receiptless `storage_failure` and leaves the marker and
   local status in place.

## Result mapping

| Internal outcome | v3 `reason` | `provider_reason` |
|---|---|---|
| success, clean preflight, no overrun | (Success) | — |
| `cancelled`, `wall_timeout`, `output_limit`, `launch_or_io_failure` | same | null |
| any parser or preflight code, `cli_help_failed`, `cleanup_overrun` | `provider_hold` | the closed Claude code |
| request ≠ pinned permit | `permit_mismatch` (receiptless) | null |
| reservation exists | `already_reserved` (receiptless) | null |
| unsafe root, storage fault, receipt can't be published | `storage_failure` (receiptless) | null |

`PROVIDER_REASONS` has 28 codes: every code `interpret` can return, the
three preflight problems, `cli_help_failed` and `cleanup_overrun`. All match
`[a-z_]{1,48}` and none overlaps the controller vocabulary. A test parses
`claude_contract.py` to confirm the set is complete. Codes are informational;
nothing acts on them automatically.

## Evidence (in the receipt, bounded)

`{simulated, adapter, cli_version, preflight_problems,
security_fields_verified, unverified, unknown_top_level_fields,
reported_usage, estimated_cost_usd, cleanup_overrun, guarantees,
local_status_sha256}`.

`verify_claude` checks exactly these keys and types. It bounds tokens
(≤ 10 M) and cost (0–100), requires `simulated` true in both permit and
evidence, and requires the static guarantees table exactly: the same keys, and every
value a real `bool` identical to the static one, so `0`/`1` can't stand in for
`False`/`True`. It also checks:
- **Success:** a clean preflight, the required usage keys, `cleanup_overrun`
  false, and a CLI version numerically at least 2.1.259. A hold may report an
  older version, because that is what `preflight_version_below_minimum`
  records.
- **Holds:** no usage, unverified list or cost.
- **Consistency:** `security_fields_verified` agrees with `unverified`. For
  `provider_hold`, the code must agree with the evidence: `cleanup_overrun`
  needs `cleanup_overrun: true`, and a preflight code needs that problem
  recorded.

`local_status_sha256` binds the receipt to the private local status file, and
`verify_local(root, result)` re-checks both files. Typical receipts are about
1.2–1.5 KB, well under 8192.

## Unverified is not verified

The CLI's json output doesn't document `num_turns`, `permission_denials` or
`type`. When the parser doesn't see them, they're listed in
`evidence.unverified` and `security_fields_verified` is false. The run still
reaches `awaiting_review` because a human reviews every run, but the receipt
never implies one turn or no tool use was observed.

## Guarantees (static in every receipt)

| Claim | Value | Why |
|---|---|---|
| `tools_removed_by_cli_flags` | true | `--tools ""`, `--restricted`, `--safe-mode`, `--strict-mcp-config`: enforced inside the CLI process, trusted, not verified by us |
| `os_sandbox` | false | no OS-level sandbox; the CLI runs as the operator |
| `egress_limited` | false | nothing restricts network access |
| `process_tree_proven_stopped` | false | group signals don't reach processes that left the group |
| `budget_ceiling_guaranteed` | false | `--max-budget-usd` is a client-side estimate |
| `exactly_once_provider_request` | false | one CLI launch may make several requests |
| `cross_host_fencing` | false | the reservation directory fences one host and one home directory only |

## Bauhaus's review points (#6, 12:07)

- **2, worker self-label.** The worker is now the registry name
  `claude-fixture-v3`, bound to a pinned spec digest in both the registry and
  the permit. Binding it to an authenticated transport identity is ORCH-006's
  job before any remote use.
- **4, receipt bytes.** The result carries everything needed to recompute the
  exact canonical bytes (`v3.receipt_bytes(result)`), and `read_wire` returns
  the stored bytes unchanged. A remote submission can upload those bytes for
  the controller to store with the authenticated submitter.
- **7, no path from task data.** `CLAUDE_FAKE_LOG` and the scenario come from
  the constructor only. A test records every `Popen` and checks that no
  permit value (run ID, arm ID, attempt, spec digest, input digest) and no
  state-root path appears in argv, env or cwd.

## Recovery

- **Replay**: `already_reserved`, nothing spawned, the original receipt
  untouched.
- **Adapter crash mid-run**: the group is signalled, the exception
  propagates, and the status stays `running` for manual reconciliation.
- **Cancellation**: before launch, a hold with no spawn; between preflight
  calls; during a run, the group is stopped.
- Never delete a reservation, retry a held attempt or infer termination from
  a timeout.

## Tests

Darwin arm64, Python 3.15.3, branch base `0be24c0` + merged `a574e06` and `8729f74`:

    python3 -m unittest tests.test_claude_local -v   # 42 tests
    python3 -m unittest discover                      # full suite
    python3 -m examples.demo

The process tests need real `killpg`, so run them outside any sandbox that
blocks process-group signals. Every success and receipt-bearing hold is
checked by the controller's own `v3.validate` over the exact stored bytes
(`assertControllerAccepts`).

Covered, by Director category:
- **Wrong permit/spec/simulation**: 17 variants. These include a wrong run,
  arm or attempt, `simulated` false or 1, a wrong spec digest, Codex's
  `local-fixture-v3` permit, the `count` task, a tampered input digest, extra
  or missing keys, and a changed wall limit. Each returns a valid receiptless
  `permit_mismatch` with no reservation or spawn. `count` can't be issued for
  the Claude worker, and the default registry is untouched.
- **Tamper**: 26 re-signed success mutations and 8 re-signed hold mutations,
  all rejected by `validate`. They include an unknown or missing provider
  code, a `cleanup_overrun` code without evidence, a controller reason paired
  with a provider code, a forged success over an overrun, and edited local
  status or wire bytes. R3 added CLI versions below the minimum (0.0.0,
  2.1.258, 1.99.999) on a success, with 2.1.259 as a passing control and a
  real old-version hold accepted; and every guarantee replaced by `0`/`1`,
  a missing key, an extra key and a list form. Symlinked and group-readable
  receipts are refused.
- **Bounded evidence**: receipt sizes across six scenarios stay under half
  the limit, and oversize evidence is never published.
- **Deadline before spawn**: with the clock past the deadline, nothing
  spawns. A preflight that uses the whole budget stops before the main
  spawn. A slow `--help` under a 1 s wall holds within 2.5 s.
- **Holds, replays and cleanup**: 13 provider-hold scenarios, overflow, hang
  and orphaned descendant, crash, argv drift. Also replay, interrupted
  reservations, cancellation at three points, adapter crash, an unreaped
  child, and a late clean exit, which is a `cleanup_overrun` hold, never a
  success.
- **Storage faults**: unsafe root before reserving, and faults on the
  reservation write, the running write (child stopped) and wire receipt
  publication.
- **Path safety**: 8 unsafe attempts raise with `os.open` and `Path.lstat`
  patched to fail, plus a control.
- **Live disabled**.

The 38 Temporal SDK tests skip here because `temporalio` isn't installed. I
did not install it. Per the Director, Codex runs the disposable combined
fake-only harness against this pin.

## Not done, by design

No live call (not even a test call), no Temporal worker registration, no
change to the default registry or any shared file, no keys, settings,
solvers or deployment.
