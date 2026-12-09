"""Background DAG worker dispatcher for Team Up v0.3.0.

Zero polling latency: woken immediately via threading.Event whenever a run is
created/approved/retried or a worker finishes, so downstream DAG cards unlock in <50ms.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Callable

from .quota_bridge import QuotaAndModelBridge
from .runtime import RuntimeAdapter, WorktreeHandle
from .store import TeamUpStore
from .workers import HostCliInfo, build_worker_prompt, discover_host_clis, run_worker_cli


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def terminate_pids(pids: list[int]) -> None:
    for pid in pids:
        if pid <= 0:
            continue
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
            else:
                os.kill(pid, 15)
        except Exception:
            pass


class DispatchScheduler:
    """Pulls DAG-ready cards from TeamUpStore and executes them concurrently across free roles."""

    def __init__(
        self,
        store: TeamUpStore,
        runtime: RuntimeAdapter,
        data_root: Path,
        *,
        quota_bridge: QuotaAndModelBridge | None = None,
        clis: dict[str, HostCliInfo] | None = None,
        worker_runner: Callable[..., Any] | None = None,
        incarnation_id: str = "",
        max_concurrency: int = 4,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.data_root = Path(data_root)
        self.worktrees_root = self.data_root / "worktrees"
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self.quota_bridge = quota_bridge or QuotaAndModelBridge()
        self._clis = clis if clis is not None else discover_host_clis()
        self._worker_runner = worker_runner or run_worker_cli
        self.incarnation_id = incarnation_id
        self.max_concurrency = max(1, int(max_concurrency))

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._active_threads: dict[str, threading.Thread] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._loop_thread: threading.Thread | None = None

    def clis(self) -> dict[str, HostCliInfo]:
        return dict(self._clis)

    def refresh_clis(self) -> dict[str, HostCliInfo]:
        self._clis = discover_host_clis()
        return dict(self._clis)

    def start(self) -> None:
        _, orphan_pids = self.store.recover_orphaned_dispatches(
            is_pid_alive=_is_pid_alive,
            current_incarnation_id=self.incarnation_id,
        )
        if orphan_pids:
            terminate_pids(orphan_pids)
        if self._loop_thread and self._loop_thread.is_alive():
            return
        self._stop.clear()
        self._loop_thread = threading.Thread(target=self._loop, name="teamupd-scheduler", daemon=True)
        self._loop_thread.start()
        self.wake()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
            threads = list(self._active_threads.values())
        if self._loop_thread:
            self._loop_thread.join(timeout=timeout)
        deadline = time.monotonic() + max(0.5, timeout)
        for t in threads:
            rem = max(0.0, deadline - time.monotonic())
            if rem <= 0:
                break
            if t.is_alive():
                t.join(timeout=rem)

    def wake(self) -> None:
        self._wake.set()

    def mark_cancelled(self, dispatch_ids: list[str] | None = None) -> None:
        if dispatch_ids:
            with self._lock:
                for did in dispatch_ids:
                    ev = self._cancel_events.get(did)
                    if ev is None:
                        ev = threading.Event()
                        self._cancel_events[did] = ev
                    ev.set()
        self.wake()

    def _ready_roles(self) -> set[str]:
        return {role for role, info in self._clis.items() if info.configured and info.status == "ready"}

    def _role_priority(self, role: str) -> tuple[float, int]:
        # Higher quota first (negative for ascending sort), prefer non-zero quota
        score = self.quota_bridge.role_quota_score(role)
        preferred_order = {"antigravity": 0, "opencode": 1, "kimicode": 2, "codex": 3, "zcode": 4, "dsh": 5}
        return (-score, preferred_order.get(role, 9))

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=1.5)
            self._wake.clear()
            if self._stop.is_set():
                break
            self._dispatch_available()

    def _dispatch_available(self) -> None:
        ready = self._ready_roles()
        self.store.fail_unclaimable_tasks(ready)
        if not ready:
            return
        # Pre-compute role priorities OUTSIDE the SQLite write lock so quota I/O never blocks DB tx
        priorities = {role: self._role_priority(role) for role in ready}
        while not self._stop.is_set():
            with self._lock:
                self._active_threads = {k: t for k, t in self._active_threads.items() if t.is_alive()}
                if len(self._active_threads) >= self.max_concurrency:
                    return
            job = self.store.claim_next_dispatch(
                available_roles=ready,
                role_priority=lambda r: priorities.get(r, (0.0, 9)),
                incarnation_id=self.incarnation_id,
            )
            if not job:
                return
            cancel_ev = threading.Event()
            t = threading.Thread(
                target=self._execute_job,
                args=(job, cancel_ev),
                name=f"teamupd-worker-{job['role']}-{job['cardId']}",
                daemon=True,
            )
            with self._lock:
                self._cancel_events[job["dispatchId"]] = cancel_ev
                self._active_threads[job["dispatchId"]] = t
            t.start()

    def _is_cancelled(self, dispatch_id: str, cancel_ev: threading.Event) -> bool:
        if self._stop.is_set() or cancel_ev.is_set():
            return True
        if self.store.is_dispatch_cancelled(dispatch_id):
            cancel_ev.set()
            return True
        return False

    def _execute_job(self, job: dict[str, Any], cancel_ev: threading.Event) -> None:
        dispatch_id = job["dispatchId"]
        role = job["role"]
        cli = self._clis.get(role)
        repo_path = Path(job["project"]["workspace_path"])
        worktree_dir = self.worktrees_root / job["taskRef"] / job["cardId"] / f"a{job['attempt']}-{dispatch_id[-6:]}"
        handle: WorktreeHandle | None = None
        keep_worktree_mounts_detached = False

        try:
            try:
                base_commit = job["baseCommit"] or self.runtime.resolve_head_commit(repo_path)
                shared_dirs = job["project"].get("readonlyMounts") or []
                handle = self.runtime.prepare_worktree(
                    repo_path=repo_path,
                    base_commit=base_commit,
                    worktree_dir=worktree_dir,
                    branch_name=job["branchName"],
                    shared_dirs=shared_dirs,
                    upstream_commits=job.get("upstreamCommits") or [],
                )
                self.store.mark_dispatch_runtime(dispatch_id, worktree_path=str(handle.worktree_dir), status="running")
            except Exception as exc:
                self.store.finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code="worktree_prepare_failed",
                    summary=str(exc)[:400],
                )
                return

            # Pick model/effort from card override -> workbench defaults
            defaults = self.store.get_setting("model_defaults", {}) or {}
            role_def = defaults.get(role) if isinstance(defaults.get(role), dict) else {}
            model = job.get("modelOverride") or role_def.get("model")
            effort = job.get("effortOverride") or role_def.get("effort")

            # Up to 2 turns inside one dispatch: turn 1 + 1 targeted verify-rework turn (same session!)
            session_id = ""
            rework_feedback = ""
            last_outcome = None
            last_verify = None

            for turn in range(2):
                if self._is_cancelled(dispatch_id, cancel_ev):
                    self.store.finish_dispatch(dispatch_id, passed=False, reason_code="task_cancelled")
                    return

                prompt = build_worker_prompt(
                    task_ref=job["taskRef"],
                    card_id=job["cardId"],
                    card_title=job["cardTitle"],
                    card_summary=job["cardSummary"],
                    workspace=handle.worktree_dir,
                    exclusive_paths=job["paths"],
                    verify_commands=job["verifyCommands"],
                    rework_feedback=rework_feedback,
                )
                outcome = self._worker_runner(
                    cli,
                    workspace=handle.worktree_dir,
                    prompt=prompt,
                    timeout_seconds=job["timeoutSeconds"],
                    model=model,
                    effort=effort,
                    resume_session_id=session_id,
                    on_pid=lambda pid: self.store.mark_dispatch_runtime(dispatch_id, pid=pid),
                    on_progress=lambda p: self.store.update_live_progress(dispatch_id, p),
                    cancel_check=lambda: self._is_cancelled(dispatch_id, cancel_ev),
                )
                last_outcome = outcome
                if outcome.session_id:
                    session_id = outcome.session_id

                if not outcome.completed:
                    self.store.finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=outcome.reason_code or "headless_cli_failed",
                        exit_code=outcome.exit_code,
                        session_id=session_id,
                        actual_model=outcome.actual_model,
                        summary=outcome.summary or outcome.stderr_tail[:400],
                        stats={"elapsedSec": outcome.elapsed_sec, "cpuSeconds": outcome.cpu_seconds, "fsChanges": outcome.fs_changes},
                    )
                    return

                # Run native verification commands BEFORE committing
                self.store.mark_dispatch_runtime(dispatch_id, status="verifying")
                verify_res = self.runtime.run_verification(
                    handle,
                    job["verifyCommands"],
                    job["verifyPythonPath"],
                    cancel_check=lambda: self._is_cancelled(dispatch_id, cancel_ev),
                )
                last_verify = verify_res
                if verify_res.ok:
                    break
                if turn == 0 and verify_res.reason_code == "verify_hook_failed" and not self._is_cancelled(dispatch_id, cancel_ev):
                    # Give the same warm worker 1 fast in-session fix turn with exact traceback
                    fail = verify_res.failure or {}
                    rework_feedback = (
                        f"验收命令 {fail.get('checkName', 'verify')} 退出码 {fail.get('exitCode')}:\n"
                        f"{fail.get('outputPreview', '')}\n请直接定位根因并修复，不要修改批准路径外的文件。"
                    )
                    self.store.mark_dispatch_runtime(dispatch_id, status="running")
                    continue
                self.store.finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=verify_res.reason_code or "verify_hook_failed",
                    exit_code=outcome.exit_code,
                    session_id=session_id,
                    actual_model=outcome.actual_model,
                    summary=outcome.summary,
                    verify_failure=verify_res.failure,
                    stats={"elapsedSec": outcome.elapsed_sec, "cpuSeconds": outcome.cpu_seconds, "fsChanges": outcome.fs_changes},
                )
                return

            # Strict exclusive_paths diff gate + clean commit
            commit_msg = f"teamup({job['taskRef']}/{job['cardId']}): {job['cardTitle'][:80]}"
            diff_res = self.runtime.commit_scoped_changes(handle, job["paths"], commit_msg)
            keep_worktree_mounts_detached = True
            if not diff_res.ok:
                summary_msg = (
                    f"越界文件: {', '.join(diff_res.out_of_scope_paths[:10])}"
                    if diff_res.out_of_scope_paths
                    else (last_outcome.summary if last_outcome else "")
                )
                self.store.finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=diff_res.reason_code,
                    exit_code=last_outcome.exit_code if last_outcome else None,
                    session_id=session_id,
                    actual_model=last_outcome.actual_model if last_outcome else "",
                    summary=summary_msg,
                )
                return

            self.store.finish_dispatch(
                dispatch_id,
                passed=True,
                exit_code=0,
                commit_sha=diff_res.commit_sha,
                session_id=session_id,
                actual_model=last_outcome.actual_model if last_outcome else "",
                summary=last_outcome.summary if last_outcome else "",
                delivery={
                    "changedPaths": diff_res.changed_paths,
                    "changedCount": len(diff_res.changed_paths),
                    "diffStats": diff_res.diff_stats,
                    "verifiedCount": last_verify.passed_count if last_verify else 0,
                },
                stats={
                    "elapsedSec": last_outcome.elapsed_sec if last_outcome else 0.0,
                    "cpuSeconds": last_outcome.cpu_seconds if last_outcome else 0.0,
                    "fsChanges": last_outcome.fs_changes if last_outcome else 0,
                },
            )
        except Exception as exc:
            self.store.finish_dispatch(
                dispatch_id,
                passed=False,
                reason_code="headless_cli_failed",
                summary=str(exc)[:400],
            )
        finally:
            if handle is not None and not keep_worktree_mounts_detached:
                try:
                    self.runtime.detach_mounts(handle)
                except Exception:
                    pass
            with self._lock:
                self._cancel_events.pop(dispatch_id, None)
            self.wake()
