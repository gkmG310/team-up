from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.reloader import write_release_state
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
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

    def test_rollback_status_snapshot_and_capabilities_are_exposed(self) -> None:
        snapshot = self.data_root / "releases" / "last-good"
        package = snapshot / "src" / "teamupd"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VERSION = 'stable'\n", encoding="utf-8")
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
