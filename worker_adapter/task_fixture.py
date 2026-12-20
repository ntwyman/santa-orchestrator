"""Explicit local fixture capability. No provider executable or command inputs."""
import sys

from temporal_spike.native_policy import EXECUTION
from temporal_spike.task_contract import (
    ANSWERS, INPUTS, WALL, digest, hold, permit, receipt_bytes, same, validate,
)
from .codex_pilot import AlreadyReserved, _run_once
from .native_bridge import read_receipt
from .runner import RunnerError

PROGRAMS = {"multiply": "import json,sys; a,b=json.loads(sys.argv[1]); print(a*b)",
            "count": "import json,sys; print(len(json.loads(sys.argv[1])))"}


class Fixture:
    def __init__(self, root, spec, run_id, arm_id):
        self.root = root
        self.expected = permit(spec, run_id, arm_id)

    def execute(self, request, cancelled):
        import json
        scope = self.expected
        if not same(request, scope):
            return hold(scope, "permit_mismatch")
        kind = scope["task"]["kind"]
        command = [sys.executable, "-I", "-S", "-c", PROGRAMS[kind], json.dumps(INPUTS[kind])]

        def parse(stdout, stderr, code):
            if code or stderr or stdout != f"{ANSWERS[kind]}\n".encode():
                return "invalid_output", None
            return "", {"answer": int(stdout)}

        try:
            report = _run_once(self.root, scope["attempt"], command, {}, WALL,
                               dict(permit=scope, simulated=True), cancelled=cancelled, parser=parse)
            if report["state"] != "awaiting_review":
                return hold(scope, report["reason"])
            raw = read_receipt(self.root, scope)
            execution = {key: report[key] for key in EXECUTION}
            answer = report["result"]["answer"]
            if raw != receipt_bytes(scope, answer, execution):
                return hold(scope, "invalid_receipt")
            return validate(dict(permit=scope, state="awaiting_review", execution=execution,
                                 answer=answer, receipt_sha256=digest(raw)), scope)
        except AlreadyReserved:
            return hold(scope, "already_reserved")
        except (OSError, RunnerError):
            return hold(scope, "storage_failure")
