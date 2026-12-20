import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from temporal_spike.task_contract import (
    ANSWERS, REGISTRY, WorkerSpec, decode_receipt, digest, hold, identity,
    permit, receipt_bytes, task, validate,
)
from worker_adapter.task_fixture import Fixture


class ContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = str(uuid4())
        self.attempt = str(uuid4())
        self.spec = task("count")
        self.fixture = Fixture(self.root, self.spec, self.run, "a"*32, self.attempt)
        self.scope = self.fixture.expected

    def test_closed_registry(self):
        for change in (dict(version=4), dict(version=3.0), dict(kind=[]), dict(kind="shell"),
                       dict(input_sha256="0"*64), dict(cwd="/"), dict(prompt="text")):
            with self.assertRaises(ValueError):
                identity(dict(self.spec, **change))
        for run, arm in (("bad", "a"*32), (self.run, "abc"), ("00000000-0000-0000-0000-000000000000", "a"*32)):
            with self.assertRaises(ValueError):
                permit(self.spec, run, arm, self.attempt)

    def test_stale_and_expanded_permits(self):
        for change in (dict(worker="other"), dict(attempt="../"), dict(arm_id="b"*32),
                       dict(run_id=str(uuid4())), dict(wall_seconds=61), dict(capture_bytes=True),
                       dict(reserved_cpu_seconds=5.0), dict(task=dict(self.spec, version=3.0)),
                       dict(task=task("multiply")), dict(command="ignored")):
            reply = self.fixture.execute(dict(self.scope, **change), lambda: False)
            self.assertEqual(reply["reason"], "permit_mismatch")
        self.assertFalse(list(self.root.iterdir()))

    def test_both_routes_tampering_and_restart(self):
        for kind, answer in ANSWERS.items():
            worker = Fixture(self.root, task(kind), self.run, "b"*32, str(uuid4()))
            result = worker.execute(worker.expected, lambda: False)
            self.assertEqual(result["answer"], answer)
            self.assertEqual(validate(result, worker.expected), result)
            for path, value in ((("answer",), answer+1), (("receipt_sha256",), "0"*64),
                                (("execution", "returncode"), False),
                                (("permit", "run_id"), str(uuid4())),
                                (("execution", "streams", "stdout", "bytes"), 123)):
                bad = copy.deepcopy(result)
                obj = bad
                for key in path[:-1]:
                    obj = obj[key]
                obj[path[-1]] = value
                self.assertEqual(validate(bad, worker.expected)["reason"], "invalid_receipt")
            replacement = Fixture(self.root, task(kind), str(uuid4()), "c"*32, worker.expected["attempt"])
            self.assertEqual(replacement.execute(replacement.expected, lambda: False)["reason"],
                             "already_reserved")

    def test_cancel_and_no_retry(self):
        with patch("subprocess.Popen") as spawn:
            self.assertEqual(self.fixture.execute(self.scope, lambda: True)["reason"], "cancelled")
            self.assertEqual(self.fixture.execute(self.scope, lambda: False)["reason"], "already_reserved")
            spawn.assert_not_called()

    def test_local_tampering(self):
        with patch("worker_adapter.task_fixture.read_receipt", return_value=b"{}"):
            self.assertEqual(self.fixture.execute(self.scope, lambda: False)["reason"], "invalid_receipt")

    def test_timeout(self):
        with patch("worker_adapter.task_fixture.WALL", 0):
            self.assertEqual(self.fixture.execute(self.scope, lambda: False)["reason"], "wall_timeout")

    def test_permit_binding_before_reservation(self):
        for changes in (dict(simulated=False), dict(simulated=1), dict(worker="claude-fixture-v3"),
                        dict(worker_spec_sha256="0"*64), dict(attempt=str(uuid4()))):
            request = dict(self.scope, **changes)
            self.assertEqual(self.fixture.execute(request, lambda: False)["reason"], "permit_mismatch")
        self.assertFalse(list(self.root.iterdir()))
        for attempt in ("../", self.attempt.upper(), "00000000-0000-0000-0000-000000000000"):
            with self.assertRaises(ValueError):
                permit(self.spec, self.run, "a"*32, attempt)

    def test_same_task_distinct_attempts(self):
        first = self.fixture.execute(self.scope, lambda: False)
        other = Fixture(self.root, self.spec, str(uuid4()), "b"*32, str(uuid4()))
        second = other.execute(other.expected, lambda: False)
        self.assertEqual(second["answer"], first["answer"])
        self.assertNotEqual(first["receipt_sha256"], second["receipt_sha256"])
        self.assertEqual(validate(first, other.expected)["reason"], "invalid_receipt")
        wire = (self.root/self.attempt/"receipt.json").read_bytes()
        self.assertEqual(decode_receipt(wire), first)
        for raw in (wire+b"\n", b'{"a":1,"a":1}', b'{"a":NaN}', b'{"receipt_sha256":"x"}',
                    b" "*8193, b"\xff", b'{"a": 1}'):
            with self.assertRaises(ValueError):
                decode_receipt(raw)

    def test_tamper_with_recomputed_digest(self):
        reply = self.fixture.execute(self.scope, lambda: False)
        for changes in (dict(simulated=False), dict(worker_spec_sha256="0"*64),
                        dict(worker="other"), dict(attempt=str(uuid4()))):
            forged = dict(self.scope, **changes)
            bad = dict(reply, permit=forged)
            bad["receipt_sha256"] = digest(receipt_bytes(bad))
            self.assertEqual(validate(bad, self.scope)["reason"], "invalid_receipt")
            # Only the controller pin distinguishes two otherwise valid UUIDs.
            if "attempt" not in changes:
                self.assertEqual(validate(bad, forged)["reason"], "invalid_receipt")
        for evidence in ({"simulated": 1}, {"simulated": True, "unknown": True}):
            bad = dict(reply, evidence=evidence)
            bad["receipt_sha256"] = digest(receipt_bytes(bad))
            self.assertEqual(validate(bad, self.scope)["reason"], "invalid_receipt")
        self.assertEqual(len(receipt_bytes({"x": "a"*8184})), 8192)
        with self.assertRaises(ValueError):
            receipt_bytes({"x": "a"*8185})

    def test_provider_registry(self):
        def verify(body):
            return body["evidence"] == {"verdict": "blocked" if body["state"] == "hold" else "ok"}

        registry = dict(REGISTRY)
        registry["mock-v3"] = WorkerSpec("c"*64, frozenset({"multiply"}),
                                         frozenset({"quota", "auth"}), verify)
        with self.assertRaises(ValueError):
            permit(self.spec, self.run, "b"*32, self.attempt, "mock-v3", registry)
        spec = task("multiply")
        scope = permit(spec, self.run, "b"*32, self.attempt, "mock-v3", registry)
        empty = dict(hold(scope, "provider_hold"), provider_reason="quota")
        self.assertEqual(validate(empty, scope, registry), empty)
        blocked = dict(empty, evidence={"verdict": "blocked"})
        blocked["receipt_sha256"] = digest(receipt_bytes(blocked))
        self.assertEqual(validate(blocked, scope, registry), blocked)
        self.assertEqual(validate(blocked, scope)["reason"], "invalid_receipt")
        for change in (dict(provider_reason="unknown"), dict(provider_reason=["quota"]),
                       dict(reason="unregistered"), dict(evidence={"verdict": "ok"}),
                       dict(execution={"raw": "x"})):
            bad = dict(blocked, **change)
            bad["receipt_sha256"] = digest(receipt_bytes(bad))
            self.assertEqual(validate(bad, scope, registry)["reason"], "invalid_receipt")
        fixture = Fixture(self.root, spec, self.run, "a"*32, str(uuid4()))
        source = fixture.execute(fixture.expected, lambda: False)
        success = dict(source, permit=scope, evidence={"verdict": "ok"})
        success["receipt_sha256"] = digest(receipt_bytes(success))
        self.assertEqual(validate(success, scope, registry), success)
        self.assertNotIn(b"sandbox_requested", receipt_bytes(success))

    def test_preserve_cancelled_receipt(self):
        reply = self.fixture.execute(self.scope, lambda: True)
        path = self.root/self.attempt/"receipt.json"
        self.assertEqual(reply["reason"], "cancelled")
        self.assertIsNone(reply["execution"])
        self.assertEqual(decode_receipt(path.read_bytes()), reply)
        self.assertIsNone(self.fixture.execute(self.scope, lambda: False)["receipt_sha256"])
        self.assertEqual(decode_receipt(path.read_bytes()), reply)

    def test_receiptless_transport_roundtrip(self):
        original = hold(self.scope, "permit_mismatch")
        wire = receipt_bytes(original)
        decoded = decode_receipt(wire)
        self.assertEqual(decoded, original)
        self.assertIs(validate(decoded, self.scope), decoded)
        self.assertIsNone(decoded["receipt_sha256"])
        changed = receipt_bytes(dict(original, reason="cancelled"))
        # Both reasons are legal. Only the separately pinned wire hash
        # distinguishes this substitution in transit.
        self.assertNotEqual(digest(wire), digest(changed))
        self.assertEqual(receipt_bytes(decoded), wire)

    def test_malformed_hold_cannot_bypass_validation(self):
        original = hold(self.scope, "already_reserved")
        missing = dict(original)
        del missing["execution"]
        for bad in (missing, dict(original, extra=True), dict(original, reason="other"),
                    dict(original, provider_reason="unknown"), dict(original, reason=[]),
                    dict(original, permit=dict(self.scope, simulated=1)),
                    dict(original, permit=dict(self.scope, attempt=str(uuid4()))),
                    dict(original, evidence=False), dict(original, execution={}),
                    dict(original, state="awaiting_review")):
            decoded = decode_receipt(receipt_bytes(bad))
            self.assertIsNot(validate(decoded, self.scope), decoded)
            self.assertEqual(validate(decoded, self.scope)["reason"], "invalid_receipt")
            if bad.get("evidence") is not None or bad.get("execution") is not None or bad["state"] != "hold":
                self.assertIsNotNone(decoded["receipt_sha256"])

    def test_evidence_digest_survives_decode(self):
        for cancelled in (False, True):
            worker = Fixture(self.root, self.spec, self.run, "c"*32, str(uuid4()))
            result = worker.execute(worker.expected, lambda: cancelled)
            raw = receipt_bytes(result)
            decoded = decode_receipt(raw)
            self.assertEqual(decoded["receipt_sha256"], digest(raw))
            self.assertIs(validate(decoded, worker.expected), decoded)
