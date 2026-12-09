from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.runtime import LocalWorktreeRuntime, _run_git
from teamupd.store import TeamUpStore
from trisession.readable_diff import redact, redact_document, redact_secrets_only


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True)
    _run_git(path, "init", "-b", "main")
    (path / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    (path / "other.py").write_text("OTHER = 0\n", encoding="utf-8")
    _run_git(path, "add", ".")
    _run_git(path, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "init")
    return _run_git(path, "rev-parse", "HEAD").stdout.strip()


class NumericTokenRedactionTest(unittest.TestCase):
    def test_numeric_token_metrics_survive_json_and_kv_forms(self) -> None:
        keys = (
            "inputTokens", "outputTokens", "cachedTokens", "totalTokens",
            "total_tokens", "token_count", "max_tokens",
        )
        for fn in (redact, redact_document, redact_secrets_only):
            for key in keys:
                for line in (f'"{key}": 1234', f"'{key}': 1234", f"{key}=1234", f"{key}: 1234"):
                    with self.subTest(fn=fn.__name__, line=line):
                        out = fn(line)
                        self.assertIn("1234", out)
                        self.assertNotIn("[SECRET_REDACTED]", out)

        metrics = {key: 1000 + idx for idx, key in enumerate(keys)}
        encoded = json.dumps(metrics)
        for fn in (redact, redact_document, redact_secrets_only):
            self.assertEqual(fn(encoded), encoded)

    def test_real_secrets_and_non_metric_numbers_stay_redacted(self) -> None:
        text = (
            'sk-live-1234567890abcdef\n'
            'Authorization: Bearer abcdef1234567890\n'
            '{"api_key":"json-api-secret", "token":"json-token-secret", "password": 1234, "inputTokens":"1234"}\n'
            'password=kv-password-secret\n'
            '-----BEGIN PRIVATE KEY-----\n'
            'private-key-body-that-must-not-leak\n'
            '-----END PRIVATE KEY-----\n'
        )
        for fn in (redact_document, redact_secrets_only):
            out = fn(text)
            for secret in (
                "sk-live-1234567890abcdef", "abcdef1234567890", "json-api-secret",
                "json-token-secret", "kv-password-secret", "private-key-body-that-must-not-leak",
            ):
                self.assertNotIn(secret, out)
            self.assertNotIn('"password": 1234', out)
            self.assertNotIn('"inputTokens":"1234"', out)
            self.assertIn("[SECRET_REDACTED]", out)


class WorktreePruningTest(unittest.TestCase):
    def test_prune_detaches_nested_junctions_without_touching_sources(self) -> None:
        runtime = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo)
            shared = root / "shared"
            nested_shared = root / "nested-shared"
            (shared / "deep").mkdir(parents=True)
            nested_shared.mkdir()
            marker = shared / "deep" / "marker.txt"
            nested_marker = nested_shared / "keep.txt"
            marker.write_text("KEEP_SHARED", encoding="utf-8")
            nested_marker.write_text("KEEP_NESTED", encoding="utf-8")
            worktree = root / "data" / "worktrees" / "TASK-X" / "card" / "a1"
            handle = runtime.prepare_worktree(
                repo, base, worktree, "teamup/task-x/card/a1",
                [{"target": ".deps", "source": str(shared)}],
            )
            nested_link = worktree / "nested" / "linked"
            nested_link.parent.mkdir()
            self.assertTrue(runtime._link_directory(nested_shared, nested_link))
            self.assertEqual((worktree / ".deps" / "deep" / "marker.txt").read_text(encoding="utf-8"), "KEEP_SHARED")

            runtime.prune_worktree(repo, worktree, handle.branch_name)

            self.assertFalse(os.path.lexists(worktree))
            self.assertEqual(marker.read_text(encoding="utf-8"), "KEEP_SHARED")
            self.assertEqual(nested_marker.read_text(encoding="utf-8"), "KEEP_NESTED")

    def test_accept_prunes_worktree_but_commit_diff_remains_readable(self) -> None:
        runtime = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo)
            store = TeamUpStore(root / "data" / "teamup.sqlite3")
            project = store.create_project(name="AcceptGC", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"], title="Accept GC", base_commit=base,
                cards=[{"cardId": "c1", "title": "C1", "paths": ["app.py"], "eligibleRoles": ["opencode"]}],
            )
            job = store.claim_next_dispatch(available_roles={"opencode"})
            self.assertIsNotNone(job)
            worktree = root / "data" / "worktrees" / run["taskRef"] / "c1" / "a1"
            handle = runtime.prepare_worktree(repo, base, worktree, job["branchName"])
            store.mark_dispatch_runtime(job["dispatchId"], worktree_path=str(worktree))
            (worktree / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            committed = runtime.commit_scoped_changes(handle, ["app.py"], "change value")
            self.assertTrue(committed.ok)
            store.finish_dispatch(job["dispatchId"], passed=True, commit_sha=committed.commit_sha)
            self.assertTrue(worktree.is_dir())

            accepted, _, newly_accepted = store.accept_run_safely(run["taskRef"], runtime)

            self.assertTrue(newly_accepted)
            self.assertEqual(accepted["status"], "accepted")
            self.assertFalse(worktree.exists())
            card = accepted["cards"][0]
            self.assertEqual(card["commitSha"], committed.commit_sha)
            self.assertEqual(card["worktreePath"], str(worktree))
            diff = runtime.read_diff(repo, base, committed.commit_sha, worktree_dir=worktree)
            self.assertIn("VALUE = 1", diff["files"][0]["unified"])
            self.assertEqual(
                _run_git(repo, "rev-parse", handle.branch_name).stdout.strip(),
                committed.commit_sha,
            )

    def test_cancel_preserves_unmerged_passed_and_never_prunes_running_runs(self) -> None:
        runtime = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo)
            store = TeamUpStore(root / "data" / "teamup.sqlite3")
            project = store.create_project(name="CancelGC", workspace_path=str(repo))
            run = store.create_run(
                project_id=project["project_id"], title="Cancel GC", base_commit=base,
                cards=[
                    {"cardId": "passed", "title": "Passed", "paths": ["app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "active", "title": "Active", "paths": ["other.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            passed_job = store.claim_next_dispatch(available_roles={"opencode", "kimicode"})
            active_job = store.claim_next_dispatch(available_roles={"opencode", "kimicode"})
            self.assertIsNotNone(passed_job)
            self.assertIsNotNone(active_job)
            passed_wt = root / "data" / "worktrees" / run["taskRef"] / "passed" / "a1"
            active_wt = root / "data" / "worktrees" / run["taskRef"] / "active" / "a1"
            passed_handle = runtime.prepare_worktree(repo, base, passed_wt, passed_job["branchName"])
            runtime.prepare_worktree(repo, base, active_wt, active_job["branchName"])
            store.mark_dispatch_runtime(passed_job["dispatchId"], worktree_path=str(passed_wt))
            store.mark_dispatch_runtime(active_job["dispatchId"], worktree_path=str(active_wt))
            (passed_wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            committed = runtime.commit_scoped_changes(passed_handle, ["app.py"], "unmerged passed work")
            store.finish_dispatch(passed_job["dispatchId"], passed=True, commit_sha=committed.commit_sha)

            other_run = store.create_run(
                project_id=project["project_id"], title="Still running", base_commit=base,
                cards=[{"cardId": "running", "title": "Running", "paths": ["running.py"], "eligibleRoles": ["dsh"]}],
            )
            running_job = store.claim_next_dispatch(available_roles={"dsh"})
            running_wt = root / "data" / "worktrees" / other_run["taskRef"] / "running" / "a1"
            running_handle = runtime.prepare_worktree(repo, base, running_wt, running_job["branchName"])
            store.mark_dispatch_runtime(running_job["dispatchId"], worktree_path=str(running_wt))
            store.prune_terminal_worktrees(runtime)
            self.assertTrue(running_wt.is_dir())
            self.assertTrue(passed_wt.is_dir())

            cancelled, _, _ = store.cancel_run(run["taskRef"], runtime=runtime)

            self.assertEqual(cancelled["status"], "cancelled")
            self.assertFalse(active_wt.exists())
            self.assertTrue(passed_wt.is_dir())
            self.assertTrue(running_wt.is_dir())
            diff = runtime.read_diff(repo, base, committed.commit_sha, worktree_dir=passed_wt)
            self.assertIn("VALUE = 2", diff["files"][0]["unified"])
            runtime.prune_worktree(repo, passed_wt)
            runtime.prune_worktree(repo, running_handle.worktree_dir)


if __name__ == "__main__":
    unittest.main()
