import concurrent.futures
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from worker_adapter.runner import Request, RunnerError, run_synthetic
from worker_adapter.preflight import inspect_cli

@unittest.skipUnless(os.name=="posix","process group runner is POSIX-only")
class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()
    def run_task(self,scenario,attempt="a",**kw):
        return run_synthetic(self.root,Request(attempt,"task",scenario,**kw))
    def test_success_and_receipt(self):
        r=self.run_task("success")
        self.assertEqual(r["state"],"awaiting_review")
        self.assertTrue(r["direct_child_reaped"])
        self.assertFalse(r["process_tree_proven_stopped"])
        self.assertEqual(json.loads((self.root/"a/status.json").read_text()),r)
        self.assertEqual((self.root/"a/stdout.log").stat().st_mode&0o777,0o600)
    def test_duplicate_attempt_never_relaunches(self):
        self.run_task("success")
        with self.assertRaises(RunnerError):self.run_task("success")
    def test_concurrent_duplicate_attempt(self):
        barrier=threading.Barrier(2)
        def call():
            barrier.wait()
            try:return self.run_task("success")["state"]
            except RunnerError:return "refused"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:call(),range(2)))
        self.assertCountEqual(results,["awaiting_review","refused"])
    def test_interrupted_reservation_blocks_retry(self):
        (self.root/"a").mkdir()
        with self.assertRaises(RunnerError):self.run_task("success")
    def test_quota_holds(self):
        self.assertEqual(self.run_task("quota")["reason"],"synthetic_quota")
    def test_failure_holds(self):
        self.assertEqual(self.run_task("failure")["reason"],"nonzero_exit")
    def test_malformed_wrong_identity_over_budget(self):
        for case,reason in [("malformed","invalid_result"),("wrong_identity","invalid_result"),("over_budget","reported_cpu_outside_budget")]:
            with self.subTest(case=case):
                self.assertEqual(self.run_task(case,attempt=case)["reason"],reason)
    def test_timeout_reaps_direct_child(self):
        start=time.monotonic()
        r=self.run_task("hang",wall_seconds=.25)
        self.assertEqual(r["reason"],"wall_timeout")
        self.assertTrue(r["direct_child_reaped"])
        self.assertLess(time.monotonic()-start,3)
    def test_output_limit(self):
        r=self.run_task("output",output_bytes=1024)
        self.assertEqual(r["reason"],"output_limit")
        self.assertEqual(sum(x["bytes"] for x in r["logs"].values()),1024)
    def test_inherited_pipe_group_cleanup(self):
        r=self.run_task("descendant",wall_seconds=.4)
        self.assertEqual(r["reason"],"wall_timeout")
        # If descendant survived, its marker would be written after 2s.
        time.sleep(2.1)
        self.assertFalse((self.root/"a/escaped-marker").exists())
    def test_reject_path_traversal_and_arbitrary_scenario(self):
        for req in [Request("../escape","task"),Request("a","task","codex"),Request("a","task",wall_seconds=float("nan"))]:
            with self.assertRaises(RunnerError):run_synthetic(self.root,req)
    def test_private_state_directory(self):
        self.root.chmod(0o755)
        with self.assertRaises(RunnerError):self.run_task("success")

class PreflightTests(unittest.TestCase):
    def test_missing_cli(self):
        with patch("worker_adapter.preflight.shutil.which",return_value=None):
            r=inspect_cli("codex")
            self.assertFalse(r["found"]);self.assertFalse(r["ready_for_live"])
    def test_reject_relative_executable(self):
        with self.assertRaises(ValueError):inspect_cli("claude","./claude")
    def test_fake_cli_version_help_only(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"fake"
            p.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'codex 1.2.3'; elif [ \"$1\" = exec ] && [ \"$2\" = --help ]; then echo '--json --sandbox --output-last-message'; else exit 99; fi\n")
            p.chmod(0o700)
            r=inspect_cli("codex",str(p))
            self.assertEqual(r["version"],"1.2.3")
            self.assertTrue(all(r["required_flags"].values()))
            self.assertFalse(r["ready_for_live"])
