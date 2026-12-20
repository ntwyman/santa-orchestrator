"""Deterministic, SDK-free transport policy. No executable inputs."""
import hashlib
import json
from uuid import UUID

WORKFLOW = "SantaNativeCodexTransportV2"
ACTIVITY = "santa-native-codex-transport-v2"
CONTROL = "santa-native-codex-control-v2"
QUEUE = "santa-native-codex-worker-v2"
LIVE = "codex-readonly-v2"
FAKE = "fixture-readonly-v2"
WALL = 60
OPERATOR = "operator"
REVIEWER = "independent-reviewer"
USAGE = {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"}


def permit(attempt, run_id):
    if attempt not in (LIVE, FAKE) or type(run_id) is not str or str(UUID(run_id)) != run_id:
        raise ValueError("invalid pilot identity")
    return dict(attempt=attempt, run_id=run_id, task="mental-6-times-7-v2",
                worker="mac-studio-codex-v2", wall_seconds=WALL, simulated=attempt == FAKE)


def matches(value, expected):
    return (type(value) is dict and value.keys() == expected.keys()
            and all(type(value[k]) is type(v) and value[k] == v for k, v in expected.items()))


def valid_usage(usage):
    return (type(usage) is dict
            and {"input_tokens", "output_tokens"} <= usage.keys() <= USAGE
            and all(type(n) is int and 0 <= n < 2**63 for n in usage.values())
            and usage.get("cached_input_tokens", 0) <= usage["input_tokens"]
            and usage.get("reasoning_output_tokens", 0) <= usage["output_tokens"])


CAPTURE_LIMIT = 256 * 1024
EXECUTION = {"elapsed_seconds", "returncode", "direct_child_reaped",
             "process_tree_proven_stopped", "streams"}


def _digest(value):
    return (type(value) is str and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _execution(meta):
    if type(meta) is not dict or meta.keys() != EXECUTION:
        return False
    streams = meta["streams"]
    if (type(streams) is not dict or streams.keys() != {"stdout", "stderr"}
            or type(meta["elapsed_seconds"]) is not float
            or not 0 <= meta["elapsed_seconds"] <= WALL
            or type(meta["returncode"]) is not int or meta["returncode"] != 0
            or meta["direct_child_reaped"] is not True
            or meta["process_tree_proven_stopped"] is not False):
        return False
    total = 0
    for stream in streams.values():
        if (type(stream) is not dict or stream.keys() != {"bytes", "sha256"}
                or type(stream["bytes"]) is not int or stream["bytes"] < 0
                or not _digest(stream["sha256"])):
            return False
        if stream["bytes"] == 0 and stream["sha256"] != hashlib.sha256(b"").hexdigest():
            return False
        total += stream["bytes"]
    return streams["stdout"]["bytes"] > 0 and total <= CAPTURE_LIMIT


def receipt_bytes(value):
    """Reconstruct the exact successful v2 status file from allowlisted fields."""
    scope = value["permit"]
    report = dict(value["execution"], permit=scope, attempt=scope["attempt"],
                  state="awaiting_review", reason="", simulated=scope["simulated"],
                  approval="fixture" if scope["simulated"] else "local run opt-in",
                  sandbox_requested="read-only", wall_limit_seconds=WALL,
                  result={"answer": value["answer"], "reported_usage": value["reported_usage"]})
    return (json.dumps(report, sort_keys=True, indent=2)+"\n").encode("utf-8")


def valid_result(value, expected):
    fields = {"permit", "state", "answer", "reported_usage", "execution", "receipt_sha256"}
    return (type(value) is dict and value.keys() == fields
            and matches(value["permit"], expected) and value["state"] == "awaiting_review"
            and type(value["answer"]) is int and value["answer"] == 42
            and valid_usage(value["reported_usage"]) and _execution(value["execution"])
            and _digest(value["receipt_sha256"])
            and hashlib.sha256(receipt_bytes(value)).hexdigest() == value["receipt_sha256"])


HOLD_REASONS = frozenset("""
possible_provider_quota nonzero_exit invalid_jsonl provider_reported_error
unexpected_tool_or_item unexpected_turn_count missing_or_ambiguous_completion
unexpected_message_count incorrect_or_invalid_answer invalid_or_missing_usage
invalid_jsonl_or_result unexpected_events invalid_usage malformed_output
launch_or_io_failure cancelled wall_timeout output_limit already_reserved
receipt_publication_failed wrong_delivery permit_mismatch preflight_or_storage_failure
not_authorized adapter_failure invalid_receipt
""".split())


def hold_receipt(scope, reason):
    if type(reason) is not str or reason not in HOLD_REASONS:
        reason = "invalid_receipt"
    return dict(permit=scope, state="hold", reason=reason)


def armed(scope, arm_id):
    if (type(arm_id) is not str or len(arm_id) != 32
            or any(c not in "0123456789abcdef" for c in arm_id)):
        raise ValueError("invalid arm identity")
    return dict(scope, arm_id=arm_id)


class Gate:
    def __init__(self, expected):
        self.expected = expected
        self.state = "awaiting_arm"
        self.approval = self.review = self.result = None
        self.reason = ""

    def decide(self, message):
        if self.state == "awaiting_arm" and type(message) is dict:
            try:
                scope = armed(self.expected, message.get("arm_id"))
            except ValueError:
                return
            if matches(message, dict(scope, role=OPERATOR, decision="arm")):
                self.expected = scope
                self.state = "awaiting_approval"
        elif self.state == "awaiting_approval":
            for decision in ("approve", "deny"):
                if matches(message, dict(self.expected, role=OPERATOR, decision=decision)):
                    self.approval = decision
                    self.state = "approved" if decision == "approve" else "denied"
                    return
        elif self.state == "awaiting_review":
            for decision in ("accept", "reject"):
                if matches(message, dict(self.expected, role=REVIEWER, decision=decision,
                                         receipt_sha256=self.result["receipt_sha256"])):
                    self.review = decision
                    self.state = "accepted" if decision == "accept" else "rejected"
                    return

    def hold(self, reason):
        self.state, self.reason = "hold", reason

    def receive(self, value):
        if self.state != "running":
            return
        if not valid_result(value, self.expected):
            if (type(value) is dict and value.keys() == {"state", "permit", "reason"}
                    and value["state"] == "hold" and matches(value["permit"], self.expected)):
                self.hold(hold_receipt(self.expected, value["reason"])["reason"])
            else:
                self.hold("invalid_receipt")
            return
        self.result = value
        self.state = "awaiting_review"

    def status(self):
        return dict(state=self.state, permit=self.expected, approval=self.approval,
                    review=self.review, result=self.result, reason=self.reason,
                    scientific_certificate=False)
