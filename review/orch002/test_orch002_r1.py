"""ORCH-002 re-review: adversarial repros against ORCH-001-R1 at 6b18dff. Standard library only.

    PYTHONPATH=. python3 -m unittest -v review/orch002/test_orch002_r1.py

If temporalio is not installed, minimal in-process stubs stand in for the SDK so the
host-side functions (arm, review_only, require_unused, exclusive) can be driven by fake
handles. No Temporal server, provider, network or real CLI. Children are local fixtures.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from uuid import uuid4


def _install_sdk_stubs():
    try:
        import temporalio  # noqa: F401
        return False
    except ImportError:
        pass
    ident = lambda *a, **k: (a[0] if a and callable(a[0]) and not k else (lambda f: f))
    wf = types.ModuleType("temporalio.workflow")
    wf.defn = wf.query = wf.signal = wf.run = ident
    wf.ActivityCancellationType = types.SimpleNamespace(WAIT_CANCELLATION_COMPLETED=1)
    act = types.ModuleType("temporalio.activity")
    act.defn = ident
    common = types.ModuleType("temporalio.common")
    common.RetryPolicy = lambda **k: k
    common.WorkflowIDReusePolicy = types.SimpleNamespace(REJECT_DUPLICATE="reject")
    exc = types.ModuleType("temporalio.exceptions")
    exc.ActivityError = type("ActivityError", (Exception,), {})
    client = types.ModuleType("temporalio.client")
    client.Client = object
    client.WorkflowExecutionStatus = types.SimpleNamespace(RUNNING="RUNNING")
    worker = types.ModuleType("temporalio.worker")

    class Worker:
        registrations = []

        def __init__(self, client, **kwargs):
            Worker.registrations.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False
    worker.Worker = Worker
    root = types.ModuleType("temporalio")
    for name, mod in dict(workflow=wf, activity=act, common=common, exceptions=exc,
                          client=client, worker=worker).items():
        setattr(root, name, mod)
        sys.modules["temporalio." + name] = mod
    sys.modules["temporalio"] = root
    return True


STUBBED = _install_sdk_stubs()

from temporal_spike.native_policy import (  # noqa: E402
    ACTIVITY, CONTROL, FAKE, LIVE, OPERATOR, QUEUE, REVIEWER, WALL, WORKFLOW,
    Gate, armed, permit, receipt_bytes, valid_result,
)
from worker_adapter.native_bridge import Bridge, verify_local  # noqa: E402
from worker_adapter.runner import RunnerError  # noqa: E402
if STUBBED:
    from worker_adapter import native_temporal as nt  # noqa: E402

ARM_A = "a" * 32


class Ev:
    def __init__(self, event_id=0, **attrs):
        self.event_id = event_id
        self.__dict__.update(attrs)

    def HasField(self, name):
        return name in self.__dict__


def signaled(i):
    return Ev(i, workflow_execution_signaled_event_attributes=object())


class FakeHandle:
    """Drives a real Gate the way the SDK would deliver signals and queries."""
    def __init__(self, scope, events=(), before_first_signal=None):
        self.gate = Gate(scope)
        self.events = list(events)
        self.sent = []
        self.before_first_signal = before_first_signal
        self.describe_value = types.SimpleNamespace(
            id=scope["attempt"], run_id=scope["run_id"], task_queue=CONTROL,
            workflow_type=WORKFLOW, status="RUNNING")

    async def fetch_history(self):
        return types.SimpleNamespace(events=list(self.events))

    async def query(self, _fn):
        return json.loads(json.dumps(self.gate.status()))

    async def signal(self, _fn, message):
        if self.before_first_signal:
            hook, self.before_first_signal = self.before_first_signal, None
            hook(self)
        self.deliver(message)
        self.sent.append(message)

    def deliver(self, message):
        self.events.append(signaled(len(self.events) + 1))
        self.gate.decide(json.loads(json.dumps(message)))

    async def describe(self):
        return self.describe_value


def private_tmp(test):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    os.chmod(root, 0o700)
    return root


def fixture_success(root, run_id):
    bridge = Bridge(root, run_id)
    with patch("worker_adapter.codex_pilot.check_cli", side_effect=AssertionError("live")):
        return bridge, bridge.execute(bridge.expected, lambda: False)


class GateHandshake(unittest.TestCase):
    def setUp(self):
        self.scope = permit(LIVE, str(uuid4()))

    def test_only_a_well_formed_arm_leaves_awaiting_arm(self):
        gate = Gate(self.scope)
        for bad in ("A" * 32, "a" * 31, "a" * 33, 7, None, "g" * 32):
            gate.decide(dict(self.scope, role=OPERATOR, decision="arm", arm_id=bad))
        gate.decide(dict(armed(self.scope, ARM_A), role=REVIEWER, decision="arm"))
        gate.decide(dict(armed(self.scope, ARM_A), role=OPERATOR, decision="arm", extra=1))
        gate.decide(dict(armed(self.scope, ARM_A), role=OPERATOR, decision="approve"))
        self.assertEqual(gate.state, "awaiting_arm")
        gate.decide(dict(armed(self.scope, ARM_A), role=OPERATOR, decision="arm"))
        gate.decide(dict(armed(self.scope, "b" * 32), role=OPERATOR, decision="arm"))
        self.assertEqual((gate.state, gate.expected["arm_id"]), ("awaiting_approval", ARM_A))
        gate.decide(dict(armed(self.scope, "b" * 32), role=OPERATOR, decision="approve"))
        gate.decide(dict(self.scope, role=OPERATOR, decision="approve"))
        self.assertEqual(gate.state, "awaiting_approval")

    def test_review_requires_receipt_digest(self):
        root = private_tmp(self)
        _bridge, result = fixture_success(root, str(uuid4()))
        gate = Gate(permit(FAKE, result["permit"]["run_id"]))
        gate.decide(dict(result["permit"], role=OPERATOR, decision="arm"))
        gate.decide(dict(result["permit"], role=OPERATOR, decision="approve"))
        gate.state = "running"
        gate.receive(result)
        self.assertEqual(gate.state, "awaiting_review")
        accept = dict(result["permit"], role=REVIEWER, decision="accept")
        for sha in (None, "0" * 64, result["receipt_sha256"].upper()):
            gate.decide(accept if sha is None else dict(accept, receipt_sha256=sha))
        self.assertEqual(gate.state, "awaiting_review")
        gate.decide(dict(accept, receipt_sha256=result["receipt_sha256"]))
        self.assertEqual(gate.state, "accepted")


@unittest.skipUnless(STUBBED, "host-side tests use SDK stubs; run without temporalio installed")
class HostArm(unittest.TestCase):
    def setUp(self):
        self.scope = permit(LIVE, str(uuid4()))

    def run_arm(self, handle):
        return asyncio.run(nt.arm(handle, self.scope))

    def test_queued_prearm_approval_blocks_arming(self):
        handle = FakeHandle(self.scope, events=[signaled(1)])
        with self.assertRaisesRegex(ValueError, "Prior signal"):
            self.run_arm(handle)
        self.assertEqual(handle.sent, [])

    def test_prior_dispatch_blocks_arming(self):
        handle = FakeHandle(self.scope, events=[Ev(5, activity_task_scheduled_event_attributes=object())])
        with self.assertRaisesRegex(ValueError, "Prior signal"):
            self.run_arm(handle)

    def test_approval_racing_the_history_check_cannot_match(self):
        # Attacker approves after the snapshot, guessing arm IDs; ours wins, theirs is ignored.
        guesses = [armed(self.scope, c * 32) for c in "0123456789abcdef"]
        def race(h):
            for g in guesses:
                h.deliver(dict(g, role=OPERATOR, decision="approve"))
            h.deliver(dict(self.scope, role=OPERATOR, decision="approve"))
        handle = FakeHandle(self.scope, before_first_signal=race)
        local = self.run_arm(handle)
        self.assertEqual(handle.gate.state, "awaiting_approval")
        self.assertIsNone(handle.gate.approval)
        self.assertEqual(handle.gate.expected, local)

    def test_foreign_arm_and_approve_in_race_window_fails_closed_and_never_spawns(self):
        foreign = armed(self.scope, "f" * 32)
        def race(h):
            h.deliver(dict(foreign, role=OPERATOR, decision="arm"))
            h.deliver(dict(foreign, role=OPERATOR, decision="approve"))
        handle = FakeHandle(self.scope, before_first_signal=race)
        with self.assertRaisesRegex(ValueError, "Arm race"):
            self.run_arm(handle)
        self.assertEqual(handle.gate.state, "approved")   # workflow would dispatch the foreign permit...
        # ...but serve raised before registering the activity worker, and even a live bridge
        # armed with our ID refuses the foreign request without touching the state root.
        root = private_tmp(self)
        bridge = Bridge(root, self.scope["run_id"])
        bridge.expected, bridge._arm_id, bridge._live_run = armed(self.scope, "1" * 32), "1" * 32, self.scope["run_id"]
        with patch("subprocess.Popen") as spawn:
            self.assertEqual(bridge.execute(foreign, lambda: False)["reason"], "permit_mismatch")
            spawn.assert_not_called()
        self.assertEqual(list(root.iterdir()), [])

    def test_arm_ids_are_fresh(self):
        ids = {self.run_arm(FakeHandle(self.scope))["arm_id"] for _ in range(50)}
        self.assertEqual(len(ids), 50)


class ReceiptBinding(unittest.TestCase):
    def setUp(self):
        self.root = private_tmp(self)
        self.bridge, self.result = fixture_success(self.root, str(uuid4()))
        self.scope = self.bridge.expected
        self.status = self.root / FAKE / "status.json"

    def test_success_is_bound_to_exact_local_bytes(self):
        raw = self.status.read_bytes()
        self.assertTrue(valid_result(self.result, self.scope))
        self.assertEqual(receipt_bytes(self.result), raw)
        self.assertEqual(self.result["receipt_sha256"], hashlib.sha256(raw).hexdigest())
        verify_local(self.root, self.scope, self.result)

    def test_history_side_tampering_is_rejected(self):
        r = self.result
        mutations = {
            "answer": dict(r, answer=41),
            "usage": dict(r, reported_usage=dict(r["reported_usage"], output_tokens=5)),
            "cached>input": dict(r, reported_usage=dict(r["reported_usage"], cached_input_tokens=10**6)),
            "returncode": dict(r, execution=dict(r["execution"], returncode=1)),
            "elapsed_int": dict(r, execution=dict(r["execution"], elapsed_seconds=1)),
            "elapsed_over_wall": dict(r, execution=dict(r["execution"], elapsed_seconds=WALL + 0.5)),
            "stream_hash": dict(r, execution=dict(r["execution"], streams=dict(
                r["execution"]["streams"], stdout=dict(r["execution"]["streams"]["stdout"], sha256="0" * 64)))),
            "digest": dict(r, receipt_sha256="0" * 64),
            "other_arm": dict(r, permit=armed(permit(FAKE, r["permit"]["run_id"]), "b" * 32)),
            "extra_key": dict(r, raw="x"),
        }
        for name, bad in mutations.items():
            with self.subTest(name):
                self.assertFalse(valid_result(bad, self.scope))
                gate = Gate(permit(FAKE, r["permit"]["run_id"]))
                gate.expected, gate.state = self.scope, "running"
                gate.receive(bad)
                self.assertEqual((gate.state, gate.reason), ("hold", "invalid_receipt"))

    def test_local_side_tampering_is_rejected(self):
        raw = self.status.read_bytes()
        def restore():
            if self.status.is_symlink() or not self.status.is_file():
                self.status.unlink()
            self.status.write_bytes(raw)
            os.chmod(self.status, 0o600)
        cases = {
            "extra_byte": lambda: self.status.write_bytes(raw + b" "),
            "group_readable": lambda: os.chmod(self.status, 0o640),
            "hardlink": lambda: os.link(self.status, self.root / "copy"),
            "symlink": lambda: (self.status.rename(self.root / "moved"), self.status.symlink_to(self.root / "moved")),
            "fifo": lambda: (self.status.unlink(), os.mkfifo(self.status, 0o600)),
            "dir_mode": lambda: os.chmod(self.root / FAKE, 0o755),
        }
        for name, tamper in cases.items():
            with self.subTest(name):
                tamper()
                try:
                    with self.assertRaises((RunnerError, OSError)):
                        verify_local(self.root, self.scope, self.result)
                finally:
                    os.chmod(self.root / FAKE, 0o700)
                    for extra in ("copy", "moved"):
                        if (self.root / extra).exists():
                            (self.root / extra).unlink()
                    restore()
        verify_local(self.root, self.scope, self.result)   # restored bytes verify again


class HoldBinding(unittest.TestCase):
    def test_hold_reasons_survive_and_are_permit_bound(self):
        scope = armed(permit(FAKE, str(uuid4())), ARM_A)
        def receive(value):
            gate = Gate(permit(FAKE, scope["run_id"]))
            gate.expected, gate.state = scope, "running"
            gate.receive(value)
            return gate.reason
        for reason in ("malformed_output", "unexpected_events", "unexpected_tool_or_item",
                       "invalid_usage", "provider_reported_error", "launch_or_io_failure",
                       "not_authorized", "adapter_failure", "receipt_publication_failed"):
            self.assertEqual(receive(dict(permit=scope, state="hold", reason=reason)), reason)
        self.assertEqual(receive(dict(permit=scope, state="hold", reason="rm -rf /")), "invalid_receipt")
        self.assertEqual(receive(dict(permit=armed(permit(FAKE, scope["run_id"]), "b" * 32),
                                      state="hold", reason="cancelled")), "invalid_receipt")
        self.assertEqual(receive({"state": "hold", "reason": "cancelled"}), "invalid_receipt")


@unittest.skipUnless(STUBBED, "host-side tests use SDK stubs; run without temporalio installed")
class ReviewOnlyRecovery(unittest.TestCase):
    def setUp(self):
        self.root = private_tmp(self)
        self.bridge, self.result = fixture_success(self.root, str(uuid4()))
        self.scope = self.bridge.expected
        nt.Worker.registrations.clear()

    def history(self, sched_id=7, n_sched=1, n_done=1, activity_id=None, queue=QUEUE, done_for=None):
        sched = [Ev(sched_id + i, activity_task_scheduled_event_attributes=types.SimpleNamespace(
            activity_id=activity_id or self.scope["attempt"],
            activity_type=types.SimpleNamespace(name=ACTIVITY),
            task_queue=types.SimpleNamespace(name=queue))) for i in range(n_sched)]
        done = [Ev(20 + i, activity_task_completed_event_attributes=types.SimpleNamespace(
            scheduled_event_id=sched_id if done_for is None else done_for, result=types.SimpleNamespace(payloads=["p"])))
            for i in range(n_done)]
        return sched + done

    def handle(self, events, workflow_result=None):
        h = FakeHandle(permit(FAKE, self.scope["run_id"]), events)
        g = h.gate
        g.expected, g.approval, g.state = self.scope, "approve", "awaiting_review"
        g.result = workflow_result or self.result
        return h

    def client(self, decoded=None):
        async def decode(_payloads):
            return [decoded or self.result]
        return types.SimpleNamespace(data_converter=types.SimpleNamespace(decode=decode))

    def recover(self, handle, client=None):
        async def go():
            async with nt.review_only(client or self.client(), handle, self.root, self.scope) as r:
                return r
        with patch("subprocess.Popen", side_effect=AssertionError("spawn")), \
             patch("worker_adapter.codex_pilot._run_once", side_effect=AssertionError("launch")):
            return asyncio.run(go())

    def test_happy_path_registers_control_workflow_worker_only(self):
        self.assertEqual(self.recover(self.handle(self.history())), self.result)
        self.assertEqual(len(nt.Worker.registrations), 1)
        reg = nt.Worker.registrations[0]
        self.assertEqual(reg["task_queue"], CONTROL)
        self.assertNotIn("activities", reg)

    def test_refusals_register_no_worker(self):
        tampered = dict(self.result, answer=41)
        other = dict(self.result, receipt_sha256="0" * 64)
        cases = {
            "two_scheduled": (self.history(n_sched=2), None, None),
            "no_completion": (self.history(n_done=0), None, None),
            "wrong_activity_id": (self.history(activity_id="other"), None, None),
            "wrong_queue": (self.history(queue=CONTROL), None, None),
            "completion_not_for_schedule": (self.history(done_for=8), None, None),
            "decoded_result_tampered": (self.history(), tampered, None),
        }
        for name, (events, decoded, wf) in cases.items():
            with self.subTest(name):
                nt.Worker.registrations.clear()
                with self.assertRaises((ValueError, RunnerError)):
                    self.recover(self.handle(events, wf), self.client(decoded))
                self.assertEqual(nt.Worker.registrations, [])
        nt.Worker.registrations.clear()
        with self.assertRaises((ValueError, RunnerError)):
            self.recover(self.handle(self.history(), workflow_result=other))

    def test_local_file_changed_after_completion_refuses(self):
        (self.root / FAKE / "status.json").write_bytes(b"{}\n")
        with self.assertRaises(RunnerError):
            self.recover(self.handle(self.history()))
        self.assertEqual(nt.Worker.registrations, [])

    def test_lock_excludes_a_concurrent_serve(self):
        with nt.exclusive(self.root):
            with self.assertRaises(BlockingIOError):
                self.recover(self.handle(self.history()))

    def test_wrong_run_description_refuses(self):
        h = self.handle(self.history())
        h.describe_value.run_id = str(uuid4())
        with self.assertRaises(ValueError):
            self.recover(h)


@unittest.skipUnless(STUBBED, "host-side tests use SDK stubs; run without temporalio installed")
class ServeFence(unittest.TestCase):
    def test_any_existing_marker_blocks_serve(self):
        for make in (lambda p: p.mkdir(), lambda p: p.symlink_to("/nonexistent"),
                     lambda p: p.write_text("")):
            root = private_tmp(self)
            make(root / LIVE)
            with self.assertRaises(ValueError):
                nt.require_unused(root)
        nt.require_unused(private_tmp(self))


if __name__ == "__main__":
    unittest.main()
