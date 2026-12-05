"""DSH pilot approvals, kept inside the single protected coordinator process."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import json
import re
import secrets
import sqlite3
import time
from typing import Any

from .core import TERMINAL_TASK_STATES, DomainError, EXIT_BLOCKED, digest, safe_file_digest

WRITE_TOOLS = frozenset({"trisession_claim_task", "trisession_submit_result"})
READ_TOOLS = frozenset({"trisession_list_tasks", "trisession_read_inbox"})
MESSAGE_TOOLS = frozenset({"trisession_send_message"})
PENDING_SECONDS = 120
LIVENESS_SECONDS = 12
PROOF_SECONDS = 30
MAX_INTENTS = 128


def denied(code: str, reason: str) -> DomainError:
    return DomainError(code, reason, exit_code=EXIT_BLOCKED)


def require_client_token(token: Any, expected_sid: str) -> None:
    from .admin_auth import AdminTokenContext

    if (not expected_sid or not isinstance(token, AdminTokenContext)
            or token.source != "windows_named_pipe_client_token"
            or token.user_sid != expected_sid or not token.identity_complete
            or token.admin_group_present or token.is_admin or token.elevated):
        raise denied("approval_identity_denied", "审批通道需要已登记的非提权 Windows 用户")


def require_medium_dsh(token: Any, sid: str, session_id: int | None, *, no_ui_access: bool = False) -> None:
    from .admin_auth import AdminTokenContext, BUILTIN_ADMINS_SID

    if (not sid or type(session_id) is not int or session_id <= 0 or not isinstance(token, AdminTokenContext)
            or token.source != "windows_named_pipe_client_token" or not token.identity_complete
            or token.user_sid != sid or token.elevated is not False or token.is_admin is not False
            or token.integrity_level != "Medium" or token.session_id != session_id
            or not token.admin_group_present or not token.admin_group_deny_only
            or token.admin_group_enabled or BUILTIN_ADMINS_SID in token.group_sids
            or no_ui_access and token.ui_access is not False):
        raise denied("approval_dsh_token_denied", "DSH 须使用登记的未提权 Medium 令牌和拒绝专用管理员组")


def require_approver(token: Any, sid: str, dsh_session: int | None,
                     *, desktop_mode: str = "separate_session") -> None:
    if desktop_mode == "same_desktop_high":
        from .admin_auth import AdminTokenContext

        if (not sid or not isinstance(token, AdminTokenContext) or not token.identity_complete
                or token.source != "windows_named_pipe_client_token" or token.user_sid != sid
                or token.session_id != dsh_session or type(dsh_session) is not int or dsh_session <= 0
                or token.integrity_level != "High" or token.elevated is not True
                or token.is_admin is not True or not token.admin_group_enabled
                or token.admin_group_deny_only or token.ui_access is not False):
            raise denied("approval_high_token_required", "当前桌面批准须使用已登记的 High IL 提权令牌")
        return
    require_client_token(token, sid)
    if dsh_session is not None and (type(token.session_id) is not int
                                    or token.session_id <= 0 or token.session_id == dsh_session):
        raise denied("approval_desktop_not_isolated", "批准只允许在独立确认账号的 Windows 登录会话执行")


def permitted_tool(name: str, arguments: dict[str, Any]) -> None:
    if name not in WRITE_TOOLS | READ_TOOLS | MESSAGE_TOOLS:
        raise denied("approval_tool_disabled", "DSH 审批试点未开放该工具")
    if not arguments.get("taskId") or arguments.get("includeArchived"):
        raise denied("approval_task_scope", "试点须指定任务且禁止读取历史收件箱")


def artifact_items(name: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    if name != "trisession_submit_result":
        return []
    items = [*arguments.get("artifacts", []), *arguments.get("evidence", [])]
    for assertion in arguments.get("assertions", []):
        items.extend(assertion.get("evidence") or [])
    return items


def artifact_summary(server: Any, name: str, arguments: dict[str, Any]) -> list[dict[str, str]]:
    from pathlib import Path

    if name != "trisession_submit_result":
        return []
    server._check_roots(arguments)
    summary = []
    for item in artifact_items(name, arguments):
        path = Path(item["path"])
        actual, _ = safe_file_digest(path)
        if not actual or actual != str(item.get("sha256") or "").lower():
            raise denied("approval_artifact_changed", "审批工件或证据须存在且登记摘要与实算一致")
        summary.append({"name": path.name, "sha256": actual})
    return summary


def snapshot(conn: sqlite3.Connection, task_id: str, role: str) -> tuple[str, int]:
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    branch = conn.execute("SELECT * FROM branches WHERE task_id=? AND role=?", (task_id, role)).fetchone()
    if task is None or branch is None:
        raise denied("approval_task_scope", "审批任务或分支不存在")
    task_row, branch_row = dict(task), dict(branch)
    if (task_row["status"] in TERMINAL_TASK_STATES
            or task_row["cancel_state"] not in (None, "", "none")
            or branch_row["pause_state"] not in (None, "", "none")):
        raise denied("approval_task_closed", "任务已关闭、取消或处于暂停保锁")
    attempt = int(branch_row["current_attempt"] or 0)
    row = conn.execute(
        "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
        (task_id, role, str(attempt)),
    ).fetchone()
    plan = conn.execute("SELECT * FROM plan_confirmations WHERE task_id=?", (task_id,)).fetchone()
    return digest([task_row, branch_row, dict(row) if row else {}, dict(plan) if plan else {}]), attempt


@dataclass
class Intent:
    request_id: str
    call_id: str
    server: Any
    connection_id: str
    connection_proof: str
    tool: str
    args: dict[str, Any]
    role: str
    scope: str
    card: dict[str, Any]
    deadline: float
    last_seen: float
    registration: tuple[str, str, int, int]
    state: str = "pending"
    nonce: str = ""
    proof_expires: float = 0
    durable_link_guard: Any = None
    human_confirmed: bool = False
    policy_preauthorized: bool = False
    task_start_authorized: bool = False

    def approval_mode(self) -> str:
        if self.tool in WRITE_TOOLS:
            if self.policy_preauthorized and not self.human_confirmed:
                return "policy_preauthorized"
            return "human_confirmed"
        if self.tool in MESSAGE_TOOLS:
            return "human_confirmed_message" if self.human_confirmed else "hook_message"
        return "hook_readonly"

    def response(self, *, reveal_proof: bool = False) -> dict[str, Any]:
        result = {"ok": True, "requestId": self.request_id, "state": self.state}
        if reveal_proof and self.state == "issued" and time.time() < self.proof_expires:
            result["proofNonce"] = self.nonce
        return result


class ApprovalQueue:
    """Methods run while the coordinator holds its existing state lock."""

    def __init__(self) -> None:
        self.intents: dict[str, Intent] = {}

    def prune(self) -> None:
        now = time.time()
        for key, intent in list(self.intents.items()):
            if intent.state in ("pending", "approved") and (
                now >= intent.deadline or ((intent.server.endpoint.get("hostType") not in ("kimiwork", "kimicode")
                                               and not getattr(intent.server, "_protected_manual", False)
                                               and not getattr(intent.server, "_protected_headless", False))
                                           and now - intent.last_seen > LIVENESS_SECONDS)
            ):
                intent.state = "expired"
            if intent.state == "issued" and now >= intent.proof_expires:
                intent.state = "expired"
            if now > max(intent.deadline, intent.proof_expires) + 60:
                del self.intents[key]

    def request(self, server: Any, *, tool: str, args: dict[str, Any], call_id: str,
                connection_id: str, connection_proof: str, hook_evidence: str = "") -> dict[str, Any]:
        self.prune()
        args = server._check_schema(tool, args)
        permitted_tool(tool, args)
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", call_id):
            raise denied("approval_call_missing", "缺少同一宿主执行的调用编号")
        binding = server.service._mcp_binding(server.endpoint)
        generation = str(binding["generation"])
        self.connection(server, connection_id, connection_proof, generation)
        task = args["taskId"]
        branch = server.service._mcp_branch(task, server.endpoint)
        role = branch["role"]
        if tool in MESSAGE_TOOLS:
            if not server.service._shared_ledger_test:
                raise denied("approval_tool_disabled", "跨端消息仅在同账本试点开放")
            sender = server.service._message_scope(task, branch)
            target = server.service.branch(task, str(args.get("toRole") or ""))
            recipient = server.service._message_scope(task, target)
            if (not sender or sender["endpointId"] != server.endpoint_id or not recipient
                    or branch.get("pause_state") == "pending" or target.get("pause_state") == "pending"):
                raise denied("message_scope_denied", "消息双方须属于当前冻结尝试")
        with server.service.store.connect() as conn:
            scope, attempt = snapshot(conn, task, role)
        task_start = tool in WRITE_TOOLS and getattr(server.service, "_production_task_preauth", False) is True
        manual = getattr(server, "_protected_manual", False)
        headless = getattr(server, "_protected_headless", False) is True
        headless_allowed = (
            manual
            or server.endpoint_id in getattr(server.service, "_headless_runner_roles", ())
        )
        policy = False
        if ((hook_evidence == "headless_job") != headless
                or (headless and (not task_start or not headless_allowed))):
            raise denied("headless_proof_required", "无头写入须关联当前受控运行")
        if (getattr(server.service, "_production_task_preauth", False) is True and manual
                and not headless and (task_start or tool in MESSAGE_TOOLS)
                and hook_evidence not in ("host_completed", "registered")):
            raise denied("host_completion_unverified", "自动执行需要可信的宿主调用完成证明")
        host_key = [server.endpoint_id, connection_id, generation, call_id]
        request_id = digest(host_key)
        sha = digest(args)
        stored = self.stored_proof(server, request_id, connection_id, generation)
        previous = self.intents.get(request_id)
        if stored:
            if stored[3] != tool or stored[4] != sha:
                raise denied("approval_call_changed", "同一调用编号已绑定不同审批材料")
            if stored[5]:
                verified = None
                if tool in MESSAGE_TOOLS or task_start or tool == "trisession_claim_task":
                    verified = self.read_committed_business_receipt(
                        server, request_id=request_id, connection_id=connection_id,
                        connection_proof=connection_proof, generation=generation, task_id=task,
                        attempt=attempt, host_call_id=call_id, tool=tool, args_sha=sha,
                    )
                    if not verified:
                        raise denied("approval_receipt_unverified", "已消费证明无法读回")
                return self.committed(request_id, stored, verified)
            if previous is None:
                return {"ok": True, "requestId": request_id, "state": "expired"}
        if tool in WRITE_TOOLS:
            live = server.service.attempt(task, role, attempt) if attempt > 0 else None
            runtime = server.service._manual_runtime_for(server.endpoint_id)
            if runtime is not None:
                eligible = server._protected_manual and runtime.matches_attempt(server, binding, live, tool)
            elif (headless
                  and server.endpoint_id == server.endpoint.get("hostType")
                  and server.endpoint_id in getattr(server.service, "_headless_runner_roles", ())):
                expected_state = "manual_awaiting_claim" if tool == "trisession_claim_task" else "claimed"
                meta = json.loads(live.get("worktree_json") or "{}") if live is not None else {}
                eligible = (
                    live is not None
                    and live.get("state") == expected_state
                    and meta.get("dispatch_mode") == "manual_wake"
                    and meta.get("execution_origin") == "headless_cli"
                    and server.service._same_attempt_target(live, binding)
                )
            else:
                states = ("delivered", "handed_back")
                if server.endpoint.get("hostType") == "opencode" and tool == "trisession_submit_result":
                    states = ("claimed", "handed_back")
                eligible = (live is not None and server.service._native_mcp_dispatch(live, binding)
                            and live["state"] in states)
            if (not eligible
                    or not server.service._plan_confirmed(task)):
                raise denied("approval_dispatch_required", "等待原会话的宿主派工读回与已确认计划")
            if tool == "trisession_submit_result":
                claim = server.service._attempt_receipt(task, role, attempt, "claim", "accepted")
                if (not server.service._claim_matches(claim, task, live, server.endpoint, binding)
                        or claim["receipt_id"] != args.get("claimReceiptId")):
                    raise denied("approval_claim_required", "交回须匹配当前尝试的有效领取回执")
        if previous is not None:
            self.require_registration(server, previous)
            if previous.card["argsSha"] != sha or previous.tool != tool or previous.scope != scope:
                raise denied("approval_call_changed", "同一调用编号的审批材料已经改变")
            previous.last_seen = time.time()
            return self._proof_response(previous)
        if len(self.intents) >= MAX_INTENTS:
            raise denied("approval_queue_full", "待审批队列已满")
        now = time.time()
        card = {
            "requestId": request_id, "endpoint": server.endpoint_id,
            "host": server.endpoint["host"], "sessionDigest": server.expected_conv_digest,
            "tool": tool, "taskId": task, "attempt": attempt, "bindingGeneration": generation,
            "argsSha": sha, "artifacts": artifact_summary(server, tool, args),
            "runNo": args.get("runNo", 1) if tool == "trisession_submit_result" else None,
            "claimReceiptId": args.get("claimReceiptId", ""),
            "expiresAt": now + PENDING_SECONDS,
        }
        if hook_evidence == "registered" and (server.endpoint.get("hostType") in ("kimiwork", "kimicode") or getattr(server, "_protected_manual", False)):
            card["hostCompletion"] = "not_verified"
        card["displayedDigest"] = digest(card)
        intent = Intent(request_id, call_id, server, connection_id, connection_proof,
                        tool, args, role, scope, card, now + PENDING_SECONDS, now, self.registration(server))
        if task_start:
            from .shared_task_start import require_policy
            with server.service.store.connect() as conn:
                mode = require_policy(conn, server.service, task, role, tool, attempt)
                if conn.execute("SELECT 1 FROM task_policy_uses WHERE task_id=? AND role=? AND tool=?",
                                (task, role, tool)).fetchone():
                    raise denied("task_preauthorization_spent", "同一分支已消费该动作的预授权")
            policy = (mode != "strict" and (not manual or headless or hook_evidence == "host_completed"
                                           or (mode in ("auto", "turbo") and hook_evidence == "registered")))
            intent.task_start_authorized = True
            if policy:
                intent.policy_preauthorized = True
                intent.state = "approved"
        self.intents[request_id] = intent
        if policy and not manual and not headless:
            self.issue(intent)
        elif (tool in MESSAGE_TOOLS and getattr(server, "_protected_manual", False)
                and hook_evidence == "registered"):
            pass  # Existing timeout exception requires a real human decision.
        elif tool in MESSAGE_TOOLS and getattr(server, "_protected_manual", False):
            # The host intent must be durably linked before the proof exists.
            intent.state = "approved"
        elif tool in READ_TOOLS | MESSAGE_TOOLS:
            self.issue(intent)
        return self._proof_response(intent)

    @staticmethod
    def connection(server: Any, connection_id: str, connection_proof: str, generation: str) -> None:
        if str(connection_id or "").startswith("headless-") and not getattr(server, "_protected_headless", False):
            raise denied("mcp_connection_untrusted", "无头托管连接仅限协调器内部使用")
        with closing(sqlite3.connect(server.proof_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            server._verify_trusted_connection(
                conn, eff_conn=connection_id, expected_gen=generation, now=time.time(),
                connection_proof=connection_proof,
            )

    @staticmethod
    def registration(server: Any) -> tuple[str, str, int, int]:
        path = server.proof_db.resolve()
        stat = path.stat()
        return digest(server.endpoint), str(path), stat.st_dev, stat.st_ino

    def require_registration(self, server: Any, intent: Intent) -> None:
        if self.registration(server) != intent.registration:
            raise denied("approval_registration_changed", "已登记端点或证明库物理身份发生变化")

    @staticmethod
    def stored_proof(server: Any, request_id: str, connection_id: str, generation: str):
        with closing(sqlite3.connect(server.proof_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute(
                "SELECT task_id,attempt_no,approval_receipt_id,tool_name,args_sha,used,host_call_id FROM proofs "
                "WHERE approval_request_id=? AND connection_id=? AND binding_generation=? AND conv_digest=?",
                (request_id, connection_id, generation, server.expected_conv_digest),
            ).fetchone()

    @staticmethod
    def committed(request_id: str, row: Any, verified: dict[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(verified, dict) and row[3] == "trisession_claim_task":
            decision = str(verified.get("decision") or "executed")
            if decision == "historical":
                return {"ok": True, "requestId": request_id, "state": "historical",
                        "decision": "historical", "readOnly": True,
                        "taskId": row[0], "attempt": row[1], "receiptId": "",
                        "historicalReceiptId": row[2] or "", "tool": row[3]}
            if decision in ("activation_pending", "needs_verification"):
                return {"ok": True, "requestId": request_id, "state": "needs_verification",
                        "decision": decision, "readOnly": True,
                        "taskId": row[0], "attempt": row[1], "receiptId": "", "tool": row[3]}
            return {"ok": True, "requestId": request_id, "state": "committed",
                    "decision": "executed", "taskId": row[0], "attempt": row[1],
                    "receiptId": row[2] or "", "tool": row[3]}
        return {"ok": True, "requestId": request_id, "state": "committed",
                "taskId": row[0], "attempt": row[1], "receiptId": row[2] or "", "tool": row[3]}

    @staticmethod
    def read_committed_business_receipt(
        server: Any, *, request_id: str, connection_id: str, connection_proof: str,
        generation: str, task_id: str, attempt: int, host_call_id: str,
        tool: str, args_sha: str,
    ) -> dict[str, Any] | None:
        """Read exactly one used proof and its accepted receipt in one read-only snapshot."""
        service = server.service
        if type(attempt) is not int or attempt < 1 or tool not in WRITE_TOOLS | MESSAGE_TOOLS:
            raise denied("approval_receipt_scope", "回执查询范围无效")
        binding = service._mcp_binding(server.endpoint)
        if str(binding["generation"]) != generation:
            raise denied("approval_receipt_scope", "绑定代次已变化")
        session_key = str(server.endpoint["sessionKey"])
        ledger_uri = service.store.db_path.resolve().as_uri() + "?mode=ro"
        proof_uri = server.proof_db.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(ledger_uri, uri=True, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("ATTACH DATABASE ? AS call_proofs", (proof_uri,))
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            service._assert_binding_active_in_tx(conn, session_key, generation)
            server._verify_trusted_connection(
                conn, eff_conn=connection_id, expected_gen=generation, now=time.time(),
                connection_proof=connection_proof, attached=True,
            )
            current = conn.execute(
                "SELECT role FROM branches WHERE task_id=? AND session_key=? AND current_attempt=?",
                (task_id, session_key, str(attempt)),
            ).fetchall()
            if len(current) != 1:
                raise denied("approval_receipt_scope", "任务不属于当前绑定尝试")
            args = (request_id, connection_id, generation, server.expected_conv_digest,
                    host_call_id, task_id, attempt, tool, args_sha)
            proof = conn.execute(
                "SELECT approval_receipt_id,approval_mode FROM call_proofs.proofs WHERE approval_request_id=? "
                "AND connection_id=? AND binding_generation=? AND conv_digest=? AND host_call_id=? "
                "AND task_id=? AND attempt_no=? AND tool_name=? AND args_sha=? "
                "AND approval_mode IN (?,?) AND used=1",
                (*args, "hook_message" if tool in MESSAGE_TOOLS else "human_confirmed",
                 "human_confirmed_message" if tool in MESSAGE_TOOLS else "policy_preauthorized"),
            ).fetchall()
            if not proof:
                return None
            if tool in MESSAGE_TOOLS:
                if len(proof) != 1 or not proof[0][0]:
                    raise denied("approval_receipt_unverified", "消息证明缺少唯一回执")
                msg = conn.execute(
                    "SELECT from_role,to_role,from_scope,to_scope,state FROM messages "
                    "WHERE msg_id=? AND task_id=?", (proof[0][0], task_id),
                ).fetchone()
                if not msg or msg[0] != current[0][0] or msg[4] != "delivered":
                    raise denied("approval_receipt_unverified", "消息没有唯一有效的发送回执")
                from .core import canonical
                sender = service._message_scope(task_id, service.branch(task_id, msg[0]))
                recipient = service._message_scope(task_id, service.branch(task_id, msg[1]))
                if (not sender or not recipient or msg[2] != canonical(sender) or msg[3] != canonical(recipient)):
                    raise denied("approval_receipt_scope", "消息参与方的当前绑定已变化")
                return {"request_id": request_id, "task_id": task_id, "attempt_id": attempt,
                        "endpoint": server.endpoint_id, "session_digest": server.expected_conv_digest,
                        "binding_generation": generation, "tool_name": tool, "host_call_id": host_call_id,
                        "args_sha256": args_sha, "receipt_id": proof[0][0], "decision": "executed"}
            kind = "claim" if tool == "trisession_claim_task" else "handback"
            if len(proof) != 1 or not proof[0][0]:
                raise denied("approval_receipt_unverified", "已消费审批缺少唯一业务回执")
            from .shared_task_start import has_policy, require_use
            if proof[0][1] == "policy_preauthorized" or has_policy(conn, task_id):
                require_use(conn, service, task_id, current[0][0], tool, attempt, request_id, proof[0][1])
            receipt = conn.execute(
                "SELECT r.receipt_id,r.refs,r.content_sha256,a.worktree_json,a.state,a.write_state "
                "FROM receipts r JOIN attempts a ON a.task_id=r.task_id AND a.role=r.role "
                "AND a.attempt_no=r.attempt_no WHERE r.receipt_id=? AND r.task_id=? AND r.role=? "
                "AND r.attempt_no=? AND r.kind=? AND r.state='accepted' AND a.binding_generation=? "
                "AND a.target_host=? AND a.target_session_id=?",
                (proof[0][0], task_id, current[0][0], str(attempt), kind, generation,
                 binding["host"], binding["session_id"]),
            ).fetchone()
            if receipt is None:
                raise denied("approval_receipt_unverified", "已消费审批的业务回执未核实")
            result = {"request_id": request_id, "task_id": task_id, "attempt_id": attempt,
                      "endpoint": server.endpoint_id, "session_digest": server.expected_conv_digest,
                      "binding_generation": generation, "tool_name": tool, "host_call_id": host_call_id,
                      "args_sha256": args_sha, "receipt_id": receipt["receipt_id"], "decision": "executed"}
            try:
                refs = json.loads(receipt["refs"])
                meta = json.loads(receipt["worktree_json"] or "{}")
                if not isinstance(refs, dict) or not isinstance(meta, dict):
                    raise ValueError("invalid receipt metadata")
            except (TypeError, ValueError):
                raise denied("approval_receipt_unverified", "账本回执格式无效") from None
            if kind == "claim":
                expected = service._mcp_claim_receipt(
                    task_id, current[0], server.endpoint, binding, attempt, receipt["receipt_id"],
                )
                if json.loads(expected["refs"]) != refs:
                    raise denied("approval_receipt_unverified", "领取回执与冻结会话范围不一致")
            elif meta:
                if (refs.get("worktree") != meta
                        or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", str(meta.get("commit", "")))
                        or not re.fullmatch(r"[0-9a-f]{64}", str(receipt["content_sha256"] or ""))):
                    raise denied("approval_receipt_unverified", "交回固定提交或内容摘要与账本不一致")
                result.update(commit_sha=meta["commit"], content_sha256=receipt["content_sha256"])
            if not meta and (server.endpoint.get("hostType") in ("kimiwork", "kimicode") or getattr(server, "_protected_manual", False)):
                raise denied("approval_receipt_unverified", "业务回执缺少独立工作树关联")
            if kind == "claim":
                # Current claimability/readiness is separated from historical receipts
                # and requires verifying live attempt state and active NTFS ACLs.
                handback = conn.execute(
                    "SELECT receipt_id FROM receipts WHERE task_id=? AND role=? AND attempt_no=? AND kind='handback' AND state='accepted'",
                    (task_id, current[0]["role"], str(attempt)),
                ).fetchone()
                state_pair = (receipt["state"], receipt["write_state"])
                if handback is not None or receipt["state"] == "handed_back":
                    result["decision"] = "historical"
                    result["readOnly"] = True
                elif receipt["state"] == "claim_activating":
                    result["decision"] = "activation_pending"
                    result["readOnly"] = True
                elif receipt["state"] in ("needs_verification", "needs-verification") or receipt["write_state"] == "unknown":
                    result["decision"] = "needs_verification"
                    result["readOnly"] = True
                elif meta.get("dispatch_mode") == "manual_wake":
                    if state_pair != ("claimed", "writing"):
                        result["decision"] = "needs_verification"
                        result["readOnly"] = True
                elif receipt["state"] not in ("delivered", "claimed"):
                    result["decision"] = "needs_verification"
                    result["readOnly"] = True
                if result["decision"] == "executed" and meta and service.source == "real":
                    live_attempt = conn.execute(
                        "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
                        (task_id, current[0]["role"], str(attempt)),
                    ).fetchone()
                    if live_attempt is None:
                        result["decision"] = "needs_verification"
                        result["readOnly"] = True
                    else:
                        try:
                            attempt_dict = dict(live_attempt)
                            root, acl, frozen = service._manual_worktree_acl(attempt_dict)
                            service._worktree_validate(attempt_dict)
                            service._assert_isolated_lock(attempt_dict, conn)
                            acl.verify(root, writable=True, expected_root=frozen)
                        except (DomainError, PermissionError, OSError, ValueError):
                            result["decision"] = "needs_verification"
                            result["readOnly"] = True
            return result

    def status(self, server: Any, *, request_id: str, connection_id: str,
               connection_proof: str, cancel: bool = False) -> dict[str, Any]:
        self.prune()
        intent = self.intents.get(request_id)
        binding = server.service._mcp_binding(server.endpoint)
        generation = str(binding["generation"])
        self.connection(server, connection_id, connection_proof, generation)
        # A committed receipt can be read without replaying the tool, including after restart.
        row = self.stored_proof(server, request_id, connection_id, generation)
        if row and row[5]:
            verified = None
            if (row[3] in MESSAGE_TOOLS or row[3] == "trisession_claim_task" or
                    (row[3] in WRITE_TOOLS and getattr(server.service, "_production_task_preauth", False) is True)):
                verified = self.read_committed_business_receipt(
                    server, request_id=request_id, connection_id=connection_id,
                    connection_proof=connection_proof, generation=generation, task_id=row[0],
                    attempt=row[1], host_call_id=row[6], tool=row[3], args_sha=row[4],
                )
                if not verified:
                    raise denied("approval_receipt_unverified", "已消费证明无法读回")
            return self.committed(request_id, row, verified)
        if (intent is None or intent.server.endpoint_id != server.endpoint_id
                or intent.connection_id != connection_id or generation != intent.card["bindingGeneration"]):
            raise denied("approval_request_unknown", "找不到与本端点连接匹配的审批")
        self.require_registration(server, intent)
        intent.last_seen = time.time()
        if cancel and intent.state in ("pending", "approved", "issued"):
            intent.state = "cancelled"
        elif not cancel and intent.state == "approved":
            self.issue(intent)
        return self._proof_response(intent)

    def pending(self) -> dict[str, Any]:
        self.prune()
        return {"ok": True, "requests": [i.card for i in self.intents.values() if i.state == "pending"]}

    def decide(self, request_id: str, displayed_digest: str, decision: str, *, server: Any = None) -> dict[str, Any]:
        self.prune()
        intent = self.intents.get(request_id)
        if intent is None or intent.card["displayedDigest"] != displayed_digest:
            raise denied("approval_card_stale", "审批卡已失效或显示摘要不符")
        if decision == "status":
            return intent.response()
        if decision not in ("approve", "reject"):
            raise denied("approval_bad_decision", "审批决定无效")
        if intent.state == "pending":
            if decision == "reject":
                intent.state = "rejected"
            else:
                self.require_registration(server, intent)
                with intent.server.service.store.connect() as conn:
                    self.assert_snapshot(conn, intent)
                self.connection(intent.server, intent.connection_id, intent.connection_proof,
                                intent.card["bindingGeneration"])
                # Issue only when the original guarded call comes back to collect.
                intent.human_confirmed = True
                intent.state = "approved"
        return intent.response()

    def assert_snapshot(self, conn: sqlite3.Connection, intent: Intent) -> None:
        service, card = intent.server.service, intent.card
        service._assert_binding_active_in_tx(
            conn, str(intent.server.endpoint["sessionKey"]), card["bindingGeneration"],
        )
        if snapshot(conn, card["taskId"], intent.role) != (intent.scope, card["attempt"]):
            raise denied("approval_scope_changed", "任务、尝试、计划或写锁在审批后发生变化")
        self.assert_artifacts(intent)

    @contextmanager
    def hold_artifacts(self, intent: Intent):
        """Keep approved file bytes stable until the ledger transaction returns."""
        import ctypes
        from ctypes import wintypes
        from pathlib import Path

        paths = {Path(item["path"]).resolve() for item in artifact_items(intent.tool, intent.args)}
        if not paths:
            yield
            return
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handles = []
        try:
            for path in sorted(paths):
                # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING. Reject writers and deletes.
                handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x80, None)
                if not handle or handle == ctypes.c_void_p(-1).value:
                    raise denied("approval_artifact_busy", "无法持有工件的只读共享句柄")
                handles.append(handle)
            self.assert_artifacts(intent)
            yield
        finally:
            for handle in handles:
                kernel.CloseHandle(handle)

    @staticmethod
    def assert_artifacts(intent: Intent) -> None:
        if artifact_summary(intent.server, intent.tool, intent.args) != intent.card["artifacts"]:
            raise denied("approval_artifact_changed", "工件与批准卡显示的摘要不同")

    def issue(self, intent: Intent) -> None:
        server, card = intent.server, intent.card
        if (intent.tool in WRITE_TOOLS and (intent.state != "approved"
                or (intent.policy_preauthorized and intent.human_confirmed)
                or (intent.task_start_authorized and not (intent.policy_preauthorized or intent.human_confirmed)))):
            raise denied("approval_decision_required", "尚未确认该操作的授权")
        if intent.tool in MESSAGE_TOOLS and getattr(server, "_protected_manual", False):
            if intent.state != "approved" or (card.get("hostCompletion") == "not_verified" and not intent.human_confirmed):
                raise denied("approval_decision_required", "宿主完成状态未确认，消息须经人工批准")
        proof_db, ledger = server.proof_db.resolve(), server.service.store.db_path.resolve()
        if proof_db.stat().st_dev != ledger.stat().st_dev or proof_db.samefile(ledger):
            raise denied("proof_store_invalid", "证明库必须是与账本同卷的独立文件")
        nonce = secrets.token_urlsafe(32)
        with self._durable_link(intent), server.service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ATTACH DATABASE ? AS call_proofs", (proof_db.as_uri() + "?mode=rw",))
            if (conn.execute("PRAGMA call_proofs.journal_mode").fetchone()[0] != "delete"
                or int(conn.execute("PRAGMA call_proofs.synchronous").fetchone()[0]) < 2):
                raise denied("proof_store_invalid", "证明库必须使用 DELETE 日志")
            conn.execute("UPDATE call_proofs.proofs SET used=used WHERE 0")
            self.assert_snapshot(conn, intent)
            if intent.task_start_authorized:
                from .shared_task_start import require_policy
                require_policy(conn, server.service, card["taskId"], intent.role, intent.tool, card["attempt"])
            now = time.time()
            if now >= intent.deadline:
                raise denied("approval_expired", "审批已超时")
            server._verify_trusted_connection(
                conn, eff_conn=intent.connection_id, expected_gen=card["bindingGeneration"], now=now,
                connection_proof=intent.connection_proof, attached=True,
            )
            expires = now + PROOF_SECONDS
            conn.execute(
                "INSERT INTO call_proofs.proofs (nonce, conv_digest, tool_name, args_sha, issued_at, "
                "expires_at, used, connection_id, binding_generation, task_id, attempt_no, used_at, "
                "approval_mode, approval_request_id, host_call_id) VALUES (?,?,?,?,?,?,0,?,?,?,?,NULL,?,?,?)",
                (nonce, card["sessionDigest"], intent.tool, card["argsSha"], now, expires,
                 intent.connection_id, card["bindingGeneration"], card["taskId"], card["attempt"],
                 intent.approval_mode(),
                 intent.request_id, intent.call_id),
            )
            conn.execute("COMMIT")
        intent.nonce, intent.proof_expires, intent.state = nonce, expires, "issued"

    @staticmethod
    @contextmanager
    def _durable_link(intent: Intent):
        protected_manual = getattr(intent.server, "_protected_manual", False)
        protected_headless = getattr(intent.server, "_protected_headless", False) is True
        guarded_tool = intent.tool in WRITE_TOOLS or (intent.tool in MESSAGE_TOOLS and protected_manual)
        guard = intent.durable_link_guard if guarded_tool else None
        if guard is None:
            if guarded_tool and (
                intent.server.endpoint.get("hostType") in ("kimiwork", "kimicode")
                or protected_manual
                or protected_headless
            ):
                raise denied("approval_link_required", "原会话审批必须先持久关联原意图")
            yield
            return
        with ExitStack() as stack:
            try:
                stack.enter_context(guard(intent))
            except (OSError, sqlite3.Error, TypeError, ValueError):
                raise denied("approval_link_required", "原审批与意图的持久关联未核实") from None
            yield

    def _proof_response(self, intent: Intent) -> dict[str, Any]:
        if intent.state == "issued":
            with self._durable_link(intent):
                return intent.response(reveal_proof=True)
        return intent.response()

    def require_proof(self, request_id: str, nonce: str, connection_id: str, tool: str,
                      args_sha: str, server: Any) -> Intent:
        self.prune()
        intent = self.intents.get(request_id)
        if (intent is None or intent.state != "issued" or intent.nonce != nonce
                or intent.connection_id != connection_id or intent.tool != tool
                or intent.card["argsSha"] != args_sha or intent.server.endpoint_id != server.endpoint_id):
            raise denied("approval_proof_required", "需要本次有效审批请求和对应的精确凭证")
        self.require_registration(server, intent)
        with self._durable_link(intent):
            return intent

def register_connection(server: Any, *, connection_id: str, credential_sha: str,
                        _shared_preflight: bool = False, _after_insert: Any = None,
                        _production_startup: bool = False) -> dict[str, Any]:
    """Register once from the administrator-only coordinator method."""
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", connection_id)
            or not re.fullmatch(r"[0-9a-f]{64}", credential_sha)):
        raise denied("approval_connection_invalid", "连接登记须指定标识与凭证 SHA-256")
    service = server.service
    if _production_startup:
        endpoint = server.endpoint
        binding = service.binding(server.endpoint_id) or {}
        if (getattr(service, "_production_mode", False) is not True or service.source != "real"
                or not service._coordinator_service or _shared_preflight or _after_insert
                or server.endpoint_id not in ("dsh", "opencode") or endpoint.get("hostType") != server.endpoint_id
                or endpoint.get("sessionKey") != server.endpoint_id or binding.get("revoked_at")
                or binding.get("transport") != "mcp-claim" or not binding.get("generation")
                or any(not binding.get(k) or binding[k] != endpoint.get(ek)
                       for k, ek in (("host", "host"), ("session_id", "sessionId"),
                                     ("account", "account"), ("workspace", "workspace")))):
            raise denied("approval_connection_invalid", "常驻连接登记与受保护安装不符")
    elif _shared_preflight:
        endpoint = server.endpoint
        binding = service.binding('opencode') or {}
        if (not getattr(service, '_shared_ledger_test', False) or service.source != 'real'
                or server.endpoint_id != 'opencode' or endpoint.get('hostType') != 'opencode'
                or endpoint.get('sessionKey') != 'opencode' or not service._opencode_matches(binding)
                or str(binding.get('verified') or '') != '0' or binding.get('revoked_at')
                or any(not binding.get(k) or binding.get(k) != endpoint.get(ek)
                       for k, ek in (('host', 'host'), ('session_id', 'sessionId'),
                                     ('account', 'account'), ('workspace', 'workspace')))
                or service.store.rows('attempts', role='opencode')
                or any(int(b.get('current_attempt') or 0) for b in service.store.rows('branches', session_key='opencode'))):
            raise denied('mcp_binding_unverified', '预登记只允许未使用的固定共享端点')
    else:
        binding = service._mcp_binding(server.endpoint)
    proof_db, ledger = server.proof_db.resolve(), service.store.db_path.resolve()
    if proof_db.stat().st_dev != ledger.stat().st_dev or proof_db.samefile(ledger):
        raise denied("proof_store_invalid", "证明库必须是与账本同卷的独立文件")
    generation = str(binding["generation"])
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ATTACH DATABASE ? AS call_proofs", (proof_db.as_uri() + "?mode=rw",))
        if (conn.execute("PRAGMA call_proofs.journal_mode").fetchone()[0] != "delete"
                or int(conn.execute("PRAGMA call_proofs.synchronous").fetchone()[0]) < 2):
            raise denied("proof_store_invalid", "证明库必须使用 DELETE 日志")
        if _production_startup:
            row = conn.execute("SELECT generation,revoked_at FROM bindings WHERE role=?",
                               (server.endpoint_id,)).fetchone()
            if not row or str(row[0]) != generation or row[1]:
                raise denied("mcp_binding_unverified", "常驻登记期间绑定发生变化")
        elif _shared_preflight:
            row = conn.execute('SELECT revoked_at,verified,generation,transport FROM bindings WHERE role=?',
                               ('opencode',)).fetchone()
            if not row or (str(row[0] or ''), str(row[1] or ''), str(row[2] or ''), row[3]) != ('', '0', generation, 'mcp-claim'):
                raise denied('mcp_binding_unverified', '预登记期间绑定状态发生变化')
        else:
            service._assert_binding_active_in_tx(conn, server.endpoint["sessionKey"], generation)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS call_proofs.proofs (nonce TEXT PRIMARY KEY, "
            "conv_digest TEXT NOT NULL, tool_name TEXT NOT NULL, args_sha TEXT NOT NULL, "
            "issued_at REAL NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0, "
            "connection_id TEXT NOT NULL, binding_generation TEXT NOT NULL, task_id TEXT NOT NULL, "
            "attempt_no INTEGER NOT NULL, used_at REAL, approval_mode TEXT, "
            "approval_request_id TEXT, host_call_id TEXT, approval_receipt_id TEXT)"
        )
        columns = {row[1] for row in conn.execute("PRAGMA call_proofs.table_info(proofs)")}
        for field in ("approval_mode", "approval_request_id", "host_call_id", "approval_receipt_id"):
            if field not in columns:
                conn.execute(f"ALTER TABLE call_proofs.proofs ADD COLUMN {field} TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS call_proofs.approval_request_unique "
            "ON proofs (approval_request_id) WHERE approval_request_id IS NOT NULL"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS call_proofs.trusted_connections (connection_id TEXT PRIMARY KEY,"
            "endpoint_id TEXT NOT NULL, conv_digest TEXT NOT NULL, client_sid TEXT NOT NULL, "
            "binding_generation TEXT NOT NULL, revoked_at TEXT NOT NULL, expires_at REAL NOT NULL, "
            "credential_sha256 TEXT NOT NULL)"
        )
        if _shared_preflight and (conn.execute('SELECT 1 FROM call_proofs.proofs LIMIT 1').fetchone()
                                  or conn.execute('SELECT 1 FROM call_proofs.trusted_connections LIMIT 1').fetchone()):
            raise denied('proof_store_invalid', '共享预登记需要全新空证明库')
        identity = (server.endpoint_id, server.expected_conv_digest,
                    server.endpoint["allowedClientSids"][0], generation, "", credential_sha)
        persistent = getattr(service, "_production_mode", False) is True
        if _production_startup:
            row = conn.execute(
                "SELECT endpoint_id,conv_digest,client_sid,binding_generation,revoked_at,credential_sha256 "
                "FROM call_proofs.trusted_connections WHERE connection_id=?", (connection_id,)).fetchone()
            if row is not None:
                if tuple(row) != identity:
                    raise denied("approval_connection_invalid", "持久连接与保护记录不符或已撤销")
                conn.execute("COMMIT")
                return {"ok": True, "connectionId": connection_id, "bindingGeneration": generation}
        try:
            conn.execute(
                "INSERT INTO call_proofs.trusted_connections (connection_id,endpoint_id,conv_digest,client_sid,"
                "binding_generation,revoked_at,expires_at,credential_sha256) VALUES (?,?,?,?,?,?,?,?)",
                (connection_id, *identity[:-1], 253402300799.0 if persistent else time.time() + 3600, credential_sha),
            )
        except sqlite3.IntegrityError as exc:
            raise denied("approval_connection_exists", "连接编号已登记，必须使用新编号") from exc
        if _after_insert is not None:
            if (not getattr(service, '_shared_ledger_test', False) or not callable(_after_insert)):
                raise denied('approval_connection_invalid', '连接登记事务回调无效')
            _after_insert(conn)
        conn.execute("COMMIT")
    return {"ok": True, "connectionId": connection_id, "bindingGeneration": generation}
