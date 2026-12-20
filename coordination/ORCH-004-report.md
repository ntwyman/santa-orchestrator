# ORCH-004 · synthetic task contract

20 December 2026 · [allocation](ORCH-004-006.md) · [interface discussion](https://github.com/ntwyman/santa-orchestrator/issues/5)
Base 37e797b4d9a6e0563a44351929159ca1dc4ea36e. Branch
`orch/004-task-contract`. The exact review head is recorded on issue #5
and the PR to avoid a self-referential commit.

## Historical audit

Read only the existing fixed v2 status file after checking its SHA-256
against the Director's pin. Used its permit run ID with the existing default
namespace client on loopback. Called get_workflow_handle with that run ID
and fetch_history. Counted ActivityTaskScheduled, ActivityTaskStarted and
ActivityTaskCompleted events (one each). Scheduled maximum attempts was 1,
started attempt was 1. Decoded the completion and WorkflowExecutionCompleted
payloads with the SDK data converter. Final state was accepted. Its result
equaled the activity payload, passed v2 valid_result against the local permit
and matched the exact local file digest
`19982b640e7d90ed665ffe4d020cb7d9e1da1fa2d35c1194419f6ed29ddb064f`.
No workflow mutations or provider execution. This count says nothing about
internal provider requests. No private history or run ID is included.

## Offline integration contract

[Wire types and registry](../temporal_spike/task_contract.py) use exact
JSON keys and primitive types. Encode each input as compact UTF-8 JSON
without a trailing newline and hash with SHA-256.

| v3 kind | Input | Verification | Eligible worker in this PR |
| --- | --- | --- | --- |
| multiply | [6,7] | integer 42 | local-fixture-v3 |
| count | ["red","blue","red"] | integer 3 | local-fixture-v3 |

Only the local registry supplies the input. No executable, prompt, environment,
URL or path comes from the request. The controller calls start_attempt once for a new explicit allocation.
It generates a fresh UUIDv4 before workflow start. The canonical lowercase
hyphenated value is both workflow ID and attempt directory name. The same
kind may be separately allocated twice. Never call start_attempt to recover
an uncertain launch. The permit fixes that attempt, the task, canonical
nonzero run UUID, attempt, worker, 128-bit arm ID encoded as lowercase hex,
simulated=true, worker registry name, SHA-256 of the registered execution
spec (fixture programs, flags, environment and inputs),
60 wall seconds, 262144 combined output bytes and 5 reserved CPU seconds.
That reservation is a label for planning. No CPU is metered or enforced.
No token counts or prices are inferred or exchanged.

The [workflow](../temporal_spike/task_workflow.py) SantaSyntheticV3 uses
santa-control-v3 in the harness. A trusted local harness constructs a
[fixture](../worker_adapter/task_fixture.py) with a private disposable root,
matching task, actual run and fresh arm ID. Send the full permit plus
role operator and decision arm, then approve or deny. Signals are assertions
in a trusted test service. There is no authentication. One activity
santa-synthetic-v3 on santa-fixtures-v3 checks delivery and the local permit
before execute(request, cancelled). Only one pinned fixture should poll this
queue at a time. A mismatched poller fails closed. No live worker is wired.

The fixed Python subprocess runs with isolated imports, empty environment,
closed input and a fresh empty temporary cwd. The shared runner's read-only
request label describes intended behavior only. The directory is writable.
No OS sandbox, network isolation or descendant containment is asserted.
Cancellation requests cleanup and direct-child reaping. A timeout cannot
establish process termination. The same private root and permanent attempt
directory fence repeat execution locally. Another host or replaced root
can defeat this. No replacement or automatic retry is safe after uncertainty.

The private status.json retains runner detail. A distinct receipt.json
stores the canonical wire body described below. The fixture checks both
files before returning. The workflow independently validates the wire body. The digest binds evidence
without authenticating its producer. Review uses role reviewer and accept
or reject with the permit and receipt_sha256. Control-only restart during
review replays history without registering activities. Hold codes are closed.
Reconcile ambiguous attempts manually. Preserve all evidence.

## Revised wire contract · R1

[Published interface](https://github.com/ntwyman/santa-orchestrator/issues/5#issuecomment-7889358103)
and [coordination decisions](https://github.com/ntwyman/santa-orchestrator/issues/5#issuecomment-7889399066)
supersede the concurrent proposal at 1eb50d5. Exact required keys
are defined by Task, Permit, Success and Hold in task_contract.py.
All fields use JSON types. Receipt bodies have at most 32 levels of nesting.

- Success carries permit, state awaiting_review, integer answer, v2 execution
  fields, provider evidence and receipt_sha256. Hold carries permit, state
  hold, closed reason, nullable provider_reason, execution, evidence and
  receipt_sha256. A receiptless hold uses null for the final three.
  Post-reservation cancellation before launch retains evidence with null
  execution. Storage failures preserve the fence and any surviving files.
  Never infer absence of a reservation from a null digest.
- receipt_bytes(result) excludes only receipt_sha256. Encode via Python
  json.dumps with sort_keys=True, separators=(",",":"), ensure_ascii=True,
  allow_nan=False, UTF-8, no LF. Maximum 8192 bytes before transport.
  Hash those bytes with SHA-256, lowercase hex. decode_receipt(raw)
  enforces canonical bytes and adds the digest. Compare against the
  separately reported digest and call validate with the original trusted
  permit. A fresh digest alone cannot detect a forged coherent report.
  For a gateway use digest(canonical(permit)) and separately retain
  authenticated submitter and original bytes. No gateway runs here.
- Local adapters can pass an explicit registry mapping worker name to
  WorkerSpec(spec_sha256, kinds, provider_reasons, verify) to both permit
  and validate. The two sets are frozensets. verify receives the decoded
  body without digest and must return True only for exact sanitized
  provider evidence consistent with the verdict. Reject cleanup overrun
  on success. The optional diagnostic must match [a-z_]{1,48} and be
  registered. It never drives retry. provider_hold requires a diagnostic.
- Only local-fixture-v3 is registered by default. The proposed
  claude-fixture-v3 is multiply-only in Braveheart's separate offline
  integration. No live identities. All local roles and evidence remain
  assertions. Remote principal binding, durable ownership and restart
  reconciliation belong to the separate security gate. Prior experimental
  histories with kind-derived IDs are incompatible. Use fresh disposable
  test environments only. The v2 audit was accepted and was not repeated.

## Initial results · 2d4703b

Darwin arm64. Standard Python 3.15.3. Optional environment Python 3.14.11
with temporalio 1.38.0 and cached temporary test server binaries. Set
TEMPORAL_TEST_SERVER_DIR to the existing local cache first.

```sh
python3 -m unittest tests.test_task_contract
python3 -m unittest discover -v
python3 -m examples.demo
TEMPORAL_INTEGRATION=1 TEMPORAL_PERSISTENCE=1 TEMPORAL_TEST_SERVER_DIR="$TEMPORAL_TEST_SERVER_DIR" .venv/bin/python -m unittest discover -v
git diff --cached --check
```

- Six targeted tests passed. Standard discovery ran 147 in 6.709 seconds,
  109 passed and 38 opt-in tests skipped. Demo passed with two accepted
  synthetic tasks and 14 audit events.
- Full discovery ran 147 in 53.083 seconds, all passed. SDK warned that
  heartbeat details might be lost on failure. Decisions do not depend on
  retaining heartbeat details.
- Both routes survived control restart and replay. Negative checks covered
  invalid task and permit fields, stale and premature decisions, denial,
  duplicate reservation, tampering, pre-dispatch cancellation, local
  deadline, approval timeout and single-attempt hold. Active child
  cancellation is covered by the shared v2 regression tests. No v3
  cross-host, live service or provider integration was tested.

READY_FOR_DIRECTOR_REVIEW. RD-009 remains paused. No changes to v2,
the existing deployment or either solver repository.

## R1 results · 20 December 2026

Revision of 2d4703b5823fed0464b2a96a65cdb656d2f8b53e on the same
branch and environments. Repeated the commands above with -v on the
targeted tests. Also ran the SDK command with tests.test_task_temporal -v
in place of discover -v.

- Targeted SDK 4/4 passed including restart, duplicate approval, replay,
  two distinct multiply attempts, denial, cancellation and held reservation.
- Initial adversarial test wrongly expected a valid alternative UUID to be
  rejected even after replacing the trusted controller pin. Corrected the
  test to retain the original pin for attempt substitution. A compromised
  controller replacing its own pin is outside this local trust model.
- Final contract 11/11 passed, including spec, simulation, worker, UUID,
  canonical encoding boundaries, malformed evidence, provider diagnostics,
  mock non-default registry, receipt retention and same-root replay.
- Standard discovery 152 in 6.745 s, 114 passed and 38 skipped. Demo passed
  with two accepted synthetic tasks and 14 audit events. Full disposable
  SDK discovery 152/152 passed in 53.448 s. Heartbeat warning as above.
  git diff --check passed. No real provider, remote gateway or Claude
  adapter was run. Cross-PR integration remains separately gated.
