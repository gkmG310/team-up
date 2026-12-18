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

MAX_DISCUSS_THINKING_CHARS = 4000
MAX_DISCUSS_TURN_CHARS = 2400
MAX_CLI_STDOUT_BYTES = 65536
MAX_CLI_CAPTURE_BYTES = 4 * 1024 * 1024
_PIN_SHA_CACHE_LOCK = threading.Lock()
_PIN_SHA_CACHE: dict[str, tuple[int, int, str]] = {}
SESSION_REUSE_CONTEXT_CAP = 0.70
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:-]{3,127}$")

LEAD_DISCUSS_STATIC_PREFIX = (
    "You are TeamUp's Lead coordinator helping the user analyze, troubleshoot, and design "
    "BEFORE dispatching workers. Operate strictly READ-ONLY: do NOT write code, edit files, "
    "or execute repo mutations.\n"
    "Rules:\n"
    "1. Always answer the user's LATEST message directly and naturally in concise Chinese (<=2200 chars). "
    "If the user switches topic, asks a meta/diagnostic question, or asks for an explanation, answer THAT "
    "question directly and set readyToDispatch=false instead of forcing a dispatch plan.\n"
    "2. When continuing the active engineering plan, preserve prior settled constraints and the chosen option "
    "definition in 'conclusion' and 'constraints'.\n"
    "3. Prefer assigning \"codex\" as primary executor for high-difficulty backend architecture, concurrency, "
    "security, and core-engine tasks when Codex quota is healthy.\n"
    "4. Output in this exact 3-part format (no outer markdown fence):\n"
    "<thinking>\n"
    "2-4 concise Chinese bullet points showing your reasoning (user intent, key trade-offs, whether ready to dispatch).\n"
    "</thinking>\n"
    "<concise natural Chinese reply directly answering the user>\n"
    "<teamup_meta>{\"title\":\"<short title <=40 chars>\","
    "\"conclusion\":\"<concrete chosen option & scope when ready, else empty string>\","
    "\"constraints\":[\"<hard constraints to preserve in formal draft>\"],"
    "\"suggestedRoles\":[\"dsh\",\"kimicode\"],"
    "\"bakeoffSuggested\":false,"
    "\"readyToDispatch\":false}</teamup_meta>"
)

LEAD_BAKEOFF_STATIC_PREFIX = (
    "You are TeamUp's Lead coordinator doing a strictly READ-ONLY comparison of sealed worker "
    "bake-off proposals.\n"
    "Rules:\n"
    "1. Evaluate strictly from the sealed proposal evidence below; do NOT invent filenames or unverified claims.\n"
    "2. Recommend a winner ONLY when >=2 roles have returned readable proposal content; otherwise set recommendedRole to empty string.\n"
    "3. Reply in concise Chinese with ONLY valid JSON (no markdown fence):\n"
    '{"summary":"<2-4 sentences overview>",'
    '"recommendation":"<factual recommendation & trade-off>",'
    '"recommendedRole":"<role or empty string>",'
    '"comparison":[{"role":"dsh","strengths":["..."],"risks":["..."]}]}'
)
_BARELY_CONFIRMED_RE = re.compile(
    r"^(?:好的|好|行|可以|确认|同意|就这么定|按?(?:方案\s*[A-Za-z0-9]+|第一个|第二个|前者|后者|上面)|continue|ok|yes)[。！!,.，\s]*$",
    re.IGNORECASE,
)
_UNRESOLVED_DISCUSS_HINTS: tuple[str, ...] = (
    "还没定", "未定", "待确认", "不确定", "暂不派工", "先不派工", "先聊聊", "再讨论", "再看看", "先讨论",
)
_EXPLICIT_NO_DISPATCH_HINTS: tuple[str, ...] = (
    "不要派工", "别派工", "不派工", "先不要派", "先别派", "暂不派工", "暂不提交",
    "只比较", "只对比", "先比较", "先对比", "仅讨论", "只讨论", "只分析",
)
_EXPLICIT_UNLOCK_DISPATCH_HINTS: tuple[str, ...] = (
    "可以派工", "开始派工", "发起派工", "按此派工", "确认派工", "批准派工",
    "进入派工", "正式派工", "可以比稿", "开始比稿", "发起比稿", "确认比稿",
    "正式比稿", "确认执行", "立即执行", "可以开始", "定稿派工",
    "解除暂不派工", "取消暂不派工",
)
_UNLOCK_LOCK_PHRASE_RE = re.compile(
    r"(?:取消|解除|去掉|关闭)\s*(?:暂不派工|不派工|仅讨论|只比较|只讨论)(?:限制|锁定|锁)?"
)
_NEGATED_DISPATCH_RE = re.compile(
    r"(?:还|暂|暂时|目前|现在|先|仍|仍然|切|请)?(?:不|没|别|勿|未|并非|尚不|尚未|还不|切勿|禁止|严禁|暂停|暂缓|拒绝|无需|反对|不同意|不允许|不需要)"
    r"(?:要|能|可以|得|准|宜|适合|建议|考虑|急着|准备|打算|应该|到|继续)?\s*(?:现在|立刻|马上|直接|正式|开始|进入|发起|安排|继续)?\s*(?:进行|开始|发起|进入)?\s*(?:派工|比稿|执行|提交)"
)
_CLAUSE_NON_AUTH_RE = re.compile(
    r"(?:是否|能否|能不能|可不可以|什么时候|何时|怎么|为什么|如果|假如|假设|要是|若|虽然|即便|即使|哪怕|就算|讨论一下|聊聊|评估一下|[?？]|(?:的话|吗|呢)\s*$)"
)
_MESSAGE_CONDITION_OR_HESITATION_RE = re.compile(
    r"(?:如果|假如|假设|要是|虽然|即便|即使|哪怕|就算|还没定|未定|待确认|不确定|还没决定|再看看|再讨论|先聊聊|风险太大)"
)
_CLAUSE_NEGATION_RE = re.compile(
    r"(?:不|没|别|勿|未|非|否|难|还不能|不能|不要|暂不|先不|并非|尚不能|尚未|还没|禁止|严禁|暂停|暂缓|拒绝|无需|反对|不同意|不允许|不需要)"
)
_AFFIRMATIVE_UNLOCK_RE = re.compile(
    r"(?:(?:现在|可以|正式|立即|直接|确认|批准|同意|按此|定稿|开始|发起|进入)\s*(?:开始|发起|进入|正式)?(?:派工|比稿)(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话))"
    r"|(?:确认|批准|同意|立即|正式)\s*执行(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话))"
    r"|(?:确认|按|就按|采用|选定)\s*方案\s*[A-Za-z0-9]+[^\n。；;，,]{0,24}?(?:推进|执行|派工|比稿)(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话)))"
)
_CONSTRAINT_LINE_MARKERS: tuple[str, ...] = (
    "要求", "约束", "禁止", "必须", "保留", "严禁", "不要", "不得", "不能", "仅限", "只允许",
)


def _transition_dispatch_lock(msg: str, locked: bool) -> bool:
    """Apply a single user turn to the persistent compare-only/no-dispatch lock."""
    text = msg or ""
    cleaned_for_lock = _UNLOCK_LOCK_PHRASE_RE.sub(" ", text)
    if any(tok in cleaned_for_lock for tok in _EXPLICIT_NO_DISPATCH_HINTS) or _NEGATED_DISPATCH_RE.search(cleaned_for_lock):
        return True
    if not locked:
        return False
    if _MESSAGE_CONDITION_OR_HESITATION_RE.search(cleaned_for_lock) or any(
        tok in cleaned_for_lock for tok in _UNRESOLVED_DISCUSS_HINTS
    ):
        return True
    for raw_clause in re.split(r"[。！!;；，,\n]+", text):
        clause = raw_clause.strip()
        if not clause or _CLAUSE_NON_AUTH_RE.search(clause):
            continue
        if _UNLOCK_LOCK_PHRASE_RE.search(clause):
            rem = _UNLOCK_LOCK_PHRASE_RE.sub(" ", clause).strip()
            if not rem or not _CLAUSE_NEGATION_RE.search(rem):
                return False
        if _AFFIRMATIVE_UNLOCK_RE.search(clause) and not _CLAUSE_NEGATION_RE.search(clause):
            return False
    return True


def _is_dispatch_locked(
    user_turns: Sequence[str],
    *,
    prior_locked: bool = False,
    stateful: bool = False,
) -> bool:
    """Persist explicit/negated no-dispatch lock across follow-up turns until explicitly unlocked."""
    if stateful:
        return _transition_dispatch_lock(user_turns[-1], bool(prior_locked)) if user_turns else bool(prior_locked)
    locked = bool(prior_locked)
    for msg in user_turns:
        locked = _transition_dispatch_lock(msg, locked)
    return locked


def _extract_constraints_from_turns(
    user_turns: Sequence[str],
    prior_constraints: Sequence[str] = (),
) -> list[str]:
    """Accumulate mandatory constraints across full discussion history beyond the rolling window."""
    out: list[str] = []
    for raw in prior_constraints:
        cl = sanitize_draft_text(re.sub(r"\s+", " ", str(raw or "")), max_chars=200)
        if cl and cl not in out:
            out.append(cl)
    for msg in user_turns:
        for seg in re.split(r"[\n。；;，,]+", msg):
            cl = sanitize_draft_text(re.sub(r"\s+", " ", seg), max_chars=200)
            if not cl:
                continue
            for nd in _EXPLICIT_NO_DISPATCH_HINTS:
                cl = cl.replace(nd, " ")
            cl = _NEGATED_DISPATCH_RE.sub(" ", cl)
            cl = _UNLOCK_LOCK_PHRASE_RE.sub(" ", cl)
            cl = re.sub(r"\s+", " ", cl).strip(" ，,；;且并")
            if cl and any(k in cl for k in _CONSTRAINT_LINE_MARKERS) and cl not in out:
                out.append(cl)
    return out[:24]


def advance_discussion_state(
    prior_state: Mapping[str, Any] | None,
    messages: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Deterministically advance durable discussion state (dispatchLocked, constraints, pinnedGoal)."""
    has_prior_state = isinstance(prior_state, Mapping) and ("dispatchLocked" in prior_state)
    prior_locked = bool(prior_state.get("dispatchLocked")) if isinstance(prior_state, Mapping) else False
    prior_constraints: list[str] = []
    if isinstance(prior_state, Mapping) and isinstance(prior_state.get("constraints"), list):
        prior_constraints = [
            sanitize_draft_text(c, max_chars=200)
            for c in prior_state["constraints"]
            if isinstance(c, str) and c.strip()
        ][:24]
    prior_goal = (
        sanitize_draft_text(prior_state.get("pinnedGoal") or "", max_chars=120)
        if isinstance(prior_state, Mapping)
        else ""
    )
    user_turns: list[str] = []
    for turn in messages:
        if isinstance(turn, Mapping) and turn.get("role") == "user" and isinstance(turn.get("content"), str):
            text = sanitize_transcript_text(turn["content"], max_chars=MAX_DISCUSS_TURN_CHARS)
            if text:
                user_turns.append(text)
    next_locked = _is_dispatch_locked(user_turns, prior_locked=prior_locked, stateful=has_prior_state)
    next_constraints = _extract_constraints_from_turns(user_turns, prior_constraints=prior_constraints)
    if not prior_goal and user_turns:
        for msg in user_turns:
            first_line = sanitize_draft_text(msg.splitlines()[0], max_chars=120)
            if first_line and not _BARELY_CONFIRMED_RE.match(first_line):
                prior_goal = first_line
                break
        if not prior_goal:
            prior_goal = sanitize_draft_text(user_turns[-1], max_chars=80)
    return {
        "dispatchLocked": next_locked,
        "constraints": next_constraints,
        "pinnedGoal": prior_goal[:120],
    }


DEFAULT_BAKEOFF_POOL: tuple[str, ...] = (
    "dsh",
    "kimicode",
    "opencode",
    "kimiwork",
    "antigravity",
    "zcode",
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


def sanitize_transcript_text(
    text: object,
    *,
    max_chars: int = MAX_DISCUSS_TURN_CHARS,
) -> str:
    """Normalize round-trip transcript text: expand tabs, keep ZWJ emoji (Cf), bound length."""
    if not isinstance(text, str):
        return ""
    norm = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    out: list[str] = []
    for ch in norm:
        if ch == "\x00":
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cs") and ch != "\n":
            continue
        out.append(ch)
    cleaned = "".join(out).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return cleaned


def sanitize_draft_text(text: object, *, max_chars: int) -> str:
    """Normalize text destined for protected task drafts (strip remaining C* chars except newline)."""
    transcript = sanitize_transcript_text(text, max_chars=max_chars)
    cleaned = "".join(
        ch for ch in transcript if not (unicodedata.category(ch).startswith("C") and ch != "\n")
    ).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip()
    return cleaned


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


def compute_prefix_sha256(static_prefix: str, pinned_spec: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for static prefix + canonical pinned spec."""
    payload = static_prefix + "\n[PINNED_SPEC]\n" + json.dumps(
        dict(pinned_spec),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def estimate_context_ratio(messages: Iterable[Mapping[str, Any]]) -> float:
    """Estimate current conversation pressure ratio relative to the 28KB / 12-turn discuss budget."""
    turns = list(messages)
    if not turns:
        return 0.0
    wire = json.dumps(turns, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    byte_ratio = len(wire) / 28672.0
    turn_ratio = len(turns) / 12.0
    return round(max(0.0, min(1.0, max(byte_ratio, turn_ratio))), 4)


def _extract_pinned_spec(
    cleaned_messages: list[dict[str, str]],
    *,
    mode: str,
) -> dict[str, Any]:
    """Pin ONLY immutable Turn-1 anchor fields so prefixSha256 never drifts mid-session."""
    user_turns = [t["content"] for t in cleaned_messages if t["role"] == "user"]
    first_user = user_turns[0] if user_turns else ""
    goal = ""
    if first_user:
        first_line = sanitize_draft_text(first_user.splitlines()[0], max_chars=120)
        goal = first_line or sanitize_draft_text(first_user, max_chars=80)
    initial_constraints: list[str] = []
    for seg in re.split(r"[\n。；;，,]+", first_user):
        cl = sanitize_draft_text(re.sub(r"\s+", " ", seg), max_chars=180)
        if cl and any(k in cl for k in _CONSTRAINT_LINE_MARKERS) and not any(
            nd in cl for nd in _EXPLICIT_NO_DISPATCH_HINTS
        ):
            if cl not in initial_constraints:
                initial_constraints.append(cl)
    return {
        "anchor": "turn1",
        "goal": goal,
        "initialConstraints": initial_constraints[:8],
        "candidateRoles": list(DEFAULT_BAKEOFF_POOL),
    }


def _extract_dynamic_carryforward(
    cleaned_messages: list[dict[str, str]],
    *,
    mode: str,
    prior_constraints: Sequence[str] = (),
    dispatch_locked: bool | None = None,
) -> dict[str, Any]:
    """Extract mutable mid-session option selection and later constraints for tail injection."""
    user_turns = [t["content"] for t in cleaned_messages if t["role"] == "user"]
    assistant_turns = [t["content"] for t in cleaned_messages if t["role"] == "assistant"]
    chosen_option = ""
    for msg in reversed(user_turns):
        m = re.search(r"(?:方案\s*[A-Za-z0-9]+|option\s*[A-Za-z0-9]+)", msg, re.IGNORECASE)
        if m:
            chosen_option = re.sub(r"\s+", " ", m.group(0)).strip()
            break
    if chosen_option and assistant_turns:
        tok_norm = chosen_option.replace(" ", "").casefold()
        for asst in reversed(assistant_turns):
            for line in asst.splitlines():
                clean_l = sanitize_draft_text(re.sub(r"\s+", " ", line), max_chars=180)
                if clean_l and tok_norm in clean_l.replace(" ", "").casefold():
                    chosen_option = clean_l
                    break
            if len(chosen_option) > 12:
                break
    constraints = _extract_constraints_from_turns(user_turns, prior_constraints=prior_constraints)
    out: dict[str, Any] = {
        "mode": mode,
        "chosenOption": chosen_option,
        "constraints": constraints,
    }
    if dispatch_locked is not None:
        out["dispatchLocked"] = bool(dispatch_locked)
    return out


def _build_discuss_cli_prompt(
    pinned_spec: Mapping[str, Any],
    messages: list[dict[str, str]],
    *,
    carryforward: Mapping[str, Any] | None = None,
) -> str:
    """Assemble prompt with immutable static prefix first, canonical pinned spec second, dynamic tail last."""
    spec_json = json.dumps(dict(pinned_spec), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    tail_lines = [
        f"{'User' if t['role'] == 'user' else 'Lead'}: {t['content']}"
        for t in messages[-8:]
    ]
    parts = [
        LEAD_DISCUSS_STATIC_PREFIX,
        "\n\n[PINNED_SPEC]\n" + spec_json,
    ]
    if carryforward:
        cf_json = json.dumps(dict(carryforward), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        parts.append("\n\n[CONSTRAINTS_AND_OPTION]\n" + cf_json)
    parts.append("\n\n[CONVERSATION_TAIL]\n" + "\n".join(tail_lines))
    return "".join(parts)


_PEM_BEGIN_RE = _SHARED_PEM_BEGIN_RE
_PEM_END_RE = _SHARED_PEM_END_RE
_UNCLOSED_PEM_RE = re.compile(_PEM_BEGIN_RE.pattern + r".*", re.DOTALL)
_PEM_HEADER_PREFIX_RE = re.compile(r"-----BEGIN(?:\s+[A-Z0-9 ]*)?-{0,5}\Z")
_STREAM_UNSAFE_LINE_RE = re.compile(
    r"[:=]|-----|://|\b(?:bearer|basic|password|passwd|secret|token|dsn|api_?key|"
    r"access_token|client_secret|private_key|authorization|auth_token|secret_key|credential)\b|"
    r"sk-|gh[pousr]_|github_pat_|AKIA|ASIA|AIza|ya29\.|xox[baprs]-|eyJ",
    re.IGNORECASE,
)


def _redact_complete_text(text: str) -> str:
    """Apply full-context secret redaction including unclosed/truncated PEM blocks."""
    out = redact_secrets_only(text)
    if _PEM_BEGIN_RE.search(out):
        out = _UNCLOSED_PEM_RE.sub(_SHARED_REDACTED, out)
    return out


class _StreamingRedactor:
    """Line- and PEM-block-buffered secret redactor for incremental SSE delta emission.

    Shares the exact PEM grammar from readable_diff.py so cross-chunk KV tokens, auth
    headers, URL userinfo, and multiline/tabbed PEM blocks never leak before redaction.
    """

    def __init__(self, emit_fn: Callable[[str], None]) -> None:
        self._emit_fn = emit_fn
        self._buf = ""
        self._in_pem = False

    def _emit_redacted(self, segment: str) -> None:
        if not segment:
            return
        safe = _redact_complete_text(segment)
        if safe:
            self._emit_fn(safe)

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._buf += chunk
        while self._buf:
            if self._in_pem:
                m_end = _PEM_END_RE.search(self._buf)
                if not m_end:
                    break
                block = self._buf[:m_end.end()]
                self._buf = self._buf[m_end.end():]
                self._in_pem = False
                self._emit_redacted(block)
                continue

            m_begin = _PEM_BEGIN_RE.search(self._buf)
            if m_begin:
                if m_begin.start() > 0:
                    self._emit_redacted(self._buf[:m_begin.start()])
                self._buf = self._buf[m_begin.start():]
                self._in_pem = True
                continue

            # Hold an incomplete "-----BEGIN ..." header (including whitespace/tab/newline after BEGIN)
            # until the closing dashes arrive or it proves not to be a PRIVATE KEY header.
            cand_idx = self._buf.rfind("-----BEGIN")
            if cand_idx >= 0 and len(self._buf) - cand_idx < 80 and _PEM_HEADER_PREFIX_RE.fullmatch(self._buf[cand_idx:]):
                nl_before = self._buf.rfind("\n", 0, cand_idx)
                if nl_before >= 0:
                    self._emit_redacted(self._buf[:nl_before + 1])
                    self._buf = self._buf[nl_before + 1:]
                    continue
                break

            nl = self._buf.rfind("\n")
            if nl >= 0:
                self._emit_redacted(self._buf[:nl + 1])
                self._buf = self._buf[nl + 1:]
                continue

            # Incomplete single line: flush up to the last CJK sentence terminator only when
            # the prefix contains no secret-introducing marker.
            last_cjk = max(self._buf.rfind(ch) for ch in ("。", "！", "？", "；"))
            if last_cjk >= 0:
                prefix = self._buf[:last_cjk + 1]
                if not _STREAM_UNSAFE_LINE_RE.search(prefix):
                    self._emit_redacted(prefix)
                    self._buf = self._buf[last_cjk + 1:]
                    continue
            break

    def flush(self) -> None:
        if not self._buf:
            self._in_pem = False
            return
        rem = self._buf
        self._buf = ""
        self._in_pem = False
        self._emit_redacted(rem)

    def reset(self) -> None:
        self._buf = ""
        self._in_pem = False


class _DiscussStreamParser:
    """Incremental parser splitting <thinking>...</thinking>, natural reply, and
    <teamup_meta>{...}</teamup_meta>, while preserving legacy pure-JSON compatibility."""

    _OPEN_THINK = "<thinking>"
    _CLOSE_THINK = "</thinking>"
    _OPEN_META = "<teamup_meta>"
    _CLOSE_META = "</teamup_meta>"
    _RE_OPEN_THINK = re.compile(r"<thinking>", re.IGNORECASE | re.ASCII)
    _RE_CLOSE_THINK = re.compile(r"</thinking>", re.IGNORECASE | re.ASCII)
    _RE_OPEN_META = re.compile(r"<teamup_meta>", re.IGNORECASE | re.ASCII)
    _RE_CLOSE_META = re.compile(r"</teamup_meta>", re.IGNORECASE | re.ASCII)

    _RE_FENCE_LINE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")

    @staticmethod
    def _ascii_lower(s: str) -> str:
        # Length-preserving ASCII case fold (immune to Unicode expansion like İ -> i\u0307)
        return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)

    def __init__(
        self,
        *,
        on_thinking: Callable[[str], None] | None = None,
        on_reply: Callable[[str], None] | None = None,
        expect_bakeoff_json: bool = False,
    ) -> None:
        self._on_thinking = on_thinking
        self._on_reply = on_reply
        self._expect_bakeoff_json = bool(expect_bakeoff_json)
        self.state = "start"  # start | thinking | after_thinking | reply | meta | legacy_json
        self._pending = ""
        self._raw_parts: list[str] = []
        self._thinking_parts: list[str] = []
        self._reply_parts: list[str] = []
        self._meta_pending = ""
        self._meta_open_tag = self._OPEN_META
        self._pending_meta_dict: dict[str, Any] | None = None
        self._pending_meta_raw = ""
        self._pending_meta_ws = ""
        self._meta_dict: dict[str, Any] | None = None
        self._legacy_parts: list[str] = []
        self._in_fence_char = ""
        self._in_fence_len = 0
        self._line_buf = ""
        self._after_think_saw_nl = False
        self._open_think_stripped_nl = False

    def _emit_thinking(self, text: str) -> None:
        if not text:
            return
        self._thinking_parts.append(text)
        if self._on_thinking is not None:
            try:
                self._on_thinking(text)
            except Exception:
                pass

    def _update_fence_state(self, text: str) -> None:
        idx = 0
        n = len(text)
        while idx < n:
            nl = text.find("\n", idx)
            if nl < 0:
                self._line_buf += text[idx:]
                if len(self._line_buf) > 512:
                    # Keep prefix for fence detection + parity of backticks for inline code
                    bt_tail = "`" if (self._line_buf.count("`") % 2 == 1) else ""
                    self._line_buf = self._line_buf[:64] + bt_tail
                break
            line = (self._line_buf + text[idx:nl]).rstrip("\r")
            self._line_buf = ""
            m_f = self._RE_FENCE_LINE.match(line)
            if not self._in_fence_char:
                if m_f and (m_f.group(1)[0] == "~" or "`" not in m_f.group(2)):
                    self._in_fence_char = m_f.group(1)[0]
                    self._in_fence_len = len(m_f.group(1))
            else:
                if (
                    m_f
                    and m_f.group(1)[0] == self._in_fence_char
                    and len(m_f.group(1)) >= self._in_fence_len
                    and not m_f.group(2).strip()
                ):
                    self._in_fence_char = ""
                    self._in_fence_len = 0
            idx = nl + 1

    def _emit_reply_raw(self, text: str) -> None:
        if not text:
            return
        self._update_fence_state(text)
        self._reply_parts.append(text)
        if self._on_reply is not None:
            try:
                self._on_reply(text)
            except Exception:
                pass

    def _demote_pending_meta(self) -> None:
        if self._pending_meta_dict is None:
            return
        literal = self._pending_meta_raw + self._pending_meta_ws
        self._pending_meta_dict = None
        self._pending_meta_raw = ""
        self._pending_meta_ws = ""
        if literal:
            self._emit_reply_raw(literal)

    def _emit_reply(self, text: str) -> None:
        if not text:
            return
        if self._pending_meta_dict is not None:
            if not text.strip():
                self._pending_meta_ws += text
                return
            self._demote_pending_meta()
        self._emit_reply_raw(text)

    @classmethod
    def _is_json_fence_start(cls, s: str) -> tuple[str, bool]:
        """Return ('yes' | 'wait' | 'no', is_json) for leading ``` fence detection."""
        low = cls._ascii_lower(s)
        if not low.startswith("`"):
            return "no", False
        if len(low) < 3:
            return ("wait", False) if "```".startswith(low) else ("no", False)
        if not low.startswith("```"):
            return "no", False
        rest = low[3:]
        nl = rest.find("\n")
        if nl < 0:
            # Wait while fence language tag could still be "json" or empty before newline
            stripped = rest.lstrip(" \t")
            if stripped == "" or "json".startswith(stripped) or stripped.startswith("{"):
                return ("wait", False) if len(rest) < 12 else ("no", False)
            return "no", False
        lang = rest[:nl].strip()
        if lang in ("", "json"):
            after = rest[nl + 1:].lstrip(" \t\r\n")
            if not after:
                return "wait", False
            return ("yes", True) if after.startswith("{") else ("no", False)
        return "no", False

    @staticmethod
    def _is_standalone_meta_line_prefix(prefix: str) -> bool:
        """Allowlist for top-level standalone protocol lines: ONLY 0-3 ASCII spaces may precede
        <teamup_meta> on its line (rejects inline prose, list items, blockquotes, inline code,
        4-space/tab indented code blocks)."""
        return len(prefix) <= 3 and prefix.strip(" ") == ""

    @staticmethod
    def _parse_standalone_json_doc(raw: str) -> dict[str, Any] | None:
        """Parse a standalone JSON document (raw `{...}` or a single whole-document ```json fence)
        with ZERO trailing prose after the JSON object/closing fence."""
        s = raw.strip()
        if not s:
            return None
        inner = s
        if s.startswith("```"):
            first_nl = s.find("\n")
            if first_nl < 0:
                return None
            lang = s[3:first_nl].strip().lower()
            if lang not in ("", "json"):
                return None
            rest = s[first_nl + 1:]
            lines = rest.splitlines()
            if not lines or lines[-1].strip() != "```":
                return None
            inner = "\n".join(lines[:-1]).strip()
        if not inner.startswith("{"):
            return None
        try:
            obj, end_idx = json.JSONDecoder().raw_decode(inner)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict) or inner[end_idx:].strip() != "":
            return None
        return obj

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._raw_parts.append(chunk)
        if self.state == "legacy_json":
            self._legacy_parts.append(chunk)
            return
        self._pending += chunk
        while self._pending or (self.state == "meta" and self._meta_pending):
            if self.state in ("start", "after_thinking"):
                if self.state == "after_thinking" and not self._after_think_saw_nl:
                    no_sp = self._pending.lstrip(" \t")
                    if not no_sp:
                        # Wait for either a newline (fresh physical line) or same-line content
                        break
                    if no_sp[0] in ("\r", "\n"):
                        self._after_think_saw_nl = True
                        self._pending = no_sp.lstrip("\r\n")
                        if not self._pending:
                            break
                    else:
                        # Content follows </thinking> on the SAME physical line: not at column 0
                        self._line_buf = "</thinking>"
                        self.state = "reply"
                        continue
                self._pending = self._pending.lstrip("\r\n")
                if not self._pending:
                    break
                if self._pending.startswith("\t") or self._pending.startswith("    "):
                    self.state = "reply"
                    continue
                if self._pending.strip(" ") == "":
                    # Hold 1-3 leading spaces until we see whether a 4th space opens an indented code block
                    break
                lead_sp_len = len(self._pending) - len(self._pending.lstrip(" "))
                if lead_sp_len > 3:
                    self.state = "reply"
                    continue
                trimmed = self._pending[lead_sp_len:]
                low = self._ascii_lower(trimmed)
                if self.state == "start" and low.startswith(self._OPEN_THINK):
                    tail_after_open = trimmed[len(self._OPEN_THINK):]
                    self._open_think_stripped_nl = bool(tail_after_open and tail_after_open[0] in ("\r", "\n"))
                    self._pending = tail_after_open.lstrip("\r\n") if self._open_think_stripped_nl else tail_after_open
                    self.state = "thinking"
                    continue
                if low.startswith(self._OPEN_META):
                    self._meta_open_tag = self._pending[:lead_sp_len] + trimmed[:len(self._OPEN_META)]
                    self._pending = trimmed[len(self._OPEN_META):]
                    self._meta_pending = ""
                    self.state = "meta"
                    continue
                if trimmed.startswith("{"):
                    self._legacy_parts.append(trimmed)
                    self._pending = ""
                    self.state = "legacy_json"
                    break
                fence_status, _ = self._is_json_fence_start(trimmed)
                if fence_status == "yes":
                    self._legacy_parts.append(trimmed)
                    self._pending = ""
                    self.state = "legacy_json"
                    break
                if fence_status == "wait":
                    break
                if (
                    (self.state == "start" and self._OPEN_THINK.startswith(low))
                    or self._OPEN_META.startswith(low)
                ):
                    break
                # Keep leading indentation intact when transitioning to literal reply
                self.state = "reply"
                continue

            if self.state == "thinking":
                # Inside <thinking>, ONLY look for the closing </thinking> tag during streaming so
                # fenced or literal <teamup_meta> examples inside valid thinking NEVER hijack reply_delta
                # regardless of chunk boundaries. Unclosed <thinking> recovery runs solely at EOF in finalize().
                m_close = self._RE_CLOSE_THINK.search(self._pending)
                if m_close:
                    self._emit_thinking(self._pending[:m_close.start()])
                    tail_after_close = self._pending[m_close.end():]
                    self._after_think_saw_nl = bool(tail_after_close and tail_after_close[0] in ("\r", "\n"))
                    self._pending = tail_after_close.lstrip("\r\n") if self._after_think_saw_nl else tail_after_close
                    self.state = "after_thinking"
                    continue
                lt = self._pending.rfind("<")
                if lt >= 0:
                    tail_low = self._ascii_lower(self._pending[lt:])
                    if len(tail_low) < len(self._CLOSE_THINK) and self._CLOSE_THINK.startswith(tail_low):
                        self._emit_thinking(self._pending[:lt])
                        self._pending = self._pending[lt:]
                        break
                self._emit_thinking(self._pending)
                self._pending = ""
                break

            if self.state == "reply":
                if self._in_fence_char:
                    nl_f = self._pending.find("\n")
                    if nl_f >= 0:
                        self._emit_reply(self._pending[:nl_f + 1])
                        self._pending = self._pending[nl_f + 1:]
                        continue
                    self._emit_reply(self._pending)
                    self._pending = ""
                    break

                m_meta = self._RE_OPEN_META.search(self._pending)
                nl_pos = self._pending.find("\n")
                if nl_pos >= 0 and (not m_meta or nl_pos < m_meta.start()):
                    # Process line-by-line first so fenced code block delimiters toggle before inspecting next line
                    self._emit_reply(self._pending[:nl_pos + 1])
                    self._pending = self._pending[nl_pos + 1:]
                    continue
                if m_meta:
                    before_meta = self._pending[:m_meta.start()]
                    # ONLY a standalone top-level line (0-3 leading ASCII spaces) may open protocol metadata;
                    # inline prose, list items, blockquotes, inline code, and indented code stay literal reply text.
                    if not self._is_standalone_meta_line_prefix(self._line_buf + before_meta):
                        self._emit_reply(self._pending[:m_meta.end()])
                        self._pending = self._pending[m_meta.end():]
                        continue
                    self._demote_pending_meta()
                    self._meta_open_tag = before_meta + m_meta.group(0)
                    self._pending = self._pending[m_meta.end():]
                    self._meta_pending = ""
                    self.state = "meta"
                    continue
                lt = self._pending.rfind("<")
                if lt >= 0:
                    tail_low = self._ascii_lower(self._pending[lt:])
                    if (
                        len(tail_low) < len(self._OPEN_META)
                        and self._OPEN_META.startswith(tail_low)
                        and self._is_standalone_meta_line_prefix(self._line_buf + self._pending[:lt])
                    ):
                        # Hold leading 0-3 spaces with partial "<teamup_meta" until complete tag arrives
                        break
                self._emit_reply(self._pending)
                self._pending = ""
                break

            if self.state == "meta":
                self._meta_pending += self._pending
                self._pending = ""
                stripped = self._meta_pending.lstrip()
                if not stripped:
                    break
                if stripped.startswith("{"):
                    # JSON-string-aware boundary detection: decode complete JSON object first
                    # so literal "</teamup_meta>" or "<teamup_meta>" inside JSON string values
                    # never truncate valid metadata.
                    try:
                        parsed_obj, end_idx = json.JSONDecoder().raw_decode(stripped)
                    except json.JSONDecodeError as exc:
                        # Still streaming incomplete JSON at/near EOF -> wait for more bytes
                        if exc.pos >= len(stripped) - 1 or "Unterminated" in exc.msg or "Expecting" in exc.msg:
                            break
                        m_nested = self._RE_OPEN_META.search(self._meta_pending)
                        m_end = self._RE_CLOSE_META.search(self._meta_pending)
                        if m_nested and (not m_end or m_nested.start() < m_end.start()):
                            # Return to normal reply state so the secondary <teamup_meta> undergoes
                            # the exact same standalone-line & fence qualification check.
                            prose = self._meta_pending[:m_nested.start()]
                            rest_from_nested = self._meta_pending[m_nested.start():]
                            self._meta_pending = ""
                            self._emit_reply(self._meta_open_tag + prose)
                            self._pending = rest_from_nested
                            self.state = "reply"
                            continue
                        if m_end:
                            candidate_body = self._meta_pending[:m_end.start()]
                            rest_after = self._meta_pending[m_end.end():]
                            self._meta_pending = ""
                            self._emit_reply(f"{self._meta_open_tag}{candidate_body}{m_end.group(0)}")
                            self._pending = rest_after
                            self.state = "reply"
                            continue
                        break
                    lead_ws = self._meta_pending[:len(self._meta_pending) - len(stripped)]
                    after = stripped[end_idx:]
                    after_l = after.lstrip()
                    after_low = self._ascii_lower(after_l)
                    if after_low.startswith(self._CLOSE_META):
                        close_tag = after_l[:len(self._CLOSE_META)]
                        inner_ws = after[:len(after) - len(after_l)]
                        raw_block = f"{self._meta_open_tag}{lead_ws}{stripped[:end_idx]}{inner_ws}{close_tag}"
                        if isinstance(parsed_obj, dict):
                            self._pending_meta_dict = parsed_obj
                            self._pending_meta_raw = raw_block
                            self._pending_meta_ws = ""
                        else:
                            self._emit_reply(raw_block)
                        self._meta_pending = ""
                        self._pending = after_l[len(self._CLOSE_META):]
                        self.state = "reply"
                        continue
                    if not after_l or (len(after_low) < len(self._CLOSE_META) and self._CLOSE_META.startswith(after_low)):
                        break
                    # Non-whitespace text between JSON object and </teamup_meta> is malformed protocol:
                    # keep verbatim as literal reply text and NEVER promote to control metadata.
                    m_nested_after = self._RE_OPEN_META.search(after)
                    m_end_after = self._RE_CLOSE_META.search(after)
                    if m_nested_after and (not m_end_after or m_nested_after.start() < m_end_after.start()):
                        # Route secondary <teamup_meta> back through canonical reply-state qualification
                        self._emit_reply(f"{self._meta_open_tag}{lead_ws}{stripped[:end_idx]}{after[:m_nested_after.start()]}")
                        self._pending = after[m_nested_after.start():]
                        self._meta_pending = ""
                        self.state = "reply"
                        continue
                    if m_end_after:
                        raw_block = f"{self._meta_open_tag}{lead_ws}{stripped[:end_idx]}{after[:m_end_after.end()]}"
                        self._emit_reply(raw_block)
                        self._meta_pending = ""
                        self._pending = after[m_end_after.end():]
                        self.state = "reply"
                        continue
                    break

                m_nested = self._RE_OPEN_META.search(self._meta_pending)
                m_end = self._RE_CLOSE_META.search(self._meta_pending)
                # If prose mentioned <teamup_meta> and a real <teamup_meta> appears before </teamup_meta>,
                # flush the prose up to the new <teamup_meta> as reply first.
                if m_nested and (not m_end or m_nested.start() < m_end.start()):
                    # Route secondary <teamup_meta> back through canonical reply-state qualification
                    # so inline/fenced/indented examples after a literal opener are never promoted.
                    prose = self._meta_pending[:m_nested.start()]
                    rest_from_nested = self._meta_pending[m_nested.start():]
                    self._meta_pending = ""
                    self._emit_reply(self._meta_open_tag + prose)
                    self._pending = rest_from_nested
                    self.state = "reply"
                    continue
                if m_end:
                    candidate_body = self._meta_pending[:m_end.start()]
                    rest_after = self._meta_pending[m_end.end():]
                    self._meta_pending = ""
                    cand_trim = candidate_body.strip()
                    parsed_m = _extract_json_object(cand_trim) if cand_trim.startswith("{") else None
                    raw_block = f"{self._meta_open_tag}{candidate_body}{m_end.group(0)}"
                    if parsed_m is not None:
                        self._pending_meta_dict = parsed_m
                        self._pending_meta_raw = raw_block
                        self._pending_meta_ws = ""
                    else:
                        # Literal prose mention like "<teamup_meta>...</teamup_meta>" without JSON
                        self._emit_reply(raw_block)
                    self._pending = rest_after
                    self.state = "reply"
                    continue
                break

    def finalize(self) -> tuple[str, str, dict[str, Any] | None]:
        thinking_so_far = "".join(self._thinking_parts).strip()
        if self.state == "legacy_json":
            raw_leg = "".join(self._legacy_parts).strip()
            parsed = self._parse_standalone_json_doc(raw_leg)
            if parsed is not None and (
                isinstance(parsed.get("reply"), str)
                or (self._expect_bakeoff_json and ("summary" in parsed or "comparison" in parsed))
            ):
                t_val = str(parsed.get("thinking") or "").strip()
                combined_t = "\n".join(p for p in (thinking_so_far, t_val) if p).strip()
                r_val = str(parsed.get("reply") or "").strip()
                return combined_t, r_val, parsed
            # Not a standalone discuss/bakeoff envelope (e.g. a JSON code fence followed by prose)
            sub = _DiscussStreamParser(expect_bakeoff_json=self._expect_bakeoff_json)
            sub.state = "reply"
            sub.feed(raw_leg)
            _, r_sub, m_sub = sub.finalize()
            if r_sub:
                self._emit_reply(r_sub)
            return thinking_so_far, r_sub, m_sub

        if self.state in ("start", "after_thinking", "reply") and self._pending:
            self._emit_reply(self._pending)
            self._pending = ""
        elif self.state == "thinking":
            if self._pending:
                self._emit_thinking(self._pending)
                self._pending = ""
            # Confirmed EOF without </thinking>: run canonical standalone-line parser on the
            # complete unclosed thinking body so fenced/inline examples stay literal while a
            # genuine trailing standalone <teamup_meta> is recovered identically across all chunkings.
            raw_unclosed = "".join(self._thinking_parts)
            sub_t = _DiscussStreamParser(expect_bakeoff_json=self._expect_bakeoff_json)
            sub_t.state = "reply"
            if not self._open_think_stripped_nl:
                sub_t._line_buf = self._OPEN_THINK
            sub_t.feed(raw_unclosed)
            _, sub_body, sub_meta = sub_t.finalize()
            if sub_meta is not None:
                self._thinking_parts = [sub_body] if sub_body else []
                self._meta_dict = sub_meta
        elif self.state == "meta" and self._meta_pending:
            # Unclosed <teamup_meta> at EOF is incomplete protocol syntax: keep verbatim as
            # literal reply text and NEVER promote it to authoritative control metadata.
            raw_meta_full = self._meta_pending
            self._meta_pending = ""
            self._emit_reply(self._meta_open_tag + raw_meta_full)

        if self._pending_meta_dict is not None:
            self._meta_dict = self._pending_meta_dict
            self._pending_meta_dict = None
            self._pending_meta_raw = ""
            self._pending_meta_ws = ""

        thinking_text = "".join(self._thinking_parts).strip()
        reply_text = "".join(self._reply_parts).strip()
        meta_dict = self._meta_dict

        if not reply_text and thinking_text:
            reply_text = thinking_text
            thinking_text = ""

        return thinking_text, reply_text, meta_dict


def _extract_codex_reasoning_text(item: Mapping[str, Any]) -> str:
    txt = item.get("text")
    if isinstance(txt, str) and txt.strip():
        return txt.strip()
    summary = item.get("summary")
    if isinstance(summary, list):
        parts: list[str] = []
        for s in summary:
            if isinstance(s, str) and s.strip():
                parts.append(s.strip())
            elif isinstance(s, Mapping):
                st = s.get("text") or s.get("summary_text")
                if isinstance(st, str) and st.strip():
                    parts.append(st.strip())
        return "\n".join(parts).strip()
    return ""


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


def _infer_complexity_tier(prompt: str) -> str:
    lower = prompt.casefold()
    has_fe = any(tok in lower for tok in _FRONTEND_HINTS)
    has_be = any(tok in lower for tok in _BACKEND_HINTS)
    has_complex = any(tok in lower for tok in _COMPLEX_ARCH_HINTS)
    if has_complex or (has_fe and has_be) or len(prompt.strip()) > 160:
        return "L2"
    if len(prompt.strip()) <= 36 and not has_complex and not (has_fe and has_be):
        return "L0"
    return "L1"


def _extract_host_model_ids(models_catalog: Any, role: str) -> list[str] | None:
    if not isinstance(models_catalog, Mapping):
        return None
    roles_map = models_catalog.get("roles") if isinstance(models_catalog.get("roles"), Mapping) else None
    hosts_map = models_catalog.get("hosts") if isinstance(models_catalog.get("hosts"), Mapping) else None
    models_map = models_catalog.get("models") if isinstance(models_catalog.get("models"), Mapping) else None
    raw_entry = None
    has_catalog = False
    if roles_map is not None:
        has_catalog = True
        raw_entry = roles_map.get(role)
    elif hosts_map is not None:
        has_catalog = True
        raw_entry = hosts_map.get(role)
    elif models_map is not None:
        has_catalog = True
        raw_entry = models_map.get(role)
    elif role in models_catalog:
        has_catalog = True
        raw_entry = models_catalog[role]
    if raw_entry is None:
        return [] if has_catalog else None
    if isinstance(raw_entry, Mapping) and raw_entry.get("supportsCliOverride") is False:
        if role == "zcode" and raw_entry.get("supportsEffortOverride") is True and not raw_entry.get("stale"):
            default = raw_entry.get("defaultModel")
            return [default] if isinstance(default, str) else []
        return []
    raw_list: list[Any] = []
    if isinstance(raw_entry, Mapping):
        if isinstance(raw_entry.get("availableModels"), list):
            raw_list = raw_entry["availableModels"]
        elif isinstance(raw_entry.get("models"), list):
            raw_list = raw_entry["models"]
        elif isinstance(raw_entry.get("available"), list):
            raw_list = raw_entry["available"]
    elif isinstance(raw_entry, list):
        raw_list = raw_entry
    else:
        return None
    ids: list[str] = []
    for item in raw_list:
        if isinstance(item, str) and item.strip():
            ids.append(item.strip())
        elif isinstance(item, Mapping):
            mid = item.get("id") or item.get("modelId")
            if isinstance(mid, str) and mid.strip():
                ids.append(mid.strip())
    return ids


def _validate_model_override_value(
    role: str,
    model_id: object,
    *,
    models_catalog: Any = None,
) -> str:
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("bad_model_override")
    cleaned = model_id.strip()
    if cleaned.startswith("-") or not _MODEL_OVERRIDE_ID_RE.fullmatch(cleaned):
        raise ValueError("bad_model_override")

    probe_mod = _get_model_probe()
    catalog = models_catalog
    if catalog is None and probe_mod is not None and callable(getattr(probe_mod, "probe_host_models", None)):
        try:
            catalog = probe_mod.probe_host_models()
        except Exception:
            catalog = None

    validate_fn = getattr(probe_mod, "validate_model_override", None) if probe_mod is not None else None
    if callable(validate_fn):
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(validate_fn)
            params = sig.parameters
            if "catalog" in params:
                kwargs["catalog"] = catalog
            elif "models" in params:
                kwargs["models"] = catalog
            elif "allowed_models" in params:
                kwargs["allowed_models"] = _extract_host_model_ids(catalog, role)
            elif "available_models" in params:
                kwargs["available_models"] = _extract_host_model_ids(catalog, role)
            pos_count = sum(
                1
                for p in params.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            if pos_count >= 2:
                res = validate_fn(role, cleaned, **kwargs)
            elif "role" in params and "model_id" in params:
                res = validate_fn(role=role, model_id=cleaned, **kwargs)
            else:
                res = validate_fn(cleaned, **kwargs)
        except ValueError:
            raise ValueError("bad_model_override") from None
        except Exception:
            raise ValueError("bad_model_override") from None
        if res is False or (isinstance(res, Mapping) and res.get("ok") is False):
            raise ValueError("bad_model_override")
        # Always enforce local catalog match; fail closed if catalog unavailable.
        host_ids = _extract_host_model_ids(catalog, role)
        if host_ids is None or cleaned not in host_ids:
            raise ValueError("bad_model_override")
        return cleaned

    host_ids = _extract_host_model_ids(catalog, role)
    if host_ids is None or cleaned not in host_ids:
        raise ValueError("bad_model_override")
    return cleaned


def _blueprint_worker_mentions(prompt: str) -> tuple[set[str], set[str]]:
    role_prompt = re.sub(r"(?<![A-Za-z0-9_])open[\s_-]?code[\s_-]+go(?![A-Za-z0-9_])",
                         "", prompt, flags=re.IGNORECASE)
    included: set[str] = set()
    excluded: set[str] = set()
    for clause in re.split(r"[；;。！？!?，,\n]", role_prompt):
        if clause.strip().startswith(("上次", "此前", "之前", "上一单", "上一轮", "历史")):
            continue
        pieces = re.split(r"(?:不要|无需|禁止|排除|跳过|不(?:调用|安排|派给|用|启用|使用))"
                          r"|\b(?:do not|don't|exclude|without)\b", clause, maxsplit=1, flags=re.I)
        for part, roles in zip(pieces, (included, excluded)):
            roles.update(_detect_mentioned_roles(part))
            if re.search(r"(?<![A-Za-z0-9_])z[ -]?code(?![A-Za-z0-9_])", part, re.I):
                roles.add("zcode")
    return included - excluded, excluded


_BLUEPRINT_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".teamup-pydeps", ".pytest_cache", ".mypy_cache",
})
_BLUEPRINT_FRONTEND_EXTS = frozenset({
    ".html", ".htm", ".css", ".scss", ".less", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
})
_BLUEPRINT_FRONTEND_DIRS = ("window", "frontend", "web", "client", "ui", "pages", "views", "public")
_BLUEPRINT_BACKEND_DIRS = ("src", "backend", "server", "api", "app", "lib", "core", "scripts", "tests", "docs")
_BLUEPRINT_RUNTIME_NAMES = frozenset({"node.js", "next.js", "vue.js", "react.js", "nuxt.js", "express.js", "three.js"})
_KNOWN_FILE_EXTS = r"(?:md|txt|py|js|ts|tsx|jsx|css|html|json|toml|yaml|yml|sql|ps1|sh|cmd|bat|rs|go|java|cpp|c|h|hpp|xml|ini|cfg)"
_QUOTED_PATH_RE = re.compile(r"""["'`「『]([^"'`「『\r\n]{1,128})["'`」』]""")
_SPACED_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_:/\\.-])([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+(?:\s+[A-Za-z0-9._-]+){{1,3}})\.{_KNOWN_FILE_EXTS})(?![A-Za-z0-9_.-])",
    re.I,
)
_SLASH_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/\\.-])([A-Za-z0-9._-]+(?:[/\\][A-Za-z0-9._*-]+)+)(?![A-Za-z0-9_.-])")
_FILE_EXT_RE = re.compile(
    rf"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_-]+\.{_KNOWN_FILE_EXTS})(?![A-Za-z0-9_.-])",
    re.I,
)
_BP_REF_OR_NEG_MARKER_RE = re.compile(
    r"(?:仅作参考|只作参考|作为参考|当作参考|供参考|参考|参照着?|对照|依据|根据|基于|模仿|仿照|借鉴|查看|阅读|读一下|"
    r"(?:不要|别|勿|禁止|切勿|严禁|不得|无需|不用|不(?:去|要|能|允许)?)(?:直接)?(?:修改|改动|改写|改|写|编辑|动|更新|删除|替换)|"
    r"保留原样|保持不变|不要动|别动)"
)
_BP_SUFFIX_REF_GAP_RE = re.compile(r"^[\s\"'`」』]*(?:文件|内容|目录|部分|内容)?[\s]*(?:也|都|均|只|仅|作|为|当|供|可|可以|是|请)?[\s]*$")
_BP_WRITE_MARKER_RE = re.compile(
    r"(?:(?:只|仅)(?:修改|改动|改写|改|编辑|更新|替换)|"
    r"修改|改动|改写|改一下|改成|改为|修复|修一下|更新|编辑|重写|替换|新增|添加|新建|创建|删除|移除|调整|重构|实现|编写|补齐|加上|升级|优化)"
)
_BP_CREATE_MARKER_RE = re.compile(r"(?:新增|新建|创建|添加|生成|补齐)")
_BP_CLAUSE_MARKER_RE = re.compile(
    f"(?P<ref>{_BP_REF_OR_NEG_MARKER_RE.pattern})|(?P<write>{_BP_WRITE_MARKER_RE.pattern})"
)


def _normalize_blueprint_exclusive_path(raw: object) -> str:
    from .dispatch_spec import normalize_exclusive_path

    if not isinstance(raw, str):
        raise ValueError("invalid_exclusive_paths")
    s = raw.strip().replace("\\", "/")
    if s in ("*", ".", "./", "/**"):
        return "*"
    while s.startswith("./"):
        s = s[2:]
    try:
        return normalize_exclusive_path(s)
    except ValueError as exc:
        raise ValueError("invalid_exclusive_paths") from exc


def _discover_repo_top_dirs(repo_root: Path | None) -> list[str]:
    if repo_root is None or not repo_root.is_dir():
        return []
    dirs: list[str] = []
    try:
        for child in sorted(repo_root.iterdir(), key=lambda p: p.name.casefold()):
            name = child.name
            if not child.is_dir() or name.startswith(".") or name.casefold() in _BLUEPRINT_SKIP_DIRS:
                continue
            dirs.append(name)
    except OSError:
        return []
    return dirs


def _discover_repo_spaced_paths(repo_root: Path | None, *, max_files: int = 1500) -> list[str]:
    if repo_root is None or not repo_root.is_dir():
        return []
    found: list[str] = []
    seen = 0
    stack: list[Path] = [repo_root]
    while stack and seen < max_files:
        cur = stack.pop()
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            if entry.is_dir():
                if name.casefold() in _BLUEPRINT_SKIP_DIRS:
                    continue
                stack.append(entry)
                continue
            seen += 1
            if seen > max_files:
                break
            try:
                rel = entry.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if " " in rel:
                found.append(rel)
    found.sort(key=len, reverse=True)
    return found


def _extract_paths_from_segment(
    segment: str,
    *,
    repo_root: Path | None,
    repo_top_files: dict[str, str],
    spaced_repo_paths: list[str],
) -> tuple[list[str], bool]:
    from .dispatch_spec import normalize_exclusive_path, paths_overlap

    work = re.sub(r"https?://\S+", " ", segment)
    work = re.sub(r"(?<![A-Za-z0-9_])opencode-go/[A-Za-z0-9._-]+", " ", work, flags=re.I)
    raw_candidates: list[str] = []
    had_invalid_or_ambiguous = False

    def _consume_quoted(m: re.Match[str]) -> str:
        inner = m.group(1).strip().replace("\\", "/")
        if "/" in inner or _FILE_EXT_RE.fullmatch(inner):
            raw_candidates.append(inner)
            return " "
        return m.group(0)

    work = _QUOTED_PATH_RE.sub(_consume_quoted, work)

    for rel_spaced in spaced_repo_paths:
        pat = re.compile(rf"(?<![A-Za-z0-9_./\\-]){re.escape(rel_spaced)}(?![A-Za-z0-9_.-])", re.I)
        if pat.search(work):
            raw_candidates.append(rel_spaced)
            work = pat.sub(" ", work)

    def _consume_spaced(m: re.Match[str]) -> str:
        raw_candidates.append(m.group(1))
        return " "

    work = _SPACED_PATH_RE.sub(_consume_spaced, work)

    for m in _SLASH_PATH_RE.finditer(work):
        raw_candidates.append(m.group(1))
    work = _SLASH_PATH_RE.sub(" ", work)
    for m in _FILE_EXT_RE.finditer(work):
        raw_candidates.append(m.group(1))

    if repo_top_files:
        for stem_key, real_name in repo_top_files.items():
            if "." not in stem_key and re.search(rf"(?<![A-Za-z0-9_]){re.escape(stem_key)}(?![A-Za-z0-9_])", work, re.I):
                raw_candidates.append(real_name)

    resolved: list[str] = []
    for cand in raw_candidates:
        s = cand.strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        if not s or re.match(r"^\d+\.\d+", s):
            continue
        if "/" not in s and s.casefold() in _BLUEPRINT_RUNTIME_NAMES:
            if not (repo_root is not None and (repo_root / s).exists()):
                continue
        try:
            norm = normalize_exclusive_path(s)
        except ValueError:
            had_invalid_or_ambiguous = True
            continue
        if repo_root is not None and repo_root.is_dir():
            exact = repo_top_files.get(norm.casefold())
            if exact and "/" not in norm:
                norm = exact
        if any(norm.casefold() == prev.casefold() for prev in resolved):
            continue
        if any(paths_overlap(prev, norm) and len(prev) <= len(norm) for prev in resolved):
            continue
        resolved = [prev for prev in resolved if not (paths_overlap(prev, norm) and len(norm) < len(prev))]
        resolved.append(norm)
    return resolved, had_invalid_or_ambiguous


def _extract_prompt_target_paths(prompt: str, repo_root: Path | None = None) -> tuple[list[str], bool]:
    from .dispatch_spec import paths_overlap

    repo_top_files: dict[str, str] = {}
    if repo_root is not None and repo_root.is_dir():
        try:
            for child in sorted(repo_root.iterdir(), key=lambda p: p.name.casefold()):
                if child.is_file() and not child.name.startswith("."):
                    repo_top_files[child.name.casefold()] = child.name
                    stem = child.stem.casefold()
                    if len(stem) >= 4 and stem not in repo_top_files:
                        repo_top_files[stem] = child.name
        except OSError:
            pass
    spaced_repo_paths = _discover_repo_spaced_paths(repo_root)

    write_candidates: list[str] = []
    excluded_paths: list[str] = []
    ambiguous_candidates: list[str] = []
    had_ambiguity = False

    clauses = [c.strip() for c in re.split(r"[。！？!?\n；;，,]+", prompt) if c.strip()]
    for clause in clauses:
        matches = list(_BP_CLAUSE_MARKER_RE.finditer(clause))
        if not matches:
            segs, bad = _extract_paths_from_segment(
                clause, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            ambiguous_candidates.extend(segs)
            continue
        kinds = ["ref" if m.lastgroup == "ref" else "write" for m in matches]
        if all(k == "ref" for k in kinds):
            segs, bad = _extract_paths_from_segment(
                clause, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            excluded_paths.extend(segs)
            continue
        if all(k == "write" for k in kinds):
            segs, bad = _extract_paths_from_segment(
                clause, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            write_candidates.extend(segs)
            continue
        # Mixed clause: split by marker spans; leading prefix before first marker belongs to that first marker
        prefix = clause[:matches[0].start()].strip()
        if prefix:
            segs, bad = _extract_paths_from_segment(
                prefix, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            if matches[0].lastgroup == "ref":
                excluded_paths.extend(segs)
            elif re.search(r"(?:把|将|对)", prefix):
                write_candidates.extend(segs)
            elif segs:
                had_ambiguity = True
                write_candidates.extend(segs)
        for idx, m in enumerate(matches):
            next_m = matches[idx + 1] if idx + 1 < len(matches) else None
            end = next_m.start() if next_m is not None else len(clause)
            span_txt = clause[m.end():end]
            segs, bad = _extract_paths_from_segment(
                span_txt, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            if m.lastgroup == "ref":
                excluded_paths.extend(segs)
            elif next_m is not None and next_m.lastgroup == "ref" and segs:
                # Bridge between a write marker and a trailing ref/neg modifier (e.g. "修改 A 时 B 仅作参考"):
                # any path directly preceding the trailing ref modifier belongs to excluded_paths,
                # and mixed-bridge clauses stay in human review.
                had_ambiguity = True
                span_low = span_txt.casefold()
                for seg in segs:
                    pos = span_low.rfind(seg.casefold())
                    tail_after = span_txt[pos + len(seg):] if pos >= 0 else ""
                    if pos >= 0 and _BP_SUFFIX_REF_GAP_RE.fullmatch(tail_after):
                        excluded_paths.append(seg)
                    else:
                        write_candidates.append(seg)
            else:
                write_candidates.extend(segs)

    # Deduplicate and subtract excluded reference/forbidden paths (excluded ALWAYS wins;
    # if a write dir encloses an excluded subpath, set-subtraction cannot be represented -> force human review)
    if not write_candidates and ambiguous_candidates and _BP_WRITE_MARKER_RE.search(prompt):
        write_candidates = list(ambiguous_candidates)
        had_ambiguity = True

    final_paths: list[str] = []
    for p in write_candidates:
        p_cf = p.casefold()
        is_excluded = False
        for ex in excluded_paths:
            ex_cf = ex.casefold()
            if p_cf == ex_cf or p_cf.startswith(ex_cf + "/"):
                is_excluded = True
                break
            if ex_cf.startswith(p_cf + "/") or paths_overlap(p, ex):
                # Directory-minus-subpath exclusion cannot be expressed in exclusivePaths -> must pause for review
                had_ambiguity = True
        if is_excluded:
            continue
        if any(p_cf == prev.casefold() for prev in final_paths):
            continue
        if any(paths_overlap(prev, p) and len(prev) <= len(p) for prev in final_paths):
            continue
        final_paths = [prev for prev in final_paths if not (paths_overlap(prev, p) and len(p) < len(prev))]
        final_paths.append(p)

    if not final_paths:
        return [], False

    # Verify extracted targets against real repo when available; non-existent non-creation paths stay unresolved (human review)
    is_creation = bool(_BP_CREATE_MARKER_RE.search(prompt))
    all_verified = not had_ambiguity
    if repo_root is not None and repo_root.is_dir():
        for p in final_paths:
            target_disk = repo_root / p
            if target_disk.exists():
                continue
            if is_creation and target_disk.parent.is_dir():
                continue
            all_verified = False
            break
    return final_paths, all_verified


def _is_frontend_path(path: str) -> bool:
    low = path.casefold()
    first = low.split("/", 1)[0]
    if first in _BLUEPRINT_FRONTEND_DIRS:
        return True
    dot = low.rfind(".")
    return dot != -1 and low[dot:] in _BLUEPRINT_FRONTEND_EXTS


def _assign_blueprint_paths(
    workers: list[str],
    *,
    explicit_paths: list[str],
    repo_dirs: list[str],
    single_worker: bool,
) -> tuple[dict[str, list[str]], bool]:
    if not workers:
        return {}, False
    if explicit_paths:
        if single_worker or len(workers) == 1:
            return {workers[0]: list(explicit_paths)}, True
        buckets: dict[str, list[str]] = {w: [] for w in workers}
        fe_workers = [w for w in workers if w == "kimicode"]
        other_workers = [w for w in workers if w != "kimicode"] or list(workers)
        rr = 0
        for p in explicit_paths:
            if fe_workers and _is_frontend_path(p):
                buckets[fe_workers[0]].append(p)
            else:
                target = other_workers[rr % len(other_workers)]
                buckets[target].append(p)
                rr += 1
        assigned = {w: ps for w, ps in buckets.items() if ps}
        return assigned, True

    if single_worker or len(workers) == 1:
        return {workers[0]: ["*"]}, False

    if len(repo_dirs) < 2:
        return {}, False

    used: set[str] = set()
    dir_by_cf = {d.casefold(): d for d in repo_dirs}
    assigned_dirs: dict[str, list[str]] = {}
    for w in workers:
        prefs = _BLUEPRINT_FRONTEND_DIRS if w == "kimicode" else _BLUEPRINT_BACKEND_DIRS
        picked = next((dir_by_cf[p] for p in prefs if p in dir_by_cf and dir_by_cf[p] not in used), None)
        if picked is None:
            picked = next((d for d in repo_dirs if d not in used), None)
        if picked is not None:
            used.add(picked)
            assigned_dirs[w] = [picked]
    if len(assigned_dirs) < 2:
        return {}, False
    return assigned_dirs, False


def _build_blueprint_strategies(
    prompt: str,
    *,
    lead_role: str,
    complexity_tier: str,
    quotas: Mapping[str, Any] | None = None,
    ops_state: Mapping[str, Any] | None = None,
    allow_zcode: bool = False,
    excluded_workers: Iterable[str] = (),
    allowed_roles: Iterable[str] | None = None,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    del ops_state
    title = _derive_title(prompt)
    scope = _infer_scope(prompt)
    projected = _project_quotas(quotas)
    allowed_set = {str(r).strip().lower() for r in allowed_roles} if allowed_roles is not None else None
    mentioned, excluded = _blueprint_worker_mentions(prompt)
    excluded.update(excluded_workers)
    if not allow_zcode:
        excluded.add("zcode")
    if allowed_set is not None:
        mentioned = {r for r in mentioned if r in allowed_set}
    mentioned.difference_update(excluded)
    mentioned.discard(lead_role)
    requested_zcode = allow_zcode and "zcode" in mentioned
    explicit_workers = [r for r in ROLES if r in mentioned and r != "zcode"]
    if requested_zcode:
        explicit_workers.insert(0, "zcode")
    worker_candidates = list(explicit_workers)
    if not worker_candidates:
        rule_res = _rule_plan(prompt, {})
        worker_candidates = [
            sub["role"] for sub in rule_res["subtasks"]
            if sub["role"] not in excluded | {lead_role}
            and (allowed_set is None or sub["role"] in allowed_set)
        ]

    other_ctrl = "antigravity" if lead_role == "codex" else "codex"
    fallback_pool = list(
        ("dsh", "opencode", "kimicode", other_ctrl)
        if lead_role == "antigravity"
        else ("dsh", "opencode", "kimicode", "antigravity")
    )
    if allowed_roles is not None:
        for extra_r in allowed_roles:
            er = str(extra_r).strip().lower() if isinstance(extra_r, str) else ""
            if er and er != lead_role and er not in fallback_pool:
                fallback_pool.append(er)
    if not explicit_workers:
        for cand in fallback_pool:
            if (
                cand not in worker_candidates
                and cand not in excluded
                and cand != lead_role
                and (allowed_set is None or cand in allowed_set)
            ):
                healthy, _ = _assess_role_quota(cand, projected)
                if healthy or len(worker_candidates) < 2:
                    worker_candidates.append(cand)
            if len(worker_candidates) >= 3:
                break

    multi_workers = worker_candidates if explicit_workers else worker_candidates[:4]
    if not multi_workers:
        raise ValueError("blueprint_no_workers")
    dual_worker = other_ctrl if not explicit_workers and other_ctrl in multi_workers else multi_workers[0]

    repo_path = Path(repo_root) if repo_root else None
    explicit_paths, explicit_verified = _extract_prompt_target_paths(prompt, repo_path)
    repo_dirs = _discover_repo_top_dirs(repo_path)

    def _strategy_entry(
        sid: str, label: str, desc: str, ep_map: dict[str, list[str]], paths_resolved: bool,
    ) -> dict[str, Any]:
        plan_map: dict[str, str] = {
            lead_role: sanitize_draft_text(
                f"担任 {lead_role} 主控：统筹方案边界、派工与只读汇总（任务：{title}）",
                max_chars=1200,
            )
        }
        for wr in ep_map:
            plan_map[wr] = sanitize_draft_text(_default_deliverable_for(wr, prompt, title), max_chars=1200)
        return {
            "id": sid,
            "label": label,
            "description": desc,
            "leadRole": lead_role,
            "scope": scope,
            "complexityTier": complexity_tier,
            "plan": plan_map,
            "exclusivePaths": ep_map,
            "pathsResolved": bool(paths_resolved),
        }

    strategies: list[dict[str, Any]] = []
    multi_ep, multi_resolved = _assign_blueprint_paths(
        multi_workers, explicit_paths=explicit_paths, repo_dirs=repo_dirs, single_worker=False,
    )
    if len(multi_ep) >= 2:
        strategies.append(_strategy_entry(
            "multi", "多端并行", "多执行端按隔离写域并行推进并由主控收口",
            multi_ep, bool(multi_resolved and explicit_verified),
        ))
    dual_ep, dual_resolved = _assign_blueprint_paths(
        [dual_worker], explicit_paths=explicit_paths, repo_dirs=repo_dirs, single_worker=True,
    )
    strategies.append(_strategy_entry(
        "dual", "双核精简", "主控与单核心执行端精简协作，减少协调开销",
        dual_ep, bool(dual_resolved and explicit_verified),
    ))
    return strategies


def compute_blueprint_digest(blueprint: Mapping[str, Any]) -> str:
    """Bind a blueprint and any worker effort overrides to the signed approval."""
    from .dispatch_spec import normalize_dispatch_pool

    gates_raw = blueprint.get("gates") if isinstance(blueprint.get("gates"), Mapping) else {}
    ep_raw = blueprint.get("exclusivePaths") if isinstance(blueprint.get("exclusivePaths"), Mapping) else {}
    ep_norm = {
        str(k): [str(p) for p in v]
        for k, v in sorted(ep_raw.items())
        if isinstance(v, Iterable) and not isinstance(v, (str, bytes))
    }
    plan_raw = blueprint.get("plan") if isinstance(blueprint.get("plan"), Mapping) else {}
    mo_raw = blueprint.get("modelOverrides") if isinstance(blueprint.get("modelOverrides"), Mapping) else {}
    payload = {
        "projectId": str(blueprint.get("projectId") or "proj-default"),
        "baseCommit": str(blueprint.get("baseCommit") or ""),
        "blueprintId": str(blueprint.get("blueprintId") or ""),
        "revision": int(blueprint.get("revision") or 1),
        "leadRole": str(blueprint.get("leadRole") or "codex"),
        "strategyId": str(blueprint.get("strategyId") or "multi"),
        "complexityTier": str(blueprint.get("complexityTier") or "L1"),
        "plan": {str(k): str(v) for k, v in sorted(plan_raw.items())},
        "exclusivePaths": ep_norm,
        "modelOverrides": {str(k): str(v) for k, v in sorted(mo_raw.items())},
        "gates": {
            "gate1": True,
            "gate2": bool(gates_raw.get("gate2", False)),
            "gate3": bool(gates_raw.get("gate3", False)),
            "gate4": True,
        },
        "maxReviewRounds": int(blueprint.get("maxReviewRounds") or 2),
    }
    for key in ("projectWorkspace", "goal", "readonlyMounts"):
        if key in blueprint:
            payload[key] = blueprint[key]
    if blueprint.get("effortOverrides"):
        payload["effortOverrides"] = blueprint["effortOverrides"]
    if blueprint.get("executionModes"):
        payload["executionModes"] = blueprint["executionModes"]
    pool = normalize_dispatch_pool(blueprint)
    if pool:
        payload.update(pool)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_blueprint(
    prompt: str,
    *,
    lead_role: str | None = None,
    strategy_id: str | None = None,
    base_commit: str = "",
    project_id: str = "",
    quotas: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
    ops_state: Mapping[str, Any] | None = None,
    blueprint_id: str | None = None,
    allow_zcode: bool = False,
    allowed_roles: Iterable[str] | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build a read-only Team up 2.0 lead blueprint with canonical blueprintDigest."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    from .dispatch_spec import MAX_DISPATCH_TEXT

    if len(prompt) > MAX_DISPATCH_TEXT:
        raise ValueError("prompt_too_long_max_8000")
    clean_prompt = sanitize_transcript_text(prompt, max_chars=MAX_DISPATCH_TEXT)
    if not clean_prompt:
        raise ValueError("prompt must be a non-empty string")

    effective_lead = _resolve_lead_role(lead_role) or "codex"
    proj_id = str(project_id or "").strip() or "proj-default"
    if not _PROJECT_ID_RE.fullmatch(proj_id):
        raise ValueError("invalid_project_id")
    if not isinstance(base_commit, str):
        raise ValueError("invalid_base_commit")
    clean_base = base_commit.strip()

    tier = _infer_complexity_tier(clean_prompt)
    allowed_set = {str(r).strip().lower() for r in allowed_roles} if allowed_roles is not None else None
    if strategy_id is not None:
        if not isinstance(strategy_id, str) or strategy_id.strip().lower() not in _STRATEGY_IDS:
            raise ValueError("invalid_strategy_id")
        active_sid = strategy_id.strip().lower()
    else:
        named, _excluded = _blueprint_worker_mentions(clean_prompt)
        if not allow_zcode:
            named.discard("zcode")
        if allowed_set is not None:
            named = {r for r in named if r in allowed_set}
        active_sid = "dual" if tier == "L0" and len(named - {effective_lead}) < 2 else "multi"

    bp_id = str(blueprint_id or "").strip() or f"bp-{uuid.uuid4().hex[:16]}"
    strategies = _build_blueprint_strategies(
        clean_prompt,
        lead_role=effective_lead,
        complexity_tier=tier,
        quotas=quotas,
        ops_state=ops_state,
        allow_zcode=allow_zcode,
        allowed_roles=allowed_set,
        repo_root=repo_root,
    )
    active_strategy = next((s for s in strategies if s["id"] == active_sid), strategies[0])
    active_sid = str(active_strategy["id"])

    scope_guess = _infer_scope(clean_prompt)
    gates = {
        "gate1": True,
        "gate2": bool(tier == "L2" or scope_guess in ("frontend", "fullstack")),
        "gate3": bool(tier in ("L1", "L2")),
        "gate4": True,
    }

    bp: dict[str, Any] = {
        "blueprintId": bp_id,
        "revision": 1,
        "projectId": proj_id,
        "baseCommit": clean_base,
        "title": _derive_title(clean_prompt),
        "scope": scope_guess,
        "prompt": clean_prompt,
        "leadRole": effective_lead,
        "strategyId": active_sid,
        "complexityTier": tier,
        "strategies": strategies,
        "plan": copy.deepcopy(active_strategy["plan"]),
        "exclusivePaths": copy.deepcopy(active_strategy["exclusivePaths"]),
        "pathsResolved": bool(active_strategy.get("pathsResolved", False)),
        "modelOverrides": {},
        "gates": gates,
        "maxReviewRounds": 2,
        "inlineComments": [],
    }
    if isinstance(models, Mapping):
        bp["availableModels"] = copy.deepcopy(dict(models))
    bp["blueprintDigest"] = compute_blueprint_digest(bp)
    return bp


def revise_blueprint(
    blueprint: Mapping[str, Any],
    *,
    expected_revision: int,
    strategy_id: str | None = None,
    lead_role: str | None = None,
    inline_comments: Iterable[Any] | None = None,
    mutations: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
    allowed_roles: Iterable[str] | None = None,
    allow_zcode: bool | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Revise a blueprint with optimistic revision concurrency check and digest recomputation."""
    if not isinstance(blueprint, Mapping) or type(blueprint.get("revision")) is not int:
        raise ValueError("invalid_blueprint")
    current_rev = int(blueprint["revision"])
    if type(expected_revision) is not int or expected_revision != current_rev:
        raise ValueError("blueprint_revision_conflict")

    mut = dict(mutations) if isinstance(mutations, Mapping) else {}
    if mutations is not None and not isinstance(mutations, Mapping):
        raise ValueError("invalid_blueprint_mutations")

    allowed_mut_keys = {
        "strategyId", "strategy_id",
        "leadRole", "lead_role",
        "gates",
        "inlineComments", "inline_comments",
        "modelOverrides", "model_overrides", "effortOverrides",
        "workerRoles",
        "exclusivePaths", "exclusive_paths",
    }
    unknown_keys = set(mut) - allowed_mut_keys
    if unknown_keys:
        raise ValueError("disallowed_blueprint_mutation")

    updated = copy.deepcopy(dict(blueprint))
    changed_fields: list[str] = []
    allowed_set = {str(r).strip().lower() for r in allowed_roles} if allowed_roles is not None else None

    new_lead_raw = lead_role if lead_role is not None else mut.get("leadRole", mut.get("lead_role"))
    if new_lead_raw is not None:
        new_lead = _resolve_lead_role(new_lead_raw)
        if new_lead != updated.get("leadRole"):
            updated["leadRole"] = new_lead
            eff_allow_zcode = (
                bool(allow_zcode)
                if allow_zcode is not None
                else any("zcode" in (strategy.get("plan") or {}) for strategy in updated.get("strategies") or [])
            )
            updated["strategies"] = _build_blueprint_strategies(
                str(updated.get("prompt") or updated.get("title") or "任务蓝图"),
                lead_role=new_lead,
                complexity_tier=str(updated.get("complexityTier") or "L1"),
                allow_zcode=eff_allow_zcode,
                excluded_workers=updated.get("excludedWorkers") or (),
                allowed_roles=allowed_set,
                repo_root=repo_root,
            )
            cur_sid = str(updated.get("strategyId") or "multi")
            active_s = next(
                (s for s in updated["strategies"] if s["id"] == cur_sid),
                updated["strategies"][0],
            )
            updated["strategyId"] = str(active_s["id"])
            updated["plan"] = copy.deepcopy(active_s["plan"])
            updated["exclusivePaths"] = copy.deepcopy(active_s["exclusivePaths"])
            updated["pathsResolved"] = bool(active_s.get("pathsResolved", False))
            changed_fields.append("leadRole")

    new_sid_raw = strategy_id if strategy_id is not None else mut.get("strategyId", mut.get("strategy_id"))
    if new_sid_raw is not None:
        if not isinstance(new_sid_raw, str) or new_sid_raw.strip().lower() not in _STRATEGY_IDS:
            raise ValueError("invalid_strategy_id")
        new_sid = new_sid_raw.strip().lower()
        if new_sid != updated.get("strategyId"):
            updated["strategyId"] = new_sid
            active_s = next(
                (s for s in (updated.get("strategies") or []) if s.get("id") == new_sid),
                None,
            )
            if active_s is None:
                raise ValueError("invalid_strategy_id")
            updated["plan"] = copy.deepcopy(active_s["plan"])
            updated["exclusivePaths"] = copy.deepcopy(active_s["exclusivePaths"])
            updated["pathsResolved"] = bool(active_s.get("pathsResolved", False))
            changed_fields.append("strategyId")

    if "workerRoles" in mut:
        requested = mut["workerRoles"]
        plan = updated.get("plan") or {}
        writers = updated.get("exclusivePaths") or {}
        if (not isinstance(requested, list) or not requested
                or any(not isinstance(role, str) or role == updated["leadRole"] or role not in writers
                       or role not in plan for role in requested)
                or len(set(requested)) != len(requested)):
            raise ValueError("invalid_blueprint_workers")
        keep = set(requested)
        if keep != set(writers):
            lead = updated["leadRole"]
            updated["plan"] = {role: desc for role, desc in plan.items() if role == lead or role in keep}
            updated["exclusivePaths"] = {role: paths for role, paths in writers.items() if role in keep}
            removed = set(writers) - keep
            updated["excludedWorkers"] = sorted(set(updated.get("excludedWorkers") or ()) | removed)
            strategies = []
            for variant in updated.get("strategies") or ():
                paths = {role: paths for role, paths in variant["exclusivePaths"].items() if role not in removed}
                if paths:
                    strategies.append({
                        **variant, "exclusivePaths": paths,
                        "plan": {role: desc for role, desc in variant["plan"].items() if role == lead or role in paths},
                    })
            updated["strategies"] = strategies
            changed_fields.extend(("plan", "exclusivePaths"))

    raw_ep_mut = mut.get("exclusivePaths", mut.get("exclusive_paths"))
    if raw_ep_mut is not None:
        from .dispatch_spec import paths_overlap

        if not isinstance(raw_ep_mut, Mapping) or not raw_ep_mut:
            raise ValueError("invalid_exclusive_paths")
        cur_ep = dict(updated.get("exclusivePaths") or {})
        new_ep = {k: list(v) for k, v in cur_ep.items()}
        for raw_role, raw_paths in raw_ep_mut.items():
            if not isinstance(raw_role, str):
                raise ValueError("invalid_exclusive_paths")
            r_norm = raw_role.strip().lower()
            if r_norm not in cur_ep:
                raise ValueError("invalid_exclusive_paths")
            if isinstance(raw_paths, str):
                plist = [raw_paths]
            elif isinstance(raw_paths, list):
                plist = list(raw_paths)
            else:
                raise ValueError("invalid_exclusive_paths")
            norm_list: list[str] = []
            for p_item in plist:
                np = _normalize_blueprint_exclusive_path(p_item)
                if np not in norm_list:
                    norm_list.append(np)
            if not norm_list or len(norm_list) > 16:
                raise ValueError("invalid_exclusive_paths")
            new_ep[r_norm] = norm_list
        role_items = list(new_ep.items())
        for idx_a in range(len(role_items)):
            for idx_b in range(idx_a + 1, len(role_items)):
                if any(paths_overlap(pa, pb) for pa in role_items[idx_a][1] for pb in role_items[idx_b][1]):
                    raise ValueError("cli_write_paths_overlap")
        updated["exclusivePaths"] = new_ep
        updated["pathsResolved"] = True
        for variant in updated.get("strategies") or ():
            if variant.get("id") == updated.get("strategyId"):
                variant["exclusivePaths"] = copy.deepcopy(new_ep)
                variant["pathsResolved"] = True
        if "exclusivePaths" not in changed_fields:
            changed_fields.append("exclusivePaths")

    if "gates" in mut:
        gates_mut = mut["gates"]
        if not isinstance(gates_mut, Mapping):
            raise ValueError("invalid_gate_value")
        cur_gates = dict(updated.get("gates") or {"gate1": True, "gate2": False, "gate3": False, "gate4": True})
        for gk, gv in gates_mut.items():
            if gk not in ("gate1", "gate2", "gate3", "gate4"):
                raise ValueError("invalid_gate_id")
            if gk in ("gate1", "gate4"):
                if gv is not True:
                    raise ValueError("hard_gate_cannot_be_disabled")
                continue
            if not isinstance(gv, bool):
                raise ValueError("invalid_gate_value")
            if cur_gates.get(gk) != gv:
                cur_gates[gk] = gv
                if "gates" not in changed_fields:
                    changed_fields.append("gates")
        cur_gates["gate1"] = True
        cur_gates["gate4"] = True
        updated["gates"] = cur_gates

    raw_mo = mut.get("modelOverrides", mut.get("model_overrides"))
    if raw_mo is not None:
        if not isinstance(raw_mo, Mapping):
            raise ValueError("bad_model_override")
        catalog = models if models is not None else updated.get("availableModels")
        new_mo = dict(updated.get("modelOverrides") or {})
        active_worker_roles = set((updated.get("exclusivePaths") or {}).keys())
        for raw_role, raw_model in raw_mo.items():
            if not isinstance(raw_role, str):
                raise ValueError("bad_model_override")
            role_name = raw_role.strip().lower()
            if (
                (role_name not in ROLES and role_name != "zcode")
                or (allowed_set is not None and role_name not in allowed_set)
                or (role_name not in active_worker_roles)
            ):
                raise ValueError("bad_model_override")
            if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
                if role_name in new_mo:
                    new_mo.pop(role_name, None)
                    if "modelOverrides" not in changed_fields:
                        changed_fields.append("modelOverrides")
                continue
            validated_mid = _validate_model_override_value(role_name, raw_model, models_catalog=catalog)
            if new_mo.get(role_name) != validated_mid:
                new_mo[role_name] = validated_mid
                if "modelOverrides" not in changed_fields:
                    changed_fields.append("modelOverrides")
        updated["modelOverrides"] = new_mo

    # Prune modelOverrides for roles no longer in active worker exclusivePaths (excludes read-only lead)
    active_roles = set((updated.get("exclusivePaths") or {}).keys())
    pruned_mo = {k: v for k, v in (updated.get("modelOverrides") or {}).items() if k in active_roles}
    if pruned_mo != (updated.get("modelOverrides") or {}):
        updated["modelOverrides"] = pruned_mo
        if "modelOverrides" not in changed_fields:
            changed_fields.append("modelOverrides")

    previous_efforts = dict(updated.get("effortOverrides") or {})
    enabled_models = updated.get("modelOverrides") or {}
    old_models = blueprint.get("modelOverrides") or {}
    new_efforts = {
        role: value for role, value in previous_efforts.items()
        if role in active_roles and role in enabled_models and enabled_models[role] == old_models.get(role)
    }
    if "effortOverrides" in mut:
        from .model_probe import _model_entry, validate_effort_override
        raw_efforts = mut["effortOverrides"]
        if not isinstance(raw_efforts, Mapping):
            raise ValueError("bad_effort_override")
        catalog_for_effort = models if models is not None else updated.get("availableModels")
        role_catalog = ((catalog_for_effort or {}).get("roles") or {}) if isinstance(catalog_for_effort, Mapping) else {}
        for raw_role, effort in raw_efforts.items():
            if not isinstance(raw_role, str):
                raise ValueError("bad_effort_override")
            role = raw_role.strip().lower()
            if role not in active_roles:
                raise ValueError("bad_effort_override")
            if effort is None or effort == "":
                new_efforts.pop(role, None)
                continue
            if role not in enabled_models:
                raise ValueError("bad_effort_override")
            model = _model_entry(role_catalog.get(role, {}).get("availableModels") or (), enabled_models[role])
            if model.get("effortLocked"):
                raise ValueError("bad_effort_override")
            new_efforts[role] = validate_effort_override(effort, supported_efforts=model.get("supportedEfforts", ()))
    if "zcode" in enabled_models and "zcode" not in new_efforts:
        raise ValueError("bad_model_override")
    if new_efforts != previous_efforts:
        changed_fields.append("effortOverrides")
    if new_efforts:
        updated["effortOverrides"] = new_efforts
    else:
        updated.pop("effortOverrides", None)

    raw_comments = inline_comments if inline_comments is not None else mut.get("inlineComments", mut.get("inline_comments"))
    if raw_comments is not None:
        if isinstance(raw_comments, (str, Mapping)) or not isinstance(raw_comments, Iterable):
            raise ValueError("invalid_inline_comments")
        cleaned_comments: list[Any] = list(updated.get("inlineComments") or [])
        for item in raw_comments:
            if isinstance(item, str):
                txt = sanitize_draft_text(item, max_chars=400)
                if txt:
                    cleaned_comments.append({"text": txt, "revision": current_rev + 1})
            elif isinstance(item, Mapping):
                txt = sanitize_draft_text(item.get("text") or item.get("comment") or "", max_chars=400)
                if not txt:
                    continue
                entry: dict[str, Any] = {"text": txt, "revision": current_rev + 1}
                valid_comment_roles = allowed_set if allowed_set is not None else ROLES
                if isinstance(item.get("role"), str) and item["role"].strip().lower() in valid_comment_roles:
                    entry["role"] = item["role"].strip().lower()
                if isinstance(item.get("target"), str) and item["target"].strip():
                    entry["target"] = sanitize_draft_text(item["target"], max_chars=80)
                cleaned_comments.append(entry)
            else:
                raise ValueError("invalid_inline_comments")
        updated["inlineComments"] = cleaned_comments[-32:]
        changed_fields.append("inlineComments")

    updated["gates"] = {
        "gate1": True,
        "gate2": bool((updated.get("gates") or {}).get("gate2", False)),
        "gate3": bool((updated.get("gates") or {}).get("gate3", False)),
        "gate4": True,
    }
    updated["maxReviewRounds"] = 2
    updated["revision"] = current_rev + 1
    updated["blueprintDigest"] = compute_blueprint_digest(updated)
    requires_reapproval = bool(
        set(changed_fields) & {"leadRole", "strategyId", "plan", "exclusivePaths", "modelOverrides", "effortOverrides"}
    )
    updated["diffSummary"] = {
        "fromRevision": current_rev,
        "toRevision": updated["revision"],
        "changedFields": changed_fields,
        "requiresHighIlReapproval": requires_reapproval,
        "summary": (
            f"修订 v{current_rev} -> v{updated['revision']}（变更：{', '.join(changed_fields)}）"
            if changed_fields
            else f"修订 v{current_rev} -> v{updated['revision']}（无字段变更）"
        ),
    }
    return updated
