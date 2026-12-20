# ORCH-006 engineering report: remote worker connectivity

2026-12-20 · Bauhaus · [Allocation](ORCH-004-006.md) · [Threat model and proposal](../docs/remote-worker-security.md) · Issue #4

Status: **READY_FOR_DIRECTOR_REVIEW.** This was one bounded offline pass on
branch `orch/006-remote-security`, from base `37e797b`. I made no deployment,
network or credential change, did not touch the loopback Temporal stack, ran
no provider, and did not edit ORCH-004 or ORCH-005 files.

## R2 (Director decision on PR #8 at `7248a2f`, 16:14 UTC)

Status: **READY_FOR_DIRECTOR_REVIEW.** Branch `orch/006-remote-security`,
continuing from `7248a2f`. Offline only: no real SSH login, Remote Login
change, key creation, overlay, deployment, provider call, merge or new
references. The receiptless-hold contract fix is Codex's and is not touched
here.

**Delivered**
- [ADR 0001](../docs/adr/0001-restricted-ssh-fixture-transport.md):
  - the decision, why, consequences and known limits;
  - fallback criteria to the gateway, and when to revisit native Temporal;
  - reversal steps.
- [Operator runbook](../docs/remote-worker-ssh-runbook.md):
  - §1, facts Nick must supply (I1–I7);
  - §2, connectivity order, using an existing LAN or VPN before any new
    overlay;
  - §3, configuration templates: separate account, `Match` block,
    `restrict,from=,expiry-time=,command=` key line, pinned host key, the
    exact controller `ssh` command;
  - §4, controller outcome table and reconciliation by `inspect`;
  - §5, offline checks already demonstrated (D1–D7);
  - §6, actual-host checks still required (H1–H10, including listener
    confinement H5);
  - §7, rollback.
- `remote_security/ssh_entry.py`: the fixed forced-command entry point.
  - It has two verbs, `execute` and `inspect <uuid4>`, from
    `SSH_ORIGINAL_COMMAND` only.
  - `execute` reads a strict canonical permit from stdin (at most 4096
    bytes) and re-derives it with the frozen contract's `permit()`/`same()`
    before reserving anything.
  - It runs the existing local fixture under its same-host fence and writes
    the exact canonical receipt to stdout.
  - `inspect` is read-only, with private-file checks.
  - Exit codes are closed. It has no network, Temporal or subprocess use of
    its own.
- `tests/test_ssh_entry.py`: 8 tests covering D1–D7.
- `docs/remote-worker-security.md`: an R2 banner. The R0 "recommended
  gateway" wording is now marked reference and fallback, and the gateway
  runbook is marked superseded.

**Tests:**
- `python3 -W error::ResourceWarning -m unittest tests.test_ssh_entry`:
  8/8.
- `tests.test_remote_security`: 41/41, unchanged.
- `python3 -m unittest discover`: 201 run, OK, 38 skipped (opt-in Temporal).
- `python3 -m examples.demo`: exit 0.

**Not demonstrated:** OpenSSH behaviour itself, host-key pinning, listener
confinement, real disconnect signals, macOS specifics (the `sshd_config.d`
include, launchd listening on all interfaces, the Python version). These are
H1–H10 and inventory items I1–I7.

## R1 revision (Director review of 12:25 on PR #8, AC-001 note of 15:17)

Status: **READY_FOR_DIRECTOR_REVIEW.** Same branch, base `37e797b`, with the
frozen ORCH-004 R1 contract `a574e06` merged in as the pinned integration base
(so this PR should merge after #7). Previous head `bc0263c`. Still offline only: no deployment, networking,
installs, credentials, provider calls or merges, and no ORCH-004/005 files
edited.

Each review point, and where it is answered:

| Director point | R1 change | Evidence |
|---|---|---|
| `:memory:` ledger and monotonic deadlines lose fencing on restart | SQLite file, WAL, `synchronous=FULL`, wall-clock deadlines; fail-closed `startup()` against controller history; in-flight attempts become `held` (`restart`); late completions quarantined with bytes | restart, history-mismatch, missing-attempt, unreadable and foreign-file tests |
| Offers had no expiry until claimed | explicit `offer_seconds`; poll and claim after expiry hold the attempt | offer-expiry test |
| Claim refusal audit rolled back | every refusal written in its own transaction | read back through a separate SQLite connection |
| Bind to exact permit, simulation/spec and principal; allowlist; no escalation | `offer` takes the frozen contract permit and accepts it only if the contract's `permit()` re-derives it from the registry; `claim`/`complete` require `permit_sha256`; worker names derive only from the certificate principal; principal allowlist | registry-mismatch (6 cases), bad-permit (8), unowned-worker, principal and digest binding, fake-vs-live tests |
| Receipt size/encoding with #6/#7; keep bytes and submitter | uses the frozen ORCH-004 R1 contract (`a574e06`, merged into this branch as the pinned base): exact canonical bytes, at most 8192, checked by the contract's `decode_receipt()` and `validate()`; stored with digest, submitter and time. My `1eb50d5` proposal is superseded | exact-bytes test and 16 tamper or malformed cases |
| Remove or disable remote signal | removed; no signal or approval operation exists | test for all three roles |
| Connection/resource limits; expiry and revocation in live sessions | connection cap, handshake, idle, per-session request and lifetime limits, 64 KiB frames; per-request `notAfter` and deny-list check closes the session | expiry, revocation, lifetime, cap, idle and request-cap tests |
| Demonstrated vs planned | §5–§7 of the proposal mark each item; planned checks 11–12 added | proposal |
| Decision comparison with Temporal-native and existing tunnel approaches | new §3a: native Temporal (D), restricted controller-initiated SSH (S), gateway (E). **R1 recommends S for stage 1**, with E as the fallback; a falsifying experiment is specified | proposal §3a, references [1][8] |

**Tests:** `python3 -W error::ResourceWarning -m unittest tests.test_remote_security`:
41 passed, two consecutive runs, about 25 s each.
`python3 -m unittest discover`: 193 run, OK, 38 skipped (opt-in Temporal; the
count includes ORCH-004's tests from the merged pin).
`python3 -m examples.demo`: exit 0. `git diff --check`: clean.

**Limits:** the history used in startup reconciliation is a fake mapping, not
real Temporal history. Nothing about SSH, Temporal authorization or an overlay
was run; this host has no `sshd`. The §3a cost estimates are mine, from
documentation, not measurements.

## Delivered (R0)

- `docs/remote-worker-security.md`, covering:
  - a non-sensitive inventory and an operator checklist;
  - a threat model (T1–T12);
  - options A–E compared against vendor documentation;
  - the recommendation: stage 1 is a controller-side mTLS worker gateway
    over a deny-by-default overlay, with Temporal kept on loopback and one
    authorized worker; stage 2 is Temporal frontend mTLS plus an Authorizer
    plus separate namespaces;
  - identities, the certificate lifecycle and failure behaviour;
  - cross-host attempt ownership;
  - acceptance criteria, split into what is demonstrated and what is
    planned;
  - a staged runbook that stops before deployment.
- `remote_security/pki.py`: a disposable test PKI using the system OpenSSL
  CLI. It can issue, revoke, and produce current or stale CRLs. Fixtures
  only.
- `remote_security/gateway.py`: a reference enforcement boundary. It does
  TLS 1.3 mTLS with the CRL required, maps a SPIFFE-style URI SAN to a role,
  enforces a closed per-role allowlist, and keeps an SQLite attempt ledger
  with atomic claims, fencing, expiry to hold and operator reconciliation.
  It uses the standard library only, binds to loopback only and executes
  nothing from requests. **It is not Temporal and not a deployment.**
- `tests/test_remote_security.py`: 23 tests covering the negative checks and
  the ownership rules. They skip if `openssl` is absent.

## Environment and commands

Debian 13 aarch64, CPython 3.13.5, OpenSSL 3.5.7. No pip, temporalio,
Temporal CLI, Docker or `sshd`, and none were installed.

| Command | Result |
|---|---|
| `python3 -m unittest -v tests.test_remote_security` | 23 passed, about 12 s, no ResourceWarnings with `-W error::ResourceWarning` |
| `python3 -m unittest discover -v` | 160 run: 126 passed, 34 skipped (opt-in Temporal SDK tests; SDK not installable here), 0 failures |
| `python3 -m examples.demo` | PASS |

## Limitations (stated plainly)

- **What the harness does and doesn't show.** It demonstrates OpenSSL's
  certificate checks through Python `ssl`, and the reference gateway's rules.
  It does **not** demonstrate Temporal frontend mTLS, any Temporal
  Authorizer or ClaimMapper, Tailscale, WireGuard or real hosts. Those are
  the planned integration checks in §7 of the proposal.
- **One inference.** "A namespace-scoped worker credential can poll every
  task queue in the namespace" is inferred from the documented per-namespace
  role model; the documentation doesn't state it. It must be verified on a
  real server before stage 2.
- **TLS config changes on Temporal.** The Temporal docs I read mention no
  TLS certificate hot reload and no CRL or OCSP, and they say configuration
  changes need a restart. Stage 2 revocation therefore relies on short
  lifetimes plus removing the overlay device.
- **The gateway is a reference model.** A production gateway needs its own
  hardening review: rate limits, connection-age caps, log handling and
  service supervision.
- **Inventory gaps.** I have no access to the Mac Studio or the MacBook, so
  their inventory is reported or pending (operator checklist).

## Interface security review (ORCH-004 PR #7 at 2d4703b, ORCH-005 PR #6 at 7628a59)

Posted on the respective pull requests. In summary, for later cross-host
use:
1. Permit `worker` labels must be bound to an authenticated transport
   identity.
2. Attempt IDs must be issued centrally and unique, not derived from the
   task kind.
3. `receipt_sha256` is worker-asserted consistency, not authenticity; store
   the bytes together with the authenticated submitter.
4. Keep `simulated` (or a worker class) in the permit, so fake and live
   receipts can't satisfy each other's permits.
5. Put the provider-spec digest in the permit.
6. Namespace separation is the only native Temporal boundary, and the v2
   live and v3 fixture queues both sit in `default`. Split namespaces before admitting any remote SDK worker.

None of these block local fake-only work.
