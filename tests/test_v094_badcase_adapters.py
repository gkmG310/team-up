"""Offline regression tests for v0.9.4 adapter badcases (CodeBuddy 401, Codex --effort, OpenCode/Agy usage)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from teamupd.adapters.base import HostCliInfo, extract_usage_from_jsonl_events
from teamupd.adapters.codebuddy import CodeBuddyAdapter
from teamupd.adapters.codex import CodexAdapter


AUTH_DETAIL = "401 Authentication required (Please use /login)"


class CodeBuddyAuthPassthroughTests(unittest.TestCase):
    def _parse(self, payload: dict) -> tuple[bool, str, str, str]:
        adapter = CodeBuddyAdapter()
        return adapter.parse_output(json.dumps(payload).encode("utf-8"))

    def test_result_auth_error_preserves_recognizable_401_detail(self) -> None:
        variants = [
            {
                "type": "result",
                "is_error": True,
                "session_id": "cb-401-a",
                "errors": ["HTTP 401 Authentication required"],
                "errors_info": [
                    {"category": "auth", "status": 401, "message": "Authentication required (Please use /login)"},
                ],
            },
            {
                "type": "result",
                "is_error": True,
                "session_id": "cb-401-b",
                "errors_info": [{"category": "auth", "code": 401}],
            },
            {
                "type": "result",
                "is_error": True,
                "session_id": "cb-401-c",
                "errors": [{"message": "401 Authentication required"}],
            },
            {
                "type": "result",
                "is_error": True,
                "session_id": "cb-401-d",
                "errors": ["Please run /login to refresh credentials"],
            },
        ]
        for payload in variants:
            with self.subTest(session=payload["session_id"]):
                completed, sid, _model, summary = self._parse(payload)
                self.assertFalse(completed)
                self.assertEqual(sid, payload["session_id"])
                self.assertEqual(summary, AUTH_DETAIL)
                self.assertIn("401", summary)
                self.assertIn("Authentication required", summary)
                self.assertIn("/login", summary)

        # Bare 401 or bare category=auth without 401/login must NOT be rewritten into auth detail
        for bare in (
            {"type": "result", "is_error": True, "session_id": "cb-bare-1", "errors": ["upstream returned 401"]},
            {"type": "result", "is_error": True, "session_id": "cb-bare-2", "errors_info": {"category": "auth"}},
        ):
            completed, _sid, _model, summary = self._parse(bare)
            self.assertFalse(completed)
            self.assertEqual(summary, "")

    def test_result_auth_error_survives_cli_failure_detail(self) -> None:
        from teamupd.worker_stream import _cli_failure

        completed, _sid, _model, summary = self._parse({
            "type": "result",
            "is_error": True,
            "session_id": "cb-401-f",
            "errors_info": [{"category": "auth", "status": 401}],
        })
        self.assertFalse(completed)
        info = {
            "found": False,
            "message": "",
            "fallback_name": "",
            "semantic_text": "",
            "retry_after_ms": None,
        }
        reason, detail = _cli_failure(
            [], [], [], [], "headless_cli_failed", summary, info,
        )
        self.assertIn(reason, ("headless_cli_failed", "headless_auth_failed"))
        self.assertIn("401 Authentication required (Please use /login)", detail)
        self.assertNotIn("CLI 未返回有效的完成结果", detail)

    def test_non_auth_result_error_keeps_empty_summary(self) -> None:
        completed, sid, _model, summary = self._parse({
            "type": "result",
            "is_error": True,
            "session_id": "cb-err-plain",
            "result": "boom",
            "errors": ["syntax error in generated file"],
        })
        self.assertFalse(completed)
        self.assertEqual(sid, "cb-err-plain")
        self.assertEqual(summary, "")

        # Auth-looking error text without is_error=True must not be turned into auth summary.
        completed2, _sid2, _model2, summary2 = self._parse({
            "type": "result",
            "is_error": False,
            "subtype": "error_during_execution",
            "errors": ["401 Authentication required (/login)"],
        })
        self.assertFalse(completed2)
        self.assertEqual(summary2, "")


class CodexEffortArgvTests(unittest.TestCase):
    def test_codex_argv_uses_effort_flag_not_deprecated_config(self) -> None:
        adapter = CodexAdapter()
        cli_new = HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready", version="codex-cli 0.180.0-alpha.5.1")
        cli_old = HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready", version="codex-cli 0.150.0")
        ws = Path("/tmp/codex-ws")

        argv = adapter.build_argv(
            cli_new,
            workspace=ws,
            prompt="fix it",
            model="gpt-5.2",
            effort="high",
        )
        pairs = list(zip(argv, argv[1:]))
        self.assertIn(("--effort", "high"), pairs)
        self.assertIn(("-m", "gpt-5.2"), pairs)
        self.assertNotIn(("-c", "model_reasoning_effort=high"), pairs)
        self.assertNotIn("model_reasoning_effort=high", argv)
        self.assertIn(("-c", 'windows.sandbox="mxc"'), pairs)
        self.assertEqual(argv[-3:], ["-C", str(ws), "fix it"])

        # Codex CLI < 0.180.0 must keep legacy -c model_reasoning_effort for backward compatibility
        argv_old = adapter.build_argv(cli_old, workspace=ws, prompt="fix it", model="gpt-5.2", effort="high")
        pairs_old = list(zip(argv_old, argv_old[1:]))
        self.assertIn(("-c", "model_reasoning_effort=high"), pairs_old)
        self.assertNotIn("--effort", argv_old)

    def test_codex_resume_argv_uses_effort_flag_and_preserves_args(self) -> None:
        adapter = CodexAdapter()
        cli = HostCliInfo(role="codex", configured=True, exe="codex.exe", status="ready", version="codex-cli 0.180.0")
        ws = Path("/tmp/codex-ws")

        argv = adapter.build_argv(
            cli,
            workspace=ws,
            prompt="continue",
            model="gpt-5.2",
            effort="low",
            resume_session_id="sess-1",
        )
        pairs = list(zip(argv, argv[1:]))
        self.assertIn(("--effort", "low"), pairs)
        self.assertNotIn(("-c", "model_reasoning_effort=low"), pairs)
        self.assertIn(("exec", "resume"), pairs)
        self.assertIn(("--json", "--skip-git-repo-check"), pairs)
        self.assertEqual(argv[-2:], ["sess-1", "continue"])

        no_effort = adapter.build_argv(cli, workspace=ws, prompt="continue")
        self.assertNotIn("--effort", no_effort)
        self.assertNotIn("model_reasoning_effort=low", no_effort)


class OpenCodeUsageTests(unittest.TestCase):
    def _rec(self, tokens: dict):
        ev = {
            "type": "step_finish",
            "part": {"id": "prt-v094", "tokens": tokens},
        }
        return extract_usage_from_jsonl_events([ev], role="opencode")[0]

    def test_total_zero_or_missing_stays_fail_closed_unless_cache_zero(self) -> None:
        base = {
            "input": 200,
            "output": 50,
            "reasoning": 10,
            "cache": {"read": 300, "write": 20},
        }
        # When total is missing/0 and cache > 0, inclusive vs exclusive cannot be proven -> fail closed
        for label, total_field in (("missing", {}), ("zero", {"total": 0})):
            with self.subTest(case=label):
                rec = self._rec({**base, **total_field})
                self.assertIsNone(rec.input_tokens)
                self.assertEqual(rec.unknown_reason, "ambiguous_cache_accounting")
                self.assertEqual(rec.precision, "unknown")

        # When cache.read == 0 and cache.write == 0, inclusive == exclusive == raw_in (unambiguous)
        all_zero = self._rec({
            "total": 0,
            "input": 120,
            "output": 30,
            "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        })
        self.assertEqual(all_zero.input_tokens, 120)
        self.assertEqual(all_zero.cache_read_tokens, 0)
        self.assertEqual(all_zero.cache_write_tokens, 0)
        self.assertEqual(all_zero.output_tokens, 30)
        self.assertEqual(all_zero.unknown_reason, "")

    def test_total_include_or_exclude_cache_write_and_reasoning(self) -> None:
        tokens = {
            "input": 200,
            "output": 50,
            "reasoning": 10,
            "cache": {"read": 300, "write": 20},
        }
        totals = {
            "full": 580,
            "without_reasoning": 570,
            "without_cache_write": 560,
            "without_both": 550,
        }
        for label, total in totals.items():
            with self.subTest(case=label):
                rec = self._rec({**tokens, "total": total})
                self.assertEqual(rec.input_tokens, 520)
                self.assertEqual(rec.cache_read_tokens, 300)
                self.assertEqual(rec.cache_write_tokens, 20)
                self.assertEqual(rec.output_tokens, 50)
                self.assertIs(rec.input_includes_cache, False)
                self.assertEqual(rec.unknown_reason, "")
                self.assertEqual(rec.precision, "exact")

    def test_inclusive_total_still_supported_and_contradictions_stay_fail_closed(self) -> None:
        inclusive = self._rec({
            "input": 500,
            "output": 50,
            "reasoning": 10,
            "cache": {"read": 300, "write": 20},
            "total": 560,
        })
        self.assertEqual(inclusive.input_tokens, 500)
        self.assertEqual(inclusive.cache_read_tokens, 300)
        self.assertEqual(inclusive.cache_write_tokens, 20)
        self.assertIs(inclusive.input_includes_cache, True)
        self.assertEqual(inclusive.unknown_reason, "")

        contradictory = self._rec({
            "input": 200,
            "output": 50,
            "reasoning": 10,
            "cache": {"read": 300, "write": 20},
            "total": 999,
        })
        self.assertIsNone(contradictory.input_tokens)
        self.assertEqual(contradictory.unknown_reason, "ambiguous_cache_accounting")
        self.assertEqual(contradictory.precision, "unknown")

        impossible_inclusive = self._rec({
            "input": 100,
            "output": 20,
            "cache": {"read": 60, "write": 60},
            "total": 120,
        })
        self.assertEqual(impossible_inclusive.unknown_reason, "invalid_usage_bounds")

        for bad_total in (None, -1, "120", True):
            with self.subTest(total=bad_total):
                malformed = self._rec({
                    "input": 100,
                    "output": 20,
                    "cache": {"read": 40, "write": 0},
                    "total": bad_total,
                })
                self.assertIsNone(malformed.input_tokens)
                self.assertEqual(malformed.unknown_reason, "invalid_cached_token_field")


class AntigravityUsageTests(unittest.TestCase):
    def _rec(self, usage: dict):
        ev = {"event": "result", "result": {"usage": usage}}
        return extract_usage_from_jsonl_events([ev], role="antigravity")[0]

    def test_exclusive_total_with_cache_and_thinking_is_exact(self) -> None:
        rec = self._rec({
            "input_tokens": 200,
            "output_tokens": 100,
            "thinking_tokens": 50,
            "cache_read_tokens": 800,
            "total_tokens": 1150,
        })
        self.assertEqual(rec.input_tokens, 1000)
        self.assertEqual(rec.cache_read_tokens, 800)
        self.assertEqual(rec.output_tokens, 100)
        self.assertIs(rec.input_includes_cache, False)
        self.assertEqual(rec.unknown_reason, "")
        self.assertEqual(rec.precision, "exact")

        rec2 = self._rec({
            "input_tokens": 20,
            "output_tokens": 500,
            "thinking_tokens": 400,
            "cache_read_tokens": 15000,
            "total_tokens": 15920,
        })
        self.assertEqual(rec2.input_tokens, 15020)
        self.assertEqual(rec2.cache_read_tokens, 15000)
        self.assertIs(rec2.input_includes_cache, False)
        self.assertEqual(rec2.unknown_reason, "")
        self.assertEqual(rec2.precision, "exact")

    def test_inclusive_total_with_cache_exceeding_input_stays_fail_closed(self) -> None:
        cases = [
            {
                "input_tokens": 200,
                "output_tokens": 100,
                "thinking_tokens": 50,
                "cache_read_tokens": 800,
                "total_tokens": 350,
            },
            {
                "input_tokens": 200,
                "output_tokens": 100,
                "thinking_tokens": 50,
                "cache_read_tokens": 800,
                "total_tokens": 300,
            },
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_read_tokens": 800,
                "total_tokens": 120,
            },
        ]
        for usage in cases:
            with self.subTest(total=usage["total_tokens"]):
                rec = self._rec(usage)
                self.assertIsNone(rec.input_tokens)
                self.assertEqual(rec.unknown_reason, "invalid_usage_bounds")
                self.assertEqual(rec.precision, "unknown")

    def test_existing_antigravity_ambiguity_and_bounds_contracts_kept(self) -> None:
        corrupted = self._rec({
            "input_tokens": 100,
            "cache_read_tokens": 0,
            "output_tokens": 20,
            "total_tokens": 999,
        })
        self.assertEqual(corrupted.unknown_reason, "ambiguous_cache_accounting")
        self.assertEqual(corrupted.precision, "unknown")

        missing_total = self._rec({
            "input_tokens": 100,
            "cache_read_tokens": 40,
            "output_tokens": 20,
        })
        self.assertEqual(missing_total.unknown_reason, "ambiguous_cache_accounting")

        null_output = self._rec({
            "input_tokens": 100,
            "cache_read_tokens": 0,
            "output_tokens": None,
            "total_tokens": 999,
        })
        self.assertEqual(null_output.unknown_reason, "invalid_cached_token_field")

        inclusive = self._rec({
            "input_tokens": 100,
            "cache_read_tokens": 40,
            "output_tokens": 20,
            "total_tokens": 120,
        })
        self.assertEqual(inclusive.input_tokens, 100)
        self.assertEqual(inclusive.cache_read_tokens, 40)
        self.assertIs(inclusive.input_includes_cache, True)
        self.assertEqual(inclusive.unknown_reason, "")
        self.assertEqual(inclusive.precision, "exact")


if __name__ == "__main__":
    unittest.main()
