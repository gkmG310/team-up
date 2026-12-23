"""Offline stdlib unittest suite for GitHub PR delivery and SHA-deduped PR review."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from teamupd.github_pr import (
    create_or_update_github_pr,
    is_valid_git_branch_name,
    run_deduped_pr_review,
)


class TestCreateOrUpdateGithubPr(unittest.TestCase):
    def test_dry_run_returns_preview_without_running_gh(self) -> None:
        called: list[list[str]] = []

        def fake_runner(argv: list[str], **_kwargs: object) -> SimpleNamespace:
            called.append(list(argv))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        res = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-001",
            title="feat: add github pr delivery\nwith newline",
            body="summary",
            base_branch="main",
            head_branch="feat/pr-delivery",
            draft=True,
            dry_run=True,
            runner=fake_runner,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "dry_run")
        self.assertEqual(res["headBranch"], "feat/pr-delivery")
        self.assertEqual(res["baseBranch"], "main")
        self.assertEqual(res["title"], "feat: add github pr delivery with newline")
        self.assertTrue(res["draft"])
        self.assertIn("--draft", res["commandPreview"])
        self.assertIn("--body-file", res["commandPreview"])
        self.assertEqual(called, [])

    def test_create_new_pr_and_redact_body_via_stdin(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake_runner(argv: list[str], *, input: str | None = None, **_kwargs: object) -> SimpleNamespace:
            calls.append((list(argv), input))
            if argv[:3] == ["gh", "pr", "list"]:
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")
            if argv[:3] == ["gh", "pr", "create"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout="https://github.com/acme/teamup/pull/128\n",
                    stderr="",
                )
            raise AssertionError(f"unexpected argv: {argv}")

        secret_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        res = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-002",
            title="feat: native PR create",
            body=f"Changes ready. Token={secret_tok}",
            base_branch="main",
            head_branch="teamup/feat-create",
            draft=False,
            runner=fake_runner,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "created")
        self.assertEqual(res["number"], 128)
        self.assertEqual(res["url"], "https://github.com/acme/teamup/pull/128")
        self.assertEqual(len(calls), 2)
        create_argv, create_stdin = calls[1]
        self.assertIn("--body-file", create_argv)
        self.assertIn("-", create_argv)
        self.assertNotIn(secret_tok, " ".join(create_argv))
        assert create_stdin is not None
        self.assertNotIn(secret_tok, create_stdin)

    def test_update_existing_open_pr(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake_runner(argv: list[str], *, input: str | None = None, **_kwargs: object) -> SimpleNamespace:
            calls.append((list(argv), input))
            if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
                return SimpleNamespace(returncode=0, stdout="teamup/existing-pr\n", stderr="")
            if argv[:3] == ["gh", "pr", "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([
                        {"number": 77, "url": "https://github.com/acme/teamup/pull/77", "title": "old"}
                    ]),
                    stderr="",
                )
            if argv[:4] == ["gh", "pr", "edit", "77"]:
                return SimpleNamespace(returncode=0, stdout="https://github.com/acme/teamup/pull/77\n", stderr="")
            raise AssertionError(f"unexpected argv: {argv}")

        res = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-003",
            title="feat: updated PR title",
            body="updated body",
            base_branch="main",
            head_branch="",
            runner=fake_runner,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "updated")
        self.assertEqual(res["number"], 77)
        self.assertEqual(res["url"], "https://github.com/acme/teamup/pull/77")
        self.assertEqual(res["headBranch"], "teamup/existing-pr")
        self.assertEqual(calls[2][1], "updated body")

    def test_reject_invalid_branch_option_injection_and_same_branch(self) -> None:
        for bad in ("--evil", "-b", "a..b", "bad branch", "feat\nwhoami", "HEAD/.."):
            self.assertFalse(is_valid_git_branch_name(bad))
            res = create_or_update_github_pr(
                REPO_ROOT,
                task_ref="TASK-004",
                title="test",
                base_branch="main",
                head_branch=bad,
                dry_run=True,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "invalid_head_branch")

        res_base = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-004",
            title="test",
            base_branch="--inject",
            head_branch="feat/ok",
            dry_run=True,
        )
        self.assertFalse(res_base["ok"])
        self.assertEqual(res_base["code"], "invalid_base_branch")

        res_same = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-004",
            title="test",
            base_branch="main",
            head_branch="main",
            dry_run=True,
        )
        self.assertFalse(res_same["ok"])
        self.assertEqual(res_same["code"], "same_branch")

        # Detached HEAD rejected when resolving current branch
        def detached_runner(argv: list[str], **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(returncode=0, stdout="HEAD\n", stderr="")

        res_detached = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-004",
            title="test",
            base_branch="main",
            head_branch="",
            runner=detached_runner,
        )
        self.assertFalse(res_detached["ok"])
        self.assertEqual(res_detached["code"], "detached_head")

    def test_missing_gh_and_secret_redaction_on_error(self) -> None:
        with mock.patch("teamupd.github_pr.shutil.which", return_value=None):
            res = create_or_update_github_pr(
                REPO_ROOT,
                task_ref="TASK-005",
                title="test missing gh",
                base_branch="main",
                head_branch="feat/no-gh",
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "gh_not_found")

        secret_tok = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"

        def failing_runner(argv: list[str], **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=f"HTTP 401 authentication failed for token {secret_tok}",
            )

        res_err = create_or_update_github_pr(
            REPO_ROOT,
            task_ref="TASK-006",
            title="test auth err",
            base_branch="main",
            head_branch="feat/auth-err",
            runner=failing_runner,
        )
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["code"], "gh_auth_error")
        self.assertNotIn(secret_tok, res_err["error"])


class TestRunDedupedPrReview(unittest.TestCase):
    def test_first_review_same_sha_dedup_and_new_sha_rereview(self) -> None:
        sha1 = "a" * 40
        sha2 = "b" * 40
        review_calls: list[dict[str, object]] = []

        def fake_fetch(repo: str, pr_number: int) -> dict[str, object]:
            return {
                "repo": repo,
                "prNumber": pr_number,
                "headSha": sha1,
                "title": "PR #42",
            }

        def fake_reviewer(meta: dict[str, object]) -> dict[str, object]:
            review_calls.append(dict(meta))
            if meta.get("headSha") == sha1:
                return {
                    "verdict": "approved",
                    "summary": "LGTM on sha1",
                    "findings": [],
                    "reviewer_role": "codex",
                }
            return {
                "verdict": "changes_requested",
                "summary": "Found 1 issue on sha2",
                "findings": [{"file": "src/app.py", "message": "fix edge case"}],
                "reviewer_role": "codex",
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pr_reviews.sqlite3"

            # 1) First review via fetch_fn
            r1 = run_deduped_pr_review(
                db_path,
                repo="acme/teamup",
                pr_number=42,
                fetch_fn=fake_fetch,
                reviewer_fn=fake_reviewer,
            )
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["deduplicated"])
            self.assertEqual(r1["sha"], sha1)
            self.assertEqual(r1["verdict"], "approved")
            self.assertEqual(r1["summary"], "LGTM on sha1")
            self.assertEqual(r1["findings"], [])
            self.assertEqual(len(review_calls), 1)

            # 2) Second review on same SHA -> deduplicated without invoking reviewer_fn
            r2 = run_deduped_pr_review(
                db_path,
                repo="acme/teamup",
                pr_number=42,
                head_sha=sha1,
                reviewer_fn=fake_reviewer,
            )
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["deduplicated"])
            self.assertEqual(r2["sha"], sha1)
            self.assertEqual(r2["verdict"], "approved")
            self.assertEqual(r2["summary"], "LGTM on sha1")
            self.assertEqual(len(review_calls), 1)

            # 3) New SHA -> re-reviews and records new terminal verdict
            r3 = run_deduped_pr_review(
                db_path,
                repo="acme/teamup",
                pr_number=42,
                head_sha=sha2,
                reviewer_fn=fake_reviewer,
            )
            self.assertTrue(r3["ok"])
            self.assertFalse(r3["deduplicated"])
            self.assertEqual(r3["sha"], sha2)
            self.assertEqual(r3["verdict"], "changes_requested")
            self.assertEqual(len(r3["findings"]), 1)
            self.assertEqual(len(review_calls), 2)

    def test_files_are_pure_lf(self) -> None:
        for rel in ("src/teamupd/github_pr.py", "tests/test_v087_github_pr.py"):
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {rel}")


if __name__ == "__main__":
    unittest.main()
