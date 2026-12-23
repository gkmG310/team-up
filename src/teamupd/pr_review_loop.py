"""Zero-dependency GitHub PR SHA-deduplicated review ledger and gh metadata helpers."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from trisession.readable_diff import redact_secrets_only

from .env_sync import windows_no_window_kwargs

__all__ = [
    "VALID_VERDICTS",
    "PrReviewLedger",
    "parse_gh_pr_json",
    "fetch_pr_metadata",
]

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$")
_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_FULL_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SUMMARY_MAX_CHARS = 2000
_GH_MAX_OUTPUT_BYTES = 512 * 1024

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


_DARWIN_OS_ROOT_SYMLINKS = frozenset((Path("/var"), Path("/tmp"), Path("/etc")))


def _is_symlink_or_reparse_point(path: Path, *, allow_darwin_os_ancestor: bool = False) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        if (
            allow_darwin_os_ancestor
            and sys.platform == "darwin"
            and getattr(st, "st_uid", -1) == 0
            and path in _DARWIN_OS_ROOT_SYMLINKS
        ):
            return False
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if file_attrs and (file_attrs & reparse_flag):
        return True
    return False


def _validate_db_path(db_path: Path | str) -> Path:
    if not isinstance(db_path, (str, Path)):
        raise ValueError("invalid_db_path: must be a Path or str")
    raw = str(db_path)
    if not raw or not raw.strip() or "\x00" in raw:
        raise ValueError(f"invalid_db_path: {db_path!r}")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise ValueError(f"invalid_db_path: UNC path not allowed: {raw!r}")

    path = Path(db_path)
    # Check target path and all non-root ancestor components without following symlinks
    # (uses lstat rather than resolve() != absolute() to avoid Windows 8.3 short-path false positives).
    to_check = [path, *path.parents]
    for idx, candidate in enumerate(to_check):
        if candidate == candidate.parent:
            continue
        if _is_symlink_or_reparse_point(candidate, allow_darwin_os_ancestor=(idx > 0)):
            raise ValueError(f"invalid_db_path: symlink or reparse point not allowed: {candidate}")

    try:
        st = os.lstat(path)
    except OSError:
        st = None
    if st is not None and stat.S_ISDIR(st.st_mode):
        raise ValueError(f"invalid_db_path: path is a directory: {path}")

    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if _is_symlink_or_reparse_point(sidecar):
            raise ValueError(f"invalid_db_path: symlink or reparse point not allowed: {sidecar}")

    return path


def _validate_repo(repo: object) -> str:
    if not isinstance(repo, str):
        raise ValueError("invalid_repo: must be a string in 'owner/name' format")
    if repo != repo.strip() or not _REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid_repo: {repo!r}")
    owner, name = repo.split("/", 1)
    if ".." in repo or owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"invalid_repo: path traversal not allowed: {repo!r}")
    return repo.strip().lower()


def _validate_force(force: object, *, field: str = "force") -> bool:
    if not isinstance(force, bool):
        raise ValueError(f"invalid_{field}: must be a bool, got {force!r}")
    return force


def _validate_claim_gen(claim_gen: object) -> int | None:
    if claim_gen is None:
        return None
    if isinstance(claim_gen, bool) or not isinstance(claim_gen, int) or claim_gen < 0:
        raise ValueError(f"invalid_claim_gen: must be a non-negative integer or None, got {claim_gen!r}")
    return claim_gen


def _validate_pr_number(pr_number: object) -> int:
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError(f"invalid_pr_number: must be a positive integer, got {pr_number!r}")
    return pr_number


def _validate_head_sha(head_sha: object) -> str:
    if not isinstance(head_sha, str) or not _HEAD_SHA_RE.fullmatch(head_sha):
        raise ValueError(f"invalid_head_sha: must be 7-40 hex chars, got {head_sha!r}")
    return head_sha.lower()


def _validate_full_head_sha(head_sha: object) -> str:
    if not isinstance(head_sha, str) or not _FULL_HEAD_SHA_RE.fullmatch(head_sha):
        raise ValueError(f"invalid_head_sha: must be 40 hex chars, got {head_sha!r}")
    return head_sha.lower()


def _validate_verdict(verdict: object) -> str:
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        raise ValueError(f"invalid_verdict: must be one of {VALID_VERDICTS}, got {verdict!r}")
    return verdict


def _validate_findings_count(findings_count: object) -> int:
    if isinstance(findings_count, bool) or not isinstance(findings_count, int) or findings_count < 0:
        raise ValueError(f"invalid_findings_count: must be a non-negative integer, got {findings_count!r}")
    return findings_count


def _validate_stale_in_progress_sec(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError("invalid_stale_in_progress_sec: must be a finite non-negative number")
    return float(value)


def _validate_timeout(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError("invalid_timeout: must be a finite positive number")
    return float(value)


def _is_in_progress_stale(updated_at_raw: str, stale_sec: float, now_dt: datetime) -> bool:
    updated_dt = _parse_utc_iso(updated_at_raw)
    if updated_dt is None:
        return True
    elapsed = (now_dt - updated_dt).total_seconds()
    if elapsed < 0:
        return False
    return elapsed >= stale_sec


def _sanitize_summary(summary: object) -> str:
    raw = str(summary or "")
    redacted = redact_secrets_only(raw)
    return redacted[:_SUMMARY_MAX_CHARS]


def _sanitize_short_field(value: object, max_len: int = 128) -> str:
    raw = _CONTROL_CHARS_RE.sub(" ", str(value or "")).strip()
    if not raw:
        return ""
    return redact_secrets_only(raw)[:max_len]


class PrReviewLedger:
    """Thread-safe SQLite ledger deduplicating PR reviews by (repo, pr_number, head_sha)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = _validate_db_path(db_path)
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = _validate_db_path(self.db_path)
        self._init_schema()

    def _connect(self, *, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=isolation_level,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with closing(self._connect(isolation_level=None)) as conn:
                for attempt in range(10):
                    try:
                        cur_mode = conn.execute("PRAGMA journal_mode").fetchone()
                        if cur_mode is not None and str(cur_mode[0]).lower() == "wal":
                            break
                        conn.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or attempt == 9:
                            raise
                        time.sleep(0.02 * (attempt + 1))
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("BEGIN IMMEDIATE")
                try:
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
                            claim_gen INTEGER NOT NULL DEFAULT 0,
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
                            claim_gen INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    for table in ("pr_reviews", "pr_review_events"):
                        cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                        if "claim_gen" not in cols:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN claim_gen INTEGER NOT NULL DEFAULT 0")
                    # Normalize any legacy mixed-case repo keys on migration (keep latest row on collision).
                    legacy_rows = conn.execute(
                        """
                        SELECT repo, pr_number, head_sha, updated_at
                        FROM pr_reviews
                        WHERE repo != LOWER(repo)
                        ORDER BY updated_at ASC, repo ASC
                        """
                    ).fetchall()
                    for lr in legacy_rows:
                        old_repo = str(lr["repo"])
                        new_repo = old_repo.lower()
                        pr_num = int(lr["pr_number"])
                        sha = str(lr["head_sha"])
                        lr_updated = str(lr["updated_at"])
                        existing = conn.execute(
                            "SELECT updated_at FROM pr_reviews WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                            (new_repo, pr_num, sha),
                        ).fetchone()
                        if existing is None:
                            cur = conn.execute(
                                "UPDATE pr_reviews SET repo = ? WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                                (new_repo, old_repo, pr_num, sha),
                            )
                            if cur.rowcount != 1:
                                raise RuntimeError(f"legacy_migration_failed: expected 1 updated row for {old_repo}#{pr_num}@{sha}")
                        elif lr_updated > str(existing["updated_at"]):
                            del_cur = conn.execute(
                                "DELETE FROM pr_reviews WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                                (new_repo, pr_num, sha),
                            )
                            if del_cur.rowcount != 1:
                                raise RuntimeError(f"legacy_migration_failed: expected 1 deleted row for {new_repo}#{pr_num}@{sha}")
                            upd_cur = conn.execute(
                                "UPDATE pr_reviews SET repo = ? WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                                (new_repo, old_repo, pr_num, sha),
                            )
                            if upd_cur.rowcount != 1:
                                raise RuntimeError(f"legacy_migration_failed: expected 1 promoted row for {old_repo}#{pr_num}@{sha}")
                        else:
                            del_cur = conn.execute(
                                "DELETE FROM pr_reviews WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                                (old_repo, pr_num, sha),
                            )
                            if del_cur.rowcount != 1:
                                raise RuntimeError(f"legacy_migration_failed: expected 1 pruned row for {old_repo}#{pr_num}@{sha}")
                    conn.execute(
                        "UPDATE pr_review_events SET repo = LOWER(repo) WHERE repo != LOWER(repo)"
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_pr_review_events_lookup
                        ON pr_review_events (repo, pr_number, created_at DESC, id DESC)
                        """
                    )
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

    @staticmethod
    def _find_matching_rows(
        conn: sqlite3.Connection,
        clean_repo: str,
        clean_pr: int,
        clean_sha: str,
    ) -> list[sqlite3.Row]:
        # clean_sha is strictly validated [0-9a-f]{7,40}, so LIKE has no wildcard injection.
        # Full-SHA queries require an exact match so a stored short SHA cannot falsely mark
        # distinct full SHAs sharing the same prefix as reviewed.
        if len(clean_sha) == 40:
            return conn.execute(
                """
                SELECT head_sha, verdict, review_id, claim_gen, updated_at
                FROM pr_reviews
                WHERE repo = ? AND pr_number = ? AND head_sha = ?
                """,
                (clean_repo, clean_pr, clean_sha),
            ).fetchall()
        return conn.execute(
            """
            SELECT head_sha, verdict, review_id, claim_gen, updated_at
            FROM pr_reviews
            WHERE repo = ? AND pr_number = ?
              AND (
                head_sha = ?
                OR (LENGTH(head_sha) > LENGTH(?) AND head_sha LIKE (? || '%'))
              )
            """,
            (clean_repo, clean_pr, clean_sha, clean_sha, clean_sha),
        ).fetchall()

    @staticmethod
    def _evaluate_review_state(
        row: sqlite3.Row | None,
        *,
        force: bool,
        stale_sec: float,
        now_dt: datetime,
    ) -> tuple[bool, str, str | None]:
        prev_verdict: str | None = str(row["verdict"]) if row is not None else None
        if force:
            return True, "forced", prev_verdict
        if row is None:
            return True, "new_head_sha", None
        if prev_verdict in _COMPLETED_VERDICTS:
            return False, "already_reviewed_sha", prev_verdict
        if prev_verdict == "error":
            return True, "retry_after_error", "error"
        if prev_verdict == "in_progress":
            if _is_in_progress_stale(str(row["updated_at"]), stale_sec, now_dt):
                return True, "stale_in_progress", "in_progress"
            return False, "review_in_progress", "in_progress"
        return True, "unknown_previous_verdict", prev_verdict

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
        clean_force = _validate_force(force)
        stale_sec = _validate_stale_in_progress_sec(stale_in_progress_sec)

        with self._lock:
            with closing(self._connect()) as conn:
                rows = self._find_matching_rows(conn, clean_repo, clean_pr, clean_sha)

        if len(rows) > 1:
            raise ValueError(
                f"ambiguous_head_sha: {clean_sha!r} matches {len(rows)} recorded SHAs for {clean_repo}#{clean_pr}"
            )
        row = rows[0] if rows else None
        should, reason, prev_verdict = self._evaluate_review_state(
            row,
            force=clean_force,
            stale_sec=stale_sec,
            now_dt=_utc_now(now),
        )
        return {
            "shouldReview": should,
            "reason": reason,
            "previousVerdict": prev_verdict,
        }

    def claim_review(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        reviewer_role: str = "",
        summary: str = "",
        review_id: str = "",
        force: bool = False,
        stale_in_progress_sec: int | float = 1800,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically claim a (repo, pr_number, head_sha) review slot using BEGIN IMMEDIATE."""
        clean_repo = _validate_repo(repo)
        clean_pr = _validate_pr_number(pr_number)
        clean_sha = _validate_head_sha(head_sha)
        clean_force = _validate_force(force)
        stale_sec = _validate_stale_in_progress_sec(stale_in_progress_sec)
        clean_role = _sanitize_short_field(reviewer_role, 64)
        clean_summary = _sanitize_summary(summary)
        clean_review_id = _sanitize_short_field(review_id, 128)
        now_dt = _utc_now(now)
        ts_iso = _format_utc_iso(now_dt)

        with self._lock:
            with closing(self._connect(isolation_level=None)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    rows = self._find_matching_rows(conn, clean_repo, clean_pr, clean_sha)
                    if len(rows) > 1:
                        raise ValueError(
                            f"ambiguous_head_sha: {clean_sha!r} matches {len(rows)} recorded SHAs for {clean_repo}#{clean_pr}"
                        )
                    if len(clean_sha) != 40:
                        if len(rows) == 1 and len(str(rows[0]["head_sha"])) == 40:
                            clean_sha = str(rows[0]["head_sha"])
                        else:
                            raise ValueError(
                                f"full_head_sha_required: claim_review requires a full 40-char SHA, got {clean_sha!r}"
                            )
                    row = rows[0] if rows else None
                    should, reason, prev_verdict = self._evaluate_review_state(
                        row,
                        force=clean_force,
                        stale_sec=stale_sec,
                        now_dt=now_dt,
                    )
                    if not should:
                        existing_sha = str(row["head_sha"]) if row is not None else clean_sha
                        conn.execute("COMMIT")
                        return {
                            "claimed": False,
                            "reason": reason,
                            "previousVerdict": prev_verdict,
                            "repo": clean_repo,
                            "prNumber": clean_pr,
                            "headSha": existing_sha,
                        }

                    store_sha = clean_sha
                    row_gen = int(row["claim_gen"] or 0) if row is not None else 0
                    if row is not None:
                        existing_sha = str(row["head_sha"])
                        if len(existing_sha) > len(clean_sha):
                            store_sha = existing_sha
                        elif existing_sha != store_sha:
                            conn.execute(
                                "DELETE FROM pr_reviews WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                                (clean_repo, clean_pr, existing_sha),
                            )

                    next_gen_row = conn.execute(
                        "SELECT COALESCE(MAX(claim_gen), 0) FROM pr_review_events"
                    ).fetchone()
                    global_max_gen = int(next_gen_row[0] or 0) if next_gen_row is not None else 0
                    new_claim_gen = max(global_max_gen, row_gen) + 1

                    if clean_force:
                        cur = conn.execute(
                            """
                            INSERT INTO pr_reviews (
                                repo, pr_number, head_sha, verdict, reviewer_role,
                                summary, findings_count, review_id, claim_gen, updated_at
                            )
                            VALUES (?, ?, ?, 'in_progress', ?, ?, 0, ?, ?, ?)
                            ON CONFLICT(repo, pr_number, head_sha) DO UPDATE SET
                                verdict = 'in_progress',
                                reviewer_role = excluded.reviewer_role,
                                summary = excluded.summary,
                                findings_count = 0,
                                review_id = excluded.review_id,
                                claim_gen = excluded.claim_gen,
                                updated_at = excluded.updated_at
                            """,
                            (
                                clean_repo,
                                clean_pr,
                                store_sha,
                                clean_role,
                                clean_summary,
                                clean_review_id,
                                new_claim_gen,
                                ts_iso,
                            ),
                        )
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO pr_reviews (
                                repo, pr_number, head_sha, verdict, reviewer_role,
                                summary, findings_count, review_id, claim_gen, updated_at
                            )
                            VALUES (?, ?, ?, 'in_progress', ?, ?, 0, ?, ?, ?)
                            ON CONFLICT(repo, pr_number, head_sha) DO UPDATE SET
                                verdict = 'in_progress',
                                reviewer_role = excluded.reviewer_role,
                                summary = excluded.summary,
                                findings_count = 0,
                                review_id = excluded.review_id,
                                claim_gen = excluded.claim_gen,
                                updated_at = excluded.updated_at
                            WHERE pr_reviews.verdict NOT IN ('approved', 'changes_requested', 'commented')
                            """,
                            (
                                clean_repo,
                                clean_pr,
                                store_sha,
                                clean_role,
                                clean_summary,
                                clean_review_id,
                                new_claim_gen,
                                ts_iso,
                            ),
                        )

                    if cur.rowcount != 1:
                        conn.execute("ROLLBACK")
                        return {
                            "claimed": False,
                            "reason": "already_reviewed_sha",
                            "previousVerdict": prev_verdict,
                            "repo": clean_repo,
                            "prNumber": clean_pr,
                            "headSha": store_sha,
                        }

                    conn.execute(
                        """
                        INSERT INTO pr_review_events (
                            repo, pr_number, head_sha, verdict, reviewer_role,
                            summary, findings_count, review_id, claim_gen, created_at
                        )
                        VALUES (?, ?, ?, 'in_progress', ?, ?, 0, ?, ?, ?)
                        """,
                        (
                            clean_repo,
                            clean_pr,
                            store_sha,
                            clean_role,
                            clean_summary,
                            clean_review_id,
                            new_claim_gen,
                            ts_iso,
                        ),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

        return {
            "claimed": True,
            "reason": reason,
            "previousVerdict": prev_verdict,
            "repo": clean_repo,
            "prNumber": clean_pr,
            "headSha": store_sha,
            "verdict": "in_progress",
            "reviewerRole": clean_role,
            "summary": clean_summary,
            "reviewId": clean_review_id,
            "claimGen": new_claim_gen,
            "updatedAt": ts_iso,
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
        force: bool = False,
        claim_gen: int | None = None,
        override_verdict: bool = False,
    ) -> dict[str, Any]:
        clean_repo = _validate_repo(repo)
        clean_pr = _validate_pr_number(pr_number)
        clean_sha = _validate_head_sha(head_sha)
        clean_verdict = _validate_verdict(verdict)
        clean_findings = _validate_findings_count(findings_count)
        clean_force = _validate_force(force)
        clean_override = _validate_force(override_verdict, field="override_verdict")
        clean_claim_gen = _validate_claim_gen(claim_gen)
        authorized_override = clean_force or clean_override
        clean_role = _sanitize_short_field(reviewer_role, 64)
        clean_summary = _sanitize_summary(summary)
        clean_review_id = _sanitize_short_field(review_id, 128)
        ts_iso = _format_utc_iso(_utc_now(updated_at))

        with self._lock:
            with closing(self._connect(isolation_level=None)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row: sqlite3.Row | None = None
                    if clean_claim_gen is not None:
                        row = conn.execute(
                            """
                            SELECT head_sha, verdict, review_id, claim_gen, updated_at
                            FROM pr_reviews
                            WHERE repo = ? AND pr_number = ? AND head_sha = ?
                            """,
                            (clean_repo, clean_pr, clean_sha),
                        ).fetchone()
                    if row is None:
                        rows = self._find_matching_rows(conn, clean_repo, clean_pr, clean_sha)
                        if len(rows) > 1:
                            raise ValueError(
                                f"ambiguous_head_sha: {clean_sha!r} matches {len(rows)} recorded SHAs for {clean_repo}#{clean_pr}"
                            )
                        row = rows[0] if rows else None
                    if row is not None:
                        row_verdict = str(row["verdict"])
                        row_review_id = str(row["review_id"])
                        row_claim_gen = int(row["claim_gen"] or 0)
                        if not authorized_override:
                            if row_claim_gen > 0 and clean_claim_gen is None:
                                raise ValueError(
                                    f"stale_claim_gen: claim_gen={row_claim_gen} required for claimed review"
                                )
                            if clean_claim_gen is not None and clean_claim_gen != row_claim_gen:
                                raise ValueError(
                                    f"stale_claim_gen: expected claim_gen={row_claim_gen}, got {clean_claim_gen}"
                                )
                            if row_review_id and clean_review_id != row_review_id:
                                raise ValueError(
                                    f"stale_review_id: active review_id is {row_review_id!r}, got {clean_review_id!r}"
                                )
                            if row_verdict in _COMPLETED_VERDICTS and clean_verdict != row_verdict:
                                raise ValueError(
                                    f"cannot_overwrite_completed_verdict: {row_verdict!r} cannot be "
                                    f"overwritten by {clean_verdict!r} without force=True"
                                )
                        store_claim_gen = (row_claim_gen + 1) if authorized_override else row_claim_gen
                    else:
                        if not authorized_override and clean_claim_gen not in (None, 0):
                            raise ValueError(
                                f"stale_claim_gen: no active claim for {clean_repo}#{clean_pr}@{clean_sha}"
                            )
                        store_claim_gen = 0

                    store_sha = clean_sha
                    if row is not None:
                        existing_sha = str(row["head_sha"])
                        if len(existing_sha) > len(clean_sha):
                            store_sha = existing_sha
                        if existing_sha != store_sha:
                            conn.execute(
                                "DELETE FROM pr_reviews WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                                (clean_repo, clean_pr, existing_sha),
                            )
                            conn.execute(
                                """
                                INSERT INTO pr_reviews (
                                    repo, pr_number, head_sha, verdict, reviewer_role,
                                    summary, findings_count, review_id, claim_gen, updated_at
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    clean_repo,
                                    clean_pr,
                                    store_sha,
                                    clean_verdict,
                                    clean_role,
                                    clean_summary,
                                    clean_findings,
                                    clean_review_id,
                                    store_claim_gen,
                                    ts_iso,
                                ),
                            )
                        elif authorized_override:
                            conn.execute(
                                """
                                UPDATE pr_reviews
                                SET verdict = ?, reviewer_role = ?, summary = ?,
                                    findings_count = ?, review_id = ?, claim_gen = ?, updated_at = ?
                                WHERE repo = ? AND pr_number = ? AND head_sha = ?
                                """,
                                (
                                    clean_verdict,
                                    clean_role,
                                    clean_summary,
                                    clean_findings,
                                    clean_review_id,
                                    store_claim_gen,
                                    ts_iso,
                                    clean_repo,
                                    clean_pr,
                                    store_sha,
                                ),
                            )
                        else:
                            cur = conn.execute(
                                """
                                UPDATE pr_reviews
                                SET verdict = ?, reviewer_role = ?, summary = ?,
                                    findings_count = ?, review_id = ?, updated_at = ?
                                WHERE repo = ? AND pr_number = ? AND head_sha = ?
                                  AND review_id = ? AND claim_gen = ?
                                """,
                                (
                                    clean_verdict,
                                    clean_role,
                                    clean_summary,
                                    clean_findings,
                                    clean_review_id,
                                    ts_iso,
                                    clean_repo,
                                    clean_pr,
                                    store_sha,
                                    row_review_id,
                                    row_claim_gen,
                                ),
                            )
                            if cur.rowcount != 1:
                                raise ValueError(
                                    f"stale_claim: concurrent update prevented recording review for {clean_repo}#{clean_pr}@{store_sha}"
                                )
                    else:
                        conn.execute(
                            """
                            INSERT INTO pr_reviews (
                                repo, pr_number, head_sha, verdict, reviewer_role,
                                summary, findings_count, review_id, claim_gen, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                clean_repo,
                                clean_pr,
                                store_sha,
                                clean_verdict,
                                clean_role,
                                clean_summary,
                                clean_findings,
                                clean_review_id,
                                store_claim_gen,
                                ts_iso,
                            ),
                        )

                    conn.execute(
                        """
                        INSERT INTO pr_review_events (
                            repo, pr_number, head_sha, verdict, reviewer_role,
                            summary, findings_count, review_id, claim_gen, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_repo,
                            clean_pr,
                            store_sha,
                            clean_verdict,
                            clean_role,
                            clean_summary,
                            clean_findings,
                            clean_review_id,
                            store_claim_gen,
                            ts_iso,
                        ),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

        return {
            "repo": clean_repo,
            "prNumber": clean_pr,
            "headSha": store_sha,
            "verdict": clean_verdict,
            "reviewerRole": clean_role,
            "summary": clean_summary,
            "findingsCount": clean_findings,
            "reviewId": clean_review_id,
            "claimGen": store_claim_gen,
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
    if len(raw_json.encode("utf-8", errors="replace")) > _GH_MAX_OUTPUT_BYTES:
        raise ValueError(f"invalid_gh_pr_json: payload exceeds {_GH_MAX_OUTPUT_BYTES} bytes")
    try:
        data = json.loads(raw_json)
    except ValueError as exc:
        raise ValueError(f"invalid_gh_pr_json: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid_gh_pr_json: top-level JSON must be an object")

    pr_num = _validate_pr_number(data.get("number"))
    head_sha = _validate_full_head_sha(data.get("headRefOid"))
    return {
        "prNumber": pr_num,
        "title": _sanitize_short_field(data.get("title"), 300),
        "headSha": head_sha,
        "baseBranch": _sanitize_short_field(data.get("baseRefName"), 256),
        "headBranch": _sanitize_short_field(data.get("headRefName"), 256),
        "url": _sanitize_short_field(data.get("url"), 512),
        "state": _sanitize_short_field(data.get("state"), 64),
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
    clean_timeout = _validate_timeout(timeout)

    if runner is None:
        gh_exe = shutil.which("gh")
        if not gh_exe:
            raise RuntimeError(f"gh CLI not found in PATH for {clean_repo}#{clean_pr}")
        gh_bin = str(Path(gh_exe).resolve())
    else:
        gh_bin = "gh"

    argv = [
        gh_bin,
        "pr",
        "view",
        str(clean_pr),
        f"--repo={clean_repo}",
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
                timeout=clean_timeout,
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

    if isinstance(stdout, bytes):
        if len(stdout) > _GH_MAX_OUTPUT_BYTES:
            raise RuntimeError(
                f"gh pr view output exceeded {_GH_MAX_OUTPUT_BYTES} bytes for {clean_repo}#{clean_pr}"
            )
        stdout_text = stdout.decode("utf-8", errors="replace")
    else:
        stdout_text = str(stdout or "")
        if len(stdout_text.encode("utf-8", errors="replace")) > _GH_MAX_OUTPUT_BYTES:
            raise RuntimeError(
                f"gh pr view output exceeded {_GH_MAX_OUTPUT_BYTES} bytes for {clean_repo}#{clean_pr}"
            )

    try:
        parsed = parse_gh_pr_json(stdout_text)
    except ValueError as exc:
        raise RuntimeError(f"invalid gh pr view JSON for {clean_repo}#{clean_pr}: {exc}") from exc

    if parsed["prNumber"] != clean_pr:
        raise RuntimeError(
            f"gh pr view PR number mismatch for {clean_repo}#{clean_pr}: got #{parsed['prNumber']}"
        )
    return parsed
