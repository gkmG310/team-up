"""Coordinator lease management and low-privilege worker runner for TeamUpVerifier."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
import json
from datetime import datetime
import sys
import time
import os
from pathlib import Path
import re
import secrets
import sqlite3
from typing import Any

_SID_RE = re.compile(r"S-1-(?:\d+-)*\d+")
_HEX64_RE = re.compile(r"[a-f0-9]{64}")
LEASE_SECONDS = 300
STOP_GRACE = 10
SALVAGE_CLOSEOUT_GRACE = 60


def _time_epoch(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()

TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS native_verify_leases("
    "lease_id TEXT PRIMARY KEY,"
    "task_id TEXT NOT NULL,"
    "role TEXT NOT NULL,"
    "attempt_no TEXT NOT NULL,"
    "worktree_root TEXT NOT NULL,"
    "worktree_sha256 TEXT NOT NULL,"
    "config_sha256 TEXT NOT NULL,"
    "material_json TEXT NOT NULL,"
    "expected_dev TEXT NOT NULL,"
    "expected_ino TEXT NOT NULL,"
    "run_id TEXT NOT NULL,"
    "state TEXT NOT NULL,"
    "result_json TEXT NOT NULL DEFAULT '{}',"
    "created_at TEXT NOT NULL,"
    "updated_at TEXT NOT NULL)"
)


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(TABLE_SQL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_native_verify_lookup "
        "ON native_verify_leases(task_id, role, attempt_no, state)"
    )


_PIN_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS native_verify_pin_intents ("
    "lease_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, role TEXT NOT NULL, "
    "attempt_no TEXT NOT NULL, commit_sha TEXT NOT NULL, UNIQUE(task_id,role,attempt_no))"
)


def reserve_pin(service, lease, commit):
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
        raise ValueError("native verifier reserved commit is invalid")
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM native_verify_leases WHERE lease_id=? AND state='finished'",
            (lease["lease_id"],),
        ).fetchone():
            raise PermissionError("native verifier lease is stale")
        conn.execute(_PIN_SCHEMA)
        conn.execute("INSERT INTO native_verify_pin_intents VALUES (?,?,?,?,?)",
                     (lease["lease_id"], lease["task_id"], lease["role"], lease["attempt_no"], commit))
        conn.execute("COMMIT")


def consume_pin(conn, attempt, pinned, now):
    hooks = pinned.get("verificationHooks") or {}
    if hooks.get("declarativeAttestation") != "independent_low_priv_verifier_bound":
        return
    pins = conn.execute(
        "SELECT p.lease_id FROM native_verify_pin_intents p JOIN native_verify_leases l ON l.lease_id=p.lease_id "
        "WHERE p.task_id=? AND p.role=? AND p.attempt_no=? AND p.commit_sha=? "
        "AND l.run_id=? AND l.config_sha256=? AND l.worktree_sha256=?",
        (attempt["task_id"], attempt["role"], attempt["attempt_no"], pinned["commit"],
         hooks["declarativeRunId"], hooks["declarativeConfigSha256"], hooks["declarativeWorktreeSha256"]),
    ).fetchall()
    if len(pins) != 1 or not consume_lease_in_tx(conn, lease_id=pins[0][0], updated_at=now):
        raise PermissionError("native verifier pin is stale")
    conn.execute("DELETE FROM native_verify_pin_intents WHERE lease_id=?", (pins[0][0],))


def recover_pin(service, attempt):
    from .attempt_worktree import unpin_worktree_ref

    key = attempt["task_id"], attempt["role"], attempt["attempt_no"]
    with service.store.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_verify_pin_intents'").fetchone():
            return
        intent = conn.execute(
            "SELECT lease_id,commit_sha FROM native_verify_pin_intents WHERE task_id=? AND role=? AND attempt_no=?", key,
        ).fetchone()
    if not intent:
        return
    latest = service.attempt(key[0], key[1], int(key[2]))
    meta = json.loads(latest["worktree_json"] or "{}")
    if (latest["state"] == "handed_back" or meta.get("commit")
            or str(service.branch(key[0], key[1])["current_attempt"]) != str(key[2])):
        raise PermissionError("native verifier pin has conflicting handback state")
    root, acl, frozen = service._manual_worktree_acl(latest)
    acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
    broker_receipt = ""
    if meta.get("execution_origin") == "headless_cli":
        from .headless_coordinator import _lease

        run_id = _lease(latest).get("run")
        if not isinstance(run_id, str) or not _HEX64_RE.fullmatch(run_id):
            raise PermissionError("native verifier pin has no bound broker lease")
        broker_receipt = "teamup-headless-" + run_id[:20] + ".json"
    unpin_worktree_ref(Path(meta["staging_repo"]), root, meta["branch"], meta["base"],
                       expected_commit=intent[1], broker_receipt=broker_receipt)
    with service.store.connect() as conn:
        conn.execute(
            "DELETE FROM native_verify_pin_intents WHERE lease_id=? AND commit_sha=?",
            tuple(intent),
        )


def verifier_sid_from_deployment(deployment: Mapping[str, Any] | None) -> str:
    if not isinstance(deployment, Mapping):
        return ""
    sid = deployment.get("verifier_client_sid")
    if not isinstance(sid, str):
        return ""
    sid = sid.strip()
    return sid if _SID_RE.fullmatch(sid) else ""


def validate_distinct_verifier_sid(deployment: Mapping[str, Any], actual_service_sid: str = "") -> str:
    sid = verifier_sid_from_deployment(deployment)
    if not sid:
        return ""
    peer_sids = {
        str(deployment.get("service_sid") or "").strip(),
        str(deployment.get("acceptor_client_sid") or "").strip(),
        str(deployment.get("approval_client_sid") or "").strip(),
        str(deployment.get("dsh_medium_client_sid") or "").strip(),
        str(deployment.get("desktop_sid") or "").strip(),
        str(actual_service_sid or "").strip(),
    }
    peer_sids.update(
        str(x).strip()
        for x in (deployment.get("allowed_mcp_client_sids") or ())
        if isinstance(x, str) and x.strip()
    )
    peer_sids.discard("")
    if sid in peer_sids:
        from .core import DomainError, EXIT_BLOCKED

        raise DomainError(
            "verifier_identity_denied",
            "verifier_client_sid 必须与 Coordinator、Signer 与 Desktop 账户严格隔离",
            exit_code=EXIT_BLOCKED,
        )
    return sid


def _row_to_dict(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    cols = (
        "lease_id", "task_id", "role", "attempt_no", "worktree_root",
        "worktree_sha256", "config_sha256", "material_json",
        "expected_dev", "expected_ino", "run_id", "state",
        "result_json", "created_at", "updated_at",
    )
    return dict(zip(cols, tuple(row)))


def get_finished_lease(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    role: str,
    attempt_no: str,
    worktree_sha256: str,
    config_sha256: str,
) -> dict[str, Any] | None:
    ensure_table(conn)
    rows = conn.execute(
        "SELECT lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
        "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at "
        "FROM native_verify_leases "
        "WHERE task_id=? AND role=? AND attempt_no=? AND worktree_sha256=? AND config_sha256=? AND state='finished' "
        "ORDER BY created_at DESC",
        (str(task_id), str(role), str(attempt_no), str(worktree_sha256), str(config_sha256)),
    )
    from .verifier_sandbox import lease_package_sid

    for row in rows:
        lease = _row_to_dict(row)
        receipt = json.loads(lease["result_json"])
        if ((sid := receipt.get("sandboxSid"))
                and receipt.get("passed") is True
                and receipt.get("verifyRunId") == lease["run_id"]
                and receipt.get("verifyWorktreeSha256") == worktree_sha256
                and receipt.get("verifyConfigSha256") == config_sha256
                and sid == lease_package_sid(lease["run_id"])):
            return lease
    return None


def consume_lease_in_tx(conn: sqlite3.Connection, *, lease_id: str, updated_at: str) -> bool:
    cur = conn.execute(
        "UPDATE native_verify_leases SET state='consumed', updated_at=? WHERE lease_id=? AND state='finished'",
        (str(updated_at), str(lease_id)),
    )
    return cur.rowcount == 1


def enqueue_pending_lease(
    service: Any,
    *,
    task_id: str,
    role: str,
    attempt_no: str,
    worktree_root: str,
    worktree_sha256: str,
    material: Mapping[str, Any],
    expected_root: tuple[int, int],
    prepare_acl: Callable[[str], None],
    bind_intent: Callable[[sqlite3.Connection, str], None] | None = None,
) -> dict[str, Any]:
    from .core import canonical, utcnow
    from .verifier_node import require_installed, uses_node

    if uses_node(material):
        deployment, _ = service._load_deployment()
        if not deployment:
            raise PermissionError("verifier_node_identity_unverified")
        require_installed(deployment)
    now = utcnow()
    config_sha = str(material.get("configSha256") or "")
    mat_json = canonical(dict(material))
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_table(conn)
            existing = conn.execute(
                "SELECT lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
                "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at "
                "FROM native_verify_leases "
                "WHERE task_id=? AND role=? AND attempt_no=? AND worktree_sha256=? AND config_sha256=? "
                "AND state IN ('preparing', 'pending', 'claimed') ORDER BY created_at DESC LIMIT 1",
                (str(task_id), str(role), str(attempt_no), str(worktree_sha256), config_sha),
            ).fetchone()
            if existing is not None:
                if bind_intent is not None:
                    bind_intent(conn, existing[0])
                conn.execute("COMMIT")
                return _row_to_dict(existing)
            lease_id = "nv-" + secrets.token_hex(16)
            run_id = secrets.token_hex(32)
            conn.execute(
                "INSERT INTO native_verify_leases("
                "lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
                "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'preparing', '{}', ?, ?)",
                (
                    lease_id, str(task_id), str(role), str(attempt_no), str(worktree_root),
                    str(worktree_sha256), config_sha, mat_json,
                    str(expected_root[0]), str(expected_root[1]), run_id, now, now,
                ),
            )
            if bind_intent is not None:
                bind_intent(conn, lease_id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    # The intent is durable before touching ACLs. An incomplete grant is never leasable.
    prepare_acl(run_id)
    with service.store.connect() as conn:
        cursor = conn.execute(
            "UPDATE native_verify_leases SET state='pending',updated_at=? WHERE lease_id=? AND state='preparing'",
            (utcnow(), lease_id),
        )
        if cursor.rowcount != 1:
            raise PermissionError("verifier_lease_changed")
    return {"lease_id": lease_id, "run_id": run_id, "state": "pending"}


def _verify_deadline(conn, lease_id, updated, task_id, role, attempt_no):
    deadline = _time_epoch(updated) + LEASE_SECONDS
    link = conn.execute(
        "SELECT native_delivery_json FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
        (task_id, role, attempt_no),
    ).fetchone()
    delivery = json.loads(link[0] or "{}") if link else {}
    if isinstance(delivery, dict) and delivery.get("salvageVerifierLeaseId") == lease_id:
        return min(deadline, delivery["deadline"] - STOP_GRACE - SALVAGE_CLOSEOUT_GRACE)
    return deadline


def node_lease_access(service, material, run_id, *, grant):
    from .verifier_node import lease_access, uses_node

    if uses_node(material):
        from .verifier_sandbox import lease_package_sid

        deployment, _ = service._load_deployment()
        if not deployment:
            raise PermissionError("verifier_node_identity_unverified")
        lease_access(deployment, lease_package_sid(run_id), grant=grant)


def recover_expired_leases(service, verifier_sid, *, stopped_lease=None):
    """Revoke every expired lease before a new grant can reuse its attempt."""
    from .core import DomainError, utcnow

    with service.store.connect() as conn:
        ensure_table(conn)
        rows = conn.execute(
            "SELECT lease_id,task_id,role,attempt_no,worktree_root,expected_dev,expected_ino,state,updated_at,run_id,result_json,material_json "
            "FROM native_verify_leases WHERE state IN ('preparing','pending','claimed')",
        ).fetchall()
        deadlines = {
            row[0]: _verify_deadline(conn, row[0], row[8], row[1], row[2], row[3]) for row in rows
        }
    for row in rows:
        lease_id, task_id, role, number, worktree, dev, ino, state, updated, run_id, result_json, material = row
        if state == "claimed" and (
            stopped_lease != (lease_id, run_id) or json.loads(result_json).get("namedJob") is not True
        ):
            continue
        if time.time() < deadlines[lease_id] + STOP_GRACE:
            continue
        try:
            node_lease_access(service, json.loads(material), run_id, grant=False)
            attempt = service.attempt(task_id, role, int(number))
            root, acl, frozen = service._manual_worktree_acl(attempt)
            if str(root) != worktree or frozen != (int(dev), int(ino)):
                continue
            from .verifier_sandbox import lease_package_sid

            acl.revoke_sid(root, verifier_sid, expected_root=frozen,
                           **({"package_sid": lease_package_sid(run_id)} if isinstance(getattr(acl, "readonly_mounts", None), dict)
                               and acl.readonly_mounts else {}))
            acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        except (DomainError, ValueError, OSError, TypeError):
            continue
        with service.store.connect() as conn:
            changed = conn.execute(
                "UPDATE native_verify_leases SET state='rejected',result_json=?,updated_at=? "
                "WHERE lease_id=? AND state=? AND updated_at=?",
                ('{"reasonCode":"verify_lease_expired"}', utcnow(), lease_id, state, updated),
            ).rowcount
        if state == "claimed" and changed == 1:
            return True
    return False


def _verify_caller_is_verifier(service: Any, caller_token: Any) -> tuple[dict[str, Any], str] | tuple[None, str]:
    from .admin_auth import AdminTokenContext, matches_service_worker_identity

    dep = getattr(service, "_deployment", None)
    if not isinstance(dep, Mapping):
        dep, _ = service._load_deployment()
    if dep.get("production_mode") is not True:
        return None, "verifier_disabled"
    verifier_sid = verifier_sid_from_deployment(dep)
    if not verifier_sid:
        return None, "verifier_unconfigured"
    try:
        validate_distinct_verifier_sid(dep)
    except Exception:
        return None, "verifier_identity_denied"
    if (not isinstance(caller_token, AdminTokenContext) or caller_token.app_container is not False
            or not matches_service_worker_identity(caller_token, verifier_sid, production=True,
                                                  source="windows_named_pipe_client_token")):
        return None, "verifier_scope_denied"
    return dict(dep), verifier_sid


def handle_rpc(service: Any, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
    """Handle verify_take / verify_status / verify_finish from TeamUpVerifier."""
    from .core import canonical, utcnow
    from .verify_hooks import VerifyHookError, compute_worktree_content_sha256, valid_verify_failure

    dep, auth_err = _verify_caller_is_verifier(service, caller_token)
    if dep is None:
        return {"ok": False, "code": auth_err}
    verifier_sid = auth_err
    op = str(req.get("op") or "").strip().lower()

    if op == "verify_take":
        if not set(req) <= {"op", "worker_id"}:
            return {"ok": False, "code": "verifier_bad_request"}
        recover_expired_leases(service, verifier_sid)
        now = utcnow()
        with service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ensure_table(conn)
                active = conn.execute(
                    "SELECT lease_id,run_id,updated_at,result_json,task_id,role,attempt_no FROM native_verify_leases "
                    "WHERE state='claimed' ORDER BY created_at LIMIT 1"
                ).fetchone()
                if active is not None:
                    deadline = _verify_deadline(conn, active[0], active[2], *active[4:])
                    conn.execute("COMMIT")
                    response = {"ok": True, "lease": None}
                    if time.time() >= deadline + STOP_GRACE:
                        if json.loads(active[3]).get("namedJob") is True:
                            response["expiredLease"] = {"leaseId": active[0], "runId": active[1]}
                        else:
                            response["code"] = "verify_legacy_claim_stop_unverified"
                    return response
                rows = conn.execute(
                    "SELECT lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
                    "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at "
                    "FROM native_verify_leases WHERE state='pending' ORDER BY created_at ASC,lease_id ASC"
                ).fetchall()
                for row in rows:
                    lease = _row_to_dict(row)
                    scope = (lease["task_id"], lease["role"], lease["attempt_no"])
                    if time.time() >= _verify_deadline(conn, lease["lease_id"], lease["updated_at"], *scope):
                        continue
                    try:
                        # No other lease is claimed. Keep the runtime grant
                        # stable throughout this worker's pinned execution.
                        node_lease_access(service, json.loads(lease["material_json"]), lease["run_id"], grant=True)
                    except (OSError, ValueError, KeyError):
                        conn.execute(
                            "UPDATE native_verify_leases SET result_json=? WHERE lease_id=? AND state='pending'",
                            ('{"reasonCode":"verifier_node_acl_unverified"}', lease["lease_id"]),
                        )
                        continue
                    break
                else:
                    conn.execute("COMMIT")
                    return {"ok": True, "lease": None}
                cur = conn.execute(
                    "UPDATE native_verify_leases SET state='claimed', updated_at=?, result_json=? "
                    "WHERE lease_id=? AND state='pending'",
                    (now, '{"namedJob":true}', lease["lease_id"]),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return {"ok": True, "lease": None}
                deadline = _verify_deadline(conn, lease["lease_id"], now, *scope)
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "lease": {
                        "leaseId": lease["lease_id"],
                        "taskId": lease["task_id"],
                        "role": lease["role"],
                        "attemptNo": lease["attempt_no"],
                        "worktreeRoot": lease["worktree_root"],
                        "worktreeSha256": lease["worktree_sha256"],
                        "configSha256": lease["config_sha256"],
                        "expectedDev": int(lease["expected_dev"]),
                        "expectedIno": int(lease["expected_ino"]),
                        "runId": lease["run_id"],
                        "verifyMaterial": json.loads(lease["material_json"]),
                        "deadline": deadline,
                    },
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise

    if op == "verify_status":
        if not set(req) <= {"op"}:
            return {"ok": False, "code": "verifier_bad_request"}
        counts = {"pending": 0, "claimed": 0, "finished": 0, "consumed": 0, "rejected": 0}
        with service.store.connect() as conn:
            ensure_table(conn)
            for st, cnt in conn.execute("SELECT state, COUNT(*) FROM native_verify_leases GROUP BY state"):
                if str(st) in counts:
                    counts[str(st)] = int(cnt)
        return {"ok": True, "counts": counts}

    if op == "verify_finish":
        if not set(req) <= {"op", "leaseId", "runId", "result", "expiredJobStopped"}:
            return {"ok": False, "code": "verifier_bad_request"}
        lease_id = str(req.get("leaseId") or "").strip()
        run_id = str(req.get("runId") or "").strip()
        result = req.get("result")
        if not lease_id or not _HEX64_RE.fullmatch(run_id):
            return {"ok": False, "code": "verifier_bad_request"}
        if "expiredJobStopped" in req:
            if req["expiredJobStopped"] is not True or "result" in req:
                return {"ok": False, "code": "verifier_bad_request"}
            if recover_expired_leases(service, verifier_sid, stopped_lease=(lease_id, run_id)):
                return {"ok": True, "state": "rejected", "reasonCode": "verify_lease_expired"}
            return {"ok": False, "code": "verify_lease_stale"}
        if not isinstance(result, Mapping):
            return {"ok": False, "code": "verifier_bad_request"}

        with service.store.connect() as conn:
            ensure_table(conn)
            row = conn.execute(
                "SELECT lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
                "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at "
                "FROM native_verify_leases WHERE lease_id=?",
                (lease_id,),
            ).fetchone()
            if row is None:
                return {"ok": False, "code": "verify_lease_unknown"}
            lease = _row_to_dict(row)
            cutoff = _verify_deadline(conn, lease_id, lease["updated_at"],
                                      lease["task_id"], lease["role"], lease["attempt_no"])
        if lease["state"] != "claimed" or lease["run_id"] != run_id or time.time() >= cutoff:
            return {"ok": False, "code": "verify_lease_stale"}

        wt_root = Path(lease["worktree_root"])
        expected_root = (int(lease["expected_dev"]), int(lease["expected_ino"]))
        material = json.loads(lease["material_json"])

        # The toolchain grant is independent of the worktree's availability.
        try:
            node_lease_access(service, material, run_id, grant=False)
        except (OSError, ValueError, KeyError):
            return {"ok": False, "code": "verify_worktree_acl_cleanup_pending"}
        # Always revoke verifier ACL before inspecting final sealed tree integrity.
        attempt = service.attempt(lease["task_id"], lease["role"], int(lease["attempt_no"]))
        if not attempt:
            return {"ok": False, "code": "verify_worktree_identity_mismatch"}
        acl_err = ""
        try:
            pinned_root, acl, pinned_identity = service._manual_worktree_acl(attempt)
            if pinned_root != wt_root or pinned_identity != expected_root:
                return {"ok": False, "code": "verify_worktree_identity_mismatch"}
            from .verifier_sandbox import lease_package_sid

            acl.revoke_sid(wt_root, verifier_sid, expected_root=expected_root,
                           **({"package_sid": lease_package_sid(run_id)} if isinstance(getattr(acl, "readonly_mounts", None), dict)
                               and acl.readonly_mounts else {}))
            acl.verify(wt_root, writable=False, expected_root=expected_root, require_no_write_handles=True)
        except Exception:
            from .headless_coordinator import _lease
            from .verifier_node import uses_node

            if uses_node(material) or _lease(attempt).get("salvageVerifierLeaseId") == lease_id:
                # Preserve the claimed lease for named-job reap and ACL retry.
                return {"ok": False, "code": "verify_worktree_acl_cleanup_pending"}
            acl_err = "verify_worktree_acl_violation"

        actual_wt_sha = ""
        if not acl_err:
            try:
                actual_wt_sha = compute_worktree_content_sha256(wt_root, deadline_epoch=cutoff)
            except VerifyHookError as exc:
                acl_err = exc.code or "verify_hook_config_invalid"

        mutated = bool(acl_err) or (actual_wt_sha != lease["worktree_sha256"])
        passed = bool(result.get("ok") is True and result.get("passed") is True)
        cfg_ok = str(result.get("verifyConfigSha256") or "") == lease["config_sha256"]
        run_ok = str(result.get("verifyRunId") or "") == run_id
        wt_ok = str(result.get("verifyWorktreeSha256") or "") == lease["worktree_sha256"]
        vreq = result.get("verifyRequiredPassed")
        vcnt = result.get("verifyPassedCount")
        min_req = int(material.get("minRequired") or 0)
        counts_ok = (
            type(vreq) is int
            and type(vcnt) is int
            and vreq == min_req
            and vcnt >= vreq
        )
        from .verifier_sandbox import lease_package_sid

        isolated = result.get("sandboxSid") == lease_package_sid(run_id)
        accepted = (not mutated and passed and cfg_ok and run_ok and wt_ok and counts_ok
                    and isolated and time.time() < cutoff)
        reason_code = ""
        if not accepted:
            if mutated:
                reason_code = acl_err or "verify_worktree_mutated"
            else:
                raw_reason = str(result.get("reasonCode") or "").strip()
                reason_code = raw_reason if raw_reason in (
                    "verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid",
                    "cancelled", "verifier_isolation_unavailable", "native_verifier_tool_unavailable"
                ) else "verify_hook_failed"

        stored_result = {
            "passed": bool(accepted),
            "reasonCode": reason_code,
            "verifyRunId": run_id,
            "verifyConfigSha256": lease["config_sha256"],
            "verifyWorktreeSha256": lease["worktree_sha256"],
            "verifyRequiredPassed": vreq if type(vreq) is int else 0,
            "verifyPassedCount": vcnt if type(vcnt) is int else 0,
            "sandboxSid": result.get("sandboxSid") if isolated else "",
            **({"verifyFailure": result["verifyFailure"]} if isolated
               and valid_verify_failure(result.get("verifyFailure")) else {}),
        }
        now = utcnow()
        new_state = "finished" if accepted else "rejected"
        with service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE native_verify_leases SET state=?, result_json=?, updated_at=? "
                    "WHERE lease_id=? AND state='claimed'",
                    (new_state, canonical(stored_result), now, lease_id),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return {"ok": False, "code": "verify_lease_stale"}
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES(?, ?, ?, ?, 'verifier', ?)",
                    (
                        now,
                        "native_verify.finished" if accepted else "native_verify.rejected",
                        lease["task_id"],
                        lease["role"],
                        canonical({
                            "leaseId": lease_id,
                            "runId": run_id,
                            "state": new_state,
                            "reasonCode": reason_code,
                            "verifyConfigSha256": lease["config_sha256"],
                            "verifyWorktreeSha256": lease["worktree_sha256"],
                        }),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        if not accepted:
            if (attempt["state"] in ("claimed", "delivered", "needs_verification")
                    and attempt.get("write_state") not in ("stopped", "closed")):
                service._hold_manual_worktree(attempt, reason_code=reason_code)
            return {"ok": True, "state": "rejected", "leaseId": lease_id, "reasonCode": reason_code}
        return {"ok": True, "state": "finished", "leaseId": lease_id}

    return {"ok": False, "code": "unknown_coordinator_op"}


def validate_native_verify_material(material):
    from .verify_hooks import VerifyHookError, _validate_card_argv_safety

    if not isinstance(material, Mapping) or not material.get("checks"):
        raise VerifyHookError("verify_hook_config_invalid")
    for check in material["checks"]:
        tool = check["command"][0].casefold()
        if tool in ("node", "node.exe"):
            try:
                _validate_card_argv_safety(check["command"])
            except ValueError:
                raise VerifyHookError("verify_hook_config_invalid") from None
        elif tool not in {"python", "python.exe", "python3", "python3.exe"}:
            raise VerifyHookError("native_verifier_tool_unavailable")


def execute_lease(
    lease: Mapping[str, Any],
    *,
    allowed_executables: Iterable[str] | None = None,
    cancelled=None,
    node_deployment: tuple[Path, str, str] | None = None,
) -> dict[str, Any]:
    """Execute declarative verifyMaterial inside the sealed lease job."""
    from .admin_auth import directory_physical_identity
    from .readable_diff import redact_secrets_only
    from .verify_hooks import (
        VerifyHookError, _is_reparse_or_symlink, run_lease_verify_hooks, verify_failure_from_checks, vite_verification_argv,
    )

    wt_root = Path(str(lease.get("worktreeRoot") or ""))
    run_id = str(lease.get("runId") or "")
    cfg_sha = str(lease.get("configSha256") or "")
    wt_sha = str(lease.get("worktreeSha256") or "")
    fail_base = {
        "ok": False,
        "passed": False,
        "verifyRunId": run_id,
        "verifyConfigSha256": cfg_sha,
        "verifyWorktreeSha256": wt_sha,
        "verifyPassedCount": 0,
        "verifyRequiredPassed": 0,
    }
    if not wt_root.is_dir() or _is_reparse_or_symlink(wt_root):
        return {**fail_base, "reasonCode": "verify_hook_config_invalid", "failedSummary": "worktree_missing_or_reparse"}
    try:
        ident = directory_physical_identity(str(wt_root))
        if int(ident["dev"]) != int(lease["expectedDev"]) or int(ident["ino"]) != int(lease["expectedIno"]):
            return {**fail_base, "reasonCode": "verify_hook_config_invalid", "failedSummary": "worktree_identity_mismatch"}
    except Exception:
        return {**fail_base, "reasonCode": "verify_hook_config_invalid", "failedSummary": "worktree_identity_unavailable"}

    from .headless_job import run_headless_process
    from .verifier_node import pinned_toolchain, uses_node
    from .verifier_sandbox import (
        appcontainer_profile, isolated_python_argv, lease_job_name, lease_profile_name, verification_environment,
        verification_temp,
    )

    try:
        validate_native_verify_material(lease["verifyMaterial"])
        remaining = float(lease["deadline"]) - time.time()
        if not 0 < remaining <= LEASE_SECONDS:
            raise VerifyHookError("verify_hook_timeout")
        deadline_mono = time.monotonic() + remaining
        system_root = Path(os.environ["SystemRoot"])
        python = Path(sys.executable).resolve(strict=True)
        with (appcontainer_profile(lease_profile_name(run_id), provision=True, disposable=True) as sandbox,
              ExitStack() as runtime_holds):
            env = verification_environment(sandbox, system_root)
            node_tools = None
            if uses_node(lease["verifyMaterial"]):
                if node_deployment is None:
                    raise VerifyHookError("native_verifier_tool_unavailable")
                node_tools = runtime_holds.enter_context(pinned_toolchain(*node_deployment, sandbox.sid))

            def run(argv, cwd, *, python_paths=(), **kwargs):
                if node_tools and argv[0] == "node":
                    node, bridge = node_tools
                    temp = verification_temp(sandbox)
                    isolated_argv = vite_verification_argv(
                        node, argv[1:], root=wt_root, cwd=Path(cwd), temp=temp, bridge=bridge, isolated=True,
                    )
                    if isolated_argv is None:
                        isolated_argv = [str(node), "--preserve-symlinks", "--preserve-symlinks-main",
                                         *(str(temp) if arg == "<temp>" else arg for arg in argv[1:])]
                elif Path(argv[0]).resolve(strict=True) == python:
                    isolated_argv = isolated_python_argv(python, argv[1:], python_paths, root=wt_root, cwd=Path(cwd))
                else:
                    raise PermissionError("native_verifier_tool_unavailable")
                # Both tools run in the same zero-capability lease AppContainer and named Job.
                return run_headless_process(
                    isolated_argv, cwd, **kwargs, env=env, appcontainer=sandbox, job_name=lease_job_name(run_id),
                )
            raw = run_lease_verify_hooks(
                wt_root, lease.get("verifyMaterial"), allowed_executables=allowed_executables,
                deadline_mono=deadline_mono, cancelled=cancelled, windows_runner=run,
                **({"readonly_mounts": lease["verifyMaterial"]["readonlyMounts"]}
                   if lease["verifyMaterial"].get("readonlyMounts") else {}),
            )
            sandbox_sid = sandbox.sid
    except VerifyHookError as exc:
        return {**fail_base, "reasonCode": exc.code, "failedSummary": exc.code}
    except (OSError, ValueError, KeyError):
        return {**fail_base, "reasonCode": "verifier_isolation_unavailable", "failedSummary": ""}

    failure = verify_failure_from_checks(raw, require_all=True, worktree_root=wt_root)
    return {
        **({"verifyFailure": failure} if failure else {}),
        "ok": bool(raw.get("ok")),
        "passed": bool(raw.get("passed")),
        "reasonCode": str(raw.get("reasonCode") or ""),
        "verifyRunId": run_id,
        "verifyConfigSha256": str(raw.get("configSha256") or cfg_sha),
        "verifyWorktreeSha256": str(raw.get("worktreeSha256") or wt_sha),
        "verifyPassedCount": int(raw.get("passedCount") or 0),
        "verifyRequiredPassed": int(raw.get("requiredPassedCount") or 0),
        "sandboxSid": sandbox_sid,
        "failedSummary": redact_secrets_only(str(raw.get("failedSummary") or ""))[:400],
    }


def run_once(
    rpc_call: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    worker_id: str = "TeamUpVerifier",
    allowed_executables: Iterable[str] | None = None,
    cancelled=None,
    node_deployment: tuple[Path, str, str] | None = None,
) -> dict[str, Any] | None:
    """Poll one pending native verify lease, execute it, and return verify_finish response (or None if idle)."""
    taken = rpc_call({"op": "verify_take", "worker_id": worker_id})
    if not isinstance(taken, Mapping) or taken.get("ok") is not True:
        return None
    from .verifier_sandbox import reap_lease_profile

    expired = taken.get("expiredLease")
    if isinstance(expired, Mapping):

        if not reap_lease_profile(expired["runId"]):
            return None
        return rpc_call({
            "op": "verify_finish", "leaseId": expired["leaseId"], "runId": expired["runId"],
            "expiredJobStopped": True,
        })
    lease = taken.get("lease")
    if not isinstance(lease, Mapping):
        return None
    result = execute_lease(
        lease, allowed_executables=allowed_executables, cancelled=cancelled,
        **({"node_deployment": node_deployment} if node_deployment is not None else {}),
    )
    if not reap_lease_profile(lease["runId"]):
        return None
    return rpc_call({
        "op": "verify_finish",
        "leaseId": lease["leaseId"],
        "runId": lease["runId"],
        "result": result,
    })
