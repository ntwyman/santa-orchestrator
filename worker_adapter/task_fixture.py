"""Explicit local fixture capability. No provider executable or command inputs."""
import json
import os
import sys

from temporal_spike.native_policy import EXECUTION
from temporal_spike.task_contract import (
    ANSWERS, FLAGS, INPUTS, PROGRAMS, WALL, decode_receipt, hold, permit, receipt_bytes, same, validate,
)
from .codex_pilot import AlreadyReserved, _run_once
from .native_bridge import read_receipt
from .runner import RunnerError


class Fixture:
    def __init__(self, root, spec, run_id, arm_id, attempt):
        self.root = root
        self.expected = permit(spec, run_id, arm_id, attempt)

    def execute(self, request, cancelled):
        scope = self.expected
        if not same(request, scope):
            return hold(scope, "permit_mismatch")
        kind = scope["task"]["kind"]
        command = [sys.executable, *FLAGS, PROGRAMS[kind], json.dumps(INPUTS[kind])]

        def parse(stdout, stderr, code):
            if code or stderr or stdout != f"{ANSWERS[kind]}\n".encode():
                return "invalid_output", None
            return "", {"answer": int(stdout)}

        try:
            report = _run_once(self.root, scope["attempt"], command, {}, WALL,
                               dict(permit=scope, simulated=True), cancelled=cancelled, parser=parse)
            raw = read_receipt(self.root, scope)
            if raw != (json.dumps(report, sort_keys=True, indent=2)+"\n").encode():
                return hold(scope, "invalid_receipt")
            if report["state"] == "awaiting_review":
                body = dict(permit=scope, state="awaiting_review", answer=report["result"]["answer"])
            else:
                body = hold(scope, report["reason"])
            if EXECUTION <= report.keys():
                body["execution"] = {key: report[key] for key in EXECUTION}
            body["evidence"] = {"simulated": True}
            wire = receipt_bytes(body)
            path = self.root/scope["attempt"]/"receipt.json"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(wire)
                f.flush()
                os.fsync(f.fileno())
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            with path.open("rb") as f:
                if f.read(len(wire)+1) != wire:
                    return hold(scope, "invalid_receipt")
            return validate(decode_receipt(wire), scope)
        except AlreadyReserved:
            return hold(scope, "already_reserved")
        except (OSError, RunnerError):
            return hold(scope, "storage_failure")
