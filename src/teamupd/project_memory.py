"""Zero-dependency, verifiable & invalidatable SQLite project memory store (v0.9.0).

Stores only accepted-run-backed project memories with commit/task provenance,
secret redaction, idempotent deduplication, path-overlap auto-invalidation,
and bounded Markdown context rendering.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import threading
import time
from typing import Any
import uuid

from trisession.readable_diff import redact_secrets_only

__all__ = [
    "VALID_MEMORY_KINDS",
    "MAX_SUMMARY_CHARS",
    "MAX_EXTRACTED_MEMORIES",
    "VerifiedMemoryStore",
    "extract_memories_from_accepted_run",
]

VALID_MEMORY_KINDS: tuple[str, ...] = (
    "convention",
    "pitfall",
    "verify_hint",
    "architecture_note",
)
MAX_SUMMARY_CHARS = 280
MAX_EXTRACTED_MEMORIES = 4
_MAX_ANCHOR_PATHS = 32
_MAX_REASON_CHARS = 160
_MAX_PROJECT_ID_CHARS = 128

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_NON_WS_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_DARWIN_OS_ROOT_SYMLINKS = frozenset((Path("/var"), Path("/tmp"), Path("/etc")))

_PITFALL_HINTS = ("pitfall", "avoid", "never", "regression", "workaround", "gotcha", "坑", "避免", "禁止", "回归")
_ARCH_HINTS = ("architecture", "schema", "sqlite", "module", "protocol", "store", "engine", "架构", "模块", "表结构")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    if not raw or not raw.strip() or "\x00" in raw or _CONTROL_CHARS_RE.search(raw):
        raise ValueError(f"invalid_db_path: {db_path!r}")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise ValueError(f"invalid_db_path: UNC path not allowed: {raw!r}")

    path = Path(db_path)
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


def _validate_project_id(project_id: object) -> str:
    if not isinstance(project_id, str):
        raise ValueError("invalid_project_id: must be a non-empty string")
    if "\x00" in project_id or _CONTROL_CHARS_RE.search(project_id):
        raise ValueError("invalid_project_id: control characters not allowed")
    cleaned = project_id.strip()
    if not cleaned or len(cleaned) > _MAX_PROJECT_ID_CHARS:
        raise ValueError(f"invalid_project_id: {project_id!r}")
    return cleaned


def _validate_kind(kind: object) -> str:
    if not isinstance(kind, str) or kind not in VALID_MEMORY_KINDS:
        raise ValueError(f"invalid_kind: must be one of {VALID_MEMORY_KINDS}, got {kind!r}")
    return kind


def _validate_source_task_ref(source_task_ref: object) -> str:
    if not isinstance(source_task_ref, str):
        raise ValueError("invalid_source_task_ref: must be a non-empty string")
    if "\x00" in source_task_ref or _CONTROL_CHARS_RE.search(source_task_ref):
        raise ValueError("invalid_source_task_ref: control characters not allowed")
    cleaned = source_task_ref.strip()
    if not cleaned:
        raise ValueError("invalid_source_task_ref: must be non-empty")
    return cleaned[:128]


def _validate_source_commit_sha(source_commit_sha: object) -> str:
    if not isinstance(source_commit_sha, str) or not _COMMIT_SHA_RE.fullmatch(source_commit_sha.strip()):
        raise ValueError(
            f"invalid_source_commit_sha: must be 7-40 hex chars, got {source_commit_sha!r}"
        )
    return source_commit_sha.strip().lower()


def _sanitize_summary(summary: object) -> tuple[str, str]:
    if not isinstance(summary, str):
        raise ValueError("invalid_summary: must be a string")
    no_ctrl = _NON_WS_CONTROL_CHARS_RE.sub("", summary)
    redacted = redact_secrets_only(no_ctrl)
    collapsed = _WS_RE.sub(" ", _CONTROL_CHARS_RE.sub(" ", redacted)).strip()
    if len(collapsed) > MAX_SUMMARY_CHARS:
        collapsed = collapsed[:MAX_SUMMARY_CHARS].rstrip()
    if not collapsed:
        raise ValueError("invalid_summary: must be non-empty after sanitization")
    norm = _WS_RE.sub(" ", collapsed).strip().casefold()
    return collapsed, norm


def _sanitize_reason(reason: object, *, default: str) -> str:
    raw = str(reason or "").replace("\x00", "")
    redacted = redact_secrets_only(raw)
    cleaned = _WS_RE.sub(" ", _CONTROL_CHARS_RE.sub(" ", redacted)).strip()
    if not cleaned:
        return default
    return cleaned[:_MAX_REASON_CHARS]


def _normalize_safe_relpath(raw_path: object) -> str:
    if not isinstance(raw_path, str):
        raise ValueError(f"invalid_anchor_path: must be a string, got {raw_path!r}")
    if "\x00" in raw_path or _CONTROL_CHARS_RE.search(raw_path):
        raise ValueError(f"invalid_anchor_path: control characters not allowed: {raw_path!r}")
    text = raw_path.strip().replace("\\", "/")
    if not text:
        raise ValueError("invalid_anchor_path: path cannot be empty")
    if text.startswith("/") or text.startswith("//") or _DRIVE_PREFIX_RE.match(text):
        raise ValueError(f"invalid_anchor_path: absolute path not allowed: {raw_path!r}")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    while text.endswith("/**") or text.endswith("/*"):
        text = text[:-3] if text.endswith("/**") else text[:-2]
        text = text.rstrip("/")
    if not text or text == ".":
        raise ValueError(f"invalid_anchor_path: invalid relative path: {raw_path!r}")
    parts = text.split("/")
    cleaned_parts: list[str] = []
    for part in parts:
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError(f"invalid_anchor_path: parent traversal not allowed: {raw_path!r}")
        if ":" in part:
            raise ValueError(f"invalid_anchor_path: colon not allowed in path segment: {raw_path!r}")
        cleaned_parts.append(part)
    if not cleaned_parts:
        raise ValueError(f"invalid_anchor_path: invalid relative path: {raw_path!r}")
    return "/".join(cleaned_parts)


def _validate_anchor_paths(anchor_paths: Sequence[str] | None) -> list[str]:
    if anchor_paths is None:
        return []
    if isinstance(anchor_paths, (str, bytes)):
        raise ValueError("invalid_anchor_paths: must be a sequence of relative path strings")
    result: list[str] = []
    seen: set[str] = set()
    for raw in anchor_paths:
        norm = _normalize_safe_relpath(raw)
        key = norm.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(norm)
        if len(result) >= _MAX_ANCHOR_PATHS:
            break
    return result


def _try_normalize_relpaths(paths: Sequence[str] | None) -> list[str]:
    if not paths or isinstance(paths, (str, bytes)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            norm = _normalize_safe_relpath(raw)
        except ValueError:
            continue
        key = norm.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return out


def _paths_overlap(left: str, right: str) -> bool:
    a = left.casefold()
    b = right.casefold()
    if a == b:
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


def _any_path_overlap(anchor_paths: Sequence[str], candidate_paths: Sequence[str]) -> int:
    if not anchor_paths or not candidate_paths:
        return 0
    hits = 0
    for anchor in anchor_paths:
        if any(_paths_overlap(anchor, cand) for cand in candidate_paths):
            hits += 1
    return hits


def _merge_anchor_paths(existing: Sequence[str], incoming: Sequence[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for p in (*existing, *incoming):
        key = p.casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(p)
        if len(merged) >= _MAX_ANCHOR_PATHS:
            break
    return merged


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


class VerifiedMemoryStore:
    """Thread-safe SQLite WAL store for verified, invalidatable project memories."""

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
                        CREATE TABLE IF NOT EXISTS project_memories (
                            memory_id TEXT PRIMARY KEY,
                            project_id TEXT NOT NULL,
                            kind TEXT NOT NULL,
                            summary TEXT NOT NULL,
                            summary_norm TEXT NOT NULL,
                            anchor_paths_json TEXT NOT NULL,
                            source_task_ref TEXT NOT NULL,
                            source_commit_sha TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            verified_at TEXT NOT NULL,
                            invalidated_at TEXT,
                            invalidated_reason TEXT
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_project_memories_active
                        ON project_memories(project_id, invalidated_at, verified_at DESC)
                        """
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            anchors_raw = json.loads(row["anchor_paths_json"])
            anchors = [str(p) for p in anchors_raw if isinstance(p, str)] if isinstance(anchors_raw, list) else []
        except ValueError:
            anchors = []
        return {
            "memory_id": row["memory_id"],
            "project_id": row["project_id"],
            "kind": row["kind"],
            "summary": row["summary"],
            "summary_norm": row["summary_norm"],
            "anchor_paths": anchors,
            "source_task_ref": row["source_task_ref"],
            "source_commit_sha": row["source_commit_sha"],
            "created_at": row["created_at"],
            "verified_at": row["verified_at"],
            "invalidated_at": row["invalidated_at"],
            "invalidated_reason": row["invalidated_reason"],
        }

    def record_verified_memory(
        self,
        project_id: str,
        *,
        kind: str,
        summary: str,
        anchor_paths: Sequence[str] = (),
        source_task_ref: str,
        source_commit_sha: str,
    ) -> dict[str, Any]:
        pid = _validate_project_id(project_id)
        clean_kind = _validate_kind(kind)
        clean_summary, summary_norm = _sanitize_summary(summary)
        clean_anchors = _validate_anchor_paths(anchor_paths)
        clean_task_ref = _validate_source_task_ref(source_task_ref)
        clean_sha = _validate_source_commit_sha(source_commit_sha)
        now = _utc_now_iso()

        with self._lock:
            with closing(self._connect(isolation_level=None)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        """
                        SELECT * FROM project_memories
                        WHERE project_id = ?
                          AND kind = ?
                          AND summary_norm = ?
                          AND invalidated_at IS NULL
                        ORDER BY verified_at DESC
                        LIMIT 1
                        """,
                        (pid, clean_kind, summary_norm),
                    ).fetchone()

                    if existing is not None:
                        existing_dict = self._row_to_dict(existing)
                        merged_anchors = _merge_anchor_paths(existing_dict["anchor_paths"], clean_anchors)
                        conn.execute(
                            """
                            UPDATE project_memories
                            SET summary = ?,
                                anchor_paths_json = ?,
                                source_task_ref = ?,
                                source_commit_sha = ?,
                                verified_at = ?
                            WHERE memory_id = ?
                            """,
                            (
                                clean_summary,
                                json.dumps(merged_anchors, ensure_ascii=False, separators=(",", ":")),
                                clean_task_ref,
                                clean_sha,
                                now,
                                existing["memory_id"],
                            ),
                        )
                        row = conn.execute(
                            "SELECT * FROM project_memories WHERE memory_id = ?",
                            (existing["memory_id"],),
                        ).fetchone()
                    else:
                        memory_id = f"mem-{uuid.uuid4().hex[:12]}"
                        conn.execute(
                            """
                            INSERT INTO project_memories (
                                memory_id, project_id, kind, summary, summary_norm,
                                anchor_paths_json, source_task_ref, source_commit_sha,
                                created_at, verified_at, invalidated_at, invalidated_reason
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                            """,
                            (
                                memory_id,
                                pid,
                                clean_kind,
                                clean_summary,
                                summary_norm,
                                json.dumps(clean_anchors, ensure_ascii=False, separators=(",", ":")),
                                clean_task_ref,
                                clean_sha,
                                now,
                                now,
                            ),
                        )
                        row = conn.execute(
                            "SELECT * FROM project_memories WHERE memory_id = ?",
                            (memory_id,),
                        ).fetchone()

                    conn.execute("COMMIT")
                    assert row is not None
                    return self._row_to_dict(row)
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def list_memories(
        self,
        project_id: str,
        *,
        include_invalidated: bool = False,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        pid = _validate_project_id(project_id)
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError(f"invalid_limit: must be an integer, got {limit!r}")
        if limit <= 0:
            return []
        capped_limit = min(limit, 500)

        sql = "SELECT * FROM project_memories WHERE project_id = ?"
        if not include_invalidated:
            sql += " AND invalidated_at IS NULL"
        sql += " ORDER BY verified_at DESC, created_at DESC LIMIT ?"

        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(sql, (pid, capped_limit)).fetchall()
                return [self._row_to_dict(r) for r in rows]

    def invalidate_memory(
        self,
        memory_id: str,
        *,
        reason: str = "manual",
        project_id: str | None = None,
    ) -> bool:
        if not isinstance(memory_id, str) or not memory_id.strip():
            return False
        pid = _validate_project_id(project_id) if project_id is not None else None
        clean_id = memory_id.strip()
        clean_reason = _sanitize_reason(reason, default="manual")
        now = _utc_now_iso()

        with self._lock:
            with closing(self._connect(isolation_level=None)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if pid is not None:
                        cur = conn.execute(
                            """
                            UPDATE project_memories
                            SET invalidated_at = ?, invalidated_reason = ?
                            WHERE memory_id = ? AND project_id = ? AND invalidated_at IS NULL
                            """,
                            (now, clean_reason, clean_id, pid),
                        )
                    else:
                        cur = conn.execute(
                            """
                            UPDATE project_memories
                            SET invalidated_at = ?, invalidated_reason = ?
                            WHERE memory_id = ? AND invalidated_at IS NULL
                            """,
                            (now, clean_reason, clean_id),
                        )
                    conn.execute("COMMIT")
                    return cur.rowcount > 0
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def invalidate_stale_for_paths(
        self,
        project_id: str,
        changed_paths: Sequence[str],
        *,
        reason: str = "anchored_files_changed",
    ) -> int:
        pid = _validate_project_id(project_id)
        clean_changed = _try_normalize_relpaths(changed_paths)
        if not clean_changed:
            return 0
        clean_reason = _sanitize_reason(reason, default="anchored_files_changed")
        now = _utc_now_iso()

        with self._lock:
            with closing(self._connect(isolation_level=None)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    rows = conn.execute(
                        """
                        SELECT memory_id, anchor_paths_json
                        FROM project_memories
                        WHERE project_id = ? AND invalidated_at IS NULL
                        """,
                        (pid,),
                    ).fetchall()
                    stale_ids: list[str] = []
                    for row in rows:
                        try:
                            raw_anchors = json.loads(row["anchor_paths_json"])
                        except ValueError:
                            raw_anchors = []
                        anchors = [str(p) for p in raw_anchors if isinstance(p, str)] if isinstance(raw_anchors, list) else []
                        if _any_path_overlap(anchors, clean_changed) > 0:
                            stale_ids.append(row["memory_id"])

                    for mid in stale_ids:
                        conn.execute(
                            """
                            UPDATE project_memories
                            SET invalidated_at = ?, invalidated_reason = ?
                            WHERE memory_id = ? AND invalidated_at IS NULL
                            """,
                            (now, clean_reason, mid),
                        )
                    conn.execute("COMMIT")
                    return len(stale_ids)
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def build_memory_context_block(
        self,
        project_id: str,
        *,
        target_paths: Sequence[str] = (),
        max_items: int = 6,
        max_chars: int = 1600,
    ) -> str:
        pid = _validate_project_id(project_id)
        if isinstance(max_items, bool) or not isinstance(max_items, int):
            raise ValueError(f"invalid_max_items: {max_items!r}")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise ValueError(f"invalid_max_chars: {max_chars!r}")
        if max_items <= 0 or max_chars <= 0:
            return ""

        active = self.list_memories(pid, include_invalidated=False, limit=200)
        if not active:
            return ""

        clean_targets = _try_normalize_relpaths(target_paths)
        overlapping: list[tuple[int, int, dict[str, Any]]] = []
        general: list[tuple[int, int, dict[str, Any]]] = []
        for idx, item in enumerate(active):
            hits = _any_path_overlap(item["anchor_paths"], clean_targets) if clean_targets else 0
            if hits > 0:
                overlapping.append((-hits, idx, item))
            else:
                # Prioritize unanchored or convention memories as general fallback.
                prio = 0 if not item["anchor_paths"] else (1 if item["kind"] == "convention" else 2)
                general.append((prio, idx, item))

        overlapping.sort(key=lambda t: (t[0], t[1]))
        general.sort(key=lambda t: (t[0], t[1]))
        selected = [t[2] for t in overlapping] + [t[2] for t in general]
        selected = selected[:max_items]

        header = "## Verified Project Memory"
        if len(header) >= max_chars:
            return _truncate_text(header, max_chars)

        lines: list[str] = [header]
        current_len = len(header)
        for item in selected:
            short_sha = item["source_commit_sha"][:7]
            anchors = item["anchor_paths"]
            anchor_suffix = f" [paths: {', '.join(anchors[:3])}]" if anchors else ""
            meta_suffix = f" ({item['source_task_ref']}@{short_sha})"
            line = f"- [{item['kind']}] {item['summary']}{anchor_suffix}{meta_suffix}"

            needed = 1 + len(line)  # newline + line
            if current_len + needed <= max_chars:
                lines.append(line)
                current_len += needed
                continue

            # Try compact form without anchor list before truncating.
            compact_line = f"- [{item['kind']}] {item['summary']}{meta_suffix}"
            if current_len + 1 + len(compact_line) <= max_chars:
                lines.append(compact_line)
                current_len += 1 + len(compact_line)
                continue

            remaining = max_chars - current_len - 1
            if len(lines) == 1 and remaining >= 12:
                lines.append(_truncate_text(compact_line, remaining))
            break

        if len(lines) == 1:
            return ""
        return "\n".join(lines)


def _format_verify_command(raw_cmd: Any) -> str:
    if isinstance(raw_cmd, str):
        return _WS_RE.sub(" ", raw_cmd.replace("\x00", "")).strip()
    if isinstance(raw_cmd, Sequence) and not isinstance(raw_cmd, (str, bytes)):
        parts = [str(x).replace("\x00", "").strip() for x in raw_cmd if str(x).strip()]
        return " ".join(parts)
    if isinstance(raw_cmd, Mapping):
        inner = raw_cmd.get("command") or raw_cmd.get("argv") or raw_cmd.get("cmd")
        return _format_verify_command(inner)
    return ""


def _infer_memory_kind(text: str) -> str:
    lowered = text.casefold()
    if any(tok in lowered for tok in _PITFALL_HINTS):
        return "pitfall"
    if any(tok in lowered for tok in _ARCH_HINTS):
        return "architecture_note"
    return "convention"


def _extract_valid_sha(*candidates: Any) -> str:
    for cand in candidates:
        if isinstance(cand, str) and _COMMIT_SHA_RE.fullmatch(cand.strip()):
            return cand.strip().lower()
    return ""


def extract_memories_from_accepted_run(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Deterministically extract up to 4 minimal verifiable memories from an accepted run detail.

    Returns ``[]`` whenever ``detail.get("status") != "accepted"``.
    """
    if not isinstance(detail, Mapping):
        return []
    if str(detail.get("status") or "").strip() != "accepted":
        return []

    raw_task_ref = detail.get("taskRef") or detail.get("task_ref")
    if not isinstance(raw_task_ref, str) or not raw_task_ref.strip():
        return []
    try:
        task_ref = _validate_source_task_ref(raw_task_ref)
    except ValueError:
        return []

    merge_result = detail.get("mergeResult") or detail.get("merge_result")
    merge_sha = ""
    if isinstance(merge_result, Mapping):
        merge_sha = _extract_valid_sha(
            merge_result.get("commitSha"),
            merge_result.get("commit_sha"),
            merge_result.get("mergeCommit"),
            merge_result.get("headSha"),
        )
    run_sha = _extract_valid_sha(
        merge_sha,
        detail.get("commitSha"),
        detail.get("commit_sha"),
    )

    cards = detail.get("cards")
    if not isinstance(cards, Sequence) or isinstance(cards, (str, bytes)):
        return []

    extracted: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _push(kind: str, raw_summary: str, anchors: list[str], commit_sha: str) -> None:
        if len(extracted) >= MAX_EXTRACTED_MEMORIES:
            return
        try:
            clean_summary, summary_norm = _sanitize_summary(raw_summary)
        except ValueError:
            return
        dedup_key = (kind, summary_norm)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        extracted.append(
            {
                "kind": kind,
                "summary": clean_summary,
                "anchor_paths": anchors,
                "source_task_ref": task_ref,
                "source_commit_sha": commit_sha,
            }
        )

    for card in cards:
        if len(extracted) >= MAX_EXTRACTED_MEMORIES:
            break
        if not isinstance(card, Mapping):
            continue
        card_status = str(card.get("status") or card.get("dbStatus") or "").strip().lower()
        if card_status != "passed":
            continue

        delivery = card.get("delivery") if isinstance(card.get("delivery"), Mapping) else {}
        commit_sha = _extract_valid_sha(
            card.get("commitSha"),
            card.get("commit_sha"),
            delivery.get("commitSha") if isinstance(delivery, Mapping) else "",
            delivery.get("commit_sha") if isinstance(delivery, Mapping) else "",
            run_sha,
        )
        if not commit_sha:
            continue

        raw_changed = (
            (delivery.get("changedPaths") if isinstance(delivery, Mapping) else None)
            or (delivery.get("changed_paths") if isinstance(delivery, Mapping) else None)
            or card.get("changedPaths")
            or card.get("changed_paths")
            or card.get("paths")
            or ()
        )
        anchors = _try_normalize_relpaths(raw_changed)[:_MAX_ANCHOR_PATHS]

        verify_cmds = card.get("verifyCommands") or card.get("verify_commands") or ()
        if isinstance(verify_cmds, Sequence) and not isinstance(verify_cmds, (str, bytes)):
            formatted_cmds: list[str] = []
            for cmd in verify_cmds:
                text = _format_verify_command(cmd)
                if text and text not in formatted_cmds:
                    formatted_cmds.append(text)
            if formatted_cmds:
                joined = "; ".join(formatted_cmds[:2])
                _push("verify_hint", f"Verify command: {joined}", anchors, commit_sha)

        raw_delivery_summary = (
            (delivery.get("deliverySummary") if isinstance(delivery, Mapping) else None)
            or (delivery.get("delivery_summary") if isinstance(delivery, Mapping) else None)
            or card.get("deliverySummary")
            or card.get("delivery_summary")
        )
        if isinstance(raw_delivery_summary, str) and raw_delivery_summary.strip():
            first_line = next(
                (ln.strip() for ln in raw_delivery_summary.replace("\r\n", "\n").split("\n") if ln.strip()),
                "",
            )
            if first_line:
                kind = _infer_memory_kind(first_line)
                _push(kind, first_line, anchors, commit_sha)

    return extracted
