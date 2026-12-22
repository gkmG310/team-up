"""Pure-Python unit tests for Team Up v0.8.2 geminiweb 10x10 multi-project concurrency."""
from __future__ import annotations

from pathlib import Path
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from trisession.headless_job import HeadlessProcessResult
from teamupd.adapters.base import HostCliInfo
from teamupd.diagnostics import DiagnosticsTracker
from teamupd.docker_verify import (
    DEFAULT_DOCKER_VERIFY_CONCURRENCY,
    REMOTE_ISOLATED_VERIFY_ROLES,
    _DOCKER_VERIFY_SEMAPHORE,
    _acquire_docker_verify_slot,
    probe_docker_verify_runtime,
    run_isolated_docker_verification,
    seal_worktree_snapshot,
)
from teamupd.mcp_bridge import (
    DEFAULT_PULL_ROLE_CONCURRENCY,
    GEMINIWEB_MAX_CONCURRENCY,
    GEMINIWEB_MAX_PROJECTS,
    GEMINIWEB_PER_PROJECT_CONCURRENCY,
    McpLeaseManager,
    _LEASE_EXTEND_CAP_SEC,
    _fingerprint_scoped_worktree,
    _git_allows_crlf_normalization,
    _git_hash_object_bytes,
    pull_role_concurrency_limits,
)
from teamupd.mcp_remote import RemoteMcpServer
from teamupd.runtime import (
    LocalWorktreeRuntime,
    ScopedDiffResult,
    VerifyResult,
    WorktreeHandle,
    _run_git as runtime_run_git,
)
from teamupd.scheduler import DispatchScheduler
from teamupd.server import EventBroadcaster, TeamUpApp, TeamUpHTTPServer
from teamupd.store import DEFAULT_PER_ROLE_CONCURRENCY, StoreError, TeamUpStore
from teamupd.workers import WorkerRunOutcome


class _FakeRuntime:
    """Zero-subprocess runtime stub for pure-Python container-safe concurrency tests."""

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
        shared_dirs: list[dict[str, str]] | None = None,
        *,
        upstream_commits: list[str] | None = None,
    ) -> WorktreeHandle:
        del shared_dirs, upstream_commits
        wt = Path(worktree_dir)
        wt.mkdir(parents=True, exist_ok=True)
        return WorktreeHandle(
            repo_path=Path(repo_path),
            worktree_dir=wt,
            branch_name=branch_name,
            base_commit=base_commit or ("a" * 40),
            effective_base=base_commit or ("a" * 40),
            linked_mounts=[],
        )

    def ensure_repo_map_file(self, handle: WorktreeHandle, paths: list[str]) -> None:
        del handle, paths

    def detach_repo_map(self, handle: WorktreeHandle) -> bool:
        del handle
        return True

    def detach_mounts(self, handle: WorktreeHandle) -> None:
        del handle

    def cleanup_worktree(self, handle: WorktreeHandle) -> None:
        shutil.rmtree(handle.worktree_dir, ignore_errors=True)

    def has_worktree_changes(self, handle: WorktreeHandle) -> bool:
        del handle
        return False


class _CountingBroadcaster(EventBroadcaster):
    def __init__(self) -> None:
        super().__init__()
        self.wait_calls = 0

    def wait_after(self, seq: int, live_tick: int = 0, timeout: float = 15.0) -> tuple[int, int]:
        self.wait_calls += 1
        return super().wait_after(seq, live_tick, timeout=timeout)


class _QuotaStub:
    def provider_status(self) -> dict[str, object]:
        return {"name": "stub", "available": True, "degraded": False}

    def role_quota_score(self, role: str) -> float:
        del role
        return 80.0

    def get_quota_pools(self, *, force_refresh: bool = False) -> dict[str, object]:
        del force_refresh
        return {"ok": True, "bindings": {}, "pools": {}}


class _R19FakeRuntime(_FakeRuntime):
    """Configurable fake runtime for R19 candidate-blob binding and drift tests."""

    def __init__(
        self,
        *,
        changed_paths_fn=None,
        commit_handler=None,
        verify_handler=None,
    ) -> None:
        self.changed_paths_fn = changed_paths_fn
        self.commit_handler = commit_handler
        self.verify_handler = verify_handler
        self.scope_calls = 0
        self.verify_calls = 0
        self.commit_calls: list[dict[str, object]] = []

    def ensure_repo_map_file(self, handle: WorktreeHandle, paths: list[str]) -> None:
        del paths
        mp = handle.worktree_dir / ".teamup" / "repo-map.md"
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text("# repo map\n", encoding="utf-8")

    def detach_repo_map(self, handle: WorktreeHandle) -> bool:
        mp = handle.worktree_dir / ".teamup" / "repo-map.md"
        if mp.exists():
            mp.unlink()
        return True

    def check_scoped_changes(self, handle: WorktreeHandle, paths: list[str]) -> ScopedDiffResult:
        del handle
        self.scope_calls += 1
        if callable(self.changed_paths_fn):
            result = self.changed_paths_fn(paths, self.scope_calls)
            if isinstance(result, ScopedDiffResult):
                return result
            return ScopedDiffResult(ok=True, changed_paths=list(result))
        return ScopedDiffResult(ok=True, changed_paths=list(paths))

    def run_verification(
        self,
        handle: WorktreeHandle,
        commands: list[object],
        extra_pythonpath: list[str],
        **kwargs: object,
    ) -> VerifyResult:
        del extra_pythonpath
        self.verify_calls += 1
        if callable(self.verify_handler):
            handled = self.verify_handler(handle, commands, kwargs)
            if isinstance(handled, VerifyResult):
                return handled
        return VerifyResult(ok=True, passed_count=len(commands), total_count=len(commands))

    def commit_scoped_changes(
        self,
        handle: WorktreeHandle,
        paths: list[str],
        message: str,
        **kwargs: object,
    ) -> ScopedDiffResult:
        self.commit_calls.append({
            "handle": handle,
            "paths": list(paths),
            "message": message,
            "kwargs": dict(kwargs),
        })
        if callable(self.commit_handler):
            return self.commit_handler(handle, paths, message, kwargs)
        return ScopedDiffResult(
            ok=True,
            commit_sha="c" * 40,
            changed_paths=list(paths),
            diff_stats={"files": len(paths), "added": 1, "deleted": 0},
        )


class _KimiRenewalStub:
    def capability_status(self) -> dict[str, object]:
        return {"wired": True, "supported": False}

    def peek_status(self) -> None:
        return None

    def stop(self) -> None:
        return None


class GeminiWebConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.runtime = _FakeRuntime()

    def _create_project_with_cards(
        self,
        index: int,
        *,
        card_count: int,
        roles: tuple[str, ...] = ("geminiweb",),
        artifact_type: str = "code",
    ) -> tuple[dict[str, object], dict[str, object]]:
        ws = self.root / f"proj_{index:02d}"
        ws.mkdir(parents=True, exist_ok=True)
        project = self.store.create_project(
            name=f"Proj-{index:02d}",
            workspace_path=str(ws),
            project_id=f"proj-{index:02d}",
        )
        cards = [
            {
                "cardId": f"card-{c}",
                "title": f"P{index:02d} Card {c}",
                "paths": [] if artifact_type != "code" else [f"mod_{index:02d}_{c:02d}.py"],
                "eligibleRoles": list(roles),
            }
            for c in range(1, card_count + 1)
        ]
        run = self.store.create_run(
            project_id=str(project["project_id"]),
            title=f"Run-{index:02d}",
            base_commit="a" * 40,
            cards=cards,
            artifact_type=artifact_type,
        )
        return project, run

    def _claim_geminiweb(self) -> dict[str, object] | None:
        return self.store.claim_next_dispatch(
            available_roles={"geminiweb"},
            per_role_concurrency=GEMINIWEB_MAX_CONCURRENCY,
            max_concurrency=None,
            per_project_concurrency=GEMINIWEB_PER_PROJECT_CONCURRENCY,
            max_active_projects=GEMINIWEB_MAX_PROJECTS,
        )

    def test_constants_and_pull_role_limits(self) -> None:
        self.assertEqual(GEMINIWEB_MAX_PROJECTS, 10)
        self.assertEqual(GEMINIWEB_PER_PROJECT_CONCURRENCY, 10)
        self.assertEqual(GEMINIWEB_MAX_CONCURRENCY, 100)
        self.assertEqual(DEFAULT_PULL_ROLE_CONCURRENCY, 1)
        self.assertEqual(
            pull_role_concurrency_limits(" GeminiWeb "),
            {"maxTotal": 100, "perProject": 10, "maxProjects": 10},
        )
        self.assertEqual(
            pull_role_concurrency_limits("kimiwork"),
            {"maxTotal": 1, "perProject": 1, "maxProjects": 1},
        )

    def test_10x10_exact_boundary_fair_interleaving_and_11th_project_unlock(self) -> None:
        projects: list[str] = []
        runs: list[dict[str, object]] = []
        for idx in range(11):
            proj, run = self._create_project_with_cards(idx, card_count=11, roles=("geminiweb",))
            projects.append(str(proj["project_id"]))
            runs.append(run)

        claimed: list[dict[str, object]] = []
        for _ in range(100):
            job = self._claim_geminiweb()
            self.assertIsNotNone(job)
            assert job is not None
            claimed.append(job)

        # 101st claim hits 10x10 boundary and returns None even though 21 cards remain queued.
        self.assertIsNone(self._claim_geminiweb())

        # First 10 claims interleave fairly across 10 distinct projects (1 card per project).
        first_ten_projects = [str(item["projectId"]) for item in claimed[:10]]
        self.assertEqual(len(set(first_ten_projects)), 10)
        self.assertEqual(set(first_ten_projects), set(projects[:10]))

        # Exactly 10 active projects x 10 cards each; 11th project has 0 claimed cards.
        counts_by_proj: dict[str, int] = {}
        for item in claimed:
            pid = str(item["projectId"])
            counts_by_proj[pid] = counts_by_proj.get(pid, 0) + 1
        self.assertEqual(len(counts_by_proj), 10)
        self.assertNotIn(projects[10], counts_by_proj)
        for pid in projects[:10]:
            self.assertEqual(counts_by_proj[pid], 10)

        # Complete all 10 active cards of project 9 and cancel its run (or drain remaining card):
        # 11th project immediately unlocks on the very next claim!
        p9_id = projects[9]
        for item in claimed:
            if str(item["projectId"]) == p9_id:
                self.store.finish_dispatch(str(item["dispatchId"]), passed=True, commit_sha="b" * 40)
        p9_last = self._claim_geminiweb()
        self.assertIsNotNone(p9_last)
        assert p9_last is not None
        self.assertEqual(p9_last["projectId"], p9_id)
        self.store.finish_dispatch(str(p9_last["dispatchId"]), passed=True, commit_sha="b" * 40)

        unlocked_p10: list[dict[str, object]] = []
        for _ in range(10):
            nxt = self._claim_geminiweb()
            self.assertIsNotNone(nxt)
            assert nxt is not None
            self.assertEqual(nxt["projectId"], projects[10])
            unlocked_p10.append(nxt)
        self.assertEqual(len(unlocked_p10), 10)
        self.assertIsNone(self._claim_geminiweb())
        self.assertEqual(len(runs), 11)

    def test_local_cli_not_starved_by_100_active_geminiweb_dispatches(self) -> None:
        for idx in range(10):
            self._create_project_with_cards(idx, card_count=10, roles=("geminiweb",))
        for _ in range(100):
            self.assertIsNotNone(self._claim_geminiweb())

        _codex_proj, codex_run = self._create_project_with_cards(
            99, card_count=2, roles=("codex",), artifact_type="research",
        )

        # Without exclude_global_cap_roles, max_concurrency=12 blocks behind 100 active dispatches.
        self.assertIsNone(
            self.store.claim_next_dispatch(
                available_roles={"codex"},
                per_role_concurrency=4,
                max_concurrency=12,
            )
        )

        # With exclude_global_cap_roles={"geminiweb"}, codex claims normally.
        codex_job = self.store.claim_next_dispatch(
            available_roles={"codex"},
            per_role_concurrency=4,
            max_concurrency=12,
            exclude_global_cap_roles={"geminiweb"},
        )
        self.assertIsNotNone(codex_job)
        assert codex_job is not None
        self.assertEqual(codex_job["role"], "codex")
        self.assertEqual(codex_job["taskRef"], codex_run["taskRef"])

        # DispatchScheduler._dispatch_available also passes exclude_global_cap_roles=REMOTE_ISOLATED_VERIFY_ROLES.
        entered = threading.Event()
        clis = {
            "codex": HostCliInfo(role="codex", configured=True, exe="codex", status="ready"),
        }

        def _fast_worker(cli: HostCliInfo, **kwargs: object) -> WorkerRunOutcome:
            del cli, kwargs
            entered.set()
            return WorkerRunOutcome(completed=True, exit_code=0, summary="ok")

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.root / "sched",
            quota_bridge=_QuotaStub(),
            clis=clis,
            worker_runner=_fast_worker,
        )
        self.addCleanup(scheduler.stop)
        self.assertIn("geminiweb", REMOTE_ISOLATED_VERIFY_ROLES)
        scheduler._dispatch_available()
        self.assertTrue(entered.wait(timeout=5.0))

    def test_mcp_lease_manager_multi_lease_no_busy_wait_and_role_status(self) -> None:
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.root / "mgr-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        broadcaster = _CountingBroadcaster()
        mgr = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            broadcaster=broadcaster,
            data_root=self.root / "mgr-data",
        )

        gw_status_0 = mgr.role_status("geminiweb")
        self.assertEqual(gw_status_0["maxConcurrency"], 100)
        self.assertEqual(gw_status_0["perProjectConcurrency"], 10)
        self.assertEqual(gw_status_0["maxActiveProjects"], 10)
        self.assertEqual(gw_status_0["activeProjects"], 0)
        self.assertEqual(gw_status_0["activeLeases"], 0)

        kw_status_0 = mgr.role_status("kimiwork")
        self.assertEqual(kw_status_0["maxConcurrency"], 1)
        self.assertEqual(kw_status_0["perProjectConcurrency"], 1)
        self.assertEqual(kw_status_0["maxActiveProjects"], 1)

        # Project 0 has 12 geminiweb cards: claims 10, then 11th returns timeout=True immediately with zero busy-wait.
        self._create_project_with_cards(0, card_count=12, roles=("geminiweb",))
        for _ in range(10):
            res = mgr.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["claimed"])

        t0 = time.monotonic()
        full_proj_res = mgr.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
        elapsed_zero = time.monotonic() - t0
        self.assertEqual(full_proj_res, {"ok": True, "claimed": False, "timeout": True, "role": "geminiweb"})
        self.assertLess(elapsed_zero, 1.0)
        self.assertEqual(broadcaster.wait_calls, 0)

        # A-P1-2: auto_claim=False must NOT report available=True for a capped project.
        full_proj_peek = mgr.wait_for_card("geminiweb", timeout_sec=0, auto_claim=False)
        self.assertEqual(full_proj_peek, {"ok": True, "claimed": False, "timeout": True, "role": "geminiweb"})

        # Non-zero timeout blocks via real EventBroadcaster.wait_after (<= 2 calls over 1s, no tight spin).
        timed_res = mgr.wait_for_card("geminiweb", timeout_sec=1, auto_claim=True)
        self.assertEqual(timed_res, {"ok": True, "claimed": False, "timeout": True, "role": "geminiweb"})
        self.assertGreaterEqual(broadcaster.wait_calls, 1)
        self.assertLessEqual(broadcaster.wait_calls, 2)

        # A-P1-3: 1 pending claim currently in _verifying_claims must NOT 503 a concurrent geminiweb caller.
        mgr._pending_claim_verifications["dsp-verifying-test"] = {"role": "geminiweb"}
        mgr._verifying_claims.add("dsp-verifying-test")
        try:
            self.assertIsNone(mgr._resolve_pending_claim_for_role("geminiweb", lease_seconds=1800))
        finally:
            mgr._verifying_claims.discard("dsp-verifying-test")
            mgr._pending_claim_verifications.pop("dsp-verifying-test", None)

        # Custom role_limits override on McpLeaseManager is normalized and returned via role_concurrency_limits.
        mgr_custom = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            broadcaster=broadcaster,
            data_root=self.root / "mgr-custom",
            role_limits={"GeminiWeb": {"maxTotal": 6, "perProject": 3, "maxProjects": 2}},
        )
        self.assertEqual(
            mgr_custom.role_concurrency_limits("geminiweb"),
            {"maxTotal": 6, "perProject": 3, "maxProjects": 2},
        )

        # Claiming from a second project increments activeProjects to 2.
        self._create_project_with_cards(1, card_count=2, roles=("geminiweb",))
        res_p1 = mgr.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(res_p1["claimed"])
        res_p1b = mgr.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(res_p1b["claimed"])
        gw_status_active = mgr.role_status("geminiweb")
        self.assertEqual(gw_status_active["activeLeases"], 12)
        self.assertEqual(gw_status_active["activeProjects"], 2)
        self.assertEqual(gw_status_active["maxConcurrency"], 100)
        self.assertEqual(gw_status_active["perProjectConcurrency"], 10)
        self.assertEqual(gw_status_active["maxActiveProjects"], 10)

        # A-P1-1: kimiwork is NOT starved when geminiweb already holds >= 12 active dispatches.
        self._create_project_with_cards(2, card_count=3, roles=("kimiwork",))
        kw_first = mgr.wait_for_card("kimiwork", timeout_sec=0, auto_claim=True)
        self.assertTrue(kw_first["claimed"])
        kw_second = mgr.wait_for_card("kimiwork", timeout_sec=0, auto_claim=True)
        self.assertFalse(kw_second["claimed"])
        self.assertTrue(kw_second["timeout"])
        self.assertEqual(mgr.role_status("kimiwork")["activeLeases"], 1)

    def test_docker_verify_slot_semaphore_bounded_cancel_and_deadline(self) -> None:
        self.assertEqual(DEFAULT_DOCKER_VERIFY_CONCURRENCY, 4)
        self.assertIsInstance(_DOCKER_VERIFY_SEMAPHORE, threading.BoundedSemaphore)

        sem = threading.BoundedSemaphore(2)
        self.assertIsNone(_acquire_docker_verify_slot(sem, deadline=time.monotonic() + 5.0, cancel_check=lambda: False))
        self.assertIsNone(_acquire_docker_verify_slot(sem, deadline=time.monotonic() + 5.0, cancel_check=lambda: False))

        # Deadline expiry returns "isolated_verify_unavailable" promptly.
        t_start = time.monotonic()
        err_timeout = _acquire_docker_verify_slot(
            sem,
            deadline=t_start + 0.15,
            cancel_check=lambda: False,
        )
        self.assertEqual(err_timeout, "isolated_verify_unavailable")
        self.assertLess(time.monotonic() - t_start, 1.5)

        # Cancellation callback returns "task_cancelled".
        cancel_flag = threading.Event()
        threading.Timer(0.08, cancel_flag.set).start()
        err_cancel = _acquire_docker_verify_slot(
            sem,
            deadline=time.monotonic() + 5.0,
            cancel_check=cancel_flag.is_set,
        )
        self.assertEqual(err_cancel, "task_cancelled")

        # Releasing a slot unblocks a waiting caller.
        threading.Timer(0.08, sem.release).start()
        self.assertIsNone(
            _acquire_docker_verify_slot(
                sem,
                deadline=time.monotonic() + 5.0,
                cancel_check=lambda: False,
            )
        )
        sem.release()
        sem.release()

        # Bounded concurrency stress: 8 threads through a cap-4 semaphore never exceed 4 active simultaneously.
        cap4 = threading.BoundedSemaphore(4)
        lock = threading.Lock()
        active = {"cur": 0, "peak": 0}

        def _worker() -> None:
            err = _acquire_docker_verify_slot(cap4, deadline=time.monotonic() + 5.0, cancel_check=lambda: False)
            self.assertIsNone(err)
            try:
                with lock:
                    active["cur"] += 1
                    active["peak"] = max(active["peak"], active["cur"])
                time.sleep(0.04)
            finally:
                with lock:
                    active["cur"] -= 1
                cap4.release()

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)
        self.assertLessEqual(active["peak"], 4)
        self.assertGreaterEqual(active["peak"], 2)

        # run_isolated_docker_verification propagates slot busy as retryable isolated_verify_unavailable without invoking docker CLI.
        exhausted = threading.BoundedSemaphore(1)
        self.assertTrue(exhausted.acquire(blocking=False))
        try:
            vres = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                total_timeout=0.05,
                semaphore=exhausted,
            )
            self.assertFalse(vres.ok)
            self.assertEqual(vres.reason_code, "isolated_verify_unavailable")
            self.assertIsInstance(vres.failure, dict)
            self.assertEqual(vres.failure["checkName"], "isolated-docker-slot")
        finally:
            exhausted.release()

        # Semaphore is released on probe failure (ok=False) AND probe exception (RuntimeError),
        # and aborts before probing when already cancelled or past deadline.
        free_sem = threading.BoundedSemaphore(1)
        with mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value={"ok": False, "reason": "down"}):
            vres_fail = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                semaphore=free_sem,
            )
        self.assertFalse(vres_fail.ok)
        self.assertEqual(vres_fail.reason_code, "isolated_verify_unavailable")
        self.assertTrue(free_sem.acquire(blocking=False))
        free_sem.release()

        with mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", side_effect=RuntimeError("boom")):
            unavailable = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                semaphore=free_sem,
            )
            self.assertFalse(unavailable.ok)
            self.assertEqual(unavailable.reason_code, "isolated_verify_unavailable")
            self.assertNotIn("boom", str(unavailable.failure))
        self.assertTrue(free_sem.acquire(blocking=False))
        free_sem.release()

        with mock.patch("teamupd.docker_verify.probe_docker_verify_runtime") as probe_mock:
            vres_cancelled = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                cancel_check=lambda: True,
                semaphore=free_sem,
            )
            self.assertEqual(vres_cancelled.reason_code, "task_cancelled")
            probe_mock.assert_not_called()
        self.assertTrue(free_sem.acquire(blocking=False))
        free_sem.release()

    def test_multi_run_same_project_and_drain_held_share_cap(self) -> None:
        proj, _run1 = self._create_project_with_cards(0, card_count=6, roles=("geminiweb",))
        self.store.create_run(
            project_id=str(proj["project_id"]),
            title="Run-00-B",
            base_commit="a" * 40,
            cards=[
                {"cardId": f"b-{c}", "title": f"B{c}", "paths": [f"b_{c}.py"], "eligibleRoles": ["geminiweb"]}
                for c in range(1, 7)
            ],
            artifact_type="code",
        )
        claimed: list[dict[str, object]] = []
        for _ in range(10):
            job = self._claim_geminiweb()
            self.assertIsNotNone(job)
            assert job is not None
            claimed.append(job)
        # 11th across two runs of the SAME project is blocked at 10/10.
        self.assertIsNone(self._claim_geminiweb())

        # Cancel one active dispatch with drain-unverified hold: still counts toward the 10/10 project cap!
        held_did = str(claimed[0]["dispatchId"])
        self.store.finish_dispatch(
            held_did,
            passed=False,
            reason_code="orphan_process_drain_unverified",
            proc_meta={"state": "drain_unverified", "pid": 999999},
        )
        self.assertIsNone(self._claim_geminiweb())

    def test_active_summary_and_http_request_queue_size(self) -> None:
        self._create_project_with_cards(0, card_count=2, roles=("geminiweb",))
        self._create_project_with_cards(1, card_count=1, roles=("codex",), artifact_type="research")
        self._create_project_with_cards(2, card_count=1, roles=("kimiwork",), artifact_type="research")
        self.assertIsNotNone(self._claim_geminiweb())
        self.assertIsNotNone(self.store.claim_next_dispatch(available_roles={"codex"}))
        self.assertIsNotNone(self.store.claim_next_dispatch(available_roles={"kimiwork"}))

        # float("inf") does not crash with OverflowError.
        _tasks, running_roles = self.store.get_active_summary(
            per_role_concurrency=DEFAULT_PER_ROLE_CONCURRENCY,
            role_max_concurrency={"geminiweb": GEMINIWEB_MAX_CONCURRENCY, "codex": float("inf")},  # type: ignore[dict-item]
        )
        self.assertEqual(running_roles["geminiweb"]["maxConcurrency"], 100)
        self.assertEqual(running_roles["codex"]["maxConcurrency"], DEFAULT_PER_ROLE_CONCURRENCY)

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.root / "app-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            quota_bridge=_QuotaStub(),
            static_dir=REPO / "window" / "kimi_vendor",
            port=0,
            cli_token="0" * 64,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewalStub(),
            data_root=self.root / "app-data",
            repo_root=self.root,
            diagnostics=DiagnosticsTracker(),
            sandbox_mode=True,
        )
        snap = app.build_snapshot()
        self.assertEqual(snap["runningRoles"]["geminiweb"]["maxConcurrency"], 100)
        self.assertEqual(snap["runningRoles"]["kimiwork"]["maxConcurrency"], 1)
        self.assertEqual(snap["runningRoles"]["codex"]["maxConcurrency"], DEFAULT_PER_ROLE_CONCURRENCY)

        status_card = app.build_status_card()
        self.assertEqual(status_card["runningRoles"]["geminiweb"]["maxConcurrency"], 100)
        self.assertEqual(status_card["runningRoles"]["kimiwork"]["maxConcurrency"], 1)
        self.assertEqual(status_card["hosts"]["kimiwork"]["mcp"]["maxConcurrency"], 1)

        self.assertGreaterEqual(TeamUpHTTPServer.request_queue_size, 128)
        self.assertGreaterEqual(RemoteMcpServer.request_queue_size, 128)

    def test_edit_workspace_file_replace_allows_up_to_2mib_file_with_512kib_delta_cap(self) -> None:
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.root / "edit-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "edit-data",
        )
        proj_ws = self.root / "proj_edit"
        proj_ws.mkdir(parents=True, exist_ok=True)
        self.store.create_project(name="ProjEdit", workspace_path=str(proj_ws), project_id="proj-edit")
        self.store.create_run(
            project_id="proj-edit",
            title="EditLimitRun",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": "card-edit",
                    "title": "Edit Large File",
                    "paths": ["large.js", "huge.js", "bomb.txt"],
                    "eligibleRoles": ["geminiweb"],
                }
            ],
            artifact_type="code",
        )
        claimed = mgr.claim_next("geminiweb")
        self.assertTrue(claimed["claimed"])
        did = str(claimed["card"]["dispatchId"])
        wt = Path(str(claimed["card"]["worktreePath"]))

        # ~700 KiB file (> 512 KiB, < 2 MiB): small replace MUST succeed.
        large_file = wt / "large.js"
        large_file.write_text(("a" * 700_000) + "\nconst MARKER = 1;\n", encoding="utf-8")
        res_ok = mgr.edit_workspace_file(
            did,
            role="geminiweb",
            path="large.js",
            mode="replace",
            target="const MARKER = 1;",
            replacement="const MARKER = 2;",
        )
        self.assertTrue(res_ok["ok"])
        self.assertIn("const MARKER = 2;", large_file.read_text(encoding="utf-8"))

        # Single replace with net growth > 512 KiB MUST still fail with edit_payload_too_large.
        bomb_file = wt / "bomb.txt"
        bomb_file.write_text("EEEE", encoding="utf-8")
        with self.assertRaises(StoreError) as cm_bomb:
            mgr.edit_workspace_file(
                did,
                role="geminiweb",
                path="bomb.txt",
                mode="replace",
                target="E",
                replacement="X" * 200_000,
                expected_count=0,
            )
        self.assertEqual(cm_bomb.exception.code, "edit_payload_too_large")

        # File > 2 MiB MUST fail with file_too_large.
        huge_file = wt / "huge.js"
        huge_file.write_bytes(b"h" * (2 * 1024 * 1024 + 1))
        with self.assertRaises(StoreError) as cm_huge:
            mgr.edit_workspace_file(
                did,
                role="geminiweb",
                path="huge.js",
                mode="replace",
                target="h",
                replacement="H",
            )
        self.assertEqual(cm_huge.exception.code, "file_too_large")

    def test_r12_p1_1_slot_busy_refunds_attempts_and_succeeds_after_release(self) -> None:
        class _IsolatedFakeRuntime(_FakeRuntime):
            def ensure_repo_map_file(self, handle: WorktreeHandle, paths: list[str]) -> None:
                del paths
                mp = handle.worktree_dir / ".teamup" / "repo-map.md"
                mp.parent.mkdir(parents=True, exist_ok=True)
                mp.write_text("# repo map\n", encoding="utf-8")

            def detach_repo_map(self, handle: WorktreeHandle) -> bool:
                mp = handle.worktree_dir / ".teamup" / "repo-map.md"
                if mp.exists():
                    mp.unlink()
                return True

            def check_scoped_changes(self, handle: WorktreeHandle, paths: list[str]) -> ScopedDiffResult:
                del handle
                return ScopedDiffResult(ok=True, changed_paths=list(paths))

            def run_verification(
                self,
                handle: WorktreeHandle,
                commands: list[object],
                extra_pythonpath: list[str],
                *,
                cancel_check: object = None,
                on_proc_meta: object = None,
                total_timeout: float | None = None,
                isolated: bool = False,
                expected_snapshot_files: dict[str, str] | None = None,
                expected_git_base: str | None = None,
            ) -> object:
                del isolated
                return run_isolated_docker_verification(
                    handle.worktree_dir,
                    commands,
                    extra_pythonpath,
                    cancel_check=cancel_check,  # type: ignore[arg-type]
                    on_proc_meta=on_proc_meta,  # type: ignore[arg-type]
                    total_timeout=total_timeout,
                    expected_snapshot_files=expected_snapshot_files,
                    expected_git_base=expected_git_base,
                )

            def commit_scoped_changes(
                self,
                handle: WorktreeHandle,
                paths: list[str],
                message: str,
            ) -> ScopedDiffResult:
                del handle, message
                return ScopedDiffResult(
                    ok=True,
                    commit_sha="c" * 40,
                    changed_paths=list(paths),
                    diff_stats={"files": len(paths), "added": 1, "deleted": 0},
                )

        rt = _IsolatedFakeRuntime()
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=rt,
            data_root=self.root / "r12-p1-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=rt,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r12-p1-data",
            verify_total_timeout_sec=0.065,
        )
        ws = self.root / "proj_r12_p1"
        ws.mkdir(parents=True, exist_ok=True)
        self.store.create_project(name="ProjR12P1", workspace_path=str(ws), project_id="proj-r12-p1")
        self.store.create_run(
            project_id="proj-r12-p1",
            title="SlotBusyRefundRun",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": "card-1",
                    "title": "Slot Busy Card",
                    "paths": ["app.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        claimed = mgr.claim_next("geminiweb")
        self.assertTrue(claimed["claimed"])
        did = str(claimed["card"]["dispatchId"])
        lease = mgr._leases[did]
        wt = Path(str(claimed["card"]["worktreePath"]))
        mgr.edit_workspace_file(did, role="geminiweb", path="app.py", mode="write", content="x = 1\n")

        # Occupy all 4 slots of _DOCKER_VERIFY_SEMAPHORE.
        full_sem = threading.BoundedSemaphore(4)
        for _ in range(4):
            self.assertTrue(full_sem.acquire(blocking=False))
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        held_slots = 4
        try:
            with (
                mock.patch("teamupd.docker_verify._DOCKER_VERIFY_SEMAPHORE", full_sem),
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe) as inner_probe,
                mock.patch("teamupd.docker_verify.run_headless_process") as runner_mock,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                # 3 consecutive submits under full 4-slot contention must refund attempts/telemetry and keep lease alive.
                for idx in range(3):
                    with self.assertRaises(StoreError) as cm:
                        mgr.submit(
                            did,
                            role="geminiweb",
                            summary=f"try {idx + 1}",
                            passed=True,
                            model="gemini-2.5-pro",
                            usage={"input_tokens": 10, "output_tokens": 20},
                        )
                    self.assertEqual(cm.exception.code, "isolated_verify_unavailable")
                    self.assertEqual(cm.exception.status, 503)
                    self.assertIn("槽位正忙", str(cm.exception))
                    self.assertEqual(lease.submit_attempts, 0)
                    self.assertEqual(lease.actual_model, "")
                    self.assertIsNone(lease.reported_usage)
                    self.assertIs(mgr._leases.get(did), lease)
                    self.assertEqual(lease.phase, "editing")
                    with self.store._read() as conn:
                        row = conn.execute("SELECT status FROM dispatches WHERE dispatch_id = ?", (did,)).fetchone()
                    self.assertEqual(str(row["status"]), "running")
                    self.assertTrue((wt / ".teamup" / "repo-map.md").is_file())
                self.assertEqual(inner_probe.call_count, 0)
                self.assertEqual(runner_mock.call_count, 0)

                # run_workspace_verify under full slots also returns 503 isolated_verify_unavailable and restores prev phase ("editing" & "ready").
                with self.assertRaises(StoreError) as cm_mv:
                    mgr.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(cm_mv.exception.code, "isolated_verify_unavailable")
                self.assertEqual(cm_mv.exception.status, 503)
                self.assertEqual(lease.phase, "editing")

                lease.phase = "ready"
                with self.assertRaises(StoreError) as cm_mv_ready:
                    mgr.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(cm_mv_ready.exception.code, "isolated_verify_unavailable")
                self.assertEqual(cm_mv_ready.exception.status, 503)
                self.assertEqual(lease.phase, "ready")

                # Release 1 slot -> same card & lease submits cleanly.
                full_sem.release()
                held_slots -= 1
                runner_mock.return_value = HeadlessProcessResult("exited", 0, b"ok", b"")
                # The 65ms budget above tests queue contention only. Allow for
                # actual SQLite metadata writes once a slot is available.
                mgr.verify_total_timeout_sec = 10.0
                sub_ok = mgr.submit(did, role="geminiweb", summary="slot freed", passed=True)
                self.assertTrue(sub_ok["ok"])
                self.assertTrue(sub_ok["accepted"])
                self.assertTrue(sub_ok["settled"])
                self.assertEqual(sub_ok["commitSha"], "c" * 40)
                self.assertGreaterEqual(runner_mock.call_count, 1)
        finally:
            for _ in range(held_slots):
                full_sem.release()

        # Actual command execution timeout MUST still consume submit_attempts and settle failed/verify_hook_timeout.
        self.store.create_run(
            project_id="proj-r12-p1",
            title="RealTimeoutRun",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": "card-timeout",
                    "title": "Real Timeout Card",
                    "paths": ["slow.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        claimed_to = mgr.claim_next("geminiweb")
        self.assertTrue(claimed_to["claimed"])
        did_to = str(claimed_to["card"]["dispatchId"])
        lease_to = mgr._leases[did_to]
        mgr.edit_workspace_file(did_to, role="geminiweb", path="slow.py", mode="write", content="y = 2\n")
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("timeout", None, b"", b"timed out"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            max_att = int(lease_to.max_submit_attempts)
            last_res: dict[str, object] = {}
            for _ in range(max_att):
                last_res = mgr.submit(did_to, role="geminiweb", summary="cmd timeout", passed=True)
        self.assertFalse(last_res.get("accepted"))
        self.assertTrue(last_res.get("settled"))
        self.assertEqual(last_res.get("reasonCode"), "verify_hook_timeout")
        with self.store._read() as conn:
            row_to = conn.execute(
                "SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did_to,)
            ).fetchone()
        self.assertEqual(str(row_to["status"]), "failed")
        self.assertEqual(str(row_to["reason_code"]), "verify_hook_timeout")

    def test_r12_p2_1_probe_shared_deadline_and_post_launching_recheck(self) -> None:
        # Subtest A: probe shares monotonic deadline with no 1.0s floor.
        seen_timeouts: list[float] = []

        def _slow_info_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_timeouts.append(float(kwargs.get("timeout", -1.0)))  # type: ignore[arg-type]
            time.sleep(0.08)
            return subprocess.CompletedProcess(argv, 0, stdout="linux\n", stderr="")

        sem_a = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe", return_value="docker"),
            mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_slow_info_run) as sub_mock,
        ):
            res_a = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                total_timeout=0.05,
                semaphore=sem_a,
            )
        self.assertFalse(res_a.ok)
        self.assertEqual(res_a.reason_code, "verify_hook_timeout")
        # docker info consumed budget, so docker image inspect MUST NOT be spawned.
        self.assertEqual(sub_mock.call_count, 1)
        self.assertLess(seen_timeouts[0], 0.06)
        self.assertTrue(sem_a.acquire(blocking=False))
        sem_a.release()

        # TimeoutExpired in second probe with total_timeout exhausted -> verify_hook_timeout.
        def _inspect_timeout_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            if "info" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="linux\n", stderr="")
            time.sleep(0.12)
            raise subprocess.TimeoutExpired(argv, timeout=0.05)

        sem_a2 = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe", return_value="docker"),
            mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_inspect_timeout_run),
        ):
            res_a2 = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                total_timeout=0.05,
                semaphore=sem_a2,
            )
        self.assertFalse(res_a2.ok)
        self.assertEqual(res_a2.reason_code, "verify_hook_timeout")
        self.assertTrue(sem_a2.acquire(blocking=False))
        sem_a2.release()

        # TimeoutExpired in probe when plenty of total budget remains -> isolated_verify_unavailable.
        def _daemon_hang_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            raise subprocess.TimeoutExpired(argv, timeout=5.0)

        sem_a3 = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe", return_value="docker"),
            mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_daemon_hang_run),
        ):
            res_a3 = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                total_timeout=30.0,
                semaphore=sem_a3,
            )
        self.assertFalse(res_a3.ok)
        self.assertEqual(res_a3.reason_code, "isolated_verify_unavailable")
        self.assertTrue(sem_a3.acquire(blocking=False))
        sem_a3.release()

        # Subtest B: launching callback latency exceeds total_timeout -> runner NOT called, drained meta emitted.
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        meta_events: list[dict[str, object]] = []

        def _slow_launching_meta(meta: dict[str, object]) -> None:
            meta_events.append(dict(meta))
            if meta.get("state") == "launching":
                time.sleep(0.15)

        sem_b = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner_b,
        ):
            res_b = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                on_proc_meta=_slow_launching_meta,
                total_timeout=0.10,
                semaphore=sem_b,
            )
        self.assertFalse(res_b.ok)
        self.assertEqual(res_b.reason_code, "verify_hook_timeout")
        self.assertEqual(runner_b.call_count, 0)
        self.assertEqual([e.get("state") for e in meta_events], ["launching", "drained"])
        self.assertEqual(meta_events[0].get("runToken"), meta_events[1].get("runToken"))
        self.assertEqual(meta_events[0].get("containerName"), meta_events[1].get("containerName"))
        self.assertTrue(sem_b.acquire(blocking=False))
        sem_b.release()

        # Subtest B2: if post-launching "drained" persistence fails, escalate to cleanup_pending / orphan_process_drain_unverified.
        b2_states: list[str] = []

        def _failing_drained_meta(meta: dict[str, object]) -> None:
            st = str(meta.get("state") or "")
            b2_states.append(st)
            if st == "launching":
                time.sleep(0.15)
            elif st == "drained":
                raise RuntimeError("sqlite locked")

        sem_b2 = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner_b2,
        ):
            res_b2 = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                on_proc_meta=_failing_drained_meta,
                total_timeout=0.10,
                semaphore=sem_b2,
            )
        self.assertFalse(res_b2.ok)
        self.assertEqual(res_b2.reason_code, "orphan_process_drain_unverified")
        self.assertIsInstance(res_b2.pending_proc_meta, dict)
        self.assertEqual(res_b2.pending_proc_meta.get("state"), "cleanup_pending")
        self.assertTrue(res_b2.pending_proc_meta.get("drainHeld"))
        self.assertEqual(runner_b2.call_count, 0)
        self.assertIn("cleanup_pending", b2_states)
        self.assertTrue(sem_b2.acquire(blocking=False))
        sem_b2.release()

        # Subtest C: launching consumes partial budget -> runner receives reduced post-launching timeout.
        recorded_runner_timeouts: list[float] = []

        def _partial_launching_meta(meta: dict[str, object]) -> None:
            if meta.get("state") == "launching":
                time.sleep(0.08)

        def _capture_runner(argv: list[str], cwd: Path, **kwargs: object) -> HeadlessProcessResult:
            del argv, cwd
            recorded_runner_timeouts.append(float(kwargs.get("timeout", -1.0)))  # type: ignore[arg-type]
            return HeadlessProcessResult("exited", 0, b"ok", b"")

        sem_c = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_capture_runner),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            res_c = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                on_proc_meta=_partial_launching_meta,
                total_timeout=0.25,
                semaphore=sem_c,
            )
        self.assertTrue(res_c.ok)
        self.assertEqual(len(recorded_runner_timeouts), 1)
        self.assertLessEqual(recorded_runner_timeouts[0], 0.18)
        self.assertTrue(sem_c.acquire(blocking=False))
        sem_c.release()

    def test_r12_p2_2_rebuilt_manager_respects_sql_drain_held_max_total(self) -> None:
        self._create_project_with_cards(0, card_count=2, roles=("geminiweb",))
        self._create_project_with_cards(1, card_count=2, roles=("geminiweb",))
        custom_limits = {"geminiweb": {"maxTotal": 1, "perProject": 2, "maxProjects": 2}}

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.root / "r12-p2-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr1 = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r12-p2-data1",
            role_limits=custom_limits,
        )

        # Claim 1 card on proj-00, register live pid runtime, then cancel to leave SQL drain-held.
        claimed = mgr1.claim_next("geminiweb")
        self.assertTrue(claimed["claimed"])
        did = str(claimed["card"]["dispatchId"])
        task_ref = str(claimed["card"]["taskRef"])
        card_id = str(claimed["card"]["cardId"])
        self.store.mark_dispatch_runtime(
            did,
            pid=999999,
            proc_meta={"state": "running", "pid": 999999, "runToken": "tok-r12-p2-2"},
        )
        self.store.retry_card(task_ref, card_id=card_id)

        # Rebuild a fresh manager with empty in-memory leases & pending claims.
        mgr2 = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r12-p2-data2",
            role_limits=custom_limits,
        )
        self.assertEqual(len(mgr2._leases), 0)
        self.assertEqual(len(mgr2._pending_claim_verifications), 0)

        peek_held = mgr2.wait_for_card("geminiweb", timeout_sec=0, auto_claim=False)
        self.assertEqual(peek_held, {"ok": True, "claimed": False, "timeout": True, "role": "geminiweb"})
        claim_held = mgr2.claim_next("geminiweb")
        self.assertFalse(claim_held["claimed"])

        # Clear drain-held in SQL -> peek and claim immediately unlock.
        self.store.mark_dispatch_runtime(
            did,
            proc_meta={"state": "drained", "pid": 999999, "runToken": "tok-r12-p2-2"},
            clear_pid=True,
        )
        peek_freed = mgr2.wait_for_card("geminiweb", timeout_sec=0, auto_claim=False)
        self.assertTrue(peek_freed.get("available"))
        claim_freed = mgr2.claim_next("geminiweb")
        self.assertTrue(claim_freed["claimed"])

        # Non-double-counting check: finish claim_freed so only 1 active lease (in BOTH SQL and memory) exists vs maxTotal=2.
        self.store.finish_dispatch(str(claim_freed["card"]["dispatchId"]), passed=True, commit_sha="b" * 40)
        mgr_dedup = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r12-p2-data3",
            role_limits={"geminiweb": {"maxTotal": 2, "perProject": 2, "maxProjects": 2}},
        )
        c1 = mgr_dedup.claim_next("geminiweb")
        self.assertTrue(c1["claimed"])
        peek_dedup = mgr_dedup.wait_for_card("geminiweb", timeout_sec=0, auto_claim=False)
        self.assertTrue(peek_dedup.get("available"))

    def _make_isolated_verify_manager(
        self,
        tag: str,
        *,
        verify_total_timeout_sec: float = 540.0,
        recorded_timeouts: list[float | None] | None = None,
    ) -> tuple[McpLeaseManager, str]:
        class _IsolatedFakeRuntime(_FakeRuntime):
            def ensure_repo_map_file(self, handle: WorktreeHandle, paths: list[str]) -> None:
                del paths
                mp = handle.worktree_dir / ".teamup" / "repo-map.md"
                mp.parent.mkdir(parents=True, exist_ok=True)
                mp.write_text("# repo map\n", encoding="utf-8")

            def detach_repo_map(self, handle: WorktreeHandle) -> bool:
                mp = handle.worktree_dir / ".teamup" / "repo-map.md"
                if mp.exists():
                    mp.unlink()
                return True

            def check_scoped_changes(self, handle: WorktreeHandle, paths: list[str]) -> ScopedDiffResult:
                del handle
                return ScopedDiffResult(ok=True, changed_paths=list(paths))

            def run_verification(
                self,
                handle: WorktreeHandle,
                commands: list[object],
                extra_pythonpath: list[str],
                *,
                cancel_check: object = None,
                on_proc_meta: object = None,
                total_timeout: float | None = None,
                isolated: bool = False,
                expected_snapshot_files: dict[str, str] | None = None,
                expected_git_base: str | None = None,
            ) -> object:
                del isolated
                if recorded_timeouts is not None:
                    recorded_timeouts.append(total_timeout)
                return run_isolated_docker_verification(
                    handle.worktree_dir,
                    commands,
                    extra_pythonpath,
                    cancel_check=cancel_check,  # type: ignore[arg-type]
                    on_proc_meta=on_proc_meta,  # type: ignore[arg-type]
                    total_timeout=total_timeout,
                    expected_snapshot_files=expected_snapshot_files,
                    expected_git_base=expected_git_base,
                )

            def commit_scoped_changes(
                self,
                handle: WorktreeHandle,
                paths: list[str],
                message: str,
            ) -> ScopedDiffResult:
                del handle, message
                return ScopedDiffResult(
                    ok=True,
                    commit_sha="c" * 40,
                    changed_paths=list(paths),
                    diff_stats={"files": len(paths), "added": 1, "deleted": 0},
                )

        rt = _IsolatedFakeRuntime()
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=rt,
            data_root=self.root / f"sched-{tag}",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=rt,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / f"data-{tag}",
            verify_total_timeout_sec=verify_total_timeout_sec,
        )
        proj_id = f"proj-{tag}"
        ws = self.root / f"ws_{tag}"
        ws.mkdir(parents=True, exist_ok=True)
        self.store.create_project(name=f"Proj-{tag}", workspace_path=str(ws), project_id=proj_id)
        return mgr, proj_id

    def _claim_verify_card(self, mgr: McpLeaseManager, proj_id: str, card_id: str = "card-1") -> str:
        rel_path = f"{card_id}.py"
        self.store.create_run(
            project_id=proj_id,
            title=f"Run-{card_id}",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": card_id,
                    "title": f"Card {card_id}",
                    "paths": [rel_path],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        claimed = mgr.claim_next("geminiweb")
        self.assertTrue(claimed["claimed"])
        did = str(claimed["card"]["dispatchId"])
        mgr.edit_workspace_file(did, role="geminiweb", path=rel_path, mode="write", content="x = 1\n")
        return did

    def test_r12_p1_1_simulated_1800s_lease_540s_budget_three_full_slot_503s(self) -> None:
        recorded_timeouts: list[float | None] = []
        mgr, proj_id = self._make_isolated_verify_manager(
            "p1-1-sim",
            verify_total_timeout_sec=540.0,
            recorded_timeouts=recorded_timeouts,
        )
        base_t = 1_700_000_000.0
        clock = [base_t]
        slot_busy = [True]
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        def _fake_acquire_slot(
            sem: threading.BoundedSemaphore,
            deadline: float | None,
            cancel_check: object,
        ) -> str | None:
            del cancel_check
            if slot_busy[0]:
                wait_sec = 540.0 if deadline is None else max(0.0, min(540.0, round(deadline - time.monotonic(), 2)))
                clock[0] += wait_sec
                return "isolated_verify_unavailable"
            self.assertTrue(sem.acquire(blocking=False))
            return None

        with (
            mock.patch("teamupd.mcp_bridge.time.time", side_effect=lambda: clock[0]),
            mock.patch("teamupd.docker_verify._acquire_docker_verify_slot", side_effect=_fake_acquire_slot),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe) as inner_probe,
            mock.patch("teamupd.docker_verify.run_headless_process") as runner_mock,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            did = self._claim_verify_card(mgr, proj_id, "card-sim")
            lease = mgr._leases[did]
            self.assertAlmostEqual(lease.lease_expires_at - lease.created_at, 1800.0, places=2)

            # t = 240: heartbeat
            clock[0] = base_t + 240.0
            hb = mgr.heartbeat(did, role="geminiweb", message="working")
            self.assertTrue(hb["ok"])

            # 3 full-slot 503s at t=240, t=780, t=1320 -> ends at t=1860 with remaining > 0
            for idx, expected_start in enumerate((240.0, 780.0, 1320.0)):
                self.assertAlmostEqual(clock[0] - base_t, expected_start, delta=5.0)
                with self.assertRaises(StoreError) as cm:
                    mgr.submit(did, role="geminiweb", summary=f"attempt {idx + 1}", passed=True)
                self.assertEqual(cm.exception.code, "isolated_verify_unavailable")
                self.assertEqual(cm.exception.status, 503)
                self.assertEqual(lease.submit_attempts, 0)
                self.assertIs(mgr._leases.get(did), lease)

            self.assertAlmostEqual(clock[0] - base_t, 1860.0, delta=5.0)
            self.assertGreater(lease.lease_expires_at - clock[0], 0.0)
            self.assertEqual(inner_probe.call_count, 0)
            self.assertEqual(runner_mock.call_count, 0)
            self.assertEqual(recorded_timeouts[:3], [540.0, 540.0, 540.0])

            # Release slot at t=1860 -> immediate retry succeeds cleanly.
            slot_busy[0] = False
            runner_mock.return_value = HeadlessProcessResult("exited", 0, b"ok", b"")
            res = mgr.submit(did, role="geminiweb", summary="retry after slot release", passed=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["accepted"])
            self.assertTrue(res["settled"])
            self.assertEqual(res["commitSha"], "c" * 40)
            self.assertGreaterEqual(runner_mock.call_count, 1)

    def test_r12_p1_1_compressed_real_clock_reservation_survives_full_slot_503(self) -> None:
        mgr, proj_id = self._make_isolated_verify_manager(
            "p1-1-real",
            verify_total_timeout_sec=4.0,
        )
        did = self._claim_verify_card(mgr, proj_id, "card-real")
        lease = mgr._leases[did]
        # Compress remaining lease to ~1.4s (< 4.0s verify budget).
        lease.lease_expires_at = time.time() + 1.4

        full_sem = threading.BoundedSemaphore(4)
        for _ in range(4):
            self.assertTrue(full_sem.acquire(blocking=False))
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        held = 4
        try:
            with (
                mock.patch("teamupd.docker_verify._DOCKER_VERIFY_SEMAPHORE", full_sem),
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe) as inner_probe,
                mock.patch("teamupd.docker_verify.run_headless_process") as runner_mock,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                with self.assertRaises(StoreError) as cm:
                    mgr.submit(did, role="geminiweb", summary="slot busy real clock", passed=True)
                self.assertEqual(cm.exception.code, "isolated_verify_unavailable")
                self.assertEqual(cm.exception.status, 503)
                self.assertEqual(inner_probe.call_count, 0)
                self.assertEqual(runner_mock.call_count, 0)
                self.assertIs(mgr._leases.get(did), lease)
                self.assertGreater(lease.lease_expires_at - time.time(), 0.0)
                self.assertEqual(lease.submit_attempts, 0)

                # Release 1 slot -> immediate retry succeeds.
                full_sem.release()
                held -= 1
                runner_mock.return_value = HeadlessProcessResult("exited", 0, b"ok", b"")
                res = mgr.submit(did, role="geminiweb", summary="slot freed real clock", passed=True)
                self.assertTrue(res["ok"])
                self.assertTrue(res["accepted"])
                self.assertTrue(res["settled"])
        finally:
            for _ in range(held):
                full_sem.release()

    def test_r12_p1_1_cap_near_shortening_unrenewable_409_and_no_revive_expired_or_cancelled(self) -> None:
        recorded_timeouts: list[float | None] = []
        mgr, proj_id = self._make_isolated_verify_manager(
            "p1-1-cap",
            verify_total_timeout_sec=540.0,
            recorded_timeouts=recorded_timeouts,
        )
        base_t = 1_700_000_000.0
        clock = [base_t]
        advance_on_slot = [0.0]

        def _fake_acquire_slot(
            sem: threading.BoundedSemaphore,
            deadline: float | None,
            cancel_check: object,
        ) -> str | None:
            del sem, deadline, cancel_check
            clock[0] += advance_on_slot[0]
            return "isolated_verify_unavailable"

        with (
            mock.patch("teamupd.mcp_bridge.time.time", side_effect=lambda: clock[0]),
            mock.patch("teamupd.docker_verify._acquire_docker_verify_slot", side_effect=_fake_acquire_slot),
        ):
            # Case 1: near created_at + 5400 cap shortens wait without exceeding cap; unrenewable exhaustion -> 409.
            did_cap = self._claim_verify_card(mgr, proj_id, "card-cap")
            lease_cap = mgr._leases[did_cap]
            cap = lease_cap.created_at + _LEASE_EXTEND_CAP_SEC
            clock[0] = cap - 10.0
            lease_cap.lease_expires_at = cap - 5.0
            advance_on_slot[0] = 7.5  # still 2.5s before cap -> retryable 503
            with self.assertRaises(StoreError) as cm_short:
                mgr.submit(did_cap, role="geminiweb", summary="near cap", passed=True)
            self.assertEqual(cm_short.exception.code, "isolated_verify_unavailable")
            self.assertEqual(cm_short.exception.status, 503)
            self.assertLessEqual(lease_cap.lease_expires_at, cap)
            self.assertAlmostEqual(lease_cap.lease_expires_at, cap, places=2)
            self.assertAlmostEqual(float(recorded_timeouts[-1] or 0.0), 7.5, places=2)

            # Now advance past cap during full-slot wait -> unrenewable 409 mcp_lease_expired instead of 503.
            advance_on_slot[0] = 5.0
            with self.assertRaises(StoreError) as cm_unrenew:
                mgr.submit(did_cap, role="geminiweb", summary="unrenewable cap", passed=True)
            self.assertEqual(cm_unrenew.exception.code, "mcp_lease_expired")
            self.assertEqual(cm_unrenew.exception.status, 409)
            self.assertNotIn(did_cap, mgr._leases)
            with self.store._read() as conn:
                row_cap = conn.execute(
                    "SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did_cap,)
                ).fetchone()
            self.assertEqual(str(row_cap["status"]), "failed")
            self.assertEqual(str(row_cap["reason_code"]), "headless_timed_out")
            self.store.cancel_run(lease_cap.task_ref)

            # Case 2: already expired lease is neither extended nor revived.
            clock[0] = base_t
            did_exp = self._claim_verify_card(mgr, proj_id, "card-exp")
            lease_exp = mgr._leases[did_exp]
            expired_at = base_t - 5.0
            lease_exp.lease_expires_at = expired_at
            with self.assertRaises(StoreError) as cm_exp:
                mgr._prepare_verify_lease_budget(lease_exp)
            self.assertEqual(cm_exp.exception.code, "mcp_lease_expired")
            self.assertEqual(cm_exp.exception.status, 409)
            self.assertEqual(lease_exp.lease_expires_at, expired_at)
            self.assertNotIn(did_exp, mgr._leases)
            self.store.cancel_run(lease_exp.task_ref)

            # Case 3: cancelled lease is neither extended nor revived (submit & run_workspace_verify).
            did_can = self._claim_verify_card(mgr, proj_id, "card-can")
            lease_can = mgr._leases[did_can]
            lease_can.lease_expires_at = base_t + 100.0
            orig_can_exp = lease_can.lease_expires_at
            self.store.cancel_run(lease_can.task_ref)
            with self.assertRaises(StoreError) as cm_can_v:
                mgr.run_workspace_verify(did_can, role="geminiweb")
            self.assertEqual(cm_can_v.exception.code, "dispatch_cancelled")
            self.assertEqual(cm_can_v.exception.status, 409)
            self.assertEqual(lease_can.lease_expires_at, orig_can_exp)

            did_can2 = self._claim_verify_card(mgr, proj_id, "card-can2")
            lease_can2 = mgr._leases[did_can2]
            lease_can2.lease_expires_at = base_t + 100.0
            orig_can2_exp = lease_can2.lease_expires_at
            self.store.cancel_run(lease_can2.task_ref)
            res_can2 = mgr.submit(did_can2, role="geminiweb", summary="cancelled", passed=True)
            self.assertTrue(res_can2.get("cancelled"))
            self.assertEqual(lease_can2.lease_expires_at, orig_can2_exp)

            # Case 3b: direct _prepare_verify_lease_budget guards drainHeld=True, cancelled=True, and unknown DB state (None)
            # without extending lease or deleting frozen worktree even when expired.
            did_guard = self._claim_verify_card(mgr, proj_id, "card-guard")
            lease_guard = mgr._leases[did_guard]
            guard_wt = Path(str(lease_guard.handle.worktree_dir))
            guard_wt.mkdir(parents=True, exist_ok=True)
            expired_guard_at = base_t - 5.0
            lease_guard.lease_expires_at = expired_guard_at
            with mock.patch.object(mgr, "_query_dispatch_drain_held", return_value=True):
                with self.assertRaises(StoreError) as cm_dh:
                    mgr._prepare_verify_lease_budget(lease_guard)
            self.assertEqual(cm_dh.exception.code, "orphan_process_drain_unverified")
            self.assertEqual(cm_dh.exception.status, 409)
            self.assertEqual(lease_guard.lease_expires_at, expired_guard_at)
            self.assertTrue(guard_wt.exists())

            did_guard2 = self._claim_verify_card(mgr, proj_id, "card-guard2")
            lease_guard2 = mgr._leases[did_guard2]
            lease_guard2.lease_expires_at = base_t + 100.0
            orig_g2_exp = lease_guard2.lease_expires_at
            with mock.patch.object(mgr, "_query_dispatch_drain_held", return_value=None):
                with self.assertRaises(StoreError) as cm_unk_dh:
                    mgr._prepare_verify_lease_budget(lease_guard2)
            self.assertEqual(cm_unk_dh.exception.code, "mcp_state_unavailable")
            self.assertEqual(cm_unk_dh.exception.status, 503)
            self.assertEqual(lease_guard2.lease_expires_at, orig_g2_exp)

            with mock.patch.object(mgr, "_query_dispatch_cancelled", return_value=None):
                with self.assertRaises(StoreError) as cm_unk_c:
                    mgr._prepare_verify_lease_budget(lease_guard2)
            self.assertEqual(cm_unk_c.exception.code, "mcp_state_unavailable")
            self.assertEqual(cm_unk_c.exception.status, 503)
            self.assertEqual(lease_guard2.lease_expires_at, orig_g2_exp)

            with mock.patch.object(mgr, "_query_dispatch_cancelled", return_value=True):
                with self.assertRaises(StoreError) as cm_direct_c:
                    mgr._prepare_verify_lease_budget(lease_guard2)
            self.assertEqual(cm_direct_c.exception.code, "dispatch_cancelled")
            self.assertEqual(cm_direct_c.exception.status, 409)
            self.assertEqual(lease_guard2.lease_expires_at, orig_g2_exp)

            # Case 3c: verify_total_timeout_sec == 0.0 near cap does not falsely expire active lease.
            mgr.verify_total_timeout_sec = 0.0
            try:
                cap_g2 = lease_guard2.created_at + _LEASE_EXTEND_CAP_SEC
                clock[0] = cap_g2 - 0.5
                lease_guard2.lease_expires_at = cap_g2 - 0.1
                eff_zero = mgr._prepare_verify_lease_budget(lease_guard2)
                self.assertEqual(eff_zero, 0.0)
                self.assertAlmostEqual(lease_guard2.lease_expires_at, cap_g2, places=2)
                self.assertIs(mgr._leases.get(did_guard2), lease_guard2)
            finally:
                mgr.verify_total_timeout_sec = 540.0
            self.store.cancel_run(lease_guard2.task_ref)

            # Case 3d: submit() raising 409 mcp_lease_expired clears submitting flag and releases submit_lock.
            did_sub_exp = self._claim_verify_card(mgr, proj_id, "card-sub-exp")
            lease_sub_exp = mgr._leases[did_sub_exp]
            lease_sub_exp.lease_expires_at = base_t + 100.0
            clock[0] = base_t
            with mock.patch.object(
                mgr,
                "_require_isolated_verify_ready",
                side_effect=lambda *_args, **_kwargs: setattr(lease_sub_exp, "lease_expires_at", base_t - 1.0),
            ):
                with self.assertRaises(StoreError) as cm_se:
                    mgr.submit(did_sub_exp, role="geminiweb", summary="expired during preflight", passed=True)
            self.assertEqual(cm_se.exception.code, "mcp_lease_expired")
            self.assertFalse(lease_sub_exp.submitting)
            self.assertTrue(lease_sub_exp.submit_lock.acquire(blocking=False))
            lease_sub_exp.submit_lock.release()
            self.store.cancel_run(lease_sub_exp.task_ref)

            # Case 4: run_workspace_verify shares lease reservation, cap shortening, and unrenewable 409.
            did_wv = self._claim_verify_card(mgr, proj_id, "card-wv")
            lease_wv = mgr._leases[did_wv]
            cap_wv = lease_wv.created_at + _LEASE_EXTEND_CAP_SEC
            clock[0] = base_t + 1500.0
            advance_on_slot[0] = 540.0
            with self.assertRaises(StoreError) as cm_wv_503:
                mgr.run_workspace_verify(did_wv, role="geminiweb")
            self.assertEqual(cm_wv_503.exception.code, "isolated_verify_unavailable")
            self.assertEqual(cm_wv_503.exception.status, 503)
            self.assertGreater(lease_wv.lease_expires_at - clock[0], 0.0)
            self.assertIs(mgr._leases.get(did_wv), lease_wv)

            clock[0] = cap_wv - 10.0
            lease_wv.lease_expires_at = cap_wv - 5.0
            advance_on_slot[0] = 12.0
            with self.assertRaises(StoreError) as cm_wv_409:
                mgr.run_workspace_verify(did_wv, role="geminiweb")
            self.assertEqual(cm_wv_409.exception.code, "mcp_lease_expired")
            self.assertEqual(cm_wv_409.exception.status, 409)
            self.assertLessEqual(lease_wv.lease_expires_at, cap_wv)
            self.assertAlmostEqual(float(recorded_timeouts[-1] or 0.0), 7.5, places=2)
            self.assertNotIn(did_wv, mgr._leases)

    def test_r12_p2_1_slow_resolve_docker_exe_exhausts_budget_skips_subprocess_and_releases_slot(self) -> None:
        resolve_calls = 0

        def _slow_resolve() -> str:
            nonlocal resolve_calls
            resolve_calls += 1
            time.sleep(0.10)
            return "docker"

        sem = threading.BoundedSemaphore(1)
        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe", side_effect=_slow_resolve),
            mock.patch("teamupd.docker_verify.subprocess.run") as sub_mock,
        ):
            res = run_isolated_docker_verification(
                self.root,
                [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                [],
                total_timeout=0.05,
                semaphore=sem,
            )
        self.assertEqual(resolve_calls, 1)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "verify_hook_timeout")
        self.assertEqual(sub_mock.call_count, 0)
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()

        # Slow resolve_docker_exe returning None preserves dockerExe=str("") and docker_cli_not_found.
        missing_calls = 0

        def _slow_missing() -> str | None:
            nonlocal missing_calls
            missing_calls += 1
            time.sleep(0.08)
            return None

        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe", side_effect=_slow_missing),
            mock.patch("teamupd.docker_verify.subprocess.run") as sub_missing,
        ):
            probe_miss = probe_docker_verify_runtime("python:3.12-slim", timeout=0.03)
        self.assertEqual(missing_calls, 1)
        self.assertFalse(probe_miss["ok"])
        self.assertEqual(probe_miss["dockerExe"], "")
        self.assertEqual(probe_miss["reason"], "docker_cli_not_found")
        self.assertFalse(probe_miss.get("timedOut", False))
        self.assertEqual(sub_missing.call_count, 0)

        # Direct probe_docker_verify_runtime boundary checks: expired deadline, inf timeout, NaN deadline, min(timeout, deadline).
        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe") as res_mock,
            mock.patch("teamupd.docker_verify.subprocess.run") as sub_mock2,
        ):
            probe = probe_docker_verify_runtime("python:3.12-slim", timeout=5.0, deadline=time.monotonic() - 0.01)
            probe_inf = probe_docker_verify_runtime("python:3.12-slim", timeout=float("inf"))
            probe_nan_dl = probe_docker_verify_runtime("python:3.12-slim", timeout=5.0, deadline=float("nan"))
            probe_zero = probe_docker_verify_runtime("python:3.12-slim", timeout=0.0)
        self.assertFalse(probe["ok"])
        self.assertTrue(probe.get("timedOut"))
        self.assertTrue(probe_inf.get("timedOut"))
        self.assertTrue(probe_nan_dl.get("timedOut"))
        self.assertTrue(probe_zero.get("timedOut"))
        self.assertEqual(res_mock.call_count, 0)
        self.assertEqual(sub_mock2.call_count, 0)

        seen_timeouts: list[float] = []

        def _fake_sub(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            del args
            seen_timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="linux\n", stderr="")

        with (
            mock.patch("teamupd.docker_verify.resolve_docker_exe", return_value="docker"),
            mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_fake_sub),
        ):
            self.assertTrue(
                probe_docker_verify_runtime("python:3.12-slim", timeout=5.0, deadline=time.monotonic() + 0.5)["ok"]
            )
            self.assertTrue(
                probe_docker_verify_runtime("python:3.12-slim", timeout=0.5, deadline=time.monotonic() + 5.0)["ok"]
            )
        self.assertLessEqual(seen_timeouts[0], 0.55)
        self.assertLessEqual(seen_timeouts[2], 0.55)

    def test_r13_p1_1_a_slow_write_live_progress_crosses_cap_blocks_runner_and_commit(self) -> None:
        mgr, proj_id = self._make_isolated_verify_manager(
            "r13-p1-1a",
            verify_total_timeout_sec=5.0,
        )
        did = self._claim_verify_card(mgr, proj_id, "card-r13-a")
        lease = mgr._leases[did]
        now = time.time()
        cap = now + 0.50
        lease.created_at = cap - _LEASE_EXTEND_CAP_SEC
        lease.lease_expires_at = cap - 0.05

        orig_write_live = mgr._write_live_progress

        def _slow_write_live(l_obj: object, **kwargs: object) -> None:
            if kwargs.get("phase") == "verifying":
                time.sleep(0.65)
            orig_write_live(l_obj, **kwargs)  # type: ignore[arg-type]

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        with (
            mock.patch.object(mgr, "_write_live_progress", side_effect=_slow_write_live),
            mock.patch.object(mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes) as commit_spy,
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner_mock,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm:
                mgr.submit(did, role="geminiweb", summary="slow verifying status write", passed=True)
        self.assertEqual(cm.exception.code, "mcp_lease_expired")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(runner_mock.call_count, 0)
        self.assertEqual(commit_spy.call_count, 0)
        self.assertNotIn(did, mgr._leases)
        with self.store._read() as conn:
            row = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did,)).fetchone()
        self.assertEqual(str(row["status"]), "failed")
        self.assertEqual(str(row["reason_code"]), "headless_timed_out")

    def test_r13_p1_1_b_verify_fail_cleanup_crosses_cap_no_retry_in_place_and_drain_held(self) -> None:
        mgr, proj_id = self._make_isolated_verify_manager(
            "r13-p1-1b",
            verify_total_timeout_sec=5.0,
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        # Subcase 1: process exits 1, _force_remove_container sleeps 0.65s crossing cap -> 409 / failed / headless_timed_out.
        did1 = self._claim_verify_card(mgr, proj_id, "card-r13-b1")
        lease1 = mgr._leases[did1]
        now1 = time.time()
        cap1 = now1 + 0.45
        lease1.created_at = cap1 - _LEASE_EXTEND_CAP_SEC
        lease1.lease_expires_at = cap1 - 0.05

        def _slow_rm_ok(*args: object, **kwargs: object) -> bool:
            del args, kwargs
            time.sleep(0.65)
            return True

        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", side_effect=_slow_rm_ok),
        ):
            with self.assertRaises(StoreError) as cm1:
                mgr.submit(did1, role="geminiweb", summary="exit 1 crossing cap", passed=True)
        self.assertEqual(cm1.exception.code, "mcp_lease_expired")
        self.assertEqual(cm1.exception.status, 409)
        self.assertNotIn(did1, mgr._leases)
        with self.store._read() as conn:
            row1 = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did1,)).fetchone()
        self.assertEqual(str(row1["status"]), "failed")
        self.assertEqual(str(row1["reason_code"]), "headless_timed_out")
        self.store.cancel_run(lease1.task_ref)

        # Subcase 2: _force_remove_container returns False -> still settles orphan_process_drain_unverified.
        did2 = self._claim_verify_card(mgr, proj_id, "card-r13-b2")
        lease2 = mgr._leases[did2]
        now2 = time.time()
        cap2 = now2 + 0.45
        lease2.created_at = cap2 - _LEASE_EXTEND_CAP_SEC
        lease2.lease_expires_at = cap2 - 0.05

        def _slow_rm_fail(*args: object, **kwargs: object) -> bool:
            del args, kwargs
            time.sleep(0.65)
            return False

        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", side_effect=_slow_rm_fail),
        ):
            res2 = mgr.submit(did2, role="geminiweb", summary="exit 1 drain fail", passed=True)
        self.assertFalse(res2.get("accepted"))
        self.assertFalse(res2.get("retryInPlace"))
        self.assertEqual(res2.get("reasonCode"), "orphan_process_drain_unverified")
        with self.store._read() as conn:
            row2 = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did2,)).fetchone()
        self.assertEqual(str(row2["status"]), "failed")
        self.assertEqual(str(row2["reason_code"]), "orphan_process_drain_unverified")

        # Subcase 3: cleanup crosses lease_expires_at while still below cap -> must NOT revive lease or mutate timestamps.
        did3 = self._claim_verify_card(mgr, proj_id, "card-r13-b3")
        lease3 = mgr._leases[did3]
        orig_exp3 = lease3.lease_expires_at = time.time() + 1.5
        orig_hb3 = lease3.last_heartbeat_at
        # Keep cap well above now so only lease_expires_at is crossed during cleanup.
        lease3.created_at = time.time()
        with (
            mock.patch.object(mgr, "_prepare_verify_lease_budget", return_value=5.0),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch(
                "teamupd.docker_verify._force_remove_container",
                side_effect=lambda *a, **kw: (setattr(lease3, "lease_expires_at", time.time() - 0.1), setattr(lease3, "last_heartbeat_at", orig_hb3), True)[-1],
            ),
        ):
            with self.assertRaises(StoreError) as cm3:
                mgr.submit(did3, role="geminiweb", summary="exit 1 crosses lease_expires_at below cap", passed=True)
        self.assertEqual(cm3.exception.code, "mcp_lease_expired")
        self.assertEqual(cm3.exception.status, 409)
        self.assertEqual(lease3.last_heartbeat_at, orig_hb3)
        self.assertLess(lease3.lease_expires_at, time.time())
        self.assertNotIn(did3, mgr._leases)
        self.store.cancel_run(lease3.task_ref)

        # Subcase 4: when retry check sees expired lease AND drainHeld=True -> orphan_process_drain_unverified wins over 409.
        did4 = self._claim_verify_card(mgr, proj_id, "card-r13-b4")
        lease4 = mgr._leases[did4]
        now4 = time.time()
        cap4 = now4 + 0.45
        lease4.created_at = cap4 - _LEASE_EXTEND_CAP_SEC
        lease4.lease_expires_at = cap4 - 0.05
        orig_dh = mgr._query_dispatch_drain_held
        orig_vc = mgr._verify_conclusion
        in_retry_stage = [False]
        retry_dh_flipped = [False]

        def _spy_verify_conclusion(rc: str, vf: dict[str, object] | None = None) -> str:
            if rc != "orphan_process_drain_unverified":
                in_retry_stage[0] = True
            return orig_vc(rc, vf)

        def _flip_drain_on_retry(d_id: str) -> bool | None:
            if d_id == did4 and in_retry_stage[0]:
                retry_dh_flipped[0] = True
                return True
            return orig_dh(d_id)

        with (
            mock.patch.object(mgr, "_verify_conclusion", side_effect=_spy_verify_conclusion),
            mock.patch.object(mgr, "_query_dispatch_drain_held", side_effect=_flip_drain_on_retry),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", side_effect=_slow_rm_ok),
        ):
            res4 = mgr.submit(did4, role="geminiweb", summary="exit 1 flip drain on retry", passed=True)
        self.assertTrue(in_retry_stage[0])
        self.assertTrue(retry_dh_flipped[0])
        self.assertEqual(res4.get("reasonCode"), "orphan_process_drain_unverified")
        self.assertFalse(res4.get("retryInPlace"))
        with self.store._read() as conn:
            row4 = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did4,)).fetchone()
        self.assertEqual(str(row4["status"]), "failed")
        self.assertEqual(str(row4["reason_code"]), "orphan_process_drain_unverified")

        # Subcase 5: slow _write_live_progress that does NOT expire deducts elapsed time and extend=False does not extend lease_expires_at.
        did5 = self._claim_verify_card(mgr, proj_id, "card-r13-b5")
        lease5 = mgr._leases[did5]
        cap5 = time.time() + 4.0
        lease5.created_at = cap5 - _LEASE_EXTEND_CAP_SEC
        lease5.lease_expires_at = cap5 - 0.1
        seen_override: list[float | None] = []
        orig_run_v = mgr._run_verify

        def _spy_run_v(*args: object, **kwargs: object) -> object:
            seen_override.append(kwargs.get("total_timeout_override"))  # type: ignore[arg-type]
            return orig_run_v(*args, **kwargs)  # type: ignore[arg-type]

        orig_wl5 = mgr._write_live_progress
        exp_after_first: list[float] = []

        def _wl5_sleep(l_obj: object, **kwargs: object) -> None:
            if kwargs.get("phase") == "verifying":
                exp_after_first.append(lease5.lease_expires_at)
                time.sleep(0.35)
            orig_wl5(l_obj, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(mgr, "_write_live_progress", side_effect=_wl5_sleep),
            mock.patch.object(mgr, "_run_verify", side_effect=_spy_run_v),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 0, b"ok", b""),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            res5 = mgr.submit(did5, role="geminiweb", summary="deduct write_live time", passed=True)
        self.assertTrue(res5.get("accepted"))
        self.assertTrue(exp_after_first)
        self.assertLessEqual(lease5.lease_expires_at, exp_after_first[0])
        self.assertIsNotNone(seen_override[0])
        self.assertLess(float(seen_override[0] or 999.0), 3.0)

    def test_r13_p2_1_run_workspace_verify_preflight_inside_lock_and_controls(self) -> None:
        mgr, proj_id = self._make_isolated_verify_manager(
            "r13-p2-1",
            verify_total_timeout_sec=5.0,
        )

        # 1) Remaining 0.25s, is_isolated_verify_ready sleeps 0.40s returning (False, "unavailable") -> 409 / failed / headless_timed_out.
        did_exp = self._claim_verify_card(mgr, proj_id, "card-r13-p2-exp")
        lease_exp = mgr._leases[did_exp]
        lease_exp.lease_expires_at = time.time() + 0.25

        def _slow_unavail() -> tuple[bool, str]:
            time.sleep(0.40)
            return False, "unavailable"

        with mock.patch.object(mgr.runtime, "is_isolated_verify_ready", side_effect=_slow_unavail):
            with self.assertRaises(StoreError) as cm_exp:
                mgr.run_workspace_verify(did_exp, role="geminiweb")
        self.assertEqual(cm_exp.exception.code, "mcp_lease_expired")
        self.assertEqual(cm_exp.exception.status, 409)
        self.assertNotIn(did_exp, mgr._leases)
        with self.store._read() as conn:
            row_exp = conn.execute(
                "SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did_exp,)
            ).fetchone()
        self.assertEqual(str(row_exp["status"]), "failed")
        self.assertEqual(str(row_exp["reason_code"]), "headless_timed_out")
        self.store.cancel_run(lease_exp.task_ref)

        # 2) Control: remaining 20s -> still returns 503 isolated_verify_unavailable and keeps lease alive.
        did_ok = self._claim_verify_card(mgr, proj_id, "card-r13-p2-ok")
        lease_ok = mgr._leases[did_ok]
        lease_ok.lease_expires_at = time.time() + 20.0
        with mock.patch.object(mgr.runtime, "is_isolated_verify_ready", return_value=(False, "unavailable")):
            with self.assertRaises(StoreError) as cm_503:
                mgr.run_workspace_verify(did_ok, role="geminiweb")
        self.assertEqual(cm_503.exception.code, "isolated_verify_unavailable")
        self.assertEqual(cm_503.exception.status, 503)
        self.assertIs(mgr._leases.get(did_ok), lease_ok)

        # 3) Control: concurrent submit_lock held -> 409 mcp_lease_busy without invoking preflight.
        self.assertTrue(lease_ok.submit_lock.acquire(blocking=False))
        try:
            with mock.patch.object(mgr.runtime, "is_isolated_verify_ready") as probe_busy:
                with self.assertRaises(StoreError) as cm_busy:
                    mgr.run_workspace_verify(did_ok, role="geminiweb")
            self.assertEqual(cm_busy.exception.code, "mcp_lease_busy")
            self.assertEqual(cm_busy.exception.status, 409)
            self.assertEqual(probe_busy.call_count, 0)
        finally:
            lease_ok.submit_lock.release()

        # 4) Control: unreadable cancel state -> 503 mcp_state_unavailable without invoking preflight.
        with (
            mock.patch.object(mgr, "_query_dispatch_cancelled", side_effect=[False, None]),
            mock.patch.object(mgr.runtime, "is_isolated_verify_ready") as probe_unk,
        ):
            with self.assertRaises(StoreError) as cm_unk:
                mgr.run_workspace_verify(did_ok, role="geminiweb")
        self.assertEqual(cm_unk.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm_unk.exception.status, 503)
        self.assertEqual(probe_unk.call_count, 0)
        self.store.cancel_run(lease_ok.task_ref)

        # 5) Control: no verifyCommands -> skipped=True cleanly.
        self.store.create_run(
            project_id=proj_id,
            title="Run-nocmd",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": "card-nocmd",
                    "title": "No Verify Cmd",
                    "paths": ["nocmd.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [],
                }
            ],
            artifact_type="code",
        )
        claimed_nc = mgr.claim_next("geminiweb")
        self.assertTrue(claimed_nc["claimed"])
        did_nc = str(claimed_nc["card"]["dispatchId"])
        res_nc = mgr.run_workspace_verify(did_nc, role="geminiweb")
        self.assertTrue(res_nc["ok"])
        self.assertTrue(res_nc["skipped"])
        self.assertEqual(res_nc["reason"], "no_verify_commands")

    def test_r14_p1_1_retry_guard_after_recovery_lock_contention(self) -> None:
        import sqlite3

        mgr, proj_id = self._make_isolated_verify_manager(
            "r14-p1-1",
            verify_total_timeout_sec=5.0,
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        def _hold_sqlite_write_lock(ready_evt: threading.Event, hold_sec: float = 0.65) -> None:
            conn = sqlite3.connect(str(self.store.db_path), timeout=5.0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                ready_evt.set()
                time.sleep(hold_sec)
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                conn.close()

        # Subcase A1: verify exit 1, _mark_status("running") hits real SQLite BEGIN IMMEDIATE lock (650ms) crossing cap -> 409 mcp_lease_expired.
        did_a1 = self._claim_verify_card(mgr, proj_id, "card-r14-a1")
        lease_a1 = mgr._leases[did_a1]
        cap_a1 = time.time() + 0.50
        lease_a1.created_at = cap_a1 - _LEASE_EXTEND_CAP_SEC
        lease_a1.lease_expires_at = cap_a1 - 0.05
        orig_ms_a1 = mgr._mark_status
        lock_threads: list[threading.Thread] = []
        a1_blocked_secs: list[float] = []

        def _ms_with_lock_a1(l_obj: object, status: str) -> None:
            if status == "running" and l_obj is lease_a1:
                ready = threading.Event()
                t = threading.Thread(target=_hold_sqlite_write_lock, args=(ready, 0.65), daemon=True)
                lock_threads.append(t)
                t.start()
                self.assertTrue(ready.wait(timeout=2.0))
                t0 = time.monotonic()
                orig_ms_a1(l_obj, status)  # type: ignore[arg-type]
                a1_blocked_secs.append(time.monotonic() - t0)
                return
            orig_ms_a1(l_obj, status)  # type: ignore[arg-type]

        with (
            mock.patch.object(mgr, "_mark_status", side_effect=_ms_with_lock_a1),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm_a1:
                mgr.submit(did_a1, role="geminiweb", summary="r14 a1 lock crossing cap", passed=True)
        for t in lock_threads:
            t.join(timeout=3.0)
        self.assertEqual(len(a1_blocked_secs), 1)
        self.assertGreaterEqual(a1_blocked_secs[0], 0.45)
        self.assertEqual(cm_a1.exception.code, "mcp_lease_expired")
        self.assertEqual(cm_a1.exception.status, 409)
        self.assertNotIn(did_a1, mgr._leases)
        with self.store._read() as conn:
            row_a1 = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did_a1,)).fetchone()
        self.assertEqual(str(row_a1["status"]), "failed")
        self.assertEqual(str(row_a1["reason_code"]), "headless_timed_out")
        self.store.cancel_run(lease_a1.task_ref)

        # Control A1: no lock, ample cap -> still returns retryInPlace=True.
        did_a1_ctrl = self._claim_verify_card(mgr, proj_id, "card-r14-a1-ctrl")
        lease_a1_ctrl = mgr._leases[did_a1_ctrl]
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            res_a1_ctrl = mgr.submit(did_a1_ctrl, role="geminiweb", summary="r14 a1 ctrl", passed=True)
        self.assertTrue(res_a1_ctrl.get("retryInPlace"))
        self.store.cancel_run(lease_a1_ctrl.task_ref)

        # Subcase A2: _write_live_progress(phase="thinking") delays crossing cap -> 409 mcp_lease_expired.
        did_a2 = self._claim_verify_card(mgr, proj_id, "card-r14-a2")
        lease_a2 = mgr._leases[did_a2]
        cap_a2 = time.time() + 0.50
        lease_a2.created_at = cap_a2 - _LEASE_EXTEND_CAP_SEC
        lease_a2.lease_expires_at = cap_a2 - 0.05
        orig_wl_a2 = mgr._write_live_progress

        def _wl_delay_a2(l_obj: object, **kwargs: object) -> None:
            if kwargs.get("phase") == "thinking" and l_obj is lease_a2:
                time.sleep(0.65)
            orig_wl_a2(l_obj, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(mgr, "_write_live_progress", side_effect=_wl_delay_a2),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm_a2:
                mgr.submit(did_a2, role="geminiweb", summary="r14 a2 write_live crossing cap", passed=True)
        self.assertEqual(cm_a2.exception.code, "mcp_lease_expired")
        self.assertEqual(cm_a2.exception.status, 409)
        self.assertNotIn(did_a2, mgr._leases)
        with self.store._read() as conn:
            row_a2 = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did_a2,)).fetchone()
        self.assertEqual(str(row_a2["status"]), "failed")
        self.assertEqual(str(row_a2["reason_code"]), "headless_timed_out")
        self.store.cancel_run(lease_a2.task_ref)

        # Subcase B: slot busy (503), runner called 0 times, _restore_editing()'s _mark_status("running") hits real SQLite lock crossing cap -> 409.
        did_b = self._claim_verify_card(mgr, proj_id, "card-r14-b")
        lease_b = mgr._leases[did_b]
        cap_b = time.time() + 0.50
        lease_b.created_at = cap_b - _LEASE_EXTEND_CAP_SEC
        lease_b.lease_expires_at = cap_b - 0.05
        orig_ms_b = mgr._mark_status
        lock_threads_b: list[threading.Thread] = []
        b_blocked_secs: list[float] = []

        def _ms_with_lock_b(l_obj: object, status: str) -> None:
            if status == "running" and l_obj is lease_b:
                ready = threading.Event()
                t = threading.Thread(target=_hold_sqlite_write_lock, args=(ready, 0.65), daemon=True)
                lock_threads_b.append(t)
                t.start()
                self.assertTrue(ready.wait(timeout=2.0))
                t0 = time.monotonic()
                orig_ms_b(l_obj, status)  # type: ignore[arg-type]
                b_blocked_secs.append(time.monotonic() - t0)
                return
            orig_ms_b(l_obj, status)  # type: ignore[arg-type]

        busy_err = StoreError("isolated_verify_unavailable", "Docker 隔离验证槽位正忙，请稍后重试", status=503)
        with (
            mock.patch.object(mgr, "_mark_status", side_effect=_ms_with_lock_b),
            mock.patch.object(mgr, "_run_verify", side_effect=busy_err),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner_b,
        ):
            with self.assertRaises(StoreError) as cm_b:
                mgr.submit(did_b, role="geminiweb", summary="r14 b slot busy lock crossing cap", passed=True)
        for t in lock_threads_b:
            t.join(timeout=3.0)
        self.assertEqual(len(b_blocked_secs), 1)
        self.assertGreaterEqual(b_blocked_secs[0], 0.45)
        self.assertEqual(runner_b.call_count, 0)
        self.assertEqual(cm_b.exception.code, "mcp_lease_expired")
        self.assertEqual(cm_b.exception.status, 409)
        self.assertNotIn(did_b, mgr._leases)
        with self.store._read() as conn:
            row_b = conn.execute("SELECT status, reason_code FROM dispatches WHERE dispatch_id = ?", (did_b,)).fetchone()
        self.assertEqual(str(row_b["status"]), "failed")
        self.assertEqual(str(row_b["reason_code"]), "headless_timed_out")
        self.store.cancel_run(lease_b.task_ref)

        # Control B: slot busy without lock -> still raises 503 isolated_verify_unavailable.
        did_b_ctrl = self._claim_verify_card(mgr, proj_id, "card-r14-b-ctrl")
        lease_b_ctrl = mgr._leases[did_b_ctrl]
        with mock.patch.object(mgr, "_run_verify", side_effect=busy_err):
            with self.assertRaises(StoreError) as cm_b_ctrl:
                mgr.submit(did_b_ctrl, role="geminiweb", summary="r14 b ctrl", passed=True)
        self.assertEqual(cm_b_ctrl.exception.code, "isolated_verify_unavailable")
        self.assertEqual(cm_b_ctrl.exception.status, 503)
        self.assertIs(mgr._leases.get(did_b_ctrl), lease_b_ctrl)
        self.store.cancel_run(lease_b_ctrl.task_ref)

    def test_r15_p1_1_committed_retry_final_guard_503_no_refund_and_usage_preserved(self) -> None:
        import sqlite3

        mgr, proj_id = self._make_isolated_verify_manager(
            "r15-p1-1",
            verify_total_timeout_sec=5.0,
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        def _usage(in_tokens: int) -> dict[str, object]:
            return {
                "input_tokens": in_tokens,
                "output_tokens": 10,
                "cache_read_tokens": 0,
                "input_includes_cache": False,
            }

        def _usage_rows(did: str) -> list[tuple[str, int | None]]:
            with self.store._read() as conn:
                rows = conn.execute(
                    "SELECT call_id, input_tokens FROM usage_records WHERE dispatch_id = ? ORDER BY call_id ASC",
                    (did,),
                ).fetchall()
            return [(str(r["call_id"]), r["input_tokens"]) for r in rows]

        def _run_final_guard_case(card_id: str, fail_target: str) -> None:
            did = self._claim_verify_card(mgr, proj_id, card_id)
            lease = mgr._leases[did]
            lease.max_submit_attempts = 3

            orig_assert = mgr._assert_retry_still_eligible
            orig_drain = self.store.is_dispatch_drain_held
            orig_cancel = self.store.is_dispatch_cancelled
            in_guard = [False]
            fault_injected = [False]

            def _wrapped_assert(*args: object, **kwargs: object) -> object:
                in_guard[0] = True
                try:
                    return orig_assert(*args, **kwargs)  # type: ignore[arg-type]
                finally:
                    in_guard[0] = False

            def _wrapped_drain(d_id: str) -> bool:
                if fail_target == "drain" and in_guard[0] and d_id == did and not fault_injected[0]:
                    fault_injected[0] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_drain(d_id)

            def _wrapped_cancel(d_id: str) -> bool:
                if fail_target == "cancel" and in_guard[0] and d_id == did and not fault_injected[0]:
                    fault_injected[0] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_cancel(d_id)

            with (
                mock.patch.object(mgr, "_assert_retry_still_eligible", side_effect=_wrapped_assert),
                mock.patch.object(self.store, "is_dispatch_drain_held", side_effect=_wrapped_drain),
                mock.patch.object(self.store, "is_dispatch_cancelled", side_effect=_wrapped_cancel),
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch(
                    "teamupd.docker_verify.run_headless_process",
                    return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
                ) as runner_mock,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                # Attempt 1 (100): verify runs & fails, usage recorded as mcp:submit-1=100, final guard raises 503.
                with self.assertRaises(StoreError) as cm1:
                    mgr.submit(did, role="geminiweb", summary="a1", passed=True, usage=_usage(100))
                self.assertEqual(cm1.exception.code, "mcp_state_unavailable")
                self.assertEqual(cm1.exception.status, 503)
                self.assertTrue(bool((cm1.exception.details or {}).get("attemptCommitted")))
                self.assertTrue(fault_injected[0])
                self.assertEqual(lease.submit_attempts, 1)
                self.assertEqual(runner_mock.call_count, 1)
                self.assertEqual(_usage_rows(did), [("mcp:submit-1", 100)])

                # Attempt 2 (200): retryInPlace=True, records mcp:submit-2=200 without overwriting mcp:submit-1.
                res2 = mgr.submit(did, role="geminiweb", summary="a2", passed=True, usage=_usage(200))
                self.assertTrue(res2.get("retryInPlace"))
                self.assertEqual(res2.get("submitAttempt"), 2)
                self.assertEqual(lease.submit_attempts, 2)
                self.assertEqual(runner_mock.call_count, 2)
                self.assertEqual(_usage_rows(did), [("mcp:submit-1", 100), ("mcp:submit-2", 200)])

                # Attempt 3 (300): hits max=3 -> settles failure, records mcp:submit-3=300.
                res3 = mgr.submit(did, role="geminiweb", summary="a3", passed=True, usage=_usage(300))
                self.assertFalse(res3.get("accepted"))
                self.assertFalse(res3.get("retryInPlace"))
                self.assertTrue(res3.get("settled"))
                self.assertEqual(res3.get("submitAttempt"), 3)
                self.assertEqual(runner_mock.call_count, 3)
                self.assertEqual(
                    _usage_rows(did),
                    [("mcp:submit-1", 100), ("mcp:submit-2", 200), ("mcp:submit-3", 300)],
                )

                # Attempt 4 (400): lease already settled -> 404, total executions never exceed max=3.
                with self.assertRaises(StoreError) as cm4:
                    mgr.submit(did, role="geminiweb", summary="a4", passed=True, usage=_usage(400))
                self.assertEqual(cm4.exception.code, "mcp_lease_not_found")
                self.assertEqual(cm4.exception.status, 404)
                self.assertEqual(runner_mock.call_count, 3)
                self.assertEqual(
                    _usage_rows(did),
                    [("mcp:submit-1", 100), ("mcp:submit-2", 200), ("mcp:submit-3", 300)],
                )
            self.store.cancel_run(lease.task_ref)

        # Case 1 & 2: single OperationalError on is_dispatch_drain_held vs is_dispatch_cancelled.
        _run_final_guard_case("card-r15-drain", "drain")
        _run_final_guard_case("card-r15-cancel", "cancel")

        # Case 3: consecutive final-guard 503s (attempt 1 on drain, attempt 2 on cancel) still cap at max=3.
        did_consec = self._claim_verify_card(mgr, proj_id, "card-r15-consec")
        lease_consec = mgr._leases[did_consec]
        lease_consec.max_submit_attempts = 3
        orig_assert_c = mgr._assert_retry_still_eligible
        orig_drain_c = self.store.is_dispatch_drain_held
        orig_cancel_c = self.store.is_dispatch_cancelled
        in_guard_c = [False]
        guard_round = [0]

        def _wrapped_assert_c(*args: object, **kwargs: object) -> object:
            guard_round[0] += 1
            in_guard_c[0] = True
            try:
                return orig_assert_c(*args, **kwargs)  # type: ignore[arg-type]
            finally:
                in_guard_c[0] = False

        def _wrapped_drain_c(d_id: str) -> bool:
            if in_guard_c[0] and d_id == did_consec and guard_round[0] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_drain_c(d_id)

        def _wrapped_cancel_c(d_id: str) -> bool:
            if in_guard_c[0] and d_id == did_consec and guard_round[0] == 2:
                raise sqlite3.OperationalError("database is locked")
            return orig_cancel_c(d_id)

        with (
            mock.patch.object(mgr, "_assert_retry_still_eligible", side_effect=_wrapped_assert_c),
            mock.patch.object(self.store, "is_dispatch_drain_held", side_effect=_wrapped_drain_c),
            mock.patch.object(self.store, "is_dispatch_cancelled", side_effect=_wrapped_cancel_c),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ) as runner_c,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm_c1:
                mgr.submit(did_consec, role="geminiweb", summary="c1", passed=True, usage=_usage(100))
            self.assertEqual(cm_c1.exception.code, "mcp_state_unavailable")
            self.assertEqual(lease_consec.submit_attempts, 1)

            with self.assertRaises(StoreError) as cm_c2:
                mgr.submit(did_consec, role="geminiweb", summary="c2", passed=True, usage=_usage(200))
            self.assertEqual(cm_c2.exception.code, "mcp_state_unavailable")
            self.assertEqual(lease_consec.submit_attempts, 2)

            res_c3 = mgr.submit(did_consec, role="geminiweb", summary="c3", passed=True, usage=_usage(300))
            self.assertFalse(res_c3.get("retryInPlace"))
            self.assertTrue(res_c3.get("settled"))
            self.assertEqual(res_c3.get("submitAttempt"), 3)
            self.assertEqual(runner_c.call_count, 3)
            self.assertEqual(
                _usage_rows(did_consec),
                [("mcp:submit-1", 100), ("mcp:submit-2", 200), ("mcp:submit-3", 300)],
            )
        self.store.cancel_run(lease_consec.task_ref)

        # Case 4: unreported usage (usage=None) with final-guard 503 still preserves submit_attempts and caps at 3.
        did_nou = self._claim_verify_card(mgr, proj_id, "card-r15-nousage")
        lease_nou = mgr._leases[did_nou]
        lease_nou.max_submit_attempts = 3
        orig_assert_n = mgr._assert_retry_still_eligible
        orig_drain_n = self.store.is_dispatch_drain_held
        in_guard_n = [False]
        fault_n = [False]

        def _wrapped_assert_n(*args: object, **kwargs: object) -> object:
            in_guard_n[0] = True
            try:
                return orig_assert_n(*args, **kwargs)  # type: ignore[arg-type]
            finally:
                in_guard_n[0] = False

        def _wrapped_drain_n(d_id: str) -> bool:
            if in_guard_n[0] and d_id == did_nou and not fault_n[0]:
                fault_n[0] = True
                raise sqlite3.OperationalError("database is locked")
            return orig_drain_n(d_id)

        with (
            mock.patch.object(mgr, "_assert_retry_still_eligible", side_effect=_wrapped_assert_n),
            mock.patch.object(self.store, "is_dispatch_drain_held", side_effect=_wrapped_drain_n),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ) as runner_n,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm_n1:
                mgr.submit(did_nou, role="geminiweb", summary="n1", passed=True)
            self.assertEqual(cm_n1.exception.code, "mcp_state_unavailable")
            self.assertEqual(lease_nou.submit_attempts, 1)
            res_n2 = mgr.submit(did_nou, role="geminiweb", summary="n2", passed=True)
            self.assertTrue(res_n2.get("retryInPlace"))
            self.assertEqual(res_n2.get("submitAttempt"), 2)
            res_n3 = mgr.submit(did_nou, role="geminiweb", summary="n3", passed=True)
            self.assertFalse(res_n3.get("retryInPlace"))
            self.assertTrue(res_n3.get("settled"))
            self.assertEqual(res_n3.get("submitAttempt"), 3)
            self.assertEqual(runner_n.call_count, 3)
        self.store.cancel_run(lease_nou.task_ref)

        # Case 5: no-exception control runs 3 times and records 100/200/300 cleanly.
        did_ok = self._claim_verify_card(mgr, proj_id, "card-r15-noerr")
        lease_ok = mgr._leases[did_ok]
        lease_ok.max_submit_attempts = 3
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ) as runner_ok,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            r1 = mgr.submit(did_ok, role="geminiweb", summary="ok1", passed=True, usage=_usage(100))
            r2 = mgr.submit(did_ok, role="geminiweb", summary="ok2", passed=True, usage=_usage(200))
            r3 = mgr.submit(did_ok, role="geminiweb", summary="ok3", passed=True, usage=_usage(300))
        self.assertTrue(r1.get("retryInPlace"))
        self.assertTrue(r2.get("retryInPlace"))
        self.assertFalse(r3.get("retryInPlace"))
        self.assertTrue(r3.get("settled"))
        self.assertEqual(runner_ok.call_count, 3)
        self.assertEqual(
            _usage_rows(did_ok),
            [("mcp:submit-1", 100), ("mcp:submit-2", 200), ("mcp:submit-3", 300)],
        )
        self.store.cancel_run(lease_ok.task_ref)

        # Case 6: slot-busy 503 control (verify never ran) still refunds submit_attempts to 0 and clears telemetry.
        did_busy = self._claim_verify_card(mgr, proj_id, "card-r15-slotbusy")
        lease_busy = mgr._leases[did_busy]
        lease_busy.max_submit_attempts = 3
        busy_err = StoreError("isolated_verify_unavailable", "Docker 隔离验证槽位正忙，请稍后重试", status=503)
        with mock.patch.object(mgr, "_run_verify", side_effect=busy_err):
            with self.assertRaises(StoreError) as cm_busy:
                mgr.submit(
                    did_busy,
                    role="geminiweb",
                    summary="slot busy",
                    passed=True,
                    model="gemini-2.5-pro",
                    usage=_usage(100),
                )
        self.assertEqual(cm_busy.exception.code, "isolated_verify_unavailable")
        self.assertEqual(cm_busy.exception.status, 503)
        self.assertEqual(lease_busy.submit_attempts, 0)
        self.assertEqual(lease_busy.actual_model, "")
        self.assertIsNone(lease_busy.reported_usage)
        self.assertEqual(_usage_rows(did_busy), [])
        self.store.cancel_run(lease_busy.task_ref)

    def test_r15_p2_1_submit_expiry_exits_preserve_current_usage_snapshot_call_id(self) -> None:
        mgr, proj_id = self._make_isolated_verify_manager(
            "r15-p2-1",
            verify_total_timeout_sec=5.0,
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        usage_100: dict[str, object] = {
            "input_tokens": 100,
            "output_tokens": 10,
            "cache_read_tokens": 0,
            "input_includes_cache": False,
        }

        # Subcase 1: verifying progress write sleeps 0.65s crossing cap -> unique usage_records row has call_id="mcp:submit-1".
        did1 = self._claim_verify_card(mgr, proj_id, "card-r15-p2-1")
        lease1 = mgr._leases[did1]
        cap1 = time.time() + 0.50
        lease1.created_at = cap1 - _LEASE_EXTEND_CAP_SEC
        lease1.lease_expires_at = cap1 - 0.05
        orig_wl1 = mgr._write_live_progress

        def _slow_verifying_write(l_obj: object, **kwargs: object) -> None:
            if kwargs.get("phase") == "verifying" and l_obj is lease1:
                time.sleep(0.65)
            orig_wl1(l_obj, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(mgr, "_write_live_progress", side_effect=_slow_verifying_write),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner1,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm1:
                mgr.submit(did1, role="geminiweb", summary="verifying write crosses cap", passed=True, usage=usage_100)
        self.assertEqual(cm1.exception.code, "mcp_lease_expired")
        self.assertEqual(cm1.exception.status, 409)
        self.assertEqual(runner1.call_count, 0)
        with self.store._read() as conn:
            rows1 = conn.execute(
                "SELECT call_id, input_tokens FROM usage_records WHERE dispatch_id = ?",
                (did1,),
            ).fetchall()
        self.assertEqual(len(rows1), 1)
        self.assertEqual(str(rows1[0]["call_id"]), "mcp:submit-1")
        self.assertEqual(rows1[0]["input_tokens"], 100)
        self.store.cancel_run(lease1.task_ref)

        # Subcase 2: verify exits 1 and container cleanup sleeps 0.65s crossing cap -> unique usage_records row has call_id="mcp:submit-1".
        did2 = self._claim_verify_card(mgr, proj_id, "card-r15-p2-2")
        lease2 = mgr._leases[did2]
        cap2 = time.time() + 0.45
        lease2.created_at = cap2 - _LEASE_EXTEND_CAP_SEC
        lease2.lease_expires_at = cap2 - 0.05

        def _slow_rm(*args: object, **kwargs: object) -> bool:
            del args, kwargs
            time.sleep(0.65)
            return True

        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ),
            mock.patch("teamupd.docker_verify._force_remove_container", side_effect=_slow_rm),
        ):
            with self.assertRaises(StoreError) as cm2:
                mgr.submit(did2, role="geminiweb", summary="exit 1 cleanup crosses cap", passed=True, usage=usage_100)
        self.assertEqual(cm2.exception.code, "mcp_lease_expired")
        self.assertEqual(cm2.exception.status, 409)
        with self.store._read() as conn:
            rows2 = conn.execute(
                "SELECT call_id, input_tokens FROM usage_records WHERE dispatch_id = ?",
                (did2,),
            ).fetchall()
        self.assertEqual(len(rows2), 1)
        self.assertEqual(str(rows2[0]["call_id"]), "mcp:submit-1")
        self.assertEqual(rows2[0]["input_tokens"], 100)
        self.store.cancel_run(lease2.task_ref)

    def test_r16_post_verify_state_unavailable_replay_and_sweep_snapshot(self) -> None:
        import sqlite3

        mgr, proj_id = self._make_isolated_verify_manager(
            "r16",
            verify_total_timeout_sec=5.0,
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        def _usage(in_tokens: int) -> dict[str, object]:
            return {
                "input_tokens": in_tokens,
                "output_tokens": 10,
                "cache_read_tokens": 0,
                "input_includes_cache": False,
            }

        def _usage_rows(did: str) -> list[tuple[str, int | None]]:
            with self.store._read() as conn:
                rows = conn.execute(
                    "SELECT call_id, input_tokens FROM usage_records WHERE dispatch_id = ? ORDER BY call_id ASC",
                    (did,),
                ).fetchall()
            return [(str(r["call_id"]), r["input_tokens"]) for r in rows]

        # Scenario 1: control - 3 normal verify failures, 4th submit is 404, runner never exceeds 3.
        did_ctrl = self._claim_verify_card(mgr, proj_id, "card-r16-control")
        lease_ctrl = mgr._leases[did_ctrl]
        lease_ctrl.max_submit_attempts = 3
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch(
                "teamupd.docker_verify.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
            ) as runner_ctrl,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            ctrl1 = mgr.submit(did_ctrl, role="geminiweb", summary="c1", passed=True, usage=_usage(100))
            ctrl2 = mgr.submit(did_ctrl, role="geminiweb", summary="c2", passed=True, usage=_usage(200))
            ctrl3 = mgr.submit(did_ctrl, role="geminiweb", summary="c3", passed=True, usage=_usage(300))
            self.assertTrue(ctrl1.get("retryInPlace"))
            self.assertTrue(ctrl2.get("retryInPlace"))
            self.assertFalse(ctrl3.get("retryInPlace"))
            self.assertTrue(ctrl3.get("settled"))
            with self.assertRaises(StoreError) as cm_ctrl4:
                mgr.submit(did_ctrl, role="geminiweb", summary="c4", passed=True, usage=_usage(400))
        self.assertEqual(cm_ctrl4.exception.code, "mcp_lease_not_found")
        self.assertEqual(cm_ctrl4.exception.status, 404)
        self.assertEqual(runner_ctrl.call_count, 3)
        self.assertEqual(
            _usage_rows(did_ctrl),
            [("mcp:submit-1", 100), ("mcp:submit-2", 200), ("mcp:submit-3", 300)],
        )
        self.store.cancel_run(lease_ctrl.task_ref)

        # Scenarios 2 & 3: post-verify drain/cancel query raises once on the 3rd failed verify.
        def _run_after_verify_case(card_id: str, fault_target: str) -> None:
            did = self._claim_verify_card(mgr, proj_id, card_id)
            lease = mgr._leases[did]
            lease.max_submit_attempts = 3
            orig_run_verify = mgr._run_verify
            orig_drain = self.store.is_dispatch_drain_held
            orig_cancel = self.store.is_dispatch_cancelled
            after_verify = [False]
            injected = [False]
            run_verify_calls = [0]

            def _wrapped_run_verify(*args: object, **kwargs: object) -> object:
                run_verify_calls[0] += 1
                res = orig_run_verify(*args, **kwargs)  # type: ignore[arg-type]
                if runner.call_count == 3:
                    after_verify[0] = True
                return res

            def _wrapped_drain(d_id: str) -> bool:
                if fault_target == "drain" and after_verify[0] and d_id == did and not injected[0]:
                    injected[0] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_drain(d_id)

            def _wrapped_cancel(d_id: str) -> bool:
                if fault_target == "cancel" and after_verify[0] and d_id == did and not injected[0]:
                    injected[0] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_cancel(d_id)

            with (
                mock.patch.object(mgr, "_run_verify", side_effect=_wrapped_run_verify),
                mock.patch.object(self.store, "is_dispatch_drain_held", side_effect=_wrapped_drain),
                mock.patch.object(self.store, "is_dispatch_cancelled", side_effect=_wrapped_cancel),
                mock.patch.object(mgr.runtime, "check_scoped_changes", wraps=mgr.runtime.check_scoped_changes) as scope_mock,
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch(
                    "teamupd.docker_verify.run_headless_process",
                    return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
                ) as runner,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                a1 = mgr.submit(did, role="geminiweb", summary="a1", passed=True, usage=_usage(100))
                a2 = mgr.submit(did, role="geminiweb", summary="a2", passed=True, usage=_usage(200))
                self.assertTrue(a1.get("retryInPlace"))
                self.assertTrue(a2.get("retryInPlace"))
                with self.assertRaises(StoreError) as cm3:
                    mgr.submit(
                        did,
                        role="geminiweb",
                        summary="a3",
                        passed=True,
                        model="model-3",
                        usage=_usage(300),
                    )
                self.assertEqual(cm3.exception.code, "mcp_state_unavailable")
                self.assertEqual(cm3.exception.status, 503)
                self.assertTrue(bool((cm3.exception.details or {}).get("attemptCommitted")))
                self.assertTrue(injected[0])
                self.assertEqual(lease.submit_attempts, 3)
                self.assertEqual(runner.call_count, 3)
                self.assertIsNotNone(lease.pending_verify_result)
                self.assertIsNotNone(lease.pending_usage_snapshot)
                self.assertEqual(lease.actual_model, "model-3")
                self.assertEqual(int((lease.reported_usage or {}).get("input_tokens") or 0), 300)
                self.assertEqual(_usage_rows(did), [("mcp:submit-1", 100), ("mcp:submit-2", 200)])

                # 4th call with usage=400 replays committed attempt 3 without overwriting telemetry or rerunning verify.
                a4 = mgr.submit(
                    did,
                    role="geminiweb",
                    summary="a4",
                    passed=True,
                    model="model-4",
                    usage=_usage(400),
                )
                self.assertFalse(a4.get("retryInPlace"))
                self.assertTrue(a4.get("settled"))
                self.assertEqual(a4.get("submitAttempt"), 3)
                self.assertEqual(lease.submit_attempts, 3)
                self.assertEqual(lease.actual_model, "model-3")
                self.assertEqual(int((lease.reported_usage or {}).get("input_tokens") or 0), 300)
                self.assertIsNone(lease.pending_verify_result)
                self.assertIsNone(lease.pending_usage_snapshot)
                self.assertEqual(run_verify_calls[0], 3)
                self.assertEqual(scope_mock.call_count, 3)
                self.assertEqual(runner.call_count, 3)
                self.assertEqual(
                    _usage_rows(did),
                    [("mcp:submit-1", 100), ("mcp:submit-2", 200), ("mcp:submit-3", 300)],
                )
            self.store.cancel_run(lease.task_ref)

        _run_after_verify_case("card-r16-after-drain", "drain")
        _run_after_verify_case("card-r16-after-cancel", "cancel")

        # Scenarios 4 & 5: lease cap crossed during verify cleanup; retry_expired guard query fails once;
        # sweep must persist the committed attempt-1 snapshot rather than rebuilding submit-2.
        def _run_expired_sweep_case(card_id: str, fault_target: str) -> None:
            did = self._claim_verify_card(mgr, proj_id, card_id)
            lease = mgr._leases[did]
            lease.max_submit_attempts = 3
            cap = time.time() + 0.55
            lease.created_at = cap - _LEASE_EXTEND_CAP_SEC
            lease.lease_expires_at = cap - 0.05
            orig_run_verify = mgr._run_verify
            orig_drain = self.store.is_dispatch_drain_held
            orig_cancel = self.store.is_dispatch_cancelled
            after_verify = [False]
            injected = [False]
            post_verify_queries = [0]

            def _wrapped_run_verify(*args: object, **kwargs: object) -> object:
                res = orig_run_verify(*args, **kwargs)  # type: ignore[arg-type]
                if runner.call_count == 1:
                    after_verify[0] = True
                return res

            def _wrapped_drain(d_id: str) -> bool:
                if fault_target == "drain" and after_verify[0] and d_id == did and not injected[0]:
                    post_verify_queries[0] += 1
                    if post_verify_queries[0] == 2:
                        injected[0] = True
                        raise sqlite3.OperationalError("database is locked")
                return orig_drain(d_id)

            def _wrapped_cancel(d_id: str) -> bool:
                if fault_target == "cancel" and after_verify[0] and d_id == did and not injected[0]:
                    post_verify_queries[0] += 1
                    if post_verify_queries[0] == 2:
                        injected[0] = True
                        raise sqlite3.OperationalError("database is locked")
                return orig_cancel(d_id)

            def _slow_rm(*args: object, **kwargs: object) -> bool:
                del args, kwargs
                time.sleep(0.70)
                return True

            with (
                mock.patch.object(mgr, "_run_verify", side_effect=_wrapped_run_verify),
                mock.patch.object(self.store, "is_dispatch_drain_held", side_effect=_wrapped_drain),
                mock.patch.object(self.store, "is_dispatch_cancelled", side_effect=_wrapped_cancel),
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch(
                    "teamupd.docker_verify.run_headless_process",
                    return_value=HeadlessProcessResult("exited", 1, b"", b"test failed"),
                ) as runner,
                mock.patch("teamupd.docker_verify._force_remove_container", side_effect=_slow_rm),
            ):
                with self.assertRaises(StoreError) as cm:
                    mgr.submit(did, role="geminiweb", summary="exp", passed=True, usage=_usage(100))
                self.assertEqual(cm.exception.code, "mcp_state_unavailable")
                self.assertEqual(cm.exception.status, 503)
                self.assertTrue(bool((cm.exception.details or {}).get("attemptCommitted")))
                self.assertTrue(injected[0])
                self.assertEqual(lease.submit_attempts, 1)
                self.assertEqual(runner.call_count, 1)
                self.assertIsNotNone(lease.pending_verify_result)
                self.assertIsNotNone(lease.pending_usage_snapshot)
                self.assertEqual(_usage_rows(did), [])

            reclaimed = mgr.sweep_expired_leases()
            self.assertEqual(reclaimed, 1)
            self.assertNotIn(did, mgr._leases)
            self.assertIsNone(lease.pending_verify_result)
            self.assertIsNone(lease.pending_usage_snapshot)
            self.assertEqual(_usage_rows(did), [("mcp:submit-1", 100)])
            self.store.cancel_run(lease.task_ref)

        _run_expired_sweep_case("card-r16-exp-drain", "drain")
        _run_expired_sweep_case("card-r16-exp-cancel", "cancel")

    def _r18_usage_rows(self, did: str) -> list[tuple[str, int | None]]:
        with self.store._read() as conn:
            rows = conn.execute(
                "SELECT call_id, input_tokens FROM usage_records WHERE dispatch_id = ? ORDER BY call_id ASC",
                (did,),
            ).fetchall()
        return [(str(r["call_id"]), r["input_tokens"]) for r in rows]

    def _r18_dispatch_row(self, did: str):
        with self.store._read() as conn:
            return conn.execute(
                "SELECT status, reason_code, summary FROM dispatches WHERE dispatch_id = ?",
                (did,),
            ).fetchone()

    def _r18_usage_payload(self, input_tokens: int) -> dict[str, object]:
        return {
            "input_tokens": input_tokens,
            "output_tokens": 10,
            "cache_read_tokens": 0,
            "input_includes_cache": False,
        }

    def _prepare_pending_ok_replay(
        self,
        tag: str,
        card_id: str,
        *,
        max_attempts: int = 3,
        usage_in: int = 100,
        summary: str = "original summary",
        model: str = "model-1",
    ):
        mgr, proj_id = self._make_isolated_verify_manager(tag, verify_total_timeout_sec=5.0)
        did = self._claim_verify_card(mgr, proj_id, card_id)
        lease = mgr._leases[did]
        lease.max_submit_attempts = max_attempts
        wt = Path(str(lease.handle.worktree_dir))
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        orig_drain = mgr._query_dispatch_drain_held
        after_verify = [False]
        injected = [False]

        def _drain(d_id: str) -> bool | None:
            if after_verify[0] and d_id == did and not injected[0]:
                injected[0] = True
                return None
            return orig_drain(d_id)

        orig_run_verify = mgr._run_verify

        def _run_v(*args: object, **kwargs: object) -> object:
            res = orig_run_verify(*args, **kwargs)  # type: ignore[arg-type]
            after_verify[0] = True
            return res

        runner_mock = mock.MagicMock(return_value=HeadlessProcessResult("exited", 0, b"ok", b""))
        with (
            mock.patch.object(mgr, "_query_dispatch_drain_held", side_effect=_drain),
            mock.patch.object(mgr, "_run_verify", side_effect=_run_v),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process", runner_mock),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            mock.patch.object(mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes) as commit_spy,
        ):
            with self.assertRaises(StoreError) as cm:
                mgr.submit(
                    did,
                    role="geminiweb",
                    summary=summary,
                    passed=True,
                    model=model,
                    usage=self._r18_usage_payload(usage_in),
                )
        self.assertEqual(cm.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(runner_mock.call_count, 1)
        self.assertEqual(commit_spy.call_count, 0)
        pending = lease.pending_verify_result
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertTrue(bool(pending.get("ok")))
        self.assertEqual(pending.get("summary"), summary)
        self.assertTrue(str(pending.get("verified_fingerprint") or ""))
        self.assertIsNotNone(lease.pending_usage_snapshot)
        self.assertEqual(lease.submit_attempts, 1)
        self.assertEqual(self._r18_usage_rows(did), [])
        return mgr, did, lease, wt, runner_mock

    def test_r18_p1_1_state_unknown_preserves_real_result_and_fail_closed_mid_commands(self) -> None:
        root = self.root / "r18-p1-1"
        root.mkdir(parents=True, exist_ok=True)
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        one_cmd = [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}]
        two_cmds = [
            {"name": "first", "argv": ["python", "-c", "pass"], "timeoutSec": 5},
            {"name": "second", "argv": ["python", "-c", "pass"], "timeoutSec": 5},
        ]

        def _run_case(result: HeadlessProcessResult, commands: list[dict[str, object]], *, state_unknown: bool = True):
            state = {"cancel": False}

            def cancel_check() -> bool:
                return state["cancel"]

            cancel_check._state_unknown = False  # type: ignore[attr-defined]
            calls = {"n": 0}

            def _runner(*args: object, **kwargs: object) -> HeadlessProcessResult:
                del args, kwargs
                calls["n"] += 1
                state["cancel"] = True
                cancel_check._state_unknown = state_unknown  # type: ignore[attr-defined]
                return result

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_runner),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                vres = run_isolated_docker_verification(
                    root,
                    commands,
                    [],
                    cancel_check=cancel_check,
                    semaphore=threading.BoundedSemaphore(1),
                )
            return vres, calls["n"]

        vres_timeout, timeout_calls = _run_case(HeadlessProcessResult("timeout", None, b"", b"timed out"), one_cmd)
        self.assertFalse(vres_timeout.ok)
        self.assertEqual(vres_timeout.reason_code, "verify_hook_timeout")
        self.assertEqual(timeout_calls, 1)

        vres_ok, ok_calls = _run_case(HeadlessProcessResult("exited", 0, b"ok", b""), one_cmd)
        self.assertTrue(vres_ok.ok)
        self.assertEqual(vres_ok.passed_count, 1)
        self.assertEqual(ok_calls, 1)

        vres_mid, mid_calls = _run_case(HeadlessProcessResult("exited", 0, b"ok", b""), two_cmds)
        self.assertFalse(vres_mid.ok)
        self.assertEqual(vres_mid.reason_code, "task_cancelled")
        self.assertEqual(vres_mid.passed_count, 0)
        self.assertEqual(mid_calls, 1)

        vres_real_cancel, cancel_calls = _run_case(
            HeadlessProcessResult("exited", 0, b"ok", b""),
            one_cmd,
            state_unknown=False,
        )
        self.assertFalse(vres_real_cancel.ok)
        self.assertEqual(vres_real_cancel.reason_code, "task_cancelled")
        self.assertEqual(cancel_calls, 1)

    def test_r18_p1_2_replay_passed_false_conflict_and_original_summary(self) -> None:
        mgr, did, lease, _wt, runner_mock = self._prepare_pending_ok_replay(
            "r18-p1-2", "card-r18-p12", summary="original summary", usage_in=100, model="model-1",
        )
        with mock.patch.object(mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes) as commit_spy:
            with self.assertRaises(StoreError) as cm:
                mgr.submit(
                    did,
                    role="geminiweb",
                    summary="conflict summary",
                    passed=False,
                    model="model-2",
                    usage=self._r18_usage_payload(200),
                )
            self.assertEqual(cm.exception.code, "mcp_submit_replay_conflict")
            self.assertEqual(cm.exception.status, 409)
            self.assertEqual(dict(cm.exception.details or {}), {"attemptCommitted": True})
            self.assertIsNotNone(lease.pending_verify_result)
            assert lease.pending_verify_result is not None
            self.assertEqual(lease.pending_verify_result.get("summary"), "original summary")
            self.assertIsNotNone(lease.pending_usage_snapshot)
            self.assertEqual(lease.submit_attempts, 1)
            self.assertEqual(self._r18_usage_rows(did), [])
            self.assertEqual(commit_spy.call_count, 0)

            res = mgr.submit(
                did,
                role="geminiweb",
                summary="new summary",
                passed=True,
                model="model-2",
                usage=self._r18_usage_payload(200),
            )
            self.assertTrue(res.get("accepted"))
            self.assertTrue(res.get("settled"))
            self.assertEqual(res.get("commitSha"), "c" * 40)
            self.assertEqual(commit_spy.call_count, 1)
        self.assertEqual(runner_mock.call_count, 1)
        self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 100)])
        self.assertEqual(lease.actual_model, "model-1")
        self.assertEqual(int((lease.reported_usage or {}).get("input_tokens") or 0), 100)
        row = self._r18_dispatch_row(did)
        self.assertEqual(str(row["status"]), "passed")
        self.assertEqual(str(row["summary"]), "original summary")

    def test_r18_p1_3_drift_rejects_retry_and_settles_at_max_attempts(self) -> None:
        # Drift before replay with attempts remaining: 409, zero commit, preserve attempt & usage.
        mgr, did, lease, wt, runner_mock = self._prepare_pending_ok_replay(
            "r18-p1-3-retry", "card-r18-drift", max_attempts=3, usage_in=100, summary="original summary",
        )
        card_file = wt / "card-r18-drift.py"
        self.assertIn("x = 1", card_file.read_text(encoding="utf-8"))
        card_file.write_text("x = 2\n", encoding="utf-8")
        with mock.patch.object(mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes) as commit_spy:
            with self.assertRaises(StoreError) as cm:
                mgr.submit(
                    did,
                    role="geminiweb",
                    summary="tampered",
                    passed=True,
                    usage=self._r18_usage_payload(200),
                )
        self.assertEqual(cm.exception.code, "mcp_verify_content_drift")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(dict(cm.exception.details or {}), {"attemptCommitted": True})
        self.assertEqual(commit_spy.call_count, 0)
        self.assertEqual(lease.submit_attempts, 1)
        self.assertIsNone(lease.pending_verify_result)
        self.assertIsNone(lease.pending_usage_snapshot)
        self.assertIs(mgr._leases.get(did), lease)
        self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 100)])
        self.assertEqual(runner_mock.call_count, 1)

        # Drift when attempt_no >= max_attempts: settle failure directly, never start a 4th attempt.
        mgr_max, did_max, lease_max, wt_max, runner_max = self._prepare_pending_ok_replay(
            "r18-p1-3-max", "card-r18-max", max_attempts=1, usage_in=100, summary="original summary",
        )
        (wt_max / "card-r18-max.py").write_text("x = 2\n", encoding="utf-8")
        with mock.patch.object(mgr_max.runtime, "commit_scoped_changes", wraps=mgr_max.runtime.commit_scoped_changes) as commit_max:
            res_max = mgr_max.submit(
                did_max,
                role="geminiweb",
                summary="tampered at max",
                passed=True,
                usage=self._r18_usage_payload(200),
            )
        self.assertFalse(res_max.get("accepted"))
        self.assertFalse(res_max.get("retryInPlace"))
        self.assertTrue(res_max.get("settled"))
        self.assertEqual(res_max.get("reasonCode"), "mcp_verify_content_drift")
        self.assertEqual(res_max.get("submitAttempt"), 1)
        self.assertEqual(commit_max.call_count, 0)
        self.assertEqual(runner_max.call_count, 1)
        self.assertNotIn(did_max, mgr_max._leases)
        row_max = self._r18_dispatch_row(did_max)
        self.assertEqual(str(row_max["status"]), "failed")
        self.assertEqual(str(row_max["reason_code"]), "mcp_verify_content_drift")
        self.assertEqual(self._r18_usage_rows(did_max), [("mcp:submit-1", 100)])
        self.assertIsNone(lease_max.pending_verify_result)
        self.assertIsNone(lease_max.pending_usage_snapshot)

    def test_r18_p1_3_no_change_replay_commits_once_and_mid_verify_tamper_rejected(self) -> None:
        # No-change replay commits verified x=1 once without rerunning verification.
        mgr, did, lease, wt, runner_mock = self._prepare_pending_ok_replay(
            "r18-p1-3-ok", "card-r18-ok", max_attempts=3, usage_in=100, summary="original summary",
        )
        self.assertEqual((wt / "card-r18-ok.py").read_text(encoding="utf-8"), "x = 1\n")
        with mock.patch.object(mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes) as commit_spy:
            res = mgr.submit(
                did,
                role="geminiweb",
                summary="replay summary",
                passed=True,
                usage=self._r18_usage_payload(200),
            )
        self.assertTrue(res.get("accepted"))
        self.assertTrue(res.get("settled"))
        self.assertEqual(commit_spy.call_count, 1)
        self.assertEqual(runner_mock.call_count, 1)
        self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 100)])
        row = self._r18_dispatch_row(did)
        self.assertEqual(str(row["status"]), "passed")
        self.assertEqual(str(row["summary"]), "original summary")

        # Tamper during the first verify run (ok=True result arrives after workspace changed) is rejected immediately.
        mgr_mid, proj_mid = self._make_isolated_verify_manager("r18-p1-3-mid", verify_total_timeout_sec=5.0)
        did_mid = self._claim_verify_card(mgr_mid, proj_mid, "card-r18-mid")
        lease_mid = mgr_mid._leases[did_mid]
        lease_mid.max_submit_attempts = 3
        wt_mid = Path(str(lease_mid.handle.worktree_dir))
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        def _tamper_runner(*args: object, **kwargs: object) -> HeadlessProcessResult:
            del args, kwargs
            (wt_mid / "card-r18-mid.py").write_text("x = 2\n", encoding="utf-8")
            return HeadlessProcessResult("exited", 0, b"ok", b"")

        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_tamper_runner) as runner_mid,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            mock.patch.object(mgr_mid.runtime, "commit_scoped_changes", wraps=mgr_mid.runtime.commit_scoped_changes) as commit_mid,
        ):
            with self.assertRaises(StoreError) as cm_mid:
                mgr_mid.submit(
                    did_mid,
                    role="geminiweb",
                    summary="mid verify tamper",
                    passed=True,
                    usage=self._r18_usage_payload(100),
                )
        self.assertEqual(cm_mid.exception.code, "mcp_verify_content_drift")
        self.assertEqual(cm_mid.exception.status, 409)
        self.assertEqual(dict(cm_mid.exception.details or {}), {"attemptCommitted": True})
        self.assertEqual(runner_mid.call_count, 1)
        self.assertEqual(commit_mid.call_count, 0)
        self.assertEqual(lease_mid.submit_attempts, 1)
        self.assertIsNone(lease_mid.pending_verify_result)
        self.assertIsNone(lease_mid.pending_usage_snapshot)
        self.assertIs(mgr_mid._leases.get(did_mid), lease_mid)
        self.assertEqual(self._r18_usage_rows(did_mid), [("mcp:submit-1", 100)])


    def _make_r19_fake_manager(
        self,
        tag: str,
        runtime: _R19FakeRuntime,
        *,
        verify_total_timeout_sec: float = 5.0,
    ):
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=runtime,
            data_root=self.root / f"r19-sched-{tag}",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=runtime,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / f"r19-data-{tag}",
            verify_total_timeout_sec=verify_total_timeout_sec,
        )
        proj_id = f"proj-r19-{tag}"
        ws = self.root / f"ws-r19-{tag}"
        ws.mkdir(parents=True, exist_ok=True)
        self.store.create_project(name=f"ProjR19-{tag}", workspace_path=str(ws), project_id=proj_id)
        return mgr, proj_id

    def _claim_r19_card(
        self,
        mgr: McpLeaseManager,
        proj_id: str,
        card_id: str,
        *,
        paths: list[str],
        files: dict[str, str | bytes] | None = None,
        verify_commands: bool = True,
    ):
        card: dict[str, object] = {
            "cardId": card_id,
            "title": f"R19 {card_id}",
            "paths": list(paths),
            "eligibleRoles": ["geminiweb"],
        }
        if verify_commands:
            card["verifyCommands"] = [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}]
        self.store.create_run(
            project_id=proj_id,
            title=f"RunR19-{card_id}",
            base_commit="a" * 40,
            cards=[card],
            artifact_type="code",
        )
        claimed = mgr.claim_next("geminiweb")
        self.assertTrue(claimed["claimed"])
        did = str(claimed["card"]["dispatchId"])
        lease = mgr._leases[did]
        wt = Path(str(lease.handle.worktree_dir))
        wt.mkdir(parents=True, exist_ok=True)
        for rel, content in (files or {}).items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
        return did, lease, wt

    def test_r19_p1_nested_teamup_blob_hashes_and_fail_closed_reads(self) -> None:
        wt = self.root / "r19-fp"
        (wt / "src" / ".teamup").mkdir(parents=True)
        (wt / ".teamup").mkdir(parents=True)
        (wt / "src" / "app.py").write_bytes(b"x = 1\r\n")
        (wt / "src" / ".teamup" / "item.py").write_bytes(b"t = 1\n")
        (wt / ".teamup" / "repo-map.md").write_text("root map\n", encoding="utf-8")
        (wt / ".teamup" / "explicit.txt").write_text("v1\n", encoding="utf-8")

        fp_explicit = _fingerprint_scoped_worktree(str(wt), ["src/.teamup/item.py"])
        (wt / "src" / ".teamup" / "item.py").write_bytes(b"t = 2\n")
        self.assertNotEqual(fp_explicit, _fingerprint_scoped_worktree(str(wt), ["src/.teamup/item.py"]))
        fp_dir = _fingerprint_scoped_worktree(str(wt), ["src/**"])
        (wt / "src" / ".teamup" / "item.py").write_bytes(b"t = 3\n")
        self.assertNotEqual(fp_dir, _fingerprint_scoped_worktree(str(wt), ["src/**"]))

        fp_root_traversal = _fingerprint_scoped_worktree(str(wt), ["**"])
        (wt / ".teamup" / "repo-map.md").write_text("root map changed\n", encoding="utf-8")
        self.assertEqual(fp_root_traversal, _fingerprint_scoped_worktree(str(wt), ["**"]))

        fp_explicit_root_teamup = _fingerprint_scoped_worktree(str(wt), [".teamup/explicit.txt"])
        (wt / ".teamup" / "explicit.txt").write_text("v2\n", encoding="utf-8")
        self.assertNotEqual(
            fp_explicit_root_teamup,
            _fingerprint_scoped_worktree(str(wt), [".teamup/explicit.txt"]),
        )

        self._require_git_or_skip()
        import subprocess as _sp
        _sp.run(["git", "-C", str(wt), "init", "-q"], check=True)
        _sp.run(["git", "-C", str(wt), "config", "core.autocrlf", "true"], check=True)
        blob_hashes: dict[str, set[str]] = {}
        _fingerprint_scoped_worktree(
            str(wt),
            ["src/app.py", "src/missing.py"],
            blob_hashes_out=blob_hashes,
        )
        raw = b"x = 1\r\n"
        lf = raw.replace(b"\r\n", b"\n")
        raw_sha = hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()
        lf_sha = hashlib.sha1(f"blob {len(lf)}\0".encode("ascii") + lf).hexdigest()
        self.assertEqual(blob_hashes["src/app.py"], {lf_sha})
        self.assertEqual(blob_hashes["src/missing.py"], {"<deleted>"})

        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(StoreError) as cm:
                _fingerprint_scoped_worktree(str(wt), ["src/app.py"])
        self.assertEqual(cm.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(str(cm.exception), "暂无法读取候选文件以校验一致性: src/app.py")
        self.assertEqual(dict(cm.exception.details or {}), {})

        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(StoreError) as cm_bind:
                _fingerprint_scoped_worktree(str(wt), ["src/app.py"], attempt_committed=True)
        self.assertEqual(cm_bind.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm_bind.exception.status, 503)
        self.assertEqual(dict(cm_bind.exception.details or {}), {"attemptCommitted": True})

    def test_r19_p1_permission_error_503_fail_closed_submit_no_runner_commit(self) -> None:
        rt = _R19FakeRuntime()
        mgr, proj_id = self._make_r19_fake_manager("perm", rt)
        did, lease, _wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r19-perm",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        with mock.patch("teamupd.mcp_bridge.open", create=True, side_effect=PermissionError("denied")):
            with self.assertRaises(StoreError) as cm:
                mgr.submit(did, role="geminiweb", summary="permission fail closed", passed=True)
        self.assertEqual(cm.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm.exception.status, 503)
        self.assertIn("暂无法读取候选文件以校验一致性: app.py", str(cm.exception))
        self.assertEqual(dict(cm.exception.details or {}), {})
        self.assertEqual(rt.verify_calls, 0)
        self.assertEqual(len(rt.commit_calls), 0)
        self.assertIs(mgr._leases.get(did), lease)
        self.assertEqual(lease.submit_attempts, 0)
        self.assertIsNone(lease.pending_verify_result)

    def test_r19_p1_candidate_binding_nested_teamup_and_gitignored_no_false_drift(self) -> None:
        candidates = ["src/.teamup/item.py", "src/app.py"]
        rt = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(
                ok=True, changed_paths=list(candidates),
            ),
        )
        mgr, proj_id = self._make_r19_fake_manager("cand", rt)
        did, lease, wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r19-cand",
            paths=["src/**"],
            files={
                "src/.teamup/item.py": "t = 1\n",
                "src/app.py": "x = 1\n",
                "src/coverage/report.txt": "r1\n",
            },
        )
        state = {"after_verify": False, "injected": False}

        def _verify_handler(_handle: object, _commands: object, _kwargs: object) -> None:
            state["after_verify"] = True

        rt.verify_handler = _verify_handler
        orig_drain = mgr._query_dispatch_drain_held

        def _drain_freeze(d_id: str) -> bool | None:
            if d_id == did and state["after_verify"] and not state["injected"]:
                state["injected"] = True
                return None
            return orig_drain(d_id)

        with mock.patch.object(mgr, "_query_dispatch_drain_held", side_effect=_drain_freeze):
            with self.assertRaises(StoreError) as cm:
                mgr.submit(did, role="geminiweb", summary="freeze pending", passed=True)
        self.assertEqual(cm.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm.exception.status, 503)
        self.assertTrue(bool((cm.exception.details or {}).get("attemptCommitted")))
        pending = lease.pending_verify_result
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending.get("verified_candidate_paths"), sorted(candidates))
        blob_snapshot = pending.get("verified_blob_hashes")
        self.assertIsInstance(blob_snapshot, dict)
        assert isinstance(blob_snapshot, dict)
        self.assertEqual(set(blob_snapshot), set(candidates))
        self.assertNotIn("src/coverage/report.txt", blob_snapshot)

        # Gitignored report changes while replaying must NOT be treated as drift.
        (wt / "src" / "coverage" / "report.txt").write_text("r2 changed\n", encoding="utf-8")
        res = mgr.submit(did, role="geminiweb", summary="replay ignores report", passed=True)
        self.assertTrue(res.get("accepted"))
        self.assertTrue(res.get("settled"))
        self.assertEqual(len(rt.commit_calls), 1)
        expected_hashes = rt.commit_calls[0]["kwargs"].get("expected_blob_hashes")
        self.assertIsInstance(expected_hashes, dict)
        assert isinstance(expected_hashes, dict)
        self.assertEqual(set(expected_hashes), set(candidates))
        self.assertNotIn("src/coverage/report.txt", expected_hashes)

        # Nested .teamup candidate changes MUST be included and rejected as drift.
        rt_drift = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(
                ok=True, changed_paths=list(candidates),
            ),
        )
        mgr_drift, proj_drift = self._make_r19_fake_manager("cand-drift", rt_drift)

        def _mutate_nested(handle: WorktreeHandle, _commands: object, _kwargs: object) -> None:
            (handle.worktree_dir / "src" / ".teamup" / "item.py").write_text("t = 2\n", encoding="utf-8")

        rt_drift.verify_handler = _mutate_nested
        did_drift, lease_drift, _wt_drift = self._claim_r19_card(
            mgr_drift,
            proj_drift,
            "card-r19-cand-drift",
            paths=["src/**"],
            files={
                "src/.teamup/item.py": "t = 1\n",
                "src/app.py": "x = 1\n",
            },
        )
        with self.assertRaises(StoreError) as cm_drift:
            mgr_drift.submit(did_drift, role="geminiweb", summary="nested drift", passed=True)
        self.assertEqual(cm_drift.exception.code, "mcp_verify_content_drift")
        self.assertEqual(cm_drift.exception.status, 409)
        self.assertEqual(dict(cm_drift.exception.details or {}), {"attemptCommitted": True})
        self.assertEqual(len(rt_drift.commit_calls), 0)
        self.assertIsNone(lease_drift.pending_verify_result)

    def test_r19_p1_hold_and_drift_preserves_frozen_worktree(self) -> None:
        for max_attempts in (1, 3):
            tag = f"r19-hold-{max_attempts}"
            card_id = f"card-{tag}"
            mgr, did, lease, wt, runner = self._prepare_pending_ok_replay(
                tag,
                card_id,
                max_attempts=max_attempts,
                usage_in=100,
                summary="original summary",
            )
            card_file = wt / f"{card_id}.py"
            card_file.write_text("x = 2\n", encoding="utf-8")
            state = {"drift_checked": False}
            orig_check = mgr.runtime.check_scoped_changes

            def _check(handle: object, paths: list[str], _orig=orig_check, _state=state):
                res = _orig(handle, paths)
                _state["drift_checked"] = True
                return res

            orig_drain = mgr._query_dispatch_drain_held

            def _drain(d_id: str, _orig=orig_drain, _state=state) -> bool:
                if _state["drift_checked"]:
                    return True
                return bool(_orig(d_id))

            with (
                mock.patch.object(mgr.runtime, "check_scoped_changes", side_effect=_check),
                mock.patch.object(mgr, "_query_dispatch_drain_held", side_effect=_drain),
                mock.patch.object(
                    mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes,
                ) as commit_spy,
            ):
                res = mgr.submit(
                    did,
                    role="geminiweb",
                    summary="hold drift",
                    passed=True,
                    usage=self._r18_usage_payload(200),
                )
            self.assertFalse(res.get("accepted"))
            self.assertFalse(res.get("retryInPlace", False))
            self.assertTrue(res.get("settled"))
            self.assertEqual(res.get("reasonCode"), "orphan_process_drain_unverified")
            self.assertEqual(commit_spy.call_count, 0)
            self.assertIsNone(lease.pending_verify_result)
            self.assertTrue(wt.exists())
            self.assertTrue(card_file.exists())
            self.assertEqual(card_file.read_text(encoding="utf-8"), "x = 2\n")
            row = self._r18_dispatch_row(did)
            self.assertEqual(str(row["status"]), "failed")
            self.assertEqual(str(row["reason_code"]), "orphan_process_drain_unverified")

    def test_r19_p1_slow_scan_exhausts_lease_runner_zero(self) -> None:
        from teamupd import mcp_bridge as mcp_bridge_module

        mgr, proj_id = self._make_isolated_verify_manager(
            "r19-slow-scan",
            verify_total_timeout_sec=5.0,
        )
        did = self._claim_verify_card(mgr, proj_id, "card-r19-slow")
        lease = mgr._leases[did]
        now = time.time()
        cap = now + 0.80
        lease.created_at = cap - _LEASE_EXTEND_CAP_SEC
        lease.lease_expires_at = cap - 0.05
        orig_fp = mcp_bridge_module._fingerprint_scoped_worktree

        def _slow_fp(*args: object, **kwargs: object) -> str:
            time.sleep(0.95)
            return orig_fp(*args, **kwargs)  # type: ignore[arg-type]

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        with (
            mock.patch.object(mcp_bridge_module, "_fingerprint_scoped_worktree", side_effect=_slow_fp),
            mock.patch.object(
                mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes,
            ) as commit_spy,
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner_mock,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            with self.assertRaises(StoreError) as cm:
                mgr.submit(did, role="geminiweb", summary="slow scan", passed=True)
        self.assertEqual(cm.exception.code, "mcp_lease_expired")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(runner_mock.call_count, 0)
        self.assertEqual(commit_spy.call_count, 0)
        self.assertNotIn(did, mgr._leases)
        row = self._r18_dispatch_row(did)
        self.assertEqual(str(row["status"]), "failed")
        self.assertEqual(str(row["reason_code"]), "headless_timed_out")

    def test_r19_p2_expected_blob_hashes_passed_and_commit_drift_routes_reject(self) -> None:
        captured: dict[str, object] = {}

        def _commit_ok(handle: object, paths: list[str], message: str, kwargs: dict[str, object]):
            del handle, message
            captured.update(kwargs)
            return ScopedDiffResult(ok=True, commit_sha="c" * 40, changed_paths=list(paths))

        rt = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            commit_handler=_commit_ok,
        )
        mgr, proj_id = self._make_r19_fake_manager("blob-pass", rt)
        did, lease, wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r19-blob-pass",
            paths=["app.py"],
            files={"app.py": b"x = 2\r\n"},
        )
        self._require_git_or_skip()
        import subprocess as _sp
        _sp.run(["git", "-C", str(wt), "init", "-q"], check=True)
        _sp.run(["git", "-C", str(wt), "config", "core.autocrlf", "true"], check=True)
        raw = (wt / "app.py").read_bytes()
        res = mgr.submit(did, role="geminiweb", summary="pass expected blobs", passed=True)
        self.assertTrue(res.get("accepted"))
        expected_hashes = captured.get("expected_blob_hashes")
        self.assertIsInstance(expected_hashes, dict)
        assert isinstance(expected_hashes, dict)
        lf = raw.replace(b"\r\n", b"\n")
        want = {
            hashlib.sha1(f"blob {len(lf)}\0".encode("ascii") + lf).hexdigest(),
        }
        self.assertEqual(expected_hashes.get("app.py"), want)
        self.assertIsNone(lease.pending_verify_result)

        rt_drift = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            commit_handler=lambda _h, paths, _m, _k: ScopedDiffResult(
                ok=False,
                changed_paths=list(paths),
                reason_code="mcp_verify_content_drift",
            ),
        )
        mgr_drift, proj_drift = self._make_r19_fake_manager("blob-drift", rt_drift)
        did_drift, lease_drift, _wt_drift = self._claim_r19_card(
            mgr_drift,
            proj_drift,
            "card-r19-blob-drift",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        with self.assertRaises(StoreError) as cm:
            mgr_drift.submit(did_drift, role="geminiweb", summary="commit drift", passed=True)
        self.assertEqual(cm.exception.code, "mcp_verify_content_drift")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(dict(cm.exception.details or {}), {"attemptCommitted": True})
        self.assertEqual(len(rt_drift.commit_calls), 1)
        self.assertIsNone(lease_drift.pending_verify_result)
        self.assertIs(mgr_drift._leases.get(did_drift), lease_drift)

    def test_r19_p2_save_at_stage_runtime_rejects_staged_blob_drift_and_resets(self) -> None:
        if not shutil.which("git") and not Path(r"C:\Program Files\Git\cmd\git.exe").is_file():
            self.skipTest("git executable unavailable")
        repo = self.root / "r19-save-at-stage"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "-m", "init",
        )
        (repo / "app.py").write_bytes(b"x = 1\r\n")
        (repo / "old.py").write_bytes(b"y = 1\n")
        runtime_run_git(repo, "add", "--", "app.py", "old.py")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "app.py").write_bytes(b"x = 2\r\n")
        (repo / "old.py").unlink()
        expected_hashes: dict[str, set[str]] = {}
        _fingerprint_scoped_worktree(
            str(repo),
            ["app.py", "old.py"],
            blob_hashes_out=expected_hashes,
            attempt_committed=True,
        )
        self.assertEqual(expected_hashes["old.py"], {"<deleted>"})

        # Simulate the worker saving app.py again after verification snapshot, right at commit stage.
        (repo / "app.py").write_bytes(b"x = 3\r\n")
        runtime = LocalWorktreeRuntime()
        handle = WorktreeHandle(
            repo_path=repo,
            worktree_dir=repo,
            branch_name="r19-save-stage",
            base_commit=base,
            effective_base=base,
            linked_mounts=[],
        )
        drift_res = runtime.commit_scoped_changes(
            handle,
            ["app.py", "old.py"],
            "r19 save at stage",
            expected_blob_hashes=expected_hashes,
        )
        self.assertFalse(drift_res.ok)
        self.assertEqual(drift_res.reason_code, "mcp_verify_content_drift")
        self.assertEqual(sorted(drift_res.changed_paths), ["app.py", "old.py"])
        self.assertEqual(runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)
        self.assertEqual(
            runtime_run_git(repo, "diff", "--cached", "--quiet", check=False).returncode,
            0,
        )

        (repo / "app.py").write_bytes(b"x = 2\r\n")
        ok_res = runtime.commit_scoped_changes(
            handle,
            ["app.py", "old.py"],
            "r19 save at stage",
            expected_blob_hashes=expected_hashes,
        )
        self.assertTrue(ok_res.ok, ok_res.reason_code)
        self.assertTrue(ok_res.commit_sha)
        self.assertNotEqual(ok_res.commit_sha, base)
        self.assertEqual(sorted(ok_res.changed_paths), ["app.py", "old.py"])

    def _require_git_or_skip(self) -> None:
        if not shutil.which("git") and not Path(r"C:\Program Files\Git\cmd\git.exe").is_file():
            self.skipTest("git executable unavailable")

    def test_r20_p1_snapshot_verify_tamper_deleted_and_recovery(self) -> None:
        root = self.root / "r20-snap"
        root.mkdir()
        (root / "app.py").write_text("x = 1\n", encoding="utf-8")
        (root / "pkg").mkdir()
        (root / "pkg" / "child.py").write_text("y = 2\n", encoding="utf-8")
        cmd = [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}]
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        good_sha = hashlib.sha256((root / "app.py").read_bytes()).hexdigest()
        runner = mock.MagicMock(return_value=HeadlessProcessResult("exited", 0, b"ok", b""))
        with (
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process", runner),
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
        ):
            res_bad = run_isolated_docker_verification(
                root,
                cmd,
                [],
                semaphore=threading.BoundedSemaphore(1),
                expected_snapshot_files={"app.py": "0" * 64},
            )
            self.assertFalse(res_bad.ok)
            self.assertEqual(res_bad.reason_code, "mcp_verify_content_drift")
            self.assertEqual(res_bad.passed_count, 0)
            self.assertEqual(res_bad.total_count, 1)
            self.assertIsInstance(res_bad.failure, dict)
            self.assertEqual(res_bad.failure.get("checkName"), "isolated-snapshot-verify")
            self.assertIsNone(res_bad.failure.get("exitCode"))
            self.assertTrue(str(res_bad.failure.get("outputPreview") or ""))
            self.assertEqual(runner.call_count, 0)

            res_del = run_isolated_docker_verification(
                root,
                cmd,
                [],
                semaphore=threading.BoundedSemaphore(1),
                expected_snapshot_files={"app.py": "<deleted>"},
            )
            self.assertFalse(res_del.ok)
            self.assertEqual(res_del.reason_code, "mcp_verify_content_drift")
            self.assertEqual(runner.call_count, 0)

            res_dir_expected = run_isolated_docker_verification(
                root,
                cmd,
                [],
                semaphore=threading.BoundedSemaphore(1),
                expected_snapshot_files={"pkg": "a" * 64},
            )
            self.assertFalse(res_dir_expected.ok)
            self.assertEqual(res_dir_expected.reason_code, "mcp_verify_content_drift")
            self.assertEqual(runner.call_count, 0)

            res_dir = run_isolated_docker_verification(
                root,
                cmd,
                [],
                semaphore=threading.BoundedSemaphore(1),
                expected_snapshot_files={"pkg": "<deleted>", "app.py": good_sha},
            )
            self.assertTrue(res_dir.ok, res_dir.reason_code)
            self.assertEqual(runner.call_count, 1)

            orig_seal = seal_worktree_snapshot

            def _tamper_seal(worktree_dir: Path, snapshot_dir: Path, **kwargs: object):
                result = orig_seal(worktree_dir, snapshot_dir, **kwargs)  # type: ignore[arg-type]
                (snapshot_dir / "app.py").write_text("x = 9\n", encoding="utf-8")
                return result

            with mock.patch("teamupd.docker_verify.seal_worktree_snapshot", side_effect=_tamper_seal):
                res_tamper = run_isolated_docker_verification(
                    root,
                    cmd,
                    [],
                    semaphore=threading.BoundedSemaphore(1),
                    expected_snapshot_files={"app.py": good_sha},
                )
            self.assertFalse(res_tamper.ok)
            self.assertEqual(res_tamper.reason_code, "mcp_verify_content_drift")
            self.assertEqual(runner.call_count, 1)

            res_recover = run_isolated_docker_verification(
                root,
                cmd,
                [],
                semaphore=threading.BoundedSemaphore(1),
                expected_snapshot_files={"app.py": good_sha},
            )
            self.assertTrue(res_recover.ok, res_recover.reason_code)
            self.assertEqual(runner.call_count, 2)

    def test_r20_p1_submit_routes_snapshot_drift_to_reject_and_recovers(self) -> None:
        rt = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
        )
        mgr, proj_id = self._make_r19_fake_manager("r20-snap-submit", rt)
        did, lease, wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r20-snap-submit",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        expected_sha = hashlib.sha256((wt / "app.py").read_bytes()).hexdigest()
        drift_result = VerifyResult(
            ok=False,
            passed_count=0,
            total_count=1,
            reason_code="mcp_verify_content_drift",
            failure={
                "checkName": "isolated-snapshot-verify",
                "exitCode": None,
                "outputPreview": "snapshot hash mismatch: app.py",
            },
        )
        calls = {"n": 0}

        def _verify_handler(_handle: object, _commands: object, kwargs: object) -> object:
            calls["n"] += 1
            self.assertIn("expected_snapshot_files", kwargs)  # type: ignore[operator]
            snap = kwargs["expected_snapshot_files"]  # type: ignore[index]
            self.assertEqual(snap.get("app.py"), expected_sha)
            if calls["n"] == 1:
                return drift_result
            return None

        rt.verify_handler = _verify_handler
        with self.assertRaises(StoreError) as cm:
            mgr.submit(did, role="geminiweb", summary="snapshot drift", passed=True)
        self.assertEqual(cm.exception.code, "mcp_verify_content_drift")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(dict(cm.exception.details or {}), {"attemptCommitted": True})
        self.assertEqual(len(rt.commit_calls), 0)
        self.assertEqual(lease.submit_attempts, 1)
        self.assertIsNone(lease.pending_verify_result)

        res = mgr.submit(did, role="geminiweb", summary="snapshot recovered", passed=True)
        self.assertTrue(res.get("accepted"))
        self.assertEqual(len(rt.commit_calls), 1)

    def test_r20_p1_late_freeze_before_commit_no_commit_no_tree_delete(self) -> None:
        from teamupd import mcp_bridge as mb

        rt = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
        )
        mgr, proj_id = self._make_r19_fake_manager("r20-late", rt)
        did, lease, wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r20-late",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        orig_fp = mb._fingerprint_scoped_worktree
        orig_drain = mgr._query_dispatch_drain_held
        state = {"fp_calls": 0, "hold": False}

        def _fp(*args: object, **kwargs: object) -> str:
            res = orig_fp(*args, **kwargs)  # type: ignore[arg-type]
            state["fp_calls"] += 1
            if state["fp_calls"] >= 2:
                state["hold"] = True
            return res

        def _drain(d_id: str) -> bool | None:
            if d_id == did and state["hold"]:
                return True
            return orig_drain(d_id)

        with (
            mock.patch.object(mb, "_fingerprint_scoped_worktree", side_effect=_fp),
            mock.patch.object(mgr, "_query_dispatch_drain_held", side_effect=_drain),
            mock.patch.object(rt, "cleanup_worktree", wraps=rt.cleanup_worktree) as cleanup_spy,
        ):
            res = mgr.submit(
                did,
                role="geminiweb",
                summary="late freeze",
                passed=True,
                usage=self._r18_usage_payload(100),
            )
        self.assertFalse(res.get("accepted"))
        self.assertFalse(res.get("retryInPlace", False))
        self.assertTrue(res.get("settled"))
        self.assertEqual(res.get("reasonCode"), "orphan_process_drain_unverified")
        self.assertEqual(len(rt.commit_calls), 0)
        self.assertEqual(cleanup_spy.call_count, 0)
        self.assertTrue(wt.exists())
        self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "x = 1\n")
        self.assertIsNone(lease.pending_verify_result)
        row = self._r18_dispatch_row(did)
        self.assertEqual(str(row["status"]), "failed")
        self.assertEqual(str(row["reason_code"]), "orphan_process_drain_unverified")
        self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 100)])

    def test_r20_p1_pre_verify_freeze_preserves_usage_snapshot_mcp_submit_1(self) -> None:
        from teamupd import mcp_bridge as mb

        mgr, proj_id = self._make_isolated_verify_manager("r20-prefreeze", verify_total_timeout_sec=5.0)
        did = self._claim_verify_card(mgr, proj_id, "card-r20-prefreeze")
        lease = mgr._leases[did]
        wt = Path(str(lease.handle.worktree_dir))
        orig_fp = mb._fingerprint_scoped_worktree
        orig_drain = mgr._query_dispatch_drain_held
        state = {"hold": False}

        def _fp(*args: object, **kwargs: object) -> str:
            res = orig_fp(*args, **kwargs)  # type: ignore[arg-type]
            state["hold"] = True
            return res

        def _drain(d_id: str) -> bool | None:
            if d_id == did and state["hold"]:
                return True
            return orig_drain(d_id)

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        with (
            mock.patch.object(mb, "_fingerprint_scoped_worktree", side_effect=_fp),
            mock.patch.object(mgr, "_query_dispatch_drain_held", side_effect=_drain),
            mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
            mock.patch("teamupd.docker_verify.run_headless_process") as runner,
            mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            mock.patch.object(mgr.runtime, "commit_scoped_changes", wraps=mgr.runtime.commit_scoped_changes) as commit_spy,
        ):
            with self.assertRaises(StoreError) as cm:
                mgr.submit(
                    did,
                    role="geminiweb",
                    summary="pre verify freeze",
                    passed=True,
                    model="model-prefreeze",
                    usage=self._r18_usage_payload(100),
                )
        self.assertEqual(cm.exception.code, "orphan_process_drain_unverified")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(runner.call_count, 0)
        self.assertEqual(commit_spy.call_count, 0)
        self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 100)])
        row = self._r18_dispatch_row(did)
        self.assertEqual(str(row["status"]), "failed")
        self.assertEqual(str(row["reason_code"]), "orphan_process_drain_unverified")
        self.assertTrue(wt.exists())
        self.assertNotIn(did, mgr._leases)

    def test_r20_p1_settlement_cleanup_rechecks_drain_held_true_or_none(self) -> None:
        for idx, state in enumerate((True, None)):
            rt = _R19FakeRuntime(
                changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            )
            mgr, proj_id = self._make_r19_fake_manager(f"r20-settle-{idx}", rt)
            did, lease, wt = self._claim_r19_card(
                mgr,
                proj_id,
                f"card-r20-settle-{idx}",
                paths=["app.py"],
                files={"app.py": "x = 1\n"},
            )
            with (
                mock.patch.object(mgr, "_query_dispatch_drain_held", return_value=state),
                mock.patch.object(rt, "cleanup_worktree", wraps=rt.cleanup_worktree) as cleanup_spy,
            ):
                mgr._persist_settlement(
                    did,
                    passed=False,
                    reason_code="headless_cli_failed",
                    summary="late hold cleanup guard",
                    lease=lease,
                    cleanup_worktree=True,
                    usage_snapshot=None,
                )
            self.assertEqual(cleanup_spy.call_count, 0)
            self.assertTrue(wt.exists())
            self.assertTrue((wt / "app.py").exists())

        rt_ok = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
        )
        mgr_ok, proj_ok = self._make_r19_fake_manager("r20-settle-clear", rt_ok)
        did_ok, lease_ok, wt_ok = self._claim_r19_card(
            mgr_ok,
            proj_ok,
            "card-r20-settle-clear",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        with (
            mock.patch.object(mgr_ok, "_query_dispatch_drain_held", return_value=False),
            mock.patch.object(rt_ok, "cleanup_worktree", wraps=rt_ok.cleanup_worktree) as cleanup_ok,
        ):
            mgr_ok._persist_settlement(
                did_ok,
                passed=False,
                reason_code="headless_cli_failed",
                summary="clear cleanup",
                lease=lease_ok,
                cleanup_worktree=True,
                usage_snapshot=None,
            )
        self.assertEqual(cleanup_ok.call_count, 1)
        self.assertFalse(wt_ok.exists())

    def test_r20_p2_eol_crlf_and_snapshot_sha256(self) -> None:
        self._require_git_or_skip()
        repo = self.root / "r20-eol"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        (repo / ".gitattributes").write_text(
            "*.crlf text eol=crlf\nauto.txt text=auto eol=crlf\nraw.bin -text\n",
            encoding="utf-8",
        )
        (repo / "a.crlf").write_bytes(b"x = 1\r\n")
        (repo / "auto.txt").write_bytes(b"y = 1\r\n")
        (repo / "raw.bin").write_bytes(b"z = 1\r\n")

        self.assertTrue(_git_allows_crlf_normalization(str(repo), "a.crlf"))
        self.assertTrue(_git_allows_crlf_normalization(str(repo), "auto.txt"))
        self.assertFalse(_git_allows_crlf_normalization(str(repo), "raw.bin"))

        raw = b"x = 1\r\n"
        lf = b"x = 1\n"
        expected_lf_oid = hashlib.sha1(f"blob {len(lf)}\0".encode("ascii") + lf).hexdigest()
        self.assertEqual(_git_hash_object_bytes(str(repo), "a.crlf", raw), expected_lf_oid)

        blobs: dict[str, set[str]] = {}
        snaps: dict[str, str] = {}
        _fingerprint_scoped_worktree(
            str(repo),
            ["a.crlf", "missing.py"],
            blob_hashes_out=blobs,
            snapshot_hashes_out=snaps,
        )
        self.assertEqual(blobs["a.crlf"], {expected_lf_oid})
        self.assertEqual(snaps["a.crlf"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(blobs["missing.py"], {"<deleted>"})
        self.assertEqual(snaps["missing.py"], "<deleted>")

        auto_blobs: dict[str, set[str]] = {}
        _fingerprint_scoped_worktree(str(repo), ["auto.txt"], blob_hashes_out=auto_blobs)
        auto_lf = b"y = 1\n"
        self.assertEqual(
            auto_blobs["auto.txt"],
            {hashlib.sha1(f"blob {len(auto_lf)}\0".encode("ascii") + auto_lf).hexdigest()},
        )

        raw_blobs: dict[str, set[str]] = {}
        _fingerprint_scoped_worktree(str(repo), ["raw.bin"], blob_hashes_out=raw_blobs)
        raw_b = b"z = 1\r\n"
        self.assertEqual(
            raw_blobs["raw.bin"],
            {hashlib.sha1(f"blob {len(raw_b)}\0".encode("ascii") + raw_b).hexdigest()},
        )

    def test_r20_p2_file_replaced_by_directory_records_deleted_without_walk(self) -> None:
        wt = self.root / "r20-replace"
        (wt / "app.py").mkdir(parents=True)
        child = wt / "app.py" / "child.py"
        child.write_text("x = 1\n", encoding="utf-8")
        blobs: dict[str, set[str]] = {}
        snaps: dict[str, str] = {}
        modes: dict[str, str] = {}
        fp1 = _fingerprint_scoped_worktree(
            str(wt),
            ["app.py"],
            blob_hashes_out=blobs,
            snapshot_hashes_out=snaps,
            modes_out=modes,
            from_git_candidates=True,
            eff_base="a" * 40,
        )
        self.assertEqual(blobs["app.py"], {"<deleted>"})
        self.assertEqual(snaps["app.py"], "<deleted>")
        self.assertEqual(modes, {})
        child.write_text("x = 2\n", encoding="utf-8")
        fp2 = _fingerprint_scoped_worktree(str(wt), ["app.py"], from_git_candidates=True)
        self.assertEqual(fp1, fp2)
        fp_walk_1 = _fingerprint_scoped_worktree(str(wt), ["app.py"])
        child.write_text("x = 3\n", encoding="utf-8")
        self.assertNotEqual(fp_walk_1, _fingerprint_scoped_worktree(str(wt), ["app.py"]))

    def test_r20_p2_modes_100644_100755_binding_and_drift(self) -> None:
        self._require_git_or_skip()
        repo = self.root / "r20-modes"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.filemode", "false")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        runtime_run_git(repo, "add", "--", "app.py")
        runtime_run_git(repo, "update-index", "--chmod=+x", "--", "app.py")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertIn("100755", runtime_run_git(repo, "ls-tree", base, "--", "app.py").stdout)

        (repo / "new.py").write_text("n = 1\n", encoding="utf-8")
        modes_new: dict[str, str] = {}
        _fingerprint_scoped_worktree(str(repo), ["new.py"], modes_out=modes_new, eff_base=base)
        self.assertEqual(modes_new.get("new.py"), "100644")
        (repo / "new.py").unlink()

        modes: dict[str, str] = {}
        _fingerprint_scoped_worktree(str(repo), ["app.py"], modes_out=modes, eff_base=base)
        self.assertEqual(modes.get("app.py"), "100755")

        runtime_run_git(repo, "config", "core.filemode", "true")
        base_path = os.path.abspath(str(repo / "app.py"))
        orig_lstat = os.lstat

        class _ExecStat:
            def __init__(self, raw: os.stat_result) -> None:
                self._raw = raw
                self.st_mode = raw.st_mode | 0o111

            def __getattr__(self, name: str) -> object:
                return getattr(self._raw, name)

        def _fake_lstat(path: object, *args: object, **kwargs: object) -> object:
            st = orig_lstat(path, *args, **kwargs)  # type: ignore[arg-type]
            try:
                if os.path.abspath(os.fspath(path)) == base_path:  # type: ignore[arg-type]
                    return _ExecStat(st)
            except Exception:
                pass
            return st

        with mock.patch("teamupd.mcp_bridge.os.lstat", side_effect=_fake_lstat):
            modes_exec: dict[str, str] = {}
            _fingerprint_scoped_worktree(str(repo), ["app.py"], modes_out=modes_exec, eff_base=base)
        self.assertEqual(modes_exec.get("app.py"), "100755")
        runtime_run_git(repo, "config", "core.filemode", "false")

        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        expected_hashes: dict[str, set[str]] = {}
        _fingerprint_scoped_worktree(str(repo), ["app.py"], blob_hashes_out=expected_hashes, eff_base=base)
        runtime = LocalWorktreeRuntime()
        handle = WorktreeHandle(
            repo_path=repo,
            worktree_dir=repo,
            branch_name="r20-modes",
            base_commit=base,
            effective_base=base,
            linked_mounts=[],
        )
        drift_res = runtime.commit_scoped_changes(
            handle,
            ["app.py"],
            "r20 mode drift",
            expected_blob_hashes=expected_hashes,
            expected_modes={"app.py": "100644"},
        )
        self.assertFalse(drift_res.ok)
        self.assertEqual(drift_res.reason_code, "mcp_verify_content_drift")
        self.assertEqual(runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)
        self.assertEqual(runtime_run_git(repo, "diff", "--cached", "--quiet", check=False).returncode, 0)

        ok_res = runtime.commit_scoped_changes(
            handle,
            ["app.py"],
            "r20 mode ok",
            expected_blob_hashes=expected_hashes,
            expected_modes={"app.py": "100755"},
        )
        self.assertTrue(ok_res.ok, ok_res.reason_code)
        self.assertIn(
            "100755",
            runtime_run_git(repo, "ls-tree", "HEAD", "--", "app.py").stdout,
        )

    def test_r20_p2_sha256_repo_blob_binding_and_commit(self) -> None:
        self._require_git_or_skip()
        repo = self.root / "r20-sha256"
        repo.mkdir()
        runtime_run_git(repo, "init", "--object-format=sha256")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "-m", "init",
        )
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        runtime_run_git(repo, "add", "--", "app.py")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(len(base), 64)
        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        expected_hashes: dict[str, set[str]] = {}
        swaps: dict[str, str] = {}
        _fingerprint_scoped_worktree(
            str(repo),
            ["app.py"],
            blob_hashes_out=expected_hashes,
            snapshot_hashes_out=swaps,
        )
        self.assertEqual(len(next(iter(expected_hashes["app.py"]))), 64)
        self.assertEqual(
            swaps["app.py"],
            hashlib.sha256((repo / "app.py").read_bytes()).hexdigest(),
        )
        runtime = LocalWorktreeRuntime()
        handle = WorktreeHandle(
            repo_path=repo,
            worktree_dir=repo,
            branch_name="r20-sha256",
            base_commit=base,
            effective_base=base,
            linked_mounts=[],
        )
        full_oid = next(iter(expected_hashes["app.py"]))
        prefix_res = runtime.commit_scoped_changes(
            handle,
            ["app.py"],
            "r20 sha256 prefix",
            expected_blob_hashes={"app.py": {full_oid[:40]}},
        )
        self.assertFalse(prefix_res.ok)
        self.assertEqual(prefix_res.reason_code, "mcp_verify_content_drift")
        self.assertEqual(runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)
        ok_res = runtime.commit_scoped_changes(
            handle,
            ["app.py"],
            "r20 sha256 ok",
            expected_blob_hashes=expected_hashes,
        )
        self.assertTrue(ok_res.ok, ok_res.reason_code)
        self.assertEqual(len(ok_res.commit_sha), 64)

    def test_r20_p2_drift_restores_mounts_and_reports_restore_failure(self) -> None:
        self._require_git_or_skip()
        repo = self.root / "r20-mounts"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "-m", "init",
        )
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        runtime_run_git(repo, "add", "--", "app.py")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        target = self.root / "r20-mount-target"
        target.mkdir()
        (target / "shared.txt").write_text("shared\n", encoding="utf-8")
        mount = repo / "mnt"
        self.assertTrue(LocalWorktreeRuntime._link_directory(target, mount))
        try:
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            expected_hashes: dict[str, set[str]] = {}
            _fingerprint_scoped_worktree(str(repo), ["app.py"], blob_hashes_out=expected_hashes)
            (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
            runtime = LocalWorktreeRuntime()
            handle = WorktreeHandle(
                repo_path=repo,
                worktree_dir=repo,
                branch_name="r20-mounts",
                base_commit=base,
                effective_base=base,
                linked_mounts=["mnt"],
            )
            drift_res = runtime.commit_scoped_changes(
                handle,
                ["app.py"],
                "r20 mount drift",
                expected_blob_hashes=expected_hashes,
            )
            self.assertFalse(drift_res.ok)
            self.assertEqual(drift_res.reason_code, "mcp_verify_content_drift")
            self.assertEqual(runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)
            self.assertEqual(runtime_run_git(repo, "diff", "--cached", "--quiet", check=False).returncode, 0)
            self.assertTrue(os.path.lexists(mount))
            self.assertEqual((mount / "shared.txt").read_text(encoding="utf-8"), "shared\n")

            (repo / "app.py").write_text("x = 4\n", encoding="utf-8")
            with mock.patch.object(LocalWorktreeRuntime, "_link_directory", return_value=False):
                restore_fail = runtime.commit_scoped_changes(
                    handle,
                    ["app.py"],
                    "r20 mount restore fail",
                    expected_blob_hashes=expected_hashes,
                )
            self.assertFalse(restore_fail.ok)
            self.assertEqual(restore_fail.reason_code, "mcp_verify_mount_restore_failed")
            self.assertEqual(runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip(), base)
            self.assertEqual(runtime_run_git(repo, "diff", "--cached", "--quiet", check=False).returncode, 0)
        finally:
            if os.path.lexists(mount):
                LocalWorktreeRuntime._unlink_mount(mount)

    def test_r20_p2_commit_mount_restore_failed_settles_failure(self) -> None:
        rt = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            commit_handler=lambda _h, paths, _m, _k: ScopedDiffResult(
                ok=False,
                changed_paths=list(paths),
                reason_code="mcp_verify_mount_restore_failed",
            ),
        )
        mgr, proj_id = self._make_r19_fake_manager("r20-mount-settle", rt)
        did, _lease, wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r20-mount-settle",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        res = mgr.submit(did, role="geminiweb", summary="mount restore failed", passed=True)
        self.assertFalse(res.get("accepted"))
        self.assertFalse(res.get("retryInPlace", False))
        self.assertTrue(res.get("settled"))
        self.assertEqual(res.get("reasonCode"), "mcp_verify_mount_restore_failed")
        self.assertTrue(wt.exists(), "worktree must remain frozen when mount restore fails")
        row = self._r18_dispatch_row(did)
        self.assertEqual(str(row["status"]), "failed")
        self.assertEqual(str(row["reason_code"]), "mcp_verify_mount_restore_failed")

    def test_r21_p1_1_snapshot_baseline_integrity_rejects_modified_and_extra_files(self) -> None:
        self._require_git_or_skip()
        repo = self.root / "r21-baseline-repo"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "base.py").write_text("b = 1\n", encoding="utf-8")
        runtime_run_git(repo, "add", "--", "app.py", "base.py")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base_sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()

        rt = LocalWorktreeRuntime()
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=rt,
            data_root=self.root / "r21-p1-1-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=rt,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r21-p1-1-data",
        )
        self.store.create_project(name="ProjR21P11", workspace_path=str(repo), project_id="proj-r21-p11")
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        # (1) Untouched baseline file tampered during snapshot sealing then restored -> reject mcp_verify_content_drift.
        self.store.create_run(
            project_id="proj-r21-p11",
            title="R21BaselineTamper",
            base_commit=base_sha,
            cards=[
                {
                    "cardId": "card-tamper",
                    "title": "Tamper Base Card",
                    "paths": ["app.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        with mock.patch.object(rt, "is_isolated_verify_ready", return_value=(True, "")):
            claimed = mgr.claim_next("geminiweb")
            self.assertTrue(claimed["claimed"])
            did = str(claimed["card"]["dispatchId"])
            wt = Path(str(claimed["card"]["worktreePath"]))
            mgr.edit_workspace_file(did, role="geminiweb", path="app.py", mode="write", content="x = 2\n")

            orig_seal = seal_worktree_snapshot

            def _tamper_base_seal(worktree_dir: Path, snapshot_dir: Path, **kwargs: object) -> dict[str, int]:
                base_file = Path(worktree_dir) / "base.py"
                base_file.write_text("b = 2\n", encoding="utf-8")
                try:
                    return orig_seal(worktree_dir, snapshot_dir, **kwargs)  # type: ignore[arg-type]
                finally:
                    base_file.write_text("b = 1\n", encoding="utf-8")

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.seal_worktree_snapshot", side_effect=_tamper_base_seal),
                mock.patch("teamupd.docker_verify.run_headless_process") as runner,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                mock.patch.object(rt, "commit_scoped_changes", wraps=rt.commit_scoped_changes) as commit_spy,
            ):
                with self.assertRaises(StoreError) as cm_tamper:
                    mgr.submit(did, role="geminiweb", summary="tampered base", passed=True)
            self.assertEqual(cm_tamper.exception.code, "mcp_verify_content_drift")
            self.assertEqual(cm_tamper.exception.status, 409)
            self.assertEqual(runner.call_count, 0)
            self.assertEqual(commit_spy.call_count, 0)
            self.assertEqual((wt / "base.py").read_text(encoding="utf-8"), "b = 1\n")

            # (2) Control group: consistent baseline passes and commits.
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch(
                    "teamupd.docker_verify.run_headless_process",
                    return_value=HeadlessProcessResult("exited", 0, b"ok", b""),
                ) as runner_ok,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                res_ok = mgr.submit(did, role="geminiweb", summary="clean base", passed=True)
            self.assertTrue(res_ok.get("ok"))
            self.assertTrue(res_ok.get("accepted"))
            self.assertTrue(res_ok.get("settled"))
            self.assertEqual(runner_ok.call_count, 1)

        # Accept or cancel the first run so the next test run has no write-scope conflict.
        self.store.cancel_run(str(claimed["card"]["taskRef"]), runtime=rt, prune=False)

        # (3) Extra untracked file transiently injected during snapshot sealing -> reject mcp_verify_content_drift.
        self.store.create_run(
            project_id="proj-r21-p11",
            title="R21ExtraFile",
            base_commit=base_sha,
            cards=[
                {
                    "cardId": "card-extra",
                    "title": "Extra File Card",
                    "paths": ["app.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        with mock.patch.object(rt, "is_isolated_verify_ready", return_value=(True, "")):
            claimed2 = mgr.claim_next("geminiweb")
            self.assertTrue(claimed2["claimed"])
            did2 = str(claimed2["card"]["dispatchId"])
            mgr.edit_workspace_file(did2, role="geminiweb", path="app.py", mode="write", content="x = 3\n")

            def _inject_extra_seal(worktree_dir: Path, snapshot_dir: Path, **kwargs: object) -> dict[str, int]:
                extra_file = Path(worktree_dir) / "extra_untracked.py"
                extra_file.write_text("evil = 1\n", encoding="utf-8")
                try:
                    return orig_seal(worktree_dir, snapshot_dir, **kwargs)  # type: ignore[arg-type]
                finally:
                    extra_file.unlink(missing_ok=True)

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.seal_worktree_snapshot", side_effect=_inject_extra_seal),
                mock.patch("teamupd.docker_verify.run_headless_process") as runner_extra,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                mock.patch.object(rt, "commit_scoped_changes", wraps=rt.commit_scoped_changes) as commit_extra,
            ):
                with self.assertRaises(StoreError) as cm_extra:
                    mgr.submit(did2, role="geminiweb", summary="extra file", passed=True)
            self.assertEqual(cm_extra.exception.code, "mcp_verify_content_drift")
            self.assertEqual(cm_extra.exception.status, 409)
            self.assertEqual(runner_extra.call_count, 0)
            self.assertEqual(commit_extra.call_count, 0)

    def test_r21_p1_2_post_commit_drain_freeze_and_replay_idempotency(self) -> None:
        # Subtest A: drainHeld=True written before commit_scoped_changes returns -> freeze worktree & settle drain-held.
        did_holder: dict[str, str] = {}

        def _commit_with_late_drain(_h: WorktreeHandle, paths: list[str], _m: str, _k: dict[str, object]) -> ScopedDiffResult:
            self.store.mark_dispatch_runtime(
                did_holder["did"],
                proc_meta={"state": "cleanup_pending", "drainHeld": True},
            )
            return ScopedDiffResult(
                ok=True,
                commit_sha="d" * 40,
                changed_paths=list(paths),
                diff_stats={"files": len(paths), "added": 1, "deleted": 0},
            )

        rt_a = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            commit_handler=_commit_with_late_drain,
        )
        mgr_a, proj_a = self._make_r19_fake_manager("r21-postcommit-drain", rt_a)
        did_a, _lease_a, wt_a = self._claim_r19_card(
            mgr_a,
            proj_a,
            "card-r21-drain",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        did_holder["did"] = did_a
        with mock.patch.object(rt_a, "cleanup_worktree", wraps=rt_a.cleanup_worktree) as cleanup_a:
            res_a = mgr_a.submit(did_a, role="geminiweb", summary="late drain after commit", passed=True)
        self.assertFalse(res_a.get("accepted"))
        self.assertTrue(res_a.get("settled"))
        self.assertEqual(res_a.get("reasonCode"), "orphan_process_drain_unverified")
        self.assertEqual(cleanup_a.call_count, 0)
        self.assertTrue(wt_a.exists())
        row_a = self._r18_dispatch_row(did_a)
        self.assertEqual(str(row_a["status"]), "failed")
        self.assertEqual(str(row_a["reason_code"]), "orphan_process_drain_unverified")

        # Subtest B: transient 503 after commit -> retry replays settlement only, blocks edit & passed=False.
        commit_calls = {"n": 0}
        post_commit_fail = {"remaining": 1}

        def _commit_once(_h: WorktreeHandle, paths: list[str], _m: str, _k: dict[str, object]) -> ScopedDiffResult:
            commit_calls["n"] += 1
            return ScopedDiffResult(
                ok=True,
                commit_sha="e" * 40,
                changed_paths=list(paths),
                diff_stats={"files": len(paths), "added": 1, "deleted": 0},
            )

        rt_b = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            commit_handler=_commit_once,
        )
        mgr_b, proj_b = self._make_r19_fake_manager("r21-postcommit-replay", rt_b)
        did_b, lease_b, wt_b = self._claim_r19_card(
            mgr_b,
            proj_b,
            "card-r21-replay",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        orig_drain_held = self.store.is_dispatch_drain_held

        def _flaky_post_commit_drain(dispatch_id: str) -> bool:
            if dispatch_id == did_b and commit_calls["n"] >= 1 and post_commit_fail["remaining"] > 0:
                post_commit_fail["remaining"] -= 1
                raise sqlite3.OperationalError("database is locked")
            return orig_drain_held(dispatch_id)

        with mock.patch.object(self.store, "is_dispatch_drain_held", side_effect=_flaky_post_commit_drain):
            with self.assertRaises(StoreError) as cm_503:
                mgr_b.submit(
                    did_b,
                    role="geminiweb",
                    summary="commit replay",
                    passed=True,
                    model="model-replay",
                    usage=self._r18_usage_payload(100),
                )
        self.assertEqual(cm_503.exception.code, "mcp_state_unavailable")
        self.assertEqual(cm_503.exception.status, 503)
        self.assertEqual(commit_calls["n"], 1)
        self.assertIsNotNone(lease_b.pending_commit_result)
        self.assertTrue(wt_b.exists())

        with self.assertRaises(StoreError) as cm_edit:
            mgr_b.edit_workspace_file(did_b, role="geminiweb", path="app.py", mode="write", content="x = 9\n")
        self.assertEqual(cm_edit.exception.code, "mcp_submit_replay_pending")
        self.assertEqual(cm_edit.exception.status, 409)

        with self.assertRaises(StoreError) as cm_conflict:
            mgr_b.submit(did_b, role="geminiweb", summary="override", passed=False)
        self.assertEqual(cm_conflict.exception.code, "mcp_submit_replay_conflict")
        self.assertEqual(cm_conflict.exception.status, 409)

        res_b = mgr_b.submit(did_b, role="geminiweb", summary="retry settle", passed=True)
        self.assertTrue(res_b.get("ok"))
        self.assertTrue(res_b.get("accepted"))
        self.assertTrue(res_b.get("settled"))
        self.assertEqual(res_b.get("commitSha"), "e" * 40)
        self.assertEqual(commit_calls["n"], 1)
        self.assertFalse(wt_b.exists())
        self.assertEqual(self._r18_usage_rows(did_b), [("mcp:submit-1", 100)])

    def test_r21_p2_1_empty_verify_commands_refunds_attempt_on_final_state_errors(self) -> None:
        for mode in ("drain_held", "cancelled"):
            commit_calls = {"n": 0}

            def _commit_ok(_h: WorktreeHandle, paths: list[str], _m: str, _k: dict[str, object]) -> ScopedDiffResult:
                commit_calls["n"] += 1
                return ScopedDiffResult(
                    ok=True,
                    commit_sha="f" * 40,
                    changed_paths=list(paths),
                    diff_stats={"files": len(paths), "added": 1, "deleted": 0},
                )

            rt = _R19FakeRuntime(
                changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
                commit_handler=_commit_ok,
            )
            mgr, proj_id = self._make_r19_fake_manager(f"r21-empty-vcmd-{mode}", rt)
            did, lease, _wt = self._claim_r19_card(
                mgr,
                proj_id,
                f"card-r21-empty-{mode}",
                paths=["app.py"],
                files={"app.py": "x = 1\n"},
                verify_commands=[],
            )

            # In each submit() with empty verifyCommands, before commit_scoped_changes:
            # drain_held is queried: (1) submit._guard_not_drain_held, (2) drain_before_commit, (3) drain_held_final.
            # cancelled is queried: (1) submit.cancel_state, (2) _require_dispatch_cancel_state, (3) cancel_before_commit, (4) cancel_final.
            orig_drain = self.store.is_dispatch_drain_held
            orig_cancel = self.store.is_dispatch_cancelled
            attempt_seen = {"n": 0}

            def _flaky_drain(dispatch_id: str) -> bool:
                if dispatch_id == did:
                    attempt_seen["n"] += 1
                    if attempt_seen["n"] == 3:
                        raise sqlite3.OperationalError("transient drain_held_final lock")
                return orig_drain(dispatch_id)

            def _flaky_cancel(dispatch_id: str) -> bool:
                if dispatch_id == did:
                    attempt_seen["n"] += 1
                    if attempt_seen["n"] == 4:
                        raise sqlite3.OperationalError("transient cancel_final lock")
                return orig_cancel(dispatch_id)

            patch_target = "is_dispatch_drain_held" if mode == "drain_held" else "is_dispatch_cancelled"
            patch_fn = _flaky_drain if mode == "drain_held" else _flaky_cancel
            for _ in range(3):
                attempt_seen["n"] = 0
                with mock.patch.object(self.store, patch_target, side_effect=patch_fn):
                    with self.assertRaises(StoreError) as cm:
                        mgr.submit(
                            did,
                            role="geminiweb",
                            summary="transient final error",
                            passed=True,
                            model="model-empty",
                            usage=self._r18_usage_payload(100),
                        )
                self.assertEqual(cm.exception.code, "mcp_state_unavailable")
                self.assertEqual(cm.exception.status, 503)
                self.assertEqual(lease.submit_attempts, 0)
                self.assertEqual(commit_calls["n"], 0)

            res = mgr.submit(
                did,
                role="geminiweb",
                summary="final pass",
                passed=True,
                model="model-empty",
                usage=self._r18_usage_payload(100),
            )
            self.assertTrue(res.get("ok"))
            self.assertTrue(res.get("accepted"))
            self.assertTrue(res.get("settled"))
            self.assertEqual(lease.submit_attempts, 1)
            self.assertEqual(commit_calls["n"], 1)
            self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 100)])

    def test_r21_p2_2_mount_restore_failed_retains_worktree_across_recovery_and_prune(self) -> None:
        rt = _R19FakeRuntime(
            changed_paths_fn=lambda _paths, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]),
            commit_handler=lambda _h, paths, _m, _k: ScopedDiffResult(
                ok=False,
                changed_paths=list(paths),
                reason_code="mcp_verify_mount_restore_failed",
            ),
        )
        mgr, proj_id = self._make_r19_fake_manager("r21-mount-retain", rt)
        did, lease, wt = self._claim_r19_card(
            mgr,
            proj_id,
            "card-r21-mount-retain",
            paths=["app.py"],
            files={"app.py": "x = 1\n"},
        )
        task_ref = lease.task_ref
        res = mgr.submit(did, role="geminiweb", summary="mount restore failed", passed=True)
        self.assertFalse(res.get("accepted"))
        self.assertTrue(res.get("settled"))
        self.assertEqual(res.get("reasonCode"), "mcp_verify_mount_restore_failed")
        self.assertFalse(self.store.is_dispatch_drain_held(did))
        self.assertTrue(wt.exists())

        pruned_paths: list[str] = []

        class _PruneSpyRuntime(_R19FakeRuntime):
            def prune_worktree(self, repo_path: Path | str, worktree_path: Path | str, branch_name: str = "") -> None:
                del repo_path, branch_name
                pruned_paths.append(str(worktree_path))
                shutil.rmtree(worktree_path, ignore_errors=True)

            def prune_terminal_worktrees(self, worktrees: object = ()) -> None:
                for item in worktrees:  # type: ignore[union-attr]
                    self.prune_worktree(item["repo_path"], item["worktree_path"], str(item.get("branch_name") or ""))

        spy_rt = _PruneSpyRuntime(changed_paths_fn=lambda _p, _n: ScopedDiffResult(ok=True, changed_paths=["app.py"]))
        self.store.recover_orphaned_dispatches(runtime=spy_rt)
        self.assertTrue(wt.exists())
        self.assertEqual(pruned_paths, [])

        self.store.prune_terminal_worktrees(spy_rt, task_ref)
        self.assertTrue(wt.exists())
        self.assertEqual(pruned_paths, [])

        self.store.prune_terminal_worktrees(spy_rt)
        self.assertTrue(wt.exists())
        self.assertEqual(pruned_paths, [])

    def test_r21_p1_1_missing_git_metadata_fails_closed(self) -> None:
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        wt = self.root / "r21-no-git-wt"
        snap = self.root / "r21-no-git-snap"
        meta = self.root / "r21-no-git-meta"
        wt.mkdir()
        snap.mkdir()
        meta.mkdir()
        (snap / "app.py").write_text("x = 1\n", encoding="utf-8")
        # No expected_git_base skips baseline comparison.
        self.assertIsNone(
            _snapshot_baseline_mismatch(wt, snap, meta, "", None, lambda _p: False)
        )
        # Explicit expected_git_base with missing .git must fail closed.
        err = _snapshot_baseline_mismatch(wt, snap, meta, "a" * 40, None, lambda _p: False)
        self.assertIsNotNone(err)
        self.assertIn(".git", str(err))

    def test_r21_p1_1_gitattributes_cannot_mask_baseline_drift(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        repo = self.root / "r21-attr-repo"
        snap = self.root / "r21-attr-snap"
        meta = self.root / "r21-attr-meta"
        repo.mkdir()
        snap.mkdir()
        meta.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        (repo / "base.txt").write_bytes(b"a\nb\n")
        (repo / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
        runtime_run_git(repo, "add", "--", "base.txt", ".gitattributes")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base_sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        # Attacker modifies .gitattributes (in cand_all) to claim crlf while altering baseline EOL.
        (snap / "base.txt").write_bytes(b"a\r\nb\r\n")
        (snap / ".gitattributes").write_bytes(b"*.txt text eol=crlf\n")
        attr_sha = hashlib.sha256(b"*.txt text eol=crlf\n").hexdigest()
        err = _snapshot_baseline_mismatch(
            repo, snap, meta, base_sha, {".gitattributes": attr_sha}, lambda _p: False
        )
        self.assertIsNotNone(err)
        self.assertIn("base.txt", str(err))

    def test_r21_p2_1_sustained_outage_fails_closed_without_refund(self) -> None:
        rt = _R19FakeRuntime(changed_paths_fn=lambda _p, _n: ScopedDiffResult(ok=True, changed_paths=["demo.py"]))
        mgr, proj_id = self._make_r19_fake_manager("r21-sustained-outage", rt)
        did, lease, _wt = self._claim_r19_card(
            mgr, proj_id, "card-r21-outage", paths=["demo.py"], files={"demo.py": "x = 1\n"}, verify_commands=[],
        )
        drain_calls = {"n": 0}

        def _drain_side_effect(_did: str) -> bool | None:
            drain_calls["n"] += 1
            return False if drain_calls["n"] == 1 else None

        with mock.patch.object(
            mgr,
            "_query_dispatch_drain_held",
            side_effect=_drain_side_effect,
        ), mock.patch.object(
            mgr,
            "_query_dispatch_cancelled",
            return_value=False,
        ):
            with self.assertRaises(StoreError) as ctx:
                mgr.submit(did, role="geminiweb", summary="outage", passed=True)
        self.assertEqual(ctx.exception.code, "mcp_state_unavailable")
        self.assertEqual(ctx.exception.status, 503)
        # Sustained outage across the re-query stays fail-closed (matching R4 contract).
        self.assertEqual(lease.submit_attempts, 1)
        self.assertNotEqual(lease.phase, "editing")

    def test_r22_p1_1_exact_eol_bytes_rejects_mixed_drift_and_allows_native_mixed(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        # (a) Tampered mixed-EOL snapshot b"2\n3\r\n" against CRLF-expanded baseline b"2\n3\n" -> 409 mcp_verify_content_drift.
        repo = self.root / "r22-mixed-drift-repo"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "true")
        (repo / "app.py").write_bytes(b"x = 1\n")
        (repo / "base.txt").write_bytes(b"2\n3\n")
        runtime_run_git(repo, "add", "--", "app.py", "base.txt")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base_sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()

        rt = LocalWorktreeRuntime()
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=rt,
            data_root=self.root / "r22-p1-1-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=rt,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r22-p1-1-data",
        )
        self.store.create_project(name="ProjR22P11", workspace_path=str(repo), project_id="proj-r22-p11")
        self.store.create_run(
            project_id="proj-r22-p11",
            title="R22MixedDrift",
            base_commit=base_sha,
            cards=[
                {
                    "cardId": "card-mixed-drift",
                    "title": "Mixed EOL Drift Card",
                    "paths": ["app.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        orig_seal = seal_worktree_snapshot

        with mock.patch.object(rt, "is_isolated_verify_ready", return_value=(True, "")):
            claimed = mgr.claim_next("geminiweb")
            self.assertTrue(claimed["claimed"])
            did = str(claimed["card"]["dispatchId"])
            mgr.edit_workspace_file(did, role="geminiweb", path="app.py", mode="write", content="x = 2\n")

            def _tamper_mixed_eol_seal(worktree_dir: Path, snapshot_dir: Path, **kwargs: object) -> dict[str, int]:
                res = orig_seal(worktree_dir, snapshot_dir, **kwargs)  # type: ignore[arg-type]
                (Path(snapshot_dir) / "base.txt").write_bytes(b"2\n3\r\n")
                return res

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.seal_worktree_snapshot", side_effect=_tamper_mixed_eol_seal),
                mock.patch("teamupd.docker_verify.run_headless_process") as runner,
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                mock.patch.object(rt, "commit_scoped_changes", wraps=rt.commit_scoped_changes) as commit_spy,
            ):
                with self.assertRaises(StoreError) as cm_drift:
                    mgr.submit(did, role="geminiweb", summary="mixed eol drift", passed=True)
            self.assertEqual(cm_drift.exception.code, "mcp_verify_content_drift")
            self.assertEqual(cm_drift.exception.status, 409)
            self.assertEqual(runner.call_count, 0)
            self.assertEqual(commit_spy.call_count, 0)

        # (b) Baseline blob originally containing mixed EOL b"2\n3\r\n" without text/eol=crlf passes under autocrlf=true.
        repo_native = self.root / "r22-native-mixed-repo"
        snap_native = self.root / "r22-native-mixed-snap"
        meta_native = self.root / "r22-native-mixed-meta"
        repo_native.mkdir()
        snap_native.mkdir()
        meta_native.mkdir()
        runtime_run_git(repo_native, "init")
        runtime_run_git(repo_native, "config", "core.autocrlf", "false")
        (repo_native / "mixed.txt").write_bytes(b"2\n3\r\n")
        runtime_run_git(repo_native, "add", "--", "mixed.txt")
        runtime_run_git(
            repo_native, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "native mixed eol",
        )
        native_sha = runtime_run_git(repo_native, "rev-parse", "HEAD").stdout.strip()
        runtime_run_git(repo_native, "config", "core.autocrlf", "true")
        (snap_native / "mixed.txt").write_bytes(b"2\n3\r\n")
        self.assertIsNone(
            _snapshot_baseline_mismatch(repo_native, snap_native, meta_native, native_sha, None, lambda _p: False)
        )

    def test_r22_p1_2_ls_tree_timeout_returns_503_and_retries_without_attempt_or_usage_burn(self) -> None:
        self._require_git_or_skip()
        repo = self.root / "r22-lstree-timeout-repo"
        repo.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "base.py").write_text("b = 1\n", encoding="utf-8")
        runtime_run_git(repo, "add", "--", "app.py", "base.py")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "base",
        )
        base_sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()

        rt = LocalWorktreeRuntime()
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=rt,
            data_root=self.root / "r22-p1-2-sched",
            quota_bridge=_QuotaStub(),
            clis={},
        )
        self.addCleanup(scheduler.stop)
        mgr = McpLeaseManager(
            store=self.store,
            runtime=rt,
            scheduler=scheduler,
            broadcaster=_CountingBroadcaster(),
            data_root=self.root / "r22-p1-2-data",
        )
        self.store.create_project(name="ProjR22P12", workspace_path=str(repo), project_id="proj-r22-p12")
        self.store.create_run(
            project_id="proj-r22-p12",
            title="R22LsTreeTimeout",
            base_commit=base_sha,
            cards=[
                {
                    "cardId": "card-lstree-to",
                    "title": "LsTree Timeout Card",
                    "paths": ["app.py"],
                    "eligibleRoles": ["geminiweb"],
                    "verifyCommands": [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                }
            ],
            artifact_type="code",
        )
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        real_run = subprocess.run

        def _timeout_ls_tree(cmd: object, *args: object, **kwargs: object) -> object:
            if isinstance(cmd, (list, tuple)) and "ls-tree" in cmd:
                raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=30.0)
            return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(rt, "is_isolated_verify_ready", return_value=(True, "")):
            claimed = mgr.claim_next("geminiweb")
            self.assertTrue(claimed["claimed"])
            did = str(claimed["card"]["dispatchId"])
            lease = mgr._leases[did]
            mgr.edit_workspace_file(did, role="geminiweb", path="app.py", mode="write", content="x = 2\n")

            self.assertEqual(lease.handle.checkout_pin[0], base_sha)
            self.assertIn("base.py", dict(lease.handle.checkout_pin[1]))
            with (
                mock.patch.object(lease.handle, "checkout_pin", None),
                mock.patch("teamupd.docker_verify.run_headless_process") as runner,
                self.assertRaises(StoreError) as missing,
            ):
                mgr.submit(did, role="geminiweb", summary="unavailable pin", passed=True)
            self.assertEqual(missing.exception.status, 503)
            self.assertEqual(lease.submit_attempts, 0)
            self.assertEqual(self._r18_usage_rows(did), [])
            runner.assert_not_called()

            # The last timeout actually consumes the whole preflight budget.
            # No command has started, so there must be no usage or frozen result.
            for exhausted in (False, False, True):
                now = [100.0]
                clock = mock.Mock(wraps=time)
                clock.monotonic.side_effect = lambda: now[0]

                def timed_git(cmd, *args, **kwargs):
                    if exhausted and "ls-tree" in cmd:
                        now[0] += kwargs["timeout"] + mgr.verify_total_timeout_sec + 1
                    return _timeout_ls_tree(cmd, *args, **kwargs)

                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.time", clock),
                    mock.patch("teamupd.docker_verify.subprocess.run", side_effect=timed_git) as invoked,
                    mock.patch("teamupd.docker_verify.run_headless_process") as runner,
                ):
                    with self.assertRaises(StoreError) as cm_503:
                        mgr.submit(
                            did,
                            role="geminiweb",
                            summary="ls-tree timeout retry",
                            passed=True,
                            model="model-r22",
                            usage=self._r18_usage_payload(120),
                        )
                self.assertTrue(any("ls-tree" in call.args[0] for call in invoked.call_args_list))
                self.assertIsNone(lease.pending_verify_result)
                self.assertIsNone(lease.pending_usage_snapshot)
                self.assertEqual(cm_503.exception.code, "isolated_verify_unavailable")
                self.assertEqual(cm_503.exception.status, 503)
                self.assertIn("隔离快照基线校验基础设施暂不可用", str(cm_503.exception))
                self.assertEqual(runner.call_count, 0)
                self.assertEqual(lease.submit_attempts, 0)
                self.assertEqual(self._r18_usage_rows(did), [])

            # No attempt can be charged if we cannot read the candidate or
            # reference. A real retry must still be able to consume attempt 1.
            for helper in ("_snapshot_expected_mismatch", "_snapshot_baseline_mismatch", "parse_verify_command"):
                with (
                    self.subTest(stage=helper),
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch(("teamupd.runtime." if helper == "parse_verify_command" else "teamupd.docker_verify.")
                               + helper, side_effect=PermissionError("fixture")) as hit,
                    mock.patch("teamupd.docker_verify.run_headless_process") as runner,
                ):
                    with self.assertRaises(StoreError) as failure:
                        mgr.submit(did, role="geminiweb", summary="unreadable", passed=True,
                                   model="model-r22", usage=self._r18_usage_payload(120))
                    self.assertEqual(failure.exception.status, 503)
                    self.assertEqual(hit.call_count, 1)
                    self.assertEqual(runner.call_count, 0)
                    self.assertEqual(lease.submit_attempts, 0)
                    self.assertIsNone(lease.pending_verify_result)
                    self.assertEqual(self._r18_usage_rows(did), [])

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch(
                    "teamupd.docker_verify.run_headless_process",
                    return_value=HeadlessProcessResult("exited", 0, b"ok", b""),
                ),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                res_ok = mgr.submit(
                    did,
                    role="geminiweb",
                    summary="recovered submit",
                    passed=True,
                    model="model-r22",
                    usage=self._r18_usage_payload(120),
                )
            self.assertTrue(res_ok.get("ok"))
            self.assertTrue(res_ok.get("accepted"))
            self.assertTrue(res_ok.get("settled"))
            self.assertEqual(lease.submit_attempts, 1)
            self.assertEqual(self._r18_usage_rows(did), [("mcp:submit-1", 120)])

    def test_r22_p1_3_windows_text_eol_and_working_tree_encoding(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        # (1) Windows *.txt text + core.autocrlf=false with core.eol unset and core.eol=crlf both pass.
        repo = self.root / "r22-win-eol-repo"
        snap = self.root / "r22-win-eol-snap"
        meta = self.root / "r22-win-eol-meta"
        repo.mkdir()
        snap.mkdir()
        meta.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        (repo / ".gitattributes").write_bytes(b"*.txt text\n")
        (repo / "base.txt").write_bytes(b"line1\nline2\n")
        runtime_run_git(repo, "add", "--", ".gitattributes", "base.txt")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "win text attr",
        )
        base_sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        (snap / ".gitattributes").write_bytes(b"*.txt text\n")
        (snap / "base.txt").write_bytes(b"line1\r\nline2\r\n")

        # core.eol unset on Windows (os.name == "nt") -> native_eol == "crlf" -> passes.
        with mock.patch("teamupd.docker_verify.os.name", "nt"):
            self.assertIsNone(
                _snapshot_baseline_mismatch(repo, snap, meta, base_sha, None, lambda _p: False)
            )

        # core.eol=crlf -> passes regardless of platform default.
        runtime_run_git(repo, "config", "core.eol", "crlf")
        self.assertIsNone(
            _snapshot_baseline_mismatch(repo, snap, meta, base_sha, None, lambda _p: False)
        )

        # (2) working-tree-encoding=UTF-16LE passes when snapshot matches exact UTF-16LE bytes.
        repo_u16 = self.root / "r22-u16-repo"
        snap_u16 = self.root / "r22-u16-snap"
        meta_u16 = self.root / "r22-u16-meta"
        repo_u16.mkdir()
        snap_u16.mkdir()
        meta_u16.mkdir()
        runtime_run_git(repo_u16, "init")
        runtime_run_git(repo_u16, "config", "core.autocrlf", "false")
        (repo_u16 / "doc.u16").write_bytes(b"hello\nworld\n")
        runtime_run_git(repo_u16, "add", "--", "doc.u16")
        (repo_u16 / ".gitattributes").write_bytes(b"*.u16 text working-tree-encoding=UTF-16LE eol=lf\n")
        runtime_run_git(repo_u16, "add", "--", ".gitattributes")
        runtime_run_git(
            repo_u16, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "utf16le attr",
        )
        u16_sha = runtime_run_git(repo_u16, "rev-parse", "HEAD").stdout.strip()
        (snap_u16 / ".gitattributes").write_bytes(b"*.u16 text working-tree-encoding=UTF-16LE eol=lf\n")
        (snap_u16 / "doc.u16").write_bytes("hello\nworld\n".encode("utf-16-le"))
        self.assertIsNone(
            _snapshot_baseline_mismatch(repo_u16, snap_u16, meta_u16, u16_sha, None, lambda _p: False)
        )

        # (3) Unsupported working-tree-encoding returns isolated_verify_unavailable (not content drift).
        repo_bad = self.root / "r22-badenc-repo"
        snap_bad = self.root / "r22-badenc-snap"
        meta_bad = self.root / "r22-badenc-meta"
        repo_bad.mkdir()
        snap_bad.mkdir()
        meta_bad.mkdir()
        runtime_run_git(repo_bad, "init")
        runtime_run_git(repo_bad, "config", "core.autocrlf", "false")
        (repo_bad / "bad.dat").write_bytes(b"abc\n")
        runtime_run_git(repo_bad, "add", "--", "bad.dat")
        (repo_bad / ".gitattributes").write_bytes(b"*.dat working-tree-encoding=NO-SUCH-ENCODING-R22\n")
        runtime_run_git(repo_bad, "add", "--", ".gitattributes")
        runtime_run_git(
            repo_bad, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "bad encoding attr",
        )
        bad_sha = runtime_run_git(repo_bad, "rev-parse", "HEAD").stdout.strip()
        (snap_bad / ".gitattributes").write_bytes(b"*.dat working-tree-encoding=NO-SUCH-ENCODING-R22\n")
        (snap_bad / "bad.dat").write_bytes(b"abc\n")
        bad_err = _snapshot_baseline_mismatch(repo_bad, snap_bad, meta_bad, bad_sha, None, lambda _p: False)
        self.assertIsNotNone(bad_err)
        assert bad_err is not None
        self.assertEqual(bad_err[0], "isolated_verify_unavailable")

    def test_r22_p2_1_batched_check_attr_deadline_and_cancel(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        repo = self.root / "r22-batch-repo"
        snap = self.root / "r22-batch-snap"
        meta = self.root / "r22-batch-meta"
        repo.mkdir()
        snap.mkdir()
        meta.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        for idx in range(48):
            fname = f"f{idx:02d}.txt"
            (repo / fname).write_bytes(f"line-{idx}\nend\n".encode("utf-8"))
            (snap / fname).write_bytes(f"line-{idx}\r\nend\r\n".encode("utf-8"))
        runtime_run_git(repo, "add", "--", ".")
        runtime_run_git(
            repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "48 crlf files",
        )
        base_sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        runtime_run_git(repo, "config", "core.autocrlf", "true")

        real_run = subprocess.run

        # (1) 48 CRLF files, one batch. Account 100 ms per real Git invocation
        # on a controlled clock so host load cannot decide the 1s budget assertion.
        cmds_ok: list[list[str]] = []

        def _spy_run(cmd: object, *args: object, **kwargs: object) -> object:
            if isinstance(cmd, (list, tuple)):
                cmds_ok.append([str(c) for c in cmd])
            return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_spy_run),
            mock.patch("teamupd.docker_verify.time.monotonic", side_effect=lambda: 100.0 + 0.1 * len(cmds_ok)),
        ):
            res_ok = _snapshot_baseline_mismatch(
                repo, snap, meta, base_sha, None, lambda _p: False,
                deadline=time.monotonic() + 1.0,
            )
        self.assertIsNone(res_ok)
        check_attr_calls = [c for c in cmds_ok if "check-attr" in c]
        cat_file_calls = [c for c in cmds_ok if "cat-file" in c]
        self.assertLessEqual(len(check_attr_calls), 1)
        self.assertEqual(len(check_attr_calls), 1)
        self.assertEqual(len(cat_file_calls), 0)
        self.assertEqual(sum("checkout-index" in c for c in cmds_ok), 1)
        self.assertTrue(all("--attr-source=" + base_sha in c for c in cmds_ok if "checkout-index" in c))
        self.assertLess(len(cmds_ok), 10)

        # (2) Deadline exhausted after ls-tree -> returns verify_hook_timeout and starts 0 new git queries.
        cmds_to: list[list[str]] = []
        clock_val = [100.0]

        def _fake_mono() -> float:
            return clock_val[0]

        def _spy_timeout(cmd: object, *args: object, **kwargs: object) -> object:
            if isinstance(cmd, (list, tuple)):
                cmds_to.append([str(c) for c in cmd])
                if "ls-tree" in cmd:
                    clock_val[0] = 102.0  # exhaust 1s deadline right during ls-tree
            return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch("teamupd.docker_verify.time.monotonic", side_effect=_fake_mono),
            mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_spy_timeout),
        ):
            res_to = _snapshot_baseline_mismatch(
                repo, snap, meta, base_sha, None, lambda _p: False,
                deadline=101.0,
            )
        self.assertIsNotNone(res_to)
        assert res_to is not None
        self.assertEqual(res_to[0], "verify_hook_timeout")
        self.assertEqual(len(cmds_to), 1)
        self.assertIn("ls-tree", cmds_to[0])

        # (3) Cancellation triggered during config -> returns task_cancelled and starts 0 check-attr/cat-file queries.
        cmds_cancel: list[list[str]] = []
        cancelled = {"flag": False}

        def _spy_cancel(cmd: object, *args: object, **kwargs: object) -> object:
            if isinstance(cmd, (list, tuple)):
                cmds_cancel.append([str(c) for c in cmd])
                if "config" in cmd:
                    cancelled["flag"] = True
            return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch("teamupd.docker_verify.subprocess.run", side_effect=_spy_cancel):
            res_cancel = _snapshot_baseline_mismatch(
                repo, snap, meta, base_sha, None, lambda _p: False,
                deadline=time.monotonic() + 5.0,
                cancel_check=lambda: cancelled["flag"],
            )
        self.assertIsNotNone(res_cancel)
        assert res_cancel is not None
        self.assertEqual(res_cancel[0], "task_cancelled")
        self.assertEqual(len([c for c in cmds_cancel if "check-attr" in c]), 0)
        self.assertEqual(len([c for c in cmds_cancel if "cat-file" in c]), 0)

    def test_r22_empty_blob_and_non_text_codecs(self) -> None:
        self._require_git_or_skip()
        # Validate the Git checkout, not a Python codec implementation.
        # text=auto eol=crlf must NOT expand binary or already-mixed blobs.
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        repo_auto = self.root / "r22-text-auto-repo"
        snap_auto = self.root / "r22-text-auto-snap"
        meta_auto = self.root / "r22-text-auto-meta"
        repo_auto.mkdir()
        snap_auto.mkdir()
        meta_auto.mkdir()
        runtime_run_git(repo_auto, "init")
        runtime_run_git(repo_auto, "config", "core.autocrlf", "false")
        # Commit raw mixed-EOL and binary blobs before enabling * text=auto eol=crlf.
        (repo_auto / "empty.bin").write_bytes(b"")
        (repo_auto / "bin.dat").write_bytes(b"a\x00b\nc\n")
        (repo_auto / "mix_raw.txt").write_bytes(b"a\r\nb\nc\n")
        runtime_run_git(repo_auto, "add", "--", "bin.dat", "mix_raw.txt", "empty.bin")
        (repo_auto / ".gitattributes").write_bytes(b"* text=auto eol=crlf\nempty.bin working-tree-encoding=UTF-16LE-BOM\n")
        (repo_auto / "norm.txt").write_bytes(b"a\r\nb\nc\n")
        runtime_run_git(repo_auto, "add", "--", ".gitattributes", "norm.txt")
        runtime_run_git(
            repo_auto, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--no-verify", "-m", "text auto eol crlf",
        )
        auto_sha = runtime_run_git(repo_auto, "rev-parse", "HEAD").stdout.strip()
        (snap_auto / ".gitattributes").write_bytes(b"* text=auto eol=crlf\r\nempty.bin working-tree-encoding=UTF-16LE-BOM\r\n")
        (snap_auto / "empty.bin").write_bytes(b"")
        (snap_auto / "bin.dat").write_bytes(b"a\x00b\nc\n")
        (snap_auto / "mix_raw.txt").write_bytes(b"a\r\nb\nc\n")
        (snap_auto / "norm.txt").write_bytes(b"a\r\nb\r\nc\r\n")
        self.assertIsNone(
            _snapshot_baseline_mismatch(repo_auto, snap_auto, meta_auto, auto_sha, None, lambda _p: False)
        )


    def test_dispatch_pin_tracks_actual_incremental_checkout(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import capture_checkout_pin, _snapshot_baseline_mismatch

        repo, wt, snap, meta = (self.root / x for x in ("git", "dispatch", "snapshot", "meta"))
        for d in (repo, snap, meta):
            d.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        runtime_run_git(repo, "config", "user.name", "Fixture")
        runtime_run_git(repo, "config", "user.email", "fixture@example.com")
        (repo / "plain.txt").write_bytes(b"original\n")
        runtime_run_git(repo, "add", "plain.txt")
        runtime_run_git(repo, "commit", "-m", "base")
        base = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / ".gitattributes").write_bytes(b"plain.txt text eol=crlf\n")
        runtime_run_git(repo, "add", ".gitattributes")
        runtime_run_git(repo, "commit", "-m", "upstream changes only attributes")
        upstream = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        handle = LocalWorktreeRuntime().prepare_worktree(repo, base, wt, "incremental", upstream_commits=[upstream])
        self.assertNotEqual(handle.effective_base, base)
        self.assertEqual((wt / "plain.txt").read_bytes(), b"original\n")
        pin = capture_checkout_pin(wt, handle.effective_base)
        seal_worktree_snapshot(wt, snap)
        def compare(frozen=pin):
            return _snapshot_baseline_mismatch(wt, snap, meta, handle.effective_base, {},
                                               lambda _: False, checkout_pin=frozen)
        self.assertIsNone(compare())
        self.assertEqual(compare((base, pin[1]))[0], "isolated_verify_unavailable")
        (snap / "plain.txt").write_bytes(b"original\r\n")
        self.assertEqual(compare()[0], "mcp_verify_content_drift")
        self.assertFalse(list(meta.iterdir()))

    def test_reference_matches_real_checkout_and_rejects_transient_changes(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        repo, ref, snap, meta = (self.root / name for name in ("repo matrix", "ref", "snapshot", "metadata"))
        for d in (repo, snap, meta):
            d.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        payloads = {
            "ident.txt": b"Version: $Id$\n",
            "control.txt": b"\x01\x02\nB\n",
            "late nul.txt": b"A" * 8150 + b"\x00\nB\n",
            "rename space.txt": b"A\nB\n",
            "large.bin": b"x" * (2 * 1024 * 1024 + 1),
            "empty.bin": b"",
            "unicode.txt": "中文\n".encode(),
        }
        for name, raw in payloads.items():
            (repo / name).write_bytes(raw)
        runtime_run_git(repo, "add", ".")
        (repo / ".gitattributes").write_bytes(
            b"*.txt text=auto eol=crlf\nident.txt -text ident\nunicode.txt text eol=lf working-tree-encoding=UTF-16LE\n"
        )
        runtime_run_git(repo, "add", ".gitattributes")
        runtime_run_git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.com", "commit", "-m", "base")
        head = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        runtime_run_git(repo, "worktree", "add", "--detach", str(ref), head)
        seal_worktree_snapshot(ref, snap)
        # Edits to the live attributes must not supply reference conversion rules.
        (repo / ".gitattributes").write_bytes(b"* -text -ident\n")
        compare = lambda: _snapshot_baseline_mismatch(repo, snap, meta, head, {}, lambda _: False)
        self.assertIsNone(compare())
        for name in payloads:
            with self.subTest(name=name):
                original = (snap / name).read_bytes()
                if name == "ident.txt":
                    changed = payloads[name]
                elif name in ("control.txt", "late nul.txt"):
                    changed = original.replace(b"\n", b"\r\n")
                else:
                    changed = original + b"!"
                self.assertNotEqual(original, changed)
                try:
                    (snap / name).write_bytes(changed)
                    self.assertEqual(compare()[0], "mcp_verify_content_drift")
                finally:
                    (snap / name).write_bytes(original)
        self.assertFalse(list(meta.iterdir()))

    def test_reference_rejects_external_filters_before_export(self) -> None:
        self._require_git_or_skip()
        from teamupd.docker_verify import _snapshot_baseline_mismatch

        repo, snap, meta = (self.root / name for name in ("filter-repo", "filter-snap", "filter-meta"))
        for d in (repo, snap, meta):
            d.mkdir()
        runtime_run_git(repo, "init")
        runtime_run_git(repo, "config", "core.autocrlf", "false")
        (repo / ".gitattributes").write_bytes(b"sample.txt filter=fixture\n")
        (repo / "sample.txt").write_bytes(b"same bytes")
        runtime_run_git(repo, "add", ".")
        runtime_run_git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.com", "commit", "-m", "base")
        sha = runtime_run_git(repo, "rev-parse", "HEAD").stdout.strip()
        seal_worktree_snapshot(repo, snap)
        (repo / ".gitattributes").write_bytes(b"sample.txt -filter\n")
        with mock.patch("teamupd.docker_verify.subprocess.run", wraps=subprocess.run) as calls:
            result = _snapshot_baseline_mismatch(repo, snap, meta, sha, {}, lambda _: False)
        self.assertEqual(result[0], "isolated_verify_unavailable")
        self.assertIn("filter", result[1])
        self.assertFalse(any("checkout-index" in call.args[0] for call in calls.call_args_list))
        self.assertFalse(list(meta.iterdir()))

    def test_runner_type_error_is_not_a_second_invocation(self) -> None:
        mgr, _ = self._make_isolated_verify_manager("r18")
        with mock.patch.object(mgr.runtime, "run_verify", create=True, side_effect=TypeError("inside runner")) as run:
            with self.assertRaisesRegex(TypeError, "inside runner"):
                mgr._run_verify(object(), [["python", "-V"]], [], isolated=True)
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
