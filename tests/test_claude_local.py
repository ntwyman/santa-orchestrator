"""ORCH-005 tests. Everything runs against the SYNTHETIC fake CLI
(worker_adapter/claude_fake.py); no provider is ever contacted."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from worker_adapter import claude_local as cl
from worker_adapter.claude_local import (FAKE_ATTEMPT, LIVE_ATTEMPT, ClaudeLocalAdapter, authorization,
                                         read_receipt, verify_receipt)
from worker_adapter.runner import RunnerError

ARM = "0123456789abcdef0123456789abcdef"


@unittest.skipUnless(os.name == "posix", "POSIX process groups required")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir(mode=0o700)
        self.log = Path(self.tmp.name) / "spawns.log"
        self.run_id = str(uuid.uuid4())
        self.auth = authorization(FAKE_ATTEMPT, self.run_id, ARM)

    def tearDown(self):
        self.tmp.cleanup()

    def adapter(self, scenario="success", wall=5):
        return ClaudeLocalAdapter(self.root, self.run_id, ARM, scenario, fixture_wall=wall, fake_log=self.log)

    def run_scenario(self, scenario, wall=5, cancelled=None):
        return self.adapter(scenario, wall).execute(dict(self.auth), cancelled)

    def spawns(self):
        return self.log.read_text().split() if self.log.exists() else []

    def receipt(self):
        return json.loads(read_receipt(self.root, FAKE_ATTEMPT))


class Success(Base):
    def test_success_receipt(self):
        s = self.run_scenario("success")
        self.assertEqual((s["state"], s["reason"]), ("awaiting_review", ""))
        self.assertEqual(s["result"]["answer"], 42)
        r = verify_receipt(self.root, s)
        self.assertTrue(r["security_fields_verified"])
        self.assertEqual(r["unknown_top_level_fields"], 0)
        self.assertEqual(r["preflight"]["version"], "2.1.352")
        self.assertFalse(r["execution"]["process_tree_proven_stopped"])
        self.assertFalse(r["guarantees"]["os_sandbox"])
        self.assertEqual(self.spawns(), ["--version", "--help", "run"])
        raw = read_receipt(self.root, FAKE_ATTEMPT)
        self.assertNotIn(b"session_id", raw)
        self.assertNotIn(b"00000000-0000", raw)
        json.loads(raw, parse_constant=lambda c: self.fail("non-finite number in receipt"))

    def test_missing_security_fields_stay_unverified(self):
        s = self.run_scenario("minimal")
        self.assertEqual(s["state"], "awaiting_review")   # manual review decides
        r = verify_receipt(self.root, s)
        self.assertFalse(r["security_fields_verified"])
        self.assertIn("num_turns", r["result"]["unverified"])
        self.assertIn("permission_denials", r["result"]["unverified"])

    def test_unknown_fields_are_counted_not_copied(self):
        s = self.run_scenario("unknown_fields")
        self.assertEqual(s["state"], "awaiting_review")
        r = verify_receipt(self.root, s)
        self.assertEqual(r["unknown_top_level_fields"], 3)
        raw = read_receipt(self.root, FAKE_ATTEMPT)
        for word in (b"modelUsage", b"costUSD", b"server_tool_use", b"duration_ms"):
            self.assertNotIn(word, raw)
        self.assertEqual(set(r["result"]["reported_usage"]), {"input_tokens", "output_tokens"})

    def test_ambient_api_key_is_not_forwarded(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture", "CLAUDE_CODE_OAUTH_TOKEN": "fixture"}):
            self.assertEqual(self.run_scenario("success")["state"], "awaiting_review")


class FailClosed(Base):
    CASES = {"refusal": "missing_structured_output", "quota": "possible_provider_quota",
             "auth": "possible_auth_failure", "quota_warning": "possible_provider_quota_warning",
             "denied": "tool_use_attempted_and_denied", "wrong_answer": "incorrect_or_invalid_answer",
             "malformed_optional": "malformed_num_turns", "malformed": "invalid_json",
             "overflow": "output_limit", "sigterm": "terminated_sigterm", "crash": "nonzero_exit",
             "nonexistent": "nonzero_exit"}

    def test_each_failure_holds_with_a_closed_reason(self):
        for scenario, reason in self.CASES.items():
            with self.subTest(scenario=scenario):
                self.tearDown(); self.setUp()
                s = self.run_scenario(scenario)
                self.assertEqual((s["state"], s["reason"], s["result"]), ("hold", reason, None))
                r = verify_receipt(self.root, s)
                self.assertIsNone(r["result"])
                self.assertNotIn(b"private synthetic", read_receipt(self.root, FAKE_ATTEMPT))

    def test_crash_records_signal_exit(self):
        self.run_scenario("crash")
        self.assertLess(self.receipt()["execution"]["returncode"], 0)

    def test_timeout_and_descendant_are_stopped(self):
        for scenario in ("hang", "descendant"):
            with self.subTest(scenario=scenario):
                self.tearDown(); self.setUp()
                s = self.run_scenario(scenario, wall=0.5)
                self.assertEqual((s["state"], s["reason"]), ("hold", "wall_timeout"))
                ex = self.receipt()["execution"]
                self.assertTrue(ex["direct_child_reaped"])
                self.assertFalse(ex["process_tree_proven_stopped"])

    def test_preflight_blocks_before_the_run(self):
        for scenario, reason in (("old_version", "preflight_version_below_minimum"),
                                 ("missing_flag", "preflight_required_flags_missing")):
            with self.subTest(scenario=scenario):
                self.tearDown(); self.setUp()
                s = self.run_scenario(scenario)
                self.assertEqual((s["state"], s["reason"]), ("hold", reason))
                self.assertEqual(self.spawns(), ["--version", "--help"])
                self.assertIsNone(self.receipt()["execution"])

    def test_argv_drift_is_refused_by_the_fake(self):
        original = cl.contract.argv
        with patch.object(cl.contract, "argv", lambda exe: original(exe)[:-1] + ["other prompt"]):
            s = self.run_scenario("success")
        self.assertEqual((s["state"], s["reason"]), ("hold", "nonzero_exit"))


class Authorization(Base):
    def test_missing_authorization(self):
        s = self.adapter().execute(None)
        self.assertEqual((s["state"], s["reason"], s["receipt_sha256"]), ("hold", "not_authorized", None))
        self.assertFalse((self.root / FAKE_ATTEMPT).exists())
        self.assertEqual(self.spawns(), [])

    def test_mismatched_authorizations_spawn_nothing(self):
        bad = [{**self.auth, "run_id": str(uuid.uuid4())}, {**self.auth, "arm_id": "f" * 32},
               {**self.auth, "task_digest": "0" * 64}, {**self.auth, "simulated": 1},
               {**self.auth, "wall_seconds": 61}, {**self.auth, "extra": 1},
               {k: v for k, v in self.auth.items() if k != "worker"},
               authorization(LIVE_ATTEMPT, self.run_id, ARM), [self.auth], "x"]
        for request in bad:
            with self.subTest(request=str(request)[:60]):
                s = self.adapter().execute(request)
                self.assertEqual((s["state"], s["reason"]), ("hold", "authorization_mismatch"))
        self.assertFalse((self.root / FAKE_ATTEMPT).exists())
        self.assertEqual(self.spawns(), [])

    def test_bad_identities_are_rejected_at_construction(self):
        for run_id, arm in (("not-a-uuid", ARM), (self.run_id.upper(), ARM), (self.run_id, "A" * 32),
                            (self.run_id, "a" * 31), (str(uuid.UUID(int=0)), ARM), (None, ARM),
                            (self.run_id, None)):
            with self.subTest(run_id=run_id, arm=arm), self.assertRaises(ValueError):
                ClaudeLocalAdapter(self.root, run_id, arm)

    def test_replayed_authorization_never_spawns_twice(self):
        first = self.run_scenario("success")
        again = self.run_scenario("success")
        self.assertEqual(again["reason"], "already_reserved")
        self.assertEqual(self.spawns().count("run"), 1)
        verify_receipt(self.root, first)   # the original receipt is untouched

    def test_task_digest_pins_the_contract(self):
        self.assertEqual(cl.TASK_SPEC["argv_tail"], cl.contract.argv("claude")[1:])
        self.assertEqual(cl.TASK_DIGEST, hashlib.sha256(cl._canonical(cl.TASK_SPEC)).hexdigest())


class Recovery(Base):
    def test_interrupted_reservations_are_never_reused(self):
        for content in (None, '{"state": "running", "pid": 1}\n'):
            with self.subTest(content=content):
                self.tearDown(); self.setUp()
                d = self.root / FAKE_ATTEMPT
                d.mkdir(mode=0o700)
                if content:
                    (d / "status.json").write_text(content)
                s = self.run_scenario("success")
                self.assertEqual(s["reason"], "already_reserved")
                self.assertEqual(self.spawns(), [])
                self.assertEqual((d / "status.json").read_text() if content else None, content)

    def test_cancel_before_launch(self):
        s = self.run_scenario("success", cancelled=lambda: True)
        self.assertEqual((s["state"], s["reason"]), ("hold", "cancelled"))
        self.assertEqual(self.spawns(), [])          # not even --version
        self.assertIsNotNone(s["receipt_sha256"])    # post-reservation evidence kept
        verify_receipt(self.root, s)

    def test_cancel_between_version_and_help(self):
        s = self.run_scenario("success", cancelled=lambda: "--version" in self.spawns())
        self.assertEqual((s["state"], s["reason"]), ("hold", "cancelled"))
        self.assertEqual(self.spawns(), ["--version"])

    def test_cancel_during_run(self):
        calls = []
        def cancelled():
            calls.append(1)
            return "run" in self.spawns() and len(calls) > 20
        s = self.run_scenario("hang", wall=10, cancelled=cancelled)
        self.assertEqual((s["state"], s["reason"]), ("hold", "cancelled"))
        self.assertTrue(self.receipt()["execution"]["direct_child_reaped"])

    def test_adapter_crash_leaves_running_reservation(self):
        def boom():
            if "run" in self.spawns():
                raise KeyboardInterrupt
            return False
        with self.assertRaises(KeyboardInterrupt):
            self.run_scenario("hang", wall=10, cancelled=boom)
        self.assertEqual(self.receipt()["state"], "running")
        self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")


class ReceiptIntegrity(Base):
    def test_tampered_receipt_or_summary_is_detected(self):
        s = self.run_scenario("success")
        path = self.root / FAKE_ATTEMPT / "status.json"
        for summary in ({**s, "result": {**s["result"], "answer": 41}}, {**s, "state": "hold"},
                        {**s, "receipt_sha256": "0" * 64}, {**s, "authorization": {**s["authorization"], "arm_id": "f" * 32}},
                        {**s, "receipt_sha256": None}, None):
            with self.subTest(summary=str(summary)[:50]), self.assertRaises(RunnerError):
                verify_receipt(self.root, summary)
        path.write_bytes(path.read_bytes().replace(b'"answer": 42', b'"answer": 41'))
        with self.assertRaises(RunnerError):
            verify_receipt(self.root, s)

    def test_unsafe_receipt_files_are_refused(self):
        s = self.run_scenario("success")
        path = self.root / FAKE_ATTEMPT / "status.json"
        real = path.with_name("real.json")
        path.rename(real)
        path.symlink_to(real)
        with self.assertRaises((RunnerError, OSError)):
            verify_receipt(self.root, s)
        path.unlink(); real.rename(path)
        os.chmod(path, 0o644)
        with self.assertRaises(RunnerError):
            verify_receipt(self.root, s)

    def test_shared_state_root_is_refused(self):
        os.chmod(self.root, 0o755)
        s = self.run_scenario("success")
        self.assertEqual((s["state"], s["reason"], s["receipt_sha256"]), ("hold", "unsafe_state_root", None))
        self.assertEqual(self.spawns(), [])
        self.assertFalse((self.root / FAKE_ATTEMPT).exists())


class DeadlinesAndFaults(Base):
    def test_one_deadline_covers_help_and_run(self):
        started = time.monotonic()
        s = self.run_scenario("slow_help", wall=1)
        self.assertEqual((s["state"], s["reason"]), ("hold", "wall_timeout"))
        self.assertLess(time.monotonic() - started, 2.5)   # not 5 s help cap + 1 s run
        self.assertEqual(self.spawns(), ["--version", "--help"])
        self.assertIsNone(self.receipt()["execution"])

    def test_cleanup_overrun_is_recorded(self):
        real = cl._stop_group
        with patch.object(cl, "_stop_group", lambda proc: real(proc) and False):
            s = self.run_scenario("hang", wall=0.5)
        self.assertEqual((s["state"], s["reason"]), ("hold", "wall_timeout"))
        r = self.receipt()
        self.assertTrue(r["cleanup_overrun"])
        self.assertFalse(r["execution"]["direct_child_reaped"])
        self.assertFalse(r["execution"]["process_tree_proven_stopped"])

    def test_post_run_receipt_read_failure_holds(self):
        with patch.object(cl, "read_receipt", side_effect=OSError("synthetic storage fault")):
            s = self.run_scenario("success")
        self.assertEqual((s["state"], s["reason"], s["receipt_sha256"]), ("hold", "receipt_read_failed", None))
        self.assertEqual(self.receipt()["state"], "awaiting_review")   # reservation and receipt intact
        self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")

    def test_storage_fault_on_reservation_write(self):
        with patch.object(cl, "_write_json", side_effect=OSError("synthetic storage fault")):
            s = self.run_scenario("success")
        self.assertEqual((s["state"], s["reason"]), ("hold", "storage_failure"))
        self.assertTrue((self.root / FAKE_ATTEMPT).is_dir())          # reservation not weakened
        self.assertEqual(self.spawns(), [])
        self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")

    def test_storage_fault_while_running_stops_the_child(self):
        real, calls = cl._write_json, []
        def flaky(path, data):
            calls.append(data["state"])
            if data["state"] == "running":
                raise OSError("synthetic storage fault")
            return real(path, data)
        with patch.object(cl, "_write_json", flaky):
            s = self.run_scenario("hang", wall=5)
        self.assertEqual((s["state"], s["reason"]), ("hold", "launch_or_io_failure"))
        self.assertTrue(self.receipt()["execution"]["direct_child_reaped"])


class PathSafety(Base):
    def test_unsafe_attempts_never_reach_the_filesystem(self):
        def forbidden(*a, **k):
            raise AssertionError("filesystem touched")
        s = self.run_scenario("success")
        bad_auths = [{**s["authorization"], "attempt": a} for a in
                     ("../escape", "/etc", FAKE_ATTEMPT + "/..", "", 5, None, ["claude-fixture-v1"])]
        bad_auths += [{**s["authorization"], "run_id": str(uuid.UUID(int=0))},
                      {**s["authorization"], "extra": 1}, "claude-fixture-v1", None]
        with patch.object(cl.os, "open", forbidden), patch.object(cl.Path, "lstat", forbidden):
            for auth in bad_auths:
                with self.subTest(auth=str(auth)[:60]), self.assertRaises(RunnerError):
                    verify_receipt(self.root, {**s, "authorization": auth})
            for attempt in ("../escape", "/etc/passwd", FAKE_ATTEMPT + "/../x", None, 3):
                with self.subTest(attempt=attempt), self.assertRaises(RunnerError):
                    read_receipt(self.root, attempt)
            # Control: a valid summary does reach the (patched) filesystem calls.
            with self.assertRaises(AssertionError):
                verify_receipt(self.root, s)

    def test_malformed_summaries_raise_runner_error_only(self):
        s = self.run_scenario("success")
        for summary in ({k: v for k, v in s.items() if k != "result"}, {**s, "extra": 1}, [], "x",
                        {**s, "receipt_sha256": 5}, {**s, "receipt_sha256": "ab"}):
            with self.subTest(summary=str(summary)[:50]), self.assertRaises(RunnerError):
                verify_receipt(self.root, summary)


class LiveDisabled(unittest.TestCase):
    def test_live_entry_is_disabled(self):
        self.assertFalse(cl.LIVE_ENABLED)
        with self.assertRaises(RunnerError):
            ClaudeLocalAdapter.authorized_mac(str(uuid.uuid4()), ARM)

    def test_module_never_resolves_a_real_cli(self):
        source = Path(cl.__file__).read_text()
        self.assertNotIn("shutil", source)
        self.assertNotIn('which(', source)


if __name__ == "__main__":
    unittest.main()
