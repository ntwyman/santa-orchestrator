"""SYNTHETIC stand-in for the Claude Code CLI (ORCH-005 tests only).

Never contacts a provider. Checks that it received exactly the ORCH-003
contract argv and reduced environment, then emits a fixed, hand-written
result for the scenario named in CLAUDE_FAKE_SCENARIO. None of these outputs
was captured from a real Claude Code run.
"""
import json
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from worker_adapter.claude_contract import REQUIRED_HELP_FLAGS, argv as contract_argv  # noqa: E402

OK = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
      "result": "", "session_id": "00000000-0000-0000-0000-000000000000",
      "structured_output": {"answer": 42}, "total_cost_usd": 0.01, "permission_denials": [],
      "usage": {"input_tokens": 12, "output_tokens": 7}}


def emit(obj, code=0, err=""):
    if obj is not None:
        print(json.dumps(obj))
    if err:
        print(err, file=sys.stderr)
    return code


def main(args):
    scenario = os.environ.get("CLAUDE_FAKE_SCENARIO", "success")
    log = os.environ.get("CLAUDE_FAKE_LOG")
    if log:
        with open(log, "a") as f:
            f.write((args[0] if args and args[0] in ("--version", "--help") else "run") + "\n")
    if args == ["--version"]:
        print("2.1.258 (Claude Code)" if scenario == "old_version" else "2.1.352 (Claude Code)")
        return 0
    if args == ["--help"]:
        if scenario == "slow_help":
            time.sleep(3)
        flags = [f for f in REQUIRED_HELP_FLAGS if not (scenario == "missing_flag" and f == "--restricted")]
        print("Usage: claude [options]\n" + "\n".join(f"  {f}  synthetic" for f in flags))
        return 0
    # Fail closed if the adapter's argv or environment drifts from the contract.
    if args != contract_argv("claude")[1:]:
        return emit(None, 2, "synthetic: unexpected argv")
    if (os.environ.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC") != "1"
            or any(k in os.environ for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"))):
        return emit(None, 2, "synthetic: unexpected environment")
    if os.listdir("."):
        return emit(None, 2, "synthetic: working directory not empty")
    if scenario == "success":
        return emit(OK)
    if scenario == "minimal":   # only documented fields: turns and denials unverified
        return emit({"is_error": False, "structured_output": {"answer": 42},
                     "usage": {"input_tokens": 1, "output_tokens": 1}})
    if scenario == "unknown_fields":
        return emit({**OK, "modelUsage": {"x": {"costUSD": 9}}, "duration_ms": 5, "uuid": "u",
                     "usage": {**OK["usage"], "server_tool_use": {"web_search_requests": 0}}})
    if scenario == "refusal":
        obj = {**OK, "result": "I can't help with that."}
        del obj["structured_output"]
        return emit(obj)
    if scenario == "quota":
        return emit({**OK, "is_error": True, "result": "Claude AI usage limit reached"}, 1)
    if scenario == "auth":
        return emit({**OK, "is_error": True, "result": "Not logged in. Please run /login"}, 1)
    if scenario == "quota_warning":
        return emit(OK, 0, "Warning: approaching usage limit")
    if scenario == "denied":
        return emit({**OK, "permission_denials": [{"tool_name": "Bash", "tool_use_id": "t", "tool_input": {}}]})
    if scenario == "wrong_answer":
        return emit({**OK, "structured_output": {"answer": 43}})
    if scenario == "malformed_optional":
        return emit({**OK, "num_turns": "1"})
    if scenario == "malformed":
        print("private synthetic text that must not reach a receipt")
        return 0
    if scenario == "overflow":
        print("x" * 300000)
        return 0
    if scenario == "hang":
        time.sleep(120)
    if scenario == "descendant":   # exits, leaving a child holding the pipes
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        return emit(OK)
    if scenario == "sigterm":
        return 143
    if scenario == "crash":
        os.kill(os.getpid(), signal.SIGSEGV)
    return emit(None, 3, "synthetic: unknown scenario")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
