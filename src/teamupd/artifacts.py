"""Multi-artifact acceptance validators and host capability checks for Team Up U1 Slice 2.

Extends the single task ledger beyond Git code changes to support:
- `code`          (default: full existing Git worktree + verifyCommands + merge path)
- `consult`       (read-only consultation: conclusion + optional evidence/open questions, no Git required)
- `research`      (read-only research: conclusion + verifiable citations, no Git required)
- `file`          (file deliverable: disk existence, corruption/empty check, SHA-256 version pin, safe preview)
- `controlled_op` (controlled external action: explicit readback verification before acceptance/retry)
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from trisession.readable_diff import redact_secrets_only


ARTIFACT_TYPES = ("code", "consult", "research", "file", "controlled_op")

_PREVIEWABLE_EXTS = frozenset({
    ".txt", ".md", ".markdown", ".json", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".html", ".xml", ".log",
})
_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_MAX_DELIVERABLES = 50
_MAX_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB streaming hash cap
_MAX_JSON_PARSE_BYTES = 2 * 1024 * 1024  # 2 MiB JSON parse cap (larger JSON fails closed as unverified)
_OK_CONTROLLED_OUTCOMES = frozenset({"ok", "success", "succeeded", "completed", "applied"})


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_artifact_type(raw: Any) -> str:
    val = str(raw or "code").strip().lower()
    if val in ARTIFACT_TYPES:
        return val
    return "code"


def requires_git_workspace(artifact_type: str) -> bool:
    return normalize_artifact_type(artifact_type) == "code"


def check_host_capabilities(
    required_capabilities: list[str] | tuple[str, ...] | None,
    declared_capabilities: dict[str, Any] | set[str] | list[str] | None,
) -> list[str]:
    """Return missing capability keys explicitly (never silently assume a host has a tool)."""
    req = [str(c).strip() for c in (required_capabilities or []) if str(c).strip()]
    if not req:
        return []
    available: set[str] = set()
    if isinstance(declared_capabilities, dict):
        for k, v in declared_capabilities.items():
            if v is True:
                available.add(str(k).strip())
    elif isinstance(declared_capabilities, (set, list, tuple)):
        for k in declared_capabilities:
            if str(k).strip():
                available.add(str(k).strip())
    return [c for c in req if c not in available]


def _has_unsafe_path_component(p: Path) -> bool:
    raw = str(p)
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    for part in p.parts:
        stem = part.split(".")[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            return True
    return False


def _resolve_safe_deliverable_path(raw_path: str, workspace: Path | None) -> Path | None:
    text = str(raw_path or "").strip()
    if not text or "\x00" in text or text.startswith("\\\\") or text.startswith("//"):
        return None
    p = Path(text)
    if _has_unsafe_path_component(p):
        return None
    if workspace is None:
        return None
    root = Path(workspace).resolve()
    candidate = p if p.is_absolute() else (root / p)
    try:
        # Reject symlinks along the path inside workspace as well as final target
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root)
        # Walk parent chain up to root to ensure no symlink hop
        cur = candidate
        while True:
            if cur.is_symlink():
                return None
            if cur == root or cur.parent == cur:
                break
            cur = cur.parent
    except Exception:
        return None
    if _has_unsafe_path_component(resolved):
        return None
    return resolved


def _inspect_file_deliverable(item: dict[str, Any], workspace: Path | None) -> dict[str, Any]:
    raw_path = str(item.get("path") or "").strip()
    expected_sha = str(item.get("expectedSha256") or item.get("expected_sha256") or "").strip().lower()
    expected_version = str(item.get("version") or "").strip()
    resolved = _resolve_safe_deliverable_path(raw_path, workspace)
    if resolved is None:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_path_unsafe",
            "reasonZh": f"交付文件路径超出工作目录范围、含符号链接或非法: {raw_path}",
        }
    if not resolved.exists() or not resolved.is_file() or resolved.is_symlink():
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_missing",
            "reasonZh": f"交付文件不存在: {raw_path}",
        }
    try:
        st = resolved.stat()
    except OSError as exc:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_corrupted",
            "reasonZh": f"交付文件无法读取（可能损坏）: {exc}",
        }
    if st.st_size == 0:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_corrupted",
            "reasonZh": f"交付文件为空（0 字节，疑似损坏）: {raw_path}",
        }
    if st.st_size > _MAX_FILE_BYTES:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_too_large",
            "reasonZh": f"交付文件超出 64 MiB 校验上限: {raw_path}",
        }

    # Stream SHA-256 in 64 KiB chunks while capturing bounded prefix for preview/JSON check
    hasher = hashlib.sha256()
    head_buf = bytearray()
    total_size = 0
    try:
        with resolved.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > _MAX_FILE_BYTES:
                    return {
                        "path": raw_path,
                        "ok": False,
                        "code": "artifact_too_large",
                        "reasonZh": f"交付文件超出 64 MiB 校验上限: {raw_path}",
                    }
                hasher.update(chunk)
                if len(head_buf) < _MAX_JSON_PARSE_BYTES:
                    need = _MAX_JSON_PARSE_BYTES - len(head_buf)
                    head_buf.extend(chunk[:need])
    except OSError as exc:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_corrupted",
            "reasonZh": f"交付文件无法读取（可能损坏）: {exc}",
        }

    if total_size == 0:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_corrupted",
            "reasonZh": f"交付文件为空（0 字节，疑似损坏）: {raw_path}",
        }

    if resolved.suffix.lower() == ".json":
        if total_size > _MAX_JSON_PARSE_BYTES:
            return {
                "path": raw_path,
                "ok": False,
                "code": "artifact_unverified_too_large",
                "reasonZh": f"JSON 交付文件超过 2 MiB 解析上限，未能验证格式完整性: {raw_path}",
            }
        try:
            json.loads(bytes(head_buf).decode("utf-8"))
        except Exception:
            return {
                "path": raw_path,
                "ok": False,
                "code": "artifact_corrupted",
                "reasonZh": f"JSON 交付文件格式损坏: {raw_path}",
            }

    actual_sha = hasher.hexdigest()
    if expected_sha and actual_sha != expected_sha:
        return {
            "path": raw_path,
            "ok": False,
            "code": "artifact_version_mismatch",
            "reasonZh": f"交付文件哈希不匹配（版本已被替换或篡改）: {raw_path}",
            "expectedSha256": expected_sha,
            "actualSha256": actual_sha,
        }
    preview_text = ""
    if resolved.suffix.lower() in _PREVIEWABLE_EXTS:
        try:
            raw_txt = bytes(head_buf[:4096]).decode("utf-8", errors="replace")
            preview_text = redact_secrets_only(raw_txt)[:1200]
        except Exception:
            preview_text = ""
    return {
        "path": raw_path,
        "ok": True,
        "code": "verified",
        "sizeBytes": total_size,
        "sha256": actual_sha,
        "version": expected_version or actual_sha[:12],
        "mimeType": str(item.get("mimeType") or item.get("mime_type") or "")[:80],
        "previewText": preview_text,
    }


def _merge_authoritative_deliverables(spec_list: Any, ev_list: Any) -> tuple[list[dict[str, Any]], bool]:
    """Spec deliverables are authoritative: evidence cannot drop pinned spec files or weaken expectedSha256.
    Returns `(merged_items, limit_exceeded)` and NEVER silently drops items past `_MAX_DELIVERABLES`."""
    s_items = [x if isinstance(x, dict) else {"path": str(x)} for x in (spec_list if isinstance(spec_list, list) else [])]
    e_items = [x if isinstance(x, dict) else {"path": str(x)} for x in (ev_list if isinstance(ev_list, list) else [])]
    if not s_items:
        return e_items, len(e_items) > _MAX_DELIVERABLES
    e_by_path = {str(x.get("path") or "").strip(): x for x in e_items if str(x.get("path") or "").strip()}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sp_item in s_items:
        p = str(sp_item.get("path") or "").strip()
        seen.add(p)
        ev_item = e_by_path.get(p) or {}
        # Spec expectedSha256 & version ALWAYS win over caller evidence!
        combined = {**ev_item, **sp_item}
        if sp_item.get("expectedSha256") or sp_item.get("expected_sha256"):
            combined["expectedSha256"] = sp_item.get("expectedSha256") or sp_item.get("expected_sha256")
        merged.append(combined)
    for ev_item in e_items:
        p = str(ev_item.get("path") or "").strip()
        if p and p not in seen:
            seen.add(p)
            merged.append(ev_item)
    return merged, len(merged) > _MAX_DELIVERABLES


def evaluate_artifact_acceptance(
    artifact_type: str,
    *,
    spec: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    workspace: Path | None = None,
    declared_capabilities: dict[str, Any] | set[str] | list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate acceptance strictly by artifact type and fail closed on missing/corrupted evidence."""
    atype = normalize_artifact_type(artifact_type)
    sp = spec if isinstance(spec, dict) else {}
    ev = evidence if isinstance(evidence, dict) else {}
    now = _utcnow()

    if atype == "code":
        return {
            "passed": False,
            "code": "code_acceptance_via_verify_and_merge",
            "reasonZh": "代码任务必须走独立工作树验证与合入验收路径，禁止通过非代码产物接口跳过合入校验",
            "artifactType": "code",
            "verifiedAt": now,
            "missingCapabilities": [],
            "checks": [],
            "preview": None,
        }

    # Authoritative spec requiredCapabilities cannot be dropped by evidence
    req_caps: list[str] = []
    for src_caps in (sp.get("requiredCapabilities"), ev.get("requiredCapabilities")):
        if isinstance(src_caps, list):
            for c in src_caps:
                cs = str(c).strip()
                if cs and cs not in req_caps:
                    req_caps.append(cs)
    missing_caps = check_host_capabilities(req_caps, declared_capabilities) if req_caps else []
    if missing_caps:
        return {
            "passed": False,
            "code": "capability_missing",
            "reasonZh": f"当前宿主缺少必要能力（待接入）: {', '.join(missing_caps)}",
            "artifactType": atype,
            "verifiedAt": now,
            "missingCapabilities": missing_caps,
            "checks": [],
            "preview": None,
        }

    if atype == "consult":
        conclusion = str(ev.get("conclusion") or ev.get("summary") or "").strip()
        if not conclusion:
            return {
                "passed": False,
                "code": "missing_conclusion",
                "reasonZh": "只读咨询验收缺少可追问结论（conclusion/summary）",
                "artifactType": atype,
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [],
                "preview": None,
            }
        return {
            "passed": True,
            "code": "accepted",
            "reasonZh": "只读咨询结论与依据已核验通过",
            "artifactType": atype,
            "verifiedAt": now,
            "missingCapabilities": [],
            "checks": [{"kind": "conclusion_present", "ok": True}],
            "preview": {
                "conclusion": redact_secrets_only(conclusion)[:2000],
                "openQuestions": [
                    redact_secrets_only(str(x).strip())[:300]
                    for x in (ev.get("openQuestions") or [])
                    if str(x).strip()
                ][:10],
            },
        }

    if atype == "research":
        conclusion = str(ev.get("conclusion") or ev.get("summary") or "").strip()
        raw_cites = ev.get("citations") or []
        citations: list[dict[str, str]] = []
        if isinstance(raw_cites, list):
            for c in raw_cites:
                if isinstance(c, str) and c.strip():
                    citations.append({"source": redact_secrets_only(c.strip())[:300], "excerpt": ""})
                elif isinstance(c, dict):
                    src = str(c.get("source") or c.get("url") or c.get("ref") or c.get("label") or "").strip()
                    if src:
                        citations.append({
                            "source": redact_secrets_only(src)[:300],
                            "excerpt": redact_secrets_only(str(c.get("excerpt") or c.get("note") or "").strip())[:300],
                        })
        if not conclusion:
            return {
                "passed": False,
                "code": "missing_conclusion",
                "reasonZh": "资料调研验收缺少结论",
                "artifactType": atype,
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [],
                "preview": None,
            }
        if not citations:
            return {
                "passed": False,
                "code": "missing_citations",
                "reasonZh": "资料调研必须提供至少 1 条可回查引用来源（citations）",
                "artifactType": atype,
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [{"kind": "citations_present", "ok": False}],
                "preview": None,
            }
        return {
            "passed": True,
            "code": "accepted",
            "reasonZh": f"无 Git 资料调研已通过验收（含 {len(citations)} 条可回查引用）",
            "artifactType": atype,
            "verifiedAt": now,
            "missingCapabilities": [],
            "checks": [
                {"kind": "conclusion_present", "ok": True},
                {"kind": "citations_present", "ok": True, "count": len(citations)},
            ],
            "preview": {
                "conclusion": redact_secrets_only(conclusion)[:2000],
                "citations": citations[:20],
                "caveats": redact_secrets_only(str(ev.get("caveats") or "").strip())[:500],
            },
        }

    if atype == "file":
        deliverables, limit_exceeded = _merge_authoritative_deliverables(sp.get("deliverables"), ev.get("deliverables"))
        if limit_exceeded:
            return {
                "passed": False,
                "code": "deliverables_limit_exceeded",
                "reasonZh": f"交付文件清单共 {len(deliverables)} 项，超过单次校验上限 ({_MAX_DELIVERABLES})，已拒绝静默跳过",
                "artifactType": atype,
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [],
                "preview": None,
            }
        if not deliverables:
            return {
                "passed": False,
                "code": "missing_deliverables",
                "reasonZh": "文件交付验收缺少交付文件清单（deliverables）",
                "artifactType": atype,
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [],
                "preview": None,
            }
        checks = [_inspect_file_deliverable(item, workspace) for item in deliverables]
        failed = [c for c in checks if not c.get("ok")]
        if failed:
            first = failed[0]
            return {
                "passed": False,
                "code": str(first.get("code") or "artifact_corrupted"),
                "reasonZh": str(first.get("reasonZh") or "文件交付校验失败"),
                "artifactType": atype,
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": checks,
                "preview": None,
            }
        return {
            "passed": True,
            "code": "accepted",
            "reasonZh": f"文件交付校验通过（{len(checks)} 个文件完整且版本匹配）",
            "artifactType": atype,
            "verifiedAt": now,
            "missingCapabilities": [],
            "checks": checks,
            "preview": {
                "files": [
                    {
                        "path": c["path"],
                        "sizeBytes": c["sizeBytes"],
                        "sha256": c["sha256"],
                        "version": c["version"],
                        "previewText": c.get("previewText", ""),
                    }
                    for c in checks
                ],
            },
        }

    # controlled_op
    outcome = str(ev.get("outcome") or "").strip().lower()
    raw_rb_state = str(ev.get("readbackState") or ev.get("readback_state") or "").strip().lower()
    readback_state = "confirmed" if raw_rb_state == "confirmed_applied" else raw_rb_state
    readback_verified = ev.get("readbackVerified") is True or ev.get("readback_verified") is True
    if outcome in ("", "unknown") or readback_state in ("", "unknown", "pending") or not readback_verified:
        return {
            "passed": False,
            "code": "readback_required_before_retry",
            "reasonZh": "外部受控操作结果未知或尚未回读确认，已阻断验收与盲目重发，请先回读实际状态",
            "artifactType": atype,
            "verifiedAt": now,
            "missingCapabilities": [],
            "checks": [{"kind": "readback_confirmed", "ok": False, "readbackState": readback_state or "unknown"}],
            "preview": None,
        }
    if outcome not in _OK_CONTROLLED_OUTCOMES or readback_state != "confirmed":
        return {
            "passed": False,
            "code": "controlled_op_not_confirmed",
            "reasonZh": f"受控操作结果或回读未确认成功（outcome={outcome}, readback={readback_state}）",
            "artifactType": atype,
            "verifiedAt": now,
            "missingCapabilities": [],
            "checks": [{"kind": "readback_confirmed", "ok": False, "outcome": outcome, "readbackState": readback_state}],
            "preview": None,
        }
    return {
        "passed": True,
        "code": "accepted",
        "reasonZh": "受控操作已回读确认并通过验收",
        "artifactType": atype,
        "verifiedAt": now,
        "missingCapabilities": [],
        "checks": [{"kind": "readback_confirmed", "ok": True, "outcome": outcome, "readbackState": "confirmed"}],
        "preview": {
            "action": redact_secrets_only(str(ev.get("action") or sp.get("action") or "").strip())[:200],
            "readbackSummary": redact_secrets_only(str(ev.get("readbackSummary") or ev.get("summary") or ""))[:1000],
        },
    }


def evaluate_artifact_evidence(
    *,
    checks: Iterable[Mapping[str, Any]] | None = None,
    isolated_verified: bool = False,
    live_smoke_passed: bool = False,
    adversarial_approved: bool = False,
    human_approved: bool = False,
    required_level: str = "L0",
) -> dict[str, Any]:
    """Evaluate an artifact without executing anything or modifying old records.

    For L2, pass the original run_python_test_check result in checks alongside
    static checks. See details.testResults for passed, failed or unverified.
    Logs and a successful command exit alone cannot establish test success.
    """
    from .evidence_gates import check_evidence_gate, evaluate_evidence_ladder, format_evidence_badge

    if (
        checks is not None
        and not isinstance(checks, (str, bytes, bytearray, Mapping))
        and isinstance(checks, Iterable)
    ):
        checks_list = list(checks)
        legacy_failed: list[dict[str, Any]] = []
        legacy_kinds: list[str] = []
        for item in checks_list:
            if not isinstance(item, Mapping):
                continue
            raw_kind = item.get("kind")
            clean_kind = str(raw_kind).strip().lower() if isinstance(raw_kind, str) else ""
            is_legacy_kind = clean_kind in ("readback_confirmed", "conclusion_present", "citations_present")
            if is_legacy_kind or (
                "kind" in item
                and not item.get("name")
                and not item.get("checkName")
                and not item.get("argv")
            ):
                kind = str(raw_kind or "").strip() or "artifact_acceptance_check"
                legacy_kinds.append(kind)
                legacy_failed.append(
                    {
                        "name": kind,
                        "level": "L0",
                        "passed": False,
                        "reason": "legacy_artifact_acceptance_check_not_code_evidence",
                    }
                )
        if legacy_failed:
            tiers = {"L1": False, "L2": False, "L3": False, "L4": False}
            blockers = [
                f"拒绝混用旧产物验收检查记录 ({', '.join(legacy_kinds)})，其缺少 name/argv 且不可映射为 L1-L4 代码证据"
            ]
            gate = check_evidence_gate("L0", required_level)
            return {
                "level": "L0",
                "badge": format_evidence_badge("L0"),
                "tiers": tiers,
                "failedChecks": legacy_failed,
                "blockers": blockers,
                "details": {
                    "tiers": dict(tiers),
                    "failedChecks": list(legacy_failed),
                    "testResults": [],
                },
                "gate": gate,
            }
        checks = checks_list

    result = evaluate_evidence_ladder(
        checks=checks,
        isolated_verified=isolated_verified,
        live_smoke_passed=live_smoke_passed,
        adversarial_approved=adversarial_approved,
        human_approved=human_approved,
    )
    gate = check_evidence_gate(result["level"], required_level)
    return {**result, "gate": gate}


_ISOLATED_EVIDENCE_KEYS = (
    "isolatedVerified",
    "isolated_verified",
    "isolatedVerifyPassed",
    "isolated_verify_passed",
    "isolatedVerifyVerified",
)
_LIVE_SMOKE_EVIDENCE_KEYS = ("liveSmokePassed", "live_smoke_passed")
_ADVERSARIAL_EVIDENCE_KEYS = (
    "adversarialApproved",
    "adversarial_approved",
    "adversarialReviewApproved",
    "adversarial_review_approved",
    "reviewApproved",
    "review_approved",
)
_HUMAN_EVIDENCE_KEYS = (
    "humanApproved",
    "human_approved",
    "finalApproved",
    "final_approved",
    "finalAccepted",
    "final_accepted",
)
_PASSED_CARD_STATUSES = frozenset({
    "passed", "accepted", "approved", "completed", "done", "success", "succeeded",
})


def _evidence_bool_flag(source: Any, keys: tuple[str, ...]) -> bool | None:
    if not isinstance(source, Mapping):
        return None
    found: bool | None = None
    for key in keys:
        if key not in source:
            continue
        raw = source.get(key)
        if not isinstance(raw, bool):
            continue
        if found is not None and found != raw:
            return False
        found = raw
    return found


def _evidence_card_flag(card: Mapping[str, Any], keys: tuple[str, ...]) -> bool | None:
    direct = _evidence_bool_flag(card, keys)
    nested = _evidence_bool_flag(card.get("delivery"), keys)
    if direct is False or nested is False:
        return False
    runs = card.get("runs")
    if isinstance(runs, list) and runs:
        latest_val: bool | None = None
        for idx, run in enumerate(runs):
            value = _evidence_bool_flag(run, keys)
            if value is None and isinstance(run, Mapping):
                value = _evidence_bool_flag(run.get("delivery"), keys)
            if value is False:
                return False
            if idx == len(runs) - 1:
                latest_val = value
        return True if latest_val is True else None
    if direct is True or nested is True:
        return True
    return None


def _evidence_task_flag(
    detail: Mapping[str, Any],
    cards: list[Any],
    keys: tuple[str, ...],
) -> bool | None:
    detail_value = _evidence_bool_flag(detail, keys)
    card_values: list[bool | None] = []
    for card in cards:
        if isinstance(card, Mapping):
            card_values.append(_evidence_card_flag(card, keys))
        else:
            card_values.append(None)
    if detail_value is False or any(value is False for value in card_values):
        return False
    if detail_value is True:
        return True
    if cards and all(value is True for value in card_values):
        return True
    return None


def _evidence_approval_state(source: Any) -> bool:
    if not isinstance(source, Mapping):
        return False
    for key in ("finalApproval", "final_approval"):
        final = source.get(key)
        if not isinstance(final, Mapping):
            continue
        state = str(
            final.get("state") or final.get("status") or final.get("outcome") or ""
        ).strip().lower()
        if state in ("approved", "accepted", "passed", "pass"):
            return True
    status = str(source.get("status") or source.get("phase") or "").strip().lower()
    return status == "accepted"


def _evidence_review_approved(detail: Mapping[str, Any]) -> bool:
    raw_review = detail.get("reviewResult")
    if not isinstance(raw_review, Mapping):
        return False
    inner = _evidence_bool_flag(raw_review, _ADVERSARIAL_EVIDENCE_KEYS + ("approved",))
    if inner is not None:
        return inner
    verdict = str(raw_review.get("verdict") or raw_review.get("status") or "").strip().lower()
    return verdict in ("pass", "passed", "approved") and raw_review.get("stale") is not True


def _evidence_collect_checks(detail: Mapping[str, Any], cards: list[Any]) -> list[Any]:
    checks: list[Any] = []

    def extend(raw: Any) -> None:
        if raw is None:
            return
        if isinstance(raw, (list, tuple)):
            checks.extend(raw)
        else:
            checks.append("malformed_checks_container")

    extend(detail.get("checks"))
    extend(detail.get("verifyChecks"))
    for card in cards:
        if not isinstance(card, Mapping):
            continue
        extend(card.get("checks"))
        extend(card.get("verifyChecks"))
        runs = card.get("runs")
        if isinstance(runs, list):
            for run in runs:
                if not isinstance(run, Mapping):
                    continue
                extend(run.get("checks"))
                extend(run.get("verifyChecks"))
                extend(run.get("verify_checks"))
        delivery = card.get("delivery")
        if isinstance(delivery, Mapping):
            extend(delivery.get("checks"))
    return checks


def _evidence_card_passed(card: Mapping[str, Any]) -> bool:
    status = str(card.get("status") or "").strip().lower()
    if status:
        return status in _PASSED_CARD_STATUSES
    return card.get("passed") is True or card.get("ok") is True


def summarize_run_evidence(task_detail: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize fail-closed L0-L4 evidence for a task detail payload without crashing on old records.

    Only explicit check records and explicit isolation/review/approval attestations are
    honored. Passed cards without explicit checks never fabricate higher-tier evidence.
    """
    from .evidence_gates import evaluate_evidence_ladder, format_evidence_badge

    detail: Mapping[str, Any] = task_detail if isinstance(task_detail, Mapping) else {}
    raw_cards = detail.get("cards")
    cards: list[Any] = list(raw_cards) if isinstance(raw_cards, (list, tuple)) else []
    total_cards = len(cards)
    passed_cards = sum(
        1
        for card in cards
        if isinstance(card, Mapping) and _evidence_card_passed(card)
    )
    empty_tiers = {"L1": False, "L2": False, "L3": False, "L4": False}
    has_verify_failure = any(
        isinstance(card, Mapping) and bool(card.get("verifyFailure") or card.get("verify_failure"))
        for card in cards
    )
    cards_incomplete = total_cards > 0 and passed_cards < total_cards
    try:
        if cards_incomplete or has_verify_failure:
            return {
                "level": "L0",
                "badge": format_evidence_badge("L0"),
                "passedCards": passed_cards,
                "totalCards": total_cards,
                "tiers": dict(empty_tiers),
            }
        checks = _evidence_collect_checks(detail, cards)
        isolated_verified = _evidence_task_flag(detail, cards, _ISOLATED_EVIDENCE_KEYS) is True
        live_smoke_passed = _evidence_task_flag(detail, cards, _LIVE_SMOKE_EVIDENCE_KEYS) is True
        adversarial_tri = _evidence_task_flag(detail, cards, _ADVERSARIAL_EVIDENCE_KEYS)
        if adversarial_tri is None:
            adversarial_approved = _evidence_review_approved(detail)
        else:
            adversarial_approved = adversarial_tri
        human_tri = _evidence_task_flag(detail, cards, _HUMAN_EVIDENCE_KEYS)
        if human_tri is None:
            human_approved = _evidence_approval_state(detail)
        else:
            human_approved = human_tri
        evaluated = evaluate_evidence_ladder(
            checks=checks,
            isolated_verified=isolated_verified,
            live_smoke_passed=live_smoke_passed,
            adversarial_approved=adversarial_approved,
            human_approved=human_approved,
        )
        level = str(evaluated.get("level") or "L0")
        try:
            badge = format_evidence_badge(level)
        except (ValueError, TypeError):
            level = "L0"
            badge = format_evidence_badge("L0")
        raw_tiers = evaluated.get("tiers")
        tiers = {
            key: bool(raw_tiers.get(key)) if isinstance(raw_tiers, Mapping) else False
            for key in ("L1", "L2", "L3", "L4")
        }
    except Exception:
        level = "L0"
        try:
            badge = format_evidence_badge("L0")
        except Exception:
            badge = "L0"
        tiers = empty_tiers
    return {
        "level": level,
        "badge": badge,
        "passedCards": passed_cards,
        "totalCards": total_cards,
        "tiers": tiers,
    }
