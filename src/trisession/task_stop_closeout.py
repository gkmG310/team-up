"""Close a managed task only after the coordinator has verified its write roots."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import time

from .core import TERMINAL_TASK_STATES, DomainError, EXIT_BLOCKED, utcnow


def _unverified(pending_workers=None):
    err = DomainError("cancel_stop_unconfirmed", "仍有执行端未确认停止，任务保留写锁", exit_code=EXIT_BLOCKED)
    if pending_workers:
        err.pending_workers = list(pending_workers)
    return err


def managed_runner_finished(lease):
    from .headless_coordinator import _result_valid

    result = lease.get("result")
    return bool(
        lease.get("state") in ("finished", "failed") and _result_valid(result)
        and not (result["outcome"] == "cli_failed" and not result.get("reasonCode"))
        and not (result["outcome"] == "launch_failed" and result.get("reasonCode") in (None, "spawn_error"))
    )


def failed_before_claim(service, attempt, lease):
    return (lease.get("state") == "failed" and lease.get("result") is None
            and (lease.get("diagnostic") or {}).get("reasonCode") in (
                "headless_claim_unverified", "verify_hook_config_invalid", "verify_hook_timeout",
                "pool_card_retry_requested",
            )
            and not service._attempt_receipt(attempt["task_id"], attempt["role"], int(attempt["attempt_no"]),
                                             "claim", "accepted"))


def runner_interrupted_sealed(lease):
    return bool(
        lease.get("state") == "failed"
        and lease.get("result") is None
        and lease.get("interruptedRecovery") is True
        and (lease.get("diagnostic") or {}).get("reasonCode") in (
            "headless_runner_interrupted",
            "readonly_mount_tampered",
        )
    )


def _safe_pending_reason(exc: BaseException) -> str:
    if isinstance(exc, DomainError):
        code = str(getattr(exc, "code", "") or "")
        if re.fullmatch(r"[a-z0-9_]{1,48}", code):
            return code
    if isinstance(exc, OSError):
        return "worktree_locked"
    return "stop_unverified"


def _quick_stop_readiness(service, attempt, is_summary) -> str | None:
    """Cheap metadata-only precheck (zero NTFS ACL/handle scans) so cancel polling never starves workers."""
    from .headless_coordinator import _lease

    meta = json.loads(attempt.get("worktree_json") or "{}")
    if not meta:
        if is_summary or (attempt["state"] == "failed" and attempt["write_state"] == "not_delivered"):
            return None
        return "stop_unverified"
    ordinary_stopped = (attempt["write_state"] == "stopped" and attempt["stop_state"] == "confirmed"
                        and attempt["children_stop_state"] == "confirmed"
                        and attempt["host_stop_evidence"] and attempt["children_evidence"])
    lease = _lease(attempt)
    if (attempt["state"] == "worktree_reserved" and attempt["write_state"] == "not_delivered"
            and not lease and not attempt.get("target_workspace_real")):
        return None
    unclaimed_manual = (meta.get("dispatch_mode") == "manual_wake" and attempt["state"] == "manual_awaiting_claim"
                        and attempt["write_state"] == "not_delivered" and not lease)
    if meta.get("execution_origin") == "headless_cli":
        if attempt["state"] == "handed_back":
            return None
        if not (ordinary_stopped or unclaimed_manual or managed_runner_finished(lease)
                or failed_before_claim(service, attempt, lease) or runner_interrupted_sealed(lease)):
            return "worker_active" if lease.get("state") == "issued" else "stop_unverified"
    elif not ordinary_stopped and not unclaimed_manual and attempt["state"] != "handed_back":
        return "worker_active"
    return None


def _frozen_stop(service, deployment, attempt, is_summary):
    from .admin_auth import directory_physical_identity
    from .headless_coordinator import _lease, require_completed

    meta = json.loads(attempt.get("worktree_json") or "{}")
    if not meta:
        if is_summary and attempt["target_workspace"] == str(service._shared_codex_summary_root(deployment)):
            service._assert_frozen_workspace_identity(attempt, attempt["target_workspace"])
            return None
        if attempt["state"] == "failed" and attempt["write_state"] == "not_delivered":
            return None
        raise _unverified()
    ordinary_stopped = (attempt["write_state"] == "stopped" and attempt["stop_state"] == "confirmed"
                        and attempt["children_stop_state"] == "confirmed"
                        and attempt["host_stop_evidence"] and attempt["children_evidence"])
    lease = _lease(attempt)
    if (attempt["state"] == "worktree_reserved" and attempt["write_state"] == "not_delivered"
            and not lease and not attempt.get("target_workspace_real")
            and not service._attempt_receipt(attempt["task_id"], attempt["role"], int(attempt["attempt_no"]),
                                             "claim", "accepted")):
        policy, acl = service._worktree_policy(meta, saved=True)
        root = Path(attempt["target_workspace"])
        expected = f"teamup/{attempt['task_id']}/{attempt['role']}/a{attempt['attempt_no']}"
        if (acl is None or root.parent != Path(policy["worktree_parent"])
                or not re.fullmatch(r"[a-f0-9]{32}", root.name) or meta["branch"] != expected):
            raise _unverified()
        if not os.path.lexists(root):
            return None
        info = directory_physical_identity(str(root))
        if not info.get("ok") or info.get("hasReparseAncestor") or Path(info["realPath"]) != root:
            raise _unverified()
        frozen = int(info["device"]), int(info["inode"])
        acl.seal(root, require_no_write_handles=True, expected_root=frozen)
        acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        return root, acl, frozen
    unclaimed_manual = (meta.get("dispatch_mode") == "manual_wake" and attempt["state"] == "manual_awaiting_claim"
                        and attempt["write_state"] == "not_delivered" and not lease
                        and not service._attempt_receipt(attempt["task_id"], attempt["role"], int(attempt["attempt_no"]),
                                                         "claim", "accepted"))
    if meta.get("execution_origin") == "headless_cli":
        if attempt["state"] == "handed_back":
            require_completed(attempt)
        elif (not ordinary_stopped and not (
                unclaimed_manual
                or managed_runner_finished(lease)
                or failed_before_claim(service, attempt, lease)
                or runner_interrupted_sealed(lease)
        )):
            raise _unverified()
    elif not ordinary_stopped and not unclaimed_manual and attempt["state"] != "handed_back":
        raise _unverified()
    root, acl, frozen = service._manual_worktree_acl(attempt)
    acl.seal(root, require_no_write_handles=True, expected_root=frozen)
    acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
    return root, acl, frozen


def close(service, deployment, task_id, card, *, reason, cancelled):
    from .shared_task_start import _has_table, approved_card, card_execution_roles

    with service.store.connect() as conn:
        leaves = [row[0] for row in conn.execute(
            "SELECT r.execution_task_id FROM dispatch_pool_runs r JOIN tasks t ON t.task_id=r.execution_task_id "
            "WHERE r.task_id=?",
            (task_id,),
        )] if "cards" in card["draft"] else []
    tasks = [task_id, *leaves]
    lead = card["draft"].get("leadRole", "codex")
    has_summary = "cards" in card["draft"] or lead not in card_execution_roles(card)
    from .headless_coordinator import _lease, clear_live_progress

    all_items: list[tuple[dict, bool]] = []
    for execution in tasks:
        for attempt in service.store.rows("attempts", task_id=execution):
            all_items.append((attempt, execution == task_id and has_summary and attempt["role"] == lead))

    # Pass 1: cheap metadata/lease check before any NTFS ACL or handle scans.
    pending = []
    for attempt, is_summary in all_items:
        quick_err = _quick_stop_readiness(service, attempt, is_summary)
        if quick_err:
            lease = _lease(attempt)
            pending.append({
                "role": str(attempt.get("role") or ""),
                "attempt": int(attempt.get("attempt_no") or 0),
                "state": str(attempt.get("state") or ""),
                "leaseState": str(lease.get("state") or ""),
                "reason": quick_err,
            })
    if pending:
        raise _unverified(pending[:32])

    # Pass 2: verify/seal NTFS worktree ACLs once all workers are known finished/stopped.
    attempts, checks = [], []
    for attempt, is_summary in all_items:
        try:
            evidence = _frozen_stop(service, deployment, attempt, is_summary)
        except (DomainError, OSError, TypeError, ValueError, KeyError) as exc:
            lease = _lease(attempt)
            pending.append({
                "role": str(attempt.get("role") or ""),
                "attempt": int(attempt.get("attempt_no") or 0),
                "state": str(attempt.get("state") or ""),
                "leaseState": str(lease.get("state") or ""),
                "reason": _safe_pending_reason(exc),
            })
            continue
        if evidence:
            checks.append(evidence)
            root, _, frozen = evidence
            attempt = {**attempt, "target_workspace_real": str(root),
                       "target_workspace_dev": str(frozen[0]), "target_workspace_ino": str(frozen[1])}
        attempts.append({**attempt, "write_state": "closed" if attempt["write_state"] == "closed" else "stopped",
                         **({"state": "stopped"} if attempt["state"] != "handed_back" else {}),
                         "updated_at": utcnow()})
    if pending:
        raise _unverified(pending[:32])
    for attempt, _ in all_items:
        clear_live_progress(service, _lease(attempt).get("run"))

    def commit_guard(conn):
        if approved_card(conn, task_id) != card:
            raise _unverified()
        for root, acl, frozen in checks:
            acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        if _has_table(conn, "final_acceptance_approvals"):
            if _has_table(conn, "approval_decision_history"):
                now = time.time()
                conn.execute(
                    "UPDATE approval_decision_history SET outcome='stale',decided_at=?,sort_ts=max(sort_ts,?) "
                    "WHERE kind='accept' AND request_id IN (SELECT request_id FROM final_acceptance_approvals "
                    "WHERE task_id=? AND state IN ('pending','approved') AND used=0)",
                    (now, now, task_id),
                )
            conn.execute("UPDATE final_acceptance_approvals SET state='stale' WHERE task_id=? "
                         "AND state IN ('pending','approved') AND used=0", (task_id,))

    status = "cancelled" if cancelled else "pool_closed"
    rows = {
        "tasks": [service._task_put(task_id, status=status, blocker=reason,
                                    cancel_state="confirmed" if cancelled else "none",
                                    acceptance_state="cancelled" if cancelled else "failed"),
                  *(service._task_put(execution, status="pool_closed") for execution in leaves)],
        "attempts": attempts,
    }
    # Preserve the existing failed branch diagnostics and handback/review rows.
    if cancelled:
        rows["branches"] = [service._branch_put(task_id, branch["role"], status="cancelled", blocker="已取消")
                            for branch in service.store.rows("branches", task_id=task_id)]
    elif has_summary and service.branch(task_id, lead)["status"] != "reviewed":
        rows["branches"] = service._branch_put(task_id, lead, status="stopped", blocker=reason)
    service._record("task.cancelled" if cancelled else "task.workers_blocked_closed",
                    rows=rows, task_id=task_id, actor=lead, consume_proof=False, before_final_commit=commit_guard)


def all_legacy_workers_blocked(service, task_id, card):
    from .shared_task_start import card_execution_roles

    roles = card_execution_roles(card)
    if not roles:
        return False
    for role in roles:
        branch = service.branch(task_id, role)
        number = int(branch["current_attempt"] or 0)
        attempt = service.store.row("attempts", task_id=task_id, role=role, attempt_no=str(number)) if number else None
        if (branch["status"] != "blocked" or not attempt
                or attempt["state"] not in ("needs_verification", "stopped", "failed")
                or service._attempt_receipt(task_id, role, number, "handback", "accepted")):
            return False
    return True


def cancel(service, deployment, request, session):
    from .lead_router import sanitize_draft_text
    from .readable_diff import redact_secrets_only
    from .shared_task_start import DRAFT_ID, _promote, _verified_card, _record_draft_history, approved_card, ensure_tables
    from .snapshot import _public_ref

    def committed_cancellation(ref):
        response = {"ok": True, "state": "cancelled", "taskRef": ref}
        try:
            deferred = _promote(service, deployment, session)
        except DomainError as exc:
            deferred = exc.code
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            deferred = "task_queue_storage_unavailable"
        if deferred:
            response.update(promoteDeferred=True, promoteError=deferred)
        return response

    ref, reason = request.get("task_ref"), request.get("reason", "")
    if (not {"op", "task_ref"} <= request.keys() <= {"op", "task_ref", "reason"} or not isinstance(ref, str)
            or not isinstance(reason, str) or len(reason) > 240
            or not (DRAFT_ID.fullmatch(ref) or re.fullmatch(r"TASK-[A-F0-9]{8}", ref))):
        raise DomainError("bad_task_cancel", "终止参数无效")
    reason = redact_secrets_only(sanitize_draft_text(reason, max_chars=240)) or "人工终止"
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_tables(conn)
        if DRAFT_ID.fullmatch(ref):
            matches = conn.execute(
                "SELECT request_id,state,task_id,card_json,args_sha,expires_at FROM shared_task_drafts "
                "WHERE desktop_session=? AND request_id=?", (session, ref.lower()),
            ).fetchall()
        else:
            conn.create_function("task_public_ref", 1, lambda key: _public_ref("TASK", key))
            matches = conn.execute(
                "SELECT request_id,state,task_id,card_json,args_sha,expires_at FROM shared_task_drafts "
                "WHERE desktop_session=? AND task_id IS NOT NULL AND task_public_ref(task_id)=? LIMIT 2",
                (session, ref),
            ).fetchall()
        if len(matches) != 1:
            raise DomainError("task_cancel_not_found", "找不到本桌面的任务")
        request_id, state, task_id, raw_card, args_sha, expires = matches[0]
        card = _verified_card(raw_card, args_sha)
        if (card["deploymentId"] != deployment["deployment_id"] or card["ledgerId"] != deployment["ledger_instance_id"]):
            raise DomainError("task_closed", "任务不属于当前部署")
        if state == "cancelled":
            return {"ok": True, "state": "cancelled", "taskRef": request_id}
        if state != "committed":
            if state not in ("pending", "queued") or (state == "pending" and expires <= time.time()):
                raise DomainError("task_closed", "该请求已结束")
            conn.execute("UPDATE shared_task_drafts SET state='cancelled' WHERE request_id=?", (request_id,))
            conn.execute("DELETE FROM shared_task_queue WHERE request_id=?", (request_id,))
            _record_draft_history(conn, request_id, card, session, "stale")
            conn.execute("INSERT INTO events(ts,type,task_id,role,actor,payload) VALUES(?,?,?,?,?,?)",
                         (utcnow(), "draft.cancelled", request_id, "", "desktop", json.dumps({"reason": reason})))
            conn.commit()
        else:
            if DRAFT_ID.fullmatch(ref):
                raise DomainError("task_cancel_task_ref_required", "任务已起跑，请使用看板任务编号终止")
            if approved_card(conn, task_id) != card:
                raise DomainError("task_closed", "任务批准证据已变化")
            conn.commit()
    if state != "committed":
        return committed_cancellation(request_id)

    task = service.task(task_id)
    if task["status"] == "cancelled":
        return {"ok": True, "state": "cancelled", "taskRef": _public_ref("TASK", task_id)}
    if task["status"] in TERMINAL_TASK_STATES:
        raise DomainError("task_closed", "任务已结束")
    if task["cancel_state"] != "requested":
        service._record("task.cancel_requested", rows={"tasks": service._task_put(
            task_id, status="cancel_requested", cancel_state="requested", cancel_reason=reason,
        )}, task_id=task_id, actor="desktop", consume_proof=False)
    try:
        close(service, deployment, task_id, card, reason=reason, cancelled=True)
    except (DomainError, OSError) as exc:
        pending = getattr(exc, "pending_workers", None) if isinstance(exc, DomainError) else None
        payload = {"ok": False, "code": "cancel_stop_unconfirmed", "state": "cancel_requested",
                   "taskRef": _public_ref("TASK", task_id)}
        if isinstance(pending, list) and pending:
            payload["pendingWorkers"] = pending
        return payload
    return committed_cancellation(_public_ref("TASK", task_id))


def retry_card(service, deployment, request, session):
    """Stop-loss a single active/queued dynamic-pool card and reroute it to another role."""
    from . import dispatch_pool, pool_runtime
    from .dispatch_spec import CARD_ID, POOL_ROLES
    from .headless_coordinator import HEX, _lease, _record as _record_lease
    from .lead_router import sanitize_draft_text
    from .readable_diff import redact_secrets_only
    from .shared_task_start import _verified_card, approved_card, ensure_tables
    from .snapshot import _public_ref

    ref = request.get("task_ref")
    card_id = request.get("card_id")
    exclude_role = request.get("exclude_role")
    reason = request.get("reason", "")
    expected_run_key = request.get("expected_run_key")
    inspect_only = request.get("inspect_only", False)
    expected_queued = request.get("expected_queued", False)
    allowed_keys = {"op", "task_ref", "card_id", "exclude_role", "reason", "expected_run_key",
                    "inspect_only", "expected_queued"}
    if (not {"op", "task_ref", "card_id"} <= request.keys() <= allowed_keys
            or not isinstance(ref, str) or not re.fullmatch(r"TASK-[A-F0-9]{8}", ref)
            or not isinstance(card_id, str) or not CARD_ID.fullmatch(card_id)
            or (exclude_role is not None and (not isinstance(exclude_role, str) or exclude_role not in POOL_ROLES))
            or type(inspect_only) is not bool or type(expected_queued) is not bool
            or (expected_queued and expected_run_key is not None)
            or (inspect_only and set(request) != {"op", "task_ref", "card_id", "inspect_only"})
            or (expected_run_key is not None and (not isinstance(expected_run_key, str) or not HEX.fullmatch(expected_run_key)))
            or not isinstance(reason, str) or len(reason) > 240):
        raise DomainError("bad_card_retry", "单卡止损切池参数无效")
    reason = redact_secrets_only(sanitize_draft_text(reason, max_chars=240)) or "人工单卡止损切池"

    handed_back_to_settle = None
    with service.store.connect() as conn:
        if inspect_only:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
        else:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
        conn.create_function("task_public_ref", 1, lambda key: _public_ref("TASK", key))
        matches = conn.execute(
            "SELECT request_id,state,task_id,card_json,args_sha FROM shared_task_drafts "
            "WHERE desktop_session=? AND task_id IS NOT NULL AND task_public_ref(task_id)=? LIMIT 2",
            (session, ref),
        ).fetchall()
        if len(matches) != 1:
            raise DomainError("task_cancel_not_found", "找不到本桌面的任务")
        _, state, task_id, raw_card, args_sha = matches[0]
        card = _verified_card(raw_card, args_sha)
        if card["deploymentId"] != deployment["deployment_id"] or card["ledgerId"] != deployment["ledger_instance_id"]:
            raise DomainError("task_closed", "任务不属于当前部署")
        if state != "committed" or approved_card(conn, task_id) != card:
            raise DomainError("task_closed", "任务未处于可调度状态")
        draft = card["draft"]
        if "cards" not in draft:
            raise DomainError("pool_task_required", "仅动态任务池批次支持单卡切池")
        task_row = conn.execute("SELECT status,cancel_state FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if (not task_row or task_row[0] in (*TERMINAL_TASK_STATES, "cancel_requested")
                or (task_row[1] or "none") not in ("", "none")):
            raise DomainError("task_closed", "任务已结束或正在取消")
        cards = dispatch_pool._ordered_cards(conn, task_id, draft)
        target = next((item for item in cards if item["cardId"] == card_id), None)
        if target is None:
            raise DomainError("pool_card_not_found", "批次中找不到该卡片")
        if inspect_only:
            return {"ok": True, "state": target["state"], "taskRef": ref, "cardId": card_id,
                    **({"targetRunKey": target["runKey"]} if target["state"] in ("executing", "rescuing") else {})}
        if expected_queued and target["state"] != "queued":
            raise DomainError("pool_card_state_changed", "卡片已离开待领状态，请重新核对")
        excluded = sorted(dispatch_pool.excluded_roles_map(conn, task_id).get(card_id, set()))
        def apply_exclusion():
            try:
                return dispatch_pool.exclude_role(conn, task_id, draft, card_id, exclude_role)
            except ValueError as exc:
                raise DomainError(str(exc), "排除角色无效或排除后无剩余可执行端") from None

        # A follow-up can only change the originally observed run. A naturally
        # settled run may still be last on a queued card, before anyone reclaims it.
        settled_states = ("queued", "failed_exhausted", "rescue_failed", *dispatch_pool.PASS_STATES)
        if expected_run_key is not None and (
            target["state"] in settled_states or target["runKey"] != expected_run_key
        ):
            if (target["state"] == "queued" and target["runKey"] == expected_run_key
                    and exclude_role is not None):
                excluded = apply_exclusion()
            conn.commit()
            return {
                "ok": True,
                "state": target["state"],
                "taskRef": ref,
                "cardId": card_id,
                "excludedRoles": excluded,
            }
        if target["state"] in dispatch_pool.PASS_STATES:
            raise DomainError("pool_card_already_passed", "该卡片已通过验收，不可重置")
        if target["state"] in ("failed_exhausted", "rescue_failed"):
            raise DomainError("pool_card_not_retryable", "该卡片已用尽轮次或处于失败态，请等待兜底或返工")
        # Check for already-handed-back active attempt BEFORE recording exclusion or cancelling!
        run_key = target["runKey"]
        active_role = target["assignedRole"]
        run_row = None
        if target["state"] in ("executing", "rescuing"):
            is_rescue = 1 if target["state"] == "rescuing" else 0
            manual_used = conn.execute(
                "SELECT count(*) FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND rescue=? "
                "AND reason='pool_card_retry_requested' AND outcome_state='queued'",
                (task_id, card_id, is_rescue),
            ).fetchone()[0]
            if manual_used >= dispatch_pool._MAX_MANUAL_RETRIES:
                raise DomainError("pool_card_retry_limit_reached", "该卡片已达到单卡止损切池上限")
            run_row = conn.execute(
                "SELECT execution_task_id,role,outcome_state FROM dispatch_pool_runs WHERE task_id=? AND run_key=?",
                (task_id, run_key),
            ).fetchone()
            if run_row and run_row[0] and run_row[2] is None:
                att_row = conn.execute(
                    "SELECT state FROM attempts WHERE task_id=? AND role=? AND attempt_no='1'",
                    (run_row[0], run_row[1]),
                ).fetchone()
                if att_row and att_row[0] == "handed_back":
                    handed_back_to_settle = (run_row[0], run_row[1], run_key)
        if handed_back_to_settle is not None:
            conn.commit()
        else:
            if exclude_role is not None:
                excluded = apply_exclusion()
            if target["state"] == "queued":
                conn.commit()
                return {"ok": True, "state": "queued", "taskRef": ref, "cardId": card_id, "excludedRoles": excluded}
            conn.commit()

    if handed_back_to_settle is not None:
        exec_id, h_role, h_run = handed_back_to_settle
        try:
            pool_runtime._settle_run(service, deployment, task_id, draft, exec_id, h_role, h_run)
        except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            pass
        raise DomainError("pool_card_already_passed", "该卡片已完成交付验收，不可重置")

    if not run_row or not run_row[0] or run_row[2] is not None:
        return {
            "ok": False, "code": "card_retry_pending_drain", "state": "draining",
            "taskRef": ref, "cardId": card_id, "activeRole": str(active_role or ""),
            "targetRunKey": str(run_key or ""), "excludedRoles": excluded,
        }
    execution_task_id, active_role = run_row[0], run_row[1]
    attempt = service.store.row("attempts", task_id=execution_task_id, role=active_role, attempt_no="1")
    # Never cancel or corrupt an attempt whose worktree has not yet finished initializing.
    if attempt is None or attempt["state"] == "worktree_reserved":
        return {
            "ok": False, "code": "card_retry_pending_drain", "state": "draining",
            "taskRef": ref, "cardId": card_id, "activeRole": str(active_role or ""),
            "targetRunKey": str(run_key or ""), "excludedRoles": excluded,
        }
    if attempt["state"] == "handed_back":
        try:
            pool_runtime._settle_run(service, deployment, task_id, draft, execution_task_id, active_role, run_key)
        except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            pass
        raise DomainError("pool_card_already_passed", "该卡片已完成交付验收，不可重置")

    leaf_task = service.store.row("tasks", task_id=execution_task_id)
    if (isinstance(leaf_task, dict)
            and leaf_task.get("status") not in (*TERMINAL_TASK_STATES, "cancel_requested")
            and leaf_task.get("cancel_state") != "requested"):
        service._record(
            "task.card_retry_requested",
            rows={"tasks": service._task_put(
                execution_task_id,
                status="cancel_requested",
                cancel_state="requested",
                cancel_reason="pool_card_retry_requested",
            )},
            task_id=execution_task_id,
            role=active_role,
            actor="desktop",
            consume_proof=False,
        )
    if (attempt["state"] == "manual_awaiting_claim"
            and attempt.get("target_workspace_real")
            and attempt.get("target_workspace_dev")
            and attempt.get("target_workspace_ino")):
        lease = _lease(attempt)
        if not lease and not service._attempt_receipt(execution_task_id, active_role, 1, "claim", "accepted"):
            held = _record_lease(
                service,
                attempt,
                {"source": "headless_cli_job", "run": run_key, "state": "failed", "result": None,
                 "diagnostic": {"reasonCode": "pool_card_retry_requested"}},
                "headless.card_retry_stopped",
            )
            service._hold_manual_worktree(held, reason_code="pool_card_retry_requested")
    try:
        pool_runtime._settle_run(service, deployment, task_id, draft, execution_task_id, active_role, run_key)
    except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        pass
    with service.store.connect() as conn:
        now_cards = dispatch_pool._ordered_cards(conn, task_id, draft)
        cur = next((item for item in now_cards if item["cardId"] == card_id), None)
        excluded = sorted(dispatch_pool.excluded_roles_map(conn, task_id).get(card_id, set()))
    if cur and (cur["state"] in settled_states or cur["runKey"] != run_key):
        return {
            "ok": True,
            "state": cur["state"],
            "taskRef": ref,
            "cardId": card_id,
            "previousRole": active_role,
            "excludedRoles": excluded,
        }
    return {
        "ok": False,
        "code": "card_retry_pending_drain",
        "state": "draining",
        "taskRef": ref,
        "cardId": card_id,
        "activeRole": str(active_role or ""),
        "targetRunKey": str(run_key or ""),
        "excludedRoles": excluded,
    }
