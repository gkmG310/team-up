"""Quota-aware local lead task planner and multi-turn router (BE-07).

Uses bound local controller planners (Codex preferred, Antigravity fallback,
deterministic rule planner fallback + timeout guard) without any external paid
LLM API keys. Respects quota_telemetry thresholds, switches exhausted/high-
context workers to healthy peer roles, builds 5-section handoffs matching
orchestration_primitives.handoff, and preserves unmentioned/pinned subtasks
across multi-turn edits.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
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
import sys
import tempfile
import threading
import time
from typing import Any
import unicodedata
import uuid

from teamupd.env_sync import windows_no_window_kwargs

from . import orchestration_primitives, quota_telemetry
from .readable_diff import (
    _PEM_BEGIN_RE as _SHARED_PEM_BEGIN_RE,
    _PEM_END_RE as _SHARED_PEM_END_RE,
    _REDACTED as _SHARED_REDACTED,
)

ROLES: tuple[str, ...] = (
    "codex",
    "antigravity",
    "opencode",
    "kimicode",
    "kimiwork",
    "dsh",
    "zcode",
)
WORKER_ROLES: tuple[str, ...] = (
    "dsh",
    "kimicode",
    "opencode",
    "kimiwork",
    "antigravity",
    "zcode",
)
CONTROLLERS: tuple[str, ...] = ("codex", "antigravity")
LEAD_CONTROLLERS: tuple[str, ...] = CONTROLLERS
BACKEND_POOL: tuple[str, ...] = ("dsh", "opencode", "codex")
FRONTEND_POOL: tuple[str, ...] = ("kimicode", "kimiwork")
_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,128}$")
_BAKEOFF_PROPOSAL_PATH_RE = re.compile(r"^docs/proposals/bakeoff-([0-9a-f]{8})-([a-z0-9_-]+)\.md$")
_MODEL_OVERRIDE_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,96}$")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_COMPLEXITY_TIERS: tuple[str, ...] = ("L0", "L1", "L2")
_STRATEGY_IDS: tuple[str, ...] = ("multi", "dual")


def _get_model_probe():
    mod = sys.modules.get("trisession.model_probe")
    if mod is not None:
        return mod
    try:
        from . import model_probe
        return model_probe
    except ImportError:
        return None


def _resolve_lead_role(
    lead_role: object = None,
    preferred_controller: object = None,
) -> str | None:
    lr: str | None = None
    if lead_role is not None:
        if not isinstance(lead_role, str) or not lead_role.strip():
            raise ValueError("invalid_lead_role")
        lr = lead_role.strip().lower()
        if lr not in CONTROLLERS:
            raise ValueError("invalid_lead_role")
    pc: str | None = None
    if preferred_controller is not None:
        if not isinstance(preferred_controller, str) or not preferred_controller.strip():
            raise ValueError("invalid_lead_role")
        pc = preferred_controller.strip().lower()
        if pc not in CONTROLLERS:
            raise ValueError("invalid_lead_role")
    if lr is not None and pc is not None and lr != pc:
        raise ValueError("invalid_lead_role")
    return lr or pc


def _worker_roles_for_lead(lead_role: str | None) -> tuple[str, ...]:
    if lead_role == "antigravity":
        return ("dsh", "kimicode", "opencode", "kimiwork", "codex", "zcode")
    return WORKER_ROLES

LOW_REMAINING_THRESHOLD = 0.15
HIGH_CONTEXT_THRESHOLD = 0.85
DEFAULT_TIMEOUT_SEC = 3.0
DEFAULT_DISCUSS_TIMEOUT_SEC = 55.0
DISCUSS_CLI_REPLY_RESERVE_SEC = 6.0
from .readable_diff import redact_secrets_only


from .lead_router_stream import (
    DEFAULT_BAKEOFF_POOL,
    LEAD_BAKEOFF_STATIC_PREFIX,
    LEAD_DISCUSS_STATIC_PREFIX,
    MAX_DISCUSS_THINKING_CHARS,
    MAX_DISCUSS_TURN_CHARS,
    SESSION_REUSE_CONTEXT_CAP,
    _AFFIRMATIVE_UNLOCK_RE,
    _BARELY_CONFIRMED_RE,
    _CLAUSE_NEGATION_RE,
    _CLAUSE_NON_AUTH_RE,
    _CONSTRAINT_LINE_MARKERS,
    _DiscussStreamParser,
    _EXPLICIT_NO_DISPATCH_HINTS,
    _EXPLICIT_UNLOCK_DISPATCH_HINTS,
    _MESSAGE_CONDITION_OR_HESITATION_RE,
    _NEGATED_DISPATCH_RE,
    _PEM_BEGIN_RE,
    _PEM_END_RE,
    _PEM_HEADER_PREFIX_RE,
    _STREAM_UNSAFE_LINE_RE,
    _StreamingRedactor,
    _UNCLOSED_PEM_RE,
    _UNLOCK_LOCK_PHRASE_RE,
    _UNRESOLVED_DISCUSS_HINTS,
    _build_discuss_cli_prompt,
    _extract_codex_reasoning_text,
    _extract_constraints_from_turns,
    _extract_dynamic_carryforward,
    _extract_json_object,
    _extract_pinned_spec,
    _is_dispatch_locked,
    _redact_complete_text,
    _transition_dispatch_lock,
    _unwrap_cli_envelope,
    advance_discussion_state,
    compute_prefix_sha256,
    estimate_context_ratio,
    sanitize_draft_text,
    sanitize_transcript_text,
)

MAX_CLI_STDOUT_BYTES = 65536
MAX_CLI_CAPTURE_BYTES = 4 * 1024 * 1024
_PIN_SHA_CACHE_LOCK = threading.Lock()
_PIN_SHA_CACHE: dict[str, tuple[int, int, str]] = {}
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:-]{3,127}$")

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
    "zcode": re.compile(r"(?<![A-Za-z0-9_])z[\s_-]?code(?![A-Za-z0-9_])", re.IGNORECASE),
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
_COMPLEX_ARCH_HINTS = (
    "架构", "协议", "安全", "合并", "终验", "高难度", "复杂", "并发", "核心",
    "重构", "状态机", "引擎", "性能", "分布式", "事务", "锁", "acl", "high-il",
    "architecture", "security", "concurrency", "refactor", "engine", "core",
    "scheduler", "migration",
)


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
    allowed_pool: Iterable[str] | None = None,
) -> str | None:
    allowed_set = {str(r).strip().lower() for r in allowed_pool if isinstance(r, str) and r.strip()} if allowed_pool is not None else None
    base_pool = _peer_pool_for(role)
    if allowed_set is not None:
        pool_list = [p for p in base_pool if p in allowed_set]
        for p in allowed_pool:
            pn = str(p).strip().lower()
            if pn and pn not in pool_list:
                pool_list.append(pn)
        pool: tuple[str, ...] = tuple(pool_list)
    else:
        pool = base_pool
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
        "zcode": "负责后端/脚本独立实现与回归验证",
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
    packet = orchestration_primitives.handoff(scaffold_snapshot, role, extra_roles=(role,))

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
    has_explicit_allowed = "allowed_roles" in context and context.get("allowed_roles") is not None
    if has_explicit_allowed:
        role_order = list(dict.fromkeys(
            str(r).strip().lower()
            for r in (context.get("allowed_roles") or ())
            if isinstance(r, str) and r.strip()
        ))
    else:
        role_order = list(ROLES)
        for src in (target_roles, mentioned):
            for r in src:
                rn = str(r).strip().lower()
                if rn and rn not in role_order:
                    role_order.append(rn)
    role_order_set = set(role_order)

    chosen_roles: list[str] = []
    if target_roles:
        chosen_roles = [r for r in role_order if r in target_roles]
    elif mentioned:
        chosen_roles = [r for r in role_order if r in mentioned]
    else:
        if scope in ("backend", "fullstack"):
            if any(tok in lower for tok in _COMPLEX_ARCH_HINTS):
                chosen_roles.append("codex")
            if any(tok in lower for tok in _SCRIPT_BACKEND_HINTS):
                chosen_roles.append("dsh")
            if any(tok in lower for tok in _FREE_BACKEND_HINTS) or "dsh" not in chosen_roles:
                chosen_roles.append("opencode")
        if scope in ("frontend", "fullstack"):
            if any(tok in lower for tok in _DESIGN_DOCS_HINTS):
                chosen_roles.append("kimiwork")
            if "kimicode" not in chosen_roles:
                chosen_roles.append("kimicode")
        if scope == "review":
            chosen_roles.extend(["codex", "antigravity"])

    # Deduplicate while preserving deterministic order & authoritative allowed_roles constraint
    deduped: list[str] = []
    for r in chosen_roles:
        if r in role_order_set and r not in deduped:
            deduped.append(r)
    if not deduped:
        if has_explicit_allowed:
            deduped = list(role_order[:2])
        else:
            deduped = ["dsh", "kimicode"]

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


def _valid_planner_output(raw: object, *, valid_roles: Iterable[str] | None = None) -> bool:
    if not isinstance(raw, Mapping):
        return False
    subtasks = raw.get("subtasks")
    if not isinstance(subtasks, list) or not subtasks:
        return False
    allowed_set = {str(r).strip().lower() for r in valid_roles} if valid_roles is not None else set(ROLES)
    for item in subtasks:
        if not isinstance(item, Mapping):
            return False
        role = item.get("role")
        deliverable = item.get("deliverable")
        if not isinstance(role, str) or role.strip().lower() not in allowed_set:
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
    valid_roles: Iterable[str] | None = None,
) -> tuple[dict[str, Any], str, list[str]]:
    warnings: list[str] = []

    if callable(local_planner):
        ok, raw, err = _call_with_timeout(local_planner, prompt, context, timeout_sec)
        if ok and _valid_planner_output(raw, valid_roles=valid_roles):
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
        if ok and _valid_planner_output(raw, valid_roles=valid_roles):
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
    preferred_controller: str | None = None,
    lead_role: str | None = None,
    allowed_roles: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Plan or incrementally update a multi-role dispatch using local controllers and quotas."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec must be a positive finite number")
    timeout_val = float(timeout_sec)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_sec must be a positive finite number")

    chosen_lead = _resolve_lead_role(lead_role, preferred_controller)
    projected = _project_quotas(quotas, today=today)
    if allowed_roles is not None:
        valid_role_order = list(dict.fromkeys(
            str(r).strip().lower()
            for r in allowed_roles
            if isinstance(r, str) and r.strip()
        ))
    else:
        valid_role_order = list(ROLES)
    valid_role_set = set(valid_role_order)
    pinned = {
        r.strip().lower()
        for r in (pinned_roles or ())
        if isinstance(r, str) and r.strip().lower() in valid_role_set
    }
    explicit_targets = (
        {
            r.strip().lower()
            for r in target_roles
            if isinstance(r, str) and r.strip().lower() in valid_role_set
        }
        if target_roles is not None
        else None
    )
    mentioned_roles = _detect_mentioned_roles(prompt)

    if chosen_lead is not None:
        other_ctrl = "antigravity" if chosen_lead == "codex" else "codex"
        controller_order: tuple[str, ...] = (chosen_lead, other_ctrl)
    else:
        # Prefer Codex controller unless Codex is unhealthy and Antigravity is healthy.
        codex_ok, _ = _assess_role_quota("codex", projected)
        agy_ok, _ = _assess_role_quota("antigravity", projected)
        controller_order = (
            ("antigravity", "codex") if (not codex_ok and agy_ok) else CONTROLLERS
        )

    prev_subtasks: list[dict[str, Any]] = []
    dropped_prev_roles: list[str] = []
    if isinstance(previous_plan, Mapping) and isinstance(
        previous_plan.get("subtasks"), list
    ):
        for item in previous_plan["subtasks"]:
            if isinstance(item, Mapping) and isinstance(item.get("role"), str):
                p_role = item["role"].strip().lower()
                if allowed_roles is not None and p_role not in valid_role_set:
                    if p_role not in dropped_prev_roles:
                        dropped_prev_roles.append(p_role)
                    continue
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
        "lead_role": chosen_lead or controller_order[0],
        **({"allowed_roles": list(allowed_roles)} if allowed_roles is not None else {}),
    }

    raw_plan, planner_used, warnings = _run_controller_chain(
        prompt,
        context,
        local_planner=local_planner,
        timeout_sec=timeout_val,
        controller_order=controller_order,
        valid_roles=valid_role_set,
    )
    for dr in dropped_prev_roles:
        warnings.append(f"历史成员 {dr} 已不在当前启用列表，已从本轮计划移除")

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
        if r not in valid_role_set or r in planned_by_role:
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
            [r for r in valid_role_order if r in incremental_targets and r not in existing_prev_roles]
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
                peer = _select_healthy_peer(
                    prev_role,
                    projected,
                    used_roles=used_roles,
                    allowed_pool=allowed_roles,
                )
                if peer is not None and peer not in used_roles:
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
                peer = _select_healthy_peer(
                    new_role,
                    projected,
                    used_roles=used_roles,
                    allowed_pool=allowed_roles,
                )
                if peer is not None and peer not in used_roles:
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
                    peer = _select_healthy_peer(
                        role,
                        projected,
                        used_roles=used_roles,
                        allowed_pool=allowed_roles,
                    )
                    if peer is not None and peer not in used_roles:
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
        "leadRole": chosen_lead or (planner_used if planner_used in CONTROLLERS else controller_order[0]),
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

def _controller_order_for_quotas(
    projected: Mapping[str, Mapping[str, Any]],
) -> tuple[str, ...]:
    codex_ok, _ = _assess_role_quota("codex", projected)
    agy_ok, _ = _assess_role_quota("antigravity", projected)
    if not codex_ok and agy_ok:
        return ("antigravity", "codex")
    return CONTROLLERS

def _verify_pinned_executable(
    controller: str,
    cli_pins: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[Path | None, str]:
    if not isinstance(cli_pins, Mapping):
        return None, f"{controller}_cli_pin_missing"
    pin = cli_pins.get(controller)
    if not isinstance(pin, Mapping):
        return None, f"{controller}_cli_pin_missing"
    raw_path = str(pin.get("path") or "").strip()
    raw_sha = str(pin.get("sha256") or "").strip().lower()
    if not raw_path or not re.fullmatch(r"[0-9a-f]{64}", raw_sha):
        return None, f"{controller}_cli_pin_invalid"
    cand = Path(raw_path)
    if not _is_safe_regular_file(cand):
        return None, f"{controller}_cli_path_unsafe"
    try:
        st = cand.stat()
    except OSError:
        return None, f"{controller}_cli_unreadable"
    key = str(cand)
    with _PIN_SHA_CACHE_LOCK:
        cached = _PIN_SHA_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        actual = cached[2]
    else:
        try:
            h = hashlib.sha256()
            with cand.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            actual = h.hexdigest().lower()
        except OSError:
            return None, f"{controller}_cli_unreadable"
        with _PIN_SHA_CACHE_LOCK:
            if len(_PIN_SHA_CACHE) >= 32 and key not in _PIN_SHA_CACHE:
                _PIN_SHA_CACHE.pop(next(iter(_PIN_SHA_CACHE)))
            _PIN_SHA_CACHE[key] = (st.st_mtime_ns, st.st_size, actual)
    if actual != raw_sha:
        return None, f"{controller}_cli_sha256_mismatch"
    return cand, ""

def _run_local_lead_cli(
    controller: str,
    prompt_text: str,
    *,
    timeout_sec: float = DEFAULT_DISCUSS_TIMEOUT_SEC,
    deadline: float | None = None,
    cli_pins: Mapping[str, Mapping[str, Any]] | None = None,
    require_pin: bool = False,
    cli_public_dir: Path | None = None,
    resume_session_id: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    expect_bakeoff_json: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    if cli_public_dir is not None:
        pin = cli_pins.get(controller) if isinstance(cli_pins, Mapping) else None
        if not isinstance(pin, Mapping):
            return None, f"{controller}_cli_pin_missing"
    elif require_pin or cli_pins is not None:
        exe, pin_err = _verify_pinned_executable(controller, cli_pins)
        if exe is None:
            return None, pin_err
    else:
        exe = _discover_codex_exe() if controller == "codex" else _discover_agy_exe()
        if exe is None:
            return None, f"{controller}_cli_not_found"

    effective_timeout = float(timeout_sec)
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return None, f"{controller}_cli_deadline_exceeded"
        effective_timeout = min(effective_timeout, rem)

    safe_prompt = sanitize_transcript_text(prompt_text, max_chars=24000)
    if not safe_prompt:
        return None, f"{controller}_empty_prompt"
    if safe_prompt.lstrip().startswith("-"):
        safe_prompt = "\n" + safe_prompt

    valid_resume = (
        resume_session_id.strip()
        if isinstance(resume_session_id, str) and _SAFE_SESSION_ID_RE.fullmatch(resume_session_id.strip())
        else ""
    )

    def _emit(payload: dict[str, Any]) -> None:
        if on_event is not None:
            try:
                on_event(payload)
            except Exception:
                pass

    thinking_redactor = _StreamingRedactor(
        lambda safe_delta: _emit({
            "type": "thinking_delta",
            "controller": controller,
            "delta": safe_delta,
        })
    )
    reply_redactor = _StreamingRedactor(
        lambda safe_delta: _emit({
            "type": "reply_delta",
            "controller": controller,
            "delta": safe_delta,
        })
    )

    def _make_parser() -> _DiscussStreamParser:
        return _DiscussStreamParser(
            on_thinking=thinking_redactor.feed,
            on_reply=reply_redactor.feed,
            expect_bakeoff_json=expect_bakeoff_json,
        )

    stream_parser = _make_parser()
    native_thinking_parts: list[str] = []
    stream_captured_sid = ""
    stream_saw_jsonl = False
    stream_final_response = ""
    stream_result_status = ""
    saw_codex_reasoning_delta = False
    saw_codex_output_delta = False
    codex_agent_message_count = 0
    stream_raw_buf = bytearray()

    def _emit_native_thinking(delta: str) -> None:
        if not delta:
            return
        # Store raw unredacted deltas so finalization runs full-context redaction across chunk boundaries
        native_thinking_parts.append(delta)
        thinking_redactor.feed(delta)

    def _consume_jsonl_line(line: str) -> None:
        nonlocal stream_parser, stream_captured_sid, stream_saw_jsonl, stream_final_response
        nonlocal stream_result_status, saw_codex_reasoning_delta, saw_codex_output_delta, codex_agent_message_count
        s = line.strip()
        if not s or not s.startswith("{"):
            return
        try:
            obj = json.loads(s)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, Mapping):
            return
        if controller == "antigravity":
            ev_name = obj.get("event")
            if ev_name in ("init", "step_update", "result"):
                stream_saw_jsonl = True
                raw_cid = obj.get("conversation_id")
                if not raw_cid and isinstance(obj.get("result"), Mapping):
                    raw_cid = obj["result"].get("conversation_id")
                if not raw_cid and isinstance(obj.get("step_update"), Mapping):
                    raw_cid = obj["step_update"].get("conversation_id")
                if isinstance(raw_cid, str) and _SAFE_SESSION_ID_RE.fullmatch(raw_cid.strip()):
                    stream_captured_sid = raw_cid.strip()
                if ev_name == "step_update":
                    su = obj.get("step_update")
                    if isinstance(su, Mapping):
                        st = str(su.get("step_type") or "").lower()
                        td_txt = su.get("text_delta")
                        if isinstance(td_txt, str) and td_txt:
                            if st in ("thought", "thinking", "reasoning"):
                                _emit_native_thinking(td_txt)
                            elif st == "agent_response":
                                stream_parser.feed(td_txt)
                elif ev_name == "result":
                    res_obj = obj.get("result")
                    if isinstance(res_obj, Mapping):
                        st_val = str(res_obj.get("status") or "").strip().upper()
                        if st_val:
                            stream_result_status = st_val
                        resp_txt = res_obj.get("response")
                        if isinstance(resp_txt, str) and resp_txt:
                            stream_final_response = resp_txt
        else:
            ev_type = str(obj.get("type") or "")
            if ev_type in (
                "thread.started",
                "turn.started",
                "turn.completed",
                "item.started",
                "item.updated",
                "item.completed",
                "response.reasoning_summary_text.delta",
                "response.output_text.delta",
            ):
                stream_saw_jsonl = True
                if ev_type == "response.reasoning_summary_text.delta":
                    d = obj.get("delta")
                    if isinstance(d, str) and d:
                        saw_codex_reasoning_delta = True
                        _emit_native_thinking(d)
                elif ev_type == "response.output_text.delta":
                    d = obj.get("delta")
                    if isinstance(d, str) and d:
                        saw_codex_output_delta = True
                        stream_parser.feed(d)
                elif ev_type == "item.completed":
                    item = obj.get("item")
                    if isinstance(item, Mapping):
                        itype = str(item.get("type") or "").lower()
                        if itype in ("reasoning", "thought", "thinking"):
                            if not saw_codex_reasoning_delta:
                                rtxt = _extract_codex_reasoning_text(item)
                                existing_t = "".join(native_thinking_parts)
                                if rtxt and rtxt not in existing_t:
                                    sep = "\n" if native_thinking_parts else ""
                                    _emit_native_thinking(sep + rtxt)
                        elif itype in ("agent_message", "message"):
                            mtxt = item.get("text")
                            if isinstance(mtxt, str) and mtxt:
                                codex_agent_message_count += 1
                                stream_final_response = mtxt
                                if saw_codex_output_delta and codex_agent_message_count == 1:
                                    # Current message was already streamed via output_text.delta
                                    saw_codex_output_delta = False
                                else:
                                    if codex_agent_message_count > 1:
                                        # Multi-step read-only tool turn: supersede earlier progress message
                                        reply_redactor.reset()
                                        _emit({"type": "reset", "controller": controller})
                                        stream_parser = _make_parser()
                                    stream_parser.feed(mtxt)
                                    saw_codex_output_delta = False

    def _on_stdout_chunk(stream_name: str, chunk: bytes) -> None:
        if stream_name != "stdout" or not chunk:
            return
        stream_raw_buf.extend(chunk)
        while True:
            nl_idx = stream_raw_buf.find(b"\n")
            if nl_idx < 0:
                break
            raw_line_bytes = bytes(stream_raw_buf[:nl_idx])
            del stream_raw_buf[:nl_idx + 1]
            _consume_jsonl_line(raw_line_bytes.decode("utf-8", errors="replace"))

    try:
        with ExitStack() as stack:
            if cli_public_dir is not None:
                try:
                    from .cli_contract import verified_cli_version
                    from .cli_trust import verified_cli
                except ImportError:
                    return None, f"{controller}_cli_untrusted_or_incompatible"

                try:
                    identity = stack.enter_context(verified_cli(
                        controller, pin, allow_opt_in=True, public_dir=cli_public_dir,
                    ))
                    verified_cli_version(controller, identity)
                    exe = identity["path"]
                except (OSError, ValueError):
                    return None, f"{controller}_cli_untrusted_or_incompatible"
                if deadline is not None:
                    effective_timeout = min(effective_timeout, deadline - time.monotonic())
                    if effective_timeout <= 0:
                        return None, f"{controller}_cli_deadline_exceeded"
            td = stack.enter_context(tempfile.TemporaryDirectory(prefix="teamup-lead-ro-"))
            td_path = Path(td)

            def _make_cmd(prompt_arg: str) -> list[str]:
                if controller == "codex":
                    return [
                        str(exe),
                        "exec",
                        "--json",
                        "--ephemeral",
                        "--ignore-user-config",
                        "--sandbox",
                        "read-only",
                        "-c",
                        'approval_policy="never"',
                        "-c",
                        "notify=[]",
                        "-c",
                        'windows.sandbox="mxc"',
                        "-c",
                        'model_reasoning_summary="auto"',
                        "--skip-git-repo-check",
                        "-C",
                        td,
                        prompt_arg,
                    ]
                out_cmd = [
                    str(exe),
                    "--print",
                    prompt_arg,
                    "--sandbox",
                    "--disable-slash-commands",
                    "--output-format",
                    "stream-json",
                    "--print-timeout",
                    f"{max(10, int(math.ceil(effective_timeout)))}s",
                ]
                if valid_resume:
                    out_cmd.extend(["--conversation", valid_resume])
                out_cmd.extend(["--add-dir", td])
                return out_cmd

            cmd = _make_cmd(safe_prompt)
            if os.name == "nt":
                prompt_cur = safe_prompt
                while len(subprocess.list2cmdline(cmd)) > 30000 and len(prompt_cur) > 512:
                    overflow = len(subprocess.list2cmdline(cmd)) - 29500
                    trim = max(256, overflow)
                    keep = max(512, len(prompt_cur) - trim)
                    head_keep = min(keep // 2, 4096)
                    tail_keep = max(256, keep - head_keep - 32)
                    prompt_cur = prompt_cur[:head_keep] + "\n...[truncated]...\n" + prompt_cur[-tail_keep:]
                    cmd = _make_cmd(prompt_cur)
            env = _scrub_cli_env()
            if os.name == "nt":
                from .headless_job import run_headless_process

                hp_kwargs: dict[str, Any] = {
                    "timeout": max(0.05, effective_timeout),
                    "output_limit": MAX_CLI_CAPTURE_BYTES,
                    "env": env,
                    "use_default_desktop": (controller == "codex"),
                }
                if on_event is not None:
                    hp_kwargs["on_output"] = _on_stdout_chunk
                if cancelled is not None:
                    hp_kwargs["cancelled"] = cancelled
                res = run_headless_process(cmd, td_path, **hp_kwargs)
                if res.status == "cancelled":
                    return None, f"{controller}_cli_cancelled"
                if res.status == "timeout":
                    return None, f"{controller}_cli_timeout"
                if res.status == "output_limit":
                    return None, f"{controller}_cli_output_limit"
                if res.status != "exited":
                    return None, f"{controller}_cli_{res.status}"
                returncode = int(res.exit_code)
                stdout_raw = res.stdout.decode("utf-8", errors="replace")
            else:
                cp = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    cwd=td,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=effective_timeout,
                    **windows_no_window_kwargs(),
                )
                returncode = int(cp.returncode)
                stdout_raw = cp.stdout or ""
    except subprocess.TimeoutExpired:
        return None, f"{controller}_cli_timeout"
    except (OSError, ValueError) as exc:
        return None, f"{controller}_cli_error:{type(exc).__name__}"

    if returncode != 0:
        return None, f"{controller}_cli_exit_{returncode}"
    # Flush any residual buffered bytes, or replay full stdout_raw (bounded by MAX_CLI_CAPTURE_BYTES)
    # when running non-streaming so long JSONL streams are never truncated at 64KB before parsing.
    if stream_raw_buf:
        tail_line = bytes(stream_raw_buf).decode("utf-8", errors="replace")
        stream_raw_buf.clear()
        if tail_line.strip():
            _consume_jsonl_line(tail_line)
    elif not stream_saw_jsonl and stdout_raw.strip():
        for raw_line in stdout_raw.splitlines():
            _consume_jsonl_line(raw_line)

    if stream_saw_jsonl:
        if controller == "antigravity" and stream_result_status and stream_result_status != "SUCCESS":
            thinking_redactor.reset()
            reply_redactor.reset()
            return None, f"{controller}_cli_status_{stream_result_status.lower()}"
        captured_sid = stream_captured_sid if controller == "antigravity" else ""
        had_streamed_parts = bool(stream_parser._raw_parts)
        if not had_streamed_parts and stream_final_response:
            stream_parser.feed(stream_final_response)
        tag_thinking, reply_body, meta_dict = stream_parser.finalize()
        thinking_redactor.flush()
        reply_redactor.flush()
        # Authoritative final response (AGY result.response / Codex item.completed agent_message)
        # MUST replace (tag_thinking, reply_body, meta_dict) as a pair even when earlier deltas
        # streamed prose or provisional metadata, so stale early meta never leaks into a plain
        # diagnostic final frame.
        if had_streamed_parts and stream_final_response:
            auth_parser = _DiscussStreamParser(expect_bakeoff_json=expect_bakeoff_json)
            auth_parser.feed(stream_final_response)
            auth_thinking, auth_reply, auth_meta = auth_parser.finalize()
            if auth_reply or auth_meta is not None:
                tag_thinking = auth_thinking
                reply_body = auth_reply
                meta_dict = auth_meta
        combined_thinking_parts = [p for p in ("".join(native_thinking_parts).strip(), tag_thinking) if p]
        combined_thinking = sanitize_transcript_text(
            _redact_complete_text("\n".join(combined_thinking_parts)),
            max_chars=MAX_DISCUSS_THINKING_CHARS,
        )
        if meta_dict is not None and not reply_body and isinstance(meta_dict.get("reply"), str):
            reply_body = meta_dict["reply"].strip()
        if expect_bakeoff_json and meta_dict is not None and ("summary" in meta_dict or "comparison" in meta_dict) and not reply_body:
            out_syn = dict(meta_dict)
            out_syn.pop("_capturedSessionId", None)
            if captured_sid:
                out_syn["_capturedSessionId"] = captured_sid
            return out_syn, ""
        # Embedded JSON extraction is strictly limited to synthesize_bakeoff calls so a
        # natural-language discuss reply containing a JSON example can never be overwritten
        # or granted dispatch eligibility.
        if expect_bakeoff_json and meta_dict is None and reply_body:
            embedded = _extract_json_object(reply_body)
            if isinstance(embedded, Mapping) and (
                "summary" in embedded or "comparison" in embedded
            ):
                out_emb = dict(embedded)
                out_emb.pop("_capturedSessionId", None)
                if combined_thinking and not out_emb.get("thinking"):
                    out_emb["thinking"] = combined_thinking
                if captured_sid:
                    out_emb["_capturedSessionId"] = captured_sid
                return out_emb, ""
        if reply_body:
            out_obj: dict[str, Any] = dict(meta_dict) if isinstance(meta_dict, Mapping) else {}
            out_obj.pop("_capturedSessionId", None)
            out_obj["reply"] = sanitize_transcript_text(
                _redact_complete_text(reply_body),
                max_chars=MAX_DISCUSS_TURN_CHARS,
            )
            if combined_thinking:
                out_obj["thinking"] = combined_thinking
            if captured_sid:
                out_obj["_capturedSessionId"] = captured_sid
            return out_obj, ""
        return None, f"{controller}_cli_unparseable_output"

    stdout_text = stdout_raw[:MAX_CLI_STDOUT_BYTES]
    captured_sid = ""
    # Legacy single-envelope / raw text / mock stdout compatibility path (preserve leading indentation
    # so 4-space/tab indented examples obey the exact same standalone-line rule as JSONL).
    if controller == "antigravity":
        try:
            outer = json.loads(stdout_text.strip())
            if isinstance(outer, Mapping) and "reply" not in outer:
                outer_status = str(outer.get("status") or "").strip().upper()
                if outer_status and outer_status != "SUCCESS":
                    return None, f"{controller}_cli_status_{outer_status.lower()}"
                if outer_status == "SUCCESS":
                    raw_cid = outer.get("conversation_id")
                    if isinstance(raw_cid, str) and _SAFE_SESSION_ID_RE.fullmatch(raw_cid.strip()):
                        captured_sid = raw_cid.strip()
                    outer_resp = outer.get("response")
                    if isinstance(outer_resp, str) and outer_resp.strip():
                        stdout_text = outer_resp
        except (ValueError, RecursionError):
            pass

    legacy_parser = _DiscussStreamParser(expect_bakeoff_json=expect_bakeoff_json)
    legacy_parser.feed(stdout_text)
    tag_thinking, reply_body, meta_dict = legacy_parser.finalize()
    if meta_dict is not None:
        out_parsed = dict(meta_dict)
        out_parsed.pop("_capturedSessionId", None)
        if reply_body and ("reply" not in out_parsed or legacy_parser.state != "legacy_json"):
            out_parsed["reply"] = sanitize_transcript_text(
                _redact_complete_text(reply_body),
                max_chars=MAX_DISCUSS_TURN_CHARS,
            )
        elif isinstance(out_parsed.get("reply"), str):
            out_parsed["reply"] = sanitize_transcript_text(
                _redact_complete_text(out_parsed["reply"]),
                max_chars=MAX_DISCUSS_TURN_CHARS,
            )
        if tag_thinking and not out_parsed.get("thinking"):
            out_parsed["thinking"] = sanitize_transcript_text(
                _redact_complete_text(tag_thinking),
                max_chars=MAX_DISCUSS_THINKING_CHARS,
            )
        elif isinstance(out_parsed.get("thinking"), str) and out_parsed["thinking"]:
            out_parsed["thinking"] = sanitize_transcript_text(
                _redact_complete_text(out_parsed["thinking"]),
                max_chars=MAX_DISCUSS_THINKING_CHARS,
            )
        if captured_sid:
            out_parsed["_capturedSessionId"] = captured_sid
        return out_parsed, ""
    # Embedded JSON extraction on legacy transports is likewise strictly limited to synthesize_bakeoff.
    if expect_bakeoff_json:
        parsed = _extract_json_object(stdout_text)
        if isinstance(parsed, Mapping) and ("summary" in parsed or "comparison" in parsed):
            out_leg_syn = dict(parsed)
            out_leg_syn.pop("_capturedSessionId", None)
            if captured_sid:
                out_leg_syn["_capturedSessionId"] = captured_sid
            return out_leg_syn, ""
    if reply_body:
        out_msg: dict[str, Any] = {
            "reply": sanitize_transcript_text(_redact_complete_text(reply_body), max_chars=MAX_DISCUSS_TURN_CHARS)
        }
        if tag_thinking:
            out_msg["thinking"] = sanitize_transcript_text(
                _redact_complete_text(tag_thinking),
                max_chars=MAX_DISCUSS_THINKING_CHARS,
            )
        if captured_sid:
            out_msg["_capturedSessionId"] = captured_sid
        return out_msg, ""
    if stdout_text.strip() and not stdout_text.lstrip().startswith("{"):
        out_msg = {"reply": sanitize_transcript_text(_redact_complete_text(stdout_text), max_chars=MAX_DISCUSS_TURN_CHARS)}
        if captured_sid:
            out_msg["_capturedSessionId"] = captured_sid
        return out_msg, ""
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
    lead_role: str | None = None,
    preferred_controller: str | None = None,
    allowed_roles: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build a multi-worker bake-off dispatch draft with strictly disjoint proposal file paths."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    clean_topic = re.sub(r"[\r\n\t]+", " ", topic).strip()

    effective_lead = _resolve_lead_role(lead_role, preferred_controller) or "codex"
    base_workers = _worker_roles_for_lead(effective_lead)
    if allowed_roles is not None:
        allowed_ordered = [
            str(r).strip().lower()
            for r in allowed_roles
            if isinstance(r, str) and r.strip() and str(r).strip().lower() != effective_lead
        ]
        allowed_set = set(allowed_ordered)
        ordered = [r for r in base_workers if r in allowed_set]
        for r in allowed_ordered:
            if r not in ordered:
                ordered.append(r)
        allowed_workers = tuple(ordered)
    else:
        allowed_workers = base_workers

    projected = _project_quotas(quotas, today=today)
    if participants is not None:
        chosen = _normalize_role_list(participants, allowed=allowed_workers)
        if len(chosen) < 2:
            raise ValueError("bakeoff_requires_at_least_two_participants")
    else:
        scope_guess = _infer_scope(clean_topic)
        if scope_guess == "backend":
            pref = ["dsh", "opencode"]
        elif scope_guess == "frontend":
            pref = ["kimicode", "kimiwork"]
        else:
            pref = ["dsh", "kimicode"]
        chosen = [r for r in pref if r in allowed_workers]
        for r in allowed_workers:
            if len(chosen) >= 2:
                break
            if r not in chosen:
                chosen.append(r)
        if len(chosen) < 2:
            raise ValueError("bakeoff_requires_at_least_two_participants")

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

    # Reserve the lead controller so coordinator is never assigned as a competing bake-off worker.
    used_roles: set[str] = {effective_lead}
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
                peer = _select_healthy_peer(
                    role,
                    projected,
                    used_roles=used_roles,
                    allowed_pool=allowed_workers if allowed_roles is not None else None,
                )
                if peer is not None and peer != effective_lead and peer not in used_roles and peer not in final_roles:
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
            f"评审维度：{'、'.join(criteria_list)}；主题：{clean_topic[:2000]}）"
        )[:2400],
        "taskRef": task_ref,
        "topicHash": topic_hash,
        "leadRole": effective_lead,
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
        text = sanitize_transcript_text(content, max_chars=MAX_DISCUSS_TURN_CHARS)
        if not text:
            continue
        if role == "user":
            has_user = True
        cleaned.append({"role": role, "content": text})
    if not has_user:
        raise ValueError("at least one non-empty user message is required")
    return cleaned


def _synthesize_discussion_brief(
    cleaned_messages: list[dict[str, str]],
    *,
    model_conclusion: str = "",
    model_constraints: Iterable[str] | None = None,
    prior_constraints: Sequence[str] = (),
    prior_goal: str = "",
) -> tuple[str, str]:
    """Build bounded goal + chosen option definition + prior constraints across ALL turns."""
    user_turns = [t["content"] for t in cleaned_messages if t["role"] == "user"]
    assistant_turns = [t["content"] for t in cleaned_messages if t["role"] == "assistant"]
    latest_user = user_turns[-1]

    substantive_goal = sanitize_draft_text(prior_goal, max_chars=120) if prior_goal else ""
    if not substantive_goal:
        for msg in user_turns:
            first_line = sanitize_draft_text(msg.splitlines()[0], max_chars=120)
            if first_line and not _BARELY_CONFIRMED_RE.match(first_line):
                substantive_goal = first_line
                break
    if not substantive_goal:
        substantive_goal = sanitize_draft_text(latest_user, max_chars=80)

    # Carry forward ALL early & durable mandatory constraints across every turn
    early_mandatory = _extract_constraints_from_turns(user_turns, prior_constraints=prior_constraints)

    prior_notes: list[str] = []
    for msg in user_turns[:-1]:
        s = sanitize_draft_text(re.sub(r"\s+", " ", msg), max_chars=260)
        if s and s not in prior_notes:
            prior_notes.append(s)

    choice_tokens = re.findall(r"(?:方案\s*[A-Za-z0-9]+|option\s*[A-Za-z0-9]+)", latest_user, re.IGNORECASE)
    selected_def = sanitize_draft_text(re.sub(r"\s+", " ", model_conclusion), max_chars=360) if model_conclusion else ""
    if not selected_def and assistant_turns:
        for asst in reversed(assistant_turns):
            for line in asst.splitlines():
                clean_l = sanitize_draft_text(re.sub(r"\s+", " ", line), max_chars=220)
                if not clean_l:
                    continue
                if choice_tokens and any(tok.replace(" ", "").casefold() in clean_l.replace(" ", "").casefold() for tok in choice_tokens):
                    selected_def = clean_l if not selected_def else f"{selected_def}；{clean_l}"
            if selected_def:
                selected_def = selected_def[:360]
                break
        if not selected_def:
            selected_def = sanitize_draft_text(re.sub(r"\s+", " ", assistant_turns[-1]), max_chars=260)

    merged_constraints: list[str] = list(early_mandatory)
    if model_constraints is not None:
        for c in model_constraints:
            sc = sanitize_draft_text(c, max_chars=180)
            if sc and sc not in merged_constraints:
                merged_constraints.append(sc)

    parts = [f"目标：{substantive_goal}"]
    if merged_constraints:
        parts.append("硬约束：" + "；".join(merged_constraints[:24]))
    if selected_def:
        parts.append(f"已选方案：{selected_def}")
    if not merged_constraints and prior_notes:
        parts.append("前文约束：" + "；".join(prior_notes[-2:]))
    latest_clean = sanitize_draft_text(re.sub(r"\s+", " ", latest_user), max_chars=240)
    if latest_clean and latest_clean != substantive_goal:
        parts.append(f"确认：{latest_clean}")

    brief = sanitize_draft_text(" | ".join(parts), max_chars=2000)
    return substantive_goal[:60], brief


def discuss_with_lead(
    messages: list[Mapping[str, Any]],
    *,
    mode: str = "discuss",
    quotas: Mapping[str, Any] | None = None,
    preferred_roles: Iterable[str] | None = None,
    local_discusser: Any = None,
    enable_local_cli: bool = False,
    cli_pins: Mapping[str, Mapping[str, Any]] | None = None,
    require_pin: bool = False,
    cli_public_dir: Path | None = None,
    resume_session_id: str = "",
    resume_controller: str = "",
    discussion_state: Mapping[str, Any] | None = None,
    deadline: float | None = None,
    timeout_sec: float = DEFAULT_DISCUSS_TIMEOUT_SEC,
    today: date | None = None,
    preferred_controller: str | None = None,
    lead_role: str | None = None,
    allowed_roles: Iterable[str] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Conduct a read-only multi-turn architecture/solution discussion owned by Lead."""
    if mode not in ("discuss", "bakeoff"):
        raise ValueError("mode must be 'discuss' or 'bakeoff'")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec must be a positive finite number")
    timeout_val = float(timeout_sec)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_sec must be a positive finite number")

    chosen_lead = _resolve_lead_role(lead_role, preferred_controller)
    effective_lead = chosen_lead or "codex"
    base_workers = _worker_roles_for_lead(effective_lead)
    if allowed_roles is not None:
        allowed_ordered = [
            str(r).strip().lower()
            for r in allowed_roles
            if isinstance(r, str) and r.strip() and str(r).strip().lower() != effective_lead
        ]
        allowed_set = set(allowed_ordered)
        ordered = [r for r in base_workers if r in allowed_set]
        for r in allowed_ordered:
            if r not in ordered:
                ordered.append(r)
        allowed_workers = tuple(ordered)
    else:
        allowed_workers = base_workers
    bakeoff_pool = tuple(r for r in allowed_workers if r != effective_lead)

    cleaned_messages = _validate_discuss_messages(messages)
    latest_user = next(
        t["content"] for t in reversed(cleaned_messages) if t["role"] == "user"
    )
    projected = _project_quotas(quotas, today=today)
    if chosen_lead is not None:
        other_ctrl = "antigravity" if chosen_lead == "codex" else "codex"
        controller_order: tuple[str, ...] = (chosen_lead, other_ctrl)
    else:
        controller_order = _controller_order_for_quotas(projected)

    explicit_pref = _normalize_role_list(preferred_roles, allowed=allowed_workers)
    if preferred_roles is not None and any(
        isinstance(r, str) and r.strip() and r.strip().lower() not in allowed_workers
        for r in preferred_roles
    ):
        raise ValueError("invalid_preferred_role")

    rule_baseline = _rule_plan(
        " ".join(t["content"] for t in cleaned_messages if t["role"] == "user")[-800:],
        {
            "target_roles": set(explicit_pref),
            "mentioned_roles": _detect_mentioned_roles(latest_user) - {effective_lead},
        },
    )
    raw_rule_roles = [sub["role"] for sub in rule_baseline["subtasks"] if sub.get("role") and sub.get("role") != effective_lead]
    baseline_roles = explicit_pref or [r for r in raw_rule_roles if r in allowed_workers]
    need_min_two = (
        len(baseline_roles) < 2
        and (
            (mode == "bakeoff")
            or (not baseline_roles)
            or (not explicit_pref and len(raw_rule_roles) >= 2)
        )
    )
    if need_min_two:
        for candidate in bakeoff_pool:
            if len(baseline_roles) >= 2:
                break
            if candidate not in baseline_roles:
                baseline_roles.append(candidate)

    advanced_state = advance_discussion_state(discussion_state, cleaned_messages)
    prior_goal = advanced_state["pinnedGoal"]
    dispatch_locked = bool(advanced_state["dispatchLocked"])
    durable_constraints = list(advanced_state["constraints"])

    pinned_spec = _extract_pinned_spec(cleaned_messages, mode=mode)
    carryforward = _extract_dynamic_carryforward(
        cleaned_messages,
        mode=mode,
        prior_constraints=durable_constraints,
        dispatch_locked=dispatch_locked,
    )
    prefix_sha256 = compute_prefix_sha256(LEAD_DISCUSS_STATIC_PREFIX, pinned_spec)
    context_ratio = estimate_context_ratio(cleaned_messages)
    reuse_eligible = context_ratio < SESSION_REUSE_CONTEXT_CAP
    resume_ctrl_clean = str(resume_controller or "").strip().lower()
    valid_resume_sid = (
        resume_session_id.strip()
        if reuse_eligible and isinstance(resume_session_id, str)
        and _SAFE_SESSION_ID_RE.fullmatch(resume_session_id.strip())
        and (not resume_ctrl_clean or resume_ctrl_clean == "antigravity")
        else ""
    )
    session_reused = False
    returned_session_id = ""

    ctx: dict[str, Any] = {
        "mode": mode,
        "messages": cleaned_messages[-10:],
        "quotas": projected,
        "preferred_roles": explicit_pref,
        "baseline_roles": list(baseline_roles),
        "pinnedSpec": pinned_spec,
        "carryforward": carryforward,
        "prefixSha256": prefix_sha256,
        "contextRatio": context_ratio,
        "resumeSessionId": valid_resume_sid,
    }

    cli_prompt = _build_discuss_cli_prompt(pinned_spec, cleaned_messages, carryforward=carryforward)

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

    effective_deadline = deadline if deadline is not None else (time.monotonic() + timeout_val)
    hit_deadline = False

    if callable(local_discusser):
        if cancelled is not None and cancelled():
            raise InterruptedError("lead_cancelled")
        rem = effective_deadline - time.monotonic()
        if deadline is not None and rem <= 0.0:
            raise TimeoutError("lead_timeout")
        ok, raw, err = _call_with_timeout(local_discusser, latest_user, ctx, max(0.01, min(timeout_val, max(0.01, rem))))
        if ok and _valid_discuss(raw):
            raw_resp = dict(raw)
            source = "custom_discusser"
            controller_used = str(raw_resp.get("controllerUsed") or "custom")
        else:
            if deadline is not None and err.startswith("timed out after"):
                hit_deadline = True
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
            if cancelled is not None and cancelled():
                raise InterruptedError("lead_cancelled")
            rem = effective_deadline - time.monotonic()
            if rem <= 0.0:
                if deadline is not None:
                    hit_deadline = True
                break
            ok, raw, err = _call_with_timeout(fn, latest_user, ctx, min(timeout_val, rem))
            if ok and raw is None:
                continue
            if ok and _valid_discuss(raw):
                raw_resp = dict(raw)
                source = "custom_discusser"
                controller_used = str(raw_resp.get("controllerUsed") or name)
                break
            if deadline is not None and err.startswith("timed out after"):
                hit_deadline = True
            warnings.append(f"主控 {name} 不可用（{err or 'invalid_output'}），尝试下一端。")
    elif enable_local_cli:
        # Windows Job Object cleanup can take five seconds after a timeout.
        # Keep that time and room to return the rules-based reply.
        cli_deadline = effective_deadline
        if deadline is not None:
            cli_deadline -= DISCUSS_CLI_REPLY_RESERVE_SEC

        def _emit_ev(ev_obj: dict[str, Any]) -> None:
            if on_event is not None:
                try:
                    on_event(ev_obj)
                except Exception:
                    pass

        for idx, name in enumerate(controller_order):
            if cancelled is not None and cancelled():
                raise InterruptedError("lead_cancelled")
            remaining = cli_deadline - time.monotonic()
            if remaining < 0.05:
                warnings.append("主控 CLI 时间预算不足，已切换规则辅助。")
                break
            rem_count = len(controller_order) - idx
            step_timeout = min(timeout_val, remaining / rem_count)
            _emit_ev({
                "type": "status",
                "controller": name,
                "stage": "connecting",
                "message": f"正在连接 {('Antigravity' if name == 'antigravity' else 'Codex')} 主控…" if idx == 0 else f"正在切换至 {('Antigravity' if name == 'antigravity' else 'Codex')} 主控…",
            })
            cli_kwargs: dict[str, Any] = {
                "timeout_sec": step_timeout,
                "deadline": cli_deadline,
                "cli_pins": cli_pins,
                "require_pin": require_pin,
                "cli_public_dir": cli_public_dir,
                "resume_session_id": valid_resume_sid if (
                    name == "antigravity" and (not resume_ctrl_clean or resume_ctrl_clean == name)
                ) else "",
            }
            if on_event is not None:
                cli_kwargs["on_event"] = on_event
            if cancelled is not None:
                cli_kwargs["cancelled"] = cancelled
            cli_out, cli_err = _run_local_lead_cli(
                name,
                cli_prompt,
                **cli_kwargs,
            )
            if cli_err == f"{name}_cli_cancelled" or (cancelled is not None and cancelled()):
                raise InterruptedError("lead_cancelled")
            if _valid_discuss(cli_out):
                raw_resp = cli_out
                source = "local_cli"
                controller_used = name
                if name == "antigravity" and valid_resume_sid:
                    session_reused = True
                cap_sid = str(cli_out.get("_capturedSessionId") or "").strip()
                if cap_sid and _SAFE_SESSION_ID_RE.fullmatch(cap_sid):
                    returned_session_id = cap_sid
                break
            warn_msg = f"主控 CLI {name} 不可用（{cli_err}），尝试回退。"
            warnings.append(warn_msg)
            _emit_ev({"type": "reset", "controller": name, "warning": warn_msg})

    if raw_resp is None and deadline is not None and (hit_deadline or time.monotonic() >= effective_deadline):
        raise TimeoutError("lead_timeout")

    raw_conclusion = str(raw_resp.get("conclusion") or "").strip() if raw_resp else ""
    raw_constraints = (
        raw_resp.get("constraints")
        if raw_resp and isinstance(raw_resp.get("constraints"), list)
        else None
    )
    inferred_title, synthesized_brief = _synthesize_discussion_brief(
        cleaned_messages,
        model_conclusion=raw_conclusion,
        model_constraints=raw_constraints,
        prior_constraints=durable_constraints,
        prior_goal=prior_goal,
    )

    thinking_text = ""
    if raw_resp is not None:
        reply_text = sanitize_transcript_text(
            redact_secrets_only(raw_resp["reply"]),
            max_chars=MAX_DISCUSS_TURN_CHARS,
        )
        raw_think = raw_resp.get("thinking")
        if isinstance(raw_think, str) and raw_think.strip():
            thinking_text = sanitize_transcript_text(
                redact_secrets_only(raw_think),
                max_chars=MAX_DISCUSS_THINKING_CHARS,
            )
        raw_title = raw_resp.get("title")
        clean_title = (
            sanitize_draft_text(raw_title, max_chars=60)
            if isinstance(raw_title, str) and raw_title.strip()
            else inferred_title
        )
        model_roles = _normalize_role_list(
            raw_resp.get("suggestedRoles")
            if isinstance(raw_resp.get("suggestedRoles"), list)
            else None,
            allowed=allowed_workers,
        )
        suggested_roles = explicit_pref or model_roles or list(baseline_roles)
        if mode == "bakeoff" and len(suggested_roles) < 2:
            for candidate in bakeoff_pool:
                if candidate not in suggested_roles:
                    suggested_roles.append(candidate)
                    if len(suggested_roles) >= 2:
                        break
        no_dispatch_intent = dispatch_locked
        # Local CLI output without an explicit boolean readyToDispatch stays unready so
        # untagged prose or malformed metadata never triggers accidental dispatch drafts.
        ready_to_dispatch = (
            False if no_dispatch_intent else (
                bool(raw_resp["readyToDispatch"])
                if isinstance(raw_resp.get("readyToDispatch"), bool)
                else (source != "local_cli")
            )
        )
        bakeoff_suggested = (
            bool(raw_resp["bakeoffSuggested"])
            if isinstance(raw_resp.get("bakeoffSuggested"), bool)
            else (False if (no_dispatch_intent or not ready_to_dispatch) else (mode == "bakeoff" or len(suggested_roles) >= 2))
        )
        if no_dispatch_intent or not ready_to_dispatch:
            bakeoff_suggested = False
    else:
        source = "rules_fallback"
        controller_used = "rules"
        clean_title = inferred_title
        suggested_roles = list(baseline_roles)
        scope_guess = _infer_scope(synthesized_brief)
        role_quota_notes: list[str] = []
        for r in suggested_roles:
            healthy, q_reason = _assess_role_quota(r, projected)
            if not healthy:
                role_quota_notes.append(f"{r}：{q_reason}")
        bakeoff_suggested = mode == "bakeoff" or len(suggested_roles) >= 2
        no_dispatch_intent = dispatch_locked
        unresolved = any(tok in latest_user for tok in _UNRESOLVED_DISCUSS_HINTS)
        cli_degraded = bool(enable_local_cli and warnings)
        ready_to_dispatch = False if (no_dispatch_intent or cli_degraded or (mode == "discuss" and unresolved)) else True
        if no_dispatch_intent or cli_degraded:
            bakeoff_suggested = False
        if cli_degraded:
            raw_reply = (
                "本轮主控 CLI 暂未返回有效回复，已临时降级为规则辅助（暂不自动生成派工草案）。\n"
                "可点击下方「重试主控」重新发起真实主控推理，或检查对应主控登录与配额状态。"
            )
        elif no_dispatch_intent:
            raw_reply = (
                f"收到讨论进展「{clean_title}」（当前仅做方案比较/讨论，暂不生成派工草案）。\n"
                f"当前已记录要点：{synthesized_brief}\n"
                "如需正式发起比稿或派工，请明确确认方案或去掉暂不派工限制。"
            )
        elif mode == "bakeoff":
            raw_reply = (
                f"主题「{clean_title}」已汇总前文约束并适合多端独立比稿（每人仅写入各自提案文件，互不覆盖）。\n"
                f"建议方案范围：{synthesized_brief}\n"
                f"推荐参与端：{', '.join(suggested_roles)}。"
            )
        elif not ready_to_dispatch:
            raw_reply = (
                f"收到讨论进展「{clean_title}」（尚未定稿，暂不生成派工草案）。\n"
                f"当前待收敛点：{synthesized_brief}\n"
                "请补充确认目标、方案取舍或约束条件后，再点击发起比稿或派工。"
            )
        else:
            raw_reply = (
                f"收到需求「{clean_title}」（当前归类：{scope_guess}，规则辅助总结）。\n"
                f"汇总约束与方案：{synthesized_brief}\n"
                f"建议执行端：{', '.join(suggested_roles)}。可继续补充约束，或直接「发起比稿」/「按此派工」。"
            )
        if role_quota_notes:
            raw_reply += "\n配额提醒：" + "；".join(role_quota_notes)
        reply_text = sanitize_transcript_text(raw_reply, max_chars=MAX_DISCUSS_TURN_CHARS)

    bakeoff_draft = None
    dispatch_draft = None
    if not allowed_workers or not suggested_roles:
        ready_to_dispatch = False
        if not allowed_workers:
            warnings.append("当前无已启用的执行角色，暂无法生成可执行派工草案。")
    if ready_to_dispatch:
        if len(suggested_roles) >= 2:
            bakeoff_draft = build_bakeoff_draft(
                synthesized_brief,
                suggested_roles,
                quotas=quotas,
                title=f"比稿：{clean_title}",
                today=today,
                allow_quota_switch=False,
                lead_role=effective_lead,
                allowed_roles=allowed_workers,
            )
        dispatch_plan = plan_task_dispatch(
            synthesized_brief,
            quotas=quotas,
            target_roles=suggested_roles,
            local_planner=lambda p, c: _rule_plan(
                p,
                {**c, "target_roles": set(suggested_roles), "allowed_roles": list(allowed_workers)},
            ),
            today=today,
            lead_role=chosen_lead,
            allowed_roles=allowed_workers,
        )
        for dp_warn in dispatch_plan.get("warnings") or ():
            if isinstance(dp_warn, str) and dp_warn.strip() and dp_warn not in warnings:
                warnings.append(dp_warn)
        plan_map = {
            sub["role"]: sanitize_draft_text(sub["deliverable"], max_chars=1200)
            for sub in dispatch_plan["subtasks"]
            if sub.get("role") and sub.get("deliverable")
        }
        if plan_map:
            # Align default suggestedRoles with resolved dispatch plan roles (e.g. after quota switch)
            # while bakeoff_draft above remains independently built for the user's bakeoff selection.
            resolved_roles = [r for r in plan_map if r != effective_lead]
            if resolved_roles:
                suggested_roles = resolved_roles
            dispatch_draft = {
                "title": sanitize_draft_text(clean_title or dispatch_plan["title"], max_chars=160),
                "scope": sanitize_draft_text(
                    f"{dispatch_plan['scope']} | {synthesized_brief}",
                    max_chars=2400,
                ),
                "plan": plan_map,
            }
        else:
            ready_to_dispatch = False

    return {
        "reply": reply_text,
        "thinking": thinking_text,
        "source": source,
        "controllerUsed": controller_used,
        "leadRole": chosen_lead or (controller_used if controller_used in CONTROLLERS else "codex"),
        "mode": mode,
        "title": clean_title,
        "suggestedRoles": suggested_roles,
        "bakeoffSuggested": bakeoff_suggested,
        "readyToDispatch": ready_to_dispatch,
        "discussionState": {
            "dispatchLocked": dispatch_locked,
            "constraints": durable_constraints,
            "pinnedGoal": (prior_goal or inferred_title)[:120],
        },
        "warnings": warnings,
        "bakeoffDraft": bakeoff_draft,
        "dispatchDraft": dispatch_draft,
        "cacheHints": {
            "prefixSha256": prefix_sha256,
            "pinnedSpec": pinned_spec,
            "contextRatio": context_ratio,
            "sessionReuseEligible": reuse_eligible,
            "shouldResetSession": not reuse_eligible,
            "sessionReused": session_reused,
            "returnedSessionId": returned_session_id if reuse_eligible else "",
        },
    }


def _extract_diff_evidence(proposal: Mapping[str, Any]) -> dict[str, Any]:
    raw_files = proposal.get("files") if isinstance(proposal.get("files"), list) else []
    paths: list[str] = []
    headings: list[str] = []
    key_points: list[str] = []
    added_lines = 0
    removed_lines = 0
    excerpt_parts: list[str] = []

    for item in raw_files:
        if not isinstance(item, Mapping):
            continue
        p = str(item.get("path") or "").strip()
        if p:
            paths.append(p)
        content_text = item.get("contentText")
        unified = item.get("unified") if isinstance(item.get("unified"), str) else item.get("diff")
        if isinstance(content_text, str) and content_text.strip():
            lines = content_text.splitlines()
            added_lines += len(lines)
            for line in lines:
                body = line.strip()
                if not body:
                    continue
                if body.startswith("#") and len(headings) < 6:
                    headings.append(body[:80])
                elif len(key_points) < 4:
                    key_points.append(body.lstrip("-* ").strip()[:120])
            if len("\n".join(excerpt_parts)) < 3600:
                excerpt_parts.append(f"--- {p} ---\n{content_text[:2000]}")
        elif isinstance(unified, str) and unified:
            for line in unified.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    added_lines += 1
                    body = line[1:].strip()
                    if not body:
                        continue
                    if body.startswith("#") and len(headings) < 6:
                        headings.append(body[:80])
                    elif len(key_points) < 4:
                        key_points.append(body.lstrip("-* ").strip()[:120])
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
                    elif stripped and len(key_points) < 4:
                        key_points.append(stripped.lstrip("-* ").strip()[:120])
                if isinstance(old_text, str) and old_text != new_text:
                    removed_lines += 1

    excerpt = "\n".join(excerpt_parts)[:4000]
    has_content = bool(headings or key_points)
    return {
        "files": paths,
        "headings": headings,
        "keyPoints": key_points,
        "addedLines": added_lines,
        "removedLines": removed_lines,
        "excerpt": excerpt,
        "hasContent": has_content,
    }


def synthesize_bakeoff(
    snapshot: Mapping[str, Any],
    proposals: Mapping[str, Mapping[str, Any]],
    *,
    prompt: str = "",
    quotas: Mapping[str, Any] | None = None,
    local_synthesizer: Any = None,
    enable_local_cli: bool = False,
    cli_pins: Mapping[str, Mapping[str, Any]] | None = None,
    require_pin: bool = False,
    cli_public_dir: Path | None = None,
    deadline: float | None = None,
    timeout_sec: float = DEFAULT_DISCUSS_TIMEOUT_SEC,
    today: date | None = None,
    lead_role: str | None = None,
    preferred_controller: str | None = None,
    allowed_roles: Iterable[str] | None = None,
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

    chosen_lead = _resolve_lead_role(lead_role, preferred_controller)
    effective_lead = chosen_lead or "codex"
    base_workers = _worker_roles_for_lead(effective_lead)
    if allowed_roles is not None:
        allowed_ordered = [
            str(r).strip().lower()
            for r in allowed_roles
            if isinstance(r, str) and r.strip() and str(r).strip().lower() != effective_lead
        ]
        allowed_set = set(allowed_ordered)
        ordered = [r for r in base_workers if r in allowed_set]
        for r in allowed_ordered:
            if r not in ordered:
                ordered.append(r)
        allowed_workers = tuple(ordered)
    else:
        allowed_workers = base_workers

    proposals_clean: dict[str, dict[str, Any]] = {}
    for raw_role, raw_prop in proposals.items():
        if not isinstance(raw_role, str):
            continue
        role = raw_role.strip().lower()
        if role not in allowed_workers or not isinstance(raw_prop, Mapping):
            continue
        ev = _extract_diff_evidence(raw_prop)
        receipts = raw_prop.get("receipts") if isinstance(raw_prop.get("receipts"), list) else []
        returned = (
            raw_prop.get("returned") is True
            or str(raw_prop.get("state") or "") == "handed-back"
            or any(isinstance(r, Mapping) and r.get("kind") == "returned" for r in receipts)
        )
        proposals_clean[role] = {
            "role": role,
            "state": str(raw_prop.get("state") or ""),
            "returned": bool(returned),
            "diffMode": str(raw_prop.get("diffMode") or "none"),
            "receiptCount": len(receipts),
            "files": ev["files"],
            "headings": ev["headings"],
            "keyPoints": ev["keyPoints"],
            "addedLines": ev["addedLines"],
            "removedLines": ev["removedLines"],
            "excerpt": ev["excerpt"],
            "hasContent": bool(ev["hasContent"]),
        }
    if not proposals_clean:
        raise ValueError("no_bakeoff_proposals")

    projected = _project_quotas(quotas, today=today)
    if chosen_lead is not None:
        other_ctrl = "antigravity" if chosen_lead == "codex" else "codex"
        controller_order: tuple[str, ...] = (chosen_lead, other_ctrl)
    else:
        controller_order = _controller_order_for_quotas(projected)
    ctx: dict[str, Any] = {
        "task_ref": task_ref,
        "prompt": sanitize_transcript_text(prompt, max_chars=800) if isinstance(prompt, str) else "",
        "proposals": proposals_clean,
        "quotas": projected,
    }
    topic_text = ctx["prompt"] or f"比稿任务 {task_ref}"

    bakeoff_pinned_spec = {
        "taskRef": task_ref,
        "participants": list(proposals_clean.keys()),
    }
    bakeoff_prefix_sha = compute_prefix_sha256(LEAD_BAKEOFF_STATIC_PREFIX, bakeoff_pinned_spec)
    digest_blocks = []
    for role, info in proposals_clean.items():
        digest_blocks.append(
            f"[{role}] returned={info['returned']} diffMode={info['diffMode']} "
            f"files={info['files']} headings={info['headings']} "
            f"+{info['addedLines']}/-{info['removedLines']}\n{info['excerpt']}"
        )
    cli_prompt = (
        LEAD_BAKEOFF_STATIC_PREFIX
        + "\n\n[PINNED_SPEC]\n"
        + json.dumps(bakeoff_pinned_spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n\n[PROPOSAL_EVIDENCE]\n"
        + f"Focus: {topic_text}\n"
        + "\n\n".join(digest_blocks)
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

    effective_deadline = deadline if deadline is not None else (time.monotonic() + timeout_val)
    hit_deadline = False

    if callable(local_synthesizer):
        rem = effective_deadline - time.monotonic()
        if deadline is not None and rem <= 0.0:
            raise TimeoutError("bakeoff_summary_timeout")
        ok, raw, err = _call_with_timeout(local_synthesizer, topic_text, ctx, max(0.01, min(timeout_val, max(0.01, rem))))
        if ok and _valid_syn(raw):
            raw_syn = dict(raw)
            source = "custom_synthesizer"
            controller_used = str(raw_syn.get("controllerUsed") or "custom")
        else:
            if deadline is not None and err.startswith("timed out after"):
                hit_deadline = True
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
            rem = effective_deadline - time.monotonic()
            if rem <= 0.0:
                if deadline is not None:
                    hit_deadline = True
                break
            ok, raw, err = _call_with_timeout(fn, topic_text, ctx, min(timeout_val, rem))
            if ok and raw is None:
                continue
            if ok and _valid_syn(raw):
                raw_syn = dict(raw)
                source = "custom_synthesizer"
                controller_used = str(raw_syn.get("controllerUsed") or name)
                break
            if deadline is not None and err.startswith("timed out after"):
                hit_deadline = True
            warnings.append(f"汇总端 {name} 不可用（{err or 'invalid_output'}），尝试回退。")
    elif enable_local_cli:
        cli_deadline = effective_deadline
        if deadline is not None:
            cli_deadline -= DISCUSS_CLI_REPLY_RESERVE_SEC
        for idx, name in enumerate(controller_order):
            remaining = cli_deadline - time.monotonic()
            if remaining < 0.05:
                warnings.append("主控汇总 CLI 时间预算不足，已切换规则汇总。")
                break
            rem_count = len(controller_order) - idx
            step_timeout = min(timeout_val, remaining / rem_count)
            cli_out, cli_err = _run_local_lead_cli(
                name,
                cli_prompt,
                timeout_sec=step_timeout,
                deadline=cli_deadline,
                cli_pins=cli_pins,
                require_pin=require_pin,
                cli_public_dir=cli_public_dir,
                expect_bakeoff_json=True,
            )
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

    if raw_syn is None and deadline is not None and (hit_deadline or time.monotonic() >= effective_deadline):
        raise TimeoutError("bakeoff_summary_timeout")

    fallback_rows: list[dict[str, Any]] = []
    scored: list[tuple[int, int, str]] = []
    ready_with_content = 0
    for role, info in proposals_clean.items():
        if not (info["returned"] and info["hasContent"]):
            strengths: list[str] = []
            risks: list[str] = [
                "已交回但暂无可读提案正文，暂不参与方案评价"
                if info["returned"]
                else f"尚未完成交回（当前状态：{info['state'] or 'unknown'}），暂不参与方案评价"
            ]
        else:
            ready_with_content += 1
            scored.append((1, info["addedLines"], role))
            strengths = [
                f"已提交交回回执（{info['receiptCount']} 份）",
                f"提案文件：{', '.join(info['files'])}（+{info['addedLines']}/-{info['removedLines']} 行）",
            ]
            if info["headings"]:
                strengths.append("方案结构：" + " / ".join(info["headings"][:3]))
            if info["keyPoints"]:
                strengths.append("核心要点：" + "；".join(info["keyPoints"][:2]))
            risks = []
        fallback_rows.append(
            {
                "role": role,
                "returned": info["returned"],
                "diffMode": info["diffMode"],
                "files": list(info["files"]),
                "headings": list(info["headings"]),
                "keyPoints": list(info["keyPoints"]),
                "strengths": strengths,
                "risks": risks,
            }
        )

    eligible_roles = {r for r, info in proposals_clean.items() if info["returned"] and info["hasContent"]}
    ineligible_roles = [r for r in proposals_clean if r not in eligible_roles]
    scored.sort(reverse=True)
    comparable = ready_with_content >= 2
    top_role = scored[0][2] if comparable and scored and scored[0][2] in eligible_roles else ""
    ready_count = sum(1 for info in proposals_clean.values() if info["returned"])

    _ROLE_ALIAS_MAP = {
        "dsh": ("dsh", "deepseek harness", "deepseek"),
        "kimicode": ("kimicode", "kimi code", "kimi-code", "kimi_code"),
        "opencode": ("opencode", "open code", "open-code", "open_code"),
        "kimiwork": ("kimiwork", "kimi work", "kimi-work", "kimi_work"),
        "antigravity": ("antigravity", "agy"),
        "codex": ("codex",),
        "zcode": ("zcode", "z-code", "z code", "z_code"),
    }
    _UNRETURNED_REF_RE = re.compile(
        r"尚未交回|未交回|待交回|未完成交回|尚未返回|还没交回|还未交回|还未返回|尚未提交|未提交|待提交|还未提交|还没提交|"
        r"仍在推进|未返回|暂无正文|无正文|空正文|未完成|剩余成员|余下成员|"
        r"第[3-9三四五六七八九][位个端名]|其他成员|另一[位个端名]成员|其余成员|"
        r"\bpending\b|\bunreturned\b|not\s+(?:yet\s+)?returned",
        re.IGNORECASE,
    )

    def _mentions_ineligible(text: str) -> bool:
        if not text or not ineligible_roles:
            return False
        low = text.casefold()
        any_kimi_eligible = bool(eligible_roles & {"kimicode", "kimiwork"})
        for r in ineligible_roles:
            aliases = list(_ROLE_ALIAS_MAP.get(r, (r,)))
            if r in ("kimicode", "kimiwork") and not any_kimi_eligible:
                aliases.append("kimi")
            for alias in aliases:
                if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", low):
                    return True
        return False

    def _mentions_unreturned_reference(text: str) -> bool:
        return bool(text and _UNRETURNED_REF_RE.search(text))

    def _clean_text_out(val: object, limit: int = 1200) -> str:
        if not isinstance(val, str):
            return ""
        text = sanitize_transcript_text(val, max_chars=limit)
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

    def _status_only_summary() -> str:
        ready_list = ", ".join(sorted(eligible_roles)) or "无"
        pending_list = ", ".join(f"{r}({proposals_clean[r]['state'] or 'pending'})" for r in ineligible_roles)
        base_msg = (
            f"已完成任务 {task_ref} 的只读比稿进展汇总（可比方案：{ready_list}；"
            f"已交回：{ready_count}/{len(proposals_clean)}，可读提案：{ready_with_content}/{len(proposals_clean)}）。"
        )
        if pending_list:
            base_msg += f" 待交回/无正文成员：{pending_list}（仅状态记录，不参与方案评价）。"
        return base_msg

    def _verified_comparable_summary(rec_role: str) -> str:
        ready_items: list[str] = []
        for r in sorted(eligible_roles):
            inf = proposals_clean[r]
            hd = " / ".join(inf["headings"][:2]) if inf["headings"] else ", ".join(inf["files"])
            ready_items.append(f"{r}（+{inf['addedLines']}/-{inf['removedLines']} 行：{hd}）")
        base_msg = (
            f"已完成任务 {task_ref} 的只读比稿进展汇总（已核验合格方案：{'；'.join(ready_items)}"
            + (f"；建议优先参考 {rec_role}" if rec_role in eligible_roles else "")
            + "）。"
        )
        if ineligible_roles:
            pending_list = ", ".join(f"{r}({proposals_clean[r]['state'] or 'pending'})" for r in ineligible_roles)
            base_msg += f" 待交回/无正文成员：{pending_list}（仅状态记录，不参与方案评价与推荐）。"
        return base_msg

    def _verified_recommendation(rec_role: str) -> str:
        if not rec_role or rec_role not in eligible_roles:
            return "请结合已核验的合格方案对比结果人工拍板。"
        rec_info = proposals_clean[rec_role]
        rec_files = ", ".join(rec_info["files"]) if rec_info["files"] else rec_role
        return (
            f"基于已核验的合格提案（{', '.join(sorted(eligible_roles))}），"
            f"建议优先参考 {rec_role} 的方案（{rec_files}）并人工拍板。"
        )

    if raw_syn is not None:
        if comparable:
            raw_rec_role = raw_syn.get("recommendedRole")
            rec_cand = raw_rec_role.strip().lower() if isinstance(raw_rec_role, str) else ""
            recommended_role = rec_cand if rec_cand in eligible_roles else top_role
            summary_text = _verified_comparable_summary(recommended_role)
            recommendation_text = _verified_recommendation(recommended_role)
        else:
            recommended_role = ""
            summary_text = _status_only_summary()
            recommendation_text = (
                f"当前已有 {ready_with_content}/{len(proposals_clean)} 端交回可读比稿提案，"
                "其余参与端仍在推进或尚无完整正文，暂不推荐胜者；待各端交回后再比较定稿。"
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
                if r not in eligible_roles:
                    # SECURITY / BLOCKER 3: Unreturned or content-less roles strictly emit neutral status only.
                    comp_by_role[r] = {
                        "role": r,
                        "returned": proposals_clean[r]["returned"],
                        "diffMode": proposals_clean[r]["diffMode"],
                        "files": list(proposals_clean[r]["files"]),
                        "headings": list(proposals_clean[r]["headings"]),
                        "keyPoints": list(proposals_clean[r]["keyPoints"]),
                        "strengths": [],
                        "risks": [
                            "已交回但暂无可读提案正文，暂不参与方案评价"
                            if proposals_clean[r]["returned"]
                            else f"尚未交回可读比稿提案（当前状态：{proposals_clean[r]['state'] or 'pending'}），暂不参与方案评价"
                        ],
                    }
                    continue
                # SECURITY: Always source file list strictly from sealed protected evidence, never model output.
                comp_by_role[r] = {
                    "role": r,
                    "returned": proposals_clean[r]["returned"],
                    "diffMode": proposals_clean[r]["diffMode"],
                    "files": list(proposals_clean[r]["files"]),
                    "headings": list(proposals_clean[r]["headings"]),
                    "keyPoints": list(proposals_clean[r]["keyPoints"]),
                    "strengths": [
                        s
                        for s in _clean_list_out(row.get("strengths"), [], limit=240, max_items=6)
                        if not _mentions_ineligible(s) and not _mentions_unreturned_reference(s)
                    ],
                    "risks": [
                        rk
                        for rk in _clean_list_out(row.get("risks"), [], limit=240, max_items=6)
                        if not _mentions_ineligible(rk) and not _mentions_unreturned_reference(rk)
                    ],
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
            f"已完成任务 {task_ref} 的只读比稿进展汇总（参与端：{', '.join(proposals_clean.keys())}，"
            f"已交回：{ready_count}/{len(proposals_clean)}，可读提案：{ready_with_content}/{len(proposals_clean)}）。"
        )
        if comparable and top_role:
            recommended_role = top_role
            recommendation_text = (
                f"已有 {ready_with_content} 端提交封存比稿提案，其中 {top_role} 论证较充分，"
                "可结合上方各端结构与要点对比后由人工定稿。"
            )
        else:
            recommended_role = ""
            recommendation_text = (
                f"当前已有 {ready_with_content}/{len(proposals_clean)} 端交回可读提案，"
                "尚不足两份可对比方案，暂不推荐胜者；请等待成员交回后重新汇总。"
            )
        comparison_rows = fallback_rows

    return {
        "taskRef": task_ref,
        "source": source,
        "controllerUsed": controller_used,
        "leadRole": chosen_lead or (controller_used if controller_used in CONTROLLERS else "codex"),
        "summary": summary_text,
        "recommendation": recommendation_text,
        "recommendedRole": recommended_role,
        "participants": list(proposals_clean.keys()),
        "comparison": comparison_rows,
        "warnings": warnings,
        "cacheHints": {"prefixSha256": bakeoff_prefix_sha},
    }


def _is_safe_rel_path(path: object) -> bool:
    if not isinstance(path, str):
        return False
    p = path.strip()
    if not p or p.startswith("/") or "\\" in p or ":" in p or not _SAFE_REL_PATH_RE.fullmatch(p):
        return False
    return all(part not in ("", ".", "..") for part in p.split("/"))


def derive_bakeoff_authors(
    plan: Any,
    *,
    lead_role: str = "codex",
    exclusive_paths: Mapping[str, Iterable[str] | str] | None = None,
) -> list[str]:
    """Derive the canonical bake-off author list shared by dispatch, projection, and summary."""
    effective_lead = _resolve_lead_role(lead_role) or "codex"
    roles_in_plan: list[str] = []
    paths_by_role: dict[str, list[str]] = {}
    saw_inline_paths = False

    def _add_role(role_name: str) -> None:
        if role_name in ROLES and role_name not in roles_in_plan:
            roles_in_plan.append(role_name)

    def _merge_paths(role_name: str, raw_paths: object) -> None:
        if raw_paths is None:
            return
        nonlocal saw_inline_paths
        if isinstance(raw_paths, str):
            items: list[object] = [raw_paths]
        elif isinstance(raw_paths, Iterable) and not isinstance(raw_paths, (bytes, Mapping)):
            items = list(raw_paths)
        else:
            return
        saw_inline_paths = True
        cleaned = paths_by_role.setdefault(role_name, [])
        for p in items:
            if isinstance(p, str):
                ps = p.strip()
                if _is_safe_rel_path(ps) and ps not in cleaned:
                    m = _BAKEOFF_PROPOSAL_PATH_RE.fullmatch(ps)
                    if m is not None and m.group(2) != role_name:
                        continue
                    cleaned.append(ps)

    if isinstance(plan, Mapping):
        if isinstance(plan.get("subtasks"), list):
            for sub in plan["subtasks"]:
                if isinstance(sub, Mapping):
                    r = str(sub.get("role") or sub.get("participant") or "").strip().lower()
                    if r in ROLES:
                        _add_role(r)
                        _merge_paths(
                            r,
                            sub.get("exclusivePaths")
                            or sub.get("exclusive_paths")
                            or sub.get("proposalPath"),
                        )
        elif isinstance(plan.get("plan"), (Mapping, list)):
            inner = plan["plan"]
            if isinstance(inner, Mapping):
                for k in inner:
                    _add_role(str(k).strip().lower())
            else:
                for item in inner:
                    if isinstance(item, Mapping):
                        r = str(item.get("participant") or item.get("role") or "").strip().lower()
                        if r in ROLES:
                            _add_role(r)
                            _merge_paths(
                                r,
                                item.get("exclusive_paths")
                                or item.get("exclusivePaths")
                                or item.get("proposalPath"),
                            )
        else:
            for k in plan:
                _add_role(str(k).strip().lower())
        if isinstance(plan.get("exclusivePaths"), Mapping):
            for k, v in plan["exclusivePaths"].items():
                _merge_paths(str(k).strip().lower(), v)
    elif isinstance(plan, Iterable) and not isinstance(plan, (str, bytes)):
        for item in plan:
            if isinstance(item, Mapping):
                r = str(item.get("participant") or item.get("role") or "").strip().lower()
                if r in ROLES:
                    _add_role(r)
                    _merge_paths(
                        r,
                        item.get("exclusive_paths")
                        or item.get("exclusivePaths")
                        or item.get("proposalPath"),
                    )
            elif isinstance(item, str):
                _add_role(item.strip().lower())

    has_explicit_ep = exclusive_paths is not None
    if isinstance(exclusive_paths, Mapping):
        for raw_role, raw_paths in exclusive_paths.items():
            r = str(raw_role).strip().lower()
            if r in ROLES:
                _merge_paths(r, raw_paths)

    authors: list[str] = []
    for role in roles_in_plan:
        if role == effective_lead:
            continue
        role_paths = paths_by_role.get(role) or []
        if role == "codex":
            if effective_lead == "antigravity" and role_paths:
                authors.append(role)
            continue
        if has_explicit_ep or saw_inline_paths:
            if role_paths:
                authors.append(role)
        else:
            authors.append(role)
    return authors

from .lead_router_blueprint import (
    _BLUEPRINT_BACKEND_DIRS,
    _BLUEPRINT_FRONTEND_DIRS,
    _BLUEPRINT_FRONTEND_EXTS,
    _BLUEPRINT_RUNTIME_NAMES,
    _BLUEPRINT_SKIP_DIRS,
    _BP_CLAUSE_MARKER_RE,
    _BP_CREATE_MARKER_RE,
    _BP_REF_OR_NEG_MARKER_RE,
    _BP_SUFFIX_REF_GAP_RE,
    _BP_WRITE_MARKER_RE,
    _FILE_EXT_RE,
    _KNOWN_FILE_EXTS,
    _QUOTED_PATH_RE,
    _SLASH_PATH_RE,
    _SPACED_PATH_RE,
    _assign_blueprint_paths,
    _blueprint_worker_mentions,
    _build_blueprint_strategies,
    _discover_repo_spaced_paths,
    _discover_repo_top_dirs,
    _extract_host_model_ids,
    _extract_paths_from_segment,
    _extract_prompt_target_paths,
    _infer_complexity_tier,
    _is_frontend_path,
    _normalize_blueprint_exclusive_path,
    _validate_model_override_value,
    build_blueprint,
    compute_blueprint_digest,
    revise_blueprint,
)
