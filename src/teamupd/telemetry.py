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
from .workers import is_quota_signal_in_tails
from trisession.readable_diff import redact_secrets_only


_SUCCESS_OUTCOMES = frozenset({"ok", "pass", "passed", "success", "reused"})
_FAILURE_OUTCOMES = frozenset({"blocked", "error", "fail", "failed", "failure", "cancelled", "canceled"})
_VERIFY_REASONS = frozenset({"verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid"})
_QUOTA_REASONS = frozenset({"headless_quota_exceeded"})
_AUTH_REASONS = frozenset({"headless_auth_failed"})
_GUARD_OR_BUDGET_REASONS = frozenset({
    "prompt_budget_exceeded",
    "readback_required_before_retry",
    "orphan_process_drain_unverified",
})
_EXEC_TIMEOUT_REASONS = frozenset({"headless_timed_out", "verify_hook_timeout"})
_STALL_REASONS = frozenset({"headless_stalled", "headless_zero_progress_stalled"})
_REASON_ZH = {
    "headless_quota_exceeded": "额度/限流受限",
    "headless_auth_failed": "认证或凭据失效",
    "prompt_budget_exceeded": "提示预算超限",
    "readback_required_before_retry": "重试前需回读确认",
    "orphan_process_drain_unverified": "旧进程排空未核实",
    "headless_timed_out": "执行超时",
    "verify_hook_timeout": "验证超时",
    "lead_timeout": "主控超时",
    "timeout": "执行超时",
    "headless_stalled": "静默假死",
    "headless_zero_progress_stalled": "零进展静默假死",
    "verify_hook_failed": "验证门禁失败",
    "verify_hook_config_invalid": "验证配置无效",
    "headless_launch_failed": "宿主启动失败",
    "headless_sandbox_failed": "沙箱启动失败",
    "headless_output_parse": "输出解析失败",
    "headless_output_limit": "输出超过上限",
    "headless_write_scope_mismatch": "改动超出批准写域",
    "headless_no_project_changes": "未产生有效代码改动",
    "headless_bad_model_override": "模型或推理档位无效",
    "headless_tool_permission_denied": "宿主拒绝执行工具命令",
    "headless_result_overdue": "执行租约已过期",
    "readonly_mount_tampered": "只读依赖挂载目录异常",
    "worktree_prepare_failed": "工作树创建失败",
    "merge_conflict": "合入主仓冲突",
    "upstream_dependency_failed": "上游依赖卡未通过",
}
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


def _is_quota_dispatch(reason: str, stats: dict[str, Any]) -> bool:
    if reason in _QUOTA_REASONS:
        return True
    if (
        reason != "headless_stalled"
        and reason != "headless_cli_failed"
        and not reason.startswith("headless_cli_exit_")
    ):
        return False
    stats_obj = _json_obj(stats)
    return is_quota_signal_in_tails(
        str(stats_obj.get("stdoutTail") or ""),
        str(stats_obj.get("stderrTail") or ""),
    )


def _reason_zh(reason: str) -> str:
    if reason in _REASON_ZH:
        return _REASON_ZH[reason]
    if reason == "headless_cli_failed" or reason.startswith("headless_cli_exit_"):
        return "CLI 异常退出"
    return reason


def _new_host(role: str) -> dict[str, Any]:
    return {
        "role": role,
        "total": 0,
        "passedCount": 0,
        "blockedCount": 0,
        "timeoutCount": 0,
        "quotaCount": 0,
        "execTimeoutCount": 0,
        "stallCount": 0,
        "reusedCount": 0,
        "salvagedCount": 0,
        "_authCount": 0,
        "_guardReasons": Counter(),
        "_reasons": Counter(),
        "_reasonLabels": {},
        "_stabilityReasons": Counter(),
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
            "SELECT task_ref, kind, ts, meta_json FROM events WHERE kind IN ('approval_decided', 'workbench_sync', 'artifact_accepted')"
        ).fetchall():
            meta = _json_obj(ev_row["meta_json"])
            ev_status = str(meta.get("status") or "")
            ts_dt = _parse_ts(ev_row["ts"])
            t_ref = str(ev_row["task_ref"] or "")
            if ts_dt is None or not t_ref:
                continue
            if (ev_row["kind"] == "approval_decided" and ev_status == "accepted") or ev_row["kind"] == "artifact_accepted":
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
        stats = _json_obj(row["stats_json"])
        is_quota = _is_quota_dispatch(reason, stats)
        is_guard = reason in _GUARD_OR_BUDGET_REASONS
        is_timeout = reason in _TIMEOUT_REASONS or "timed_out" in reason or "stalled" in reason
        host["total"] += 1
        if row["status"] == "passed":
            host["passedCount"] += 1
        elif is_quota:
            host["quotaCount"] += 1
        elif is_guard:
            host["_guardReasons"][reason] += 1
        elif is_timeout:
            host["timeoutCount"] += 1
            if reason in _STALL_REASONS or "stalled" in reason:
                host["stallCount"] += 1
            else:
                host["execTimeoutCount"] += 1
            host["_stabilityReasons"][reason or "timeout"] += 1
        elif row["status"] == "failed":
            host["blockedCount"] += 1
            host["_stabilityReasons"][reason or str(row["status"])] += 1
        if reason in _AUTH_REASONS and row["status"] == "failed":
            host["_authCount"] += 1
        if row["status"] == "failed":
            failed_reason = "headless_quota_exceeded" if is_quota else (reason or str(row["status"]))
            host["_reasons"][failed_reason] += 1
            host["_reasonLabels"][failed_reason] = _reason_zh(failed_reason)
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
                is_quota_ev = reason in _QUOTA_REASONS
                is_guard_ev = reason in _GUARD_OR_BUDGET_REASONS
                is_timeout_ev = outcome == "timeout" or reason in _TIMEOUT_REASONS or "timed_out" in reason or "stalled" in reason
                if outcome in _SUCCESS_OUTCOMES:
                    host["passedCount"] += 1
                elif is_quota_ev:
                    host["quotaCount"] += 1
                elif is_guard_ev:
                    host["_guardReasons"][reason] += 1
                elif is_timeout_ev:
                    host["timeoutCount"] += 1
                    if reason in _STALL_REASONS or "stalled" in reason:
                        host["stallCount"] += 1
                    else:
                        host["execTimeoutCount"] += 1
                    host["_stabilityReasons"][reason or outcome] += 1
                elif outcome in _FAILURE_OUTCOMES:
                    host["blockedCount"] += 1
                    host["_stabilityReasons"][reason or outcome] += 1
                if reason in _AUTH_REASONS and outcome in _FAILURE_OUTCOMES:
                    host["_authCount"] += 1
                if outcome in _FAILURE_OUTCOMES or outcome == "timeout":
                    failed_reason = reason or outcome
                    host["_reasons"][failed_reason] += 1
                    host["_reasonLabels"][failed_reason] = _reason_zh(failed_reason)
                if meta.get("salvaged") is True:
                    host["salvagedCount"] += 1
                exit_code = meta.get("exitCode")
                if (
                    outcome in _FAILURE_OUTCOMES
                    and isinstance(exit_code, int)
                    and not isinstance(exit_code, bool)
                    and exit_code != 0
                    and not is_timeout_ev
                    and not is_quota_ev
                    and reason not in _AUTH_REASONS
                    and not is_guard_ev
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
        if (
            row["status"] == "failed"
            and reason not in _VERIFY_REASONS
            and reason not in _AUTH_REASONS
            and reason not in _GUARD_OR_BUDGET_REASONS
            and not _is_quota_dispatch(reason, stats)
            and not is_timeout
            and (nonzero_exit or explicit_crash or early_reason or cli_crash)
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
    exec_timeouts = sum(int(host["execTimeoutCount"]) for host in hosts.values())
    stall_count = sum(int(host["stallCount"]) for host in hosts.values())
    quota_count = sum(int(host["quotaCount"]) for host in hosts.values())
    auth_count = sum(int(host["_authCount"]) for host in hosts.values())
    guard_reasons = Counter()
    for host in hosts.values():
        guard_reasons.update(host["_guardReasons"])
    guard_count = sum(guard_reasons.values())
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
    if quota_count:
        quota_roles = " · ".join(
            f"{role} {host['quotaCount']}" for role, host in hosts.items() if host["quotaCount"]
        )
        breakpoints.append(_breakpoint(
            "quota_rate_limited",
            "订阅额度或速率受限（429）",
            "high" if quota_count >= 2 else "medium",
            f"额度/限流受限 {quota_count} 次（{quota_roles}）",
            "先运行 status 核对各订阅池余量，切池分流，并避免高倍率 -fast 模型。",
        ))
    if auth_count:
        auth_roles = " · ".join(
            f"{role} {host['_authCount']}" for role, host in hosts.items() if host["_authCount"]
        )
        breakpoints.append(_breakpoint(
            "auth_or_credential_failed",
            "宿主认证或凭据失效",
            "high",
            f"认证/凭据失效 {auth_count} 次（{auth_roles}）",
            "重新登录对应宿主或刷新 API Key，恢复认证后再派发任务。",
        ))
    if guard_count:
        guard_metric = " · ".join(
            f"{reason} {count}" for reason, count in sorted(guard_reasons.items())
        )
        breakpoints.append(_breakpoint(
            "guard_or_budget_blocked",
            "安全门禁或预算上限拦截",
            "medium",
            f"安全门禁/预算拦截 {guard_count} 次（{guard_metric}）",
            "prompt_budget_exceeded：精简规格；readback_required_before_retry：先回读确认；orphan_process_drain_unverified：核实旧进程排空后再重试。",
        ))
    total_timeouts = worker_timeouts + lead_timeouts
    if total_timeouts:
        top_timeout = max(exec_timeouts, stall_count, lead_timeouts)
        leaders = [
            kind for kind, cnt in (
                ("exec", exec_timeouts),
                ("stall", stall_count),
                ("lead", lead_timeouts),
            )
            if cnt == top_timeout and cnt > 0
        ]
        if len(leaders) > 1:
            timeout_recommendation = "多种超时并存：优先拆分卡片或调大 timeoutSeconds，同时排查宿主静默与主控响应链路。"
        elif leaders == ["lead"]:
            timeout_recommendation = "主控超时为主：检查主控宿主负载与响应链路，必要时缩短单次讨论范围。"
        elif leaders == ["exec"]:
            timeout_recommendation = "执行超时为主：拆分卡片缩小执行范围，或调大 timeoutSeconds 后重试。"
        elif leaders == ["stall"]:
            timeout_recommendation = "静默假死为主：检查宿主进程与看门狗，排查长时间零进展原因。"
        else:
            timeout_recommendation = "检查宿主负载与执行链路，按具体 reasonCode 分流处理超时。"
        breakpoints.append(_breakpoint(
            "timeout_or_stall",
            "主控或执行端超时/静默",
            "high" if total_timeouts >= 2 else "medium",
            f"超时/静默 {total_timeouts} 次（执行超时 {exec_timeouts} · 静默假死 {stall_count} · 主控 {lead_timeouts}）",
            timeout_recommendation,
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
            top_reason = host["_stabilityReasons"].most_common(1)[0][0] if host["_stabilityReasons"] else "unknown"
            top_zh = _reason_zh(top_reason)
            reason_display = f"{top_zh} ({top_reason})" if top_zh and top_zh != top_reason else top_reason
            breakpoints.append(_breakpoint(
                f"host_unstable_{role}",
                f"{role} 端失败/阻断率偏高",
                "medium",
                f"{bad}/{host['total']}（主因：{reason_display}）",
                f"检查 {role} 宿主登录、配额与写域授权，恢复前将新卡片分流到健康端。",
            ))
    severity_rank = {"high": 0, "medium": 1, "low": 2}
    breakpoints.sort(key=lambda item: (severity_rank[item["severity"]], item["code"]))

    core_order = {role: index for index, role in enumerate(reg_roles)}
    host_reliability = []
    for role in sorted(hosts, key=lambda item: (core_order.get(item, len(core_order)), item)):
        host = hosts[role]
        top_reason = host["_reasons"].most_common(1)[0][0] if host["_reasons"] else ""
        host_reliability.append({
            "role": role,
            "total": int(host["total"]),
            "passedCount": int(host["passedCount"]),
            "blockedCount": int(host["blockedCount"]),
            "timeoutCount": int(host["timeoutCount"]),
            "quotaCount": int(host["quotaCount"]),
            "execTimeoutCount": int(host["execTimeoutCount"]),
            "stallCount": int(host["stallCount"]),
            "reusedCount": int(host["reusedCount"]),
            "salvagedCount": int(host["salvagedCount"]),
            "topReason": top_reason,
            "topReasonZh": host["_reasonLabels"].get(top_reason, _reason_zh(top_reason)) if top_reason else "",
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

    cache_ledger = _summarize_usage_ledger_conn(
        conn,
        since_dt=cutoff,
        end_dt=end,
        qualified_deliveries=completed_count,
        session_reuse_rate=session_reuse_rate,
        prefix_stability_rate=prefix_stability,
        session_reuse_checks=session_reuse_checks,
        session_reuse_hits=session_reuse_hits,
        prefix_checks=prefix_checks,
        prefix_matches=prefix_matches,
    )
    summary = {
        "windowHours": hours,
        "generatedAt": end.isoformat(),
        "baselineAt": effective_baseline_iso,
        "baselineApplied": baseline_applied,
        "kpis": kpis,
        "cacheLedger": cache_ledger,
        "funnel": funnel,
        "breakpoints": breakpoints,
        "hostReliability": host_reliability,
    }
    return summary, recent_failures


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone())


def _summarize_usage_ledger_conn(
    conn: sqlite3.Connection,
    *,
    since_dt: datetime | None,
    end_dt: datetime | None = None,
    task_ref: str = "",
    qualified_deliveries: int = 0,
    session_reuse_rate: float | None = None,
    prefix_stability_rate: float | None = None,
    session_reuse_checks: int = 0,
    session_reuse_hits: int = 0,
    prefix_checks: int = 0,
    prefix_matches: int = 0,
) -> dict[str, Any]:
    """Compute honest 3-layer usage & true cache ledger from `usage_records`."""
    from decimal import Decimal, InvalidOperation
    import math as _math

    def _to_dec(val: Any) -> Decimal | None:
        if val is None:
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if not _math.isfinite(f) or f < 0.0:
            return None
        try:
            return Decimal(str(val))
        except (InvalidOperation, ValueError):
            return Decimal(str(f))

    def _dec_to_float(d: Decimal) -> float:
        return round(float(d), 9)

    eff_end = end_dt or datetime.now(timezone.utc)
    rows: list[sqlite3.Row] = []
    if _table_exists(conn, "usage_records"):
        if task_ref:
            raw_rows = conn.execute(
                "SELECT * FROM usage_records WHERE task_ref = ? ORDER BY created_at DESC, id DESC",
                (task_ref,),
            ).fetchall()
        elif since_dt is not None:
            cutoff_str = since_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            raw_rows = conn.execute(
                "SELECT * FROM usage_records WHERE created_at >= ? ORDER BY created_at DESC, id DESC",
                (cutoff_str,),
            ).fetchall()
        else:
            raw_rows = conn.execute(
                "SELECT * FROM usage_records ORDER BY created_at DESC, id DESC",
            ).fetchall()
        for r in raw_rows:
            if since_dt is not None and not _in_window(r["created_at"], since_dt, eff_end):
                continue
            rows.append(r)

    known_input_sum = 0
    known_cache_read_sum = 0
    known_cache_write_sum = 0
    known_output_sum = 0
    covered_calls = 0
    unknown_calls = 0
    zero_input_calls = 0
    session_summary_calls = 0
    total_forward_bytes = 0

    cost_by_currency: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    cost_covered_calls = 0
    cost_missing_calls = 0

    def _new_bucket(key: str) -> dict[str, Any]:
        return {
            "key": key,
            "calls": 0,
            "coveredCalls": 0,
            "unknownCalls": 0,
            "sessionSummaryCalls": 0,
            "knownInputTokens": 0,
            "knownCacheReadTokens": 0,
            "forwardBytes": 0,
            "costByCurrency": defaultdict(lambda: Decimal("0")),
        }

    by_purpose: dict[str, dict[str, Any]] = {}
    by_role: dict[str, dict[str, Any]] = {}
    calls_out: list[dict[str, Any]] = []

    # Per-execution-round dedupe: scope by (dispatch_id, attempt, turn, purpose).
    # Track comparability PER FIELD (allInKnown, allCrKnown, callCostReportedCount, callCostMissingCount)
    # so a missing cache_read never masks an input_tokens contradiction, and summary-only cost is preserved cleanly!
    rounds_with_per_call: set[tuple[str, int, int, str]] = set()
    round_call_stats: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    for r in rows:
        disp_k = str(r["dispatch_id"] or "")
        if not disp_k or str(r["granularity"] or "call").strip().lower() == "session_summary":
            continue
        rk = (
            disp_k,
            int(r["attempt"] or 0),
            int(r["turn"] or 1),
            _clean_token(r["purpose"] or "implement", 32, lower=True) or "implement",
        )
        rounds_with_per_call.add(rk)
        st_r = round_call_stats.setdefault(rk, {
            "costByCurrency": defaultdict(lambda: Decimal("0")),
            "costReportedCount": 0,
            "costMissingCount": 0,
            "roles": set(),
            "inSum": 0,
            "allInKnown": True,
            "crSum": 0,
            "allCrKnown": True,
        })
        st_r["roles"].add(_clean_token(r["role"] or "unknown", 32, lower=True) or "unknown")
        c_dec = _to_dec(r["cost_amount"])
        c_cur = str(r["cost_currency"] or "").strip().upper()
        if c_dec is not None and c_cur:
            st_r["costByCurrency"][c_cur] += c_dec
            st_r["costReportedCount"] += 1
        else:
            st_r["costMissingCount"] += 1
        ri_tok = r["input_tokens"]
        rcr_tok = r["cache_read_tokens"]
        if isinstance(ri_tok, int) and ri_tok >= 0:
            st_r["inSum"] += ri_tok
        else:
            st_r["allInKnown"] = False
        if isinstance(rcr_tok, int) and rcr_tok >= 0 and str(r["precision"] or "").lower() != "unknown":
            st_r["crSum"] += rcr_tok
        else:
            st_r["allCrKnown"] = False

    standalone_session_summary_count = 0
    summary_conflict_count = 0
    round_summary_cost: dict[tuple[str, int, int, str], tuple[str, Decimal]] = {}
    pending_round_summary_topups: dict[tuple[str, int, int, str], tuple[str, Decimal, str, str]] = {}
    standalone_summary_meta: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    pending_standalone_summary_costs: dict[tuple[str, int, int, str], tuple[str, Decimal, str, str]] = {}
    standalone_summary_fwd: dict[tuple[str, int, int, str], tuple[int, str, str]] = {}
    conflicted_summary_rounds: set[tuple[str, int, int, str]] = set()

    # Detect whole executed dispatches that produced ZERO usage_records (e.g. interrupted/crashed mid-session)
    # so we never undercount unit cost or claim complete coverage when an entire dispatch went unreported!
    unreported_dispatch_ids: list[str] = []
    if _table_exists(conn, "dispatches"):
        reported_dispatch_ids: set[str] = {
            str(r["dispatch_id"] or "") for r in rows if str(r["dispatch_id"] or "")
        }
        if _table_exists(conn, "usage_records"):
            for ur in conn.execute("SELECT DISTINCT dispatch_id FROM usage_records WHERE dispatch_id != ''").fetchall():
                reported_dispatch_ids.add(str(ur[0] or ""))
        if task_ref and _table_exists(conn, "runs"):
            disp_rows = conn.execute(
                "SELECT d.dispatch_id, d.status, d.session_id, d.reason_code, d.started_at, d.ended_at "
                "FROM dispatches d JOIN runs r ON r.run_id = d.run_id WHERE r.task_ref = ? ORDER BY d.rowid ASC",
                (task_ref,),
            ).fetchall()
        elif _table_exists(conn, "runs"):
            disp_rows = conn.execute(
                "SELECT d.dispatch_id, d.status, d.session_id, d.reason_code, d.started_at, d.ended_at "
                "FROM dispatches d JOIN runs r ON r.run_id = d.run_id WHERE r.deleted = 0 ORDER BY d.rowid ASC"
            ).fetchall()
        else:
            disp_rows = conn.execute(
                "SELECT dispatch_id, status, session_id, reason_code, started_at, ended_at FROM dispatches ORDER BY rowid ASC"
            ).fetchall()
        for dr in disp_rows:
            d_id = str(dr["dispatch_id"] or "")
            if not d_id or d_id in reported_dispatch_ids:
                continue
            ts_check = dr["ended_at"] or dr["started_at"]
            if since_dt is not None and not _in_window(ts_check, since_dt, eff_end):
                continue
            has_session = bool(str(dr["session_id"] or "").strip())
            d_status = str(dr["status"] or "").strip().lower()
            d_reason = str(dr["reason_code"] or "").strip()
            prelaunch_reasons = ("headless_launch_failed", "prompt_budget_exceeded", "task_cancelled_before_start")
            executed_possible_usage = has_session or (
                d_status in ("passed", "failed", "cancelled") and d_reason not in prelaunch_reasons
            )
            if executed_possible_usage:
                unreported_dispatch_ids.append(d_id)
    unreported_dispatches = len(unreported_dispatch_ids)

    for r in rows:
        gran = str(r["granularity"] or "call").strip().lower()
        prec = str(r["precision"] or "unknown").strip().lower()
        role = _clean_token(r["role"] or "unknown", 32, lower=True) or "unknown"
        purpose = _clean_token(r["purpose"] or "implement", 32, lower=True) or "implement"
        disp_id_row = str(r["dispatch_id"] or "")
        in_tok = r["input_tokens"]
        cr_tok = r["cache_read_tokens"]
        cw_tok = r["cache_write_tokens"]
        out_tok = r["output_tokens"]
        fwd = r["forward_bytes"]
        cost_amt = r["cost_amount"]
        cost_cur = str(r["cost_currency"] or "").strip().upper()
        unk_reason = str(r["unknown_reason"] or "").strip()

        p_bucket = by_purpose.setdefault(purpose, _new_bucket(purpose))
        r_bucket = by_role.setdefault(role, _new_bucket(role))

        if gran == "session_summary":
            session_summary_calls += 1
            p_bucket["sessionSummaryCalls"] += 1
            r_bucket["sessionSummaryCalls"] += 1
            round_key = (disp_id_row, int(r["attempt"] or 0), int(r["turn"] or 1), purpose)
            same_round_has_calls = bool(disp_id_row and round_key in rounds_with_per_call)
            summary_row_conflict = False
            s_dec = _to_dec(cost_amt) if cost_cur else None
            if same_round_has_calls:
                r_stats = round_call_stats.get(round_key) or {}
                call_costs = r_stats.get("costByCurrency") or {}
                call_cost_rep = int(r_stats.get("costReportedCount") or 0)
                call_cost_miss = int(r_stats.get("costMissingCount") or 0)
                call_roles = r_stats.get("roles") or set()
                if call_roles and (len(call_roles) != 1 or role not in call_roles):
                    summary_row_conflict = True
                if s_dec is not None and cost_cur:
                    prev_sum_cost = round_summary_cost.get(round_key)
                    if prev_sum_cost is not None:
                        p_cur, p_dec = prev_sum_cost
                        tol_p = max(Decimal("1e-9"), max(abs(p_dec), abs(s_dec)) * Decimal("1e-6"))
                        if p_cur != cost_cur or abs(p_dec - s_dec) > tol_p:
                            summary_row_conflict = True
                    if call_cost_rep > 0:
                        if cost_cur not in call_costs or len(call_costs) != 1:
                            summary_row_conflict = True
                        else:
                            call_sum_dec = call_costs[cost_cur]
                            tol = max(Decimal("1e-9"), max(abs(call_sum_dec), abs(s_dec)) * Decimal("1e-6"))
                            if call_cost_miss == 0:
                                if abs(call_sum_dec - s_dec) > tol:
                                    summary_row_conflict = True
                            else:
                                # Partial per-call cost: summary total cannot be smaller than already-reported per-call sum!
                                if s_dec + tol < call_sum_dec:
                                    summary_row_conflict = True
                # Per-field token comparison (missing cache_read NEVER suppresses an input_tokens conflict!)
                if isinstance(in_tok, int) and in_tok >= 0:
                    if r_stats.get("allInKnown"):
                        if in_tok != int(r_stats.get("inSum") or 0):
                            summary_row_conflict = True
                    elif in_tok < int(r_stats.get("inSum") or 0):
                        summary_row_conflict = True
                if isinstance(cr_tok, int) and cr_tok >= 0:
                    if r_stats.get("allCrKnown"):
                        if cr_tok != int(r_stats.get("crSum") or 0):
                            summary_row_conflict = True
                    elif cr_tok < int(r_stats.get("crSum") or 0):
                        summary_row_conflict = True
                if summary_row_conflict:
                    summary_conflict_count += 1
                    conflicted_summary_rounds.add(round_key)
                elif s_dec is not None and cost_cur:
                    # Record non-conflicting same-round summary for post-loop top-up so any
                    # conflicting sibling summary in the same round vetoes top-up regardless of row order.
                    if round_key not in round_summary_cost:
                        round_summary_cost[round_key] = (cost_cur, s_dec)
                        pending_round_summary_topups[round_key] = (cost_cur, s_dec, role, purpose)
            elif disp_id_row:
                # Pure-summary round WITH explicit dispatch identity: cross-check & dedupe within
                # (dispatch_id, attempt, turn, purpose) so duplicate summaries (e.g. session.summary + result)
                # never double-count and conflicting sibling summaries exclude the untrusted round cost!
                standalone_session_summary_count += 1
                meta_s = standalone_summary_meta.get(round_key)
                if meta_s is None:
                    standalone_summary_meta[round_key] = {
                        "role": role,
                        "inTok": in_tok if (isinstance(in_tok, int) and in_tok >= 0) else None,
                        "crTok": cr_tok if (isinstance(cr_tok, int) and cr_tok >= 0) else None,
                    }
                else:
                    if meta_s["role"] != role:
                        summary_row_conflict = True
                    if isinstance(in_tok, int) and in_tok >= 0:
                        if meta_s["inTok"] is None:
                            meta_s["inTok"] = in_tok
                        elif meta_s["inTok"] != in_tok:
                            summary_row_conflict = True
                    if isinstance(cr_tok, int) and cr_tok >= 0:
                        if meta_s["crTok"] is None:
                            meta_s["crTok"] = cr_tok
                        elif meta_s["crTok"] != cr_tok:
                            summary_row_conflict = True
                if s_dec is not None and cost_cur:
                    prev_sum_cost = round_summary_cost.get(round_key)
                    if prev_sum_cost is not None:
                        p_cur, p_dec = prev_sum_cost
                        tol_p = max(Decimal("1e-9"), max(abs(p_dec), abs(s_dec)) * Decimal("1e-6"))
                        if p_cur != cost_cur or abs(p_dec - s_dec) > tol_p:
                            summary_row_conflict = True
                if isinstance(fwd, int) and fwd >= 0:
                    prev_fwd = standalone_summary_fwd.get(round_key)
                    if prev_fwd is None or fwd > prev_fwd[0]:
                        standalone_summary_fwd[round_key] = (fwd, role, purpose)
                if summary_row_conflict:
                    summary_conflict_count += 1
                    conflicted_summary_rounds.add(round_key)
                elif s_dec is not None and cost_cur:
                    if round_key not in round_summary_cost:
                        round_summary_cost[round_key] = (cost_cur, s_dec)
                        pending_standalone_summary_costs[round_key] = (cost_cur, s_dec, role, purpose)
            else:
                # Standalone summary without dispatch identity: keep independent, never merge across unrelated records.
                standalone_session_summary_count += 1
                if isinstance(fwd, int) and fwd >= 0:
                    total_forward_bytes += fwd
                    p_bucket["forwardBytes"] += fwd
                    r_bucket["forwardBytes"] += fwd
                if s_dec is not None and cost_cur:
                    cost_by_currency[cost_cur] += s_dec
                    p_bucket["costByCurrency"][cost_cur] += s_dec
                    r_bucket["costByCurrency"][cost_cur] += s_dec
            if len(calls_out) < 50:
                calls_out.append({
                    "taskRef": str(r["task_ref"] or ""),
                    "dispatchId": disp_id_row,
                    "attempt": int(r["attempt"] or 0),
                    "turn": int(r["turn"] or 1),
                    "callId": str(r["call_id"] or ""),
                    "role": role,
                    "model": str(r["model"] or ""),
                    "purpose": purpose,
                    "inputTokens": in_tok,
                    "cacheReadTokens": cr_tok,
                    "cacheWriteTokens": cw_tok,
                    "outputTokens": out_tok,
                    "granularity": gran,
                    "precision": prec,
                    "status": "session_summary",
                    "unknownReason": unk_reason or "session_summary_coverage_unknown",
                    "forwardBytes": fwd,
                    "costAmount": _dec_to_float(s_dec) if (s_dec is not None and cost_cur) else None,
                    "costCurrency": cost_cur,
                    "createdAt": str(r["created_at"] or ""),
                })
            continue

        if isinstance(fwd, int) and fwd >= 0:
            total_forward_bytes += fwd
            p_bucket["forwardBytes"] += fwd
            r_bucket["forwardBytes"] += fwd

        c_call_dec = _to_dec(cost_amt) if cost_cur else None
        if c_call_dec is not None and cost_cur:
            cost_by_currency[cost_cur] += c_call_dec
            p_bucket["costByCurrency"][cost_cur] += c_call_dec
            r_bucket["costByCurrency"][cost_cur] += c_call_dec
            cost_covered_calls += 1
        else:
            cost_missing_calls += 1

        if isinstance(out_tok, int) and out_tok >= 0:
            known_output_sum += out_tok
        if isinstance(cw_tok, int) and cw_tok >= 0:
            known_cache_write_sum += cw_tok

        valid_cache_call = (
            gran == "call"
            and prec != "unknown"
            and isinstance(in_tok, int)
            and isinstance(cr_tok, int)
            and in_tok > 0
            and 0 <= cr_tok <= in_tok
        )

        if valid_cache_call:
            covered_calls += 1
            known_input_sum += in_tok
            known_cache_read_sum += cr_tok
            p_bucket["calls"] += 1
            p_bucket["coveredCalls"] += 1
            p_bucket["knownInputTokens"] += in_tok
            p_bucket["knownCacheReadTokens"] += cr_tok
            r_bucket["calls"] += 1
            r_bucket["coveredCalls"] += 1
            r_bucket["knownInputTokens"] += in_tok
            r_bucket["knownCacheReadTokens"] += cr_tok
            status_label = "known"
        elif gran == "call" and isinstance(in_tok, int) and in_tok == 0 and (cr_tok is None or cr_tok == 0) and prec != "unknown":
            zero_input_calls += 1
            p_bucket["calls"] += 1
            r_bucket["calls"] += 1
            status_label = "zero_input"
        else:
            unknown_calls += 1
            p_bucket["calls"] += 1
            p_bucket["unknownCalls"] += 1
            r_bucket["calls"] += 1
            r_bucket["unknownCalls"] += 1
            status_label = "unknown"

        if len(calls_out) < 50:
            calls_out.append({
                "taskRef": str(r["task_ref"] or ""),
                "dispatchId": str(r["dispatch_id"] or ""),
                "attempt": int(r["attempt"] or 0),
                "turn": int(r["turn"] or 1),
                "callId": str(r["call_id"] or ""),
                "role": role,
                "model": str(r["model"] or ""),
                "purpose": purpose,
                "inputTokens": in_tok,
                "cacheReadTokens": cr_tok,
                "cacheWriteTokens": cw_tok,
                "outputTokens": out_tok,
                "granularity": gran,
                "precision": prec,
                "status": status_label,
                "unknownReason": unk_reason,
                "forwardBytes": fwd,
                "costAmount": _dec_to_float(c_call_dec) if (c_call_dec is not None and cost_cur) else None,
                "costCurrency": cost_cur,
                "createdAt": str(r["created_at"] or ""),
            })

    # Apply same-round summary top-ups ONCE per non-conflicting round (order-independent across DESC/ASC rows).
    for rk, (s_cur, s_dec, s_role, s_purpose) in pending_round_summary_topups.items():
        if rk in conflicted_summary_rounds:
            continue
        r_stats = round_call_stats.get(rk) or {}
        call_cost_rep = int(r_stats.get("costReportedCount") or 0)
        call_cost_miss = int(r_stats.get("costMissingCount") or 0)
        if call_cost_miss > 0:
            call_sum_dec = (r_stats.get("costByCurrency") or {}).get(s_cur, Decimal("0"))
            topup = s_dec - call_sum_dec
            if call_cost_rep == 0 or topup > Decimal("0"):
                cost_by_currency[s_cur] += topup
                by_purpose[s_purpose]["costByCurrency"][s_cur] += topup
                by_role[s_role]["costByCurrency"][s_cur] += topup

    # Apply pure-summary round costs & forward bytes ONCE per non-conflicting identified round (order-independent).
    for rk, (s_cur, s_dec, s_role, s_purpose) in pending_standalone_summary_costs.items():
        if rk in conflicted_summary_rounds:
            continue
        cost_by_currency[s_cur] += s_dec
        by_purpose[s_purpose]["costByCurrency"][s_cur] += s_dec
        by_role[s_role]["costByCurrency"][s_cur] += s_dec
    for rk, (fwd_val, f_role, f_purpose) in standalone_summary_fwd.items():
        if fwd_val > 0:
            total_forward_bytes += fwd_val
            by_purpose[f_purpose]["forwardBytes"] += fwd_val
            by_role[f_role]["forwardBytes"] += fwd_val

    total_calls = covered_calls + unknown_calls + zero_input_calls
    cache_hit_rate = round(known_cache_read_sum / known_input_sum, 4) if known_input_sum > 0 else None
    if known_input_sum > 0:
        display_text = f"可观测输入命中 {round(cache_hit_rate * 100)}% · 覆盖 {covered_calls}/{total_calls}"
    elif zero_input_calls > 0 and unknown_calls == 0:
        display_text = "无可计算输入"
    elif total_calls > 0:
        display_text = f"未知 · 覆盖 0/{total_calls}"
    elif session_summary_calls > 0:
        display_text = "会话汇总，调用覆盖未知"
    else:
        display_text = "暂无调用记录"
    if unreported_dispatches > 0:
        display_text = f"{display_text} · 漏报派发 {unreported_dispatches} 笔"
    if summary_conflict_count > 0:
        display_text = f"{display_text} · 汇总口径冲突 {summary_conflict_count} 处"

    rounded_costs = {cur: _dec_to_float(val) for cur, val in sorted(cost_by_currency.items())}
    cost_complete = (
        cost_missing_calls == 0
        and cost_covered_calls > 0
        and len(rounded_costs) == 1
        and standalone_session_summary_count == 0
        and unreported_dispatches == 0
        and summary_conflict_count == 0
    )
    cost_per_delivery: float | None = None
    cost_per_delivery_currency = ""
    cost_per_delivery_reason = ""
    if qualified_deliveries <= 0:
        cost_per_delivery_reason = "no_qualified_deliveries"
    elif len(rounded_costs) > 1:
        cost_per_delivery_reason = "mixed_currencies"
    elif summary_conflict_count > 0:
        cost_per_delivery_reason = "session_summary_mismatch"
    elif unreported_dispatches > 0:
        cost_per_delivery_reason = "unreported_dispatch_usage"
    elif standalone_session_summary_count > 0:
        cost_per_delivery_reason = "session_summary_coverage_unknown"
    elif not cost_complete:
        cost_per_delivery_reason = "incomplete_cost_coverage"
    else:
        cost_per_delivery_currency = next(iter(rounded_costs.keys()))
        cost_per_delivery = _dec_to_float(cost_by_currency[cost_per_delivery_currency] / Decimal(qualified_deliveries))

    def _finalize_buckets(src: dict[str, dict[str, Any]], key_name: str) -> list[dict[str, Any]]:
        out = []
        for k in sorted(src.keys()):
            b = src[k]
            rate = round(b["knownCacheReadTokens"] / b["knownInputTokens"], 4) if b["knownInputTokens"] > 0 else None
            out.append({
                key_name: k,
                "calls": b["calls"],
                "coveredCalls": b["coveredCalls"],
                "unknownCalls": b["unknownCalls"],
                "sessionSummaryCalls": b["sessionSummaryCalls"],
                "knownInputTokens": b["knownInputTokens"],
                "knownCacheReadTokens": b["knownCacheReadTokens"],
                "cacheHitRate": rate,
                "forwardBytes": b["forwardBytes"],
                "costByCurrency": {cur: _dec_to_float(v) for cur, v in sorted(b["costByCurrency"].items())},
            })
        return out

    return {
        "scopeNote": "统计范围：仅包含 Worker 执行派发（不含主控讨论、只读顾问与独立复核调用）",
        "modelCache": {
            "cacheHitRate": cache_hit_rate,
            "knownCacheReadTokens": known_cache_read_sum,
            "knownInputTokens": known_input_sum,
            "knownCacheWriteTokens": known_cache_write_sum,
            "knownOutputTokens": known_output_sum,
            "coveredCalls": covered_calls,
            "unknownCalls": unknown_calls,
            "zeroInputCalls": zero_input_calls,
            "totalCalls": total_calls,
            "sessionSummaryCalls": session_summary_calls,
            "sessionSummaryNote": "会话汇总，调用覆盖未知" if session_summary_calls > 0 else "",
            "unreportedDispatches": unreported_dispatches,
            "unreportedDispatchIds": unreported_dispatch_ids[:20],
            "summaryConflicts": summary_conflict_count,
            "displayText": display_text,
            "unknownExcludedFromDenominator": True,
        },
        "sessionContinuity": {
            "sessionReuseRate": session_reuse_rate,
            "prefixStabilityRate": prefix_stability_rate,
            "sessionReuseChecks": session_reuse_checks,
            "sessionReuseHits": session_reuse_hits,
            "prefixChecks": prefix_checks,
            "prefixMatches": prefix_matches,
        },
        "collaborationCost": {
            "totalForwardBytes": total_forward_bytes,
            "costByCurrency": rounded_costs,
            "costCoveredCalls": cost_covered_calls,
            "costMissingCalls": cost_missing_calls,
            "unreportedDispatches": unreported_dispatches,
            "summaryConflicts": summary_conflict_count,
            "costComplete": cost_complete,
            "qualifiedDeliveries": int(qualified_deliveries),
            "costPerQualifiedDelivery": cost_per_delivery,
            "costPerQualifiedDeliveryCurrency": cost_per_delivery_currency,
            "costPerQualifiedDeliveryReason": cost_per_delivery_reason,
            "byPurpose": _finalize_buckets(by_purpose, "purpose"),
            "byRole": _finalize_buckets(by_role, "role"),
        },
        "calls": calls_out,
    }


def build_usage_ledger(
    db_path: Path | str,
    *,
    window_hours: int = 168,
    task_ref: str = "",
    since_ts: str | None = None,
) -> dict[str, Any]:
    """Standalone per-call cache & collaboration cost ledger query."""
    hours = max(1, min(2160, int(window_hours or 168)))
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    since_dt = _parse_ts(since_ts) if since_ts else None
    effective_start = min(end, max(start, since_dt)) if since_dt is not None else start
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path), timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        accepted_at_by_ref: dict[str, datetime] = {}
        if _table_exists(conn, "events"):
            for ev_row in conn.execute(
                "SELECT task_ref, kind, ts, meta_json FROM events WHERE kind IN ('approval_decided', 'artifact_accepted')"
            ).fetchall():
                ts_dt = _parse_ts(ev_row["ts"])
                t_ref = str(ev_row["task_ref"] or "")
                if ts_dt is None or not t_ref:
                    continue
                if ev_row["kind"] == "artifact_accepted" or str(_json_obj(ev_row["meta_json"]).get("status") or "") == "accepted":
                    prev = accepted_at_by_ref.get(t_ref)
                    if prev is None or ts_dt < prev:
                        accepted_at_by_ref[t_ref] = ts_dt
        qualified = 0
        if _table_exists(conn, "runs"):
            for r in conn.execute("SELECT status, created_at, task_ref FROM runs WHERE deleted = 0").fetchall():
                t_ref = str(r["task_ref"] or "")
                if task_ref and t_ref != task_ref:
                    continue
                if r["status"] == "accepted":
                    if task_ref:
                        qualified += 1
                    else:
                        acc_ts = accepted_at_by_ref.get(t_ref) or _parse_ts(r["created_at"])
                        if acc_ts is not None and _in_window(acc_ts.isoformat(), effective_start, end):
                            qualified += 1
        ledger = _summarize_usage_ledger_conn(
            conn,
            since_dt=None if task_ref else effective_start,
            end_dt=end,
            task_ref=task_ref,
            qualified_deliveries=qualified,
        )
        return {
            "windowHours": hours,
            "taskRef": task_ref,
            "generatedAt": end.isoformat(),
            **ledger,
        }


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
        "| 角色 | 总数 | 通过 | 阻断 | 超时 | 额度/限流 | 执行超时 | 静默假死 | 复用 | 兜底验收 | 首要原因 | 中文主因 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for host in summary["hostReliability"]:
        lines.append(
            f"| {_md(host['role'])} | {host['total']} | {host['passedCount']} | {host['blockedCount']} "
            f"| {host['timeoutCount']} | {host['quotaCount']} | {host['execTimeoutCount']} | {host['stallCount']} "
            f"| {host['reusedCount']} | {host['salvagedCount']} | `{_md(host['topReason'] or '-')}` "
            f"| {_md(host['topReasonZh'] or '-')} |"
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
