"""Offline contract for a future one-shot Claude Code CLI call (ORCH-003).

Pure functions only: the pinned argv, the reduced environment, a help-text
preflight check and a parser for the single `--output-format json` result.
Nothing here launches Claude Code, reads credentials or writes state. A live
call needs Nick's separate approval and a runner that reuses the one-shot
reservation and bounded capture in worker_adapter.runner.

See docs/claude-adapter-contract.md for sources, guarantees and gaps.
"""
import json
import math
import os
import re

ATTEMPT = "claude-readonly-v1"
PROMPT = ('Compute 6 times 7 mentally. Do not use tools, inspect files, '
          'execute commands, search the web or modify anything. '
          'Reply with the integer result in the "answer" field.')
SCHEMA = json.dumps({"type": "object", "properties": {"answer": {"type": "integer"}},
                     "required": ["answer"], "additionalProperties": False},
                    separators=(",", ":"))
MAX_BUDGET_USD = "0.25"  # client-side estimate only; see the contract doc
# Flags the preflight must find in `claude --help` before a live call.
# --max-turns is documented but absent from 2.1.352 help, so it can't be
# checked this way; an unknown flag is rejected before any model request.
REQUIRED_HELP_FLAGS = ("--print", "--output-format", "--tools", "--permission-mode",
                       "--permission-prompts", "--strict-mcp-config", "--safe-mode",
                       "--restricted", "--no-session-persistence", "--json-schema",
                       "--max-budget-usd")
FORBIDDEN_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
                   "--allowedTools", "--allowed-tools", "--add-dir", "--mcp-config",
                   "--plugin-dir", "--plugin-url", "--resume", "--continue", "--bg",
                   "--background", "--cloud", "--remote-control", "--chrome", "--worktree")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens")
QUOTA = re.compile(r"usage limit|rate limit|rate_limit|quota|overloaded|429")
AUTH = re.compile(r"not logged in|log ?in|authenticat|unauthori[sz]ed|401|invalid api key|oauth")


def argv(executable):
    """The only argv a live call may use. No caller-supplied prompt or flags."""
    return [str(executable), "--print", "--output-format", "json",
            "--safe-mode", "--restricted", "--strict-mcp-config",
            "--tools", "", "--permission-mode", "dontAsk", "--permission-prompts", "none",
            "--no-session-persistence", "--max-turns", "1",
            "--max-budget-usd", MAX_BUDGET_USD, "--json-schema", SCHEMA,
            PROMPT]


def contract_env(environ=None):
    """Reduced environment: subscription login via HOME, never an API key."""
    environ = os.environ if environ is None else environ
    env = {k: environ[k] for k in ("HOME", "PATH", "TMPDIR", "USER", "LANG") if k in environ}
    env["PATH"] = env.get("PATH", os.defpath)
    # Presence-only switch: no auto-update, telemetry or error reporting.
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def check_help(help_text):
    """Return the required flags missing from `claude --help` output."""
    return [f for f in REQUIRED_HELP_FLAGS if not re.search(re.escape(f) + r"\b", help_text)]


def _strict_object(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _failure_text(obj, stderr):
    text = stderr.decode(errors="replace")
    if isinstance(obj, dict) and isinstance(obj.get("result"), str):
        text += "\n" + obj["result"]
    return text.lower()


def _classify_error(text):
    if QUOTA.search(text):
        return "possible_provider_quota"
    if AUTH.search(text):
        return "possible_auth_failure"
    return ""


def interpret(stdout, stderr, returncode):
    """Classify one captured run. Returns (reason, result); reason "" is success.

    The result keeps only the checked answer and numeric usage, never model
    text, session IDs or stderr, which might contain local data.
    """
    try:
        obj = json.loads(stdout, object_pairs_hook=_strict_object) if stdout.strip() else None
    except (ValueError, UnicodeError, RecursionError):
        obj = None
    if returncode == 143:
        return "terminated_sigterm", None
    if returncode:
        return _classify_error(_failure_text(obj, stderr)) or "nonzero_exit", None
    if not isinstance(obj, dict):
        return "invalid_json", None
    if obj.get("type", "result") != "result":
        return "unexpected_result_type", None
    if type(obj.get("is_error")) is not bool:
        return "missing_is_error", None
    if obj["is_error"]:
        # The docs warn subtype can still be "success" here; check is_error first.
        return _classify_error(_failure_text(obj, stderr)) or "provider_reported_error", None
    subtype = obj.get("subtype", "success")
    if subtype != "success":
        return {"error_max_turns": "max_turns_reached",
                "error_max_budget_usd": "budget_estimate_reached"}.get(subtype, "subtype_not_success"), None
    if obj.get("permission_denials"):
        return "tool_use_attempted_and_denied", None
    if "num_turns" in obj and (type(obj["num_turns"]) is not int or obj["num_turns"] != 1):
        return "unexpected_turn_count", None
    answer = obj.get("structured_output")
    if answer is None:
        return "missing_structured_output", None
    if (not isinstance(answer, dict) or set(answer) != {"answer"}
            or type(answer["answer"]) is not int or answer["answer"] != 42):
        return "incorrect_or_invalid_answer", None
    usage = obj.get("usage")
    if not isinstance(usage, dict) or not all(
            type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")):
        return "invalid_or_missing_usage", None
    result = {"answer": 42,
              "reported_usage": {k: usage[k] for k in USAGE_KEYS
                                 if type(usage.get(k)) is int and usage[k] >= 0}}
    cost = obj.get("total_cost_usd")
    if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
        result["estimated_cost_usd"] = cost  # client-side estimate, not a bill
    return "", result
