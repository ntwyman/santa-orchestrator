"""ORCH-003 parser tests. Every fixture here is SYNTHETIC: hand-written to the
documented fields, not captured from a real Claude Code run."""
import json
import os
import unittest
from unittest.mock import patch

from worker_adapter.claude_contract import (FORBIDDEN_FLAGS, PROMPT, REQUIRED_HELP_FLAGS, SCHEMA,
                                            argv, check_help, contract_env, interpret)


def synthetic(**over):
    """SYNTHETIC result object shaped like the documented --output-format json."""
    obj = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
           "result": "", "session_id": "00000000-0000-0000-0000-000000000000",
           "structured_output": {"answer": 42}, "total_cost_usd": 0.01,
           "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3},
           "permission_denials": []}
    obj.update(over)
    return json.dumps(obj).encode()


class ParserTests(unittest.TestCase):
    def test_success_keeps_only_checked_fields(self):
        reason, result = interpret(synthetic(result="private text"), b"", 0)
        self.assertEqual(reason, "")
        self.assertEqual(result, {"answer": 42, "estimated_cost_usd": 0.01, "reported_usage":
                                  {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3}})
        self.assertNotIn("private text", json.dumps(result))

    def test_minimal_documented_fields_suffice(self):
        obj = {"is_error": False, "structured_output": {"answer": 42},
               "usage": {"input_tokens": 1, "output_tokens": 1}}
        self.assertEqual(interpret(json.dumps(obj).encode(), b"", 0)[0], "")

    def test_wrong_or_invalid_answers(self):
        for answer in ({"answer": 43}, {"answer": 42.0}, {"answer": True}, {"answer": "42"},
                       {"answer": 42, "extra": 1}, [42], 42):
            with self.subTest(answer=answer):
                self.assertEqual(interpret(synthetic(structured_output=answer), b"", 0)[0],
                                 "incorrect_or_invalid_answer")

    def test_answer_in_text_only_is_held(self):
        obj = json.loads(synthetic(result='{"answer": 42}'))
        del obj["structured_output"]
        self.assertEqual(interpret(json.dumps(obj).encode(), b"", 0)[0], "missing_structured_output")

    def test_is_error_checked_before_subtype(self):
        cases = {"Claude AI usage limit reached": "possible_provider_quota",
                 "Not logged in. Please run /login": "possible_auth_failure",
                 "Something else": "provider_reported_error"}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(interpret(synthetic(is_error=True, subtype="success", result=text), b"", 0)[0], want)

    def test_error_subtypes(self):
        self.assertEqual(interpret(synthetic(subtype="error_max_turns"), b"", 0)[0], "max_turns_reached")
        self.assertEqual(interpret(synthetic(subtype="error_max_budget_usd"), b"", 0)[0], "budget_estimate_reached")
        self.assertEqual(interpret(synthetic(subtype="error_during_execution"), b"", 0)[0], "subtype_not_success")

    def test_tool_attempts_and_turns_are_held(self):
        denied = [{"tool_name": "Bash", "tool_use_id": "synthetic", "tool_input": {}}]
        self.assertEqual(interpret(synthetic(permission_denials=denied), b"", 0)[0], "tool_use_attempted_and_denied")
        for turns in (2, 0, "1", None):
            with self.subTest(turns=turns):
                self.assertEqual(interpret(synthetic(num_turns=turns), b"", 0)[0], "unexpected_turn_count")

    def test_usage(self):
        for usage in (None, {}, {"input_tokens": -1, "output_tokens": 1},
                      {"input_tokens": 1.5, "output_tokens": 1}, {"input_tokens": True, "output_tokens": 1}):
            with self.subTest(usage=usage):
                self.assertEqual(interpret(synthetic(usage=usage), b"", 0)[0], "invalid_or_missing_usage")

    def test_cost_is_optional_and_never_trusted_when_odd(self):
        for cost in (None, -1, "0.01", float("nan")):
            with self.subTest(cost=cost):
                reason, result = interpret(synthetic(total_cost_usd=cost), b"", 0)
                self.assertEqual(reason, "")
                self.assertNotIn("estimated_cost_usd", result)

    def test_malformed_output(self):
        good = synthetic()
        for stdout, want in ((b"", "invalid_json"), (b"not json", "invalid_json"),
                             (b"[1]", "invalid_json"), (good + b"\n" + good, "invalid_json"),
                             (b"warning\n" + good, "invalid_json"),
                             (b'{"is_error":false,"is_error":true}', "invalid_json"),
                             (b"[" * 100000, "invalid_json"), (b"\xff\xfe", "invalid_json"),
                             (synthetic(type="assistant"), "unexpected_result_type"),
                             (synthetic(is_error="false"), "missing_is_error")):
            with self.subTest(stdout=stdout[:40]):
                self.assertEqual(interpret(stdout, b"", 0)[0], want)

    def test_exit_codes(self):
        self.assertEqual(interpret(synthetic(), b"", 143)[0], "terminated_sigterm")
        self.assertEqual(interpret(b"", b"error: unknown option '--max-turns'", 1)[0], "nonzero_exit")
        self.assertEqual(interpret(b"", b"API Error: 429 rate_limit_error", 1)[0], "possible_provider_quota")
        self.assertEqual(interpret(synthetic(is_error=True, result="Invalid API key"), b"", 1)[0],
                         "possible_auth_failure")
        # A clean-looking result object never overrides a nonzero exit.
        self.assertEqual(interpret(synthetic(), b"", 2)[0], "nonzero_exit")


class ContractTests(unittest.TestCase):
    def test_argv_is_fixed_and_narrow(self):
        args = argv("/fake/claude")
        self.assertEqual(args[0], "/fake/claude")
        self.assertEqual(args[-1], PROMPT)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        self.assertEqual(args[args.index("--max-turns") + 1], "1")
        self.assertEqual(json.loads(args[args.index("--json-schema") + 1]), json.loads(SCHEMA))
        for flag in FORBIDDEN_FLAGS + ("--bare", "--settings", "--system-prompt"):
            self.assertNotIn(flag, args)
        self.assertNotIn("bypassPermissions", args)

    def test_env_drops_keys_and_tokens(self):
        ambient = {"HOME": "/h", "PATH": "/bin", "ANTHROPIC_API_KEY": "fixture",
                   "CLAUDE_CODE_OAUTH_TOKEN": "fixture", "ANTHROPIC_BASE_URL": "http://x",
                   "OPENAI_API_KEY": "fixture", "CLAUDE_CONFIG_DIR": "/elsewhere"}
        env = contract_env(ambient)
        self.assertEqual(set(env), {"HOME", "PATH", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"})
        with patch.dict(os.environ, ambient, clear=True):
            self.assertNotIn("ANTHROPIC_API_KEY", contract_env())

    def test_help_check(self):
        help_text = " ".join(REQUIRED_HELP_FLAGS)
        self.assertEqual(check_help(help_text), [])
        self.assertEqual(check_help(help_text.replace("--safe-mode", "")), ["--safe-mode"])
        # "--tools" must not be satisfied by "--allowedTools" alone.
        self.assertIn("--tools", check_help(help_text.replace("--tools", "--allowedTools")))


if __name__ == "__main__":
    unittest.main()
