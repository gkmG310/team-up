from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import env_sync, worker_stream, workers
from teamupd.env_sync import (
    PARENT_AGENT_SESSION_ENV_VARS,
    sanitize_process_env_inplace,
    strip_parent_agent_session_env,
    windows_no_window_kwargs,
)
from teamupd.store import TeamUpStore
from teamupd.store_telemetry import StoreTelemetryMixin


class ParentAgentEnvironmentTests(unittest.TestCase):
    def test_parent_session_allowlist_excludes_behavior_and_credentials(self) -> None:
        self.assertEqual(PARENT_AGENT_SESSION_ENV_VARS, frozenset({
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_MESSAGING_SOCKET",
            "CLAUDE_CODE_SSE_PORT",
            "CODEX_THREAD_ID",
            "CODEX_SANDBOX_NETWORK_DISABLED",
            "CODEX_MANAGED_BY_NPM",
            "OPENCODE_SESSION_ID",
            "KIMI_SESSION_ID",
            "DSH_SESSION_ID",
            "ZCODE_SESSION_ID",
            "ANTIGRAVITY_CONVERSATION_ID",
        }))
        self.assertNotIn("CLAUDE_CODE_MAX_OUTPUT_TOKENS", PARENT_AGENT_SESSION_ENV_VARS)
        self.assertNotIn("ANTHROPIC_API_KEY", PARENT_AGENT_SESSION_ENV_VARS)

    def test_strip_is_case_insensitive_on_windows_and_preserves_explicit_keys(self) -> None:
        source = {
            "claude_code_session_id": "parent-session",
            "CoDeX_ThReAd_Id": "parent-thread",
            "PATH": r"C:\tools",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8192",
            "ANTHROPIC_API_KEY": "configured-key",
            "TEAMUP_CLI_TOKEN": "daemon-token",
        }
        with patch.object(env_sync.os, "name", "nt"):
            cleaned = strip_parent_agent_session_env(
                source,
                preserve=("codex_thread_id",),
                extra_strip=("teamup_cli_token",),
            )
        self.assertEqual(cleaned, {
            "CoDeX_ThReAd_Id": "parent-thread",
            "PATH": r"C:\tools",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8192",
            "ANTHROPIC_API_KEY": "configured-key",
        })
        self.assertIn("claude_code_session_id", source)
        self.assertIn("TEAMUP_CLI_TOKEN", source)

    def test_strip_is_case_sensitive_on_posix(self) -> None:
        with patch.object(env_sync.os, "name", "posix"):
            cleaned = strip_parent_agent_session_env({
                "CLAUDE_CODE_SESSION_ID": "upper",
                "claude_code_session_id": "lower",
            })
        self.assertEqual(cleaned, {"claude_code_session_id": "lower"})

    def test_sanitize_inplace_returns_only_removed_key_names(self) -> None:
        env = {
            "KIMI_SESSION_ID": "secret-parent-id",
            "dsh_session_id": "other-parent-id",
            "CODEX_THREAD_ID": "preserved-id",
            "OPENAI_API_KEY": "configured-key",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "4096",
        }
        with patch.object(env_sync.os, "name", "nt"):
            removed = sanitize_process_env_inplace(env, preserve=("codex_thread_id",))
        self.assertEqual(removed, ["KIMI_SESSION_ID", "dsh_session_id"])
        self.assertEqual(env, {
            "CODEX_THREAD_ID": "preserved-id",
            "OPENAI_API_KEY": "configured-key",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "4096",
        })
        self.assertNotIn("secret-parent-id", removed)
        self.assertNotIn("other-parent-id", removed)

    def test_windows_no_window_kwargs(self) -> None:
        with patch.object(env_sync.os, "name", "nt"):
            self.assertEqual(windows_no_window_kwargs(), {
                "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            })
        with patch.object(env_sync.os, "name", "posix"):
            self.assertEqual(windows_no_window_kwargs(), {})

    def test_login_shell_and_worker_child_env_remove_parent_session(self) -> None:
        runner = Mock(return_value=SimpleCompletedProcess())
        env = {
            "CLAUDE_CODE_SESSION_ID": "parent",
            "TEAMUP_CLI_TOKEN": "token",
            "NODE_OPTIONS": "--inspect",
            "ANTHROPIC_API_KEY": "configured-key",
        }
        env_sync._run_login_shell(runner, "/bin/sh", env, 1.0)
        self.assertEqual(runner.call_args.kwargs["env"], {"ANTHROPIC_API_KEY": "configured-key"})

        registry = Mock()
        registry.get.return_value = None
        with patch.object(workers, "build_base_child_env", return_value=env), patch.object(
            workers, "get_registry", return_value=registry,
        ):
            child = workers._child_env("unknown-role")
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", child)
        self.assertNotIn("TEAMUP_CLI_TOKEN", child)
        self.assertEqual(child["NODE_OPTIONS"], "--inspect")
        self.assertEqual(child["ANTHROPIC_API_KEY"], "configured-key")


class SimpleCompletedProcess:
    returncode = 0
    stdout = "__TEAMUP_PATH_BEGIN__/bin__TEAMUP_PATH_END__"


class WorkerStreamSplitTests(unittest.TestCase):
    def test_workers_reexports_every_moved_stream_symbol(self) -> None:
        names = (
            "_QUOTA_ERROR", "_AUTH_ERROR", "_PLAIN_OTHER_HTTP_ERROR", "_RESET_HINT",
            "_TOOL_EVENT_TYPES", "_EXPLICIT_TOOL_PHASES", "_QUOTA_EARLY_STOP_MIN_RETRY_MS",
            "_DIAGNOSTIC_TAIL_LIMIT", "_REDACT_INPUT_LIMIT", "_STREAM_TAIL_WINDOW_CHARS",
            "_MULTILINE_JSON_MAX_CHARS", "_MULTILINE_JSON_MAX_LINES", "_UNPARSEABLE_JSON_MARKER",
            "_TRUNCATION_MARKER", "_SENSITIVE_JSON_KEY_SUFFIX_RE", "_JSON_STRING_TOKEN_RE",
            "_JSON_OUT_SPECIAL_RE", "_JSON_IN_SPECIAL_RE", "_HTTP_STATUS_TEXT_RE",
            "_head_tail_truncate", "_redact_text_with_pem_state", "_redact_json_value",
            "_cap_json_strings", "_fit_json_diagnostic_line", "_scan_json_struct",
            "_advance_pem_state_light", "_advance_pem_state_from_obj",
            "_advance_pem_state_from_raw_json_line", "_signal_from_provider_info",
            "_OversizedJsonTracker", "_iter_stream_frames", "_redacted_stream_tail",
            "_coerce_http_status", "_coerce_retry_ms", "_provider_error_message",
            "_extract_provider_error_info", "_extract_retry_quota_signal",
            "_is_complete_json_dict_line", "_diagnostic_lines_from_tail", "_is_non_error_log_line",
            "_split_stream_frames", "_split_stream_lines", "_provider_error_strength",
            "_pick_authoritative_error_info", "_classify_provider_streams",
            "is_quota_signal_in_tails", "_cli_failure",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertIs(getattr(workers, name), getattr(worker_stream, name))

    def test_stream_parsing_redaction_and_failure_classification(self) -> None:
        event = {"type": "error", "error": {"status": 429, "message": "rate limit exceeded"}}
        frames = list(workers._iter_stream_frames(json.dumps(event) + "\n"))
        self.assertEqual(frames[0][0], "json")
        self.assertEqual(frames[0][1], event)
        events, plain = workers._split_stream_lines(json.dumps(event) + "\n", complete=True)
        self.assertEqual(plain, [])
        self.assertEqual(
            workers._classify_provider_streams(events, [], [], []),
            "headless_quota_exceeded",
        )
        redacted = workers._redacted_stream_tail(b'{"message":"api_key=super-secret"}\n')
        self.assertNotIn("super-secret", redacted)
        self.assertIn("SECRET_REDACTED", redacted)


class StoreTelemetrySplitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "store.sqlite3"
        self.store = TeamUpStore(self.db_path)

    def test_store_inherits_telemetry_mixin(self) -> None:
        self.assertIsInstance(self.store, StoreTelemetryMixin)
        self.assertIs(TeamUpStore.role_recent_reliability, StoreTelemetryMixin.role_recent_reliability)
        self.assertIs(TeamUpStore.record_usage_call, StoreTelemetryMixin.record_usage_call)

    def test_usage_cache_and_cost_aggregation_against_real_sqlite(self) -> None:
        common = {
            "project_id": "proj-default",
            "task_ref": "TASK-77BA90F5",
            "dispatch_id": "dispatch-1",
            "role": "KimiCode",
            "model": "kimi-test",
        }
        self.store.record_usage_call(
            **common,
            input_tokens=100,
            cache_read_tokens=40,
            cache_write_tokens=10,
            output_tokens=20,
            input_includes_cache=False,
            cost_amount=0.125,
            cost_currency="usd",
            forward_bytes=123,
        )
        self.store.record_usage_call(
            **common,
            input_tokens=120,
            cache_read_tokens=50,
            cache_write_tokens=12,
            output_tokens=25,
            input_includes_cache=False,
            cost_amount=0.25,
            cost_currency="usd",
            forward_bytes=456,
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*), SUM(input_tokens), SUM(cache_read_tokens), "
                "SUM(cache_write_tokens), SUM(output_tokens), SUM(cost_amount), "
                "MAX(cost_currency), SUM(forward_bytes) FROM usage_records"
            ).fetchone()
        self.assertEqual(row, (1, 120, 50, 12, 25, 0.25, "USD", 456))

    def test_role_reliability_against_real_sqlite(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        rows = (
            ("d-pass", "codex", "passed", ""),
            ("d-fail", "codex", "failed", "headless_cli_failed"),
            ("d-excluded", "codex", "failed", "headless_runner_interrupted"),
            ("d-other", "antigravity", "failed", "headless_auth_failed"),
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            for dispatch_id, role, status, reason in rows:
                conn.execute(
                    "INSERT INTO dispatches(dispatch_id, run_id, card_id, attempt, kind, role, status, "
                    "reason_code, started_at, ended_at) VALUES (?, ?, ?, 1, 'worker', ?, ?, ?, ?, ?)",
                    (dispatch_id, "run-1", dispatch_id, role, status, reason, now, now),
                )
            conn.commit()
        reliability = self.store.role_recent_reliability(use_cache=False)
        self.assertEqual(reliability["codex"]["passed"], 1)
        self.assertEqual(reliability["codex"]["failed"], 1)
        self.assertEqual(reliability["codex"]["total"], 2)
        self.assertEqual(reliability["codex"]["rawRate"], 0.5)
        self.assertEqual(reliability["codex"]["score"], 0.6)
        self.assertEqual(reliability["antigravity"]["failed"], 1)
        self.assertEqual(reliability["antigravity"]["score"], 0.5)


if __name__ == "__main__":
    unittest.main()
