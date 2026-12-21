# ADR 002 — Adopt Paseo + Deterministic Verification Gate; Freeze Temporal Orchestrator

**Date:** 2026-12-21  
**Context:** Resolves `ntwyman/santa-orchestrator` Issue #10 (`ORCH-007` — Local durable director and agent handoffs) and Issue #12 (`AC-002` — Re-open platform choice), following the independent build-versus-adopt challenge (`AC-001`).  
**Status:** **ACCEPTED (Pending operator confirmation of $0 API billing and provider subscription terms before unpausing `RD-009`).**

---

## Decision

1. **Freeze `ntwyman/santa-orchestrator` (Temporal) as an archived reference.** Do not implement `ORCH-007` or merge open PRs `#6`, `#7`, `#8`, `#11` (all branches and history are preserved unmerged as reference artifacts). Retain the repository's core scientific discipline: independent cross-provider verification, deterministic promotion gates, no automatic retry on ambiguous failures, and valuing negative results.
2. **Adopt [Paseo (`paseo.sh`)](https://paseo.sh) as the local multi-agent runtime and handoff layer** on the Mac Studio.
3. **Shift engineering rigor from orchestration ceremony to the real scientific trust boundary:** an immutable deterministic verification gate (`verify_gate.sh` + pinned network-disabled Docker compute limits + exact small-instance DP oracle falsification + SHA-256 receipts) paired with a Git-backed Research Blackboard (`BLACKBOARD.md` / `STATE.md` / `GRAVEYARD.md`).

---

## Rationale

1. **Build vs. research velocity:** After ~4,100 LOC on `main` and ~7,650 LOC across open PRs, the custom Temporal stack had executed one live arithmetic smoke test (`6 × 7 = 42`) while actual Santa optimization research (`RD-009`) remained paused.
2. **Mismatch with mathematical & algorithmic research:** `ORCH-007`'s design converged on stateless, tool-less (`--tools ""`) director and reviewer turns restricted to a closed schema registry. Algorithmic optimization and lower-bound proof discovery require **stateful, tool-enabled agents** that can write diagnostic scripts, run exact small-instance oracles, profile compiled solvers, and adversarially falsify conjectures across turns.
3. **Brittle CLI-flag wrapping:** Maintaining custom subprocess wrappers and flag parsers across fast-moving Claude Code and Codex CLI releases (`claude_local.py`, `native_bridge.py`) creates ongoing adapter maintenance overhead that Paseo already absorbs natively.
4. **Eliminating circularity:** Issue #10 initially dismissed Paseo because it would be *"a second orchestrator beside Temporal."* Replacing Temporal with Paseo removes that duplication entirely.

---

## Live POC Evidence (2026-12-21, Local Disposable Scratch Clone of `santai`)

A time-boxed POC ran on a disposable scratch branch (`poc/paseo-eval`) without touching production `santa`, `santai`, or `RD-009`. All five pre-defined acceptance criteria passed live:

| # | Check | Result | Observed Evidence |
|---|---|---|---|
| 1 | **Subscription & Provider Compatibility** | **PASS*** | Both Codex (`gpt-6.3-astra` / `gpt-6.2-sol`) and Claude (`claude-opus-5-5`) ran natively through Paseo's local daemon. *\*Operator pre-flight: confirm Anthropic/OpenAI API billing consoles show $0 (Claude Code reports estimated cost even under subscription auth) and confirm provider subscription terms for unattended local orchestration (per `#12`).* |
| 2 | **Unattended UI-Hidden Handoff** | **PASS** | With Paseo hidden (`Cmd+H`), Child B (Claude) completed adversarial review of `a25e14a` (`VERIFIED`) at `2026-12-21T21:28:44Z`; Paseo automatically woke the Lead within seconds and spawned Child C in a fresh worktree with zero human prompting. |
| 3 | **Fault Injection & Containment** | **PASS** *(with watchdog note)* | Archiving a running child (`b04d12c1`) mid-`sleep 180` delivered an immediate `closed: archived` event to the Lead (`21:29:41Z`), cleaned up its subscription automatically, triggered **zero automatic retries**, and left `poc/paseo-eval` (`d430b38`) and both worktrees completely clean. |
| 4 | **Verification as Trust Boundary** | **PASS** | Pinned Docker benchmark (`--network=none`, bounded CPU/memory), 170 exact oracle checks, 28 unit tests, and SHA-256 receipts passed (`d430b38`). Commit `a25e14a` added 3 forced-pooling oracle fixtures (`13.8s` full gate) and **rejected a deliberately inflated `+1000` lower bound** exclusively on `pooled_oracle` (`1029 > 29`, `13.6s`). |
| 5 | **Mathematical & Tool Depth** | **PASS** | Within ~30 minutes of wall time, Codex (`f13ffa7`) raised the gated 1,000-item lower bound to **115,251** (vs. UB `115,545`, remaining gap **294**); Claude (`0769897`, ~29k output tokens) independently reran the gate, executed supplemental pooled oracle stress tests, **identified a pooling-coverage blind spot in `verify_gate.sh`**, and verified the fix (`a25e14a`). |

---

## Caveats & Production Guardrails

1. **Lead conversation durability:** Archiving or losing the Research Lead conversation itself orphans in-flight children (they finish cleanly on disk in their isolated Git worktrees, but no Lead wakes up to collect them).  
   **Mitigation:** Keep all durable research state in Git (`BLACKBOARD.md`, branches, receipts) and add a lightweight **Paseo `schedule`/`heartbeat` watchdog** scanning open worktrees/branches for uncollected verified receipts. If stronger outer state-machine control is ever justified later, build a thin controller over Paseo's daemon API (`@getpaseo/client`) rather than rebuilding CLI subprocess wrappers.
2. **Saved Agent Profiles:** Configure named launch profiles in Paseo (**Settings → Profiles**) for Codex (`full-access`) and Claude (`bypassPermissions` / `auto` scoped to isolated research worktrees) so Leads calling `list_profiles` do not fall back to sandboxed `auto-review` (which blocks Docker socket access).
3. **Desktop UI shortcut hygiene:** Use `Cmd+H` (hide app) rather than `Cmd+W` (which archives the active agent tab in Paseo Desktop), or run the standalone CLI daemon.
4. **Scientific validity:** Passing finite oracle suites falsifies bad relaxations rapidly but does not constitute a universal mathematical proof; global lower-bound claims still require independent proof review and C++17 128-bit certificate verification.

---

## Transition Plan

1. **Freeze `ntwyman/santa-orchestrator`:** Record this ADR on `main`, close `#10`, `#12`, and open Temporal PRs `#6`, `#7`, `#8`, `#11` while preserving all branches unmerged as reference history.
2. **Operator pre-flight:** Confirm $0 API spend from the POC, confirm subscription-terms comfort, and save the named Codex/Claude launch profiles in Paseo.
3. **Harden the scientific gate & watchdog:** Port the verified Docker + exact-oracle gate (`verify_gate.sh` with forced-pooling checks) and `BLACKBOARD.md` structure into the active research workflow, plus a lightweight Paseo heartbeat/schedule watchdog.
4. **Unpause `RD-009`:** Resume Santa optimization research under Paseo, beginning with a bounded review of the preserved `alt/hybrid-harness` Rust worktree (`balanced_beam`, `straddle_lns`) and lower-bound proof exploration.
