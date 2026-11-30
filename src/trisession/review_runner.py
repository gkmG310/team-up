"""Independent read-only review runner (BE-08) built on advisor/committee primitives."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import copy
from datetime import datetime, timezone
import math
import threading
import uuid
from typing import Any

from .orchestration_primitives import advisor, committee, scoped_tools

MAX_EVENT_TEXT = 4000
MAX_SUMMARY_TEXT = 1000
DEFAULT_ADVISOR_ROLE = "codex"
DEFAULT_COMMITTEE_ROLES = ("codex", "opencode", "antigravity")
_DEFAULT_REGISTERED_TOOLS = (
    "trisession_list_tasks",
    "trisession_claim_task",
    "trisession_submit_result",
    "trisession_read_inbox",
    "trisession_send_message",
    "trisession_get_intent_result",
)
_COMMITTEE_LENSES = ("correctness", "authority", "recovery")
_SEVERITY_MAP = {
    "blocker": "blocker",
    "block": "blocker",
    "critical": "blocker",
    "high": "blocker",
    "fatal": "blocker",
    "severe": "blocker",
    "error": "blocker",
    "concern": "concern",
    "warning": "concern",
    "warn": "concern",
    "medium": "concern",
    "info": "info",
    "note": "info",
    "low": "info",
}
_PACKET_KEYS = frozenset({"kind", "taskRef", "role", "readOnly", "tools", "lens", "question", "branches"})


class ReviewIsolationError(ValueError):
    """Raised when a review packet violates read-only or tool-isolation invariants."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _clean_text(value: object, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    # Strip control chars except tab/newline so event/summary payloads stay safe for SSE/UI.
    cleaned = "".join(
        " " if ch in "\r\n\t" else ch
        for ch in value
        if ch == "\t" or ch == "\n" or ch == "\r" or ord(ch) >= 32
    ).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def _normalize_reviewers(mode: str, reviewers: Any) -> tuple[str | dict[str, Iterable[str]], dict[str, Iterable[str]]]:
    if mode == "advisor":
        if reviewers is None:
            role = DEFAULT_ADVISOR_ROLE
            tools: Iterable[str] = _DEFAULT_REGISTERED_TOOLS
        elif isinstance(reviewers, str):
            role = reviewers
            tools = _DEFAULT_REGISTERED_TOOLS
        elif isinstance(reviewers, Mapping):
            if len(reviewers) != 1:
                raise ValueError("advisor requires exactly one reviewer")
            role, tools = next(iter(reviewers.items()))
        elif isinstance(reviewers, Iterable):
            items = list(reviewers)
            if len(items) != 1 or not isinstance(items[0], str):
                raise ValueError("advisor requires exactly one reviewer role")
            role = items[0]
            tools = _DEFAULT_REGISTERED_TOOLS
        else:
            raise ValueError("invalid reviewers for advisor mode")
        return role, {role: tools}

    if reviewers is None:
        reviewer_map = {role: _DEFAULT_REGISTERED_TOOLS for role in DEFAULT_COMMITTEE_ROLES}
    elif isinstance(reviewers, Mapping):
        reviewer_map = {role: tools for role, tools in reviewers.items()}
    elif isinstance(reviewers, Iterable) and not isinstance(reviewers, (str, bytes)):
        roles = list(reviewers)
        if len(roles) != len(set(roles)):
            raise ValueError("committee requires distinct review roles")
        reviewer_map = {role: _DEFAULT_REGISTERED_TOOLS for role in roles}
    else:
        raise ValueError("invalid reviewers for committee mode")
    return reviewer_map, reviewer_map


def _assert_isolated_packet(packet: Mapping[str, Any], expected_kind: str,
                            registered_tools: Iterable[str]) -> None:
    if packet.get("kind") != expected_kind:
        raise ReviewIsolationError(f"unexpected review packet kind: {packet.get('kind')!r}")
    if packet.get("readOnly") is not True:
        raise ReviewIsolationError("review packet must set readOnly=True")
    if packet.get("tools") != []:
        raise ReviewIsolationError("review packet tools must be empty")
    role = packet.get("role")
    if not isinstance(role, str) or scoped_tools(role, registered_tools, purpose=expected_kind) != ():
        raise ReviewIsolationError(f"scoped_tools did not isolate reviewer {role!r}")
    extra_keys = set(packet.keys()) - _PACKET_KEYS
    if extra_keys:
        raise ReviewIsolationError(f"unexpected fields in review packet: {sorted(extra_keys)}")


def _default_review_runner(packet: Mapping[str, Any]) -> dict[str, Any]:
    lens = str(packet.get("lens") or "review")
    branches = packet.get("branches") or []
    findings: list[dict[str, str]] = []
    for branch in branches:
        if not isinstance(branch, Mapping):
            continue
        b_role = str(branch.get("role") or "unknown")
        state = str(branch.get("state") or "")
        if state in ("阻塞", "状态待核", "待核验"):
            findings.append({
                "severity": "concern",
                "summary": f"{b_role} 分支当前处于「{state}」，需核查后放行。",
            })
    if findings:
        return {
            "verdict": "concern",
            "findings": findings,
            "summary": f"快照状态规则建议（{lens}，非独立审查）：发现 {len(findings)} 项待核状态。",
        }
    return {
        "verdict": "pass",
        "findings": [],
        "summary": f"快照状态规则建议（{lens}，非独立审查）：当前快照未发现阻塞或待核分支。",
    }


def _invoke_with_timeout(
    fn: Callable[[dict[str, Any]], Any],
    packet: dict[str, Any],
    timeout_sec: float,
) -> tuple[str, Any, str | None]:
    holder: dict[str, Any] = {}
    done = threading.Event()
    packet_copy = copy.deepcopy(packet)

    def _target() -> None:
        try:
            holder["output"] = fn(packet_copy)
        except Exception as exc:
            holder["error"] = f"{type(exc).__name__}: {_clean_text(str(exc), 200) or 'execution failed'}"
        finally:
            done.set()

    worker = threading.Thread(target=_target, name="review-runner-worker", daemon=True)
    worker.start()
    if not done.wait(timeout=timeout_sec):
        return "timed_out", None, f"timed out after {timeout_sec:.2f}s"
    if "error" in holder:
        return "error", None, str(holder["error"])
    return "completed", holder.get("output"), None


def _normalize_finding(raw: Any, role: str, lens: str) -> tuple[dict[str, str], bool]:
    if isinstance(raw, str):
        text = _clean_text(raw, MAX_SUMMARY_TEXT)
        if text:
            return {"severity": "concern", "lens": lens, "role": role, "summary": text}, True
        return {"severity": "concern", "lens": lens, "role": role,
                "summary": "Empty finding from reviewer; manual review required."}, False
    if not isinstance(raw, Mapping):
        return {"severity": "concern", "lens": lens, "role": role,
                "summary": "Malformed finding entry; manual review required."}, False
    raw_sev = raw.get("severity", raw.get("level", "concern"))
    sev_key = raw_sev.strip().casefold() if isinstance(raw_sev, str) else ""
    severity = _SEVERITY_MAP.get(sev_key)
    valid = severity is not None
    if severity is None:
        severity = "concern"
    summary = ""
    for key in ("summary", "message", "reason", "title", "detail"):
        summary = _clean_text(raw.get(key), MAX_SUMMARY_TEXT)
        if summary:
            break
    if not summary:
        summary = f"{role} ({lens}) reported {severity} without details."
    return {"severity": severity, "lens": lens, "role": role, "summary": summary}, valid


def _normalize_reviewer_output(
    status: str,
    output: Any,
    error_detail: str | None,
    role: str,
    lens: str,
) -> dict[str, Any]:
    if status == "timed_out":
        summary = f"Reviewer {role} ({lens}) {error_detail}; manual verification required."
        finding = {"severity": "concern", "lens": lens, "role": role, "summary": summary}
        return {
            "role": role, "lens": lens, "status": "timed_out", "verdict": "concern",
            "readOnly": True, "tools": [], "findings": [finding], "summary": summary,
        }
    if status == "error":
        summary = f"Reviewer {role} ({lens}) failed ({error_detail}); manual verification required."
        finding = {"severity": "concern", "lens": lens, "role": role, "summary": summary}
        return {
            "role": role, "lens": lens, "status": "error", "verdict": "concern",
            "readOnly": True, "tools": [], "findings": [finding], "summary": summary,
        }
    if not isinstance(output, Mapping):
        summary = f"Reviewer {role} ({lens}) returned invalid payload; manual verification required."
        finding = {"severity": "concern", "lens": lens, "role": role, "summary": summary}
        return {
            "role": role, "lens": lens, "status": "invalid", "verdict": "concern",
            "readOnly": True, "tools": [], "findings": [finding], "summary": summary,
        }

    raw_findings = output.get("findings")
    findings: list[dict[str, str]] = []
    valid_payload = True
    if raw_findings is not None:
        if not isinstance(raw_findings, list):
            valid_payload = False
            findings.append({
                "severity": "concern", "lens": lens, "role": role,
                "summary": f"Reviewer {role} ({lens}) returned non-list findings; manual verification required.",
            })
        else:
            for item in raw_findings:
                normalized, item_valid = _normalize_finding(item, role, lens)
                findings.append(normalized)
                if not item_valid:
                    valid_payload = False

    raw_verdict = output.get("verdict")
    verdict_hint = ""
    if raw_verdict is not None:
        if isinstance(raw_verdict, str) and raw_verdict.strip().casefold() in ("pass", "concern", "blocker"):
            verdict_hint = raw_verdict.strip().casefold()
        else:
            valid_payload = False
            findings.append({
                "severity": "concern", "lens": lens, "role": role,
                "summary": f"Reviewer {role} ({lens}) returned unknown verdict {raw_verdict!r}.",
            })

    summary_text = _clean_text(output.get("summary"), MAX_SUMMARY_TEXT)
    if verdict_hint == "blocker" and not any(f["severity"] == "blocker" for f in findings):
        findings.append({
            "severity": "blocker", "lens": lens, "role": role,
            "summary": summary_text or f"Reviewer {role} ({lens}) blocked release.",
        })
    elif verdict_hint == "concern" and not any(f["severity"] in ("blocker", "concern") for f in findings):
        findings.append({
            "severity": "concern", "lens": lens, "role": role,
            "summary": summary_text or f"Reviewer {role} ({lens}) raised a concern.",
        })

    if any(f["severity"] == "blocker" for f in findings):
        r_verdict = "blocker"
    elif not valid_payload or any(f["severity"] == "concern" for f in findings):
        r_verdict = "concern"
    else:
        r_verdict = "pass"

    if not summary_text:
        summary_text = (
            findings[0]["summary"] if findings
            else f"Reviewer {role} ({lens}) passed with no findings."
        )
    return {
        "role": role,
        "lens": lens,
        "status": "completed" if valid_payload else "invalid",
        "verdict": r_verdict,
        "readOnly": True,
        "tools": [],
        "findings": findings,
        "summary": summary_text,
    }


def _emit(
    emit_event: Callable[[dict[str, Any]], Any] | None,
    *,
    kind: str,
    task_id: str,
    project_id: str,
    sender_role: str,
    text: str,
    meta: dict[str, Any],
) -> None:
    if emit_event is None:
        return
    event = {
        "id": f"rev-{uuid.uuid4().hex[:12]}",
        "ts": _utc_now(),
        "projectId": project_id,
        "taskId": task_id,
        "senderRole": sender_role,
        "kind": kind,
        "text": _clean_text(text, MAX_EVENT_TEXT) or kind,
        "meta": meta,
    }
    try:
        emit_event(event)
    except Exception:
        # Event bus glitches must never mask review findings or unblock a blocker.
        pass


def run_review(
    snapshot: Mapping[str, Any],
    *,
    mode: str = "committee",
    reviewers: Any = None,
    runner: Callable[[dict[str, Any]], Any] | None = None,
    emit_event: Callable[[dict[str, Any]], Any] | None = None,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Run an isolated read-only advisor or committee review over a public snapshot."""
    if mode not in ("advisor", "committee"):
        raise ValueError(f"unsupported review mode: {mode!r}")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
        raise ValueError("timeout_sec must be a positive finite number")
    if emit_event is not None and not callable(emit_event):
        raise TypeError("emit_event must be callable")
    if runner is not None and not callable(runner):
        raise TypeError("runner must be callable")

    target, reviewer_tools = _normalize_reviewers(mode, reviewers)
    if mode == "advisor":
        assert isinstance(target, str)
        packet = advisor(snapshot, target, reviewer_tools[target])
        _assert_isolated_packet(packet, "advisor", reviewer_tools[target])
        packets = [packet]
    else:
        assert isinstance(target, dict)
        bundle = committee(snapshot, target)
        if bundle.get("readOnly") is not True:
            raise ReviewIsolationError("committee bundle must set readOnly=True")
        raw_packets = bundle.get("reviews")
        if not isinstance(raw_packets, list) or not 2 <= len(raw_packets) <= len(_COMMITTEE_LENSES):
            raise ReviewIsolationError("committee bundle must contain 2 or 3 review packets")
        expected_lenses = _COMMITTEE_LENSES[: len(raw_packets)]
        actual_lenses = tuple(p.get("lens") for p in raw_packets if isinstance(p, Mapping))
        if actual_lenses != expected_lenses:
            raise ReviewIsolationError(f"unexpected committee lenses: {actual_lenses!r}")
        for packet in raw_packets:
            if not isinstance(packet, Mapping):
                raise ReviewIsolationError("committee review packet must be a mapping")
            _assert_isolated_packet(packet, "committee", target[packet["role"]])
        packets = raw_packets

    task_ref = packets[0]["taskRef"]
    raw_task = snapshot.get("task") if isinstance(snapshot.get("task"), Mapping) else {}
    project_id = _clean_text(snapshot.get("projectId") or raw_task.get("projectId") or "proj-default", 64) or "proj-default"
    is_default_rules = runner is None
    review_source = "snapshot_state_rules" if is_default_rules else "custom_runner"
    active_runner = runner or _default_review_runner

    reviewer_results: list[dict[str, Any]] = []
    all_findings: list[dict[str, str]] = []
    for packet in packets:
        role = packet["role"]
        lens = packet["lens"]
        status, output, err = _invoke_with_timeout(active_runner, packet, float(timeout_sec))
        record = _normalize_reviewer_output(status, output, err, role, lens)
        reviewer_results.append(record)
        all_findings.extend(record["findings"])
        if not is_default_rules:
            _emit(
                emit_event,
                kind="worker_progress",
                task_id=task_ref,
                project_id=project_id,
                sender_role=role,
                text=f"[{lens}] {record['verdict']}: {record['summary']}",
                meta={
                    "taskRef": task_ref,
                    "mode": mode,
                    "role": role,
                    "lens": lens,
                    "status": record["status"],
                    "verdict": record["verdict"],
                    "findings": list(record["findings"]),
                    "readOnly": True,
                    "independentReview": True,
                },
            )

    if any(f["severity"] == "blocker" for f in all_findings):
        verdict = "blocker"
    elif any(f["severity"] == "concern" for f in all_findings) or any(
        r["status"] != "completed" for r in reviewer_results
    ):
        verdict = "concern"
    else:
        verdict = "pass"

    blocks_release = verdict == "blocker"
    if is_default_rules:
        summary = (
            f"snapshot state rule advisory ({mode}, verdict={verdict}, "
            f"{len(reviewer_results)} lens check(s), {len(all_findings)} finding(s)"
            + (", release blocked" if blocks_release else "")
            + "; not an independent model review)."
        )
    else:
        summary = (
            f"{mode} review verdict={verdict} "
            f"({len(reviewer_results)} reviewer(s), {len(all_findings)} finding(s)"
            + (", release blocked" if blocks_release else "")
            + ")."
        )
    _emit(
        emit_event,
        kind="lead_summary",
        task_id=task_ref,
        project_id=project_id,
        sender_role="codex",
        text=summary,
        meta={
            "taskRef": task_ref,
            "mode": mode,
            "verdict": verdict,
            "blocksRelease": blocks_release,
            "reviewerCount": len(reviewer_results),
            "findingCount": len(all_findings),
            "findings": list(all_findings),
            "readOnly": True,
            "advisoryOnly": is_default_rules,
            "independentReview": not is_default_rules,
            "reviewSource": review_source,
        },
    )

    return {
        "mode": mode,
        "taskRef": task_ref,
        "readOnly": True,
        "advisoryOnly": is_default_rules,
        "independentReview": not is_default_rules,
        "reviewSource": review_source,
        "verdict": verdict,
        "blocksRelease": blocks_release,
        "summary": summary,
        "findings": all_findings,
        "reviewers": reviewer_results,
    }
