import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from worker_adapter.codex_pilot import ATTEMPT, argv, interpret, pilot_env, run_pilot
from worker_adapter.runner import RunnerError

def events(answer=42):
    return [{"type":"thread.started","thread_id":"synthetic"},
            {"type":"turn.started"},
            {"type":"item.completed","item":{"type":"agent_message",
              "text":json.dumps({"answer":answer})}},
            {"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}]

def encode(items):
    return b"\n".join(json.dumps(item).encode() for item in items)

class ParserTests(unittest.TestCase):
    def test_success(self):
        self.assertEqual(interpret(encode(events()),b"",0),
            ("",{"answer":42,"reported_usage":{"input_tokens":10,"output_tokens":5}}))
    def test_bad_answer(self):
        self.assertEqual(interpret(encode(events(43)),b"",0)[0],"incorrect_or_invalid_answer")
    def test_tools_are_held(self):
        es=events()
        es.insert(2,{"type":"item.started","item":{"type":"command_execution"}})
        self.assertEqual(interpret(encode(es),b"",0)[0],"unexpected_tool_or_item")
    def test_quota_and_malformed(self):
        self.assertEqual(interpret(b"",b"usage limit reached",1)[0],"possible_provider_quota")
        self.assertEqual(interpret(b"not json",b"",0)[0],"invalid_jsonl_or_result")
        self.assertEqual(interpret(encode(events()[:-1]),b"",0)[0],"missing_or_ambiguous_completion")
    def test_missing_usage(self):
        es=events(); es[-1].pop("usage")
        self.assertEqual(interpret(encode(es),b"",0)[0],"invalid_or_missing_usage")
    def test_no_bypass_or_ambient_api_key(self):
        args=argv("/fake/codex")
        self.assertIn("read-only",args)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox",args)
        with patch.dict(os.environ,{"OPENAI_API_KEY":"fixture","ANTHROPIC_API_KEY":"fixture"}):
            self.assertNotIn("OPENAI_API_KEY",pilot_env())
            self.assertNotIn("ANTHROPIC_API_KEY",pilot_env())

@unittest.skipUnless(os.name=="posix","POSIX launch only")
class FakeProcessTests(unittest.TestCase):
    def run_fixture(self, shell, seconds=2):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            cli=root/"fake-codex"
            cli.write_text("#!/bin/sh\n"+shell+"\n")
            cli.chmod(0o700)
            report=run_pilot(root,cli,{"PATH":os.defpath},seconds)
            self.assertEqual(json.loads((root/ATTEMPT/"status.json").read_text()),report)
            with self.assertRaises(RunnerError):
                run_pilot(root,cli,{"PATH":os.defpath},seconds)
            return report
    def test_success(self):
        r=self.run_fixture("cat <<'EOF'\n"+encode(events()).decode()+"\nEOF")
        self.assertEqual(r["state"],"awaiting_review")
        self.assertTrue(r["direct_child_reaped"])
    def test_timeout(self):
        r=self.run_fixture("sleep 10",.2)
        self.assertEqual(r["reason"],"wall_timeout")
        self.assertTrue(r["direct_child_reaped"])
    def test_quota(self):
        r=self.run_fixture("echo 'usage limit reached' >&2; exit 1")
        self.assertEqual(r["reason"],"possible_provider_quota")
        self.assertEqual(r["state"],"hold")
