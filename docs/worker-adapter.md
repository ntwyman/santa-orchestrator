# Worker adapter: synthetic subprocess foundation

The worker process should run on the machine that hosts the authenticated
vendor CLI. The controller should not need the vendor's login credentials.
This first adapter only invokes its bundled, fixed Python fixture. It has
no provider invocation path.

## Read-only inventory on each worker host

Use a separate checkout of this repository, not a live solver checkout.

    uname -sm
    python3 -m worker_adapter.preflight codex
    python3 -m worker_adapter.preflight claude

Only run the command for the CLI intended for that machine. If the intended
executable is not on PATH, use --executable /absolute/path/to/cli.
This invokes version and help only; it neither logs in nor checks account,
quota, entitlements or permissions. Share the JSON and OS/architecture,
not credentials, environment dumps, full local paths or authentication files.
Use the provider's normal installation and login procedure locally.

## Run locally with a new attempt ID

    mkdir -m 700 .worker-state
    python3 -m worker_adapter --state-dir .worker-state --attempt example-001 --task demo --scenario success

The state directory is private and ignored by Git. An existing attempt ID
never spawns a second child, including after an ambiguous interruption.
Inspect its status file, reconcile externally and issue a distinct approved
attempt only if the prior process is known stopped. Never delete a marker
to force a retry.

The fixture covers normal output, quota, failure, reported CPU overrun,
malformed results, output overflow, timeouts and descendant cleanup.
The runner uses a fixed subprocess argument list, a reduced environment,
a monotonic wall limit, bounded output, and process-group termination on
Unix. It validates identity and result shape and writes a local receipt.
This is not a secure sandbox, aggregate CPU meter, or cross-host lock.
Detached children or children outside its process group are not contained.
A cancellation, crash, or timeout is not a proof all processes have stopped.
Do not use this runner to execute untrusted code.

## Temporal integration

An opt-in test registers the fixture Activity on its own isolated Temporal
test environment. It uses a stable attempt marker derived from the workflow
run and Activity ID. Do not run this worker alongside the pure simulator on
the same queue. Local markers do not fence redelivery to another host.
The controller holds failed or ambiguous runs for review rather than
automatically retrying them.

    TEMPORAL_INTEGRATION=1 python -m unittest tests.test_worker_temporal -v

## Before a real invocation

- Confirm CLI versions, noninteractive authentication and restrictive
  permissions separately for each worker.
- Define a pinned, provider-specific argv and validated input/output contract.
  Disallow arbitrary shell invocation and broad permission bypass.
- Use a distinct task queue and isolated repository workspace per worker.
- Implement trustworthy process-tree resource accounting and termination;
  test cancellation, crash, retry fencing, quota and publication failures.
- Establish authenticated task delivery and unique attempt ownership across
  hosts; validate results independently before merging any research.
- Require explicit approval for a small live pilot and stop the old launcher
  for that worker before starting. Preserve existing solver repositories
  and budgets until that gate.
