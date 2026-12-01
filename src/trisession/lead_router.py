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
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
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
WORKER_ROLES: tuple[str, ...] = (
    "dsh",
    "kimicode",
    "opencode",
    "kimiwork",
    "antigravity",
)
CONTROLLERS: tuple[str, ...] = ("codex", "antigravity")
BACKEND_POOL: tuple[str, ...] = ("dsh", "opencode", "codex")
FRONTEND_POOL: tuple[str, ...] = ("kimicode", "kimiwork")

LOW_REMAINING_THRESHOLD = 0.15
HIGH_CONTEXT_THRESHOLD = 0.85
DEFAULT_TIMEOUT_SEC = 3.0
DEFAULT_DISCUSS_TIMEOUT_SEC = 45.0
DEFAULT_BAKEOFF_POOL: tuple[str, ...] = (
    "dsh",
    "kimicode",
    "opencode",
    "kimiwork",
    "antigravity",
)
DEFAULT_BAKEOFF_CRITERIA: tuple[str, ...] = (
    "方案可行性与架构清晰度",
    "边界与风险覆盖",
    "改动范围与验证成本",
)
_SCRUB_ENV_KEYS: tuple[str, ...] = (
    "NODE_OPTIONS",
    "NODE_EXTRA_CA_CERTS",
    "ELECTRON_RUN_AS_NODE",
    "PYTHONSTARTUP",
    "PYTHONPATH",
    "LD_PRELOAD",
)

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
        cleaned = re.sub(r"\s+", " ", line).strip()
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
    summary = re.sub(r"\s+", " ", prompt).strip()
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


def _scrub_cli_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _SCRUB_ENV_KEYS:
        env.pop(key, None)
    env["NO_COLOR"] = "1"
    return env


def _is_safe_regular_file(path: Path) -> bool:
    try:
        if not path.is_absolute():
            return False
        if os.name == "nt" and path.suffix.casefold() != ".exe":
            return False
        if path.is_symlink():
            return False
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return False
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        attrs = getattr(st, "st_file_attributes", 0)
        if reparse_flag and (attrs & reparse_flag):
            return False
        for parent in path.parents:
            if parent == parent.parent:
                continue
            pst = os.lstat(parent)
            pattrs = getattr(pst, "st_file_attributes", 0)
            if stat.S_ISLNK(pst.st_mode) or (reparse_flag and (pattrs & reparse_flag)):
                return False
        return True
    except OSError:
        return False


def _discover_codex_exe() -> Path | None:
    env_override = os.environ.get("TEAMUP_LEAD_CODEX_EXE", "").strip()
    if env_override:
        cand = Path(env_override)
        return cand if _is_safe_regular_file(cand) else None
    for name in ("codex.exe", "codex") if os.name == "nt" else ("codex",):
        which = shutil.which(name)
        if which:
            cand = Path(which)
            if _is_safe_regular_file(cand):
                return cand
    if os.name == "nt":
        winapps = Path(r"C:\Program Files\WindowsApps")
        if winapps.is_dir():
            matches = sorted(
                winapps.glob("OpenAI.Codex_*/app/resources/codex.exe"),
                reverse=True,
            )
            for cand in matches:
                if _is_safe_regular_file(cand):
                    return cand
    return None


def _discover_agy_exe() -> Path | None:
    env_override = os.environ.get("TEAMUP_LEAD_AGY_EXE", "").strip()
    if env_override:
        cand = Path(env_override)
        return cand if _is_safe_regular_file(cand) else None
    for name in ("agy.exe", "agy") if os.name == "nt" else ("agy",):
        which = shutil.which(name)
        if which:
            cand = Path(which)
            if _is_safe_regular_file(cand):
                return cand
    if os.name == "nt":
        cand = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        if _is_safe_regular_file(cand):
            return cand
    return None


def _unwrap_cli_envelope(obj: Mapping[str, Any], *, depth: int = 0) -> dict[str, Any] | None:
    if depth > 3:
        return None
    status = obj.get("status")
    if isinstance(status, str) and status.strip().upper() == "ERROR":
        return None
    if isinstance(obj.get("response"), Mapping):
        inner = _unwrap_cli_envelope(obj["response"], depth=depth + 1)
        if inner is not None:
            return inner
    if isinstance(obj.get("response"), str) and not any(
        k in obj for k in ("reply", "summary", "subtasks", "recommendation")
    ):
        extracted = _extract_json_object(obj["response"], depth=depth + 1)
        if extracted is not None:
            return extracted
        resp_text = obj["response"].strip()
        if resp_text:
            return {"reply": resp_text}
    return dict(obj)


def _extract_json_object(raw_text: str, *, depth: int = 0) -> dict[str, Any] | None:
    if depth > 3 or not isinstance(raw_text, str) or len(raw_text) > 262144:
        return None
    text = raw_text.strip()
    if not text:
        return None

    def _try_loads(candidate: str) -> dict[str, Any] | None:
        try:
            loaded = json.loads(candidate)
            if isinstance(loaded, dict):
                return _unwrap_cli_envelope(loaded, depth=depth)
        except (ValueError, RecursionError):
            return None
        return None

    direct = _try_loads(text)
    if direct is not None:
        return direct

    for match in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE):
        inner = _try_loads(match.group(1).strip())
        if inner is not None:
            return inner

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(text, idx)
            if isinstance(parsed, dict):
                unwrapped = _unwrap_cli_envelope(parsed, depth=depth)
                if unwrapped is not None:
                    return unwrapped
        except (ValueError, RecursionError):
            continue
    return None


def _controller_order_for_quotas(
    projected: Mapping[str, Mapping[str, Any]],
) -> tuple[str, ...]:
    codex_ok, _ = _assess_role_quota("codex", projected)
    agy_ok, _ = _assess_role_quota("antigravity", projected)
    if not codex_ok and agy_ok:
        return ("antigravity", "codex")
    return CONTROLLERS


def _run_local_lead_cli(
    controller: str,
    prompt_text: str,
    *,
    timeout_sec: float = DEFAULT_DISCUSS_TIMEOUT_SEC,
) -> tuple[dict[str, Any] | None, str]:
    exe = _discover_codex_exe() if controller == "codex" else _discover_agy_exe()
    if exe is None:
        return None, f"{controller}_cli_not_found"

    safe_prompt = str(prompt_text or "").replace("\x00", "")
    if safe_prompt.lstrip().startswith("-"):
        safe_prompt = "\n" + safe_prompt

    try:
        with tempfile.TemporaryDirectory(prefix="teamup-lead-ro-") as td:
            if controller == "codex":
                cmd = [
                    str(exe),
                    "exec",
                    "--ephemeral",
                    "--sandbox",
                    "read-only",
                    "--skip-git-repo-check",
                    "-C",
                    td,
                    "--color",
                    "never",
                    safe_prompt,
                ]
            else:
                cmd = [
                    str(exe),
                    "--print",
                    safe_prompt,
                    "--sandbox",
                    "--disable-slash-commands",
                    "--output-format",
                    "json",
                    "--add-dir",
                    td,
                ]
            cp = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                cwd=td,
                env=_scrub_cli_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
    except subprocess.TimeoutExpired:
        return None, f"{controller}_cli_timeout"
    except (OSError, ValueError) as exc:
        return None, f"{controller}_cli_error:{type(exc).__name__}"

    if cp.returncode != 0:
        return None, f"{controller}_cli_exit_{cp.returncode}"
    stdout_text = (cp.stdout or "")[:262144].strip()
    parsed = _extract_json_object(stdout_text)
    if parsed is not None:
        return parsed, ""
    if stdout_text and not stdout_text.startswith("{"):
        return {"reply": stdout_text[:4000]}, ""
    return None, f"{controller}_cli_unparseable_output"


def _bakeoff_hash(topic: str) -> str:
    return hashlib.sha256(topic.strip().encode("utf-8")).hexdigest()[:8]


def _bakeoff_proposal_path(topic_hash: str, role: str) -> str:
    return f"docs/proposals/bakeoff-{topic_hash}-{role}.md"


def _normalize_role_list(
    raw_roles: Iterable[str] | None,
    *,
    allowed: tuple[str, ...] = ROLES,
) -> list[str]:
    out: list[str] = []
    if raw_roles is None:
        return out
    for item in raw_roles:
        if not isinstance(item, str):
            continue
        cleaned = item.strip().lower()
        if cleaned in allowed and cleaned not in out:
            out.append(cleaned)
    return out


def build_bakeoff_draft(
    topic: str,
    participants: Iterable[str] | None = None,
    *,
    quotas: Mapping[str, Any] | None = None,
    criteria: Iterable[str] | None = None,
    title: str | None = None,
    today: date | None = None,
    allow_quota_switch: bool = True,
) -> dict[str, Any]:
    """Build a multi-worker bake-off dispatch draft with strictly disjoint proposal file paths."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    clean_topic = re.sub(r"[\r\n\t]+", " ", topic).strip()

    projected = _project_quotas(quotas, today=today)
    if participants is not None:
        chosen = _normalize_role_list(participants, allowed=WORKER_ROLES)
        if len(chosen) < 2:
            raise ValueError("bakeoff_requires_at_least_two_participants")
    else:
        scope_guess = _infer_scope(clean_topic)
        if scope_guess == "backend":
            chosen = ["dsh", "opencode"]
        elif scope_guess == "frontend":
            chosen = ["kimicode", "kimiwork"]
        else:
            chosen = ["dsh", "kimicode"]

    criteria_list = [
        re.sub(r"\s+", " ", c).strip()
        for c in (criteria or DEFAULT_BAKEOFF_CRITERIA)
        if isinstance(c, str) and c.strip()
    ] or list(DEFAULT_BAKEOFF_CRITERIA)

    topic_hash = _bakeoff_hash(clean_topic)
    task_ref = f"TASK-{topic_hash.upper()}"
    base_title = _derive_title(clean_topic)
    if isinstance(title, str) and title.strip():
        clean_title = re.sub(r"\s+", " ", title).strip()[:60]
    else:
        clean_title = base_title if base_title.startswith("比稿：") else f"比稿：{base_title}"
        clean_title = clean_title[:60]

    # Reserve "codex" so coordinator is never assigned as a competing bake-off worker.
    used_roles: set[str] = {"codex"}
    for role in chosen:
        healthy, _ = _assess_role_quota(role, projected)
        if healthy or not allow_quota_switch:
            used_roles.add(role)

    final_roles: list[str] = []
    proposal_paths: dict[str, str] = {}
    plan_map: dict[str, str] = {}
    subtasks: list[dict[str, Any]] = []
    warnings: list[str] = []

    for role in chosen:
        assigned = role
        switched_from: str | None = None
        quota_note = ""
        healthy, reason = _assess_role_quota(role, projected)
        if not healthy:
            if allow_quota_switch:
                peer = _select_healthy_peer(role, projected, used_roles=used_roles)
                if peer is not None and peer != "codex" and peer not in used_roles and peer not in final_roles:
                    switched_from = role
                    assigned = peer
                    quota_note = f"{reason}，已切换至健康替补端 {peer}"
                    warnings.append(f"{role} {quota_note}")
                else:
                    quota_note = f"{reason}（无可用健康替补端，保留原角色）"
                    warnings.append(f"{role} {quota_note}")
            else:
                quota_note = reason
                warnings.append(f"{role} {reason}")

        used_roles.add(assigned)
        if assigned in final_roles:
            raise ValueError("bakeoff_participant_collision")
        final_roles.append(assigned)

        proposal_path = _bakeoff_proposal_path(topic_hash, assigned)
        proposal_paths[assigned] = proposal_path
        deliverable = (
            f"独立完成「{clean_title}」方案并写入 {proposal_path}"
            f"（涵盖目标、设计对比、风险与验证步骤），严禁修改其他成员的比稿文件。"
        )
        plan_map[assigned] = deliverable
        handoff_pkt = _build_handoff(
            task_ref,
            assigned,
            deliverable,
            scope="bakeoff",
            switched_from=switched_from,
            quota_note=quota_note,
            files=[proposal_path],
            constraints=[
                "仅在本次已授权工作树与写域内执行。",
                f"仅允许写入独立方案文件 {proposal_path}，严禁改动其他角色文件。",
                "严禁直接绕过 High IL 物理确认窗或外发凭据。",
            ],
            decisions=[
                f"多端独立比稿（{assigned}），评审维度：{'、'.join(criteria_list)}。",
                "交回后由主控只读对比汇总，最终选型由人决定。",
            ],
        )
        subtasks.append(
            {
                "role": assigned,
                "deliverable": deliverable,
                "proposalPath": proposal_path,
                "quotaNote": quota_note,
                "switchedFrom": switched_from,
                "handoff": handoff_pkt,
            }
        )

    return {
        "title": clean_title,
        "scope": (
            f"多端独立比稿（参与端：{', '.join(final_roles)}；"
            f"评审维度：{'、'.join(criteria_list)}；主题：{clean_topic[:240]}）"
        ),
        "taskRef": task_ref,
        "topicHash": topic_hash,
        "participants": final_roles,
        "criteria": criteria_list,
        "proposalPaths": proposal_paths,
        "plan": plan_map,
        "warnings": warnings,
        "subtasks": subtasks,
    }


def _validate_discuss_messages(messages: object) -> list[dict[str, str]]:
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    cleaned: list[dict[str, str]] = []
    has_user = False
    for turn in messages:
        if not isinstance(turn, Mapping):
            raise ValueError("each message must be a mapping")
        role = turn.get("role")
        content = turn.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise ValueError("invalid message turn role or content")
        text = content.strip()
        if not text:
            continue
        if role == "user":
            has_user = True
        cleaned.append({"role": role, "content": text[:2400]})
    if not has_user:
        raise ValueError("at least one non-empty user message is required")
    return cleaned


def discuss_with_lead(
    messages: list[Mapping[str, Any]],
    *,
    mode: str = "discuss",
    quotas: Mapping[str, Any] | None = None,
    preferred_roles: Iterable[str] | None = None,
    local_discusser: Any = None,
    enable_local_cli: bool = False,
    timeout_sec: float = DEFAULT_DISCUSS_TIMEOUT_SEC,
    today: date | None = None,
) -> dict[str, Any]:
    """Conduct a read-only multi-turn architecture/solution discussion owned by Lead."""
    if mode not in ("discuss", "bakeoff"):
        raise ValueError("mode must be 'discuss' or 'bakeoff'")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec must be a positive finite number")
    timeout_val = float(timeout_sec)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_sec must be a positive finite number")

    cleaned_messages = _validate_discuss_messages(messages)
    latest_user = next(
        t["content"] for t in reversed(cleaned_messages) if t["role"] == "user"
    )
    projected = _project_quotas(quotas, today=today)
    controller_order = _controller_order_for_quotas(projected)

    explicit_pref = _normalize_role_list(preferred_roles, allowed=WORKER_ROLES)
    if preferred_roles is not None and any(
        isinstance(r, str) and r.strip() and r.strip().lower() not in WORKER_ROLES
        for r in preferred_roles
    ):
        raise ValueError("invalid_preferred_role")

    rule_baseline = _rule_plan(
        latest_user,
        {
            "target_roles": set(explicit_pref),
            "mentioned_roles": _detect_mentioned_roles(latest_user) - {"codex"},
        },
    )
    baseline_roles = explicit_pref or [
        sub["role"] for sub in rule_baseline["subtasks"] if sub.get("role") in WORKER_ROLES
    ]
    if mode == "bakeoff" or not baseline_roles:
        for candidate in DEFAULT_BAKEOFF_POOL:
            if candidate not in baseline_roles:
                baseline_roles.append(candidate)
                if len(baseline_roles) >= 2:
                    break

    ctx: dict[str, Any] = {
        "mode": mode,
        "messages": cleaned_messages[-10:],
        "quotas": projected,
        "preferred_roles": explicit_pref,
        "baseline_roles": list(baseline_roles),
    }

    transcript_lines = [
        f"{'User' if t['role'] == 'user' else 'Lead'}: {t['content']}"
        for t in cleaned_messages[-8:]
    ]
    cli_prompt = (
        "You are TeamUp's Lead coordinator helping the user analyze/discuss a technical "
        "plan BEFORE dispatching workers. Do NOT write code or edit files.\n"
        f"Mode: {mode}\n"
        f"Candidate worker roles: {', '.join(DEFAULT_BAKEOFF_POOL)}\n"
        "Conversation:\n"
        + "\n".join(transcript_lines)
        + "\n\nReply in concise Chinese with ONLY valid JSON (no markdown fence):\n"
        '{"reply":"<concise helpful analysis & next-step choices>",'
        '"title":"<short title <=40 chars>",'
        '"suggestedRoles":["dsh","kimicode"],'
        '"bakeoffSuggested":true,'
        '"readyToDispatch":true}'
    )

    warnings: list[str] = []
    raw_resp: dict[str, Any] | None = None
    source = "rules_fallback"
    controller_used = "rules"

    def _valid_discuss(raw: object) -> bool:
        return (
            isinstance(raw, Mapping)
            and isinstance(raw.get("reply"), str)
            and bool(raw["reply"].strip())
        )

    if callable(local_discusser):
        ok, raw, err = _call_with_timeout(local_discusser, latest_user, ctx, timeout_val)
        if ok and _valid_discuss(raw):
            raw_resp = dict(raw)
            source = "custom_discusser"
            controller_used = str(raw_resp.get("controllerUsed") or "custom")
        else:
            warnings.append(f"主控讨论器不可用（{err or 'invalid_output'}），已切换规则辅助。")
    elif isinstance(local_discusser, Mapping):
        candidates: list[tuple[str, Callable[..., Any]]] = []
        for name in controller_order:
            fn = local_discusser.get(name)
            if callable(fn):
                candidates.append((name, fn))
        for name, fn in local_discusser.items():
            if name not in controller_order and callable(fn):
                candidates.append((str(name), fn))
        for name, fn in candidates:
            ok, raw, err = _call_with_timeout(fn, latest_user, ctx, timeout_val)
            if ok and raw is None:
                continue
            if ok and _valid_discuss(raw):
                raw_resp = dict(raw)
                source = "custom_discusser"
                controller_used = str(raw_resp.get("controllerUsed") or name)
                break
            warnings.append(f"主控 {name} 不可用（{err or 'invalid_output'}），尝试下一端。")
    elif enable_local_cli:
        deadline = time.monotonic() + timeout_val
        for idx, name in enumerate(controller_order):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            rem_count = len(controller_order) - idx
            step_timeout = remaining if rem_count <= 1 else max(0.05, min(remaining, timeout_val / rem_count))
            cli_out, cli_err = _run_local_lead_cli(name, cli_prompt, timeout_sec=step_timeout)
            if _valid_discuss(cli_out):
                raw_resp = cli_out
                source = "local_cli"
                controller_used = name
                break
            warnings.append(f"主控 CLI {name} 不可用（{cli_err}），尝试回退。")

    if raw_resp is not None:
        reply_text = str(raw_resp["reply"]).strip()
        raw_title = raw_resp.get("title")
        clean_title = (
            re.sub(r"\s+", " ", raw_title).strip()[:60]
            if isinstance(raw_title, str) and raw_title.strip()
            else _derive_title(latest_user)
        )
        model_roles = _normalize_role_list(
            raw_resp.get("suggestedRoles")
            if isinstance(raw_resp.get("suggestedRoles"), list)
            else None,
            allowed=WORKER_ROLES,
        )
        suggested_roles = explicit_pref or model_roles or list(baseline_roles)
        if mode == "bakeoff" and len(suggested_roles) < 2:
            for candidate in DEFAULT_BAKEOFF_POOL:
                if candidate not in suggested_roles:
                    suggested_roles.append(candidate)
                    if len(suggested_roles) >= 2:
                        break
        bakeoff_suggested = (
            bool(raw_resp["bakeoffSuggested"])
            if isinstance(raw_resp.get("bakeoffSuggested"), bool)
            else (mode == "bakeoff" or len(suggested_roles) >= 2)
        )
        ready_to_dispatch = (
            bool(raw_resp["readyToDispatch"])
            if isinstance(raw_resp.get("readyToDispatch"), bool)
            else True
        )
    else:
        source = "rules_fallback"
        controller_used = "rules"
        clean_title = _derive_title(latest_user)
        suggested_roles = list(baseline_roles)
        scope_guess = _infer_scope(latest_user)
        role_quota_notes: list[str] = []
        for r in suggested_roles:
            healthy, q_reason = _assess_role_quota(r, projected)
            if not healthy:
                role_quota_notes.append(f"{r}：{q_reason}")
        bakeoff_suggested = mode == "bakeoff" or len(suggested_roles) >= 2
        ready_to_dispatch = True
        if mode == "bakeoff":
            reply_text = (
                f"主题「{clean_title}」适合多端独立比稿，已锁定隔离写域（每人仅写入各自的提案文件，互不覆盖）。\n"
                f"推荐参与端：{', '.join(suggested_roles)}。\n"
                "建议下一步：调整上方参与成员标签后点击「发起比稿」，交回后点击顶部「比稿汇总」做对比决策。"
            )
        else:
            reply_text = (
                f"收到需求「{clean_title}」（当前归类：{scope_guess}，当前为规则辅助总结）。\n"
                f"建议关注三点：1) 目标范围与验收标准；2) 是否需要多端独立出方案对比；3) 建议执行端：{', '.join(suggested_roles)}。\n"
                "你可以继续补充约束，或直接点击下方「发起比稿」/「按此派工」。"
            )
        if role_quota_notes:
            reply_text += "\n配额提醒：" + "；".join(role_quota_notes)

    bakeoff_draft = (
        build_bakeoff_draft(
            latest_user,
            suggested_roles,
            quotas=quotas,
            title=f"比稿：{clean_title}",
            today=today,
            allow_quota_switch=False,
        )
        if len(suggested_roles) >= 2
        else None
    )

    dispatch_plan = plan_task_dispatch(
        latest_user,
        quotas=quotas,
        target_roles=suggested_roles,
        local_planner=lambda p, c: _rule_plan(p, {**c, "target_roles": set(suggested_roles)}),
        today=today,
    )
    clean_scope_topic = re.sub(r"[\r\n\t]+", " ", latest_user).strip()[:240]
    dispatch_draft = {
        "title": dispatch_plan["title"],
        "scope": f"{dispatch_plan['scope']} · {clean_scope_topic}",
        "plan": {
            sub["role"]: sub["deliverable"]
            for sub in dispatch_plan["subtasks"]
            if sub.get("role") and sub.get("deliverable")
        },
    }

    return {
        "reply": reply_text,
        "source": source,
        "controllerUsed": controller_used,
        "mode": mode,
        "title": clean_title,
        "suggestedRoles": suggested_roles,
        "bakeoffSuggested": bakeoff_suggested,
        "readyToDispatch": ready_to_dispatch,
        "warnings": warnings,
        "bakeoffDraft": bakeoff_draft,
        "dispatchDraft": dispatch_draft,
    }


def _extract_diff_evidence(proposal: Mapping[str, Any]) -> dict[str, Any]:
    raw_files = proposal.get("files") if isinstance(proposal.get("files"), list) else []
    paths: list[str] = []
    headings: list[str] = []
    added_lines = 0
    removed_lines = 0
    excerpt_parts: list[str] = []

    for item in raw_files:
        if not isinstance(item, Mapping):
            continue
        p = str(item.get("path") or "").strip()
        if p:
            paths.append(p)
        unified = item.get("unified") if isinstance(item.get("unified"), str) else item.get("diff")
        if isinstance(unified, str) and unified:
            for line in unified.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    added_lines += 1
                    body = line[1:].strip()
                    if body.startswith("#") and len(headings) < 6:
                        headings.append(body[:80])
                elif line.startswith("-") and not line.startswith("---"):
                    removed_lines += 1
            if len("\n".join(excerpt_parts)) < 3600:
                excerpt_parts.append(f"--- {p} ---\n{unified[:1500]}")
        elif isinstance(item.get("rows"), list):
            for row in item["rows"]:
                if not isinstance(row, Mapping):
                    continue
                new_text = row.get("newText")
                old_text = row.get("oldText")
                if isinstance(new_text, str):
                    added_lines += 1
                    stripped = new_text.strip()
                    if stripped.startswith("#") and len(headings) < 6:
                        headings.append(stripped[:80])
                if isinstance(old_text, str) and old_text != new_text:
                    removed_lines += 1

    excerpt = "\n".join(excerpt_parts)[:4000]
    return {
        "files": paths,
        "headings": headings,
        "addedLines": added_lines,
        "removedLines": removed_lines,
        "excerpt": excerpt,
    }


def synthesize_bakeoff(
    snapshot: Mapping[str, Any],
    proposals: Mapping[str, Mapping[str, Any]],
    *,
    prompt: str = "",
    quotas: Mapping[str, Any] | None = None,
    local_synthesizer: Any = None,
    enable_local_cli: bool = False,
    timeout_sec: float = DEFAULT_DISCUSS_TIMEOUT_SEC,
    today: date | None = None,
) -> dict[str, Any]:
    """Read-only comparison & recommendation across returned worker bake-off proposals."""
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    task_obj = snapshot.get("task")
    task_ref = str(task_obj.get("id") or "").strip() if isinstance(task_obj, Mapping) else ""
    if not task_ref:
        raise ValueError("no_active_task")
    if not isinstance(proposals, Mapping) or not proposals:
        raise ValueError("no_bakeoff_proposals")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec must be a positive finite number")
    timeout_val = float(timeout_sec)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_sec must be a positive finite number")

    proposals_clean: dict[str, dict[str, Any]] = {}
    for raw_role, raw_prop in proposals.items():
        if not isinstance(raw_role, str):
            continue
        role = raw_role.strip().lower()
        if role not in ROLES or not isinstance(raw_prop, Mapping):
            continue
        ev = _extract_diff_evidence(raw_prop)
        receipts = raw_prop.get("receipts") if isinstance(raw_prop.get("receipts"), list) else []
        returned = str(raw_prop.get("state") or "") == "handed-back" or any(
            isinstance(r, Mapping) and r.get("kind") == "returned" for r in receipts
        )
        proposals_clean[role] = {
            "role": role,
            "state": str(raw_prop.get("state") or ""),
            "returned": bool(returned),
            "diffMode": str(raw_prop.get("diffMode") or "none"),
            "receiptCount": len(receipts),
            "files": ev["files"],
            "headings": ev["headings"],
            "addedLines": ev["addedLines"],
            "removedLines": ev["removedLines"],
            "excerpt": ev["excerpt"],
        }
    if not proposals_clean:
        raise ValueError("no_bakeoff_proposals")

    projected = _project_quotas(quotas, today=today)
    controller_order = _controller_order_for_quotas(projected)
    ctx: dict[str, Any] = {
        "task_ref": task_ref,
        "prompt": prompt.strip() if isinstance(prompt, str) else "",
        "proposals": proposals_clean,
        "quotas": projected,
    }
    topic_text = prompt.strip() if isinstance(prompt, str) and prompt.strip() else f"比稿任务 {task_ref}"

    digest_blocks = []
    for role, info in proposals_clean.items():
        digest_blocks.append(
            f"[{role}] returned={info['returned']} diffMode={info['diffMode']} "
            f"files={info['files']} headings={info['headings']} "
            f"+{info['addedLines']}/-{info['removedLines']}\n{info['excerpt']}"
        )
    cli_prompt = (
        "You are TeamUp's Lead coordinator doing a READ-ONLY comparison of worker bake-off proposals.\n"
        f"TaskRef: {task_ref}\nFocus: {topic_text}\n"
        "Worker Evidence:\n"
        + "\n\n".join(digest_blocks)
        + "\n\nReply in concise Chinese with ONLY valid JSON (no markdown fence):\n"
        '{"summary":"<2-4 sentences overview>",'
        '"recommendation":"<factual recommendation & trade-off>",'
        '"recommendedRole":"<role or empty string>",'
        '"comparison":[{"role":"dsh","files":["..."],"strengths":["..."],"risks":["..."]}]}'
    )

    warnings: list[str] = []
    raw_syn: dict[str, Any] | None = None
    source = "rules_fallback"
    controller_used = "rules"

    def _valid_syn(raw: object) -> bool:
        return (
            isinstance(raw, Mapping)
            and isinstance(raw.get("summary"), str)
            and bool(raw["summary"].strip())
        )

    if callable(local_synthesizer):
        ok, raw, err = _call_with_timeout(local_synthesizer, topic_text, ctx, timeout_val)
        if ok and _valid_syn(raw):
            raw_syn = dict(raw)
            source = "custom_synthesizer"
            controller_used = str(raw_syn.get("controllerUsed") or "custom")
        else:
            warnings.append(f"比稿汇总器不可用（{err or 'invalid_output'}），已切换规则汇总。")
    elif isinstance(local_synthesizer, Mapping):
        candidates: list[tuple[str, Callable[..., Any]]] = []
        for name in controller_order:
            fn = local_synthesizer.get(name)
            if callable(fn):
                candidates.append((name, fn))
        for name, fn in local_synthesizer.items():
            if name not in controller_order and callable(fn):
                candidates.append((str(name), fn))
        for name, fn in candidates:
            ok, raw, err = _call_with_timeout(fn, topic_text, ctx, timeout_val)
            if ok and raw is None:
                continue
            if ok and _valid_syn(raw):
                raw_syn = dict(raw)
                source = "custom_synthesizer"
                controller_used = str(raw_syn.get("controllerUsed") or name)
                break
            warnings.append(f"汇总端 {name} 不可用（{err or 'invalid_output'}），尝试回退。")
    elif enable_local_cli:
        deadline = time.monotonic() + timeout_val
        for idx, name in enumerate(controller_order):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            rem_count = len(controller_order) - idx
            step_timeout = remaining if rem_count <= 1 else max(0.05, min(remaining, timeout_val / rem_count))
            cli_out, cli_err = _run_local_lead_cli(name, cli_prompt, timeout_sec=step_timeout)
            if _valid_syn(cli_out):
                raw_syn = cli_out
                source = "local_cli"
                controller_used = name
                break
            if isinstance(cli_out, Mapping) and isinstance(cli_out.get("reply"), str) and cli_out["reply"].strip():
                raw_syn = {"summary": cli_out["reply"].strip()}
                source = "local_cli"
                controller_used = name
                break
            warnings.append(f"汇总 CLI {name} 不可用（{cli_err}），尝试回退。")

    fallback_rows: list[dict[str, Any]] = []
    scored: list[tuple[int, int, str]] = []
    for role, info in proposals_clean.items():
        strengths: list[str] = []
        risks: list[str] = []
        if info["returned"]:
            strengths.append(f"已提交交回回执（{info['receiptCount']} 份）")
        else:
            risks.append(f"尚未完成交回（当前状态：{info['state'] or 'unknown'}）")
        if info["files"]:
            strengths.append(f"产出文件 {len(info['files'])} 个（+{info['addedLines']}/-{info['removedLines']} 行）")
        else:
            risks.append("暂未读取到代码/提案文件改动")
        if info["headings"]:
            strengths.append("方案结构：" + " / ".join(info["headings"][:3]))
        elif info["files"] and info["diffMode"] == "redacted":
            risks.append("当前仅获取脱敏 Diff（密闭路径未展开全文）")
        fallback_rows.append(
            {
                "role": role,
                "returned": info["returned"],
                "diffMode": info["diffMode"],
                "files": info["files"],
                "headings": info["headings"],
                "strengths": strengths,
                "risks": risks,
            }
        )
        scored.append((1 if info["returned"] else 0, len(info["files"]) * 100 + info["addedLines"], role))

    scored.sort(reverse=True)
    top_role = scored[0][2] if scored and (scored[0][0] > 0 or scored[0][1] > 0) else ""
    ready_count = sum(1 for info in proposals_clean.values() if info["returned"] or info["files"])

    def _clean_text_out(val: object, limit: int = 1200) -> str:
        if not isinstance(val, str):
            return ""
        text = val.strip()[:limit]
        try:
            from . import readable_diff
            return readable_diff.redact(text)
        except Exception:
            return text

    def _clean_list_out(val: object, fallback: list[str], *, limit: int = 160, max_items: int = 8) -> list[str]:
        if not isinstance(val, list):
            return list(fallback)
        items = [_clean_text_out(x, limit) for x in val if isinstance(x, str) and x.strip()]
        return items[:max_items] if items else list(fallback)

    if raw_syn is not None:
        summary_text = _clean_text_out(raw_syn["summary"], 2400)
        raw_rec = raw_syn.get("recommendation")
        recommendation_text = (
            _clean_text_out(raw_rec, 1200)
            if isinstance(raw_rec, str) and raw_rec.strip()
            else (f"建议优先参考 {top_role} 的方案并人工拍板。" if top_role else "建议等待各端交回完整方案后拍板。")
        )
        raw_rec_role = raw_syn.get("recommendedRole")
        recommended_role = (
            raw_rec_role.strip().lower()
            if isinstance(raw_rec_role, str) and raw_rec_role.strip().lower() in proposals_clean
            else top_role
        )
        raw_comp = raw_syn.get("comparison")
        if isinstance(raw_comp, list) and raw_comp:
            comp_by_role: dict[str, dict[str, Any]] = {}
            for row in raw_comp:
                if not isinstance(row, Mapping):
                    continue
                r = str(row.get("role") or "").strip().lower()
                if r not in proposals_clean:
                    continue
                comp_by_role[r] = {
                    "role": r,
                    "returned": proposals_clean[r]["returned"],
                    "diffMode": proposals_clean[r]["diffMode"],
                    "files": _clean_list_out(row.get("files"), proposals_clean[r]["files"], limit=120, max_items=16),
                    "headings": proposals_clean[r]["headings"],
                    "strengths": _clean_list_out(row.get("strengths"), [], limit=240, max_items=6),
                    "risks": _clean_list_out(row.get("risks"), [], limit=240, max_items=6),
                }
            comparison_rows = [
                comp_by_role.get(r) or next(item for item in fallback_rows if item["role"] == r)
                for r in proposals_clean
            ]
        else:
            comparison_rows = fallback_rows
    else:
        source = "rules_fallback"
        controller_used = "rules"
        summary_text = (
            f"已完成任务 {task_ref} 的只读比稿汇总（参与端：{', '.join(proposals_clean.keys())}，"
            f"已有实质产出/回执：{ready_count}/{len(proposals_clean)}）。"
        )
        if top_role:
            recommended_role = top_role
            recommendation_text = (
                f"当前 {top_role} 已提供相对完整的产出证据（改动文件与回执较充分），可作为基准方案，"
                "再结合其余参与端的补充思路人工定稿。"
            )
        else:
            recommended_role = ""
            recommendation_text = "各端尚无足够提案改动可供优劣裁定，建议待成员交回后再汇总。"
        comparison_rows = fallback_rows

    return {
        "taskRef": task_ref,
        "source": source,
        "controllerUsed": controller_used,
        "summary": summary_text,
        "recommendation": recommendation_text,
        "recommendedRole": recommended_role,
        "participants": list(proposals_clean.keys()),
        "comparison": comparison_rows,
        "warnings": warnings,
    }
