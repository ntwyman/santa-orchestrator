import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from temporal_spike.task_contract import ANSWERS, identity, permit, task, validate
from worker_adapter.task_fixture import Fixture


class ContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = str(uuid4())
        self.spec = task("count")
        self.fixture = Fixture(self.root, self.spec, self.run, "a"*32)
        self.scope = self.fixture.expected

    def test_closed_registry(self):
        for change in (dict(version=4), dict(version=3.0), dict(kind=[]), dict(kind="shell"),
                       dict(input_sha256="0"*64), dict(cwd="/"), dict(prompt="text")):
            with self.assertRaises(ValueError):
                identity(dict(self.spec, **change))
        for run, arm in (("bad", "a"*32), (self.run, "abc"), ("00000000-0000-0000-0000-000000000000", "a"*32)):
            with self.assertRaises(ValueError):
                permit(self.spec, run, arm)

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
            worker = Fixture(self.root, task(kind), self.run, "b"*32)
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
            replacement = Fixture(self.root, task(kind), str(uuid4()), "c"*32)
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
