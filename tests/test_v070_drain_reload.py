from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.reloader import write_release_state
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer, TeamUpRequestHandler
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _completed_outcome() -> WorkerRunOutcome:
    return WorkerRunOutcome(
        completed=True,
        reason_code="completed",
        parsed_completed=True,
        exit_code=0,
        elapsed_sec=0.01,
        fs_changes=0,
        summary="done",
    )


def _consult_cards(*card_ids: str) -> list[dict[str, object]]:
    return [
        {
            "cardId": card_id,
            "title": card_id,
            "summary": f"run {card_id}",
            "paths": [],
            "eligibleRoles": ["codex"],
        }
        for card_id in card_ids
    ]


class _Runtime:
    name = "local_worktree"

    def prune_terminal_worktrees(self, candidates) -> None:
        return None

    def worktree_diff_stat(self, worktree_path: str, mount_targets: list[str]) -> str:
        return ""


class _KimiRenewal:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._login: dict[str, object] = {}
        self._worker_thread = None

    def capability_status(self) -> dict[str, object]:
        return {"wired": True, "supported": True}

    def peek_status(self):
        with self._lock:
            if self._login.get("state") in ("active", "refreshing"):
                return {"state": "active"}
            return None

    def stop(self, timeout: float = 5.0) -> None:
        return None


class SchedulerDrainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = TeamUpStore(self.root / "data" / "teamup.sqlite3")
        self.worker_entered = threading.Event()
        self.worker_release = threading.Event()
        self.started: list[str] = []

        def worker(cli, **kwargs):
            self.started.append(str(kwargs["prompt"]))
            self.worker_entered.set()
            self.worker_release.wait(timeout=5.0)
            return _completed_outcome()

        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=_Runtime(),
            data_root=self.root / "data",
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            worker_runner=worker,
            max_concurrency=1,
        )
        self.addCleanup(self.scheduler.stop)
        self.project = self.store.create_project(name="drain", workspace_path=str(self.root))

    def test_drain_finishes_running_card_and_cancel_resumes_immediately(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="drain scheduler",
            cards=_consult_cards("card-1", "card-2"),
            artifact_type="consult",
        )
        self.scheduler._dispatch_available()
        self.assertTrue(self.worker_entered.wait(timeout=2.0))
        self.assertEqual(self.scheduler.active_work_counts()["workers"], 1)

        draining = self.scheduler.begin_drain(reason="deploy")
        self.assertTrue(draining["draining"])
        self.assertFalse(draining["reload"])
        upgraded = self.scheduler.begin_drain(reload=True)
        self.assertTrue(upgraded["reload"])
        self.assertEqual(upgraded["startedAt"], draining["startedAt"])

        self.worker_release.set()
        self.assertTrue(self.scheduler.wait_until_drained(timeout=2.0))
        self.scheduler._dispatch_available()
        self.assertEqual(len(self.started), 1)
        detail = self.store.get_run_detail(run["taskRef"])
        statuses = {card["cardId"]: card["status"] for card in detail["cards"]}
        self.assertEqual(statuses, {"card-1": "passed", "card-2": "queued"})

        cancelled = self.scheduler.cancel_drain()
        self.assertFalse(cancelled["draining"])
        self.assertFalse(cancelled["reload"])
        self.assertIsNone(cancelled["startedAt"])
        self.scheduler._dispatch_available()
        self.assertTrue(_wait_for(lambda: len(self.started) == 2))
        self.assertTrue(_wait_for(lambda: self.scheduler.active_work_counts()["total"] == 0))
        detail = self.store.get_run_detail(run["taskRef"])
        self.assertTrue(all(card["status"] == "passed" for card in detail["cards"]))

    def test_wait_until_drained_honors_cancel_timeout_and_stop(self) -> None:
        self.scheduler.begin_drain(reload=True)
        self.assertFalse(self.scheduler.wait_until_drained(timeout=0.01, extra_active_fn=lambda: 1))
        self.scheduler.cancel_drain()
        self.assertFalse(self.scheduler.wait_until_drained(timeout=None))

        self.scheduler.begin_drain()
        self.scheduler.stop()
        self.assertFalse(self.scheduler.wait_until_drained(timeout=None))

    def test_pending_dispatches_and_deferred_turbo_refs_count_toward_drain(self) -> None:
        self.scheduler.begin_drain(reason="upgrade", reload=True)
        try:
            with self.scheduler._lock:
                self.scheduler._pending_dispatches.add("dsp-pending")
            self.assertEqual(self.scheduler.active_work_counts()["workers"], 1)
            self.assertEqual(self.scheduler.active_work_counts()["total"], 1)
            self.assertFalse(self.scheduler.wait_until_drained(timeout=0.03))

            with self.scheduler._drain_cond:
                self.scheduler._pending_dispatches.discard("dsp-pending")
                self.scheduler._drain_cond.notify_all()
            self.assertTrue(self.scheduler.wait_until_drained(timeout=0.5))

            dead = threading.Thread(target=lambda: None)
            dead.start()
            dead.join(timeout=2.0)
            with self.scheduler._review_locks_guard:
                self.scheduler._turbo_resume_threads["stale-ref"] = dead
                self.scheduler._turbo_resume_refs.add("TASK-PENDING-MERGE")
            counts = self.scheduler.active_work_counts()
            self.assertEqual(counts["turboMerges"], 1)
            self.assertEqual(counts["total"], 1)
            self.assertFalse(self.scheduler.wait_until_drained(timeout=0.03))

            with self.scheduler._review_locks_guard:
                self.scheduler._turbo_resume_refs.discard("TASK-PENDING-MERGE")
            self.assertTrue(self.scheduler.wait_until_drained(timeout=0.5))
        finally:
            self.scheduler.cancel_drain()

    def test_thread_start_failure_clears_pending_dispatch_and_notifies_drain(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="start failure",
            cards=_consult_cards("card-1"),
            artifact_type="consult",
        )
        original_thread = threading.Thread

        class StartFailingThread(original_thread):
            def start(self) -> None:
                raise RuntimeError("cannot start worker thread")

        with patch("teamupd.scheduler.threading.Thread", StartFailingThread):
            self.scheduler._dispatch_available()
        with self.scheduler._lock:
            self.assertEqual(self.scheduler._pending_dispatches, set())
            self.assertEqual(self.scheduler._cancel_events, {})
            self.assertEqual(self.scheduler._active_dispatch_roles, {})
        self.assertEqual(self.scheduler.active_work_counts()["workers"], 0)
        self.scheduler.begin_drain(reason="upgrade", reload=True)
        try:
            self.assertTrue(self.scheduler.wait_until_drained(timeout=0.5))
        finally:
            self.scheduler.cancel_drain()
        self.assertIsNotNone(self.store.get_run_detail(run["taskRef"]))


class DrainHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.worker_entered = threading.Event()
        self.worker_release = threading.Event()

        def worker(cli, **kwargs):
            self.worker_entered.set()
            self.worker_release.wait(timeout=5.0)
            return _completed_outcome()

        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=_Runtime(),
            data_root=self.data_root,
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            worker_runner=worker,
            max_concurrency=1,
        )
        self.addCleanup(self.scheduler.stop)
        self.reload_calls: list[dict] = []
        self.reload_called = threading.Event()

        def reload_handler(status: dict) -> None:
            self.reload_calls.append(status)
            self.reload_called.set()

        self.app = TeamUpApp(
            store=self.store,
            runtime=_Runtime(),
            scheduler=self.scheduler,
            quota_bridge=QuotaAndModelBridge(),
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=self.data_root,
            repo_root=self.root,
            path_sync_info={"synced": True, "source": "login_shell", "addedCount": 2},
            drain_reload_handler=reload_handler,
        )
        self.addCleanup(self.app.kimi_renewal.stop)
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.server_thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        self.project = self.store.create_project(name="http-drain", workspace_path=str(self.root))

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=3.0)

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        origin: str | None = None,
    ) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        headers = {
            "Content-Type": "application/json",
            "Origin": origin or f"http://127.0.0.1:{self.port}",
        }
        try:
            connection.request(
                method,
                path,
                body=json.dumps(body).encode("utf-8") if body is not None else None,
                headers=headers,
            )
            response = connection.getresponse()
            raw = response.read()
            return int(response.status), json.loads(raw.decode("utf-8")) if raw else {}
        finally:
            connection.close()

    def test_get_start_idempotent_upgrade_and_reloading_cancel_conflict(self) -> None:
        status, initial = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(initial["state"], "idle")
        self.assertEqual(initial["active"]["total"], 0)
        self.assertEqual(initial["pathSync"]["source"], "login_shell")
        self.assertIn("lastGood", initial)
        self.assertIn("lastRollback", initial)

        status, draining = self._request("POST", "/api/ops/drain", {"action": "start", "reason": "deploy"})
        self.assertEqual(status, 200)
        self.assertEqual(draining["state"], "draining")
        self.assertFalse(draining["drain"]["reload"])
        self.assertEqual(self.reload_calls, [])

        status, repeated = self._request("POST", "/api/ops/drain", {"action": "start"})
        self.assertEqual(status, 200)
        self.assertEqual(repeated["drain"]["startedAt"], draining["drain"]["startedAt"])
        self.assertEqual(repeated["drain"]["reason"], "deploy")

        status, _ = self._request(
            "POST", "/api/ops/drain", {"action": "start", "reload": True, "reason": "upgrade"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(self.reload_called.wait(timeout=2.0))
        self.assertEqual(len(self.reload_calls), 1)
        self.assertEqual(self.reload_calls[0]["state"], "reloading")
        self.assertEqual(self.reload_calls[0]["active"]["total"], 0)

        status, reloading = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(reloading["state"], "reloading")
        status, _ = self._request("POST", "/api/ops/drain", {"action": "start", "reload": True})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.reload_calls), 1)
        status, conflict = self._request("POST", "/api/ops/drain", {"action": "cancel"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["code"], "reload_already_in_progress")
        self.assertEqual(conflict["error"], "正在原地换版重启，无法取消排空")
        status, still_reloading = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(still_reloading["state"], "reloading")

    def test_cancel_aborts_pending_reload_and_resumes(self) -> None:
        blocker = threading.Event()
        held = threading.Thread(target=blocker.wait, daemon=True)
        self.scheduler._active_threads["held"] = held
        held.start()
        status, _ = self._request("POST", "/api/ops/drain", {"action": "start", "reload": True})
        self.assertEqual(status, 200)
        status, cancelled = self._request("POST", "/api/ops/drain", {"action": "cancel"})
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["state"], "idle")
        self.assertFalse(cancelled["drain"]["reload"])
        blocker.set()
        held.join(timeout=2.0)
        time.sleep(0.15)
        self.assertEqual(self.reload_calls, [])

    def test_invalid_requests_and_csrf_are_rejected(self) -> None:
        invalid = (
            {},
            {"action": "unknown"},
            {"action": "start", "unknown": True},
            {"action": "start", "reload": "yes"},
            {"action": "start", "reason": 1},
            {"action": "start", "reload": True, "timeoutSeconds": -1},
            {"action": "start", "reload": True, "timeoutSeconds": True},
        )
        for body in invalid:
            with self.subTest(body=body):
                status, response = self._request("POST", "/api/ops/drain", body)
                self.assertEqual(status, 400)
                self.assertFalse(response["ok"])
                self.assertTrue(response.get("code"))
                self.assertTrue(response.get("error"))
        status, _ = self._request(
            "POST", "/api/ops/drain", {"action": "start"}, origin="https://evil.example"
        )
        self.assertEqual(status, 403)
        self.assertFalse(self.scheduler.is_draining())

    def test_reload_handler_runs_only_after_running_card_is_persisted(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="running card",
            cards=_consult_cards("card-running"),
            artifact_type="consult",
        )
        self.scheduler._dispatch_available()
        self.assertTrue(self.worker_entered.wait(timeout=2.0))
        status, draining = self._request("POST", "/api/ops/drain", {"action": "start", "reload": True})
        self.assertEqual(status, 200)
        self.assertEqual(draining["state"], "draining")
        self.assertEqual(draining["active"]["workers"], 1)
        time.sleep(0.1)
        self.assertEqual(self.reload_calls, [])

        self.worker_release.set()
        self.assertTrue(self.reload_called.wait(timeout=2.0))
        detail = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail["cards"][0]["status"], "passed")
        self.assertEqual(self.reload_calls[0]["active"]["total"], 0)

    def test_http_reload_zero_active_replies_before_reload_handler(self) -> None:
        response_sent = threading.Event()
        handler_saw_response_sent: list[bool] = []
        original_send_json = TeamUpRequestHandler._send_json

        def wrapped_send_json(handler_self, payload, *, status=200, close=False):
            try:
                original_send_json(handler_self, payload, status=status, close=close)
            finally:
                response_sent.set()

        def reload_handler(status: dict) -> None:
            handler_saw_response_sent.append(response_sent.is_set())
            self.reload_calls.append(status)
            self.reload_called.set()
            # Simulate daemon _reload_after_drain -> _shutdown() racing the HTTP response.
            self.httpd.shutdown()

        self.app.drain_reload_handler = reload_handler
        with patch.object(TeamUpRequestHandler, "_send_json", wrapped_send_json):
            status, payload = self._request(
                "POST", "/api/ops/drain", {"action": "start", "reload": True}
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "draining")
        self.assertEqual(payload["active"]["total"], 0)
        self.assertTrue(self.reload_called.wait(timeout=2.0))
        self.assertEqual(handler_saw_response_sent, [True])
        self.assertEqual(self.reload_calls[0]["state"], "reloading")

    def test_http_drain_timeout_exits_draining_marks_failed_and_resumes_claiming(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="timeout drain",
            cards=_consult_cards("card-1", "card-2"),
            artifact_type="consult",
        )
        ref = run["taskRef"]

        def statuses() -> dict[str, str]:
            detail = self.store.get_run_detail(ref)
            return {card["cardId"]: card["status"] for card in detail["cards"]}

        cancel_lock_held: list[bool] = []
        original_cancel = self.scheduler.cancel_drain

        def cancel_spy() -> dict:
            cancel_lock_held.append(bool(self.app._drain_reload_lock._is_owned()))
            return original_cancel()

        self.scheduler.cancel_drain = cancel_spy
        self.scheduler._dispatch_available()
        self.assertTrue(self.worker_entered.wait(timeout=2.0))
        status, payload = self._request(
            "POST",
            "/api/ops/drain",
            {"action": "start", "reload": True, "timeoutSeconds": 0.05},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "draining")
        self.assertTrue(_wait_for(lambda: not self.scheduler.is_draining(), timeout=2.0))
        self.assertEqual(cancel_lock_held, [True])
        self.assertEqual(self.reload_calls, [])
        status, upgrade = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(upgrade["state"], "failed")
        self.assertEqual(upgrade["reason"], "drain_timeout")
        self.assertFalse(upgrade["drain"]["reload"])

        self.worker_release.set()
        self.assertTrue(_wait_for(lambda: statuses()["card-1"] == "passed", timeout=2.0))
        self.assertTrue(
            _wait_for(lambda: self.scheduler.active_work_counts()["total"] == 0, timeout=2.0)
        )
        self.scheduler._dispatch_available()
        self.assertTrue(
            _wait_for(lambda: all(v == "passed" for v in statuses().values()), timeout=2.0)
        )

    def test_cancel_calls_scheduler_cancel_drain_under_drain_reload_lock(self) -> None:
        observed: list[bool] = []
        original_cancel = self.scheduler.cancel_drain

        def cancel_spy() -> dict:
            observed.append(bool(self.app._drain_reload_lock._is_owned()))
            return original_cancel()

        self.scheduler.cancel_drain = cancel_spy
        status, payload = self._request("POST", "/api/ops/drain", {"action": "cancel"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "idle")
        self.assertEqual(observed, [True])

    def test_long_reason_is_truncated_to_160_chars(self) -> None:
        status, payload = self._request(
            "POST", "/api/ops/drain", {"action": "start", "reason": "r" * 200}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["drain"]["reason"], "r" * 160)

    def test_rollback_active_backfills_and_snapshot_flag_requires_valid_snapshot(self) -> None:
        caps = self.app.build_status_card()["capabilities"]["gracefulReload"]
        self.assertFalse(caps["rollbackSnapshot"])

        snapshot = self.data_root / "releases" / "last-good"
        package = snapshot / "src" / "teamupd"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VERSION = 'stable'\n", encoding="utf-8")
        (snapshot / "scripts").mkdir(parents=True)
        (snapshot / "scripts" / "teamup_cli.py").write_text("# cli\n", encoding="utf-8")
        (snapshot / "manifest.json").write_text("{}\n", encoding="utf-8")
        write_release_state(
            self.data_root,
            {
                "lastGood": {
                    "version": "stable",
                    "commitSha": "abc123",
                    "snapshotDir": str(snapshot),
                },
            },
        )
        self.app.rollback_active = True
        status, rolled_back = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertIsNotNone(rolled_back["lastRollback"])
        self.assertEqual(rolled_back["lastRollback"]["version"], "stable")
        self.assertEqual(rolled_back["lastRollback"]["commitSha"], "abc123")
        self.assertEqual(rolled_back["rolledBackToVersion"], "stable")
        caps = self.app.build_status_card()["capabilities"]["gracefulReload"]
        self.assertTrue(caps["rollbackSnapshot"])

    def test_rollback_status_snapshot_and_capabilities_are_exposed(self) -> None:
        snapshot = self.data_root / "releases" / "last-good"
        package = snapshot / "src" / "teamupd"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VERSION = 'stable'\n", encoding="utf-8")
        (snapshot / "scripts").mkdir(parents=True)
        (snapshot / "scripts" / "teamup_cli.py").write_text("# cli\n", encoding="utf-8")
        (snapshot / "manifest.json").write_text("{}\n", encoding="utf-8")
        write_release_state(
            self.data_root,
            {
                "lastGood": {"version": "stable", "snapshotDir": str(snapshot)},
                "upgrade": {
                    "state": "rolled_back",
                    "reason": "boot_timeout",
                    "rolledBackToVersion": "stable",
                    "rolledBackToSha": "abc123",
                },
            },
        )
        self.app.rollback_active = True
        status, rolled_back = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertTrue(rolled_back["rollbackActive"])
        self.assertTrue(rolled_back["lastGood"]["snapshotReady"])
        self.assertEqual(rolled_back["lastRollback"]["version"], "stable")
        self.assertEqual(rolled_back["rolledBackToVersion"], "stable")
        self.assertEqual(rolled_back["reason"], "boot_timeout")

        capabilities = self.app.build_status_card()["capabilities"]
        self.assertIn("readableDiff", capabilities)
        self.assertEqual(
            capabilities["gracefulReload"],
            {
                "wired": True,
                "drainSupported": True,
                "rollbackSnapshot": True,
                "rollbackActive": True,
                "pathSync": {"synced": True, "source": "login_shell", "addedCount": 2},
            },
        )


if __name__ == "__main__":
    unittest.main()
