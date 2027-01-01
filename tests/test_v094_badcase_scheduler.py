"""Tests for v0.94 scheduler auth-failure normalization and read-only misdispatch guard."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.runtime import ScopedDiffResult, VerifyResult, WorktreeHandle
from teamupd.scheduler import DispatchScheduler
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome

HINT = "疑似将只读审查误派为 code 卡（已产出只读结论但无代码改动），请改用 artifactType=consult 重新派单"


class _FakeRuntime:
    name = "fake_worktree"

    def __init__(self, *, no_changes: bool = True) -> None:
        self.no_changes = no_changes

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
        if self.no_changes:
            return ScopedDiffResult(ok=False, reason_code="headless_no_project_changes")
        return ScopedDiffResult(ok=True, changed_paths=["src/a.py"], commit_sha="b" * 40)


class BadcaseSchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = TeamUpStore(db_path=self.root / "state.db")
        self.store.create_project(project_id="p1", name="demo", workspace_path=str(self.repo))

    def _claim(self, *, artifact_type: str = "code", max_attempts: int = 2):
        card = {
            "cardId": "c1",
            "title": "task",
            "summary": "do work",
            "paths": ["src/a.py"] if artifact_type == "code" else [],
            "eligibleRoles": ["opencode"],
            "maxAttempts": max_attempts,
            "timeoutSeconds": 60,
        }
        spec = {} if artifact_type == "code" else {"deliverable": "结论"}
        self.store.create_run(
            project_id="p1",
            title="run",
            scope="scope",
            lead_role="codex",
            base_commit="a" * 40,
            artifact_type=artifact_type,
            artifact_spec=spec,
            approval_mode="auto",
            cards=[card],
        )
        job = self.store.claim_next_dispatch(available_roles={"opencode"})
        self.assertIsNotNone(job)
        return job

    def _scheduler(self, outcome: WorkerRunOutcome) -> tuple[DispatchScheduler, mock.Mock]:
        cli = HostCliInfo(role="opencode", configured=True, exe="opencode", status="ready")
        runner = mock.Mock(return_value=outcome)
        sched = DispatchScheduler(
            self.store,
            _FakeRuntime(),
            self.root,
            clis={"opencode": cli},
            worker_runner=runner,
        )
        return sched, runner

    def _run(self, outcome: WorkerRunOutcome, *, artifact_type: str = "code", max_attempts: int = 1):
        job = self._claim(artifact_type=artifact_type, max_attempts=max_attempts)
        sched, runner = self._scheduler(outcome)
        sched._execute_job(job, threading.Event())
        detail = self.store.get_run_detail(job["taskRef"])
        return detail["cards"][0], runner, job

    def test_auth_failure_normalized_from_summary_stdout_and_stderr(self) -> None:
        cases = [
            ("summary", "Error: 401 Authentication required", 0),
            ("summary", "401 Authentication required", 1),
            ("stdout_tail", 'event: {"status": 401, "category": "auth", "message": "token rejected"}', 0),
            ("stderr_tail", "Error: Please use /login to continue", 2),
        ]
        for field, text, exit_code in cases:
            with self.subTest(field=field, text=text, exit_code=exit_code):
                kwargs = {field: text, "summary": text if field == "summary" else "CLI failed"}
                out = WorkerRunOutcome(
                    completed=False,
                    exit_code=exit_code,
                    reason_code="headless_cli_failed",
                    elapsed_sec=45.0,
                    **kwargs,
                )
                card, runner, _ = self._run(out)
                self.assertEqual(card["reasonCode"], "headless_auth_failed")
                self.assertEqual(card["status"], "failed_exhausted")
                runner.assert_called_once()
                self.assertEqual(card["runs"][-1]["reasonCode"], "headless_auth_failed")

    def test_auth_failure_normalized_in_non_code_path_and_ignores_bare_test_401(self) -> None:
        out = WorkerRunOutcome(
            completed=False,
            exit_code=7,
            reason_code="headless_cli_exit_7",
            summary="worker exited",
            stdout_tail='{"status": 401, "category": "auth", "details": "401 Authentication required"}',
            elapsed_sec=45.0,
        )
        card, runner, _ = self._run(out, artifact_type="consult")
        self.assertEqual(card["reasonCode"], "headless_auth_failed")
        self.assertEqual(runner.call_count, 1)

        # Bare HTTP 401 in unit test failure output must NOT trigger headless_auth_failed
        test_fail = WorkerRunOutcome(
            completed=False,
            exit_code=1,
            reason_code="headless_cli_exit_1",
            summary="AssertionError: expected HTTP 401 got 200",
            stdout_tail='{"error": {"code": 401, "message": "mock test assertion"}}',
            elapsed_sec=12.0,
        )
        card_tf, _, _ = self._run(test_fail, artifact_type="consult")
        self.assertEqual(card_tf["reasonCode"], "headless_cli_exit_1")

    def test_auth_normalization_preserves_specific_reasons_and_generic_non_auth(self) -> None:
        perm = WorkerRunOutcome(
            completed=False,
            exit_code=1,
            reason_code="headless_tool_permission_denied",
            summary="401 Authentication required",
        )
        card, _, _ = self._run(perm, artifact_type="consult")
        self.assertEqual(card["reasonCode"], "headless_tool_permission_denied")

        generic = WorkerRunOutcome(
            completed=False,
            exit_code=1,
            reason_code="headless_cli_failed",
            summary="SyntaxError in generated script",
        )
        card2, _, _ = self._run(generic, artifact_type="consult")
        self.assertEqual(card2["reasonCode"], "headless_cli_failed")

    def test_readonly_misdispatch_fail_fast_for_all_signals(self) -> None:
        signals = [
            "只读对抗审查已完成",
            "本轮只读审查结论已给出，未修改任何文件",
            "全程只读未落盘",
            "Read-only review completed.",
            "FINAL VERDICT: PASS",
        ]
        for sig in signals:
            with self.subTest(signal=sig):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                sub_root = Path(temp.name)
                repo = sub_root / "repo"
                repo.mkdir()
                store = TeamUpStore(db_path=sub_root / "state.db")
                store.create_project(project_id="p1", name="demo", workspace_path=str(repo))
                store.create_run(
                    project_id="p1",
                    title="run",
                    scope="scope",
                    lead_role="codex",
                    base_commit="a" * 40,
                    approval_mode="auto",
                    cards=[{
                        "cardId": "c1",
                        "title": "review",
                        "summary": "review",
                        "paths": ["src/a.py"],
                        "eligibleRoles": ["opencode", "dsh"],
                        "maxAttempts": 2,
                        "timeoutSeconds": 60,
                    }],
                )
                job = store.claim_next_dispatch(available_roles={"opencode", "dsh"})
                cli = HostCliInfo(role="opencode", configured=True, exe="opencode", status="ready")
                runner = mock.Mock(return_value=WorkerRunOutcome(
                    completed=True,
                    exit_code=0,
                    reason_code="completed",
                    summary=f"{sig}\n详细审查报告正文...",
                ))
                sched = DispatchScheduler(
                    store, _FakeRuntime(), sub_root,
                    clis={"opencode": cli, "dsh": HostCliInfo(role="dsh", configured=True, exe="dsh", status="ready")},
                    worker_runner=runner,
                )
                sched._execute_job(job, threading.Event())
                detail = store.get_run_detail(job["taskRef"])
                card = detail["cards"][0]
                self.assertEqual(card["status"], "failed_exhausted")
                self.assertEqual(card["reasonCode"], "headless_no_project_changes")
                self.assertEqual(card["attempt"], 1)
                self.assertEqual(card["errorDetail"], HINT)
                self.assertEqual(runner.call_count, 1)
                self.assertIsNone(store.claim_next_dispatch(available_roles={"opencode", "dsh"}))

    def test_normal_code_card_without_changes_still_retries_attempt_2(self) -> None:
        for summary in (
            "我已经梳理了实现思路，准备修改代码逻辑。",
            "由于环境失败报错，未修改任何文件。",
        ):
            with self.subTest(summary=summary):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                sub_root = Path(temp.name)
                repo = sub_root / "repo"
                repo.mkdir()
                store = TeamUpStore(db_path=sub_root / "state.db")
                store.create_project(project_id="p1", name="demo", workspace_path=str(repo))
                store.create_run(
                    project_id="p1",
                    title="run",
                    scope="scope",
                    lead_role="codex",
                    base_commit="a" * 40,
                    approval_mode="auto",
                    cards=[{
                        "cardId": "c1",
                        "title": "code",
                        "summary": "code",
                        "paths": ["src/a.py"],
                        "eligibleRoles": ["opencode"],
                        "maxAttempts": 2,
                        "timeoutSeconds": 60,
                    }],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                cli = HostCliInfo(role="opencode", configured=True, exe="opencode", status="ready")
                runner = mock.Mock(return_value=WorkerRunOutcome(
                    completed=True,
                    exit_code=0,
                    reason_code="completed",
                    summary=summary,
                ))
                sched = DispatchScheduler(store, _FakeRuntime(), sub_root, clis={"opencode": cli}, worker_runner=runner)
                sched._execute_job(job, threading.Event())
                card = store.get_run_detail(job["taskRef"])["cards"][0]
                self.assertEqual(card["status"], "queued")
                self.assertEqual(card["reasonCode"], "headless_no_project_changes")
                self.assertEqual(runner.call_count, 1)
                next_job = store.claim_next_dispatch(available_roles=["opencode"])
                self.assertIsNotNone(next_job)
                self.assertEqual(next_job["attempt"], 2)
                self.assertNotEqual(next_job["dispatchId"], job["dispatchId"])


if __name__ == "__main__":
    unittest.main()
