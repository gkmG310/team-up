"""P1-4 RepoMap symbols and cross-attempt warm handoff tests."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.runtime import LocalWorktreeRuntime, VerifyResult, _run_git
from teamupd.scheduler import DispatchScheduler
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome
from trisession.repo_map import build_repo_map_summary


class TestRepoMapSymbols(unittest.TestCase):
    def test_python_and_typescript_top_level_symbols_with_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (src / "mod.py").write_text(
                "VALUE = 1\n\n"
                "def top_level():\n    return VALUE\n\n"
                "async def fetch_remote():\n    return VALUE\n\n"
                "class Worker:\n    def nested_method(self):\n        return VALUE\n\n"
                "if VALUE:\n    def nested_function():\n        pass\n",
                encoding="utf-8",
            )
            (src / "api.ts").write_text(
                "export function buildThing() {\n}\n\n"
                "export async function loadThing() {\n}\n"
                "export class Widget {}\n"
                "export const answer = 42;\n"
                "export interface Props {\n}\n"
                "export type Identifier = string;\n"
                "const internal = 1;\n"
                "function privateHelper() {}\n"
                "namespace Nested {\n  export function hidden() {}\n}\n",
                encoding="utf-8",
            )

            summary = build_repo_map_summary(root, ["src/mod.py", "src/api.ts"])

            self.assertIn("[SYMBOLS]", summary)
            self.assertIn("src/mod.py:", summary)
            self.assertIn("L3 def top_level", summary)
            self.assertIn("L6 async def fetch_remote", summary)
            self.assertIn("L9 class Worker", summary)
            self.assertNotIn("nested_method", summary)
            self.assertNotIn("nested_function", summary)
            self.assertIn("src/api.ts:", summary)
            self.assertIn("L1 export function buildThing", summary)
            self.assertIn("L4 export async function loadThing", summary)
            self.assertIn("L6 export class Widget", summary)
            self.assertIn("L7 export const answer", summary)
            self.assertIn("L8 export interface Props", summary)
            self.assertIn("L10 export type Identifier", summary)
            self.assertNotIn("privateHelper", summary)
            self.assertNotIn("hidden", summary)

    def test_symbol_map_is_strictly_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("big.py", "big_two.py"):
                (root / name).write_text(
                    "".join(f"def generated_symbol_{idx}():\n    return {idx}\n\n" for idx in range(300)),
                    encoding="utf-8",
                )

            paths = ["big.py", "big_two.py"]
            for requested in (121, 2400, 4000, 9000):
                with self.subTest(requested=requested):
                    summary = build_repo_map_summary(root, paths, max_chars=requested)
                    self.assertLessEqual(len(summary), min(requested, 4000))
                    self.assertTrue(summary.endswith("..."))
            self.assertLessEqual(len(build_repo_map_summary(root, paths, max_chars=2)), 2)


class TestCrossAttemptWarmHandoff(unittest.TestCase):
    @staticmethod
    def _init_git_repo(path: Path) -> str:
        path.mkdir(parents=True)
        _run_git(path, "init", "-b", "main")
        (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (path / "test_app.py").write_text("def test_add():\n    assert True\n", encoding="utf-8")
        _run_git(path, "add", ".")
        _run_git(path, "-c", "user.name=Test", "-c", "user.email=t@local", "commit", "-m", "init")
        return _run_git(path, "rev-parse", "HEAD").stdout.strip()

    def test_failed_attempt_hands_redacted_diff_to_rotated_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = self._init_git_repo(repo)
            data_root = root / "data"
            store = TeamUpStore(data_root / "teamup.sqlite3")
            project = store.create_project(name="WarmHandoff", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"],
                title="Cross role handoff",
                base_commit=base,
                cards=[{
                    "cardId": "c-warm",
                    "title": "Reuse failed work",
                    "paths": ["app.py", "new_module.py"],
                    "eligibleRoles": ["opencode", "kimicode"],
                    "maxAttempts": 2,
                    "verifyCommands": ["python -m pytest -q test_app.py"],
                }],
            )
            runtime = LocalWorktreeRuntime()
            verify_should_fail = True

            def fake_verification(_handle, _commands, _python_paths, **_kwargs):
                if verify_should_fail:
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=1,
                        reason_code="verify_hook_failed",
                        failure={
                            "checkName": "pytest-check",
                            "exitCode": 1,
                            "outputPreview": "AssertionError: expected WARM_HANDOFF_CODE\npassword=do-not-leak",
                            "mutatedWorktree": False,
                            "timedOut": False,
                        },
                    )
                return VerifyResult(ok=True, passed_count=1, total_count=1)

            runtime.run_verification = fake_verification  # type: ignore[method-assign]
            clis = {
                "opencode": HostCliInfo(role="opencode", configured=True, exe="oc.exe", status="ready"),
                "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            }
            scheduler = DispatchScheduler(store, runtime, data_root, clis=clis)

            def failing_worker(_cli, *, workspace, **_kwargs):
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def unfinished():\n"
                    "    api_key = \"handoff-secret-value\"\n"
                    "    return \"WARM_HANDOFF_CODE\"\n",
                    encoding="utf-8",
                )
                (workspace / "new_module.py").write_text(
                    "def from_untracked_file():\n    return \"UNTRACKED_HANDOFF_DIFF\"\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(
                    completed=False,
                    exit_code=1,
                    reason_code="headless_timed_out",
                    elapsed_sec=1200.0,
                    fs_changes=4,
                )

            scheduler._worker_runner = failing_worker
            priority = lambda role: (0 if role == "opencode" else 1,)
            job1 = store.claim_next_dispatch(
                available_roles={"opencode", "kimicode"}, role_priority=priority,
            )
            self.assertIsNotNone(job1)
            self.assertEqual(job1["role"], "opencode")
            scheduler._execute_job(job1, threading.Event())

            key = (job1["runId"], job1["cardId"])
            self.assertIn(key, scheduler._handoff_context)
            handoff = scheduler._handoff_context[key]
            self.assertLessEqual(len(handoff["diff"]), 2500)
            self.assertIn("WARM_HANDOFF_CODE", handoff["diff"])
            self.assertIn("UNTRACKED_HANDOFF_DIFF", handoff["diff"])
            self.assertIn("Untracked: new_module.py", handoff["diffStat"])
            self.assertIn("pytest-check", handoff["verifyFailure"])
            self.assertNotIn("handoff-secret-value", str(handoff))
            self.assertNotIn("do-not-leak", str(handoff))

            verify_should_fail = False
            attempt2_prompts: list[str] = []
            attempt2_initial_source: list[str] = []

            def succeeding_worker(cli, *, workspace, prompt, **_kwargs):
                self.assertEqual(cli.role, "kimicode")
                attempt2_prompts.append(prompt)
                attempt2_initial_source.append((workspace / "app.py").read_text(encoding="utf-8"))
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def unfinished():\n    return \"WARM_HANDOFF_CODE\"\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(completed=True, exit_code=0, elapsed_sec=35.0, fs_changes=2)

            scheduler._worker_runner = succeeding_worker
            job2 = store.claim_next_dispatch(
                available_roles={"opencode", "kimicode"}, role_priority=priority,
            )
            self.assertIsNotNone(job2)
            self.assertEqual(job2["attempt"], 2)
            self.assertEqual(job2["role"], "kimicode")
            scheduler._execute_job(job2, threading.Event())

            self.assertEqual(len(attempt2_prompts), 1)
            prompt = attempt2_prompts[0]
            self.assertIn("跨 Attempt Warm Handoff", prompt)
            self.assertIn("Attempt 1 / opencode", prompt)
            self.assertIn("git diff --stat", prompt)
            self.assertIn("截断统一 diff", prompt)
            self.assertIn("verifyFailure 摘要", prompt)
            self.assertIn("WARM_HANDOFF_CODE", prompt)
            self.assertIn("UNTRACKED_HANDOFF_DIFF", prompt)
            self.assertNotIn("WARM_HANDOFF_CODE", attempt2_initial_source[0])
            self.assertNotIn("handoff-secret-value", prompt)
            self.assertNotIn("do-not-leak", prompt)
            self.assertNotIn(key, scheduler._handoff_context)

            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "passed")
            self.assertEqual(detail["cards"][0]["assignedRole"], "kimicode")

    def test_nonzero_exit_with_written_code_passes_salvage_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = self._init_git_repo(repo)
            data_root = root / "data"
            store = TeamUpStore(data_root / "teamup.sqlite3")
            project = store.create_project(name="SalvageExit", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"],
                title="Salvage nonzero exit",
                base_commit=base,
                cards=[{
                    "cardId": "c-salvage-exit",
                    "title": "Salvage after fetch failed",
                    "paths": ["app.py"],
                    "eligibleRoles": ["kimicode"],
                    "maxAttempts": 1,
                    "verifyCommands": ["python -m pytest -q test_app.py"],
                }],
            )
            runtime = LocalWorktreeRuntime()
            seen_verify_calls: list[list[str]] = []

            def fake_verification(_handle, commands, _python_paths, **_kwargs):
                seen_verify_calls.append(list(commands))
                return VerifyResult(ok=True, passed_count=1, total_count=1)

            runtime.run_verification = fake_verification  # type: ignore[method-assign]
            clis = {
                "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            }
            scheduler = DispatchScheduler(store, runtime, data_root, clis=clis)

            def salvaged_worker(_cli, *, workspace, **_kwargs):
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def salvaged_after_exit():\n    return 42\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(
                    completed=False,
                    exit_code=1,
                    reason_code="headless_cli_exit_1",
                    elapsed_sec=45.0,
                    fs_changes=3,
                    stderr_tail="fetch failed",
                )

            scheduler._worker_runner = salvaged_worker
            job = store.claim_next_dispatch(
                available_roles={"kimicode"}, role_priority=lambda _role: (0,),
            )
            self.assertIsNotNone(job)
            scheduler._execute_job(job, threading.Event())

            self.assertEqual(seen_verify_calls, [["python -m pytest -q test_app.py"]])
            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "passed")
            self.assertEqual(detail["cards"][0]["assignedRole"], "kimicode")
            self.assertTrue(detail["cards"][0]["delivery"]["salvaged"])
            self.assertEqual(detail["cards"][0]["delivery"]["salvageReasonCode"], "headless_cli_exit_1")
            self.assertEqual(detail["cards"][0]["delivery"]["salvageExitCode"], 1)
            insp = store.get_run_inspect(run["taskRef"], card_id="c-salvage-exit")
            self.assertEqual(len(insp["cards"]), 1)
            dispatch_view = insp["cards"][0]["dispatches"][0]
            self.assertTrue(dispatch_view["salvaged"])
            self.assertEqual(dispatch_view["exitCode"], 1)
            self.assertTrue(dispatch_view["summary"].startswith("[非零退出兜底验收通过]"))
            self.assertIn("fetch failed", dispatch_view["summary"])
            self.assertNotIn("[超时/静默兜底验收通过]", dispatch_view["summary"])
            self.assertNotIn((job["runId"], job["cardId"]), scheduler._handoff_context)

    def test_nonzero_exit_salvage_detach_repo_map_failure_blocks_verify_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = self._init_git_repo(repo)
            data_root = root / "data"
            store = TeamUpStore(data_root / "teamup.sqlite3")
            project = store.create_project(name="SalvageDetach", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"],
                title="Salvage detach failure",
                base_commit=base,
                cards=[{
                    "cardId": "c-salvage-detach",
                    "title": "Detach fails twice",
                    "paths": ["app.py"],
                    "eligibleRoles": ["kimicode"],
                    "maxAttempts": 1,
                    "verifyCommands": ["python -m pytest -q test_app.py"],
                }],
            )
            runtime = LocalWorktreeRuntime()
            verify_calls: list[list[str]] = []

            def fake_verification(_handle, commands, _python_paths, **_kwargs):
                verify_calls.append(list(commands))
                return VerifyResult(ok=True, passed_count=1, total_count=1)

            runtime.run_verification = fake_verification  # type: ignore[method-assign]
            detach_calls: list[int] = []

            def failing_detach(_handle):
                detach_calls.append(1)
                return False

            runtime.detach_repo_map = failing_detach  # type: ignore[method-assign]
            clis = {
                "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            }
            scheduler = DispatchScheduler(store, runtime, data_root, clis=clis)

            def salvaged_worker(_cli, *, workspace, **_kwargs):
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def unverified_change():\n    return 1\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(
                    completed=False,
                    exit_code=1,
                    reason_code="headless_cli_exit_1",
                    elapsed_sec=30.0,
                    fs_changes=2,
                )

            scheduler._worker_runner = salvaged_worker
            job = store.claim_next_dispatch(
                available_roles={"kimicode"}, role_priority=lambda _role: (0,),
            )
            self.assertIsNotNone(job)
            scheduler._execute_job(job, threading.Event())

            self.assertGreaterEqual(len(detach_calls), 2)
            self.assertEqual(verify_calls, [])
            insp = store.get_run_inspect(run["taskRef"], card_id="c-salvage-detach")
            card_view = insp["cards"][0]
            self.assertEqual(card_view["status"], "failed_exhausted")
            self.assertEqual(card_view["reasonCode"], "worktree_prepare_failed")
            dispatch_view = card_view["dispatches"][0]
            self.assertEqual(dispatch_view["status"], "failed")
            self.assertEqual(dispatch_view["reasonCode"], "worktree_prepare_failed")
            self.assertFalse(dispatch_view["salvaged"])
            self.assertIsNone(dispatch_view["commitSha"])
            self.assertIsNone(card_view["commitSha"])
            self.assertIsNone(card_view["delivery"])
            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "failed_exhausted")
            self.assertEqual(detail["cards"][0]["reasonCode"], "worktree_prepare_failed")
            head_after = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(head_after, base)

    def test_nonzero_exit_failed_verify_hands_off_to_next_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = self._init_git_repo(repo)
            data_root = root / "data"
            store = TeamUpStore(data_root / "teamup.sqlite3")
            project = store.create_project(name="HandoffExit", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"],
                title="Handoff nonzero exit",
                base_commit=base,
                cards=[{
                    "cardId": "c-handoff-exit",
                    "title": "Handoff half done",
                    "paths": ["app.py", "new_module.py"],
                    "eligibleRoles": ["opencode", "kimicode"],
                    "maxAttempts": 2,
                    "verifyCommands": ["python -m pytest -q test_app.py"],
                }],
            )
            runtime = LocalWorktreeRuntime()
            verify_should_fail = True

            def fake_verification(_handle, _commands, _python_paths, **_kwargs):
                if verify_should_fail:
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=1,
                        reason_code="verify_hook_failed",
                        failure={
                            "checkName": "pytest-check",
                            "exitCode": 1,
                            "outputPreview": "AssertionError: expected WARM_HANDOFF_CODE\npassword=do-not-leak",
                            "mutatedWorktree": False,
                            "timedOut": False,
                        },
                    )
                return VerifyResult(ok=True, passed_count=1, total_count=1)

            runtime.run_verification = fake_verification  # type: ignore[method-assign]
            clis = {
                "opencode": HostCliInfo(role="opencode", configured=True, exe="oc.exe", status="ready"),
                "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            }
            scheduler = DispatchScheduler(store, runtime, data_root, clis=clis)

            def failing_worker(_cli, *, workspace, **_kwargs):
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def unfinished():\n"
                    "    api_key = \"handoff-secret-value\"\n"
                    "    return \"WARM_HANDOFF_CODE\"\n",
                    encoding="utf-8",
                )
                (workspace / "new_module.py").write_text(
                    "def from_untracked_file():\n    return \"UNTRACKED_HANDOFF_DIFF\"\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(
                    completed=False,
                    exit_code=1,
                    reason_code="headless_cli_exit_1",
                    elapsed_sec=120.0,
                    fs_changes=4,
                    stderr_tail="fetch failed",
                )

            scheduler._worker_runner = failing_worker
            priority = lambda role: (0 if role == "opencode" else 1,)
            job1 = store.claim_next_dispatch(
                available_roles={"opencode", "kimicode"}, role_priority=priority,
            )
            self.assertIsNotNone(job1)
            self.assertEqual(job1["role"], "opencode")
            scheduler._execute_job(job1, threading.Event())

            detail_after_attempt1 = store.get_run_detail(run["taskRef"])
            self.assertNotEqual(detail_after_attempt1["cards"][0]["status"], "passed")
            key = (job1["runId"], job1["cardId"])
            self.assertIn(key, scheduler._handoff_context)
            handoff = scheduler._handoff_context[key]
            self.assertEqual(handoff["reasonCode"], "headless_cli_exit_1")
            self.assertLessEqual(len(handoff["diff"]), 2500)
            self.assertIn("WARM_HANDOFF_CODE", handoff["diff"])
            self.assertIn("UNTRACKED_HANDOFF_DIFF", handoff["diff"])
            self.assertIn("Untracked: new_module.py", handoff["diffStat"])
            self.assertIn("pytest-check", handoff["verifyFailure"])
            self.assertNotIn("handoff-secret-value", str(handoff))
            self.assertNotIn("do-not-leak", str(handoff))

            verify_should_fail = False
            attempt2_prompts: list[str] = []
            attempt2_initial_source: list[str] = []

            def succeeding_worker(cli, *, workspace, prompt, **_kwargs):
                self.assertEqual(cli.role, "kimicode")
                attempt2_prompts.append(prompt)
                attempt2_initial_source.append((workspace / "app.py").read_text(encoding="utf-8"))
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def unfinished():\n    return \"WARM_HANDOFF_CODE\"\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(completed=True, exit_code=0, elapsed_sec=35.0, fs_changes=2)

            scheduler._worker_runner = succeeding_worker
            job2 = store.claim_next_dispatch(
                available_roles={"opencode", "kimicode"}, role_priority=priority,
            )
            self.assertIsNotNone(job2)
            self.assertEqual(job2["attempt"], 2)
            self.assertEqual(job2["role"], "kimicode")
            scheduler._execute_job(job2, threading.Event())

            self.assertEqual(len(attempt2_prompts), 1)
            prompt = attempt2_prompts[0]
            self.assertIn("跨 Attempt Warm Handoff", prompt)
            self.assertIn("Attempt 1 / opencode", prompt)
            self.assertIn("verifyFailure 摘要", prompt)
            self.assertIn("WARM_HANDOFF_CODE", prompt)
            self.assertIn("UNTRACKED_HANDOFF_DIFF", prompt)
            self.assertNotIn("WARM_HANDOFF_CODE", attempt2_initial_source[0])
            self.assertNotIn("handoff-secret-value", prompt)
            self.assertNotIn("do-not-leak", prompt)
            self.assertNotIn(key, scheduler._handoff_context)

            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "passed")
            self.assertEqual(detail["cards"][0]["assignedRole"], "kimicode")

    def test_nonzero_exit_without_verify_commands_never_marks_green_only_hands_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = self._init_git_repo(repo)
            data_root = root / "data"
            store = TeamUpStore(data_root / "teamup.sqlite3")
            project = store.create_project(name="NoVerifyExit", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"],
                title="No verify nonzero exit",
                base_commit=base,
                cards=[{
                    "cardId": "c-noverify-exit",
                    "title": "Unchecked code must not be green",
                    "paths": ["app.py"],
                    "eligibleRoles": ["kimicode"],
                    "maxAttempts": 1,
                    "verifyCommands": [],
                }],
            )
            runtime = LocalWorktreeRuntime()
            verify_calls: list[list[str]] = []

            def forbidden_verification(_handle, commands, _python_paths, **_kwargs):
                verify_calls.append(list(commands))
                return VerifyResult(ok=True, passed_count=0, total_count=0)

            runtime.run_verification = forbidden_verification  # type: ignore[method-assign]
            clis = {
                "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
            }
            scheduler = DispatchScheduler(store, runtime, data_root, clis=clis)

            def unchecked_worker(_cli, *, workspace, **_kwargs):
                (workspace / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def should_not_be_green():\n    return 1\n",
                    encoding="utf-8",
                )
                return WorkerRunOutcome(
                    completed=False,
                    exit_code=1,
                    reason_code="headless_cli_exit_1",
                    elapsed_sec=45.0,
                    fs_changes=3,
                    stderr_tail="fetch failed",
                )

            scheduler._worker_runner = unchecked_worker
            job = store.claim_next_dispatch(
                available_roles={"kimicode"}, role_priority=lambda _role: (0,),
            )
            self.assertIsNotNone(job)
            scheduler._execute_job(job, threading.Event())

            self.assertEqual(verify_calls, [])
            key = (job["runId"], job["cardId"])
            self.assertIn(key, scheduler._handoff_context)
            handoff = scheduler._handoff_context[key]
            self.assertEqual(handoff["reasonCode"], "headless_cli_exit_1")
            self.assertIn("should_not_be_green", handoff["diff"])

            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["status"], "failed")
            self.assertEqual(detail["cards"][0]["status"], "failed_exhausted")
            self.assertIsNone(detail["cards"][0].get("delivery"))
            self.assertEqual(detail["cards"][0]["runs"][0]["reasonCode"], "headless_cli_exit_1")
            insp = store.get_run_inspect(run["taskRef"], card_id="c-noverify-exit")
            self.assertFalse(insp["cards"][0]["dispatches"][0]["salvaged"])


if __name__ == "__main__":
    unittest.main()
