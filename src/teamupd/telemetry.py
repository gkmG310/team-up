"""Local-only usage telemetry, relational KPIs, and breakpoint reports."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import html
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable

from . import SUPPORTED_ROLES
from .adapters import get_registry
from trisession.readable_diff import redact_secrets_only


_SUCCESS_OUTCOMES = frozenset({"ok", "pass", "passed", "success", "reused"})
_FAILURE_OUTCOMES = frozenset({"blocked", "error", "fail", "failed", "failure", "cancelled", "canceled"})
_VERIFY_REASONS = frozenset({"verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid"})
_TIMEOUT_REASONS = frozenset({
    "headless_timed_out",
    "headless_stalled",
    "headless_zero_progress_stalled",
    "verify_hook_timeout",
    "lead_timeout",
    "timeout",
})
_EARLY_CRASH_REASONS = frozenset({
    "headless_launch_failed",
    "headless_sandbox_failed",
    "headless_output_parse",
})
_INFRA_OR_MANUAL_REASONS = frozenset({
    "headless_runner_interrupted",
    "task_cancelled",
    "superseded_landed_3_of_4",
})
_META_KEYS = frozenset({
    "blockerCount",
    "blocksRelease",
    "branchName",
    "cardId",
    "checkCount",
    "concernCount",
    "contextRatio",
    "controllerUsed",
    "discussionId",
    "dispatchId",
    "dispatchLocked",
    "durationMs",
    "entityId",
    "exitCode",
    "failedCount",
    "fromMode",
    "latencyMs",
    "leadLatencyMs",
    "participantCount",
    "passedCount",
    "position",
    "prefixHash",
    "prefixSha256",
    "prefixStable",
    "readyToDispatch",
    "reasonCode",
    "recommendedRole",
    "requestId",
    "reviewerCount",
    "roleCount",
    "runId",
    "salvaged",
    "sessionReused",
    "source",
    "stateSeq",
    "status",
    "superseded",
    "taskKind",
    "toMode",
    "triggeredBy",
    "turnCount",
    "verdict",
    "view",
    "windowHours",
})
_META_ALIASES = {
    "card_id": "cardId",
    "discussion_id": "discussionId",
    "dispatch_id": "dispatchId",
    "dispatch_locked": "dispatchLocked",
    "duration_ms": "durationMs",
    "entity_id": "entityId",
    "exit_code": "exitCode",
    "latency_ms": "latencyMs",
    "lead_latency_ms": "leadLatencyMs",
    "prefix_hash": "prefixHash",
    "prefix_sha256": "prefixSha256",
    "prefix_stable": "prefixStable",
    "ready_to_dispatch": "readyToDispatch",
    "reason_code": "reasonCode",
    "request_id": "requestId",
    "run_id": "runId",
    "session_reused": "sessionReused",
    "state_seq": "stateSeq",
}
_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: object) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and math.isfinite(float(value)):
        stamp = float(value)
        if abs(stamp) >= 100_000_000_000:
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                return _parse_ts(float(raw))
            except ValueError:
                return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_ts(value: object) -> str:
    return (_parse_ts(value) or _utcnow()).isoformat()


def _in_window(value: object, cutoff: datetime, end: datetime) -> bool:
    parsed = _parse_ts(value)
    return parsed is not None and cutoff <= parsed <= end


def _clean_token(value: object, max_len: int = 64, *, lower: bool = False) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if lower:
        text = text.lower()
    return _TOKEN_RE.sub("_", text)[:max_len].strip("_")


def _json_obj(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _clean_meta(raw: object) -> dict[str, Any]:
    source = _json_obj(raw)
    clean: dict[str, Any] = {}
    for raw_key, value in source.items():
        if not isinstance(raw_key, str):
            continue
        key = _META_ALIASES.get(raw_key, raw_key)
        if key not in _META_KEYS:
            continue
        if isinstance(value, bool):
            clean[key] = value
        elif isinstance(value, int):
            clean[key] = max(-1_000_000_000, min(1_000_000_000, value))
        elif isinstance(value, float) and math.isfinite(value):
            clean[key] = max(-1_000_000_000.0, min(1_000_000_000.0, value))
        elif isinstance(value, str):
            # Metadata is deliberately token-only: no prompts, titles, logs, or diffs.
            token = _clean_token(value, 96)
            if token:
                clean[key] = token
        if len(clean) >= 32:
            break
    return clean


def ensure_telemetry_schema(conn: sqlite3.Connection) -> None:
    """Idempotently create the compact, raw-text-free telemetry event table."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telemetry_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            event_name TEXT NOT NULL,
            outcome TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT '',
            task_id TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_events_created_at "
        "ON telemetry_events(created_at)"
    )


def record_telemetry_event(db_path: Path | str, payload: dict[str, Any]) -> int:
    """Sanitize and persist one event; unknown payload/meta fields are discarded."""
    if not isinstance(payload, dict):
        raise ValueError("telemetry_payload_must_be_object")
    category = _clean_token(payload.get("category") or "ui", 32, lower=True)
    event_name = _clean_token(
        payload.get("event_name") or payload.get("eventName") or payload.get("action"),
        64,
        lower=True,
    )
    if not category or not event_name:
        raise ValueError("telemetry_category_and_event_name_required")
    outcome = _clean_token(payload.get("outcome") or "ok", 24, lower=True)
    meta = _clean_meta(payload.get("meta") if "meta" in payload else payload.get("meta_json"))
    for source_key, meta_key in (
        ("reason_code", "reasonCode"),
        ("reasonCode", "reasonCode"),
        ("duration_ms", "durationMs"),
        ("durationMs", "durationMs"),
        ("entity_id", "entityId"),
        ("entityId", "entityId"),
    ):
        if source_key in payload and meta_key not in meta:
            meta.update(_clean_meta({meta_key: payload[source_key]}))

    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path), timeout=5.0, isolation_level=None)) as conn:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_telemetry_schema(conn)
            cursor = conn.execute(
                """
                INSERT INTO telemetry_events(
                    category, event_name, outcome, role, mode, project_id,
                    task_id, session_id, meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    category,
                    event_name,
                    outcome,
                    _clean_token(payload.get("role"), 32, lower=True),
                    _clean_token(payload.get("mode"), 32, lower=True),
                    _clean_token(payload.get("project_id") or payload.get("projectId"), 64),
                    _clean_token(payload.get("task_id") or payload.get("taskId"), 96),
                    _clean_token(payload.get("session_id") or payload.get("sessionId"), 96),
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                    _iso_ts(payload.get("created_at") or payload.get("createdAt")),
                ),
            )
            rowid = int(cursor.lastrowid or 0)
            conn.execute("COMMIT")
            return rowid
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _clamp_window(value: object) -> int:
    try:
        hours = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        hours = 168
    return max(1, min(2160, hours))


def _percentile(values: Iterable[int], pct: float) -> int:
    ordered = sorted(values)
    if not ordered:
        return 0
    index = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return int(ordered[index])


def _fetch_window(
    conn: sqlite3.Connection,
    table: str,
    columns: str,
    time_columns: tuple[str, ...],
    cutoff_iso: str,
    end_iso: str,
) -> list[sqlite3.Row]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if not exists:
        return []
    cutoff_dt = _parse_ts(cutoff_iso)
    end_dt = _parse_ts(end_iso)
    if cutoff_dt is None or end_dt is None:
        return []
    # Pad SQL julianday coarse pre-filter by 1 second so IEEE-754 float rounding
    # never drops boundary rows, then enforce exact microsecond datetime bounds in Python.
    sql_cutoff = (cutoff_dt - timedelta(seconds=1)).isoformat()
    sql_end = (end_dt + timedelta(seconds=1)).isoformat()
    clauses = " OR ".join(
        f"(julianday({column}) >= julianday(?) AND julianday({column}) <= julianday(?))"
        for column in time_columns
    )
    params: list[str] = []
    for _ in time_columns:
        params.extend((sql_cutoff, sql_end))
    rows = conn.execute(
        f"SELECT {columns} FROM {table} WHERE {clauses} ORDER BY rowid ASC", params
    ).fetchall()
    return [
        row for row in rows
        if any(_in_window(row[column], cutoff_dt, end_dt) for column in time_columns)
    ]


def _discussion_scope_key(project_id: str, raw_entity: str) -> tuple[str, str]:
    return (project_id.strip(), raw_entity)


def _event_identity(row: sqlite3.Row, meta: dict[str, Any], *, discussion: bool) -> str:
    if discussion:
        explicit = str(meta.get("discussionId") or meta.get("entityId") or "").strip()
        if explicit:
            return explicit
    else:
        explicit = str(meta.get("entityId") or meta.get("requestId") or "").strip()
        if explicit:
            return explicit
    task_id = str(row["task_id"] or "").strip()
    if task_id:
        return task_id
    session_id = str(row["session_id"] or "").strip()
    if session_id and session_id != "workbench-v4":
        return session_id
    if discussion:
        explicit = str(meta.get("discussionId") or "").strip()
        if explicit:
            return explicit
    return f"event:{int(row['id'])}"


def _meta_bool(meta: dict[str, Any], key: str) -> bool | None:
    if key not in meta:
        return None
    val = meta.get(key)
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return None


def _meta_pos_int(meta: dict[str, Any], key: str) -> int | None:
    val = meta.get(key)
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val > 0:
        return val
    if isinstance(val, str) and val.strip().isdigit():
        num = int(val.strip())
        return num if num > 0 else None
    return None


def _duration_ms(meta: dict[str, Any]) -> int:
    for key in ("durationMs", "leadLatencyMs", "latencyMs"):
        value = meta.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return max(0, min(2_147_483_647, int(value)))
    return 0


def _new_host(role: str) -> dict[str, Any]:
    return {
        "role": role,
        "total": 0,
        "passedCount": 0,
        "blockedCount": 0,
        "timeoutCount": 0,
        "reusedCount": 0,
        "salvagedCount": 0,
        "_reasons": Counter(),
    }


def _breakpoint(code: str, title: str, severity: str, metric: str, recommendation: str) -> dict[str, str]:
    return {
        "code": code,
        "title": title,
        "severity": severity,
        "metric": metric,
        "recommendation": recommendation,
    }


def _build_from_conn(
    conn: sqlite3.Connection,
    window_hours: object,
    since_ts: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    hours = _clamp_window(window_hours)
    end = _utcnow()
    cutoff = end - timedelta(hours=hours)
    baseline_dt = _parse_ts(since_ts) if since_ts else None
    effective_baseline_iso: str | None = None
    baseline_applied = False
    if baseline_dt is not None:
        if baseline_dt > end:
            baseline_dt = end
        effective_baseline_iso = baseline_dt.isoformat()
        if baseline_dt > cutoff:
            cutoff = baseline_dt
            baseline_applied = True
    cutoff_iso, end_iso = cutoff.isoformat(), end.isoformat()

    telemetry = _fetch_window(
        conn,
        "telemetry_events",
        "id, category, event_name, outcome, role, mode, project_id, task_id, session_id, meta_json, created_at",
        ("created_at",),
        cutoff_iso,
        end_iso,
    )
    runs = _fetch_window(
        conn,
        "runs",
        "run_id, task_ref, project_id, lead_role, status, final_request_id, created_at, updated_at",
        ("created_at", "updated_at"),
        cutoff_iso,
        end_iso,
    )
    tasks = _fetch_window(
        conn,
        "tasks",
        "run_id, card_id, status, assigned_role, reason_code, delivery_json, started_at, ended_at, updated_at",
        ("started_at", "ended_at", "updated_at"),
        cutoff_iso,
        end_iso,
    )
    dispatches = _fetch_window(
        conn,
        "dispatches",
        "dispatch_id, run_id, card_id, kind, role, status, exit_code, session_id, reason_code, stats_json, started_at, ended_at",
        ("started_at", "ended_at"),
        cutoff_iso,
        end_iso,
    )
    events = _fetch_window(
        conn,
        "events",
        "seq, ts, task_ref, sender_role, kind, meta_json",
        ("ts",),
        cutoff_iso,
        end_iso,
    )

    # Map each accepted/failed/cancelled run to its immutable terminal timestamp (from events,
    # final_accept approval record, or terminal tasks.ended_at) so post-baseline rename/archive/
    # delete/move updates to runs.updated_at never resurrect an old pre-baseline run.
    accepted_at_by_ref: dict[str, datetime] = {}
    accepted_at_by_req: dict[str, datetime] = {}
    terminal_at_by_ref: dict[tuple[str, str], datetime] = {}
    task_terminal_at_by_run: dict[tuple[str, str], datetime] = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'").fetchone():
        for ev_row in conn.execute(
            "SELECT task_ref, kind, ts, meta_json FROM events WHERE kind IN ('approval_decided', 'workbench_sync')"
        ).fetchall():
            meta = _json_obj(ev_row["meta_json"])
            ev_status = str(meta.get("status") or "")
            ts_dt = _parse_ts(ev_row["ts"])
            t_ref = str(ev_row["task_ref"] or "")
            if ts_dt is None or not t_ref:
                continue
            if ev_row["kind"] == "approval_decided" and ev_status == "accepted":
                prev = accepted_at_by_ref.get(t_ref)
                if prev is None or ts_dt < prev:
                    accepted_at_by_ref[t_ref] = ts_dt
            elif ev_row["kind"] == "workbench_sync" and ev_status in ("failed", "cancelled"):
                t_key = (t_ref, ev_status)
                prev_term = terminal_at_by_ref.get(t_key)
                if ev_status == "cancelled":
                    # Cancellation is terminal; use the earliest cancel timestamp so
                    # any historical duplicate cancel event cannot pull an old cancel
                    # into a post-baseline window.
                    if prev_term is None or ts_dt < prev_term:
                        terminal_at_by_ref[t_key] = ts_dt
                else:
                    # Failed runs can be retried and fail again; keep latest failure ts.
                    if prev_term is None or ts_dt > prev_term:
                        terminal_at_by_ref[t_key] = ts_dt
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone():
        for t_row in conn.execute(
            "SELECT run_id, status, ended_at FROM tasks "
            "WHERE status IN ('failed_exhausted', 'blocked_failed', 'cancelled') AND ended_at IS NOT NULL"
        ).fetchall():
            ts_dt = _parse_ts(t_row["ended_at"])
            r_id = str(t_row["run_id"] or "")
            if ts_dt is None or not r_id:
                continue
            bucket = "cancelled" if t_row["status"] == "cancelled" else "failed"
            prev_t = task_terminal_at_by_run.get((r_id, bucket))
            if bucket == "cancelled":
                if prev_t is None or ts_dt < prev_t:
                    task_terminal_at_by_run[(r_id, bucket)] = ts_dt
            else:
                if prev_t is None or ts_dt > prev_t:
                    task_terminal_at_by_run[(r_id, bucket)] = ts_dt
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'approvals'").fetchone():
        for ap_row in conn.execute(
            "SELECT request_id, task_ref, decided_at, created_at FROM approvals "
            "WHERE kind = 'final_accept' AND outcome = 'approved'"
        ).fetchall():
            ts_dt = _parse_ts(ap_row["decided_at"] or ap_row["created_at"])
            if ts_dt is None:
                continue
            req_id = str(ap_row["request_id"] or "")
            if req_id:
                accepted_at_by_req[req_id] = ts_dt
            t_ref = str(ap_row["task_ref"] or "")
            if t_ref:
                prev = accepted_at_by_ref.get(t_ref)
                if prev is None or ts_dt < prev:
                    accepted_at_by_ref[t_ref] = ts_dt

    def _run_accepted_ts(row: sqlite3.Row) -> object:
        cands: list[datetime] = []
        ref_dt = accepted_at_by_ref.get(str(row["task_ref"] or ""))
        if ref_dt is not None:
            cands.append(ref_dt)
        req_dt = accepted_at_by_req.get(str(row["final_request_id"] or ""))
        if req_dt is not None:
            cands.append(req_dt)
        if cands:
            return min(cands).isoformat()
        return row["created_at"]

    def _run_terminal_ts(row: sqlite3.Row, target_status: str) -> object:
        ref_dt = terminal_at_by_ref.get((str(row["task_ref"] or ""), target_status))
        if ref_dt is not None:
            return ref_dt.isoformat()
        task_dt = task_terminal_at_by_run.get((str(row["run_id"] or ""), target_status))
        if task_dt is not None:
            return task_dt.isoformat()
        return row["created_at"]

    created_runs = [row for row in runs if _in_window(row["created_at"], cutoff, end)]
    accepted_runs = [
        row for row in runs
        if row["status"] == "accepted" and _in_window(_run_accepted_ts(row), cutoff, end)
    ]
    run_refs = {str(row["run_id"]): str(row["task_ref"] or row["run_id"]) for row in runs}

    active_dispatches = [
        row for row in dispatches
        if _in_window(row["ended_at"] or row["started_at"], cutoff, end)
    ]
    started_dispatches = [row for row in dispatches if _in_window(row["started_at"], cutoff, end)]
    passed_dispatches = [row for row in active_dispatches if row["status"] == "passed"]
    failed_verify_dispatches = [
        row for row in active_dispatches if str(row["reason_code"] or "") in _VERIFY_REASONS
    ]
    verify_passed = len(passed_dispatches)
    verify_failed = len(failed_verify_dispatches)
    counted_verify_dispatch_ids = {
        str(row["dispatch_id"]) for row in passed_dispatches + failed_verify_dispatches
    }

    passed_tasks: dict[tuple[str, str], sqlite3.Row] = {}
    failed_tasks: dict[tuple[str, str], sqlite3.Row] = {}
    for row in tasks:
        activity = row["ended_at"] or row["updated_at"]
        if not _in_window(activity, cutoff, end):
            continue
        key = (str(row["run_id"]), str(row["card_id"]))
        if row["status"] == "passed":
            passed_tasks[key] = row
        elif row["status"] in ("failed_exhausted", "blocked_failed", "cancelled"):
            failed_tasks[key] = row

    reg = get_registry()
    extra_roles = [
        a.role for a in reg.all_adapters(include_disabled=False)
        if not a.builtin
    ]
    reg_roles = tuple(dict.fromkeys((*SUPPORTED_ROLES, *extra_roles)))
    hosts: dict[str, dict[str, Any]] = {role: _new_host(role) for role in reg_roles}
    infra_interrupted_count = 0
    for row in active_dispatches:
        role = _clean_token(row["role"] or "unknown", 32, lower=True) or "unknown"
        host = hosts.setdefault(role, _new_host(role))
        reason = str(row["reason_code"] or "")
        if reason == "headless_runner_interrupted":
            infra_interrupted_count += 1
            continue
        if row["status"] == "cancelled" or reason in _INFRA_OR_MANUAL_REASONS:
            continue
        host["total"] += 1
        if row["status"] == "passed":
            host["passedCount"] += 1
        elif reason in _TIMEOUT_REASONS or "timed_out" in reason or "stalled" in reason:
            host["timeoutCount"] += 1
        elif row["status"] == "failed":
            host["blockedCount"] += 1
        if row["status"] == "failed":
            host["_reasons"][reason or str(row["status"])] += 1
        stats = _json_obj(row["stats_json"])
        if stats.get("salvaged") is True:
            host["salvagedCount"] += 1

    # A repeated non-empty session on the same role/card is direct evidence of reuse.
    session_groups: dict[tuple[str, str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in active_dispatches:
        if row["session_id"]:
            session_groups[(str(row["role"]), str(row["run_id"]), str(row["card_id"]))].append(row)
    session_reuse_checks = 0
    session_reuse_hits = 0
    reused_dispatch_ids: set[str] = set()
    for group in session_groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda row: (str(row["started_at"] or ""), str(row["dispatch_id"])))
        seen: set[str] = set()
        for row in group:
            session_reuse_checks += 1
            session_id = str(row["session_id"])
            if session_id in seen:
                session_reuse_hits += 1
                reused_dispatch_ids.add(str(row["dispatch_id"]))
                role = _clean_token(row["role"] or "unknown", 32, lower=True) or "unknown"
                hosts.setdefault(role, _new_host(role))["reusedCount"] += 1
            seen.add(session_id)

    discuss_entities: set[tuple[str, str]] = set()
    discuss_latest: dict[tuple[str, str], tuple[int, int, int, datetime, int, str, dict[str, Any]]] = {}
    discuss_by_bare: dict[str, set[tuple[str, str]]] = defaultdict(set)
    discuss_by_task: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    discuss_by_task_bare: dict[str, set[tuple[str, str]]] = defaultdict(set)
    draft_entities: set[str] = set()
    draft_links: list[tuple[str, str, str, str]] = []
    lead_latencies: list[int] = []
    lead_timeouts = 0
    prefix_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    prefix_checks = 0
    prefix_matches = 0
    completed_event_ids: set[str] = set()
    handback_event_keys: set[tuple[str, str]] = set()
    early_crash_ids: set[str] = set()
    active_dispatch_ids = {str(item["dispatch_id"]) for item in active_dispatches}

    for row in telemetry:
        category = str(row["category"] or "").lower()
        name = str(row["event_name"] or "").lower()
        outcome = str(row["outcome"] or "").lower()
        role = _clean_token(row["role"], 32, lower=True)
        project_id = str(row["project_id"] or "").strip()
        task_id = str(row["task_id"] or "")
        meta = _json_obj(row["meta_json"])
        reason = str(meta.get("reasonCode") or "")
        dispatch_id = str(meta.get("dispatchId") or "")
        bare_entity = _event_identity(row, meta, discussion=True)
        entity = _discussion_scope_key(project_id, bare_entity)

        is_discuss = (
            (category == "lead" and name in ("discuss", "discussion", "turn", "message"))
            or (category in ("discuss", "discussion") and name not in ("plan",))
        )
        if is_discuss:
            discuss_entities.add(entity)
            discuss_by_bare[bare_entity].add(entity)
            if task_id:
                discuss_by_task[(project_id, task_id)].add(entity)
                discuss_by_task_bare[task_id].add(entity)
            ev_ts = _parse_ts(row["created_at"]) or datetime.min.replace(tzinfo=timezone.utc)
            ev_id = int(row["id"])
            is_sup = _meta_bool(meta, "superseded") is True
            seq_val = _meta_pos_int(meta, "stateSeq")
            rank = (0 if is_sup else 1, 1 if seq_val is not None else 0, seq_val or 0, ev_ts, ev_id)
            prev_disc = discuss_latest.get(entity)
            if prev_disc is None or rank >= prev_disc[:5]:
                discuss_latest[entity] = (*rank, outcome, meta)

        if category == "lead" or name.startswith("lead_"):
            duration = _duration_ms(meta)
            if duration > 0:
                lead_latencies.append(duration)
            if outcome == "timeout" or "timeout" in name or "timed_out" in name:
                lead_timeouts += 1

        if category == "draft" and name in ("propose", "submit", "launch", "committed") and outcome in _SUCCESS_OUTCOMES:
            draft_key = _event_identity(row, meta, discussion=False)
            draft_entities.add(draft_key)
            draft_links.append((draft_key, project_id, task_id, str(meta.get("discussionId") or "")))

        if category == "ops" and name in ("task_completed", "run_accepted") and outcome in _SUCCESS_OUTCOMES:
            completed_event_ids.add(str(meta.get("runId") or task_id or bare_entity))
        if category in ("ops", "session", "worker") and name in ("worker_handback", "handback") and outcome in _SUCCESS_OUTCOMES:
            handback_event_keys.add((task_id, str(meta.get("cardId") or role or bare_entity)))

        is_verify = category == "verify" or name.startswith("verify_")
        if is_verify and (not dispatch_id or dispatch_id not in counted_verify_dispatch_ids):
            if outcome in _SUCCESS_OUTCOMES:
                verify_passed += 1
            elif (
                outcome not in ("cancelled", "canceled")
                and reason not in _INFRA_OR_MANUAL_REASONS
                and (outcome in _FAILURE_OUTCOMES or outcome == "timeout" or reason in _VERIFY_REASONS)
            ):
                verify_failed += 1

        prefix = str(meta.get("prefixSha256") or meta.get("prefixHash") or "")
        if prefix:
            prefix_groups[(project_id, task_id or bare_entity)].append(prefix)
        if isinstance(meta.get("prefixStable"), bool):
            prefix_checks += 1
            prefix_matches += int(meta["prefixStable"])
        if isinstance(meta.get("sessionReused"), bool):
            session_reuse_checks += 1
            session_reuse_hits += int(meta["sessionReused"])
            if meta["sessionReused"] and role:
                hosts.setdefault(role, _new_host(role))["reusedCount"] += 1
        elif outcome == "reused" and not dispatch_id:
            session_reuse_checks += 1
            session_reuse_hits += 1
            if role:
                hosts.setdefault(role, _new_host(role))["reusedCount"] += 1

        if (
            role
            and category in ("dispatch", "ops", "session", "verify", "worker")
            and (not dispatch_id or dispatch_id not in active_dispatch_ids)
        ):
            if reason == "headless_runner_interrupted":
                infra_interrupted_count += 1
            elif outcome not in ("cancelled", "canceled") and reason not in _INFRA_OR_MANUAL_REASONS:
                host = hosts.setdefault(role, _new_host(role))
                host["total"] += 1
                is_timeout_ev = outcome == "timeout" or reason in _TIMEOUT_REASONS or "timed_out" in reason or "stalled" in reason
                if outcome in _SUCCESS_OUTCOMES:
                    host["passedCount"] += 1
                elif is_timeout_ev:
                    host["timeoutCount"] += 1
                elif outcome in _FAILURE_OUTCOMES:
                    host["blockedCount"] += 1
                if outcome in _FAILURE_OUTCOMES or outcome == "timeout":
                    host["_reasons"][reason or outcome] += 1
                if meta.get("salvaged") is True:
                    host["salvagedCount"] += 1
                exit_code = meta.get("exitCode")
                if (
                    outcome in _FAILURE_OUTCOMES
                    and isinstance(exit_code, int)
                    and not isinstance(exit_code, bool)
                    and exit_code != 0
                    and not is_timeout_ev
                    and reason not in _VERIFY_REASONS
                ):
                    early_crash_ids.add(dispatch_id or f"telemetry:{int(row['id'])}")

    for row in events:
        kind = str(row["kind"] or "").lower()
        meta = _json_obj(row["meta_json"])
        task_ref = str(row["task_ref"] or "")
        if kind == "worker_handback":
            handback_event_keys.add((task_ref, str(meta.get("cardId") or row["sender_role"] or "")))
        elif kind == "approval_decided" and str(meta.get("status") or "") == "accepted":
            completed_event_ids.add(str(meta.get("runId") or task_ref))
        elif kind in ("lead_timeout", "lead_timed_out"):
            lead_timeouts += 1
        if kind.startswith("lead_"):
            duration = _duration_ms(meta)
            if duration > 0:
                lead_latencies.append(duration)

    for sequence in prefix_groups.values():
        for previous, current in zip(sequence, sequence[1:]):
            prefix_checks += 1
            prefix_matches += int(previous == current)

    converted_discuss: set[tuple[str, str]] = set()
    for draft_key, draft_pid, task_id, explicit_discussion in draft_links:
        matched = False
        if explicit_discussion:
            if draft_pid:
                scoped_explicit = _discussion_scope_key(draft_pid, explicit_discussion)
                projectless_explicit = ("", explicit_discussion)
                if scoped_explicit in discuss_entities:
                    converted_discuss.add(scoped_explicit)
                    matched = True
                elif (
                    projectless_explicit in discuss_entities
                    and len(discuss_by_bare.get(explicit_discussion, ())) == 1
                ):
                    converted_discuss.add(projectless_explicit)
                    matched = True
            elif len(discuss_by_bare.get(explicit_discussion, ())) == 1:
                converted_discuss.add(next(iter(discuss_by_bare[explicit_discussion])))
                matched = True
        if matched:
            continue
        if draft_pid:
            scoped_draft = _discussion_scope_key(draft_pid, draft_key)
            projectless_draft = ("", draft_key)
            if scoped_draft in discuss_entities:
                converted_discuss.add(scoped_draft)
                continue
            if projectless_draft in discuss_entities and len(discuss_by_bare.get(draft_key, ())) == 1:
                converted_discuss.add(projectless_draft)
                continue
        elif len(discuss_by_bare.get(draft_key, ())) == 1:
            converted_discuss.add(next(iter(discuss_by_bare[draft_key])))
            continue
        if task_id:
            if draft_pid:
                scoped_task_set = discuss_by_task.get((draft_pid, task_id), set())
                if len(scoped_task_set) == 1:
                    converted_discuss.add(next(iter(scoped_task_set)))
                    continue
                projectless_task_set = discuss_by_task.get(("", task_id), set())
                if len(projectless_task_set) == 1 and len(discuss_by_task_bare.get(task_id, ())) == 1:
                    converted_discuss.add(next(iter(projectless_task_set)))
            elif len(discuss_by_task_bare.get(task_id, ())) == 1:
                converted_discuss.add(next(iter(discuss_by_task_bare[task_id])))

    accepted_keys = {str(row["run_id"]) for row in accepted_runs}
    accepted_refs = {str(row["task_ref"]) for row in accepted_runs}
    known_run_keys: set[str] = set(accepted_keys) | set(accepted_refs)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'").fetchone():
        for run_key_row in conn.execute("SELECT run_id, task_ref FROM runs").fetchall():
            if run_key_row["run_id"]:
                known_run_keys.add(str(run_key_row["run_id"]))
            if run_key_row["task_ref"]:
                known_run_keys.add(str(run_key_row["task_ref"]))
    # Event-only fallback applies ONLY when no authoritative `runs` record exists for the task,
    # preventing dual-source clock skew (e.g. final_accept.decided_at < baseline < approval_decided.ts)
    # from re-adding an already excluded run.
    completed_count = len(accepted_runs) + sum(
        1 for item in completed_event_ids if item not in known_run_keys
    )
    handback_count = len(passed_tasks) + sum(
        1 for key in handback_event_keys if key not in passed_tasks
    )
    # Event task_refs and relational run_ids differ; avoid obvious handback duplicates by card/task_ref.
    if handback_event_keys:
        passed_ref_keys = {
            (run_refs.get(run_id, run_id), card_id) for run_id, card_id in passed_tasks
        }
        handback_count = len(passed_tasks) + sum(
            1 for key in handback_event_keys
            if key not in passed_tasks and key not in passed_ref_keys
        )

    early_crash_count = len(early_crash_ids)
    for row in active_dispatches:
        reason = str(row["reason_code"] or "")
        if reason in _INFRA_OR_MANUAL_REASONS:
            continue
        exit_code = row["exit_code"]
        stats = _json_obj(row["stats_json"])
        elapsed = stats.get("elapsedSec")
        fast = isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and elapsed <= 30
        nonzero_exit = isinstance(exit_code, int) and exit_code != 0
        explicit_crash = reason.startswith("headless_cli_exit_")
        early_reason = reason in _EARLY_CRASH_REASONS
        cli_crash = reason == "headless_cli_failed" and fast
        is_timeout = reason in _TIMEOUT_REASONS or "timed_out" in reason or "stalled" in reason
        if row["status"] == "failed" and reason not in _VERIFY_REASONS and not is_timeout and (
            nonzero_exit or explicit_crash or early_reason or cli_crash
        ):
            early_crash_count += 1

    discuss_count = len(discuss_entities)
    converted_count = len(converted_discuss)
    verify_total = verify_passed + verify_failed
    dispatch_conversion = round(converted_count / discuss_count, 4) if discuss_count else None
    verify_pass_rate = round(verify_passed / verify_total, 4) if verify_total else None
    prefix_stability = round(prefix_matches / prefix_checks, 4) if prefix_checks else None
    session_reuse_rate = round(session_reuse_hits / session_reuse_checks, 4) if session_reuse_checks else None

    kpis = {
        "dispatchConversionRate": dispatch_conversion,
        "convertedDiscussCount": converted_count,
        "draftProposeCount": len(draft_entities),
        "discussCount": discuss_count,
        "verifyPassRate": verify_pass_rate,
        "verifyTotalCount": verify_total,
        "verifyFailedCount": verify_failed,
        "prefixStabilityRate": prefix_stability,
        "sessionReuseRate": session_reuse_rate,
        "completedTaskCount": completed_count,
        "handbackBranchCount": handback_count,
        "leadLatencyP50Ms": _percentile(lead_latencies, 50),
        "leadLatencyP95Ms": _percentile(lead_latencies, 95),
        "leadTimeoutCount": lead_timeouts,
    }

    created_run_ids = {str(row["run_id"]) for row in created_runs}
    created_count = len(created_runs)
    dispatched_runs = {str(row["run_id"]) for row in started_dispatches if str(row["run_id"]) in created_run_ids}
    passed_runs = {
        run_id for (run_id, _card_id) in passed_tasks if run_id in created_run_ids
    } | {str(row["run_id"]) for row in accepted_runs if str(row["run_id"]) in created_run_ids}
    accepted_in_created = {str(row["run_id"]) for row in accepted_runs if str(row["run_id"]) in created_run_ids}
    # Keep funnel strictly monotonic on created runs while reporting raw card/dispatch counts alongside
    step2_runs = min(created_count, len(dispatched_runs | passed_runs | accepted_in_created))
    step3_runs = min(step2_runs, len(passed_runs | accepted_in_created))
    step4_runs = min(step3_runs, len(accepted_in_created))

    def funnel_pct(count: int) -> int:
        return round(min(100, count / created_count * 100)) if created_count else 0

    funnel = [
        {
            "key": "task_created",
            "label": "创建任务",
            "count": created_count,
            "pct": 100 if created_count else 0,
            "rawCount": created_count,
            "rawUnit": "单",
        },
        {
            "key": "cards_dispatched",
            "label": "派发卡片",
            "count": step2_runs,
            "pct": funnel_pct(step2_runs),
            "rawCount": len(started_dispatches),
            "rawUnit": "次派发",
        },
        {
            "key": "verify_passed",
            "label": "验证通过",
            "count": step3_runs,
            "pct": funnel_pct(step3_runs),
            "rawCount": handback_count,
            "rawUnit": "张绿卡",
        },
        {
            "key": "run_accepted",
            "label": "验收合入",
            "count": step4_runs,
            "pct": funnel_pct(step4_runs),
            "rawCount": completed_count,
            "rawUnit": "单",
        },
    ]

    actionable_discuss: set[tuple[str, str]] = set()
    for entity, (not_sup, _has_seq, _seq, _ev_ts, _ev_id, latest_outcome, latest_meta) in discuss_latest.items():
        if entity in converted_discuss:
            actionable_discuss.add(entity)
            continue
        if not not_sup:
            continue
        if _meta_bool(latest_meta, "dispatchLocked") is True:
            continue
        if _meta_bool(latest_meta, "readyToDispatch") is False:
            continue
        if latest_outcome in _FAILURE_OUTCOMES or latest_outcome == "timeout":
            continue
        actionable_discuss.add(entity)
    actionable_discuss_count = len(actionable_discuss)
    converted_actionable_count = len(converted_discuss & actionable_discuss)
    actionable_conversion = (
        round(converted_actionable_count / actionable_discuss_count, 4)
        if actionable_discuss_count
        else None
    )

    worker_timeouts = sum(int(host["timeoutCount"]) for host in hosts.values())
    salvaged_count = sum(int(host["salvagedCount"]) for host in hosts.values())
    failed_only_run_count = sum(
        1 for row in runs
        if row["status"] == "failed" and _in_window(_run_terminal_ts(row, "failed"), cutoff, end)
    )
    cancelled_run_count = sum(
        1 for row in runs
        if row["status"] == "cancelled" and _in_window(_run_terminal_ts(row, "cancelled"), cutoff, end)
    )
    breakpoints: list[dict[str, str]] = []
    if verify_failed:
        severity = "high" if (verify_pass_rate is not None and verify_pass_rate < 0.7) or verify_failed >= 3 else "medium"
        breakpoints.append(_breakpoint(
            "verify_hook_rework",
            "验证门禁拦截交回",
            severity,
            f"拦截 {verify_failed} / {verify_total} 次（通过率 {round((verify_pass_rate or 0) * 100)}%）",
            "把失败检查项写入返工上下文，并要求执行端交回前运行同一组验证命令。",
        ))
    total_timeouts = worker_timeouts + lead_timeouts
    if total_timeouts:
        breakpoints.append(_breakpoint(
            "timeout_or_stall",
            "主控或执行端超时/静默",
            "high" if total_timeouts >= 2 else "medium",
            f"超时/静默 {total_timeouts} 次（主控 {lead_timeouts} · 执行 {worker_timeouts}）",
            "检查宿主负载与配额，保留静态提示前缀，并对长时间零进展任务缩短看门狗间隔。",
        ))
    if infra_interrupted_count:
        breakpoints.append(_breakpoint(
            "infra_runner_interrupted",
            "守护进程重启中断执行（非宿主故障）",
            "low",
            f"重启中断 {infra_interrupted_count} 次（已从各端故障率中剔除）",
            "确认通过桌面图标或 teamup.cmd 按需拉起独立常驻的 teamupd，避免任务执行中手动重启后台服务。",
        ))
    if early_crash_count:
        breakpoints.append(_breakpoint(
            "early_crash_or_nonzero_exit",
            "执行端早崩或退出码非零",
            "high" if early_crash_count >= 2 else "medium",
            f"异常退出 {early_crash_count} 次",
            "优先检查 CLI 启动、沙箱和会话恢复链路；按退出码与 reasonCode 分流，避免盲目重试。",
        ))
    if salvaged_count:
        breakpoints.append(_breakpoint(
            "salvage_verify_fallback",
            "超时/静默兜底验收被触发",
            "medium",
            f"兜底验收通过 {salvaged_count} 次",
            "保留兜底验证，同时排查正常完成信号缺失原因，避免把兜底通过当作宿主稳定。",
        ))
    cancelled_cards = sum(1 for row in failed_tasks.values() if row["status"] == "cancelled")
    failed_cards = len(failed_tasks) - cancelled_cards
    if failed_cards or failed_only_run_count:
        metric = f"失败卡 {failed_cards} · 失败整单 {failed_only_run_count}"
        if cancelled_cards or cancelled_run_count:
            metric += f"（另取消卡 {cancelled_cards} · 取消整单 {cancelled_run_count}）"
        breakpoints.append(_breakpoint(
            "task_failed_or_cancelled",
            "失败单阻断协作流转",
            "high" if failed_only_run_count or failed_cards >= 2 else "medium",
            metric,
            "先处理不可重试原因与上游依赖失败，再决定是否单卡重试。",
        ))
    elif cancelled_cards or cancelled_run_count:
        breakpoints.append(_breakpoint(
            "task_cancelled_only",
            "存在主动取消任务（无失败终态）",
            "low",
            f"取消卡 {cancelled_cards} · 取消整单 {cancelled_run_count}",
            "仅包含主动中止记录，未发现失败终态任务；确认是否需重新派发即可。",
        ))
    if actionable_discuss_count >= 3 and actionable_conversion is not None and actionable_conversion < 0.45:
        breakpoints.append(_breakpoint(
            "discuss_abandon_high",
            "讨论后未转化为正式派工",
            "high",
            f"可派发会话 {converted_actionable_count}/{actionable_discuss_count}（{round(actionable_conversion * 100)}%）",
            "减少重复澄清，让主控更早给出可直接派发的结构化草案。",
        ))
    if prefix_checks >= 3 and prefix_stability is not None and prefix_stability < 0.60:
        breakpoints.append(_breakpoint(
            "prefix_cache_thrash",
            "提示词前缀抖动影响缓存命中",
            "medium",
            f"前缀稳定率 {round(prefix_stability * 100)}%（{prefix_checks} 次检查）",
            "固定静态指令与任务约束前部，只把新轮次和动态摘要追加到尾部。",
        ))
    for role, host in hosts.items():
        bad = int(host["blockedCount"]) + int(host["timeoutCount"])
        if bad >= 2 and host["total"] and bad / host["total"] >= 0.25:
            top_reason = host["_reasons"].most_common(1)[0][0] if host["_reasons"] else "unknown"
            breakpoints.append(_breakpoint(
                f"host_unstable_{role}",
                f"{role} 端失败/阻断率偏高",
                "medium",
                f"{bad}/{host['total']}（主因：{top_reason}）",
                f"检查 {role} 宿主登录、配额与写域授权，恢复前将新卡片分流到健康端。",
            ))
    severity_rank = {"high": 0, "medium": 1, "low": 2}
    breakpoints.sort(key=lambda item: (severity_rank[item["severity"]], item["code"]))

    core_order = {role: index for index, role in enumerate(reg_roles)}
    host_reliability = []
    for role in sorted(hosts, key=lambda item: (core_order.get(item, len(core_order)), item)):
        host = hosts[role]
        host_reliability.append({
            "role": role,
            "total": int(host["total"]),
            "passedCount": int(host["passedCount"]),
            "blockedCount": int(host["blockedCount"]),
            "timeoutCount": int(host["timeoutCount"]),
            "reusedCount": int(host["reusedCount"]),
            "salvagedCount": int(host["salvagedCount"]),
            "topReason": host["_reasons"].most_common(1)[0][0] if host["_reasons"] else "",
        })

    recent_by_card: dict[tuple[str, str], dict[str, Any]] = {}
    for row in active_dispatches:
        if row["status"] != "failed":
            continue
        reason = str(row["reason_code"] or "")
        if reason == "headless_runner_interrupted":
            continue
        run_id, card_id = str(row["run_id"]), str(row["card_id"])
        if (run_id, card_id) in passed_tasks:
            continue
        recent_by_card[(run_id, card_id)] = {
            "taskRef": run_refs.get(run_id, run_id),
            "cardId": card_id,
            "role": str(row["role"] or ""),
            "reasonCode": str(row["reason_code"] or row["status"]),
            "exitCode": row["exit_code"],
            "status": str(row["status"]),
            "at": str(row["ended_at"] or row["started_at"] or ""),
        }
    for (run_id, card_id), row in failed_tasks.items():
        if row["status"] == "cancelled":
            continue
        key = (run_id, card_id)
        previous = recent_by_card.get(key, {})
        recent_by_card[key] = {
            "taskRef": run_refs.get(run_id, run_id),
            "cardId": card_id,
            "role": previous.get("role") or str(row["assigned_role"] or ""),
            "reasonCode": str(row["reason_code"] or previous.get("reasonCode") or row["status"]),
            "exitCode": previous.get("exitCode"),
            "status": str(row["status"]),
            "at": str(row["ended_at"] or row["updated_at"] or previous.get("at") or ""),
        }
    recent_failures = sorted(
        recent_by_card.values(),
        key=lambda item: _parse_ts(item["at"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )[:8]

    summary = {
        "windowHours": hours,
        "generatedAt": end.isoformat(),
        "baselineAt": effective_baseline_iso,
        "baselineApplied": baseline_applied,
        "kpis": kpis,
        "funnel": funnel,
        "breakpoints": breakpoints,
        "hostReliability": host_reliability,
    }
    return summary, recent_failures


def build_telemetry_summary(
    db_path: Path | str,
    *,
    window_hours: int = 168,
    since_ts: str | None = None,
) -> dict[str, Any]:
    """Build the exact analytics structure consumed by workbench.js."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path), timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        summary, _ = _build_from_conn(conn, window_hours, since_ts=since_ts)
        return summary


def _fmt_pct(value: object) -> str:
    if value is None:
        return "暂无样本"
    try:
        return f"{round(float(value) * 100)}%"
    except (TypeError, ValueError):
        return "暂无样本"


def _md(value: object, max_len: int = 240) -> str:
    raw = str(value if value is not None else "-")
    text = redact_secrets_only(raw).replace("\r", " ").replace("\n", " ").replace("`", "'")
    return text.replace("|", "\\|")[:max_len]


def render_telemetry_report(
    db_path: Path | str,
    *,
    window_hours: int = 168,
    since_ts: str | None = None,
) -> str:
    """Render a Chinese Markdown report without titles, prompt text, or log tails."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path), timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        summary, recent_failures = _build_from_conn(conn, window_hours, since_ts=since_ts)

    k = summary["kpis"]
    lines = [
        f"# Team Up 数据洞察与断点分析报告（近 {summary['windowHours']} 小时）",
        "",
        f"- 生成时间：`{_md(summary['generatedAt'])}`",
    ]
    if summary.get("baselineApplied") and summary.get("baselineAt"):
        lines.append(f"- 统计基线：`{_md(summary['baselineAt'])}`")
    lines.extend([
        "- 数据范围：本地 SQLite 真实任务、派发、事件与脱敏行为记录。",
        "",
        "## 核心 KPI",
        "",
        "| 指标 | 数值 | 样本说明 |",
        "| --- | ---: | --- |",
        f"| 讨论 → 派工转化率 | {_fmt_pct(k['dispatchConversionRate'])} | {k['convertedDiscussCount']} / {k['discussCount']} 会话；草案 {k['draftProposeCount']} 个 |",
        f"| 验证门禁通过率 | {_fmt_pct(k['verifyPassRate'])} | 共 {k['verifyTotalCount']} 次；拦截 {k['verifyFailedCount']} 次 |",
        f"| 前缀稳定率 | {_fmt_pct(k['prefixStabilityRate'])} | 仅统计可比较的前后缀或显式稳定检查 |",
        f"| 会话复用率 | {_fmt_pct(k['sessionReuseRate'])} | 仅统计有复用证据的会话检查 |",
        f"| 验收合入 / 分支交回 | {k['completedTaskCount']} 单 / {k['handbackBranchCount']} 分支 | 以 runs / tasks 真实状态为准 |",
        f"| 主控耗时 P50 / P95 | {k['leadLatencyP50Ms']}ms / {k['leadLatencyP95Ms']}ms | 超时 {k['leadTimeoutCount']} 次 |",
        "",
        "## 协作漏斗",
        "",
        "| 阶段 | 数量 | 占比 | 原始执行记录 |",
        "| --- | ---: | ---: | ---: |",
    ])
    for stage in summary["funnel"]:
        raw = f"{stage.get('rawCount', stage['count'])} {stage.get('rawUnit', '')}".strip()
        lines.append(f"| {_md(stage['label'])} | {stage['count']} | {stage['pct']}% | {_md(raw)} |")

    lines.extend(["", "## 自动断点与修复建议", ""])
    if not summary["breakpoints"]:
        lines.append("当前时间窗内暂未检测到异常断点。")
    else:
        lines.extend(["| 严重度 | 断点 | 指标 | 修复建议 |", "| --- | --- | --- | --- |"])
        for item in summary["breakpoints"]:
            lines.append(
                f"| {item['severity'].upper()} | {_md(item['title'])} (`{_md(item['code'])}`) "
                f"| {_md(item['metric'])} | {_md(item['recommendation'])} |"
            )

    lines.extend([
        "",
        "## 各端稳定性",
        "",
        "| 角色 | 总数 | 通过 | 阻断 | 超时 | 复用 | 兜底验收 | 首要原因 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ])
    for host in summary["hostReliability"]:
        lines.append(
            f"| {_md(host['role'])} | {host['total']} | {host['passedCount']} | {host['blockedCount']} "
            f"| {host['timeoutCount']} | {host['reusedCount']} | {host['salvagedCount']} "
            f"| `{_md(host['topReason'] or '-')}` |"
        )

    lines.extend([
        "",
        "## 最近失败卡片（脱敏摘要）",
        "",
        "仅展示标识符、角色、结构化原因和退出码；不包含需求原文、卡片标题、执行摘要或日志。",
        "",
    ])
    if not recent_failures:
        lines.append("当前时间窗内没有失败或取消卡片。")
    else:
        lines.extend(["| 时间 | 任务 / 卡片 | 角色 | 状态 | 原因 | 退出码 |", "| --- | --- | --- | --- | --- | ---: |"])
        for item in recent_failures:
            identity = f"{item['taskRef']} / {item['cardId']}"
            exit_code = item["exitCode"] if item["exitCode"] is not None else "-"
            lines.append(
                f"| `{_md(item['at'])}` | `{_md(identity)}` | {_md(item['role'] or '-')} "
                f"| {_md(item['status'])} | `{_md(item['reasonCode'])}` | {exit_code} |"
            )
    lines.append("")
    return "\n".join(lines)
