"""Quota-aware local lead task planner and multi-turn router (BE-07).

Uses bound local controller planners (Codex preferred, Antigravity fallback,
deterministic rule planner fallback + timeout guard) without any external paid
LLM API keys. Respects quota_telemetry thresholds, switches exhausted/high-
context workers to healthy peer roles, builds 5-section handoffs matching
orchestration_primitives.handoff, and preserves unmentioned/pinned subtasks
across multi-turn edits.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import copy
from datetime import date
import hashlib
import inspect
import math
import re
import threading
import time
from typing import Any

from . import orchestration_primitives, quota_telemetry

ROLES: tuple[str, ...] = (
    "codex",
    "antigravity",
    "opencode",
    "kimicode",
    "kimiwork",
    "dsh",
)
CONTROLLERS: tuple[str, ...] = ("codex", "antigravity")
BACKEND_POOL: tuple[str, ...] = ("dsh", "opencode", "codex")
FRONTEND_POOL: tuple[str, ...] = ("kimicode", "kimiwork")

LOW_REMAINING_THRESHOLD = 0.15
HIGH_CONTEXT_THRESHOLD = 0.85
DEFAULT_TIMEOUT_SEC = 3.0

_ROLE_MENTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "codex": re.compile(r"(?<![A-Za-z0-9_])codex(?![A-Za-z0-9_])", re.IGNORECASE),
    "antigravity": re.compile(
        r"(?<![A-Za-z0-9_])(antigravity|agy)(?![A-Za-z0-9_])", re.IGNORECASE
    ),
    "opencode": re.compile(
        r"(?<![A-Za-z0-9_])open[\s_-]?code(?![A-Za-z0-9_])", re.IGNORECASE
    ),
    "kimicode": re.compile(
        r"(?<![A-Za-z0-9_])kimi[\s_-]?code(?![A-Za-z0-9_])", re.IGNORECASE
    ),
    "kimiwork": re.compile(
        r"(?<![A-Za-z0-9_])kimi[\s_-]?work(?![A-Za-z0-9_])", re.IGNORECASE
    ),
    "dsh": re.compile(r"(?<![A-Za-z0-9_])dsh(?![A-Za-z0-9_])", re.IGNORECASE),
}

_FRONTEND_HINTS = (
    "前端", "界面", "样式", "布局", "工作台", "看板", "文案", "设计",
    "css", "html", "ui", "ux", "demo", "workbench", "frontend", "styles",
)
_BACKEND_HINTS = (
    "后端", "接口", "数据库", "脚本", "桥接", "路由", "测试", "服务", "总线",
    "api", "sqlite", "python", "backend", "server", "cli", "bridge", "test",
)
_REVIEW_HINTS = ("审查", "验收", "评审", "复核", "review", "audit")
_DESIGN_DOCS_HINTS = ("文案", "设计", "交接", "规范", "qa", "checklist", "docs")
_FREE_BACKEND_HINTS = ("单测", "测试", "模块", "crud", "endpoint", "接口", "test")
_SCRIPT_BACKEND_HINTS = ("脚本", "桥接", "无头", "适配", "采集", "路由", "bridge", "script")
_COMPLEX_ARCH_HINTS = ("架构", "协议", "安全", "合并", "终验", "architecture", "security")


def _valid_ratio(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        return None
    return round(num, 4)


def _project_quotas(
    quotas: Mapping[str, Any] | None, *, today: date | None = None
) -> dict[str, dict[str, Any]]:
    if quotas is None:
        return {}
    if not isinstance(quotas, Mapping):
        raise TypeError("quotas must be a mapping or None")
    if quotas.get("_format") == "teamup-quotas-v2":
        return quota_telemetry.project_quota(dict(quotas), today=today)

    projected: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        raw = quotas.get(role)
        if not isinstance(raw, Mapping):
            continue
        item: dict[str, Any] = {}
        if isinstance(raw.get("source"), str) and raw["source"]:
            item["source"] = raw["source"]
        for key in (
            "remainingRatio",
            "contextRatio",
            "cacheHitRatio",
            "fiveHourRatio",
            "weeklyRatio",
        ):
            val = _valid_ratio(raw.get(key))
            if val is not None:
                item[key] = val
        # Also tolerate raw snake_case keys if passed directly in a light dict
        if "remainingRatio" not in item:
            val = _valid_ratio(raw.get("ratio"))
            if val is not None:
                item["remainingRatio"] = val
        if "contextRatio" not in item:
            val = _valid_ratio(raw.get("context_ratio"))
            if val is not None:
                item["contextRatio"] = val
        if item:
            projected[role] = item
    return projected


def _assess_role_quota(
    role: str, projected: Mapping[str, Mapping[str, Any]]
) -> tuple[bool, str]:
    metrics = projected.get(role)
    if not isinstance(metrics, Mapping):
        return True, ""
    reasons: list[str] = []
    rem = _valid_ratio(metrics.get("remainingRatio"))
    if rem is not None and rem < LOW_REMAINING_THRESHOLD:
        reasons.append(f"remainingRatio={rem:.2f} < {LOW_REMAINING_THRESHOLD:.2f}")
    ctx = _valid_ratio(metrics.get("contextRatio"))
    if ctx is not None and ctx > HIGH_CONTEXT_THRESHOLD:
        reasons.append(f"contextRatio={ctx:.2f} > {HIGH_CONTEXT_THRESHOLD:.2f}")
    if reasons:
        return False, "配额/上下文告警：" + "，".join(reasons)
    return True, ""


def _peer_pool_for(role: str) -> tuple[str, ...]:
    if role in BACKEND_POOL:
        return BACKEND_POOL
    if role in FRONTEND_POOL:
        return FRONTEND_POOL
    if role == "antigravity":
        return ("antigravity", "codex")
    return ()


def _select_healthy_peer(
    role: str,
    projected: Mapping[str, Mapping[str, Any]],
    *,
    used_roles: set[str],
) -> str | None:
    pool = _peer_pool_for(role)
    if not pool:
        return None
    candidates: list[tuple[int, int, int, str]] = []
    for idx, peer in enumerate(pool):
        if peer == role:
            continue
        healthy, _ = _assess_role_quota(peer, projected)
        if not healthy:
            continue
        has_known_quota = 0 if peer in projected else 1
        already_used = 1 if peer in used_roles else 0
        candidates.append((already_used, has_known_quota, idx, peer))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][3]


def _detect_mentioned_roles(prompt: str) -> set[str]:
    found: set[str] = set()
    for role, pattern in _ROLE_MENTION_PATTERNS.items():
        if pattern.search(prompt):
            found.add(role)
    return found


def _derive_task_ref(prompt: str, previous_plan: Mapping[str, Any] | None) -> str:
    if isinstance(previous_plan, Mapping):
        for sub in previous_plan.get("subtasks") or ():
            if isinstance(sub, Mapping):
                ho = sub.get("handoff")
                if isinstance(ho, Mapping):
                    ref = ho.get("taskRef")
                    if isinstance(ref, str) and re.fullmatch(r"TASK-[A-F0-9]{8}", ref):
                        return ref
    digest = hashlib.sha256(prompt.strip().encode("utf-8")).hexdigest()[:8].upper()
    return f"TASK-{digest}"


def _derive_title(prompt: str) -> str:
    for line in prompt.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:60] + ("…" if len(cleaned) > 60 else "")
    return "未命名协作任务"


def _infer_scope(prompt: str) -> str:
    lower = prompt.casefold()
    has_fe = any(tok in lower for tok in _FRONTEND_HINTS)
    has_be = any(tok in lower for tok in _BACKEND_HINTS)
    has_rev = any(tok in lower for tok in _REVIEW_HINTS)
    if has_fe and has_be:
        return "fullstack"
    if has_fe:
        return "frontend"
    if has_be:
        return "backend"
    if has_rev:
        return "review"
    return "fullstack"


def _default_deliverable_for(role: str, prompt: str, title: str) -> str:
    summary = prompt.strip().replace("\r\n", " ").replace("\n", " ")
    if len(summary) > 120:
        summary = summary[:117] + "..."
    role_focus = {
        "codex": "负责接口定界、架构安全审查与最终合并把关",
        "antigravity": "负责方案统筹、跨端协调与验收把关",
        "opencode": "负责后端模块实现与单元测试验证",
        "dsh": "负责后端核心逻辑/脚本集成与联调验证",
        "kimicode": "负责前端交互组件开发与真接口联调",
        "kimiwork": "负责前端视觉样式、状态文案与边界 QA 清单",
    }
    focus = role_focus.get(role, "负责对应分支任务交付")
    return f"{focus}（任务：{title}；需求摘要：{summary}）"


def _build_handoff(
    task_ref: str,
    role: str,
    deliverable: str,
    *,
    scope: str,
    switched_from: str | None = None,
    quota_note: str = "",
    files: list[str] | None = None,
    progress: list[str] | None = None,
    constraints: list[str] | None = None,
    decisions: list[str] | None = None,
) -> dict[str, Any]:
    # Build canonical 5-section scaffold via orchestration_primitives.handoff.
    scaffold_snapshot = {
        "task": {"id": task_ref},
        "approvalPolicy": "auto",
        "agents": [
            {
                "id": role,
                "activity": {"state": "pending-receipt"},
                "assignment": {},
                "receipts": [],
            }
        ],
    }
    packet = orchestration_primitives.handoff(scaffold_snapshot, role)

    section_overrides: dict[str, list[str]] = {
        "goal": [f"[{task_ref}] {role} 交付目标：{deliverable}"],
        "files": list(files) if files else ["待领单后在受权工作树内确认具体目标文件"],
        "progress": list(progress)
        if progress
        else [f"已由主控完成拆单（范围：{scope}），等待 {role} 领单执行"],
        "constraints": list(constraints)
        if constraints
        else [
            "仅在本次已授权工作树与写域内执行。",
            "严禁直接绕过 High IL 物理确认窗或外发凭据。",
        ],
        "decisions": list(decisions)
        if decisions
        else [
            f"任务范围锁定为 {scope}；起跑与终验由本机 High IL 确认。",
        ],
    }
    if switched_from:
        section_overrides["decisions"].append(
            f"配额感知切换：{switched_from} -> {role}（{quota_note}）。"
        )

    for section in packet["sections"]:
        key = section["key"]
        if key in section_overrides and section_overrides[key]:
            section["items"] = section_overrides[key]
    return packet


def _rule_plan(prompt: str, context: Mapping[str, Any]) -> dict[str, Any]:
    title = _derive_title(prompt)
    scope = _infer_scope(prompt)
    lower = prompt.casefold()

    target_roles = context.get("target_roles") or set()
    mentioned = context.get("mentioned_roles") or set()

    chosen_roles: list[str] = []
    if target_roles:
        chosen_roles = [r for r in ROLES if r in target_roles]
    elif mentioned:
        chosen_roles = [r for r in ROLES if r in mentioned]
    else:
        if scope in ("backend", "fullstack"):
            if any(tok in lower for tok in _SCRIPT_BACKEND_HINTS):
                chosen_roles.append("dsh")
            if any(tok in lower for tok in _FREE_BACKEND_HINTS) or "dsh" not in chosen_roles:
                chosen_roles.append("opencode")
            if any(tok in lower for tok in _COMPLEX_ARCH_HINTS):
                chosen_roles.append("codex")
        if scope in ("frontend", "fullstack"):
            if any(tok in lower for tok in _DESIGN_DOCS_HINTS):
                chosen_roles.append("kimiwork")
            if "kimicode" not in chosen_roles:
                chosen_roles.append("kimicode")
        if scope == "review":
            chosen_roles.extend(["codex", "antigravity"])

    if not chosen_roles:
        chosen_roles = ["dsh", "kimicode"]

    # Deduplicate while preserving deterministic order
    deduped: list[str] = []
    for r in chosen_roles:
        if r in ROLES and r not in deduped:
            deduped.append(r)

    subtasks = [
        {
            "role": role,
            "deliverable": _default_deliverable_for(role, prompt, title),
        }
        for role in deduped
    ]
    return {
        "thinkingSummary": f"规则主控拆单完成（范围：{scope}，候选角色：{', '.join(deduped)}）。",
        "title": title,
        "scope": scope,
        "plannerUsed": "rules",
        "subtasks": subtasks,
    }


def _run_codex_controller(
    prompt: str, context: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Hook for local bound Codex controller runner (no external paid API keys)."""
    return None


def _run_antigravity_controller(
    prompt: str, context: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Hook for local bound Antigravity controller runner (no external paid API keys)."""
    return None


def _accepts_two_positional_args(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    positional = 0
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    return positional >= 2


def _call_with_timeout(
    fn: Callable[..., Any],
    prompt: str,
    context: dict[str, Any],
    timeout_sec: float,
) -> tuple[bool, Any, str]:
    holder: dict[str, Any] = {}
    done = threading.Event()
    use_two_args = _accepts_two_positional_args(fn)

    def _target() -> None:
        try:
            holder["result"] = fn(prompt, context) if use_two_args else fn(prompt)
        except Exception as exc:
            holder["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            done.set()

    worker = threading.Thread(target=_target, name="lead-router-planner", daemon=True)
    worker.start()
    if not done.wait(timeout=timeout_sec):
        return False, None, f"timed out after {timeout_sec:.2f}s"
    if "error" in holder:
        return False, None, str(holder["error"])
    return True, holder.get("result"), ""


def _valid_planner_output(raw: object) -> bool:
    if not isinstance(raw, Mapping):
        return False
    subtasks = raw.get("subtasks")
    if not isinstance(subtasks, list) or not subtasks:
        return False
    for item in subtasks:
        if not isinstance(item, Mapping):
            return False
        role = item.get("role")
        deliverable = item.get("deliverable")
        if not isinstance(role, str) or role.strip().lower() not in ROLES:
            return False
        if not isinstance(deliverable, str) or not deliverable.strip():
            return False
    return True


def _run_controller_chain(
    prompt: str,
    context: dict[str, Any],
    *,
    local_planner: Any,
    timeout_sec: float,
    controller_order: tuple[str, ...],
) -> tuple[dict[str, Any], str, list[str]]:
    warnings: list[str] = []

    if callable(local_planner):
        ok, raw, err = _call_with_timeout(local_planner, prompt, context, timeout_sec)
        if ok and _valid_planner_output(raw):
            used = str(raw.get("plannerUsed") or "local_planner")
            return dict(raw), used, warnings
        reason = err or "invalid planner output"
        warnings.append(f"主控规划器降级为规则回退：{reason}")
        return _rule_plan(prompt, context), "rules", warnings

    if isinstance(local_planner, Mapping):
        candidates: list[tuple[str, Callable[..., Any]]] = []
        for name in controller_order:
            fn = local_planner.get(name)
            if callable(fn):
                candidates.append((name, fn))
        for name, fn in local_planner.items():
            if name not in controller_order and callable(fn):
                candidates.append((str(name), fn))
    else:
        candidates = [
            (name, _run_codex_controller if name == "codex" else _run_antigravity_controller)
            for name in controller_order
        ]

    for name, fn in candidates:
        ok, raw, err = _call_with_timeout(fn, prompt, context, timeout_sec)
        if ok and raw is None:
            continue
        if ok and _valid_planner_output(raw):
            used = str(raw.get("plannerUsed") or name)
            return dict(raw), used, warnings
        reason = err or "invalid planner output"
        warnings.append(f"主控 {name} 不可用或超时（{reason}），尝试下一个回退端。")

    return _rule_plan(prompt, context), "rules", warnings


def plan_task_dispatch(
    prompt: str,
    *,
    quotas: Mapping[str, Any] | None = None,
    previous_plan: Mapping[str, Any] | None = None,
    pinned_roles: Iterable[str] | None = None,
    target_roles: Iterable[str] | None = None,
    local_planner: Any = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    today: date | None = None,
) -> dict[str, Any]:
    """Plan or incrementally update a multi-role dispatch using local controllers and quotas."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec must be a positive finite number")
    timeout_val = float(timeout_sec)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_sec must be a positive finite number")

    projected = _project_quotas(quotas, today=today)
    pinned = {
        r.strip().lower()
        for r in (pinned_roles or ())
        if isinstance(r, str) and r.strip().lower() in ROLES
    }
    explicit_targets = (
        {
            r.strip().lower()
            for r in target_roles
            if isinstance(r, str) and r.strip().lower() in ROLES
        }
        if target_roles is not None
        else None
    )
    mentioned_roles = _detect_mentioned_roles(prompt)

    # Prefer Codex controller unless Codex is unhealthy and Antigravity is healthy.
    codex_ok, _ = _assess_role_quota("codex", projected)
    agy_ok, _ = _assess_role_quota("antigravity", projected)
    controller_order = (
        ("antigravity", "codex") if (not codex_ok and agy_ok) else CONTROLLERS
    )

    prev_subtasks: list[dict[str, Any]] = []
    if isinstance(previous_plan, Mapping) and isinstance(
        previous_plan.get("subtasks"), list
    ):
        for item in previous_plan["subtasks"]:
            if isinstance(item, Mapping) and isinstance(item.get("role"), str):
                prev_subtasks.append(copy.deepcopy(dict(item)))

    incremental_targets: set[str] | None = None
    if prev_subtasks:
        if explicit_targets is not None:
            incremental_targets = explicit_targets - pinned
        elif mentioned_roles:
            incremental_targets = mentioned_roles - pinned

    task_ref = _derive_task_ref(prompt, previous_plan)
    context: dict[str, Any] = {
        "quotas": projected,
        "previous_plan": copy.deepcopy(dict(previous_plan))
        if isinstance(previous_plan, Mapping)
        else None,
        "pinned_roles": sorted(pinned),
        "target_roles": sorted(explicit_targets) if explicit_targets is not None else [],
        "mentioned_roles": sorted(mentioned_roles),
        "incremental_targets": sorted(incremental_targets)
        if incremental_targets is not None
        else None,
        "task_ref": task_ref,
    }

    raw_plan, planner_used, warnings = _run_controller_chain(
        prompt,
        context,
        local_planner=local_planner,
        timeout_sec=timeout_val,
        controller_order=controller_order,
    )

    title = str(raw_plan.get("title") or _derive_title(prompt))
    scope = str(raw_plan.get("scope") or _infer_scope(prompt))
    thinking_summary = str(
        raw_plan.get("thinkingSummary")
        or f"由 {planner_used} 完成拆单规划（范围：{scope}）。"
    )

    planned_by_role: dict[str, dict[str, Any]] = {}
    planned_order: list[str] = []
    for row in raw_plan.get("subtasks") or ():
        r = str(row["role"]).strip().lower()
        if r not in ROLES or r in planned_by_role:
            continue
        planned_by_role[r] = dict(row)
        planned_order.append(r)

    final_subtasks: list[dict[str, Any]] = []
    used_roles: set[str] = set()

    if prev_subtasks:
        # Preserve unmentioned/pinned roles strictly; update only targeted/unpinned roles.
        preserved_roles: set[str] = set()
        for prev in prev_subtasks:
            prev_role = str(prev["role"]).strip().lower()
            is_pinned = prev_role in pinned
            should_preserve = is_pinned or (
                incremental_targets is not None and prev_role not in incremental_targets
            )
            if should_preserve:
                preserved_roles.add(prev_role)
                used_roles.add(prev_role)

        existing_prev_roles = {str(p["role"]).strip().lower() for p in prev_subtasks}
        new_candidates = (
            [r for r in ROLES if r in incremental_targets and r not in existing_prev_roles]
            if incremental_targets is not None
            else [r for r in planned_order if r not in existing_prev_roles]
        )

        # Pre-seed used_roles with all healthy kept/targeted sibling roles before
        # resolving depleted-role replacements so siblings never collide.
        for prev in prev_subtasks:
            prev_role = str(prev["role"]).strip().lower()
            if prev_role not in preserved_roles:
                healthy, _ = _assess_role_quota(prev_role, projected)
                if healthy:
                    used_roles.add(prev_role)
        for new_role in new_candidates:
            healthy, _ = _assess_role_quota(new_role, projected)
            if healthy or new_role in pinned:
                used_roles.add(new_role)

        for prev in prev_subtasks:
            prev_role = str(prev["role"]).strip().lower()
            is_pinned = prev_role in pinned
            should_preserve = prev_role in preserved_roles

            if should_preserve:
                kept = copy.deepcopy(prev)
                kept.setdefault("quotaNote", "")
                kept.setdefault("switchedFrom", None)
                healthy, reason = _assess_role_quota(prev_role, projected)
                if not healthy:
                    warnings.append(
                        f"已保留成员 {prev_role}（{'已锁定' if is_pinned else '本轮未提及'}）存在配额告警：{reason}"
                    )
                final_subtasks.append(kept)
                continue

            # Targeted and mutable existing role: update deliverable, check quota, rebuild handoff.
            new_row = planned_by_role.get(prev_role)
            deliverable = (
                str(new_row["deliverable"]).strip()
                if new_row and isinstance(new_row.get("deliverable"), str)
                else _default_deliverable_for(prev_role, prompt, title)
            )
            assigned_role = prev_role
            switched_from: str | None = None
            quota_note = ""
            healthy, reason = _assess_role_quota(prev_role, projected)
            if not healthy:
                peer = _select_healthy_peer(prev_role, projected, used_roles=used_roles)
                if peer is not None:
                    switched_from = prev_role
                    assigned_role = peer
                    quota_note = f"{reason}，已切换至健康替补端 {peer}"
                    warnings.append(f"{prev_role} {quota_note}")
                else:
                    quota_note = f"{reason}（无可用健康替补端，保留原角色）"
                    warnings.append(f"{prev_role} {quota_note}")

            used_roles.add(assigned_role)
            handoff_pkt = _build_handoff(
                task_ref,
                assigned_role,
                deliverable,
                scope=scope,
                switched_from=switched_from,
                quota_note=quota_note,
                files=new_row.get("files") if new_row and isinstance(new_row.get("files"), list) else None,
                progress=new_row.get("progress") if new_row and isinstance(new_row.get("progress"), list) else None,
                constraints=new_row.get("constraints") if new_row and isinstance(new_row.get("constraints"), list) else None,
                decisions=new_row.get("decisions") if new_row and isinstance(new_row.get("decisions"), list) else None,
            )
            final_subtasks.append(
                {
                    "role": assigned_role,
                    "deliverable": deliverable,
                    "quotaNote": quota_note,
                    "switchedFrom": switched_from,
                    "handoff": handoff_pkt,
                }
            )

        # Append any newly targeted roles not present in previous_plan.
        for new_role in new_candidates:
            new_row = planned_by_role.get(new_role) or {}
            deliverable = (
                str(new_row["deliverable"]).strip()
                if isinstance(new_row.get("deliverable"), str) and new_row["deliverable"].strip()
                else _default_deliverable_for(new_role, prompt, title)
            )
            assigned_role = new_role
            switched_from = None
            quota_note = ""
            healthy, reason = _assess_role_quota(new_role, projected)
            if not healthy:
                peer = _select_healthy_peer(new_role, projected, used_roles=used_roles)
                if peer is not None:
                    switched_from = new_role
                    assigned_role = peer
                    quota_note = f"{reason}，已切换至健康替补端 {peer}"
                    warnings.append(f"{new_role} {quota_note}")
                else:
                    quota_note = f"{reason}（无可用健康替补端，保留原角色）"
                    warnings.append(f"{new_role} {quota_note}")
            used_roles.add(assigned_role)
            final_subtasks.append(
                {
                    "role": assigned_role,
                    "deliverable": deliverable,
                    "quotaNote": quota_note,
                    "switchedFrom": switched_from,
                    "handoff": _build_handoff(
                        task_ref,
                        assigned_role,
                        deliverable,
                        scope=scope,
                        switched_from=switched_from,
                        quota_note=quota_note,
                    ),
                }
            )
    else:
        for role in planned_order:
            healthy, _ = _assess_role_quota(role, projected)
            if healthy or role in pinned:
                used_roles.add(role)
        for role in planned_order:
            row = planned_by_role[role]
            deliverable = str(row["deliverable"]).strip()
            assigned_role = role
            switched_from = None
            quota_note = ""

            healthy, reason = _assess_role_quota(role, projected)
            if not healthy:
                if role in pinned:
                    quota_note = f"{reason}（角色已锁定，不自动切换）"
                    warnings.append(f"{role} {quota_note}")
                else:
                    peer = _select_healthy_peer(role, projected, used_roles=used_roles)
                    if peer is not None:
                        switched_from = role
                        assigned_role = peer
                        quota_note = f"{reason}，已切换至健康替补端 {peer}"
                        warnings.append(f"{role} {quota_note}")
                    else:
                        quota_note = f"{reason}（无可用健康替补端，保留原角色）"
                        warnings.append(f"{role} {quota_note}")

            used_roles.add(assigned_role)
            handoff_pkt = _build_handoff(
                task_ref,
                assigned_role,
                deliverable,
                scope=scope,
                switched_from=switched_from,
                quota_note=quota_note,
                files=row.get("files") if isinstance(row.get("files"), list) else None,
                progress=row.get("progress") if isinstance(row.get("progress"), list) else None,
                constraints=row.get("constraints") if isinstance(row.get("constraints"), list) else None,
                decisions=row.get("decisions") if isinstance(row.get("decisions"), list) else None,
            )
            final_subtasks.append(
                {
                    "role": assigned_role,
                    "deliverable": deliverable,
                    "quotaNote": quota_note,
                    "switchedFrom": switched_from,
                    "handoff": handoff_pkt,
                }
            )

    if any(sub.get("switchedFrom") for sub in final_subtasks):
        switches = ", ".join(
            f"{sub['switchedFrom']}->{sub['role']}"
            for sub in final_subtasks
            if sub.get("switchedFrom")
        )
        thinking_summary = f"{thinking_summary} 配额保护切换：{switches}。"

    return {
        "thinkingSummary": thinking_summary,
        "title": title,
        "scope": scope,
        "plannerUsed": planner_used,
        "warnings": warnings,
        "subtasks": final_subtasks,
    }
