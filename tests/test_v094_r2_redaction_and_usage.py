from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.worker_stream import _redact_json_value, _redacted_stream_tail
from trisession.readable_diff import (
    _is_safe_token_metric_scalar,
    _is_safe_token_usage_value,
    redact,
    redact_document,
    redact_secrets_only,
)

REDACTORS = (redact, redact_document, redact_secrets_only)


class SafeTokenUsageValueTests(unittest.TestCase):
    def test_accepts_numeric_and_none_nested_usage_dicts(self) -> None:
        examples = (
            {
                "total": 0,
                "input": 100,
                "output": 20,
                "reasoning": 0,
                "cache": {"read": 5000, "write": 0},
            },
            {
                "prompt_tokens": 120,
                "completion_tokens": 45,
                "total_tokens": 165,
                "prompt_tokens_details": {"cached_tokens": 80},
                "completion_tokens_details": {"reasoning_tokens": 10},
            },
            {"total": 1.5, "input": None, "cache": {"read": 0.0, "write": None}},
            {},
        )
        for value in examples:
            with self.subTest(value=value):
                self.assertTrue(_is_safe_token_usage_value(value))

    def test_rejects_non_dicts_strings_lists_bools_and_nonfinite(self) -> None:
        deep: dict[str, object] = {"total": 1}
        for _ in range(10):
            deep = {"cache": deep}
        rejected: tuple[object, ...] = (
            "tokens",
            "123",
            [1, 2],
            [],
            True,
            False,
            123,
            1.5,
            None,
            {"note": "secret-value"},
            {"total": "100"},
            {"total": True},
            {"total": False},
            {"total": [1, 2]},
            {"total": {"read": [1]}},
            {"total": {"read": "5"}},
            {"total": float("nan")},
            {"total": float("inf")},
            {"total": float("-inf")},
            {"total": -1},
            {"access_token": 123},
            {"pin": 123456},
            {"otp": 999999},
            {"auth": 1},
            {"cookie": 1},
            {"session": 1},
            {"api_key": 1},
            {"password": 1},
            {"secret": 1},
            {"client_secret": 1},
            {"credential": 1},
            {"key": 1},
            {"row_key": 1},
            {"token_ttl": 60},
            {"token_usage": 1},
            {"access-token": 1},
            {"": 1},
            {"bad key": 1},
            {"bad.key": 1},
            {"1token": 1},
            {"a" * 65: 1},
            {"cache": deep},
        )
        for value in rejected:
            with self.subTest(value=value):
                self.assertFalse(_is_safe_token_usage_value(value))


class NumericConfigRedactionTests(unittest.TestCase):
    SAFE_NUMERIC_LINES = (
        "ACCESS_TOKEN_TTL=0",
        "ACCESS_TOKEN_TTL=60",
        "ACCESS_TOKEN_TTL_SEC=60",
        "ACCESS_TOKEN_TTL_MIN_SEC=60",
        "ACCESS_TOKEN_TTL_MAX_SEC=3600",
        "ACCESS_TOKEN_TIMEOUT=30",
        "ACCESS_TOKEN_TIMEOUT_SEC=30",
        "ACCESS_TOKEN_GRACE_SEC=5",
        "token-length:0",
        "token_length=0",
        "token-limit=100",
        "token_limit: 100",
        "token-max=20",
        "token-min=0",
        "token-count=3",
        "token-size=4096",
        "accessTokenTtl=60",
        "accessTokenTimeoutSec=15",
        '{"ACCESS_TOKEN_TTL_MIN_SEC": 60}',
        '{"ACCESS_TOKEN_TTL": 60}',
        '{"token-length": 0}',
        '{"token-limit": 100, "token_size": 0}',
    )

    def test_safe_numeric_config_lines_survive_all_redactors(self) -> None:
        for line in self.SAFE_NUMERIC_LINES:
            for fn in REDACTORS:
                with self.subTest(fn=fn.__name__, line=line):
                    out = fn(line)
                    self.assertEqual(out, line)
                    self.assertNotIn("[SECRET_REDACTED]", out)

    def test_non_numeric_values_and_bare_token_keys_stay_redacted(self) -> None:
        unsafe_lines = (
            ("ACCESS_TOKEN_TTL=sk-xxx", "sk-xxx"),
            ("ACCESS_TOKEN_TTL=sk-live-1234567890abcdef", "sk-live-1234567890abcdef"),
            ("ACCESS_TOKEN_TTL_SEC=-1", "-1"),
            ("ACCESS_TOKEN_TTL_MIN_SEC=1.5", "1.5"),
            ("ACCESS_TOKEN_TTL_MAX_SEC=60s", "60s"),
            ("ACCESS_TOKEN_TIMEOUT=0x10", "0x10"),
            ("ACCESS_TOKEN_TTL=null", "null"),
            ("ACCESS_TOKEN_TTL=60abc", "60abc"),
            ('ACCESS_TOKEN_TTL="60"', "60"),
            ("token-length=12x", "12x"),
            ("ACCESS_TOKEN_TTL: sk-xxx", "sk-xxx"),
            ('{"ACCESS_TOKEN_TTL": "sk-xxx"}', "sk-xxx"),
            ('{"ACCESS_TOKEN_TTL": "60"}', "60"),
            ('{"ACCESS_TOKEN_TTL": -1}', "-1"),
            ("ACCESS_TOKEN=123456", "123456"),
            ("ACCESS_TOKEN: 123456", "123456"),
            ('"ACCESS_TOKEN": 123456', "123456"),
            ('{"ACCESS_TOKEN": 123456}', "123456"),
            ("token=123456", "123456"),
            ("API_KEY_MIN=123456", "123456"),
            ("PASSWORD_LENGTH=123456", "123456"),
            ("SECRET_COUNT=123456", "123456"),
            ("CLIENT_SECRET_MAX=123456", "123456"),
            ("AUTH_TOKEN_TTL=123456", "123456"),
            ("api_key=123456", "123456"),
            ("password=123456", "123456"),
        )
        for line, secret in unsafe_lines:
            for fn in REDACTORS:
                with self.subTest(fn=fn.__name__, line=line):
                    out = fn(line)
                    self.assertNotIn(secret, out)
                    self.assertIn("[SECRET_REDACTED]", out)

    def test_safe_token_metric_scalar_helper(self) -> None:
        numeric_config_keys = (
            "ACCESS_TOKEN_TTL",
            "ACCESS_TOKEN_TTL_SEC",
            "ACCESS_TOKEN_TTL_MIN_SEC",
            "ACCESS_TOKEN_TTL_MAX_SEC",
            "ACCESS_TOKEN_TIMEOUT",
            "ACCESS_TOKEN_TIMEOUT_SEC",
            "ACCESS_TOKEN_GRACE_SEC",
            "token_length",
            "token-length",
            "token-limit",
            "token_max",
            "token-min",
            "token_retry_count",
            "token-size",
            "accessTokenTtl",
        )
        for key in numeric_config_keys:
            for value in ("0", "60", "3600", "123456789012345678901234567890"):
                with self.subTest(key=key, value=value):
                    self.assertTrue(_is_safe_token_metric_scalar(key, value))
            for value in (
                "-1",
                "+1",
                "1.5",
                "1e3",
                "0x10",
                "60s",
                "sk-xxx",
                "",
                " 60",
                "60 ",
                "null",
                "None",
                "true",
                '"60"',
            ):
                with self.subTest(key=key, value=value):
                    self.assertFalse(_is_safe_token_metric_scalar(key, value))

        for key in (
            "ACCESS_TOKEN",
            "token",
            "access_token",
            "api_key",
            "password",
            "secret",
            "ACCESS_TOKEN_KEY",
            "accessToken",
        ):
            with self.subTest(key=key):
                self.assertFalse(_is_safe_token_metric_scalar(key, "123456"))

        self.assertTrue(_is_safe_token_metric_scalar("input_tokens", "123"))
        self.assertTrue(_is_safe_token_metric_scalar("input_tokens", "null"))
        self.assertTrue(_is_safe_token_metric_scalar("inputTokens", "123"))
        self.assertFalse(_is_safe_token_metric_scalar("input_tokens", "-1"))
        self.assertFalse(_is_safe_token_metric_scalar("input_tokens", "1.5"))
        self.assertFalse(_is_safe_token_metric_scalar("input_tokens", "abc"))
        self.assertFalse(_is_safe_token_metric_scalar(None, "123"))
        self.assertFalse(_is_safe_token_metric_scalar("", "123"))


class WorkerStreamJsonRedactionTests(unittest.TestCase):
    OPENCODE_TOKENS = {
        "total": 0,
        "input": 100,
        "output": 20,
        "reasoning": 0,
        "cache": {"read": 5000, "write": 0},
    }

    def test_preserves_safe_llm_token_usage_dicts(self) -> None:
        event = {
            "type": "step_finish",
            "sessionID": "s1",
            "part": {
                "id": "prt_1",
                "type": "step-finish",
                "reason": "stop",
                "cost": 0,
                "tokens": self.OPENCODE_TOKENS,
            },
        }
        redacted = _redact_json_value(event)
        self.assertEqual(redacted, event)
        self.assertEqual(redacted["part"]["tokens"], self.OPENCODE_TOKENS)
        self.assertNotIn("[SECRET_REDACTED]", json.dumps(redacted))

        for key in ("tokens", "input_tokens", "totalTokens", "prompt_tokens_details"):
            with self.subTest(key=key):
                value = {
                    "total": 0,
                    "input": 10,
                    "nested": {"read": 5, "write": None},
                }
                self.assertEqual(_redact_json_value(value, key=key), value)

    def test_fails_closed_for_unsafe_llm_token_dicts(self) -> None:
        unsafe_values = (
            {"total": "100"},
            {"note": "synthetic-secret-value-12345"},
            {"total": True},
            {"total": False},
            {"total": [1, 2]},
            {"total": {"read": [1]}},
            {"access_token": "sk-live-1234567890abcdef"},
            {"total": 10, "api_key": 123},
            {"cache": {"read": 1, "client_secret": "secret-value"}},
            {"total": float("nan")},
            {"total": float("inf")},
            {"total": -5},
        )
        for key in ("tokens", "input_tokens", "totalTokens"):
            for value in unsafe_values:
                with self.subTest(key=key, value=value):
                    out = _redact_json_value(value, key=key)
                    self.assertEqual(out, "[SECRET_REDACTED]")

        event = {
            "type": "step_finish",
            "part": {
                "reason": "stop",
                "tokens": {
                    "total": 1,
                    "cache": {"read": 5, "note": "leak-me-123"},
                },
            },
        }
        redacted = _redact_json_value(event)
        self.assertEqual(redacted["part"]["tokens"], "[SECRET_REDACTED]")
        serialized = json.dumps(redacted)
        self.assertNotIn("leak-me-123", serialized)
        self.assertIn("[SECRET_REDACTED]", serialized)

        self.assertEqual(_redact_json_value({"total": 1}, key="access_token"), "[SECRET_REDACTED]")
        self.assertEqual(_redact_json_value({"total": 1}, key="apiKey"), "[SECRET_REDACTED]")

    def test_preserves_numeric_token_metrics_and_redacts_secrets(self) -> None:
        self.assertEqual(_redact_json_value(123, key="input_tokens"), 123)
        self.assertEqual(_redact_json_value("123", key="input_tokens"), "123")
        self.assertEqual(_redact_json_value(123, key="access_token"), "[SECRET_REDACTED]")
        self.assertEqual(
            _redact_json_value("sk-live-1234567890abcdef", key="tokens"),
            "[SECRET_REDACTED]",
        )

    def test_stream_tail_preserves_safe_and_redacts_unsafe_opencode_tokens(self) -> None:
        safe_line = json.dumps(
            {
                "type": "step_finish",
                "part": {"reason": "stop", "tokens": self.OPENCODE_TOKENS},
            },
            separators=(",", ":"),
        )
        tail = _redacted_stream_tail((safe_line + "\n").encode("utf-8"))
        self.assertNotIn("[SECRET_REDACTED]", tail)
        parsed = json.loads(tail.splitlines()[-1])
        self.assertEqual(parsed["part"]["tokens"], self.OPENCODE_TOKENS)

        unsafe_line = json.dumps(
            {
                "type": "step_finish",
                "part": {
                    "reason": "stop",
                    "tokens": {"total": 1, "note": "stream-secret-xyz"},
                },
            },
            separators=(",", ":"),
        )
        unsafe_tail = _redacted_stream_tail((unsafe_line + "\n").encode("utf-8"))
        self.assertNotIn("stream-secret-xyz", unsafe_tail)
        self.assertIn("[SECRET_REDACTED]", unsafe_tail)


if __name__ == "__main__":
    unittest.main()
