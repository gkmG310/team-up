"""Unit tests for v0.8.4 dispatch --wait and terminal notify hooks (pure Python, no git/network)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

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
    validate_notify_config,
)
from teamupd.store import TeamUpStore


class _FakeWorkbench:
    def __init__(self, responses: dict[str, list[dict]] | None = None) -> None:
        self.calls: list[tuple[str, dict | None, dict | None]] = []
        self._responses = {k: list(v) for k, v in (responses or {}).items()}

    def call(self, endpoint: str, *, query: dict | None = None, data: dict | None = None, timeout: float | None = None):
        self.calls.append((endpoint, query, data))
        bucket = self._responses.get(endpoint)
        if bucket:
            return bucket.pop(0) if len(bucket) > 1 else bucket[0]
        return {"ok": True}

    def wait_for_event(self, project_id: str, cursor: int, deadline: float):
        return cursor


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


class TestValidateNotifyConfig(unittest.TestCase):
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
            "https://0.0.0.0/hook",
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

    def test_rejects_invalid_alias_events_and_types(self) -> None:
        with self.assertRaises(ValueError):
            validate_notify_config("not-a-dict")
        with self.assertRaises(ValueError):
            validate_notify_config({"bridgeAlias": "../bad"})
        with self.assertRaises(ValueError):
            validate_notify_config({"bridgeAlias": "bad alias"})
        with self.assertRaises(ValueError):
            validate_notify_config({"bridgeAlias": "ok", "events": []})
        with self.assertRaises(ValueError):
            validate_notify_config({"bridgeAlias": "ok", "events": ["running"]})
        with self.assertRaises(ValueError):
            validate_notify_config({"unknownKey": "x"})
        self.assertIn("cancelled", TERMINAL_NOTIFY_STATUSES)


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

    def test_store_notify_config_and_dedup_idempotency(self) -> None:
        detail = self._create_consult_run()
        tref = detail["taskRef"]
        self.assertEqual(self.store.get_run_notify_config(tref), {})
        cfg = validate_notify_config({"webhookUrl": "https://hooks.example.com/a", "bridgeAlias": "ag1"})
        self.store.set_run_notify_config(tref, cfg)
        self.assertEqual(self.store.get_run_notify_config(tref), cfg)

        self.assertTrue(self.store.claim_terminal_notify_slot(tref, "ready_to_accept"))
        self.assertFalse(self.store.claim_terminal_notify_slot(tref, "ready_to_accept"))
        self.assertTrue(self.store.claim_terminal_notify_slot(tref, "accepted"))
        self.assertFalse(self.store.claim_terminal_notify_slot(tref, "accepted"))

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
            # Filtered out because only "accepted" is enabled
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


if __name__ == "__main__":
    unittest.main()
