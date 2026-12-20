"""ORCH-006-R2: offline checks of the restricted-SSH forced-command entry point.

DEMONSTRATED here: the entry point's own refusals and behaviour, in-process and
as a script with a scrubbed environment, using the frozen ORCH-004 R1 contract
and the local fixture. NOT demonstrated: OpenSSH itself (`restrict`,
`command=`, `from=`, `expiry-time=`), host-key pinning, listener confinement,
disconnect signals from a real sshd, or any real host. Those are the runbook's
actual-host checks.
"""
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
import uuid

from remote_security import ssh_entry
from remote_security.ssh_entry import ABSENT, BAD_INPUT, INTERNAL, OK, RESERVED, USAGE, main
from temporal_spike import task_contract as contract

REPO = Path(__file__).resolve().parents[1]


def permit(**changes):
    p = contract.permit(contract.task("multiply"), str(uuid.uuid4()), secrets.token_hex(16),
                        str(uuid.uuid4()))
    p.update(changes)
    return p


class EntryPoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"

    def run_entry(self, verb, stdin=b""):
        out = io.BytesIO()
        env = {} if verb is None else {"SSH_ORIGINAL_COMMAND": verb}
        code = main(env, io.BytesIO(stdin), out, root=self.root)
        return code, out.getvalue()

    def execute(self, p):
        return self.run_entry("execute", contract.canonical(p))

    def test_only_two_exact_verbs_exist(self):
        attempt = str(uuid.uuid4())
        for verb in (None, "", "execute ", " execute", "execute;id", "execute && id", "sh -c id",
                     "scp -t /", "inspect", f"inspect  {attempt}", f"inspect {attempt} x",
                     "inspect ../../etc/passwd", "inspect /etc/passwd", f"inspect {uuid.uuid1()}",
                     f"inspect {attempt.upper()}", "internal-sftp", "rsync --server ."):
            with self.subTest(verb=verb):
                self.assertEqual(self.run_entry(verb, b"anything"), (USAGE, b""))
        self.assertFalse(self.root.exists())          # nothing created, nothing read

    def test_execute_once_then_fence_then_inspect(self):
        p = permit()
        code, out = self.execute(p)
        self.assertEqual(code, OK)
        decoded = contract.decode_receipt(out)
        self.assertIs(contract.validate(decoded, p), decoded)         # the controller's own check
        self.assertEqual((decoded["state"], decoded["answer"]), ("awaiting_review", 42))
        code2, out2 = self.execute(p)                                  # redelivery of the same attempt
        self.assertEqual(code2, OK)
        self.assertEqual(json.loads(out2)["reason"], "already_reserved")
        self.assertEqual(self.run_entry(f"inspect {p['attempt']}"), (OK, out))   # first stands
        self.assertEqual(self.run_entry(f"inspect {uuid.uuid4()}"), (ABSENT, b""))

    def test_two_attempts_of_the_same_kind_are_independent(self):
        a, b = permit(), permit()
        outs = [self.execute(p) for p in (a, b)]
        self.assertEqual([c for c, _ in outs], [OK, OK])
        self.assertNotEqual(outs[0][1], outs[1][1])
        for p, (_c, out) in zip((a, b), outs):
            self.assertEqual(json.loads(out)["state"], "awaiting_review")
            self.assertEqual(self.run_entry(f"inspect {p['attempt']}"), (OK, out))

    def test_bad_permits_are_refused_before_any_reservation(self):
        good = permit()
        raw = contract.canonical(good)
        cases = {
            "pretty": json.dumps(good, indent=2).encode(),
            "duplicate": raw.replace(b'"wall_seconds":', b'"wall_seconds":60,"wall_seconds":', 1),
            "trailing": raw + b"\n",
            "two documents": raw + raw,
            "oversize": contract.canonical(dict(good, pad="x" * 5000)),
            "empty": b"",
            "non-ascii": raw.replace(b'"multiply"', '"multiplé"'.encode()),
            "nan": raw.replace(b'"wall_seconds":60', b'"wall_seconds":NaN'),
            "not an object": b"[]",
            "other worker": contract.canonical(dict(good, worker="claude-fixture-v3")),
            "not simulated": contract.canonical(dict(good, simulated=False)),
            "wrong spec": contract.canonical(dict(good, worker_spec_sha256="0" * 64)),
            "longer wall": contract.canonical(dict(good, wall_seconds=600)),
            "uuid1 attempt": contract.canonical(dict(good, attempt=str(uuid.uuid1()))),
            "path attempt": contract.canonical(dict(good, attempt="../../x")),
            "bad arm": contract.canonical(dict(good, arm_id="A" * 32)),
            "nil run": contract.canonical(dict(good, run_id=str(uuid.UUID(int=0)))),
            "extra key": contract.canonical(dict(good, command="id")),
            "missing key": contract.canonical({k: v for k, v in good.items() if k != "arm_id"}),
            "wrong input digest": contract.canonical(dict(good, task=dict(good["task"], input_sha256="0" * 64))),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(self.run_entry("execute", data), (BAD_INPUT, b""))
        self.assertFalse(self.root.exists())

    def test_inspect_distinguishes_reserved_without_receipt(self):
        p = permit()
        self.assertEqual(self.execute(p)[0], OK)
        (self.root / p["attempt"] / "receipt.json").unlink()    # as if the run crashed before writing it
        self.assertEqual(self.run_entry(f"inspect {p['attempt']}"), (RESERVED, b""))
        self.assertEqual(json.loads(self.execute(p)[1])["reason"], "already_reserved")   # still fenced

    def test_inspect_refuses_unsafe_state(self):
        p = permit()
        self.assertEqual(self.execute(p)[0], OK)
        receipt = self.root / p["attempt"] / "receipt.json"
        receipt.chmod(0o640)
        self.assertEqual(self.run_entry(f"inspect {p['attempt']}"), (INTERNAL, b""))
        receipt.chmod(0o600)
        target = receipt.with_name("moved.json")
        receipt.rename(target)
        receipt.symlink_to(target)
        self.assertEqual(self.run_entry(f"inspect {p['attempt']}"), (INTERNAL, b""))
        self.root.chmod(0o755)
        self.assertEqual(self.run_entry(f"inspect {p['attempt']}"), (INTERNAL, b""))
        self.root.chmod(0o700)

    def script(self, verb, stdin=b"", home=None):
        """Run as the forced command would: script path, -I, scrubbed environment."""
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home or self.tmp.name), "SSH_ORIGINAL_COMMAND": verb}
        return subprocess.run([sys.executable, "-I", str(REPO / "remote_security" / "ssh_entry.py")],
                              input=stdin, env=env, cwd="/", capture_output=True, timeout=60)

    def test_script_mode_with_scrubbed_environment(self):
        refused = self.script("sh -c id")
        self.assertEqual((refused.returncode, refused.stdout), (USAGE, b""))
        p = permit()
        done = self.script("execute", contract.canonical(p))
        self.assertEqual(done.returncode, OK, done.stderr)
        decoded = contract.decode_receipt(done.stdout)
        self.assertIs(contract.validate(decoded, p), decoded)
        state = Path(self.tmp.name) / ssh_entry.ROOT.name
        self.assertTrue((state / p["attempt"] / "receipt.json").is_file())
        self.assertEqual(oct(state.stat().st_mode & 0o777), "0o700")

    def test_entry_point_has_no_route_to_temporal_or_the_network(self):
        probe = ("import sys; sys.path.insert(0, %r); import remote_security.ssh_entry; "
                 "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
                 "('temporalio', 'socket', 'ssl', 'http', 'urllib', 'remote_security.gateway')); "
                 "print(bad)") % str(REPO)
        out = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "[]")
        source = (REPO / "remote_security" / "ssh_entry.py").read_text()
        for word in ("subprocess", "os.system", "eval(", "exec(", "shell=True"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
