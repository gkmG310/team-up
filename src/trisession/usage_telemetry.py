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
ROLES = frozenset({"", "codex", "antigravity", "dsh", "kimicode", "opencode", "kimiwork", "rules", "custom"})
MONITORED_HOSTS: tuple[str, ...] = ("codex", "antigravity", "dsh", "kimicode", "opencode", "kimiwork")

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
            meta_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_events_ts ON telemetry_events(ts_ms)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telemetry_events_cat_act ON telemetry_events(category, action)"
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
    strict: bool = True,
) -> int:
    """Validate and insert a single PII-free usage telemetry event."""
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
    mode_clean = _clean_token(mode, default="", max_len=32).lower()
    reason_clean = _clean_token(reason_code, default="", max_len=64)

    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)) or not math.isfinite(duration_ms):
        raise ValueError("invalid_telemetry_duration")
    dur_val = max(0, min(3_600_000, int(round(duration_ms))))

    safe_meta = sanitize_meta(meta, strict=strict)
    ts_val = int(ts_ms) if isinstance(ts_ms, int) and ts_ms > 0 else int(time.time() * 1000)

    ensure_schema(conn)
    cur = conn.execute(
        """
        INSERT INTO telemetry_events (
            ts_ms, session_id, project_id, task_id, category, action,
            role, mode, outcome, reason_code, duration_ms, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        ),
    )
    _prune_table(conn, "telemetry_events", MAX_EVENTS)
    return int(cur.lastrowid or 0)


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
               role, mode, outcome, reason_code, duration_ms, meta_json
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

    discuss_count = 0
    discuss_ready_count = 0
    draft_propose_count = 0
    approval_committed_count = 0
    handback_returned_count = 0
    bakeoff_or_review_count = 0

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

    for row in rows:
        _ts, _sess, _proj, task_id, category, action, role, _mode, outcome, reason_code, duration_ms, meta_raw = row
        try:
            meta = json.loads(meta_raw) if meta_raw else {}
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}

        if category == "lead" and action in ("discuss", "plan"):
            lead_total += 1
            if duration_ms > 0:
                lead_latencies.append(int(duration_ms))
            if outcome == "timeout":
                lead_timeouts += 1
            if action == "discuss":
                discuss_count += 1
                if meta.get("readyToDispatch") is True:
                    discuss_ready_count += 1
        elif category == "draft" and action in ("propose", "submit"):
            if outcome == "ok":
                draft_propose_count += 1
        elif category == "draft" and action == "committed":
            approval_committed_count += 1
        elif category in ("ops", "session") and action == "worker_handback":
            if outcome == "ok":
                handback_returned_count += 1
        elif category in ("bakeoff", "review") and action in ("summary", "run"):
            if outcome == "ok":
                bakeoff_or_review_count += 1

        if category == "verify" or reason_code in ("verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid"):
            if outcome == "ok":
                verify_passed += 1
            elif outcome in ("blocked", "error", "timeout") or reason_code.startswith("verify_hook"):
                verify_failed += 1

        prefix_sha = meta.get("prefixSha256")
        if isinstance(prefix_sha, str) and prefix_sha:
            key = task_id or "_global"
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

    # Compute prefix stability: across tasks with >=2 turns carrying prefixSha256, what fraction stayed equal to prior turn
    prefix_transitions = 0
    prefix_matches = 0
    for seq in prefixes_by_task.values():
        for prev, cur in zip(seq, seq[1:]):
            prefix_transitions += 1
            if prev == cur:
                prefix_matches += 1
    prefix_stability = round(prefix_matches / prefix_transitions, 4) if prefix_transitions > 0 else 1.0
    session_reuse_rate = round(session_reuse_hits / session_reuse_checks, 4) if session_reuse_checks > 0 else 0.0

    dispatch_conversion = round(min(1.0, draft_propose_count / discuss_count), 4) if discuss_count > 0 else 0.0
    handback_completion = (
        round(min(1.0, handback_returned_count / max(1, approval_committed_count or draft_propose_count)), 4)
        if (approval_committed_count > 0 or draft_propose_count > 0)
        else 0.0
    )
    verify_total = verify_passed + verify_failed
    verify_pass_rate = round(verify_passed / verify_total, 4) if verify_total > 0 else 1.0

    kpis = {
        "totalEvents": len(rows),
        "totalSnapshots": len(snap_rows),
        "discussCount": discuss_count,
        "discussReadyCount": discuss_ready_count,
        "draftProposeCount": draft_propose_count,
        "approvalCommittedCount": approval_committed_count,
        "handbackReturnedCount": handback_returned_count,
        "bakeoffOrReviewCount": bakeoff_or_review_count,
        "dispatchConversionRate": dispatch_conversion,
        "handbackCompletionRate": handback_completion,
        "verifyPassedCount": verify_passed,
        "verifyFailedCount": verify_failed,
        "verifyPassRate": verify_pass_rate,
        "prefixStabilityRate": prefix_stability,
        "sessionReuseRate": session_reuse_rate,
        "leadLatencyP50Ms": _percentile(lead_latencies, 50),
        "leadLatencyP95Ms": _percentile(lead_latencies, 95),
        "leadTimeoutCount": lead_timeouts,
    }

    base_funnel = max(1, discuss_count or draft_propose_count or 1)
    funnel = [
        {
            "key": "discuss_started",
            "label": "方案讨论",
            "count": discuss_count,
            "pct": 100 if discuss_count > 0 else 0,
        },
        {
            "key": "draft_proposed",
            "label": "提交草案",
            "count": draft_propose_count,
            "pct": round(min(100, (draft_propose_count / base_funnel) * 100)),
        },
        {
            "key": "approval_committed",
            "label": "High IL 批准",
            "count": approval_committed_count,
            "pct": round(min(100, (approval_committed_count / base_funnel) * 100)),
        },
        {
            "key": "handback_returned",
            "label": "成员交回",
            "count": handback_returned_count,
            "pct": round(min(100, (handback_returned_count / base_funnel) * 100)),
        },
        {
            "key": "bakeoff_or_review_done",
            "label": "比稿/审查汇总",
            "count": bakeoff_or_review_count,
            "pct": round(min(100, (bakeoff_or_review_count / base_funnel) * 100)),
        },
    ]

    breakpoints: list[dict[str, str]] = []
    if discuss_count >= 3 and dispatch_conversion < 0.45:
        breakpoints.append({
            "severity": "high",
            "code": "discuss_abandon_high",
            "title": "讨论后未转化为正式派工",
            "metric": f"{draft_propose_count}/{discuss_count} ({round(dispatch_conversion * 100)}%)",
            "recommendation": "检查主控收敛提示是否清晰，减少来回澄清轮次或更快给出可直接派工草案。",
        })
    if verify_total >= 1 and (verify_failed >= 2 or verify_pass_rate < 0.85):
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
    if prefix_transitions >= 3 and prefix_stability < 0.60:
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
    }


def render_breakpoint_report_md(summary: dict[str, Any]) -> str:
    """Render analytics summary as concise copy-ready Markdown."""
    k = summary.get("kpis") or {}
    lines = [
        f"# Team up 使用断点分析报告（近 {summary.get('windowHours', 168)} 小时）",
        "",
        f"- 生成时间：`{summary.get('generatedAt', '')}`",
        f"- 讨论 → 派工转化率：**{round(float(k.get('dispatchConversionRate', 0)) * 100)}%**（{k.get('draftProposeCount', 0)}/{k.get('discussCount', 0)}）",
        f"- 验证门禁通过率：**{round(float(k.get('verifyPassRate', 1)) * 100)}%**（拦截 {k.get('verifyFailedCount', 0)} 次）",
        f"- 前缀稳定率 / 会话复用率：**{round(float(k.get('prefixStabilityRate', 1)) * 100)}%** / **{round(float(k.get('sessionReuseRate', 0)) * 100)}%**",
        f"- 主控响应耗时 P50 / P95：`{k.get('leadLatencyP50Ms', 0)}ms` / `{k.get('leadLatencyP95Ms', 0)}ms`",
        "",
        "## 协作漏斗",
        "",
        "| 阶段 | 次数 | 占比 |",
        "| --- | ---: | ---: |",
    ]
    for stage in summary.get("funnel") or []:
        lines.append(f"| {stage.get('label', stage.get('key'))} | {stage.get('count', 0)} | {stage.get('pct', 0)}% |")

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
