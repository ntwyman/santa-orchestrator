# Native Codex transport v2

[ORCH-001](../coordination/ORCH-001.md) authorizes fake subprocess tests only.
The live procedure below requires a new approval from Nick after Director
review. No model call is needed to build or test this branch.

## Boundaries and recovery

Temporal owns durable workflow state, timeouts, activity delivery and manual
decisions. There is no SQL state transition or new polling scheduler.
The foreground host process registers only these names.

| Resource | Name |
| --- | --- |
| Workflow | SantaNativeCodexTransportV2 |
| Activity | santa-native-codex-transport-v2 |
| Workflow queue | santa-native-codex-control-v2 |
| Activity queue | santa-native-codex-worker-v2 |
| Live workflow ID, activity ID and local attempt key | codex-readonly-v2 |
| Isolated test ID | fixture-readonly-v2 |

The workflow takes no task input. Its permit binds the fixed arithmetic task,
workflow run UUID, attempt, worker label, simulation flag and 60-second wall
limit. Start rejects ID reuse within Temporal retention. Before expiry Nick
must securely export the pinned history and preserve the local file and
digest separately. Keep the local reservation permanently.

The host checks for prior signals and dispatches, queries awaiting_arm,
then generates 128 random bits locally. The arm signal records this ID in
history. The host confirms the exact armed permit before registering the
activity worker. The bridge separately checks that local identity. A prior
approval racing the history check cannot carry the fresh ID except by
guessing it. An unexpected arm or state requires manual reconciliation.
The nonce supplies freshness only. It is visible to local callers. Only a matching operator decision
during the approval phase can dispatch one activity. Denial is terminal.
A matching independent reviewer can accept or reject only after a valid
receipt. Early, stale and wrong-role decisions have no effect. Approval and
review time out after 10 and 15 minutes respectively. Temporal records the
permit, decisions, answer, filtered usage and disposition. The caller must
never put secrets in signals. Temporal stores inputs even if policy ignores them.

The activity allows one attempt, 30 seconds to start, 70 seconds to close
after start and 100 seconds overall. A five-second heartbeat timeout detects
loss of contact. Cancellation waits for activity cancellation and sets the
capture loop's stop flag. The local monotonic deadline includes CLI help.
The help and answer processes each have a 256 KiB combined capture limit.
Cleanup adds a short allowance. Normal output is parsed as one turn, one
answer of 42 and nonnegative integer token counts. The CLI is asked for
read-only, ephemeral execution with no escalation, user config ignored,
web search disabled and no tools. Unexpected tool events cause a hold.
The prompt and event checks cannot guarantee that the CLI never used a tool.

The sole authorized machine is Nick's Mac Studio, with one local user and
one private state root at `~/.santa-orchestrator-native-v2`. A nonblocking
file lock excludes concurrent live servers sharing that root. The bridge
requires a locally opted-in run UUID matching the actual delivery and
checks worker, queue, namespace and activity identity. Before spawning
even CLI help, it exclusively creates and syncs the fixed attempt directory.
Atomic status updates record reserved, running and then awaiting_review or
hold. The directory itself fences repeated delivery, even without a valid
status file, across worker restarts and changes of run ID. A second host,
different home directory, restored disk or removed marker defeats this
local fence. Never start a replacement elsewhere.

On any ambiguity, **stop and reconcile manually**. Inspect Temporal history
and `~/.santa-orchestrator-native-v2/codex-readonly-v2/status.json` locally.
Compare run IDs, decisions, execution state, return code, direct-child
reaping, output sizes and hashes, answer and reported usage. The successful history result binds the permit including arm ID to the
exact local file by SHA-256. Policy reconstructs the file using sorted keys,
two-space indentation, Python JSON defaults, UTF-8 and one trailing LF.
The digest detects mismatches but provides no signature. Failure reasons
are closed codes bound to the permit. Unknown replies hold as invalid.
A running PID
may be stale. Check external process and provider state separately. The
local receipt describes execution only. Temporal owns final review. On
lost acknowledgement or cancellation races a valid local receipt can coexist
with a held workflow. Preserve both. Never remove a reservation, reset the
workflow, retry a held attempt or infer termination from expiry. Any future
attempt needs separate reconciliation, authorization and a new scope.

The CLI uses the operator's existing local login and trusted executable
on PATH. No API keys or raw streams are included in receipts. No credential,
Docker, database or network binding changes are needed. The unauthenticated
loopback endpoint trusts local users. A signal role is an assertion, not
identity verification. Once armed, any local caller able to signal this
specific run could approve it. Do not arm on a shared or untrusted host.
No cross-host fencing, remote authentication, process-tree containment,
hard CPU or spend enforcement, exactly-once provider request or scientific
proof is claimed. A CLI invocation may issue multiple provider requests.

## Tests without provider access

Run from the repository root. SDK dependencies belong in a disposable
virtual environment using the pinned requirements. The opt-in tests launch
only SDK-managed temporary test services, which may download their binaries.
No Docker deployment or existing Temporal endpoint is used.

```sh
python3 -m unittest discover -v
python3 -m examples.demo
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-temporal.txt
TEMPORAL_INTEGRATION=1 TEMPORAL_PERSISTENCE=1 .venv/bin/python -m unittest discover -v
```

## Future Mac test only after separate authorization

1. Confirm approval for one live transport attempt, the reviewed commit,
   a trusted Mac login, existing ChatGPT authentication, CLI 0.179.0, no
   competing native worker, no v2 marker and no prior run. Keep the v1
   directory untouched. The existing published endpoint must already be
   available at 127.0.0.1:17233 in the default namespace. Do not change the
   deployment. Check that the expected task queues are unused.
2. Activate the SDK environment in each terminal. Start the fixed workflow
   once. Copy the printed run UUID into RUN in each terminal. Never issue
   start again to recover an uncertain response.

   ```sh
   . .venv/bin/activate
   python -m worker_adapter.native_temporal start
   ```

3. In the first terminal, explicitly arm exactly this run and leave the
   foreground process open. This is the local authorization boundary.
   Do not proceed if a prior approval might already be queued.

   ```sh
   RUN='replace-with-run-uuid'
   python -m worker_adapter.native_temporal serve --authorize-one-live-run "$RUN"
   ```

4. In a second terminal query status. Check the UUID, worker label, attempt
   and awaiting_approval state. Copy the arm_id printed by serve and
   verify it against the query. To decline, use deny in place of approve.
   Approval may consume real quota.

   ```sh
   python -m worker_adapter.native_temporal status "$RUN"
   ARM='replace-with-arm-id'
   python -m worker_adapter.native_temporal approve "$RUN" "$ARM"
   ```

5. Nick owns operation and reconciliation. Compare the hash below with
   result.receipt_sha256 in status and receipt_sha256 in the pinned
   ActivityTaskCompleted payload. Check the same run and arm throughout.
   The Director independently checks the receipt, history, usage and 6 × 7
   before Nick sends acceptance. Substitute reject for a negative review.
   On mismatch stop, preserve evidence and reconcile manually.

   ```sh
   python -m worker_adapter.native_temporal status "$RUN"
   shasum -a 256 "$HOME/.santa-orchestrator-native-v2/codex-readonly-v2/status.json"
   python -m worker_adapter.native_temporal accept "$RUN" "$ARM"
   ```

6. If the foreground process exited after durable completion and before
   review, verify the original identifiers and completed history first.
   From the same account, with the prior worker stopped, run only

   ```sh
   python -m worker_adapter.native_temporal review-only "$RUN" "$ARM"
   ```

   This checks the active run, single activity completion and private local
   receipt, then starts a control-only worker and checks awaiting_review.
   Repeat step 5 in another terminal if confirmed. No live authorization,
   activity registration or CLI invocation occurs. Never recover with serve.
   Stale history, missing evidence, cancellation (even with exit code zero),
   timeouts or an unexplained marker require manual reconciliation.
