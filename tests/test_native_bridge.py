"""No SDK, live executable lookup, authentication, or deployment required."""
import concurrent.futures
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from temporal_spike.native_policy import (
    FAKE, LIVE, OPERATOR, REVIEWER, Gate, permit, valid_result,
)
from worker_adapter.codex_pilot import ATTEMPT, LIMIT
from worker_adapter.native_bridge import Bridge, _parse


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.scope = permit(FAKE, str(uuid4()))
        self.gate = Gate(self.scope)
        self.approve = dict(self.scope, role=OPERATOR, decision="approve")
        self.accept = dict(self.scope, role=REVIEWER, decision="accept")
        self.receipt = dict(permit=self.scope, state="awaiting_review", answer=42,
                            reported_usage={"input_tokens": 10, "output_tokens": 4})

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

    def test_zero_exit_quota_and_unknown_events(self):
        self.assertEqual(_parse(b"", b"rate limit", 0)[0], "possible_provider_quota")
        self.assertEqual(_parse(b'{"type":"other"}', b"", 0)[0], "unexpected_events")


@unittest.skipUnless(os.name == "posix", "POSIX process groups")
class BridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run_id = str(uuid4())
        self.scope = permit(FAKE, self.run_id)
        self.status = self.root/FAKE/"status.json"
        guard = patch("worker_adapter.codex_pilot.check_cli", side_effect=AssertionError("live"))
        guard.start()
        self.addCleanup(guard.stop)

    def execute(self, scenario="success", seconds=3):
        return Bridge(self.root, self.run_id, scenario, fixture_timeout=seconds).execute(
            self.scope, lambda: False)

    def test_success_restart_and_fixed_marker(self):
        self.assertNotIn(ATTEMPT, (FAKE, LIVE))
        result = self.execute()
        self.assertTrue(valid_result(result, self.scope))
        saved = self.status.read_bytes()
        self.assertTrue(json.loads(saved)["direct_child_reaped"])
        self.assertNotIn(b"agent_message", saved)
        with patch("subprocess.Popen") as spawn:
            self.assertEqual(self.execute()["reason"], "already_reserved")
            other = Bridge(self.root, str(uuid4()))
            self.assertEqual(other.execute(other.expected, lambda: False)["state"], "hold")
            spawn.assert_not_called()
        self.assertEqual(self.status.read_bytes(), saved)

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
            return self.execute()["state"]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: deliver(), range(2))),
                                  ["hold", "awaiting_review"])

    def test_no_remote_live_switch(self):
        bridge = Bridge(self.root, self.run_id)
        with patch("subprocess.Popen") as spawn:
            for spec in (permit(LIVE, self.run_id), dict(self.scope, prompt="ignored"),
                         dict(self.scope, worker="other")):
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
                                 {"state":"hold", "reason":expected})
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
