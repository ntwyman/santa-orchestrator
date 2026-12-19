# Controller deployment target: Apple Silicon Mac

The intended initial host is an M1 Mac with Docker installed. The design
below is a deployment plan, not a tested installation recipe.

## Proposed topology

- Temporal server, persistent PostgreSQL, and the project controller on
  the Mac; Docker Compose for reproducible local deployment.
- Worker processes on the machines that already host Codex or Claude Code.
  Vendor identities and local login state remain on those hosts.
- Temporal task queues for dispatch, workflow history for state,
  independent review for acceptance, and Git for reproducible evidence.

## Readiness gates

1. Pin and verify native linux/arm64 images for all stack components;
   confirm compatibility on the actual Docker installation.
2. Prove database persistence across restart and backup/restore.
3. Restrict ports to loopback for single-host tests. Before allowing remote
   workers, establish private network connectivity, authenticated and
   encrypted transport, and operator access restrictions. Do not expose an
   unauthenticated Temporal or database endpoint to the Internet.
4. Set explicit resource limits and measure CPU, memory, disk and history
   growth. Apply durable retention, logging, health checks, and restart
   policies; configure the Mac to stay available and recover after reboot.
5. Smoke-test isolated synthetic jobs with remote workers, duplicate
   dispatch prevention, controller restart and operator pause.
6. Only then approve a tightly scoped live pilot.

The development server used by the test suite is not a production service.
Do not deploy it as the always-on controller. Docker alone does not protect
the host from untrusted LLM-generated code.

No setup changes are needed on the Mac yet. When a deployment bundle is
ready, collect `docker version`, `docker compose version`, and
`uname -sm` locally; disclose no hostnames, credentials or network details.
