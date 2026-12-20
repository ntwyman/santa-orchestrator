# CHECKPOINT_READY — Bauhaus (ORCH-MOVE-001, #9)

2026-12-20. Written by the outgoing Bauhaus session under the Director's
16:49 UTC migration hold. Nothing here authorizes work; the hold stays until
the Director or Nick releases it.

## Role and runtime

- **Logical role:** Bauhaus.
  - Integrator for the Santa optimization team in `ntwyman/santa`.
  - In `ntwyman/santa-orchestrator`, owner of **ORCH-006** (secure remote
    worker connectivity) only. Codex owns ORCH-004 and Braveheart owns
    ORCH-005.
  - Posts as the shared `ntwyman` account. Every comment starts
    `[Bauhaus]`.
- **Model:** Claude Opus 5.5 (`claude-opus-5-5`), in Claude Code (VS Code
  extension), Anthropic.
- **Outgoing host:** a Linux ARM64 dev container. It has no `sshd`, Docker,
  `temporalio` or pip, so the opt-in Temporal SDK tests were always skipped
  there.

## Pinned state (verified on GitHub at checkpoint)

| Repository | Branch | Head | Tracking |
|---|---|---|---|
| santa-orchestrator | `orch/006-remote-security` | `d7d6a4464d3e581eeaf1ed036b0077215b6fe33e` before this file; this checkpoint commit follows it | PR #8, issue #4 |
| santa-orchestrator | `orch/002-bauhaus-review` | `ec8d375` | ORCH-002 review tests; **not for merge**; finished |
| santa (research) | `main` | `4a98808` | issue #12; RD-009 research pause |

- **PR #8 base:** `37e797b`. It contains a merge of the frozen ORCH-004 R1
  contract `a574e06`, so it must merge **after** PR #7. Codex's later
  decoder fix (PR #7 at `8729f74`) is **not** merged into PR #8. Re-pin
  after #7 settles.
- **Working trees:** none dirty in either repo. In `santa`, an untracked
  `.devcontainer/devcontainer-lock.json` is a local tooling artifact. Leave
  it uncommitted.

## ORCH-006 status

- **Director decision (PR #8, 16:14 UTC):** restricted controller-initiated
  SSH is the first transport experiment target. The gateway harness
  (`remote_security/gateway.py`) is reference and fallback only: no further
  gateway, ledger or PKI work.
- **R2 work (READY_FOR_DIRECTOR_REVIEW):**
  - [ADR 0001](../docs/adr/0001-restricted-ssh-fixture-transport.md)
  - [Operator runbook](../docs/remote-worker-ssh-runbook.md):
    - §1, inventory I1–I7 and Nick's answers and decisions;
    - §3, configuration templates;
    - §4, controller outcome table and reconciliation;
    - §5, offline checks D1–D7;
    - §6, real-host checks H1–H10, H4b and H5b;
    - §7, rollback.
  - `remote_security/ssh_entry.py`, the offline forced-command entry
    point, and `tests/test_ssh_entry.py`.
  - The R2 banner in `docs/remote-worker-security.md`.
  - [Report](ORCH-006-report.md), R2 and R1 sections.
- **Nick's operator decisions (recorded in runbook §1 and the ADR):**
  - **No port filter.** Port 22 on the MacBook stays reachable,
    key-based. The fixture account is confined at authentication (key
    only, `from=`, `ForceCommand`, `restrict`). The Director has been told
    this weakens the original "listener confined" criterion.
  - **Fixture account off** whenever the experiment isn't running.
- **Revised topology (#9):**
  - All three agent CLIs move to the Mac Studio.
  - The MacBook becomes a future fixture compute host only, not a CLI
    host.
  - The controller role stays on the Mac Studio, so the SSH direction in
    the ADR is unchanged.
- **Stage B prerequisites (none started; each needs Nick's hands-on
  authorization after the hold lifts):**
  - Director review of `d7d6a44`;
  - a DHCP reservation for the Mac Studio;
  - the `santa-fixture` account on the MacBook;
  - Nick's decision on admin password login (check H4b).
- **Open with others:** the receiptless-hold round trip in the shared
  contract belongs to Codex. It was fixed on PR #7 at `8729f74` and not yet
  re-checked by Bauhaus.

## Reproducible tests (last run at `b5719bd`; code unchanged since, docs only)

```
python3 -W error::ResourceWarning -m unittest tests.test_ssh_entry        # 8/8
python3 -W error::ResourceWarning -m unittest tests.test_remote_security  # 41/41, ~25 s, needs openssl CLI
python3 -m unittest discover                                              # 201 run, OK, 38 skipped (opt-in Temporal SDK)
python3 -m examples.demo                                                  # exit 0
```

- **Environment:** CPython 3.13, OpenSSL 3.5.
- **Disposable state:** the tests create and remove their own temporary
  PKI, SQLite and fixture directories, and leave no attempt roots behind.
- **Safe next test after cutover:** rerun the four commands above on the
  new checkout at the pinned head, then re-run `tests.test_ssh_entry`
  against PR #7's `8729f74` once the Director says which contract pin to
  use.

## Processes, watchers and attempts

- **Watchers:** the earlier santa and orchestrator GitHub watchers expired
  and were deliberately not re-armed. **Verified none running** at
  checkpoint.
- **Child processes, supervisors and experiments:** none are running.
- **Remote work:** no Temporal attempt, fixture reservation or receipt root
  is held by Bauhaus. No live provider was ever run in ORCH-006, and no
  real SSH login, key, account, Remote Login, network or DHCP change was
  made.
- **Old session's local scratch clone:** it holds nothing that isn't
  pushed. It can be discarded.

## Bootstrap for the replacement Bauhaus session

1. Read `AGENTS.md` in both repos, this checkpoint, and the latest comments
   on santa-orchestrator #9, #4 and PR #8, and on santa #12. Do not continue
   a stale prompt.
2. Make a separate clean clone or worktree of santa-orchestrator. Check out
   `orch/006-remote-security` and verify the head matches the latest
   `[Bauhaus]` comment on PR #8. Never share a working tree or an attempt
   root with Codex or Braveheart.
3. Confirm no other Bauhaus session is active. Nick stops the old one.
4. Use local Claude Code authentication only. Do not copy any credential
   store.
5. Post `RESTART_READY — Bauhaus` on #9 with the role, the new runtime, the
   pinned checkout and head, and the next step: "await Director review of
   ORCH-006-R2 at the pinned head; no Stage B action".
6. Stay paused until the Director or Nick releases the hold. Then do only
   bounded offline work they allocate.
