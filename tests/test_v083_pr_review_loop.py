"""Offline unit tests for GitHub PR SHA-deduplicated review loop."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from teamupd.pr_review_loop import (
    PrReviewLedger,
    fetch_pr_metadata,
    parse_gh_pr_json,
)


class TestPrReviewLoop(unittest.TestCase):
    def test_completed_verdicts_skip_same_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            for idx, verdict in enumerate(("approved", "changes_requested", "commented"), start=1):
                sha = f"a1b2c3d{idx:03x}"
                first = ledger.should_review("acme/team-up", idx, sha)
                self.assertTrue(first["shouldReview"])
                self.assertEqual(first["reason"], "new_head_sha")
                self.assertIsNone(first["previousVerdict"])

                ledger.record_review(
                    "acme/team-up",
                    idx,
                    sha.upper(),
                    verdict=verdict,
                    reviewer_role="codex",
                    summary=f"Review {verdict}",
                    findings_count=idx - 1,
                    review_id=f"rev-{idx}",
                )

                again = ledger.should_review("acme/team-up", idx, sha)
                self.assertFalse(again["shouldReview"])
                self.assertEqual(again["reason"], "already_reviewed_sha")
                self.assertEqual(again["previousVerdict"], verdict)

    def test_new_head_sha_triggers_review_and_preserves_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
            t1 = t0 + timedelta(minutes=5)

            ledger.record_review(
                "acme/team-up",
                42,
                "1111111aaaaaaa",
                verdict="changes_requested",
                reviewer_role="codex",
                summary="Need tests",
                findings_count=2,
                updated_at=t0,
            )
            check_new = ledger.should_review("acme/team-up", 42, "2222222bbbbbbb")
            self.assertTrue(check_new["shouldReview"])
            self.assertEqual(check_new["reason"], "new_head_sha")

            ledger.record_review(
                "acme/team-up",
                42,
                "2222222bbbbbbb",
                verdict="approved",
                reviewer_role="codex",
                summary="Looks good",
                findings_count=0,
                updated_at=t1,
            )
            history = ledger.list_pr_history("acme/team-up", 42, limit=10)
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0]["headSha"], "2222222bbbbbbb")
            self.assertEqual(history[0]["verdict"], "approved")
            self.assertEqual(history[1]["headSha"], "1111111aaaaaaa")
            self.assertEqual(history[1]["verdict"], "changes_requested")

    def test_cross_repo_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            sha = "abcdef1234567"
            ledger.record_review("org-a/repo", 7, sha, verdict="approved", summary="ok")
            same_repo = ledger.should_review("org-a/repo", 7, sha)
            other_repo = ledger.should_review("org-b/repo", 7, sha)
            self.assertFalse(same_repo["shouldReview"])
            self.assertTrue(other_repo["shouldReview"])
            self.assertEqual(other_repo["reason"], "new_head_sha")

    def test_error_in_progress_and_force_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            t0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)

            # error -> retry_after_error
            ledger.record_review("acme/app", 10, "deadbeef", verdict="error", summary="timeout", updated_at=t0)
            res_err = ledger.should_review("acme/app", 10, "deadbeef")
            self.assertTrue(res_err["shouldReview"])
            self.assertEqual(res_err["reason"], "retry_after_error")
            self.assertEqual(res_err["previousVerdict"], "error")

            # in_progress -> skipped before stale threshold, retried after stale threshold
            ledger.record_review("acme/app", 11, "cafebabe", verdict="in_progress", summary="running", updated_at=t0)
            res_fresh = ledger.should_review(
                "acme/app", 11, "cafebabe", stale_in_progress_sec=1800, now=t0 + timedelta(seconds=300)
            )
            self.assertFalse(res_fresh["shouldReview"])
            self.assertEqual(res_fresh["reason"], "review_in_progress")

            res_stale = ledger.should_review(
                "acme/app", 11, "cafebabe", stale_in_progress_sec=1800, now=t0 + timedelta(seconds=1801)
            )
            self.assertTrue(res_stale["shouldReview"])
            self.assertEqual(res_stale["reason"], "stale_in_progress")

            # force=True overrides completed
            ledger.record_review("acme/app", 12, "feedface", verdict="approved", summary="done", updated_at=t0)
            res_forced = ledger.should_review("acme/app", 12, "feedface", force=True)
            self.assertTrue(res_forced["shouldReview"])
            self.assertEqual(res_forced["reason"], "forced")
            self.assertEqual(res_forced["previousVerdict"], "approved")

    def test_validation_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            for bad_repo in ("", "noslash", "https://github.com/a/b", "../evil/repo", "a/b c", "a/.."):
                with self.assertRaises(ValueError):
                    ledger.should_review(bad_repo, 1, "abcdef1")
            for bad_pr in (0, -5, True, False, "1"):  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ledger.should_review("acme/repo", bad_pr, "abcdef1")  # type: ignore[arg-type]
            for bad_sha in ("", "123456", "g1234567", "a" * 41, "abc def1"):
                with self.assertRaises(ValueError):
                    ledger.should_review("acme/repo", 1, bad_sha)
            with self.assertRaises(ValueError):
                ledger.record_review("acme/repo", 1, "abcdef1", verdict="lgtm")
            with self.assertRaises(ValueError):
                ledger.record_review("acme/repo", 1, "abcdef1", verdict="approved", findings_count=-1)

    def test_record_review_redacts_secrets_on_disk(self) -> None:
        fake_ghp = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
        fake_sk = "sk-proj-SECRETTOKENVALUE9876543210ABCDEF"
        fake_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pr_reviews.db"
            ledger = PrReviewLedger(db_path)
            rec = ledger.record_review(
                "acme/repo",
                99,
                "1234567890abcdef",
                verdict="commented",
                summary=f"Found leaked {fake_ghp} and {fake_sk} and {fake_pem}",
            )
            self.assertNotIn(fake_ghp, rec["summary"])
            self.assertNotIn(fake_sk, rec["summary"])
            self.assertNotIn("MIIEpAIBAAKCAQEA", rec["summary"])

            # Verify raw SQLite rows also do not store plaintext secrets
            conn = sqlite3.connect(str(db_path))
            try:
                rows = conn.execute("SELECT summary FROM pr_reviews").fetchall()
                ev_rows = conn.execute("SELECT summary FROM pr_review_events").fetchall()
            finally:
                conn.close()
            stored = "\n".join(r[0] for r in (*rows, *ev_rows))
            self.assertNotIn(fake_ghp, stored)
            self.assertNotIn(fake_sk, stored)
            self.assertNotIn("MIIEpAIBAAKCAQEA", stored)

    def test_parse_gh_pr_json_and_fetch_pr_metadata(self) -> None:
        payload = json.dumps({
            "number": 128,
            "title": "Add PR SHA dedup loop",
            "headRefOid": "ABCDEF1234567890",
            "baseRefName": "main",
            "headRefName": "feat/pr-loop",
            "url": "https://github.com/acme/team-up/pull/128",
            "state": "OPEN",
        })
        parsed = parse_gh_pr_json(payload)
        self.assertEqual(parsed["prNumber"], 128)
        self.assertEqual(parsed["headSha"], "abcdef1234567890")
        self.assertEqual(parsed["baseBranch"], "main")
        self.assertEqual(parsed["headBranch"], "feat/pr-loop")
        self.assertEqual(parsed["state"], "OPEN")

        seen_argv: list[list[str]] = []

        def ok_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            seen_argv.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

        meta = fetch_pr_metadata("acme/team-up", 128, runner=ok_runner)
        self.assertEqual(meta["prNumber"], 128)
        self.assertEqual(meta["headSha"], "abcdef1234567890")
        self.assertEqual(seen_argv[0][:4], ["gh", "pr", "view", "128"])

        def fail_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not found")

        with self.assertRaises(RuntimeError):
            fetch_pr_metadata("acme/team-up", 128, runner=fail_runner)


if __name__ == "__main__":
    unittest.main()
