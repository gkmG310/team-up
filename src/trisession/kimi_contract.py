"""把 DSH 2.1 公共快照适配为 Kimi R2 只读窗口的 2.2 输入形状。

该适配层不改变 DSH 内部状态机；只把同一后端投影映射为设计窗要求的字段。
所有 ID 仍是公开引用，窗口不接触原始会话 ID、消息正文或摘要。
"""
from __future__ import annotations

import hashlib
from typing import Any

CONTRACT_VERSION = "2.2.0"
CONTRACT_STATUS = "candidate-awaiting-dsh-confirmation"


def _ref(prefix: str, value: str) -> str:
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:8].upper()
    return f"{prefix}-{digest}"


def _branch_binding(agent: dict[str, Any], host_ref: str, attempt_id: str) -> dict[str, Any]:
    assignment = agent.get("assignment") or {}
    return {"agentId": agent.get("id", ""), "hostRef": host_ref,
            "sessionRef": agent.get("sessionRef", ""), "attemptId": attempt_id,
            "assignmentId": assignment.get("id", "")}


def _receipts(agent: dict[str, Any], host_ref: str, attempt_id: str,
              binding: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in agent.get("receipts") or []:
        if not isinstance(item, dict):
            continue
        receipt = dict(item)
        receipt["attemptId"] = receipt.get("attemptId") or attempt_id
        receipt["kind"] = "returned" if receipt.get("kind") == "returned" else "progress"
        receipt["branchBinding"] = binding
        receipt.setdefault("sourceRef", receipt.get("publicRef") or receipt.get("id") or "")
        receipt.setdefault("sourceVerified", True)
        out.append(receipt)
    return out


def _acceptances(agent: dict[str, Any], binding: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in agent.get("acceptances") or []:
        if not isinstance(item, dict):
            continue
        acceptance = dict(item)
        acceptance["branchBinding"] = binding
        artifact_verifications = acceptance.get("artifactVerifications") or {}
        if isinstance(artifact_verifications, dict):
            acceptance["artifactIds"] = list(artifact_verifications.keys())
            verification = acceptance.get("verification") or {}
            acceptance["verificationState"] = (
                "verified" if verification.get("registeredStatus") == "verified"
                and verification.get("currentStatus") == "verified"
                and verification.get("comparisonStatus") == "match" else "unknown")
        out.append(acceptance)
    return out


def to_kimi_2_2(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return a Kimi R2-compatible snapshot. Input is the DSH public 2.1 projection."""
    task = snapshot.get("task") or {}
    pilot = snapshot.get("pilot") or {}
    source = snapshot.get("source") or {}
    native_source = (snapshot.get("synthetic") is False
                     and source.get("kind") == "native-bridge"
                     and source.get("testFixture") is not True)
    agents = []
    for index, agent in enumerate(snapshot.get("agents") or []):
        if not isinstance(agent, dict):
            continue
        assignment = dict(agent.get("assignment") or {})
        attempt_id = str(assignment.get("currentAttemptId") or "")
        host_ref = str(agent.get("hostRef") or _ref("HOST", agent.get("sessionRef") or f"{agent.get('id')}:{index}"))
        binding = _branch_binding(agent, host_ref, attempt_id)
        assignment.setdefault("stage", {})
        assignment.setdefault("title", "原会话分支")
        assignment.setdefault("summary", "")
        assignment.setdefault("next", None)
        agents.append({
            **{key: value for key, value in agent.items()
               if key not in ("receipts", "acceptances", "assignment")},
            "hostRef": host_ref,
            "assignment": assignment,
            "receipts": _receipts(agent, host_ref, attempt_id, binding),
            "acceptances": _acceptances(agent, binding),
            "subagents": agent.get("subagents") if isinstance(agent.get("subagents"), list) else [],
            "activity": agent.get("activity") or {"state": "needs-verification"},
            "syntheticExtension": bool(agent.get("syntheticExtension", False)),
        })
    stage = task.get("stage") if isinstance(task.get("stage"), dict) else {}
    stage = {"current": stage.get("current", 1), "total": stage.get("total", 1),
             "label": stage.get("label", "执行中")}
    return {
        "contractVersion": CONTRACT_VERSION,
        "contractStatus": CONTRACT_STATUS,
        "synthetic": not native_source,
        "scenarioId": snapshot.get("scenarioId") or "KIMI-WINDOW",
        "snapshotAt": snapshot.get("snapshotAt"),
        **({"approvalPolicy": snapshot["approvalPolicy"]} if "approvalPolicy" in snapshot else {}),
        **({"bindingSessions": snapshot["bindingSessions"]} if "bindingSessions" in snapshot else {}),
        **{key: snapshot[key] for key in ("stardust", "notificationCard", "orchestration",
                                           "activeTasks", "runningRoles", "pendingApprovals") if key in snapshot},
        "source": {
            "kind": "native-bridge" if native_source else "synthetic",
            "origin": "trisession-state" if native_source else "offline-fixture",
            "snapshotId": _ref("SNAPSHOT", str(source.get("snapshotId") or snapshot.get("scenarioId") or "")),
            "connectedToNativeSessions": bool(
                native_source and source.get("connectedToNativeSessions") is True),
            "testFixture": not native_source,
        },
        "pilot": {
            "productionOwner": pilot.get("productionOwner", "Codex 产品官"),
            "scopeAuthority": pilot.get("scopeAuthority", "codex"),
            "controlRole": pilot.get("controlRole"),
            "nativeContextGoal": True,
            "sessions": pilot.get("sessions") or {},
        },
        "backendMissingForProduction": snapshot.get("backendMissingForProduction") or [],
        "task": {
            "id": task.get("id") or "",
            "round": int(task.get("round") or 1),
            "title": task.get("title") or "",
            "goal": task.get("goal") or task.get("title") or "",
            "originator": "codex",
            "stage": stage,
            "updatedAt": task.get("updatedAt") or snapshot.get("snapshotAt"),
            "pause": task.get("pause") or {"active": False},
            "historyVerification": task.get("historyVerification") or {},
            **({"dispatchPool": task["dispatchPool"]} if isinstance(task.get("dispatchPool"), dict) else {}),
            **({"finalApproval": task["finalApproval"]} if isinstance(task.get("finalApproval"), dict) else {}),
            **({"leadRole": task["leadRole"]} if task.get("leadRole") in ("antigravity", "codex") else {}),
            **({"projectId": task["projectId"]} if "projectId" in task else {}),
            **({"bakeoff": task["bakeoff"]} if isinstance(task.get("bakeoff"), dict) else {}),
        },
        "agents": agents,
        "userActions": snapshot.get("userActions") or [],
        "messages": [dict(item, state=item.get("state") or "delivered")
                      for item in (snapshot.get("messages") or []) if isinstance(item, dict)],
        "contractCases": snapshot.get("contractCases") or [],
        "exceptions": snapshot.get("exceptions") or [],
        "extensionScenario": snapshot.get("extensionScenario"),
        "publicProjection": True,
        "projectionIssues": [],
    }
