"""Coordinator lease management and low-privilege worker runner for TeamUpVerifier."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from typing import Any

_SID_RE = re.compile(r"S-1-(?:\d+-)*\d+")
_HEX64_RE = re.compile(r"[a-f0-9]{64}")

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
    row = conn.execute(
        "SELECT lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
        "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at "
        "FROM native_verify_leases "
        "WHERE task_id=? AND role=? AND attempt_no=? AND worktree_sha256=? AND config_sha256=? AND state='finished' "
        "ORDER BY created_at DESC LIMIT 1",
        (str(task_id), str(role), str(attempt_no), str(worktree_sha256), str(config_sha256)),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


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
) -> dict[str, Any]:
    from .core import canonical, utcnow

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
                "AND state IN ('pending', 'claimed') ORDER BY created_at DESC LIMIT 1",
                (str(task_id), str(role), str(attempt_no), str(worktree_sha256), config_sha),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return _row_to_dict(existing)
            lease_id = "nv-" + secrets.token_hex(16)
            run_id = secrets.token_hex(32)
            conn.execute(
                "INSERT INTO native_verify_leases("
                "lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
                "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '{}', ?, ?)",
                (
                    lease_id, str(task_id), str(role), str(attempt_no), str(worktree_root),
                    str(worktree_sha256), config_sha, mat_json,
                    str(expected_root[0]), str(expected_root[1]), run_id, now, now,
                ),
            )
            conn.execute("COMMIT")
            return {
                "lease_id": lease_id,
                "task_id": str(task_id),
                "role": str(role),
                "attempt_no": str(attempt_no),
                "worktree_root": str(worktree_root),
                "worktree_sha256": str(worktree_sha256),
                "config_sha256": config_sha,
                "material_json": mat_json,
                "expected_dev": str(expected_root[0]),
                "expected_ino": str(expected_root[1]),
                "run_id": run_id,
                "state": "pending",
                "result_json": "{}",
                "created_at": now,
                "updated_at": now,
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _verify_caller_is_verifier(service: Any, caller_token: Any) -> tuple[dict[str, Any], str] | tuple[None, str]:
    from .admin_auth import AdminTokenContext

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
    if (
        not isinstance(caller_token, AdminTokenContext)
        or not caller_token.identity_complete
        or caller_token.source != "windows_named_pipe_client_token"
        or caller_token.user_sid != verifier_sid
    ):
        return None, "verifier_scope_denied"
    return dict(dep), verifier_sid


def handle_rpc(service: Any, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
    """Handle verify_take / verify_status / verify_finish from TeamUpVerifier."""
    from .core import canonical, utcnow
    from .verify_hooks import VerifyHookError, compute_worktree_content_sha256

    dep, auth_err = _verify_caller_is_verifier(service, caller_token)
    if dep is None:
        return {"ok": False, "code": auth_err}
    verifier_sid = auth_err
    op = str(req.get("op") or "").strip().lower()

    if op == "verify_take":
        if not set(req) <= {"op", "worker_id"}:
            return {"ok": False, "code": "verifier_bad_request"}
        now = utcnow()
        with service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ensure_table(conn)
                row = conn.execute(
                    "SELECT lease_id, task_id, role, attempt_no, worktree_root, worktree_sha256, config_sha256, "
                    "material_json, expected_dev, expected_ino, run_id, state, result_json, created_at, updated_at "
                    "FROM native_verify_leases WHERE state='pending' ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return {"ok": True, "lease": None}
                lease = _row_to_dict(row)
                cur = conn.execute(
                    "UPDATE native_verify_leases SET state='claimed', updated_at=? WHERE lease_id=? AND state='pending'",
                    (now, lease["lease_id"]),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return {"ok": True, "lease": None}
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
        if not set(req) <= {"op", "leaseId", "runId", "result"}:
            return {"ok": False, "code": "verifier_bad_request"}
        lease_id = str(req.get("leaseId") or "").strip()
        run_id = str(req.get("runId") or "").strip()
        result = req.get("result")
        if not lease_id or not _HEX64_RE.fullmatch(run_id) or not isinstance(result, Mapping):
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
        if lease["state"] != "claimed" or lease["run_id"] != run_id:
            return {"ok": False, "code": "verify_lease_stale"}

        wt_root = Path(lease["worktree_root"])
        expected_root = (int(lease["expected_dev"]), int(lease["expected_ino"]))
        material = json.loads(lease["material_json"])

        # Always revoke verifier ACL before inspecting final sealed tree integrity.
        _, acl = service._worktree_policy({}, saved=True)
        acl_err = ""
        try:
            acl.revoke_sid(wt_root, verifier_sid, expected_root=expected_root)
            acl.verify(wt_root, writable=False, expected_root=expected_root)
        except Exception:
            acl_err = "verify_worktree_acl_violation"

        actual_wt_sha = ""
        if not acl_err:
            try:
                actual_wt_sha = compute_worktree_content_sha256(wt_root)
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
        accepted = (not mutated) and passed and cfg_ok and run_ok and wt_ok and counts_ok
        reason_code = ""
        if not accepted:
            if mutated:
                reason_code = acl_err or "verify_worktree_mutated"
            else:
                raw_reason = str(result.get("reasonCode") or "").strip()
                reason_code = raw_reason if raw_reason in (
                    "verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid", "cancelled"
                ) else "verify_hook_failed"

        stored_result = {
            "passed": bool(accepted),
            "reasonCode": reason_code,
            "verifyRunId": run_id,
            "verifyConfigSha256": lease["config_sha256"],
            "verifyWorktreeSha256": lease["worktree_sha256"],
            "verifyRequiredPassed": vreq if type(vreq) is int else 0,
            "verifyPassedCount": vcnt if type(vcnt) is int else 0,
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
            attempt = service.attempt(lease["task_id"], lease["role"], int(lease["attempt_no"]))
            if attempt is not None:
                service._hold_manual_worktree(attempt, reason_code=reason_code)
            return {"ok": True, "state": "rejected", "leaseId": lease_id, "reasonCode": reason_code}
        return {"ok": True, "state": "finished", "leaseId": lease_id}

    return {"ok": False, "code": "unknown_coordinator_op"}


def execute_lease(
    lease: Mapping[str, Any],
    *,
    allowed_executables: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Execute declarative verifyMaterial inside sealed worktree under isolated temp/PYTHONDONTWRITEBYTECODE=1."""
    from .admin_auth import directory_physical_identity
    from .readable_diff import redact_secrets_only
    from .verify_hooks import VerifyHookError, _is_reparse_or_symlink, run_lease_verify_hooks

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

    prev_pyc = os.environ.get("PYTHONDONTWRITEBYTECODE")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        raw = run_lease_verify_hooks(
            wt_root,
            lease.get("verifyMaterial"),
            allowed_executables=allowed_executables,
        )
    except VerifyHookError as exc:
        return {**fail_base, "reasonCode": exc.code or "verify_hook_config_invalid", "failedSummary": exc.code or ""}
    finally:
        if prev_pyc is None:
            os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        else:
            os.environ["PYTHONDONTWRITEBYTECODE"] = prev_pyc

    return {
        "ok": bool(raw.get("ok")),
        "passed": bool(raw.get("passed")),
        "reasonCode": str(raw.get("reasonCode") or ""),
        "verifyRunId": run_id,
        "verifyConfigSha256": str(raw.get("configSha256") or cfg_sha),
        "verifyWorktreeSha256": str(raw.get("worktreeSha256") or wt_sha),
        "verifyPassedCount": int(raw.get("passedCount") or 0),
        "verifyRequiredPassed": int(raw.get("requiredPassedCount") or 0),
        "failedSummary": redact_secrets_only(str(raw.get("failedSummary") or ""))[:400],
    }


def run_once(
    rpc_call: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    worker_id: str = "TeamUpVerifier",
    allowed_executables: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    """Poll one pending native verify lease, execute it, and return verify_finish response (or None if idle)."""
    taken = rpc_call({"op": "verify_take", "worker_id": worker_id})
    if not isinstance(taken, Mapping) or taken.get("ok") is not True:
        return None
    lease = taken.get("lease")
    if not isinstance(lease, Mapping):
        return None
    result = execute_lease(lease, allowed_executables=allowed_executables)
    return rpc_call({
        "op": "verify_finish",
        "leaseId": lease["leaseId"],
        "runId": lease["runId"],
        "result": result,
    })
