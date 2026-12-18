from __future__ import annotations

from contextlib import redirect_stderr
import http.client
import inspect
import io
import json
import os
from pathlib import Path
import sqlite3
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

from teamupd import daemon as daemon_module
from teamupd import reloader as reloader_module
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.reloader import (
    REQUIRED_SNAPSHOT_FILES,
    read_release_state,
    record_healthy_release,
    validate_snapshot_dir,
    write_release_state,
)
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer, TeamUpRequestHandler
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


def _write_repo_runtime(root: Path, *, version: str = "stable") -> Path:
    for relative in REQUIRED_SNAPSHOT_FILES:
        rel_str = relative.as_posix()
        if rel_str == "manifest.json":
            continue
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel_str == "src/teamupd/__init__.py":
            target.write_text(f"VERSION = '{version}'\n", encoding="utf-8")
        elif rel_str.endswith(".py"):
            target.write_text("# runtime stub\n", encoding="utf-8")
        elif rel_str.endswith(".js"):
            target.write_text("// workbench stub\n", encoding="utf-8")
        else:
            target.write_text("<!doctype html>\n", encoding="utf-8")
    return root


def _write_valid_snapshot(
    data_root: Path,
    *,
    version: str = "stable",
    commit_sha: str = "abc123",
) -> Path:
    snapshot = Path(data_root) / "releases" / "last-good"
    _write_repo_runtime(snapshot, version=version)
    (snapshot / "manifest.json").write_text(
        json.dumps({"version": version, "commitSha": commit_sha}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return snapshot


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


def _ready_run_for_review(store: TeamUpStore, project_id: str, card_id: str = "card-1") -> dict:
    run = store.create_run(
        project_id=project_id,
        title="review target",
        cards=_consult_cards(card_id),
        artifact_type="consult",
    )
    job = store.claim_next_dispatch(available_roles={"codex"})
    assert job is not None
    store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="c" * 40)
    detail = store.get_run_detail(run["taskRef"])
    assert detail is not None and detail.get("diffFingerprint")
    return detail


def _review_pass(detail: dict) -> dict:
    return {
        "taskRef": detail["taskRef"],
        "mode": "committee",
        "verdict": "pass",
        "blocksRelease": False,
        "independentReview": True,
        "advisoryOnly": False,
        "reviewSource": "local_readonly_committee",
        "triggeredBy": "manual",
        "diffFingerprint": detail["diffFingerprint"],
        "blockerCount": 0,
        "concernCount": 0,
        "summary": "manual pass",
        "findings": [],
        "reviewers": [{"role": "codex", "status": "completed", "verdict": "pass"}],
    }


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
        self.handle_post_calls: list[dict] = []
        self.maybe_auto_calls: list[tuple[dict, dict]] = []
        self.handle_post_hook = None
        self.maybe_auto_hook = None

    def capability_status(self) -> dict[str, object]:
        return {"wired": True, "supported": True}

    def peek_status(self):
        with self._lock:
            if self._login.get("state") in ("active", "refreshing"):
                return {"state": "active"}
            return None

    def handle_post(self, body, *, current_pool=None, rejected_401_digest=None):
        self.handle_post_calls.append(body)
        if self.handle_post_hook is not None:
            return self.handle_post_hook(body, current_pool, rejected_401_digest)
        return 200, {"ok": True, "state": "idle"}

    def maybe_auto_renew(self, data, **kwargs):
        self.maybe_auto_calls.append((data, kwargs))
        if self.maybe_auto_hook is not None:
            return self.maybe_auto_hook(data, **kwargs)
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
            self.assertEqual(self.scheduler._inflight_claims, 0)
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            rows = conn.execute(
                "SELECT status, reason_code, summary FROM dispatches"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][0], "running")
        self.assertEqual(rows[0][1], "worker_thread_start_failed")
        self.assertIn("Failed to start worker thread", rows[0][2])
        self.assertEqual(self.scheduler.active_work_counts()["workers"], 0)
        self.scheduler.begin_drain(reason="upgrade", reload=True)
        try:
            self.assertTrue(self.scheduler.wait_until_drained(timeout=0.5))
        finally:
            self.scheduler.cancel_drain()
        self.assertIsNotNone(self.store.get_run_detail(run["taskRef"]))

    def test_thread_start_settlement_retries_without_losing_active_accounting(self) -> None:
        self.store.create_run(
            project_id=self.project["project_id"],
            title="transient settlement failure",
            cards=_consult_cards("card-1"),
            artifact_type="consult",
        )
        original_thread = threading.Thread
        original_finish = self.store.finish_dispatch
        finish_calls: list[str] = []
        counts_during_failure: list[int] = []

        class StartFailingThread(original_thread):
            def start(self) -> None:
                raise RuntimeError("cannot start worker thread")

        def fail_first_finish(dispatch_id, **kwargs):
            finish_calls.append(dispatch_id)
            counts_during_failure.append(self.scheduler.active_work_counts()["workers"])
            if len(finish_calls) == 1:
                raise RuntimeError("transient settlement failure")
            return original_finish(dispatch_id, **kwargs)

        self.store.finish_dispatch = fail_first_finish  # type: ignore[method-assign]
        try:
            with patch("teamupd.scheduler.threading.Thread", StartFailingThread):
                self.scheduler._dispatch_available()
        finally:
            self.store.finish_dispatch = original_finish  # type: ignore[method-assign]
        self.assertEqual(len(finish_calls), 2)
        self.assertEqual(counts_during_failure, [1, 1])
        self.assertEqual(self.scheduler._unsettled_dispatches, {})
        self.assertEqual(self.scheduler._last_settlement_error, "")
        self.assertEqual(self.scheduler.active_work_counts()["workers"], 0)

    def test_thread_start_settlement_stays_unsettled_then_recovers_next_cycle(self) -> None:
        self.store.create_run(
            project_id=self.project["project_id"],
            title="persistent settlement failure",
            cards=_consult_cards("card-1"),
            artifact_type="consult",
        )
        original_thread = threading.Thread
        original_finish = self.store.finish_dispatch
        finish_calls: list[str] = []

        class StartFailingThread(original_thread):
            def start(self) -> None:
                raise RuntimeError("cannot start worker thread")

        def failing_finish(dispatch_id, **kwargs):
            finish_calls.append(dispatch_id)
            raise RuntimeError("database unavailable")

        self.store.finish_dispatch = failing_finish  # type: ignore[method-assign]
        stderr = io.StringIO()
        try:
            with patch("teamupd.scheduler.threading.Thread", StartFailingThread), redirect_stderr(stderr):
                self.scheduler._dispatch_available()
        finally:
            self.store.finish_dispatch = original_finish  # type: ignore[method-assign]
        self.assertEqual(len(finish_calls), 5)
        dispatch_id = finish_calls[0]
        self.assertIn(dispatch_id, self.scheduler._unsettled_dispatches)
        self.assertEqual(self.scheduler.active_work_counts()["workers"], 1)
        self.assertIn("database unavailable", self.scheduler._last_settlement_error)
        self.assertIn("worker start settlement failed", stderr.getvalue())

        self.scheduler.begin_drain(reason="upgrade", reload=True)
        try:
            self.assertFalse(self.scheduler.wait_until_drained(timeout=0.03))
            self.scheduler._dispatch_available()
            self.assertTrue(self.scheduler.wait_until_drained(timeout=0.5))
        finally:
            self.scheduler.cancel_drain()
        self.assertEqual(self.scheduler._unsettled_dispatches, {})
        self.assertEqual(self.scheduler.active_work_counts()["workers"], 0)

    def test_claim_reservation_blocks_drain_across_db_claim_to_pending_window(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="inflight reservation",
            cards=_consult_cards("card-1"),
            artifact_type="consult",
        )
        claim_entered = threading.Event()
        claim_release = threading.Event()
        original_claim = self.store.claim_next_dispatch
        errors: list[Exception] = []

        def blocking_claim(**kwargs):
            job = original_claim(**kwargs)
            if job is not None:
                claim_entered.set()
                claim_release.wait(timeout=3.0)
            return job

        def dispatch_thread() -> None:
            try:
                self.scheduler._dispatch_available()
            except Exception as exc:
                errors.append(exc)

        self.store.claim_next_dispatch = blocking_claim  # type: ignore[method-assign]
        th = threading.Thread(target=dispatch_thread, daemon=True)
        try:
            th.start()
            self.assertTrue(claim_entered.wait(timeout=2.0))
            # DB claim already inserted, but scheduler has not yet registered pending dispatch.
            self.assertEqual(self.scheduler._pending_dispatches, set())
            self.assertEqual(self.scheduler._inflight_claims, 1)
            self.assertEqual(self.scheduler.active_work_counts()["workers"], 1)
            self.scheduler.begin_drain(reason="upgrade", reload=True)
            self.assertFalse(self.scheduler.wait_until_drained(timeout=0.05))
            claim_release.set()
            self.assertTrue(self.worker_entered.wait(timeout=2.0))
            self.assertEqual(self.scheduler._inflight_claims, 0)
            self.assertEqual(self.scheduler.active_work_counts()["workers"], 1)
            self.assertFalse(self.scheduler.wait_until_drained(timeout=0.05))
            self.worker_release.set()
            self.assertTrue(self.scheduler.wait_until_drained(timeout=2.0))
            th.join(timeout=2.0)
            self.assertEqual(errors, [])
            self.assertEqual(self.scheduler.active_work_counts()["workers"], 0)
            self.assertIsNotNone(self.store.get_run_detail(run["taskRef"]))
        finally:
            claim_release.set()
            self.worker_release.set()
            self.scheduler.cancel_drain()
            th.join(timeout=2.0)
            self.store.claim_next_dispatch = original_claim  # type: ignore[method-assign]

    def test_start_paused_blocks_claim_and_unclaimable_failure_until_resumed(self) -> None:
        paused = DispatchScheduler(
            store=self.store,
            runtime=_Runtime(),
            data_root=self.root / "data",
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            worker_runner=lambda cli, **kwargs: _completed_outcome(),
            max_concurrency=1,
            start_paused=True,
        )
        self.addCleanup(paused.stop)
        self.assertTrue(paused.is_admission_paused())
        with patch.object(
            self.store,
            "fail_unclaimable_tasks",
            side_effect=AssertionError("fail_unclaimable_tasks must not run while admission is paused"),
        ), patch.object(
            self.store,
            "claim_next_dispatch",
            side_effect=AssertionError("claim_next_dispatch must not run while admission is paused"),
        ):
            paused._dispatch_available()
        self.assertTrue(paused.is_admission_paused())
        paused.resume_admission()
        self.assertFalse(paused.is_admission_paused())

    def test_manual_and_cli_review_rejected_while_draining_but_turbo_auto_allowed(self) -> None:
        detail = _ready_run_for_review(self.store, self.project["project_id"])
        ref = detail["taskRef"]
        self.scheduler._review_runner = lambda detail_arg, repo_path, clis, **kw: _review_pass(detail_arg)
        self.scheduler.begin_drain(reason="upgrade", reload=True)
        try:
            for triggered_by in ("manual", "cli"):
                with self.subTest(triggered_by=triggered_by):
                    with self.assertRaises(StoreError) as ctx:
                        self.scheduler.run_review_for_task(ref, mode="committee", triggered_by=triggered_by)
                    self.assertEqual(ctx.exception.code, "daemon_draining")
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertIn("暂不接受新的手动审查", ctx.exception.message)
            result = self.scheduler.run_review_for_task(ref, mode="committee", triggered_by="turbo_auto_gate")
            self.assertEqual(result.get("verdict"), "pass")
        finally:
            self.scheduler.cancel_drain()

    def test_deferred_turbo_start_failure_requeues_retries_bounded_and_notifies_drain(self) -> None:
        ref = "TASK-TURBO-RETRY"
        with self.scheduler._review_locks_guard:
            self.scheduler._turbo_resume_refs.add(ref)
        original_thread = threading.Thread

        class StartFailingThread(original_thread):
            def start(self) -> None:
                raise RuntimeError("cannot start turbo lane")

        with patch("teamupd.scheduler.threading.Thread", StartFailingThread):
            self.scheduler._drain_deferred_turbo_accepts()
            with self.scheduler._review_locks_guard:
                self.assertIn(ref, self.scheduler._turbo_resume_refs)
                self.assertEqual(self.scheduler._turbo_resume_threads, {})
                self.assertEqual(self.scheduler._turbo_resume_retry_counts.get(ref), 1)
            self.scheduler._drain_deferred_turbo_accepts()
            with self.scheduler._review_locks_guard:
                self.assertIn(ref, self.scheduler._turbo_resume_refs)
                self.assertEqual(self.scheduler._turbo_resume_retry_counts.get(ref), 2)
            self.scheduler.begin_drain(reason="upgrade", reload=True)
            waiter_out: list[bool] = []
            waiter = original_thread(
                target=lambda: waiter_out.append(self.scheduler.wait_until_drained(timeout=2.0)),
                daemon=True,
            )
            waiter.start()
            time.sleep(0.05)
            self.assertEqual(waiter_out, [])
            self.scheduler._drain_deferred_turbo_accepts()
            waiter.join(timeout=2.0)
            self.assertEqual(waiter_out, [True])
            with self.scheduler._review_locks_guard:
                self.assertNotIn(ref, self.scheduler._turbo_resume_refs)
                self.assertEqual(self.scheduler._turbo_resume_threads, {})
                self.assertNotIn(ref, self.scheduler._turbo_resume_retry_counts)
            self.scheduler.cancel_drain()
        self.assertEqual(self.scheduler.active_work_counts()["turboMerges"], 0)

    def test_deferred_turbo_start_failure_then_success_runs_continuation(self) -> None:
        ref = "TASK-TURBO-RESUME-OK"
        with self.scheduler._review_locks_guard:
            self.scheduler._turbo_resume_refs.add(ref)
        original_thread = threading.Thread
        fail_once = {"armed": True}

        class FailFirstThread(original_thread):
            def start(self) -> None:
                if fail_once["armed"]:
                    fail_once["armed"] = False
                    raise RuntimeError("transient start failure")
                super().start()

        with patch("teamupd.scheduler.threading.Thread", FailFirstThread):
            self.scheduler._drain_deferred_turbo_accepts()
            with self.scheduler._review_locks_guard:
                self.assertIn(ref, self.scheduler._turbo_resume_refs)
            self.scheduler._drain_deferred_turbo_accepts()
        self.assertTrue(
            _wait_for(
                lambda: not self.scheduler._turbo_resume_threads
                and ref not in self.scheduler._turbo_resume_refs,
                timeout=2.0,
            )
        )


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

    def test_drain_status_timeout_rolls_back_new_drain_generation(self) -> None:
        original_get_status = self.app.get_upgrade_status
        original_cancel = self.scheduler.cancel_drain
        cancel_calls: list[bool] = []
        status_calls = {"count": 0}

        def failing_status():
            status_calls["count"] += 1
            if status_calls["count"] == 1:
                raise TimeoutError("release state lock timeout")
            return original_get_status()

        def cancel_spy() -> dict:
            cancel_calls.append(bool(self.app._drain_reload_lock._is_owned()))
            return original_cancel()

        self.app.get_upgrade_status = failing_status  # type: ignore[method-assign]
        self.scheduler.cancel_drain = cancel_spy  # type: ignore[method-assign]
        previous_gen = self.app._drain_gen
        try:
            with self.assertRaises(TimeoutError):
                self.app._prepare_drain_request({"action": "start", "reload": True})
        finally:
            self.app.get_upgrade_status = original_get_status  # type: ignore[method-assign]
            self.scheduler.cancel_drain = original_cancel  # type: ignore[method-assign]
        self.assertFalse(self.scheduler.is_draining())
        self.assertIsNone(self.app._drain_coordinator)
        self.assertEqual(self.app._drain_coordinator_gen, 0)
        self.assertGreater(self.app._drain_gen, previous_gen)
        self.assertEqual(cancel_calls, [True])

        self.store.create_run(
            project_id=self.project["project_id"],
            title="scheduler survives status failure",
            cards=_consult_cards("card-after-rollback"),
            artifact_type="consult",
        )
        self.scheduler._dispatch_available()
        self.assertTrue(self.worker_entered.wait(timeout=2.0))
        self.worker_release.set()

    def test_status_failure_from_stale_request_does_not_roll_back_new_reload_generation(self) -> None:
        blocker = threading.Event()
        held = threading.Thread(target=blocker.wait, daemon=True)
        held.start()
        self.addCleanup(held.join, 1.0)
        self.addCleanup(blocker.set)
        self.scheduler._active_threads["held-generations"] = held

        original_get_status = self.app.get_upgrade_status
        status_entered = threading.Event()
        status_release = threading.Event()
        request_a_errors: list[Exception] = []

        def gated_status():
            if threading.current_thread().name == "drain-request-a":
                status_entered.set()
                status_release.wait(timeout=3.0)
                raise TimeoutError("request A status failed")
            return original_get_status()

        def run_request_a() -> None:
            try:
                self.app.handle_drain_request({"action": "start", "reload": True})
            except Exception as exc:
                request_a_errors.append(exc)

        self.app.get_upgrade_status = gated_status  # type: ignore[method-assign]
        request_a = threading.Thread(target=run_request_a, name="drain-request-a", daemon=True)
        try:
            request_a.start()
            self.assertTrue(status_entered.wait(timeout=2.0))
            self.assertEqual(self.app._drain_gen, 1)
            coordinator_a = self.app._drain_coordinator
            self.assertIsNotNone(coordinator_a)

            status, cancelled = self.app.handle_drain_request({"action": "cancel"})
            self.assertEqual(status, 200)
            self.assertEqual(cancelled["state"], "idle")
            self.assertEqual(self.app._drain_gen, 2)

            status, started_c = self.app.handle_drain_request({"action": "start", "reload": True})
            self.assertEqual(status, 200)
            self.assertEqual(started_c["state"], "draining")
            self.assertEqual(self.app._drain_gen, 3)
            coordinator_c = self.app._drain_coordinator
            self.assertIsNotNone(coordinator_c)
            self.assertIsNot(coordinator_c, coordinator_a)

            status_release.set()
            request_a.join(timeout=2.0)
            self.assertFalse(request_a.is_alive())
            self.assertEqual(len(request_a_errors), 1)
            self.assertIsInstance(request_a_errors[0], TimeoutError)

            self.assertEqual(self.app._drain_gen, 3)
            self.assertIs(self.app._drain_coordinator, coordinator_c)
            self.assertEqual(self.app._drain_coordinator_gen, 3)
            drain = self.scheduler.drain_status()
            self.assertTrue(drain["draining"])
            self.assertTrue(drain["reload"])
            self.assertEqual(self.reload_calls, [])
        finally:
            status_release.set()
            request_a.join(timeout=2.0)
            self.app.get_upgrade_status = original_get_status  # type: ignore[method-assign]
            blocker.set()

    def test_status_failure_after_drain_only_upgrade_rolls_back_reload_only(self) -> None:
        status, draining = self.app.handle_drain_request(
            {"action": "start", "reason": "drain-only"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(draining["state"], "draining")
        previous_drain = self.scheduler.drain_status()
        previous_gen = self.app._drain_gen

        original_get_status = self.app.get_upgrade_status

        def failing_status():
            raise TimeoutError("upgrade status failed")

        self.app.get_upgrade_status = failing_status  # type: ignore[method-assign]
        try:
            with self.assertRaises(TimeoutError):
                self.app._prepare_drain_request({"action": "start", "reload": True})
        finally:
            self.app.get_upgrade_status = original_get_status  # type: ignore[method-assign]

        current_drain = self.scheduler.drain_status()
        self.assertTrue(current_drain["draining"])
        self.assertFalse(current_drain["reload"])
        self.assertEqual(current_drain["startedAt"], previous_drain["startedAt"])
        self.assertEqual(current_drain["reason"], "drain-only")
        self.assertIsNone(self.app._drain_coordinator)
        self.assertEqual(self.app._drain_coordinator_gen, 0)
        self.assertEqual(self.app._drain_gen, previous_gen + 2)

    def test_app_normalizes_data_and_repo_roots(self) -> None:
        app = TeamUpApp(
            store=self.store,
            runtime=_Runtime(),
            scheduler=self.scheduler,
            quota_bridge=QuotaAndModelBridge(),
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=self.data_root / "nested" / "..",
            repo_root=self.root / "repo" / "..",
        )
        self.addCleanup(app.kimi_renewal.stop)
        self.assertEqual(app.data_root, self.data_root.resolve())
        self.assertEqual(app.repo_root, self.root.resolve())

    def test_long_reason_is_truncated_to_160_chars(self) -> None:
        status, payload = self._request(
            "POST", "/api/ops/drain", {"action": "start", "reason": "r" * 200}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["drain"]["reason"], "r" * 160)

    def test_rollback_active_backfills_and_snapshot_flag_requires_valid_snapshot(self) -> None:
        caps = self.app.build_status_card()["capabilities"]["gracefulReload"]
        self.assertFalse(caps["rollbackSnapshot"])

        snapshot = _write_valid_snapshot(self.data_root, version="stable", commit_sha="abc123")
        for relative in REQUIRED_SNAPSHOT_FILES:
            self.assertTrue((snapshot / relative).is_file())
        self.assertTrue(validate_snapshot_dir(self.data_root, snapshot))
        write_release_state(
            self.data_root,
            {
                "lastGood": {
                    "version": "stable",
                    "commitSha": "abc123",
                    "snapshotDir": str(snapshot),
                },
                "upgrade": {
                    "state": "rolled_back",
                    "rolledBackToVersion": "stable",
                    "rolledBackToSha": "abc123",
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
        snapshot = _write_valid_snapshot(self.data_root, version="stable", commit_sha="abc123")
        self.assertTrue(validate_snapshot_dir(self.data_root, snapshot))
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

    def test_duplicate_reload_while_pending_start_does_not_strand_scheduler(self) -> None:
        # Request A prepares reload gen 1 and holds its post-send callback.
        status_a, payload_a, post_send_a = self.app._prepare_drain_request(
            {"action": "start", "reload": True, "reason": "req_a"}
        )
        self.assertEqual(status_a, 200)
        self.assertEqual(payload_a["state"], "draining")
        self.assertIsNotNone(post_send_a)
        gen_a = self.app._drain_gen
        coord_a = self.app._drain_coordinator
        self.assertIsNotNone(coord_a)
        self.assertTrue(self.app._drain_coordinator_pending)

        # Duplicate request B arrives BEFORE A's post-send runs, and fails get_upgrade_status().
        with patch.object(self.app, "get_upgrade_status", side_effect=TimeoutError("lock timeout")):
            with self.assertRaises(TimeoutError):
                self.app._prepare_drain_request(
                    {"action": "start", "reload": True, "reason": "req_b"}
                )

        # B must NOT replace A's pending coordinator or bump generation.
        self.assertEqual(self.app._drain_gen, gen_a)
        self.assertIs(self.app._drain_coordinator, coord_a)
        self.assertTrue(self.app._drain_coordinator_pending)
        self.assertTrue(self.scheduler.drain_status()["draining"])

        # A now executes its post-send callback; coordinator starts and invokes reload handler cleanly.
        assert post_send_a is not None
        post_send_a()
        self.assertTrue(self.reload_called.wait(timeout=3.0))
        self.assertEqual(len(self.reload_calls), 1)
        self.assertFalse(self.app._drain_coordinator_pending)

    def test_cancel_a_then_immediate_start_b_old_coordinator_cannot_interfere(self) -> None:
        blocker = threading.Event()
        held = threading.Thread(target=blocker.wait, daemon=True)
        held.start()
        self.addCleanup(held.join, 1.0)
        self.addCleanup(blocker.set)
        self.scheduler._active_threads["held-a"] = held

        old_entered = threading.Event()
        old_release = threading.Event()
        original_wait = self.scheduler.wait_until_drained
        wait_calls = {"n": 0}

        def gated_wait(timeout=None, *, extra_active_fn=None):
            wait_calls["n"] += 1
            if wait_calls["n"] == 1:
                old_entered.set()
                old_release.wait(timeout=5.0)
                return False
            return original_wait(timeout, extra_active_fn=extra_active_fn)

        self.scheduler.wait_until_drained = gated_wait  # type: ignore[method-assign]
        try:
            status, first = self._request(
                "POST", "/api/ops/drain", {"action": "start", "reload": True, "timeoutSeconds": 5}
            )
            self.assertEqual(status, 200)
            self.assertEqual(first["state"], "draining")
            self.assertTrue(old_entered.wait(timeout=2.0))
            coord_a = self.app._drain_coordinator
            gen_a = self.app._drain_gen
            self.assertIsNotNone(coord_a)

            status, cancelled = self._request("POST", "/api/ops/drain", {"action": "cancel"})
            self.assertEqual(status, 200)
            self.assertEqual(cancelled["state"], "idle")
            self.assertGreater(self.app._drain_gen, gen_a)

            status, second = self._request(
                "POST", "/api/ops/drain", {"action": "start", "reload": True, "timeoutSeconds": 5}
            )
            self.assertEqual(status, 200)
            self.assertEqual(second["state"], "draining")
            self.assertTrue(_wait_for(lambda: wait_calls["n"] == 2, timeout=2.0))
            coord_b = self.app._drain_coordinator
            gen_b = self.app._drain_gen
            self.assertIsNotNone(coord_b)
            self.assertIsNot(coord_b, coord_a)
            self.assertGreater(gen_b, gen_a)

            old_release.set()
            self.assertTrue(_wait_for(lambda: coord_a is not None and not coord_a.is_alive(), timeout=2.0))
            self.assertEqual(self.app._drain_gen, gen_b)
            self.assertIs(self.app._drain_coordinator, coord_b)
            self.assertTrue(self.scheduler.is_draining())
            self.assertEqual(self.app._upgrade_state, "idle")
            self.assertEqual(self.reload_calls, [])

            blocker.set()
            self.assertTrue(self.reload_called.wait(timeout=3.0))
            self.assertEqual(len(self.reload_calls), 1)
            self.assertEqual(self.reload_calls[0]["state"], "reloading")
            self.assertEqual(self.reload_calls[0]["active"]["total"], 0)
        finally:
            old_release.set()
            self.scheduler.wait_until_drained = original_wait  # type: ignore[method-assign]
            blocker.set()

    def test_manual_review_and_kimi_renewal_rejected_during_drain_and_refresh_skips(self) -> None:
        detail = _ready_run_for_review(self.store, self.project["project_id"])
        ref = detail["taskRef"]
        blocker = threading.Event()
        held = threading.Thread(target=blocker.wait, daemon=True)
        held.start()
        self.addCleanup(held.join, 1.0)
        self.addCleanup(blocker.set)
        self.scheduler._active_threads["held-drain"] = held

        status, _ = self._request(
            "POST", "/api/ops/drain", {"action": "start", "reload": True, "timeoutSeconds": 5}
        )
        self.assertEqual(status, 200)
        try:
            with self.assertRaises(StoreError) as ctx:
                self.scheduler.run_review_for_task(ref, mode="committee", triggered_by="manual")
            self.assertEqual(ctx.exception.code, "daemon_draining")
            self.assertEqual(ctx.exception.status, 409)

            status, review_err = self._request(
                "POST", "/api/reviews/run", {"task_ref": ref, "mode": "committee"}
            )
            self.assertEqual(status, 409)
            self.assertEqual(review_err["code"], "daemon_draining")
            self.assertIn("暂不接受新的手动审查", review_err["error"])

            status, kimi_err = self._request(
                "POST", "/api/ops/credential-dialog", {"role": "kimicode", "mode": "renew", "poolId": "pool-1"}
            )
            self.assertEqual(status, 409)
            self.assertEqual(kimi_err["ok"], False)
            self.assertEqual(kimi_err["code"], "daemon_draining")
            self.assertEqual(kimi_err["error"], "守护进程正在排空换版，暂不接受新的凭据续期")
            self.assertEqual(self.app.kimi_renewal.handle_post_calls, [])

            with patch.object(
                self.app.quota_bridge,
                "get_quota_pools_with_meta",
                return_value=({"ok": True, "pools": {}}, {}),
            ):
                status, refresh_body = self._request(
                    "POST", "/api/quota-pools/refresh", {"roles": ["kimicode"]}
                )
            self.assertEqual(status, 200)
            self.assertTrue(refresh_body["ok"])
            self.assertEqual(self.app.kimi_renewal.maybe_auto_calls, [])
            self.assertEqual(self.app._kimi_admitted_ops, 0)

            status, cancelled = self._request("POST", "/api/ops/drain", {"action": "cancel"})
            self.assertEqual(status, 200)
            self.assertEqual(cancelled["state"], "idle")
        finally:
            self.scheduler.cancel_drain()
            blocker.set()

        observed: list[int] = []

        def maybe_auto_hook(data, **kwargs):
            observed.append(self.app._kimi_admitted_ops)
            observed.append(self.app.kimi_active())
            return None

        self.app.kimi_renewal.maybe_auto_hook = maybe_auto_hook
        try:
            with patch.object(
                self.app.quota_bridge,
                "get_quota_pools_with_meta",
                return_value=({"ok": True, "pools": {}}, {}),
            ):
                status, _ = self._request("POST", "/api/quota-pools/refresh", {"roles": ["kimicode"]})
            self.assertEqual(status, 200)
        finally:
            self.app.kimi_renewal.maybe_auto_hook = None
        self.assertEqual(observed, [1, 1])
        self.assertEqual(self.app._kimi_admitted_ops, 0)

    def test_kimi_admitted_operation_blocks_zero_active_reload_until_complete(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def blocking_post(body, current_pool, rejected_401_digest):
            entered.set()
            release.wait(timeout=5.0)
            return 200, {"ok": True, "state": "idle"}

        self.app.kimi_renewal.handle_post_hook = blocking_post
        result: list[tuple[int, dict]] = []
        post_thread = threading.Thread(
            target=lambda: result.append(
                self._request(
                    "POST", "/api/ops/credential-dialog", {"role": "kimicode", "mode": "renew"}
                )
            ),
            daemon=True,
        )
        try:
            post_thread.start()
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertEqual(self.app.kimi_active(), 1)
            status, draining = self._request(
                "POST", "/api/ops/drain", {"action": "start", "reload": True, "timeoutSeconds": 5}
            )
            self.assertEqual(status, 200)
            self.assertEqual(draining["state"], "draining")
            time.sleep(0.15)
            self.assertEqual(self.reload_calls, [])
            self.assertEqual(self.app.kimi_active(), 1)
            release.set()
            post_thread.join(timeout=3.0)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0][0], 200)
            self.assertTrue(self.reload_called.wait(timeout=3.0))
            self.assertEqual(len(self.reload_calls), 1)
            self.assertEqual(self.reload_calls[0]["active"]["total"], 0)
            self.assertEqual(self.app._kimi_admitted_ops, 0)
        finally:
            release.set()
            self.app.kimi_renewal.handle_post_hook = None
            post_thread.join(timeout=2.0)
            self.scheduler.cancel_drain()

    def test_inflight_manual_review_blocks_zero_active_reload_until_complete(self) -> None:
        detail = _ready_run_for_review(self.store, self.project["project_id"])
        ref = detail["taskRef"]
        entered = threading.Event()
        release = threading.Event()

        def blocking_review(detail_arg, repo_path, clis, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return _review_pass(detail_arg)

        original_runner = self.scheduler._review_runner
        self.scheduler._review_runner = blocking_review
        review_result: list[dict] = []
        review_thread = threading.Thread(
            target=lambda: review_result.append(
                self.scheduler.run_review_for_task(ref, mode="committee", triggered_by="manual")
            ),
            daemon=True,
        )
        try:
            review_thread.start()
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertEqual(self.scheduler.active_work_counts()["reviews"], 1)
            status, draining = self._request(
                "POST", "/api/ops/drain", {"action": "start", "reload": True, "timeoutSeconds": 5}
            )
            self.assertEqual(status, 200)
            self.assertEqual(draining["state"], "draining")
            time.sleep(0.15)
            self.assertEqual(self.reload_calls, [])
            release.set()
            review_thread.join(timeout=3.0)
            self.assertEqual(len(review_result), 1)
            self.assertEqual(review_result[0].get("verdict"), "pass")
            self.assertTrue(self.reload_called.wait(timeout=3.0))
            self.assertEqual(len(self.reload_calls), 1)
            self.assertEqual(self.reload_calls[0]["active"]["total"], 0)
        finally:
            release.set()
            self.scheduler._review_runner = original_runner
            review_thread.join(timeout=2.0)
            self.scheduler.cancel_drain()

    def test_zero_active_reload_boundary_manual_review_race_is_registered_or_409(self) -> None:
        original_runner = self.scheduler._review_runner
        try:
            for idx in range(3):
                self.reload_calls.clear()
                self.reload_called.clear()
                detail = _ready_run_for_review(self.store, self.project["project_id"], card_id=f"card-race-{idx}")
                ref = detail["taskRef"]
                entered = threading.Event()
                release = threading.Event()

                def blocking_review(detail_arg, repo_path, clis, **kwargs):
                    entered.set()
                    release.wait(timeout=5.0)
                    return _review_pass(detail_arg)

                self.scheduler._review_runner = blocking_review
                barrier = threading.Barrier(2)
                review_out: list[tuple[str, object]] = []

                def run_review():
                    barrier.wait(timeout=3.0)
                    try:
                        review_out.append(
                            ("ok", self.scheduler.run_review_for_task(ref, mode="committee", triggered_by="manual"))
                        )
                    except StoreError as exc:
                        review_out.append(("store_error", exc))

                drain_out: list[tuple[int, dict]] = []

                def run_drain():
                    barrier.wait(timeout=3.0)
                    drain_out.append(
                        self._request(
                            "POST", "/api/ops/drain", {"action": "start", "reload": True, "timeoutSeconds": 5}
                        )
                    )

                rt = threading.Thread(target=run_review, daemon=True)
                dt = threading.Thread(target=run_drain, daemon=True)
                rt.start()
                dt.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not entered.is_set() and not review_out:
                    time.sleep(0.01)
                if entered.is_set():
                    # Review was admitted first: drain must wait for it.
                    time.sleep(0.1)
                    self.assertEqual(self.reload_calls, [])
                    release.set()
                rt.join(timeout=3.0)
                dt.join(timeout=3.0)
                release.set()
                self.assertEqual(len(drain_out), 1)
                self.assertEqual(drain_out[0][0], 200)
                self.assertEqual(len(review_out), 1)
                kind, outcome = review_out[0]
                if kind == "store_error":
                    self.assertIsInstance(outcome, StoreError)
                    self.assertEqual(outcome.code, "daemon_draining")
                    self.assertEqual(outcome.status, 409)
                else:
                    self.assertEqual(kind, "ok")
                    self.assertEqual(outcome.get("verdict"), "pass")
                self.assertTrue(self.reload_called.wait(timeout=3.0))
                self.assertEqual(len(self.reload_calls), 1)
                self.assertEqual(self.reload_calls[0]["active"]["total"], 0)
                with self.app._drain_reload_lock:
                    self.app._upgrade_state = "idle"
                    self.app._upgrade_reason = ""
                self.scheduler.cancel_drain()
        finally:
            self.scheduler._review_runner = original_runner


class SupervisedBootHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.repo_root = _write_repo_runtime(self.root / "repo")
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
            start_paused=True,
        )
        self.addCleanup(self.scheduler.stop)
        self.addCleanup(self.worker_release.set)
        self.on_reload_calls: list[int] = []

        def on_reload_accept() -> str | None:
            self.on_reload_calls.append(1)
            self.scheduler.resume_admission()
            record_healthy_release(
                self.data_root,
                self.repo_root,
                version="0.7.0",
                deployment_id="dep-test",
                commit_sha="abc123def456",
            )
            return None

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
            supervised_boot=True,
            on_reload_accept=on_reload_accept,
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
        self.project = self.store.create_project(name="supervised", workspace_path=str(self.root))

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

    def _write_cli_session(self) -> Path:
        session_dir = self.root / "cli-session"
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "cli-session.json").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "port": self.port,
                    "dataDir": str(self.data_root.resolve()),
                    "token": self.app.cli_token,
                }
            ),
            encoding="utf-8",
        )
        return session_dir

    def test_candidate_accept_integration_waits_for_persisted_idle(self) -> None:
        write_release_state(self.data_root, {"upgrade": {"state": "reloading", "reason": "deploy"}})
        accept_calls: list[int] = []

        def accept_without_snapshot() -> None:
            accept_calls.append(1)
            self.scheduler.resume_admission()

        self.app._on_reload_accept = accept_without_snapshot
        status, before = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(before["state"], "reloading")
        self.assertIsNone(before["lastRollback"])
        self.assertIsNone(before["pendingRollback"])

        session_dir = self._write_cli_session()
        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
            accepted = reloader_module.accept_daemon(
                os.getpid(), self.port, self.data_root, ROOT, timeout_sec=1.0
            )
        self.assertTrue(accepted)
        self.assertEqual(accept_calls, [1])
        status, accepted_not_persisted = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertTrue(accepted_not_persisted["supervisedAccepted"])
        self.assertEqual(accepted_not_persisted["state"], "reloading")

        write_release_state(self.data_root, {"upgrade": {"state": "idle"}})
        status, completed = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(completed["state"], "idle")
        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
            self.assertTrue(
                reloader_module.accept_daemon(
                    os.getpid(), self.port, self.data_root, ROOT, timeout_sec=1.0
                )
            )
        self.assertEqual(accept_calls, [1])

    def test_rollback_accept_integration_isolates_pending_rollback(self) -> None:
        pending = {"version": "stable", "commitSha": "abc123", "reason": "boot_timeout"}
        write_release_state(
            self.data_root,
            {"upgrade": {"state": "reloading", "reason": "boot_timeout", "pendingRollback": pending}},
        )
        self.app.rollback_active = True
        self.app._on_reload_accept = lambda: self.scheduler.resume_admission()

        status, before = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(before["state"], "reloading")
        self.assertEqual(before["pendingRollback"], pending)
        self.assertIsNone(before["lastRollback"])

        session_dir = self._write_cli_session()
        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
            self.assertTrue(
                reloader_module.accept_daemon(
                    os.getpid(), self.port, self.data_root, ROOT, timeout_sec=1.0
                )
            )
        status, accepted_not_persisted = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertTrue(accepted_not_persisted["supervisedAccepted"])
        self.assertEqual(accepted_not_persisted["state"], "reloading")
        self.assertEqual(accepted_not_persisted["pendingRollback"], pending)
        self.assertIsNone(accepted_not_persisted["lastRollback"])

        write_release_state(
            self.data_root,
            {
                "lastRollback": pending,
                "upgrade": {
                    "state": "rolled_back",
                    "reason": "boot_timeout",
                    "rolledBackToVersion": "stable",
                    "rolledBackToSha": "abc123",
                },
            },
        )
        status, completed = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(completed["state"], "rolled_back")
        self.assertEqual(completed["lastRollback"], pending)
        self.assertIsNone(completed["pendingRollback"])
        self.assertEqual(completed["rolledBackToVersion"], "stable")

    def test_supervised_boot_waits_for_reload_accept_then_claims_and_records_snapshot(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="supervised boot",
            cards=_consult_cards("card-1"),
            artifact_type="consult",
        )
        self.assertFalse(self.app._reload_accepted)
        self.assertTrue(self.scheduler.is_admission_paused())
        self.scheduler._dispatch_available()
        self.assertFalse(self.worker_entered.is_set())
        self.assertEqual(self.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "queued")
        self.assertIsNone(read_release_state(self.data_root).get("lastGood"))

        status, upgrade = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(upgrade["state"], "reloading")
        self.assertFalse(upgrade["supervisedAccepted"])
        self.assertEqual(upgrade["snapshotError"], "")

        status, mismatch = self._request(
            "POST", "/api/ops/reload-accept", {"expectedPid": os.getpid() + 1}
        )
        self.assertEqual(status, 409)
        self.assertEqual(mismatch["code"], "pid_mismatch")
        self.assertTrue(self.scheduler.is_admission_paused())
        self.assertEqual(self.on_reload_calls, [])
        self.assertIsNone(read_release_state(self.data_root).get("lastGood"))

        status, accepted = self._request(
            "POST", "/api/ops/reload-accept", {"expectedPid": os.getpid()}
        )
        self.assertEqual(status, 200)
        self.assertTrue(accepted["ok"])
        self.assertTrue(accepted["accepted"])
        self.assertEqual(accepted["pid"], os.getpid())
        self.assertEqual(accepted["snapshotError"], "")
        self.assertFalse(self.scheduler.is_admission_paused())
        self.assertEqual(self.on_reload_calls, [1])
        state = read_release_state(self.data_root)
        self.assertIsNotNone(state.get("lastGood"))
        snapshot_dir = Path(str(state["lastGood"]["snapshotDir"]))
        self.assertTrue(validate_snapshot_dir(self.data_root, snapshot_dir))

        status, after = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertTrue(after["supervisedAccepted"])
        self.assertEqual(after["snapshotError"], "")

        status, accepted_again = self._request("POST", "/api/ops/reload-accept", {})
        self.assertEqual(status, 200)
        self.assertTrue(accepted_again["ok"])
        self.assertTrue(accepted_again["accepted"])

        self.scheduler._dispatch_available()
        self.assertTrue(self.worker_entered.wait(timeout=2.0))
        self.worker_release.set()
        self.assertTrue(
            _wait_for(
                lambda: self.store.get_run_detail(run["taskRef"])["cards"][0]["status"] == "passed",
                timeout=2.0,
            )
        )
        self.assertTrue(_wait_for(lambda: self.scheduler.active_work_counts()["total"] == 0))

    def test_reload_accept_is_idempotent_and_exposes_snapshot_error(self) -> None:
        calls: list[int] = []

        def fail_snapshot() -> str:
            calls.append(1)
            return "snapshot failed: disk full"

        self.app._on_reload_accept = fail_snapshot
        status, payload = self._request("POST", "/api/ops/reload-accept", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["snapshotError"], "snapshot failed: disk full")
        status, upgrade = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(status, 200)
        self.assertEqual(upgrade["snapshotError"], "snapshot failed: disk full")
        self.assertTrue(upgrade["supervisedAccepted"])

        self.app._on_reload_accept = lambda: ""
        status, repeated = self._request("POST", "/api/ops/reload-accept", {})
        self.assertEqual(status, 200)
        self.assertEqual(repeated["snapshotError"], "snapshot failed: disk full")
        self.assertEqual(calls, [1])

        self.app.set_snapshot_error("")
        status, upgrade_ok = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(upgrade_ok["snapshotError"], "")


class DaemonStartupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_run_daemon_normalizes_relative_data_dir_before_mutex_db_and_app(self) -> None:
        captured: dict[str, object] = {}
        original_cwd = os.getcwd()

        class FakeScheduler:
            def __init__(self, **kwargs):
                captured["scheduler_kwargs"] = kwargs

            def start(self) -> None:
                captured["scheduler_started"] = True

            def stop(self, timeout: float = 5.0) -> None:
                return None

            def wake(self) -> None:
                return None

        class FakeKimi:
            def stop(self, timeout: float = 5.0) -> None:
                return None

        class FakeApp:
            def __init__(self, **kwargs):
                captured["app_kwargs"] = kwargs
                self.kimi_renewal = FakeKimi()

            def set_snapshot_error(self, err: str) -> None:
                captured.setdefault("snapshot_errors", []).append(err)

        class FakeServer:
            def __init__(self, addr, app):
                self.app = app

            def serve_forever(self, *args, **kwargs) -> None:
                return None

            def shutdown(self) -> None:
                return None

            def server_close(self) -> None:
                return None

        class FakeSoundNotifier:
            @classmethod
            def from_env(cls):
                return None

        def fake_mutex(name: str = "Local", *, lock_dir=None):
            captured["lock_dir"] = lock_dir
            return None

        (self.root / "rel-repo").mkdir()
        os.chdir(self.root)
        try:
            with (
                patch.dict(
                    os.environ,
                    {
                        "TEAMUP_SUPERVISED_BOOT": "",
                        "TEAMUP_ROLLBACK_ACTIVE": "",
                        "TEAMUP_ORIGINAL_REPO_ROOT": "rel-repo",
                    },
                ),
                patch.object(daemon_module, "DispatchScheduler", FakeScheduler),
                patch.object(daemon_module, "TeamUpApp", FakeApp),
                patch.object(daemon_module, "TeamUpHTTPServer", FakeServer),
                patch.object(daemon_module, "_acquire_single_instance_mutex", side_effect=fake_mutex),
                patch.object(daemon_module, "_find_latest_legacy_workbench_db", return_value=None),
                patch.object(daemon_module, "sync_login_path", return_value={}),
                patch.object(daemon_module, "SystemSoundNotifier", FakeSoundNotifier),
                patch.object(daemon_module.signal, "signal", return_value=None),
            ):
                rc = daemon_module.run_daemon(
                    data_root=Path("rel-data"),
                    port=0,
                    skip_mutex=False,
                    skip_session_publish=True,
                )
        finally:
            os.chdir(original_cwd)

        expected = (self.root / "rel-data").resolve()
        self.assertEqual(rc, 0)
        self.assertEqual(captured["lock_dir"], expected)
        app_kwargs = captured["app_kwargs"]
        self.assertEqual(app_kwargs["data_root"], expected)
        self.assertEqual(app_kwargs["repo_root"], (self.root / "rel-repo").resolve())
        self.assertTrue(Path(app_kwargs["data_root"]).is_absolute())
        self.assertEqual(captured["scheduler_kwargs"]["data_root"], expected)
        self.assertTrue((expected / "teamup.sqlite3").is_file())
        self.assertTrue((expected / "logs").is_dir())

    def test_run_daemon_supervised_boot_pauses_and_reload_accept_records_snapshot(self) -> None:
        captured: dict[str, object] = {}
        scheduler_instances: list[object] = []
        app_instances: list[object] = []

        class FakeScheduler:
            def __init__(self, **kwargs):
                captured["scheduler_kwargs"] = kwargs
                self.resume_calls = 0
                scheduler_instances.append(self)

            def start(self) -> None:
                captured["scheduler_started"] = True

            def stop(self, timeout: float = 5.0) -> None:
                return None

            def wake(self) -> None:
                return None

            def resume_admission(self) -> None:
                self.resume_calls += 1

        class FakeKimi:
            def stop(self, timeout: float = 5.0) -> None:
                return None

        class FakeApp:
            def __init__(self, **kwargs):
                captured["app_kwargs"] = kwargs
                self.snapshot_errors: list[str] = []
                self.kimi_renewal = FakeKimi()
                app_instances.append(self)

            def set_snapshot_error(self, err: str) -> None:
                self.snapshot_errors.append(err)

        class FakeServer:
            def __init__(self, addr, app):
                self.app = app

            def serve_forever(self, *args, **kwargs) -> None:
                return None

            def shutdown(self) -> None:
                return None

            def server_close(self) -> None:
                return None

        class FakeSoundNotifier:
            @classmethod
            def from_env(cls):
                return None

        release_calls: list[tuple[tuple, dict]] = []

        def fake_record(*args, **kwargs):
            release_calls.append((args, kwargs))
            return {"lastGood": {"version": "0.7.0"}}

        with (
            patch.dict(os.environ, {"TEAMUP_SUPERVISED_BOOT": "true", "TEAMUP_ROLLBACK_ACTIVE": ""}),
            patch.object(daemon_module, "DispatchScheduler", FakeScheduler),
            patch.object(daemon_module, "TeamUpApp", FakeApp),
            patch.object(daemon_module, "TeamUpHTTPServer", FakeServer),
            patch.object(daemon_module, "_publish_cli_session_and_shim", return_value=None),
            patch.object(daemon_module, "cli_session_dir", return_value=self.root / "session"),
            patch.object(daemon_module, "_find_latest_legacy_workbench_db", return_value=None),
            patch.object(daemon_module, "sync_login_path", return_value={}),
            patch.object(daemon_module, "SystemSoundNotifier", FakeSoundNotifier),
            patch.object(daemon_module, "record_healthy_release", side_effect=fake_record),
            patch.object(daemon_module, "resolve_git_head_sha", return_value="abc123def456"),
            patch.object(daemon_module.signal, "signal", return_value=None),
        ):
            rc = daemon_module.run_daemon(
                data_root=self.root / "sup-data",
                port=0,
                skip_mutex=True,
                skip_session_publish=False,
            )

        self.assertEqual(rc, 0)
        self.assertTrue(captured["scheduler_kwargs"]["start_paused"])
        self.assertTrue(captured["app_kwargs"]["supervised_boot"])
        callback = captured["app_kwargs"]["on_reload_accept"]
        self.assertTrue(callable(callback))
        time.sleep(0.05)
        self.assertEqual(release_calls, [])

        with (
            patch.object(daemon_module, "record_healthy_release", side_effect=fake_record),
            patch.object(daemon_module, "resolve_git_head_sha", return_value="abc123def456"),
        ):
            started_at = time.monotonic()
            self.assertIsNone(callback())
            self.assertLess(time.monotonic() - started_at, 0.5)
            self.assertTrue(_wait_for(lambda: len(release_calls) == 1, timeout=2.0))
        self.assertEqual(scheduler_instances[0].resume_calls, 1)
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(app_instances[0].snapshot_errors, [""])

        stderr_buf = io.StringIO()
        with (
            patch.object(
                daemon_module,
                "record_healthy_release",
                side_effect=RuntimeError("disk full"),
            ),
            redirect_stderr(stderr_buf),
        ):
            returned = callback()
            self.assertTrue(
                _wait_for(
                    lambda: app_instances[0].snapshot_errors[-1] == "disk full",
                    timeout=2.0,
                )
            )
        self.assertIsNone(returned)
        self.assertIn("[teamupd] release snapshot failed: disk full", stderr_buf.getvalue())
        self.assertEqual(app_instances[0].snapshot_errors[-1], "disk full")

    def test_managed_snapshot_preserves_reloading_until_supervisor_commits_idle(self) -> None:
        captured: dict[str, object] = {}

        class FakeScheduler:
            def __init__(self, **kwargs):
                self.paused = bool(kwargs.get("start_paused"))

            def start(self) -> None:
                return None

            def stop(self, timeout: float = 5.0) -> None:
                return None

            def wake(self) -> None:
                return None

            def resume_admission(self) -> None:
                self.paused = False

            def drain_status(self) -> dict:
                return {
                    "draining": False,
                    "reload": False,
                    "reason": "",
                    "startedAt": None,
                    "active": {"workers": 0, "reviews": 0, "turboMerges": 0, "total": 0},
                }

        class FakeServer:
            def __init__(self, addr, app):
                captured["app"] = app

            def serve_forever(self, *args, **kwargs) -> None:
                return None

            def server_close(self) -> None:
                return None

        class FakeSoundNotifier:
            @classmethod
            def from_env(cls):
                return None

        data_root = self.root / "managed-snapshot-data"
        write_release_state(data_root, {"upgrade": {"state": "reloading", "reason": "deploy"}})
        real_record = daemon_module.record_healthy_release
        real_finalize = reloader_module._finalize_healthy_release
        snapshot_calls: list[dict] = []
        snapshot_finished = threading.Event()

        def recording_snapshot(*args, **kwargs):
            snapshot_calls.append(kwargs)
            try:
                parameters = inspect.signature(real_record).parameters.values()
                if any(
                    parameter.name == "update_upgrade_state"
                    or parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters
                ):
                    return real_record(*args, **kwargs)
                record_kwargs = dict(kwargs)
                update_upgrade_state = record_kwargs.pop("update_upgrade_state")

                def compatible_finalize(data_root_arg, manifest):
                    if update_upgrade_state:
                        return real_finalize(data_root_arg, manifest)
                    with reloader_module._release_state_lock(data_root_arg):
                        state = read_release_state(data_root_arg)
                        if manifest is not None:
                            state["lastGood"] = manifest
                        write_release_state(data_root_arg, state)
                        return state

                with patch.object(
                    reloader_module,
                    "_finalize_healthy_release",
                    side_effect=compatible_finalize,
                ):
                    return real_record(*args, **record_kwargs)
            finally:
                snapshot_finished.set()

        record_patcher = patch.object(
            daemon_module, "record_healthy_release", side_effect=recording_snapshot
        )
        sha_patcher = patch.object(daemon_module, "resolve_git_head_sha", return_value="abc123def456")
        record_patcher.start()
        sha_patcher.start()
        self.addCleanup(record_patcher.stop)
        self.addCleanup(sha_patcher.stop)
        with (
            patch.dict(os.environ, {"TEAMUP_SUPERVISED_BOOT": "true", "TEAMUP_ROLLBACK_ACTIVE": ""}),
            patch.object(daemon_module, "DispatchScheduler", FakeScheduler),
            patch.object(daemon_module, "TeamUpHTTPServer", FakeServer),
            patch.object(daemon_module, "_find_latest_legacy_workbench_db", return_value=None),
            patch.object(daemon_module, "sync_login_path", return_value={}),
            patch.object(daemon_module, "SystemSoundNotifier", FakeSoundNotifier),
            patch.object(daemon_module.signal, "signal", return_value=None),
            patch("teamupd.server.KimiRenewalManager", lambda **kwargs: _KimiRenewal()),
        ):
            self.assertEqual(
                daemon_module.run_daemon(
                    data_root=data_root,
                    port=0,
                    skip_mutex=True,
                    skip_session_publish=True,
                ),
                0,
            )

        app = captured["app"]
        self.assertIsInstance(app, TeamUpApp)
        httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = int(httpd.server_address[1])
        app.port = port
        server_thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        server_thread.start()
        try:
            def request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                try:
                    connection.request(
                        method,
                        path,
                        body=json.dumps(body).encode("utf-8") if body is not None else None,
                        headers={
                            "Content-Type": "application/json",
                            "Origin": f"http://127.0.0.1:{port}",
                        },
                    )
                    response = connection.getresponse()
                    raw = response.read()
                    return int(response.status), json.loads(raw.decode("utf-8")) if raw else {}
                finally:
                    connection.close()

            status, accepted = request("POST", "/api/ops/reload-accept", {})
            self.assertEqual(status, 200)
            self.assertTrue(accepted["accepted"])
            self.assertTrue(snapshot_finished.wait(timeout=3.0))
            self.assertTrue(
                _wait_for(lambda: read_release_state(data_root).get("lastGood") is not None)
            )
            self.assertEqual(len(snapshot_calls), 1)
            self.assertIs(snapshot_calls[0]["update_upgrade_state"], False)

            status, reloading = request("GET", "/api/ops/upgrade-status")
            self.assertEqual(status, 200)
            self.assertEqual(reloading["state"], "reloading")
            self.assertIsNotNone(reloading["lastGood"])
            self.assertTrue(reloading["lastGood"]["snapshotReady"])

            write_release_state(data_root, {"upgrade": {"state": "idle"}})
            status, idle = request("GET", "/api/ops/upgrade-status")
            self.assertEqual(status, 200)
            self.assertEqual(idle["state"], "idle")
            self.assertEqual(idle["lastGood"], reloading["lastGood"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            server_thread.join(timeout=3.0)

    def test_real_http_reload_accept_returns_before_delayed_daemon_snapshot(self) -> None:
        captured: dict[str, object] = {}
        scheduler_instances: list[object] = []

        class FakeScheduler:
            def __init__(self, **kwargs):
                self.paused = bool(kwargs.get("start_paused"))
                self.resume_calls = 0
                scheduler_instances.append(self)

            def start(self) -> None:
                return None

            def stop(self, timeout: float = 5.0) -> None:
                return None

            def wake(self) -> None:
                return None

            def resume_admission(self) -> None:
                self.resume_calls += 1
                self.paused = False

            def drain_status(self) -> dict:
                return {
                    "draining": False,
                    "reload": False,
                    "reason": "",
                    "startedAt": None,
                    "active": {"workers": 0, "reviews": 0, "turboMerges": 0, "total": 0},
                }

        class FakeServer:
            def __init__(self, addr, app):
                captured["app"] = app

            def serve_forever(self, *args, **kwargs) -> None:
                return None

            def server_close(self) -> None:
                return None

        class FakeSoundNotifier:
            @classmethod
            def from_env(cls):
                return None

        snapshot_started = threading.Event()
        snapshot_finished = threading.Event()
        snapshot_calls: list[int] = []

        def slow_snapshot(*args, **kwargs):
            snapshot_calls.append(1)
            snapshot_started.set()
            time.sleep(2.0)
            snapshot_finished.set()
            return {"lastGood": {"version": "0.7.0"}}

        data_root = self.root / "async-http-data"
        with (
            patch.dict(os.environ, {"TEAMUP_SUPERVISED_BOOT": "true", "TEAMUP_ROLLBACK_ACTIVE": ""}),
            patch.object(daemon_module, "DispatchScheduler", FakeScheduler),
            patch.object(daemon_module, "TeamUpHTTPServer", FakeServer),
            patch.object(daemon_module, "_find_latest_legacy_workbench_db", return_value=None),
            patch.object(daemon_module, "sync_login_path", return_value={}),
            patch.object(daemon_module, "SystemSoundNotifier", FakeSoundNotifier),
            patch.object(daemon_module, "record_healthy_release", side_effect=slow_snapshot),
            patch.object(daemon_module, "resolve_git_head_sha", return_value="abc123def456"),
            patch.object(daemon_module.signal, "signal", return_value=None),
            patch("teamupd.server.KimiRenewalManager", lambda **kwargs: _KimiRenewal()),
        ):
            self.assertEqual(
                daemon_module.run_daemon(
                    data_root=data_root,
                    port=0,
                    skip_mutex=True,
                    skip_session_publish=True,
                ),
                0,
            )
            app = captured["app"]
            self.assertIsInstance(app, TeamUpApp)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            port = int(httpd.server_address[1])
            app.port = port
            server_thread = threading.Thread(
                target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            server_thread.start()
            try:
                def post_accept() -> tuple[float, int, dict]:
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                    started_at = time.monotonic()
                    try:
                        connection.request(
                            "POST",
                            "/api/ops/reload-accept",
                            body=b"{}",
                            headers={
                                "Content-Type": "application/json",
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                        )
                        response = connection.getresponse()
                        payload = json.loads(response.read().decode("utf-8"))
                        return time.monotonic() - started_at, int(response.status), payload
                    finally:
                        connection.close()

                elapsed, status, payload = post_accept()
                self.assertEqual(status, 200)
                self.assertTrue(payload["accepted"])
                self.assertLess(elapsed, 0.5)
                self.assertEqual(scheduler_instances[0].resume_calls, 1)
                self.assertFalse(scheduler_instances[0].paused)
                repeated_elapsed, repeated_status, _ = post_accept()
                self.assertEqual(repeated_status, 200)
                self.assertLess(repeated_elapsed, 0.5)
                self.assertTrue(snapshot_started.wait(timeout=1.0))
                self.assertFalse(snapshot_finished.is_set())
                self.assertTrue(snapshot_finished.wait(timeout=3.0))
                self.assertEqual(snapshot_calls, [1])
                self.assertEqual(scheduler_instances[0].resume_calls, 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server_thread.join(timeout=3.0)

    def test_sighup_install_failure_closes_pipe_and_listener(self) -> None:
        class FakeScheduler:
            def __init__(self, **kwargs):
                pass

            def start(self) -> None:
                return None

            def stop(self, timeout: float = 5.0) -> None:
                return None

            def wake(self) -> None:
                return None

        class FakeApp:
            def __init__(self, **kwargs):
                self.kimi_renewal = _KimiRenewal()

            def set_snapshot_error(self, err: str) -> None:
                return None

        class FakeServer:
            def __init__(self, addr, app):
                self.app = app

            def serve_forever(self, *args, **kwargs) -> None:
                return None

            def server_close(self) -> None:
                return None

        class FakeSoundNotifier:
            @classmethod
            def from_env(cls):
                return None

        original_start = daemon_module._start_sighup_pipe_listener
        original_stop = daemon_module._stop_sighup_pipe
        real_os = daemon_module.os

        class PosixOsProxy:
            name = "posix"

            def __getattr__(self, name):
                return getattr(real_os, name)

        pipes: list[tuple[int, int, threading.Thread]] = []
        stop_calls: list[tuple[int, int, threading.Thread]] = []
        fake_sighup = object()

        def start_spy(on_sighup):
            pipe = original_start(on_sighup)
            pipes.append(pipe)
            return pipe

        def stop_spy(read_fd, write_fd, thread):
            stop_calls.append((read_fd, write_fd, thread))
            original_stop(read_fd, write_fd, thread)

        def failing_signal(sig, handler):
            if sig is fake_sighup:
                raise RuntimeError("SIGHUP install failed")
            return None

        with (
            patch.dict(os.environ, {"TEAMUP_SUPERVISED_BOOT": "", "TEAMUP_ROLLBACK_ACTIVE": ""}),
            patch.object(daemon_module, "os", PosixOsProxy()),
            patch.object(daemon_module.signal, "SIGHUP", fake_sighup, create=True),
            patch.object(daemon_module.signal, "getsignal", return_value=None),
            patch.object(daemon_module.signal, "signal", side_effect=failing_signal),
            patch.object(daemon_module, "_start_sighup_pipe_listener", side_effect=start_spy),
            patch.object(daemon_module, "_stop_sighup_pipe", side_effect=stop_spy),
            patch.object(daemon_module, "DispatchScheduler", FakeScheduler),
            patch.object(daemon_module, "TeamUpApp", FakeApp),
            patch.object(daemon_module, "TeamUpHTTPServer", FakeServer),
            patch.object(daemon_module, "_find_latest_legacy_workbench_db", return_value=None),
            patch.object(daemon_module, "sync_login_path", return_value={}),
            patch.object(daemon_module, "SystemSoundNotifier", FakeSoundNotifier),
        ):
            rc = daemon_module.run_daemon(
                data_root=self.root / "sighup-failure-data",
                port=0,
                skip_mutex=True,
                skip_session_publish=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(pipes), 1)
        self.assertEqual(stop_calls, [pipes[0]])
        self.assertFalse(pipes[0][2].is_alive())
        for fd in pipes[0][:2]:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_sighup_pipe_dispatches_multiple_triggers_and_exits_cleanly(self) -> None:
        calls: list[int] = []

        def on_sighup() -> None:
            calls.append(len(calls) + 1)

        read_fd, write_fd, listener = daemon_module._start_sighup_pipe_listener(on_sighup)
        try:
            handler = daemon_module._make_sighup_signal_handler(write_fd)
            with patch.object(
                daemon_module.threading,
                "Thread",
                side_effect=AssertionError("signal handler must not create threads"),
            ):
                for _ in range(3):
                    handler(None, None)
            self.assertTrue(_wait_for(lambda: len(calls) == 3, timeout=2.0))
            self.assertTrue(listener.is_alive())
        finally:
            daemon_module._stop_sighup_pipe(read_fd, write_fd, listener)
        self.assertFalse(listener.is_alive())


if __name__ == "__main__":
    unittest.main()
