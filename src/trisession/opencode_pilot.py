"""Protected coordinator side of OpenCode's one-shot native wake."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from .adapters import HostBridgeAdapter
from .approval import ApprovalQueue
from .core import TERMINAL_TASK_STATES, DomainError, EXIT_BLOCKED, canonical, parse_timestamp, utcnow
from .mcp_server import EndpointError


OPERATIONS = {
    "opencode_health": {"running"},
    "opencode_take_wake": {"baseline"},
    "opencode_complete_wake": {"record"},
}


def idle_confirmed(service, binding) -> bool:
    health = service._opencode_health
    return bool(health and health[0] == binding["session_id"] and health[1] == binding["generation"]
                and health[2] is False and time.monotonic() - health[3] < 4)


def _pending(service, task, attempt, binding, state):
    role, number = attempt["role"], int(attempt["attempt_no"])
    branch = service.branch(task["task_id"], role)
    if (branch["harness"] != "opencode" or branch["session_key"] != "opencode"
            or str(branch["current_attempt"]) != str(number) or attempt["state"] != state
            or service.branch_pause_reason(branch) or service._cancel_locked(task)
            or task["status"] in (*TERMINAL_TASK_STATES, "cancel_requested")
            or not service._plan_confirmed(task["task_id"])
            or json.loads(attempt.get("worktree_json") or "{}").get("dispatch_mode") != "opencode_native"):
        raise DomainError("opencode_wake_stale", "OpenCode 冻结派工已失效", exit_code=EXIT_BLOCKED)
    service._worktree_validate(attempt, at_base=True)
    service._assert_isolated_lock(attempt)
    root, acl, frozen = service._manual_worktree_acl(attempt)
    acl.verify(root, writable=False, expected_root=frozen)
    identity = service._delivery_destination_guard(
        task["task_id"], role, number, binding, attempt["target_host"], attempt["target_session_id"],
    )

    def guard(conn):
        identity(conn)
        row = conn.execute(
            "SELECT a.state,a.native_delivery_json,b.pause_state,t.status,t.cancel_state "
            "FROM attempts a JOIN branches b ON b.task_id=a.task_id AND b.role=a.role "
            "JOIN tasks t ON t.task_id=a.task_id WHERE a.task_id=? AND a.role=? AND a.attempt_no=?",
            (task["task_id"], role, str(number)),
        ).fetchone()
        if (not row or row[0] != state or row[1] != attempt.get("native_delivery_json")
                or row[2] not in (None, "", "none") or row[3] in (*TERMINAL_TASK_STATES, "cancel_requested")
                or row[4] not in (None, "", "none")):
            raise DomainError("opencode_wake_stale", "OpenCode 冻结派工已变化", exit_code=EXIT_BLOCKED)
        service._assert_frozen_workspace_identity(attempt, attempt["target_workspace"])
        service._assert_isolated_lock(attempt, conn)

    return branch, guard


def _envelope(attempt, binding):
    return {
        "delivery_id": attempt["delivery_id"], "dispatch_id": attempt["dispatch_id"],
        "task_id": attempt["task_id"], "attempt_no": int(attempt["attempt_no"]),
        "host": binding["host"], "session_id": binding["session_id"], "account": binding["account"],
        "workspace": binding["workspace"], "execution_workspace": attempt["target_workspace"],
    }


def _take(service, binding, baseline):
    if type(baseline) is not int or not 0 <= baseline < 2**53:
        return {"ok": False, "code": "opencode_baseline_invalid"}
    if not idle_confirmed(service, binding):
        return {"ok": True, "wake": None}
    ready = [a for a in service.store.rows("attempts", state="delivering")
             if not a.get("native_delivery_json") and service._same_attempt_target(a, binding)
             and json.loads(a.get("worktree_json") or "{}").get("dispatch_mode") == "opencode_native"]
    if len(ready) != 1:
        return {"ok": True, "wake": None}
    attempt = ready[0]
    task = service.task(attempt["task_id"])
    _, guard = _pending(service, task, attempt, binding, "delivering")
    text = "\n".join((task["title"], task["scope"], "确认送达后调用 trisession_claim_task 领取任务。"
                      "使用领取后返回的独立工作树，等待人工审批。", "任务 " + task["task_id"]))
    lease = {"state": "issued", "baseline_seq": baseline,
             "command_sha256": hashlib.sha256(text.encode()).hexdigest()}
    row = dict(attempt, native_delivery_json=canonical(lease), state="unknown", updated_at=utcnow(),
               detail="唤醒指令已领取，只允许原投递读回")
    branch = service._branch_put(task["task_id"], attempt["role"], status="blocked",
                                 blocker="等待原会话送达读回")
    service._record("opencode.wake_issued", rows={"attempts": row, "branches": branch},
                    task_id=task["task_id"], role=attempt["role"], actor="opencode",
                    extra_tx=guard, consume_proof=False)
    service._opencode_health = None
    return {"ok": True, "wake": {"frozen": _envelope(attempt, binding), "text": text,
                                  "baseline": baseline, "command_sha256": lease["command_sha256"]}}


def _complete(service, binding, record):
    identifier = record.get("delivery_id") if isinstance(record, dict) else None
    if not isinstance(identifier, str) or not re.fullmatch(r"DEL-[a-f0-9]{24}", identifier):
        return {"ok": False, "code": "opencode_delivery_unverified"}
    attempts = service.store.rows("attempts", delivery_id=identifier)
    if len(attempts) != 1:
        return {"ok": False, "code": "opencode_delivery_unverified"}
    attempt = attempts[0]
    task = service.task(attempt["task_id"])
    lease = json.loads(attempt.get("native_delivery_json") or "{}")
    proof_sha = hashlib.sha256(canonical(record).encode()).hexdigest()
    if (lease.get("state") == "verified" and lease.get("proof_sha256") == proof_sha
            and service._same_attempt_target(attempt, binding)):
        return {"ok": True, "state": "verified"}
    _, guard = _pending(service, task, attempt, binding, "unknown")
    receipt, native = record.get("receipt"), record.get("native")
    coverage = native.get("coverage") if isinstance(native, dict) else None
    envelope = _envelope(attempt, binding)
    if (lease.get("state") != "issued" or not isinstance(receipt, dict) or not isinstance(coverage, dict)
            or not service._same_attempt_target(attempt, binding)
            or receipt.get("execution_workspace") != envelope["execution_workspace"]
            or receipt.get("command_sha256") != lease.get("command_sha256")
            or coverage.get("baseline_seq") != lease.get("baseline_seq")
            or HostBridgeAdapter._normalize_opencode_dispatch(envelope, record)["state"] != "delivered"):
        return {"ok": False, "code": "opencode_delivery_unverified"}
    proof = {**lease, "state": "verified", "native_message_id": receipt["native_message_id"],
             "observed_seq": coverage["observed_seq"], "proof_sha256": proof_sha}
    row = dict(attempt, native_delivery_json=canonical(proof), state="delivered",
               updated_at=utcnow(), detail="OpenCode 原生送达已确认")
    branch = service._branch_put(task["task_id"], attempt["role"], status="running", blocker="")
    service._record("opencode.wake_verified", rows={"attempts": row, "branches": branch},
                    task_id=task["task_id"], role=attempt["role"], actor="opencode",
                    extra_tx=guard, consume_proof=False)
    return {"ok": True, "state": "verified"}


def handle_wake(service, req, caller):
    op = req["op"]
    common = {"op", "session_id", "host_version", "connection_id", "connection_proof"}
    if set(req) != common | OPERATIONS[op] or any(not isinstance(req[k], str) for k in common):
        return {"ok": False, "code": "opencode_bad_request"}
    try:
        with service.store.lock(), service.op_lock:
            server, _, _, _ = service._load_coordinator_mcp_tool(
                "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": "opencode", "tool_args": {}}, caller,
            )
            candidate = service.binding('opencode') or {}
            production = getattr(service, '_production_mode', False)
            # An idle authenticated callback can refresh a stale installed binding.
            verified_at = parse_timestamp(str(candidate.get('verified_at') or ''))
            renew = (production and str(candidate.get('verified') or '') == '1'
                     and (verified_at is None or verified_at < datetime.now(timezone.utc) - timedelta(hours=12)))
            preflight_health = (op == 'opencode_health' and getattr(service, '_shared_ledger_test', False)
                                and (str(candidate.get('verified') or '') == '0' or (renew and req['running'] is False)))
            if preflight_health:
                if (not service._opencode_matches(candidate) or candidate.get('revoked_at')
                        or req['session_id'] != candidate.get('session_id')
                        or req['host_version'] != candidate.get('host_version')
                        or req['running'] is not False):
                    return {'ok': False, 'code': 'opencode_host_mismatch'}
                ApprovalQueue.connection(server, req['connection_id'], req['connection_proof'],
                                         candidate['generation'])
                service._verify_shared_live_binding('opencode', server.endpoint,
                                                    method='protected-opencode-health-callback')
            binding = service._mcp_binding(server.endpoint)
            if req["session_id"] != binding["session_id"] or req["host_version"] != binding["host_version"]:
                return {"ok": False, "code": "opencode_host_mismatch"}
            ApprovalQueue.connection(server, req["connection_id"], req["connection_proof"], binding["generation"])
            if op == "opencode_health":
                if type(req["running"]) is not bool:
                    return {"ok": False, "code": "opencode_idle_unverified"}
                service._opencode_health = (binding["session_id"], binding["generation"], req["running"], time.monotonic())
                return {"ok": True}
            if op == "opencode_take_wake":
                return _take(service, binding, req["baseline"])
            return _complete(service, binding, req["record"])
    except (DomainError, EndpointError) as exc:
        return {"ok": False, "code": exc.code}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return {"ok": False, "code": "opencode_storage_unverified"}
