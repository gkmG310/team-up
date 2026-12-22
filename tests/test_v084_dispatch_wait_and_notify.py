"""Unit & regression tests for v0.8.4 dispatch --wait, terminal notify hooks, and R2 review fixes."""
from __future__ import annotations

import contextlib
from email.message import Message
import io
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for p in (str(SRC_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import teamup_cli
from teamupd import reloader
from teamupd.notify_hooks import (
    DEFAULT_NOTIFY_STATUSES,
    TERMINAL_NOTIFY_STATUSES,
    TerminalNotifyService,
    _NoRedirectHandler,
    _PinnedHTTPHandler,
    _PinnedHTTPSConnection,
    _PinnedHTTPSHandler,
    _assert_safe_resolved_host,
    _default_bridge_sender,
    _default_http_post,
    _sanitize_bridge_message,
    validate_notify_config,
)
from teamupd.server import TeamUpApp, TeamUpRequestHandler
from teamupd.store import StoreError, TeamUpStore


class _FakeWorkbench:
    def __init__(self, responses: dict[str, list[dict]] | None = None, *, token: str = "") -> None:
        self.calls: list[tuple[str, dict | None, dict | None]] = []
        self._responses = {k: list(v) for k, v in (responses or {}).items()}
        self.token = token

    def call(self, endpoint: str, *, query: dict | None = None, data: dict | None = None, timeout: float | None = None):
        self.calls.append((endpoint, query, data))
        bucket = self._responses.get(endpoint)
        if bucket:
            return bucket.pop(0) if len(bucket) > 1 else bucket[0]
        return {"ok": True}

    def wait_for_event(self, project_id: str, cursor: int, deadline: float):
        return cursor


class _InMemoryHandler(TeamUpRequestHandler):
    """Minimal in-memory TeamUpRequestHandler for invoking _dispatch_post without sockets."""

    def __init__(self, app: TeamUpApp) -> None:
        self.server = SimpleNamespace(app=app)
        self.headers = Message()
        self.sent_status: int | None = None
        self.sent_payload: dict | None = None
        self.close_connection = False

    def _send_json(self, payload, *, status=200, close=False, extra_headers=None) -> None:
        self.sent_status = status
        self.sent_payload = payload


class _StubRuntime:
    name = "stub"

    def resolve_head_commit(self, repo_path: Path) -> str:
        return "a" * 40


class _StubScheduler:
    def __init__(self) -> None:
        self.woken = 0

    def wake(self) -> None:
        self.woken += 1

    def clis(self) -> dict:
        return {}


class _StubQuotaBridge:
    def get_quota_pools(self, force_refresh: bool = False) -> dict:
        return {}


class TestCliDispatchWait(unittest.TestCase):
    def test_geminiweb_present_in_dispatch_help_and_retry_card(self) -> None:
        help_text = teamup_cli.dispatch_help()
        self.assertIn('"geminiweb"', help_text)
        p = teamup_cli.parser()
        parsed = p.parse_args([
            "task", "retry-card",
            "--task", "TASK-12345678",
            "--card", "card-1",
            "--exclude-role", "geminiweb",
        ])
        self.assertEqual(parsed.exclude_role, "geminiweb")

    def test_dispatch_wait_rejects_dry_run(self) -> None:
        p = teamup_cli.parser()
        args = p.parse_args([
            "dispatch", "--project", "proj-default", "--prompt", "hello", "--dry-run", "--wait",
        ])
        wb = _FakeWorkbench()
        with self.assertRaises(teamup_cli.CliError) as ctx:
            teamup_cli.run(args, wb)
        self.assertEqual(ctx.exception.code, "invalid_arguments")

    def test_dispatch_wait_timeout_validation(self) -> None:
        p = teamup_cli.parser()
        for bad in ("0", "3601"):
            args = p.parse_args([
                "dispatch", "--project", "proj-default", "--prompt", "hello",
                "--wait", "--wait-timeout", bad,
            ])
            wb = _FakeWorkbench()
            with self.assertRaises(teamup_cli.CliError) as ctx:
                teamup_cli.run(args, wb)
            self.assertEqual(ctx.exception.code, "invalid_wait_timeout")

    def test_dispatch_wait_flushes_taskref_and_returns_wait_result(self) -> None:
        p = teamup_cli.parser()
        args = p.parse_args([
            "dispatch",
            "--project", "proj-default",
            "--prompt", "implement feature",
            "--idempotency-key", "k-wait-1",
            "--wait",
            "--wait-until", "collect_ready",
            "--wait-timeout", "30",
        ])
        wb = _FakeWorkbench({
            "/api/cli/dispatch": [{
                "ok": True,
                "requestId": "start-" + "a" * 32,
                "taskRef": "TASK-AABBCCDD",
                "state": "committed",
            }],
            "/api/cli/tasks": [{
                "ok": True,
                "task": {
                    "taskRef": "TASK-AABBCCDD",
                    "projectId": "proj-default",
                    "startRequestId": "start-" + "a" * 32,
                    "startState": "committed",
                    "phase": "待验收",
                    "collectReady": True,
                    "branches": [],
                },
                "eventCursor": 5,
            }],
        })
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = teamup_cli.run(args, wb)
        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        flushed = json.loads(lines[0])
        self.assertEqual(flushed["taskRef"], "TASK-AABBCCDD")
        self.assertEqual(flushed["idempotencyKey"], "k-wait-1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["event"], "collect_ready")
        self.assertEqual(out["taskRef"], "TASK-AABBCCDD")
        self.assertEqual(out["idempotencyKey"], "k-wait-1")
        self.assertEqual(out["dispatch"]["taskRef"], "TASK-AABBCCDD")

    def test_dispatch_wait_strict_pending_approval_uses_request_id_and_waits(self) -> None:
        p = teamup_cli.parser()
        req_id = "start-" + "c" * 32
        args = p.parse_args([
            "dispatch",
            "--project", "proj-default",
            "--prompt", "strict task",
            "--approval-mode", "strict",
            "--wait",
            "--wait-until", "approved",
            "--wait-timeout", "30",
        ])
        wb = _FakeWorkbench({
            "/api/cli/dispatch": [{
                "ok": True,
                "requestId": req_id,
                "taskRef": "TASK-55667788",
                "state": "pending_approval",
            }],
            "/api/cli/tasks": [
                {
                    "ok": True,
                    "task": {
                        "taskRef": "TASK-55667788",
                        "projectId": "proj-default",
                        "startRequestId": req_id,
                        "startState": "pending_approval",
                        "phase": "待审批",
                        "collectReady": False,
                        "branches": [],
                    },
                    "eventCursor": 1,
                },
                {
                    "ok": True,
                    "task": {
                        "taskRef": "TASK-55667788",
                        "projectId": "proj-default",
                        "startRequestId": req_id,
                        "startState": "committed",
                        "phase": "执行中",
                        "collectReady": False,
                        "branches": [],
                    },
                    "eventCursor": 2,
                },
            ],
        })
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(teamup_cli.time, "sleep", return_value=None):
            out = teamup_cli.run(args, wb)
        self.assertTrue(out["ok"])
        self.assertEqual(out["event"], "approved")
        task_queries = [q for ep, q, _ in wb.calls if ep == "/api/cli/tasks"]
        self.assertEqual(len(task_queries), 2)
        self.assertEqual(task_queries[0]["task"], req_id)
        self.assertEqual(task_queries[1]["task"], req_id)

    def test_utf8_binary_flush_redacts_token(self) -> None:
        secret_tok = "tok-super-secret-0123456789abcdef"
        wb = _FakeWorkbench(token=secret_tok)
        raw_bytes = io.BytesIO()
        fake_stdout = SimpleNamespace(buffer=raw_bytes)
        with mock.patch.object(teamup_cli.sys, "stdout", fake_stdout):
            teamup_cli._write_json_line({"ok": True, "note": f"中文内容 {secret_tok}"}, wb)
        decoded = raw_bytes.getvalue().decode("utf-8")
        self.assertTrue(decoded.endswith("\n"))
        self.assertIn("中文内容", decoded)
        self.assertNotIn(secret_tok, decoded)
        self.assertIn("[redacted]", decoded)

    def test_dispatch_notify_flags_forwarded(self) -> None:
        p = teamup_cli.parser()
        args = p.parse_args([
            "dispatch",
            "--project", "proj-default",
            "--prompt", "test notify",
            "--notify-url", "https://hooks.example.com/teamup",
            "--notify-bridge-alias", "ag-lead.01",
        ])
        wb = _FakeWorkbench({
            "/api/cli/dispatch": [{
                "ok": True,
                "requestId": "start-" + "b" * 32,
                "taskRef": "TASK-11223344",
                "state": "committed",
            }],
        })
        out = teamup_cli.run(args, wb)
        self.assertTrue(out["ok"])
        self.assertEqual(len(wb.calls), 1)
        endpoint, _query, payload = wb.calls[0]
        self.assertEqual(endpoint, "/api/cli/dispatch")
        assert payload is not None
        self.assertEqual(payload["notify"], {
            "webhookUrl": "https://hooks.example.com/teamup",
            "bridgeAlias": "ag-lead.01",
        })


class TestValidateNotifyConfigAndSsrf(unittest.TestCase):
    def test_empty_and_none(self) -> None:
        self.assertEqual(validate_notify_config(None), {})
        self.assertEqual(validate_notify_config({}), {})

    def test_valid_configs(self) -> None:
        cfg = validate_notify_config({
            "webhookUrl": "https://hooks.example.com/v1/notify",
            "bridgeAlias": "peer_01.ag-main",
            "events": ["accepted", "failed", "accepted"],
        })
        self.assertEqual(cfg["webhookUrl"], "https://hooks.example.com/v1/notify")
        self.assertEqual(cfg["bridgeAlias"], "peer_01.ag-main")
        self.assertEqual(cfg["events"], ["accepted", "failed"])

        for loopback in (
            "http://127.0.0.1:8999/hook",
            "http://localhost:8999/hook",
            "http://[::1]:8999/hook",
        ):
            res = validate_notify_config({"webhookUrl": loopback})
            self.assertEqual(res["webhookUrl"], loopback)
            self.assertEqual(res["events"], list(DEFAULT_NOTIFY_STATUSES))

    def test_rejects_ssrf_and_invalid_urls(self) -> None:
        bad_urls = [
            "http://example.com/hook",
            "http://169.254.169.254/latest/meta-data",
            "https://169.254.169.254/hook",
            "https://169.254.169.254./hook",
            "https://127.0.0.1/hook",
            "https://127.0.0.1./hook",
            "https://localhost/hook",
            "https://localhost./hook",
            "https://0.0.0.0/hook",
            "https://10.0.0.1/hook",
            "https://172.16.0.1/hook",
            "https://192.168.1.1/hook",
            "https://100.64.0.1/hook",
            "https://[fc00::1]/hook",
            "https://[fe80::1]/hook",
            "https://[::ffff:169.254.169.254]/hook",
            "https://[::ffff:10.0.0.1]/hook",
            "https://2852039166/hook",
            "https://0xa9fea9fe/hook",
            "https://0177.0.0.1/hook",
            "https://hooks.example.com:0/hook",
            "file:///etc/passwd",
            "ftp://example.com/hook",
            "https://user:pass@hooks.example.com/hook",
            "https://hooks.example.com/a b",
            "https://hooks.example.com/\nline",
            "https://hooks.example.com/" + ("a" * 512),
            "",
        ]
        for url in bad_urls:
            with self.assertRaises(ValueError, msg=f"expected rejection for {url!r}"):
                validate_notify_config({"webhookUrl": url})

    def test_no_redirect_handler_blocks_redirects(self) -> None:
        handler = _NoRedirectHandler()
        req = urllib.request.Request("https://hooks.example.com/start")
        for code in (301, 302, 303, 307, 308):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                handler.redirect_request(req, None, code, "Moved", Message(), "http://169.254.169.254/latest")
            self.assertEqual(ctx.exception.code, code)

    def test_send_time_dns_resolution_blocks_private_and_allows_public(self) -> None:
        with mock.patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        ):
            with self.assertRaises(ValueError):
                _assert_safe_resolved_host("https://169.254.169.254.nip.io/hook")

        with mock.patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:10.0.0.1", 443, 0, 0))],
        ):
            with self.assertRaises(ValueError):
                _assert_safe_resolved_host("https://rebind.example.com/hook")

        with mock.patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        ):
            _assert_safe_resolved_host("https://hooks.example.com/hook")

    def test_rejects_invalid_alias_events_and_types(self) -> None:
        with self.assertRaises(ValueError):
            validate_notify_config("not-a-dict")
        for bad_alias in ("../bad", "bad alias", "-flag", "--target", ".hidden", "_leading"):
            with self.assertRaises(ValueError, msg=f"expected rejection for alias {bad_alias!r}"):
                validate_notify_config({"bridgeAlias": bad_alias})
        with self.assertRaises(ValueError):
            validate_notify_config({"bridgeAlias": "ok", "events": []})
        with self.assertRaises(ValueError):
            validate_notify_config({"bridgeAlias": "ok", "events": ["running"]})
        with self.assertRaises(ValueError):
            validate_notify_config({"unknownKey": "x"})
        self.assertIn("cancelled", TERMINAL_NOTIFY_STATUSES)


class TestDefaultBridgeSenderContract(unittest.TestCase):
    def test_bridge_sender_matches_peer_bridge_cli_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_script = tmp_path / "peer_bridge.py"
            fake_script.write_text("# stub\n", encoding="utf-8")
            captured: list[tuple[list[str], dict]] = []

            def fake_run(argv, **kwargs):
                captured.append((list(argv), dict(kwargs)))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": str(fake_script)}), \
                 mock.patch.object(subprocess, "run", side_effect=fake_run):
                _default_bridge_sender(
                    "ag-lead",
                    {
                        "event": "teamup.task.terminal",
                        "taskRef": "TASK-12345678",
                        "projectId": "proj-default",
                        "status": "ready_to_accept",
                        "title": "Test",
                        "summary": "done sk-1234567890abcdefghijklmnop",
                        "ts": "2026-12-23T00:00:00+00:00",
                    },
                    data_root=tmp_path,
                )

            self.assertEqual(len(captured), 1)
            argv, kwargs = captured[0]
            self.assertEqual(argv[:4], [sys.executable, "-B", str(fake_script), "send-to-ag"])
            self.assertIn("--target", argv)
            self.assertEqual(argv[argv.index("--target") + 1], "ag-lead")
            self.assertIn("--delivery-id", argv)
            delivery_id = argv[argv.index("--delivery-id") + 1]
            self.assertIn("--message", argv)
            self.assertNotIn("sk-1234567890abcdefghijklmnop", argv[argv.index("--message") + 1])
            self.assertIn("--handoff", argv)
            handoff_path = Path(argv[argv.index("--handoff") + 1])
            self.assertTrue(handoff_path.is_file())
            self.assertEqual(handoff_path.parent, (tmp_path / "notify-handoffs").resolve())
            self.assertEqual(handoff_path.name, f"{delivery_id}.md")
            handoff_text = handoff_path.read_text(encoding="utf-8")
            self.assertNotIn("sk-1234567890abcdefghijklmnop", handoff_text)
            self.assertIn("TASK-12345678", handoff_text)
            self.assertIn("--mode", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "NO_REPLY")
            self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
            self.assertIs(kwargs.get("shell"), False)


class TestServerDispatchAndPreflightIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo_dir = self.tmp_path / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "ok.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo_dir / ".env").write_text("SECRET=1\n", encoding="utf-8")
        self.store = TeamUpStore(self.tmp_path / "teamup.sqlite3")
        self.store.create_project(
            name="Repo Project",
            workspace_path=str(self.repo_dir),
            project_id="proj-repo",
        )
        self.store.create_project(
            name="Missing Dir Consult",
            workspace_path=str(self.tmp_path / "nonexistent-dir"),
            project_id="proj-nodir",
        )
        self.app = TeamUpApp(
            store=self.store,
            runtime=_StubRuntime(),
            scheduler=_StubScheduler(),
            quota_bridge=_StubQuotaBridge(),
            static_dir=self.tmp_path,
            port=8766,
            enable_local_lead_cli=False,
            data_root=self.tmp_path,
            repo_root=self.repo_dir,
            sandbox_mode=False,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _post_dispatch(self, body: dict) -> tuple[int | None, dict | None]:
        h = _InMemoryHandler(self.app)
        h._dispatch_post("/api/cli/dispatch", body, is_cli=True)
        return h.sent_status, h.sent_payload

    def test_real_preflight_remote_card_wiring_and_sensitive_path_blocker(self) -> None:
        # 1) Valid geminiweb card succeeds with real mcp_bridge.preflight_remote_card (no TypeError!)
        status, payload = self._post_dispatch({
            "projectId": "proj-repo",
            "dryRun": True,
            "spec": {
                "title": "Valid remote card",
                "cards": [{
                    "cardId": "c-ok",
                    "title": "Edit ok.py",
                    "summary": "update ok.py",
                    "paths": ["ok.py"],
                    "eligibleRoles": ["geminiweb"],
                }],
            },
        })
        self.assertEqual(status, 200)
        assert payload is not None
        self.assertTrue(payload["ok"])
        self.assertNotIn("preflightBlockers", payload)

        # 2) Duplicate-listed exclusive geminiweb card with .env triggers sensitive_path_denied
        bad_body = {
            "projectId": "proj-repo",
            "spec": {
                "title": "Sensitive card",
                "cards": [{
                    "cardId": "c-env",
                    "title": "Touch .env",
                    "summary": "edit env",
                    "paths": [".env"],
                    "eligibleRoles": ["geminiweb", "geminiweb"],
                }],
            },
        }
        status_dry, dry_payload = self._post_dispatch({**bad_body, "dryRun": True})
        self.assertEqual(status_dry, 200)
        assert dry_payload is not None
        self.assertTrue(any(b.get("code") == "sensitive_path_denied" for b in dry_payload.get("preflightBlockers", [])))

        with self.assertRaises(StoreError) as ctx:
            self._post_dispatch(bad_body)
        self.assertEqual(ctx.exception.code, "remote_preflight_blocked")

    def test_missing_workspace_dir_consult_skips_preflight(self) -> None:
        status, payload = self._post_dispatch({
            "projectId": "proj-nodir",
            "dryRun": True,
            "artifactType": "consult",
            "spec": {
                "title": "Consult without dir",
                "cards": [{
                    "cardId": "c-consult",
                    "title": "Consult",
                    "summary": "readonly consult",
                    "paths": ["notes.md"],
                    "eligibleRoles": ["geminiweb"],
                }],
            },
        })
        self.assertEqual(status, 200)
        assert payload is not None
        self.assertNotIn("preflightBlockers", payload)

    def test_spec_notify_stripped_and_idempotent_replay_preserves_notify_config(self) -> None:
        req_id = "start-" + "d" * 32
        first_notify = {"webhookUrl": "https://hooks.example.com/secret-token-1"}
        status, payload = self._post_dispatch({
            "projectId": "proj-repo",
            "requestId": req_id,
            "artifactType": "consult",
            "spec": {
                "title": "Notify strip test",
                "notify": first_notify,
                "cards": [{
                    "cardId": "c-1",
                    "title": "Check",
                    "summary": "readonly",
                    "paths": [],
                    "eligibleRoles": ["codex"],
                }],
            },
        })
        self.assertEqual(status, 200)
        assert payload is not None
        tref = payload["taskRef"]

        # Stored spec_json must NOT contain notify secret
        with self.store._read() as conn:
            row = conn.execute("SELECT spec_json, notify_config_json FROM runs WHERE task_ref = ?", (tref,)).fetchone()
        assert row is not None
        self.assertNotIn("secret-token-1", row["spec_json"])
        self.assertNotIn("notify", json.loads(row["spec_json"]))
        self.assertEqual(self.store.get_run_notify_config(tref)["webhookUrl"], first_notify["webhookUrl"])

        # Idempotent replay with different notify must NOT overwrite existing run's notify_config_json
        status2, payload2 = self._post_dispatch({
            "projectId": "proj-repo",
            "requestId": req_id,
            "artifactType": "consult",
            "notify": {"webhookUrl": "https://hooks.example.com/other-token-2"},
            "spec": {
                "title": "Notify strip test",
                "cards": [{
                    "cardId": "c-1",
                    "title": "Check",
                    "summary": "readonly",
                    "paths": [],
                    "eligibleRoles": ["codex"],
                }],
            },
        })
        self.assertEqual(status2, 200)
        assert payload2 is not None
        self.assertEqual(payload2["taskRef"], tref)
        self.assertEqual(self.store.get_run_notify_config(tref)["webhookUrl"], first_notify["webhookUrl"])


class TestStoreNotifyAndService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "teamup.sqlite3"
        self.store = TeamUpStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_consult_run(self, title: str = "Demo Task") -> dict:
        return self.store.create_run(
            project_id="proj-default",
            title=title,
            scope="readonly check",
            lead_role="codex",
            base_commit="",
            cards=[{
                "cardId": "card-1",
                "title": title,
                "summary": "check status",
                "paths": [],
                "eligibleRoles": ["codex"],
            }],
            artifact_type="consult",
            approval_mode="auto",
        )

    def test_store_notify_config_and_dedup_idempotency_and_release(self) -> None:
        detail = self._create_consult_run()
        tref = detail["taskRef"]
        self.assertEqual(self.store.get_run_notify_config(tref), {})
        cfg = validate_notify_config({"webhookUrl": "https://hooks.example.com/a", "bridgeAlias": "ag1"})
        self.store.set_run_notify_config(tref, cfg)
        self.assertEqual(self.store.get_run_notify_config(tref), cfg)

        self.assertTrue(self.store.claim_terminal_notify_slot(tref, "ready_to_accept:v1"))
        self.assertFalse(self.store.claim_terminal_notify_slot(tref, "ready_to_accept:v1"))
        self.store.release_terminal_notify_slot(tref, "ready_to_accept:v1")
        self.assertTrue(self.store.claim_terminal_notify_slot(tref, "ready_to_accept:v1"))

    def test_service_generic_webhook_bridge_and_dedup(self) -> None:
        detail = self._create_consult_run(title="Release check")
        tref = detail["taskRef"]
        self.store.set_run_notify_config(tref, validate_notify_config({
            "webhookUrl": "https://hooks.example.com/notify",
            "bridgeAlias": "ag-main",
        }))
        http_calls: list[tuple[str, dict]] = []
        bridge_calls: list[tuple[str, dict]] = []

        svc = TerminalNotifyService(
            self.store,
            http_post=lambda u, b: http_calls.append((u, b)),
            bridge_sender=lambda a, p: bridge_calls.append((a, p)),
        )
        try:
            ev = {
                "kind": "workbench_sync",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "completed with secret sk-1234567890abcdefghijklmnop",
                "meta": {"status": "ready_to_accept"},
            }
            svc.handle_event(ev)
            svc.handle_event(ev)
            self.assertTrue(svc.flush(timeout=5.0))
        finally:
            svc.stop()

        self.assertEqual(len(http_calls), 1)
        self.assertEqual(len(bridge_calls), 1)
        url, body = http_calls[0]
        self.assertEqual(url, "https://hooks.example.com/notify")
        self.assertEqual(body["event"], "teamup.task.terminal")
        self.assertEqual(body["taskRef"], tref)
        self.assertEqual(body["status"], "ready_to_accept")
        self.assertNotIn("sk-1234567890abcdefghijklmnop", body["summary"])
        alias, b_payload = bridge_calls[0]
        self.assertEqual(alias, "ag-main")
        self.assertEqual(b_payload["taskRef"], tref)

    def test_service_feishu_webhook_format_and_review_blocked(self) -> None:
        detail = self._create_consult_run(title="Review gate")
        tref = detail["taskRef"]
        feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/abc123"
        self.store.set_run_notify_config(tref, validate_notify_config({"webhookUrl": feishu_url}))
        http_calls: list[tuple[str, dict]] = []

        svc = TerminalNotifyService(
            self.store,
            http_post=lambda u, b: http_calls.append((u, b)),
            bridge_sender=lambda a, p: None,
        )
        try:
            svc.handle_event({
                "kind": "review_blocked",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "blocking issue found",
                "meta": {},
            })
            self.assertTrue(svc.flush(timeout=5.0))
        finally:
            svc.stop()

        self.assertEqual(len(http_calls), 1)
        url, body = http_calls[0]
        self.assertEqual(url, feishu_url)
        self.assertEqual(body["msg_type"], "text")
        self.assertIn(tref, body["content"]["text"])
        self.assertIn("review_blocked", body["content"]["text"])

    def test_service_artifact_accepted_and_admin_workbench_sync_ignored(self) -> None:
        detail = self._create_consult_run(title="Artifact task")
        tref = detail["taskRef"]
        self.store.set_run_notify_config(tref, validate_notify_config({
            "webhookUrl": "http://127.0.0.1:9999/hook",
        }))
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
        http_calls: list[tuple[str, dict]] = []
        svc = TerminalNotifyService(
            self.store,
            http_post=lambda u, b: http_calls.append((u, b)),
            bridge_sender=lambda a, p: None,
        )
        try:
            # Admin rename/archive/move on workbench_sync must be ignored even when run is ready_to_accept
            for act in ("rename", "archive", "unarchive", "delete", "move"):
                svc.handle_event({
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref,
                    "text": f"admin {act}",
                    "meta": {"action": act},
                })
            self.assertTrue(svc.flush(timeout=2.0))
            self.assertEqual(len(http_calls), 0)

            # artifact_accepted triggers 'accepted'
            svc.handle_event({
                "kind": "artifact_accepted",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "artifact accepted",
                "meta": {},
            })
            self.assertTrue(svc.flush(timeout=5.0))
        finally:
            svc.stop()

        self.assertEqual(len(http_calls), 1)
        self.assertEqual(http_calls[0][1]["status"], "accepted")

    def test_service_rework_issue_version_renotifies(self) -> None:
        detail = self._create_consult_run(title="Rework task")
        tref = detail["taskRef"]
        self.store.set_run_notify_config(tref, validate_notify_config({
            "webhookUrl": "http://127.0.0.1:9999/hook",
        }))
        http_calls: list[tuple[str, dict]] = []
        svc = TerminalNotifyService(
            self.store,
            http_post=lambda u, b: http_calls.append((u, b)),
            bridge_sender=lambda a, p: None,
        )
        try:
            svc.handle_event({
                "kind": "workbench_sync",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "round 1 ready",
                "meta": {"status": "ready_to_accept"},
            })
            self.assertTrue(svc.flush(timeout=5.0))
            self.assertEqual(len(http_calls), 1)

            # Bump issue_version to 2 (rework) -> ready_to_accept re-notifies cleanly
            with self.store._tx() as (conn, _):
                conn.execute("UPDATE runs SET issue_version = 2 WHERE task_ref = ?", (tref,))
            svc.handle_event({
                "kind": "workbench_sync",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "round 2 ready",
                "meta": {"status": "ready_to_accept"},
            })
            self.assertTrue(svc.flush(timeout=5.0))
        finally:
            svc.stop()

        self.assertEqual(len(http_calls), 2)
        self.assertEqual(http_calls[1][1]["summary"], "round 2 ready")

    def test_service_queue_full_releases_slot_and_stop_under_full_queue(self) -> None:
        detail = self._create_consult_run(title="Queue full task")
        tref = detail["taskRef"]
        self.store.set_run_notify_config(tref, validate_notify_config({
            "webhookUrl": "http://127.0.0.1:9999/hook",
        }))
        started = threading.Event()
        release = threading.Event()
        http_calls: list[tuple[str, dict]] = []

        def slow_post(url: str, body: dict) -> None:
            started.set()
            release.wait(timeout=2.0)
            http_calls.append((url, body))

        svc = TerminalNotifyService(
            self.store,
            http_post=slow_post,
            bridge_sender=lambda a, p: None,
        )
        try:
            # Block the worker thread inside slow_post first
            svc._queue.put_nowait(({"webhookUrl": "http://127.0.0.1:9999/hook"}, {"status": "accepted"}))
            self.assertTrue(started.wait(timeout=2.0))
            # Now fill queue completely so put_nowait raises queue.Full
            while True:
                try:
                    svc._queue.put_nowait(({}, {}))
                except queue.Full:
                    break
            svc.handle_event({
                "kind": "workbench_sync",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "dropped on full queue",
                "meta": {"status": "ready_to_accept"},
            })
            # Dedup slot must have been released, so claiming it again succeeds
            self.assertTrue(self.store.claim_terminal_notify_slot(tref, "ready_to_accept:v1"))
            # stop() under full queue must exit worker cleanly and not hang
            release.set()
            svc.stop(timeout=2.0)
            self.assertFalse(svc._worker.is_alive())
            # flush() after stop returns promptly
            svc.flush(timeout=0.5)
        finally:
            release.set()
            svc.stop(timeout=2.0)

    def test_service_default_setting_and_event_filter_and_non_blocking(self) -> None:
        detail = self._create_consult_run(title="Default hook")
        tref = detail["taskRef"]
        self.store.set_setting("terminal_notify_default", {
            "webhookUrl": "http://127.0.0.1:9999/hook",
            "events": ["accepted"],
        })
        started = threading.Event()
        release = threading.Event()
        http_calls: list[tuple[str, dict]] = []

        def slow_post(url: str, body: dict) -> None:
            started.set()
            release.wait(timeout=2.0)
            http_calls.append((url, body))

        svc = TerminalNotifyService(
            self.store,
            http_post=slow_post,
            bridge_sender=lambda a, p: None,
        )
        try:
            svc.handle_event({
                "kind": "workbench_sync",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "ready",
                "meta": {"status": "ready_to_accept"},
            })
            self.assertTrue(svc.flush(timeout=2.0))
            self.assertEqual(len(http_calls), 0)

            t0 = time.monotonic()
            svc.handle_event({
                "kind": "approval_decided",
                "projectId": "proj-default",
                "taskId": tref,
                "text": "accepted",
                "meta": {"status": "accepted"},
            })
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertTrue(started.wait(timeout=2.0))
            release.set()
            self.assertTrue(svc.flush(timeout=5.0))
        finally:
            release.set()
            svc.stop()

        self.assertEqual(len(http_calls), 1)
        self.assertEqual(http_calls[0][1]["status"], "accepted")


class TestReloaderRegistration(unittest.TestCase):
    def test_notify_hooks_registered(self) -> None:
        self.assertIn(Path("src/teamupd/notify_hooks.py"), reloader.REQUIRED_SNAPSHOT_FILES)
        self.assertIn("teamupd.notify_hooks", reloader._STAGING_IMPORT_MODULES)


class TestNotifyServerCliHardening(unittest.TestCase):
    def test_default_http_post_disables_proxies_and_pins_resolved_ip(self) -> None:
        captured_handlers: list[object] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n: int = -1) -> bytes:
                return b"ok"

        class _FakeOpener:
            def open(self, req, timeout=None):
                return _FakeResp()

        def fake_build_opener(*handlers):
            captured_handlers.extend(handlers)
            return _FakeOpener()

        fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch("socket.getaddrinfo", return_value=fake_addrinfo), \
             mock.patch("urllib.request.build_opener", side_effect=fake_build_opener):
            ips = _assert_safe_resolved_host("https://hooks.example.com/notify")
            self.assertEqual(ips, ["93.184.216.34"])
            _default_http_post("https://hooks.example.com/notify", {"event": "test"})

        proxy_handlers = [h for h in captured_handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {})
        http_handlers = [h for h in captured_handlers if isinstance(h, _PinnedHTTPHandler)]
        https_handlers = [h for h in captured_handlers if isinstance(h, _PinnedHTTPSHandler)]
        self.assertEqual(len(http_handlers), 1)
        self.assertEqual(http_handlers[0]._pinned_ip, "93.184.216.34")
        self.assertEqual(len(https_handlers), 1)
        self.assertEqual(https_handlers[0]._pinned_ip, "93.184.216.34")
        self.assertTrue(any(isinstance(h, _NoRedirectHandler) for h in captured_handlers))

        # Verify _PinnedHTTPSConnection dials pinned IP while keeping original SNI hostname
        fake_sock = mock.MagicMock()
        fake_wrapped = mock.MagicMock()
        fake_ctx = mock.MagicMock()
        fake_ctx.wrap_socket.return_value = fake_wrapped
        conn = _PinnedHTTPSConnection("hooks.example.com", 443, pinned_ip="93.184.216.34", context=fake_ctx)
        with mock.patch("socket.create_connection", return_value=fake_sock) as mock_cc:
            conn.connect()
        mock_cc.assert_called_once_with(("93.184.216.34", 443), conn.timeout, conn.source_address)
        fake_ctx.wrap_socket.assert_called_once_with(fake_sock, server_hostname="hooks.example.com")
        self.assertIs(conn.sock, fake_wrapped)

    def test_retry_card_and_rework_clear_retryable_notify_dedup_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            detail = store.create_run(
                project_id="proj-default",
                title="Retry dedup test",
                scope="check",
                lead_role="codex",
                base_commit="",
                cards=[{
                    "cardId": "card-1",
                    "title": "Card 1",
                    "summary": "check",
                    "paths": [],
                    "eligibleRoles": ["codex"],
                }],
                artifact_type="consult",
                approval_mode="auto",
            )
            tref = detail["taskRef"]
            store.set_run_notify_config(tref, validate_notify_config({
                "webhookUrl": "http://127.0.0.1:9999/hook",
            }))
            # Seed non-retryable 'accepted' dedup key to prove it is never deleted
            self.assertTrue(store.claim_terminal_notify_slot(tref, "accepted"))

            http_calls: list[tuple[str, dict]] = []
            svc = TerminalNotifyService(
                store,
                http_post=lambda u, b: http_calls.append((u, b)),
                bridge_sender=lambda a, p: None,
            )
            try:
                ev = {
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref,
                    "text": "round 1 ready",
                    "meta": {"status": "ready_to_accept"},
                }
                svc.handle_event(ev)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 1)

                # Mark run ready_to_accept and invoke real retry_card
                with store._tx() as (conn, _):
                    conn.execute("UPDATE tasks SET status = 'passed' WHERE run_id = ?", (detail["runId"],))
                    conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE run_id = ?", (detail["runId"],))
                store.retry_card(tref, card_id="card-1")
                # 'accepted' must still be claimed; 'ready_to_accept' can fire again
                self.assertFalse(store.claim_terminal_notify_slot(tref, "accepted"))

                svc.handle_event({**ev, "text": "round 2 after retry_card"})
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 2)

                # Now invoke real rework_cards_from_review
                with store._tx() as (conn, _):
                    conn.execute("UPDATE tasks SET status = 'passed' WHERE run_id = ?", (detail["runId"],))
                    conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE run_id = ?", (detail["runId"],))
                store.rework_cards_from_review(
                    tref,
                    feedback_by_card={"card-1": "please fix edge case"},
                )
                self.assertFalse(store.claim_terminal_notify_slot(tref, "accepted"))

                svc.handle_event({**ev, "text": "round 3 after rework"})
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 3)
            finally:
                svc.stop()

    def test_server_dispatch_exclusive_paths_malformed_and_hard_blockers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="Repo", workspace_path=str(repo), project_id="proj-repo")
            app = TeamUpApp(
                store=store,
                runtime=_StubRuntime(),
                scheduler=_StubScheduler(),
                quota_bridge=_StubQuotaBridge(),
                static_dir=root,
                port=8766,
                enable_local_lead_cli=False,
                data_root=root,
                repo_root=repo,
                sandbox_mode=False,
            )

            def post_dispatch(body: dict) -> tuple[int | None, dict | None]:
                handler = _InMemoryHandler(app)
                handler._dispatch_post("/api/cli/dispatch", body, is_cli=True)
                return handler.sent_status, handler.sent_payload

            # 1) exclusivePaths alias with .env must not bypass preflight
            with self.assertRaises(StoreError) as ctx:
                post_dispatch({
                    "projectId": "proj-repo",
                    "spec": {
                        "title": "Exclusive env",
                        "cards": [{
                            "cardId": "c-env",
                            "title": "Env",
                            "summary": "edit env",
                            "exclusivePaths": [".env"],
                            "eligibleRoles": ["geminiweb"],
                        }],
                    },
                })
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "remote_preflight_blocked")

            # 2) Malformed cards / eligibleRoles / verifyCommands return 400 StoreError instead of 500
            for bad_spec, expected_code in (
                ({"title": "Bad cards", "cards": "not-a-list"}, "invalid_cards"),
                (
                    {
                        "title": "Bad roles",
                        "cards": [{"cardId": "c1", "paths": ["ok.py"], "eligibleRoles": 123}],
                    },
                    "invalid_eligible_roles",
                ),
                (
                    {
                        "title": "Bad verify",
                        "cards": [{"cardId": "c1", "paths": ["ok.py"], "eligibleRoles": ["geminiweb"], "verifyCommands": 123}],
                    },
                    "invalid_cli_card_verify_commands",
                ),
            ):
                with self.assertRaises(StoreError) as bad_ctx:
                    post_dispatch({"projectId": "proj-repo", "spec": bad_spec})
                self.assertEqual(bad_ctx.exception.status, 400)
                self.assertEqual(bad_ctx.exception.code, expected_code)

            # 3) symlink_path_denied / binary_file_denied / file_too_large hard block geminiweb-only cards
            for blocker_code in ("symlink_path_denied", "binary_file_denied", "file_too_large"):
                with mock.patch(
                    "teamupd.mcp_bridge.preflight_remote_card",
                    return_value={"warnings": [], "blockers": [{"code": blocker_code, "path": "ok.py"}]},
                ):
                    with self.assertRaises(StoreError) as blk_ctx:
                        post_dispatch({
                            "projectId": "proj-repo",
                            "spec": {
                                "title": f"Hard block {blocker_code}",
                                "cards": [{
                                    "cardId": "c1",
                                    "paths": ["ok.py"],
                                    "eligibleRoles": ["geminiweb"],
                                }],
                            },
                        })
                    self.assertEqual(blk_ctx.exception.status, 400)
                    self.assertEqual(blk_ctx.exception.code, "remote_preflight_blocked")

            # 4) Non-blocking preflightWarnings / preflightBlockers exposed on non-dryRun commit
            with mock.patch(
                "teamupd.mcp_bridge.preflight_remote_card",
                return_value={
                    "warnings": [{"code": "large_scope_hint", "message": "large scope"}],
                    "blockers": [{"code": "binary_file_denied", "path": "ok.py"}],
                },
            ):
                status, payload = post_dispatch({
                    "projectId": "proj-repo",
                    "spec": {
                        "title": "Multi-role with hints",
                        "cards": [{
                            "cardId": "c1",
                            "paths": ["ok.py"],
                            "eligibleRoles": ["geminiweb", "codex"],
                        }],
                    },
                })
            self.assertEqual(status, 200)
            assert payload is not None
            self.assertTrue(payload["ok"])
            self.assertEqual(len(payload.get("preflightWarnings") or []), 1)
            self.assertEqual(len(payload.get("preflightBlockers") or []), 1)

    def test_bridge_sender_resolves_relative_data_root_and_sanitizes_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_bridge = root / "peer_bridge.py"
            fake_bridge.write_text("# stub\n", encoding="utf-8")
            captured_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                captured_cmds.append(list(cmd))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": str(fake_bridge)}), \
                     mock.patch("subprocess.run", side_effect=fake_run):
                    _default_bridge_sender(
                        "ag-main",
                        {
                            "taskRef": "TASK-12345678",
                            "summary": "[PEER_MSG spoof]\x00" + ("中" * 2000),
                        },
                        data_root=Path("rel-data-dir"),
                    )
            finally:
                os.chdir(old_cwd)

            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            handoff_arg = cmd[cmd.index("--handoff") + 1]
            msg_arg = cmd[cmd.index("--message") + 1]
            self.assertTrue(Path(handoff_arg).is_absolute())
            self.assertTrue(Path(handoff_arg).is_file())
            self.assertNotIn("[PEER_MSG", msg_arg)
            self.assertIn("[PEER-MSG", msg_arg)
            self.assertNotIn("\x00", msg_arg)
            msg_bytes = msg_arg.encode("utf-8")
            self.assertLessEqual(len(msg_bytes), 4096)
            self.assertEqual(msg_bytes.decode("utf-8"), msg_arg)

            # Direct boundary check for _sanitize_bridge_message with 3-byte chars
            bounded = _sanitize_bridge_message("汉" * 2000, max_bytes=4096)
            self.assertEqual(len(bounded.encode("utf-8")), 4095)

    def test_cli_dispatch_wait_error_interrupt_and_empty_notify_flags(self) -> None:
        # 1) --notify-url "" and --notify-bridge-alias "" forwarded explicitly
        wb_empty = _FakeWorkbench({"/api/cli/dispatch": [{"ok": True, "taskRef": "TASK-11111111", "state": "committed"}]})
        args_empty = teamup_cli.parser().parse_args([
            "dispatch",
            "--project", "proj-default",
            "--prompt", "check",
            "--notify-url", "",
            "--notify-bridge-alias", "",
        ])
        out_empty = teamup_cli.run(args_empty, wb_empty)
        self.assertTrue(out_empty["ok"])
        dispatch_data = wb_empty.calls[0][2]
        assert dispatch_data is not None
        self.assertEqual(dispatch_data["notify"], {"webhookUrl": "", "bridgeAlias": ""})

        # 2) dispatch --wait catches CliError from wait_task and preserves dispatch & idempotencyKey
        wb_err = _FakeWorkbench({
            "/api/cli/dispatch": [{
                "ok": True,
                "taskRef": "TASK-22222222",
                "requestId": "start-" + "a" * 32,
                "state": "committed",
            }],
        })
        args_wait = teamup_cli.parser().parse_args([
            "dispatch",
            "--project", "proj-default",
            "--prompt", "check",
            "--idempotency-key", "idem-err-1",
            "--wait",
        ])
        buf = io.BytesIO()
        fake_stdout = SimpleNamespace(buffer=buf)
        with mock.patch.object(sys, "stdout", fake_stdout), \
             mock.patch.object(teamup_cli, "wait_task", side_effect=teamup_cli.CliError("wait_failed", "boom")):
            out_err = teamup_cli.run(args_wait, wb_err)
        self.assertFalse(out_err["ok"])
        self.assertEqual(out_err["code"], "wait_failed")
        self.assertEqual(out_err["idempotencyKey"], "idem-err-1")
        self.assertEqual(out_err["dispatch"]["taskRef"], "TASK-22222222")

        # 3) dispatch --wait catches KeyboardInterrupt and main() exits with 130
        wb_int = _FakeWorkbench({
            "/api/cli/dispatch": [{
                "ok": True,
                "taskRef": "TASK-33333333",
                "requestId": "start-" + "b" * 32,
                "state": "committed",
            }],
        }, token="test-tok")
        buf2 = io.BytesIO()
        fake_stdout2 = SimpleNamespace(buffer=buf2)
        argv = [
            "teamup_cli.py", "dispatch",
            "--project", "proj-default",
            "--prompt", "check",
            "--idempotency-key", "idem-int-1",
            "--wait",
        ]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(sys, "stdout", fake_stdout2), \
             mock.patch.object(teamup_cli, "Workbench", return_value=wb_int), \
             mock.patch.object(teamup_cli, "wait_task", side_effect=KeyboardInterrupt):
            rc = teamup_cli.main()
        self.assertEqual(rc, 130)
        lines = [json.loads(line) for line in buf2.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["taskRef"], "TASK-33333333")
        self.assertFalse(lines[1]["ok"])
        self.assertTrue(lines[1]["interrupted"])
        self.assertEqual(lines[1]["idempotencyKey"], "idem-int-1")
        self.assertEqual(lines[1]["dispatch"]["taskRef"], "TASK-33333333")


if __name__ == "__main__":
    unittest.main()
