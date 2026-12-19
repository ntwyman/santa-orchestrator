# Mac Studio: first local-only deployment pilot

This is a single-host synthetic test, NOT a production or remote-worker
deployment. No vendor CLIs, solver checkouts, model credentials or existing
agent processes are mounted or used. The built-in operator and review in
the smoke test are simulated, not authenticated people or scientific review.

## Prerequisite check (run on the M1 Mac Studio)

    uname -sm
    docker version
    docker compose version

Docker Desktop must be running. This stack uses the existing Docker engine,
does not require a new network service subscription, and uses dedicated
Compose project name `santa-pilot`. The Temporal API and UI are bound only
to loopback on host ports 17233 and 18080. PostgreSQL has no published port.
Do not change these bindings to 0.0.0.0; the API and UI lack authentication.

## Installation and smoke test

Clone into a separate working directory; do not use either solver checkout.

    git clone https://github.com/ntwyman/santa-orchestrator.git
    cd santa-orchestrator
    python3 -m deployment.init_env
    docker compose --env-file deployment/.env -f deployment/compose.yaml config --quiet
    docker compose --env-file deployment/.env -f deployment/compose.yaml pull postgres temporal ui
    docker compose --env-file deployment/.env -f deployment/compose.yaml build controller
    docker compose --env-file deployment/.env -f deployment/compose.yaml up -d --wait --wait-timeout 360
    docker compose --env-file deployment/.env -f deployment/compose.yaml ps

Run the following separately. The first command prints a unique workflow ID.
The job is synthetic and automatically approved, but remains awaiting a fake
review. Finish within 15 minutes; otherwise it holds and is not retried.

    docker compose --env-file deployment/.env -f deployment/compose.yaml exec -T controller python -m deployment.pilot prepare

Restart the persistent stack (no volume deletion), then use the printed ID:

    docker compose --env-file deployment/.env -f deployment/compose.yaml down
    docker compose --env-file deployment/.env -f deployment/compose.yaml up -d --wait --wait-timeout 360
    docker compose --env-file deployment/.env -f deployment/compose.yaml exec -T controller python -m deployment.pilot finish WORKFLOW_ID

Expected: JSON with state accepted, simulated true, evidence starting
synthetic-receipt:. The acceptance is only proof of a synthetic test.
The local UI should be available at http://127.0.0.1:18080.

Verify native ARM64 image configuration:

    docker compose --env-file deployment/.env -f deployment/compose.yaml images
    docker image inspect --format '{{.Os}}/{{.Architecture}}' postgres:16.11-bookworm temporalio/auto-setup:1.29.7 temporalio/ui:2.47.0

Expected linux/arm64 for each. If there is an image/platform mismatch,
stop and report it rather than enabling emulation.

Share only architecture, Compose version, service status, workflow ID and
the final synthetic state (or sanitized error). Never share .env, full
Compose config or logs containing credentials. The generated password is
local and must remain stable across starts.

## Operations

Stop without destroying state: `docker compose --env-file deployment/.env -f deployment/compose.yaml down`.
Do not use `down -v`; that deletes the database and receipt volumes.
No backup/restore workflow is validated yet; do not store real work here.
Suggested starting Docker allocation is 6 GB memory, subject to other
workloads. Service memory limits are 1 GB database, 2 GB Temporal, 512 MB
each for UI and controller; Docker overhead is additional. CPU and disk
consumption must be measured on the Mac. Versions are tagged, not
digest-pinned; the Python base tag is a rolling patch version.

The stack uses upstream Temporal auto-setup for a local development-style
pilot; production deployments need explicit schema lifecycle management,
security and operations. Remote workers, TLS/authentication, backup/restore,
unique cross-host attempt fencing, and real CLI adapters remain separate gates.

Reference: upstream [auto-setup image](https://github.com/temporalio/docker-builds/blob/main/docker-readme/auto-setup.md)
and [PostgreSQL Compose sample](https://github.com/temporalio/docker-compose/blob/main/docker-compose-postgres.yml).
