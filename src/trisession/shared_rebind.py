"""High-confirmed, one-use native and manual session replacement."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import hmac
import json
import re
import secrets
import time

from .core import TERMINAL_TASK_STATES, DomainError, EXIT_BLOCKED, canonical, canonical_identity, digest, utcnow
from .shared_task_start import MANUAL_ROLES

TIMEOUT = 600
OPENCODE_OBSERVATION_TTL = 10
SESSION = re.compile(r"[A-Za-z0-9._:-]{1,256}")
REQUEST = re.compile(r"rebind-[a-f0-9]{32}")
NATIVE_ROLES = ("dsh", "opencode")
ROLES = (*MANUAL_ROLES, *NATIVE_ROLES)


def _denied(code="rebind_scope_denied"):
    return DomainError(code, "当前会话换绑请求无法验证", exit_code=EXIT_BLOCKED)


def _session_sha(session):
    return hashlib.sha256(session.encode("utf-8")).hexdigest()


def _configured_sha(deployment, role):
    if role == "dsh":
        return deployment.get("dsh_session_sha256")
    key = "opencode_pilot" if role == "opencode" else role + "_manual"
    return (deployment.get(key) or {}).get("session_sha256")


def _table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_session_rebinds'").fetchone()


def committed(conn, deployment, role, binding):
    """Return the protected authority for an effective session and generation."""
    if (deployment.get("production_mode") is not True or role not in ROLES
            or not binding or not str(binding.get("generation") or "").isdigit() or not _table(conn)):
        return None
    row = conn.execute(
        "SELECT request_id FROM shared_session_rebinds WHERE state='committed' AND role=? "
        "AND deployment_id=? AND ledger_id=? AND installed_session_sha=? AND target_id=? AND generation=?",
        (role, deployment["deployment_id"], deployment["ledger_instance_id"], _configured_sha(deployment, role),
         binding["session_id"], str(int(binding["generation"]) - 1)),
    ).fetchone()
    return row[0] if row else None


def effective_session_sha(service, deployment, role, binding, *, read_store=None):
    pin = _configured_sha(deployment, role)
    session = (binding or {}).get("session_id")
    if not session:
        return None
    session_sha = _session_sha(session)
    if session_sha == pin:
        return pin
    if deployment.get("production_mode") is True:
        with (service.store if read_store is None else read_store).connect() as conn:
            if committed(conn, deployment, role, binding):
                return session_sha
    return None


def _unlocked(service, role):
    # Reuse the global, cross-namespace physical stop check also used by bind().
    if service._unconfirmed_write_locks(binding_session_key=role):
        raise _denied("rebind_write_locked")
    # A live production plan is limited to its first attempt. Rebinding a
    # previously dispatched branch would strand it without another dispatch.
    with service.store.connect() as conn:
        active = conn.execute(
            "SELECT 1 FROM attempts a JOIN tasks t ON t.task_id=a.task_id "
            "JOIN branches b ON b.task_id=a.task_id AND b.role=a.role "
            f"WHERE b.session_key=? AND t.status NOT IN {TERMINAL_TASK_STATES} LIMIT 1", (role,)
        ).fetchone()
    if active:
        raise _denied("rebind_active_attempt")


def issue(service, deployment, request, desktop_session, *, transaction=None, admin_id=None):
    role = request.get("role")
    native = role in NATIVE_ROLES
    keys = {"op", "role", "target_id"} if native else {"op", "role"}
    if not isinstance(role, str):
        raise _denied("rebind_bad_request")
    if role not in ROLES or (role == "opencode" and not service._opencode_enabled()) or (
            role == "dsh" and not _configured_sha(deployment, role)) or (
            not native and service._manual_runtime_for(role) is None):
        raise _denied("rebind_endpoint_unavailable")
    if set(request) != keys:
        raise _denied("rebind_bad_request")
    target = request.get("target_id")
    if native and (not isinstance(target, str) or not SESSION.fullmatch(target)):
        raise _denied("rebind_bad_request")
    binding = service.binding(role)
    if (not binding or binding["revoked_at"] or not binding.get("generation")
            or not effective_session_sha(service, deployment, role, binding)):
        raise _denied()
    _unlocked(service, role)
    request_id = "rebind-" + secrets.token_hex(16)
    challenge = request_id if native else (
        _admin_challenge(deployment, admin_id, request_id) if admin_id else secrets.token_hex(32)
    )
    if native and target == binding["session_id"]:
        raise _denied("rebind_proof_invalid")
    if role == "dsh":
        _probe_dsh(service, binding, target)
    now = time.time()
    expires_at = now + TIMEOUT
    response = {"ok": True, "state": "challenged", "requestId": request_id, "role": role, "expiresAt": expires_at}
    with (service.store.connect() if transaction is None else nullcontext(transaction)) as conn:
        if transaction is None:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS shared_session_rebinds ("
            "request_id TEXT PRIMARY KEY, role TEXT NOT NULL, deployment_id TEXT NOT NULL, ledger_id TEXT NOT NULL, "
            "installed_session_sha TEXT NOT NULL, generation TEXT NOT NULL, prior_id TEXT NOT NULL, "
            "challenge_sha TEXT NOT NULL UNIQUE, desktop_session INTEGER NOT NULL, expires_at REAL NOT NULL, "
            "state TEXT NOT NULL CHECK(state IN ('challenged','pending','rejected','committed')), target_id TEXT, card_json TEXT)"
        )
        if conn.execute("SELECT 1 FROM shared_session_rebinds WHERE role=? AND expires_at>? "
                        "AND desktop_session=? AND state IN ('challenged','pending')",
                        (role, now, desktop_session)).fetchone():
            raise _denied("rebind_in_progress")
        conn.execute("INSERT INTO shared_session_rebinds VALUES (?,?,?,?,?,?,?,?,?,?,'challenged',?,NULL)", (
            request_id, role, deployment["deployment_id"], deployment["ledger_instance_id"],
            _configured_sha(deployment, role), binding["generation"], binding["session_id"],
            _session_sha(challenge), desktop_session, expires_at, target))
        if role == "dsh":
            capture(service, deployment, role, target, challenge, desktop_session, native=True, transaction=conn)
            response["state"] = "pending"
        if transaction is None:
            conn.execute("COMMIT")
    if not native:
        response["challenge"] = challenge
    return response


def _admin_challenge(deployment, admin_id, rebind_id):
    key = ((deployment.get("trusted_issuers") or {}).get("shared-setup") or {}).get("key_material")
    if not isinstance(key, str) or not key:
        raise _denied("rebind_challenge_unavailable")
    return hmac.new(key.encode("utf-8"), canonical(
        ["admin-rebind-challenge-v1", deployment["deployment_id"], deployment["ledger_instance_id"],
         admin_id, rebind_id],
    ).encode("utf-8"), hashlib.sha256).hexdigest()


def admin_issue_status(conn, deployment, admin_id, desktop_session):
    row = conn.execute(
        "SELECT r.* FROM admin_rebind_links a JOIN shared_session_rebinds r ON r.request_id=a.rebind_id "
        "WHERE a.admin_id=? AND r.desktop_session=? AND r.deployment_id=? AND r.ledger_id=?",
        (admin_id, desktop_session, deployment["deployment_id"], deployment["ledger_instance_id"]),
    ).fetchone()
    if not row:
        return {}
    result = {"rebindRequestId": row["request_id"], "role": row["role"], "expiresAt": row["expires_at"]}
    if row["role"] in MANUAL_ROLES and row["state"] == "challenged" and row["expires_at"] > time.time():
        challenge = _admin_challenge(deployment, admin_id, row["request_id"])
        if hmac.compare_digest(_session_sha(challenge), row["challenge_sha"]):
            result["challenge"] = challenge
    return result


def active_admin_challenges(conn, deployment, desktop_session):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_rebind_links'"
    ).fetchone() or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_session_rebinds'"
    ).fetchone():
        return []
    rows = conn.execute(
        "SELECT a.admin_id FROM admin_rebind_links a "
        "JOIN pending_admin_requests q ON q.request_id=a.admin_id "
        "JOIN shared_session_rebinds r ON r.request_id=a.rebind_id "
        "WHERE r.desktop_session=? AND r.deployment_id=? AND r.ledger_id=? "
        "AND r.state='challenged' AND r.expires_at>? AND q.state='approved' "
        "ORDER BY r.expires_at ASC LIMIT 5",
        (desktop_session, deployment["deployment_id"], deployment["ledger_instance_id"], time.time()),
    )
    results = []
    for row in rows:
        result = admin_issue_status(conn, deployment, row[0], desktop_session)
        if result.get("challenge"):
            results.append(result)
    return results


def _probe_dsh(service, binding, target):
    probe = getattr(service.adapters._get("dsh", "dsh"), "probe_rebind_candidate", None)
    if not probe or probe(binding, target) is not True:
        raise _denied("rebind_native_target_unverified")


def _matches(row, deployment, role, desktop_session, binding):
    return (row is not None and binding is not None and not binding["revoked_at"]
            and row["role"] == role and row["desktop_session"] == desktop_session
            and row["deployment_id"] == deployment["deployment_id"]
            and row["ledger_id"] == deployment["ledger_instance_id"]
            and row["installed_session_sha"] == _configured_sha(deployment, role)
            and row["generation"] == binding["generation"] and row["prior_id"] == binding["session_id"])


def native_candidate(service, deployment, binding, desktop_session):
    with service.store.connect() as conn:
        row = (conn.execute("SELECT * FROM shared_session_rebinds WHERE role='opencode' AND desktop_session=? "
                            "AND state IN ('challenged','pending') AND expires_at>? ORDER BY expires_at DESC LIMIT 1",
                            (desktop_session, time.time())).fetchone() if _table(conn) else None)
    if _matches(row, deployment, "opencode", desktop_session, binding):
        return {"requestId": row["request_id"], "sessionId": row["target_id"], "state": row["state"]}
    return None


def observe_opencode(service, deployment, binding, candidate, request, desktop_session):
    target, request_id = request["session_id"], request["request_id"]
    if not candidate or candidate["requestId"] != request_id or candidate["sessionId"] != target:
        raise _denied("rebind_proof_invalid")
    if candidate["state"] == "challenged":
        capture(service, deployment, "opencode", target, request_id, desktop_session, native=True)
    service._opencode_rebind_observation = (request_id, target, binding["generation"], desktop_session, time.monotonic())
    return {"ok": True, "status": "pending_high_approval", "requestId": request_id}


def capture(service, deployment, role, session, challenge, desktop_session, *, native=False, transaction=None):
    """Consume the new session's challenge without changing the live binding."""
    if (role not in (NATIVE_ROLES if native else MANUAL_ROLES)
            or not isinstance(session, str) or not SESSION.fullmatch(session)
            or not isinstance(challenge, str)
            or not (REQUEST.fullmatch(challenge) if native else re.fullmatch(r"[a-f0-9]{64}", challenge))):
        raise _denied("rebind_proof_invalid")
    _unlocked(service, role)
    binding = service.binding(role)
    live_role, generation = service._read_live_control_state()
    target_identity = canonical_identity((binding or {}).get("host"), session)
    if (live_role != "codex" or not binding or session == binding["session_id"]
            or any(canonical_identity(other["host"], other["session_id"]) == target_identity
                   for other in service.store.rows("bindings"))):
        raise _denied("rebind_proof_invalid")
    with (service.store.connect() if transaction is None else nullcontext(transaction)) as conn:
        if transaction is None:
            conn.execute("BEGIN IMMEDIATE")
        row = (conn.execute("SELECT * FROM shared_session_rebinds WHERE challenge_sha=?",
                            (_session_sha(challenge),)).fetchone() if _table(conn) else None)
        if (not _matches(row, deployment, role, desktop_session, binding)
                or row["state"] != "challenged" or row["expires_at"] <= time.time()
                or (native and (row["request_id"] != challenge or row["target_id"] != session))
                or conn.execute("SELECT 1 FROM shared_session_rebinds WHERE role=? AND state='committed' "
                                "AND (prior_id=? OR target_id=?)", (role, session, session)).fetchone()
                or conn.execute("SELECT 1 FROM attempts WHERE target_host=? AND target_session_id=?",
                                (binding["host"], session)).fetchone()):
            raise _denied("rebind_proof_invalid")
        detail = {"role": role, "oldSession": binding["session_id"], "newSession": session,
                  "newGeneration": str(int(binding["generation"]) + 1)}
        card = {"requestId": row["request_id"], "taskId": row["request_id"], "tool": "rebind_session",
                "host": binding["host"], "sessionDigest": _session_sha(session),
                "attempt": 0, "bindingGeneration": binding["generation"], "controlGeneration": generation,
                "argsSha": digest(detail), "expiresAt": row["expires_at"], "artifacts": [],
                "deploymentId": row["deployment_id"], "ledgerId": row["ledger_id"], "rebind": detail}
        card["displayedDigest"] = digest(card)
        if conn.execute("UPDATE shared_session_rebinds SET state='pending',target_id=?,card_json=? "
                        "WHERE request_id=? AND state='challenged' AND expires_at>?",
                        (session, canonical(card), row["request_id"], time.time())).rowcount != 1:
            raise _denied("rebind_proof_invalid")
        if transaction is None:
            conn.execute("COMMIT")
    return {"status": "pending_high_approval", "requestId": row["request_id"]}


def pending(conn, desktop_session):
    if not _table(conn):
        return []
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT card_json FROM shared_session_rebinds WHERE desktop_session=? AND state='pending' "
        "AND expires_at>? ORDER BY expires_at", (desktop_session, time.time()))]


def decide(service, deployment, request, caller):
    from .admin_auth import sign_operation_grant

    request_id, decision = request["request_id"], request["decision"]
    if not REQUEST.fullmatch(request_id) or decision not in ("status", "reject", "approve"):
        raise _denied("rebind_bad_request")
    with service.store.connect() as conn:
        row = (conn.execute("SELECT * FROM shared_session_rebinds WHERE request_id=?", (request_id,)).fetchone()
               if _table(conn) else None)
    if not row or row["desktop_session"] != caller.session_id or row["state"] == "challenged":
        raise _denied()
    card = json.loads(row["card_json"])
    displayed = card.pop("displayedDigest")
    if not hmac.compare_digest(displayed, request["displayed_digest"]) or displayed != digest(card):
        raise _denied("rebind_card_changed")
    state = "expired" if row["state"] == "pending" and row["expires_at"] <= time.time() else row["state"]
    if state != "pending" or decision == "status":
        return {"ok": True, "state": state}
    if decision == "reject":
        from .approval_history import mask_session_id, record_history_in_tx

        with service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("UPDATE shared_session_rebinds SET state='rejected' WHERE request_id=? "
                            "AND state='pending' AND expires_at>? AND card_json=?",
                            (request_id, time.time(), row["card_json"])).rowcount != 1:
                raise _denied()
            now_ts = time.time()
            record_history_in_tx(
                conn,
                kind="rebind_session",
                request_id=request_id,
                title=f"更换 {row['role']} 会话绑定",
                summary=f"旧会话 {mask_session_id(row['prior_id'])} -> 新会话 {mask_session_id(row['target_id'])}",
                outcome="rejected",
                project_id="",
                desktop_session=int(row["desktop_session"] or 0),
                roles=[{"name": str(row["role"]), "is_lead": False}],
                meta={"request_id": request_id},
                decided_at=now_ts,
            )
            conn.execute("COMMIT")
        return {"ok": True, "state": "rejected"}

    role = row["role"]
    binding = service.binding(role)
    controller, generation = service._read_live_control_state()
    if (not _matches(row, deployment, role, caller.session_id, binding) or controller != "codex"
            or card["controlGeneration"] != generation or card["rebind"]["newSession"] != row["target_id"]
            or service._shared_setup_active or service._active_operation_grant is not None
            or service._pending_proof_consumer is not None):
        raise _denied()
    _unlocked(service, role)
    issuer = (deployment.get("trusted_issuers") or {}).get("shared-setup") or {}
    secret = issuer.get("key_material")
    if not isinstance(secret, str) or not secret or _session_sha(secret) != issuer.get("fingerprint_sha256"):
        raise _denied()
    grant = sign_operation_grant(secret=secret, issuer_id="shared-setup", role="codex", action="bind",
                                 ledger_id=row["ledger_id"], deployment_id=row["deployment_id"],
                                 control_generation=generation,
                                 binding_generation=str((service.binding("codex") or {}).get("generation") or "0"))
    evidence = {"method": "protected-session-rebind", "checked_at": utcnow(), "host_version": binding["host_version"],
                "host": binding["host"], "session_id": row["target_id"]}

    def check_opencode_observation():
        if role != "opencode":
            return
        observation = getattr(service, "_opencode_rebind_observation", None)
        if (not observation or observation[:4] != (request_id, row["target_id"], row["generation"], caller.session_id)
                or not 0 <= time.monotonic() - observation[4] < OPENCODE_OBSERVATION_TTL):
            raise _denied("rebind_native_target_unverified")

    guard = rotate = None
    if role in NATIVE_ROLES:
        from .native_rebind import prepare_connection_rotation

        if role == "dsh":
            _probe_dsh(service, binding, row["target_id"])
        check_opencode_observation()
        guard, rotate = prepare_connection_rotation(service, role, caller, row["target_id"], card["rebind"]["newGeneration"])

    def commit(conn):
        # The binding event and consumed High card must be committed together.
        check_opencode_observation()
        updated = conn.execute("SELECT session_id,generation,verified FROM bindings WHERE role=?", (role,)).fetchone()
        if (not updated or tuple(updated) != (row["target_id"], card["rebind"]["newGeneration"], "1")
                or service._current_desktop_session() != caller.session_id
                or conn.execute("UPDATE shared_session_rebinds SET state='committed' WHERE request_id=? "
                                "AND state='pending' AND expires_at>? AND card_json=?",
                                (request_id, time.time(), row["card_json"])).rowcount != 1):
            raise _denied()
        if rotate is not None:
            rotate(conn)
        from .approval_history import mask_session_id, record_history_in_tx

        now_ts = time.time()
        record_history_in_tx(
            conn,
            kind="rebind_session",
            request_id=request_id,
            title=f"更换 {role} 会话绑定",
            summary=f"旧会话 {mask_session_id(row['prior_id'])} -> 新会话 {mask_session_id(row['target_id'])}",
            outcome="used",
            project_id="",
            desktop_session=int(caller.session_id or 0),
            roles=[{"name": str(role), "is_lead": False}],
            meta={"request_id": request_id},
            decided_at=now_ts,
        )

    service._shared_setup_active = True
    service.set_operation_grant(grant)
    try:
        with service._with_proof_consumer(commit, state_guard=guard):
            service.bind(role=role, harness=binding["harness"], host=binding["host"], session_id=row["target_id"],
                         account=binding["account"], workspace=binding["workspace"], host_version=binding["host_version"],
                         transport=binding["transport"], evidence=evidence, verified=True,
                         capabilities=json.loads(binding.get("capabilities_json") or "[]"),
                         manifest_hash=binding.get("manifest_hash") or "", actor="codex")
    finally:
        service.set_operation_grant(None)
        service._shared_setup_active = False
    return {"ok": True, "state": "committed", "bindingGeneration": card["rebind"]["newGeneration"]}
