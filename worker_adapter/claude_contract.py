"""Offline contract for a future one-shot Claude Code CLI call (ORCH-003).

Pure functions only: the pinned argv, the reduced environment, a version-aware
preflight check and a parser for the single `--output-format json` result.
Nothing here launches Claude Code, reads credentials or writes state. A live
call needs Nick's separate approval and a runner built on the reviewed common
primitives.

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
# Docs: --restricted needs 2.1.248, --permission-prompts 2.1.259 (older
# versions reject it as unknown). Help checks below cover the rest.
MIN_VERSION = (2, 1, 259)
CHECKED_VERSIONS = ("2.1.352",)  # help text inspected for this contract
# Flags the preflight must find in `claude --help`. --max-turns is in the
# official CLI reference but absent from 2.1.352 help, so help can't show it;
# an unknown flag is rejected before any model request.
REQUIRED_HELP_FLAGS = ("--print", "--output-format", "--tools", "--permission-mode",
                       "--permission-prompts", "--strict-mcp-config", "--safe-mode",
                       "--restricted", "--no-session-persistence", "--json-schema",
                       "--max-budget-usd")
FORBIDDEN_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
                   "--allowedTools", "--allowed-tools", "--add-dir", "--mcp-config",
                   "--plugin-dir", "--plugin-url", "--resume", "--continue", "--bg",
                   "--background", "--cloud", "--remote-control", "--chrome", "--worktree")
USAGE_REQUIRED = ("input_tokens", "output_tokens")
USAGE_OPTIONAL = ("cache_creation_input_tokens", "cache_read_input_tokens")
MAX_TOKENS = 10_000_000   # far above a one-turn arithmetic call
MAX_COST_USD = 100        # sanity bound on a reported estimate
QUOTA = re.compile(r"usage limit|rate limit|rate_limit|quota|overloaded|429")
AUTH = re.compile(r"not logged in|log ?in|authenticat|unauthori[sz]ed|401|invalid api key|oauth|credential")
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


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
    return [f for f in REQUIRED_HELP_FLAGS if not re.search(re.escape(f) + r"(?![\w-])", help_text)]


def preflight(version_text, help_text):
    """Version-aware readiness from `--version` and `--help` output only.

    Never substitutes a weaker switch: any missing flag or too-old version
    means not ready. The result holds no paths or raw help text.
    """
    m = VERSION.search(version_text or "")
    version = tuple(map(int, m.groups())) if m else None
    missing = check_help(help_text or "")
    problems = []
    if version is None:
        problems.append("version_unparsed")
    elif version < MIN_VERSION:
        problems.append("version_below_minimum")
    if missing:
        problems.append("required_flags_missing")
    vs = ".".join(map(str, version)) if version else None
    return {"version": vs, "minimum": ".".join(map(str, MIN_VERSION)),
            "help_checked_for_this_version": vs in CHECKED_VERSIONS,
            "missing_flags": missing, "problems": problems,
            "ready_for_contract": not problems,
            "live_authorized": False}


def _strict_object(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _is_int(x, hi):
    return type(x) is int and 0 <= x <= hi


def _is_cost(x):
    if type(x) is int:
        return 0 <= x <= MAX_COST_USD          # no float conversion: 10**400 is safe
    return type(x) is float and math.isfinite(x) and 0 <= x <= MAX_COST_USD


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

    Never raises on any bytes input. The result is plain JSON (ints, a finite
    float, strings) holding only the checked answer, numeric usage, the cost
    estimate and the list of unverified fields; never model text, session IDs
    or stderr, which might contain local data.
    """
    try:
        return _interpret(stdout, stderr, returncode)
    except Exception:  # defence in depth: a parser bug must hold, not crash
        return "parser_exception", None


def _interpret(stdout, stderr, returncode):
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
    if "type" in obj and obj["type"] != "result":
        return "unexpected_result_type", None
    if type(obj.get("is_error")) is not bool:
        return "missing_is_error", None
    if obj["is_error"]:
        # The docs warn subtype can still be "success" here; check is_error first.
        return _classify_error(_failure_text(obj, stderr)) or "provider_reported_error", None
    # Any present-but-malformed optional field holds the run.
    if "subtype" in obj and type(obj["subtype"]) is not str:
        return "malformed_subtype", None
    if "num_turns" in obj and type(obj["num_turns"]) is not int:
        return "malformed_num_turns", None
    if "permission_denials" in obj and type(obj["permission_denials"]) is not list:
        return "malformed_permission_denials", None
    if "total_cost_usd" in obj and not _is_cost(obj["total_cost_usd"]):
        return "malformed_cost", None
    subtype = obj.get("subtype", "success")
    if subtype != "success":
        return {"error_max_turns": "max_turns_reached",
                "error_max_budget_usd": "budget_estimate_reached"}.get(subtype, "subtype_not_success"), None
    if obj.get("permission_denials"):
        return "tool_use_attempted_and_denied", None
    if obj.get("num_turns", 1) != 1:
        return "unexpected_turn_count", None
    # Success-looking stdout with a quota or auth warning on stderr is held.
    warning = _classify_error(stderr.decode(errors="replace").lower())
    if warning:
        return warning + "_warning", None
    answer = obj.get("structured_output")
    if answer is None:
        return "missing_structured_output", None
    if (not isinstance(answer, dict) or set(answer) != {"answer"}
            or type(answer["answer"]) is not int or answer["answer"] != 42):
        return "incorrect_or_invalid_answer", None
    usage = obj.get("usage")
    if (not isinstance(usage, dict) or not all(_is_int(usage.get(k), MAX_TOKENS) for k in USAGE_REQUIRED)
            or not all(_is_int(usage[k], MAX_TOKENS) for k in USAGE_OPTIONAL if k in usage)):
        return "invalid_or_missing_usage", None
    result = {"answer": 42,
              "reported_usage": {k: usage[k] for k in USAGE_REQUIRED + USAGE_OPTIONAL if k in usage},
              # Absent fields are unverified, not evidence of one turn or no tool use.
              "unverified": [k for k in ("type", "subtype", "num_turns", "permission_denials",
                                         "total_cost_usd") if k not in obj]}
    if "total_cost_usd" in obj:
        result["estimated_cost_usd"] = obj["total_cost_usd"]  # client-side estimate, not a bill
    return "", result
