"""Unit & regression tests for v0.8.4 dispatch --wait, terminal notify hooks, and R2 review fixes."""
from __future__ import annotations

import contextlib
from email.message import Message
import http.server
import hmac
import hashlib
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
from urllib.parse import parse_qs, urlparse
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

    def is_isolated_verify_ready(self, commands=None) -> tuple[bool, str]:
        return True, ""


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

    def _set_run_status(self, tref: str, status: str) -> None:
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET status = ? WHERE task_ref = ?", (status, tref))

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
        self._set_run_status(tref, "ready_to_accept")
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
        self._set_run_status(tref, "ready_to_accept")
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
            self._set_run_status(tref, "accepted")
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
        self._set_run_status(tref, "ready_to_accept")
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
        self._set_run_status(tref, "ready_to_accept")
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

            self._set_run_status(tref, "accepted")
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
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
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

                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE run_id = ?", (detail["runId"],))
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

                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE run_id = ?", (detail["runId"],))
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


class TestCodexR1CliPreflightNotifyFixes(unittest.TestCase):
    """Regression tests for Codex R1 P1-6, P1-7, P2-3, and P2-4."""

    def _make_app(self, root: Path, repo: Path) -> tuple[TeamUpStore, TeamUpApp]:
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
        return store, app

    def test_p1_6_strict_dispatch_cancelled_before_approval_never_reports_approved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            store, app = self._make_app(root, repo)

            class _LiveWorkbench:
                token = ""

                def call(self, endpoint: str, *, query: dict | None = None, data: dict | None = None, timeout: float | None = None):
                    h = _InMemoryHandler(app)
                    if data is not None:
                        h._dispatch_post(endpoint, data, is_cli=True)
                    else:
                        qs = query or {}
                        h._dispatch_get(endpoint, {k: [v] for k, v in qs.items()}, is_cli=True)
                    assert h.sent_payload is not None
                    return h.sent_payload

                def wait_for_event(self, project_id: str, cursor: int, deadline: float):
                    return cursor

            wb = _LiveWorkbench()
            idem_key = "strict-cancel-idem-1"
            p = teamup_cli.parser()

            # 1) Initial strict dispatch -> pending_approval
            spec_file = root / "spec.json"
            spec_file.write_text(json.dumps({
                "title": "Strict cancel test",
                "cards": [{
                    "cardId": "c-1",
                    "title": "Edit app.py",
                    "summary": "edit",
                    "paths": ["app.py"],
                    "eligibleRoles": ["codex"],
                }],
            }), encoding="utf-8")
            args_init = p.parse_args([
                "dispatch", "--project", "proj-repo",
                "--spec-file", str(spec_file),
                "--approval-mode", "strict",
                "--idempotency-key", idem_key,
            ])
            out1 = teamup_cli.run(args_init, wb)
            self.assertTrue(out1["ok"])
            self.assertEqual(out1["state"], "pending_approval")
            tref = out1["taskRef"]

            # 2) Cancel the run before approval
            store.cancel_run(tref, prune=False)

            # 3) Replay with same idempotency key + --wait --wait-until approved -> MUST fail as task_cancelled
            args_approved = p.parse_args([
                "dispatch", "--project", "proj-repo",
                "--spec-file", str(spec_file),
                "--approval-mode", "strict",
                "--idempotency-key", idem_key,
                "--wait", "--wait-until", "approved", "--wait-timeout", "10",
            ])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                out_approved = teamup_cli.run(args_approved, wb)
            self.assertFalse(out_approved["ok"])
            self.assertEqual(out_approved["event"], "cancelled")
            self.assertEqual(out_approved["code"], "task_cancelled")
            self.assertEqual(out_approved["dispatch"]["state"], "cancelled")

            # 4) Replay with --wait --wait-until terminal -> still returns ok=True, event=cancelled
            args_terminal = p.parse_args([
                "dispatch", "--project", "proj-repo",
                "--spec-file", str(spec_file),
                "--approval-mode", "strict",
                "--idempotency-key", idem_key,
                "--wait", "--wait-until", "terminal", "--wait-timeout", "10",
            ])
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                out_terminal = teamup_cli.run(args_terminal, wb)
            self.assertTrue(out_terminal["ok"])
            self.assertEqual(out_terminal["event"], "cancelled")

    def test_p1_7_exclusive_geminiweb_code_card_calls_real_verify_checker_and_blocks_missing_image(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _store, app = self._make_app(root, repo)

            checker_calls: list[list] = []

            def fake_checker(commands=None):
                checker_calls.append(list(commands or []))
                return False, "docker_image_missing: teamup-python-git:3.12-slim"

            app.mcp_bridge = SimpleNamespace(_check_isolated_verify_ready=fake_checker)

            def post_dispatch(body: dict) -> tuple[int | None, dict | None]:
                h = _InMemoryHandler(app)
                h._dispatch_post("/api/cli/dispatch", body, is_cli=True)
                return h.sent_status, h.sent_payload

            exclusive_body = {
                "projectId": "proj-repo",
                "spec": {
                    "title": "Geminiweb code card with git verify",
                    "cards": [{
                        "cardId": "c-gw",
                        "title": "Edit ok.py",
                        "summary": "update ok.py",
                        "paths": ["ok.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": [{"name": "git-check", "cmd": "git status", "requiresGit": True}],
                    }],
                },
            }

            # 1) dryRun surfaces git_verify_image_unavailable blocker and calls the real checker
            status_dry, dry_payload = post_dispatch({**exclusive_body, "dryRun": True})
            self.assertEqual(status_dry, 200)
            assert dry_payload is not None
            self.assertTrue(len(checker_calls) >= 1)
            self.assertTrue(
                any(b.get("code") == "git_verify_image_unavailable" for b in dry_payload.get("preflightBlockers", []))
            )

            # 2) Non-dryRun exclusive geminiweb card fails with HTTP 400 remote_preflight_blocked
            with self.assertRaises(StoreError) as ctx:
                post_dispatch(exclusive_body)
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "remote_preflight_blocked")

            # 3) Card with local fallback role (codex) is still allowed to enqueue
            fallback_body = {
                "projectId": "proj-repo",
                "spec": {
                    "title": "Multi-role code card with git verify",
                    "cards": [{
                        "cardId": "c-multi",
                        "title": "Edit ok.py",
                        "summary": "update ok.py",
                        "paths": ["ok.py"],
                        "eligibleRoles": ["geminiweb", "codex"],
                        "verifyCommands": [{"name": "git-check", "cmd": "git status", "requiresGit": True}],
                    }],
                },
            }
            status_ok, ok_payload = post_dispatch(fallback_body)
            self.assertEqual(status_ok, 200)
            assert ok_payload is not None
            self.assertTrue(ok_payload["ok"])
            self.assertTrue(
                any(b.get("code") == "git_verify_image_unavailable" for b in ok_payload.get("preflightBlockers", []))
            )

    def test_p2_3_per_channel_dedup_retry_and_bridge_failure_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = TeamUpStore(root / "teamup.sqlite3")
            detail = store.create_run(
                project_id="proj-default",
                title="Per-channel notify",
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
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
            store.set_run_notify_config(tref, validate_notify_config({
                "webhookUrl": "http://127.0.0.1:9999/hook",
                "bridgeAlias": "ag-main",
            }))

            # 1) HTTP times out (fails all retries) while bridge succeeds; replay retries ONLY HTTP, never duplicates bridge
            fail_http = {"flag": True}
            http_attempts = 0
            http_succeeded: list[dict] = []
            bridge_calls: list[tuple[str, dict]] = []

            def flaky_http(url: str, body: dict) -> None:
                nonlocal http_attempts
                http_attempts += 1
                if fail_http["flag"]:
                    raise TimeoutError("webhook timeout")
                http_succeeded.append(body)

            svc = TerminalNotifyService(
                store,
                http_post=flaky_http,
                bridge_sender=lambda a, p: bridge_calls.append((a, p)),
                max_retries=2,
                retry_delay_sec=0.0,
            )
            try:
                ev = {
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref,
                    "text": "ready round 1",
                    "meta": {"status": "ready_to_accept"},
                }
                svc.handle_event(ev)
                self.assertTrue(svc.flush(timeout=5.0))
                # HTTP tried 1 + 2 retries = 3 times and failed; bridge succeeded once
                self.assertEqual(http_attempts, 3)
                self.assertEqual(len(http_succeeded), 0)
                self.assertEqual(len(bridge_calls), 1)

                # Replay with HTTP now healthy -> HTTP succeeds once, bridge NOT re-sent
                fail_http["flag"] = False
                svc.handle_event(ev)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_succeeded), 1)
                self.assertEqual(len(bridge_calls), 1)

                # Third replay -> neither channel re-sent
                svc.handle_event(ev)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_succeeded), 1)
                self.assertEqual(len(bridge_calls), 1)
            finally:
                svc.stop()

            # 2) _default_bridge_sender raises on missing script and on non-zero returncode, releasing bridge slot
            with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": ""}, clear=False):
                with self.assertRaises(RuntimeError) as ctx_missing:
                    _default_bridge_sender("ag-main", {"taskRef": tref}, data_root=root)
                self.assertEqual(str(ctx_missing.exception), "bridge_script_missing")

            missing_path = root / "does_not_exist.py"
            with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": str(missing_path)}, clear=False):
                with self.assertRaises(RuntimeError) as ctx_missing2:
                    _default_bridge_sender("ag-main", {"taskRef": tref}, data_root=root)
                self.assertEqual(str(ctx_missing2.exception), "bridge_script_missing")

            fake_bridge = root / "bridge_fail.py"
            fake_bridge.write_text("# stub\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": str(fake_bridge)}, clear=False), \
                 mock.patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=2, stdout="", stderr="err")):
                with self.assertRaises(RuntimeError) as ctx_rc:
                    _default_bridge_sender("ag-main", {"taskRef": tref}, data_root=root)
                self.assertEqual(str(ctx_rc.exception), "bridge_sender_failed:2")

            # Verify bridge failure inside TerminalNotifyService releases the bridge slot for subsequent delivery
            detail2 = store.create_run(
                project_id="proj-default",
                title="Bridge fail release",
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
            tref2 = detail2["taskRef"]
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref2,))
            store.set_run_notify_config(tref2, validate_notify_config({"bridgeAlias": "ag-main"}))
            svc2 = TerminalNotifyService(
                store,
                http_post=lambda u, b: None,
                data_root=root,
                max_retries=1,
                retry_delay_sec=0.0,
            )
            try:
                ev2 = {
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref2,
                    "text": "done",
                    "meta": {"status": "ready_to_accept"},
                }
                with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": ""}, clear=False):
                    svc2.handle_event(ev2)
                    self.assertTrue(svc2.flush(timeout=5.0))
                # Slot was released on missing script; now with working script it succeeds
                bridge_ok_runs: list[list[str]] = []

                def ok_run(argv, **kwargs):
                    bridge_ok_runs.append(list(argv))
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                with mock.patch.dict(os.environ, {"TEAMUP_PEER_BRIDGE_SCRIPT": str(fake_bridge)}, clear=False), \
                     mock.patch.object(subprocess, "run", side_effect=ok_run):
                    svc2.handle_event(ev2)
                    self.assertTrue(svc2.flush(timeout=5.0))
                self.assertEqual(len(bridge_ok_runs), 1)
            finally:
                svc2.stop()

    def test_p2_4_stale_failure_callback_after_retry_and_rework_does_not_fire_or_pollute_next_round(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = TeamUpStore(root / "teamup.sqlite3")
            detail = store.create_run(
                project_id="proj-default",
                title="Epoch concurrency test",
                scope="check",
                lead_role="codex",
                base_commit="",
                cards=[{
                    "cardId": "card-1",
                    "title": "Card 1",
                    "summary": "check",
                    "paths": [],
                    "eligibleRoles": ["codex"],
                    "maxAttempts": 1,
                }],
                artifact_type="consult",
                approval_mode="auto",
            )
            tref = detail["taskRef"]
            store.set_run_notify_config(tref, validate_notify_config({
                "webhookUrl": "http://127.0.0.1:9999/hook",
                "events": ["failed", "ready_to_accept"],
            }))

            http_calls: list[tuple[str, dict]] = []
            svc = TerminalNotifyService(
                store,
                http_post=lambda u, b: http_calls.append((u, b)),
                bridge_sender=lambda a, p: None,
                max_retries=0,
                retry_delay_sec=0.0,
            )
            paused_events: list[dict] = []
            pause_mode = {"active": True}

            def on_event(ev: dict) -> None:
                if pause_mode["active"] and ev.get("kind") == "workbench_sync" and (ev.get("meta") or {}).get("status") == "failed":
                    paused_events.append(ev)
                    return
                svc.handle_event(ev)

            store._on_event = on_event

            try:
                # --- Round 1: claim & fail card -> store emits failed event with notifyEpoch=1, paused before delivery ---
                job1 = store.claim_next_dispatch(available_roles={"codex"})
                assert job1 is not None
                store.finish_dispatch(job1["dispatchId"], passed=False, reason_code="headless_cli_failed", summary="round 1 fail")
                self.assertEqual(len(paused_events), 1)
                stale_ev_1 = paused_events[0]
                self.assertEqual(stale_ev_1["meta"]["notifyEpoch"], 1)
                self.assertEqual(stale_ev_1["meta"]["roundSeq"], 1)

                # Retry card -> runs.status = 'running', notify_epoch = 2
                store.retry_card(tref, card_id="card-1")
                self.assertEqual(store.get_run_detail(tref)["notifyEpoch"], 2)

                # Release stale round-1 failure callback AFTER retry_card -> must be rejected and NOT sent
                svc.handle_event(stale_ev_1)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 0)

                # --- Round 2: real failure in epoch 2 MUST be delivered cleanly ---
                pause_mode["active"] = False
                job2 = store.claim_next_dispatch(available_roles={"codex"})
                assert job2 is not None
                store.finish_dispatch(job2["dispatchId"], passed=False, reason_code="headless_cli_failed", summary="round 2 fail")
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 1)
                self.assertEqual(http_calls[0][1]["status"], "failed")

                # --- Round 3: rework_cards_from_review bumps notify_epoch to 3; stale round-2 failure must not fire ---
                pause_mode["active"] = True
                paused_events.clear()
                store.rework_cards_from_review(tref, feedback_by_card={"card-1": "fix issue"})
                self.assertEqual(store.get_run_detail(tref)["notifyEpoch"], 3)

                # Replay stale epoch-2 event while epoch is 3 -> must NOT send or pollute epoch 3
                stale_ev_2 = {
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref,
                    "text": "stale round 2 fail",
                    "meta": {"status": "failed", "notifyEpoch": 2, "roundSeq": 2},
                }
                svc.handle_event(stale_ev_2)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 1)

                # Real failure in epoch 3 -> delivered cleanly!
                pause_mode["active"] = False
                job3 = store.claim_next_dispatch(available_roles={"codex"})
                assert job3 is not None
                store.finish_dispatch(job3["dispatchId"], passed=False, reason_code="headless_cli_failed", summary="round 3 fail")
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 2)
                self.assertEqual(http_calls[1][1]["status"], "failed")
            finally:
                svc.stop()

    def test_b_p1_2_empty_verify_commands_code_card_blocked_and_check_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _store, app = self._make_app(root, repo)

            checker_calls: list[list] = []

            def fake_checker(commands=None):
                checker_calls.append(list(commands or []))
                return False, "docker daemon unavailable"

            app.mcp_bridge = SimpleNamespace(_check_isolated_verify_ready=fake_checker)

            def post_dispatch(body: dict):
                h = _InMemoryHandler(app)
                h._dispatch_post("/api/cli/dispatch", body, is_cli=True)
                return h.sent_status, h.sent_payload

            empty_body = {
                "projectId": "proj-repo",
                "spec": {
                    "title": "Empty verify geminiweb code card",
                    "cards": [{
                        "cardId": "c-empty",
                        "title": "Edit ok.py",
                        "summary": "update",
                        "paths": ["ok.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": [],
                    }],
                },
            }
            with self.assertRaises(StoreError) as ctx:
                post_dispatch(empty_body)
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "remote_preflight_blocked")
            codes = {b.get("code") for b in ctx.exception.details.get("preflightBlockers", [])}
            self.assertIn("isolated_verify_unavailable", codes)
            self.assertEqual(checker_calls, [[]])

            seen_flags: list[bool] = []

            def fake_pf(repo_path, *, role, paths, verify_commands=None, verify_checker=None, check_verify_when_empty=False):
                seen_flags.append(check_verify_when_empty)
                return {"ok": True, "warnings": [], "blockers": []}

            with mock.patch("teamupd.mcp_bridge.preflight_remote_card", new=fake_pf):
                status, _ = post_dispatch({**empty_body, "dryRun": True})
            self.assertEqual(status, 200)
            self.assertEqual(seen_flags, [True])

    def test_b_p2_5_multicard_verify_checker_cached_once_per_image_tuple(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _store, app = self._make_app(root, repo)

            checker_calls: list[list] = []

            def fake_checker(commands=None):
                checker_calls.append(list(commands or []))
                return True, ""

            app.mcp_bridge = SimpleNamespace(_check_isolated_verify_ready=fake_checker)
            cards = [
                {
                    "cardId": f"c-{i}",
                    "title": f"Edit file {i}",
                    "summary": "update",
                    "paths": [f"src/file_{i}.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [f"python -m pytest tests/test_{i}.py"],
                }
                for i in range(4)
            ]
            h = _InMemoryHandler(app)
            h._dispatch_post("/api/cli/dispatch", {
                "projectId": "proj-repo",
                "spec": {"title": "Batch geminiweb cards", "cards": cards},
            }, is_cli=True)
            self.assertEqual(h.sent_status, 200)
            assert h.sent_payload is not None
            self.assertTrue(h.sent_payload["ok"])
            self.assertEqual(len(checker_calls), 1)

    def test_b_p2_5_idempotent_replay_short_circuits_before_docker_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _store, app = self._make_app(root, repo)

            app.mcp_bridge = SimpleNamespace(
                _check_isolated_verify_ready=lambda commands=None: (True, ""),
            )
            body = {
                "projectId": "proj-repo",
                "requestId": "start-replay-docker-guard-1",
                "spec": {
                    "title": "Replay with docker down",
                    "cards": [{
                        "cardId": "c1",
                        "title": "Edit ok.py",
                        "summary": "update",
                        "paths": ["ok.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": ["python -m pytest tests/test_a.py"],
                    }],
                },
            }

            def post_dispatch(payload: dict):
                h = _InMemoryHandler(app)
                h._dispatch_post("/api/cli/dispatch", payload, is_cli=True)
                return h.sent_status, h.sent_payload

            status1, payload1 = post_dispatch(body)
            self.assertEqual(status1, 200)
            assert payload1 is not None

            def exploding_checker(commands=None):
                raise AssertionError("Docker probe must not run during idempotent replay")

            app.mcp_bridge = SimpleNamespace(_check_isolated_verify_ready=exploding_checker)
            status2, payload2 = post_dispatch({**body, "title": "changed title"})
            self.assertEqual(status2, 200)
            assert payload2 is not None
            self.assertTrue(payload2["ok"])
            self.assertEqual(payload2["taskRef"], payload1["taskRef"])
            self.assertEqual(payload2["requestId"], body["requestId"])

    def test_b_p2_4_stale_review_blocked_strict_status_guard_with_and_without_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = TeamUpStore(root / "teamup.sqlite3")
            http_calls: list[dict] = []
            svc = TerminalNotifyService(
                store,
                http_post=lambda u, b: http_calls.append(b),
                bridge_sender=lambda a, p: None,
                max_retries=0,
                retry_delay_sec=0.0,
            )

            def make_run(tag: str, status: str) -> str:
                detail = store.create_run(
                    project_id="proj-default", title=f"Run {tag}", scope="check",
                    lead_role="codex", base_commit="",
                    cards=[{"cardId": "card-1", "title": "c", "summary": "s", "paths": [], "eligibleRoles": ["codex"]}],
                    artifact_type="consult", approval_mode="auto",
                )
                tref = detail["taskRef"]
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = ? WHERE task_ref = ?", (status, tref))
                store.set_run_notify_config(tref, validate_notify_config({
                    "webhookUrl": f"https://hooks.example.com/{tag}",
                    "events": ["review_blocked", "ready_to_accept", "failed", "accepted", "cancelled"],
                }))
                return tref

            try:
                tref_ok = make_run("ok", "ready_to_accept")
                tref_acc = make_run("acc", "accepted")
                tref_cxl = make_run("cxl", "cancelled")
                for tref in (tref_ok, tref_acc, tref_cxl):
                    svc.handle_event({
                        "kind": "review_blocked",
                        "taskRef": tref,
                        "text": "late review blocked",
                        "meta": {"status": "review_blocked"},
                    })
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(http_calls), 1)
                self.assertEqual(http_calls[0]["taskRef"], tref_ok)

                with store._tx() as (conn, _):
                    n_rows = conn.execute(
                        "SELECT COUNT(*) AS c FROM terminal_notify_dedup WHERE task_ref IN (?, ?)",
                        (tref_acc, tref_cxl),
                    ).fetchone()["c"]
                self.assertEqual(n_rows, 0)

                # Direct store mapping checks for all guarded statuses.
                tref_map = make_run("map", "ready_to_accept")
                self.assertTrue(store.claim_terminal_notify_slot(tref_map, "k1", expected_status="review_blocked"))
                self.assertFalse(store.claim_terminal_notify_slot(tref_map, "k2", expected_status="failed"))
                self.assertFalse(store.claim_terminal_notify_slot(tref_map, "k3", expected_status="accepted"))
                self.assertFalse(store.claim_terminal_notify_slot(tref_map, "k4", expected_status="cancelled"))
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'failed' WHERE task_ref = ?", (tref_map,))
                self.assertTrue(store.claim_terminal_notify_slot(tref_map, "k5", expected_status="failed"))
                self.assertFalse(store.claim_terminal_notify_slot(tref_map, "k6", expected_status="ready_to_accept"))
            finally:
                svc.stop()


class TestCodexR2ServerNotifyCliFixes(unittest.TestCase):
    """Regression tests for Codex R2 P1-5, P2-2, P2-3, and P2-5."""

    def _make_store_app(self, root: Path, project_id: str, ws_path: Path):
        ws_path.mkdir(parents=True, exist_ok=True)
        (ws_path / "ok.py").write_text("x = 1\n", encoding="utf-8")
        store = TeamUpStore(root / "teamup.sqlite3")
        store.create_project(name=project_id, workspace_path=str(ws_path), project_id=project_id)
        app = TeamUpApp(
            store=store,
            runtime=_StubRuntime(),
            scheduler=_StubScheduler(),
            quota_bridge=_StubQuotaBridge(),
            static_dir=root,
            port=8766,
            enable_local_lead_cli=False,
            data_root=root,
            repo_root=ws_path,
            sandbox_mode=False,
        )
        return store, app

    @staticmethod
    def _post_dispatch(app: TeamUpApp, body: dict):
        h = _InMemoryHandler(app)
        h._dispatch_post("/api/cli/dispatch", body, is_cli=True)
        return h.sent_status, h.sent_payload

    def test_p1_5_missing_workspace_blocks_new_code_but_allows_idempotent_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_dir = root / "missing-ws"
            store, app = self._make_store_app(root, "proj-missing", root / "real-repo")
            store.create_project(
                name="proj-missing-dir",
                workspace_path=str(missing_dir),
                project_id="proj-nodir-code",
            )

            def failing_checker(commands=None):
                return False, "docker_image_missing: teamup-python-git:3.12-slim"

            app.mcp_bridge = SimpleNamespace(_check_isolated_verify_ready=failing_checker)

            body = {
                "projectId": "proj-nodir-code",
                "artifactType": "code",
                "baseCommit": "b" * 40,
                "requestId": "start-missing-p15-1",
                "spec": {
                    "title": "Missing workspace code card",
                    "cards": [{
                        "cardId": "c-miss",
                        "title": "Edit a.py",
                        "summary": "update a.py",
                        "paths": ["src/a.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": [],
                    }],
                },
            }

            # 1) dryRun lists both workspace_missing and image blocker
            status_dry, dry = self._post_dispatch(app, {**body, "dryRun": True})
            self.assertEqual(status_dry, 200)
            assert dry is not None
            blockers = dry.get("preflightBlockers") or []
            codes = {b.get("code") for b in blockers}
            self.assertIn("workspace_missing", codes)
            self.assertTrue(codes & {"isolated_verify_unavailable", "git_verify_image_unavailable"})
            for b in blockers:
                self.assertEqual(b.get("cardId"), "c-miss")
            img_blocker = next(
                b for b in blockers
                if b.get("code") in ("isolated_verify_unavailable", "git_verify_image_unavailable")
            )
            self.assertTrue(img_blocker.get("images"))

            # 2) Formal dispatch raises HTTP 400 and creates NO run
            with self.assertRaises(StoreError) as ctx:
                self._post_dispatch(app, body)
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn(ctx.exception.code, ("workspace_missing", "remote_preflight_blocked"))
            err_codes = {b.get("code") for b in ctx.exception.details.get("preflightBlockers", [])}
            self.assertIn("workspace_missing", err_codes)
            self.assertTrue(err_codes & {"isolated_verify_unavailable", "git_verify_image_unavailable"})
            self.assertIsNone(store.get_run_by_request_id("start-missing-p15-1"))

            # 3) Existing requestId idempotent replay short-circuits even after workspace dir disappears
            app.mcp_bridge = SimpleNamespace(
                _check_isolated_verify_ready=lambda commands=None: (True, ""),
            )
            real_ws = root / "real-repo"
            replay_body = {
                "projectId": "proj-missing",
                "requestId": "start-replay-p15-keep",
                "baseCommit": "a" * 40,
                "spec": {
                    "title": "Replayable task",
                    "cards": [{
                        "cardId": "c-rp",
                        "title": "Edit ok.py",
                        "summary": "update",
                        "paths": ["ok.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": ["python -m pytest tests/test_x.py"],
                    }],
                },
            }
            st1, p1 = self._post_dispatch(app, replay_body)
            self.assertEqual(st1, 200)
            assert p1 is not None
            tref1 = p1["taskRef"]

            real_ws.rename(root / "real-repo-moved")
            self.assertFalse(real_ws.is_dir())

            def exploding_checker(commands=None):
                raise AssertionError("checker must not run on idempotent replay")

            app.mcp_bridge = SimpleNamespace(_check_isolated_verify_ready=exploding_checker)
            st2, p2 = self._post_dispatch(app, {**replay_body, "title": "changed"})
            self.assertEqual(st2, 200)
            assert p2 is not None
            self.assertTrue(p2["ok"])
            self.assertEqual(p2["taskRef"], tref1)

    def test_p2_2_queued_stale_notify_dropped_before_delivery_and_new_epoch_sends(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")

            def make_run(title: str) -> str:
                detail = store.create_run(
                    project_id="proj-default",
                    title=title,
                    scope="check",
                    lead_role="codex",
                    base_commit="",
                    cards=[{
                        "cardId": "card-1",
                        "title": title,
                        "summary": "check",
                        "paths": [],
                        "eligibleRoles": ["codex"],
                    }],
                    artifact_type="consult",
                    approval_mode="auto",
                )
                return detail["taskRef"]

            tref_a = make_run("Task A")
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref_a,))
            store.set_run_notify_config(tref_a, validate_notify_config({
                "webhookUrl": "https://hooks.example.com/task-a",
                "bridgeAlias": "ag-a",
                "events": ["ready_to_accept", "failed"],
            }))

            tref_b = make_run("Task B")
            job_b1 = store.claim_next_dispatch(available_roles={"codex"})
            assert job_b1 is not None and job_b1["taskRef"] == tref_b
            store.finish_dispatch(job_b1["dispatchId"], passed=False, reason_code="headless_cli_failed", summary="B fail 1")
            store.set_run_notify_config(tref_b, validate_notify_config({
                "webhookUrl": "https://hooks.example.com/task-b",
                "bridgeAlias": "ag-b",
                "events": ["ready_to_accept", "failed"],
            }))

            a_started = threading.Event()
            release_a = threading.Event()
            a_http: list[dict] = []
            b_http: list[dict] = []
            b_bridge: list[dict] = []

            def fake_http(url: str, body: dict) -> None:
                if url.endswith("/task-a"):
                    a_started.set()
                    release_a.wait(timeout=5.0)
                    a_http.append(body)
                else:
                    b_http.append(body)

            def fake_bridge(alias: str, payload: dict) -> None:
                if alias == "ag-b":
                    b_bridge.append(payload)

            svc = TerminalNotifyService(
                store,
                http_post=fake_http,
                bridge_sender=fake_bridge,
                max_retries=1,
                retry_delay_sec=0.0,
            )
            try:
                svc.handle_event({
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref_a,
                    "text": "A round 1 ready",
                    "meta": {"status": "ready_to_accept", "notifyEpoch": 1},
                })
                self.assertTrue(a_started.wait(timeout=2.0))

                # B enqueues while worker is blocked inside A's HTTP request
                svc.handle_event({
                    "kind": "run_failed",
                    "projectId": "proj-default",
                    "taskId": tref_b,
                    "text": "B round 1 failed",
                    "meta": {"status": "failed", "notifyEpoch": 1},
                })
                store.retry_card(tref_b, card_id="card-1")
                self.assertEqual(store.get_run_detail(tref_b)["notifyEpoch"], 2)
                self.assertEqual(str(store.get_run_detail(tref_b)["status"]).lower(), "running")

                release_a.set()
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(a_http), 1)
                self.assertEqual(a_http[0].get("notifyEpoch"), 1)
                self.assertEqual(b_http, [])
                self.assertEqual(b_bridge, [])

                # New epoch failure for B delivers normally with notifyEpoch=2
                job_b2 = store.claim_next_dispatch(available_roles={"codex"})
                assert job_b2 is not None and job_b2["taskRef"] == tref_b
                store.finish_dispatch(job_b2["dispatchId"], passed=False, reason_code="headless_cli_failed", summary="B fail 2")
                svc.handle_event({
                    "kind": "run_failed",
                    "projectId": "proj-default",
                    "taskId": tref_b,
                    "text": "B round 2 failed",
                    "meta": {"status": "failed", "notifyEpoch": 2},
                })
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(len(b_http), 1)
                self.assertEqual(len(b_bridge), 1)
                self.assertEqual(b_http[0].get("notifyEpoch"), 2)
                self.assertEqual(b_bridge[0].get("notifyEpoch"), 2)
                self.assertEqual(b_http[0].get("status"), "failed")
            finally:
                release_a.set()
                svc.stop()

    def test_p2_3_feishu_business_code_failure_releases_slot_and_generic_ok(self) -> None:
        feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook"
        generic_url = "https://hooks.example.com/notify"

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n: int = -1) -> bytes:
                return self._payload[:n]

        fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        def post_with_response(url: str, payload: bytes) -> None:
            holder = SimpleNamespace(body=payload)
            opener = SimpleNamespace(open=lambda req, timeout=None: _FakeResp(holder.body))
            with mock.patch("socket.getaddrinfo", return_value=fake_addrinfo), \
                 mock.patch("urllib.request.build_opener", return_value=opener):
                _default_http_post(url, {"msg_type": "text"})

        # Direct business-code & JSON validation
        with self.assertRaises(RuntimeError):
            post_with_response(feishu_url, b'{"code":19024,"msg":"Key Words Not Found"}')
        with self.assertRaises(RuntimeError):
            post_with_response(feishu_url, b'{"StatusCode":19024,"StatusMessage":"bad"}')
        with self.assertRaises(RuntimeError):
            post_with_response(feishu_url, b'not-json')
        with self.assertRaises(RuntimeError):
            post_with_response(feishu_url, b'[1,2,3]')
        # Feishu success code 0 and generic webhook non-zero body both succeed on HTTP 200
        post_with_response(feishu_url, b'{"code":0,"msg":"success"}')
        post_with_response(generic_url, b'{"code":19024,"msg":"Key Words Not Found"}')
        post_with_response(generic_url, b'ok')

        # End-to-end slot release: all retries fail with code 19024 -> slot freed -> replay with code 0 succeeds
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            detail = store.create_run(
                project_id="proj-default",
                title="Feishu retry",
                scope="check",
                lead_role="codex",
                base_commit="",
                cards=[{
                    "cardId": "card-1", "title": "c", "summary": "s", "paths": [], "eligibleRoles": ["codex"],
                }],
                artifact_type="consult",
                approval_mode="auto",
            )
            tref = detail["taskRef"]
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
            store.set_run_notify_config(tref, validate_notify_config({"webhookUrl": feishu_url}))

            state = {"payload": b'{"code":19024,"msg":"Key Words Not Found"}', "calls": 0, "ok_bodies": []}

            def http_post(u: str, body: dict) -> None:
                state["calls"] += 1
                payload = state["payload"]
                opener = SimpleNamespace(open=lambda req, timeout=None: _FakeResp(payload))
                with mock.patch("socket.getaddrinfo", return_value=fake_addrinfo), \
                     mock.patch("urllib.request.build_opener", return_value=opener):
                    _default_http_post(u, body)
                state["ok_bodies"].append(body)

            svc = TerminalNotifyService(
                store,
                http_post=http_post,
                bridge_sender=lambda a, p: None,
                max_retries=2,
                retry_delay_sec=0.0,
            )
            try:
                ev = {
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref,
                    "text": "done",
                    "meta": {"status": "ready_to_accept", "notifyEpoch": 1},
                }
                svc.handle_event(ev)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(state["calls"], 3)
                self.assertEqual(state["ok_bodies"], [])

                # Slot was released on business failure: replay with Feishu code=0 now delivers
                state["payload"] = b'{"code":0,"msg":"success"}'
                svc.handle_event(ev)
                self.assertTrue(svc.flush(timeout=5.0))
                self.assertEqual(state["calls"], 4)
                self.assertEqual(len(state["ok_bodies"]), 1)
            finally:
                svc.stop()

    def test_p2_5_real_workbench_call_and_dispatch_output_preserve_blockers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            _store, app = self._make_store_app(root, "proj-repo", repo)
            app.mcp_bridge = SimpleNamespace(
                _check_isolated_verify_ready=lambda commands=None: (
                    False, "docker_image_missing: teamup-python-git:3.12-slim",
                ),
            )

            token = "tok-r2-p25-test-0123456789abcdef"

            class _Handler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format, *args):
                    pass

                def _write_json(self, status: int, payload: dict) -> None:
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    parsed = urlparse(self.path)
                    if parsed.path == "/api/cli/proof":
                        challenge = (parse_qs(parsed.query).get("challenge") or [""])[0]
                        proof = hmac.new(
                            token.encode("ascii"),
                            ("teamup.cli_session.v1:" + challenge).encode("ascii"),
                            hashlib.sha256,
                        ).hexdigest()
                        self._write_json(200, {"proof": proof})
                        return
                    self._write_json(404, {"ok": False, "code": "not_found"})

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8"))
                    if self.path == "/api/cli/dispatch":
                        h = _InMemoryHandler(app)
                        try:
                            h._dispatch_post(self.path, body, is_cli=True)
                            self._write_json(h.sent_status or 200, h.sent_payload or {"ok": True})
                        except StoreError as exc:
                            self._write_json(
                                exc.status,
                                {"ok": False, "code": exc.code, "error": exc.message, **exc.details},
                            )
                        return
                    self._write_json(404, {"ok": False, "code": "not_found"})

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()

            wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
            wb.port = int(srv.server_address[1])
            wb.token = token

            spec = {
                "title": "Exclusive geminiweb git verify",
                "cards": [{
                    "cardId": "c-img",
                    "title": "Edit ok.py",
                    "summary": "edit ok.py",
                    "paths": ["ok.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "git-check", "cmd": "git status", "requiresGit": True}],
                }],
            }
            req_body = {"projectId": "proj-repo", "spec": spec, "baseCommit": "a" * 40}

            try:
                # 1) Real Workbench.call() extracts filtered preflightBlockers and clear error
                with self.assertRaises(teamup_cli.CliError) as ctx:
                    wb.call("/api/cli/dispatch", data=req_body)
                self.assertEqual(ctx.exception.code, "remote_preflight_blocked")
                self.assertIn("镜像", str(ctx.exception.error))
                blockers = ctx.exception.details.get("preflightBlockers") or []
                img_items = [b for b in blockers if b.get("code") == "git_verify_image_unavailable"]
                self.assertTrue(img_items)
                self.assertEqual(img_items[0].get("cardId"), "c-img")
                self.assertTrue(img_items[0].get("images"))
                self.assertTrue(all("path" not in b for b in blockers))

                # 2) Full dispatch CLI flow via run() returns JSON error with preflightBlockers
                spec_file = root / "spec.json"
                spec_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
                args = teamup_cli.parser().parse_args([
                    "dispatch",
                    "--project", "proj-repo",
                    "--spec-file", str(spec_file),
                ])
                out = teamup_cli.run(args, wb)
                self.assertFalse(out["ok"])
                self.assertEqual(out["code"], "remote_preflight_blocked")
                self.assertIn("镜像", str(out["error"]))
                self.assertIn("隔离", str(out["error"]))
                out_items = [
                    b for b in (out.get("preflightBlockers") or [])
                    if b.get("code") == "git_verify_image_unavailable"
                ]
                self.assertTrue(out_items)
                self.assertEqual(out_items[0]["cardId"], "c-img")
                self.assertTrue(out_items[0]["images"])
                json.dumps(out, ensure_ascii=False, allow_nan=False)
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5.0)


    def test_local_role_missing_workspace_prefix_and_card_id_preserved_in_workbench_call(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _store, app = self._make_store_app(root, "proj-real", root / "real-ws")
            missing_dir = root / "missing-local-ws"
            _store.create_project(name="LocalMissing", workspace_path=str(missing_dir), project_id="proj-local-nodir")

            req_body = {
                "projectId": "proj-local-nodir",
                "artifactType": "code",
                "baseCommit": "a" * 40,
                "spec": {
                    "title": "Local role missing workspace",
                    "cards": [
                        {
                            "cardId": "Card-1",
                            "title": "C1",
                            "summary": "edit",
                            "paths": ["src/a.py"],
                            "eligibleRoles": ["codex"],
                            "verifyCommands": [],
                        },
                        {
                            "cardId": "a",
                            "title": "C2",
                            "summary": "edit",
                            "paths": ["src/b.py"],
                            "eligibleRoles": ["codex"],
                            "verifyCommands": [],
                        },
                    ],
                },
            }

            with self.assertRaises(StoreError) as ctx_srv:
                self._post_dispatch(app, req_body)
            self.assertEqual(ctx_srv.exception.code, "workspace_missing")
            self.assertTrue(str(ctx_srv.exception.message).startswith("任务预检未通过："), ctx_srv.exception.message)
            self.assertNotIn("远程工作卡预检未通过", str(ctx_srv.exception.message))

            token = "tok-local-preflight-0123456789abcdef"

            class _Handler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format, *args):
                    pass

                def _write_json(self, status: int, payload: dict) -> None:
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    parsed = urlparse(self.path)
                    if parsed.path == "/api/cli/proof":
                        challenge = (parse_qs(parsed.query).get("challenge") or [""])[0]
                        proof = hmac.new(
                            token.encode("ascii"),
                            ("teamup.cli_session.v1:" + challenge).encode("ascii"),
                            hashlib.sha256,
                        ).hexdigest()
                        self._write_json(200, {"proof": proof})
                        return
                    self._write_json(404, {"ok": False, "code": "not_found"})

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8"))
                    if self.path == "/api/cli/dispatch":
                        h = _InMemoryHandler(app)
                        try:
                            h._dispatch_post(self.path, body, is_cli=True)
                            self._write_json(h.sent_status or 200, h.sent_payload or {"ok": True})
                        except StoreError as exc:
                            self._write_json(
                                exc.status,
                                {"ok": False, "code": exc.code, "error": exc.message, **exc.details},
                            )
                        return
                    self._write_json(404, {"ok": False, "code": "not_found"})

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
                wb.port = int(srv.server_address[1])
                wb.token = token
                with self.assertRaises(teamup_cli.CliError) as ctx_cli:
                    wb.call("/api/cli/dispatch", data=req_body)
                self.assertEqual(ctx_cli.exception.code, "workspace_missing")
                self.assertTrue(ctx_cli.exception.error.startswith("任务预检未通过："), ctx_cli.exception.error)
                blockers = ctx_cli.exception.details.get("preflightBlockers") or []
                self.assertEqual([b.get("cardId") for b in blockers], ["Card-1", "a"])
                self.assertTrue(all(b.get("code") == "workspace_missing" for b in blockers))
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5.0)

    def test_mixed_remote_blockers_keep_remote_preflight_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, app = self._make_store_app(root, "proj-mixed", root / "real-ws")
            missing_dir = root / "missing-mixed-ws"
            store.create_project(name="MixedMissing", workspace_path=str(missing_dir), project_id="proj-mixed-nodir")
            app.mcp_bridge = SimpleNamespace(
                _check_isolated_verify_ready=lambda commands=None: (False, "docker_image_missing"),
            )
            with self.assertRaises(StoreError) as ctx:
                self._post_dispatch(app, {
                    "projectId": "proj-mixed-nodir",
                    "artifactType": "code",
                    "baseCommit": "a" * 40,
                    "spec": {
                        "title": "Mixed blockers",
                        "cards": [{
                            "cardId": "c-gw",
                            "title": "GW",
                            "summary": "edit",
                            "paths": ["src/a.py"],
                            "eligibleRoles": ["geminiweb"],
                            "verifyCommands": [],
                        }],
                    },
                })
            self.assertEqual(ctx.exception.status, 400)
            codes = {b.get("code") for b in ctx.exception.details.get("preflightBlockers", [])}
            self.assertIn("workspace_missing", codes)
            self.assertNotEqual(codes, {"workspace_missing"})
            self.assertTrue(str(ctx.exception.message).startswith("远程工作卡预检未通过："), ctx.exception.message)


class TestCodexR3P2Fixes(unittest.TestCase):
    """Regression tests for Codex R3 P2-1, P2-2, P2-4 and P2-5."""

    @staticmethod
    def _create_consult_run(store: TeamUpStore, title: str = "R3 task") -> str:
        detail = store.create_run(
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
        return detail["taskRef"]

    @contextlib.contextmanager
    def _workbench_serving(self, status: int, payload: dict, token: str = "tok-r3-test-0123456789abcdef"):
        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _write_json(self, code: int, body_obj: dict) -> None:
                raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/api/cli/proof":
                    challenge = (parse_qs(parsed.query).get("challenge") or [""])[0]
                    proof = hmac.new(
                        token.encode("ascii"),
                        ("teamup.cli_session.v1:" + challenge).encode("ascii"),
                        hashlib.sha256,
                    ).hexdigest()
                    self._write_json(200, {"proof": proof})
                    return
                self._write_json(404, {"ok": False, "code": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self._write_json(status, payload)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
            wb.port = int(srv.server_address[1])
            wb.token = token
            yield wb
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5.0)

    def test_p2_1_delayed_workbench_sync_events_deliver_only_real_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            tref = self._create_consult_run(store, title="Cancel ordering")
            store.set_run_notify_config(tref, validate_notify_config({
                "webhookUrl": "https://hooks.example.com/cancel-order",
                "events": ["ready_to_accept", "cancelled"],
            }))

            collected: list[dict] = []

            def collect_sync(ev: dict) -> None:
                st = str((ev.get("meta") or {}).get("status") or "")
                if (
                    ev.get("kind") == "workbench_sync"
                    and ev.get("taskId") == tref
                    and st in ("ready_to_accept", "cancelled")
                ):
                    collected.append(ev)

            store._on_event = collect_sync
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
            store.emit_event(
                kind="workbench_sync",
                project_id="proj-default",
                task_ref=tref,
                text="任务状态更新为 ready_to_accept",
                meta={"status": "ready_to_accept"},
            )
            store.cancel_run(tref, prune=False)

            ready_evs = [e for e in collected if e["meta"]["status"] == "ready_to_accept"]
            cancel_evs = [e for e in collected if e["meta"]["status"] == "cancelled"]
            self.assertTrue(ready_evs)
            self.assertTrue(cancel_evs)

            sent: list[dict] = []
            svc = TerminalNotifyService(
                store,
                http_post=lambda u, b: sent.append(b),
                bridge_sender=lambda a, p: None,
                max_retries=0,
                retry_delay_sec=0.0,
            )
            try:
                # Delayed consumption AFTER run is already cancelled in SQLite.
                svc.handle_event(ready_evs[0])
                svc.handle_event(cancel_evs[0])
                self.assertTrue(svc.flush(timeout=5.0))
            finally:
                svc.stop()

            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["status"], "cancelled")
            self.assertNotIn("ready_to_accept", json.dumps(sent[0], ensure_ascii=False))
            with store._read() as conn:
                stale_rows = conn.execute(
                    "SELECT COUNT(*) AS c FROM terminal_notify_dedup WHERE task_ref = ? AND status LIKE 'ready_to_accept%'",
                    (tref,),
                ).fetchone()["c"]
            self.assertEqual(stale_rows, 0)

    def test_p2_2_feishu_strict_code_rejects_bad_shapes_and_allows_replay(self) -> None:
        feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/r3-hook"
        generic_url = "https://hooks.example.com/notify"
        fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n: int = -1) -> bytes:
                return self._payload[:n]

        def post_with_response(url: str, payload: bytes) -> None:
            opener = SimpleNamespace(open=lambda req, timeout=None: _FakeResp(payload))
            with mock.patch("socket.getaddrinfo", return_value=fake_addrinfo), \
                 mock.patch("urllib.request.build_opener", return_value=opener):
                _default_http_post(url, {"msg_type": "text"})

        rejected = [
            {},
            {"code": None},
            {"code": False},
            {"code": True},
            {"code": "0"},
            {"code": 0.0},
            {"code": 0, "StatusCode": 1},
            {"code": 19024},
            {"StatusCode": 19024},
        ]
        for body in rejected:
            with self.assertRaises(RuntimeError, msg=f"expected rejection for {body!r}"):
                post_with_response(feishu_url, json.dumps(body).encode("utf-8"))

        for ok_body in ({"code": 0}, {"StatusCode": 0}, {"code": 0, "StatusCode": 0}):
            post_with_response(feishu_url, json.dumps(ok_body).encode("utf-8"))
        post_with_response(generic_url, b"{}")

        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            tref = self._create_consult_run(store, "Feishu strict retry")
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
            store.set_run_notify_config(tref, validate_notify_config({"webhookUrl": feishu_url}))

            state = {"payload": b"{}", "calls": 0, "delivered": []}

            def http_post(u: str, body: dict) -> None:
                state["calls"] += 1
                post_with_response(u, state["payload"])
                state["delivered"].append(body)

            svc = TerminalNotifyService(
                store,
                http_post=http_post,
                bridge_sender=lambda a, p: None,
                max_retries=1,
                retry_delay_sec=0.0,
            )
            try:
                ev = {
                    "kind": "workbench_sync",
                    "projectId": "proj-default",
                    "taskId": tref,
                    "text": "done",
                    "meta": {"status": "ready_to_accept"},
                }
                for idx, bad_body in enumerate(rejected):
                    with store._tx() as (conn, _):
                        conn.execute(
                            "UPDATE runs SET issue_version = ?, status = 'ready_to_accept' WHERE task_ref = ?",
                            (idx + 1, tref),
                        )
                    state["payload"] = json.dumps(bad_body).encode("utf-8")
                    before_calls = state["calls"]
                    before_delivered = len(state["delivered"])
                    svc.handle_event(ev)
                    self.assertTrue(svc.flush(timeout=5.0))
                    self.assertEqual(state["calls"] - before_calls, 2)
                    self.assertEqual(len(state["delivered"]), before_delivered)

                    ok_payload = {"code": 0} if idx % 2 == 0 else {"StatusCode": 0}
                    state["payload"] = json.dumps(ok_payload).encode("utf-8")
                    svc.handle_event(ev)
                    self.assertTrue(svc.flush(timeout=5.0))
                    self.assertEqual(len(state["delivered"]), before_delivered + 1)
                    self.assertIn("ready_to_accept", state["delivered"][-1]["content"]["text"])
            finally:
                svc.stop()

    def test_p2_4_over_64_blockers_keeps_first_64_and_reports_omitted(self) -> None:
        blockers = [
            {
                "code": "sensitive_path_denied",
                "cardId": f"c{i:02d}",
                "message": f"raw server message {i}",
            }
            for i in range(65)
        ]
        payload = {
            "ok": False,
            "code": "remote_preflight_blocked",
            "error": "远程工作卡预检未通过：包含敏感路径或脱敏拦截项",
            "preflightBlockers": blockers,
        }
        with self._workbench_serving(400, payload) as wb:
            with self.assertRaises(teamup_cli.CliError) as ctx:
                wb.call("/api/cli/dispatch", data={"projectId": "proj-x", "spec": {}})

        details = ctx.exception.details
        kept = details.get("preflightBlockers") or []
        self.assertEqual(len(kept), 64)
        self.assertEqual(details.get("preflightBlockersTotal"), 65)
        self.assertEqual(details.get("preflightBlockersOmitted"), 1)
        self.assertEqual(kept[0]["cardId"], "c00")
        self.assertEqual(kept[-1]["cardId"], "c63")
        self.assertNotIn("raw server message", json.dumps(kept, ensure_ascii=False))
        for b in kept:
            self.assertIn("敏感", b["message"])

    def test_p2_5_invalid_image_config_never_echoes_raw_value_across_layers(self) -> None:
        from teamupd import docker_verify, mcp_bridge

        secret_marker = "SYNTHETIC_EXAMPLE_NEVER_REAL"
        bad_val = f"invalid value token={secret_marker}"
        env_names = (
            "TEAMUP_DOCKER_VERIFY_IMAGE",
            "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
            "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
        )
        clean_env = {k: v for k, v in os.environ.items() if k not in env_names}

        # 1) docker_verify layer: ValueError and probe results must not echo raw config value
        for env_name, fn, sample_cmd in (
            ("TEAMUP_DOCKER_VERIFY_IMAGE", docker_verify.configured_docker_verify_image, "python -m pytest tests/test_x.py"),
            ("TEAMUP_DOCKER_NODE_VERIFY_IMAGE", docker_verify.configured_docker_node_verify_image, "node --check app.js"),
            ("TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE", docker_verify.configured_docker_python_git_verify_image, "git status"),
        ):
            with mock.patch.dict(os.environ, {**clean_env, env_name: bad_val}, clear=True):
                with self.assertRaises(ValueError) as ctx:
                    fn()
                self.assertIn(f"invalid {env_name}", str(ctx.exception))
                self.assertNotIn(secret_marker, str(ctx.exception))
                with self.assertRaises(ValueError) as ctx_req:
                    docker_verify.required_docker_verify_images([sample_cmd])
                self.assertNotIn(secret_marker, str(ctx_req.exception))
                probe_res = docker_verify.probe_python_git_verify_image(probe_fn=lambda **kw: {"ok": True})
                self.assertNotIn(secret_marker, json.dumps(probe_res, ensure_ascii=False))

        # 2) mcp_bridge layer: real ValueError and arbitrary uncontrolled ValueError are both sanitized
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {**clean_env, "TEAMUP_DOCKER_VERIFY_IMAGE": bad_val}, clear=True):
                res = mcp_bridge.preflight_remote_card(
                    repo,
                    role="geminiweb",
                    paths=["ok.py"],
                    verify_commands=["python -m pytest tests/test_x.py"],
                    verify_checker=lambda _cmds: {"ok": True, "reason": ""},
                )
            self.assertFalse(res["ok"])
            self.assertTrue(res["blockers"])
            self.assertNotIn(secret_marker, json.dumps(res, ensure_ascii=False))

            with mock.patch.object(
                mcp_bridge,
                "required_docker_verify_images",
                side_effect=ValueError(f"uncontrolled failure: {bad_val}"),
            ):
                res_uncontrolled = mcp_bridge.preflight_remote_card(
                    repo,
                    role="geminiweb",
                    paths=["ok.py"],
                    verify_commands=["python -m pytest tests/test_x.py"],
                    verify_checker=lambda _cmds: {"ok": True, "reason": ""},
                )
            self.assertFalse(res_uncontrolled["ok"])
            self.assertNotIn(secret_marker, json.dumps(res_uncontrolled, ensure_ascii=False))

        # 3) Workbench.call layer: server-provided blocker message never leaks to CLI details
        err_payload = {
            "ok": False,
            "code": "remote_preflight_blocked",
            "error": "远程工作卡预检未通过：隔离验证镜像不可用或 Docker 隔离验测运行时就绪检查未通过",
            "preflightBlockers": [
                {"code": "invalid_verify_image", "message": bad_val},
                {"code": "git_verify_image_unavailable", "message": f"invalid TEAMUP_DOCKER_VERIFY_IMAGE: {bad_val}"},
                {"code": "isolated_verify_unavailable", "message": bad_val},
                {"code": "workspace_missing", "message": bad_val},
                {"code": "unknown_custom_blocker", "message": bad_val},
            ],
        }
        with self._workbench_serving(400, err_payload) as wb:
            with self.assertRaises(teamup_cli.CliError) as ctx_cli:
                wb.call("/api/cli/dispatch", data={"projectId": "proj-x", "spec": {}})

        self.assertNotIn(secret_marker, str(ctx_cli.exception.error))
        details_dump = json.dumps(ctx_cli.exception.details, ensure_ascii=False)
        self.assertNotIn(secret_marker, details_dump)
        out_blockers = ctx_cli.exception.details.get("preflightBlockers") or []
        self.assertEqual(len(out_blockers), 5)
        for item in out_blockers:
            self.assertIn("message", item)
            self.assertNotEqual(item["message"], bad_val)


if __name__ == "__main__":
    unittest.main()
