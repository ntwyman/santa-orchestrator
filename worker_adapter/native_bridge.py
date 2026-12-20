"""Local one-shot transport. Only operator configuration selects a provider."""
import hashlib
import json
import stat
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from temporal_spike.native_policy import (
    EXECUTION, FAKE, LIVE, WALL, armed, hold_receipt, matches, permit, receipt_bytes, valid_result, valid_usage, USAGE,
)
from .codex_pilot import AlreadyReserved, _run_once, argv, interpret, pilot_env
from .runner import RunnerError


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("ambiguous JSON")
    return values


def _parse(stdout, stderr, code):
    if code:
        return interpret(stdout, stderr, code)
    if re.search(rb'usage limit|rate limit|quota exceeded|insufficient_quota|rate_limit_exceeded',
                 stderr, re.I):
        return "possible_provider_quota", None
    try:
        events = [json.loads(line, object_pairs_hook=_unique) for line in stdout.splitlines() if line.strip()]
        types = [e["type"] for e in events]
        if types[:1] == ["thread.started"]:
            types = types[1:]
        if (types[:1] != ["turn.started"] or types[-1:] != ["turn.completed"]
                or any(t not in ("item.started", "item.updated", "item.completed")
                       for t in types[1:-1])):
            return "unexpected_events", None
        reason, result = interpret(stdout, stderr, code)
        if result:
            for event in events:
                if (event["type"] == "item.completed"
                        and event["item"]["type"] == "agent_message"):
                    json.loads(event["item"]["text"], object_pairs_hook=_unique)
            if not valid_usage({k: v for k, v in events[-1]["usage"].items() if k in USAGE}):
                return "invalid_usage", None
        return reason, result
    except (ValueError, TypeError, KeyError, RecursionError):
        return "malformed_output", None


def require_private(directory):
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise RunnerError("Private operator-owned state required")


def read_receipt(root, scope):
    directory = root / scope["attempt"]
    require_private(root)
    require_private(directory)
    fd = os.open(directory/"status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or not 0 < info.st_size <= 8192):
            raise RunnerError("Invalid receipt file")
        return f.read(8193)


def verify_local(root, scope, result):
    if not valid_result(result, scope) or read_receipt(root, scope) != receipt_bytes(result):
        raise RunnerError("Receipt mismatch, reconcile manually")


class Bridge:
    """Never construct from a deserialized task. Default is fixture only."""
    def __init__(self, root, run_id, scenario="success", *, fixture_timeout=WALL):
        self.root = Path(root)
        self.expected = armed(permit(FAKE, run_id), "a"*32)
        self.scenario = scenario
        self.fixture_timeout = fixture_timeout
        self._live_run = None

    @classmethod
    def authorized_mac(cls, run_id, arm_id):
        if sys.platform != "darwin":
            raise RunnerError("macOS required")
        root = Path.home()/".santa-orchestrator-native-v2"
        root.mkdir(mode=0o700, exist_ok=True)
        bridge = cls(root, run_id)
        bridge.expected = armed(permit(LIVE, run_id), arm_id)
        bridge._arm_id = arm_id
        bridge._live_run = run_id
        return bridge

    def execute(self, request, cancelled):
        if not matches(request, self.expected):
            return hold_receipt(self.expected, "permit_mismatch")
        attempt = self.expected["attempt"]
        try:
            if (self.root/attempt).exists():
                return hold_receipt(self.expected, "already_reserved")
            if self._live_run is None:
                if attempt != FAKE:
                    return hold_receipt(self.expected, "not_authorized")
                command = [sys.executable, "-I", str(Path(__file__).with_name("native_fake.py")),
                           self.scenario]
                env = {"PATH": os.defpath}
                wall = min(WALL, self.fixture_timeout)
            else:
                if not matches(request, armed(permit(LIVE, self._live_run), self._arm_id)):
                    return hold_receipt(self.expected, "not_authorized")
                executable = shutil.which("codex")
                if not executable or not Path(executable).is_absolute():
                    raise RunnerError("missing CLI")
                env = pilot_env()
                command = argv(executable)
                wall = WALL
            report = _run_once(
                self.root, attempt, command, env, wall,
                {"permit": self.expected, "simulated": attempt == FAKE,
                 "approval": "local run opt-in" if attempt == LIVE else "fixture"},
                cancelled=cancelled, parser=_parse,
                verify_cli=attempt == LIVE)
        except AlreadyReserved:
            return hold_receipt(self.expected, "already_reserved")
        except (OSError, RunnerError, subprocess.SubprocessError):
            return hold_receipt(self.expected, "preflight_or_storage_failure")
        if report["state"] != "awaiting_review":
            return hold_receipt(self.expected, report["reason"])
        try:
            raw = read_receipt(self.root, self.expected)
            result = dict(permit=self.expected, state="awaiting_review",
                          execution={k: report[k] for k in EXECUTION},
                          receipt_sha256=hashlib.sha256(raw).hexdigest(),
                          answer=report["result"]["answer"],
                          reported_usage=report["result"]["reported_usage"])
            if valid_result(result, self.expected) and receipt_bytes(result) == raw:
                return result
        except (OSError, RunnerError, KeyError, TypeError):
            pass
        return hold_receipt(self.expected, "receipt_publication_failed")
