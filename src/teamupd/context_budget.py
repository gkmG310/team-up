"""E4 context-budget protocol helpers.

First-line conclusion extraction, bounded payload rendering, handoff summarization and
non-destructive compaction for ``task inspect`` payloads.
"""
from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from typing import Any

_HEADING_RE = re.compile(r"^#{1,6}\s*")
_RULE_RE = re.compile(r"^[-*_]{3,}$")
_FENCE_RE = re.compile(r"^(?:```+|~~~+)(.*)$")
_WS_RE = re.compile(r"\s+")


def _truncate_ellipsis(text: str, max_chars: int, *, word_boundary: bool = True) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    limit = max_chars - 1
    cut = text[:limit]
    if word_boundary:
        last_ws = max(cut.rfind(" "), cut.rfind("\t"), cut.rfind("\n"))
        if last_ws >= max(1, limit // 2):
            candidate = cut[:last_ws].rstrip()
            if candidate:
                cut = candidate
    else:
        cut = cut.rstrip()
    return cut + "…"


def extract_first_line_conclusion(text: str, *, max_chars: int = 220) -> str:
    """Extract one readable conclusion line, stripping blank/heading/fence noise."""
    raw = "" if text is None else str(text)
    raw = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for raw_line in raw.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _FENCE_RE.match(line):
            continue
        while line.startswith(">"):
            line = line[1:].lstrip()
        line = _HEADING_RE.sub("", line).strip()
        if not line or _RULE_RE.match(line):
            continue
        # Lightly unwrap whole-line emphasis/code markers for readability.
        if len(line) >= 4 and line.startswith("**") and line.endswith("**"):
            line = line[2:-2].strip()
        elif len(line) >= 4 and line.startswith("__") and line.endswith("__"):
            line = line[2:-2].strip()
        line = _WS_RE.sub(" ", line).strip()
        if not line:
            continue
        limit = max(0, int(max_chars))
        if len(line) <= limit:
            return line
        return _truncate_ellipsis(line, limit, word_boundary=True)
    return ""


def format_bounded_payload(
    text: str,
    *,
    max_chars: int = 2400,
    full_ref: str = "",
    label: str = "全文",
) -> dict[str, Any]:
    """Return a bounded preview plus expansion metadata for ``text``."""
    del label  # retained for API compatibility; footer wording is fixed by protocol
    raw = "" if text is None else str(text)
    total = len(raw)
    limit = max(0, int(max_chars))
    ref = "" if full_ref is None else str(full_ref)
    conclusion = extract_first_line_conclusion(raw)
    if total <= limit:
        return {
            "conclusion": conclusion,
            "preview": raw,
            "truncated": False,
            "totalChars": total,
            "omittedChars": 0,
            "fullRef": ref,
        }
    preview = _truncate_ellipsis(raw, limit, word_boundary=False)
    omitted = max(0, total - len(preview))
    return {
        "conclusion": conclusion,
        "preview": preview,
        "truncated": True,
        "totalChars": total,
        "omittedChars": omitted,
        "fullRef": ref,
    }


def render_bounded_block(
    text: str,
    *,
    max_chars: int = 2400,
    full_ref: str = "",
    header: str = "首行结论",
) -> str:
    """Render the unified ``[首行结论]`` header + bounded preview + truncation footer."""
    payload = format_bounded_payload(text, max_chars=max_chars, full_ref=full_ref, label="全文")
    title = str(header or "首行结论")
    conclusion = payload["conclusion"]
    lines: list[str] = [f"[{title}] {conclusion}" if conclusion else f"[{title}]"]
    if payload["preview"]:
        lines.append(payload["preview"])
    if payload["truncated"]:
        lines.append(
            f"[已按预算截断，省略 {payload['omittedChars']} 字；按需查看全文：{payload['fullRef']}]"
        )
    return "\n".join(lines)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            txt = _as_text(item)
            if txt:
                parts.append(txt)
        return ", ".join(parts)
    if isinstance(value, Mapping):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value).strip()
    return str(value).strip()


def _pick(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            value = mapping.get(key)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            if isinstance(value, (list, tuple, dict)) and len(value) == 0:
                continue
            return value
    return None


def _format_files(value: Any, *, limit: int = 700) -> str:
    items: list[str] = []
    if isinstance(value, Mapping):
        raw_items = list(value.keys())
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raw_items = [value]
    seen: set[str] = set()
    for item in raw_items:
        txt = _as_text(item)
        if not txt:
            continue
        txt = _WS_RE.sub(" ", txt)
        if txt in seen:
            continue
        seen.add(txt)
        items.append(txt)
    if not items:
        return ""
    if len(items) > 12:
        shown = items[:12]
        text = ", ".join(shown) + f" … (+{len(items) - 12})"
    else:
        text = ", ".join(items)
    return _truncate_ellipsis(text, limit, word_boundary=False)


def _format_verify_value(value: Any, *, limit: int) -> str:
    if isinstance(value, Mapping):
        chunks: list[str] = []
        check = _pick(value, ("checkName", "check", "name"))
        if check:
            chunks.append(f"check={_as_text(check)}")
        if "exitCode" in value and value.get("exitCode") is not None:
            chunks.append(f"exitCode={_as_text(value.get('exitCode'))}")
        for key in ("outputPreview", "output", "stdout", "stderr", "verifyFailure", "message", "summary"):
            sub = value.get(key)
            if sub is None:
                continue
            sub_txt = _as_text(sub)
            if sub_txt:
                chunks.append(sub_txt)
                break
        text = "\n".join(chunks)
    else:
        text = _as_text(value)
    text = text.strip()
    if not text:
        return ""
    return _truncate_ellipsis(text, limit, word_boundary=False)


def summarize_handoff_context(handoff: Mapping[str, Any] | None, *, max_chars: int = 1800) -> str:
    """Format a cross-end hot handoff mapping as first-line conclusion + bounded body."""
    if not isinstance(handoff, Mapping) or len(handoff) == 0:
        return ""
    budget = max(0, int(max_chars))
    if budget <= 0:
        return ""

    role_val = _pick(handoff, (
        "originalRole", "fromRole", "role", "workerRole", "failedRole",
        "assignedRole", "sourceRole", "original_role", "from_role", "worker_role",
        "原角色",
    ))
    reason_val = _pick(handoff, (
        "failureReason", "reason", "reasonZh", "reasonCode", "failedReason",
        "errorDetail", "error", "failure_reason", "reason_code", "error_detail",
        "失败原因",
    ))
    files_val = _pick(handoff, (
        "changedFiles", "modifiedFiles", "files", "paths", "approvedPaths",
        "changedPaths", "diffStat", "changed_files", "modified_files", "diff_stat",
        "已改文件", "已修改文件",
    ))
    verify_val = _pick(handoff, (
        "verifyOutput", "verifyFailure", "verificationOutput", "verifyOutputPreview",
        "outputPreview", "failureLog", "errorLog", "verify_output", "verify_failure",
        "verification_output", "output_preview", "error_log", "验证输出", "验证失败",
    ))
    diff_val = _pick(handoff, ("diff", "unifiedDiff", "diffText", "unified_diff"))
    summary_val = _pick(handoff, (
        "summary", "deliverySummary", "cardSummary", "resultSummary", "message",
        "delivery_summary", "card_summary", "摘要",
    ))
    task_val = _pick(handoff, ("taskRef", "task", "task_ref"))
    card_val = _pick(handoff, ("cardId", "card", "card_id"))
    attempt_val = _pick(handoff, ("attempt",))
    full_ref_val = _pick(handoff, ("fullRef", "fullHint", "full_ref", "full_hint"))
    full_ref = _truncate_ellipsis(_as_text(full_ref_val), 160, word_boundary=False)

    role = _as_text(role_val)
    reason = _as_text(reason_val)
    files_text = _format_files(files_val) if files_val is not None else ""
    verify_limit = min(900, max(180, budget // 3))
    verify_text = _format_verify_value(verify_val, limit=verify_limit) if verify_val is not None else ""
    diff_text = _truncate_ellipsis(_as_text(diff_val), min(800, max(160, budget // 3)), word_boundary=False) if diff_val is not None else ""
    summary_text = _as_text(summary_val)

    if not any((role, reason, files_text, verify_text, diff_text, summary_text, task_val, card_val)):
        return ""

    lead_source = summary_text or reason or role or "无交接摘要"
    lead_cap = 220 if budget >= 480 else min(220, max(12, budget // 2))
    lead = extract_first_line_conclusion(lead_source, max_chars=lead_cap) or "无交接摘要"

    role_txt = _truncate_ellipsis(role, 120, word_boundary=False) if role else ""
    reason_txt = _truncate_ellipsis(reason, 280, word_boundary=False) if reason else ""
    summary_bounded = _truncate_ellipsis(summary_text, min(700, max(160, budget // 2)), word_boundary=False) if summary_text else ""

    field_lines: list[str] = []
    if task_val or card_val or attempt_val:
        meta_bits = []
        if task_val:
            meta_bits.append(f"任务={_as_text(task_val)[:80]}")
        if card_val:
            meta_bits.append(f"卡片={_as_text(card_val)[:64]}")
        if attempt_val is not None:
            meta_bits.append(f"Attempt={_as_text(attempt_val)[:16]}")
        field_lines.append("- 交接标识: " + " / ".join(meta_bits))
    if role_txt:
        field_lines.append(f"- 原角色: {role_txt}")
    if reason_txt:
        field_lines.append(f"- 失败原因: {reason_txt}")
    if files_text:
        field_lines.append(f"- 已改文件: {files_text}")
    if verify_text:
        field_lines.append(f"- 验证输出: {verify_text}")
    if diff_text:
        field_lines.append(f"- 差异: {diff_text}")
    if summary_bounded:
        field_lines.append(f"- 摘要: {summary_bounded}")

    source = lead if not field_lines else "\n".join([lead, *field_lines])
    conclusion = extract_first_line_conclusion(source)
    header_line = f"[首行结论] {conclusion}" if conclusion else "[首行结论]"
    header_len = len(header_line)
    avail_without_footer = budget - header_len - 1
    if len(source) <= avail_without_footer:
        return render_bounded_block(source, max_chars=avail_without_footer, full_ref=full_ref, header="首行结论")

    footer_sample = f"[已按预算截断，省略 {len(source)} 字；按需查看全文：{full_ref}]"
    footer_reserve = len(footer_sample)
    body_budget = max(0, budget - header_len - 2 - footer_reserve)
    return render_bounded_block(source, max_chars=body_budget, full_ref=full_ref, header="首行结论")


def _truncate_inspect_field(value: str, limit: int, hint: str) -> tuple[str, bool, int]:
    if len(value) <= limit:
        return value, False, 0
    payload = format_bounded_payload(value, max_chars=limit, full_ref=hint)
    return str(payload["preview"]), True, int(payload["omittedChars"])


def _verify_failure_summary(vf: Any) -> str:
    """Summarize a ``verifyFailure`` mapping as ``checkName (exitCode=...): preview首行``."""
    if not isinstance(vf, Mapping):
        return ""
    check = _as_text(vf.get("checkName"))
    exit_code = vf.get("exitCode")
    head = f"{check} (exitCode={_as_text(exit_code) if exit_code is not None else 'None'})" if check else ""
    raw_preview = vf.get("outputPreview")
    preview_line = ""
    if raw_preview is not None:
        preview_text = raw_preview if isinstance(raw_preview, str) else str(raw_preview)
        if preview_text.strip():
            preview_line = extract_first_line_conclusion(preview_text, max_chars=220)
    if head and preview_line:
        return f"{head}: {preview_line}"
    return head or preview_line


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(value))


def _compact_dispatches(card: dict[str, Any], *, tail_limit: int, hint: str) -> tuple[bool, int]:
    """Keep only the latest dispatch in compact mode and bound its heavy text tails."""
    dispatches = card.get("dispatches")
    if not isinstance(dispatches, list):
        return False, 0
    truncated = False
    omitted_chars = 0
    if len(dispatches) > 1:
        omitted_items = dispatches[:-1]
        kept = dispatches[-1]
        card["omittedDispatches"] = len(omitted_items)
        for item in omitted_items:
            omitted_chars += _json_size(item)
        truncated = True
        dispatches = [kept]
        card["dispatches"] = dispatches
    for dispatch in dispatches:
        if not isinstance(dispatch, dict):
            continue
        for field in ("stdoutTail", "stderrTail", "summary"):
            val = dispatch.get(field)
            if isinstance(val, str) and len(val) > tail_limit:
                preview, is_trunc, omitted = _truncate_inspect_field(val, tail_limit, hint)
                if is_trunc:
                    dispatch[field] = preview
                    omitted_chars += omitted
                    truncated = True
        dispatch_vf = dispatch.get("verifyFailure")
        if isinstance(dispatch_vf, dict):
            preview_val = dispatch_vf.get("outputPreview")
            if isinstance(preview_val, str) and len(preview_val) > tail_limit:
                preview, is_trunc, omitted = _truncate_inspect_field(preview_val, tail_limit, hint)
                if is_trunc:
                    dispatch_vf["outputPreview"] = preview
                    omitted_chars += omitted
                    truncated = True
    return truncated, omitted_chars


def compact_task_inspect_payload(
    detail: Mapping[str, Any],
    *,
    full: bool = False,
    max_summary_chars: int = 1200,
) -> dict[str, Any]:
    """Non-destructively compact a ``task inspect`` response with bounded summaries."""
    if not isinstance(detail, Mapping):
        return {}
    out: dict[str, Any] = copy.deepcopy(dict(detail))
    limit = max(0, int(max_summary_chars))
    ref = str(out.get("taskRef") or "").strip()
    hint = f"teamup task inspect --task {ref or '<REF>'} --full"

    review_result = out.get("reviewResult")
    review_summary_raw = ""
    if isinstance(review_result, Mapping):
        raw_summary = review_result.get("summary")
        if isinstance(raw_summary, str):
            review_summary_raw = raw_summary

    top_truncated = False
    total_omitted = 0

    if isinstance(review_result, dict) and not full and review_summary_raw and len(review_summary_raw) > limit:
        preview, is_trunc, omitted = _truncate_inspect_field(review_summary_raw, limit, hint)
        if is_trunc:
            review_result["summary"] = preview
            review_result["truncated"] = True
            review_result["omittedChars"] = omitted
            review_result["fullHint"] = hint
            top_truncated = True
            total_omitted += omitted

    cards = out.get("cards")
    if isinstance(cards, list):
        for card in cards:
            if not isinstance(card, dict):
                continue
            delivery = card.get("delivery") if isinstance(card.get("delivery"), dict) else None
            raw_dispatches = card.get("dispatches")
            latest_dispatch = (
                raw_dispatches[-1]
                if isinstance(raw_dispatches, list)
                and raw_dispatches
                and isinstance(raw_dispatches[-1], dict)
                else None
            )
            conclusion_sources: list[Any] = []
            if delivery is not None:
                conclusion_sources.append(delivery.get("deliverySummary"))
            conclusion_sources.append(_verify_failure_summary(card.get("verifyFailure")))
            conclusion_sources.extend([
                card.get("summary"),
                card.get("errorDetail"),
                card.get("reasonZh"),
            ])
            if latest_dispatch is not None:
                conclusion_sources.extend([
                    latest_dispatch.get("summary"),
                    latest_dispatch.get("reasonZh"),
                ])
            conclusion_sources.extend([
                card.get("reasonCode"),
                card.get("title"),
                card.get("cardId"),
            ])
            conclusion_src = ""
            for candidate in conclusion_sources:
                if isinstance(candidate, str) and candidate.strip():
                    conclusion_src = candidate
                    break
            card["conclusion"] = extract_first_line_conclusion(conclusion_src)
            card["fullAvailable"] = True

            if full:
                card["truncated"] = False
                card["omittedChars"] = 0
                continue

            card_truncated = False
            card_omitted = 0
            if delivery is not None:
                ds = delivery.get("deliverySummary")
                if isinstance(ds, str) and len(ds) > limit:
                    preview, is_trunc, omitted = _truncate_inspect_field(ds, limit, hint)
                    if is_trunc:
                        delivery["deliverySummary"] = preview
                        card_truncated = True
                        card_omitted += omitted
            for field in ("summary", "errorDetail"):
                val = card.get(field)
                if isinstance(val, str) and len(val) > limit:
                    preview, is_trunc, omitted = _truncate_inspect_field(val, limit, hint)
                    if is_trunc:
                        card[field] = preview
                        card_truncated = True
                        card_omitted += omitted
            diff_stat_cap = min(limit, 600)
            diff_stat = card.get("worktreeDiffStat")
            if isinstance(diff_stat, str) and len(diff_stat) > diff_stat_cap:
                preview, is_trunc, omitted = _truncate_inspect_field(diff_stat, diff_stat_cap, hint)
                if is_trunc:
                    card["worktreeDiffStat"] = preview
                    card_truncated = True
                    card_omitted += omitted
            card_vf = card.get("verifyFailure")
            if isinstance(card_vf, dict):
                vf_preview = card_vf.get("outputPreview")
                if isinstance(vf_preview, str) and len(vf_preview) > diff_stat_cap:
                    preview, is_trunc, omitted = _truncate_inspect_field(vf_preview, diff_stat_cap, hint)
                    if is_trunc:
                        card_vf["outputPreview"] = preview
                        card_truncated = True
                        card_omitted += omitted
            dispatches_truncated, dispatches_omitted = _compact_dispatches(
                card,
                tail_limit=min(limit, 400),
                hint=hint,
            )
            if dispatches_truncated:
                card_truncated = True
                card_omitted += dispatches_omitted

            card["truncated"] = card_truncated
            card["omittedChars"] = card_omitted
            if card_truncated:
                card["fullHint"] = hint
                top_truncated = True
                total_omitted += card_omitted

    failed_card_bits: list[str] = []
    if isinstance(cards, list):
        for card in cards:
            if not isinstance(card, dict):
                continue
            status_val = str(card.get("status") or "")
            db_status_val = str(card.get("dbStatus") or "")
            if status_val not in ("blocked_failed", "failed", "blocked", "blocked_non_retryable") and db_status_val not in ("blocked_failed", "failed"):
                continue
            conclusion_val = card.get("conclusion")
            if not isinstance(conclusion_val, str) or not conclusion_val.strip():
                continue
            card_id_val = str(card.get("cardId") or "").strip()
            failed_card_bits.append(f"{card_id_val}: {conclusion_val}" if card_id_val else conclusion_val)
            if len(failed_card_bits) >= 2:
                break
    failed_cards_summary = "; ".join(failed_card_bits)

    top_source = ""
    for candidate in (
        review_summary_raw,
        out.get("summary"),
        failed_cards_summary,
        out.get("title"),
        out.get("scope"),
        out.get("status"),
        ref,
    ):
        if isinstance(candidate, str) and candidate.strip():
            top_source = candidate
            break
    out["conclusion"] = extract_first_line_conclusion(top_source)
    out["fullAvailable"] = True
    if full:
        out["truncated"] = False
        out["omittedChars"] = 0
    else:
        out["truncated"] = top_truncated
        out["omittedChars"] = total_omitted
        if top_truncated:
            out["fullHint"] = hint
    return out
