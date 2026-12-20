"""ORCH-002 adversarial repros against ORCH-001 at 72bf9af (run from commit 755bb44). Superseded by test_orch002_r1.py for 6b18dff.

Run from a checkout of the pinned head:
    PYTHONPATH=. python3 -m unittest -v review/orch002/test_orch002_adversarial.py
No provider, Temporal server or network. Children are local fixtures only.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from temporal_spike.native_policy import FAKE, LIVE, Gate, permit
from worker_adapter import codex_pilot
from worker_adapter.codex_pilot import ATTEMPT, _run_once
from worker_adapter.native_bridge import Bridge, _parse


def lines(*events):
    return b"\n".join(e if isinstance(e, bytes) else json.dumps(e).encode() for e in events)


START, END = {"type": "turn.started"}, {"type": "turn.completed",
                                         "usage": {"input_tokens": 1, "output_tokens": 1}}
MSG = {"type": "item.completed", "item": {"type": "agent_message", "text": '{"answer":42}'}}


class MalformedReceipts(unittest.TestCase):
    """_parse must never raise and never accept anything but the one fixed shape."""

    CASES = {
        "deep_nesting_line": b"[" * 200000 + b"]" * 200000,
        "deep_nesting_in_text": lines(START, {"type": "item.completed", "item": {
            "type": "agent_message", "text": "[" * 200000}}, END),
        "duplicate_event_key": b'{"type":"turn.started","type":"turn.started"}\n' + lines(MSG, END),
        "duplicate_answer_key": lines(START, {"type": "item.completed", "item": {
            "type": "agent_message", "text": '{"answer":41,"answer":42}'}}, END),
        "non_utf8": lines(START, MSG) + b"\n\xff\xfe\n" + lines(END),
        "non_dict_event": lines(START, [1, 2], MSG, END),
        "string_event": lines(START, "turn.completed", MSG, END),
        "huge_int_usage": lines(START, MSG, {"type": "turn.completed", "usage": {
            "input_tokens": 2**64, "output_tokens": 1}}),
        "4301_digit_int": lines(START, MSG) + b'\n{"type":"turn.completed","usage":{"input_tokens":'
                          + b"9" * 4301 + b',"output_tokens":1}}',
        "nan_usage": lines(START, MSG) + b'\n{"type":"turn.completed","usage":{"input_tokens":NaN,"output_tokens":1}}',
        "bool_usage": lines(START, MSG, {"type": "turn.completed", "usage": {
            "input_tokens": True, "output_tokens": 1}}),
        "float_answer": lines(START, {"type": "item.completed", "item": {
            "type": "agent_message", "text": '{"answer":42.0}'}}, END),
        "two_messages": lines(START, MSG, MSG, END),
        "tool_as_update": lines(START, {"type": "item.updated", "item": {"type": "command_execution"}}, MSG, END),
        "item_without_item": lines(START, {"type": "item.started"}, MSG, END),
        "second_thread_started": lines(START, {"type": "thread.started"}, MSG, END),
        "error_event": lines(START, {"type": "error", "message": "x"}, MSG, END),
        "turn_failed_last": lines(START, MSG, {"type": "turn.failed"}),
        "trailing_after_completed": lines(START, MSG, END, MSG),
        "empty": b"",
    }

    def test_never_raises_never_accepts(self):
        for name, stdout in self.CASES.items():
            with self.subTest(name):
                reason, result = _parse(stdout, b"", 0)
                self.assertIsNone(result, name)
                self.assertTrue(reason, name)

    def test_control_case_is_accepted(self):
        self.assertEqual(_parse(lines(START, MSG, END), b"", 0)[0], "")

    def test_quota_text_in_stderr_holds_even_with_valid_stdout(self):
        self.assertEqual(_parse(lines(START, MSG, END), b"Rate limit warning", 0)[0],
                         "possible_provider_quota")


class GateClassification(unittest.TestCase):
    """Finding: hold reasons the bridge/adapter emit but the Gate allowlist drops."""

    EMITTED = ["malformed_output", "unexpected_events", "unexpected_tool_or_item",
               "invalid_usage", "provider_reported_error", "launch_or_io_failure",
               "not_authorized", "adapter_failure"]

    def test_reasons_collapse_to_invalid_receipt(self):
        scope = permit(FAKE, str(uuid4()))
        collapsed = []
        for reason in self.EMITTED:
            gate = Gate(scope)
            gate.state = "running"
            gate.receive({"state": "hold", "reason": reason})
            self.assertEqual(gate.state, "hold")          # safe: still a hold
            if gate.reason == "invalid_receipt":
                collapsed.append(reason)
        print("\n  collapsed to invalid_receipt:", collapsed, file=sys.stderr)
        self.assertEqual(collapsed, self.EMITTED)        # documents current behaviour


@unittest.skipUnless(os.name == "posix", "POSIX")
class ReservationAndMarkers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        os.chmod(self.root, 0o700)
        self.run_id = str(uuid4())
        self.scope = permit(FAKE, self.run_id)

    def test_v1_marker_untouched_in_shared_root(self):
        v1 = self.root/ATTEMPT
        v1.mkdir(mode=0o700)
        (v1/"status.json").write_text('{"state":"awaiting_review","note":"v1"}')
        before = {p.name: p.read_bytes() for p in v1.iterdir()}, os.stat(v1).st_mtime_ns
        with patch.object(codex_pilot, "check_cli", side_effect=AssertionError("live")):
            Bridge(self.root, self.run_id).execute(self.scope, lambda: False)
        after = {p.name: p.read_bytes() for p in v1.iterdir()}, os.stat(v1).st_mtime_ns
        self.assertEqual(before, after)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), sorted([ATTEMPT, FAKE]))

    def test_racing_mkdir_is_classified_as_storage_failure(self):
        """The exists() pre-check and mkdir() are not atomic together; a loser of the
        race is held (safe) but reported as preflight_or_storage_failure."""
        real_mkdir = Path.mkdir
        def racing(self_, *a, **k):
            if self_.name == FAKE:
                real_mkdir(self_, *a, **k)    # the other delivery wins between check and mkdir
            return real_mkdir(self_, *a, **k)
        with patch.object(Path, "mkdir", racing), patch("subprocess.Popen") as spawn:
            out = Bridge(self.root, self.run_id).execute(self.scope, lambda: False)
            spawn.assert_not_called()
        self.assertEqual(out, {"state": "hold", "reason": "preflight_or_storage_failure"})

    def test_failed_cli_preflight_consumes_the_one_shot_reservation(self):
        fake = self.root/"fake-cli"
        fake.write_text("#!/bin/sh\necho incomplete-help\n")
        fake.chmod(0o700)
        state = self.root/"state"
        state.mkdir(mode=0o700)
        report = _run_once(state, LIVE, [str(fake), "never-run"], {"PATH": os.defpath}, 10,
                           {"simulated": True}, cancelled=lambda: False, verify_cli=True)
        self.assertEqual((report["state"], report["reason"], report["returncode"]),
                         ("hold", "launch_or_io_failure", None))
        self.assertTrue((state/LIVE).is_dir())          # marker now permanent

    def test_cancel_reaps_sleeping_direct_child(self):
        flag = {"stop": False}
        t0 = time.monotonic()
        import threading
        threading.Timer(0.5, lambda: flag.__setitem__("stop", True)).start()
        out = Bridge(self.root, self.run_id, "hang").execute(self.scope, lambda: flag["stop"])
        receipt = json.loads((self.root/FAKE/"status.json").read_text())
        self.assertEqual(out, {"state": "hold", "reason": "cancelled"})
        self.assertTrue(receipt["direct_child_reaped"])
        self.assertLess(time.monotonic()-t0, 5)

    def test_setsid_grandchild_escapes_group_kill(self):
        """Not a defect (no tree containment is claimed); measures the documented gap."""
        pidfile = self.root/"grandchild.pid"
        script = self.root/"spawner.py"
        script.write_text(
            "import os,subprocess,sys,time\n"
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],start_new_session=True)\n"
            f"open({str(pidfile)!r},'w').write(str(p.pid))\n"
            "time.sleep(30)\n")
        state = self.root/"state"
        state.mkdir(mode=0o700)
        report = _run_once(state, FAKE, [sys.executable, "-I", str(script)], {"PATH": os.defpath},
                           1, {"simulated": True}, cancelled=lambda: False)
        gpid = int(pidfile.read_text())
        try:
            os.kill(gpid, 0)
            survived = True
        except ProcessLookupError:
            survived = False
        finally:
            try: os.kill(gpid, 9)
            except ProcessLookupError: pass
        self.assertEqual(report["reason"], "wall_timeout")
        self.assertTrue(report["direct_child_reaped"])
        self.assertFalse(report["process_tree_proven_stopped"])
        self.assertTrue(survived)


if __name__ == "__main__":
    unittest.main()
