"""Tests for v0.9.4 scheduler pull-worker first-priority grace wait window."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.runtime import ScopedDiffResult, VerifyResult, WorktreeHandle
from teamupd.scheduler import (
    DEFAULT_PULL_WORKER_FIRST_WAIT_SEC,
    MAX_PULL_WORKER_FIRST_WAIT_SEC,
    DispatchScheduler,
    _effective_pull_worker_first_wait_sec,
)
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


class _FakeRuntime:
    name = "fake_worktree"

    def is_isolated_verify_ready(self) -> tuple[bool, str]:
        return True, ""

    def resolve_head_commit(self, repo_path: Path) -> str:
        del repo_path
        return "a" * 40

    def prepare_worktree(
        self,
        repo_path: Path,
        base_commit: str,
        worktree_dir: Path,
        branch_name: str,
        shared_dirs=None,
        *,
        upstream_commits=None,
    ) -> WorktreeHandle:
        del shared_dirs, upstream_commits
        wt = Path(worktree_dir)
        wt.mkdir(parents=True, exist_ok=True)
        return WorktreeHandle(
            repo_path=Path(repo_path),
            worktree_dir=wt,
            branch_name=branch_name,
            base_commit=base_commit,
            effective_base=base_commit,
            linked_mounts=[],
        )

    def ensure_repo_map_file(self, handle: WorktreeHandle, paths: list[str]):
        del handle, paths
        return None

    def detach_repo_map(self, handle: WorktreeHandle) -> bool:
        del handle
        return True

    def detach_mounts(self, handle: WorktreeHandle) -> None:
        del handle

    def has_worktree_changes(self, handle: WorktreeHandle) -> bool:
        del handle
        return False

    def run_verification(self, handle, checks, python_path, **kwargs) -> VerifyResult:
        del handle, checks, python_path, kwargs
        return VerifyResult(ok=True, passed_count=0, total_count=0)

    def commit_scoped_changes(
        self, handle, exclusive_paths, message, **kwargs,
    ) -> ScopedDiffResult:
        del handle, exclusive_paths, message, kwargs
        return ScopedDiffResult(ok=True, changed_paths=["src/a.py"], commit_sha="b" * 40)


class PullWorkerGraceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = TeamUpStore(db_path=self.root / "state.db")
        self.store.create_project(project_id="p1", name="demo", workspace_path=str(self.repo))

    def _make_scheduler(self, roles: tuple[str, ...] = ("kimicode",)) -> tuple[DispatchScheduler, mock.Mock]:
        clis = {
            r: HostCliInfo(role=r, configured=True, exe=r, status="ready")
            for r in roles
        }
        runner = mock.Mock(
            return_value=WorkerRunOutcome(
                completed=True,
                exit_code=0,
                reason_code="completed",
                summary="done",
            )
        )
        sched = DispatchScheduler(
            self.store,
            _FakeRuntime(),
            self.root,
            clis=clis,
            worker_runner=runner,
        )
        self.addCleanup(sched.stop, 2.0)
        return sched, runner

    def _create_run(self, cards: list[dict]) -> dict:
        return self.store.create_run(
            project_id="p1",
            title="grace-test",
            scope="scope",
            lead_role="codex",
            base_commit="a" * 40,
            artifact_type="consult",
            artifact_spec={"deliverable": "结论"},
            approval_mode="auto",
            cards=cards,
        )

    def _set_task_timestamps(
        self,
        run_id: str,
        card_id: str,
        *,
        task_updated_at: str | None = None,
        run_created_at: str | None = None,
        excluded_roles: list[str] | None = None,
        policy_excluded_roles: list[str] | None = None,
    ) -> None:
        with self.store._tx() as (conn, _):
            if task_updated_at is not None:
                conn.execute(
                    "UPDATE tasks SET updated_at = ? WHERE run_id = ? AND card_id = ?",
                    (task_updated_at, run_id, card_id),
                )
            if run_created_at is not None:
                conn.execute(
                    "UPDATE runs SET created_at = ? WHERE run_id = ?",
                    (run_created_at, run_id),
                )
            if excluded_roles is not None:
                conn.execute(
                    "UPDATE tasks SET excluded_roles_json = ? WHERE run_id = ? AND card_id = ?",
                    (json.dumps(excluded_roles), run_id, card_id),
                )
            if policy_excluded_roles is not None:
                conn.execute(
                    "UPDATE tasks SET policy_excluded_roles_json = ? WHERE run_id = ? AND card_id = ?",
                    (json.dumps(policy_excluded_roles), run_id, card_id),
                )

    def _join_workers(self, sched: DispatchScheduler) -> None:
        with sched._lock:
            threads = list(sched._active_threads.values())
        for t in threads:
            t.join(timeout=3.0)

    def test_env_var_parsing_clamping_and_zero_disable(self) -> None:
        self.assertEqual(DEFAULT_PULL_WORKER_FIRST_WAIT_SEC, 210)
        self.assertEqual(MAX_PULL_WORKER_FIRST_WAIT_SEC, 900)

        cases = [
            (None, 210),
            ("", 210),
            ("   ", 210),
            ("not-an-int", 210),
            ("12.5", 210),
            ("0", 0),
            ("-10", 0),
            ("1", 1),
            ("210", 210),
            ("900", 900),
            ("901", 900),
            ("99999", 900),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                env_patch = {} if raw is None else {"TEAMUP_PULL_WORKER_WAIT_SEC": raw}
                with mock.patch.dict(os.environ, env_patch, clear=False):
                    if raw is None:
                        os.environ.pop("TEAMUP_PULL_WORKER_WAIT_SEC", None)
                    self.assertEqual(_effective_pull_worker_first_wait_sec(), expected)

        sched, runner = self._make_scheduler(("kimicode",))
        run = self._create_run([{
            "cardId": "c-zero",
            "title": "zero disable",
            "summary": "work",
            "paths": [],
            "eligibleRoles": ["geminiweb", "kimicode"],
            "maxAttempts": 1,
            "timeoutSeconds": 60,
        }])
        with mock.patch.dict(os.environ, {"TEAMUP_PULL_WORKER_WAIT_SEC": "0"}, clear=False):
            sched._dispatch_available()
            self._join_workers(sched)
        self.assertEqual(runner.call_count, 1)
        detail = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail["cards"][0]["status"], "passed")
        self.assertEqual(detail["cards"][0]["assignedRole"], "kimicode")

    def test_pull_worker_first_waits_under_210s_and_releases_after_210s(self) -> None:
        sched, runner = self._make_scheduler(("kimicode",))
        run = self._create_run([{
            "cardId": "c-grace",
            "title": "grace card",
            "summary": "work",
            "paths": [],
            "eligibleRoles": ["geminiweb", "kimicode"],
            "maxAttempts": 1,
            "timeoutSeconds": 60,
        }])
        run_id = run["runId"]
        now = datetime.now(timezone.utc)

        # Queued 30s ago (< 210s): local scheduler must hold off
        self._set_task_timestamps(run_id, "c-grace", task_updated_at=(now - timedelta(seconds=30)).isoformat())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEAMUP_PULL_WORKER_WAIT_SEC", None)
            sched._dispatch_available()
            self._join_workers(sched)
        self.assertEqual(runner.call_count, 0)
        detail_wait = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail_wait["cards"][0]["status"], "queued")

        # Queued 210s ago (>= 210s): fallback local CLI claims immediately
        self._set_task_timestamps(run_id, "c-grace", task_updated_at=(now - timedelta(seconds=210)).isoformat())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEAMUP_PULL_WORKER_WAIT_SEC", None)
            sched._dispatch_available()
            self._join_workers(sched)
        self.assertEqual(runner.call_count, 1)
        detail_done = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail_done["cards"][0]["status"], "passed")
        self.assertEqual(detail_done["cards"][0]["assignedRole"], "kimicode")

    def test_pull_worker_own_claim_unblocked_during_grace_window(self) -> None:
        sched, runner = self._make_scheduler(("kimicode",))
        run = self._create_run([{
            "cardId": "c-pull",
            "title": "pull card",
            "summary": "work",
            "paths": [],
            "eligibleRoles": ["geminiweb", "kimicode"],
            "maxAttempts": 1,
            "timeoutSeconds": 60,
        }])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEAMUP_PULL_WORKER_WAIT_SEC", None)
            sched._dispatch_available()
            self._join_workers(sched)
        self.assertEqual(runner.call_count, 0)

        # Pull-worker direct claim (as used by teamup_wait_for_card) is never blocked
        claimed = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["cardId"], "c-pull")
        self.assertEqual(claimed["role"], "geminiweb")
        self.assertEqual(claimed["runId"], run["runId"])

    def test_excluded_or_policy_excluded_pull_worker_releases_immediately(self) -> None:
        for mode in ("excluded_roles", "policy_excluded_roles"):
            with self.subTest(mode=mode):
                sched, runner = self._make_scheduler(("kimicode",))
                run = self._create_run([{
                    "cardId": f"c-{mode}",
                    "title": mode,
                    "summary": "work",
                    "paths": [],
                    "eligibleRoles": ["geminiweb", "kimicode"],
                    "maxAttempts": 1,
                    "timeoutSeconds": 60,
                }])
                kwargs = {mode: ["geminiweb"]}
                self._set_task_timestamps(run["runId"], f"c-{mode}", **kwargs)
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("TEAMUP_PULL_WORKER_WAIT_SEC", None)
                    sched._dispatch_available()
                    self._join_workers(sched)
                self.assertEqual(runner.call_count, 1)
                detail = self.store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["cards"][0]["status"], "passed")
                self.assertEqual(detail["cards"][0]["assignedRole"], "kimicode")

    def test_local_cli_first_does_not_wait(self) -> None:
        sched, runner = self._make_scheduler(("kimicode",))
        run = self._create_run([{
            "cardId": "c-local-first",
            "title": "local first",
            "summary": "work",
            "paths": [],
            "eligibleRoles": ["kimicode", "geminiweb"],
            "maxAttempts": 1,
            "timeoutSeconds": 60,
        }])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEAMUP_PULL_WORKER_WAIT_SEC", None)
            sched._dispatch_available()
            self._join_workers(sched)
        self.assertEqual(runner.call_count, 1)
        detail = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail["cards"][0]["status"], "passed")
        self.assertEqual(detail["cards"][0]["assignedRole"], "kimicode")

    def test_missing_or_invalid_updated_at_fallback_and_fail_open(self) -> None:
        sched, _ = self._make_scheduler(("kimicode",))
        base_dt = datetime(2027, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
        base_ts = base_dt.timestamp()
        base_iso = base_dt.isoformat()

        task_base = {
            "eligible_roles_json": json.dumps(["geminiweb", "kimicode"]),
            "excluded_roles_json": "[]",
            "policy_excluded_roles_json": "[]",
        }

        with mock.patch.dict(os.environ, {"TEAMUP_PULL_WORKER_WAIT_SEC": "210"}, clear=False):
            # Missing/invalid updated_at falls back to run_row.created_at
            self.assertTrue(
                sched._is_waiting_for_first_pull_worker(
                    {"created_at": base_iso},
                    {**task_base, "updated_at": ""},
                    now_ts=base_ts + 60.0,
                )
            )
            self.assertTrue(
                sched._is_waiting_for_first_pull_worker(
                    {"created_at": base_iso},
                    {**task_base, "updated_at": "not-a-timestamp"},
                    now_ts=base_ts + 60.0,
                )
            )
            self.assertFalse(
                sched._is_waiting_for_first_pull_worker(
                    {"created_at": base_iso},
                    {**task_base, "updated_at": "not-a-timestamp"},
                    now_ts=base_ts + 210.0,
                )
            )
            # Both updated_at and created_at missing/invalid -> fail-open (False)
            self.assertFalse(
                sched._is_waiting_for_first_pull_worker(
                    {"created_at": "bad-ts"},
                    {**task_base, "updated_at": ""},
                    now_ts=base_ts + 10.0,
                )
            )
            self.assertFalse(
                sched._is_waiting_for_first_pull_worker(
                    {},
                    {**task_base, "updated_at": None},
                    now_ts=base_ts + 10.0,
                )
            )
            # Negative age (future clock skew) -> fail-open (False)
            self.assertFalse(
                sched._is_waiting_for_first_pull_worker(
                    {"created_at": base_iso},
                    {**task_base, "updated_at": base_iso},
                    now_ts=base_ts - 5.0,
                )
            )

    def test_combined_with_active_iso_cooldown_keys_both_filters_apply(self) -> None:
        sched, runner = self._make_scheduler(("kimicode",))
        run = self._create_run([
            {
                "cardId": "c-cooldown",
                "title": "in iso cooldown",
                "summary": "work 1",
                "paths": [],
                "eligibleRoles": ["kimicode"],
                "maxAttempts": 1,
                "timeoutSeconds": 60,
            },
            {
                "cardId": "c-grace-wait",
                "title": "waiting for pull worker",
                "summary": "work 2",
                "paths": [],
                "eligibleRoles": ["geminiweb", "kimicode"],
                "maxAttempts": 1,
                "timeoutSeconds": 60,
            },
            {
                "cardId": "c-ready",
                "title": "ready fallback",
                "summary": "work 3",
                "paths": [],
                "eligibleRoles": ["kimicode"],
                "maxAttempts": 1,
                "timeoutSeconds": 60,
            },
        ])
        run_id = run["runId"]
        with sched._lock:
            sched._iso_requeue_cooldown[(run_id, "c-cooldown")] = time.monotonic() + 60.0

        with mock.patch.dict(os.environ, {"TEAMUP_PULL_WORKER_WAIT_SEC": "210"}, clear=False):
            sched._dispatch_available()
            self._join_workers(sched)

        self.assertEqual(runner.call_count, 1)
        detail = self.store.get_run_detail(run["taskRef"])
        by_id = {c["cardId"]: c for c in detail["cards"]}
        self.assertEqual(by_id["c-cooldown"]["status"], "queued")
        self.assertEqual(by_id["c-grace-wait"]["status"], "queued")
        self.assertEqual(by_id["c-ready"]["status"], "passed")
        self.assertEqual(by_id["c-ready"]["assignedRole"], "kimicode")


if __name__ == "__main__":
    unittest.main()
