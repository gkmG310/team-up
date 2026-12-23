"""Provider errors, retry accounting, and cancellation during worktree preparation."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.adapters import DeclarativeCliAdapter
from teamupd.runtime import LocalWorktreeRuntime, WorktreeHandle
from teamupd.scheduler import DispatchScheduler
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import (
    HostCliInfo,
    WorkerRunOutcome,
    _OversizedJsonTracker,
    _iter_stream_frames,
    run_worker_cli,
)
from trisession.headless_job import HeadlessProcessResult
from trisession.readable_diff import redact_secrets_only


CLI = HostCliInfo(role="opencode", configured=True, exe="opencode", status="ready")


class WorkerErrorTests(unittest.TestCase):
    def run_cli(self, stdout=b"", stderr=b"", *, status="exited", exit_code=1, elapsed=1, grace_entered=False):
        result = HeadlessProcessResult(status, exit_code, stdout, stderr, grace_entered=grace_entered)
        with patch("teamupd.workers.run_headless_process", return_value=result) as run, \
                patch("teamupd.workers.time.monotonic", side_effect=[100, 100 + elapsed]):
            outcome = run_worker_cli(CLI, workspace=Path.cwd(), prompt="test", timeout_seconds=600)
        self.assertEqual(run.call_args.kwargs["timeout"], 600)
        return outcome

    def run_zcode_events(
        self, events, *, split_callbacks=False, cancel_check=None,
        force_status=None, force_exit_code=None,
    ):
        zcli = HostCliInfo(role="zcode", configured=True, exe="zcode", status="ready", extra={"cjs": "zcode.cjs"})
        raw_events = [json.dumps(event).encode() + b"\n" for event in events]
        raw = b"".join(raw_events)
        cancelled = []

        def fake_run(_argv, _workspace, **kwargs):
            if split_callbacks:
                for raw_event in raw_events:
                    kwargs["on_output"]("stdout", raw_event)
            else:
                kwargs["on_output"]("stdout", raw)
            cancelled.append(bool(kwargs["cancelled"]()))
            status = force_status or ("cancelled" if cancelled[-1] else "exited")
            exit_code = force_exit_code if force_exit_code is not None else (1 if cancelled[-1] else 0)
            return HeadlessProcessResult(status, exit_code, raw, b"")

        with patch("teamupd.workers.run_headless_process", side_effect=fake_run), \
                patch("teamupd.workers.time.monotonic", return_value=100.0):
            outcome = run_worker_cli(
                zcli, workspace=Path.cwd(), prompt="test", timeout_seconds=600,
                cancel_check=cancel_check,
            )
        return outcome, cancelled[-1]

    def run_plain_retry_event(self, event):
        cli = HostCliInfo(role="plaincli", configured=True, exe="plaincli", status="ready")
        adapter = DeclarativeCliAdapter(
            "plaincli", exe="plaincli", args=["{prompt}"], output_format="plain",
        )
        raw = json.dumps(event).encode() + b"\n"

        def fake_run(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", raw)
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, raw, b"")

        with patch("teamupd.workers.run_headless_process", side_effect=fake_run), \
                patch("teamupd.workers.time.monotonic", return_value=100.0):
            return run_worker_cli(
                cli, workspace=Path.cwd(), prompt="test", timeout_seconds=600,
                adapter=adapter,
            )

    def test_opencode_error_before_tail_and_zero_exit(self):
        event = {"type": "error", "error": {
            "name": "GoUsageLimitError", "code": "provider.go-limit",
            "data": {"status": 429, "retryAfterMs": 9960000,
                     "message": "Usage limit reached (5-hour, resets in 2h 46m) token=hidden"},
        }}
        raw = json.dumps(event).encode() + b'\n{"type":"text","part":{"text":"' + b"x" * 5000 + b'"}}'
        for code in (0, 1):
            with self.subTest(code=code):
                out = self.run_cli(raw, exit_code=code)
                self.assertFalse(out.completed)
                self.assertEqual(out.reason_code, "headless_quota_exceeded")
                self.assertIn("订阅额度或速率受限 (429)：5-hour, resets in 2h 46m", out.summary)
                self.assertNotIn("hidden", out.summary)

    def test_provider_signals_and_retry_delay(self):
        for signal in ("provider.go-limit", "GoUsageLimitError", "status:429", "usage limit reached",
                       "rate_limit_exceeded", "insufficient_quota", "quota exceeded", "too many requests"):
            with self.subTest(signal=signal):
                out = self.run_cli(stderr=f"{signal} retryAfterMs=60001".encode())
                self.assertEqual(out.reason_code, "headless_quota_exceeded")
                self.assertIn("61s", out.summary)
        for signal in ("HTTP 401", "403 Forbidden", "invalid_api_key", "authentication_error",
                       "Unauthorized", "token expired", "Incorrect API key provided"):
            with self.subTest(signal=signal):
                out = self.run_cli(stdout=f"{signal} api_key=private123".encode())
                self.assertEqual(out.reason_code, "headless_auth_failed")
                self.assertTrue(out.summary.startswith("认证或凭据失效："))
                self.assertNotIn("private123", out.summary)
                self.assertTrue(DispatchScheduler._is_fast_infra_crash(out))
                out.elapsed_sec = 30
                self.assertFalse(DispatchScheduler._is_fast_infra_crash(out))

    def test_timeout_and_stall_override_partial_output(self):
        with patch("teamupd.worker_stream.redact_secrets_only", wraps=redact_secrets_only) as redact:
            out = self.run_cli(b"x" * 2202009, status="timeout", elapsed=600)
        self.assertTrue(redact.call_args_list)
        self.assertLessEqual(max(len(call.args[0]) for call in redact.call_args_list), 16384)
        self.assertEqual(out.reason_code, "headless_timed_out")
        self.assertEqual(out.summary, "已运行 600s，达到本卡 10 分钟 (600s) 超时上限（累计输出 2.1 MB），建议拆分卡片或调大 timeoutSeconds")
        out = self.run_cli(b"data", b"429", status="stalled", elapsed=127)
        self.assertEqual(out.reason_code, "headless_stalled")
        self.assertIn("127s", out.summary)
        self.assertIn("静默", out.summary)
        self.assertIn("7 字节", out.summary)

    def test_message_then_first_stderr_line_redacted_and_bounded(self):
        raw = json.dumps({"type": "error", "error": {"message": "bad config\npassword=hidden"}}).encode()
        out = self.run_cli(raw, b"secondary", exit_code=0)
        self.assertEqual(out.reason_code, "headless_cli_failed")
        self.assertEqual(out.summary, "bad config password=[SECRET_REDACTED]")
        stderr = b"\n   at file.js:401:2\nError: api_key=private123 " + b"x" * 300 + b"\nsecondary"
        out = self.run_cli(b'{"type":"text","part":{"text":"HTTP 429"}}', stderr, exit_code=7)
        self.assertEqual(out.reason_code, "headless_cli_exit_7")
        self.assertTrue(out.summary.startswith("Error: api_key=[SECRET_REDACTED]"))
        self.assertEqual(len(out.summary), 220)
        self.assertNotIn("private123", out.summary)
        self.assertNotIn("\n", out.summary)
        self.assertTrue(self.run_cli().summary)

    def test_adversarial_secret_redaction_false_positives_and_adapter_envelopes(self):
        # 1) Redact oc_sk_*, x-api-key, ?key=..., Authorization: Token ...
        out = self.run_cli(
            stderr=b"HTTP 401 Incorrect API key provided: oc_sk_707f65a8ce7d_ABCDEF123456 x-api-key: sec99887766 https://api.test/v1?key=qsecret12345 Authorization: Token toksecret98765",
        )
        self.assertEqual(out.reason_code, "headless_auth_failed")
        for leaked in ("oc_sk_707f65a8ce7d", "sec99887766", "qsecret12345", "toksecret98765"):
            self.assertNotIn(leaked, out.summary)

        # 2) Bare 401/403/429 in compiler/test lines or tool_result events must NOT false-positive as quota/auth
        out_fp = self.run_cli(stderr=b"src/app.py:401: AssertionError: 429 ms > 403 bytes")
        self.assertEqual(out_fp.reason_code, "headless_cli_exit_1")
        tool_ev = json.dumps({"type": "tool_result", "status": "failed", "result": "HTTP 429 Too Many Requests"}).encode()
        out_tool = self.run_cli(tool_ev, b"unit test failed", exit_code=1)
        self.assertEqual(out_tool.reason_code, "headless_cli_exit_1")

        # 3) Never overwrite headless_tool_permission_denied with headless_auth_failed
        out_perm = self.run_cli(stderr=b"tool call denied: HTTP 403 Forbidden")
        self.assertEqual(out_perm.reason_code, "headless_tool_permission_denied")

        # 4) Built-in adapter error envelopes (ClaudeCode is_error, ZCode projection.failed, DSH final error)
        cc_ev = json.dumps({"type": "result", "is_error": True, "result": "API Error: HTTP 429 rate_limit_exceeded"}).encode()
        self.assertEqual(self.run_cli(cc_ev, exit_code=1).reason_code, "headless_quota_exceeded")
        zc_ev = json.dumps({"type": "result", "projection": {"status": "failed"}, "response": "HTTP 401 invalid_api_key"}).encode()
        self.assertEqual(self.run_cli(zc_ev, exit_code=1).reason_code, "headless_auth_failed")
        dsh_ev = json.dumps({"type": "final", "reason": {"kind": "error", "message": "HTTP 429 too many requests"}}).encode()
        self.assertEqual(self.run_cli(dsh_ev, exit_code=1).reason_code, "headless_quota_exceeded")

    def test_codex_r1_p0_and_p1_redaction_structured_status_and_header_isolation(self):
        # P0-1: x-api-key starting with or containing '&', and Authorization: Token with ':' (incl. short) must be fully redacted
        out_amp = self.run_cli(
            stderr=b"HTTP 401 x-api-key: &FIXTURE_123456 x-secret: abc&FAKE12345 Authorization: Token user:colon_secret_99 Authorization: Token a:b https://api.test/v1?api-key=qsec123&page=2",
        )
        self.assertEqual(out_amp.reason_code, "headless_auth_failed")
        for leaked in ("FIXTURE_123456", "FAKE12345", "colon_secret_99", "a:b", "qsec123"):
            self.assertNotIn(leaked, out_amp.summary)
            self.assertNotIn(leaked, out_amp.stderr_tail)
            self.assertNotIn(leaked, out_amp.stdout_tail)
        self.assertIn("page=2", out_amp.stderr_tail)
        self.assertNotIn("[SECRET_REDACTED] [SECRET_REDACTED]", out_amp.stderr_tail)

        # Normal prose "token expired" stays readable
        out_prose = self.run_cli(stderr=b"HTTP 401 token expired")
        self.assertEqual(out_prose.reason_code, "headless_auth_failed")
        self.assertIn("token expired", out_prose.stderr_tail)

        # P1-2: Structured statusCode/code/status fields (429/401/403) + retryAfterMs
        ev_429 = json.dumps({"type": "error", "error": {"name": "APIError", "data": {"statusCode": 429, "retryAfterMs": 61000, "message": "busy"}}}).encode()
        out_429 = self.run_cli(ev_429, exit_code=1)
        self.assertEqual(out_429.reason_code, "headless_quota_exceeded")
        self.assertIn("61s", out_429.summary)

        ev_401 = json.dumps({"type": "turn.failed", "error": {"code": 401, "message": "access refused"}}).encode()
        self.assertEqual(self.run_cli(ev_401, exit_code=1).reason_code, "headless_auth_failed")

        ev_403 = json.dumps({"type": "error", "status": 403, "message": "access refused"}).encode()
        self.assertEqual(self.run_cli(ev_403, exit_code=1).reason_code, "headless_auth_failed")

        # P1-3: Response headers (x-ratelimit-remaining), file path (src/rate_limit.py), and tool_result Permission denied must NOT override authoritative errors
        ev_hdr_401 = json.dumps({
            "type": "error",
            "error": {"status": 401, "message": "unauthorized", "data": {"headers": {"x-ratelimit-remaining": "15"}}},
        }).encode()
        self.assertEqual(self.run_cli(ev_hdr_401, exit_code=1).reason_code, "headless_auth_failed")

        ev_hdr_net = json.dumps({
            "type": "error",
            "error": {"message": "network error", "data": {"headers": {"x-ratelimit-remaining": "15"}}},
        }).encode()
        self.assertEqual(self.run_cli(ev_hdr_net, exit_code=1).reason_code, "headless_cli_exit_1")

        out_path = self.run_cli(stderr=b"failed to open src/rate_limit.py")
        self.assertEqual(out_path.reason_code, "headless_cli_exit_1")

        two_lines = (
            json.dumps({"type": "tool_result", "status": "failed", "result": "Permission denied"}) + "\n"
            + json.dumps({"type": "error", "error": {"message": "HTTP 429 Too Many Requests"}})
        ).encode()
        self.assertEqual(self.run_cli(two_lines, exit_code=1).reason_code, "headless_quota_exceeded")

        # Genuine permission denied on stderr stays headless_tool_permission_denied
        self.assertEqual(self.run_cli(stderr=b"Permission denied by host sandbox").reason_code, "headless_tool_permission_denied")

    def test_codex_r2_p0_p1_p2_counterexamples(self):
        # P0-1: SERVICE_KEY query, quoted token query, '#' header value, Authorization: Token "..."
        p0_cases = [
            (b"HTTP 401 https://example.invalid/?SERVICE_KEY=FIXTURE_123&page=2", True),
            (b'HTTP 401 https://example.invalid/?token="FIXTURE_123"&page=2', True),
            (b"HTTP 401 x-api-key: #FIXTURE_123", False),
            (b'HTTP 401 Authorization: Token "FIXTURE_123"', False),
        ]
        for raw_err, expect_page in p0_cases:
            out = self.run_cli(stderr=raw_err)
            self.assertEqual(out.reason_code, "headless_auth_failed")
            self.assertNotIn("FIXTURE_123", out.stderr_tail)
            self.assertNotIn("FIXTURE_123", out.summary)
            if expect_page:
                self.assertIn("page=2", out.stderr_tail)

        # P1-1: Top-level string code & error.response.status
        self.assertEqual(
            self.run_cli(json.dumps({"type": "error", "code": "rate_limit_exceeded", "message": "busy"}).encode(), exit_code=1).reason_code,
            "headless_quota_exceeded",
        )
        self.assertEqual(
            self.run_cli(json.dumps({"type": "error", "code": "invalid_api_key", "message": "access refused"}).encode(), exit_code=1).reason_code,
            "headless_auth_failed",
        )
        self.assertEqual(
            self.run_cli(json.dumps({"type": "error", "error": {"response": {"status": 429, "body": "{}"}, "message": "busy"}}).encode(), exit_code=1).reason_code,
            "headless_quota_exceeded",
        )

        # P1-2: Sentence-ending periods must NOT be mistaken for file extensions, while .py stays excluded
        self.assertEqual(
            self.run_cli(json.dumps({"type": "error", "message": "Usage limit reached."}).encode(), exit_code=1).reason_code,
            "headless_quota_exceeded",
        )
        self.assertEqual(
            self.run_cli(json.dumps({"type": "error", "message": "Token expired."}).encode(), exit_code=1).reason_code,
            "headless_auth_failed",
        )
        self.assertEqual(self.run_cli(stderr=b"failed to open src/rate_limit_exceeded.py").reason_code, "headless_cli_exit_1")

        # P1-3: stderr tool_result must NOT override stdout 429 or trigger false 429; HTTP 403 Permission denied stays auth_failed
        stderr_tool_perm = json.dumps({"type": "tool_result", "status": "failed", "result": "Permission denied"}).encode()
        stdout_429 = json.dumps({"type": "error", "status": 429, "message": "busy"}).encode()
        self.assertEqual(self.run_cli(stdout_429, stderr=stderr_tool_perm, exit_code=1).reason_code, "headless_quota_exceeded")

        stderr_tool_rl = json.dumps({"type": "tool_result", "status": "failed", "result": "rate_limit_exceeded"}).encode()
        self.assertEqual(self.run_cli(stderr=stderr_tool_rl, exit_code=1).reason_code, "headless_cli_exit_1")

        stdout_403_perm = json.dumps({"type": "error", "error": {"status": 403, "message": "Permission denied"}}).encode()
        self.assertEqual(self.run_cli(stdout_403_perm, exit_code=1).reason_code, "headless_auth_failed")

        # Real tool call denied still takes priority
        self.assertEqual(self.run_cli(stderr=b"Error: tool call denied by policy", exit_code=1).reason_code, "headless_tool_permission_denied")

        # P2-1: Non-ASCII superscript digits ("²") must NOT raise ValueError and must preserve valid 429
        ev_sup_sc = json.dumps({"type": "error", "error": {"data": {"statusCode": "\u00b2"}}}).encode()
        self.assertEqual(self.run_cli(ev_sup_sc, exit_code=1).reason_code, "headless_cli_exit_1")
        ev_sup_retry = json.dumps({"type": "error", "status": 429, "retryAfterMs": "\u00b2", "message": "busy"}).encode()
        self.assertEqual(self.run_cli(ev_sup_retry, exit_code=1).reason_code, "headless_quota_exceeded")

    def test_codex_r3_jsonl_structured_redaction_and_safe_line_limits(self):
        stdout_event = {
            "type": "error",
            "message": 'HTTP 401 https://example.invalid/?token="FIXTURE_123"&page=2',
            "nested": {"api_key": "FIXTURE_123", "totalTokens": "123"},
        }
        stderr_event = {
            "type": "error", "status": 401,
            "message": "HTTP 401 Authorization: Bearer FIXTURE_123",
        }
        out = self.run_cli(json.dumps(stdout_event).encode(), json.dumps(stderr_event).encode())
        self.assertEqual(out.reason_code, "headless_auth_failed")
        stdout_obj = json.loads(out.stdout_tail)
        stderr_obj = json.loads(out.stderr_tail)
        self.assertIn("page=2", stdout_obj["message"])
        self.assertEqual(stdout_obj["nested"]["api_key"], "[SECRET_REDACTED]")
        self.assertEqual(stdout_obj["nested"]["totalTokens"], "123")
        self.assertEqual(stderr_obj["status"], 401)
        for blob in (out.stdout_tail, out.stderr_tail, out.summary):
            self.assertNotIn("FIXTURE_123", blob)
        self.assertLessEqual(len(out.stdout_tail), 3072)
        self.assertLessEqual(len(out.stderr_tail), 3072)

        tool_event = json.dumps({
            "type": "tool_result",
            "result": "HTTP 429 " + "x" * 3500 + " token=FIXTURE_123",
        }).encode()
        out_tool = self.run_cli(tool_event)
        self.assertEqual(out_tool.reason_code, "headless_cli_exit_1")
        self.assertLessEqual(len(out_tool.stdout_tail), 3072)
        self.assertEqual(json.loads(out_tool.stdout_tail)["type"], "tool_result")
        self.assertNotIn("FIXTURE_123", out_tool.stdout_tail)

        long_tool_event = json.dumps({"type": "tool_result", "result": "x" * 20000}).encode()
        with patch("teamupd.worker_stream.redact_secrets_only", wraps=redact_secrets_only) as redact:
            out_long = self.run_cli(long_tool_event)
        self.assertLessEqual(max(len(call.args[0]) for call in redact.call_args_list), 16384)
        self.assertLessEqual(len(out_long.stdout_tail), 3072)
        self.assertEqual(json.loads(out_long.stdout_tail)["type"], "tool_result")

        malformed = b'{"type":"error","message":"HTTP 429 token=FIXTURE_123'
        out_bad = self.run_cli(malformed)
        self.assertEqual(out_bad.reason_code, "headless_cli_exit_1")
        self.assertNotIn("FIXTURE_123", out_bad.stdout_tail)
        self.assertNotIn("FIXTURE_123", out_bad.summary)

    def test_codex_r3_strict_lf_dual_stream_strength_and_http_priority(self):
        unicode_event = json.dumps(
            {"type": "error", "message": "HTTP 429\u2028too many requests"},
            ensure_ascii=False,
        ).encode()
        out_unicode = self.run_cli(unicode_event)
        self.assertEqual(out_unicode.reason_code, "headless_quota_exceeded")
        self.assertIn("\u2028", json.loads(out_unicode.stdout_tail)["message"])

        stdout_429 = json.dumps({"type": "error", "status": 429, "message": "busy"}).encode()
        for message in ("CLI exited with code 1", "Permission denied"):
            with self.subTest(message=message):
                stderr_event = json.dumps({"type": "error", "message": message}).encode()
                self.assertEqual(
                    self.run_cli(stdout_429, stderr_event).reason_code,
                    "headless_quota_exceeded",
                )

        for stdout, stderr in (
            (b"", b"HTTP 403 Permission denied"),
            (json.dumps({"type": "error", "message": "HTTP 403 Permission denied"}).encode(), b""),
            (b"", json.dumps({"type": "error", "message": "HTTP 403 Permission denied"}).encode()),
            (b"", b"HTTP 429 Too Many Requests\nPermission denied"),
        ):
            with self.subTest(stdout=stdout, stderr=stderr):
                reason = self.run_cli(stdout, stderr).reason_code
                expected = "headless_quota_exceeded" if b"429" in stdout + stderr else "headless_auth_failed"
                self.assertEqual(reason, expected)
        self.assertEqual(self.run_cli(stderr=b"Permission denied").reason_code, "headless_tool_permission_denied")
        self.assertEqual(
            self.run_cli(stderr=b"tool call denied: HTTP 403 Forbidden").reason_code,
            "headless_tool_permission_denied",
        )
        self.assertEqual(
            self.run_cli(stderr=b"Permission denied by host sandbox").reason_code,
            "headless_tool_permission_denied",
        )


    def test_codex_r4_stderr_only_zero_exit_and_warning_controls(self):
        for status, expected in ((429, "headless_quota_exceeded"), (401, "headless_auth_failed")):
            with self.subTest(status=status):
                event = json.dumps({
                    "type": "error", "status": status,
                    "message": "HTTP 429 Too Many Requests" if status == 429 else "HTTP 401 Unauthorized",
                }).encode()
                out = self.run_cli(stderr=event, exit_code=0)
                self.assertFalse(out.completed)
                self.assertEqual(out.reason_code, expected)

        controls = (
            b"warning: harmless diagnostic",
            json.dumps({"type": "warning", "message": "harmless diagnostic"}).encode(),
            json.dumps({"type": "tool_result", "status": "failed", "result": "HTTP 429 Too Many Requests"}).encode(),
        )
        for stderr in controls:
            with self.subTest(control=stderr):
                out = self.run_cli(stderr=stderr, exit_code=0)
                self.assertTrue(out.completed)
                self.assertEqual(out.reason_code, "completed")

    def test_codex_r4_live_mixed_text_and_auth_precedence(self):
        mixed = b'{"type":"text","text":"info"}\nHTTP 429 Too Many Requests'
        out = self.run_cli(mixed, exit_code=1)
        self.assertEqual(out.reason_code, "headless_quota_exceeded")

        out = self.run_cli(b"HTTP 401", b"HTTP 429 Too Many Requests", exit_code=1)
        self.assertEqual(out.reason_code, "headless_auth_failed")

    def test_codex_r6_aligned_parent_json_and_unified_warning_filters(self):
        blocks = (
            b'{"credentials":[\n{"value":"FIXTURE_123"}\n]}',
            b'{\n"credentials":{\n"value":"FIXTURE_123"}\n}',
        )
        for block in blocks:
            with self.subTest(aligned_json=block):
                out = self.run_cli(stderr=block, exit_code=1)
                self.assertNotIn("FIXTURE_123", out.stderr_tail)
                self.assertNotIn("FIXTURE_123", out.summary)
                self.assertNotIn("]}", out.summary)
                self.assertIn("[SECRET_REDACTED]", out.stderr_tail)

        for warning in (
            b"[WARN] HTTP 429 retry hint ignored",
            b" [warning] HTTP 429 retry hint ignored ",
            b"Info: HTTP 429 retry hint ignored",
            b"debug HTTP 429 retry hint ignored",
            b"TRACE: HTTP 429 retry hint ignored",
        ):
            with self.subTest(warning=warning):
                out = self.run_cli(stderr=warning, exit_code=0)
                self.assertTrue(out.completed)
                self.assertEqual(out.reason_code, "completed")

        out = self.run_cli(stderr=b"Info: HTTP 429 retry hint ignored\nHTTP 401 Unauthorized", exit_code=1)
        self.assertEqual(out.reason_code, "headless_auth_failed")
        self.assertEqual(out.summary, "认证或凭据失效：HTTP 401 Unauthorized")
        out = self.run_cli(stderr=b"[ERROR] HTTP 401 Unauthorized", exit_code=0)
        self.assertFalse(out.completed)
        self.assertEqual(out.reason_code, "headless_auth_failed")

    def test_codex_r6_multiline_errors_and_tool_result_zero_exit(self):
        for status, expected in ((429, "headless_quota_exceeded"), (401, "headless_auth_failed"), (403, "headless_auth_failed")):
            with self.subTest(status=status):
                event = json.dumps({"type": "error", "status": status, "message": "busy"}, indent=2).encode()
                out = self.run_cli(stderr=event, exit_code=0)
                self.assertFalse(out.completed)
                self.assertEqual(out.reason_code, expected)

        tool_event = json.dumps({
            "type": "tool_result", "status": "failed", "result": "HTTP 429 Too Many Requests",
        }, indent=2).encode()
        out_ok = self.run_cli(stderr=tool_event, exit_code=0)
        self.assertTrue(out_ok.completed)
        out_failed = self.run_cli(stderr=tool_event, exit_code=1)
        self.assertEqual(out_failed.reason_code, "headless_cli_exit_1")
        self.assertNotIn("HTTP 429", out_failed.summary)

    def test_active_grace_option_a_budget_progress_and_extended_timeout_summary(self):
        for timeout, expected_grace in ((900, 900), (2400, 300), (2700, 0), (3000, 0)):
            with self.subTest(timeout=timeout):
                result = HeadlessProcessResult("exited", 0, b"", b"")
                progress_payloads = []
                with patch("teamupd.workers.run_headless_process", return_value=result) as run, \
                        patch("teamupd.workers.time.monotonic", return_value=100.0):
                    outcome = run_worker_cli(
                        CLI, workspace=Path.cwd(), prompt="test", timeout_seconds=timeout,
                        on_progress=progress_payloads.append,
                    )
                    kwargs = run.call_args.kwargs
                    self.assertEqual(kwargs["active_grace_seconds"], expected_grace)
                    self.assertEqual(kwargs["grace_idle_timeout"], 90.0)
                    kwargs["on_progress"]({
                        "timeoutGraceActive": True,
                        "graceRemainingSec": 42.5,
                        "cpuSeconds": 1.0,
                        "outputBytes": 10,
                        "fsChanges": 1,
                    })
                self.assertTrue(outcome.completed)
                self.assertEqual(progress_payloads[-1]["timeoutGraceActive"], True)
                self.assertEqual(progress_payloads[-1]["graceRemainingSec"], 42.5)
                self.assertEqual(progress_payloads[-1]["currentAction"], "活跃顺延中")

        out = self.run_cli(b"data", status="timeout", elapsed=950, grace_entered=True)
        self.assertEqual(out.reason_code, "headless_timed_out")
        self.assertEqual(out.extended_sec, 350.0)
        self.assertIn("950s", out.summary)
        self.assertIn("10 分钟 (600s)", out.summary)
        self.assertIn("timeoutSeconds", out.summary)
        self.assertIn("活跃顺延", out.summary)

        out_no_grace = self.run_cli(b"data", status="timeout", elapsed=950, grace_entered=False)
        self.assertEqual(out_no_grace.reason_code, "headless_timed_out")
        self.assertIsNone(out_no_grace.extended_sec)
        self.assertNotIn("活跃顺延", out_no_grace.summary)

    def test_codex_r9_agy_inner_and_outer_hard_timeout_budgets_match(self):
        agy = HostCliInfo(role="antigravity", configured=True, exe="agy", status="ready")
        for timeout, effective_timeout in ((600, 1500), (1200, 2100), (2400, 2700), (3000, 3000)):
            with self.subTest(timeout=timeout):
                result = HeadlessProcessResult("exited", 0, b"", b"")
                with patch("teamupd.workers.run_headless_process", return_value=result) as run, \
                        patch("teamupd.workers.time.monotonic", return_value=100.0):
                    run_worker_cli(agy, workspace=Path.cwd(), prompt="test", timeout_seconds=timeout)
                argv = run.call_args.args[0]
                kwargs = run.call_args.kwargs
                self.assertEqual(argv[argv.index("--print-timeout") + 1], f"{effective_timeout + 30}s")
                self.assertEqual(kwargs["timeout"] + kwargs["active_grace_seconds"], effective_timeout)
                self.assertEqual(kwargs["timeout"], timeout)
                self.assertEqual(kwargs["grace_idle_timeout"], 90.0)

    def test_zcode_long_429_retry_early_stops_as_quota_and_ignores_tool_result(self):
        zcli = HostCliInfo(role="zcode", configured=True, exe="zcode", status="ready", extra={"cjs": "zcode.cjs"})
        retry_event = {
            "type": "session.updated",
            "payload": {
                "type": "model_retry_scheduled",
                "statusCode": 429,
                "errorCode": "model_rate_limited",
                "retryAfterMs": 9917000,
            },
        }
        raw = json.dumps(retry_event).encode() + b"\n"

        def fake_retry(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", raw)
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, raw, b"")

        with patch("teamupd.workers.run_headless_process", side_effect=fake_retry), \
                patch("teamupd.workers.time.monotonic", return_value=100.0):
            out = run_worker_cli(zcli, workspace=Path.cwd(), prompt="test", timeout_seconds=600)
        self.assertFalse(out.completed)
        self.assertEqual(out.reason_code, "headless_quota_exceeded")
        self.assertNotEqual(out.reason_code, "task_cancelled")
        self.assertNotEqual(out.reason_code, "headless_stalled")
        self.assertIn("9917s", out.summary)

        tool_event = {
            "type": "tool_result",
            "payload": {
                "type": "model_retry_scheduled",
                "statusCode": 429,
                "errorCode": "model_rate_limited",
                "retryAfterMs": 9917000,
            },
        }
        tool_raw = json.dumps(tool_event).encode() + b"\n"
        final_raw = json.dumps({
            "type": "result", "sessionId": "z-tool", "response": "ok",
            "projection": {"status": "idle"},
        }).encode() + b"\n"

        def fake_tool_result(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", tool_raw)
            self.assertFalse(kwargs["cancelled"]())
            kwargs["on_output"]("stdout", final_raw)
            return HeadlessProcessResult("exited", 0, tool_raw + final_raw, b"")

        with patch("teamupd.workers.run_headless_process", side_effect=fake_tool_result), \
                patch("teamupd.workers.time.monotonic", return_value=100.0):
            out_tool = run_worker_cli(zcli, workspace=Path.cwd(), prompt="test", timeout_seconds=600)
        self.assertTrue(out_tool.completed)
        self.assertEqual(out_tool.reason_code, "completed")
        self.assertNotEqual(out_tool.reason_code, "headless_quota_exceeded")

    def test_codex_r9_retry_signal_authority_threshold_and_cancel_precedence(self):
        zcli = HostCliInfo(role="zcode", configured=True, exe="zcode", status="ready", extra={"cjs": "zcode.cjs"})

        def run_event(event, *, cancel_check=None):
            raw = json.dumps(event).encode() + b"\n"
            cancelled = []

            def fake_run(_argv, _workspace, **kwargs):
                kwargs["on_output"]("stdout", raw)
                cancelled.append(bool(kwargs["cancelled"]()))
                status = "cancelled" if cancelled[-1] else "exited"
                return HeadlessProcessResult(status, 1 if cancelled[-1] else 0, raw, b"")

            with patch("teamupd.workers.run_headless_process", side_effect=fake_run), \
                    patch("teamupd.workers.time.monotonic", return_value=100.0):
                outcome = run_worker_cli(
                    zcli,
                    workspace=Path.cwd(),
                    prompt="test",
                    timeout_seconds=600,
                    cancel_check=cancel_check,
                )
            return outcome, cancelled[-1]

        cross_object = {
            "type": "session.updated",
            "request": {"statusCode": 429},
            "settings": {"retryDelayMs": 90000},
        }
        out, stopped = run_event(cross_object)
        self.assertFalse(stopped)
        self.assertNotEqual(out.reason_code, "headless_quota_exceeded")

        success = {
            "type": "result",
            "sessionId": "z-success",
            "response": "ok",
            "projection": {"status": "idle"},
            "context": {"statusCode": 429, "retryAfterMs": 60000},
        }
        out, stopped = run_event(success)
        self.assertFalse(stopped)
        self.assertTrue(out.completed)
        self.assertEqual(out.reason_code, "completed")

        for retry_ms, expected_stop in ((59999, False), (60000, True)):
            with self.subTest(retry_ms=retry_ms):
                event = {
                    "type": "session.updated",
                    "_meta": {"zcode": {"apiRetry": {
                        "errorStatus": 429,
                        "retryDelayMs": retry_ms,
                    }}},
                }
                out, stopped = run_event(event)
                self.assertEqual(stopped, expected_stop)
                if expected_stop:
                    self.assertEqual(out.reason_code, "headless_quota_exceeded")

        non_quota_retry = {
            "type": "session.updated",
            "payload": {
                "type": "model_retry_scheduled",
                "errorCode": "server_overloaded",
                "statusCode": 503,
                "retryAfterMs": 90000,
            },
        }
        out, stopped = run_event(non_quota_retry)
        self.assertFalse(stopped)
        self.assertNotEqual(out.reason_code, "headless_quota_exceeded")

        retry_event = {
            "type": "session.updated",
            "payload": {
                "type": "model_retry_scheduled",
                "statusCode": 429,
                "retryDelayMs": 60000,
            },
        }
        out, stopped = run_event(retry_event, cancel_check=lambda: True)
        self.assertTrue(stopped)
        self.assertEqual(out.reason_code, "task_cancelled")

    def test_codex_r10_non_retry_payload_and_successful_terminal_precedence(self):
        non_retry = {
            "type": "session.updated",
            "payload": {
                "type": "model_request_started",
                "statusCode": 429,
                "retryAfterMs": 60000,
            },
        }
        out, stopped = self.run_zcode_events([non_retry])
        self.assertFalse(stopped)
        self.assertNotEqual(out.reason_code, "headless_quota_exceeded")

        retry = {
            "type": "session.updated",
            "payload": {
                "type": "model_retry_scheduled",
                "statusCode": 429,
                "retryAfterMs": 60000,
            },
        }
        success = {
            "type": "result", "sessionId": "z-r10", "response": "ok",
            "projection": {"status": "idle"},
        }
        for split_callbacks in (False, True):
            with self.subTest(split_callbacks=split_callbacks):
                out, stopped = self.run_zcode_events(
                    [retry, success], split_callbacks=split_callbacks,
                )
                self.assertFalse(stopped)
                self.assertTrue(out.completed)
                self.assertTrue(out.parsed_completed)
                self.assertEqual(out.reason_code, "completed")
                self.assertEqual(out.summary, "ok")
                self.assertNotIn("429", out.summary)

        out, stopped = self.run_zcode_events([retry])
        self.assertTrue(stopped)
        self.assertFalse(out.completed)
        self.assertEqual(out.reason_code, "headless_quota_exceeded")

        out, stopped = self.run_zcode_events([retry], cancel_check=lambda: True)
        self.assertTrue(stopped)
        self.assertEqual(out.reason_code, "task_cancelled")

        out, stopped = self.run_zcode_events(
            [retry, success], force_status="exited", force_exit_code=1,
        )
        self.assertFalse(stopped)
        self.assertFalse(out.completed)
        self.assertTrue(out.parsed_completed)
        self.assertEqual(out.exit_code, 1)
        self.assertNotEqual(out.reason_code, "completed")

        zcli = HostCliInfo(role="zcode", configured=True, exe="zcode", status="ready", extra={"cjs": "zcode.cjs"})
        retry_raw = json.dumps(retry).encode() + b"\n"
        success_raw = json.dumps(success).encode() + b"\n"

        def fake_cancelled_with_success(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", retry_raw)
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, retry_raw + success_raw, b"")

        with patch("teamupd.workers.run_headless_process", side_effect=fake_cancelled_with_success), \
                patch("teamupd.workers.time.monotonic", return_value=100.0):
            out = run_worker_cli(zcli, workspace=Path.cwd(), prompt="test", timeout_seconds=600)
        self.assertTrue(out.completed)
        self.assertTrue(out.parsed_completed)
        self.assertTrue(out.early_stopped)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(out.reason_code, "completed")
        self.assertEqual(out.summary, "ok")
        self.assertNotIn("429", out.summary)

        # Drain race: cancelled() fires for quota BEFORE success arrives in on_output during pipe drain.
        def fake_cancelled_then_drained_success(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", retry_raw)
            self.assertTrue(kwargs["cancelled"]())
            kwargs["on_output"]("stdout", success_raw)
            return HeadlessProcessResult("cancelled", 1, retry_raw + success_raw, b"")

        with patch("teamupd.workers.run_headless_process", side_effect=fake_cancelled_then_drained_success), \
                patch("teamupd.workers.time.monotonic", return_value=100.0):
            out_drain = run_worker_cli(zcli, workspace=Path.cwd(), prompt="test", timeout_seconds=600)
        self.assertTrue(out_drain.completed)
        self.assertTrue(out_drain.parsed_completed)
        self.assertEqual(out_drain.exit_code, 0)
        self.assertEqual(out_drain.reason_code, "completed")

        # Error result must NOT revoke pending quota early-stop.
        error_result = {"type": "result", "is_error": True, "projection": {"status": "failed"}}
        out_err_res, stopped_err_res = self.run_zcode_events([retry, error_result])
        self.assertTrue(stopped_err_res)
        self.assertFalse(out_err_res.completed)
        self.assertEqual(out_err_res.reason_code, "headless_quota_exceeded")

    def test_codex_r10_top_level_retry_and_generic_error_early_stop(self):
        events = (
            {"type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 60000},
            {
                "type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 60000,
                "payload": {"taskId": "Q1"},
            },
            {"type": "error", "statusCode": 429, "retryAfterMs": 60000},
        )
        for event in events:
            with self.subTest(event=event):
                out, stopped = self.run_zcode_events([event])
                self.assertTrue(stopped)
                self.assertEqual(out.reason_code, "headless_quota_exceeded")

        for event in (
            {"type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 59999},
            {"type": "error", "statusCode": 429, "retryAfterMs": 59999},
        ):
            with self.subTest(event=event):
                _out, stopped = self.run_zcode_events([event])
                self.assertFalse(stopped)

    def test_codex_r10_terminal_errors_override_retry_fallback_across_streams(self):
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
        for retry in retry_events:
            for status, expected in (
                (401, "headless_auth_failed"),
                (403, "headless_auth_failed"),
                (500, "headless_cli_exit_1"),
            ):
                with self.subTest(retry_type=retry["type"], status=status):
                    fatal = json.dumps({
                        "type": "error", "status": status,
                        "message": "Internal Server Error" if status == 500 else "access denied",
                    }).encode()
                    out = self.run_cli(json.dumps(retry).encode(), fatal)
                    self.assertEqual(out.reason_code, expected)
                    self.assertNotIn("429", out.summary)
                    self.assertNotIn("5s", out.summary)

        for status, expected in ((401, "headless_auth_failed"), (500, "headless_cli_exit_1")):
            for retry in retry_events:
                with self.subTest(swapped=True, retry_type=retry["type"], status=status):
                    fatal = json.dumps({"type": "error", "status": status, "message": "fatal"}).encode()
                    out = self.run_cli(fatal, json.dumps(retry).encode())
                    self.assertEqual(out.reason_code, expected)
                    self.assertNotIn("429", out.summary)
                    self.assertNotIn("5s", out.summary)

        same_stream = "\n".join((
            json.dumps(retry_events[1]),
            json.dumps({"type": "error", "status": 500, "message": "Internal Server Error"}),
        )).encode()
        out = self.run_cli(same_stream)
        self.assertEqual(out.reason_code, "headless_cli_exit_1")
        self.assertNotIn("429", out.summary)
        self.assertNotIn("5s", out.summary)

        for retry in retry_events:
            with self.subTest(pure_retry=retry["type"]):
                out = self.run_cli(json.dumps(retry).encode())
                self.assertEqual(out.reason_code, "headless_quota_exceeded")

    def test_codex_r11_plain_output_cannot_reverse_quota_cancel(self):
        events = (
            {"type": "error", "statusCode": 429, "retryAfterMs": 60000},
            {"type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 60000},
        )
        for event in events:
            with self.subTest(event_type=event["type"]):
                out = self.run_plain_retry_event(event)
                self.assertFalse(out.completed)
                self.assertFalse(out.early_stopped)
                self.assertEqual(out.exit_code, 1)
                self.assertEqual(out.reason_code, "headless_quota_exceeded")

    def test_codex_r11_zcode_error_terminal_never_confirms_success(self):
        zcli = HostCliInfo(
            role="zcode", configured=True, exe="zcode", status="ready",
            extra={"cjs": "zcode.cjs"},
        )
        retry = {
            "type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 60000,
        }
        retry_raw = json.dumps(retry).encode() + b"\n"
        terminals = (
            {"type": "result", "projection": {"status": " ERROR "}, "response": "failed"},
            {"type": "result", "status": " Error ", "response": "failed"},
        )

        def run_terminal(terminal, timing):
            terminal_raw = json.dumps(terminal).encode() + b"\n"
            raw = retry_raw + terminal_raw

            def fake_run(_argv, _workspace, **kwargs):
                if timing == "before_cancel":
                    kwargs["on_output"]("stdout", raw)
                    self.assertTrue(kwargs["cancelled"]())
                else:
                    kwargs["on_output"]("stdout", retry_raw)
                    self.assertTrue(kwargs["cancelled"]())
                    if timing == "drain_callback":
                        kwargs["on_output"]("stdout", terminal_raw)
                return HeadlessProcessResult("cancelled", 1, raw, b"")

            with patch("teamupd.workers.run_headless_process", side_effect=fake_run), \
                    patch("teamupd.workers.time.monotonic", return_value=100.0):
                return run_worker_cli(
                    zcli, workspace=Path.cwd(), prompt="test", timeout_seconds=600,
                )

        for terminal in terminals:
            for timing in ("before_cancel", "drain_callback", "final_bytes_only"):
                with self.subTest(status=terminal.get("status", "projection"), timing=timing):
                    out = run_terminal(terminal, timing)
                    self.assertFalse(out.completed)
                    self.assertFalse(out.parsed_completed)
                    self.assertFalse(out.early_stopped)
                    self.assertEqual(out.exit_code, 1)
                    self.assertEqual(out.reason_code, "headless_quota_exceeded")

        success = {
            "type": "result", "sessionId": "z-r11", "response": "ok",
            "projection": {"status": "idle"},
        }
        out = run_terminal(success, "final_bytes_only")
        self.assertTrue(out.completed)
        self.assertTrue(out.parsed_completed)
        self.assertTrue(out.early_stopped)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(out.reason_code, "completed")
        self.assertEqual(out.summary, "ok")

    def test_codex_r11_plain_http_errors_block_short_retry_fallback(self):
        retry = json.dumps({
            "type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 5000,
        }).encode()
        cases = (
            (retry, b"HTTP 500 Internal Server Error", "HTTP 500"),
            (retry, b"fatal: HTTP 503 Service Unavailable", "HTTP 503"),
            (b"HTTP 500 Internal Server Error", retry, "HTTP 500"),
            (b"fatal: HTTP 503 Service Unavailable", retry, "HTTP 503"),
        )
        for stdout, stderr, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic, stdout=stdout == retry):
                out = self.run_cli(stdout, stderr)
                self.assertFalse(out.completed)
                self.assertEqual(out.exit_code, 1)
                self.assertEqual(out.reason_code, "headless_cli_exit_1")
                self.assertIn(diagnostic, out.summary)
                self.assertNotIn("建议 5s 后重试", out.summary)

        controls = (
            b"[WARN] HTTP 500 ignored",
            b"processed 500 items",
            json.dumps({
                "type": "tool_result", "status": "failed",
                "result": "HTTP 500 Internal Server Error",
            }).encode(),
        )
        for control in controls:
            with self.subTest(control=control):
                out = self.run_cli(retry, control)
                self.assertEqual(out.reason_code, "headless_quota_exceeded")
                self.assertIn("建议 5s 后重试", out.summary)

    def test_codex_r9_oversized_json_tracker_stack_is_depth_bounded(self):
        for depth in (8, 32, 128):
            with self.subTest(depth=depth):
                opening = '{"type":"error","status":429,"retryAfterMs":60000,"nested":' + "[" * depth
                mid = _OversizedJsonTracker()
                mid.feed_line(opening)
                self.assertEqual(len(mid._stack), 4)
                self.assertEqual(mid._ignored_depth, depth - 3)

                raw = (
                    opening
                    + '{"type":"tool_result","message":"HTTP 401"}'
                    + "]" * depth
                    + ',"message":"busy"}'
                )
                tracker = _OversizedJsonTracker()
                tracker.feed_line(raw)
                self.assertLessEqual(len(tracker._stack), 4)
                self.assertEqual(tracker._ignored_depth, 0)
                self.assertEqual(tracker.top_type, "error")
                self.assertEqual(tracker.status_code(), 429)
                self.assertEqual(tracker.retry_after_ms(), 60000)


class DispatchErrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.store.create_project(name="test", project_id="p", workspace_path=str(self.repo))
        self.runtime = LocalWorktreeRuntime()
        self.runner = Mock(return_value=WorkerRunOutcome(
            completed=False, exit_code=1, reason_code="headless_quota_exceeded",
            summary="订阅额度或速率受限 (429)：resets in 2h 46m", elapsed_sec=1,
        ))
        self.scheduler = DispatchScheduler(
            self.store, self.runtime, self.root, clis={"opencode": CLI}, worker_runner=self.runner,
            fast_crash_threshold=1,
        )

    def claim(self, kind="consult", attempts=1):
        specs = {
            "consult": {"deliverable": "结论"}, "research": {"deliverable": "调研结论"},
            "controlled_op": {"action": "notify"}, "code": {},
        }
        self.store.create_run(
            project_id="p", title="task", scope="test", lead_role="codex", base_commit="abc123",
            artifact_type=kind, artifact_spec=specs[kind], approval_mode="auto",
            cards=[{"cardId": "c", "title": "test", "summary": "test",
                    "paths": ["a.py"] if kind == "code" else [],
                    "eligibleRoles": ["opencode"] if kind == "research" else ["opencode", "dsh"],
                    "maxAttempts": attempts, "timeoutSeconds": 600}],
        )
        job = self.store.claim_next_dispatch(available_roles=["opencode"])
        self.assertIsNotNone(job)
        return job

    def blocked_meta(self, job):
        events, _ = self.store.list_events()
        return next(e["meta"] for e in events if e["kind"] == "worker_blocked"
                    and e["meta"].get("dispatchId") == job["dispatchId"])

    def test_codex_r3_stats_inspect_redaction_and_dual_stream_refund(self):
        stdout_event = json.dumps({
            "type": "error",
            "message": 'HTTP 401 https://example.invalid/?token="FIXTURE_123"&page=2',
        }).encode()
        stderr_event = json.dumps({
            "type": "error", "status": 401,
            "message": "HTTP 401 Authorization: Bearer FIXTURE_123",
        }).encode()
        self.runner.side_effect = lambda *args, **kwargs: WorkerErrorTests().run_cli(
            stdout_event, stderr_event,
        )
        job = self.claim()
        self.scheduler._execute_job(job, threading.Event())
        with self.store._read() as conn:
            stats_json = conn.execute(
                "SELECT stats_json FROM dispatches WHERE dispatch_id=?", (job["dispatchId"],),
            ).fetchone()["stats_json"]
        inspect = self.store.get_run_inspect(job["taskRef"])
        self.assertNotIn("FIXTURE_123", stats_json)
        self.assertNotIn("FIXTURE_123", json.dumps(inspect, ensure_ascii=False))
        stats = json.loads(stats_json)
        self.assertIn("page=2", stats["stdoutTail"])
        self.assertEqual(json.loads(stats["stdoutTail"])["type"], "error")
        self.assertEqual(json.loads(stats["stderrTail"])["status"], 401)

        stdout_429 = json.dumps({"type": "error", "status": 429, "message": "busy"}).encode()
        for message in ("CLI exited with code 1", "Permission denied"):
            with self.subTest(message=message):
                stderr_line = json.dumps({"type": "error", "message": message}).encode()
                self.runner.side_effect = lambda *args, _stderr=stderr_line, **kwargs: WorkerErrorTests().run_cli(
                    stdout_429, _stderr,
                )
                dual_job = self.claim()
                self.scheduler._execute_job(dual_job, threading.Event())
                card = self.store.get_run_detail(dual_job["taskRef"])["cards"][0]
                self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
                self.assertEqual(card["reasonCode"], "headless_quota_exceeded")

    def test_codex_r4_pem_redaction_survives_persistence_and_inspect(self):
        cases = (
            (
                "complete_stdout", "stdout",
                b"-----BEGIN PRIVATE KEY-----\nFIXTURE_COMPLETE_STDOUT\n-----END PRIVATE KEY-----\nHTTP 401",
                b"",
                ("FIXTURE_COMPLETE_STDOUT",),
            ),
            (
                "complete_stderr", "stderr",
                b"",
                b"-----BEGIN PRIVATE KEY-----\nFIXTURE_COMPLETE_STDERR\n-----END PRIVATE KEY-----\nHTTP 401",
                ("FIXTURE_COMPLETE_STDERR",),
            ),
            (
                "complete_mixed", "stdout",
                b'{"type":"text","text":"before"}\n-----BEGIN PRIVATE KEY-----\nFIXTURE_COMPLETE_MIXED\n-----END PRIVATE KEY-----\n{"type":"text","text":"after"}',
                json.dumps({"type": "error", "status": 401, "message": "unauthorized"}).encode(),
                ("FIXTURE_COMPLETE_MIXED",),
            ),
            (
                "unclosed_stdout", "stdout",
                b'{"type":"text","text":"before"}\n-----BEGIN PRIVATE KEY-----\nFIXTURE_UNCLOSED_STDOUT\n{"type":"text","text":"FIXTURE_UNCLOSED_AFTER"}',
                b"",
                ("FIXTURE_UNCLOSED_STDOUT", "FIXTURE_UNCLOSED_AFTER"),
            ),
            (
                "orphan_stderr", "stderr",
                b"",
                b"FIXTURE_ORPHAN_STDERR_A\nFIXTURE_ORPHAN_STDERR_B\n-----END PRIVATE KEY-----\nHTTP 401",
                ("FIXTURE_ORPHAN_STDERR_A", "FIXTURE_ORPHAN_STDERR_B"),
            ),
            (
                "orphan_mixed", "stdout",
                b'{"type":"text","text":"before"}\nFIXTURE_ORPHAN_MIXED_A\nFIXTURE_ORPHAN_MIXED_B\n-----END PRIVATE KEY-----\n{"type":"text","text":"after"}',
                json.dumps({"type": "error", "status": 401, "message": "unauthorized"}).encode(),
                ("FIXTURE_ORPHAN_MIXED_A", "FIXTURE_ORPHAN_MIXED_B"),
            ),
        )
        for name, stream, stdout, stderr, secrets in cases:
            with self.subTest(case=name):
                self.runner.side_effect = lambda *args, _stdout=stdout, _stderr=stderr, **kwargs: (
                    WorkerErrorTests().run_cli(_stdout, _stderr)
                )
                job = self.claim()
                self.scheduler._execute_job(job, threading.Event())
                with self.store._read() as conn:
                    stats_json = conn.execute(
                        "SELECT stats_json FROM dispatches WHERE dispatch_id=?", (job["dispatchId"],),
                    ).fetchone()["stats_json"]
                inspect_blob = json.dumps(self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False)
                stats = json.loads(stats_json)
                tail = stats[f"{stream}Tail"]
                expected_redactions = 4 if name == "unclosed_stdout" else 3
                self.assertEqual(tail.count("[SECRET_REDACTED]"), expected_redactions)
                self.assertLessEqual(len(tail), 3072)
                for secret in secrets:
                    self.assertNotIn(secret, stats_json)
                    self.assertNotIn(secret, inspect_blob)
                if name in ("complete_mixed", "orphan_mixed"):
                    lines = tail.split("\n")
                    self.assertEqual(json.loads(lines[0])["text"], "before")
                    self.assertEqual(json.loads(lines[-1])["text"], "after")
                if name == "unclosed_stdout":
                    lines = tail.split("\n")
                    self.assertEqual(json.loads(lines[0])["text"], "before")
                    self.assertEqual(lines[1], "[SECRET_REDACTED]")
                    self.assertEqual(lines[2], "[SECRET_REDACTED]")
                    self.assertEqual(json.loads(lines[3])["text"], "[SECRET_REDACTED]")

    def test_codex_r4_sensitive_json_containers_persist_redacted(self):
        cases = (
            (
                "credentials",
                {
                    "credentials": {"value": "FIXTURE_CREDENTIALS"},
                    "payload": json.dumps({"credentials": {"value": "FIXTURE_NESTED_CREDENTIALS"}}),
                },
                ("FIXTURE_CREDENTIALS", "FIXTURE_NESTED_CREDENTIALS"),
            ),
            (
                "authorization_list",
                {"headers": {"Authorization": ["FIXTURE_AUTHORIZATION"]}},
                ("FIXTURE_AUTHORIZATION",),
            ),
            ("password_number", {"password": 123456789}, ("123456789",)),
            ("dsn", {"dsn": "FIXTURE_DSN"}, ("FIXTURE_DSN",)),
        )
        for name, fields, secrets in cases:
            with self.subTest(case=name):
                event = json.dumps({
                    "type": "error", "message": "HTTP 401",
                    "totalTokens": 123, "max_tokens": "456", **fields,
                }).encode()
                self.runner.side_effect = lambda *args, _event=event, **kwargs: (
                    WorkerErrorTests().run_cli(_event)
                )
                job = self.claim()
                self.scheduler._execute_job(job, threading.Event())
                with self.store._read() as conn:
                    stats_json = conn.execute(
                        "SELECT stats_json FROM dispatches WHERE dispatch_id=?", (job["dispatchId"],),
                    ).fetchone()["stats_json"]
                inspect_blob = json.dumps(self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False)
                tail = json.loads(json.loads(stats_json)["stdoutTail"])
                if name == "credentials":
                    self.assertEqual(tail["credentials"], "[SECRET_REDACTED]")
                    nested = json.loads(tail["payload"])
                    self.assertEqual(nested["credentials"], "[SECRET_REDACTED]")
                elif name == "authorization_list":
                    self.assertEqual(tail["headers"]["Authorization"], "[SECRET_REDACTED]")
                elif name == "password_number":
                    self.assertEqual(tail["password"], "[SECRET_REDACTED]")
                else:
                    self.assertEqual(tail[name], "[SECRET_REDACTED]")
                self.assertEqual(tail["totalTokens"], 123)
                self.assertEqual(tail["max_tokens"], "456")
                for secret in secrets:
                    self.assertNotIn(secret, stats_json)
                    self.assertNotIn(secret, inspect_blob)

    def test_codex_r4_stderr_only_zero_exit_recovers_dual_candidate(self):
        for status, expected in ((429, "headless_quota_exceeded"), (401, "headless_auth_failed")):
            with self.subTest(status=status):
                event = json.dumps({
                    "type": "error", "status": status,
                    "message": "Too Many Requests" if status == 429 else "Unauthorized",
                }).encode()
                self.runner.side_effect = lambda *args, _event=event, **kwargs: (
                    WorkerErrorTests().run_cli(stderr=_event, exit_code=0)
                )
                job = self.claim(attempts=1)
                self.scheduler._execute_job(job, threading.Event())
                card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
                self.assertEqual(card["reasonCode"], expected)

    def test_codex_r5_cross_frame_pem_indented_json_and_zero_exit_plain_http(self):
        # P0-1a: PEM split across 3 JSONL OpenCode part.text frames (stdout & stderr)
        parts = ["-----BEGIN PRIVATE KEY-----", "FIXTURE_123", "-----END PRIVATE KEY-----"]
        jsonl_pem = b"\n".join(
            json.dumps({"type": "text", "part": {"type": "text", "text": part}}).encode()
            for part in parts
        )
        for stream in ("stdout", "stderr"):
            with self.subTest(p0_1="jsonl_frames", stream=stream):
                kwargs = {stream: jsonl_pem}
                self.runner.side_effect = lambda *a, _kw=kwargs, **kw: WorkerErrorTests().run_cli(**_kw, exit_code=1)
                job = self.claim()
                self.scheduler._execute_job(job, threading.Event())
                with self.store._read() as conn:
                    stats_json = conn.execute(
                        "SELECT stats_json FROM dispatches WHERE dispatch_id=?", (job["dispatchId"],),
                    ).fetchone()["stats_json"]
                inspect_blob = json.dumps(self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False)
                self.assertNotIn("FIXTURE_123", stats_json)
                self.assertNotIn("FIXTURE_123", inspect_blob)
                tail_lines = json.loads(stats_json)[f"{stream}Tail"].split("\n")
                self.assertEqual(len(tail_lines), 3)
                for raw_l in tail_lines:
                    self.assertEqual(json.loads(raw_l)["part"]["text"], "[SECRET_REDACTED]")
                self.store.cancel_run(job["taskRef"])

        # P0-1b: Mixed JSONL BEGIN/END with plain middle line + unclosed BEGIN -> summary & stats_json never leak
        mixed_pem = b"\n".join([
            json.dumps({"type": "text", "part": {"type": "text", "text": "-----BEGIN PRIVATE KEY-----"}}).encode(),
            b"FIXTURE_MIXED_MID",
            json.dumps({"type": "text", "part": {"type": "text", "text": "-----END PRIVATE KEY-----"}}).encode(),
        ])
        out_mixed = WorkerErrorTests().run_cli(stderr=mixed_pem, exit_code=1)
        self.assertNotIn("FIXTURE_MIXED_MID", out_mixed.summary)
        self.assertNotIn("FIXTURE_MIXED_MID", out_mixed.stderr_tail)

        unclosed_pem = b"\n".join([
            json.dumps({"type": "text", "part": {"type": "text", "text": "-----BEGIN PRIVATE KEY-----"}}).encode(),
            json.dumps({"type": "text", "part": {"type": "text", "text": "FIXTURE_UNCLOSED"}}).encode(),
        ])
        out_unclosed = WorkerErrorTests().run_cli(stderr=unclosed_pem, exit_code=1)
        self.assertNotIn("FIXTURE_UNCLOSED", out_unclosed.stderr_tail)

        # P0-2: Pretty-printed (indent=2) JSON object, array, and truncated block + subsequent independent event
        indented_obj = json.dumps({"type": "error", "credentials": {"value": "FIXTURE_INDENT_OBJ"}}, indent=2).encode()
        self.runner.side_effect = lambda *a, **kw: WorkerErrorTests().run_cli(stderr=indented_obj, exit_code=1)
        job_obj = self.claim()
        self.scheduler._execute_job(job_obj, threading.Event())
        with self.store._read() as conn:
            stats_obj = conn.execute(
                "SELECT stats_json FROM dispatches WHERE dispatch_id=?", (job_obj["dispatchId"],),
            ).fetchone()["stats_json"]
        inspect_obj = json.dumps(self.store.get_run_inspect(job_obj["taskRef"]), ensure_ascii=False)
        self.assertNotIn("FIXTURE_INDENT_OBJ", stats_obj)
        self.assertNotIn("FIXTURE_INDENT_OBJ", inspect_obj)
        self.assertEqual(json.loads(json.loads(stats_obj)["stderrTail"])["credentials"], "[SECRET_REDACTED]")
        self.store.cancel_run(job_obj["taskRef"])

        indented_arr = json.dumps([{"credentials": {"value": "FIXTURE_INDENT_ARR"}}], indent=2).encode()
        out_arr = WorkerErrorTests().run_cli(stderr=indented_arr, exit_code=1)
        self.assertNotIn("FIXTURE_INDENT_ARR", out_arr.stderr_tail)
        self.assertNotIn("FIXTURE_INDENT_ARR", out_arr.summary)

        truncated_plus_next = (
            b'{\n  "type": "error",\n  "credentials": {\n    "value": "FIXTURE_TRUNC"\n'
            + json.dumps({"type": "error", "status": 429, "message": "busy"}).encode()
        )
        out_trunc = WorkerErrorTests().run_cli(stderr=truncated_plus_next, exit_code=1)
        self.assertNotIn("FIXTURE_TRUNC", out_trunc.stderr_tail)
        self.assertNotIn("FIXTURE_TRUNC", out_trunc.summary)
        self.assertEqual(out_trunc.reason_code, "headless_quota_exceeded")
        self.assertIn("[unparseable JSON diagnostic omitted]", out_trunc.stderr_tail)
        self.assertNotIn('"status": 429', out_trunc.stderr_tail)

        # Truncated sensitive parent followed by untyped child dict must NOT leak child secret
        trunc_sensitive_child = b'{"credentials":[\n{"value":"FIXTURE_CHILD_TRUNC"}'
        out_child_trunc = WorkerErrorTests().run_cli(stderr=trunc_sensitive_child, exit_code=1)
        self.assertNotIn("FIXTURE_CHILD_TRUNC", out_child_trunc.stderr_tail)
        self.assertNotIn("FIXTURE_CHILD_TRUNC", out_child_trunc.summary)

        # Plain bracketed log line `[ERROR] HTTP 401 Unauthorized` stays intact (not mistaken for unparseable JSON array)
        out_bracket = WorkerErrorTests().run_cli(stderr=b"[ERROR] HTTP 401 Unauthorized", exit_code=1)
        self.assertEqual(out_bracket.reason_code, "headless_auth_failed")
        self.assertIn("[ERROR] HTTP 401 Unauthorized", out_bracket.stderr_tail)

        # P1-1: exit=0 with empty stdout + plain stderr HTTP 429/401/403 must fail (consult requeues, controlled_op blocks)
        for line, expected_rc in (
            (b"HTTP 429 Too Many Requests", "headless_quota_exceeded"),
            (b"HTTP 401 Unauthorized", "headless_auth_failed"),
            (b"HTTP 403 Permission denied", "headless_auth_failed"),
        ):
            with self.subTest(p1_1="consult", line=line):
                self.runner.side_effect = lambda *a, _l=line, **kw: WorkerErrorTests().run_cli(stderr=_l, exit_code=0)
                job_p = self.claim("consult", attempts=1)
                self.scheduler._execute_job(job_p, threading.Event())
                card_p = self.store.get_run_detail(job_p["taskRef"])["cards"][0]
                self.assertEqual((card_p["status"], card_p["attempt"]), ("queued", 0))
                self.assertEqual(card_p["reasonCode"], expected_rc)
                self.store.cancel_run(job_p["taskRef"])

        # controlled_op + exit=0 + plain stderr HTTP 429 -> blocked_non_retryable (readback_required_before_retry)
        self.runner.side_effect = lambda *a, **kw: WorkerErrorTests().run_cli(
            stderr=b"HTTP 429 Too Many Requests", exit_code=0,
        )
        job_op = self.claim("controlled_op", attempts=3)
        self.scheduler._execute_job(job_op, threading.Event())
        card_op = self.store.get_run_detail(job_op["taskRef"])["cards"][0]
        self.assertEqual(card_op["status"], "blocked_non_retryable")
        self.assertEqual(card_op["reasonCode"], "readback_required_before_retry")

        # Controls: warning, tool_result, and real parsed_completed=True with exit=0 stay completed=True
        for ctrl_stderr in (
            b"Warning: HTTP 429 retry hint ignored",
            json.dumps({"type": "tool_result", "status": "failed", "result": "HTTP 429 Too Many Requests"}).encode(),
        ):
            out_ctrl = WorkerErrorTests().run_cli(stderr=ctrl_stderr, exit_code=0)
            self.assertTrue(out_ctrl.completed)
            self.assertEqual(out_ctrl.reason_code, "completed")
        ok_stdout = json.dumps({"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}).encode()
        out_ok = WorkerErrorTests().run_cli(stdout=ok_stdout, stderr=b"HTTP 429 Too Many Requests", exit_code=0)
        self.assertTrue(out_ok.completed)

    def test_codex_r6_cross_frame_error_message_redaction_everywhere(self):
        for first_type in ("text", "error"):
            for closed in (False, True):
                with self.subTest(first_type=first_type, closed=closed):
                    frames = [
                        {"type": first_type, "message": "-----BEGIN PRIVATE KEY-----"},
                        {"type": "error", "message": "FIXTURE_123"},
                    ]
                    if closed:
                        frames.append({"type": "text", "message": "-----END PRIVATE KEY-----"})
                    stream = "\n".join(json.dumps(frame) for frame in frames).encode()
                    self.runner.side_effect = lambda *a, _stream=stream, **kw: WorkerErrorTests().run_cli(
                        stderr=_stream, exit_code=1,
                    )
                    job = self.claim()
                    self.scheduler._execute_job(job, threading.Event())
                    with self.store._read() as conn:
                        row = conn.execute(
                            "SELECT summary, stats_json FROM dispatches WHERE dispatch_id=?",
                            (job["dispatchId"],),
                        ).fetchone()
                    inspect_blob = json.dumps(self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False)
                    error_detail = self.blocked_meta(job)["errorDetail"]
                    for blob in (row["summary"], row["stats_json"], inspect_blob, error_detail):
                        self.assertNotIn("FIXTURE_123", blob)
                    self.assertIn("[SECRET_REDACTED]", row["summary"])
                    self.assertIn("[SECRET_REDACTED]", error_detail)
                    self.store.cancel_run(job["taskRef"])

    def test_codex_r6_multiline_zero_exit_consult_and_controlled_op(self):
        for status, expected in ((429, "headless_quota_exceeded"), (401, "headless_auth_failed"), (403, "headless_auth_failed")):
            event = json.dumps({"type": "error", "status": status, "message": "busy"}, indent=2).encode()
            with self.subTest(kind="consult", status=status):
                self.runner.side_effect = lambda *a, _event=event, **kw: WorkerErrorTests().run_cli(
                    stderr=_event, exit_code=0,
                )
                job = self.claim("consult", attempts=1)
                self.scheduler._execute_job(job, threading.Event())
                card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
                self.assertEqual(card["reasonCode"], expected)
                self.store.cancel_run(job["taskRef"])

            with self.subTest(kind="controlled_op", status=status):
                self.runner.side_effect = lambda *a, _event=event, **kw: WorkerErrorTests().run_cli(
                    stderr=_event, exit_code=0,
                )
                job = self.claim("controlled_op", attempts=3)
                self.scheduler._execute_job(job, threading.Event())
                card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertEqual(card["status"], "blocked_non_retryable")
                self.assertEqual(card["reasonCode"], "readback_required_before_retry")

    def test_codex_r7_p0_1_separate_classification_from_display(self):
        leaves = (
            '{"type":"fixture","value":"FIXTURE_123"}',
            '{"status":"failed","value":"FIXTURE_123"}',
        )
        for stream in ("stdout", "stderr"):
            for leaf in leaves:
                for closed in (False, True):
                    block = '{"credentials":[\n' + leaf + ("\n]}" if closed else "")
                    with self.subTest(stream=stream, leaf=leaf, closed=closed):
                        self.runner.side_effect = lambda *a, _b=block, _s=stream, **kw: WorkerErrorTests().run_cli(
                            **{_s: _b.encode()}, exit_code=1,
                        )
                        job = self.claim()
                        self.scheduler._execute_job(job, threading.Event())
                        with self.store._read() as conn:
                            row = conn.execute(
                                "SELECT summary, stats_json FROM dispatches WHERE dispatch_id=?",
                                (job["dispatchId"],),
                            ).fetchone()
                        inspect_blob = json.dumps(self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False)
                        error_detail = self.blocked_meta(job)["errorDetail"]
                        stats = json.loads(row["stats_json"])
                        tail = stats[f"{stream}Tail"]
                        for blob in (row["summary"], row["stats_json"], inspect_blob, error_detail):
                            self.assertNotIn("FIXTURE_123", blob)
                        if closed:
                            self.assertEqual(json.loads(tail)["credentials"], "[SECRET_REDACTED]")
                        else:
                            self.assertEqual(tail, "[unparseable JSON diagnostic omitted]")

    def test_codex_r7_p0_2_decoded_json_pem_state_parity(self):
        begin = "-----BEGIN PRIVATE KEY-----"
        end = "-----END PRIVATE KEY-----"
        frames_three = [
            {"type": "text", "part": {"type": "text", "text": begin}},
            {"type": "error", "message": "FIXTURE_123"},
            {"type": "text", "part": {"type": "text", "text": end}},
        ]
        frames_two = [
            {"type": "text", "part": {"type": "text", "text": begin}},
            {"type": "error", "message": "FIXTURE_123"},
        ]

        def wire(frames, escaped):
            lines = []
            for frame in frames:
                line = json.dumps(frame, separators=(",", ":"))
                if escaped:
                    line = line.replace("PRIVATE KEY", "PRIVATE\\u0020KEY")
                lines.append(line)
            return "\n".join(lines)

        for label, frames in (("three_frame", frames_three), ("two_frame_eof", frames_two)):
            plain_lines = wire(frames, False).split("\n")
            escaped_lines = wire(frames, True).split("\n")
            for plain_line, escaped_line in zip(plain_lines, escaped_lines):
                self.assertEqual(json.loads(plain_line), json.loads(escaped_line))
            for stream in ("stdout", "stderr"):
                for escaped in (False, True):
                    payload = wire(frames, escaped).encode()
                    with self.subTest(label=label, stream=stream, escaped=escaped):
                        self.runner.side_effect = lambda *a, _p=payload, _s=stream, **kw: WorkerErrorTests().run_cli(
                            **{_s: _p}, exit_code=1,
                        )
                        job = self.claim("consult", attempts=1)
                        self.scheduler._execute_job(job, threading.Event())
                        with self.store._read() as conn:
                            row = conn.execute(
                                "SELECT summary, stats_json FROM dispatches WHERE dispatch_id=?",
                                (job["dispatchId"],),
                            ).fetchone()
                        inspect_blob = json.dumps(self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False)
                        error_detail = self.blocked_meta(job)["errorDetail"]
                        for blob in (row["summary"], row["stats_json"], inspect_blob, error_detail):
                            self.assertNotIn("FIXTURE_123", blob)
                        for blob in (row["summary"], row["stats_json"], error_detail):
                            self.assertIn("[SECRET_REDACTED]", blob)
                        self.store.cancel_run(job["taskRef"])

    def test_codex_r7_p1_1_oversized_multiline_error_fail_closed(self):
        def lines_obj(item_count):
            return json.dumps({
                "type": "error",
                "status": 429,
                "message": "busy",
                "context": [f"item-{idx}" for idx in range(item_count)],
            }, indent=2)

        ok_lines = lines_obj(505)
        bad_lines = lines_obj(506)
        self.assertEqual(len(ok_lines.split("\n")), 512)
        self.assertEqual(len(bad_lines.split("\n")), 513)

        def effective_chars(text):
            return sum(len(line.strip()) + 1 for line in text.split("\n")) - 1

        def chars_obj(target):
            base = json.dumps({
                "type": "error", "status": 429, "message": "busy", "context": "",
            }, indent=2)
            pad = target - effective_chars(base)
            self.assertGreater(pad, 0)
            text = json.dumps({
                "type": "error", "status": 429, "message": "busy", "context": "x" * pad,
            }, indent=2)
            self.assertEqual(effective_chars(text), target)
            return text

        ok_chars = chars_obj(65536)
        bad_chars = chars_obj(65537)
        self.assertEqual(effective_chars(ok_chars), 65536)
        self.assertEqual(effective_chars(bad_chars), 65537)
        ok_frames = list(_iter_stream_frames(ok_chars))
        self.assertEqual(ok_frames[0][0], "json")
        self.assertEqual(ok_frames[0][1]["status"], 429)
        bad_frames = list(_iter_stream_frames(bad_chars))
        self.assertEqual([frame[0] for frame in bad_frames], ["unparseable", "signal"])
        self.assertEqual(bad_frames[1][1]["status"], 429)
        self.assertEqual(bad_frames[1][1]["code"], "rate_limit_exceeded")

        context_first = json.dumps({
            "type": "error",
            "context": [f"item-{idx}" for idx in range(600)],
            "status": 429,
            "message": "busy",
        }, indent=2)
        self.assertGreater(len(context_first.split("\n")), 512)

        cases = (
            ("lines_512", ok_lines, "headless_quota_exceeded"),
            ("lines_513", bad_lines, "headless_quota_exceeded"),
            ("chars_65536", ok_chars, "headless_quota_exceeded"),
            ("chars_65537", bad_chars, "headless_quota_exceeded"),
            ("context_before_status", context_first, "headless_quota_exceeded"),
        )
        for name, text, expected_rc in cases:
            payload = text.encode()
            with self.subTest(case=name, kind="consult"):
                self.runner.side_effect = lambda *a, _p=payload, **kw: WorkerErrorTests().run_cli(
                    stderr=_p, exit_code=0,
                )
                job = self.claim("consult", attempts=1)
                self.scheduler._execute_job(job, threading.Event())
                card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertNotIn(card["status"], ("passed", "completed"))
                self.assertEqual(card["reasonCode"], expected_rc)
                self.store.cancel_run(job["taskRef"])
            with self.subTest(case=name, kind="controlled_op"):
                self.runner.side_effect = lambda *a, _p=payload, **kw: WorkerErrorTests().run_cli(
                    stderr=_p, exit_code=0,
                )
                job_op = self.claim("controlled_op", attempts=3)
                self.scheduler._execute_job(job_op, threading.Event())
                card_op = self.store.get_run_detail(job_op["taskRef"])["cards"][0]
                self.assertEqual(card_op["status"], "blocked_non_retryable")
                self.assertEqual(card_op["reasonCode"], "readback_required_before_retry")

        oversized_tool = json.dumps({
            "type": "tool_result",
            "context": [f"item-{idx}" for idx in range(600)],
        }, indent=2)
        self.assertGreater(len(oversized_tool.split("\n")), 512)
        out_tool = WorkerErrorTests().run_cli(stderr=oversized_tool.encode(), exit_code=0)
        self.assertTrue(out_tool.completed)
        self.assertEqual(out_tool.reason_code, "completed")
        self.assertEqual(out_tool.stderr_tail, "[unparseable JSON diagnostic omitted]")

    def test_codex_r7_p1_2_truncated_block_signal_survives_trailing_log(self):
        prefix = '{\n"key": "incomplete"\n{"type":"error","status":429,"message":"busy"}\n'
        for trailing in ("[WARN] Retrying later", "log end"):
            payload = (prefix + trailing).encode()
            with self.subTest(trailing=trailing, kind="consult"):
                self.runner.side_effect = lambda *a, _p=payload, **kw: WorkerErrorTests().run_cli(
                    stderr=_p, exit_code=0,
                )
                job = self.claim("consult", attempts=1)
                self.scheduler._execute_job(job, threading.Event())
                card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
                self.assertEqual(card["reasonCode"], "headless_quota_exceeded")
                self.store.cancel_run(job["taskRef"])
            with self.subTest(trailing=trailing, kind="controlled_op"):
                self.runner.side_effect = lambda *a, _p=payload, **kw: WorkerErrorTests().run_cli(
                    stderr=_p, exit_code=0,
                )
                job_op = self.claim("controlled_op", attempts=3)
                self.scheduler._execute_job(job_op, threading.Event())
                card_op = self.store.get_run_detail(job_op["taskRef"])["cards"][0]
                self.assertEqual(card_op["status"], "blocked_non_retryable")
                self.assertEqual(card_op["reasonCode"], "readback_required_before_retry")
                with self.store._read() as conn:
                    stats_json = conn.execute(
                        "SELECT stats_json FROM dispatches WHERE dispatch_id=?",
                        (job_op["dispatchId"],),
                    ).fetchone()["stats_json"]
                self.assertNotIn("incomplete", stats_json)
                self.assertNotIn('"status": 429', stats_json)
                self.assertEqual(
                    json.loads(stats_json)["stderrTail"],
                    "[unparseable JSON diagnostic omitted]",
                )

    def test_codex_r8_p0_1_oversized_pem_state_advances_and_recovers(self):
        begin = "-----BEGIN PRIVATE KEY-----"
        end = "-----END PRIVATE KEY-----"

        def pem_frame(line_count, escaped):
            frame = json.dumps({
                "type": "text",
                "text": begin,
                "context": [f"item-{idx}" for idx in range(line_count - 6)],
            }, indent=2)
            self.assertEqual(len(frame.split("\n")), line_count)
            if escaped:
                frame = frame.replace("PRIVATE KEY", "PRIVATE\\u0020KEY")
            return frame

        for line_count in (512, 513):
            for escaped in (False, True):
                for stream in ("stdout", "stderr"):
                    with self.subTest(line_count=line_count, escaped=escaped, stream=stream):
                        end_frame = json.dumps({"type": "text", "message": end})
                        if escaped:
                            end_frame = end_frame.replace("PRIVATE KEY", "PRIVATE\\u0020KEY")
                        stream_text = "\n".join((
                            pem_frame(line_count, escaped),
                            json.dumps({"type": "error", "message": "FIXTURE_123"}),
                            end_frame,
                            "AFTER_PEM_VISIBLE_LOG",
                        ))
                        payload = stream_text.encode()
                        self.runner.side_effect = lambda *a, _p=payload, _s=stream, **kw: WorkerErrorTests().run_cli(
                            **{_s: _p}, exit_code=1,
                        )
                        job = self.claim("consult", attempts=1)
                        self.scheduler._execute_job(job, threading.Event())
                        with self.store._read() as conn:
                            row = conn.execute(
                                "SELECT summary, stats_json FROM dispatches WHERE dispatch_id=?",
                                (job["dispatchId"],),
                            ).fetchone()
                        inspect_blob = json.dumps(
                            self.store.get_run_inspect(job["taskRef"]), ensure_ascii=False,
                        )
                        error_detail = self.blocked_meta(job)["errorDetail"]
                        for blob in (row["summary"], row["stats_json"], inspect_blob, error_detail):
                            self.assertNotIn("FIXTURE_123", blob)
                        self.assertIn("[SECRET_REDACTED]", row["summary"])
                        self.assertIn("[SECRET_REDACTED]", error_detail)
                        tail = json.loads(row["stats_json"])[f"{stream}Tail"]
                        self.assertIn("[SECRET_REDACTED]", tail)
                        self.assertIn("AFTER_PEM_VISIBLE_LOG", tail)
                        self.store.cancel_run(job["taskRef"])

    def test_codex_r8_p1_1_inner_tool_result_cannot_exempt_oversized_error(self):
        for status, expected_rc in ((429, "headless_quota_exceeded"), (401, "headless_auth_failed")):
            block = json.dumps({
                "type": "error",
                "status": status,
                "message": "busy",
                "context": {"type": "tool_result", "rows": list(range(503))},
            }, indent=2)
            self.assertEqual(len(block.split("\n")), 513)
            payload = block.encode()
            with self.subTest(status=status, kind="consult"):
                self.runner.side_effect = lambda *a, _p=payload, **kw: WorkerErrorTests().run_cli(
                    stderr=_p, exit_code=0,
                )
                job = self.claim("consult", attempts=1)
                self.scheduler._execute_job(job, threading.Event())
                card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
                self.assertEqual(card["reasonCode"], expected_rc)
                self.store.cancel_run(job["taskRef"])
            with self.subTest(status=status, kind="controlled_op"):
                self.runner.side_effect = lambda *a, _p=payload, **kw: WorkerErrorTests().run_cli(
                    stderr=_p, exit_code=0,
                )
                job_op = self.claim("controlled_op", attempts=3)
                self.scheduler._execute_job(job_op, threading.Event())
                card_op = self.store.get_run_detail(job_op["taskRef"])["cards"][0]
                self.assertEqual(card_op["status"], "blocked_non_retryable")
                self.assertEqual(card_op["reasonCode"], "readback_required_before_retry")

        late_tool = json.dumps({
            "status": "failed",
            "context": list(range(600)),
            "type": "tool_result",
        }, indent=2)
        self.assertGreater(len(late_tool.split("\n")), 512)
        out_tool = WorkerErrorTests().run_cli(stderr=late_tool.encode(), exit_code=0)
        self.assertTrue(out_tool.completed)
        self.assertEqual(out_tool.reason_code, "completed")
        self.assertEqual(out_tool.stderr_tail, "[unparseable JSON diagnostic omitted]")

    def test_codex_r8_p1_2_request_status_cannot_override_top_level_status(self):
        for request_first in (True, False):
            fields = [
                ("type", "error"),
                ("request", {"status": 429}),
                ("status", 401),
                ("message", "unauthorized"),
                ("context", list(range(600))),
            ]
            if not request_first:
                fields[1], fields[2] = fields[2], fields[1]
            event = dict(fields)
            block = json.dumps(event, indent=2)
            self.assertGreater(len(block.split("\n")), 512)
            compact = json.dumps(event, separators=(",", ":"))
            with self.subTest(request_first=request_first):
                out_single = WorkerErrorTests().run_cli(stderr=compact.encode(), exit_code=0)
                out_multi = WorkerErrorTests().run_cli(stderr=block.encode(), exit_code=0)
                self.assertEqual(out_single.reason_code, "headless_auth_failed")
                self.assertEqual(out_multi.reason_code, "headless_auth_failed")

    def test_quota_refunds_switches_role_and_clears_detail_on_success(self):
        job = self.claim()
        self.scheduler._execute_job(job, threading.Event())
        card = self.store.get_run_detail(job["taskRef"])["dispatchPool"]["cards"][0]
        self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
        self.assertEqual(self.scheduler.clis()["opencode"].status, "cooldown")
        self.assertEqual(self.blocked_meta(job)["reasonZh"], "额度或速率受限 (429)")
        second = self.store.claim_next_dispatch(available_roles=["opencode", "dsh"])
        self.assertEqual((second["role"], second["attempt"]), ("dsh", 1))
        done = self.store.finish_dispatch(second["dispatchId"], passed=True, summary="done")["cards"][0]
        self.assertNotIn("errorDetail", done)
        self.assertNotIn("errorDetail", done["runs"][-1])
        self.assertEqual(done["runs"][0]["errorDetail"], self.runner.return_value.summary)

    def test_codex_r11_plain_quota_failure_reaches_terminal_card_states(self):
        events = (
            {"type": "error", "statusCode": 429, "retryAfterMs": 60000},
            {"type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 60000},
        )
        for event in events:
            self.runner.side_effect = lambda *a, _event=event, **kw: (
                WorkerErrorTests().run_plain_retry_event(_event)
            )
            for kind in ("research", "controlled_op"):
                with self.subTest(event_type=event["type"], kind=kind):
                    job = self.claim(kind, attempts=1 if kind == "research" else 3)
                    self.scheduler._execute_job(job, threading.Event())
                    card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                    if kind == "research":
                        self.assertEqual(card["status"], "failed_exhausted")
                        self.assertEqual(card["reasonCode"], "headless_quota_exceeded")
                        self.assertFalse(card.get("delivery"))
                    else:
                        self.assertEqual(card["status"], "blocked_non_retryable")
                        self.assertEqual(card["reasonCode"], "readback_required_before_retry")

    def test_codex_r11_zcode_error_result_reaches_terminal_card_states(self):
        retry = {
            "type": "model_retry_scheduled", "statusCode": 429, "retryAfterMs": 60000,
        }
        terminals = (
            {"type": "result", "projection": {"status": "error"}, "response": "failed"},
            {"type": "result", "status": "error", "response": "failed"},
        )
        for terminal in terminals:
            self.runner.side_effect = lambda *a, _terminal=terminal, **kw: (
                WorkerErrorTests().run_zcode_events([retry, _terminal])[0]
            )
            for kind in ("research", "controlled_op"):
                with self.subTest(status=terminal.get("status", "projection"), kind=kind):
                    job = self.claim(kind, attempts=1 if kind == "research" else 3)
                    self.scheduler._execute_job(job, threading.Event())
                    card = self.store.get_run_detail(job["taskRef"])["cards"][0]
                    if kind == "research":
                        self.assertEqual(card["status"], "failed_exhausted")
                        self.assertEqual(card["reasonCode"], "headless_quota_exceeded")
                        self.assertFalse(card.get("delivery"))
                    else:
                        self.assertEqual(card["status"], "blocked_non_retryable")
                        self.assertEqual(card["reasonCode"], "readback_required_before_retry")

    def test_codex_r13_zcode_failed_result_wraps_up_without_success_delivery(self):
        zcli = HostCliInfo(
            role="zcode", configured=True, exe="zcode", status="ready",
            extra={"cjs": "zcode.cjs"},
        )
        terminal = {
            "type": "result", "is_error": True, "status": "failed", "response": "failed",
            "error": {"status": 401, "message": "Unauthorized"},
        }
        raw = json.dumps(terminal).encode() + b"\n"
        now = [100.0]
        cancelled = []
        outcomes = []

        def fake_run(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", raw)
            now[0] = 104.999
            self.assertFalse(kwargs["cancelled"]())
            now[0] = 105.0
            cancelled.append(bool(kwargs["cancelled"]()))
            self.assertTrue(cancelled[-1])
            return HeadlessProcessResult("cancelled", 1, raw, b"")

        def run_zcode(cli, **kwargs):
            outcome = run_worker_cli(
                cli, workspace=kwargs["workspace"], prompt=kwargs["prompt"],
                timeout_seconds=kwargs["timeout_seconds"], cancel_check=kwargs["cancel_check"],
            )
            outcomes.append(outcome)
            return outcome

        scheduler = DispatchScheduler(
            self.store, self.runtime, self.root, clis={"zcode": zcli},
            worker_runner=run_zcode, fast_crash_threshold=1,
        )
        self.store.create_run(
            project_id="p", title="zcode-failed-result", scope="test", lead_role="codex",
            base_commit="abc123", artifact_type="research",
            artifact_spec={"deliverable": "调研结论"}, approval_mode="auto",
            cards=[{
                "cardId": "c", "title": "test", "summary": "test", "paths": [],
                "eligibleRoles": ["zcode"], "maxAttempts": 1, "timeoutSeconds": 600,
            }],
        )
        job = self.store.claim_next_dispatch(available_roles=["zcode"])
        self.assertIsNotNone(job)
        with patch("teamupd.workers.run_headless_process", side_effect=fake_run), \
                patch("teamupd.workers.time.monotonic", side_effect=lambda: now[0]):
            scheduler._execute_job(job, threading.Event())

        self.assertEqual(cancelled, [True])
        outcome = outcomes[0]
        self.assertTrue(outcome.early_stopped)
        self.assertFalse(outcome.completed)
        self.assertFalse(outcome.parsed_completed)
        self.assertEqual(outcome.reason_code, "headless_auth_failed")
        card = self.store.get_run_detail(job["taskRef"])["cards"][0]
        self.assertEqual(card["status"], "failed_exhausted")
        self.assertEqual(card["reasonCode"], "headless_auth_failed")
        self.assertFalse(card.get("delivery"))

    def test_controlled_op_never_replays_on_quota(self):
        job = self.claim("controlled_op", attempts=3)
        self.scheduler._execute_job(job, threading.Event())
        card = self.store.get_run_detail(job["taskRef"])["cards"][0]
        self.assertEqual(card["reasonCode"], "readback_required_before_retry")
        self.assertEqual((card["status"], card["attempt"]), ("blocked_non_retryable", 1))
        self.assertIsNone(self.store.claim_next_dispatch(available_roles=["opencode", "dsh"]))
        self.assertEqual(self.scheduler.clis()["opencode"].status, "ready")
        self.runner.assert_called_once()

    def test_error_detail_in_event_and_snapshot(self):
        job = self.claim()
        detail = self.store.finish_dispatch(
            job["dispatchId"], passed=False, reason_code="headless_auth_failed",
            summary="401\nAuthorization: Bearer secret123456789 " + "x" * 300,
        )
        card = detail["dispatchPool"]["cards"][0]
        meta = self.blocked_meta(job)
        self.assertEqual(meta["timeoutSeconds"], 600)
        self.assertEqual(card["timeoutSeconds"], 600)
        for item in (card, card["runs"][-1], meta):
            self.assertEqual(item["reasonZh"], "认证或凭据失效")
            self.assertEqual(item["errorDetail"], meta["errorDetail"])
            self.assertNotIn("secret123", item["errorDetail"])
            self.assertNotIn("\n", item["errorDetail"])
            self.assertEqual(len(item["errorDetail"]), 220)

    def test_placeholder_omitted(self):
        job = self.claim()
        card = self.store.finish_dispatch(job["dispatchId"], passed=False, summary=" 非代码任务执行失败\n")["cards"][0]
        for item in (card, card["runs"][0], self.blocked_meta(job)):
            self.assertNotIn("errorDetail", item)

    def test_cancel_inside_prepare_prunes_late_path_without_launch(self):
        job = self.claim("code")
        created = []

        def prepare(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created.append(worktree_dir)
            self.store.cancel_run(job["taskRef"], runtime=self.runtime)
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir,
                                  branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare), \
                patch.object(self.runtime, "build_repo_map_text") as build_map, \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job, threading.Event())
        self.runner.assert_not_called()
        build_map.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())
        with self.store._read() as conn:
            d = conn.execute("SELECT * FROM dispatches").fetchone()
            task = conn.execute("SELECT * FROM tasks").fetchone()
        self.assertEqual((d["status"], d["worktree_path"]), ("cancelled", str(created[0])))
        self.assertEqual(task["status"], "cancelled")
        self.assertFalse(task["worktree_path"])

    def test_late_path_is_write_once_and_isolated_from_new_attempt(self):
        job = self.claim("code")
        old = job["dispatchId"]
        self.store.retry_card(job["taskRef"], card_id="c")
        new = self.store.claim_next_dispatch(available_roles=["dsh"])
        self.store.mark_dispatch_runtime(new["dispatchId"], worktree_path="new", status="running")

        def rows():
            with self.store._read() as conn:
                task = dict(conn.execute("SELECT * FROM tasks").fetchone())
                dispatches = {d["dispatch_id"]: dict(d) for d in conn.execute("SELECT * FROM dispatches")}
            return task, dispatches

        expected_task, expected_dispatches = rows()
        with self.assertRaises(StoreError):
            self.store.mark_dispatch_runtime(old, worktree_path="rejected", proc_meta={"state": "launching"})
        self.store.mark_dispatch_runtime(old, worktree_path="old", status="verifying", pid=123, pgid=123)
        self.store.mark_dispatch_runtime(old, worktree_path="replacement", status="running")
        expected_dispatches[old]["worktree_path"] = "old"
        self.assertEqual(rows(), (expected_task, expected_dispatches))

    def test_cancel_ev_before_db_cancel_and_retry_card_during_prepare_do_not_orphan(self):
        # 1) cancel_ev set before DB cancel: scheduler settles dispatch as task_cancelled (not stuck running)
        job = self.claim("code")
        cancel_ev = threading.Event()
        created = []

        def prepare(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created.append(worktree_dir)
            cancel_ev.set()
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir,
                                  branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job, cancel_ev)
        self.assertFalse(created[0].exists())
        with self.store._read() as conn:
            d = conn.execute("SELECT status FROM dispatches WHERE dispatch_id=?", (job["dispatchId"],)).fetchone()
        self.assertEqual(d["status"], "cancelled")

        # 2) retry_card cancels attempt 1 inside prepare_worktree while run stays active -> attempt 1 worktree removed
        job2 = self.claim("code")
        created2 = []

        def prepare_retry(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created2.append(worktree_dir)
            self.store.retry_card(job2["taskRef"], card_id="c")
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir,
                                  branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare_retry), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job2, threading.Event())
        self.assertFalse(created2[0].exists())

    def test_codex_r1_p1_1_shutdown_vs_cancel_dag_and_p2_1_real_git_worktree_add_failure(self):
        # P1-1a: Daemon shutdown (scheduler.stop()) inside prepare_worktree on A->B DAG must mark A recoverable
        # (queued / headless_runner_interrupted), NOT cancelled, so restart immediately claims A!
        run_info = self.store.create_run(
            project_id="p", title="dag-stop", scope="test", lead_role="codex", base_commit="abc123",
            artifact_type="code", approval_mode="auto",
            cards=[
                {"cardId": "A", "title": "A", "summary": "A", "paths": ["a.py"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                {"cardId": "B", "title": "B", "summary": "B", "paths": ["b.py"], "dependsOn": ["A"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
            ],
        )
        job_a = self.store.claim_next_dispatch(available_roles=["opencode"])
        self.assertIsNotNone(job_a)
        created_stop = []
        cancel_ev_stop = threading.Event()
        self.scheduler._cancel_events[job_a["dispatchId"]] = cancel_ev_stop

        def prepare_then_stop(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created_stop.append(worktree_dir)
            self.scheduler.stop()
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir, branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare_then_stop), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job_a, cancel_ev_stop)
        self.assertFalse(created_stop[0].exists())
        det = self.store.get_run_detail(run_info["taskRef"])
        cards_by_id = {c["cardId"]: c for c in det["cards"]}
        self.assertEqual(cards_by_id["A"]["status"], "queued")
        self.assertEqual(cards_by_id["A"]["attempt"], 0)
        self.assertEqual(cards_by_id["B"]["status"], "queued")
        reclaimed = self.store.claim_next_dispatch(available_roles=["opencode"])
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["cardId"], "A")
        self.store.cancel_run(run_info["taskRef"])

        # P1-1b: Explicit cancel_ev (without DB cancel yet) on A->B->C DAG must cancel A, cascade B & C to blocked_failed, and settle parent run!
        self.scheduler._stop.clear()
        run_c = self.store.create_run(
            project_id="p", title="dag-cancel", scope="test", lead_role="codex", base_commit="abc123",
            artifact_type="code", approval_mode="auto",
            cards=[
                {"cardId": "A", "title": "A", "summary": "A", "paths": ["c_a.py"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                {"cardId": "B", "title": "B", "summary": "B", "paths": ["c_b.py"], "dependsOn": ["A"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                {"cardId": "C", "title": "C", "summary": "C", "paths": ["c_c.py"], "dependsOn": ["B"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
            ],
        )
        job_ca = self.store.claim_next_dispatch(available_roles=["opencode"])
        ev_ca = threading.Event()

        def prepare_then_cancel(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            ev_ca.set()
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir, branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare_then_cancel), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job_ca, ev_ca)
        det_c = self.store.get_run_detail(run_c["taskRef"])
        self.assertNotEqual(det_c["status"], "running")
        c_map = {c["cardId"]: c for c in det_c["cards"]}
        self.assertEqual(c_map["A"]["status"], "blocked_non_retryable")
        self.assertEqual(c_map["A"]["reasonCode"], "task_cancelled")
        self.assertEqual(c_map["B"]["reasonCode"], "upstream_dependency_failed")
        self.assertEqual(c_map["C"]["reasonCode"], "upstream_dependency_failed")
        with self.store._read() as conn:
            db_a = conn.execute("SELECT status FROM tasks WHERE run_id=? AND card_id='A'", (run_c["runId"],)).fetchone()
        self.assertEqual(db_a["status"], "cancelled")

        # P1-1c: retry_card starts attempt 2 on A->B DAG while attempt 1 is still inside prepare_worktree;
        # late task_cancelled settlement of attempt 1 must NOT overwrite attempt 2 or cascade B, while removing attempt 1's worktree!
        run_r = self.store.create_run(
            project_id="p", title="dag-retry-race", scope="test", lead_role="codex", base_commit="abc123",
            artifact_type="code", approval_mode="auto",
            cards=[
                {"cardId": "A", "title": "A", "summary": "A", "paths": ["r_a.py"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                {"cardId": "B", "title": "B", "summary": "B", "paths": ["r_b.py"], "dependsOn": ["A"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
            ],
        )
        job_r1 = self.store.claim_next_dispatch(available_roles=["opencode"])
        self.assertIsNotNone(job_r1)
        created_r1 = []
        job_r2_holder = []

        def prepare_then_retry_and_claim(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created_r1.append(worktree_dir)
            self.store.retry_card(run_r["taskRef"], card_id="A")
            job_r2_holder.append(self.store.claim_next_dispatch(available_roles=["opencode"]))
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir, branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare_then_retry_and_claim), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job_r1, threading.Event())
        self.assertFalse(created_r1[0].exists(), "cancelled attempt 1 worktree must be cleaned up")
        self.assertIsNotNone(job_r2_holder[0])
        self.assertNotEqual(job_r2_holder[0]["dispatchId"], job_r1["dispatchId"])
        det_r = self.store.get_run_detail(run_r["taskRef"])
        self.assertEqual(det_r["status"], "running")
        r_map = {c["cardId"]: c for c in det_r["cards"]}
        self.assertEqual(r_map["A"]["status"], "executing")
        self.assertEqual(r_map["B"]["status"], "queued")
        self.store.cancel_run(run_r["taskRef"])

        # P2-1: Real git repo with failing post-checkout hook -> prepare_worktree cleans up dir & git worktree registration while keeping sibling worktrees
        import subprocess
        git_repo = self.root / "real_git_repo"
        git_repo.mkdir()
        subprocess.run(["git", "-C", str(git_repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_repo), "config", "user.name", "T"], check=True, capture_output=True)
        (git_repo / "a.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(git_repo), "add", "a.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_repo), "commit", "-m", "init"], check=True, capture_output=True)
        base_sha = subprocess.run(["git", "-C", str(git_repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

        # Create a healthy sibling worktree first
        sib_dir = self.root / "wt-sibling"
        sib_handle = self.runtime.prepare_worktree(git_repo, base_sha, sib_dir, "sib-branch")
        self.assertTrue(sib_handle.worktree_dir.is_dir())

        # Install failing post-checkout hook; prepare_worktree must never execute repo hooks.
        hook = git_repo / ".git" / "hooks" / "post-checkout"
        hook_marker = self.root / "hook-executed.marker"
        hook.write_text(f"#!/bin/sh\ntouch '{hook_marker.as_posix()}'\nexit 1\n", encoding="utf-8")
        try:
            hook.chmod(0o755)
        except OSError:
            pass

        post_hook_sib_dir = self.root / "wt-sibling-with-hook"
        self.runtime.prepare_worktree(git_repo, base_sha, post_hook_sib_dir, "sib-branch-with-hook")
        self.assertTrue(post_hook_sib_dir.is_dir())
        self.assertFalse(hook_marker.exists(), "prepare_worktree must disable repository hooks")

        # Nonexistent commit ref triggers `git worktree add` failure without relying on repo hooks.
        bad_dir = self.root / "wt-bad-ref"
        with self.assertRaises(RuntimeError):
            self.runtime.prepare_worktree(git_repo, "0" * 40, bad_dir, "bad-branch")
        self.assertFalse(bad_dir.exists(), "failed git worktree add must clean up target dir")
        wt_list = subprocess.run(["git", "-C", str(git_repo), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True).stdout
        self.assertNotIn("wt-bad-ref", wt_list)
        self.assertIn("wt-sibling", wt_list)
        self.assertTrue(sib_dir.is_dir(), "sibling worktree must stay untouched")
        self.assertFalse(hook_marker.exists(), "failing repo hook must never run")

        # P0-1 end-to-end: worker_blocked.meta.errorDetail, cards[0].errorDetail, and runs[0].errorDetail must redact '&' / ':' header secrets
        job_red = self.claim("consult", attempts=1)
        self.store.finish_dispatch(
            job_red["dispatchId"],
            passed=False,
            reason_code="headless_auth_failed",
            summary="HTTP 401 x-api-key: &FIXTURE_123456 x-secret: abc&FAKE12345 Authorization: Token user:colon_secret_99 https://api.test/v1?api-key=qsec123&page=2",
        )
        det_red = self.store.get_run_detail(job_red["taskRef"])
        card_red = det_red["cards"][0]
        ev_detail = self.blocked_meta(job_red).get("errorDetail", "")
        run_detail = card_red["runs"][0].get("errorDetail", "")
        card_detail = card_red.get("errorDetail", "")
        for blob in (ev_detail, run_detail, card_detail):
            self.assertIn("page=2", blob)
            for leaked in ("FIXTURE_123456", "FAKE12345", "colon_secret_99", "qsec123"):
                self.assertNotIn(leaked, blob)

        # Codex R2 P0-1 end-to-end across all 4 secret leak vectors -> stderr_tail, worker_blocked.meta, cards[0], runs[0]
        for idx, (raw_line, expect_page) in enumerate([
            ("HTTP 401 https://example.invalid/?SERVICE_KEY=FIXTURE_123&page=2", True),
            ('HTTP 401 https://example.invalid/?token="FIXTURE_123"&page=2', True),
            ("HTTP 401 x-api-key: #FIXTURE_123", False),
            ('HTTP 401 Authorization: Token "FIXTURE_123"', False),
        ]):
            job_r2 = self.claim("consult", attempts=1)
            self.store.finish_dispatch(
                job_r2["dispatchId"],
                passed=False,
                reason_code="headless_auth_failed",
                summary=raw_line,
            )
            det_r2 = self.store.get_run_detail(job_r2["taskRef"])
            c_r2 = det_r2["cards"][0]
            for blob in (
                self.blocked_meta(job_r2).get("errorDetail", ""),
                c_r2.get("errorDetail", ""),
                c_r2["runs"][0].get("errorDetail", ""),
            ):
                self.assertNotIn("FIXTURE_123", blob, f"case {idx} leaked FIXTURE_123")
                if expect_page:
                    self.assertIn("page=2", blob, f"case {idx} lost page=2")

        # Codex R2 P1-3 end-to-end: dual-candidate non-code card with stdout 429 + stderr tool_result Permission denied
        # must remain queued / attempt=0 (refunded & switched), NOT failed_exhausted / attempt=1!
        def _run_with_stderr_tool(*args, **kwargs):
            proc_out = WorkerErrorTests().run_cli(
                json.dumps({"type": "error", "status": 429, "message": "busy"}).encode(),
                stderr=json.dumps({"type": "tool_result", "status": "failed", "result": "Permission denied"}).encode(),
                exit_code=1,
            )
            return proc_out

        self.runner.side_effect = _run_with_stderr_tool
        job_dual = self.claim("consult", attempts=1)
        self.scheduler._execute_job(job_dual, threading.Event())
        card_dual = self.store.get_run_detail(job_dual["taskRef"])["cards"][0]
        self.assertEqual((card_dual["status"], card_dual["attempt"]), ("queued", 0))
        self.assertEqual(card_dual["reasonCode"], "headless_quota_exceeded")
