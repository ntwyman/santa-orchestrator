"""Deterministic, SDK-free transport policy. No executable inputs."""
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
            and all(type(n) is int and 0 <= n < 2**63 for n in usage.values()))


def valid_result(value, expected):
    if type(value) is not dict or set(value) != {"permit", "state", "answer", "reported_usage"}:
        return False
    return (matches(value["permit"], expected) and value["state"] == "awaiting_review"
            and type(value["answer"]) is int and value["answer"] == 42
            and valid_usage(value["reported_usage"]))


class Gate:
    def __init__(self, expected):
        self.expected = expected
        self.state = "awaiting_approval"
        self.approval = self.review = self.result = None
        self.reason = ""

    def decide(self, message):
        if self.state == "awaiting_approval":
            for decision in ("approve", "deny"):
                if matches(message, dict(self.expected, role=OPERATOR, decision=decision)):
                    self.approval = decision
                    self.state = "approved" if decision == "approve" else "denied"
                    return
        elif self.state == "awaiting_review":
            for decision in ("accept", "reject"):
                if matches(message, dict(self.expected, role=REVIEWER, decision=decision)):
                    self.review = decision
                    self.state = "accepted" if decision == "accept" else "rejected"
                    return

    def hold(self, reason):
        self.state, self.reason = "hold", reason

    def receive(self, value):
        if self.state != "running":
            return
        if not valid_result(value, self.expected):
            if (isinstance(value, dict) and value.get("state") == "hold" and
                    value.get("reason") in ("possible_provider_quota", "nonzero_exit",
                    "cancelled", "wall_timeout", "output_limit", "already_reserved",
                    "wrong_delivery", "permit_mismatch", "preflight_or_storage_failure")):
                self.hold(value["reason"])
            else:
                self.hold("invalid_receipt")
            return
        self.result = value
        self.state = "awaiting_review"

    def status(self):
        return dict(state=self.state, permit=self.expected, approval=self.approval,
                    review=self.review, result=self.result, reason=self.reason,
                    scientific_certificate=False)
