"""ORCH-003 parser tests. Every fixture here is SYNTHETIC: hand-written to the
documented fields, not captured from a real Claude Code run."""
import json
import os
import unittest
from unittest.mock import patch

from worker_adapter.claude_contract import (FORBIDDEN_FLAGS, MAX_TOKENS, PROMPT, REQUIRED_HELP_FLAGS,
                                            SCHEMA, argv, check_help, contract_env, interpret, preflight)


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
        self.assertEqual(result, {"answer": 42, "estimated_cost_usd": 0.01, "unverified": [], "reported_usage":
                                  {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3}})
        self.assertNotIn("private text", json.dumps(result))

    def test_minimal_documented_fields_suffice(self):
        obj = {"is_error": False, "structured_output": {"answer": 42},
               "usage": {"input_tokens": 1, "output_tokens": 1}}
        reason, result = interpret(json.dumps(obj).encode(), b"", 0)
        self.assertEqual(reason, "")
        # Missing fields are surfaced as unverified, not taken as one turn / no tools.
        self.assertEqual(result["unverified"], ["type", "subtype", "num_turns", "permission_denials",
                                                "total_cost_usd"])
        self.assertNotIn("estimated_cost_usd", result)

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
        for turns in (2, 0, -1):
            with self.subTest(turns=turns):
                self.assertEqual(interpret(synthetic(num_turns=turns), b"", 0)[0], "unexpected_turn_count")
        for turns in ("1", None):
            with self.subTest(turns=turns):
                self.assertEqual(interpret(synthetic(num_turns=turns), b"", 0)[0], "malformed_num_turns")

    def test_usage(self):
        for usage in (None, {}, {"input_tokens": -1, "output_tokens": 1},
                      {"input_tokens": 1.5, "output_tokens": 1}, {"input_tokens": True, "output_tokens": 1}):
            with self.subTest(usage=usage):
                self.assertEqual(interpret(synthetic(usage=usage), b"", 0)[0], "invalid_or_missing_usage")

    def test_cost_estimate_bounds(self):
        for cost in (0, 0.0, 100):
            with self.subTest(cost=cost):
                self.assertEqual(interpret(synthetic(total_cost_usd=cost), b"", 0)[0], "")

    def test_director_r1_regressions(self):
        """ORCH-003-R1: each of these raised or was accepted before the fix."""
        cases = {"subtype": [], "total_cost_usd": 10**400, "permission_denials": False}
        want = {"subtype": "malformed_subtype", "total_cost_usd": "malformed_cost",
                "permission_denials": "malformed_permission_denials"}
        for key, value in cases.items():
            with self.subTest(key=key):
                self.assertEqual(interpret(synthetic(**{key: value}), b"", 0)[0], want[key])
        self.assertEqual(interpret(synthetic(usage={"input_tokens": 2**100, "output_tokens": 1}), b"", 0)[0],
                         "invalid_or_missing_usage")
        self.assertEqual(interpret(synthetic(), b"Warning: Claude AI usage limit reached", 0)[0],
                         "possible_provider_quota_warning")
        self.assertEqual(interpret(synthetic(), b"OAuth token expired; please log in", 0)[0],
                         "possible_auth_failure_warning")

    def test_present_but_malformed_optional_fields_hold(self):
        bad = {"subtype": (None, 0, {}, ["success"], True),
               "num_turns": (None, "1", 1.0, True, [1]),
               "permission_denials": (None, {}, "", 0, "[]"),
               "total_cost_usd": (None, -1, -0.5, "0.01", float("nan"), float("inf"), True, 101, 10**400, []),
               "type": (None, 0, ["result"], {})}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    reason, result = interpret(synthetic(**{key: value}), b"", 0)
                    self.assertNotEqual(reason, "")
                    self.assertIsNone(result)

    def test_usage_bounds_and_optional_keys(self):
        ok = interpret(synthetic(usage={"input_tokens": MAX_TOKENS, "output_tokens": 0}), b"", 0)
        self.assertEqual(ok[0], "")
        for usage in ({"input_tokens": MAX_TOKENS + 1, "output_tokens": 1},
                      {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": -1},
                      {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": "3"},
                      {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 2**70}):
            with self.subTest(usage=usage):
                self.assertEqual(interpret(synthetic(usage=usage), b"", 0)[0], "invalid_or_missing_usage")

    def test_never_raises_and_output_is_strict_json(self):
        values = (None, True, 0, -1, 2**100, 10**400, 1.5, "x", [], {}, [[[]]], {"a": {"b": []}})
        keys = ("type", "subtype", "is_error", "num_turns", "result", "session_id", "structured_output",
                "total_cost_usd", "usage", "permission_denials")
        for key in keys:
            for value in values:
                with self.subTest(key=key, value=value):
                    reason, result = interpret(synthetic(**{key: value}), b"\xff", 0)
                    self.assertIsInstance(reason, str)
                    json.dumps([reason, result], allow_nan=False)
        for code in (0, 1, 143, -9):
            for out in (b"", b"\x00", b'{"is_error":', synthetic(is_error=None)):
                with self.subTest(code=code, out=out[:20]):
                    json.dumps(interpret(out, b"\xff\xfe", code), allow_nan=False)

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

    def test_preflight_is_version_aware(self):
        help_text = " ".join(REQUIRED_HELP_FLAGS)
        mac = preflight("2.1.352 (Claude Code)", help_text)
        self.assertTrue(mac["ready_for_contract"])
        self.assertTrue(mac["help_checked_for_this_version"])
        self.assertFalse(mac["live_authorized"])
        linux = preflight("2.1.353 (Claude Code)", help_text)   # Bauhaus's extension-bundled build
        self.assertTrue(linux["ready_for_contract"])
        self.assertFalse(linux["help_checked_for_this_version"])
        old = preflight("2.1.258 (Claude Code)", help_text)
        self.assertEqual(old["problems"], ["version_below_minimum"])
        self.assertEqual(preflight("", help_text)["problems"], ["version_unparsed"])
        missing = preflight("2.1.353", help_text.replace("--restricted", ""))
        self.assertEqual(missing["missing_flags"], ["--restricted"])
        self.assertFalse(missing["ready_for_contract"])
        self.assertNotIn("/", json.dumps(mac))

    def test_help_check(self):
        help_text = " ".join(REQUIRED_HELP_FLAGS)
        self.assertEqual(check_help(help_text), [])
        self.assertEqual(check_help(help_text.replace("--safe-mode", "")), ["--safe-mode"])
        # "--tools" must not be satisfied by "--allowedTools" alone.
        self.assertIn("--tools", check_help(help_text.replace("--tools", "--allowedTools")))
        self.assertIn("--tools", check_help(help_text.replace("--tools", "--tools-extra")))


if __name__ == "__main__":
    unittest.main()
