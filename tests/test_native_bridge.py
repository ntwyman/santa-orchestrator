"""No SDK, live executable lookup, authentication, or deployment required."""
import concurrent.futures
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from temporal_spike.native_policy import (
    FAKE, LIVE, OPERATOR, REVIEWER, Gate, HOLD_REASONS, armed, hold_receipt, permit, receipt_bytes, valid_result,
)
from worker_adapter.codex_pilot import ATTEMPT, LIMIT
from worker_adapter.native_bridge import Bridge, _parse, verify_local


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.scope = permit(FAKE, str(uuid4()))
        self.base = self.scope
        self.gate = Gate(self.base)
        self.scope = armed(self.base, "a"*32)
        self.gate.decide(dict(self.scope, role=OPERATOR, decision="arm"))
        self.approve = dict(self.scope, role=OPERATOR, decision="approve")
        self.accept = dict(self.scope, role=REVIEWER, decision="accept")
        streams = {k: {"bytes": 8, "sha256": "a"*64} for k in ("stdout", "stderr")}
        execution = dict(streams=streams, returncode=0, elapsed_seconds=1.0,
                         direct_child_reaped=True, process_tree_proven_stopped=False)
        self.receipt = dict(permit=self.scope, state="awaiting_review", answer=42, execution=execution,
                            reported_usage={"input_tokens": 10, "output_tokens": 4})

        self.receipt["receipt_sha256"] = hashlib.sha256(receipt_bytes(self.receipt)).hexdigest()
        self.accept["receipt_sha256"] = self.receipt["receipt_sha256"]

    def test_arm_order_and_identity(self):
        gate = Gate(self.base)
        arm = dict(self.approve, decision="arm")
        for msg in (self.approve, dict(arm, run_id="other"), dict(arm, arm_id=[]),
                    dict(arm, arm_id=""), dict(arm, role=REVIEWER)):
            gate.decide(msg)
            self.assertEqual(gate.state, "awaiting_arm")
        gate.decide(arm)
        gate.decide(dict(arm, arm_id="b"*32))
        gate.decide(dict(self.approve, arm_id="b"*32))
        self.assertIsNone(gate.approval)
        gate.decide(self.approve)
        self.assertEqual(gate.state, "approved")

    def test_bound_hold_reasons(self):
        for reason in HOLD_REASONS:
            self.gate.state = "running"
            self.gate.receive(hold_receipt(self.scope, reason))
            self.assertEqual((self.gate.state, self.gate.reason), ("hold", reason))
        valid = hold_receipt(self.scope, "cancelled")
        for change in (dict(reason=[]), dict(reason="raw"), dict(extra=True),
                       dict(permit=self.base), dict(permit=dict(self.scope, arm_id="b"*32)),
                       dict(permit=dict(self.scope, run_id=str(uuid4())))):
            self.gate.state = "running"
            self.gate.receive(dict(valid, **change))
            self.assertEqual(self.gate.reason, "invalid_receipt")

    def test_bound_approval_and_denial(self):
        for change in ({"role": REVIEWER}, {"attempt": LIVE}, {"wall_seconds": 60.0},
                       {"run_id": str(uuid4())}, {"worker": "other"}, {"task": "other"},
                       {"decision": "yes"}, {"simulated": 1}, {"command": "anything"}):
            self.gate.decide(dict(self.approve, **change))
            self.assertEqual(self.gate.state, "awaiting_approval")
        self.gate.decide(dict(self.approve, decision="deny"))
        self.gate.decide(self.approve)
        self.assertEqual(self.gate.state, "denied")

    def test_review_is_separate_and_final(self):
        self.gate.decide(self.accept)
        self.gate.decide(self.approve)
        self.assertEqual(self.gate.state, "approved")
        self.gate.state = "running"
        self.gate.decide(self.accept)
        self.gate.receive(self.receipt)
        self.gate.decide(dict(self.accept, role=OPERATOR))
        self.gate.decide(dict(self.accept, receipt_sha256="0"*64))
        self.gate.decide(dict(self.accept, run_id=str(uuid4())))
        self.assertEqual(self.gate.state, "awaiting_review")
        self.gate.decide(dict(self.accept, decision="reject"))
        self.gate.decide(self.accept)
        self.assertEqual(self.gate.state, "rejected")
        self.assertFalse(self.gate.status()["scientific_certificate"])

    def test_invalid_results_hold(self):
        for changes in ({"answer": 42.0}, {"reported_usage": {}},
                        {"permit": permit(LIVE, self.scope["run_id"])}, {"extra": "raw"},
                        {"reported_usage": {"input_tokens": True, "output_tokens": 1}}):
            gate = Gate(self.scope)
            gate.state = "running"
            gate.receive(dict(self.receipt, **changes))
            self.assertEqual(gate.state, "hold")
            self.assertIsNone(gate.result)

    def test_recomputed_digest_cannot_hide_invalid_metadata(self):
        for key, invalid in (("returncode", False), ("returncode", 1),
                             ("elapsed_seconds", float("nan")), ("elapsed_seconds", 61.0),
                             ("elapsed_seconds", True), ("direct_child_reaped", 1),
                             ("direct_child_reaped", False), ("process_tree_proven_stopped", True),
                             ("streams", {}), ("path", "private")):
            receipt = copy.deepcopy(self.receipt)
            receipt["execution"][key] = invalid
            receipt["receipt_sha256"] = hashlib.sha256(receipt_bytes(receipt)).hexdigest()
            self.assertFalse(valid_result(receipt, self.scope), key)
        for key, invalid in (("bytes", LIMIT), ("bytes", -1), ("bytes", True),
                             ("sha256", "g"*64), ("sha256", "a"), ("log", "private")):
            receipt = copy.deepcopy(self.receipt)
            receipt["execution"]["streams"]["stdout"][key] = invalid
            receipt["receipt_sha256"] = hashlib.sha256(receipt_bytes(receipt)).hexdigest()
            self.assertFalse(valid_result(receipt, self.scope), key)
        self.assertFalse(valid_result(dict(self.receipt, receipt_sha256="0"*64), self.scope))
        self.assertFalse(valid_result(dict(self.receipt, reported_usage={
            "input_tokens": 1, "cached_input_tokens": 2, "output_tokens": 1}), self.scope))

    def test_zero_exit_quota_and_unknown_events(self):
        self.assertEqual(_parse(b"", b"rate limit", 0)[0], "possible_provider_quota")
        self.assertEqual(_parse(b"["*2000+b"]"*2000, b"", 0)[0], "malformed_output")
        self.assertEqual(_parse(b'{"type":"other"}', b"", 0)[0], "unexpected_events")


@unittest.skipUnless(os.name == "posix", "POSIX process groups")
class BridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run_id = str(uuid4())
        self.scope = armed(permit(FAKE, self.run_id), "a"*32)
        self.status = self.root/FAKE/"status.json"
        guard = patch("worker_adapter.codex_pilot.check_cli", side_effect=AssertionError("live"))
        guard.start()
        self.addCleanup(guard.stop)

    def execute(self, scenario="success", seconds=60):
        return Bridge(self.root, self.run_id, scenario, fixture_timeout=seconds).execute(
            self.scope, lambda: False)

    def test_success_restart_and_fixed_marker(self):
        self.assertNotIn(ATTEMPT, (FAKE, LIVE))
        result = self.execute()
        self.assertTrue(valid_result(result, self.scope))
        saved = self.status.read_bytes()
        self.assertEqual(result["receipt_sha256"], hashlib.sha256(saved).hexdigest())
        self.assertEqual(saved, receipt_bytes(result))
        verify_local(self.root, self.scope, result)
        self.assertTrue(json.loads(saved)["direct_child_reaped"])
        self.assertNotIn(b"agent_message", saved)
        with patch("subprocess.Popen") as spawn:
            self.assertEqual(self.execute()["reason"], "already_reserved")
            other = Bridge(self.root, str(uuid4()))
            self.assertEqual(other.execute(other.expected, lambda: False)["state"], "hold")
            spawn.assert_not_called()
        self.assertEqual(self.status.read_bytes(), saved)

    def test_local_tampering_fails_closed(self):
        result = self.execute()
        self.status.write_bytes(self.status.read_bytes()+b" ")
        with self.assertRaises(ValueError):
            verify_local(self.root, self.scope, result)
        self.assertEqual(self.execute()["reason"], "already_reserved")

    def test_failed_final_write_never_relaunches(self):
        from worker_adapter.runner import _write_json

        def fail_final(path, data):
            if data["state"] == "awaiting_review":
                raise OSError("simulated publication failure")
            _write_json(path, data)

        with patch("worker_adapter.codex_pilot._write_json", side_effect=fail_final):
            self.assertEqual(self.execute()["state"], "hold")
        self.assertEqual(json.loads(self.status.read_bytes())["state"], "running")
        self.assertEqual(self.execute()["reason"], "already_reserved")

    def test_failed_readback_holds(self):
        with patch("worker_adapter.native_bridge.read_receipt", return_value=b"changed"):
            self.assertEqual(self.execute()["reason"], "receipt_publication_failed")
        self.assertEqual(self.execute()["reason"], "already_reserved")

    def test_ambiguous_restart(self):
        self.status.parent.mkdir(mode=0o700)
        with patch("subprocess.Popen") as spawn:
            for state in (None, "reserved", "running"):
                if state:
                    self.status.write_text(json.dumps({"state": state}))
                self.assertEqual(self.execute()["state"], "hold")
            spawn.assert_not_called()

    def test_simultaneous_delivery(self):
        barrier = threading.Barrier(2)
        def deliver():
            barrier.wait()
            result = self.execute()
            return result.get("reason", result["state"])
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: deliver(), range(2))),
                                  ["already_reserved", "awaiting_review"])

    def test_no_remote_live_switch(self):
        bridge = Bridge(self.root, self.run_id)
        with patch("subprocess.Popen") as spawn:
            for spec in (permit(LIVE, self.run_id), dict(self.scope, prompt="ignored"),
                         dict(self.scope, arm_id="b"*32), dict(self.scope, worker="other")):
                self.assertEqual(bridge.execute(spec, lambda: False)["state"], "hold")
            spawn.assert_not_called()
        self.assertFalse(self.status.parent.exists())

    def test_cancel_before_launch(self):
        with patch("subprocess.Popen") as spawn:
            result = Bridge(self.root, self.run_id).execute(self.scope, lambda: True)
            self.assertEqual(result["reason"], "cancelled")
            spawn.assert_not_called()
        self.assertEqual(self.execute()["reason"], "already_reserved")

    def test_failure_matrix(self):
        for mode, expected in (("quota", "possible_provider_quota"),
                               ("failure", "nonzero_exit"), ("malformed", "malformed_output"),
                               ("tool", "unexpected_tool_or_item"), ("overflow", "output_limit"),
                               ("hang", "wall_timeout")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                bridge = Bridge(folder, self.run_id, mode,
                                fixture_timeout=.25 if mode=="hang" else 3)
                self.assertEqual(bridge.execute(self.scope, lambda: False),
                                 hold_receipt(self.scope, expected))
                raw = (Path(folder)/FAKE/"status.json").read_bytes()
                self.assertNotIn(b"private fixture output", raw)
                receipt = json.loads(raw)
                self.assertTrue(receipt["direct_child_reaped"])
                self.assertFalse(receipt["process_tree_proven_stopped"])
                self.assertLessEqual(sum(s["bytes"] for s in receipt["streams"].values()), LIMIT)
                self.assertEqual(bridge.execute(self.scope, lambda: False)["reason"], "already_reserved")

    def test_interrupt_after_spawn_leaves_running_marker(self):
        with patch("worker_adapter.codex_pilot._capture", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.execute("hang")
        self.assertEqual(json.loads(self.status.read_text())["state"], "running")
        self.assertEqual(self.execute()["reason"], "already_reserved")


class PreflightTests(unittest.TestCase):
    def test_bounded_help_with_fixture_only(self):
        from worker_adapter.codex_pilot import REQUIRED_FLAGS, check_cli
        from worker_adapter.runner import RunnerError
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory)/"fixture"
            fake.write_text("#!/bin/sh\necho " + " ".join(REQUIRED_FLAGS) + "\n")
            fake.chmod(0o700)
            check_cli(fake, {"PATH": os.defpath}, cwd=directory)
            fake.write_text("#!/bin/sh\necho incomplete\n")
            with self.assertRaises(RunnerError):
                check_cli(fake, {"PATH": os.defpath}, cwd=directory)
