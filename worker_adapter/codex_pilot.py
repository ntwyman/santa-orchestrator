"""One explicitly approved local Codex invocation; never a Temporal worker.

No user-supplied prompt, workspace, executable argument or retry path.
Only the small fixed arithmetic task is supported.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from .runner import RunnerError, _capture, _stop_group, _write_json

PROMPT = ('Compute 6 times 7 mentally. Do not use tools, inspect files, '
          'execute commands, search the web or modify anything. '
          'Respond only with a JSON object whose single key is "answer" and value is the integer result, without Markdown.')
REQUIRED_FLAGS = ("--json", "--sandbox", "--skip-git-repo-check",
                  "--ephemeral", "--ignore-user-config", "--config")
ATTEMPT = "codex-readonly-v1"
LIMIT = 256 * 1024

def argv(executable):
    return [str(executable), "exec", "--json", "--sandbox", "read-only",
            "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
            "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
            PROMPT]

def pilot_env():
    # Use existing local ChatGPT authentication. Never forward API keys,
    # arbitrary provider overrides or the parent environment wholesale.
    e = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "CODEX_HOME")
         if k in os.environ}
    e["PATH"] = e.get("PATH", os.defpath)
    return e

def check_cli(executable, env, cwd=None, cancelled=None):
    # The local help command is also bounded. Discard both streams on failure.
    with subprocess.Popen([str(executable), "exec", "--help"], env=env, cwd=cwd,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as proc:
        try:
            streams, reason = _capture(proc, time.monotonic()+5, LIMIT, cancelled)
        finally:
            if proc.returncode is None:
                _stop_group(proc)
    if reason or proc.returncode or not all(
            flag.encode() in streams["stdout"] for flag in REQUIRED_FLAGS):
        raise RunnerError("CLI preflight failed")


def interpret(stdout, stderr, returncode):
    # Only classify explicit quota-like provider errors, not generic failure.
    # Never print event content or stderr: they might contain local data.
    failure_text = stderr.decode(errors="replace").lower()
    if returncode:
        failure_text += stdout.decode(errors="replace").lower()
        return ("possible_provider_quota" if re.search(
            r"usage limit|rate limit|quota exceeded|insufficient_quota|rate_limit_exceeded",
            failure_text) else "nonzero_exit"), None
    try:
        events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        if not events or any(not isinstance(e, dict) for e in events):
            return "invalid_jsonl", None
        for e in events:
            if e.get("type") in ("error", "turn.failed"):
                return "provider_reported_error", None
            if str(e.get("type", "")).startswith("item."):
                item = e.get("item")
                if not isinstance(item, dict) or item.get("type") not in ("agent_message", "reasoning"):
                    return "unexpected_tool_or_item", None
        if sum(e.get("type") == "turn.started" for e in events) != 1:
            return "unexpected_turn_count", None
        if sum(e.get("type") == "turn.completed" for e in events) != 1 or events[-1].get("type") != "turn.completed":
            return "missing_or_ambiguous_completion", None
        messages = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
                    and e.get("item", {}).get("type") == "agent_message"]
        if len(messages) != 1:
            return "unexpected_message_count", None
        answer = json.loads(messages[0])
        if not isinstance(answer, dict) or set(answer) != {"answer"} or type(answer["answer"]) is not int or answer["answer"] != 42:
            return "incorrect_or_invalid_answer", None
        usage = events[-1].get("usage")
        if not isinstance(usage, dict) or not all(
            type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")
        ):
            return "invalid_or_missing_usage", None
        filtered = {k: usage[k] for k in ("input_tokens", "cached_input_tokens",
                    "output_tokens", "reasoning_output_tokens")
                    if type(usage.get(k)) is int and usage[k] >= 0}
        return "", {"answer": 42, "reported_usage": filtered}
    except (ValueError, UnicodeError, TypeError, KeyError):
        return "invalid_jsonl_or_result", None

def run_pilot(root, executable, env, wall_seconds=60):
    # The public CLI fixes the root, executable lookup, wall limit and attempt.
    # Arguments here permit deterministic tests with a fake child.
    return _run_once(root, ATTEMPT, argv(executable), env, wall_seconds,
                     {"simulated": False, "approval": "explicit local operator"})


class AlreadyReserved(RunnerError):
    """Another delivery owns this attempt."""


def _run_once(root, attempt, command, env, wall_seconds, metadata, cancelled=None,
              parser=interpret, verify_cli=False):
    """Private local launch primitive. Command and metadata must be adapter-owned."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir() or root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise RunnerError("private operator-owned pilot state directory required")
    directory = root / attempt
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise AlreadyReserved("pilot already reserved; do not delete or retry; inspect receipt") from exc
    fd = os.open(root, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)
    status = directory / "status.json"
    report = {**metadata, "attempt": attempt, "state": "reserved",
              "wall_limit_seconds": wall_seconds, "sandbox_requested": "read-only"}
    _write_json(status, report)
    proc = None
    captured = {"stdout": b"", "stderr": b""}
    started = time.monotonic()
    reason = ""
    result = None
    reaped = False
    try:
        # Empty temporary directory outside the two solver repositories.
        with tempfile.TemporaryDirectory(prefix="santa-codex-pilot-") as work:
            if verify_cli and not (cancelled and cancelled()):
                check_cli(command[0], env, cwd=work, cancelled=cancelled)
            if cancelled is not None and cancelled():
                report.update(state="hold", reason="cancelled")
                _write_json(status, report)
                return report
            proc = subprocess.Popen(command, cwd=work, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
            _write_json(status, {**report, "state": "running", "pid": proc.pid})
            captured, reason = _capture(proc, started + wall_seconds, LIMIT, cancelled)
            if reason:
                reaped = _stop_group(proc)
            else:
                proc.wait(timeout=1)
                reaped = True
                reason, result = parser(captured["stdout"], captured["stderr"], proc.returncode)
    except (OSError, RunnerError, subprocess.SubprocessError):
        reason = "launch_or_io_failure"
        if proc is not None:
            reaped = _stop_group(proc)
    except BaseException:
        if proc is not None:
            _stop_group(proc)
        raise  # reservation remains; no retry
    finally:
        if proc is not None:
            for f in (proc.stdout, proc.stderr):
                if f is not None: f.close()
    if cancelled is not None and cancelled():
        reason = "cancelled"
    report.update(state="hold" if reason else "awaiting_review", reason=reason,
                  result=result if not reason else None,
                  elapsed_seconds=round(time.monotonic()-started, 3),
                  returncode=None if proc is None else proc.returncode,
                  direct_child_reaped=reaped, process_tree_proven_stopped=False,
                  streams={k: {"bytes":len(v), "sha256":hashlib.sha256(v).hexdigest()}
                           for k,v in captured.items()})
    _write_json(status, report)
    return report

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--approve-one-live-call", action="store_true",
                   help="May consume your existing ChatGPT quota. Exactly one local attempt.")
    args = p.parse_args()
    if not args.approve_one_live_call:
        p.error("explicit --approve-one-live-call required")
    if sys.platform != "darwin":
        p.error("this pilot is restricted to the approved native macOS host")
    os.umask(0o077)
    executable = shutil.which("codex")
    if not executable:
        p.error("Codex not found on PATH")
    env = pilot_env()
    try:
        root = Path.home() / ".santa-orchestrator-codex-pilot"
        if (root / ATTEMPT).exists():
            raise AlreadyReserved("pilot already reserved; inspect the local receipt")
        check_cli(executable, env)
        root.mkdir(mode=0o700, exist_ok=True)
        report = run_pilot(root, executable, env)
    except (RunnerError, OSError, subprocess.SubprocessError):
        p.exit(2, "Pilot refused or interrupted; inspect local state. Do not retry automatically.\n")
    print(json.dumps(report, indent=2))
    if report["state"] != "awaiting_review":
        p.exit(1)
if __name__ == "__main__":
    main()
