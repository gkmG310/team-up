"""Local SQLite usage telemetry and breakpoint analytics for Team up workbench."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
import re
import sqlite3
import time
from typing import Any

CATEGORIES = frozenset({"ui", "lead", "draft", "bakeoff", "review", "ops", "verify", "session"})
OUTCOMES = frozenset({"ok", "blocked", "error", "timeout", "abandoned", "reused", "reset", "skipped"})
MONITORED_HOSTS: tuple[str, ...] = ("codex", "antigravity", "dsh", "kimicode", "opencode", "kimiwork", "zcode")
ROLES = frozenset((*MONITORED_HOSTS, "", "rules", "custom"))
SOURCES = frozenset({"protected_backend", "browser_ui", "legacy_unknown"})

# Finite allowlist for browser_ui telemetry: (category, action) -> allowed meta key -> allowed set or ("int", lo, hi)
UI_ALLOWED_EVENTS: dict[tuple[str, str], dict[str, Any]] = {
    ("ui", "view_switch"): {"view": frozenset({"task", "quota"})},
    ("ui", "drawer_open"): {"drawer": frozenset({"review", "sessions", "ops", "analytics"})},
    ("ui", "mode_switch"): {
        "fromMode": frozenset({"dispatch", "discuss", "bakeoff"}),
        "toMode": frozenset({"dispatch", "discuss", "bakeoff"}),
    },
    ("ui", "diff_open"): {},
    ("ui", "approval_focus"): {},
    ("draft", "launch"): {
        "taskKind": frozenset({"dispatch", "bakeoff"}),
        "roleCount": ("int", 1, 10),
    },
    ("bakeoff", "summary_click"): {},
}

META_ALLOWED_KEYS = frozenset({
    "turnCount",
    "roleCount",
    "prefixSha256",
    "contextRatio",
    "sessionReused",
    "checkCount",
    "passedCount",
    "view",
    "drawer",
    "fromMode",
    "toMode",
    "readyToDispatch",
    "taskKind",
    "source",
    "controllerUsed",
    "recommendedRole",
    "participantCount",
    "verdict",
    "position",
    "windowHours",
    "discussionId",
})

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ACTION_RE = re.compile(r"^[a-z0-9_.:-]{1,48}$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{0,64}$")

MAX_EVENTS = 20000
MAX_SNAPSHOTS = 5000
_PRUNE_BATCH = 2000


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create telemetry tables and indexes if absent."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telemetry_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            category TEXT NOT NULL,
            action TEXT NOT NULL,
            role TEXT NOT NULL,
            mode TEXT NOT NULL,
            outcome TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            duration_ms INTEGER NOT NULL,
            meta_json TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'protected_backend',
            entity_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(telemetry_events)").fetchall()}
    if "source" not in cols:
        conn.execute("ALTER TABLE telemetry_events ADD COLUMN source TEXT NOT NULL DEFAULT 'legacy_unknown'")
    if "entity_id" not in cols:
        conn.execute("ALTER TABLE telemetry_events ADD COLUMN entity_id TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_events_ts ON telemetry_events(ts_ms)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_events_cat_act ON telemetry_events(category, action)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_events_src ON telemetry_events(source, ts_ms)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telemetry_dedup (
            dedup_key TEXT PRIMARY KEY,
            ts_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telemetry_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms INTEGER NOT NULL,
            task_id TEXT NOT NULL,
            active_roles_json TEXT NOT NULL,
            pending_approvals INTEGER NOT NULL,
            blocked_roles_json TEXT NOT NULL,
            quota_pressure_json TEXT NOT NULL,
            verify_state TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_snapshots_ts ON telemetry_snapshots(ts_ms)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telemetry_draft_links (
            request_id TEXT PRIMARY KEY,
            discussion_id TEXT NOT NULL DEFAULT '',
            task_id TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending',
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_draft_links_state ON telemetry_draft_links(state, updated_at_ms)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_draft_links_task ON telemetry_draft_links(task_id)"
    )


def _clean_token(value: object, *, default: str = "", max_len: int = 64) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("invalid_telemetry_token")
    s = value.strip()
    if not s:
        return default
    if len(s) > max_len or "\n" in s or "\r" in s or "\x00" in s:
        raise ValueError("invalid_telemetry_token")
    if not _TOKEN_RE.fullmatch(s):
        raise ValueError("invalid_telemetry_token")
    return s


def sanitize_meta(raw_meta: object, *, strict: bool = True) -> dict[str, Any]:
    """Validate/filter telemetry metadata against strict allowlist to block PII/prompt storage."""
    if raw_meta is None:
        return {}
    if not isinstance(raw_meta, dict):
        if strict:
            raise ValueError("invalid_telemetry_meta")
        return {}
    out: dict[str, Any] = {}
    for raw_k, raw_v in raw_meta.items():
        if not isinstance(raw_k, str) or raw_k not in META_ALLOWED_KEYS:
            if strict:
                raise ValueError("disallowed_telemetry_meta_key")
            continue
        if isinstance(raw_v, bool):
            out[raw_k] = raw_v
        elif isinstance(raw_v, int):
            out[raw_k] = max(-1_000_000, min(1_000_000_000, raw_v))
        elif isinstance(raw_v, float):
            if math.isfinite(raw_v):
                out[raw_k] = round(raw_v, 4)
            elif strict:
                raise ValueError("invalid_telemetry_meta_value")
        elif isinstance(raw_v, str):
            val = raw_v.strip()
            if not val:
                out[raw_k] = ""
            elif len(val) <= 80 and _TOKEN_RE.fullmatch(val):
                out[raw_k] = val
            elif strict:
                raise ValueError("invalid_telemetry_meta_value")
        elif strict:
            raise ValueError("invalid_telemetry_meta_value")
    return out


def _prune_table(conn: sqlite3.Connection, table: str, max_rows: int) -> None:
    count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    if count > max_rows:
        overflow = (count - max_rows) + min(_PRUNE_BATCH, max_rows // 10)
        conn.execute(
            f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} ORDER BY id ASC LIMIT ?)",
            (overflow,),
        )


def _validate_browser_ui_event(
    category: str,
    action: str,
    outcome: str,
    reason_code: str,
    duration_ms: int,
    mode: str,
    meta: dict[str, Any] | None,
) -> dict[str, Any]:
    spec = UI_ALLOWED_EVENTS.get((category, action))
    if spec is None:
        raise ValueError("disallowed_ui_telemetry_event")
    if outcome != "ok" or reason_code != "" or duration_ms != 0:
        raise ValueError("disallowed_ui_telemetry_fields")
    if mode and mode not in ("dispatch", "discuss", "bakeoff", "strict", "high_il", "auto", "turbo"):
        raise ValueError("invalid_ui_telemetry_mode")
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ValueError("invalid_telemetry_meta")
    if not set(meta.keys()) <= set(spec.keys()):
        raise ValueError("disallowed_telemetry_meta_key")
    clean_meta: dict[str, Any] = {}
    for k, val in meta.items():
        rule = spec[k]
        if isinstance(rule, tuple) and rule[0] == "int":
            if type(val) is not int or not rule[1] <= val <= rule[2]:
                raise ValueError("invalid_telemetry_meta_value")
            clean_meta[k] = val
        else:
            if not isinstance(val, str) or val.strip() not in rule:
                raise ValueError("invalid_telemetry_meta_value")
            clean_meta[k] = val.strip()
    return clean_meta


def _prune_dedup(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT count(*) FROM telemetry_dedup").fetchone()[0]
    if count > MAX_EVENTS:
        overflow = (count - MAX_EVENTS) + min(_PRUNE_BATCH, MAX_EVENTS // 10)
        conn.execute(
            "DELETE FROM telemetry_dedup WHERE dedup_key IN "
            "(SELECT dedup_key FROM telemetry_dedup ORDER BY ts_ms ASC LIMIT ?)",
            (overflow,),
        )


def record_event(
    conn: sqlite3.Connection,
    *,
    category: str,
    action: str,
    session_id: str = "",
    project_id: str = "",
    task_id: str = "",
    role: str = "",
    mode: str = "",
    outcome: str = "ok",
    reason_code: str = "",
    duration_ms: int = 0,
    meta: dict[str, Any] | None = None,
    ts_ms: int | None = None,
    source: str = "protected_backend",
    entity_id: str = "",
    dedup_key: str = "",
    strict: bool = True,
) -> int:
    """Validate and insert a single PII-free usage telemetry event."""
    if source not in SOURCES:
        raise ValueError("invalid_telemetry_source")
    if category not in CATEGORIES:
        raise ValueError("invalid_telemetry_category")
    if not isinstance(action, str) or not _ACTION_RE.fullmatch(action.strip()):
        raise ValueError("invalid_telemetry_action")
    action_clean = action.strip()
    outcome_clean = str(outcome or "ok").strip().lower()
    if outcome_clean not in OUTCOMES:
        raise ValueError("invalid_telemetry_outcome")
    role_clean = str(role or "").strip().lower()
    if role_clean not in ROLES:
        if strict:
            raise ValueError("invalid_telemetry_role")
        role_clean = ""

    sess_clean = _clean_token(session_id, default="", max_len=64)
    if not _SESSION_RE.fullmatch(sess_clean):
        raise ValueError("invalid_telemetry_session")
    proj_clean = _clean_token(project_id, default="proj-default", max_len=64)
    task_clean = _clean_token(task_id, default="", max_len=64)
    if not _TASK_ID_RE.fullmatch(task_clean):
        raise ValueError("invalid_telemetry_task")
    entity_clean = _clean_token(entity_id, default="", max_len=64)
    mode_clean = _clean_token(mode, default="", max_len=32).lower()
    reason_clean = _clean_token(reason_code, default="", max_len=64)

    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)) or not math.isfinite(duration_ms):
        raise ValueError("invalid_telemetry_duration")
    dur_val = max(0, min(3_600_000, int(round(duration_ms))))

    if source == "browser_ui":
        safe_meta = _validate_browser_ui_event(
            category, action_clean, outcome_clean, reason_clean, dur_val, mode_clean, meta
        )
    else:
        safe_meta = sanitize_meta(meta, strict=strict)
    ts_val = int(ts_ms) if isinstance(ts_ms, int) and ts_ms > 0 else int(time.time() * 1000)

    ensure_schema(conn)
    dedup_clean = str(dedup_key or "").strip()
    if dedup_clean:
        if len(dedup_clean) > 128 or "\n" in dedup_clean or "\r" in dedup_clean or "\x00" in dedup_clean:
            raise ValueError("invalid_telemetry_dedup_key")
        dedup_cur = conn.execute(
            "INSERT OR IGNORE INTO telemetry_dedup (dedup_key, ts_ms) VALUES (?, ?)",
            (dedup_clean, ts_val),
        )
        if dedup_cur.rowcount == 0:
            return 0
        _prune_dedup(conn)

    cur = conn.execute(
        """
        INSERT INTO telemetry_events (
            ts_ms, session_id, project_id, task_id, category, action,
            role, mode, outcome, reason_code, duration_ms, meta_json, source, entity_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts_val,
            sess_clean,
            proj_clean,
            task_clean,
            category,
            action_clean,
            role_clean,
            mode_clean,
            outcome_clean,
            reason_clean,
            dur_val,
            json.dumps(safe_meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            source,
            entity_clean,
        ),
    )
    _prune_table(conn, "telemetry_events", MAX_EVENTS)
    return int(cur.lastrowid or 0)


def upsert_draft_link(
    conn: sqlite3.Connection,
    *,
    request_id: str,
    discussion_id: str = "",
    task_id: str = "",
    state: str = "pending",
    ts_ms: int | None = None,
) -> None:
    """Persist durable request -> discussion / task attribution across restarts and closed pages."""
    req = str(request_id or "").strip()
    if not req:
        return
    ensure_schema(conn)
    disc = str(discussion_id or "").strip()[:64]
    tid = str(task_id or "").strip()[:64]
    st = str(state or "pending").strip()[:32] or "pending"
    now = int(ts_ms) if isinstance(ts_ms, int) and ts_ms > 0 else int(time.time() * 1000)
    conn.execute(
        """
        INSERT INTO telemetry_draft_links (request_id, discussion_id, task_id, state, created_at_ms, updated_at_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(request_id) DO UPDATE SET
            task_id = CASE WHEN excluded.task_id != '' THEN excluded.task_id ELSE telemetry_draft_links.task_id END,
            state = CASE WHEN excluded.state = 'submitting' THEN telemetry_draft_links.state
                         ELSE excluded.state END,
            updated_at_ms = excluded.updated_at_ms
        """,
        (req, disc, tid, st, now, now),
    )


def list_pending_draft_links(
    conn: sqlite3.Connection,
    *,
    limit: int = 32,
) -> list[tuple[str, str]]:
    """Return drafts due for a protected status read, oldest check first."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT request_id, discussion_id FROM telemetry_draft_links "
        "WHERE state IN ('submitting', 'pending', 'queued', 'committed') "
        "ORDER BY updated_at_ms, request_id LIMIT ?",
        (max(1, min(int(limit), 128)),),
    ).fetchall()
    return [(str(r[0] or ""), str(r[1] or "")) for r in rows if r and r[0]]


def backfill_task_discussion_link(
    conn: sqlite3.Connection,
    *,
    request_id: str = "",
    task_id: str = "",
    discussion_id: str = "",
) -> None:
    """Attach canonical task_id / discussionId across pending propose and snapshot-first committed rows."""
    ensure_schema(conn)
    req = str(request_id or "").strip()
    tid = str(task_id or "").strip()
    disc = str(discussion_id or "").strip()
    if req and not disc:
        row_d = conn.execute(
            "SELECT discussion_id FROM telemetry_draft_links WHERE request_id=?",
            (req,),
        ).fetchone()
        if row_d and row_d[0]:
            disc = str(row_d[0]).strip()
    if not (req or tid or disc):
        return
    if req:
        upsert_draft_link(
            conn,
            request_id=req,
            discussion_id=disc,
            task_id=tid,
            state="committed" if tid else "pending",
        )
    if req and tid:
        conn.execute(
            "UPDATE telemetry_events SET task_id=? "
            "WHERE category='draft' AND action='propose' AND source='protected_backend' "
            "AND entity_id=? AND task_id=''",
            (tid, req),
        )
    if tid and disc:
        rows = conn.execute(
            "SELECT id, meta_json FROM telemetry_events "
            "WHERE category='draft' AND action='committed' AND source='protected_backend' AND task_id=?",
            (tid,),
        ).fetchall()
        for rid, raw_meta in rows:
            try:
                m = json.loads(raw_meta) if raw_meta else {}
                if not isinstance(m, dict):
                    m = {}
            except ValueError:
                m = {}
            if not m.get("discussionId"):
                m["discussionId"] = disc
                conn.execute(
                    "UPDATE telemetry_events SET meta_json=? WHERE id=?",
                    (json.dumps(m, ensure_ascii=False, separators=(",", ":")), rid),
                )


def record_snapshot(
    conn: sqlite3.Connection,
    snapshot: dict[str, Any],
    *,
    ts_ms: int | None = None,
) -> int:
    """Record a compact state-transition snapshot without storing raw text or secrets."""
    if not isinstance(snapshot, dict):
        return 0
    ensure_schema(conn)
    task_obj = snapshot.get("task") if isinstance(snapshot.get("task"), dict) else {}
    task_id = str(task_obj.get("id") or "").strip()[:64]
    if task_id and not _TASK_ID_RE.fullmatch(task_id):
        task_id = ""
    agents = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
    active_roles: list[str] = []
    blocked_roles: dict[str, str] = {}
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        rid = str(agent.get("id") or "").strip().lower()
        if rid not in ROLES or not rid:
            continue
        active_roles.append(rid)
        act = agent.get("activity") if isinstance(agent.get("activity"), dict) else {}
        st = str(act.get("state") or "").strip()
        if st in ("blocked", "needs-verification"):
            blocked_roles[rid] = st

    stardust = snapshot.get("stardust") if isinstance(snapshot.get("stardust"), dict) else {}
    task_q = snapshot.get("taskQueue") if isinstance(snapshot.get("taskQueue"), dict) else {}
    q_counts = stardust.get("queueCounts") if isinstance(stardust.get("queueCounts"), dict) else {}
    raw_pending = task_q.get("pendingCount") if "pendingCount" in task_q else q_counts.get("pending")
    pending_approvals = int(raw_pending or 0) if not isinstance(raw_pending, bool) else 0
    if stardust.get("notification") == "pending_approval" and pending_approvals == 0:
        pending_approvals = 1

    raw_quota = stardust.get("quota") if isinstance(stardust.get("quota"), dict) else {}
    pressure: dict[str, dict[str, float]] = {}
    for rid, qv in raw_quota.items():
        if rid not in ROLES or not isinstance(qv, dict):
            continue
        item: dict[str, float] = {}
        for k in ("remainingRatio", "contextRatio", "cacheHitRatio"):
            val = qv.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                item[k] = round(float(val), 3)
        if item:
            pressure[rid] = item

    sess_map = stardust.get("sessions") if isinstance(stardust.get("sessions"), dict) else {}
    verify_states = [
        str(v.get("hooks") or "").strip()
        for v in sess_map.values()
        if isinstance(v, dict) and v.get("hooks")
    ]
    verify_state = (
        "failed" if "failed" in verify_states else ("passed" if "passed" in verify_states else "unknown")
    )
    ts_val = int(ts_ms) if isinstance(ts_ms, int) and ts_ms > 0 else int(time.time() * 1000)

    cur = conn.execute(
        """
        INSERT INTO telemetry_snapshots (
            ts_ms, task_id, active_roles_json, pending_approvals,
            blocked_roles_json, quota_pressure_json, verify_state
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts_val,
            task_id,
            json.dumps(sorted(set(active_roles)), separators=(",", ":")),
            max(0, pending_approvals),
            json.dumps(blocked_roles, sort_keys=True, separators=(",", ":")),
            json.dumps(pressure, sort_keys=True, separators=(",", ":")),
            verify_state,
        ),
    )
    _prune_table(conn, "telemetry_snapshots", MAX_SNAPSHOTS)
    return int(cur.lastrowid or 0)


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil((pct / 100.0) * len(ordered))) - 1))
    return ordered[idx]


def analyze_breakpoints(
    conn: sqlite3.Connection,
    *,
    window_hours: int = 168,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Compute funnel conversion, KV cache/session reuse metrics, host reliability, and ranked breakpoints."""
    ensure_schema(conn)
    hours = max(1, min(24 * 90, int(window_hours)))
    end_ms = int(now_ms) if isinstance(now_ms, int) and now_ms > 0 else int(time.time() * 1000)
    cutoff_ms = end_ms - (hours * 3600 * 1000)

    rows = conn.execute(
        """
        SELECT ts_ms, session_id, project_id, task_id, category, action,
               role, mode, outcome, reason_code, duration_ms, meta_json, source, entity_id
        FROM telemetry_events
        WHERE ts_ms >= ?
        ORDER BY id ASC
        """,
        (cutoff_ms,),
    ).fetchall()
    snap_rows = conn.execute(
        """
        SELECT ts_ms, task_id, active_roles_json, pending_approvals,
               blocked_roles_json, quota_pressure_json, verify_state
        FROM telemetry_snapshots
        WHERE ts_ms >= ?
        ORDER BY id ASC
        """,
        (cutoff_ms,),
    ).fetchall()

    discuss_turns = 0
    discuss_entities: set[str] = set()
    first_discuss_at: dict[str, int] = {}
    discuss_ready_entities: set[str] = set()
    discuss_by_task: dict[str, set[str]] = {}
    draft_propose_entities: set[str] = set()
    draft_propose_links: list[tuple[str, str, str]] = []
    approval_committed_entities: set[str] = set()
    approval_committed_links: list[tuple[str, str, str]] = []
    handback_branch_entities: set[str] = set()
    handback_branch_links: list[tuple[str, str, str]] = []
    completed_task_entities: set[str] = set()
    completed_task_links: list[tuple[str, str, str]] = []
    bakeoff_or_review_count = 0
    bakeoff_review_links: list[tuple[str, str, str]] = []

    lead_latencies: list[int] = []
    lead_timeouts = 0
    lead_total = 0

    verify_passed = 0
    verify_failed = 0

    prefixes_by_task: dict[str, list[str]] = {}
    session_reuse_checks = 0
    session_reuse_hits = 0

    host_stats: dict[str, dict[str, Any]] = {
        h: {
            "role": h,
            "total": 0,
            "okCount": 0,
            "blockedCount": 0,
            "timeoutCount": 0,
            "reusedCount": 0,
            "_reasons": Counter(),
        }
        for h in MONITORED_HOSTS
    }
    ui_action_counts: Counter[str] = Counter()
    backend_event_count = 0
    legacy_unknown_count = 0

    for row_idx, row in enumerate(rows):
        (
            _ts,
            _sess,
            _proj,
            task_id,
            category,
            action,
            role,
            _mode,
            outcome,
            reason_code,
            duration_ms,
            meta_raw,
            row_source,
            entity_id,
        ) = row
        if row_source == "browser_ui":
            ui_action_counts[f"{category}.{action}"] += 1
            continue
        if row_source == "legacy_unknown":
            legacy_unknown_count += 1
            continue
        backend_event_count += 1
        try:
            meta = json.loads(meta_raw) if meta_raw else {}
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}

        ent_tok = entity_id or task_id
        if category == "lead" and action in ("discuss", "plan"):
            lead_total += 1
            if duration_ms > 0:
                lead_latencies.append(int(duration_ms))
            if outcome == "timeout":
                lead_timeouts += 1
            if action == "discuss":
                discuss_turns += 1
                d_key = ent_tok or f"anon:{row_idx}"
                discuss_entities.add(d_key)
                first_discuss_at[d_key] = min(_ts, first_discuss_at.get(d_key, _ts))
                if task_id:
                    discuss_by_task.setdefault(task_id, set()).add(d_key)
                if meta.get("readyToDispatch") is True:
                    discuss_ready_entities.add(d_key)
        elif category == "draft" and action in ("propose", "submit"):
            if outcome == "ok":
                p_ent = ent_tok or f"req:{row_idx}"
                draft_propose_entities.add(p_ent)
                raw_disc_ref = str(meta.get("discussionId") or "").strip()
                draft_propose_links.append((p_ent, task_id, raw_disc_ref))
        elif category == "draft" and action == "committed":
            # Old snapshots projected the idle sentinel as a generic REF.
            if outcome == "ok" and not task_id.startswith("REF-"):
                c_ent = ent_tok or f"task:{row_idx}"
                approval_committed_entities.add(c_ent)
                raw_disc_ref = str(meta.get("discussionId") or "").strip()
                approval_committed_links.append((c_ent, task_id, raw_disc_ref))
        elif category in ("ops", "session") and action == "worker_handback":
            if outcome == "ok":
                b_key = ent_tok or (f"{task_id}:{role}" if (task_id or role) else f"hb:{row_idx}")
                handback_branch_entities.add(b_key)
                raw_disc_ref = str(meta.get("discussionId") or "").strip()
                handback_branch_links.append((b_key, task_id, raw_disc_ref))
        elif category == "ops" and action == "task_completed":
            if outcome == "ok":
                ct_key = ent_tok or task_id or f"done:{row_idx}"
                completed_task_entities.add(ct_key)
                raw_disc_ref = str(meta.get("discussionId") or "").strip()
                completed_task_links.append((ct_key, task_id, raw_disc_ref))
        elif category in ("bakeoff", "review") and action in ("summary", "run"):
            if outcome == "ok":
                bakeoff_or_review_count += 1
                raw_disc_ref = str(meta.get("discussionId") or "").strip()
                bakeoff_review_links.append((ent_tok or f"rev:{row_idx}", task_id, raw_disc_ref))

        if category == "verify" or reason_code in ("verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid"):
            if outcome == "ok":
                verify_passed += 1
            elif outcome in ("blocked", "error", "timeout") or reason_code.startswith("verify_hook"):
                verify_failed += 1

        prefix_sha = meta.get("prefixSha256")
        if isinstance(prefix_sha, str) and prefix_sha:
            key = ent_tok or "_global"
            prefixes_by_task.setdefault(key, []).append(prefix_sha)

        if "sessionReused" in meta:
            session_reuse_checks += 1
            if meta.get("sessionReused") is True or outcome == "reused":
                session_reuse_hits += 1

        if role in host_stats:
            hs = host_stats[role]
            hs["total"] += 1
            if outcome in ("ok", "reused"):
                hs["okCount"] += 1
            if outcome == "reused" or meta.get("sessionReused") is True:
                hs["reusedCount"] += 1
            if outcome in ("blocked", "error"):
                hs["blockedCount"] += 1
                if reason_code:
                    hs["_reasons"][reason_code] += 1
            elif outcome == "timeout":
                hs["timeoutCount"] += 1
                hs["_reasons"][reason_code or "timeout"] += 1

    pending_snap_count = 0
    for srow in snap_rows:
        _sts, _stid, _ar, pending_app, _br, _qp, _vs = srow
        if pending_app > 0:
            pending_snap_count += 1

    prefix_transitions = 0
    prefix_matches = 0
    for seq in prefixes_by_task.values():
        for prev, cur in zip(seq, seq[1:]):
            prefix_transitions += 1
            if prev == cur:
                prefix_matches += 1
    prefix_stability = round(prefix_matches / prefix_transitions, 4) if prefix_transitions > 0 else None
    session_reuse_rate = round(session_reuse_hits / session_reuse_checks, 4) if session_reuse_checks > 0 else None

    discuss_count = len(discuss_entities)
    discuss_ready_count = len(discuss_ready_entities)
    draft_propose_count = len(draft_propose_entities)
    approval_committed_count = len(approval_committed_entities)
    handback_branch_count = len(handback_branch_entities)
    completed_task_count = len(completed_task_entities)

    draft_link_rows = conn.execute(
        "SELECT request_id, discussion_id, task_id, created_at_ms FROM telemetry_draft_links WHERE discussion_id != ''"
    ).fetchall()
    req_to_disc: dict[str, str] = {}
    task_to_disc: dict[str, set[str]] = {}
    unmatched_links: set[tuple[str, str]] = set()
    for _l_req, _l_disc, _l_tid, created_at_ms in draft_link_rows:
        ld = str(_l_disc or "").strip()
        if ld and ld in discuss_entities:
            lr = str(_l_req or "").strip()
            lt = str(_l_tid or "").strip()
            if first_discuss_at[ld] > created_at_ms:
                unmatched_links.add((lr, ld))
                unmatched_links.add((lt, ld))
                continue
            if lr:
                req_to_disc[lr] = ld
            if lt:
                task_to_disc.setdefault(lt, set()).add(ld)

    for _ent, _tid, _edisc in (*draft_propose_links, *approval_committed_links):
        if (_edisc and _edisc in discuss_entities
                and (_ent, _edisc) not in unmatched_links and (_tid, _edisc) not in unmatched_links):
            if _ent and _ent not in discuss_entities:
                req_to_disc.setdefault(_ent, _edisc)
            if _tid:
                task_to_disc.setdefault(_tid, set()).add(_edisc)

    converted_discuss_entities: set[str] = set()
    for p_ent, _p_tid, p_disc in draft_propose_links:
        if (p_disc and p_disc in discuss_entities
                and (p_ent, p_disc) not in unmatched_links and (_p_tid, p_disc) not in unmatched_links):
            converted_discuss_entities.add(p_disc)
        elif p_ent in req_to_disc:
            converted_discuss_entities.add(req_to_disc[p_ent])
        elif p_ent in discuss_entities:
            converted_discuss_entities.add(p_ent)
    converted_discuss_count = len(converted_discuss_entities)

    def _resolve_disc(ent: str, tid: str, explicit_disc: str) -> str | None:
        if (explicit_disc and explicit_disc in discuss_entities
                and (ent, explicit_disc) not in unmatched_links and (tid, explicit_disc) not in unmatched_links):
            return explicit_disc
        if ent and ent in discuss_entities:
            return ent
        if ent and ent in req_to_disc:
            return req_to_disc[ent]
        if tid and len(task_to_disc.get(tid, ())) == 1:
            return next(iter(task_to_disc[tid]))
        return None

    dispatch_conversion = round(min(1.0, converted_discuss_count / discuss_count), 4) if discuss_count > 0 else None
    task_denom = approval_committed_count or draft_propose_count
    handback_completion = round(min(1.0, completed_task_count / task_denom), 4) if task_denom > 0 else None
    verify_total = verify_passed + verify_failed
    verify_pass_rate = round(verify_passed / verify_total, 4) if verify_total > 0 else None

    kpis = {
        "totalEvents": backend_event_count,
        "uiEventCount": sum(ui_action_counts.values()),
        "legacyUnknownEventCount": legacy_unknown_count,
        "totalSnapshots": len(snap_rows),
        "discussTurnCount": discuss_turns,
        "discussCount": discuss_count,
        "convertedDiscussCount": converted_discuss_count,
        "discussReadyCount": discuss_ready_count,
        "draftProposeCount": draft_propose_count,
        "approvalCommittedCount": approval_committed_count,
        "handbackReturnedCount": handback_branch_count,
        "handbackBranchCount": handback_branch_count,
        "completedTaskCount": completed_task_count,
        "bakeoffOrReviewCount": bakeoff_or_review_count,
        "dispatchConversionRate": dispatch_conversion,
        "handbackCompletionRate": handback_completion,
        "verifyTotalCount": verify_total,
        "verifyPassedCount": verify_passed,
        "verifyFailedCount": verify_failed,
        "verifyPassRate": verify_pass_rate,
        "prefixStabilityRate": prefix_stability,
        "sessionReuseRate": session_reuse_rate,
        "leadLatencyP50Ms": _percentile(lead_latencies, 50),
        "leadLatencyP95Ms": _percentile(lead_latencies, 95),
        "leadTimeoutCount": lead_timeouts,
    }

    if discuss_count > 0:
        approved_disc = {d for e, t, ed in approval_committed_links if (d := _resolve_disc(e, t, ed))}
        handback_disc = {d for e, t, ed in handback_branch_links if (d := _resolve_disc(e, t, ed))}
        completed_disc = {d for e, t, ed in completed_task_links if (d := _resolve_disc(e, t, ed))}
        bakeoff_disc = {d for e, t, ed in bakeoff_review_links if (d := _resolve_disc(e, t, ed))}
        funnel = [
            {
                "key": "discuss_started",
                "label": "方案讨论（会话）",
                "count": discuss_count,
                "rawCount": discuss_turns,
                "rawUnit": "轮",
                "pct": 100,
            },
            {
                "key": "draft_proposed",
                "label": "提交草案（会话）",
                "count": converted_discuss_count,
                "rawCount": draft_propose_count,
                "rawUnit": "请求",
                "pct": round(min(100, (converted_discuss_count / discuss_count) * 100)),
            },
            {
                "key": "approval_committed",
                "label": "High IL 批准（会话）",
                "count": len(approved_disc),
                "rawCount": approval_committed_count,
                "rawUnit": "任务",
                "pct": round(min(100, (len(approved_disc) / discuss_count) * 100)),
            },
            {
                "key": "handback_returned",
                "label": "成员分支交回（会话）",
                "count": len(handback_disc),
                "rawCount": handback_branch_count,
                "rawUnit": "分支",
                "pct": round(min(100, (len(handback_disc) / discuss_count) * 100)),
            },
            {
                "key": "task_completed",
                "label": "整单完成（会话）",
                "count": len(completed_disc),
                "rawCount": completed_task_count,
                "rawUnit": "单",
                "pct": round(min(100, (len(completed_disc) / discuss_count) * 100)),
            },
            {
                "key": "bakeoff_or_review_done",
                "label": "比稿/审查汇总（会话）",
                "count": len(bakeoff_disc),
                "rawCount": bakeoff_or_review_count,
                "rawUnit": "次",
                "pct": round(min(100, (len(bakeoff_disc) / discuss_count) * 100)),
            },
        ]
    else:
        base_direct = max(1, draft_propose_count or approval_committed_count or 1)
        funnel = [
            {
                "key": "discuss_started",
                "label": "方案讨论（会话）",
                "count": 0,
                "rawCount": discuss_turns,
                "rawUnit": "轮",
                "pct": 0,
            },
            {
                "key": "draft_proposed",
                "label": "提交草案（请求）",
                "count": draft_propose_count,
                "rawCount": draft_propose_count,
                "rawUnit": "请求",
                "pct": round(min(100, (draft_propose_count / base_direct) * 100)),
            },
            {
                "key": "approval_committed",
                "label": "High IL 批准（任务）",
                "count": approval_committed_count,
                "rawCount": approval_committed_count,
                "rawUnit": "任务",
                "pct": round(min(100, (approval_committed_count / base_direct) * 100)),
            },
            {
                "key": "handback_returned",
                "label": "成员分支交回",
                "count": handback_branch_count,
                "rawCount": handback_branch_count,
                "rawUnit": "分支",
                "pct": round(min(100, (handback_branch_count / base_direct) * 100)),
            },
            {
                "key": "task_completed",
                "label": "整单完成",
                "count": completed_task_count,
                "rawCount": completed_task_count,
                "rawUnit": "单",
                "pct": round(min(100, (completed_task_count / base_direct) * 100)),
            },
            {
                "key": "bakeoff_or_review_done",
                "label": "比稿/审查汇总",
                "count": bakeoff_or_review_count,
                "rawCount": bakeoff_or_review_count,
                "rawUnit": "次",
                "pct": round(min(100, (bakeoff_or_review_count / base_direct) * 100)),
            },
        ]

    breakpoints: list[dict[str, str]] = []
    if discuss_count >= 3 and dispatch_conversion is not None and dispatch_conversion < 0.45:
        breakpoints.append({
            "severity": "high",
            "code": "discuss_abandon_high",
            "title": "讨论后未转化为正式派工",
            "metric": f"{converted_discuss_count}/{discuss_count} ({round(dispatch_conversion * 100)}%)",
            "recommendation": "检查主控收敛提示是否清晰，减少来回澄清轮次或更快给出可直接派工草案。",
        })
    if verify_total >= 1 and verify_pass_rate is not None and (verify_failed >= 2 or verify_pass_rate < 0.85):
        breakpoints.append({
            "severity": "high" if verify_pass_rate < 0.7 else "medium",
            "code": "verify_hook_rework",
            "title": "交回门禁触发验证返工",
            "metric": f"失败 {verify_failed} / {verify_total} ({round((1 - verify_pass_rate) * 100)}% 拦截)",
            "recommendation": "在派工 handoff 约束中显式列出失败检查项，引导执行端在交付前自检。",
        })
    if lead_timeouts >= 2 or (lead_total >= 4 and lead_timeouts / max(1, lead_total) >= 0.15):
        breakpoints.append({
            "severity": "high",
            "code": "lead_timeout_spike",
            "title": "主控讨论/汇总超时偏高",
            "metric": f"超时 {lead_timeouts} / {lead_total} 次（P95 {kpis['leadLatencyP95Ms']}ms）",
            "recommendation": "保持静态前缀固化与精简摘要输入，必要时切换默认规则辅助或检查 CLI 负载。",
        })
    if prefix_transitions >= 3 and prefix_stability is not None and prefix_stability < 0.60:
        breakpoints.append({
            "severity": "medium",
            "code": "prefix_cache_thrash",
            "title": "提示词前缀抖动影响 KV Cache 命中",
            "metric": f"同任务前缀稳定率 {round(prefix_stability * 100)}%",
            "recommendation": "固定 Pinned Spec 字段与静态指令前部，只把新轮次消息追加到尾部。",
        })
    for h, hs in host_stats.items():
        bad = hs["blockedCount"] + hs["timeoutCount"]
        if bad >= 2 and hs["total"] > 0 and (bad / hs["total"]) >= 0.25:
            top_r = hs["_reasons"].most_common(1)[0][0] if hs["_reasons"] else "blocked"
            breakpoints.append({
                "severity": "medium",
                "code": f"host_unstable_{h}",
                "title": f"{h} 端失败/阻断率偏高",
                "metric": f"{bad}/{hs['total']}（主因：{top_r}）",
                "recommendation": f"优先检查 {h} 宿主账号/工作树授权状态，必要时通过配额路由分流。",
            })
    if pending_snap_count >= 5 and approval_committed_count == 0:
        breakpoints.append({
            "severity": "low",
            "code": "approval_queue_stall",
            "title": "待审批卡片停留较久未处理",
            "metric": f"快照观察到 {pending_snap_count} 次待批等待",
            "recommendation": "在审批提醒条提供更快的高 IL 窗口聚焦入口，避免草案静默过期。",
        })

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    breakpoints.sort(key=lambda b: (severity_rank.get(b["severity"], 9), b["code"]))

    host_reliability = []
    for h in MONITORED_HOSTS:
        hs = host_stats[h]
        top_reason = hs["_reasons"].most_common(1)[0][0] if hs["_reasons"] else ""
        host_reliability.append({
            "role": h,
            "total": hs["total"],
            "okCount": hs["okCount"],
            "blockedCount": hs["blockedCount"],
            "timeoutCount": hs["timeoutCount"],
            "reusedCount": hs["reusedCount"],
            "topReason": top_reason,
        })

    return {
        "windowHours": hours,
        "generatedAt": datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).isoformat(),
        "kpis": kpis,
        "funnel": funnel,
        "breakpoints": breakpoints,
        "hostReliability": host_reliability,
        "uiInteractions": {
            "total": sum(ui_action_counts.values()),
            "byAction": dict(sorted(ui_action_counts.items())),
        },
    }


def _fmt_pct(val: Any) -> str:
    if val is None:
        return "暂无样本"
    return f"{round(float(val) * 100)}%"


def render_breakpoint_report_md(summary: dict[str, Any]) -> str:
    """Render analytics summary as concise copy-ready Markdown."""
    k = summary.get("kpis") or {}
    lines = [
        f"# Team up 使用断点分析报告（近 {summary.get('windowHours', 168)} 小时）",
        "",
        f"- 生成时间：`{summary.get('generatedAt', '')}`",
        f"- 讨论 → 派工转化率：**{_fmt_pct(k.get('dispatchConversionRate'))}**（{k.get('convertedDiscussCount', k.get('draftProposeCount', 0))}/{k.get('discussCount', 0)} 独立会话）",
        f"- 验证门禁通过率：**{_fmt_pct(k.get('verifyPassRate'))}**（共 {k.get('verifyTotalCount', 0)} 次，拦截 {k.get('verifyFailedCount', 0)} 次）",
        f"- 前缀稳定率 / 会话复用率：**{_fmt_pct(k.get('prefixStabilityRate'))}** / **{_fmt_pct(k.get('sessionReuseRate'))}**",
        f"- 整单完成 / 分支交回：**{k.get('completedTaskCount', 0)}** 单 / **{k.get('handbackBranchCount', 0)}** 分支",
        f"- 主控响应耗时 P50 / P95：`{k.get('leadLatencyP50Ms', 0)}ms` / `{k.get('leadLatencyP95Ms', 0)}ms`",
        "",
        "## 协作漏斗",
        "",
        "| 阶段 | 关联会话 | 占比 | 原始请求/分支 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for stage in summary.get("funnel") or []:
        raw_str = f"{stage.get('rawCount', stage.get('count', 0))} {stage.get('rawUnit', '')}".strip()
        lines.append(
            f"| {stage.get('label', stage.get('key'))} | {stage.get('count', 0)} | {stage.get('pct', 0)}% | {raw_str} |"
        )

    lines.extend(["", "## 识别出的产品断点", ""])
    bps = summary.get("breakpoints") or []
    if not bps:
        lines.append("- 暂未检测到明显断点，当前流转稳定。")
    else:
        for bp in bps:
            lines.append(
                f"- **[{bp.get('severity', 'low').upper()}] {bp.get('title')}**（`{bp.get('metric')}`）：{bp.get('recommendation')}"
            )

    lines.extend(["", "## 各端稳定性", "", "| 角色 | 总事件 | 成功 | 阻断 | 超时 | 复用 | 主因 |", "| --- | ---: | ---: | ---: | ---: | ---: | --- |"])
    for hr in summary.get("hostReliability") or []:
        lines.append(
            f"| {hr.get('role')} | {hr.get('total', 0)} | {hr.get('okCount', 0)} | "
            f"{hr.get('blockedCount', 0)} | {hr.get('timeoutCount', 0)} | {hr.get('reusedCount', 0)} | "
            f"`{hr.get('topReason') or '-'}` |"
        )
    lines.append("")
    return "\n".join(lines)
