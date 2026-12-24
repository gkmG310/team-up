"""Risk-triggered heterogeneous review and bounded auto-rework policy for Team Up v0.9.0."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

__all__ = [
    "ROLE_MODEL_FAMILIES",
    "HIGH_RISK_SURFACES",
    "role_model_family",
    "assess_change_risk",
    "select_heterogeneous_reviewers",
    "evaluate_auto_rework_policy",
]

ROLE_MODEL_FAMILIES: dict[str, str] = {
    "codex": "openai",
    "antigravity": "google",
    "gemini": "google",
    "geminiweb": "google",
    "claude": "anthropic",
    "kimicode": "moonshot",
    "kimiwork": "moonshot",
    "dsh": "multi",
    "opencode": "multi",
    "zcode": "multi",
    "codebuddy": "multi",
}

HIGH_RISK_SURFACES: frozenset[str] = frozenset({
    "security_auth",
    "concurrency_lifecycle",
    "schema_migration",
})

_DEFAULT_PREFERRED_ORDER: tuple[str, ...] = (
    "codex",
    "antigravity",
    "claude",
    "geminiweb",
)

_SECURITY_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:remote_access|mcp_remote|remote_mcp_setup|mcp_bridge|mcp_fs|worker_protocol|kimi_auth|auth|oauth|security|csp|cookie|ssrf|webhook)(?:[^/]*)(?:\.[a-z0-9]+)?$"
)
_SECURITY_DIFF_RE = re.compile(
    r"(?i)\b(?:oauth|remote_access|mcp_remote|content-security-policy|csp|set-cookie|cookie|ssrf|webhook|bearer|authorization|api[_-]?key|secret[_-]?key|hmac|jwt|csrf|cors|redact|sanitize|permission|token[_-]?auth|access[_-]?token)\b|鉴权|脱敏|权限"
)

_CONCURRENCY_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:scheduler|reloader|daemon|runtime|keep_awake|worker_stream|workers|headless_job)(?:\.[a-z0-9]+)?$"
)
_CONCURRENCY_DIFF_RE = re.compile(
    r"(?i)\b(?:threading\.lock|rlock|asyncio\.lock|fcntl\.flock|msvcrt\.locking|filelock|acquire\(|scheduler|drain|lease|subprocess\.|popen\(|pidfile|pid\b|reloader|begin\s+immediate|begin\s+exclusive|wal\b|sqlite3\.connect|commit\(|rollback\(|deadlock|race\s+condition|atomic)\b"
)

_SCHEMA_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:store|store_projects|store_telemetry|project_memory|migrations?|schema)(?:\.[a-z0-9]+)?$|/migrations?/"
)
_SCHEMA_DIFF_RE = re.compile(
    r"(?i)\b(?:alter\s+table|create\s+table|drop\s+table|pragma\s+|user_version|schema_version|migration|migrate_)\b"
)

_SURFACE_SCORES: dict[str, int] = {
    "security_auth": 4,
    "concurrency_lifecycle": 4,
    "schema_migration": 4,
    "cross_module_core": 2,
}


def _normalize_role(role: str) -> str:
    return str(role or "").strip().lower()


def _normalize_path(path: str) -> str:
    s = str(path or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _is_doc_or_test_path(norm_path: str) -> bool:
    low = norm_path.lower()
    if low.startswith("docs/") or low.startswith("tests/"):
        return True
    return low.endswith(".md") or low.endswith(".txt")


def _top_level_subsystem(norm_path: str) -> str:
    parts = [part for part in norm_path.split("/") if part]
    if not parts:
        return ""
    head = parts[0].lower()
    if head in {"tests", "docs", ".github", ".teamup"}:
        return ""
    if head == "src" and len(parts) >= 2:
        return f"src/{parts[1].lower()}"
    return head


def _is_core_backend_module(norm_path: str) -> bool:
    low = norm_path.lower()
    if not low.endswith(".py"):
        return False
    return low.startswith("src/teamupd/") or low.startswith("src/trisession/")


def _dedupe_roles(roles: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in roles:
        role = _normalize_role(raw)
        if role and role not in seen:
            seen.add(role)
            out.append(role)
    return out


def role_model_family(role: str) -> str:
    """Map a Team Up worker role to its underlying model family."""
    norm = _normalize_role(role)
    if norm in ROLE_MODEL_FAMILIES:
        return ROLE_MODEL_FAMILIES[norm]
    return f"unknown:{norm}"


def assess_change_risk(
    changed_paths: Sequence[str],
    *,
    diff_text: str = "",
    card_count: int = 1,
) -> dict[str, Any]:
    """Deterministically assess risk surfaces and required evidence level for a change."""
    del card_count  # Reserved for future wave-level weighting; kept for stable signature.
    norm_paths: list[str] = []
    seen_paths: set[str] = set()
    for raw in changed_paths:
        norm = _normalize_path(raw)
        if norm and norm not in seen_paths:
            seen_paths.add(norm)
            norm_paths.append(norm)

    diff = str(diff_text or "")
    surfaces: list[str] = []
    reasons: list[str] = []

    def _add_surface(name: str, reason: str) -> None:
        if name not in surfaces:
            surfaces.append(name)
        if reason not in reasons:
            reasons.append(reason)

    sec_paths = [p for p in norm_paths if not _is_doc_or_test_path(p) and _SECURITY_PATH_RE.search(p)]
    sec_diff = _SECURITY_DIFF_RE.search(diff) if diff else None
    if sec_paths:
        _add_surface("security_auth", f"security_auth_path:{sec_paths[0]}")
    if sec_diff:
        _add_surface("security_auth", f"security_auth_diff:{sec_diff.group(0).lower()}")

    conc_paths = [p for p in norm_paths if not _is_doc_or_test_path(p) and _CONCURRENCY_PATH_RE.search(p)]
    conc_diff = _CONCURRENCY_DIFF_RE.search(diff) if diff else None
    if conc_paths:
        _add_surface("concurrency_lifecycle", f"concurrency_lifecycle_path:{conc_paths[0]}")
    if conc_diff:
        _add_surface("concurrency_lifecycle", f"concurrency_lifecycle_diff:{conc_diff.group(0).lower()}")

    schema_paths = [p for p in norm_paths if not _is_doc_or_test_path(p) and _SCHEMA_PATH_RE.search(p)]
    schema_diff = _SCHEMA_DIFF_RE.search(diff) if diff else None
    if schema_paths:
        _add_surface("schema_migration", f"schema_migration_path:{schema_paths[0]}")
    if schema_diff:
        _add_surface("schema_migration", f"schema_migration_diff:{schema_diff.group(0).lower()}")

    subsystems = sorted({s for s in (_top_level_subsystem(p) for p in norm_paths) if s})
    core_modules = sorted({p for p in norm_paths if _is_core_backend_module(p)})
    if len(subsystems) >= 3:
        _add_surface("cross_module_core", f"cross_subsystems:{len(subsystems)}")
    if len(core_modules) >= 4:
        _add_surface("cross_module_core", f"core_backend_modules:{len(core_modules)}")

    high_hits = [s for s in surfaces if s in HIGH_RISK_SURFACES]
    medium_hits = [s for s in surfaces if s not in HIGH_RISK_SURFACES]
    score = sum(_SURFACE_SCORES.get(s, 1) for s in surfaces)

    if high_hits or len(medium_hits) >= 2:
        risk_level = "high"
        triggers_review = True
        required_evidence = "L3"
    elif medium_hits:
        risk_level = "medium"
        triggers_review = True
        required_evidence = "L2"
    else:
        risk_level = "low"
        triggers_review = False
        required_evidence = "L1"

    return {
        "riskLevel": risk_level,
        "triggersReview": triggers_review,
        "requiredEvidenceLevel": required_evidence,
        "riskSurfaces": surfaces,
        "reasons": reasons,
        "score": score,
    }


def select_heterogeneous_reviewers(
    author_roles: Sequence[str],
    candidate_roles: Sequence[str],
    *,
    preferred_order: Sequence[str] = _DEFAULT_PREFERRED_ORDER,
    max_reviewers: int = 2,
) -> dict[str, Any]:
    """Select reviewer roles prioritizing model families distinct from the authors."""
    authors = _dedupe_roles(author_roles)
    author_set = set(authors)
    author_families: list[str] = []
    for role in authors:
        fam = role_model_family(role)
        if fam not in author_families:
            author_families.append(fam)
    author_family_set = set(author_families)

    candidates = [r for r in _dedupe_roles(candidate_roles) if r not in author_set]
    pref_list = _dedupe_roles(preferred_order)
    pref_index = {role: idx for idx, role in enumerate(pref_list)}
    ordered_candidates = sorted(
        enumerate(candidates),
        key=lambda item: (0 if item[1] in pref_index else 1, pref_index.get(item[1], item[0]), item[0]),
    )
    ranked = [role for _, role in ordered_candidates]

    cap = max(0, int(max_reviewers))
    if cap == 0 or not ranked:
        return {
            "selected": [],
            "heterogeneous": False,
            "authorFamilies": author_families,
            "reviewerFamilies": [],
            "fallbackReason": "no_candidates",
        }

    hetero_pool = [r for r in ranked if role_model_family(r) not in author_family_set]
    same_pool = [r for r in ranked if role_model_family(r) in author_family_set]

    if hetero_pool:
        selected: list[str] = []
        used_families: set[str] = set()
        for role in hetero_pool:
            if len(selected) >= cap:
                break
            fam = role_model_family(role)
            if fam not in used_families:
                selected.append(role)
                used_families.add(fam)
        if len(selected) < cap:
            for role in hetero_pool:
                if len(selected) >= cap:
                    break
                if role not in selected:
                    selected.append(role)
        reviewer_families: list[str] = []
        for role in selected:
            fam = role_model_family(role)
            if fam not in reviewer_families:
                reviewer_families.append(fam)
        return {
            "selected": selected,
            "heterogeneous": True,
            "authorFamilies": author_families,
            "reviewerFamilies": reviewer_families,
            "fallbackReason": "",
        }

    selected = same_pool[:cap]
    reviewer_families = []
    for role in selected:
        fam = role_model_family(role)
        if fam not in reviewer_families:
            reviewer_families.append(fam)
    return {
        "selected": selected,
        "heterogeneous": False,
        "authorFamilies": author_families,
        "reviewerFamilies": reviewer_families,
        "fallbackReason": "same_family_only",
    }


def _extract_target_files(review_result: Mapping[str, Any]) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        norm = _normalize_path(raw) if isinstance(raw, str) else ""
        if norm and norm not in seen:
            seen.add(norm)
            targets.append(norm)

    raw_targets = review_result.get("reworkTargets")
    if isinstance(raw_targets, Sequence) and not isinstance(raw_targets, (str, bytes)):
        for item in raw_targets:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, Mapping):
                _add(item.get("file") or item.get("path"))

    raw_findings = review_result.get("findings")
    if isinstance(raw_findings, Sequence) and not isinstance(raw_findings, (str, bytes)):
        for finding in raw_findings:
            if not isinstance(finding, Mapping):
                continue
            severity = str(finding.get("severity") or "").strip().lower()
            is_blocker = severity == "blocker" or finding.get("blocksRelease") is True
            if is_blocker:
                _add(finding.get("file") or finding.get("path"))

    return targets


def evaluate_auto_rework_policy(
    *,
    review_result: Mapping[str, Any],
    risk_assessment: Mapping[str, Any],
    prior_auto_rework_rounds: int = 0,
    max_auto_rework_rounds: int = 1,
    enabled: bool = True,
) -> dict[str, Any]:
    """Fail-closed bounded auto-rework guard capped strictly to [0, 2] rounds."""
    del risk_assessment  # Kept as explicit policy input for future risk-tiered caps.
    cap = max(0, min(2, int(max_auto_rework_rounds)))
    prior = max(0, int(prior_auto_rework_rounds))
    target_files = _extract_target_files(review_result)

    if enabled is not True:
        return {
            "shouldAutoRework": False,
            "nextRound": prior,
            "remainingRounds": max(0, cap - prior),
            "reason": "disabled",
            "targetFiles": [],
        }

    if review_result.get("blocksRelease") is not True:
        return {
            "shouldAutoRework": False,
            "nextRound": prior,
            "remainingRounds": max(0, cap - prior),
            "reason": "not_blocked",
            "targetFiles": [],
        }

    if prior >= cap:
        return {
            "shouldAutoRework": False,
            "nextRound": prior,
            "remainingRounds": 0,
            "reason": "auto_rework_cap_reached",
            "targetFiles": target_files,
        }

    if not target_files:
        return {
            "shouldAutoRework": False,
            "nextRound": prior,
            "remainingRounds": cap - prior,
            "reason": "no_actionable_targets",
            "targetFiles": [],
        }

    return {
        "shouldAutoRework": True,
        "nextRound": prior + 1,
        "remainingRounds": cap - prior - 1,
        "reason": "blocker_auto_rework_eligible",
        "targetFiles": target_files,
    }
