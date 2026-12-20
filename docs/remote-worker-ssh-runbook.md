# Operator runbook: restricted-SSH fixture experiment (ORCH-006-R2)

Decision record: [ADR 0001](adr/0001-restricted-ssh-fixture-transport.md).
Status: **plan only.** Nothing here has been run on a real host.

Every stage needs the Director's review of the previous stage's evidence and
Nick's explicit go-ahead. Fixture task only, one worker (the MacBook), one
controller (the Mac Studio).

Never post hostnames, IP addresses, user names, key material or
fingerprints in this repository. Keep them in the operator's private notes.

## 1. What Nick needs to supply first (non-sensitive yes/no or versions)

| # | Fact | Why |
|---|---|---|
| I1 | macOS version on the MacBook and the Mac Studio | `sshd_config.d` include and launchd behaviour differ by version |
| I2 | `python3 --version` that would run the entry point on the MacBook, and whether it is ≥ 3.10 | the frozen contract uses `X \| None` annotations; the Xcode tools Python can be older |
| I3 | Is Remote Login currently on for the MacBook? Which accounts may use it? | the experiment must not widen existing access |
| I4 | Can a dedicated standard (non-admin) account be created on the MacBook? | the separate restricted identity |
| I5 | During the experiment, are both machines on the same private LAN? Does the controller have a stable LAN address (DHCP reservation)? | path choice in §2 |
| I6 | Is any VPN or overlay (Tailscale, WireGuard, other) already installed on both? | prefer existing connectivity before adding any |
| I7 | Is the macOS packet filter (`pf`) already in use for anything? | listener confinement in §6 |

Until these are answered, only the offline work in §5 is possible.

### Answers from Nick (2026-12-20) and what follows from them

| # | Answer | Consequence |
|---|---|---|
| I1 | MacBook macOS 26.7.3, Mac Studio macOS 26.6.2 | Whether `sshd_config.d` is included, and whether `sshd` is launchd socket-activated on all interfaces, is still to be confirmed on the MacBook in stage B (`sshd -T`, `launchctl print system/com.openssh.sshd`). |
| I2 | Python 3.15.3 | Meets the ≥ 3.10 need. The exact interpreter path for `ForceCommand` is recorded privately, and must be owned by root or the fixture account, not writable by others. |
| I3 | Remote Login on, admins only, can change | Change "Only these users" to administrators **plus** `santa-fixture`. That widens access by exactly one restricted account. The admin SSH access already there is not part of this experiment. |
| I4 | A dedicated account can be created | Use a standard, non-admin `santa-fixture` account. |
| I5 | Same home LAN; controller has no fixed address yet | **A DHCP reservation for the Mac Studio is needed**, because `from=` and the `pf` rule key on it. The controller reaches the MacBook by its LAN address or `.local` name; the pinned host key, not the address, identifies it. |
| I6 | No VPN | Path 1 in §2: same LAN, with no new install. The experiment runs only at home. |
| I7 | `pf` not in use | Not used: Nick decided against a port filter (decision 1 below). |

**Nick's decisions (2026-12-20):**
1. **No port filter.** SSH to the MacBook stays reachable from other
   devices, as it is today for admins, provided access is key-based. So
   there is no `pf` rule. Confinement for the fixture account rests on:
   - key-only authentication (`AuthenticationMethods publickey` in the
     `Match` block);
   - `from=` pinning the Mac Studio's reserved address;
   - `ForceCommand` and `restrict`.

   Check H5 therefore becomes "from any other device, the fixture account
   is refused at authentication", not "no TCP connection". This is weaker
   than the ADR's original criterion, and the ADR records it as an
   operator-accepted risk. It is also why admin accounts should be
   key-only (H4b).
2. **Off when away.** The fixture account's Remote Login entry is switched
   off whenever the experiment isn't running, including away from home
   (§7 step 1). Check H5b confirms it.

## 2. Connectivity choice: existing paths before any overlay

Take the first option that passes check H5.

1. **Same private LAN, existing (chosen):** reach the worker on the LAN
   address only when both machines are home. No install and no port filter
   (Nick's decision 1). The fixture account is enabled only for the
   experiment window, and the experiment doesn't run while the MacBook
   roams.
2. **An overlay or VPN already installed (I6):** use it only if its policy can
   limit the controller → worker:22 path to the controller alone.
3. **A new overlay (Tailscale or WireGuard):** needs Nick's separate approval
   for the install. This is not part of this experiment.

## 3. Configuration to apply (stage B, only after approval)

These are templates. Placeholders in `<>` are filled privately.

**Worker (MacBook)**
- Create the standard account `santa-fixture`. Clone the orchestrator at the
  exact pinned commit into its home, owned by it, mode 0700. No other
  account can write it.
- Allow Remote Login for this account only: System Settings → General →
  Sharing → Remote Login → "Only these users".
- `/etc/ssh/sshd_config.d/santa-fixture.conf` (if I1 confirms the include):
  ```
  Match User santa-fixture
      AuthenticationMethods publickey
      PasswordAuthentication no
      KbdInteractiveAuthentication no
      PermitTTY no
      AllowTcpForwarding no
      AllowStreamLocalForwarding no
      AllowAgentForwarding no
      X11Forwarding no
      PermitTunnel no
      PermitUserEnvironment no
      PermitUserRC no
      ClientAliveInterval 15
      ClientAliveCountMax 2
      ForceCommand <python3> -I /Users/santa-fixture/santa-orchestrator/remote_security/ssh_entry.py
  ```
- `~santa-fixture/.ssh/authorized_keys`, mode 0600, one line:
  ```
  restrict,from="<controller address>",expiry-time="<YYYYMMDD>",command="<same as ForceCommand>" ssh-ed25519 <controller public key> santa-controller-fixture
  ```
- Record the host key fingerprint locally:
  `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. Carry it to the
  controller out of band.

**Controller (Mac Studio)**
- Generate a dedicated key on the controller, mode 0600, used only by the
  controller activity: `ssh-keygen -t ed25519 -f <key>`. The private key
  never leaves the controller.
- Write a dedicated `known_hosts` with the pinned worker key, and check the
  fingerprint against the one carried from the worker.
- Every connection uses exactly this command:
  ```
  ssh -F none -i <key> -o IdentitiesOnly=yes -o BatchMode=yes \
      -o StrictHostKeyChecking=yes -o UserKnownHostsFile=<pinned known_hosts> \
      -o HostKeyAlias=santa-worker-macbook -o ForwardAgent=no -o ClearAllForwardings=yes \
      -o RequestTTY=no -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 \
      santa-fixture@<worker address> execute   < permit.json
  ```

## 4. Controller behaviour (one activity, `maximum_attempts=1`)

| Outcome | Controller records | Never |
|---|---|---|
| exit 0, bytes pass `decode_receipt()` and `validate()` against the pinned permit | the worker's result, for review | treat it as proof of execution |
| exit 0, bytes fail validation | hold `invalid_receipt` | accept or retry |
| exit 65 (bad input) or 64 (usage) | hold `permit_mismatch` or `launch_or_io_failure` | retry |
| exit 255 (ssh failure), a timeout, or a dropped connection | hold `launch_or_io_failure`; the run may have started | retry or replace automatically |
| more than 8192 bytes of stdout | kill ssh, hold `output_limit` | read further |

**Reconciliation of a hold** (operator, by hand)
- Run `ssh … inspect <attempt>` for the attempt in Temporal history.
- Exit 0: the bytes are checked against the history's pinned permit and
  reviewed as late evidence.
- Exit 4 `RESERVED`: still running or crashed. Wait for the fixture wall to
  pass, then inspect again. If it persists, stop the run on the worker
  (`pkill -u santa-fixture`) and leave the attempt held.
- Exit 3 `ABSENT`: never reached the worker.
- A replacement is always a **new** workflow with a new attempt.

## 5. Checks already demonstrated offline (no SSH)

| # | Check | Evidence |
|---|---|---|
| D1 | only `execute` and `inspect <uuid4>` exist; 17 other verbs (shell, scp, sftp, rsync, paths, extra words) do nothing and create nothing | `tests/test_ssh_entry.py` |
| D2 | 20 malformed or mismatched permits are refused before any reservation, including wrong worker, `simulated` false, wrong spec, longer wall, bad attempt and extra or missing keys | same |
| D3 | one run per attempt: a redelivery gets `already_reserved`, and the first receipt stands | same |
| D4 | two attempts of one kind stay independent | same |
| D5 | `inspect` is read-only, and tells receipt, reserved-without-receipt and unknown apart; it refuses group-readable, symlinked or non-private state | same |
| D6 | as a script with `-I` and a scrubbed environment, the success bytes pass the controller's own `validate()` | same |
| D7 | the entry point imports nothing from Temporal, sockets, TLS, HTTP or the gateway, and has no `subprocess`/`eval`/`exec`/`shell=True` | same |

## 6. Checks still required on the real hosts (stage C)

Each check needs recorded output in the operator's notes and a sanitized
pass/fail for the Director.

| # | Check | Pass if |
|---|---|---|
| H1 | Connect with an empty or wrong `known_hosts` | refused, no prompt |
| H2 | `ssh … 'sh -c id'`, `ssh … -t`, a `-L`/`-R`/`-D` forward, `scp`, `sftp` | entry point exits 64 or the forward is refused; no shell, no PTY |
| H3 | Another key, the right key from another address, an expired key (`expiry-time` in the past), a password login | refused at authentication |
| H4 | Any other account on the MacBook, with any method | unchanged from I3; never newly allowed |
| H5 | **Fixture account confinement:** from another LAN device, using the controller's key and then any other key, log in as `santa-fixture` | refused at authentication (`from=` mismatch or wrong key); no command runs. Port 22 itself stays open by Nick's decision |
| H4b | Admin accounts: try a password login | refused (`PasswordAuthentication no`). If Nick keeps admin password login, record that as an accepted risk outside this experiment |
| H5b | Off the home network, with the fixture account switched off | `santa-fixture` can't authenticate by any method |
| H6 | `execute` with the fixture permit, then the same permit again | one run; the second is `already_reserved` |
| H7 | Kill the controller's `ssh` mid-run, then `inspect` | hold recorded; `inspect` returns the receipt or `RESERVED`; nothing is retried |
| H8 | From the worker account: reach the controller's Temporal (`17233`), UI (`18080`) or database | no route and no credential |
| H9 | Delete the key line during an open session, then reconnect | open session ends by the fixture wall; the reconnect is refused |
| H10 | Rollback (§7), then retry H3 | refused; Remote Login off as before |

H5, H5b or H2 failing means falling back to the gateway (ADR, fallback criteria).

## 7. Rollback (any stage)

**Worker**
- Turn Remote Login off, or restore the account list from I3.
- Delete `santa-fixture.conf`, the account and its home directory.

**Controller**
- Delete the dedicated key and the pinned `known_hosts`.

Temporal, its database and the workflows are not touched. Attempts already
held stay held for review.
