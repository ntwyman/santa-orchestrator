"""One-shot local Claude Code adapter (ORCH-005). Fake-only; live entry disabled.

Builds on the merged ORCH-003 contract (argv, environment, preflight, parser)
and the reviewed ORCH-001 runner primitives (bounded capture, process-group
stop, atomic status writes). It registers no Temporal worker and takes no
prompt, flag, executable or path from task data. See docs/claude-local.md.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from uuid import UUID

from . import claude_contract as contract
from .runner import RunnerError, _capture, _stop_group, _write_json

ADAPTER = "claude-local-v1"
LIVE_ATTEMPT = contract.ATTEMPT            # "claude-readonly-v1"
FAKE_ATTEMPT = "claude-fixture-v1"
TASK = "claude-mental-6-times-7-v1"
WORKER = "mac-claude-local-v1"
WALL = 60
HELP_WALL = 5
LIMIT = 256 * 1024
RECEIPT_MAX = 16384
LIVE_ROOT_NAME = ".santa-orchestrator-claude-local-v1"   # distinct from the Codex roots
LIVE_ENABLED = False   # flipped only by a reviewed change after operator authorization
FAKE = Path(__file__).with_name("claude_fake.py")
# What the CLI enforces itself versus what nothing here enforces (ORCH-003).
GUARANTEES = {"tools_removed_by_cli_flags": True, "os_sandbox": False, "egress_limited": False,
              "process_tree_proven_stopped": False, "budget_ceiling_guaranteed": False,
              "exactly_once_provider_request": False, "cross_host_fencing": False}
KNOWN_FIELDS = {"type", "subtype", "is_error", "num_turns", "result", "session_id",
                "structured_output", "total_cost_usd", "usage", "permission_denials"}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


# The digest pins everything a reviewer approves: contract argv (prompt and
# schema included), environment key set, expected answer and limits.
TASK_SPEC = {"adapter": ADAPTER, "task": TASK, "argv_tail": contract.argv("claude")[1:],
             "env_keys": sorted(contract.contract_env({"PATH": "", "HOME": "", "TMPDIR": "",
                                                       "USER": "", "LANG": ""})),
             "expected_answer": 42, "wall_seconds": WALL, "capture_bytes": LIMIT,
             "minimum_cli": ".".join(map(str, contract.MIN_VERSION))}
TASK_DIGEST = hashlib.sha256(_canonical(TASK_SPEC)).hexdigest()


def authorization(attempt, run_id, arm_id):
    """The exact authorization one execution needs. Raises on bad identity."""
    if attempt not in (LIVE_ATTEMPT, FAKE_ATTEMPT):
        raise ValueError("unknown attempt")
    if type(run_id) is not str or str(UUID(run_id)) != run_id:
        raise ValueError("run_id must be a canonical UUID")
    if type(arm_id) is not str or len(arm_id) != 32 or any(c not in "0123456789abcdef" for c in arm_id):
        raise ValueError("arm_id must be 128 bits of lowercase hex")
    return {"attempt": attempt, "run_id": run_id, "arm_id": arm_id, "task": TASK,
            "task_digest": TASK_DIGEST, "worker": WORKER, "wall_seconds": WALL,
            "simulated": attempt == FAKE_ATTEMPT}


def _matches(value, expected):
    return (type(value) is dict and value.keys() == expected.keys()
            and all(type(value[k]) is type(v) and value[k] == v for k, v in expected.items()))


def _require_private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RunnerError("private operator-owned directory required")


def _bounded(command, env, cwd, cancelled):
    """Bounded `--version` / `--help` call; streams are discarded after use."""
    proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        streams, reason = _capture(proc, time.monotonic() + HELP_WALL, LIMIT, cancelled)
        if not reason:
            proc.wait(timeout=1)
    finally:
        if proc.returncode is None:
            _stop_group(proc)
        for f in (proc.stdout, proc.stderr):
            f.close()
    if reason or proc.returncode:
        raise RunnerError("cli_help_failed")
    return streams["stdout"].decode(errors="replace")


class ClaudeLocalAdapter:
    """Never construct from deserialized task data. Default is the fake CLI."""

    def __init__(self, root, run_id, arm_id, scenario="success", *, fixture_wall=WALL, fake_log=None):
        self.root = Path(root)
        self.expected = authorization(FAKE_ATTEMPT, run_id, arm_id)
        self.scenario = scenario
        self.wall = min(WALL, fixture_wall)
        self.fake_log = fake_log

    @classmethod
    def authorized_mac(cls, run_id, arm_id):
        raise RunnerError("live Claude execution is disabled pending Director review "
                          "and separate operator authorization")

    # -- the integration seam: one call, one receipt summary --------------
    def execute(self, request, cancelled=None):
        if request is None:
            return self._refusal("not_authorized")
        if not _matches(request, self.expected):
            return self._refusal("authorization_mismatch")
        try:
            report = self._run(cancelled)
        except _Reserved:
            return self._refusal("already_reserved")
        except (OSError, RunnerError):
            return self._refusal("preflight_or_storage_failure")
        raw = read_receipt(self.root, self.expected["attempt"])
        return {"authorization": self.expected, "state": report["state"], "reason": report["reason"],
                "receipt_sha256": hashlib.sha256(raw).hexdigest(),
                "result": report["result"]}

    def _refusal(self, reason):
        # Nothing was reserved or spawned; there is no receipt to bind.
        return {"authorization": self.expected, "state": "hold", "reason": reason,
                "receipt_sha256": None, "result": None}

    def _command(self, *args):
        return [sys.executable, "-I", str(FAKE), *args]

    def _env(self):
        env = contract.contract_env({"PATH": os.defpath})
        env["CLAUDE_FAKE_SCENARIO"] = self.scenario
        if self.fake_log:
            env["CLAUDE_FAKE_LOG"] = str(self.fake_log)
        return env

    def _run(self, cancelled):
        _require_private_dir(self.root)
        directory = self.root / self.expected["attempt"]
        try:   # the directory itself is the durable same-host fence
            directory.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise _Reserved() from exc
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        status = directory / "status.json"
        report = {"adapter": ADAPTER, "authorization": self.expected, "state": "reserved",
                  "reason": "", "guarantees": GUARANTEES, "preflight": None, "execution": None,
                  "result": None, "unknown_top_level_fields": None, "security_fields_verified": False}
        _write_json(status, report)
        env = self._env()
        started = time.monotonic()
        proc = None
        captured = {"stdout": b"", "stderr": b""}
        reason, result, reaped = "", None, False
        try:
            with tempfile.TemporaryDirectory(prefix="santa-claude-local-") as work:
                try:
                    verdict = contract.preflight(_bounded(self._command("--version"), env, work, cancelled),
                                                 _bounded(self._command("--help"), env, work, cancelled))
                except RunnerError:
                    verdict = None
                report["preflight"] = verdict and {k: verdict[k] for k in
                                                   ("version", "minimum", "missing_flags", "problems",
                                                    "help_checked_for_this_version")}
                if cancelled is not None and cancelled():
                    reason = "cancelled"
                elif verdict is None:
                    reason = "cli_help_failed"
                elif not verdict["ready_for_contract"]:
                    reason = "preflight_" + verdict["problems"][0]
                if not reason:
                    proc = subprocess.Popen(self._command(*contract.argv("claude")[1:]), cwd=work,
                                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, start_new_session=True)
                    _write_json(status, {**report, "state": "running", "pid": proc.pid})
                    captured, reason = _capture(proc, started + self.wall, LIMIT, cancelled)
                    if reason:
                        reaped = _stop_group(proc)
                    else:
                        proc.wait(timeout=1)
                        reaped = True
                        reason, result = contract.interpret(captured["stdout"], captured["stderr"],
                                                            proc.returncode)
        except (OSError, RunnerError, subprocess.SubprocessError):
            reason = "launch_or_io_failure"
            if proc is not None:
                reaped = _stop_group(proc)
        except BaseException:
            if proc is not None:
                _stop_group(proc)
            raise   # the reservation stays "running" for manual reconciliation
        finally:
            if proc is not None:
                for f in (proc.stdout, proc.stderr):
                    f.close()
        if cancelled is not None and cancelled():
            reason = reason or "cancelled"
        if result is not None:
            unverified = result["unverified"]
            report["security_fields_verified"] = not {"num_turns", "permission_denials"} & set(unverified)
            report["unknown_top_level_fields"] = _unknown_count(captured["stdout"])
        report.update(state="hold" if reason else "awaiting_review", reason=reason,
                      result=None if reason else result,
                      execution=None if proc is None else {
                          "elapsed_seconds": round(time.monotonic() - started, 3),
                          "returncode": proc.returncode, "direct_child_reaped": reaped,
                          "process_tree_proven_stopped": False,
                          "streams": {k: {"bytes": len(v), "sha256": hashlib.sha256(v).hexdigest()}
                                      for k, v in captured.items()}})
        _write_json(status, report)
        return report


class _Reserved(RunnerError):
    pass


def _unknown_count(stdout):
    """Count, never copy, top-level fields outside the known set."""
    try:
        obj = json.loads(stdout)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return len(set(obj) - KNOWN_FIELDS) if isinstance(obj, dict) else None


def read_receipt(root, attempt):
    """Read a private receipt without following links; bounded size."""
    root = Path(root)
    _require_private_dir(root)
    _require_private_dir(root / attempt)
    fd = os.open(root / attempt / "status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= RECEIPT_MAX):
            raise RunnerError("invalid receipt file")
        return f.read(RECEIPT_MAX + 1)


def verify_receipt(root, summary):
    """Check a returned summary against the local receipt. Raises on mismatch."""
    auth = summary.get("authorization") if isinstance(summary, dict) else None
    if not isinstance(auth, dict) or not isinstance(summary.get("receipt_sha256"), str):
        raise RunnerError("no receipt to verify")
    raw = read_receipt(root, auth["attempt"])
    if hashlib.sha256(raw).hexdigest() != summary["receipt_sha256"]:
        raise RunnerError("receipt digest mismatch; reconcile manually")
    receipt = json.loads(raw)
    if (receipt.get("adapter") != ADAPTER or not _matches(receipt.get("authorization"), auth)
            or receipt.get("state") != summary["state"] or receipt.get("reason") != summary["reason"]
            or receipt.get("result") != summary["result"]):
        raise RunnerError("receipt content mismatch; reconcile manually")
    return receipt
