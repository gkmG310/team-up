"""Built-in collaboration templates and quota/difficulty-aware scheduler for unified MCP seven-host coordination.

Tailored for DemoApp production workflow:
- Controllers (strictly one active per task): codex, antigravity
- Product strategy & roadmap: antigravity (primary) -> codex (backup)
- Frontend design & DEMO: kimicode (primary) -> kimiwork (backup)
- Backend complex architecture: codex (primary) <-> antigravity (co-lead / quota rotation)
- Backend simple tasks (parallelizable): opencode (free unlimited, 200K ctx) + dsh ($100 sub) + zcode (backup when free quota > 0)
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

ALL_PARTICIPANTS = (
    "codex",
    "antigravity",
    "opencode",
    "dsh",
    "kimiwork",
    "kimicode",
    "zcode",
)

ALLOWED_CONTROLLERS = ("codex", "antigravity")
TIER_RANK = {"light": 1, "medium": 2, "high": 3}

DEFAULT_AGENT_PROFILES: dict[str, dict[str, Any]] = {
    "codex": {
        "model": "6.2 SOL high",
        "billing": "PRO 100 subscription",
        "specialties": ("orchestration", "product", "backend_complex", "architecture", "review"),
        "tier": "high",
        "cost_weight": 1.0,
        "unlimited_free": False,
        "context_limit": 272_000,
        "auto_wake": True,
    },
    "antigravity": {
        "model": "Gemini 4 Neon medium",
        "billing": "PRO subscription",
        "specialties": ("orchestration", "product", "backend_complex", "architecture", "coding", "review"),
        "tier": "high",
        "cost_weight": 0.75,
        "unlimited_free": False,
        "context_limit": 1_000_000,
        "auto_wake": True,
    },
    "opencode": {
        "model": "DeepSeek V4.1 Flash Max",
        "billing": "free unlimited",
        "specialties": ("backend_simple", "coding", "debugging", "testing"),
        "tier": "medium",
        "cost_weight": 0.05,
        "unlimited_free": True,
        "context_limit": 200_000,
        "auto_wake": True,
    },
    "dsh": {
        "model": "DeepSeek V4.1 Flash Max",
        "billing": "$100 subscription",
        "specialties": ("backend_simple", "coding", "debugging", "testing", "scripting"),
        "tier": "medium",
        "cost_weight": 0.45,
        "unlimited_free": False,
        "context_limit": 1_000_000,
        "auto_wake": True,
    },
    "kimicode": {
        "model": "Kimi 3.1 Pro high",
        "billing": "CNY 99 subscription",
        "specialties": ("frontend", "demo", "coding", "ui"),
        "tier": "high",
        "cost_weight": 0.6,
        "unlimited_free": False,
        "context_limit": 256_000,
        "auto_wake": False,
    },
    "kimiwork": {
        "model": "Kimi 3.1 Pro high",
        "billing": "CNY 99 subscription",
        "specialties": ("frontend", "demo", "design_handoff", "research", "docs"),
        "tier": "high",
        "cost_weight": 0.6,
        "unlimited_free": False,
        "context_limit": 256_000,
        "auto_wake": False,
    },
    "zcode": {
        "model": "free token only",
        "billing": "no subscription (backup when free quota > 0)",
        "specialties": ("backend_simple", "coding", "testing", "scripting"),
        "tier": "light",
        "cost_weight": 0.1,
        "unlimited_free": False,
        "context_limit": 128_000,
        "auto_wake": False,
    },
}


@dataclass(frozen=True)
class SlotSpec:
    slot_id: str
    task_role: str
    write_scope: str
    preferred_specialties: tuple[str, ...]
    preferred_chain: tuple[str, ...] = ()
    min_tier: str = "light"
    optional: bool = False
    allow_controller_dual_hat: bool = False


BUILTIN_TEMPLATES: dict[str, dict[str, Any]] = {
    "demoapp_full_feature": {
        "name": "SampleApp全功能研发（主控+前端+复杂/简单后端并发）",
        "description": "主控拆单与终验 + 产品/复杂框架 + 前端主力(Kimi Code优先/Work替补) + 简单后端多端并行(OpenCode免费优先+DSH+ZCode替补)",
        "control_task_role": "项目主控（任务拆解、分工协调、最终验收）",
        "slots": (
            SlotSpec("backend_complex", "后端复杂框架设计与核心实现", "scope:branch",
                     ("backend_complex", "architecture"), ("codex", "antigravity"), "high", optional=True),
            SlotSpec("frontend_main", "前端设计与 DEMO 产出", "scope:branch",
                     ("frontend", "demo"), ("kimicode", "kimiwork"), "medium"),
            SlotSpec("backend_simple_1", "后端简单任务并行落地 #1（免费优先）", "scope:branch",
                     ("backend_simple", "coding"), ("opencode", "dsh", "zcode"), "light"),
            SlotSpec("backend_simple_2", "后端简单任务并行落地 #2（大额并发）", "scope:branch",
                     ("backend_simple", "coding"), ("dsh", "opencode", "zcode"), "light", optional=True),
            SlotSpec("backend_simple_3", "后端简单任务并行落地 #3（免费额度替补）", "scope:branch",
                     ("backend_simple", "testing"), ("zcode", "dsh"), "light", optional=True),
        ),
    },
    "demoapp_low_cost_sprint": {
        "name": "SampleApp省额冲刺（保 Codex 额度专用）",
        "description": "Antigravity 主控兼产品/复杂框架，OpenCode 免费无限额度吃后端大头，DSH 并行分担，Kimi 负责前端，零消耗 Codex",
        "control_task_role": "项目主控兼复杂框架把关与终验",
        "slots": (
            SlotSpec("frontend_main", "前端设计与 DEMO 产出", "scope:branch",
                     ("frontend", "demo"), ("kimicode", "kimiwork"), "medium"),
            SlotSpec("backend_free", "后端主力开发（免费无限额度优先）", "scope:branch",
                     ("backend_simple", "coding"), ("opencode", "dsh", "zcode"), "light"),
            SlotSpec("backend_parallel", "后端并行分担与测试验证", "scope:branch",
                     ("backend_simple", "testing"), ("dsh", "zcode"), "light", optional=True),
        ),
    },
    "demoapp_product_design": {
        "name": "SampleApp产品规划与前端 DEMO",
        "description": "产品统筹规划路线图 + 前端 DEMO 产出 + 设计交接文档审核",
        "control_task_role": "项目主控与产品统筹（路线图规划与裁决）",
        "slots": (
            SlotSpec("product_backup", "产品方案复核与架构可行性评估", "scope:readonly",
                     ("product", "architecture"), ("antigravity", "codex"), "high", optional=True),
            SlotSpec("frontend_demo", "前端界面设计与可交互 DEMO 产出", "scope:branch",
                     ("frontend", "demo"), ("kimicode", "kimiwork"), "medium"),
            SlotSpec("design_handoff", "设计交接文档与口径核对", "scope:evidence",
                     ("design_handoff", "docs", "frontend"), ("kimiwork", "kimicode"), "light", optional=True),
        ),
    },
    "demoapp_backend_parallel": {
        "name": "SampleApp后端并发攻坚",
        "description": "主控定界 + 复杂框架设计 + OpenCode/DSH/Z-Code 多分支并行落地",
        "control_task_role": "项目主控、接口冻结与最终合并",
        "slots": (
            SlotSpec("backend_complex", "后端复杂框架设计与关键路径实现", "scope:branch",
                     ("backend_complex", "architecture"), ("codex", "antigravity"), "high", optional=True),
            SlotSpec("backend_fast_1", "后端子模块并行开发 #1", "scope:branch",
                     ("backend_simple", "coding"), ("opencode", "dsh", "zcode"), "light"),
            SlotSpec("backend_fast_2", "后端子模块并行开发 #2", "scope:branch",
                     ("backend_simple", "coding"), ("dsh", "opencode", "zcode"), "light", optional=True),
            SlotSpec("backend_fast_3", "后端子模块并行开发 #3（有免费额时启用）", "scope:branch",
                     ("backend_simple", "testing"), ("zcode",), "light", optional=True),
        ),
    },
    # Keep legacy generic aliases for backwards compatibility with earlier tests/CLI
    "full_delivery": {
        "name": "全流程研发交付",
        "description": "主控拆单与终验 + 并行代码实现 + 独立测试证据 + 调研/文档核对",
        "control_task_role": "主控拆单、汇总与最终验收",
        "slots": (
            SlotSpec("impl_core", "核心代码实现与自测", "scope:branch", ("backend_complex", "coding", "backend_simple"), (), "medium"),
            SlotSpec("impl_aux", "外围模块/前端实现", "scope:branch", ("frontend", "coding", "scripting"), (), "light", optional=True),
            SlotSpec("verify_evidence", "独立测试与证据核验", "scope:evidence", ("testing", "review", "docs"), (), "light"),
            SlotSpec("research_docs", "需求调研、规则与文档审查", "scope:readonly", ("research", "docs", "review"), (), "light", optional=True),
        ),
    },
    "rapid_bugfix": {
        "name": "快速排障与修复",
        "description": "主控定界与终验 + 高响应自动唤醒端定位修复 + 独立复核",
        "control_task_role": "故障定界、风险把控与终验",
        "slots": (
            SlotSpec("fix_primary", "根因定位与最小修复", "scope:branch", ("debugging", "coding", "backend_simple"), ("opencode", "dsh"), "medium"),
            SlotSpec("verify_regression", "回归验证与证据回传", "scope:evidence", ("testing", "review", "docs"), (), "light"),
        ),
    },
    "research_review": {
        "name": "多端调研与方案评审",
        "description": "主控汇总裁决 + 多端只读并行调研与交叉评审（零代码写入）",
        "control_task_role": "议题拆解、交叉汇总裁决",
        "slots": (
            SlotSpec("research_primary", "方案调研与事实核对", "scope:readonly", ("research", "docs", "design_handoff"), ("kimiwork",), "light"),
            SlotSpec("review_second", "独立视角评审与风险反例", "scope:readonly", ("review", "architecture", "testing"), (), "medium"),
            SlotSpec("evidence_pack", "证据汇总与口径检查", "scope:evidence", ("docs", "testing", "frontend"), (), "light", optional=True),
        ),
    },
}


def list_templates() -> list[dict[str, Any]]:
    return [
        {
            "id": key,
            "name": meta["name"],
            "description": meta["description"],
            "control_task_role": meta["control_task_role"],
            "slot_count": len(meta["slots"]),
        }
        for key, meta in BUILTIN_TEMPLATES.items()
    ]


def _normalize_quota_opt(raw: float | int | None, *, unlimited_free: bool = False) -> float | None:
    if unlimited_free:
        return 1.0
    if raw is None:
        return None
    val = float(raw)
    if not math.isfinite(val):
        return None
    if val <= 0.0:
        return 0.0
    if val <= 1.0:
        return val
    return min(1.0, val / 200_000.0)


def _normalize_quota(raw: float | int | None, *, unlimited_free: bool = False) -> float:
    opt = _normalize_quota_opt(raw, unlimited_free=unlimited_free)
    return 0.5 if opt is None else opt


def recommend_controller(quotas: dict[str, float | int] | None = None,
                         preferred: str = "codex",
                         low_threshold: float = 0.15,
                         available_agents: list[str] | tuple[str, ...] | None = None,
                         profiles: dict[str, dict[str, Any]] | None = None,
                         estimated_context: int = 0) -> tuple[str, str]:
    """Recommend which controller (codex or antigravity) should lead based on availability, context limit, and known quota."""
    q = {str(k).strip().lower(): v for k, v in (quotas or {}).items() if str(k).strip()}
    prof_map = dict(DEFAULT_AGENT_PROFILES)
    if profiles:
        prof_map.update(profiles)
    if available_agents is not None:
        avail_set = {str(a).strip().lower() for a in available_agents if str(a).strip()}
        candidates = [c for c in ALLOWED_CONTROLLERS if c in avail_set]
        if not candidates:
            raise ValueError("可用端列表中无合法主控（需至少包含 codex 或 antigravity）")
    else:
        candidates = list(ALLOWED_CONTROLLERS)

    # 主控同样必须遵守上下文上限（例如 300K 任务不得推荐上限 272K 的 Codex）
    if estimated_context > 0:
        ctx_ok = []
        for c in candidates:
            limit = int((prof_map.get(c) or {}).get("context_limit") or 0)
            if limit <= 0 or estimated_context <= limit:
                ctx_ok.append(c)
        if not ctx_ok:
            raise ValueError(f"无满足上下文上限（{estimated_context}）的合法主控")
        candidates = ctx_ok

    pref = preferred.strip().lower() if preferred else "codex"
    if pref not in candidates:
        pref = candidates[0]
    others = [c for c in candidates if c != pref]
    q_pref = _normalize_quota_opt(q.get(pref))

    if others:
        other = others[0]
        q_other = _normalize_quota_opt(q.get(other))
        if q_pref is not None and q_pref <= low_threshold:
            if q_other is not None and q_other > q_pref:
                return other, (
                    f"{pref} 剩余额度仅 {q_pref:.0%}（≤{low_threshold:.0%}），"
                    f"建议人工切换由 {other}（已知额度 {q_other:.0%}）暂代主控"
                )
            if q_other is None:
                return pref, (
                    f"{pref} 剩余额度较低（{q_pref:.0%}），但 {other} 额度未知，不建议自动换权"
                )

    q_label = "未知" if q_pref is None else f"{q_pref:.0%}"
    return pref, f"{pref} 担任主控（剩余额度 {q_label}）"


def _score_candidate(
    agent: str,
    profile: dict[str, Any],
    slot: SlotSpec,
    difficulty: str,
    quota_ratio: float,
) -> tuple[float, str]:
    specialties = set(profile.get("specialties") or ())
    overlap = len(specialties & set(slot.preferred_specialties))
    spec_score = (overlap / max(1, len(slot.preferred_specialties))) * 36.0

    # Preferred primary/backup chain bonus
    chain_bonus = 0.0
    if slot.preferred_chain:
        if agent in slot.preferred_chain:
            idx = slot.preferred_chain.index(agent)
            chain_bonus = max(8.0, 26.0 - idx * 8.0)
        else:
            chain_bonus = -10.0

    tier = str(profile.get("tier") or "medium")
    rank = TIER_RANK.get(tier, 2)
    min_rank = TIER_RANK.get(slot.min_tier, 1)
    cost_weight = float(profile.get("cost_weight") or 0.5)
    is_free = bool(profile.get("unlimited_free"))

    if difficulty == "high":
        tier_score = rank * 12.0 - (16.0 if rank < min_rank else 0.0)
        quota_score = quota_ratio * 24.0
        free_bonus = 10.0 if (is_free and "backend_simple" in slot.preferred_specialties) else 0.0
    elif difficulty == "low":
        tier_score = (4 - rank) * 8.0
        quota_score = quota_ratio * 28.0
        free_bonus = 22.0 if is_free else (1.0 - cost_weight) * 14.0
    else:  # medium
        tier_score = 14.0 if rank >= min_rank else 4.0
        quota_score = quota_ratio * 26.0
        free_bonus = 18.0 if is_free else (1.0 - cost_weight) * 8.0

    wake_bonus = 5.0 if profile.get("auto_wake") else 0.0
    total = round(spec_score + chain_bonus + tier_score + quota_score + free_bonus + wake_bonus, 2)
    reason = (
        f"match={overlap}/{len(slot.preferred_specialties)} tier={tier} "
        f"quota={'free-unlimited' if is_free else f'{quota_ratio:.0%}'} "
        f"auto_wake={bool(profile.get('auto_wake'))} score={total}"
    )
    return total, reason


def _is_entry_stale(entry: dict[str, Any]) -> bool:
    if bool(entry.get("stale")):
        return True
    today = datetime.now(timezone.utc).date()
    as_of = str(entry.get("as_of_date") or "").strip()
    if as_of:
        try:
            if date.fromisoformat(as_of[:10]) > today:
                return True
        except ValueError:
            return True
    exp = str(entry.get("expires_at") or "").strip()
    if not exp:
        # 缺少有效期的条目 fail-closed 视为过期，绝不永久生效
        return True
    try:
        if date.fromisoformat(exp[:10]) < today:
            return True
    except ValueError:
        return True
    return False


def load_quota_entries(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries: dict[str, dict[str, Any]] = {}
    if isinstance(data.get("entries"), dict):
        raw_map = data["entries"]
        for k, v in raw_map.items():
            key = str(k).strip().lower()
            if isinstance(v, dict) and "ratio" in v:
                try:
                    val = float(v["ratio"])
                    if not math.isfinite(val):
                        continue
                    entries[key] = {
                        "ratio": val,
                        "source": str(v.get("source") or "manual"),
                        "as_of_date": str(v.get("as_of_date") or ""),
                        "expires_at": str(v.get("expires_at") or ""),
                        "stale": _is_entry_stale(v),
                    }
                except (TypeError, ValueError):
                    continue
        return entries
    # 旧版扁平 {agent: float} 无有效期与来源，标记 stale=True 防止过期数据永久进入推荐
    for k, v in data.items():
        if str(k).startswith("_"):
            continue
        try:
            val = float(v)
            if not math.isfinite(val):
                continue
            entries[str(k).strip().lower()] = {
                "ratio": val,
                "source": "legacy-unverified",
                "as_of_date": "",
                "expires_at": "",
                "stale": True,
            }
        except (TypeError, ValueError):
            continue
    return entries


def load_quotas(path: Path, *, include_stale: bool = False) -> dict[str, float]:
    entries = load_quota_entries(path)
    out: dict[str, float] = {}
    for k, item in entries.items():
        if not include_stale and _is_entry_stale(item):
            continue
        out[k] = float(item["ratio"])
    return out


def save_quotas(
    path: Path,
    updates: dict[str, float | int],
    *,
    merge: bool = True,
    source: str = "manual",
    as_of_date: str = "",
    expires_at: str = "",
    stale: bool = False,
    ttl_days: int = 7,
) -> dict[str, float]:
    entries = load_quota_entries(path) if merge else {}
    today = datetime.now(timezone.utc).date()
    eff_as_of = as_of_date.strip() or today.isoformat()
    eff_expires = expires_at.strip() or (today + timedelta(days=max(1, int(ttl_days)))).isoformat()
    for k, v in updates.items():
        val = float(v)
        if not math.isfinite(val):
            raise ValueError(f"非法额度数值（必须为有限浮点数）：{k}={v!r}")
        key = str(k).strip().lower()
        entries[key] = {
            "ratio": val,
            "source": source,
            "as_of_date": eff_as_of,
            "expires_at": eff_expires,
            "stale": bool(stale),
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_format": "teamup-quotas-v2",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "entries": entries,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return load_quotas(path)


DEFAULT_MONITORED_BUCKETS: dict[str, dict[str, Any]] = {
    "codex": {
        "agents": ("codex",),
        "app_types": ("codex",),
        "budget_usd": 100.0,
        "label": "Codex 原生额度（PRO 100）",
    },
    "dsh": {
        "agents": ("dsh",),
        "app_types": ("dsh",),
        "budget_usd": 100.0,
        "label": "DSH（OpenCode Go $100 订阅）",
    },
    "kimi": {
        "agents": ("kimicode", "kimiwork"),
        "app_types": ("kimi", "kimicode", "kimiwork", "kimi-code", "kimi-work"),
        "budget_usd": 14.0,
        "label": "Kimi Code / Kimi Work 原生额度（¥99）",
    },
    "antigravity": {
        "agents": ("antigravity",),
        "app_types": ("antigravity", "agy"),
        "budget_usd": 20.0,
        "label": "Antigravity 原生额度（PRO）",
    },
}


def sync_quotas_from_ccswitch(
    ccswitch_db: Path,
    quotas_path: Path,
    *,
    since_date: str = "",
    budgets: dict[str, float] | None = None,
    stale_days: int = 7,
) -> dict[str, Any]:
    """Read-only sync of the 4 monitored quota buckets from cc-switch.db usage_daily_rollups.

    Never reads credential/account tables or external APIs. Leaves opencode (free) and zcode untouched.
    """
    db = Path(ccswitch_db)
    if not db.is_file():
        raise FileNotFoundError(f"cc-switch 数据库不存在：{db}")
    since = since_date.strip() or datetime.now(timezone.utc).strftime("%Y-%m-01")
    budget_map = {k: float(v["budget_usd"]) for k, v in DEFAULT_MONITORED_BUCKETS.items()}
    if budgets:
        for k, v in budgets.items():
            key = str(k).strip().lower()
            if key in budget_map and float(v) > 0:
                budget_map[key] = float(v)

    today = datetime.now(timezone.utc).date()
    today_str = today.isoformat()
    spent_by_app: dict[str, float] = {}
    reqs_by_app: dict[str, int] = {}
    date_by_app: dict[str, str] = {}
    latest_date = ""
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.execute("PRAGMA query_only=ON")
        # 仅统计 date <= today 且有真实请求/费用的有效行，防止 0 请求行或未来日期洗白过期数据
        rows = conn.execute(
            "SELECT lower(app_type), SUM(COALESCE(total_cost_usd, 0.0)), "
            "SUM(COALESCE(request_count, 0)), MAX(date) "
            "FROM usage_daily_rollups "
            "WHERE date >= ? AND date <= ? AND (COALESCE(request_count, 0) > 0 OR COALESCE(total_cost_usd, 0.0) > 0) "
            "GROUP BY lower(app_type)",
            (since, today_str),
        ).fetchall()
        for app_type, cost, reqs, max_d in rows:
            if not app_type:
                continue
            spent_by_app[str(app_type)] = float(cost or 0.0)
            reqs_by_app[str(app_type)] = int(reqs or 0)
            if max_d:
                ds = str(max_d)
                date_by_app[str(app_type)] = ds
                if ds > latest_date:
                    latest_date = ds

    entries = load_quota_entries(quotas_path)
    stale_quotas: dict[str, float] = {}
    bucket_report: dict[str, dict[str, Any]] = {}
    changed = False
    for bucket, spec in DEFAULT_MONITORED_BUCKETS.items():
        active_apps = [a for a in spec["app_types"] if reqs_by_app.get(a, 0) > 0 or spent_by_app.get(a, 0.0) > 0]
        spent = round(sum(spent_by_app.get(a, 0.0) for a in active_apps), 4)
        reqs = sum(reqs_by_app.get(a, 0) for a in active_apps)
        budget = budget_map[bucket]
        # 同桶多别名按最旧活跃别名的日期校验新鲜度，防止任一别名近期行洗白另一别名的过期消费
        b_dates = [date_by_app[a] for a in active_apps if a in date_by_app]
        b_check_date = min(b_dates) if b_dates else ""
        b_latest = max(b_dates) if b_dates else ""
        b_stale = True
        b_expires = ""
        if b_check_date:
            try:
                d_obj = date.fromisoformat(b_check_date[:10])
                delta_days = (today - d_obj).days
                b_stale = delta_days < 0 or delta_days > max(0, int(stale_days))
                b_expires = (d_obj + timedelta(days=max(0, int(stale_days)))).isoformat()
            except ValueError:
                b_stale = True
        if reqs > 0:
            rem = round(max(0.0, min(1.0, 1.0 - (spent / budget))), 4)
            for agent in spec["agents"]:
                if b_stale:
                    stale_quotas[agent] = rem
                    # 过期数据不覆盖已有未过期人工/有效额度；仅当无有效条目时记录为 stale=True
                    existing = entries.get(agent)
                    if not existing or _is_entry_stale(existing):
                        entries[agent] = {
                            "ratio": rem,
                            "source": "cc-switch-cost-estimate",
                            "as_of_date": b_latest,
                            "expires_at": b_expires,
                            "stale": True,
                        }
                        changed = True
                else:
                    # 保护高优先级未过期的 manual / native 额度，不被 cc-switch 费用估算覆盖
                    existing = entries.get(agent)
                    if (existing and not _is_entry_stale(existing)
                            and str(existing.get("source") or "") in ("manual", "native")):
                        continue
                    entries[agent] = {
                        "ratio": rem,
                        "source": "cc-switch-cost-estimate",
                        "as_of_date": b_latest,
                        "expires_at": b_expires,
                        "stale": False,
                    }
                    changed = True
            bucket_report[bucket] = {
                "label": spec["label"],
                "synced": not b_stale,
                "stale": b_stale,
                "latest_date": b_latest or None,
                "expires_at": b_expires or None,
                "requests": reqs,
                "spent_usd": spent,
                "budget_usd": budget,
                "remaining_ratio": rem,
            }
        else:
            valid_vals = [
                entries[a]["ratio"]
                for a in spec["agents"]
                if a in entries and not _is_entry_stale(entries[a])
            ]
            bucket_report[bucket] = {
                "label": spec["label"],
                "synced": False,
                "stale": False,
                "latest_date": None,
                "expires_at": None,
                "requests": 0,
                "spent_usd": 0.0,
                "budget_usd": budget,
                "remaining_ratio": valid_vals[0] if valid_vals else None,
            }

    if changed:
        quotas_path.parent.mkdir(parents=True, exist_ok=True)
        quotas_path.write_text(
            json.dumps(
                {
                    "_format": "teamup-quotas-v2",
                    "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "entries": entries,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
    saved = load_quotas(quotas_path, include_stale=False)
    stale = True
    age_days: int | None = None
    if latest_date:
        try:
            d = date.fromisoformat(latest_date[:10])
            delta_top = (today - d).days
            age_days = delta_top
            stale = delta_top < 0 or delta_top > max(0, int(stale_days))
        except ValueError:
            stale = True
    return {
        "source_db": str(db),
        "since_date": since,
        "latest_rollup_date": latest_date or None,
        "age_days": age_days,
        "stale": stale,
        "advisory_only": True,
        "disclaimer": "基于 cc-switch 费用预算估算，非宿主原生剩余额度，仅作人工建议，过期条目不参与推荐且不可用于自动换权",
        "buckets": bucket_report,
        "quotas": saved,
        "stale_quotas": stale_quotas,
    }


def probe_presence(endpoints: dict[str, str], *, timeout: float = 1.5) -> dict[str, dict[str, Any]]:
    """Read-only local /health presence check for host bridges before dispatch."""
    results: dict[str, dict[str, Any]] = {}
    for agent, url in (endpoints or {}).items():
        key = str(agent).strip().lower()
        target = str(url or "").strip()
        if not key or not target:
            continue
        start = time.monotonic()
        try:
            req = Request(target, method="GET")
            with urlopen(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                latency = int((time.monotonic() - start) * 1000)
                results[key] = {"online": 200 <= status < 300, "status": status, "latency_ms": latency, "error": ""}
        except (URLError, OSError, ValueError) as exc:
            latency = int((time.monotonic() - start) * 1000)
            results[key] = {"online": False, "status": None, "latency_ms": latency, "error": str(exc)}
    return results


def schedule_plan(
    template_name: str,
    *,
    control_role: str = "auto",
    difficulty: str = "medium",
    quotas: dict[str, float | int] | None = None,
    available_agents: list[str] | tuple[str, ...] | None = None,
    profiles: dict[str, dict[str, Any]] | None = None,
    min_quota_ratio: float = 0.10,
    estimated_context: int = 0,
) -> dict[str, Any]:
    """Generate a ready-to-use trisession plan based on template, control_role, difficulty, and token quotas."""
    if template_name not in BUILTIN_TEMPLATES:
        raise ValueError(f"未知分工模板：{template_name}（可选：{', '.join(BUILTIN_TEMPLATES)}）")
    if difficulty not in ("low", "medium", "high"):
        raise ValueError(f"未知任务难度：{difficulty}（可选：low/medium/high）")

    prof_map = dict(DEFAULT_AGENT_PROFILES)
    if profiles:
        prof_map.update(profiles)
    quota_map = {str(k).strip().lower(): v for k, v in (quotas or {}).items() if str(k).strip()}

    warnings: list[str] = []
    controller_blocked = False
    if str(control_role or "auto").strip().lower() == "auto":
        try:
            controller, ctrl_reason = recommend_controller(
                quota_map,
                available_agents=available_agents,
                profiles=prof_map,
                estimated_context=estimated_context,
            )
        except ValueError as exc:
            controller = "codex"
            ctrl_reason = str(exc)
            controller_blocked = True
            warnings.append(str(exc))
    else:
        controller = str(control_role).strip().lower()
        if controller not in ALLOWED_CONTROLLERS:
            raise ValueError(f"非法主控角色：{controller}（仅允许：{', '.join(ALLOWED_CONTROLLERS)}）")
        if available_agents is not None and controller not in {str(a).strip().lower() for a in available_agents}:
            raise ValueError(f"指定主控 {controller} 不在可用端列表 available_agents 中")
        ctrl_ctx = int((prof_map.get(controller) or {}).get("context_limit") or 0)
        if estimated_context > 0 and ctrl_ctx > 0 and estimated_context > ctrl_ctx:
            controller_blocked = True
            warnings.append(f"指定主控 {controller} 上下文上限 {ctrl_ctx} 小于任务需求 {estimated_context}")
        q_ctrl = _normalize_quota_opt(quota_map.get(controller))
        q_label = "未知" if q_ctrl is None else f"{q_ctrl:.0%}"
        ctrl_reason = f"designated control_role (quota={q_label})"
        if q_ctrl is None:
            warnings.append(f"主控 {controller} 额度未知，请人工确认")

    pool = list(available_agents) if available_agents is not None else list(prof_map.keys())
    eligible: list[str] = []
    skipped: list[dict[str, Any]] = []
    unknown_quota_agents: list[str] = []

    for agent in pool:
        key = str(agent).strip().lower()
        if not key or key == controller:
            continue
        prof = prof_map.get(key) or {"specialties": ("coding",), "tier": "medium", "cost_weight": 0.6, "auto_wake": False}
        prof_map[key] = prof
        is_free = bool(prof.get("unlimited_free"))
        # zcode defaults to 0 quota unless caller explicitly provides free quota > 0
        raw_q = quota_map.get(key, 0.0 if key == "zcode" else None)
        q_opt = _normalize_quota_opt(raw_q, unlimited_free=is_free)
        if not is_free and q_opt is None:
            unknown_quota_agents.append(key)
        elif not is_free and q_opt < min_quota_ratio:
            skipped.append({"agent": key, "reason": f"remaining_quota_below_threshold ({q_opt:.0%} < {min_quota_ratio:.0%})"})
            continue
        ctx_limit = int(prof.get("context_limit") or 0)
        if estimated_context > 0 and ctx_limit > 0 and estimated_context > ctx_limit:
            skipped.append({"agent": key, "reason": f"context_exceeds_limit ({estimated_context} > {ctx_limit})"})
            continue
        eligible.append(key)
    if unknown_quota_agents:
        warnings.append(f"以下候选端额度未知（已按保守权重排布，不作为自动换权依据）：{', '.join(unknown_quota_agents)}")

    template = BUILTIN_TEMPLATES[template_name]
    plan: list[dict[str, str]] = [
        {
            "participant": controller,
            "session": controller,
            "harness": controller,
            "task_role": template["control_task_role"],
            "write_scope": "scope:merge",
        }
    ]
    assignments: list[dict[str, Any]] = [
        {
            "slot": "controller",
            "participant": controller,
            "write_scope": "scope:merge",
            "task_role": template["control_task_role"],
            "reason": ctrl_reason,
        }
    ]
    unfilled: list[str] = []
    remaining = list(eligible)

    for slot in template["slots"]:
        if not remaining:
            if not slot.optional:
                unfilled.append(slot.slot_id)
            continue
        scored = []
        for agent in remaining:
            prof = prof_map[agent]
            specs = set(prof.get("specialties") or ())
            # 若槽位声明了首选链，候选必须命中首选链或具备至少一项所需专长，禁止把前端槽强塞给纯后端端
            if slot.preferred_chain:
                if agent not in slot.preferred_chain and not (specs & set(slot.preferred_specialties)):
                    continue
            is_free = bool(prof.get("unlimited_free"))
            raw_q = quota_map.get(agent, 0.0 if agent == "zcode" else None)
            q = _normalize_quota(raw_q, unlimited_free=is_free)
            score, reason = _score_candidate(agent, prof, slot, difficulty, q)
            scored.append((score, agent, reason))
        if not scored:
            if not slot.optional:
                unfilled.append(slot.slot_id)
                warnings.append(f"必填槽位 {slot.slot_id} 无具备匹配能力的可用端")
            continue
        scored.sort(key=lambda item: (-item[0], item[1]))
        best_score, chosen, reason = scored[0]
        if slot.optional and slot.preferred_chain and chosen not in slot.preferred_chain:
            continue
        remaining.remove(chosen)
        plan.append(
            {
                "participant": chosen,
                "session": chosen,
                "harness": chosen,
                "task_role": slot.task_role,
                "write_scope": slot.write_scope,
            }
        )
        assignments.append(
            {
                "slot": slot.slot_id,
                "participant": chosen,
                "write_scope": slot.write_scope,
                "task_role": slot.task_role,
                "reason": reason,
            }
        )

    return {
        "template": template_name,
        "template_name": template["name"],
        "control_role": controller,
        "final_acceptor": "codex",
        "advisory_only": True,
        "blocked": bool(unfilled or controller_blocked),
        "difficulty": difficulty,
        "plan": plan,
        "assignments": assignments,
        "skipped": skipped,
        "unknown_quota_agents": unknown_quota_agents,
        "unfilled_required_slots": unfilled,
        "warnings": warnings,
    }
