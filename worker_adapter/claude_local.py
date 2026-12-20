"""One-shot local Claude Code worker for the ORCH-004 v3 contract (ORCH-005). Fake-only.

Builds on the merged ORCH-003 contract (argv, environment, preflight, parser),
the reviewed ORCH-001 runner primitives (bounded capture, process-group stop,
atomic status writes) and the frozen ORCH-004 R1 contract (`a574e06`: permit,
canonical receipt bytes, validate, WorkerSpec). It registers no Temporal
worker, adds nothing to the default registry, and takes no prompt, flag,
executable or path from task data: the only permit value that reaches the
filesystem is the attempt, a validated canonical UUIDv4. Live entry is
disabled. See docs/claude-local.md.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from temporal_spike import task_contract as v3
from . import claude_contract as contract
from .runner import RunnerError, _capture, _stop_group, _write_json

ADAPTER = "claude-local-v1"
WORKER = "claude-fixture-v3"            # registry name; multiply only, simulated only
KIND = "multiply"                       # INPUTS (6, 7): the fixed ORCH-003 prompt computes 6 x 7
WALL = v3.WALL                          # 60 s, one deadline for --version, --help and the run
HELP_WALL = 5                           # cap on each help call, inside the shared deadline
CLEANUP_ALLOWANCE = 2.0
LIMIT = v3.CAPTURE_LIMIT                # 262144
STATUS_MAX = 16384
LIVE_ROOT_NAME = ".santa-orchestrator-claude-local-v1"   # distinct from the Codex roots
LIVE_ENABLED = False   # flipped only by a reviewed change after operator authorization
FAKE = Path(__file__).with_name("claude_fake.py")
# What the CLI enforces itself versus what nothing here enforces (ORCH-003).
# Tool-disabling flags are requests to the CLI, not an OS sandbox.
GUARANTEES = {"tools_removed_by_cli_flags": True, "os_sandbox": False, "egress_limited": False,
              "process_tree_proven_stopped": False, "budget_ceiling_guaranteed": False,
              "exactly_once_provider_request": False, "cross_host_fencing": False}
KNOWN_FIELDS = {"type", "subtype", "is_error", "num_turns", "result", "session_id",
                "structured_output", "total_cost_usd", "usage", "permission_denials"}
UNVERIFIABLE = ("type", "subtype", "num_turns", "permission_denials", "total_cost_usd")
PREFLIGHT_PROBLEMS = ("version_unparsed", "version_below_minimum", "required_flags_missing")
USAGE_KEYS = contract.USAGE_REQUIRED + contract.USAGE_OPTIONAL
SEMVER = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,6}")

# Internal reasons the controller vocabulary already has.
DIRECT = {"cancelled": "cancelled", "wall_timeout": "wall_timeout", "output_limit": "output_limit",
          "launch_or_io_failure": "launch_or_io_failure"}
# The closed Claude provider_reason set: informational only, never acted on automatically.
PROVIDER_REASONS = frozenset((
    "terminated_sigterm", "possible_provider_quota", "possible_auth_failure", "nonzero_exit",
    "invalid_json", "unexpected_result_type", "missing_is_error", "provider_reported_error",
    "malformed_subtype", "malformed_num_turns", "malformed_permission_denials", "malformed_cost",
    "max_turns_reached", "budget_estimate_reached", "subtype_not_success",
    "tool_use_attempted_and_denied", "unexpected_turn_count", "possible_provider_quota_warning",
    "possible_auth_failure_warning", "missing_structured_output", "incorrect_or_invalid_answer",
    "invalid_or_missing_usage", "parser_exception", "preflight_version_unparsed",
    "preflight_version_below_minimum", "preflight_required_flags_missing", "cli_help_failed",
    "cleanup_overrun"))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


# The worker spec digest pins everything a reviewer approves: contract argv
# (prompt and schema included), environment key set, expected answer, limits
# and minimum CLI version. It is the permit's worker_spec_sha256.
TASK_SPEC = {"adapter": ADAPTER, "worker": WORKER, "task": v3.task(KIND),
             "argv_tail": contract.argv("claude")[1:],
             "env_keys": sorted(contract.contract_env({"PATH": "", "HOME": "", "TMPDIR": "",
                                                       "USER": "", "LANG": ""})),
             "expected_answer": v3.ANSWERS[KIND], "wall_seconds": WALL, "capture_bytes": LIMIT,
             "minimum_cli": ".".join(map(str, contract.MIN_VERSION))}
TASK_DIGEST = hashlib.sha256(_canonical(TASK_SPEC)).hexdigest()


def _is_digest(value):
    return type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def verify_claude(body):
    """Strict provider check of a receipt body (digest excluded). Returns a bool, never raises."""
    try:
        return _verify(body)
    except Exception:
        return False


def _verify(body):
    ev = body["evidence"]
    keys = {"simulated", "adapter", "cli_version", "preflight_problems", "security_fields_verified",
            "unverified", "unknown_top_level_fields", "reported_usage", "estimated_cost_usd",
            "cleanup_overrun", "guarantees", "local_status_sha256"}
    if type(ev) is not dict or ev.keys() != keys:
        return False
    g = ev["guarantees"]
    if (type(g) is not dict or g.keys() != GUARANTEES.keys()
            or any(type(v) is not bool or v is not GUARANTEES[k] for k, v in g.items())):
        return False      # exact static table; 0/1 may not stand in for False/True
    if (ev["simulated"] is not True or body["permit"]["simulated"] is not True
            or ev["adapter"] != ADAPTER
            or type(ev["cleanup_overrun"]) is not bool or type(ev["security_fields_verified"]) is not bool
            or not _is_digest(ev["local_status_sha256"])):
        return False
    if not (ev["cli_version"] is None or (type(ev["cli_version"]) is str and SEMVER.fullmatch(ev["cli_version"]))):
        return False
    probs = ev["preflight_problems"]
    if probs is not None and (type(probs) is not list or len(set(probs)) != len(probs)
                              or any(p not in PREFLIGHT_PROBLEMS for p in probs)):
        return False
    unv = ev["unverified"]
    if (type(unv) is not list or unv != [k for k in UNVERIFIABLE if k in unv]
            or ev["security_fields_verified"] != (bool(body["state"] == "awaiting_review")
                                                  and not {"num_turns", "permission_denials"} & set(unv))):
        return False
    unk = ev["unknown_top_level_fields"]
    if not (unk is None or (type(unk) is int and 0 <= unk <= 1000)):
        return False
    usage, cost = ev["reported_usage"], ev["estimated_cost_usd"]
    if type(usage) is not dict or not set(usage) <= set(USAGE_KEYS) or any(
            type(n) is not int or not 0 <= n <= contract.MAX_TOKENS for n in usage.values()):
        return False
    if not (cost is None or contract._is_cost(cost)):
        return False
    if body["state"] == "awaiting_review":
        # A success needs a clean preflight, observed usage and no cleanup overrun.
        return (ev["cleanup_overrun"] is False and probs == []
                and set(contract.USAGE_REQUIRED) <= set(usage) and ev["cli_version"] is not None
                and tuple(map(int, ev["cli_version"].split("."))) >= contract.MIN_VERSION)
    # Holds: no usage or unverified claims, and the diagnostic must agree with the evidence.
    if usage or unv or cost is not None or unk is not None:
        return False
    code = body["provider_reason"]
    if body["reason"] != "provider_hold":
        return code is None
    if code == "cleanup_overrun":
        return ev["cleanup_overrun"] is True
    if code.startswith("preflight_"):
        return type(probs) is list and code[len("preflight_"):] == (probs or [None])[0]
    return True


def claude_registry(base=None):
    """Test-scope registry: the default v3 registry plus the Claude fixture entry. Never global."""
    registry = dict(v3.REGISTRY if base is None else base)
    registry[WORKER] = v3.WorkerSpec(TASK_DIGEST, frozenset({KIND}), PROVIDER_REASONS, verify_claude)
    return registry


def _require_private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RunnerError("private operator-owned directory required")


def _attempt_dir(root, attempt):
    """The only permit value that names a path: a canonical UUIDv4, checked first."""
    try:
        v3.check_attempt(attempt)
    except (ValueError, TypeError, AttributeError) as exc:
        raise RunnerError("invalid attempt identity") from exc
    return Path(root) / attempt


class _HelpFailed(RunnerError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Reserved(RunnerError):
    pass


class ClaudeLocalAdapter:
    """Never construct from deserialized task data. Default is the fake CLI."""

    def __init__(self, root, run_id, arm_id, attempt, scenario="success", *, fixture_wall=WALL,
                 fake_log=None, registry=None):
        self.root = Path(root)
        self.registry = registry or claude_registry()
        self.expected = v3.permit(v3.task(KIND), run_id, arm_id, attempt, WORKER, self.registry)
        self.scenario = scenario
        self.wall = min(WALL, fixture_wall)
        self.fake_log = fake_log

    @classmethod
    def authorized_mac(cls, *args, **kwargs):
        raise RunnerError("live Claude execution is disabled pending Director review "
                          "and separate operator authorization")

    # -- the integration seam: execute(permit, cancelled) -> v3 Success | Hold
    def execute(self, request, cancelled=None):
        scope = self.expected
        try:
            same = v3.same(request, scope)
        except (KeyError, TypeError, AttributeError):
            same = False
        if not same:
            return v3.hold(scope, "permit_mismatch")
        try:
            _require_private_dir(self.root)
        except (OSError, RunnerError):
            return v3.hold(scope, "storage_failure")     # refused before reserving
        try:
            report = self._run(cancelled)
        except _Reserved:
            return v3.hold(scope, "already_reserved")
        except (OSError, RunnerError):
            return v3.hold(scope, "storage_failure")     # marker kept; evidence ambiguous
        try:
            return self._publish(report)
        except (OSError, RunnerError, ValueError):
            return v3.hold(scope, "storage_failure")

    def _publish(self, report):
        scope = self.expected
        status_raw = read_status(self.root, scope["attempt"])
        result = report["result"]
        overrun = report["cleanup_overrun"]
        evidence = {"simulated": True, "adapter": ADAPTER,
                    "cli_version": (report["preflight"] or {}).get("version"),
                    "preflight_problems": None if report["preflight"] is None else report["preflight"]["problems"],
                    "security_fields_verified": report["security_fields_verified"],
                    "unverified": [], "unknown_top_level_fields": None, "reported_usage": {},
                    "estimated_cost_usd": None, "cleanup_overrun": overrun, "guarantees": GUARANTEES,
                    "local_status_sha256": hashlib.sha256(status_raw).hexdigest()}
        reason = report["reason"] or ("cleanup_overrun" if overrun else "")
        if not reason:
            evidence.update(unverified=result["unverified"],
                            unknown_top_level_fields=report["unknown_top_level_fields"],
                            reported_usage=result["reported_usage"],
                            estimated_cost_usd=result.get("estimated_cost_usd"))
            body = {"permit": scope, "state": "awaiting_review", "answer": result["answer"],
                    "execution": report["execution"], "evidence": evidence}
        else:
            evidence["security_fields_verified"] = False
            controller = DIRECT.get(reason, "provider_hold")
            body = {"permit": scope, "state": "hold", "reason": controller,
                    "provider_reason": reason if controller == "provider_hold" else None,
                    "execution": report["execution"], "evidence": evidence}
        wire = v3.receipt_bytes(body)
        path = _attempt_dir(self.root, scope["attempt"]) / "receipt.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(wire)
            f.flush()
            os.fsync(f.fileno())
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
        if read_wire(self.root, scope["attempt"]) != wire:
            raise RunnerError("wire receipt read-back mismatch")
        # Self-check against the frozen contract before anything leaves this host.
        return v3.validate(v3.decode_receipt(wire), scope, self.registry)

    def _command(self, *args):
        return [sys.executable, "-I", str(FAKE), *args]

    def _env(self):
        env = contract.contract_env({"PATH": os.defpath})
        env["CLAUDE_FAKE_SCENARIO"] = self.scenario
        if self.fake_log:
            env["CLAUDE_FAKE_LOG"] = str(self.fake_log)
        return env

    @staticmethod
    def _expired(deadline):
        return time.monotonic() >= deadline

    def _bounded(self, command, env, cwd, cancelled, deadline):
        """`--version` / `--help` within the shared deadline; streams discarded after use."""
        if cancelled is not None and cancelled():
            raise _HelpFailed("cancelled")
        if self._expired(deadline):
            raise _HelpFailed("wall_timeout")      # never start a command with no budget left
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        reaped = True
        try:
            streams, reason = _capture(proc, min(deadline, time.monotonic() + HELP_WALL), LIMIT, cancelled)
            if not reason:
                proc.wait(timeout=1)
        finally:
            if proc.returncode is None:
                reaped = _stop_group(proc)
            for f in (proc.stdout, proc.stderr):
                f.close()
        if not reaped:
            raise _HelpFailed("cleanup_overrun")
        if reason == "wall_timeout" and time.monotonic() >= deadline:
            raise _HelpFailed("wall_timeout")
        if reason or proc.returncode:
            raise _HelpFailed("cancelled" if reason == "cancelled" else "cli_help_failed")
        return streams["stdout"].decode(errors="replace")

    def _run(self, cancelled):
        scope = self.expected
        directory = _attempt_dir(self.root, scope["attempt"])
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
        report = {"adapter": ADAPTER, "permit": scope, "state": "reserved", "reason": "",
                  "guarantees": GUARANTEES, "preflight": None, "execution": None,
                  "cleanup_overrun": False, "result": None, "unknown_top_level_fields": None,
                  "security_fields_verified": False}
        _write_json(status, report)
        env = self._env()
        started = time.monotonic()
        deadline = started + self.wall       # shared by help calls and the run
        proc = None
        captured = {"stdout": b"", "stderr": b""}
        reason, result, reaped = "", None, True
        try:
            with tempfile.TemporaryDirectory(prefix="santa-claude-local-") as work:
                try:
                    verdict = contract.preflight(
                        self._bounded(self._command("--version"), env, work, cancelled, deadline),
                        self._bounded(self._command("--help"), env, work, cancelled, deadline))
                except _HelpFailed as exc:
                    verdict, reason = None, exc.reason
                    report["cleanup_overrun"] = exc.reason == "cleanup_overrun"
                if verdict is not None:
                    report["preflight"] = {k: verdict[k] for k in
                                           ("version", "minimum", "missing_flags", "problems",
                                            "help_checked_for_this_version")}
                    if not verdict["ready_for_contract"]:
                        reason = "preflight_" + verdict["problems"][0]
                if not reason and cancelled is not None and cancelled():
                    reason = "cancelled"
                if not reason and self._expired(deadline):
                    reason = "wall_timeout"           # preflight used the whole budget
                if not reason:
                    proc = subprocess.Popen(self._command(*contract.argv("claude")[1:]), cwd=work,
                                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, start_new_session=True)
                    _write_json(status, {**report, "state": "running", "pid": proc.pid})
                    captured, reason = _capture(proc, deadline, LIMIT, cancelled)
                    if reason:
                        reaped = _stop_group(proc)
                    else:
                        proc.wait(timeout=1)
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
        elapsed = time.monotonic() - started
        if proc is not None and (not reaped or elapsed > self.wall + CLEANUP_ALLOWANCE):
            report["cleanup_overrun"] = True    # the direct child outlived the allowance
        if result is not None and not reason:
            unverified = result["unverified"]
            report["security_fields_verified"] = not {"num_turns", "permission_denials"} & set(unverified)
            report["unknown_top_level_fields"] = _unknown_count(captured["stdout"])
        report.update(state="hold" if (reason or report["cleanup_overrun"]) else "awaiting_review",
                      reason=reason, result=None if reason else result,
                      execution=None if proc is None else {
                          "elapsed_seconds": float(round(elapsed, 3)),
                          "returncode": proc.returncode, "direct_child_reaped": reaped,
                          "process_tree_proven_stopped": False,
                          "streams": {k: {"bytes": len(v), "sha256": hashlib.sha256(v).hexdigest()}
                                      for k, v in captured.items()}})
        _write_json(status, report)
        return report


def _unknown_count(stdout):
    """Count, never copy, top-level fields outside the known set."""
    try:
        obj = json.loads(stdout)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return min(len(set(obj) - KNOWN_FIELDS), 1000) if isinstance(obj, dict) else None


def _read_private(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= limit):
            raise RunnerError("invalid receipt file")
        return f.read(limit + 1)


def read_status(root, attempt):
    """The private local status file. The attempt is validated before any path is built."""
    directory = _attempt_dir(root, attempt)
    _require_private_dir(Path(root))
    _require_private_dir(directory)
    return _read_private(directory / "status.json", STATUS_MAX)


def read_wire(root, attempt):
    """The exact canonical wire receipt bytes, for forwarding with the result."""
    directory = _attempt_dir(root, attempt)
    _require_private_dir(Path(root))
    _require_private_dir(directory)
    return _read_private(directory / "receipt.json", v3.MAX_RECEIPT)


def verify_local(root, result, registry=None):
    """Check a returned v3 result against both local files. Raises RunnerError on mismatch."""
    registry = registry or claude_registry()
    if type(result) is not dict or not _is_digest(result.get("receipt_sha256")):
        raise RunnerError("no receipt to verify")
    permit = result.get("permit")
    if type(permit) is not dict:
        raise RunnerError("malformed result")
    attempt = permit.get("attempt")
    wire = read_wire(root, attempt)            # validates the attempt before touching paths
    try:
        decoded = v3.decode_receipt(wire)
        if v3.validate(decoded, permit, registry) != decoded or decoded != result:
            raise RunnerError("receipt mismatch; reconcile manually")
    except (ValueError, KeyError, TypeError) as exc:
        raise RunnerError("receipt mismatch; reconcile manually") from exc
    if hashlib.sha256(read_status(root, attempt)).hexdigest() != result["evidence"]["local_status_sha256"]:
        raise RunnerError("local status changed since the receipt; reconcile manually")
    return decoded
