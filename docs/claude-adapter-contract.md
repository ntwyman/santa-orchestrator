# Claude Code CLI adapter contract (ORCH-003, offline)

Status: READY_FOR_DIRECTOR_REVIEW. No Claude task was run. Nothing here
authenticates, changes configuration, or registers a worker. A live call
needs Nick's separate approval.

Author: Braveheart, 2026-12-20. Code: `worker_adapter/claude_contract.py`
(pure functions), tests: `tests/test_claude_contract.py` (synthetic fixtures).

## Inventory (version/help only)

`uname -sm`: Darwin arm64. `python3 -m worker_adapter.preflight claude`:

```json
{"provider": "claude", "found": true, "version": "2.1.352",
 "required_flags": {"--print": true, "--output-format": true, "--max-turns": false},
 "ready_for_live": false, "help_ok": true}
```

`--max-turns` is documented (CLI reference: "Limit the number of agentic
turns (print mode only)") but absent from 2.1.352's `--help`. The existing
preflight therefore reports it missing. `check_help()` in the new module
checks the 11 flags this contract relies on; all 11 are in 2.1.352's help.

## Sources

Official docs read 2026-12-20: [CLI reference](https://code.claude.com/docs/en/cli-reference),
[Headless / programmatic use](https://code.claude.com/docs/en/headless),
[Settings](https://code.claude.com/docs/en/settings),
[Permissions](https://code.claude.com/docs/en/permissions),
[Permission modes](https://code.claude.com/docs/en/permission-modes),
[Environment variables](https://code.claude.com/docs/en/env-vars) (partly read).
Plus `claude --help` from 2.1.352, which documents `--safe-mode`,
`--restricted` and `--permission-prompts` in more detail than the pages
read. Where the two disagree or one is silent, this doc says so.

## The fixed task

One call, attempt `claude-readonly-v1`. Prompt: compute 6 × 7 with no
tools, answer in field `answer`. Expected structured output `{"answer": 42}`.
No caller-supplied prompt, flags, executable argument or working directory.

```
claude --print --output-format json
       --safe-mode --restricted --strict-mcp-config
       --tools "" --permission-mode dontAsk --permission-prompts none
       --no-session-persistence --max-turns 1 --max-budget-usd 0.25
       --json-schema '{"type":"object","properties":{"answer":{"type":"integer"}},"required":["answer"],"additionalProperties":false}'
       "<fixed prompt>"
```

| Flag | Purpose | Source |
|---|---|---|
| `--print --output-format json` | one result object on stdout | CLI ref, headless |
| `--safe-mode` | disables CLAUDE.md, skills, plugins, hooks, MCP, custom agents; auth and permissions unchanged | help only |
| `--restricted` | removes code-running tools and WebFetch, ignores user/project/local settings, confines file tools, refuses bypassPermissions | help only |
| `--strict-mcp-config` (with no `--mcp-config`) | no MCP servers from `.mcp.json`, `~/.claude.json` or plugins | CLI ref |
| `--tools ""` | no built-in tools in the model's context | CLI ref |
| `--permission-mode dontAsk` | anything that would prompt is denied | permission modes |
| `--permission-prompts none` | nobody answers prompts; they are denied | help only |
| `--no-session-persistence` | session not saved, can't be resumed | CLI ref |
| `--max-turns 1` | one agentic turn | CLI ref (not in help) |
| `--max-budget-usd 0.25` | stop at estimated spend | CLI ref |
| `--json-schema` | answer arrives in `structured_output` | CLI ref, headless |

**Why not `--bare`.** It is the documented "minimal" mode, but it ignores
claude.ai login and keychain and accepts only `ANTHROPIC_API_KEY` or an
`apiKeyHelper`. The orchestrator's assumption is the host's existing
subscription login with no API key, so `--bare` would either fail or need a
key. `--safe-mode` plus `--restricted` gives most of the same isolation and
keeps subscription auth. This is the main design choice for review.

**Environment.** Only `HOME`, `PATH`, `TMPDIR`, `USER`, `LANG`, plus
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` (no auto-update, telemetry or
error reporting; presence-only, so any value enables it). Dropped on
purpose: `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_BASE_URL`,
`CLAUDE_CONFIG_DIR` and all other variables, so an ambient key can't switch
the call to API billing or another endpoint.

**Working directory.** A fresh empty temporary directory outside both
solver repositories, as in the Codex pilot. The help warns that `-p` skips
the workspace trust dialog, so the cwd must hold nothing.

## Who enforces what

| Guarantee | Enforced by | Notes |
|---|---|---|
| Fixed argv, prompt, executable from PATH | adapter | no shell, no caller input |
| Reduced env, no API key or token forwarded | adapter | tested |
| One attempt, never retried, reservation survives crashes | adapter (existing `runner` reservation) | reuse, don't reimplement |
| Wall limit, output bound, process-group kill | adapter (existing `_capture`, `_stop_group`) | best effort; not a sandbox |
| Answer = 42, exact JSON shape | adapter | independently checked |
| No built-in tools in context | **CLI** (`--tools ""`, `--restricted`) | in-process; we trust the CLI |
| No MCP, hooks, plugins, CLAUDE.md, user settings | **CLI** (`--safe-mode`, `--restricted`, `--strict-mcp-config`) | managed (policy) settings and managed-plugin hooks **still apply** |
| Prompts auto-denied | **CLI** (`dontAsk`, `--permission-prompts none`) | |
| Unknown flag fails before any model request | **CLI** | docs: invalid flags error before the run starts |
| One turn | requested (`--max-turns`) | outcome at the limit not documented |
| Spend cap | requested (`--max-budget-usd`) | client-side estimate; docs say spend can pass it; meaning for subscription users not documented |
| Tool attempts visible | detected (`permission_denials`) | documented for stream-json result; json mode assumed |
| Token usage | provider-reported | not independently metered |
| Network egress limited to Anthropic | **not enforced** | no OS sandbox in this design |
| CLI writes nothing under `~/.claude` | **not enforced** | session persistence is off, but other state files may still update |
| Whole process tree stopped | **not proven** | same caveat as the Codex pilot |

## Parser and failure classes

`interpret(stdout, stderr, returncode)` returns `(reason, result)`; reason
`""` means success. It keeps only the checked answer, numeric usage and the
estimated cost, never model text, session ID or stderr.

| Condition | Reason |
|---|---|
| exit 143 (documented SIGTERM exit) | `terminated_sigterm` |
| nonzero exit, quota/rate-limit text | `possible_provider_quota` |
| nonzero exit, login/auth text | `possible_auth_failure` |
| other nonzero exit (even with a clean-looking result) | `nonzero_exit` |
| empty, non-JSON, trailing text, two objects, duplicate keys, deep nesting, bad UTF-8 | `invalid_json` |
| `type` present and not `result` | `unexpected_result_type` |
| `is_error` missing or not a boolean | `missing_is_error` |
| `is_error: true` (checked before `subtype`, as the docs advise) | quota / auth / `provider_reported_error` |
| `subtype` `error_max_turns` / `error_max_budget_usd` / other non-success | `max_turns_reached` / `budget_estimate_reached` / `subtype_not_success` |
| non-empty `permission_denials` | `tool_use_attempted_and_denied` |
| `num_turns` present and not exactly 1 | `unexpected_turn_count` |
| no `structured_output` (even if `result` text holds the answer) | `missing_structured_output` |
| answer not exactly `{"answer": 42}` as an int (rejects 42.0, true, "42", extra keys) | `incorrect_or_invalid_answer` |
| `usage.input_tokens` / `output_tokens` missing, negative or non-int | `invalid_or_missing_usage` |

Every non-empty reason holds the attempt for review. Quota and auth classes
are text heuristics, labelled "possible"; they never trigger a retry.

## Cancellation and recovery

As in the Codex pilot: reserve the attempt directory before launch, start
the CLI in its own session, on wall timeout send SIGTERM then SIGKILL to the
group. The docs say SIGTERM makes Claude Code exit 143 after stopping its
Bash process trees and running `SessionEnd` hooks (none load in safe mode).
A crash leaves the reservation in `reserved` or `running` for manual
reconciliation; the marker is never deleted and nothing retries.

## Tests

All fixtures are **synthetic**, hand-written from the documented fields,
and marked as such in the test file. None was captured from a real run.

    python3 -m unittest tests.test_claude_contract -v   # 14 tests, all pass
    python3 -m unittest discover                         # 100 tests: 4 errors, 20 skipped
    python3 -m examples.demo                             # ok

The 4 errors are pre-existing and unrelated: `main` without this change
gives the same 4. All are `PermissionError` from `os.killpg` in the existing
process-group tests (`test_worker_adapter` ×3, `test_codex_pilot` ×1), and
come from the sandbox this session's shell runs in, which forbids signalling
process groups. They should pass on an unsandboxed host; not verified here.

## Gaps (need a live call or vendor confirmation)

1. **Result fields.** `type`, `subtype` values, `num_turns` and the json-mode
   `permission_denials` are not documented on the pages read. The parser
   treats them as optional, but a strict check on a real capture is needed.
2. **Flag acceptance together.** Whether 2.1.352 accepts this exact argv
   (`--restricted` with `--tools ""`, the variadic `--tools` followed by
   options, hidden `--max-turns`) can only be confirmed by running it. Any
   rejection should fail before a model request.
3. **`--json-schema` under subscription auth** and what happens when the
   model doesn't comply (the docs say `structured_output` is then absent).
4. **Budget semantics for subscription users.** `--max-budget-usd` may be
   inert or estimate-only; it is not a spend control we can rely on.
5. **Managed settings.** Policy settings and managed-plugin hooks always
   apply; the operator should confirm the worker host has none.
6. **State writes.** Which files under `~/.claude` the CLI still touches.
7. **First live call.** Should capture the raw result object (redacted of
   session ID and text) as the first non-synthetic fixture, then tighten
   the parser to it.

Not done, by design: no runner, no Temporal registration, no change to the
Codex implementation, no second scheduler.
