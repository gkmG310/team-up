"""把内部状态投影为 Kimi 冻结设计契约 2.1.0 的只读快照。

- contractVersion = "2.1.0"，contractStatus = "frozen-for-codex-review"
- 证据源：assignment.currentAttemptId / receipts[kind=returned] / acceptances[]
- 逐消息归属：binding / dispatchReceipt / deliveryReceipt / 回执 messageBinding
- 安全：不输出消息正文、原始会话 ID、凭据；会话只用脱敏引用
- 降级：单工件/单消息异常按项待核，不阻断其他卡片；空库返回合法空任务形状
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .core import DomainError, ROLE_TITLES, Service, digest_file, parse_timestamp, utcnow, valid_sha256

CONTRACT_VERSION = "2.1.0"
CONTRACT_STATUS = "frozen-for-codex-review"

ROLE_NAMES = {"codex": "Codex", "dsh": "DSH", "kimi": "Kimi Code"}
ROLE_SHORT = {"codex": "C", "dsh": "D", "kimi": "K"}
SHARED_ROLE_NAMES = {
    "codex": "Codex", "dsh": "DSH", "opencode": "OpenCode",
    "kimiwork": "Kimi Work", "kimicode": "Kimi Code", "antigravity": "Antigravity",
}
EXTENDED_SHARED_ROLE_NAMES = {**SHARED_ROLE_NAMES, "zcode": "Z-Code"}
ROLE_HARNESS = {"codex": "codex", "dsh": "dsh", "kimi": "kimi-code"}
ROLE_ROLE = {"codex": "派工与合并", "dsh": "原会话并行执行、提问、交回",
             "kimi": "原会话并行执行、回复问题、交回证据"}

BACKEND_MISSING = [
    "source.adapterSnapshotId 与 sourceSequence（真实适配器快照身份与顺序）",
    "agents[].assignment.currentAttemptId 的宿主冻结记录",
    "agents[].acceptances[].hashCanonicalization（工件哈希规范化规则）",
    "exceptions[].stop 的真实宿主/子任务停写事件",
    "messages[].binding 的可信适配器逐消息冻结回执",
    "真实宿主桥接：/health /deliver /receipt /stop",
    "窗口刷新后的展开状态与焦点恢复",
]

STABLE_UNKNOWN = "未记录"


def _hex(value: Any) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def session_ref(session_id: str) -> str:
    """公开投影只给脱敏会话引用（不是原始会话 ID）。"""
    return "MSK-" + _hex(session_id)[:16]


def _attempt_id(task_id: str, role: str, attempt_no: Any) -> str:
    return f"{task_id}/{role}/a{attempt_no or 0}"


def _assignment_id(task_id: str, role: str) -> str:
    return f"{task_id}/{role}"


def _iso(value: Any) -> str:
    return str(value or "")


def _parse_list(raw: Any) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _parse_obj(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _nested_evidence(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for assertion in _parse_list(receipt.get("assertions_json")):
        if not isinstance(assertion, dict):
            continue
        for item in assertion.get("evidence") or []:
            if isinstance(item, dict):
                out.append(item)
    return out


def _claim_receipt(service: Service, task_id: str, role: str, attempt_no: int) -> dict[str, Any] | None:
    """取当前尝试已落盘的 accepted claim 凭证；无凭证时返回 None。"""
    if attempt_no <= 0:
        return None
    rows = [
        r for r in service.store.rows("receipts", task_id=task_id, role=role)
        if r.get("kind") == "claim"
        and r.get("state") == "accepted"
        and str(r.get("attempt_no") or "") == str(attempt_no)
    ]
    if not rows:
        return None
    rows.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("receipt_id") or "")))
    return rows[0]


def _receipt_content(service: Service, task_id: str, role: str, attempt_no: int) -> tuple[str, str, list[dict], list[dict]]:
    """取当前尝试最近一次 accepted 交回；返回 (receipt_id, registered_sha, artifacts, evidence)。"""
    rows = [r for r in service.store.rows("receipts", task_id=task_id, role=role)
            if r["kind"] == "handback" and r["state"] == "accepted"
            and str(r["attempt_no"]) == str(attempt_no)]
    rows.sort(key=lambda item: item["created_at"])
    if not rows:
        return "", "", [], []
    receipt = rows[-1]
    return (receipt["receipt_id"], str(receipt.get("content_sha256") or ""),
            _parse_list(receipt.get("artifacts_json")), _parse_list(receipt.get("evidence_json")))


def _public_ref(prefix: str, value: Any) -> str:
    return f"{prefix}-{_hex(value)[:8].upper()}"


def _host_ref(role: str) -> str:
    return _public_ref("REF", f"HOST-{role}")


def _session_ref(role: str) -> str:
    return _public_ref("REF", f"SESSION-{role}")


def _file_verification(path_value: str, registered: str, *, verify_files: bool) -> dict[str, str]:
    registered_status = "verified" if valid_sha256(registered) else "missing"
    if not verify_files:
        return {"registeredStatus": registered_status, "currentStatus": "unknown", "comparisonStatus": "unknown"}
    current_status = "unknown"
    if not path_value:
        current_status = "missing"
    else:
        try:
            current_status = "verified" if Path(path_value).is_file() else "unreadable"
        except OSError:
            current_status = "unreadable"
    comparison = "unknown"
    if registered_status == "verified" and current_status == "verified":
        try:
            comparison = ("match" if digest_file(Path(path_value)).lower() == registered.lower()
                          else "mismatch")
        except OSError:
            comparison = "unknown"
    return {"registeredStatus": registered_status,
            "currentStatus": current_status,
            "comparisonStatus": comparison}


def _artifacts_public(items: list[Any], *, verify_files: bool) -> list[dict[str, Any]]:
    """公开工件投影：只给伪标识与核验状态，不输出完整 SHA-256/路径。"""
    out: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        artifact_id = str(item.get("id") or f"artifact-{index + 1}")
        name = f"artifact-{index + 1}"
        public_ref = _public_ref("ART", artifact_id)
        out.append({"id": public_ref, "name": name, "publicRef": public_ref,
                    "verification": _file_verification(
                        str(item.get("path") or ""), str(item.get("sha256") or ""), verify_files=verify_files)})
    return out


def _evidence_public(items: list[Any], *, verify_files: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        path_value = str(item.get("path") or "")
        out.append({"publicRef": _public_ref("EVD", path_value or index),
                    "verification": _file_verification(
                        path_value, str(item.get("sha256") or ""), verify_files=verify_files)})
    return out


def _public_hash_status(artifacts: list[dict[str, Any]], evidence: list[dict[str, Any]],
                        registered: str) -> dict[str, Any]:
    registered_status = "verified" if valid_sha256(registered) else "missing"
    checks = [item["verification"] for item in artifacts + evidence]
    if not checks:
        current_status, comparison = "missing", "unknown"
    elif all(item.get("comparisonStatus") == "match" for item in checks):
        current_status, comparison = "verified", "match"
    elif any(item.get("comparisonStatus") == "mismatch" for item in checks):
        current_status, comparison = "verified", "mismatch"
    else:
        current_status, comparison = "unknown", "unknown"
    return {"registeredStatus": registered_status,
            "currentStatus": current_status,
            "comparisonStatus": comparison,
            "artifactRefs": {item["id"]: item["publicRef"] for item in artifacts},
            "evidenceRefs": [item["publicRef"] for item in evidence]}


def _receipt_hash(receipt: dict[str, Any], artifacts: list[Any],
                  evidence: list[Any]) -> dict[str, Any] | None:
    """登记摘要 vs 当前重算摘要；至少一个文件被实算且全部一致才给"已核"。"""
    registered = str(receipt.get("content_sha256") or "")
    if not valid_sha256(registered):
        return None
    recomputed_payload = {"artifacts": artifacts,
                          "evidence": evidence,
                          "assertions": _parse_list(receipt.get("assertions_json")),
                          "refs": _parse_obj(receipt.get("refs"))}
    actual = hashlib.sha256(
        json.dumps(recomputed_payload, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")).hexdigest()
    if actual != registered:
        return None
    verified = 0
    for item in list(artifacts) + list(evidence):
        if not isinstance(item, dict):
            return None
        path_value = str(item.get("path") or "")
        digest = str(item.get("sha256") or "")
        if not path_value or not valid_sha256(digest):
            return None
        try:
            path = Path(path_value)
            if not path.is_file() or digest_file(path).lower() != digest.lower():
                return None
            verified += 1
        except OSError:
            return None
    if verified <= 0:
        return None
    return {"registeredSha256": registered, "actualSha256": actual,
            "filesVerified": verified}


def _message_binding(service: Service, message: dict[str, Any]) -> dict[str, str] | None:
    """逐消息归属：只信该消息自己的送达回执，且 host/session 与冻结目标一致。"""
    receipt = service.store.row("message_receipts", receipt_id=message.get("receipt_id") or "")
    if not receipt:
        return None
    if (str(receipt.get("message_id")) != message["msg_id"]
            or str(receipt.get("delivery_id")) != message["delivery_id"]
            or str(receipt.get("host")) != message["target_host"]
            or str(receipt.get("session_id")) != message["target_session_id"]):
        return None
    task_id = message["task_id"]
    attempt_no = int(message.get("attempt_no") or 0)
    from_role = message["from_role"]
    to_role = message["to_role"]
    from_branch = service.branch(task_id, from_role)
    from_attempt = int(from_branch.get("current_attempt") or 0)
    from_bind = service.binding(from_role) or {}
    to_bind = service.binding(to_role) or {}
    return {
        "messageId": _public_ref("MSG", message["msg_id"]),
        "senderAgentId": from_role,
        "senderHostRef": _host_ref(from_role),
        "senderSessionRef": _session_ref(from_role),
        "senderAttemptId": _public_ref("ATT", _attempt_id(task_id, from_role, from_attempt)),
        "senderAssignmentId": _public_ref("ASN", _assignment_id(task_id, from_role)),
        "recipientAgentId": to_role,
        "recipientHostRef": _host_ref(to_role),
        "recipientSessionRef": _session_ref(to_role),
        "recipientAttemptId": _public_ref("ATT", _attempt_id(task_id, to_role, attempt_no)),
        "assignmentId": _public_ref("ASN", _assignment_id(task_id, to_role)),
        "dispatchReceiptId": _public_ref("DSP", f"DSP-{message['msg_id']}"),
        "messageDeliveryReceiptId": _public_ref("MDL", str(receipt["receipt_id"])),
    }


def _messages(service: Service, task_id: str) -> list[dict[str, Any]]:
    rows = sorted(service.store.rows("messages", task_id=task_id), key=lambda m: m["created_at"])
    replies: dict[str, dict[str, Any]] = {}
    for message in rows:
        for ref in _parse_list(message.get("refs")):
            if isinstance(ref, str) and ref.startswith("reply-to:"):
                replies[ref.split(":", 1)[1]] = message
    returned_by_msg: dict[str, str] = {}
    for receipt in service.store.rows("receipts", task_id=task_id):
        if receipt["kind"] != "handback" or receipt["state"] != "accepted":
            continue
        for msg in _parse_obj(receipt.get("refs")).get("messageIds") or []:
            returned_by_msg.setdefault(str(msg), receipt["receipt_id"])
    out: list[dict[str, Any]] = []
    for message in rows[-10:]:
        if message["kind"] == "answer":
            continue
        if message["state"] != "delivered":
            continue
        binding = _message_binding(service, message)
        if not binding:
            # 没有逐消息归属回执：不伪造送达，公开一条待核消息卡，不绑定任何回执。
            out.append({
                "id": _public_ref("MSG", message["msg_id"]),
                "from": message["from_role"], "to": message["to_role"],
                "sentAt": message["created_at"], "acknowledgedAt": message["updated_at"],
                "title": f"{message['kind']}（正文不在看板展示）",
                "contextSummary": "", "permissionNote": "消息进入接收方原会话后沿用其规则与原生审批。",
                "binding": {}, "dispatchReceipt": None, "deliveryReceipt": None,
                "response": None, "verification": {
                    "status": "needs-verification",
                    "reason": "缺少该消息自己的送达回执或归属不匹配"},
                "receiverReceiptId": "", "codexSummaryReceiptId": "",
            })
            continue
        reply = replies.get(message["msg_id"])
        response = None
        if reply and reply["state"] == "delivered":
            returned_id = returned_by_msg.get(message["msg_id"]) or ""
            if returned_id:
                response = {
                    "deliveryReceiptId": _public_ref("RCP", returned_id),
                    "answer": "回复正文不在看板展示",
                    "evidence": [],
                }
        transport = {key: binding[key] for key in (
            "messageId", "senderAgentId", "senderHostRef", "senderSessionRef",
            "senderAttemptId", "senderAssignmentId", "recipientAgentId",
            "recipientHostRef", "recipientSessionRef", "recipientAttemptId",
            "assignmentId")}
        dispatch = {**transport, "id": binding["dispatchReceiptId"],
                    "time": message["created_at"]}
        delivery = {**transport, "id": binding["messageDeliveryReceiptId"],
                    "dispatchReceiptId": binding["dispatchReceiptId"],
                    "time": message["updated_at"]}
        out.append({
            "id": _public_ref("MSG", message["msg_id"]),
            "_rawId": message["msg_id"],
            "from": message["from_role"], "to": message["to_role"],
            "sentAt": message["created_at"], "acknowledgedAt": message["updated_at"],
            "title": f"{message['kind']}（正文不在看板展示）",
            "contextSummary": "", "permissionNote": "消息进入接收方原会话后沿用其规则与原生审批。",
            "binding": binding, "dispatchReceipt": dispatch, "deliveryReceipt": delivery,
            "response": response,
            "receiverReceiptId": message.get("receipt_id") or "",
            "codexSummaryReceiptId": "",
        })
    return out


def _agents(service: Service, task_id: str, plan: list[dict[str, str]],
            branches: dict[str, dict[str, Any]], messages: list[dict[str, Any]],
            *, verify_files: bool) -> list[dict[str, Any]]:
    agents: list[dict[str, Any]] = []
    seen_claimed_attempts: set[tuple[str, str, int]] = set()
    for entry in plan:
        role = entry["participant"]
        branch = branches.get(role) or {}
        attempt_no = int(branch.get("current_attempt") or 0)
        attempt = (service.store.row("attempts", task_id=task_id, role=role,
                                     attempt_no=str(attempt_no)) if attempt_no > 0 else None)
        receipt_id, _, artifacts_raw, _ = _receipt_content(service, task_id, role, attempt_no)
        receipts: list[dict[str, Any]] = []
        if receipt_id:
            receipt = service.store.row("receipts", receipt_id=receipt_id) or {}
            evidence_raw = _parse_list(receipt.get("evidence_json")) + _nested_evidence(receipt)
            public_artifacts = _artifacts_public(artifacts_raw, verify_files=verify_files)
            public_evidence = _evidence_public(evidence_raw, verify_files=verify_files)
            receipt_ref = _public_ref("RCP", receipt_id)
            returned = {
                "id": receipt_ref,
                "publicRef": receipt_ref,
                "attemptId": _attempt_id(task_id, role, attempt_no),
                "kind": "returned",
                "time": receipt.get("created_at"),
                "summary": "交回已登记（原文不在看板展示）",
                "artifacts": public_artifacts,
                "evidence": public_evidence,
                "evidenceOnly": not public_artifacts and bool(public_evidence),
            }
            returned["receiptHash"] = _public_hash_status(
                public_artifacts, public_evidence, str(receipt.get("content_sha256") or ""))
            returned["verification"] = {
                "registeredStatus": returned["receiptHash"]["registeredStatus"],
                "currentStatus": returned["receiptHash"]["currentStatus"],
                "comparisonStatus": returned["receiptHash"]["comparisonStatus"],
            }
            bound = _parse_obj(receipt.get("refs")).get("messageIds") or []
            if bound:
                for message in messages:
                    if message.get("_rawId", message["id"]) == str(bound[0]):
                        returned["messageBinding"] = message["binding"]
                        break
            receipts.append(returned)
        claim_row = (
            _claim_receipt(service, task_id, role, attempt_no)
            if attempt is not None and attempt_no > 0 and attempt.get("state") != "claim_activating"
            else None
        )
        claim_key = (task_id, role, attempt_no)
        if claim_row and claim_key not in seen_claimed_attempts:
            seen_claimed_attempts.add(claim_key)
            claim_ref = _public_ref("RCP", claim_row["receipt_id"])
            receipts.append({
                "id": claim_ref,
                "publicRef": claim_ref,
                "attemptId": _attempt_id(task_id, role, attempt_no),
                "kind": "claimed",
                "time": claim_row.get("created_at") or attempt.get("updated_at"),
                "verification": {
                    "registeredStatus": "verified",
                    "currentStatus": "not-applicable",
                    "comparisonStatus": "not-applicable",
                },
                "summary": "已领单（凭证原文不在看板展示）",
            })
        if attempt and attempt["state"] in ("delivered", "queued", "running", "delivering"):
            progress_ref = _public_ref("PG", f"{task_id}/{role}/{attempt_no}")
            receipts.append({"id": progress_ref,
                             "publicRef": progress_ref,
                             "attemptId": _attempt_id(task_id, role, attempt_no),
                             "kind": "progress", "time": attempt["updated_at"],
                             "verification": {"registeredStatus": "not-applicable",
                                              "currentStatus": "not-applicable",
                                              "comparisonStatus": "not-applicable"},
                             "summary": "执行中（进展原文不在看板展示）"})
        reviews = [r for r in service.store.rows("receipts", task_id=task_id, role=role)
                   if r["kind"] == "review" and r["state"] == "accepted"]
        reviews.sort(key=lambda item: item["created_at"])
        acceptances = []
        for review in reviews:
            accepted_artifacts = _artifacts_public(
                _parse_list((service.store.row("receipts", receipt_id=review.get("handback_id"))
                             or {}).get("artifacts_json")), verify_files=verify_files)
            accepted_receipt = (service.store.row("receipts", receipt_id=review.get("handback_id"))
                                or {})
            accepted_evidence = _evidence_public(
                _parse_list(accepted_receipt.get("evidence_json")) +
                _nested_evidence(accepted_receipt), verify_files=verify_files)
            acceptance_ref = _public_ref("ACC", review["receipt_id"])
            handback_ref = _public_ref("RCP", str(review.get("handback_id") or ""))
            acceptances.append({
                "id": acceptance_ref,
                "publicRef": acceptance_ref,
                "attemptId": _attempt_id(task_id, role, review["attempt_no"]),
                "receiptId": handback_ref,
                "acceptedAt": review["created_at"],
                "artifactVerifications": {
                    item["id"]: item.get("verification", {})
                    for item in accepted_artifacts},
                "artifactRefs": {item["id"]: item.get("publicRef", "")
                                 for item in accepted_artifacts},
                "evidenceVerifications": {
                    item["publicRef"]: item.get("verification", {})
                    for item in accepted_evidence},
                "evidenceRefs": [item["publicRef"] for item in accepted_evidence],
                "verification": {
                    "registeredStatus": "verified",
                    "currentStatus": ("verified" if verify_files and all(
                        (item.get("verification") or {}).get("comparisonStatus") == "match"
                        for item in accepted_artifacts + accepted_evidence) else "unknown"),
                    "comparisonStatus": ("match" if verify_files and all(
                        (item.get("verification") or {}).get("comparisonStatus") == "match"
                        for item in accepted_artifacts + accepted_evidence) else "unknown"),
                    "artifactRefs": [item["publicRef"] for item in accepted_artifacts],
                    "evidenceRefs": [item["publicRef"] for item in accepted_evidence],
                },
                "sourceRef": acceptance_ref,
                "sourceVerified": service.source == "synthetic",
            })
        session_key = branch.get("session_key") or entry["session"]
        binding = service.binding(session_key) or {}
        harness = branch.get("harness") or entry["harness"]
        worktree = _parse_obj((attempt or {}).get("worktree_json"))
        origin = worktree.get("execution_origin")
        execution_mode = ("cli" if origin == "headless_cli" else "desktop"
                          if origin == "native_desktop" or worktree.get("dispatch_mode") == "opencode_native" else "")
        agents.append({
            "id": role, "name": ROLE_NAMES.get(role, role), "hostRef": _host_ref(role),
            "shortName": ROLE_SHORT.get(role, role[:1].upper()),
            "harness": harness,
            "sessionTitle": binding.get("title") or ROLE_TITLES.get(role, role),
            "sessionRef": _session_ref(role),
            "role": branch.get("task_role") or entry["task_role"] or "职责未记录",
            "syntheticExtension": harness == "synthetic-extension",
            **({"executionMode": execution_mode} if execution_mode and service.source == "real" else {}),
            "activity": {"state": _activity_state(service, task_id, branch)},
            "assignment": {
                "id": _assignment_id(task_id, role),
                "currentAttemptId": _attempt_id(task_id, role, attempt_no),
                "title": "原会话分支", "stage": {},
                "summary": "按原会话规则推进；看板只展示状态与编号。", "next": None,
                "writeScope": branch.get("write_scope") or entry["write_scope"],
                "sessionKey": session_key,
            },
            "receipts": receipts, "acceptances": acceptances, "subagents": [],
        })
    return agents


def _task_pause(service: Service, task: dict[str, Any], plan: list[dict[str, str]],
                branches: dict[str, dict[str, Any]]) -> dict[str, Any]:
    role = ""
    pause_reason = ""
    for branch in branches.values():
        pause_reason = service.branch_pause_reason(branch)
        if pause_reason:
            role = branch["role"]
            break
    if not role and task.get("status") == "paused":
        role = next((entry["participant"] for entry in plan if entry["participant"] != "codex"), "dsh")
    if not role:
        return {"pauseActive": False}
    return {"pauseActive": True, "pauseRole": role,
            "pauseRoleName": ROLE_TITLES.get(role, role),
            "pauseReason": pause_reason or str(task.get("blocker") or "缺少原生停写证据"),
            "pauseNextStep": "请到原窗口查看；试点保持写锁，不自动接管或继续派工。"}


def _activity_state(service: Service, task_id: str, branch: dict[str, Any]) -> str:
    if not branch:
        return "pending-receipt"
    status = branch.get("status")
    if status in ("blocked", "rework"):
        return "needs-verification"
    if status == "running":
        pending = [m for m in service.store.rows("messages", task_id=task_id,
                                                 to_role=branch["role"])
                   if m["state"] in ("queued", "delivered")]
        return "waiting-context" if pending else "executing"
    if status in ("queued", "delivering", "pending"):
        return "pending-receipt"
    if status in ("stopped", "cancelled"):
        return "stopped"
    return "executing"


def _user_actions(service: Service, task_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    task = service.task(task_id)
    if task["status"] in ("pool_closed", "cancelled"):
        return out
    for branch in service.store.rows("branches", task_id=task_id):
        blocker = branch.get("blocker") or ""
        if branch["status"] != "blocked" or not blocker:
            continue
        needs_check = any(word in blocker for word in ("候选", "哈希", "待核", "未知", "漂移"))
        review = service.store.row("receipts", receipt_id=(
            service._latest_receipt(task_id, branch["role"], "review", "accepted") or {}
        ).get("receipt_id", ""))
        out.append({
            "id": f"U-{branch['role'].upper()}",
            "agentId": branch["role"],
            "type": "verification" if needs_check else "blocked",
            "branch": {"agentId": branch["role"],
                       "receiptId": (review or {}).get("receipt_id", "")},
            "title": "证据待核" if needs_check else "需回原会话处理",
            "instruction": f"回 {ROLE_TITLES.get(branch['role'], branch['role'])} 原会话处理；看板不审批、不合并。",
            "evidence": ["错误详情仅在受控状态库与 CLI 中可查"],
        })
    if task["status"] == "cancel_requested":
        out.append({"id": "U-CANCEL", "agentId": "codex", "type": "cancel",
                    "branch": None,
                    "title": "取消收尾", "instruction": "确认各端宿主与子任务停写证据后，由 Codex 确认取消。",
                    "evidence": ["CANCEL-REQUESTED"]})
    return out


def _stop_payload(attempt: dict[str, Any], task_id: str) -> dict[str, Any]:
    confirmed = (attempt["stop_state"] == "confirmed"
                 and attempt["children_stop_state"] == "confirmed"
                 and bool(attempt.get("host_stop_evidence"))
                 and bool(attempt.get("children_evidence"))
                 and bool(attempt.get("stop_evidence_json")))
    if not confirmed:
        return {"state": "unknown",
                "missingEvidence": ["宿主 stop 事件", "子任务 stop 事件", "pendingWrites=0 回读"]}
    try:
        readback = json.loads(attempt.get("stop_evidence_json") or "{}")
    except ValueError:
        readback = {}
    if not isinstance(readback, dict) or not readback.get("hostEventId") \
            or not readback.get("stoppedAt") or not readback.get("childrenEventId") \
            or not readback.get("childrenStoppedAt") or not isinstance(
                readback.get("pendingWritesEvidence"), dict):
        return {"state": "unknown",
                "missingEvidence": ["独立停写读回记录"]}
    pwe = readback.get("pendingWritesEvidence") or {}
    if pwe.get("pendingWrites") != 0 or not pwe.get("eventId") or not pwe.get("checkedAt"):
        return {"state": "unknown",
                "missingEvidence": ["独立 pendingWrites=0 回读"]}
    scope = {"hostRef": session_ref(attempt["target_host"]),
             "sessionRef": session_ref(attempt["target_session_id"]),
             "taskId": task_id, "attemptId": str(attempt["attempt_no"])}
    host_time = str(readback.get("stoppedAt"))
    child_time = str(readback.get("childrenStoppedAt"))
    subtasks = [dict(item) for item in (readback.get("children") or [])
                if isinstance(item, dict)]
    times = [host_time, child_time] + [str(item.get("stoppedAt")) for item in subtasks
                                       if item.get("stoppedAt")]
    stopped_at = max(times)
    expected = [str(item.get("id")) for item in subtasks if item.get("id")]
    host_event = {"eventId": readback["hostEventId"], "stoppedAt": host_time, **scope}
    children_event = {"eventId": readback["childrenEventId"], "stoppedAt": child_time, **scope}
    pending_event = {"eventId": pwe["eventId"], "checkedAt": pwe["checkedAt"],
                     "pendingWrites": 0, **scope}
    return {
        "state": "confirmed",
        "stoppedAt": stopped_at,
        "scope": scope,
        "host": host_event,
        "childrenStopEvidence": children_event,
        "expectedSubtaskIds": expected,
        "subtasks": [{**item, **scope} for item in subtasks],
        "pendingWritesEvidence": pending_event,
    }


def _exceptions(service: Service, task_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    closed = service.task(task_id)["status"] in ("pool_closed", "cancelled")
    for branch in service.store.rows("branches", task_id=task_id):
        no = int(branch.get("current_attempt") or 0)
        if no <= 0:
            continue
        attempt = service.store.row("attempts", task_id=task_id, role=branch["role"],
                                    attempt_no=str(no))
        if not attempt:
            continue
        if closed and attempt["state"] == "stopped" and attempt["write_state"] in ("closed", "stopped"):
            continue
        if attempt["state"] in ("timed_out", "stopped"):
            stop = _stop_payload(attempt, task_id)
            out.append({
                "id": f"EX-{branch['role'].upper()}-{no}", "agentId": branch["role"],
                "type": "ack-timeout",
                "title": "超时，停写待确认" if stop["state"] != "confirmed" else "宿主及子任务已确认停写",
                "summary": "超时后停写证据尚未到齐。" if stop["state"] != "confirmed"
                           else "已确认宿主与子任务停止写入。",
                "lastReceiptAt": attempt["updated_at"],
                "lastConfirmedAt": (attempt.get("last_confirmed_at")
                                    or attempt.get("created_at") or attempt["updated_at"]),
                "timeoutAfterSeconds": int(attempt.get("timeout_after_seconds") or 60),
                "stop": stop,
                "nextAction": "回原会话确认停写；确认前不重派",
            })
        if attempt["state"] in ("unknown", "needs_verification"):
            out.append({"id": f"EX-{branch['role'].upper()}-UNK", "agentId": branch["role"],
                        "type": "delivery-unknown", "title": "投递/回执待核",
                        "summary": "尚未确认可信送达，禁止重派。",
                        "stop": {"state": "unknown", "missingEvidence": ["可信送达回执"]},
                        "nextAction": "在受控 CLI 读回；确认后再推进"})
    for message in service.store.rows("messages", task_id=task_id):
        if message["state"] not in ("queued", "delivering", "unknown", "blocked", "archived",
                                    "needs_verification", "failed"):
            continue
        msg_type = ("message-verification" if message["state"] == "needs_verification"
                    else "message-undelivered")
        msg_title = ("消息逐条归属待核" if message["state"] == "needs_verification"
                     else "消息未确认送达")
        out.append({"id": f"EX-MSG-{message['msg_id'][-6:]}", "agentId": message["to_role"],
                    "type": msg_type, "title": msg_title,
                    "summary": "消息不在消息区展示，不得视为已送达。",
                    "stop": {"state": "unknown", "missingEvidence": ["逐消息送达回执"]},
                    "nextAction": "在受控 CLI 读回/处理该消息"})
    return out


_ID_PATTERN = re.compile(
    r"(T-\d{8}-\d{6}-[0-9a-f]{6}(?:/[A-Za-z0-9_.-]+(?:/a\d+)?)?"
    r"|R-[0-9a-f]{16}|M-[0-9a-f]{16}|CLM-[0-9a-f]{20}|SN-[A-Za-z0-9_-]+"
    r"|ACC-[A-Za-z0-9_-]+|EX-[A-Za-z0-9_-]+|PG-[A-Za-z0-9_./-]+"
    r"|U-[A-Za-z0-9_-]+|DSP-[A-Za-z0-9_-]+|MSG-[A-Za-z0-9_-]+)")
_DIGEST_PATTERN = re.compile(r"[0-9a-fA-F]{64,}")


_ID_FIELDS = {"id", "taskId", "attemptId", "receiptId", "messageId", "currentAttemptId",
              "assignmentId", "sourceRef", "handbackId", "msgId", "nextAttemptId",
              "participantRefs", "hostRef", "sessionRef",
              "dispatchReceiptId", "messageDeliveryReceiptId", "recipientAttemptId",
              "expectedSubtaskIds"}
_DYNAMIC_MAPS = {"artifactRefs", "artifactVerifications", "evidenceVerifications",
                 "sessions", "expectedSubtaskIds", "artifactHashes"}
_PUBLIC_KEYS = {
    "verifyFailure", "checkName", "exitCode", "mutatedWorktree", "timedOut", "outputPreview",
    "sandboxDegraded", "degradedReason",
    "approvalPolicy", "wakeDiagnostic", "reasonCode", "win32Error", "writeRequired", "handedBack",
    "bindingSessions", "generation", "verifiedUntil", "bindingMode", "executionMode", "cliReady", "desktopReady",
    "contractVersion", "contractStatus", "synthetic", "scenarioId", "snapshotAt",
    "source", "pilot", "backendMissingForProduction", "task", "agents", "userActions",
    "messages", "contractCases", "exceptions", "extensionScenario", "publicProjection",
    "kind", "origin", "snapshotId", "connectedToNativeSessions", "testFixture",
    "productionOwner", "scopeAuthority", "controlRole", "nativeContext", "sessions",
    "id", "round", "title", "goal", "originator", "stage", "updatedAt",
    "name", "shortName", "harness", "sessionTitle", "sessionRef", "role",
    "syntheticExtension", "activity", "assignment", "receipts", "acceptances", "subagents",
    "state", "currentAttemptId", "summary", "next", "writeScope", "sessionKey",
    "historyVerification", "historicalAccepted", "current", "gaps", "receiptRequired",
    "collectReady", "summaryReady",
    "attemptId", "publicRef", "time", "artifacts", "evidence", "evidenceOnly",
    "receiptHash", "messageBinding", "verification", "registeredStatus", "currentStatus",
    "comparisonStatus", "artifactRefs", "evidenceRefs", "evidenceVerifications",
    "acceptedAt", "artifactVerifications", "sourceRef", "sourceVerified",
    "from", "to", "body", "binding", "dispatchReceipt", "deliveryReceipt", "response",
    "senderAgentId", "senderHostRef", "senderSessionRef", "senderAttemptId",
    "senderAssignmentId", "recipientHostRef",
    "contextSummary", "question", "agentId", "type", "branch", "instruction",
    "lastReceiptAt", "lastConfirmedAt", "timeoutAfterSeconds", "stop", "nextAction",
    "receiptId", "handbackReceiptId", "attemptNo", "artifactId", "sourceVerified",
    "taskId", "sessionRef", "hostRef", "attemptNo", "sentAt", "acknowledgedAt",
    "agent", "description", "receiptHash", "registeredSha256", "actualSha256",
    "artifactHashes", "expectedState", "actualState", "expected",
    "childrenStopEvidence",
    "deliveryReceiptId", "messageDeliveryReceiptId", "dispatchReceiptId", "responseReceiptId",
    "messageId", "recipientAgentId", "recipientSessionRef", "recipientAttemptId",
    "assignmentId", "messageBinding", "binding", "receiverReceiptLink",
    "codexSummaryReceiptLink", "sourceVerified", "participantRefs", "hostRef",
    "missingEvidence", "scope", "host", "expectedSubtaskIds", "subtasks",
    "pendingWritesEvidence", "stoppedAt", "eventId", "checkedAt", "pendingWrites",
    "artifactIds", "verificationState", "problem", "problems", "projectionVersion",
    "digestPolicy", "idPolicy", "receiverReceiptLink", "codexSummaryReceiptLink",
    "pause", "pauseActive", "pauseRole", "pauseRoleName", "pauseReason",
    "pauseNextStep", "label",
    "responseReceiptId", "acceptedId", "acceptanceId", "answer", "bodyText",
    "liveProgress", "elapsedSec", "cpuSeconds", "outputBytes", "fsChanges",
    "lastActivityAt", "lastTool", "tailLines", "zeroProgressWarning",
    "delivery", "deliverySummary", "changedFiles", "changedFileCount",
    "diffStats", "files", "insertions", "deletions", "actualModel",
    "verifyPassedCount", "verifyRequiredPassed",
    "activeTasks", "runningRoles", "pendingApprovals", "taskRef", "projectId", "phase",
    "stageLabel", "leadRole", "hasPendingFinal", "counts", "green", "red", "running",
    "total", "queued", "cardId", "requestId", *EXTENDED_SHARED_ROLE_NAMES,
}


_PUBLIC_REF_PATTERN = re.compile(
    r"(?:TASK|ATT|ASN|RCP|ACC|ART|EVD|PG|REF|SN|EX|U|MSG|MDL|DSP|MRP|STOP|RB|SIM|SELF|SNAPSHOT)"
    r"-[0-9A-F]{8}")


def _is_public_ref(value: str) -> bool:
    # 只认本次投影生成形状的规范引用；前缀本身不是脱敏判据。
    return bool(_PUBLIC_REF_PATTERN.fullmatch(value))


def _pseudo_ref(value: str, prefix: str = "REF") -> str:
    if value in EXTENDED_SHARED_ROLE_NAMES or value in ("kimi", "kimi-work"):
        return value
    return f"{prefix}-{_hex(value)[:8].upper()}"


def _publicize(value: Any, aliases: dict[str, str], key: str = "") -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        dynamic = key in _DYNAMIC_MAPS
        for raw_key, item in value.items():
            child_key = str(raw_key)
            if _DIGEST_PATTERN.fullmatch(child_key):
                child_key = "REDACTED-KEY"
            if not dynamic and child_key not in _PUBLIC_KEYS:
                continue
            if child_key == "reasonCode":
                from .headless_coordinator import public_reason

                if not public_reason(item):
                    continue
            if child_key == "win32Error" and (type(item) is not int or not 0 < item < 2**32):
                continue
            if dynamic and not _is_public_ref(child_key):
                if child_key not in aliases:
                    aliases[child_key] = _pseudo_ref(child_key, "REF")
                child_key = aliases[child_key]
            out[child_key] = _publicize(item, aliases, child_key)
        return out
    if isinstance(value, list):
        return [_publicize(item, aliases, key) for item in value]
    if not isinstance(value, str):
        return value
    text = _DIGEST_PATTERN.sub("SHA256-REDACTED", value)
    if key in ("id", "scenarioId") and text == "no-task":
        return text
    if key == "snapshotId" and text:
        return _public_ref("SNAPSHOT", text)
    if key in _ID_FIELDS and text and not _is_public_ref(text):
        if text not in aliases:
            prefix = ("ATT" if "/a" in text else
                      "ASN" if "/" in text else
                      "TASK" if text.startswith("T-") else "REF")
            aliases[text] = _pseudo_ref(text, prefix)
        text = aliases[text]
    if _is_public_ref(text):
        return text  # 已经是本次公开投影的引用，不再二次伪名化
    def repl(match: re.Match[str]) -> str:
        original = match.group(0)
        if original not in aliases:
            prefix = ("ATT" if "/a" in original else
                      "ASN" if "/" in original else
                      "TASK" if original.startswith("T-") else "REF")
            aliases[original] = _pseudo_ref(original, prefix)
        return aliases[original]
    return _ID_PATTERN.sub(repl, text)


def publicize_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """公开投影：递归脱敏 64 位摘要，统一伪名化内部 ID；内部证据层不动。"""
    aliases: dict[str, str] = {}
    public = _publicize(snapshot, aliases)
    if isinstance(public, dict):
        public["publicProjection"] = {"version": "2.2-draft",
                                      "digestPolicy": "masked",
                                      "idPolicy": "pseudonymous"}
    return public


def build_snapshot(service: Service, task_id: str | None = None) -> dict[str, Any]:
    return publicize_snapshot(_build_snapshot_inner(service, task_id))


def _production_multi_task_projection(service, runtime):
    from .dispatch_pool import public_timeline
    from .lead_router import sanitize_draft_text
    from .readable_diff import redact_secrets_only
    from .shared_final import shared_final_summary_from_snapshot
    from .shared_final_approvals import final_approval_projection
    from .shared_task_start import SCOPED_ID, _has_table, _verified_card, active_parent_tasks, approved_card

    active_tasks, running_roles, pending = [], {}, []
    deploy, _ = service._load_deployment()
    session = runtime._current_desktop_session()
    with service.store.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        for row in active_parent_tasks(conn):
            task_id = row["task_id"]
            ref = _public_ref("TASK", task_id)
            try:
                card = approved_card(conn, task_id)
                draft = card["draft"] if card else {}
                timeline = public_timeline(conn, task_id, ref, draft)
            except (DomainError, ValueError):
                continue
            project_id = draft.get("projectId", "proj-default")
            if not isinstance(project_id, str) or not SCOPED_ID.fullmatch(project_id):
                project_id = "proj-default"
            ready, final = False, None
            if deploy and row["status"] != "paused":
                try:
                    shared_final_summary_from_snapshot(
                        conn, task_id, deployment_id=deploy["deployment_id"], ledger_id=deploy["ledger_instance_id"],
                    )
                    ready = True
                    final = final_approval_projection(conn, task_id, deploy=deploy, can_collect=True)
                except (DomainError, OSError, ValueError, KeyError, sqlite3.Error):
                    pass
            pending_final = bool(final and final["state"] == "pending")
            if pending_final:
                pending.append({"kind": "final_acceptance", "requestId": final["requestId"],
                                "taskRef": ref, "projectId": project_id})
            title = redact_secrets_only(sanitize_draft_text(row["title"], max_chars=160))
            title = re.sub(r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)[^\r\n]+", "[本机路径]", title)
            counts = timeline["counts"]
            status = row["status"]
            stage = {
                "open": "登记派工", "dispatched": "多端并行执行", "collecting": "回收交回与验收",
                "paused": "已暂停派工", "blocked": "阻塞待处理", "cancel_requested": "取消收尾",
            }.get(status, "状态未记录")
            active_tasks.append({
                "taskRef": ref, "projectId": project_id, "title": title, "phase": status,
                "stageLabel": stage, "leadRole": draft.get("leadRole", "codex"),
                "collectReady": ready, "hasPendingFinal": pending_final,
                "counts": {**{key: counts[key] for key in ("total", "green", "red", "running")},
                           "queued": counts["unclaimed"]},
            })
            for item in timeline["cards"]:
                role, state = item["assignedRole"], item["status"]
                if role in EXTENDED_SHARED_ROLE_NAMES and state in ("executing", "rescuing"):
                    running_roles.setdefault(role, {"taskRef": ref, "cardId": item["cardId"], "state": state})
        if session is not None and _has_table(conn, "shared_task_drafts"):
            for request_id, raw, args_sha in conn.execute(
                "SELECT request_id,card_json,args_sha FROM shared_task_drafts "
                "WHERE desktop_session=? AND state='pending' AND expires_at>? ORDER BY expires_at,request_id LIMIT 16",
                (session, time.time()),
            ):
                try:
                    card = _verified_card(raw, args_sha)
                except DomainError:
                    continue
                project_id = card["draft"].get("projectId", "proj-default")
                if card["requestId"] == request_id and SCOPED_ID.fullmatch(project_id):
                    pending.append({"kind": "start_task", "requestId": request_id,
                                    "taskRef": "", "projectId": project_id})
    return {"activeTasks": active_tasks, "runningRoles": running_roles, "pendingApprovals": pending}


def build_shared_snapshot(service: Service, *, production: bool = False,
                          runner_states=None, awaiting_approval=False, quota=None,
                          zcode_enrolled: bool = False, runtime_service: Service | None = None,
                          task_id: str | None = None) -> dict[str, Any]:
    """Project shared-ledger status without copying user-authored display text."""
    snapshot = _build_snapshot_inner(service, task_id, verify_files=False, exclude_pool_executions=production)
    snapshot["snapshotAt"] = utcnow()
    role_names = EXTENDED_SHARED_ROLE_NAMES if production and zcode_enrolled else SHARED_ROLE_NAMES
    if production:
        from .headless_coordinator import SUPPORTED_CLI_ROLES, dsh_sandbox_status, public_diagnostic
        from .shared_task_start import EXECUTION_MODE_ROLES, approval_policy, execution_capabilities

        with service.store.connect() as conn:
            snapshot["approvalPolicy"] = approval_policy(conn)
        # The read-only ledger view has no in-process runner or adapter registrations.
        runtime = service if runtime_service is None else runtime_service
        snapshot.update(_production_multi_task_projection(service, runtime))
        now = datetime.now(timezone.utc)
        sessions = []
        for role in role_names:
            binding = service.binding(role) or {}
            identity = binding.get("session_id") or ""
            checked = parse_timestamp(str(binding.get("verified_at") or ""))
            expiry = checked + timedelta(hours=24) if checked else None
            configured = parse_timestamp(str(binding.get("valid_until") or ""))
            if expiry and configured:
                expiry = min(expiry, configured)
            state = "unbound"
            if identity and not binding.get("revoked_at"):
                if binding.get("verified") != "1" or not expiry:
                    state = "unverified"
                else:
                    state = "verified" if expiry > now else "expired"
            sessions.append({"id": role, "name": role_names[role], "state": state,
                             "bindingMode": "manual" if role in ("kimiwork", "kimicode", "antigravity") else "managed",
                             "sessionRef": _public_ref("SN", identity) if identity else "",
                             "generation": str(binding.get("generation") or ""),
                             "verifiedUntil": expiry.isoformat(timespec="seconds") if expiry else "",
                             **dsh_sandbox_status(runtime, role),
                             **(execution_capabilities(runtime, role, snapshot["approvalPolicy"],
                                                       binding=binding, read_store=service.store)
                                if role in EXECUTION_MODE_ROLES else {})})
        snapshot["bindingSessions"] = sessions
    task = snapshot["task"]
    agents = snapshot["agents"]
    if task["id"] == "no-task":
        public = publicize_snapshot(snapshot)
        if production:
            _add_production_status(public, {}, runner_states, awaiting_approval, quota)
        return public
    from .bakeoff_projection import detect_bound_bakeoff
    from .shared_task_start import approved_card, execution_roles

    card = timeline = pool_ready = None
    with service.store.connect() as conn:
        conn.execute("BEGIN")
        bound_bakeoff = detect_bound_bakeoff(service, conn, snapshot["scenarioId"])
        if production:
            from . import dispatch_pool

            try:
                card = approved_card(conn, snapshot["scenarioId"])
            except DomainError:
                pass
            approved = card["draft"] if card else None
            from .headless_coordinator import public_live_progress
            timeline = dispatch_pool.public_timeline(
                conn, snapshot["scenarioId"], _public_ref("TASK", snapshot["scenarioId"]), approved,
                live_progress=public_live_progress(runtime),
            )
            if approved and "cards" in approved:
                pool_ready = False
                if timeline["terminal"]:
                    try:
                        dispatch_pool.final_material(conn, snapshot["scenarioId"], approved)
                    except ValueError:
                        pass
                    else:
                        pool_ready = True
    if bound_bakeoff is not None:
        task["bakeoff"] = bound_bakeoff
    roles = {agent["id"] for agent in agents}
    approved_lead = card["draft"].get("leadRole", "codex") if card else "codex"
    if (len(agents) != len(roles) or not roles <= role_names.keys()
            or ("codex" not in roles and approved_lead != "antigravity")
            or approved_lead not in roles
            or (not production and roles != SHARED_ROLE_NAMES.keys())):
        raise ValueError("shared board roles differ from the registered plan")
    if card and {entry["participant"] for entry in card["draft"]["plan"]} != roles:
        card = None

    task.update(title="协作任务" if production else "六端协作任务", goal="")
    pause = task["pause"]
    if pause["pauseActive"]:
        pause["pauseReason"] = "暂停保锁，详情请到受控工作台查看"
        pause["pauseRoleName"] = role_names.get(pause["pauseRole"], "执行端")
    attempts = {}
    write_roles = None
    review_roles = set()
    reviewed_roles = set()
    if card:
        draft = card["draft"]
        lead = draft.get("leadRole", "codex")
        write_roles = set(execution_roles(draft["plan"], lead_role=lead, include_codex=card.get("codexWorker") is True))
        review_roles = write_roles | {lead}
    for agent in agents:
        role = agent["id"]
        name = role_names[role]
        agent.update(name=name, sessionTitle=name, harness=role,
                     role="协调与终验" if role == "codex" else "执行与交回")
        agent["assignment"].update(sessionKey=role,
                                   writeScope="scope:merge" if role == "codex" else "scope:branch")
        if not production:
            continue
        if card and "cards" in card["draft"] and role in SUPPORTED_CLI_ROLES and not agent.get("executionMode"):
            agent["executionMode"] = "cli"
        branch = service.branch(snapshot["scenarioId"], role)
        number = int(branch.get("current_attempt") or 0)
        attempt = service.attempt(snapshot["scenarioId"], role, number) if number else None
        if write_roles is not None:
            agent["writeRequired"] = role in write_roles
            current_id = agent["assignment"]["currentAttemptId"]
            returned = {
                receipt["publicRef"] for receipt in agent.get("receipts", ())
                if receipt.get("kind") == "returned" and receipt.get("attemptId") == current_id
            }
            agent["handedBack"] = bool(
                returned and (attempt or {}).get("state") == "handed_back"
                and branch.get("handback_state") == "final" and branch.get("status") in ("handed_back", "reviewed")
            )
            if agent["handedBack"]:
                agent["activity"]["state"] = "returned"
                if (branch.get("status"), branch.get("review_state")) == ("reviewed", "accepted") and any(
                        entry.get("attemptId") == current_id and entry.get("receiptId") in returned
                        for entry in agent.get("acceptances", ())):
                    reviewed_roles.add(role)
        headless_attempt = _parse_obj((attempt or {}).get("worktree_json")).get("execution_origin") == "headless_cli"
        if role != "codex" or headless_attempt:
            attempts[role] = (branch, attempt)
        if role in ("dsh", "opencode") and not headless_attempt:
            diagnostic = str(branch.get("blocker") or "")
            if attempt:
                state = attempt.get("state")
                checked = parse_timestamp(attempt.get("updated_at") or "")
                if state in ("unknown", "blocked", "failed"):
                    diagnostic = f"{role}_wake_{state}"
                elif state == "delivering" and checked and datetime.now(timezone.utc) - checked > timedelta(seconds=60):
                    diagnostic = f"{role}_wake_receipt_overdue"
            if diagnostic in {f"{role}_{suffix}" for suffix in (
                    "health_unverified", "idle_unverified", "wake_preflight_failed",
                    "wake_unknown", "wake_blocked", "wake_failed", "wake_receipt_overdue")}:
                agent["activity"] = {"state": "needs-verification", "wakeDiagnostic": diagnostic}
        if role in SUPPORTED_CLI_ROLES and (not attempt or headless_attempt):
            try:
                delivery = json.loads((attempt or {}).get("native_delivery_json") or "{}")
            except (TypeError, ValueError):
                delivery = None
            diagnostic = public_diagnostic(role, branch.get("blocker") or "",
                                           delivery if isinstance(delivery, dict) else {})
            if diagnostic:
                code = diagnostic["reasonCode"]
                agent["activity"].update(state="needs-verification", wakeDiagnostic=code, **diagnostic)
                for action in snapshot["userActions"]:
                    if action.get("agentId") == role and action.get("type") in ("blocked", "verification"):
                        action.update(title="无头执行待核", instruction=code, **diagnostic)
                for item in snapshot["exceptions"]:
                    if item.get("agentId") == role and item.get("type") == "delivery-unknown":
                        item.update(title="无头执行待核", summary=code, **diagnostic)
    history = task["historyVerification"]
    if card:
        history["summaryReady"] = lead in reviewed_roles
    if production and not history["historicalAccepted"]:
        # The historical fingerprint check is true for unfinished tasks when
        # there are no previously accepted artifacts. Require real handbacks.
        history["collectReady"] = (pool_ready and history.get("summaryReady") is True if pool_ready is not None
                                   else bool(review_roles) and review_roles <= reviewed_roles)
    snapshot["pilot"]["sessions"] = {role: name for role, name in role_names.items() if role in roles}
    # The vendor panel cannot display a confirmed stop without its private evidence.
    snapshot["exceptions"] = [item for item in snapshot["exceptions"]
                              if item["stop"]["state"] != "confirmed"]
    public = publicize_snapshot(snapshot)
    if production:
        if timeline is not None:
            public["task"]["dispatchPool"] = timeline
        if card:
            from .shared_final_approvals import final_approval_projection
            from .task_stop_closeout import TERMINAL_TASK_STATES

            public["task"]["leadRole"] = lead
            public["task"]["projectId"] = draft.get("projectId", "proj-default")
            try:
                deployment, _ = service._load_deployment()
                with service.store.connect() as conn:
                    conn.execute("BEGIN")
                    current = conn.execute("SELECT status,cancel_state FROM tasks WHERE task_id=?",
                                           (snapshot["scenarioId"],)).fetchone()
                    can_collect = (history["collectReady"] is True and current and
                                   current[0] not in (*TERMINAL_TASK_STATES, "paused")
                                   and current[1] in (None, "", "none"))
                    approval = final_approval_projection(conn, snapshot["scenarioId"],
                                                         deploy=deployment or {}, can_collect=can_collect)
                if approval:
                    public["task"]["finalApproval"] = approval
            except (DomainError, OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                pass
        _add_production_status(public, attempts, runner_states, awaiting_approval, quota)
    return public


def _add_production_status(public, attempts, runner_states, awaiting_approval, quota):
    from .headless_coordinator import SUPPORTED_CLI_ROLES
    from .im_notify import notification_cards
    from .mcp_server import TOOL_NAMES
    from .orchestration_primitives import advisor, committee, handoff

    states = {role: {"sleep": "sleeping"} for role, state in (runner_states or {}).items()
              if role in SUPPORTED_CLI_ROLES and state == "sleeping"}
    for role, (branch, attempt) in attempts.items():
        try:
            meta = json.loads((attempt or {}).get("worktree_json") or "{}")
            delivery = json.loads((attempt or {}).get("native_delivery_json") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict) or not isinstance(delivery, dict):
            continue
        if role in states and attempt:
            if meta.get("execution_origin") != "headless_cli":
                del states[role]
            elif attempt.get("state") == "claimed" and delivery.get("state") == "issued":
                states[role]["sleep"] = "working"
            elif attempt.get("state") == "manual_awaiting_claim" and not delivery:
                states[role]["sleep"] = "ready"
        hook = meta.get("verificationHooks")
        if branch.get("blocker") in ("verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid"):
            states.setdefault(role, {})["hooks"] = "failed"
        elif isinstance(hook, dict) and hook.get("declarativeState") == "failed":
            states.setdefault(role, {})["hooks"] = "failed"
        elif attempt and attempt.get("state") == "handed_back" and meta.get("commit"):
            checked = isinstance(hook, dict) and (
                hook.get("state") == "passed" or hook.get("declarativeState") == "passed"
            )
            states.setdefault(role, {})["hooks"] = "passed" if checked else "skipped"
    for role in public.get("runningRoles", {}):
        states.setdefault(role, {})["sleep"] = "working"
    cards = notification_cards(public, awaiting_approval=awaiting_approval)
    public["stardust"] = {"sessions": states, **({"notification": cards[0]["kind"]} if cards else {})}
    if quota:
        public["stardust"]["quota"] = quota
    if cards:
        public["notificationCard"] = cards[0]
    if attempts:
        roles = tuple(role for role in attempts if role in SHARED_ROLE_NAMES)
        controller = "codex" if any(agent["id"] == "codex" for agent in public["agents"]) else "antigravity"
        public["orchestration"] = {
            "handoff": handoff(public, controller),
            **({"advisor": advisor(public, roles[0], TOOL_NAMES)} if roles else {}),
            **({"committee": committee(public, {role: TOOL_NAMES for role in roles[:3]})} if len(roles) > 1 else {}),
        }


def _build_snapshot_inner(service: Service, task_id: str | None = None, *, verify_files: bool = True,
                          exclude_pool_executions: bool = False) -> dict[str, Any]:
    if task_id:
        task = service.task(task_id)
    else:
        tasks = service.store.rows("tasks")
        if exclude_pool_executions:
            from .pool_runtime import task_ids

            with service.store.connect() as conn:
                children = task_ids(conn)
            tasks = [row for row in tasks if row["task_id"] not in children]
        task = (tasks or [None])[-1]
    source = {"kind": "synthetic" if service.source == "synthetic" else "native-bridge",
              "snapshotId": "SN-NONE", "origin": "trisession-state",
              "connectedToNativeSessions": False}
    empty_task = {"id": "no-task", "round": 1, "title": "暂无任务", "goal": "",
                  "originator": "codex", "stage": {"label": "未开始"},
                  "updatedAt": None, "source": service.source}
    empty = {"contractVersion": CONTRACT_VERSION, "contractStatus": CONTRACT_STATUS,
             "synthetic": service.source == "synthetic", "scenarioId": "no-task",
             "snapshotAt": None, "source": source,
             "pilot": {"productionOwner": "Codex 产品官", "scopeAuthority": "codex",
                       "nativeContext": True, "sessions": {}, "controlRole": service.control_role},
             "backendMissingForProduction": BACKEND_MISSING, "task": empty_task,
             "agents": [], "userActions": [], "messages": [], "contractCases": [],
             "exceptions": [], "extensionScenario": None}
    if not task:
        return empty
    task_id = task["task_id"]
    plan = service.plan(task_id)
    branches = {b["role"]: b for b in service.store.rows("branches", task_id=task_id)}
    history_gaps: list[str] = []
    accepted = task.get("status") == "accepted"
    unchecked = accepted and not verify_files
    if accepted and verify_files:
        try:
            collected = service.collect(task_id)
            history_gaps = [str(g) for g in collected.get("gaps") or []]
        except Exception:
            history_gaps = ["历史汇总读取失败"]
    # The public board reports the evidence category without exposing local paths.
    history_reasons = []
    for gap in (part.lower() for reason in history_gaps for part in reason.split("；")):
        if "嵌套" in gap or "断言" in gap or "assertions" in gap:
            label = "嵌套断言证据缺失或摘要不一致"
        elif "工件" in gap or "artifact" in gap:
            label = "工件缺失或摘要不一致"
        elif "证据" in gap or "evidence" in gap:
            label = "交回证据缺失或摘要不一致"
        else:
            label = "历史交回或验收关联待核"
        if label not in history_reasons:
            history_reasons.append(label)
    history = {"historicalAccepted": accepted,
               "current": "not_checked" if unchecked else "needs_verification" if history_gaps else
                          ("accepted" if accepted else "pending"),
               "gaps": history_reasons,
               "receiptRequired": accepted,
               "collectReady": not unchecked and not history_gaps}
    messages = _messages(service, task_id)
    agents = _agents(service, task_id, plan, branches, messages, verify_files=verify_files)
    # The read-only board has static bindings but no current live-connection observation.
    source = {"kind": "synthetic" if service.source == "synthetic" else "native-bridge",
              "snapshotId": f"SN-{task_id}-{service.store.last_seq()}",
              "origin": "trisession-state",
              "connectedToNativeSessions": False}
    pause = _task_pause(service, task, plan, branches)
    return {
        "contractVersion": CONTRACT_VERSION,
        "contractStatus": CONTRACT_STATUS,
        "synthetic": service.source == "synthetic",
        "scenarioId": task_id,
        "snapshotAt": task.get("updated_at"),
        "source": source,
        "pilot": {"productionOwner": "Codex 产品官", "scopeAuthority": "codex",
                  "controlRole": service.control_role, "finalAcceptor": "codex",
                  "nativeContext": True,
                  "sessions": {entry["participant"]: ROLE_TITLES.get(entry["participant"],
                                                                    entry["participant"])
                               for entry in plan}},
        "backendMissingForProduction": BACKEND_MISSING,
        "task": {"id": task_id, "round": int(task.get("round") or 1),
                 "title": task["title"], "goal": task.get("scope") or "",
                 "originator": "codex",
                 "stage": {"label": (
                     "已暂停派工" if pause["pauseActive"] else {
                     "open": "登记派工", "dispatched": "多端并行执行", "collecting": "回收交回与验收",
                     "blocked": "阻塞待处理", "cancel_requested": "取消收尾",
                     "cancelled": "已取消", "pool_closed": "工单已结束 · 未验收",
                     "accepted": ("已验收 · 当前待核" if history_gaps else "已验收"),
                     "paused": "已暂停派工"}.get(task.get("status") or "",
                                                                     "状态未记录"))},
                 "updatedAt": task.get("updated_at"), "source": service.source,
                 "pause": pause,
                 "historyVerification": history},
        "agents": agents,
        "userActions": _user_actions(service, task_id),
        "messages": messages,
        "contractCases": [],
        "exceptions": _exceptions(service, task_id),
        "extensionScenario": None,
    }



