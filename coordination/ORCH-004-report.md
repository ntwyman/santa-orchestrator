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

| v3 kind | Input | Verification | Workflow and local attempt ID |
| --- | --- | --- | --- |
| multiply | [6,7] | integer 42 | fixture-v3-multiply |
| count | ["red","blue","red"] | integer 3 | fixture-v3-count |

Only the local registry supplies the input. No executable, prompt, environment,
URL or path comes from the request. The permit fixes the task, canonical
nonzero run UUID, attempt, worker, 128-bit arm ID encoded as lowercase hex,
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

A successful result includes the armed permit, integer answer, bounded
execution data and SHA-256 of the exact status file (sorted JSON keys,
two-space indentation, UTF-8, final LF). The worker checks local bytes.
The workflow reconstructs them independently. The digest binds evidence
without authenticating its producer. Review uses role reviewer and accept
or reject with the permit and receipt_sha256. Control-only restart during
review replays history without registering activities. Hold codes are closed.
Reconcile ambiguous attempts manually. Preserve all evidence.

Provider-specific adapters can map their own execution output at this seam
after review. A different worker identity, receipt serialization, evidence
requirements and authorization need explicit agreement before integration.
Do not feed a live provider receipt to this fixture validator.

## Reproduction and results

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
