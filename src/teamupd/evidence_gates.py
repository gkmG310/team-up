"""Fail-closed L0-L4 evidence ladder and gate evaluation for Team Up deliveries."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import re
from typing import Any

__all__ = [
    "EVIDENCE_LEVELS",
    "normalize_evidence_level",
    "classify_check_level",
    "evaluate_evidence_ladder",
    "check_evidence_gate",
    "format_evidence_badge",
]

EVIDENCE_LEVELS: tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4")
_LEVEL_RANK: dict[str, int] = {lvl: idx for idx, lvl in enumerate(EVIDENCE_LEVELS)}

_BADGE_LABELS: dict[str, str] = {
    "L0": "L0 · 无有效证据",
    "L1": "L1 · 静态/编译",
    "L2": "L2 · 单测通过",
    "L3": "L3 · 隔离/实机验证",
    "L4": "L4 · 终审放行",
}

_L3_RE = re.compile(
    r"(?i)(?:\bdocker\b|\bsmoke\b|\be2e\b|end[-_ ]to[-_ ]end|\bcontainer\b|live[-_ ]smoke|\bplaywright\b|\bcypress\b)"
)
_L2_RE = re.compile(
    r"(?i)(?:\bunittest\b|\bpytest\b|\bvitest\b|\bjest\b|\bmocha\b|\bcargo\s+test\b|\bgo\s+test\b|\b(?:npm|pnpm|yarn)\s+test\b|\btests\.)"
)
_L1_RE = re.compile(
    r"(?i)(?:\bpy_compile\b|\btsc\b|\bruff\b|\beslint\b|\bmypy\b|\bflake8\b|\bcargo\s+check\b|\bgo\s+vet\b|\bnode\s+--check\b|\blint\b|\btypecheck\b|\bcompile\b|\bhygiene\b)"
)


def normalize_evidence_level(raw: Any) -> str:
    """Normalize an evidence level string to uppercase L0-L4 or raise ValueError."""
    if not isinstance(raw, str):
        raise ValueError(f"invalid_evidence_level: expected str, got {type(raw).__name__}")
    norm = raw.strip().upper()
    if norm not in _LEVEL_RANK:
        raise ValueError(f"invalid_evidence_level: {raw!r} not in {EVIDENCE_LEVELS}")
    return norm


def format_evidence_badge(level: str) -> str:
    """Return concise Chinese badge label for a validated evidence level."""
    norm = normalize_evidence_level(level)
    return _BADGE_LABELS[norm]


def classify_check_level(
    check_name: str,
    argv: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Classify a verification check into L1 (static/compile), L2 (automated tests), or L3 (isolated/smoke)."""
    parts: list[str] = []
    if isinstance(check_name, str) and check_name.strip():
        parts.append(check_name.strip())
    if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)):
        for tok in argv:
            if isinstance(tok, str) and tok.strip():
                parts.append(tok.strip())
    joined = " ".join(parts)
    if not joined:
        return "L1"
    if _L3_RE.search(joined):
        return "L3"
    if _L2_RE.search(joined):
        return "L2"
    if _L1_RE.search(joined):
        return "L1"
    return "L1"


def _parse_check_record(raw: Any, idx: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {
            "name": f"check-{idx}",
            "level": "L1",
            "passed": False,
        }
    name = str(raw.get("name") or raw.get("checkName") or f"check-{idx}").strip() or f"check-{idx}"
    raw_argv = raw.get("argv")
    argv = list(raw_argv) if isinstance(raw_argv, (list, tuple)) else None

    explicit_level = raw.get("level")
    if isinstance(explicit_level, str) and explicit_level.strip().upper() in ("L1", "L2", "L3"):
        level = explicit_level.strip().upper()
    else:
        level = classify_check_level(name, argv)

    if "passed" in raw:
        passed = raw["passed"] is True
    elif "ok" in raw:
        passed = raw["ok"] is True
    elif "exitCode" in raw:
        passed = (not isinstance(raw["exitCode"], bool)) and raw["exitCode"] == 0
    elif "exit_code" in raw:
        passed = (not isinstance(raw["exit_code"], bool)) and raw["exit_code"] == 0
    else:
        passed = False

    return {
        "name": name,
        "level": level,
        "passed": passed,
    }


def evaluate_evidence_ladder(
    *,
    checks: Iterable[Mapping[str, Any]] | None = None,
    isolated_verified: bool = False,
    live_smoke_passed: bool = False,
    adversarial_approved: bool = False,
    human_approved: bool = False,
) -> dict[str, Any]:
    """Evaluate fail-closed L0-L4 evidence ladder from checks and higher-level attestations."""
    passed_by_level: dict[str, list[str]] = {"L1": [], "L2": [], "L3": []}
    failed_by_level: dict[str, list[str]] = {"L1": [], "L2": [], "L3": []}
    failed_checks: list[dict[str, Any]] = []

    if checks is not None:
        for idx, item in enumerate(checks, start=1):
            rec = _parse_check_record(item, idx)
            lvl = rec["level"]
            if rec["passed"]:
                passed_by_level[lvl].append(rec["name"])
            else:
                failed_by_level[lvl].append(rec["name"])
                failed_checks.append(rec)

    l1_failed = bool(failed_by_level["L1"])
    l2_failed = bool(failed_by_level["L2"])
    l3_failed = bool(failed_by_level["L3"])

    blockers: list[str] = []
    if l1_failed:
        blockers.append(f"L1 静态/编译检查未通过: {', '.join(failed_by_level['L1'])}")
    if l2_failed:
        blockers.append(f"L2 自动化测试未通过: {', '.join(failed_by_level['L2'])}")
    if l3_failed:
        blockers.append(f"L3 隔离/实机验证未通过: {', '.join(failed_by_level['L3'])}")

    # Fail-closed continuous ladder
    tier_l1 = (not l1_failed) and (
        bool(passed_by_level["L1"]) or ((not l2_failed) and bool(passed_by_level["L2"]))
    )
    tier_l2 = tier_l1 and (not l2_failed) and bool(passed_by_level["L2"])
    tier_l3 = (
        (not l1_failed)
        and (not l2_failed)
        and (not l3_failed)
        and (
            (tier_l2 and (isolated_verified is True or live_smoke_passed is True or bool(passed_by_level["L3"])))
            or (live_smoke_passed is True)
        )
    )
    tier_l4 = tier_l3 and (adversarial_approved is True or human_approved is True)

    if tier_l4:
        achieved = "L4"
    elif tier_l3:
        achieved = "L3"
    elif tier_l2:
        achieved = "L2"
    elif tier_l1:
        achieved = "L1"
    else:
        achieved = "L0"

    tiers = {
        "L1": tier_l1,
        "L2": tier_l2,
        "L3": tier_l3,
        "L4": tier_l4,
    }
    return {
        "level": achieved,
        "badge": format_evidence_badge(achieved),
        "tiers": tiers,
        "failedChecks": failed_checks,
        "blockers": blockers,
        "details": {
            "tiers": dict(tiers),
            "failedChecks": list(failed_checks),
        },
    }


def check_evidence_gate(achieved_level: str, required_level: str) -> dict[str, Any]:
    """Compare achieved evidence level against required threshold (fail-closed on invalid levels)."""
    norm_a = normalize_evidence_level(achieved_level)
    norm_r = normalize_evidence_level(required_level)
    rank_a = _LEVEL_RANK[norm_a]
    rank_r = _LEVEL_RANK[norm_r]
    return {
        "passed": rank_a >= rank_r,
        "achieved": norm_a,
        "required": norm_r,
        "gap": max(0, rank_r - rank_a),
    }
