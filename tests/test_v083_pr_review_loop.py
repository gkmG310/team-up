"""Offline unit tests for GitHub PR SHA-deduplicated review loop."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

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
        full_sha = "ABCDEF1234567890abcdef1234567890ABCDEF12"
        payload = json.dumps({
            "number": 128,
            "title": "Add PR SHA dedup loop",
            "headRefOid": full_sha,
            "baseRefName": "main",
            "headRefName": "feat/pr-loop",
            "url": "https://github.com/acme/team-up/pull/128",
            "state": "OPEN",
        })
        parsed = parse_gh_pr_json(payload)
        self.assertEqual(parsed["prNumber"], 128)
        self.assertEqual(parsed["headSha"], full_sha.lower())
        self.assertEqual(parsed["baseBranch"], "main")
        self.assertEqual(parsed["headBranch"], "feat/pr-loop")
        self.assertEqual(parsed["state"], "OPEN")

        # Short headRefOid must be rejected by parse_gh_pr_json
        short_payload = json.dumps({
            "number": 128,
            "title": "Short SHA",
            "headRefOid": "abcdef1234567890",
            "baseRefName": "main",
            "headRefName": "feat/pr-loop",
            "url": "https://github.com/acme/team-up/pull/128",
            "state": "OPEN",
        })
        with self.assertRaises(ValueError):
            parse_gh_pr_json(short_payload)

        seen_argv: list[list[str]] = []

        def ok_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            seen_argv.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

        meta = fetch_pr_metadata("acme/team-up", 128, runner=ok_runner)
        self.assertEqual(meta["prNumber"], 128)
        self.assertEqual(meta["headSha"], full_sha.lower())
        self.assertEqual(seen_argv[0][:5], ["gh", "pr", "view", "128", "--repo=acme/team-up"])

        def fail_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not found")

        with self.assertRaises(RuntimeError):
            fetch_pr_metadata("acme/team-up", 128, runner=fail_runner)

    def test_short_and_full_sha_dedup_and_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            full_sha = "1234567890abcdef1234567890abcdef12345678"
            short_sha = full_sha[:10]

            # Record full SHA -> short SHA query must skip
            ledger.record_review("acme/repo", 1, full_sha, verdict="approved", summary="done")
            check_short = ledger.should_review("acme/repo", 1, short_sha)
            self.assertFalse(check_short["shouldReview"])
            self.assertEqual(check_short["reason"], "already_reviewed_sha")
            self.assertEqual(check_short["previousVerdict"], "approved")

            # Record short SHA -> full SHA query must skip
            full_sha2 = "abcdef1234567890abcdef1234567890abcdef12"
            short_sha2 = full_sha2[:8]
            ledger.record_review("acme/repo", 2, short_sha2, verdict="changes_requested", summary="fix")
            check_full = ledger.should_review("acme/repo", 2, full_sha2)
            self.assertTrue(check_full["shouldReview"])
            self.assertEqual(check_full["reason"], "new_head_sha")
            self.assertIsNone(check_full["previousVerdict"])

            # Ambiguous short SHA matching two recorded full SHAs must raise ValueError
            sha_a = "deadbeef00" + "0" * 30
            sha_b = "deadbeef11" + "1" * 30
            ledger.record_review("acme/repo", 3, sha_a, verdict="approved", summary="a")
            ledger.record_review("acme/repo", 3, sha_b, verdict="approved", summary="b")
            with self.assertRaises(ValueError):
                ledger.should_review("acme/repo", 3, "deadbeef")
            with self.assertRaises(ValueError):
                ledger.claim_review("acme/repo", 3, "deadbeef")

    def test_concurrent_claim_review_single_winner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pr_reviews.db"
            # Initialize schema once before concurrent workers open separate instances
            PrReviewLedger(db_path)
            sha = "a" * 40
            workers = 6
            barrier = threading.Barrier(workers)
            results: list[dict[str, object]] = []
            errors: list[Exception] = []
            res_lock = threading.Lock()

            def worker(idx: int) -> None:
                try:
                    local_ledger = PrReviewLedger(db_path)
                    barrier.wait(timeout=5.0)
                    r = local_ledger.claim_review(
                        "acme/repo",
                        77,
                        sha,
                        reviewer_role=f"worker-{idx}",
                        review_id=f"rev-{idx}",
                    )
                    with res_lock:
                        results.append(r)
                except Exception as exc:  # pragma: no cover
                    with res_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), workers)
            claimed_count = sum(1 for r in results if r["claimed"] is True)
            rejected_count = sum(1 for r in results if r["claimed"] is False)
            self.assertEqual(claimed_count, 1)
            self.assertEqual(rejected_count, workers - 1)
            for r in results:
                if not r["claimed"]:
                    self.assertEqual(r["reason"], "review_in_progress")

    def test_terminal_verdict_protected_from_error_and_in_progress_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            sha = "b" * 40
            ledger.record_review("acme/repo", 50, sha, verdict="approved", summary="LGTM")

            # Without force=True, error and in_progress cannot overwrite completed verdict
            with self.assertRaises(ValueError):
                ledger.record_review("acme/repo", 50, sha, verdict="error", summary="late crash")
            with self.assertRaises(ValueError):
                ledger.record_review("acme/repo", 50, sha, verdict="in_progress", summary="restart")

            # Terminal state remains intact
            check = ledger.should_review("acme/repo", 50, sha)
            self.assertFalse(check["shouldReview"])
            self.assertEqual(check["previousVerdict"], "approved")

            # With force=True, overwrite succeeds
            forced = ledger.record_review("acme/repo", 50, sha, verdict="error", summary="manual reset", force=True)
            self.assertEqual(forced["verdict"], "error")
            check_after = ledger.should_review("acme/repo", 50, sha)
            self.assertTrue(check_after["shouldReview"])
            self.assertEqual(check_after["reason"], "retry_after_error")

    def test_stale_in_progress_nan_inf_and_future_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            sha = "c" * 40
            t0 = datetime(2026, 12, 21, 15, 0, 0, tzinfo=timezone.utc)
            ledger.record_review("acme/repo", 60, sha, verdict="in_progress", summary="running", updated_at=t0)

            # NaN and inf must raise ValueError
            for bad_stale in (float("nan"), float("inf"), float("-inf"), -1, True):
                with self.assertRaises(ValueError):
                    ledger.should_review("acme/repo", 60, sha, stale_in_progress_sec=bad_stale)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ledger.claim_review("acme/repo", 60, sha, stale_in_progress_sec=bad_stale)  # type: ignore[arg-type]

            # Future updated_at (now < updated_at) must NOT be treated as stale even with stale_in_progress_sec=0
            future_check = ledger.should_review(
                "acme/repo",
                60,
                sha,
                stale_in_progress_sec=0,
                now=t0 - timedelta(minutes=10),
            )
            self.assertFalse(future_check["shouldReview"])
            self.assertEqual(future_check["reason"], "review_in_progress")

    def test_leading_dash_repo_and_unc_db_path_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            for bad_repo in ("-evil/repo", ".evil/repo", "_evil/repo", "--flag/repo"):
                with self.assertRaises(ValueError):
                    ledger.should_review(bad_repo, 1, "d" * 40)
                with self.assertRaises(ValueError):
                    fetch_pr_metadata(bad_repo, 1, runner=lambda argv: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))

        for unc_path in (r"\\server\share\pr_reviews.db", "//server/share/pr_reviews.db"):
            with self.assertRaises(ValueError):
                PrReviewLedger(unc_path)

    def test_fetch_pr_metadata_mismatch_timeout_and_sanitization(self) -> None:
        full_sha = "e" * 40
        mismatch_payload = json.dumps({
            "number": 999,
            "title": "Wrong PR",
            "headRefOid": full_sha,
            "baseRefName": "main",
            "headRefName": "feat/wrong",
            "url": "https://github.com/acme/repo/pull/999",
            "state": "OPEN",
        })

        # PR number mismatch must raise RuntimeError
        with self.assertRaises(RuntimeError):
            fetch_pr_metadata(
                "acme/repo",
                128,
                runner=lambda argv: subprocess.CompletedProcess(argv, 0, stdout=mismatch_payload, stderr=""),
            )

        # Invalid timeout values must raise ValueError
        for bad_timeout in (0, -5.0, float("nan"), float("inf"), float("-inf"), True):
            with self.assertRaises(ValueError):
                fetch_pr_metadata(
                    "acme/repo",
                    128,
                    runner=lambda argv: subprocess.CompletedProcess(argv, 0, stdout=mismatch_payload, stderr=""),
                    timeout=bad_timeout,  # type: ignore[arg-type]
                )

        # Subprocess timeout exception must be wrapped in RuntimeError
        def timeout_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(argv, timeout=1.0)

        with self.assertRaises(RuntimeError):
            fetch_pr_metadata("acme/repo", 128, runner=timeout_runner, timeout=1.0)

        # Oversized stdout must be rejected
        huge_payload = json.dumps({
            "number": 128,
            "title": "x" * (600 * 1024),
            "headRefOid": full_sha,
            "baseRefName": "main",
            "headRefName": "feat/huge",
            "url": "https://github.com/acme/repo/pull/128",
            "state": "OPEN",
        })
        with self.assertRaises(RuntimeError):
            fetch_pr_metadata(
                "acme/repo",
                128,
                runner=lambda argv: subprocess.CompletedProcess(argv, 0, stdout=huge_payload, stderr=""),
            )

        # Sanitization and truncation on title/headBranch/url/state
        long_payload = json.dumps({
            "number": 128,
            "title": "Line1\nLine2\t" + ("T" * 400),
            "headRefOid": full_sha,
            "baseRefName": "main",
            "headRefName": "feat/\n" + ("b" * 300),
            "url": "https://github.com/acme/repo/pull/128?" + ("q" * 600),
            "state": "OPEN\r\n" + ("S" * 100),
        })
        sanitized = parse_gh_pr_json(long_payload)
        self.assertNotIn("\n", sanitized["title"])
        self.assertLessEqual(len(sanitized["title"]), 300)
        self.assertNotIn("\n", sanitized["headBranch"])
        self.assertLessEqual(len(sanitized["headBranch"]), 256)
        self.assertLessEqual(len(sanitized["url"]), 512)
        self.assertNotIn("\r", sanitized["state"])
        self.assertLessEqual(len(sanitized["state"]), 64)

    def test_list_pr_history_limit_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            base_t = datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc)
            for idx in range(5):
                sha = f"{idx:040x}"
                ledger.record_review(
                    "acme/repo",
                    88,
                    sha,
                    verdict="approved",
                    summary=f"run-{idx}",
                    updated_at=base_t + timedelta(seconds=idx),
                )

            # limit <= 0 clamps to 1
            self.assertEqual(len(ledger.list_pr_history("acme/repo", 88, limit=0)), 1)
            self.assertEqual(len(ledger.list_pr_history("acme/repo", 88, limit=-10)), 1)
            # limit > 100 clamps to 100 (returns all 5 available)
            self.assertEqual(len(ledger.list_pr_history("acme/repo", 88, limit=500)), 5)
            # bool / non-int raises ValueError
            for bad_limit in (True, False, "10", 1.5):
                with self.assertRaises(ValueError):
                    ledger.list_pr_history("acme/repo", 88, limit=bad_limit)  # type: ignore[arg-type]

    def test_stale_claim_rejected_after_takeover(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            sha = "a" * 40
            t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)
            t_takeover = t0 + timedelta(minutes=31)
            t_b_done = t0 + timedelta(minutes=32)

            # A claims at t0
            claim_a = ledger.claim_review(
                "acme/repo",
                101,
                sha,
                reviewer_role="worker-a",
                review_id="rev-a",
                stale_in_progress_sec=1800,
                now=t0,
            )
            self.assertTrue(claim_a["claimed"])
            self.assertGreater(claim_a["claimGen"], 0)

            # B takes over at t0 + 31m after A's lease becomes stale
            claim_b = ledger.claim_review(
                "acme/repo",
                101,
                sha,
                reviewer_role="worker-b",
                review_id="rev-b",
                stale_in_progress_sec=1800,
                now=t_takeover,
            )
            self.assertTrue(claim_b["claimed"])
            self.assertGreater(claim_b["claimGen"], claim_a["claimGen"])

            # B records changes_requested
            rec_b = ledger.record_review(
                "acme/repo",
                101,
                sha,
                verdict="changes_requested",
                reviewer_role="worker-b",
                summary="needs fix",
                review_id="rev-b",
                claim_gen=claim_b["claimGen"],
                updated_at=t_b_done,
            )
            self.assertEqual(rec_b["verdict"], "changes_requested")

            # Idempotent repeat of exact same verdict for same review_id succeeds
            rec_b_repeat = ledger.record_review(
                "acme/repo",
                101,
                sha,
                verdict="changes_requested",
                reviewer_role="worker-b",
                summary="needs fix",
                review_id="rev-b",
                claim_gen=claim_b["claimGen"],
                updated_at=t_b_done + timedelta(seconds=1),
            )
            self.assertEqual(rec_b_repeat["verdict"], "changes_requested")

            # Changing recorded completed verdict without force/override_verdict fails
            with self.assertRaises(ValueError):
                ledger.record_review(
                    "acme/repo",
                    101,
                    sha,
                    verdict="approved",
                    reviewer_role="worker-b",
                    review_id="rev-b",
                    claim_gen=claim_b["claimGen"],
                )

            # Late A tries to record approved (even with older updated_at) -> rejected
            with self.assertRaises(ValueError):
                ledger.record_review(
                    "acme/repo",
                    101,
                    sha,
                    verdict="approved",
                    reviewer_role="worker-a",
                    review_id="rev-a",
                    claim_gen=claim_a["claimGen"],
                    updated_at=t0 + timedelta(minutes=1),
                )
            with self.assertRaises(ValueError):
                ledger.record_review(
                    "acme/repo",
                    101,
                    sha,
                    verdict="approved",
                    reviewer_role="worker-a",
                    review_id="rev-a",
                    updated_at=t0 + timedelta(minutes=1),
                )

            # should_review and list_pr_history(limit=1) both agree on changes_requested
            check = ledger.should_review("acme/repo", 101, sha)
            self.assertFalse(check["shouldReview"])
            self.assertEqual(check["previousVerdict"], "changes_requested")
            history = ledger.list_pr_history("acme/repo", 101, limit=1)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["verdict"], "changes_requested")

    def test_force_strict_bool_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            sha = "f" * 40
            ledger.record_review("acme/repo", 102, sha, verdict="approved", summary="ok")

            for bad_force in ("false", "0", "", "no", "true", 1, 0):
                with self.assertRaises(ValueError):
                    ledger.should_review("acme/repo", 102, sha, force=bad_force)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ledger.claim_review("acme/repo", 102, sha, force=bad_force)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ledger.record_review(
                        "acme/repo",
                        102,
                        sha,
                        verdict="changes_requested",
                        force=bad_force,  # type: ignore[arg-type]
                    )

            check = ledger.should_review("acme/repo", 102, sha)
            self.assertFalse(check["shouldReview"])
            self.assertEqual(check["previousVerdict"], "approved")

    def test_repo_case_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            sha = "1" * 40
            claim = ledger.claim_review("Acme/Repo", 103, sha, reviewer_role="worker-a", review_id="rev-case")
            self.assertTrue(claim["claimed"])
            self.assertEqual(claim["repo"], "acme/repo")

            dup_claim = ledger.claim_review("acme/repo", 103, sha, reviewer_role="worker-b", review_id="rev-b")
            self.assertFalse(dup_claim["claimed"])
            self.assertEqual(dup_claim["reason"], "review_in_progress")

            rec = ledger.record_review(
                "ACME/REPO",
                103,
                sha,
                verdict="approved",
                reviewer_role="worker-a",
                review_id="rev-case",
                claim_gen=claim["claimGen"],
            )
            self.assertEqual(rec["repo"], "acme/repo")

            check = ledger.should_review("acme/repo", 103, sha)
            self.assertFalse(check["shouldReview"])
            self.assertEqual(check["previousVerdict"], "approved")

            hist_upper = ledger.list_pr_history("Acme/Repo", 103, limit=5)
            hist_lower = ledger.list_pr_history("acme/repo", 103, limit=5)
            self.assertEqual(len(hist_upper), len(hist_lower))
            self.assertEqual(hist_upper[0]["verdict"], "approved")

    def test_short_sha_does_not_prove_full_shas_reviewed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            short_sha = "abcdef1"
            full_sha_a = "abcdef1" + ("a" * 33)
            full_sha_b = "abcdef1" + ("b" * 33)

            ledger.record_review("acme/repo", 104, short_sha, verdict="approved", summary="short")

            for full_sha in (full_sha_a, full_sha_b):
                check = ledger.should_review("acme/repo", 104, full_sha)
                self.assertTrue(check["shouldReview"])
                self.assertEqual(check["reason"], "new_head_sha")
                self.assertIsNone(check["previousVerdict"])

                claim = ledger.claim_review("acme/repo", 104, full_sha, reviewer_role="worker", review_id=f"r-{full_sha[7]}")
                self.assertTrue(claim["claimed"])
                self.assertEqual(claim["headSha"], full_sha)

    def test_claim_gen_required_on_claimed_rows_and_override_bumps_gen(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = PrReviewLedger(Path(tmpdir) / "pr_reviews.db")
            t0 = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
            t31 = t0 + timedelta(minutes=31)
            sha = "2" * 40
            c1 = ledger.claim_review("Org/Repo", 201, sha, now=t0)
            c2 = ledger.claim_review("org/repo", 201, sha, now=t31)
            self.assertEqual(c1["claimGen"], 1)
            self.assertEqual(c2["claimGen"], 2)

            # Omitting claim_gen on a claimed row (even with empty review_id) must fail.
            with self.assertRaisesRegex(ValueError, "stale_claim_gen"):
                ledger.record_review("org/repo", 201, sha, verdict="approved")

            # Valid claim_gen succeeds.
            ledger.record_review("org/repo", 201, sha, verdict="changes_requested", claim_gen=2)

            # override_verdict bumps claim_gen so prior claim_gen=2 can no longer clobber.
            ledger.record_review("org/repo", 201, sha, verdict="approved", override_verdict=True, summary="override")
            with self.assertRaisesRegex(ValueError, "stale_claim_gen"):
                ledger.record_review("org/repo", 201, sha, verdict="approved", claim_gen=2, summary="clobber")

    def test_legacy_mixed_case_repo_migration_normalizes_to_lowercase(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy.db"
            sha = "3" * 40
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE pr_reviews ("
                    "repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, "
                    "verdict TEXT NOT NULL, reviewer_role TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
                    "findings_count INTEGER NOT NULL DEFAULT 0, review_id TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL, PRIMARY KEY (repo, pr_number, head_sha))"
                )
                conn.execute(
                    "INSERT INTO pr_reviews VALUES ('LegacyOrg/LegacyRepo', 7, ?, 'approved', '', 'old', 0, '', '2026-01-01T00:00:00+00:00')",
                    (sha,),
                )
                conn.commit()
            finally:
                conn.close()

            ledger = PrReviewLedger(db_path)
            check = ledger.should_review("LegacyOrg/LegacyRepo", 7, sha)
            self.assertFalse(check["shouldReview"])
            self.assertEqual(check["reason"], "already_reviewed_sha")
            self.assertEqual(check["previousVerdict"], "approved")

    def test_concurrent_legacy_migration_keeps_newest_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "race_legacy.db"
            sha = "4" * 40
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE pr_reviews ("
                    "repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, "
                    "verdict TEXT NOT NULL, reviewer_role TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
                    "findings_count INTEGER NOT NULL DEFAULT 0, review_id TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL, PRIMARY KEY (repo, pr_number, head_sha))"
                )
                conn.execute(
                    "INSERT INTO pr_reviews VALUES ('o/r', 1, ?, 'error', '', 'old', 0, '', '2026-01-01T00:00:00+00:00')",
                    (sha,),
                )
                conn.execute(
                    "INSERT INTO pr_reviews VALUES ('O/R', 1, ?, 'approved', '', 'new', 0, '', '2026-01-02T00:00:00+00:00')",
                    (sha,),
                )
                conn.commit()
            finally:
                conn.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                ledgers = list(pool.map(lambda _: PrReviewLedger(db_path), range(2)))

            check_conn = sqlite3.connect(db_path)
            try:
                rows = check_conn.execute(
                    "SELECT repo, pr_number, head_sha, verdict FROM pr_reviews"
                ).fetchall()
            finally:
                check_conn.close()

            self.assertEqual(rows, [("o/r", 1, sha, "approved")])
            check = ledgers[0].should_review("o/r", 1, sha)
            self.assertFalse(check["shouldReview"])
            self.assertEqual(check["previousVerdict"], "approved")

            # Reopen is idempotent
            reopened = PrReviewLedger(db_path)
            self.assertEqual(reopened.should_review("O/R", 1, sha)["previousVerdict"], "approved")

            # Multi-row mixed-case legacy merge ('o/R', 'O/r', 'o/r') keeps the single newest row
            db_multi = Path(tmpdir) / "multi_legacy.db"
            conn2 = sqlite3.connect(db_multi)
            try:
                conn2.execute(
                    "CREATE TABLE pr_reviews ("
                    "repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, "
                    "verdict TEXT NOT NULL, reviewer_role TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
                    "findings_count INTEGER NOT NULL DEFAULT 0, review_id TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL, PRIMARY KEY (repo, pr_number, head_sha))"
                )
                conn2.execute(
                    "INSERT INTO pr_reviews VALUES ('o/R', 1, ?, 'commented', '', 'mid', 0, '', '2026-01-02T00:00:00+00:00')",
                    (sha,),
                )
                conn2.execute(
                    "INSERT INTO pr_reviews VALUES ('O/r', 1, ?, 'approved', '', 'newest', 0, '', '2026-01-03T00:00:00+00:00')",
                    (sha,),
                )
                conn2.execute(
                    "INSERT INTO pr_reviews VALUES ('o/r', 1, ?, 'error', '', 'oldest', 0, '', '2026-01-01T00:00:00+00:00')",
                    (sha,),
                )
                conn2.commit()
            finally:
                conn2.close()

            multi_ledger = PrReviewLedger(db_multi)
            self.assertEqual(multi_ledger.should_review("o/r", 1, sha)["previousVerdict"], "approved")
            conn2_check = sqlite3.connect(db_multi)
            try:
                multi_rows = conn2_check.execute("SELECT repo, verdict FROM pr_reviews").fetchall()
            finally:
                conn2_check.close()
            self.assertEqual(multi_rows, [("o/r", "approved")])

    def test_short_sha_claim_rejected_and_legacy_short_sha_settles_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "short_settle.db"
            ledger = PrReviewLedger(db_path)
            short_sha = "abcdef1"
            full_sha = "abcdef1" + ("9" * 33)

            # New short-SHA claim must fail with full_head_sha_required
            with self.assertRaisesRegex(ValueError, "full_head_sha_required"):
                ledger.claim_review("acme/repo", 301, short_sha)

            # Insert a pre-existing legacy short-SHA claimed row directly
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "INSERT INTO pr_reviews "
                    "(repo, pr_number, head_sha, verdict, reviewer_role, summary, findings_count, review_id, claim_gen, updated_at) "
                    "VALUES ('acme/repo', 301, ?, 'in_progress', 'legacy', '', 0, 'legacy-rev', 1, '2026-12-22T00:00:00+00:00')",
                    (short_sha,),
                )
                conn.commit()
            finally:
                conn.close()

            # Claim a 40-char SHA sharing the same prefix
            full_claim = ledger.claim_review("acme/repo", 301, full_sha, reviewer_role="modern", review_id="mod-rev")
            self.assertTrue(full_claim["claimed"])
            self.assertEqual(full_claim["headSha"], full_sha)

            # should_review on the ambiguous short prefix must still raise ambiguous_head_sha
            with self.assertRaisesRegex(ValueError, "ambiguous_head_sha"):
                ledger.should_review("acme/repo", 301, short_sha)

            # Legacy short-SHA claim settles cleanly using exact (head_sha, claim_gen)
            settled = ledger.record_review(
                "acme/repo",
                301,
                short_sha,
                verdict="approved",
                reviewer_role="legacy",
                review_id="legacy-rev",
                claim_gen=1,
            )
            self.assertEqual(settled["headSha"], short_sha)
            self.assertEqual(settled["verdict"], "approved")


if __name__ == "__main__":
    unittest.main()
