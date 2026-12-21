"""Zero-dependency GitHub PR SHA-deduplicated review ledger and gh metadata helpers."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
from typing import Any, Callable

from trisession.readable_diff import redact_secrets_only

from .env_sync import windows_no_window_kwargs

__all__ = [
    "VALID_VERDICTS",
    "PrReviewLedger",
    "parse_gh_pr_json",
    "fetch_pr_metadata",
]

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SUMMARY_MAX_CHARS = 2000

VALID_VERDICTS: tuple[str, ...] = (
    "approved",
    "changes_requested",
    "commented",
    "error",
    "in_progress",
)
_COMPLETED_VERDICTS = frozenset(("approved", "changes_requested", "commented"))
_GH_PR_JSON_FIELDS = "number,title,headRefOid,baseRefName,headRefName,url,state"


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_utc_iso(raw: str) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_repo(repo: object) -> str:
    if not isinstance(repo, str):
        raise ValueError("invalid_repo: must be a string in 'owner/name' format")
    if repo != repo.strip() or not _REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid_repo: {repo!r}")
    owner, name = repo.split("/", 1)
    if ".." in repo or owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"invalid_repo: path traversal not allowed: {repo!r}")
    return repo


def _validate_pr_number(pr_number: object) -> int:
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError(f"invalid_pr_number: must be a positive integer, got {pr_number!r}")
    return pr_number


def _validate_head_sha(head_sha: object) -> str:
    if not isinstance(head_sha, str) or not _HEAD_SHA_RE.fullmatch(head_sha):
        raise ValueError(f"invalid_head_sha: must be 7-40 hex chars, got {head_sha!r}")
    return head_sha.lower()


def _validate_verdict(verdict: object) -> str:
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        raise ValueError(f"invalid_verdict: must be one of {VALID_VERDICTS}, got {verdict!r}")
    return verdict


def _validate_findings_count(findings_count: object) -> int:
    if isinstance(findings_count, bool) or not isinstance(findings_count, int) or findings_count < 0:
        raise ValueError(f"invalid_findings_count: must be a non-negative integer, got {findings_count!r}")
    return findings_count


def _sanitize_summary(summary: object) -> str:
    raw = str(summary or "")
    redacted = redact_secrets_only(raw)
    return redacted[:_SUMMARY_MAX_CHARS]


def _sanitize_short_field(value: object, max_len: int = 128) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return redact_secrets_only(raw)[:max_len]


class PrReviewLedger:
    """Thread-safe SQLite ledger deduplicating PR reviews by (repo, pr_number, head_sha)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with closing(self._connect()) as conn:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS pr_reviews (
                            repo TEXT NOT NULL,
                            pr_number INTEGER NOT NULL,
                            head_sha TEXT NOT NULL,
                            verdict TEXT NOT NULL,
                            reviewer_role TEXT NOT NULL DEFAULT '',
                            summary TEXT NOT NULL DEFAULT '',
                            findings_count INTEGER NOT NULL DEFAULT 0,
                            review_id TEXT NOT NULL DEFAULT '',
                            updated_at TEXT NOT NULL,
                            PRIMARY KEY (repo, pr_number, head_sha)
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS pr_review_events (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            repo TEXT NOT NULL,
                            pr_number INTEGER NOT NULL,
                            head_sha TEXT NOT NULL,
                            verdict TEXT NOT NULL,
                            reviewer_role TEXT NOT NULL DEFAULT '',
                            summary TEXT NOT NULL DEFAULT '',
                            findings_count INTEGER NOT NULL DEFAULT 0,
                            review_id TEXT NOT NULL DEFAULT '',
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_pr_review_events_lookup
                        ON pr_review_events (repo, pr_number, created_at DESC, id DESC)
                        """
                    )

    def should_review(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        force: bool = False,
        stale_in_progress_sec: int | float = 1800,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_repo = _validate_repo(repo)
        clean_pr = _validate_pr_number(pr_number)
        clean_sha = _validate_head_sha(head_sha)
        if isinstance(stale_in_progress_sec, bool) or not isinstance(stale_in_progress_sec, (int, float)) or stale_in_progress_sec < 0:
            raise ValueError("invalid_stale_in_progress_sec: must be non-negative number")

        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    """
                    SELECT verdict, updated_at
                    FROM pr_reviews
                    WHERE repo = ? AND pr_number = ? AND head_sha = ?
                    """,
                    (clean_repo, clean_pr, clean_sha),
                ).fetchone()

        prev_verdict: str | None = str(row["verdict"]) if row is not None else None

        if force:
            return {
                "shouldReview": True,
                "reason": "forced",
                "previousVerdict": prev_verdict,
            }
        if row is None:
            return {
                "shouldReview": True,
                "reason": "new_head_sha",
                "previousVerdict": None,
            }
        if prev_verdict in _COMPLETED_VERDICTS:
            return {
                "shouldReview": False,
                "reason": "already_reviewed_sha",
                "previousVerdict": prev_verdict,
            }
        if prev_verdict == "error":
            return {
                "shouldReview": True,
                "reason": "retry_after_error",
                "previousVerdict": "error",
            }
        if prev_verdict == "in_progress":
            updated_dt = _parse_utc_iso(str(row["updated_at"]))
            now_dt = _utc_now(now)
            if updated_dt is None or (now_dt - updated_dt).total_seconds() >= float(stale_in_progress_sec):
                return {
                    "shouldReview": True,
                    "reason": "stale_in_progress",
                    "previousVerdict": "in_progress",
                }
            return {
                "shouldReview": False,
                "reason": "review_in_progress",
                "previousVerdict": "in_progress",
            }
        return {
            "shouldReview": True,
            "reason": "unknown_previous_verdict",
            "previousVerdict": prev_verdict,
        }

    def record_review(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        verdict: str,
        reviewer_role: str = "",
        summary: str = "",
        findings_count: int = 0,
        review_id: str = "",
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        clean_repo = _validate_repo(repo)
        clean_pr = _validate_pr_number(pr_number)
        clean_sha = _validate_head_sha(head_sha)
        clean_verdict = _validate_verdict(verdict)
        clean_findings = _validate_findings_count(findings_count)
        clean_role = _sanitize_short_field(reviewer_role, 64)
        clean_summary = _sanitize_summary(summary)
        clean_review_id = _sanitize_short_field(review_id, 128)
        ts_iso = _format_utc_iso(_utc_now(updated_at))

        with self._lock:
            with closing(self._connect()) as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO pr_reviews (
                            repo, pr_number, head_sha, verdict, reviewer_role,
                            summary, findings_count, review_id, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(repo, pr_number, head_sha) DO UPDATE SET
                            verdict = excluded.verdict,
                            reviewer_role = excluded.reviewer_role,
                            summary = excluded.summary,
                            findings_count = excluded.findings_count,
                            review_id = excluded.review_id,
                            updated_at = excluded.updated_at
                        """,
                        (
                            clean_repo,
                            clean_pr,
                            clean_sha,
                            clean_verdict,
                            clean_role,
                            clean_summary,
                            clean_findings,
                            clean_review_id,
                            ts_iso,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO pr_review_events (
                            repo, pr_number, head_sha, verdict, reviewer_role,
                            summary, findings_count, review_id, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_repo,
                            clean_pr,
                            clean_sha,
                            clean_verdict,
                            clean_role,
                            clean_summary,
                            clean_findings,
                            clean_review_id,
                            ts_iso,
                        ),
                    )

        return {
            "repo": clean_repo,
            "prNumber": clean_pr,
            "headSha": clean_sha,
            "verdict": clean_verdict,
            "reviewerRole": clean_role,
            "summary": clean_summary,
            "findingsCount": clean_findings,
            "reviewId": clean_review_id,
            "updatedAt": ts_iso,
        }

    def list_pr_history(
        self,
        repo: str,
        pr_number: int,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clean_repo = _validate_repo(repo)
        clean_pr = _validate_pr_number(pr_number)
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("invalid_limit: must be an integer")
        clamped_limit = max(1, min(100, limit))

        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT repo, pr_number, head_sha, verdict, reviewer_role,
                           summary, findings_count, review_id, created_at
                    FROM pr_review_events
                    WHERE repo = ? AND pr_number = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (clean_repo, clean_pr, clamped_limit),
                ).fetchall()

        return [
            {
                "repo": str(r["repo"]),
                "prNumber": int(r["pr_number"]),
                "headSha": str(r["head_sha"]),
                "verdict": str(r["verdict"]),
                "reviewerRole": str(r["reviewer_role"]),
                "summary": str(r["summary"]),
                "findingsCount": int(r["findings_count"]),
                "reviewId": str(r["review_id"]),
                "updatedAt": str(r["created_at"]),
            }
            for r in rows
        ]


def parse_gh_pr_json(raw_json: str) -> dict[str, Any]:
    """Parse and validate `gh pr view --json ...` payload."""
    if not isinstance(raw_json, str) or not raw_json.strip():
        raise ValueError("invalid_gh_pr_json: empty input")
    try:
        data = json.loads(raw_json)
    except ValueError as exc:
        raise ValueError(f"invalid_gh_pr_json: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid_gh_pr_json: top-level JSON must be an object")

    pr_num = _validate_pr_number(data.get("number"))
    head_sha = _validate_head_sha(data.get("headRefOid"))
    return {
        "prNumber": pr_num,
        "title": str(data.get("title") or ""),
        "headSha": head_sha,
        "baseBranch": str(data.get("baseRefName") or ""),
        "headBranch": str(data.get("headRefName") or ""),
        "url": str(data.get("url") or ""),
        "state": str(data.get("state") or ""),
    }


def fetch_pr_metadata(
    repo: str,
    pr_number: int,
    *,
    runner: Callable[..., Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch PR metadata via `gh pr view` (or injected runner for offline tests)."""
    clean_repo = _validate_repo(repo)
    clean_pr = _validate_pr_number(pr_number)
    argv = [
        "gh",
        "pr",
        "view",
        str(clean_pr),
        "--repo",
        clean_repo,
        "--json",
        _GH_PR_JSON_FIELDS,
    ]
    try:
        if runner is None:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **windows_no_window_kwargs(),
            )
        else:
            proc = runner(argv)
    except Exception as exc:
        raise RuntimeError(f"gh pr view failed for {clean_repo}#{clean_pr}: {redact_secrets_only(str(exc))}") from exc

    returncode = getattr(proc, "returncode", None)
    stdout = getattr(proc, "stdout", "")
    stderr = getattr(proc, "stderr", "")
    if returncode != 0:
        err_detail = redact_secrets_only(str(stderr or stdout or "").strip())[:400]
        raise RuntimeError(
            f"gh pr view exited with code {returncode} for {clean_repo}#{clean_pr}: {err_detail}"
        )
    try:
        return parse_gh_pr_json(str(stdout or ""))
    except ValueError as exc:
        raise RuntimeError(f"invalid gh pr view JSON for {clean_repo}#{clean_pr}: {exc}") from exc
