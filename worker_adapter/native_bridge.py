"""Local one-shot transport. Only operator configuration selects a provider."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from temporal_spike.native_policy import FAKE, LIVE, WALL, matches, permit, valid_usage, USAGE
from .codex_pilot import _run_once, argv, interpret, pilot_env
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


class Bridge:
    """Never construct from a deserialized task. Default is fixture only."""
    def __init__(self, root, run_id, scenario="success", *, fixture_timeout=WALL):
        self.root = Path(root)
        self.expected = permit(FAKE, run_id)
        self.scenario = scenario
        self.fixture_timeout = fixture_timeout
        self._live_run = None

    @classmethod
    def authorized_mac(cls, run_id):
        if sys.platform != "darwin":
            raise RunnerError("macOS required")
        root = Path.home()/".santa-orchestrator-native-v2"
        root.mkdir(mode=0o700, exist_ok=True)
        bridge = cls(root, run_id)
        bridge.expected = permit(LIVE, run_id)
        bridge._live_run = run_id
        return bridge

    def execute(self, request, cancelled):
        if not matches(request, self.expected):
            return {"state": "hold", "reason": "permit_mismatch"}
        attempt = self.expected["attempt"]
        try:
            if (self.root/attempt).exists():
                return {"state": "hold", "reason": "already_reserved"}
            if self._live_run is None:
                if attempt != FAKE:
                    return {"state": "hold", "reason": "not_authorized"}
                command = [sys.executable, "-I", str(Path(__file__).with_name("native_fake.py")),
                           self.scenario]
                env = {"PATH": os.defpath}
                wall = min(WALL, self.fixture_timeout)
            else:
                if not matches(request, permit(LIVE, self._live_run)):
                    return {"state": "hold", "reason": "not_authorized"}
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
        except (OSError, RunnerError, subprocess.SubprocessError):
            return {"state": "hold", "reason": "preflight_or_storage_failure"}
        if report["state"] != "awaiting_review":
            return {"state": "hold", "reason": report["reason"]}
        return dict(permit=self.expected, state="awaiting_review", **report["result"])
