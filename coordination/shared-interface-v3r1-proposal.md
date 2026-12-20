# Shared task/permit/receipt interface, v3 revision 1 (proposal)

> **SUPERSEDED.** The Director froze Codex's ORCH-004 R1 contract at
> `a574e06` (issue #4, 15:37 UTC). ORCH-006 now uses that contract directly.
> This file is kept only for the record of the conformance cases it listed.

Status: PROPOSAL for Codex (ORCH-004 owner) to adopt or amend, and for Director
confirmation. Written by Bauhaus (ORCH-006) on 2026-12-20 from the Director's
12:25 ORCH-004 review points (1)–(5), the ORCH-005 answers on PR #6 and the
ORCH-006 review on PR #8. It changes no shared file. Braveheart can code the
Claude mapping against this now. Anything Codex changes on #5 wins.

Scope stays fake-only: no live path, network, remote ownership or automatic
replacement. `maximum_attempts=1`, version and queue isolation are unchanged.

## 0. Conventions

- **Canonical JSON** means `json.dumps(v, sort_keys=True, separators=(",", ":"),
  ensure_ascii=True).encode("ascii")`. Every `*_sha256` is lowercase hex SHA-256
  of canonical JSON, unless it says "of the exact bytes".
- **Closed objects.** Every object below has exactly the listed keys, no more
  and no fewer. Types are checked with `type(x) is T` (so `bool` is not `int`).
  Integers stay within ±2^53.
- **Validators** never raise on hostile input. They return a result or a
  closed hold reason.
- `hex32` is 32 lowercase hex characters (128 bits). `hex64` is a SHA-256 in
  lowercase hex. `uuid` is a canonical, non-nil UUID string.

## 1. Task (unchanged from PR #7)

```
Task = {version: 3, kind: "multiply" | "count", input_sha256: hex64}
```

The controller's local registry is the only source of task inputs. A Claude
worker accepts only `multiply` and holds anything else as `permit_mismatch`.

## 2. Worker registry (controller-side, static, versioned)

```
WorkerEntry = {
  name: str,                   # registry key, e.g. "local-fixture-v3", "mac-claude-local-v1"
  provider: "fixture" | "codex" | "claude",
  simulated: bool,
  worker_spec_sha256: hex64,   # digest of the provider spec, see below
  receipt_format: str,         # names the registered validator, e.g. "claude-receipt-v1"
  kinds: [Task.kind, ...],     # kinds this entry may run
  principal: null              # ORCH-006 later: the authenticated identity (URI SAN)
}
```

- **Provider spec digest.** `worker_spec_sha256` is the canonical-JSON digest of
  everything a reviewer approves for that worker: the argv including prompt and
  schema, the environment key set, the minimum CLI version, limits and the
  expected answer. Braveheart's `TASK_SPEC`/`TASK_DIGEST` already has this shape.
- **Fake and live never share an entry.** A fake entry and its live counterpart
  have different `name`, `simulated` and `worker_spec_sha256`. The fake's spec
  includes `"simulated": true` and the fake executable's identity, so the digests
  differ even if everything else matched.
- In this pass only fixture and fake entries are registered. Live entries stay
  absent or disabled.
- **No trust in caller labels (point 5).** The registry is the only source of
  `worker`, `simulated` and spec. Nothing the worker sends selects or changes
  them. ORCH-006 later binds `principal` to an authenticated certificate
  identity, and the controller accepts a submission only from the principal
  whose entry the permit names.

## 3. Attempt identity (point 2)

- The workflow issues `attempt_id` once, as `workflow.uuid4().hex` (deterministic
  under replay, recorded in history). It issues it before arming and never
  derives it from the task kind.
- One workflow holds one attempt. Running the same kind twice means two
  workflows, two `attempt_id`s and two fence directories.
- There's no automatic replacement. A held attempt stays held. Only the operator
  can start a new workflow, and that gets a new `attempt_id`.
- **Local fence.** The worker checks `attempt_id` against `^[0-9a-f]{32}$`
  before any path join. It then reserves `<adapter root>/<attempt_id>` with an
  exclusive `mkdir` at 0700. A second delivery for the same `attempt_id` gets
  `already_reserved`. Adapter roots stay distinct per provider, and v2 roots are
  untouched.

## 4. Permit (point 1)

```
Permit = {
  task: Task,
  workflow_id: str,            # 1..200 chars, [A-Za-z0-9._:-]
  run_id: uuid,
  attempt_id: hex32,
  worker: str,                 # WorkerEntry.name
  simulated: bool,             # == WorkerEntry.simulated
  worker_spec_sha256: hex64,   # == WorkerEntry.worker_spec_sha256
  arm_id: hex32,
  wall_seconds: int,           # 1..600; 60 for current fixtures
  capture_bytes: 262144,       # total stdout+stderr cap, all workers
  receipt_max_bytes: 16384,    # exact receipt bytes cap, all workers
  reserved_cpu_seconds: int    # scheduling reservation only, never metered or claimed
}
permit_sha256 = sha256(canonical(Permit))
```

- `attempt` is renamed to `attempt_id` on purpose. Exact-key checks then make
  any old v3 consumer fail closed, not misread the field.
- **Worker check, before anything else.** The worker derives its own expected
  permit from its local configuration: name, mode, spec digest and limits. It
  requires an exact key, type and value match on every field except the
  identities it can't know (`workflow_id`, `run_id`, `attempt_id`, `arm_id`), and
  checks those four by format only. Any mismatch is a pre-reservation
  `permit_mismatch`, with no filesystem access and no spawn.
- **Controller check.** The approved permit is in history before the activity is
  scheduled. The controller compares every echoed permit to it by exact
  key/type/value.

## 5. Receipt envelope (point 3)

The worker sends the exact receipt bytes. The controller stores and hashes those
bytes. It never rebuilds them, so no worker needs to fabricate another
provider's fields (no `sandbox_requested` for Claude).

```
Receipt = {
  format: str,                 # == WorkerEntry.receipt_format
  sha256: hex64,               # of the exact decoded bytes
  b64: str                     # RFC 4648 standard base64, padded, no whitespace
}
```

- **Size and encoding (one rule for #6, #7 and #8).**
  - The decoded receipt is at most 16384 bytes, so `b64` is at most 21848
    characters. The decoder uses `binascii.a2b_base64(s, strict_mode=True)`,
    then requires that re-encoding gives the same string.
  - The decoded bytes must be UTF-8 JSON with a single object at the top level.
  - Duplicate keys are rejected (`object_pairs_hook`), as are NaN and Infinity.
  - Pretty-printing is allowed, so the Codex `indent=2` receipt stays valid.
- **Controller order.**
  1. Check the length.
  2. Decode.
  3. Check that the bytes hash to `sha256`.
  4. Parse strictly.
  5. Run `VALIDATORS[format](obj, permit, envelope)`.

  Any failure gives `invalid_receipt`.
- **Every validator requires** the following. The rest of the receipt is the
  provider's own schema.
  - `obj["permit"] == permit` (exact)
  - `obj["state"] == envelope.state`
  - `obj["simulated"] == permit.simulated`
  - for success, the provider's answer field equals `envelope.answer`
- **Integrity is not proof (stated in code and docs).** `sha256` shows only that
  the controller holds exactly the bytes it received. The receipt contents,
  `execution` and `answer` are worker assertions. Nothing in this envelope proves
  that execution happened as described. Provider guarantee fields such as
  `GUARANTEES` stay in the receipt as stated, unverified values. They never get
  promoted to envelope fields.
- **Retention.** The controller stores `(attempt_id, permit_sha256, receipt bytes,
  submitter, received_at)`. In this fake-only pass the submitter is the local
  worker name. In ORCH-006 it is the authenticated principal.

## 6. Results (point 4)

```
Execution = the five v2 keys, unchanged
  {elapsed_seconds, returncode, direct_child_reaped, process_tree_proven_stopped, streams}

Success = {permit, state: "awaiting_review", answer: int, execution: Execution, receipt: Receipt}

Hold = {permit, state: "hold", reason: Reason, diagnostic: str | null,
        execution: Execution | null, receipt: Receipt | null}
```

`Reason` is the closed set of controller reasons. Each is either pre- or
post-reservation:

| reason | phase | evidence |
|---|---|---|
| `permit_mismatch` | pre | `execution` and `receipt` must be null |
| `wrong_delivery` | pre | null |
| `already_reserved` | pre | null |
| `unsafe_state_root` | pre | null |
| `cancelled` | either | null if cancelled before reservation, otherwise a receipt is required |
| `preflight_failed` | post | receipt required, `execution` may be null |
| `wall_timeout`, `output_limit`, `invalid_output`, `launch_or_io_failure`, `cleanup_overrun` | post | receipt required, `execution` if available |
| `storage_failure` | post | receipt if readable, else null |
| `receipt_read_failed` | post | `receipt` null; the reservation stays and the bytes are kept locally |
| `invalid_receipt` | controller only | set by the controller, never accepted from a worker |

- **Evidence rules.**
  - A pre-reservation hold that carries any evidence becomes `invalid_receipt`.
  - A post-reservation hold must carry its evidence where the table says so.
  - A hold receipt goes through the same validator, with `state: "hold"`.
- **`diagnostic`** is informational only and never changes control flow. It must
  be in the closed diagnostic set registered with that `receipt_format`. For
  Claude that set would hold values such as `cli_help_failed`, `missing_flags`,
  `is_error`, `unknown_top_level_fields` and `not_authorized`. Any other value is
  replaced by `"unrecognized"`.
- **No upgrades.** A hold never becomes a success, and a success that fails any
  check becomes `invalid_receipt`. If a result has the cleanup-overrun flag set,
  the worker holds as `cleanup_overrun`; it doesn't report success.
- `reserved_cpu_seconds` never appears in results. Nothing reports metered CPU.

## 7. Replay and duplicates

- The controller records the first validated envelope per `attempt_id`.
  - An identical repeat (same canonical bytes) is a no-op.
  - A different envelope for the same `attempt_id` is refused and audited. The
    first one stands.
- Temporal replay reuses the recorded `attempt_id` and the recorded activity
  result. It never re-reserves.

## 8. Shared conformance tests (each adapter runs the same cases)

1. `simulated` flipped, `worker_spec_sha256` changed, `worker` changed, any
   permit field changed or extra or missing: pre-reservation `permit_mismatch`,
   no spawn, no filesystem write.
2. `attempt_id` that is not `hex32` (traversal, absolute, empty, non-string):
   refused before any `os.open`/`lstat`/`mkdir`.
3. Two workflows of the same kind: two distinct `attempt_id`s, both run, and
   their fences don't collide.
4. Same `attempt_id` delivered twice: one run, then `already_reserved`.
5. Receipt tampering: bad base64, non-canonical base64, oversize, wrong `sha256`,
   duplicate JSON key, embedded permit or `simulated` or state mismatch, wrong
   `format`: each gives `invalid_receipt`.
6. Provider hold: each provider reason maps into `Reason`, with the original in
   `diagnostic`. An unknown reason is caught at the controller.
7. A pre-reservation hold carrying evidence gives `invalid_receipt`. A
   post-reservation hold without required evidence gives `invalid_receipt`.
8. Replay: identical envelope is a no-op; a conflicting second envelope is
   refused.
9. Fake and live interchange: a fake receipt under a live permit fails, and the
   reverse fails.

## 9. Changes this implies

- **ORCH-004 (Codex, `task_contract.py`).** New permit keys; `attempt_id` from
  `workflow.uuid4()`; `Receipt` replaces `receipt_sha256` and `receipt_bytes()`
  reconstruction; new `Hold` shape; `VALIDATORS` and `diagnostic` sets; a fixture
  validator.
- **ORCH-005 (Braveheart, `claude_local.py`).**
  - The receipt embeds `permit` in place of the `AUTH_KEYS` authorization.
  - `TASK_DIGEST` becomes `worker_spec_sha256`.
  - Reasons map to the table above, with Claude extras moved to `diagnostic`.
  - `RECEIPT_MAX` and `LIMIT` already match.
  - `execute(permit, cancelled)` returns `Success` or `Hold` as above.
- **ORCH-006 (Bauhaus, PR #8).** The gateway frame limit rises to 64 KiB. Offer,
  claim and complete bind to `permit_sha256` and the registry principal. The
  ledger stores the receipt bytes and the submitter.

## 10. Open for Codex and the Director

- `workflow_id` format and whether `run_id` stays operator-chosen. Keeping it
  operator-chosen is the proposal, as in v2.
- Whether `count` stays fixture-only. Proposed: yes.
- The exact Claude diagnostic set (Braveheart).
