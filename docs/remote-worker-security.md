# Remote worker connectivity: threat model and proposal (ORCH-006)

Status: **proposal and offline harness only, revision R2.** Nothing here has been deployed.

> **Current decision (R2, Director 2026-12-20 16:14 UTC):** the first remote
> experiment uses **restricted controller-initiated SSH**. See
> [ADR 0001](adr/0001-restricted-ssh-fixture-transport.md) and the
> [operator runbook](remote-worker-ssh-runbook.md). The gateway (option E)
> and its harness are **reference and fallback only**: not production
> approved, and no further gateway, ledger or PKI engineering. Where older
> sections below say "recommended", they record the R0 position.
The loopback-only Temporal, UI and database deployment stays as it is. No real
certificates, network changes, public endpoints or credentials are involved.
[Allocation](../coordination/ORCH-004-006.md) · [Report](../coordination/ORCH-006-report.md)

**R1 change (read §3a first).** The Director's 12:25 review and AC-001 asked
for a comparison with native Temporal authorization and with restricted,
controller-initiated SSH. Having made it, I now recommend **restricted SSH**
for the single-worker stage-1 pilot, and keep the gateway only as the fallback
if SSH fails a stated requirement. The gateway harness stays as the reference
for the binding, fencing and evidence rules, which apply to any transport.
This is a recommendation; the decision is the Director's.

**Original summary (R0):** a stock Temporal frontend with mTLS but no Authorizer gives
every certificate holder unrestricted API access, including approval signals
and the workflow task queues. A worker host runs LLM agents, so it must hold
nothing that can approve, review, schedule or reach Temporal. For the first
remote pilot, Temporal therefore stays on loopback. One remote worker reaches
a small **controller-side worker gateway** over a deny-by-default private
overlay. The gateway uses mTLS with a private CA, a closed per-identity
allowlist and a central, fenced attempt ledger. SDK-native remote Temporal
workers become a later stage, behind frontend mTLS, an Authorizer with
distinct identities, and separate namespaces.

## 1. Inventory (non-sensitive)

| Host | Role | Facts | Source |
|---|---|---|---|
| Mac Studio (Apple Silicon M1) | controller | Docker Desktop. `temporalio/auto-setup:1.29.7`, `postgres:16.11-bookworm`, `temporalio/ui:2.47.0`. Temporal API on `127.0.0.1:17233`, UI on `127.0.0.1:18080`, PostgreSQL not published. Native Codex 0.179.0 ran the accepted ORCH-001 pilot. | `deployment/`, ORCH-001 and ORCH-004–006 records. Reported, not re-verified by Bauhaus. |
| MacBook | remote native worker | **Unknown.** Collect with the checklist below. | operator |
| Linux ARM64 | worker or container | Inspected by Bauhaus: Debian 13 aarch64, CPython 3.13.5, OpenSSL 3.5.7 (TLS 1.3), OpenSSH client (no `sshd`). No Docker, temporalio, Temporal CLI or pip. Claude Code 2.1.353 bundled with an editor extension, not on `PATH`. | `uname`, `/etc/os-release`, `--version` only |

Operator checklist for the MacBook and the Mac Studio. **Share no
hostnames, IP addresses, MAC addresses, user names or network names**:
`uname -sm`, `sw_vers -productVersion`, `python3 --version`,
`openssl version` (macOS ships LibreSSL; note which), `codex --version` or
`claude --version` if installed, and yes or no answers to: on the same LAN
as the controller, ever on untrusted Wi-Fi, FileVault on, firewall on, an
overlay VPN (Tailscale or WireGuard) already installed.

**Assumption:** the workers are **not** on a shared trusted LAN. A laptop
roams, and a home LAN has other devices.

## 2. Threat model

**Assets**
- Approval and review authority: arm, approve, deny, accept, reject.
- Workflow state and history.
- Attempt ownership and receipts.
- Provider logins and quota on worker hosts.
- The controller host and its database.
- The integrity of evidence handed to the Director.

**Actors**
- Operator (Nick): trusted, the only approver.
- Director: no credentials; reviews evidence on GitHub.
- LLM CLIs on worker hosts: **semi-trusted**. They are exposed to prompt
  injection, and no OS sandbox is claimed (ORCH-003 and ORCH-005).
- Other users and processes on a worker host.
- LAN and Internet attackers.
- A lost or stolen laptop.
- A compromised overlay coordination service.
- Local callers on the controller: loopback is not authentication.

**Trust boundaries**
- Controller host ↔ worker host: **the main new boundary**.
- Operator ↔ Temporal: today the operator is local on the controller.
- Worker process ↔ agent CLI subprocess.
- Overlay control plane ↔ data plane.

| # | Threat | Consequence | Mitigation in the proposal |
|---|---|---|---|
| T1 | Any party that can reach the Temporal frontend calls any API. With no Authorizer, "every request is allowed" [1][2]. | Approve, signal, terminate, reset, read history. | Temporal stays on loopback (stage 1). Stage 2 requires an Authorizer as well as mTLS. |
| T2 | A compromised worker host uses its own credential to approve or accept its own attempt. | Self-authorized live runs and fabricated acceptance. | Worker identities have **no** signal or review rights (allowlist, demonstrated). Operator signals stay local. |
| T3 | A worker polls queues that aren't its own, including **workflow task queues**, which lets it complete workflow tasks and so issue commands for those workflows. | Arbitrary workflow commands, cross-task interference. | Stage 1: workers can't reach Temporal at all. Stage 2: separate namespaces plus an Authorizer. **Task queues are not a security boundary**: the documented default authorizer grants roles per namespace and system, with no task-queue scope [1][2]. *Inference, not documented:* a worker credential scoped to a namespace can poll every queue in it. |
| T4 | An impostor controller collects receipts or hands out work. | Misdirected evidence, tasks from an attacker. | The worker pins the private CA and verifies the controller's name (demonstrated). |
| T5 | Duplicate execution across hosts: a lease expires while the remote process still runs, or the same attempt name exists on two hosts. | Double spend, conflicting receipts. | A central atomic claim with a fencing token; expiry goes to hold; replacement only by operator reconciliation under a new ID (demonstrated). Local markers stay as a second fence. |
| T6 | A stolen certificate or laptop. | Impersonation until revoked. | Short-lived leaf certificates, a CRL required and current, a live-session deny list (demonstrated), overlay device removal, and a worker identity that can only act on its own offered attempts. |
| T7 | Plaintext on LAN or Wi-Fi. | Disclosure and tampering. | TLS 1.3 only (TLS 1.2 refused, demonstrated) inside an encrypted overlay. |
| T8 | The Temporal UI has no authentication. | Full read and write through the UI. | It stays on loopback. Stage 2 needs UI SSO (`TEMPORAL_AUTH_*`) [1]. |
| T9 | Database exposure. | Total compromise of state. | PostgreSQL stays unpublished. Stage 2: DB TLS [1]. |
| T10 | A compromised overlay control plane adds a node. | A rogue peer on the overlay. | Tailnet Lock [5]. mTLS is still required at the gateway, so overlay membership alone grants nothing. |
| T11 | Secrets in Git or Temporal history. | Credential disclosure. | Keys are generated on each host and never leave it. Signals carry no secrets. Test PKI is disposable. |
| T12 | Clock skew. | Spurious validity failures, or wrong expiry decisions. | NTP on all hosts. Leases use the controller's clock only. Certificate validity has margins. |

Out of scope: denial of service against the controller, provider-side
compromise, and hardening the operator's own workstation.

## 3. Options compared (vendor documentation checked 2026-12-20)

| Option | Authentication | Authorization | Approval signals protected from workers? | Revocation | Change to current deployment |
|---|---|---|---|---|---|
| A. Overlay only (Tailscale or WireGuard) to port 17233 | device keys [4][6] | network-level (port) only | **no**: every reachable process is a Temporal admin (T1) | remove device or peer | expose 17233 on the overlay |
| B. SSH local forward to 17233 | SSH keys or certificates | none beyond SSH | **no**, same as A | key removal or KRL | enable an SSH server on the controller |
| C. Temporal frontend mTLS (`requireClientAuth`, `clientCaFiles`) [2] | client certificate | **none** without an Authorizer: authentication only [1][2] | **no** | short lifetime only. No CRL/OCSP documented, and TLS config changes need a server restart [2] | new server TLS config |
| D. C plus the built-in Authorizer and JWT ClaimMapper [1][2] | client certificate plus JWT | per **namespace** roles (read, write, worker, admin) plus system role. No task-queue scope documented [1][2] | yes, if workers get only worker-type roles and approvals live in a namespace they can't write | token expiry, JWKS refresh (`refreshInterval` defaults to 0: never) [2] | run a token issuer and JWKS. Mapping **certificate subjects** to roles needs a custom ClaimMapper compiled into a custom Go server [1] |
| **E. Controller-side worker gateway (R0 recommendation; now reference and fallback only)** | client certificate, TLS 1.3, CRL required | closed per-identity allowlist; the worker acts only on its own offered attempts (demonstrated) | **yes**: workers never reach Temporal | CRL plus live deny list plus short lifetime plus overlay removal (demonstrated, apart from the overlay) | none to Temporal. A new small service on the controller, bound only to the overlay address |

Notes on A–D:
- **Tailscale.** Grants deny by default, take `src`, `dst` and `ip` such as
  `tcp:7233`, and the union of all matching grants applies [3].
  Tagged-device keys don't expire by default, and auth keys last 1 to 90
  days [4]. Tailnet Lock requires new node keys to be signed by trusted
  nodes, and the control plane must be trusted on first use [5].
- **WireGuard.** It authenticates peers by static public keys and AllowedIPs
  ("cryptokey routing"). Key distribution is out of its scope [6], and it
  has no built-in expiry or application identity.
- **What the overlay is for.** In E it provides reachability and encryption
  only; authorization lives in the gateway.

## 3a. Decision comparison (R1): what each stage-1 transport costs

Requirement restated: one remote fixture worker; Temporal stays the only
scheduler and keeps `maximum_attempts=1`; the worker can never approve,
review, schedule or reach Temporal; one attempt per approved permit; results
are worker assertions bound to the exact permit; failures end in a hold that
only the operator resolves. "Build nothing" is not enough: today there is no
remote path at all, and a raw overlay to 17233 is option A (unsafe, T1).

| | D. Native Temporal remote worker | S. Restricted controller-initiated SSH | E. Gateway (this harness) |
|---|---|---|---|
| New components | Frontend TLS config, an Authorizer and ClaimMapper (JWT issuer, or a custom Go server build to map certificate subjects), separate namespaces, port 17233 on the overlay, UI SSO | `sshd` on the worker (macOS Remote Login), one `authorized_keys` line, a fixed entry script (about 100–150 lines) and a controller activity that runs `ssh` | A new long-lived controller service (about 700 lines in this harness), a new protocol, a private CA with a CRL calendar, a worker polling loop |
| Who holds a credential to whom | The worker holds a Temporal credential | **The worker holds nothing on the controller.** The controller holds one SSH key for the worker | The worker holds a gateway certificate |
| Authorization | Per namespace (read, write, worker, admin) [1]. The worker role's exact API set, including whether it can signal, is **not documented**; no task-queue scope is documented | `restrict` disables forwarding, PTY and `~/.ssh/rc`; `command=` forces the entry script and ignores the client's command; `from=` pins the controller; `expiry-time=` bounds the key [8] | Closed per-role allowlist and registry binding (demonstrated) |
| Approval reachable from the worker? | Only if the namespace split and worker role are right; unverified | **No path exists**: the worker never connects out | No (demonstrated) |
| Attempt fencing | The ORCH-004 contract permit and worker fence dir; Temporal handles dispatch | Same: contract permit, worker fence dir. No ledger needed: Temporal history holds the attempt, and the worker can't push late results | Needs its own durable ledger (added in R1), offer expiry, leases, late quarantine: partly a second copy of Temporal's job |
| Disconnect / restart | Activity heartbeat timeout → hold. Worker may still run | SSH drop → the activity fails → hold. The remote run may continue; a read-only `inspect <attempt_id>` verb fetches the receipt for the operator | Lease expiry or restart → hold; late completions quarantined (demonstrated) |
| Revocation | No CRL/OCSP documented; TLS changes need a restart [1][2] | Delete the key line, `expiry-time=`, or a KRL via `RevokedKeys` [8]. An open session lasts until the controller's wall timeout kills it; sshd has no total-lifetime cap | CRL plus live deny list, per-request expiry check, session cap (demonstrated) |
| Exposure | Temporal frontend on the overlay | An inbound `sshd` on the worker; must be reachable only from the controller over the overlay. **To verify:** on macOS, Remote Login listens on all interfaces, so this needs the overlay grant plus the packet filter | A gateway port on the controller; worker needs no inbound port (better for a roaming laptop without an overlay) |
| Negative tests possible here | Need a real Temporal server | Need an `sshd` (not on this Linux host); all are standard OpenSSH behaviour | 41 offline tests (demonstrated) |
| Operational cost | Highest: server config and restarts, JWT or custom build, namespaces | Lowest: tools already on macOS, one key, one script | Medium: a service to run, a CA, CRL publication every 3 days or it locks everyone out |
| Reversal | Revert server config | Turn off Remote Login, delete the key | Stop the service, revoke certificates |

**What each still needs from us, whichever is chosen:** the ORCH-004
contract's permit check and validator, the worker fence directory, the exact receipt bytes with digest and
submitter, closed hold reasons, and operator-only reconciliation. AC-001
lists these as the project-specific part. None of them is transport.

**Recommendation (R1).** Use **S** for the single-worker fixture pilot. It
adds the fewest components, the worker holds no credential to the
controller, and Temporal stays the only scheduler with no second ledger.
Choose **E** only if a requirement rules S out, for example a worker that
cannot accept an inbound connection even over the overlay. **D** waits until
several SDK-native remote workers are needed, and then needs its own review.

**Smallest falsifying experiment (proposed, not authorized):** on the
MacBook, with Nick's approval, add one `restrict,from=,command=,expiry-time=`
key for a fixture entry script reachable only over the overlay. Pass if all
of these hold: a requested shell, PTY, port forward or other command runs
only the entry script or is refused; a connection from any other address or
key is refused; a mismatched permit is a pre-reservation hold; a second
delivery of the same `attempt` is `already_reserved`; killing the SSH
client mid-run leaves a hold, and `inspect` returns the receipt. Fail, and
revisit E, if Remote Login cannot be confined to the overlay, or if any
refusal above does not hold.

## 4. Gateway design (R0 recommendation, kept as the fallback; superseded by ADR 0001)

### Stage 1 (initial remote pilot): one authorized worker, option E

```
 MacBook (worker/macbook)                     Mac Studio (controller)
 ┌──────────────────────┐   overlay, TLS 1.3   ┌────────────────────────────────────────┐
 │ worker loop          │──── mTLS ──────────▶ │ worker gateway (overlay IP only)       │
 │  ORCH-001 marker     │  poll/claim/         │  allowlist + attempt ledger (SQLite)   │
 │  agent CLI (fixture) │  heartbeat/complete  │        ▲ offer/expire/status (local)    │
 └──────────────────────┘                      │ controller activity worker ──▶ Temporal │
                                               │ (only Temporal worker; loopback 17233) │
                                               └────────────────────────────────────────┘
```

**Temporal**
- It stays as deployed, on loopback, with no new port.
- A controller-side activity is the only Temporal worker for remote tasks.
- That activity offers an attempt in the gateway ledger and heartbeats to
  Temporal. It returns the worker's receipt bytes, their digest and the
  **authenticated submitter**, or a hold. Temporal remains the scheduler:
  the gateway schedules nothing and makes no retry decisions.

**Gateway**
- It binds only to the controller's overlay address and never `0.0.0.0`.
- TLS 1.3, client certificates required from one private CA, strict X.509,
  and a CRL that must be present and current.
- Identity is exactly one URI SAN, `spiffe://<domain>/<role>/<name>`.
- Closed allowlist:

  | Role | May |
  |---|---|
  | worker | `poll` offers for its own registry entries, `claim` / `heartbeat` / `complete` them |
  | controller (local activity) | `offer`, `expire`, `collect`, `status` |
  | operator (local only in stage 1) | `reconcile`, `status` |

  R1: there is **no** signal or approval operation at all. Approvals stay
  local to the controller.

- Requests are strict JSON data with exact key sets: no duplicates, bounded
  size, never executed.

**Overlay**
- Prefer Tailscale with **tagged** devices, Tailnet Lock and one grant only:
  `src: tag:santa-worker-macbook`, `dst: tag:santa-controller`,
  `ip: tcp:<gateway port>`.
- No grant covers 17233, 18080 or 5432. No `*` grants. One-off, pre-signed
  auth keys.
- Alternative: point-to-point WireGuard with `AllowedIPs` /32, plus the
  controller's packet filter limiting the gateway port to the peer.
- Either way, the overlay is a second layer, not the authorization.

**Single-worker enforcement**, five independent checks, each of which must
hold:
1. The overlay policy admits one worker device.
2. The CA has issued exactly one worker certificate.
3. The gateway configuration names exactly one worker principal.
4. The ledger offers only to that name.
5. The worker's local same-host reservation marker (ORCH-001 pattern).

### Stage 2 (later, only if SDK-native remote workers are needed): option D, hardened

- Frontend and internode TLS with `requireClientAuth`.
- An Authorizer with distinct operator, controller and worker identities.
- **Separate namespaces per trust zone**: live and fixture, and one per
  worker class.
- UI SSO and DB TLS.
- Workers hold only worker-type roles in their own namespace. Approval
  workflows live in a namespace workers can't write.
- This needs its own review and its own negative tests against a real
  Temporal server. The harness here does not cover it.

## 5. Identities, certificates and lifecycle

**Identities**, with no sharing:

| Identity | Rights |
|---|---|
| `operator/nick` | reconcile, approve and review (initially local only) |
| `controller/studio` | the controller-side activity: offer and expire |
| `worker/macbook`, `worker/linux-arm64` | one each |
| Director | none |
| Reviewers | act through the operator |

**Private CA**
- The root key stays offline, encrypted, on the operator's machine (or a
  hardware token if one is available). It never sits on the controller or
  a worker.
- It signs short-lived leaves: worker certificates for 14 days or less,
  the gateway's server certificate for 30 days or less.
- Worker leaves carry EKU `clientAuth` only (a server-only EKU is refused,
  demonstrated). The server leaf carries `serverAuth` and its DNS name.

**Issuance**
- Each host generates its own key (EC P-256) and sends a CSR. Private keys
  never leave the host. Files are mode 0600 and owned by the worker's
  account.
- The operator checks the CSR's SAN against the allowlist before signing.

**Rotation**
- Reissue at about two-thirds of a certificate's lifetime.
- The gateway reloads its context without dropping its policy (demonstrated).

**Revocation, in layers**
1. Revoke the certificate and publish a CRL. The gateway refuses new
   handshakes (demonstrated).
2. Add the serial to the live deny list. Existing sessions are refused on
   their next request (demonstrated).
3. Remove the overlay device.
4. Short lifetimes bound any gap.

A CRL past its `nextUpdate` makes the gateway **refuse everyone**
(demonstrated: fail closed). So CRL publication needs a calendar, with
`nextUpdate` at 7 days or less and republishing every 3 days.

**Failure behaviour.** Every failure ends in "no new work":

| Failure | Behaviour |
|---|---|
| CA or CRL file missing at start | the gateway refuses to start (demonstrated) |
| CRL stale | all handshakes refused (demonstrated) |
| Certificate expired, not yet valid, wrong CA, revoked or wrong EKU | refused (demonstrated) |
| Malformed identity (no URI, two SANs, foreign domain) | `identity_rejected` (demonstrated) |
| Gateway unreachable | the worker can't claim. Offers expire at their own deadline to `held` and are **never re-offered** (demonstrated) |
| Connection lost mid-run | the lease expires to `held`. The remote process may still be running: the operator reconciles; nothing auto-replaces it (demonstrated) |
| Late completion for a held attempt | refused, its bytes quarantined (at most 4) for the operator, state stays `held` (demonstrated) |
| Stale fence, wrong worker | `fenced`, audited, state unchanged; a stranger cannot hold someone else's attempt (demonstrated) |
| Receipt digest mismatch, malformed or tampered receipt from the owner | `held` with that reason (demonstrated) |
| Gateway restart | ledger reopened from disk; every offered or claimed attempt becomes `held` (`restart`); nothing serves until startup reconciliation passes (demonstrated against a fake history) |
| Ledger disagrees with controller history, or is unreadable or foreign | the gateway refuses to start (demonstrated) |
| Certificate expires or is revoked during a session | the next request is refused and the session closed (demonstrated) |

## 6. Cross-host attempt ownership

Neither mTLS nor Temporal retry settings give exactly-once execution. mTLS
says *who* is connected. `maximum_attempts=1` stops Temporal re-dispatching,
but it doesn't fence a second host, a restored disk or a process that
outlives its lease. The proposal:

**Central claim**
- The controller's ledger issues attempt IDs. An ID is unique and never
  reused, and must not be derived from the task kind alone.
- `claim` is a single `BEGIN IMMEDIATE` transition from `offered` to
  `claimed`, allowed only for the assigned worker. It returns a fresh
  128-bit fence. Only its hash is stored.
- Under an 8-way race exactly one claim wins (demonstrated).

**Fencing**
- Every `heartbeat` or `complete` must present the current fence, from
  the assigned worker identity. A wrong fence or another worker's identity
  gets `fenced`, and there is only one submission (demonstrated).

**Expiry**
- Expiry moves `claimed` or `offered` to `held`, never back to `offered`
  (demonstrated). A lease expiry is **not** evidence that the process
  stopped.

**Reconciliation**
- Only the operator can do it, only from `held`, and only under a **new**
  attempt ID. The old record keeps `replaced_by` and its audit trail
  (demonstrated).

**Receipts** (R1: the frozen ORCH-004 R1 contract,
`temporal_spike/task_contract.py` at `a574e06`)
- The worker sends the contract's exact canonical receipt bytes (at most
  8192, ASCII canonical JSON) inside the gateway frame. The gateway calls
  the contract's own `decode_receipt()` and `validate()` against the stored
  permit and registry, so it defines no schema of its own. It stores the
  bytes, their SHA-256, the authenticated submitter and the receive time.
- One transport detail: a receiptless hold has `receipt_sha256: null`, but
  `decode_receipt()` always sets it, so the gateway restores null before
  `validate()` for holds with no evidence and no execution. Flagged on #5
  for Codex to confirm.
- The digest proves only that the stored bytes are the bytes received. A
  remote result is worker-asserted evidence, not proof of execution.

**Binding (R1)**
- `offer` takes the full contract permit. The gateway accepts it only if
  the contract's `permit()` re-derives exactly that permit from the
  registry, so `simulated`, `worker_spec_sha256`, the kind, the limits and
  the UUIDv4 `attempt` all bind, and fake and live entries never
  interchange (demonstrated). Each registered worker also needs one
  allowlisted owner principal in the gateway configuration.
- `claim` and `complete` must present the stored `permit_sha256`. Worker
  names come only from the registry entries whose principal is the caller's
  certificate; nothing the caller labels itself is trusted (demonstrated).
- Principals not on the configured allowlist are refused even with a valid
  certificate (demonstrated).

**Durability (R1)**
- The ledger is a SQLite file with WAL and `synchronous=FULL`, one
  `BEGIN IMMEDIATE` transaction per transition. Deadlines are wall-clock
  (monotonic time does not survive a restart); a backwards step can only
  extend a deadline, never revive a held attempt.
- On start: integrity and schema checks, then reconciliation against the
  controller's history (attempt ID to permit digest, and whether offered).
  Any disagreement refuses startup. All offered or claimed attempts become
  `held`. Nothing is served before this passes (demonstrated with a fake
  history; real Temporal history is a planned check).
- Every refusal is written in its own transaction, so it survives the
  refusal it records (demonstrated with a separate connection).

**Connection and credential limits (R1)**
- At most 16 concurrent connections (others are closed at once), a 5 s
  handshake timeout, 30 s idle timeout, 256 requests and 300 s per session,
  and 64 KiB per request line.
- On every request the gateway re-checks the certificate's `notAfter`
  against its clock and the live revocation deny list. Expired or revoked
  credentials, an expired session, an unknown principal or an oversize
  frame close the session after the refusal, so an existing session cannot
  outlive its credential by more than one request (demonstrated).

**Second fence:** the worker keeps its local same-host reservation marker.

**This guarantees** a single claim and a single accepted submission per
attempt. **It does not guarantee** that the side effect ran only once:
a held attempt may still have run.

## 7. Acceptance criteria

**Demonstrated offline** (`tests/test_remote_security.py`, 41 tests,
reference gateway, disposable PKI, temporary SQLite file, 127.0.0.1 only).
These show the harness's behaviour, not a deployment:
- no client certificate, untrusted CA, expired, not yet valid, revoked and
  server-only EKU are all refused;
- a stale CRL refuses everyone, and a missing CRL refuses to start;
- a TLS 1.2-only client is refused;
- the worker refuses an impostor controller (wrong name, wrong CA);
- malformed identities are rejected;
- no remote signal or approval operation exists for any identity;
- workers can't offer, expire, collect, reconcile or read status;
- valid certificates outside the allowlist are refused, and audited;
- operator and controller powers are disjoint;
- strict request parsing: duplicate keys, extra keys, unknown ops, NaN,
  invalid UTF-8, deep nesting and oversize lines;
- revocation, certificate expiry and session lifetime end live sessions;
  connection cap, idle timeout and per-session request cap;
- refusal audit rows are committed despite the refusal;
- offers bind to the registry (mode, spec digest, kind; fake and live never
  interchange); claims bind to the permit digest and principal;
- two attempts of the same kind stay independent; a single claim under a
  race;
- exact receipt bytes and submitter stored; replay and conflicting
  completions refused, the first stands;
- 14 tampered or malformed receipts each hold the attempt with a closed
  reason; a stranger's garbage cannot hold someone else's attempt;
- provider holds: pre-reservation holds must carry no evidence,
  post-reservation holds must carry their receipt;
- offer expiry and lease expiry hold and are never re-offered; late
  completions are quarantined with their bytes;
- restart holds in-flight attempts, keeps submitted evidence, and refuses
  to start on any ledger/history disagreement or an unreadable or foreign
  file;
- closure only by operator reconciliation, replacement only by an attempt
  the controller has already offered.

**Planned integration checks.** These are **not** demonstrated. Run them on
real hosts only after Director review and Nick's approval:
1. From the worker host over the overlay, connecting to 17233, 18080 and
   5432 on the controller fails. The gateway port connects.
2. From another overlay device and from the LAN, the gateway port is
   unreachable.
3. On the controller, no listener sits on `0.0.0.0` or `::` for 17233,
   18080, 5432 or the gateway.
4. The real gateway, using fixture certificates from an untrusted CA plus
   an expired one and a revoked one, refuses each, and a real worker
   certificate succeeds.
5. Tailnet Lock reports enabled, and the policy file contains exactly the
   one grant.
6. Removing the worker device and revoking its certificate: measure how
   long until refusal, and record the measured times.
7. End to end with the fixture task only: offer, claim, complete, Temporal
   result, review. History shows one scheduled and one completed controller
   activity.
8. Disconnect mid-attempt: the attempt holds and nothing is re-offered. The
   operator reconciles.
9. The UI is still loopback only.
10. Stage 2 only, with a real Temporal server: a worker identity can't
    signal, can't poll other namespaces, and gets no system role.
11. Startup reconciliation against **real** Temporal history (not the fake
    mapping used offline), including a deleted or replaced ledger file.
12. If option S is chosen (§3a), its experiment replaces checks 4 and 6–8.

## 8. Staged operator runbook for the gateway (R0; superseded by the [SSH runbook](remote-worker-ssh-runbook.md))

Each stage ends with evidence posted for Director review. Nothing proceeds
without Nick's approval of that stage. Rollback at any stage: stop the
gateway, remove the overlay device and grant, revoke the certificates.
Temporal is untouched throughout.

0. **Inventory and decisions.** Run the checklist in §1. Decide between
   Tailscale and WireGuard, choose the identity names and the fixture-only
   scope. Post sanitized answers.
1. **CA ceremony (dry run first).** Run `python3 -m unittest
   tests.test_remote_security` on the operator machine. Then create the
   offline root, publish the first CRL with `nextUpdate` at 7 days or less,
   and record the CA fingerprint in the private operator notes, not Git.
2. **Overlay, deny by default.** Install it on the controller and the one
   worker. Apply the single grant, enable Tailnet Lock, and confirm checks
   1–2 and 5. No Temporal, UI or DB port is granted.
3. **Gateway on the controller.** Run it bound to the overlay address, with
   the fixture allowlist. Run check 3, then check 4 using fixture
   certificates only.
4. **Worker enrolment.** The worker generates its key and CSR. The operator
   checks the SAN and signs. Run check 6, and then a fixture end-to-end
   (checks 7–8).
5. **Stop.** Director review of the evidence. Any live provider task over
   this path needs a separate authorization, as do stage 2 and any second
   worker.

## References

1. Temporal, *Platform security features* (self-hosted): https://docs.temporal.io/self-hosted-guide/security
2. Temporal, *Service configuration reference*, `global.tls` and `authorization`: https://docs.temporal.io/references/configuration
3. Tailscale, *Grants syntax*: https://tailscale.com/docs/reference/syntax/grants (and *Policy file*: https://tailscale.com/docs/reference/syntax/policy-file)
4. Tailscale, *Auth keys*: https://tailscale.com/docs/features/access-control/auth-keys
5. Tailscale, *Tailnet Lock*: https://tailscale.com/docs/features/tailnet-lock
6. WireGuard, *Conceptual overview and cryptokey routing*: https://www.wireguard.com/#cryptokey-routing
7. Temporal Python SDK, `TLSConfig`: https://python.temporal.io/temporalio.service.TLSConfig.html
8. OpenBSD manual, *sshd(8)* (AUTHORIZED_KEYS FILE FORMAT: `restrict`, `command=`, `SSH_ORIGINAL_COMMAND`, `from=`, `expiry-time=`) and *sshd_config(5)* (`RevokedKeys` with KRL, `TrustedUserCAKeys`, `ClientAliveInterval`): https://man.openbsd.org/sshd, https://man.openbsd.org/sshd_config

Documented facts are cited above. Statements the documentation doesn't
make are marked as inference, notably that a namespace-scoped worker
credential can poll every task queue in that namespace. Confirm each one
against a real server in stage 2 before relying on it.
