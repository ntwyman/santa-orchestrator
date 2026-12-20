# Remote worker connectivity: threat model and proposal (ORCH-006)

Status: **proposal and offline harness only.** Nothing here has been deployed.
The loopback-only Temporal, UI and database deployment stays as it is. No real
certificates, network changes, public endpoints or credentials are involved.
[Allocation](../coordination/ORCH-004-006.md) · [Report](../coordination/ORCH-006-report.md)

**In short:** a stock Temporal frontend with mTLS but no Authorizer gives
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
| **E. Controller-side worker gateway (recommended for stage 1)** | client certificate, TLS 1.3, CRL required | closed per-identity allowlist; the worker acts only on its own offered attempts (demonstrated) | **yes**: workers never reach Temporal | CRL plus live deny list plus short lifetime plus overlay removal (demonstrated, apart from the overlay) | none to Temporal. A new small service on the controller, bound only to the overlay address |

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

## 4. Recommendation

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
  | worker | `poll` its own queue, `claim` / `heartbeat` / `complete` its own offered attempts |
  | controller (local activity) | `offer`, `expire`, `status` |
  | operator | `reconcile`, `status`, and (only if remote operation is ever wanted) `signal` |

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
| Gateway unreachable | the worker can't claim. Offered attempts expire to `held` and are **never re-offered** (demonstrated) |
| Connection lost mid-run | the lease expires to `held`. The remote process may still be running: the operator reconciles; nothing auto-replaces it (demonstrated) |
| Late or stale receipt | rejected as `fenced`, audited, state unchanged (demonstrated) |
| Receipt digest mismatch | `held` (demonstrated) |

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

**Receipts**
- The worker uploads the receipt **bytes** (bounded to 8 KiB). The
  controller stores them with the authenticated submitter.
- The digest proves consistency between the stored bytes and what Temporal
  records. It does **not** prove authenticity beyond "this certified worker
  said so". A remote result is worker-asserted evidence.

**Second fence:** the worker keeps its local same-host reservation marker.

**This guarantees** a single claim and a single accepted submission per
attempt. **It does not guarantee** that the side effect ran only once:
a held attempt may still have run.

## 7. Acceptance criteria

**Demonstrated offline** (`tests/test_remote_security.py`, reference
gateway, disposable PKI, 127.0.0.1 only):
- no client certificate, untrusted CA, expired, not yet valid, revoked and
  server-only EKU are all refused;
- a stale CRL refuses everyone, and a missing CRL refuses to start;
- a TLS 1.2-only client is refused;
- the worker refuses an impostor controller (wrong name, wrong CA);
- malformed identities are rejected;
- workers can't signal, offer, reconcile, expire or read status;
- workers can't poll or claim another worker's queue;
- operator and controller powers are disjoint;
- strict request parsing: duplicate keys, extra keys, unknown ops, deep
  nesting, wrong types and oversize lines;
- revocation reaches live sessions;
- a single claim under a race;
- stale fence and foreign receipt rejected;
- digest mismatch holds;
- lease expiry holds and is never re-offered;
- replacement only by operator reconciliation under a new ID.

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

## 8. Staged operator runbook (stops before deployment)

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

Documented facts are cited above. Statements the documentation doesn't
make are marked as inference, notably that a namespace-scoped worker
credential can poll every task queue in that namespace. Confirm each one
against a real server in stage 2 before relying on it.
