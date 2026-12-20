# ADR 0001: restricted controller-initiated SSH for the first remote fixture experiment

- **Status:** proposed for the experiment only (Director decision on PR #8,
  2026-12-20 16:14 UTC). Not approved for deployment, live providers or more
  than one worker.
- **Owner:** Bauhaus (ORCH-006). **Decider:** the Director. **Operator:** Nick.
- **Challenge:** AC-001 (`docs/architecture-challenge-001.md`) and the
  comparison in `docs/remote-worker-security.md` §3a.
- **Runbook:** `docs/remote-worker-ssh-runbook.md`.

## Context

The pilot needs one remote machine (the MacBook) to run one approved
**fixture** attempt for the controller (the Mac Studio). The following must
all hold:
- Temporal stays the only scheduler, on loopback, with `maximum_attempts=1`.
- The worker can never approve, review, schedule or reach Temporal.
- Each attempt runs at most once per host, bound to the exact permit of the
  frozen ORCH-004 R1 contract.
- Results are worker-asserted evidence, nothing more.
- Any failure ends in a hold that only the operator resolves.

## Decision

The transport for the first experiment is a **standard OpenSSH session that
the controller starts**. On the worker it runs one fixed entry point,
`remote_security/ssh_entry.py`, and nothing else.

**Identity**
- The worker gets a dedicated, non-admin account (for example
  `santa-fixture`) that owns only the checkout and the state root.
- The controller gets one dedicated ed25519 key, used only by the
  controller activity. That key never leaves the controller.

**Worker side.** Two layers, both standard OpenSSH:
- One `authorized_keys` line for that key:
  `restrict,from="<controller address>",expiry-time="<date>",command="<python3> -I <checkout>/remote_security/ssh_entry.py" ssh-ed25519 …`
- A `Match User` block in `sshd_config` for that account: `ForceCommand`,
  public key only, and no PTY, forwarding or user environment.

**Host trust.** The controller pins the worker's host key in its own
`known_hosts` file. It always runs with `StrictHostKeyChecking=yes`,
`BatchMode=yes` and `-F none`.

**Entry point**
- `execute` reads one canonical permit from stdin, at most 4096 bytes.
- The worker re-derives that permit for its own registry name and refuses
  any difference before reserving anything.
- It runs the local fixture once under the same-host fence and writes the
  exact canonical receipt bytes (at most 8192) to stdout.
- `inspect <uuid4>` is read-only. It returns the stored bytes, `RESERVED`
  (reserved but no receipt) or `ABSENT`.
- There is no other verb, and the caller supplies no command or path.

**Controller side**
- The existing workflow issues the UUIDv4 attempt and permit. One activity
  runs `ssh … execute` with the permit on stdin, under the permit's wall
  limit plus a margin.
- The controller checks the bytes with the contract's own
  `decode_receipt()` and `validate()`.
- On a non-zero exit, a timeout or a dropped connection, it records a
  **hold**. It never retries and never replaces the attempt automatically.

**Reconciliation.** The operator runs `inspect` for the attempt recorded in
Temporal history and compares the result against that pinned permit.
Evidence found later is reviewed. It is never auto-accepted.

**No gateway, ledger or PKI.** The gateway harness on PR #8 stays a
reference and the fallback. No gateway service, attempt ledger or PKI is
built for this experiment.

## Why

These points are from §3a.
- It adds the fewest components, and all of them are standard: OpenSSH and
  the existing Temporal workflow.
- The worker holds **no credential to the controller**, so it has no path to
  Temporal or to approvals.
- There is no second scheduler or ledger. Temporal history and the worker's
  fence directory are the only state.
- It is fully reversible by turning Remote Login off and deleting one key
  line.

## Consequences and known limits

- **Inbound listener (operator decision, 2026-12-20).** The worker accepts
  inbound `sshd` on the home LAN. Nick chose **not** to restrict port 22 to
  the controller's address, because admins use SSH from other devices too.
  For the fixture account, confinement is therefore at authentication, not
  at the network:
  - key-only authentication;
  - `from=` pinned to the controller's reserved address;
  - `ForceCommand` and `restrict`;
  - the account switched off outside the experiment window.

  Admin accounts should be key-only. This is weaker than a network-level
  filter, and it is an accepted risk (runbook §1, checks H4b, H5, H5b).
- **Revocation affects new sessions only.** Deleting the key line,
  `expiry-time` or `RevokedKeys` stops new sessions. An open session runs
  until the entry point exits; the fixture wall is 60 s. sshd has no total
  session-lifetime cap. `ClientAliveInterval` only detects dead peers.
- **A dropped connection can leave a run going.** Without a PTY the remote
  process may not get SIGHUP. The fence stops a second run. Stopping the
  first takes `pkill -u santa-fixture` on the worker, an operator action.
- **Evidence is worker-asserted.** The digest shows integrity of the bytes
  received, not that the run happened. There is no OS sandbox, no proof
  that the process tree stopped, and same-host fencing only.

## Fallback and reversal criteria

**Fall back to the gateway (option E)** if any of these hold on the real
hosts:
1. The fixture account can authenticate from anywhere other than the controller, or while switched off (H5, H5b).
2. A client can run anything other than the entry point, or get a PTY or a
   forward (H2, H3).
3. Host-key pinning can't be enforced non-interactively (H1).
4. Enabling Remote Login for the fixture account would broaden access for
   other accounts on the MacBook.

**Revisit native Temporal authorization (option D)** only when several
SDK-native remote workers are needed.

**Reverse the experiment** by:
- turning off Remote Login, deleting the key line, the `Match` block and
  the account;
- removing any packet-filter anchor;
- deleting the controller key and the pinned `known_hosts` entry.

Temporal and its data are never touched.
