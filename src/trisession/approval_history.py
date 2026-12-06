"""Persistent dual-tier approval history and durable admin-request queue helpers."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from .admin_auth import canonical_json
from .readable_diff import redact_secrets_only

MAX_HISTORY_LIMIT = 50
DEFAULT_HISTORY_LIMIT = 30
VALID_OUTCOMES = frozenset({"queued", "approved", "used", "rejected", "stale", "expired"})
VALID_ADMIN_KINDS = frozenset({"switch_lead", "rebind_session", "policy"})
_OUTCOME_LABELS = {
    "queued": "已批准待起跑",
    "approved": "已批准",
    "used": "已批准 · 已使用",
    "rejected": "已拒绝",
    "stale": "已失效",
    "expired": "已过期",
}
_KIND_LABELS = {
    "task": "开启任务",
    "accept": "交付终验",
    "rebind_session": "会话换绑",
    "switch_lead": "切换主控",
    "policy": "审批策略",
    "provider_switch": "配置切换",
}

_HISTORY_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS approval_decision_history ("
    "kind TEXT NOT NULL, "
    "request_id TEXT NOT NULL, "
    "project_id TEXT NOT NULL DEFAULT '', "
    "desktop_session INTEGER NOT NULL DEFAULT 0, "
    "title TEXT NOT NULL, "
    "summary TEXT NOT NULL DEFAULT '', "
    "outcome TEXT NOT NULL CHECK(outcome IN ('queued','approved','used','rejected','stale','expired')), "
    "roles_json TEXT NOT NULL DEFAULT '[]', "
    "meta_json TEXT NOT NULL DEFAULT '{}', "
    "created_at REAL, "
    "decided_at REAL, "
    "sort_ts REAL NOT NULL DEFAULT 0.0, "
    "PRIMARY KEY (kind, request_id))"
)

_ADMIN_QUEUE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pending_admin_requests ("
    "request_id TEXT PRIMARY KEY, "
    "idempotency_key TEXT NOT NULL UNIQUE, "
    "payload_sha256 TEXT NOT NULL, "
    "kind TEXT NOT NULL CHECK(kind IN ('switch_lead','rebind_session','policy')), "
    "project_id TEXT NOT NULL, "
    "desktop_session INTEGER NOT NULL, "
    "deployment_id TEXT NOT NULL, "
    "ledger_id TEXT NOT NULL, "
    "target_json TEXT NOT NULL, "
    "control_generation INTEGER NOT NULL, "
    "binding_generation TEXT NOT NULL, "
    "digest TEXT NOT NULL, "
    "displayed_digest TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('pending','challenging','approved','rejected','expired','stale')), "
    "expires_at REAL NOT NULL, "
    "created_at REAL NOT NULL, "
    "decided_at REAL)"
)


def mask_session_id(value: str | None) -> str:
    """Mask raw session identifiers before any cross-boundary summary projection."""
    raw = str(value or "").strip()
    if not raw:
        return "MSK-未知"
    if len(raw) <= 8:
        return f"MSK-{raw[:2]}...{raw[-2:]}" if len(raw) >= 4 else "MSK-***"
    return f"MSK-{raw[:4]}...{raw[-4:]}"


def redact_short(text: str | None, limit: int = 200) -> str:
    """Redact secrets and normalize control whitespace for safe UI display."""
    clean = re.sub(r"[\r\n\t]+", " ", redact_secrets_only(str(text or ""))).strip()
    return clean[:limit]


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Create history and admin-request tables strictly inside writable transactions."""
    if not conn.in_transaction or conn.execute("PRAGMA query_only").fetchone()[0] != 0:
        raise ValueError("approval_history ensure_tables requires a writable transaction")
    conn.execute(_HISTORY_SCHEMA)
    conn.execute(_ADMIN_QUEUE_SCHEMA)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS admin_rebind_links ("
        "admin_id TEXT PRIMARY KEY, rebind_id TEXT NOT NULL UNIQUE)"
    )


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    )


def record_history_in_tx(
    conn: sqlite3.Connection,
    *,
    kind: str,
    request_id: str,
    title: str,
    summary: str,
    outcome: str,
    project_id: str = "",
    desktop_session: int = 0,
    roles: list[dict[str, Any]] | None = None,
    meta: dict[str, Any] | None = None,
    created_at: float | None = None,
    decided_at: float | None = None,
) -> None:
    """Persist or advance a canonical (kind, request_id) history row inside the caller tx."""
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"invalid history outcome: {outcome}")
    ensure_tables(conn)
    now = time.time()
    eff_created = created_at if created_at is not None else now
    eff_decided = decided_at
    sort_ts = float(eff_decided if eff_decided is not None else eff_created)
    safe_roles = [{"name": redact_short(r.get("name"), 48), "is_lead": bool(r.get("is_lead"))} for r in (roles or [])]
    safe_meta = {redact_short(k, 48): redact_short(v, 160) for k, v in (meta or {}).items()}
    conn.execute(
        "INSERT INTO approval_decision_history "
        "(kind, request_id, project_id, desktop_session, title, summary, outcome, roles_json, meta_json, "
        "created_at, decided_at, sort_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(kind, request_id) DO UPDATE SET "
        "outcome=excluded.outcome, "
        "summary=CASE WHEN excluded.summary<>'' THEN excluded.summary ELSE approval_decision_history.summary END, "
        "meta_json=CASE WHEN excluded.meta_json<>'{}' THEN excluded.meta_json ELSE approval_decision_history.meta_json END, "
        "decided_at=COALESCE(excluded.decided_at, approval_decision_history.decided_at), "
        "sort_ts=MAX(approval_decision_history.sort_ts, excluded.sort_ts)",
        (
            kind,
            request_id,
            str(project_id or ""),
            int(desktop_session or 0),
            redact_short(title, 160),
            redact_short(summary, 320),
            outcome,
            canonical_json(safe_roles),
            canonical_json(safe_meta),
            eff_created,
            eff_decided,
            sort_ts,
        ),
    )


def _format_row(
    *,
    kind: str,
    request_id: str,
    title: str,
    summary: str,
    outcome: str,
    project_id: str,
    desktop_session: int,
    roles: list[dict[str, Any]],
    meta: dict[str, Any],
    created_at: float | None,
    decided_at: float | None,
    sort_ts: float,
    high_detail: bool,
) -> dict[str, Any]:
    out_key = outcome if outcome in VALID_OUTCOMES else "stale"
    safe_meta = {}
    if high_detail:
        safe_meta = {redact_short(k, 48): redact_short(v, 160) for k, v in meta.items()}
    else:
        for key in ("request_id", "blueprint_id", "commit", "digest", "note"):
            if key in meta and meta[key]:
                safe_meta[key] = redact_short(meta[key], 96)
    return {
        "kind": kind,
        "kind_label": _KIND_LABELS.get(kind, "审批操作"),
        "id": request_id,
        "request_id": request_id,
        "project_id": project_id,
        "desktop_session": int(desktop_session or 0) if high_detail else None,
        "title": redact_short(title, 140),
        "summary": redact_short(summary, 240),
        "outcome": out_key,
        "outcome_label": _OUTCOME_LABELS.get(out_key, out_key),
        "created_at": created_at,
        "decided_at": decided_at,
        "time_known": (decided_at is not None or created_at is not None),
        "sort_ts": float(sort_ts or 0.0),
        "roles": [{"name": redact_short(r.get("name"), 40), "is_lead": bool(r.get("is_lead"))} for r in roles[:8]],
        "meta": safe_meta,
    }


def _outcome_matches(item_outcome: str, filt: str) -> bool:
    if filt in ("", "all"):
        return True
    if filt == "approved":
        return item_outcome in ("approved", "used")
    return item_outcome == filt


def _merge_legacy_records(
    conn: sqlite3.Connection,
    items: dict[tuple[str, str], dict[str, Any]],
    *,
    now: float,
    high_detail: bool,
    filter_project_id: str | None,
    filter_session: int | None,
) -> None:
    """Overlay older persisted drafts, rebinds, and final approvals cleanly without guessing timestamps."""
    if _has_table(conn, "shared_task_drafts"):
        rows = conn.execute(
            "SELECT request_id, card_json, desktop_session, expires_at, state, task_id FROM shared_task_drafts"
        ).fetchall()
        for req_id, raw_card, sess, exp_at, st, task_id in rows:
            key = ("task", str(req_id))
            if key in items:
                continue
            try:
                card = json.loads(raw_card or "{}")
            except (ValueError, TypeError):
                continue
            if not isinstance(card, dict):
                continue
            draft = card.get("draft")
            if not isinstance(draft, dict):
                draft = {}
            proj = str(draft.get("projectId") or "proj-default")
            if filter_project_id is not None and proj != filter_project_id:
                continue
            if filter_session is not None and int(sess or 0) != int(filter_session):
                continue
            if st == "committed":
                out = "used"
            elif st == "queued":
                out = "queued"
            elif st == "rejected":
                out = "rejected"
            elif st == "stale":
                out = "stale"
            elif exp_at and float(exp_at) <= now:
                out = "expired"
            else:
                continue
            lead = str(draft.get("leadRole") or "codex")
            roles = [{"name": lead, "is_lead": True}]
            for step in (draft.get("plan") or []):
                p = str(step.get("participant") or "") if isinstance(step, dict) else ""
                if p and p != lead:
                    roles.append({"name": p, "is_lead": False})
            meta = {
                "request_id": str(req_id),
                "blueprint_id": str(draft.get("blueprintId") or "无早期明细"),
                "digest": str(card.get("displayedDigest") or "")[:24],
                "note": "未知时间（旧版草案记录）",
            }
            if task_id:
                meta["task_id"] = str(task_id)
            items[key] = _format_row(
                kind="task",
                request_id=str(req_id),
                title=str(draft.get("title") or f"任务草案 {req_id}"),
                summary=str(draft.get("scope") or "无早期明细"),
                outcome=out,
                project_id=proj,
                desktop_session=int(sess or 0),
                roles=roles,
                meta=meta,
                created_at=None,
                decided_at=None,
                sort_ts=float(exp_at or 0.0),
                high_detail=high_detail,
            )

    if _has_table(conn, "final_acceptance_approvals"):
        rows = conn.execute(
            "SELECT request_id, task_id, state, created_at, approved_at, expires_at, used, used_at, summary_json "
            "FROM final_acceptance_approvals"
        ).fetchall()
        for req_id, task_id, st, c_at, a_at, exp_at, used, used_at, sum_json in rows:
            key = ("accept", str(req_id))
            if key in items:
                continue
            if filter_project_id is not None:
                # Legacy final rows do not bind project_id directly; match only via committed draft when present
                proj = ""
                if _has_table(conn, "shared_task_drafts"):
                    dr = conn.execute(
                        "SELECT json_extract(card_json,'$.draft.projectId'), desktop_session "
                        "FROM shared_task_drafts WHERE task_id=?",
                        (task_id,),
                    ).fetchone()
                    if dr:
                        proj = str(dr[0] or "proj-default")
                        if filter_session is not None and int(dr[1] or 0) != int(filter_session):
                            continue
                if proj != filter_project_id:
                    continue
            if int(used or 0) == 1:
                out = "used"
            elif st == "approved":
                out = "approved"
            elif st == "rejected":
                out = "rejected"
            elif st == "stale":
                out = "stale"
            elif exp_at and float(exp_at) <= now:
                out = "expired"
            else:
                continue
            meta = {"request_id": str(req_id), "note": "终验批准记录"}
            if high_detail and task_id:
                meta["task_id"] = str(task_id)
            sort_v = float(used_at or a_at or c_at or 0.0)
            items[key] = _format_row(
                kind="accept",
                request_id=str(req_id),
                title=f"终验放行 {task_id}",
                summary="独立签名校验与交付终验确认",
                outcome=out,
                project_id=filter_project_id or "",
                desktop_session=0,
                roles=[],
                meta=meta,
                created_at=float(c_at) if c_at is not None else None,
                decided_at=float(used_at or a_at) if (used_at is not None or a_at is not None) else None,
                sort_ts=sort_v,
                high_detail=high_detail,
            )

    if _has_table(conn, "shared_session_rebinds"):
        rows = conn.execute(
            "SELECT request_id, role, prior_id, target_id, desktop_session, expires_at, state "
            "FROM shared_session_rebinds"
        ).fetchall()
        for req_id, role, prior_id, target_id, sess, exp_at, st in rows:
            key = ("rebind_session", str(req_id))
            if key in items:
                continue
            if filter_project_id is not None:
                # Rebinds have no project attribution -> stay strictly High-only unless stored with project_id
                continue
            if st == "committed":
                out = "used"
            elif st == "rejected":
                out = "rejected"
            elif st in ("challenged", "pending") and exp_at and float(exp_at) <= now:
                out = "expired"
            else:
                continue
            items[key] = _format_row(
                kind="rebind_session",
                request_id=str(req_id),
                title=f"更换 {role} 会话绑定",
                summary=f"旧会话 {mask_session_id(prior_id)} -> 新会话 {mask_session_id(target_id)}",
                outcome=out,
                project_id="",
                desktop_session=int(sess or 0),
                roles=[{"name": str(role), "is_lead": False}],
                meta={"request_id": str(req_id), "note": "未知时间（旧版换绑记录）"},
                created_at=None,
                decided_at=None,
                sort_ts=float(exp_at or 0.0),
                high_detail=high_detail,
            )


def query_history_with_conn(
    conn: sqlite3.Connection,
    *,
    high_detail: bool,
    limit: int = DEFAULT_HISTORY_LIMIT,
    outcome: str = "all",
    project_id: str | None = None,
    desktop_session: int | None = None,
    task_ref: str | None = None,
) -> dict[str, Any]:
    """Query approval history on a caller-provided read-only connection inside an active tx."""
    bounded_limit = max(1, min(MAX_HISTORY_LIMIT, int(limit or DEFAULT_HISTORY_LIMIT)))
    filt = str(outcome or "all").strip().lower()
    if filt not in ("all", *VALID_OUTCOMES):
        raise ValueError("invalid_history_outcome")
    if not high_detail and not project_id:
        raise ValueError("medium_history_requires_project_scope")

    now = time.time()
    # Narrow exact lookup for a caller-known adminreq-<32hex> in the same desktop session (no history browsing).
    if (not high_detail and isinstance(task_ref, str)
            and re.fullmatch(r"adminreq-[0-9a-f]{32}", task_ref)
            and desktop_session is not None
            and _has_table(conn, "pending_admin_requests")):
        row = conn.execute(
            "SELECT request_id, kind, project_id, desktop_session, state, created_at, decided_at, expires_at "
            "FROM pending_admin_requests WHERE request_id=? AND desktop_session=?",
            (task_ref, int(desktop_session)),
        ).fetchone()
        matched_items: list[dict[str, Any]] = []
        if row is not None:
            state = str(row["state"] or "stale")
            if state == "pending" and float(row["expires_at"] or 0.0) <= now:
                state = "expired"
            sort_ts = float(row["decided_at"] or row["created_at"] or 0.0)
            matched_items.append(_format_row(
                kind=str(row["kind"] or "policy"),
                request_id=str(row["request_id"]),
                title=_KIND_LABELS.get(str(row["kind"] or ""), "管理审批"),
                summary="",
                outcome=state,
                project_id=str(row["project_id"] or ""),
                desktop_session=int(row["desktop_session"] or 0),
                roles=[],
                meta={"request_id": str(row["request_id"])},
                created_at=float(row["created_at"]) if row["created_at"] is not None else None,
                decided_at=float(row["decided_at"]) if row["decided_at"] is not None else None,
                sort_ts=sort_ts,
                high_detail=False,
            ))
        return {"ok": True, "items": matched_items, "total": len(matched_items), "highDetail": False}

    items: dict[tuple[str, str], dict[str, Any]] = {}
    if _has_table(conn, "approval_decision_history"):
        sql = (
            "SELECT kind, request_id, project_id, desktop_session, title, summary, outcome, "
            "roles_json, meta_json, created_at, decided_at, sort_ts FROM approval_decision_history"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if not high_detail:
            clauses.append("project_id = ? AND project_id <> '' AND kind IN ('task','accept')")
            params.append(project_id)
            if desktop_session is not None:
                clauses.append("desktop_session = ?")
                params.append(int(desktop_session))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        for row in conn.execute(sql, params).fetchall():
            try:
                roles = json.loads(row["roles_json"] or "[]")
            except (ValueError, TypeError):
                roles = []
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (ValueError, TypeError):
                meta = {}
            key = (str(row["kind"]), str(row["request_id"]))
            items[key] = _format_row(
                kind=key[0],
                request_id=key[1],
                title=str(row["title"] or ""),
                summary=str(row["summary"] or ""),
                outcome=str(row["outcome"] or "stale"),
                project_id=str(row["project_id"] or ""),
                desktop_session=int(row["desktop_session"] or 0),
                roles=roles if isinstance(roles, list) else [],
                meta=meta if isinstance(meta, dict) else {},
                created_at=float(row["created_at"]) if row["created_at"] is not None else None,
                decided_at=float(row["decided_at"]) if row["decided_at"] is not None else None,
                sort_ts=float(row["sort_ts"] or 0.0),
                high_detail=high_detail,
            )

    _merge_legacy_records(
        conn,
        items,
        now=now,
        high_detail=high_detail,
        filter_project_id=None if high_detail else project_id,
        filter_session=None if high_detail else desktop_session,
    )

    if high_detail and _has_table(conn, "pending_admin_requests"):
        expired = conn.execute(
            "SELECT request_id,kind,desktop_session,created_at,expires_at FROM pending_admin_requests "
            "WHERE state='pending' AND expires_at<=?", (now,),
        )
        for request_id, kind, session, created_at, expires_at in expired:
            items.setdefault((kind, request_id), _format_row(
                kind=kind, request_id=request_id, title=_KIND_LABELS.get(kind, kind),
                summary="超过确认期限", outcome="expired", project_id="", desktop_session=session,
                roles=[], meta={"request_id": request_id}, created_at=float(created_at),
                decided_at=None, sort_ts=float(expires_at), high_detail=True,
            ))
    if task_ref is not None:
        from .snapshot import _public_ref

        allowed = set()
        if _has_table(conn, "shared_task_drafts"):
            has_history = _has_table(conn, "approval_decision_history")
            rows = conn.execute(
                "SELECT request_id,task_id,state,card_json FROM shared_task_drafts WHERE desktop_session=?",
                (desktop_session,),
            ).fetchall()
            for start_id, task_id, state, raw in rows:
                if task_ref != start_id and (not task_id or task_ref != _public_ref("TASK", task_id)):
                    continue
                history = None
                if state == "stale" and has_history:
                    history = conn.execute(
                        "SELECT project_id FROM approval_decision_history WHERE kind='task' "
                        "AND request_id=? AND desktop_session=? AND outcome='stale'", (start_id, desktop_session),
                    ).fetchone()
                if history:
                    draft_project = history[0]
                else:
                    try:
                        draft_project = json.loads(raw).get("draft", {}).get("projectId") or "proj-default"
                    except (AttributeError, TypeError, ValueError):
                        continue
                if draft_project != project_id:
                    continue
                allowed.add(("task", start_id))
                if task_id and _has_table(conn, "final_acceptance_approvals"):
                    allowed.update(("accept", row[0]) for row in conn.execute(
                        "SELECT request_id FROM final_acceptance_approvals WHERE task_id=?", (task_id,),
                    ))
        items = {key: item for key, item in items.items() if key in allowed}
    ordered = [item for item in items.values() if _outcome_matches(item["outcome"], filt)]
    ordered.sort(key=lambda it: (-float(it["sort_ts"]), it["kind"], it["request_id"]))
    truncated = len(ordered) > bounded_limit
    return {
        "ok": True,
        "items": ordered[:bounded_limit],
        "total": len(ordered),
        "truncated": truncated,
    }


def query_history_readonly(
    db_path: str,
    *,
    high_detail: bool,
    limit: int = DEFAULT_HISTORY_LIMIT,
    outcome: str = "all",
    project_id: str | None = None,
    desktop_session: int | None = None,
) -> dict[str, Any]:
    """Read-only history query opening SQLite mode=ro + query_only=ON (zero DDL, zero locks)."""
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        res = query_history_with_conn(
            conn,
            high_detail=high_detail,
            limit=limit,
            outcome=outcome,
            project_id=project_id,
            desktop_session=desktop_session,
        )
        conn.execute("COMMIT")
        return res
    finally:
        conn.close()


def make_admin_card(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Build a High IL confirmation card dict compatible with validated_pending_cards."""
    target = json.loads(row["target_json"] or "{}")
    kind = str(row["kind"])
    kind_label = _KIND_LABELS.get(kind, kind)
    base = {
        "requestId": str(row["request_id"]),
        "host": "teamup-coordinator",
        "sessionDigest": mask_session_id(f"sess-{row['desktop_session']}"),
        "tool": kind,
        "taskId": str(row["project_id"] or "global"),
        "attempt": 1,
        "bindingGeneration": str(row["binding_generation"]),
        "argsSha": str(row["payload_sha256"]),
        "expiresAt": float(row["expires_at"]),
        "deploymentId": str(row["deployment_id"]),
        "ledgerId": str(row["ledger_id"]),
        "controlGeneration": int(row["control_generation"]),
        "adminRequest": {
            "kind": kind,
            "kindLabel": kind_label,
            "projectId": str(row["project_id"]),
            "target": target,
            "digest": str(row["digest"]),
            "state": "pending",
        },
        "artifacts": [],
    }
    base["displayedDigest"] = hashlib.sha256(canonical_json(base).encode("utf-8")).hexdigest()
    return base
