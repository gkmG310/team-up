"""Durable High IL task start and its task-scoped work authorization."""
from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
import json
import re
import time
import unicodedata

from .core import DomainError, EXIT_BLOCKED, canonical, digest, parse_timestamp, utcnow

ROLES = ("dsh", "opencode", "kimiwork", "kimicode", "antigravity")
MANUAL_ROLES = ("kimiwork", "kimicode", "antigravity")
TOOLS = ("trisession_claim_task", "trisession_submit_result")
DRAFT_ID = re.compile(r"start-[A-Fa-f0-9]{32}")
DRAFT_SECONDS = 600
APPROVAL_POLICIES = ("strict", "default", "auto", "turbo")


def approval_policy(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_approval_policy'").fetchone():
        return "auto"
    row = conn.execute("SELECT policy FROM shared_approval_policy WHERE id=1").fetchone()
    if row is None:
        return "auto"
    if row[0] not in APPROVAL_POLICIES:
        raise _denied("approval_policy_invalid")
    return row[0]


def set_approval_policy(conn, policy):
    if policy not in APPROVAL_POLICIES:
        raise _denied("approval_policy_invalid")
    conn.execute("CREATE TABLE IF NOT EXISTS shared_approval_policy (id INTEGER PRIMARY KEY CHECK(id=1), "
                 "policy TEXT NOT NULL CHECK(policy IN ('strict','default','auto','turbo')))")
    conn.execute("INSERT INTO shared_approval_policy VALUES (1,?) "
                 "ON CONFLICT(id) DO UPDATE SET policy=excluded.policy", (policy,))


def ensure_tables(conn):
    from .shared_pilot_steps import ensure_tables as ensure_steps

    ensure_steps(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS shared_task_drafts ("
                 "request_id TEXT PRIMARY KEY, args_sha TEXT NOT NULL, card_json TEXT NOT NULL, "
                 "desktop_session INTEGER NOT NULL, expires_at REAL NOT NULL, "
                 "state TEXT NOT NULL CHECK(state IN ('pending','rejected','committed')), "
                 "task_id TEXT UNIQUE)")
    conn.execute("CREATE TABLE IF NOT EXISTS task_preauthorizations ("
                 "task_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, deployment_id TEXT NOT NULL, "
                 "ledger_id TEXT NOT NULL, plan_version INTEGER NOT NULL, plan_digest TEXT NOT NULL, "
                 "control_generation INTEGER NOT NULL, approved_by_sid TEXT NOT NULL, "
                 "roles_json TEXT NOT NULL, tools_json TEXT NOT NULL, "
                 "max_attempts_per_role INTEGER NOT NULL CHECK(max_attempts_per_role=1), "
                 "revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))")
    conn.execute("CREATE TABLE IF NOT EXISTS task_policy_uses ("
                 "task_id TEXT NOT NULL, role TEXT NOT NULL, tool TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, "
                 "approval_mode TEXT NOT NULL DEFAULT 'policy_preauthorized' "
                 "CHECK(approval_mode IN ('policy_preauthorized','human_confirmed')), "
                 "PRIMARY KEY(task_id,role,tool))")
    if "approval_mode" not in {col[1] for col in conn.execute("PRAGMA table_info(task_policy_uses)")}:
        conn.execute("ALTER TABLE task_policy_uses ADD COLUMN approval_mode TEXT NOT NULL DEFAULT 'policy_preauthorized' "
                     "CHECK(approval_mode IN ('policy_preauthorized','human_confirmed'))")


def _denied(code="task_start_scope_denied"):
    return DomainError(code, "任务起跑草案或预授权校验失败", exit_code=EXIT_BLOCKED)


def _text(value, limit, *, empty=False):
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in value)):
        raise _denied("bad_task_draft")
    return value.strip()


def enabled(service, deployment):
    return (getattr(service, "_production_mode", False) and service._shared_ledger_test
            and deployment.get("production_task_preauth") is True
            and service._approval_deployment_matches(deployment))


def execution_roles(plan):
    participants = {row["participant"] for row in plan}
    return tuple(role for role in ROLES if role in participants)


def propose(service, deployment, request, session):
    required = {"op", "request_id", "title", "scope", "plan"}
    if (not required <= set(request) or not set(request) <= required | {"baseCommit"}
            or not isinstance(request["request_id"], str) or not DRAFT_ID.fullmatch(request["request_id"])
            or not isinstance(request["plan"], dict) or "codex" not in request["plan"]
            or len(request["plan"]) < 2 or not request["plan"].keys() <= {"codex", *ROLES}):
        raise _denied("bad_task_draft")
    base_commit = (deployment.get("attempt_worktree") or {}).get("pilot_base", "")
    if "baseCommit" in request and (not base_commit or request["baseCommit"] != base_commit):
        raise _denied("worktree_base_mismatch")
    title = _text(request["title"], 160)
    scope = _text(request["scope"], 2400)
    plan = service.normalize_plan([{"participant": role, "task_role": _text(request["plan"][role], 1200),
                                    "write_scope": "scope:merge" if role == "codex" else "scope:branch"}
                                   for role in ("codex", *ROLES) if role in request["plan"]])
    service._require_six_host_plan(plan, allow_subset=True)
    role, generation = service._read_live_control_state()
    binding = service.binding("codex") or {}
    if role != "codex" or service._controller_binding_problem("codex")[0]:
        raise _denied("controller_binding_required")
    summary = {"title": title, "scope": scope, "plan": plan}
    now = time.time()
    args_sha = digest(summary)
    request_id = request["request_id"].lower()
    card = {"requestId": request_id, "taskId": request_id, "tool": "start_task",
            "host": "Team up", "sessionDigest": digest(["desktop", session]), "attempt": 0,
            "bindingGeneration": str(binding["generation"]), "controlGeneration": generation,
            "deploymentId": deployment["deployment_id"], "ledgerId": deployment["ledger_instance_id"],
            "argsSha": args_sha, "expiresAt": now + DRAFT_SECONDS, "artifacts": [], "draft": summary}
    if base_commit:
        card["baseCommit"] = base_commit
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_tables(conn)
        card["approvalPolicy"] = approval_policy(conn)
        card["displayedDigest"] = digest(card)
        previous = conn.execute("SELECT args_sha,desktop_session,expires_at,state,task_id "
                                "FROM shared_task_drafts WHERE request_id=?", (card["requestId"],)).fetchone()
        if previous:
            if previous[0] != args_sha or previous[1] != session:
                raise _denied("task_draft_changed")
            return {"ok": True, "requestId": card["requestId"],
                    "state": "expired" if previous[3] == "pending" and previous[2] <= now else previous[3],
                    "taskId": previous[4]}
        count = conn.execute("SELECT count(*) FROM shared_task_drafts WHERE state='pending' AND expires_at>?",
                             (now,)).fetchone()[0]
        if count >= 8:
            raise _denied("approval_queue_full")
        conn.execute("INSERT INTO shared_task_drafts VALUES (?,?,?,?,?,'pending',NULL)",
                     (card["requestId"], args_sha, canonical(card), session, card["expiresAt"]))
        conn.execute("COMMIT")
    return {"ok": True, "requestId": card["requestId"], "state": "pending"}


def draft_status(service, request, session):
    if (set(request) != {"op", "request_id"} or not isinstance(request["request_id"], str)
            or not DRAFT_ID.fullmatch(request["request_id"])):
        raise _denied("bad_task_draft")
    ref = request["request_id"].lower()
    with service.store.connect() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='shared_task_drafts'").fetchone()
        row = (conn.execute("SELECT expires_at,state,task_id FROM shared_task_drafts "
                            "WHERE request_id=? AND desktop_session=?", (ref, session)).fetchone() if exists else None)
    if row is None:
        raise _denied("task_draft_not_found")
    state = "expired" if row[1] == "pending" and row[0] <= time.time() else row[1]
    return {"ok": True, "requestId": ref, "state": state,
            **({"taskId": row[2]} if row[2] else {})}


def pending(conn, session):
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT card_json FROM shared_task_drafts WHERE state='pending' AND expires_at>? "
        "AND desktop_session=? ORDER BY expires_at", (time.time(), session))]


def decide(service, deployment, request, caller):
    from .admin_auth import sign_operation_grant

    request_id = request["request_id"]
    if not DRAFT_ID.fullmatch(request_id) or request["decision"] not in ("status", "reject", "approve"):
        raise _denied()
    with service.store.connect() as conn:
        row = conn.execute("SELECT card_json,desktop_session,expires_at,state,task_id FROM shared_task_drafts "
                           "WHERE request_id=?", (request_id,)).fetchone()
    if not row or row[1] != caller.session_id:
        raise _denied()
    card = json.loads(row[0])
    frozen_digest = card.pop("displayedDigest")
    if (not hmac.compare_digest(frozen_digest, request["displayed_digest"])
            or not hmac.compare_digest(frozen_digest, digest(card))):
        raise _denied("task_draft_changed")
    state = "expired" if row[3] == "pending" and row[2] <= time.time() else row[3]
    if request["decision"] == "status" or state != "pending":
        return {"ok": True, "state": state, "taskId": row[4]}
    if request["decision"] == "reject":
        with service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("UPDATE shared_task_drafts SET state='rejected' WHERE request_id=? "
                            "AND state='pending' AND expires_at>?", (request_id, time.time())).rowcount != 1:
                raise _denied()
            conn.execute("COMMIT")
        return {"ok": True, "state": "rejected"}
    role, generation = service._read_live_control_state()
    binding = service.binding("codex") or {}
    root = service.acceptor_trust_root() or {}
    root_expiry = parse_timestamp(str(root.get("valid_until") or ""))
    if (role != "codex" or generation != card["controlGeneration"]
            or str(binding.get("generation")) != card["bindingGeneration"]
            or card["deploymentId"] != deployment["deployment_id"]
            or card["ledgerId"] != deployment["ledger_instance_id"]
            or ("baseCommit" in card and card["baseCommit"] !=
                (deployment.get("attempt_worktree") or {}).get("pilot_base"))
            or root.get("generation") != 1 or root.get("issuer_id") != "codex-independent"
            or root.get("revoked_at") or (root.get("valid_until") and
                (not root_expiry or root_expiry <= datetime.now(timezone.utc)))
            or root.get("deployment_id") != deployment["deployment_id"]
            or root.get("ledger_instance_id") != deployment["ledger_instance_id"]
            or service._active_operation_grant is not None or service._shared_setup_active):
        raise _denied()
    issuer = deployment["trusted_issuers"]["shared-setup"]
    grant = sign_operation_grant(secret=issuer["key_material"], issuer_id="shared-setup", role="codex",
                                 action="create_task", ledger_id=card["ledgerId"], deployment_id=card["deploymentId"],
                                 control_generation=generation, binding_generation=card["bindingGeneration"])

    def commit_start(conn):
        # Store.record already applied task and branch rows in this transaction.
        task = conn.execute("SELECT task_id,source FROM tasks "
                            "WHERE status NOT IN ('accepted','cancelled')").fetchall()
        if len(task) != 1 or task[0][1] != "real" or service._current_desktop_session() != caller.session_id:
            raise _denied()
        task_id = task[0][0]
        plan = conn.execute("SELECT plan_version,plan_digest FROM plan_confirmations WHERE task_id=? "
                            "AND confirmed=0", (task_id,)).fetchone()
        if not plan or plan[0] != 1 or not re.fullmatch(r"[a-f0-9]{64}", plan[1]):
            raise _denied()
        if conn.execute("UPDATE shared_task_drafts SET state='committed',task_id=? "
                        "WHERE request_id=? AND state='pending' AND expires_at>? AND card_json=?",
                        (task_id, request_id, time.time(), row[0])).rowcount != 1:
            raise _denied()
        conn.execute("UPDATE plan_confirmations SET confirmed=1,confirmed_by='codex',confirmed_at=? "
                     "WHERE task_id=?", (utcnow(), task_id))
        conn.execute("INSERT INTO task_preauthorizations VALUES (?,?,?,?,?,?,?,?,?,?,1,0)",
                     (task_id, request_id, card["deploymentId"], card["ledgerId"], plan[0], plan[1],
                      generation, caller.user_sid, canonical(execution_roles(card["draft"]["plan"])),
                      canonical(TOOLS)))

    service._shared_setup_active = True
    service.set_operation_grant(grant)
    try:
        with service._with_proof_consumer(commit_start):
            result = service.create_task(**card["draft"], actor="codex", require_plan_confirm=True)
    finally:
        service.set_operation_grant(None)
        service._shared_setup_active = False
    return {"ok": True, "state": "committed", "taskId": result["task"]["task_id"]}


def _require_approved_plan(conn, service, deployment, task_id):
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    approved = conn.execute(
        "SELECT p.plan_digest,p.control_generation,c.plan_digest,d.state,p.roles_json,d.card_json FROM task_preauthorizations p "
        "JOIN plan_confirmations c ON c.task_id=p.task_id AND c.plan_version=p.plan_version "
        "JOIN shared_task_drafts d ON d.request_id=p.request_id AND d.task_id=p.task_id "
        "WHERE p.task_id=? AND p.deployment_id=? AND p.ledger_id=? AND p.approved_by_sid=? "
        "AND p.revoked=0 AND p.tools_json=? AND p.max_attempts_per_role=1 AND c.confirmed=1",
        (task_id, deployment["deployment_id"], deployment["ledger_instance_id"], deployment["approval_client_sid"],
         canonical(TOOLS)),
    ).fetchone()
    controller = conn.execute("SELECT control_role,generation FROM control_state WHERE id=1").fetchone()
    root = conn.execute("SELECT generation,issuer_id,revoked_at,valid_until FROM acceptor_trust_root "
                        "WHERE id=1 AND deployment_id=? AND ledger_instance_id=?",
                        (deployment["deployment_id"], deployment["ledger_instance_id"])).fetchone()
    root_expiry = parse_timestamp(root[3]) if root and root[3] else None
    if (not task or task["source"] != "real" or task["cancel_state"] not in ("", "none")
            or task["status"] in ("cancelled", "paused")
            or not approved or approved[0] != approved[2] or approved[0] != service._task_plan_digest(dict(task))
            or approved[3] != "committed" or not controller or tuple(controller) != ("codex", approved[1])
            or not root or tuple(root[:3]) != (1, "codex-independent", "")
            or (root[3] and (not root_expiry or root_expiry <= datetime.now(timezone.utc)))):
        raise _denied("task_preauthorization_required")
    plan = service.normalize_plan(json.loads(task["plan_json"]))
    service._require_six_host_plan(plan, allow_subset=True)
    roles = execution_roles(plan)
    card = json.loads(approved[5])
    policy = card.get("approvalPolicy", "default")
    if (approved[4] != canonical(roles) or policy not in APPROVAL_POLICIES
            or card.pop("displayedDigest", "") != digest(card)):
        raise _denied("task_preauthorization_required")
    return roles, policy


def require_policy(conn, service, task_id, role, tool, attempt):
    """Verify authorization against the live approved plan in the caller's transaction."""
    deployment, _ = service._load_deployment()
    if (not deployment or not enabled(service, deployment) or role not in ROLES
            or tool not in TOOLS or type(attempt) is not int or attempt != 1):
        raise _denied("task_preauthorization_required")
    roles, policy = _require_approved_plan(conn, service, deployment, task_id)
    if role not in roles:
        raise _denied("task_preauthorization_required")
    branch = conn.execute("SELECT current_attempt,session_key,harness FROM branches WHERE task_id=? AND role=?",
                          (task_id, role)).fetchone()
    if not branch or tuple(branch) != ("1", role, role):
        raise _denied("task_preauthorization_required")
    return policy


def require_use(conn, service, task_id, role, tool, attempt, request_id, approval_mode):
    require_policy(conn, service, task_id, role, tool, attempt)
    row = conn.execute("SELECT request_id,approval_mode FROM task_policy_uses WHERE task_id=? AND role=? AND tool=?",
                       (task_id, role, tool)).fetchone()
    if not row or tuple(row) != (request_id, approval_mode):
        raise _denied("task_preauthorization_required")


def has_policy(conn, task_id):
    return (conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_preauthorizations'").fetchone()
            and conn.execute("SELECT 1 FROM task_preauthorizations WHERE task_id=?", (task_id,)).fetchone()) is not None


def advance(service, deployment):
    """Advance at most one step from the High-approved plan."""
    if not enabled(service, deployment):
        return

    def blocked_step(conn, task_id):
        return conn.execute("SELECT 1 FROM shared_pilot_steps WHERE task_id=? AND state<>'committed' "
                            "AND action IN ('dispatch','review','codex_handback') LIMIT 1", (task_id,)).fetchone()

    with service.store.lock(), service.op_lock:
        live, _ = service._load_deployment()
        if live != deployment:
            return
        if getattr(service, "_headless_runner_roles", ()):
            from .headless_coordinator import expire

            expire(service)
        if service._current_desktop_session() is None:
            return
        with service.store.connect() as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            current = conn.execute("SELECT t.task_id FROM tasks t JOIN task_preauthorizations p "
                                   "ON p.task_id=t.task_id WHERE t.status NOT IN ('accepted','cancelled','paused') "
                                   "AND p.revoked=0").fetchall()
            if len(current) != 1:
                return
            task_id = current[0][0]
            try:
                roles, policy = _require_approved_plan(conn, service, deployment, task_id)
            except DomainError:
                return
            if blocked_step(conn, task_id):
                return
        branches = {branch["role"]: branch for branch in service.store.rows("branches", task_id=task_id)}
        if set(branches) != {"codex", *roles} or any(service.branch_pause_reason(branch) for branch in branches.values()):
            return

        def step(action, role, payload, suffix=""):
            request = {"op": "shared_pilot_step", "action": action, "task_id": task_id, "payload": payload,
                       "step_id": "-".join(("run", task_id, action, role)) + suffix}
            try:
                return service._execute_shared_pilot_step(request, deployment)
            except (DomainError, OSError):
                # An already reserved operation is held by its persisted step state.
                return {}

        def note_wake_problem(role, code):
            if branches[role].get("blocker") != code:
                service._record("native.wake_waiting",
                                rows={"branches": service._branch_put(task_id, role, blocker=code)},
                                task_id=task_id, role=role, actor="codex", consume_proof=False)

        for role in ("codex", *roles):
            branch = branches[role]
            payload = {"roles": [role]}
            if role != "codex":
                binding = service.binding(role) or {}
                if int(branch["current_attempt"] or 0) == 0 and role in getattr(service, "_headless_runner_roles", ()):
                    if policy != "strict" and (
                        not _binding_fresh(binding)
                        or time.monotonic() - service._headless_runner_live.get(role, -float("inf")) > 15
                    ):
                        note_wake_problem(role, f"{role}_headless_bridge_unavailable")
                        continue
                    if policy == "strict" and json.loads(binding.get("evidence_json") or "{}").get("method") == "protected-desktop-cli-broker":
                        continue
                if role == "dsh" and not _binding_fresh(binding):
                    epoch = digest([binding.get("generation"), binding.get("verified_at")])[:16]
                    if not step("verify_binding", role, {"role": role}, "-" + epoch).get("ok"):
                        note_wake_problem(role, "dsh_health_unverified")
                    continue
                if not _binding_fresh(binding):
                    if role == "opencode":
                        note_wake_problem(role, "opencode_health_unverified")
                    continue
                payload["isolated_retry"] = {"expected_attempt": 0, "base": deployment["attempt_worktree"]["pilot_base"]}
                if role in MANUAL_ROLES:
                    payload["isolated_retry"]["manual_wake"] = True
            if int(branch["current_attempt"] or 0) == 0:
                result = step("dispatch", role, payload)
                if role in ("dsh", "opencode") and not result.get("ok"):
                    if result.get("state") == "unknown":
                        diagnostic = f"{role}_wake_unknown"
                    elif result.get("code") == "worktree_session_busy":
                        diagnostic = f"{role}_idle_unverified"
                    else:
                        diagnostic = f"{role}_wake_preflight_failed"
                    note_wake_problem(role, diagnostic)
                if role in getattr(service, "_headless_runner_roles", ()) and policy != "strict" and not result.get("ok"):
                    note_wake_problem(role, f"{role}_headless_dispatch_unverified")
                if result.get("state") in ("unknown", "rejected") or (result.get("ok") and policy != "turbo"):
                    return
                with service.store.connect() as conn:
                    if blocked_step(conn, task_id):
                        return
        for role in (*roles, "codex"):
            branch = branches[role]
            if branch["review_state"] == "accepted":
                continue
            if branch["current_attempt"] != "1":
                return
            receipt = service._latest_receipt(task_id, role, "handback", "accepted")
            if role == "codex" and not receipt:
                step("codex_handback", role, {"attempt_no": 1})
                return
            if not receipt or branch["handback_state"] != "final":
                return
            if role != "codex":
                attempt = service.attempt(task_id, role, 1)
                binding = service.binding(role)
                if not attempt or not binding:
                    return
                try:
                    with service.store.connect() as conn:
                        conn.execute("BEGIN")
                        service._verify_shared_handback(conn, task_id, role, binding, attempt, receipt)
                except DomainError:
                    return
            step("review", role, {"role": role, "decision": "accept", "attempt_no": 1,
                                  "handback_id": receipt["receipt_id"]})
            return


def _binding_fresh(binding):
    checked = parse_timestamp(str(binding.get("verified_at") or ""))
    return (binding.get("verified") == "1" and not binding.get("revoked_at") and checked is not None
            and datetime.now(timezone.utc) - checked <= timedelta(hours=24))
