"""Telemetry breakpoint classification and host stability regression tests."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.telemetry import (
    _is_quota_dispatch,
    build_telemetry_summary,
    record_telemetry_event,
    render_telemetry_report,
)
from teamupd.workers import (
    _classify_provider_streams,
    _is_non_error_log_line,
    _iter_stream_frames,
    _redacted_stream_tail,
    _split_stream_lines,
    is_quota_signal_in_tails,
)


class TelemetryBreakpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "telemetry.sqlite3"
        now = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    card_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'implement',
                    role TEXT NOT NULL,
                    status TEXT NOT NULL,
                    exit_code INTEGER,
                    session_id TEXT NOT NULL DEFAULT '',
                    reason_code TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL DEFAULT '{}',
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                )
                """
            )
            self.now = now

    def _dispatch(
        self,
        dispatch_id: str,
        role: str,
        reason: str,
        *,
        exit_code: int | None = 1,
        stats: dict[str, object] | None = None,
    ) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO dispatches (
                    dispatch_id, run_id, card_id, role, status, exit_code,
                    reason_code, stats_json, started_at, ended_at
                ) VALUES (?, ?, ?, ?, 'failed', ?, ?, ?, ?, ?)
                """,
                (
                    dispatch_id,
                    f"run-{dispatch_id}",
                    f"card-{dispatch_id}",
                    role,
                    exit_code,
                    reason,
                    json.dumps(stats or {}),
                    self.now,
                    self.now,
                ),
            )
            conn.commit()

    def _event(self, name: str, *, outcome: str, role: str, reason: str) -> None:
        record_telemetry_event(self.db_path, {
            "category": "worker",
            "event_name": name,
            "outcome": outcome,
            "role": role,
            "meta": {"reasonCode": reason, "exitCode": 1},
        })

    def _summary(self) -> dict[str, object]:
        return build_telemetry_summary(self.db_path, window_hours=24)

    @staticmethod
    def _breakpoints(summary: dict[str, object]) -> dict[str, dict[str, str]]:
        return {item["code"]: item for item in summary["breakpoints"]}

    @staticmethod
    def _hosts(summary: dict[str, object]) -> dict[str, dict[str, object]]:
        return {item["role"]: item for item in summary["hostReliability"]}

    def test_legacy_429_signals_and_non_signal_fallback(self) -> None:
        signals = (
            "provider.go-limit",
            "goUsageLimitError",
            "usage limit reached",
            "insufficient_quota",
            "rate_limit_exceeded",
        )
        for index, signal in enumerate(signals):
            with self.subTest(signal=signal):
                stats = {"stdoutTail" if index % 2 == 0 else "stderrTail": f"prefix {signal} suffix"}
                self.assertTrue(_is_quota_dispatch("headless_cli_exit_1", stats))
                self.assertTrue(_is_quota_dispatch("headless_cli_failed", stats))
        self.assertTrue(_is_quota_dispatch("headless_quota_exceeded", {}))
        self.assertFalse(_is_quota_dispatch("headless_cli_exit_1", {"stdoutTail": "ordinary failure"}))
        self.assertFalse(_is_quota_dispatch("headless_launch_failed", {"stdoutTail": "insufficient_quota"}))

        self._dispatch(
            "legacy-quota",
            "opencode",
            "headless_cli_failed",
            stats={"stderrTail": "ERROR: goUsageLimitError", "elapsedSec": 2},
        )
        self._dispatch("real-crash", "opencode", "headless_cli_exit_1", stats={"elapsedSec": 2})
        breakpoints = self._breakpoints(self._summary())
        self.assertEqual(breakpoints["quota_rate_limited"]["severity"], "medium")
        self.assertIn("额度/限流受限 1 次（opencode 1）", breakpoints["quota_rate_limited"]["metric"])
        self.assertIn("status", breakpoints["quota_rate_limited"]["recommendation"])
        self.assertIn("-fast", breakpoints["quota_rate_limited"]["recommendation"])
        self.assertIn("异常退出 1 次", breakpoints["early_crash_or_nonzero_exit"]["metric"])

    def test_quota_does_not_pollute_early_crash_or_host_instability(self) -> None:
        self._dispatch("quota-1", "opencode", "headless_quota_exceeded")
        summary = self._summary()
        self.assertEqual(self._breakpoints(summary)["quota_rate_limited"]["severity"], "medium")
        self._dispatch("quota-2", "opencode", "headless_quota_exceeded")

        summary = self._summary()
        breakpoints = self._breakpoints(summary)
        host = self._hosts(summary)["opencode"]
        self.assertEqual(breakpoints["quota_rate_limited"]["severity"], "high")
        self.assertIn("额度/限流受限 2 次（opencode 2）", breakpoints["quota_rate_limited"]["metric"])
        self.assertNotIn("early_crash_or_nonzero_exit", breakpoints)
        self.assertNotIn("host_unstable_opencode", breakpoints)
        self.assertEqual(host["total"], 2)
        self.assertEqual(host["blockedCount"], 0)
        self.assertEqual(host["quotaCount"], 2)
        self.assertEqual(host["topReason"], "headless_quota_exceeded")
        self.assertEqual(host["topReasonZh"], "额度/限流受限")

    def test_auth_failure_is_separate_from_early_crash(self) -> None:
        self._dispatch("auth-1", "codex", "headless_auth_failed")
        summary = self._summary()
        breakpoints = self._breakpoints(summary)
        self.assertEqual(breakpoints["auth_or_credential_failed"]["severity"], "high")
        self.assertIn("认证/凭据失效 1 次（codex 1）", breakpoints["auth_or_credential_failed"]["metric"])
        self.assertIn("重新登录", breakpoints["auth_or_credential_failed"]["recommendation"])
        self.assertIn("API Key", breakpoints["auth_or_credential_failed"]["recommendation"])
        self.assertNotIn("early_crash_or_nonzero_exit", breakpoints)
        self.assertEqual(self._hosts(summary)["codex"]["topReasonZh"], "认证或凭据失效")

    def test_all_guard_and_budget_reasons_are_isolated(self) -> None:
        reasons = (
            "prompt_budget_exceeded",
            "readback_required_before_retry",
            "orphan_process_drain_unverified",
        )
        for index, reason in enumerate(reasons):
            self._dispatch(f"guard-{index}", "dsh", reason)
        summary = self._summary()
        breakpoints = self._breakpoints(summary)
        guard = breakpoints["guard_or_budget_blocked"]
        self.assertEqual(guard["severity"], "medium")
        self.assertIn("安全门禁/预算拦截 3 次", guard["metric"])
        for reason in reasons:
            self.assertIn(f"{reason} 1", guard["metric"])
        self.assertIn("精简规格", guard["recommendation"])
        self.assertIn("先回读确认", guard["recommendation"])
        self.assertIn("核实旧进程排空", guard["recommendation"])
        self.assertNotIn("early_crash_or_nonzero_exit", breakpoints)
        self.assertNotIn("host_unstable_dsh", breakpoints)
        self.assertEqual(self._hosts(summary)["dsh"]["blockedCount"], 0)

    def test_exec_timeout_stall_lead_split_chinese_reason_and_markdown(self) -> None:
        self._dispatch("timeout-1", "dsh", "headless_timed_out")
        self._dispatch("timeout-2", "dsh", "headless_timed_out")
        self._dispatch("stall-1", "dsh", "headless_zero_progress_stalled")
        record_telemetry_event(self.db_path, {
            "category": "lead",
            "event_name": "discuss",
            "outcome": "timeout",
            "meta": {"reasonCode": "lead_timeout"},
        })
        summary = self._summary()
        breakpoints = self._breakpoints(summary)
        timeout = breakpoints["timeout_or_stall"]
        self.assertIn("超时/静默 4 次（执行超时 2 · 静默假死 1 · 主控 1）", timeout["metric"])
        self.assertIn("拆分卡片", timeout["recommendation"])
        self.assertIn("timeoutSeconds", timeout["recommendation"])
        self.assertIn("主因：执行超时 (headless_timed_out)", breakpoints["host_unstable_dsh"]["metric"])

        host = self._hosts(summary)["dsh"]
        self.assertEqual(host["timeoutCount"], 3)
        self.assertEqual(host["execTimeoutCount"], 2)
        self.assertEqual(host["stallCount"], 1)
        self.assertEqual(host["quotaCount"], 0)
        self.assertEqual(host["topReasonZh"], "执行超时")

        markdown = render_telemetry_report(self.db_path, window_hours=24)
        for text in ("额度/限流", "执行超时", "静默假死", "中文主因", "主因：执行超时 (headless_timed_out)"):
            self.assertIn(text, markdown)

    def test_stall_dominant_recommendation_targets_host_and_watchdog(self) -> None:
        self._dispatch("stall-1", "opencode", "headless_stalled")
        self._dispatch("stall-2", "opencode", "headless_zero_progress_stalled")
        self._dispatch("timeout-1", "opencode", "verify_hook_timeout")
        summary = self._summary()
        breakpoints = self._breakpoints(summary)
        self.assertIn("执行超时 1 · 静默假死 2 · 主控 0", breakpoints["timeout_or_stall"]["metric"])
        self.assertIn("静默假死为主", breakpoints["timeout_or_stall"]["recommendation"])
        self.assertIn("宿主进程与看门狗", breakpoints["timeout_or_stall"]["recommendation"])
        self.assertNotIn("early_crash_or_nonzero_exit", breakpoints)

    def test_event_only_failures_share_the_same_classification(self) -> None:
        self._event("dispatch_failed", outcome="failed", role="zcode", reason="headless_quota_exceeded")
        self._event("dispatch_failed", outcome="failed", role="zcode", reason="headless_auth_failed")
        self._event("dispatch_failed", outcome="failed", role="zcode", reason="prompt_budget_exceeded")
        self._event("dispatch_failed", outcome="timeout", role="zcode", reason="headless_stalled")
        summary = self._summary()
        breakpoints = self._breakpoints(summary)
        for code in ("quota_rate_limited", "auth_or_credential_failed", "guard_or_budget_blocked", "timeout_or_stall"):
            self.assertIn(code, breakpoints)
        self.assertNotIn("early_crash_or_nonzero_exit", breakpoints)
        host = self._hosts(summary)["zcode"]
        self.assertEqual(host["quotaCount"], 1)
        self.assertEqual(host["execTimeoutCount"], 0)
        self.assertEqual(host["stallCount"], 1)
        self.assertEqual(host["blockedCount"], 1)

    def test_mixed_legacy_429_and_real_crashes_do_not_corrupt_top_reason_and_timeout_sum_matches(self) -> None:
        # 3 real headless_cli_exit_1 crashes + 1 trailing legacy 429 headless_cli_exit_1
        for i in range(3):
            self._dispatch(f"crash-{i}", "opencode", "headless_cli_exit_1", stats={"stderrTail": "boom", "elapsedSec": 2})
        self._dispatch(
            "legacy-q",
            "opencode",
            "headless_cli_exit_1",
            stats={"stdoutTail": '{"error":{"type":"provider.go-limit"}}', "elapsedSec": 2},
        )
        # Generic timeout event with reason="timeout" must still be counted in execTimeoutCount so sum == timeoutCount
        self._event("generic_to", outcome="timeout", role="opencode", reason="timeout")
        # Write scope mismatch must map to Chinese label (not raw English)
        self._dispatch("ws-1", "dsh", "headless_write_scope_mismatch")
        self._dispatch("ws-2", "dsh", "headless_write_scope_mismatch")

        summary = self._summary()
        hosts = self._hosts(summary)
        oc = hosts["opencode"]
        self.assertEqual(oc["topReason"], "headless_cli_exit_1")
        self.assertEqual(oc["topReasonZh"], "CLI 异常退出")
        self.assertEqual(oc["quotaCount"], 1)
        self.assertEqual(oc["timeoutCount"], oc["execTimeoutCount"] + oc["stallCount"])

        dsh = hosts["dsh"]
        self.assertEqual(dsh["topReasonZh"], "改动超出批准写域")
        bps = self._breakpoints(summary)
        self.assertIn("主因：改动超出批准写域 (headless_write_scope_mismatch)", bps["host_unstable_dsh"]["metric"])

    def test_codex_r1_p2_3_historical_http_429_and_tool_result_exclusion_and_p2_4_lead_timeout_majority(self) -> None:
        # P2-3a: Historical stderrTail "HTTP 429 Too Many Requests" counts as quota, NOT early crash or host_unstable
        self._dispatch("h429-1", "opencode", "headless_cli_exit_1", stats={"stderrTail": "HTTP 429 Too Many Requests", "elapsedSec": 2})
        self._dispatch("h429-2", "opencode", "headless_cli_exit_1", stats={"stderrTail": "HTTP 429 Too Many Requests", "elapsedSec": 2})
        # P2-3b: tool_result quoting rate_limit_exceeded must NOT be misclassified as quota
        tool_line = json.dumps({"type": "tool_result", "status": "failed", "result": "rate_limit_exceeded"})
        self._dispatch("tool-1", "zcode", "headless_cli_exit_1", stats={"stdoutTail": tool_line, "elapsedSec": 2})
        self._dispatch("tool-2", "zcode", "headless_cli_exit_1", stats={"stdoutTail": tool_line, "elapsedSec": 2})
        # P2-4: 4 lead_timeout vs 1 headless_stalled -> recommendation must target lead timeout!
        self._dispatch("st-1", "dsh", "headless_stalled")
        for _ in range(4):
            record_telemetry_event(self.db_path, {
                "category": "lead", "event_name": "discuss", "outcome": "timeout", "meta": {"reasonCode": "lead_timeout"},
            })

        summary = self._summary()
        hosts = self._hosts(summary)
        bps = self._breakpoints(summary)
        self.assertEqual(hosts["opencode"]["quotaCount"], 2)
        self.assertEqual(hosts["opencode"]["blockedCount"], 0)
        self.assertNotIn("host_unstable_opencode", bps)
        self.assertEqual(hosts["zcode"]["quotaCount"], 0)
        self.assertEqual(hosts["zcode"]["blockedCount"], 2)
        self.assertIn("主控超时为主", bps["timeout_or_stall"]["recommendation"])

    def test_codex_r2_sentence_period_stderr_tool_and_superscript_digit_resilience(self) -> None:
        # P1-2: Historical "Usage limit reached." in stdoutTail and stderrTail both count as quota
        self._dispatch("per-out", "opencode", "headless_cli_exit_1", stats={"stdoutTail": "Usage limit reached.", "elapsedSec": 2})
        self._dispatch("per-err", "opencode", "headless_cli_exit_1", stats={"stderrTail": "Usage limit reached.", "elapsedSec": 2})
        # P1-3: tool_result quoting rate_limit_exceeded in stderrTail must NOT count as quota
        tool_line = json.dumps({"type": "tool_result", "status": "failed", "result": "rate_limit_exceeded"})
        self._dispatch("stderr-tool-1", "zcode", "headless_cli_exit_1", stats={"stderrTail": tool_line, "elapsedSec": 2})
        self._dispatch("stderr-tool-2", "zcode", "headless_cli_exit_1", stats={"stderrTail": tool_line, "elapsedSec": 2})
        # P2-1: Superscript digit "²" in statusCode must NOT raise ValueError and crash telemetry summary
        sup_line = json.dumps({"type": "error", "error": {"data": {"statusCode": "\u00b2"}}})
        self._dispatch("sup-1", "dsh", "headless_cli_exit_1", stats={"stdoutTail": sup_line, "elapsedSec": 2})

        summary = self._summary()
        hosts = self._hosts(summary)
        bps = self._breakpoints(summary)
        self.assertEqual(hosts["opencode"]["quotaCount"], 2)
        self.assertEqual(hosts["opencode"]["blockedCount"], 0)
        self.assertNotIn("host_unstable_opencode", bps)
        self.assertEqual(hosts["zcode"]["quotaCount"], 0)
        self.assertEqual(hosts["zcode"]["blockedCount"], 2)
        self.assertEqual(hosts["dsh"]["quotaCount"], 0)

    def test_codex_r3_truncated_fragments_lf_and_dual_stream_strength(self) -> None:
        stdout_429 = json.dumps({"type": "error", "status": 429, "message": "busy"})
        for message in ("CLI exited with code 1", "Permission denied"):
            with self.subTest(message=message):
                stderr_event = json.dumps({"type": "error", "message": message})
                self.assertTrue(_is_quota_dispatch(
                    "headless_cli_exit_1",
                    {"stdoutTail": stdout_429, "stderrTail": stderr_event},
                ))

        stdout_401 = json.dumps({"type": "error", "status": 401, "message": "unauthorized"})
        self.assertFalse(_is_quota_dispatch(
            "headless_cli_exit_1", {"stdoutTail": stdout_401, "stderrTail": stdout_429},
        ))
        generic = json.dumps({"type": "error", "message": "CLI exited with code 1"})
        self.assertTrue(_is_quota_dispatch(
            "headless_cli_exit_1", {"stdoutTail": generic, "stderrTail": stdout_429},
        ))

        no_lf = "HTTP 429 Too Many Requests" + "x" * 3100
        self.assertFalse(_is_quota_dispatch("headless_cli_exit_1", {"stdoutTail": no_lf}))
        with_lf = no_lf + "\nordinary failure"
        self.assertFalse(_is_quota_dispatch("headless_cli_exit_1", {"stderrTail": with_lf}))
        self.assertFalse(_is_quota_dispatch(
            "headless_cli_exit_1", {"stderrTail": 'truncated HTTP 429 Too Many Requests"}'},
        ))
        self.assertFalse(_is_quota_dispatch(
            "headless_cli_exit_1", {"stdoutTail": '{"type":"error","message":"HTTP 429'},
        ))

        unicode_event = json.dumps(
            {"type": "error", "message": "HTTP 429\u2028too many requests"},
            ensure_ascii=False,
        )
        self.assertTrue(_is_quota_dispatch("headless_cli_exit_1", {"stdoutTail": unicode_event}))
    def test_codex_r4_mixed_jsonl_and_stdout_auth_precedence_match_history(self):
        mixed = '{"type":"text","text":"info"}\nHTTP 429 Too Many Requests'
        stdout_events, stdout_plain = _split_stream_lines(mixed)
        stderr_events, stderr_plain = _split_stream_lines("")
        self.assertEqual(
            _classify_provider_streams(stdout_events, stderr_events, stdout_plain, stderr_plain),
            "headless_quota_exceeded",
        )
        self.assertTrue(_is_quota_dispatch("headless_cli_exit_1", {"stdoutTail": mixed}))
        self._dispatch("r4-mixed", "opencode", "headless_cli_exit_1", stats={"stdoutTail": mixed})

        stdout_events, stdout_plain = _split_stream_lines("HTTP 401")
        stderr_events, stderr_plain = _split_stream_lines("HTTP 429 Too Many Requests")
        self.assertEqual(
            _classify_provider_streams(stdout_events, stderr_events, stdout_plain, stderr_plain),
            "headless_auth_failed",
        )
        stats = {"stdoutTail": "HTTP 401", "stderrTail": "HTTP 429 Too Many Requests"}
        self.assertFalse(_is_quota_dispatch("headless_cli_exit_1", stats))
        self._dispatch("r4-auth-first", "opencode", "headless_cli_exit_1", stats=stats)

        host = self._hosts(self._summary())["opencode"]
        self.assertEqual(host["quotaCount"], 1)
        self.assertEqual(host["blockedCount"], 1)

    def test_historical_headless_stalled_429_attributed_to_quota_not_stall(self):
        self._dispatch(
            "stalled-429-go",
            "zcode",
            "headless_stalled",
            stats={"stderrTail": "ERROR: GoUsageLimitError: usage limit reached", "elapsedSec": 305},
        )
        self._dispatch(
            "stalled-429-json",
            "zcode",
            "headless_stalled",
            stats={
                "stdoutTail": json.dumps({
                    "type": "error", "error": {"data": {"statusCode": 429, "message": "model_rate_limited"}},
                }),
                "elapsedSec": 305,
            },
        )
        summary = self._summary()
        hosts = self._hosts(summary)
        bps = self._breakpoints(summary)
        zcode = hosts["zcode"]
        self.assertEqual(zcode["quotaCount"], 2)
        self.assertEqual(zcode["stallCount"], 0)
        self.assertEqual(zcode["blockedCount"], 0)
        self.assertEqual(zcode["timeoutCount"], 0)
        self.assertEqual(zcode["topReason"], "headless_quota_exceeded")
        self.assertNotIn("host_unstable_zcode", bps)
        self.assertIn("quota_rate_limited", bps)
        self.assertIn("额度/限流受限 2 次（zcode 2）", bps["quota_rate_limited"]["metric"])
        self.assertNotIn("timeout_or_stall", bps)

        tool_line = json.dumps({"type": "tool_result", "status": "failed", "result": "rate_limit_exceeded"})
        self._dispatch(
            "stalled-plain",
            "zcode",
            "headless_stalled",
            stats={"stdoutTail": "ordinary timeout with no output", "elapsedSec": 305},
        )
        self._dispatch(
            "stalled-tool",
            "zcode",
            "headless_stalled",
            stats={"stdoutTail": tool_line, "elapsedSec": 305},
        )
        summary = self._summary()
        hosts = self._hosts(summary)
        bps = self._breakpoints(summary)
        zcode = hosts["zcode"]
        self.assertEqual(zcode["quotaCount"], 2)
        self.assertEqual(zcode["stallCount"], 2)
        self.assertEqual(zcode["timeoutCount"], 2)
        self.assertEqual(zcode["blockedCount"], 0)
        self.assertNotIn("early_crash_or_nonzero_exit", bps)
        self.assertIn("静默假死 2", bps["timeout_or_stall"]["metric"])

    def test_codex_r9_zcode_retry_events_reclassify_historical_stalls(self):
        payload_event = {
            "type": "session.updated",
            "payload": {
                "type": "model_retry_scheduled",
                "statusCode": 429,
                "errorCode": "model_rate_limited",
                "retryAfterMs": 9917000,
            },
        }
        api_retry_event = {
            "type": "session.updated",
            "payload": {
                "_meta": {"zcode": {"apiRetry": {
                    "errorStatus": 429,
                    "error": "HTTP 429 Too Many Requests",
                    "retryDelayMs": 5000,
                }}},
            },
        }
        for index, event in enumerate((payload_event, api_retry_event)):
            line = json.dumps(event)
            self.assertTrue(is_quota_signal_in_tails(line, ""))
            self._dispatch(
                f"r9-zcode-retry-{index}",
                "zcode",
                "headless_stalled",
                stats={"stdoutTail": line, "elapsedSec": 305},
            )

        summary = self._summary()
        zcode = self._hosts(summary)["zcode"]
        self.assertEqual(zcode["quotaCount"], 2)
        self.assertEqual(zcode["stallCount"], 0)
        self.assertEqual(zcode["timeoutCount"], 0)
        self.assertEqual(zcode["topReason"], "headless_quota_exceeded")
        self.assertNotIn("host_unstable_zcode", self._breakpoints(summary))

        # Earlier 429 retry followed by a later fatal 500 error must stay non-quota,
        # and a 503 model_retry_scheduled event must not be misclassified as 429 quota.
        mixed_tail = "\n".join([
            json.dumps(payload_event),
            json.dumps({"type": "error", "status": 500, "message": "Internal Server Error"}),
        ])
        self.assertFalse(is_quota_signal_in_tails(mixed_tail, ""))
        retry_503 = json.dumps({
            "type": "session.updated",
            "payload": {"type": "model_retry_scheduled", "statusCode": 503, "retryAfterMs": 90000},
        })
        self.assertFalse(is_quota_signal_in_tails(retry_503, ""))

    def test_codex_r10_historical_terminal_errors_override_retry_fallback(self):
        retry_events = (
            {
                "type": "session.updated",
                "payload": {
                    "type": "model_retry_scheduled", "statusCode": 429,
                    "retryAfterMs": 5000,
                },
            },
            {"type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 5000},
        )
        mixed_tails = []
        for retry in retry_events:
            for status in (401, 500):
                retry_line = json.dumps(retry)
                fatal_line = json.dumps({"type": "error", "status": status, "message": "fatal"})
                mixed_tails.append((retry_line, fatal_line))
                mixed_tails.append((fatal_line, retry_line))
        mixed_tails.append((
            "\n".join((json.dumps(retry_events[1]), json.dumps({
                "type": "error", "status": 500, "message": "Internal Server Error",
            }))),
            "",
        ))
        for index, (stdout_tail, stderr_tail) in enumerate(mixed_tails):
            with self.subTest(mixed=index):
                self.assertFalse(is_quota_signal_in_tails(stdout_tail, stderr_tail))
                self._dispatch(
                    f"r10-terminal-{index}", "zcode", "headless_stalled",
                    stats={"stdoutTail": stdout_tail, "stderrTail": stderr_tail, "elapsedSec": 305},
                )

        for index, retry in enumerate(retry_events):
            line = json.dumps(retry)
            with self.subTest(pure_retry=index):
                self.assertTrue(is_quota_signal_in_tails(line, ""))
                self._dispatch(
                    f"r10-pure-retry-{index}", "zcode", "headless_stalled",
                    stats={"stdoutTail": line, "elapsedSec": 305},
                )

        zcode = self._hosts(self._summary())["zcode"]
        self.assertEqual(zcode["quotaCount"], 2)
        self.assertEqual(zcode["stallCount"], len(mixed_tails))
        self.assertEqual(zcode["timeoutCount"], len(mixed_tails))
        self.assertEqual(zcode["topReason"], "headless_stalled")

    def test_codex_r11_plain_http_errors_block_historical_retry_quota(self):
        retry = json.dumps({
            "type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 5000,
        })
        cases = (
            (retry, "HTTP 500 Internal Server Error"),
            (retry, "fatal: HTTP 503 Service Unavailable"),
            ("HTTP 500 Internal Server Error", retry),
            ("fatal: HTTP 503 Service Unavailable", retry),
        )
        for reason in ("headless_cli_exit_1", "headless_stalled"):
            for index, (stdout_tail, stderr_tail) in enumerate(cases):
                with self.subTest(reason=reason, mixed=index):
                    self.assertFalse(is_quota_signal_in_tails(stdout_tail, stderr_tail))
                    self._dispatch(
                        f"r11-{reason}-{index}", "zcode", reason,
                        stats={
                            "stdoutTail": stdout_tail, "stderrTail": stderr_tail,
                            "elapsedSec": 305 if reason == "headless_stalled" else 2,
                        },
                    )
        zcode = self._hosts(self._summary())["zcode"]
        self.assertEqual(zcode["quotaCount"], 0)
        self.assertEqual(zcode["blockedCount"], 4)
        self.assertEqual(zcode["stallCount"], 4)
        self.assertEqual(zcode["timeoutCount"], 4)

    def test_codex_r11_http_error_controls_preserve_historical_retry_quota(self):
        retry = json.dumps({
            "type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 5000,
        })
        controls = (
            "[WARN] HTTP 500 ignored",
            "processed 500 items",
            json.dumps({
                "type": "tool_result", "status": "failed",
                "result": "HTTP 500 Internal Server Error",
            }),
        )
        for reason in ("headless_cli_exit_1", "headless_stalled"):
            for index, control in enumerate(controls):
                with self.subTest(reason=reason, control=index):
                    self.assertTrue(is_quota_signal_in_tails(retry, control))
                    self._dispatch(
                        f"r11-control-{reason}-{index}", "opencode", reason,
                        stats={
                            "stdoutTail": retry, "stderrTail": control,
                            "elapsedSec": 305 if reason == "headless_stalled" else 2,
                        },
                    )
        opencode = self._hosts(self._summary())["opencode"]
        self.assertEqual(opencode["quotaCount"], 6)
        self.assertEqual(opencode["blockedCount"], 0)
        self.assertEqual(opencode["stallCount"], 0)
        self.assertEqual(opencode["timeoutCount"], 0)

    def test_codex_r6_multiline_history_and_warning_filter_parity(self):
        pretty_429 = json.dumps({"type": "error", "status": 429, "message": "busy"}, indent=2)
        pretty_tool = json.dumps({
            "type": "tool_result", "status": "failed", "result": "HTTP 429 Too Many Requests",
        }, indent=2)
        self.assertTrue(is_quota_signal_in_tails("", pretty_429))
        self.assertFalse(is_quota_signal_in_tails("", pretty_tool))
        self.assertFalse(is_quota_signal_in_tails("", "[WARN] HTTP 429 retry hint ignored"))
        self.assertFalse(is_quota_signal_in_tails("", "Info: HTTP 429 retry hint ignored"))
        self.assertTrue(is_quota_signal_in_tails("", "Info: HTTP 429 retry hint ignored\nHTTP 429 Too Many Requests"))

        for line in ("warn: hint", "WARNING hint", "[Info] hint", " [DEBUG] hint ", "trace: hint"):
            with self.subTest(line=line):
                self.assertTrue(_is_non_error_log_line(line))
        for line in ("[ERROR] HTTP 401 Unauthorized", "Error: HTTP 401", "HTTP 429 Too Many Requests"):
            with self.subTest(line=line):
                self.assertFalse(_is_non_error_log_line(line))
        _events, plain = _split_stream_lines("[WARN] HTTP 429\nInfo: HTTP 429\nHTTP 401 Unauthorized")
        self.assertEqual(plain, ["HTTP 401 Unauthorized"])

    def test_codex_r6_bounded_large_frames_and_jsonl_tail_smoke(self):
        oversized = "[\n" + "\n".join(
            json.dumps({"value": f"FIXTURE_{idx}"}) for idx in range(1000)
        ) + "\n]"
        frames = list(_iter_stream_frames(oversized))
        self.assertEqual(frames, [("unparseable", None, False)])
        tail = _redacted_stream_tail(oversized.encode())
        self.assertEqual(tail, "[unparseable JSON diagnostic omitted]")
        self.assertNotIn("FIXTURE_", tail)

        jsonl = "\n".join(
            json.dumps({"type": "text", "text": f"line-{idx}"}) for idx in range(10000)
        ).encode()
        started = time.monotonic()
        tail = _redacted_stream_tail(jsonl)
        jsonl_elapsed = time.monotonic() - started
        self.assertIn("line-9999", tail)
        self.assertLessEqual(len(tail), 3072)
        self.assertLess(jsonl_elapsed, 3.0)

        started = time.monotonic()
        long_tail = _redacted_stream_tail(b"x" * (2 * 1024 * 1024))
        long_elapsed = time.monotonic() - started
        self.assertLessEqual(len(long_tail), 3072)
        self.assertLess(long_elapsed, 3.0)


if __name__ == "__main__":
    unittest.main()
