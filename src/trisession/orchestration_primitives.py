"""Small, redacted packets for session handoff and independent review."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import re


_STATES = {
    "pending-receipt": "待接收", "executing": "执行中", "waiting-context": "等待上下文",
    "awaiting-approval": "待本机审批", "handed-back": "已交回", "accepted": "已验收",
    "blocked": "阻塞", "needs-verification": "待核验", "sleeping": "休眠",
}
_POLICIES = {"strict": "严格审查", "default": "默认", "auto": "Auto", "turbo": "Turbo"}
_TASK_REF = re.compile(r"TASK-[A-F0-9]{8}")
_ATTEMPT_REF = re.compile(r"ATT-[A-F0-9]{8}")
_RECEIPT_REF = re.compile(r"RCP-[A-F0-9]{8}")
_ARTIFACT_REF = re.compile(r"ART-[A-F0-9]{8}")
_LIST = "trisession_list_tasks"
_INBOX = "trisession_read_inbox"
_SEND = "trisession_send_message"
_WORKER = (_LIST, "trisession_claim_task", "trisession_submit_result", _INBOX, _SEND)
_TOOL_PROFILES = {
    "codex": (_LIST, _INBOX, _SEND), "dsh": _WORKER, "opencode": _WORKER, "zcode": _WORKER,
    **{role: (*_WORKER, "trisession_get_intent_result")
       for role in ("kimiwork", "kimicode", "antigravity")},
}
_DEFAULT_ROLE_NAMES = frozenset(_TOOL_PROFILES)
_LENSES = (
    ("correctness", "尝试推翻状态和回执匹配的假设。"),
    ("authority", "检查写域、停写证据及审批边界。"),
    ("recovery", "检查重试、重复执行和失联后的状态。"),
)


def scoped_tools(role: str, registered_tools: Iterable[str], *,
                 purpose: str = "execution") -> tuple[str, ...]:
    """Intersect the role's discovery profile with the registered tool names."""
    if not isinstance(role, str) or role not in _TOOL_PROFILES or purpose != "execution":
        # Existing MCP read tools can expose private task/message text. Reviewers
        # receive the public packet alone, without a live business tool channel.
        return ()
    registered = {tool for tool in registered_tools if isinstance(tool, str)}
    return tuple(tool for tool in _TOOL_PROFILES[role] if tool in registered)


def _ref(pattern: re.Pattern, value: object) -> str:
    return value if isinstance(value, str) and pattern.fullmatch(value) else ""


def _map(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: object, limit: int) -> list:
    return value[:limit] if isinstance(value, list) else []


def _context(snapshot: Mapping, *, extra_roles: Iterable[str] | None = None) -> tuple[str, dict[str, dict], str]:
    try:
        from .snapshot import SHARED_ROLE_NAMES
        known_roles = set(SHARED_ROLE_NAMES) | _DEFAULT_ROLE_NAMES
    except ImportError:
        known_roles = set(_DEFAULT_ROLE_NAMES)
    try:
        from teamupd.adapters import get_registry
        known_roles |= set(get_registry().valid_roles(include_disabled=True))
    except Exception:
        pass
    if extra_roles:
        for r in extra_roles:
            if isinstance(r, str) and r.strip():
                known_roles.add(r.strip().lower())

    task_ref = _ref(_TASK_REF, _map(snapshot.get("task")).get("id"))
    if not task_ref:
        raise ValueError("public task reference required")
    branches = {}
    for row in _items(snapshot.get("agents"), len(known_roles)):
        agent = _map(row)
        role = agent.get("id")
        if not isinstance(role, str) or role not in known_roles:
            continue
        if role in branches:
            raise ValueError("duplicate public role")
        attempt = _ref(_ATTEMPT_REF, _map(agent.get("assignment")).get("currentAttemptId"))
        raw_state = _map(agent.get("activity")).get("state")
        state = _STATES.get(raw_state, "状态待核") if isinstance(raw_state, str) else "状态待核"
        artifacts = []
        receipt_ref = ""
        if attempt:
            for row in _items(agent.get("receipts"), 8):
                receipt = _map(row)
                if receipt.get("kind") != "returned" or receipt.get("attemptId") != attempt:
                    continue
                receipt_ref = _ref(_RECEIPT_REF, receipt.get("publicRef"))
                if not receipt_ref:
                    continue
                for raw in _items(receipt.get("artifacts"), 8):
                    artifact_ref = _ref(_ARTIFACT_REF, _map(raw).get("publicRef"))
                    if artifact_ref and artifact_ref not in artifacts:
                        artifacts.append(artifact_ref)
                break
        if receipt_ref and raw_state in ("executing", "pending-receipt", "waiting-context"):
            state = _STATES["handed-back"]
        branches[role] = {"state": state, "attemptRef": attempt,
                          "receiptRef": receipt_ref, "artifactRefs": artifacts}
    raw_policy = snapshot.get("approvalPolicy")
    policy = _POLICIES.get(raw_policy, "未读取") if isinstance(raw_policy, str) else "未读取"
    return task_ref, branches, policy


def handoff(snapshot: Mapping, role: str, *, extra_roles: Iterable[str] | None = None) -> dict:
    """Compose a role-specific five-part handoff using the current public attempt."""
    task_ref, branches, policy = _context(snapshot, extra_roles=extra_roles)
    if not isinstance(role, str) or role not in branches:
        raise ValueError("handoff target must be a participating role")
    target = branches[role]
    files = target["artifactRefs"] or ["暂无本次尝试的公开工件引用"]
    progress = [target["state"], *[target[key] for key in ("attemptRef", "receiptRef") if target[key]]]
    sections = (
        ("goal", "目标", [f"续接 {task_ref} 的 {role} 分支，任务范围以受保护派工单为准。"]),
        ("files", "相关文件", files),
        ("progress", "已完成进展", progress),
        ("constraints", "真实约束", ["仅在本次已授权工作树内执行。", "以协调器的停写和收权证据为准。"]),
        ("decisions", "已定决策", [f"审批策略 {policy}。", "起跑和终验由本机 High IL 确认。"]),
    )
    return {"kind": "handoff", "taskRef": task_ref, "role": role,
            "sections": [{"key": key, "title": title, "items": items} for key, title, items in sections]}


def _review_packet(kind: str, task_ref: str, branches: dict, role: str,
                   tools: Iterable[str], lens: tuple[str, str]) -> dict:
    lens_id, question = lens
    return {"kind": kind, "taskRef": task_ref, "role": role, "readOnly": True,
            "tools": list(scoped_tools(role, tools, purpose=kind)),
            "lens": lens_id, "question": question,
            "branches": [{"role": key, **state, "artifactRefs": list(state["artifactRefs"])}
                         for key, state in branches.items()]}


def advisor(snapshot: Mapping, role: str, registered_tools: Iterable[str]) -> dict:
    """Create an advisory review request without host or workspace authority."""
    if not isinstance(role, str) or role not in _TOOL_PROFILES:
        raise ValueError("unknown review role")
    task_ref, branches, _ = _context(snapshot)
    return _review_packet("advisor", task_ref, branches, role, registered_tools,
                          ("second-opinion", "根据公开证据提出第二意见，标明仍需核查的条件。"))


def committee(snapshot: Mapping, reviewers: Mapping[str, Iterable[str]]) -> dict:
    """Prepare two or three independent requests, with no peer responses in their context."""
    if not 2 <= len(reviewers) <= len(_LENSES) or any(
            not isinstance(role, str) or role not in _TOOL_PROFILES for role in reviewers):
        raise ValueError("committee requires two or three distinct review roles")
    task_ref, branches, _ = _context(snapshot)
    return {"kind": "committee", "taskRef": task_ref, "readOnly": True,
            "reviews": [_review_packet("committee", task_ref, branches, role, tools, lens)
                        for (role, tools), lens in zip(reviewers.items(), _LENSES)]}
