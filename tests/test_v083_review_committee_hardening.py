"""Tests for v0.8.3 review_committee 2 MiB blob inspect limit and configurable 180s timeout."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from teamupd.review_committee import (
    _DEFAULT_REVIEW_TIMEOUT_SEC,
    _MAX_BLOB_INSPECT_BYTES,
    _configured_review_timeout_sec,
    build_review_brief,
)


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class ReviewCommitteeHardeningTests(unittest.TestCase):
    def test_timeout_default_and_env_clamping(self) -> None:
        self.assertEqual(_DEFAULT_REVIEW_TIMEOUT_SEC, 180)
        self.assertEqual(_MAX_BLOB_INSPECT_BYTES, 2 * 1024 * 1024)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEAMUP_REVIEW_TIMEOUT_SEC", None)
            self.assertEqual(_configured_review_timeout_sec(), 180)

        for bad in ("", "abc", "12.5", "true", "false", "nan"):
            with mock.patch.dict(os.environ, {"TEAMUP_REVIEW_TIMEOUT_SEC": bad}, clear=False):
                self.assertEqual(_configured_review_timeout_sec(), 180, msg=f"bad={bad!r}")

        with mock.patch.dict(os.environ, {"TEAMUP_REVIEW_TIMEOUT_SEC": "5"}, clear=False):
            self.assertEqual(_configured_review_timeout_sec(), 15)
        with mock.patch.dict(os.environ, {"TEAMUP_REVIEW_TIMEOUT_SEC": "9999"}, clear=False):
            self.assertEqual(_configured_review_timeout_sec(), 600)
        with mock.patch.dict(os.environ, {"TEAMUP_REVIEW_TIMEOUT_SEC": "240"}, clear=False):
            self.assertEqual(_configured_review_timeout_sec(), 240)

    def test_350kib_file_emits_redacted_hunks_and_over_2mib_is_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            (repo / "src").mkdir(parents=True, exist_ok=True)
            base_large = ('API_KEY = "sk_untouched_secret_987654"\n') + ("x = 1\n" * 60000) + "VALUE = 'old'\n"
            self.assertGreater(len(base_large.encode("utf-8")), 350 * 1024)
            self.assertLess(len(base_large.encode("utf-8")), 2 * 1024 * 1024)
            (repo / "src" / "large.py").write_text(base_large, encoding="utf-8")
            (repo / "src" / "huge.py").write_text(("y = 2\n" * 360000) + "TAIL = 'old'\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base large"], cwd=repo, check=True, capture_output=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

            (repo / "src" / "large.py").write_text(
                ('API_KEY = "sk_untouched_secret_987654"\n') + ("x = 1\n" * 60000) + "VALUE = 'new'\n",
                encoding="utf-8",
            )
            (repo / "src" / "huge.py").write_text(("y = 2\n" * 360000) + "TAIL = 'new'\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "edit large and huge"], cwd=repo, check=True, capture_output=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

            detail = {
                "taskRef": "TASK-REV2MIB1",
                "title": "Large file hunk review",
                "scope": "Verify 2 MiB inspect limit",
                "baseCommit": base,
                "cards": [{
                    "cardId": "c1",
                    "title": "Update large and huge",
                    "summary": "2-line edits",
                    "assignedRole": "geminiweb",
                    "status": "passed",
                    "paths": ["src/large.py", "src/huge.py"],
                    "commitSha": sha,
                    "delivery": {"verifyPassedCount": 1},
                }],
            }
            brief, _meta = build_review_brief(detail, repo)
            self.assertIn("+VALUE = 'new'", brief)
            self.assertIn("-VALUE = 'old'", brief)
            self.assertNotIn("sk_untouched_secret_987654", brief)
            self.assertIn("exceeds 2048 KiB inspection limit", brief)

    def test_workbench_review_timeout_tracks_backend_and_exceeds_default(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        js_text = (repo_root / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        self.assertNotIn("timeoutMs: 135000", js_text)
        self.assertIn("let reviewTimeoutSec = 180;", js_text)
        self.assertIn("reviewTimeoutSec", (repo_root / "src" / "teamupd" / "server.py").read_text(encoding="utf-8"))
        self.assertIn("Math.max(210000, (Number(reviewTimeoutSec || 180) + 30) * 1000)", js_text)


if __name__ == "__main__":
    unittest.main()
