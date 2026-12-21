"""Pure-Python unit tests for Team Up v0.8.2 geminiweb 10x10 multi-project concurrency."""
from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest

from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.adapters.base import HostCliInfo
from teamupd.diagnostics import DiagnosticsTracker
from teamupd.docker_verify import (
    DEFAULT_DOCKER_VERIFY_CONCURRENCY,
    REMOTE_ISOLATED_VERIFY_ROLES,
    _DOCKER_VERIFY_SEMAPHORE,
    _acquire_docker_verify_slot,
    run_isolated_docker_verification,
)
from teamupd.mcp_bridge import (
    DEFAULT_PULL_ROLE_CONCURRENCY,
    GEMINIWEB_MAX_CONCURRENCY,
    GEMINIWEB_MAX_PROJECTS,
    GEMINIWEB_PER_PROJECT_CONCURRENCY,
    McpLeaseManager,
    pull_role_concurrency_limits,
)
from teamupd.mcp_remote import RemoteMcpServer
from teamupd.runtime import WorktreeHandle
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

        # Deadline expiry returns "verify_hook_timeout" promptly.
        t_start = time.monotonic()
        err_timeout = _acquire_docker_verify_slot(
            sem,
            deadline=t_start + 0.15,
            cancel_check=lambda: False,
        )
        self.assertEqual(err_timeout, "verify_hook_timeout")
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

        # run_isolated_docker_verification propagates slot timeout without invoking docker CLI.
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
            self.assertEqual(vres.reason_code, "verify_hook_timeout")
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
            with self.assertRaises(RuntimeError):
                run_isolated_docker_verification(
                    self.root,
                    [{"name": "unit", "argv": ["python", "-c", "pass"], "timeoutSec": 5}],
                    [],
                    semaphore=free_sem,
                )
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


if __name__ == "__main__":
    unittest.main()
