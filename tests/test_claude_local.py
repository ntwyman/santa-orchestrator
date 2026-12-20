"""ORCH-005 tests against the frozen ORCH-004 R1 contract (a574e06).

Everything runs against the SYNTHETIC fake CLI (worker_adapter/claude_fake.py);
no provider is ever contacted. The Claude registry entry exists only in test
scope via claude_registry(); the default v3 registry is never modified.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from temporal_spike import task_contract as v3
from worker_adapter import claude_local as cl
from worker_adapter.claude_local import ClaudeLocalAdapter, claude_registry, read_status, read_wire, verify_local
from worker_adapter.runner import RunnerError

ARM = "0123456789abcdef0123456789abcdef"


def resign(result):
    return {**result, "receipt_sha256": hashlib.sha256(v3.receipt_bytes(result)).hexdigest()}


@unittest.skipUnless(os.name == "posix", "POSIX process groups required")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir(mode=0o700)
        self.log = Path(self.tmp.name) / "spawns.log"
        self.run_id = str(uuid.uuid4())
        self.attempt = str(uuid.uuid4())
        self.registry = claude_registry()

    def tearDown(self):
        self.tmp.cleanup()

    def adapter(self, scenario="success", wall=5):
        return ClaudeLocalAdapter(self.root, self.run_id, ARM, self.attempt, scenario,
                                  fixture_wall=wall, fake_log=self.log)

    def run_scenario(self, scenario, wall=5, cancelled=None):
        a = self.adapter(scenario, wall)
        return a.execute(dict(a.expected), cancelled)

    @property
    def expected(self):
        return self.adapter().expected

    def spawns(self):
        return self.log.read_text().split() if self.log.exists() else []

    def status(self):
        return json.loads(read_status(self.root, self.attempt))

    def assertControllerAccepts(self, result):
        """Independent check: the controller's own validate() over the exact wire bytes."""
        wire = read_wire(self.root, self.attempt)
        self.assertEqual(v3.receipt_bytes(result), wire)
        self.assertLessEqual(len(wire), v3.MAX_RECEIPT)
        self.assertEqual(hashlib.sha256(wire).hexdigest(), result["receipt_sha256"])
        self.assertEqual(v3.validate(v3.decode_receipt(wire), self.expected, self.registry), result)
        verify_local(self.root, result, self.registry)


class Contract(Base):
    def test_default_registry_is_untouched(self):
        self.assertEqual(set(v3.REGISTRY), {"local-fixture-v3"})
        self.assertEqual(self.registry[cl.WORKER].kinds, frozenset({"multiply"}))
        with self.assertRaises(ValueError):      # unusable without the test-scope registry
            v3.permit(v3.task("multiply"), self.run_id, ARM, self.attempt, cl.WORKER)

    def test_permit_is_simulated_and_pins_the_spec(self):
        p = self.expected
        self.assertIs(p["simulated"], True)
        self.assertEqual(p["worker_spec_sha256"], cl.TASK_DIGEST)
        self.assertEqual(cl.TASK_SPEC["argv_tail"], cl.contract.argv("claude")[1:])
        self.assertEqual(cl.TASK_DIGEST, hashlib.sha256(cl._canonical(cl.TASK_SPEC)).hexdigest())

    def test_count_is_not_a_claude_kind(self):
        with self.assertRaises(ValueError):
            v3.permit(v3.task("count"), self.run_id, ARM, self.attempt, cl.WORKER, self.registry)

    def test_every_parser_code_is_in_the_closed_set(self):
        source = Path(cl.contract.__file__).read_text()
        codes = set(re.findall(r'return "([a-z_]+)"', source)) | {
            "nonzero_exit", "provider_reported_error", "max_turns_reached", "budget_estimate_reached",
            "subtype_not_success", "possible_provider_quota_warning", "possible_auth_failure_warning"}
        self.assertLessEqual(codes, cl.PROVIDER_REASONS)
        for code in cl.PROVIDER_REASONS:
            self.assertRegex(code, r"^[a-z_]{1,48}$")
        self.assertFalse(cl.PROVIDER_REASONS & v3.REASONS)


class Success(Base):
    def test_success_is_accepted_by_the_controller(self):
        s = self.run_scenario("success")
        self.assertEqual((s["state"], s["answer"]), ("awaiting_review", 42))
        self.assertEqual(set(s), set(v3.Success.__annotations__))
        self.assertControllerAccepts(s)
        ev = s["evidence"]
        self.assertTrue(ev["security_fields_verified"])
        self.assertEqual((ev["unknown_top_level_fields"], ev["cli_version"], ev["cleanup_overrun"]),
                         (0, "2.1.352", False))
        self.assertFalse(ev["guarantees"]["os_sandbox"])
        self.assertFalse(s["execution"]["process_tree_proven_stopped"])
        self.assertEqual(self.spawns(), ["--version", "--help", "run"])
        wire = read_wire(self.root, self.attempt)
        for word in (b"session_id", b"00000000-0000", b"private synthetic"):
            self.assertNotIn(word, wire)

    def test_missing_security_fields_stay_unverified(self):
        s = self.run_scenario("minimal")
        self.assertEqual(s["state"], "awaiting_review")   # manual review decides
        self.assertControllerAccepts(s)
        self.assertFalse(s["evidence"]["security_fields_verified"])
        self.assertIn("num_turns", s["evidence"]["unverified"])
        self.assertIn("permission_denials", s["evidence"]["unverified"])

    def test_unknown_fields_are_counted_not_copied(self):
        s = self.run_scenario("unknown_fields")
        self.assertControllerAccepts(s)
        self.assertEqual(s["evidence"]["unknown_top_level_fields"], 3)
        wire = read_wire(self.root, self.attempt)
        for word in (b"modelUsage", b"costUSD", b"server_tool_use", b"duration_ms"):
            self.assertNotIn(word, wire)

    def test_ambient_api_key_is_not_forwarded(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture", "CLAUDE_CODE_OAUTH_TOKEN": "fixture"}):
            self.assertEqual(self.run_scenario("success")["state"], "awaiting_review")


class FailClosed(Base):
    PROVIDER = {"refusal": "missing_structured_output", "quota": "possible_provider_quota",
                "auth": "possible_auth_failure", "quota_warning": "possible_provider_quota_warning",
                "denied": "tool_use_attempted_and_denied", "wrong_answer": "incorrect_or_invalid_answer",
                "malformed_optional": "malformed_num_turns", "malformed": "invalid_json",
                "sigterm": "terminated_sigterm", "crash": "nonzero_exit", "nonexistent": "nonzero_exit",
                "old_version": "preflight_version_below_minimum",
                "missing_flag": "preflight_required_flags_missing"}

    def test_provider_failures_are_provider_holds(self):
        for scenario, code in self.PROVIDER.items():
            with self.subTest(scenario=scenario):
                self.tearDown(); self.setUp()
                s = self.run_scenario(scenario)
                self.assertEqual((s["state"], s["reason"], s["provider_reason"]), ("hold", "provider_hold", code))
                self.assertControllerAccepts(s)
                ev = s["evidence"]
                self.assertEqual((ev["reported_usage"], ev["unverified"], ev["security_fields_verified"]),
                                 ({}, [], False))

    def test_overflow_maps_to_the_controller_reason(self):
        s = self.run_scenario("overflow")
        self.assertEqual((s["reason"], s["provider_reason"]), ("output_limit", None))
        self.assertControllerAccepts(s)

    def test_preflight_blocks_before_the_run(self):
        self.run_scenario("old_version")
        self.assertEqual(self.spawns(), ["--version", "--help"])
        self.assertIsNone(self.status()["execution"])

    def test_timeout_and_descendant_are_stopped(self):
        for scenario in ("hang", "descendant"):
            with self.subTest(scenario=scenario):
                self.tearDown(); self.setUp()
                s = self.run_scenario(scenario, wall=0.5)
                self.assertEqual((s["reason"], s["provider_reason"]), ("wall_timeout", None))
                self.assertControllerAccepts(s)
                self.assertTrue(s["execution"]["direct_child_reaped"])
                self.assertFalse(s["execution"]["process_tree_proven_stopped"])

    def test_crash_records_signal_exit(self):
        self.assertLess(self.run_scenario("crash")["execution"]["returncode"], 0)

    def test_argv_drift_is_refused_by_the_fake(self):
        original = cl.contract.argv
        with patch.object(cl.contract, "argv", lambda exe: original(exe)[:-1] + ["other prompt"]):
            s = self.run_scenario("success")
        self.assertEqual(s["provider_reason"], "nonzero_exit")


class WrongPermit(Base):
    """The adapter compares the request to its constructor-pinned permit; nothing spawns on mismatch."""

    def test_mismatched_permits_spawn_nothing(self):
        p = self.expected
        local = v3.permit(v3.task("multiply"), self.run_id, ARM, self.attempt)    # Codex's fixture worker
        bad = [None, [p], "x", {**p, "run_id": str(uuid.uuid4())}, {**p, "arm_id": "f" * 32},
               {**p, "attempt": str(uuid.uuid4())}, {**p, "simulated": False}, {**p, "simulated": 1},
               {**p, "worker_spec_sha256": "0" * 64}, {**p, "worker": "local-fixture-v3"}, local,
               {**p, "task": v3.task("count")}, {**p, "task": {**p["task"], "input_sha256": "0" * 64}},
               {**p, "task": {**p["task"], "extra": 1}}, {**p, "wall_seconds": 61}, {**p, "extra": 1},
               {k: v for k, v in p.items() if k != "worker_spec_sha256"}]
        for request in bad:
            with self.subTest(request=str(request)[:70]):
                s = self.adapter().execute(request)
                self.assertEqual(s, v3.hold(p, "permit_mismatch"))
                self.assertEqual(v3.validate(s, p, self.registry), s)   # a valid receiptless hold
        self.assertFalse((self.root / self.attempt).exists())
        self.assertEqual(self.spawns(), [])

    def test_bad_identities_are_rejected_at_construction(self):
        for run_id, arm, attempt in (("not-a-uuid", ARM, self.attempt), (self.run_id.upper(), ARM, self.attempt),
                                     (str(uuid.UUID(int=0)), ARM, self.attempt), (self.run_id, "A" * 32, self.attempt),
                                     (self.run_id, ARM, self.attempt.upper()), (self.run_id, ARM, str(uuid.uuid1())),
                                     (self.run_id, ARM, "../escape"), (self.run_id, ARM, None)):
            with self.subTest(run_id=run_id, arm=arm, attempt=attempt), \
                    self.assertRaises((ValueError, AttributeError, TypeError)):
                ClaudeLocalAdapter(self.root, run_id, arm, attempt)

    def test_no_permit_value_reaches_argv_env_or_cwd(self):
        seen = []
        real = cl.subprocess.Popen
        def spy(cmd, cwd=None, env=None, **kw):
            seen.append((cmd, cwd, env))
            return real(cmd, cwd=cwd, env=env, **kw)
        with patch.object(cl.subprocess, "Popen", spy):
            self.run_scenario("success")
        self.assertEqual(len(seen), 3)
        values = {self.run_id, ARM, self.attempt, cl.TASK_DIGEST, self.expected["task"]["input_sha256"],
                  str(self.root)}
        for cmd, cwd, env in seen:
            blob = json.dumps([cmd, cwd, env])
            for v in values:
                self.assertNotIn(v, blob)


class Tamper(Base):
    """The controller's validate() must hold on any change to the result, even when re-signed."""

    def test_tampered_success_is_held(self):
        s = self.run_scenario("success")
        ev = s["evidence"]
        mutations = [{**s, "answer": 41}, {**s, "state": "hold"},
                     {**s, "permit": {**s["permit"], "simulated": False}},
                     {**s, "evidence": {**ev, "cleanup_overrun": True}},
                     {**s, "evidence": {**ev, "guarantees": {**ev["guarantees"], "os_sandbox": True}}},
                     {**s, "evidence": {**ev, "simulated": False}},
                     {**s, "evidence": {**ev, "preflight_problems": ["version_unparsed"]}},
                     {**s, "evidence": {**ev, "reported_usage": {}}},
                     {**s, "evidence": {**ev, "extra": 1}},
                     {**s, "evidence": {**ev, "adapter": "codex"}},
                     {**s, "evidence": {**ev, "security_fields_verified": False}},
                     {**s, "evidence": {**ev, "local_status_sha256": "x"}},
                     {**s, "evidence": {**ev, "reported_usage": {"input_tokens": 10**12, "output_tokens": 1}}}]
        g = ev["guarantees"]
        mutations += [{**s, "evidence": {**ev, "cli_version": v}} for v in ("0.0.0", "2.1.258", "1.99.999")]
        mutations += [{**s, "evidence": {**ev, "guarantees": {**g, k: int(v)}}} for k, v in g.items()]
        mutations += [{**s, "evidence": {**ev, "guarantees": {k: v for k, v in g.items() if k != "os_sandbox"}}},
                      {**s, "evidence": {**ev, "guarantees": {**g, "extra": False}}},
                      {**s, "evidence": {**ev, "guarantees": [list(i) for i in g.items()]}}]
        held = v3.hold(self.expected, "invalid_receipt")
        self.assertEqual(v3.validate({**s, "receipt_sha256": "0" * 64}, self.expected, self.registry), held)
        for m in mutations:
            with self.subTest(m=str(m)[:80]):
                self.assertEqual(v3.validate(resign(m), self.expected, self.registry), held)

    def test_minimum_version_boundary_and_older_cli_holds(self):
        s = self.run_scenario("success")
        ok = resign({**s, "evidence": {**s["evidence"], "cli_version": "2.1.259"}})
        self.assertEqual(v3.validate(ok, self.expected, self.registry), ok)        # control: the minimum passes
        self.tearDown(); self.setUp()
        h = self.run_scenario("old_version")                                       # a hold may report an older CLI
        self.assertEqual((h["provider_reason"], h["evidence"]["cli_version"]),
                         ("preflight_version_below_minimum", "2.1.258"))
        self.assertControllerAccepts(h)

    def test_tampered_hold_is_held(self):
        s = self.run_scenario("quota")
        bad = [{**s, "provider_reason": "unknown_code"}, {**s, "provider_reason": None},
               {**s, "provider_reason": "cleanup_overrun"},       # evidence says no overrun
               {**s, "reason": "wall_timeout"},                   # controller reason with a provider code
               {**s, "provider_reason": "preflight_version_unparsed"},
               {**s, "evidence": {**s["evidence"], "reported_usage": {"input_tokens": 1, "output_tokens": 1}}},
               {**s, "evidence": {**s["evidence"], "unverified": ["type"]}},
               {**s, "evidence": {**s["evidence"], "guarantees": {**s["evidence"]["guarantees"], "os_sandbox": 0}}}]
        for m in bad:
            with self.subTest(m=str(m)[:80]):
                self.assertEqual(v3.validate(resign(m), self.expected, self.registry)["reason"], "invalid_receipt")

    def test_tampered_local_files_are_detected(self):
        for name, old, new in (("status.json", b'"answer": 42', b'"answer": 41'),
                               ("receipt.json", b'"answer":42', b'"answer":41')):
            with self.subTest(name=name):
                self.tearDown(); self.setUp()
                s = self.run_scenario("success")
                path = self.root / self.attempt / name
                path.write_bytes(path.read_bytes().replace(old, new))
                with self.assertRaises(RunnerError):
                    verify_local(self.root, s)

    def test_unsafe_receipt_files_are_refused(self):
        s = self.run_scenario("success")
        path = self.root / self.attempt / "receipt.json"
        real = path.with_name("real.json")
        path.rename(real)
        path.symlink_to(real)
        with self.assertRaises((RunnerError, OSError)):
            verify_local(self.root, s)
        path.unlink(); real.rename(path)
        os.chmod(path, 0o644)
        with self.assertRaises(RunnerError):
            verify_local(self.root, s)


class BoundedEvidence(Base):
    def test_receipts_fit_the_canonical_limit(self):
        sizes = {}
        for scenario in ("success", "minimal", "unknown_fields", "quota", "old_version", "overflow"):
            self.tearDown(); self.setUp()
            self.run_scenario(scenario)
            sizes[scenario] = len(read_wire(self.root, self.attempt))
        self.assertLess(max(sizes.values()), v3.MAX_RECEIPT // 2, sizes)

    def test_oversize_evidence_is_never_published(self):
        with patch.object(cl, "GUARANTEES", {**cl.GUARANTEES, "pad": "x" * v3.MAX_RECEIPT}):
            s = self.run_scenario("success")
        self.assertEqual(s, v3.hold(self.expected, "storage_failure"))
        self.assertFalse((self.root / self.attempt / "receipt.json").exists())
        self.assertTrue((self.root / self.attempt / "status.json").exists())   # marker and evidence kept


class Deadlines(Base):
    def test_no_spawn_after_the_deadline(self):
        clock = iter([0.0] + [1000.0] * 100)   # the deadline has passed before the first spawn check
        with patch.object(cl.time, "monotonic", lambda: next(clock)):
            s = self.run_scenario("success", wall=1)
        self.assertEqual((s["reason"], s["provider_reason"]), ("wall_timeout", None))
        self.assertEqual(self.spawns(), [])
        self.assertIsNone(s["execution"])
        self.assertControllerAccepts(s)

    def test_no_main_spawn_after_preflight_uses_the_budget(self):
        real = cl.ClaudeLocalAdapter._bounded
        def slow(self_, command, env, cwd, cancelled, deadline):
            out = real(self_, command, env, cwd, cancelled, deadline)
            if command[-1] == "--help":
                time.sleep(max(0.0, deadline - time.monotonic()) + 0.05)
            return out
        with patch.object(cl.ClaudeLocalAdapter, "_bounded", slow):
            s = self.run_scenario("success", wall=0.6)
        self.assertEqual(s["reason"], "wall_timeout")
        self.assertEqual(self.spawns(), ["--version", "--help"])

    def test_one_deadline_covers_help_and_run(self):
        started = time.monotonic()
        s = self.run_scenario("slow_help", wall=1)
        self.assertEqual(s["reason"], "wall_timeout")
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(self.spawns(), ["--version", "--help"])

    def test_unreaped_child_records_cleanup_overrun(self):
        real = cl._stop_group
        with patch.object(cl, "_stop_group", lambda proc: real(proc) and False):
            s = self.run_scenario("hang", wall=0.5)
        self.assertEqual(s["reason"], "wall_timeout")
        self.assertTrue(s["evidence"]["cleanup_overrun"])
        self.assertFalse(s["execution"]["direct_child_reaped"])
        self.assertControllerAccepts(s)

    def test_late_clean_exit_is_a_cleanup_overrun_hold_not_success(self):
        clock, offset, real_capture = time.monotonic, [0.0], cl._capture
        def capture_then_jump(proc, deadline, limit, cancelled):
            out = real_capture(proc, deadline, limit, cancelled)
            if proc.args[-1] not in ("--version", "--help"):
                offset[0] = 100.0     # the main run exited cleanly, but far past wall + allowance
            return out
        with patch.object(cl.time, "monotonic", lambda: clock() + offset[0]), \
                patch.object(cl, "_capture", capture_then_jump):
            s = self.run_scenario("success", wall=5)
        self.assertEqual((s["state"], s["reason"], s["provider_reason"]), ("hold", "provider_hold", "cleanup_overrun"))
        self.assertTrue(s["evidence"]["cleanup_overrun"])
        self.assertControllerAccepts(s)
        forged = {k: v for k, v in {**s, "state": "awaiting_review", "answer": 42}.items()
                  if k in v3.Success.__annotations__}
        self.assertEqual(v3.validate(resign(forged), self.expected, self.registry)["reason"], "invalid_receipt")


class ReplayAndRecovery(Base):
    def test_replay_never_spawns_twice(self):
        first = self.run_scenario("success")
        again = self.run_scenario("success")
        self.assertEqual(again, v3.hold(self.expected, "already_reserved"))
        self.assertEqual(self.spawns().count("run"), 1)
        verify_local(self.root, first)   # the original receipt is untouched

    def test_interrupted_reservations_are_never_reused(self):
        for content in (None, '{"state": "running", "pid": 1}\n'):
            with self.subTest(content=content):
                self.tearDown(); self.setUp()
                d = self.root / self.attempt
                d.mkdir(mode=0o700)
                if content:
                    (d / "status.json").write_text(content)
                self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")
                self.assertEqual(self.spawns(), [])
                self.assertEqual((d / "status.json").read_text() if content else None, content)

    def test_cancel_before_launch(self):
        s = self.run_scenario("success", cancelled=lambda: True)
        self.assertEqual((s["reason"], s["provider_reason"]), ("cancelled", None))
        self.assertEqual(self.spawns(), [])
        self.assertControllerAccepts(s)              # post-reservation evidence kept

    def test_cancel_between_version_and_help(self):
        s = self.run_scenario("success", cancelled=lambda: "--version" in self.spawns())
        self.assertEqual(s["reason"], "cancelled")
        self.assertEqual(self.spawns(), ["--version"])

    def test_cancel_during_run(self):
        calls = []
        def cancelled():
            calls.append(1)
            return "run" in self.spawns() and len(calls) > 20
        s = self.run_scenario("hang", wall=10, cancelled=cancelled)
        self.assertEqual(s["reason"], "cancelled")
        self.assertTrue(s["execution"]["direct_child_reaped"])

    def test_adapter_crash_leaves_running_reservation(self):
        def boom():
            if "run" in self.spawns():
                raise KeyboardInterrupt
            return False
        with self.assertRaises(KeyboardInterrupt):
            self.run_scenario("hang", wall=10, cancelled=boom)
        self.assertEqual(self.status()["state"], "running")
        self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")


class StorageFaults(Base):
    def test_shared_state_root_is_refused_before_reserving(self):
        os.chmod(self.root, 0o755)
        s = self.run_scenario("success")
        self.assertEqual(s, v3.hold(self.expected, "storage_failure"))
        self.assertEqual(self.spawns(), [])
        self.assertFalse((self.root / self.attempt).exists())

    def test_fault_on_reservation_write(self):
        with patch.object(cl, "_write_json", side_effect=OSError("synthetic storage fault")):
            s = self.run_scenario("success")
        self.assertEqual(s, v3.hold(self.expected, "storage_failure"))
        self.assertTrue((self.root / self.attempt).is_dir())          # reservation not weakened
        self.assertEqual(self.spawns(), [])
        self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")

    def test_fault_while_running_stops_the_child(self):
        real = cl._write_json
        def flaky(path, data):
            if data["state"] == "running":
                raise OSError("synthetic storage fault")
            return real(path, data)
        with patch.object(cl, "_write_json", flaky):
            s = self.run_scenario("hang", wall=5)
        self.assertEqual(s["reason"], "launch_or_io_failure")
        self.assertTrue(s["execution"]["direct_child_reaped"])
        self.assertControllerAccepts(s)

    def test_fault_publishing_the_wire_receipt(self):
        with patch.object(cl, "read_wire", side_effect=OSError("synthetic storage fault")):
            s = self.run_scenario("success")
        self.assertEqual(s, v3.hold(self.expected, "storage_failure"))
        self.assertEqual(self.status()["state"], "awaiting_review")   # local evidence kept
        self.assertEqual(self.run_scenario("success")["reason"], "already_reserved")


class PathSafety(Base):
    def test_unsafe_attempts_never_reach_the_filesystem(self):
        def forbidden(*a, **k):
            raise AssertionError("filesystem touched")
        s = self.run_scenario("success")
        with patch.object(cl.os, "open", forbidden), patch.object(cl.Path, "lstat", forbidden):
            for attempt in ("../escape", "/etc", self.attempt + "/..", self.attempt.upper(), "", 5, None,
                            str(uuid.uuid1())):
                with self.subTest(attempt=attempt):
                    with self.assertRaises(RunnerError):
                        read_wire(self.root, attempt)
                    with self.assertRaises(RunnerError):
                        verify_local(self.root, {**s, "permit": {**s["permit"], "attempt": attempt}})
            for bad in (None, [], {**s, "receipt_sha256": None}, {**s, "permit": None}):
                with self.subTest(bad=str(bad)[:40]), self.assertRaises(RunnerError):
                    verify_local(self.root, bad)
            with self.assertRaises(AssertionError):      # control: a valid result does reach the filesystem
                verify_local(self.root, s)


class LiveDisabled(unittest.TestCase):
    def test_live_entry_is_disabled(self):
        self.assertFalse(cl.LIVE_ENABLED)
        with self.assertRaises(RunnerError):
            ClaudeLocalAdapter.authorized_mac(str(uuid.uuid4()), ARM)

    def test_module_never_resolves_a_real_cli(self):
        source = Path(cl.__file__).read_text()
        self.assertNotIn("shutil", source)
        self.assertNotIn("which(", source)


if __name__ == "__main__":
    unittest.main()
