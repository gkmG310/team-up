"""Transactional CLI re-pin ledger; caller authenticates pipe principals.

The coordinator, not a Medium client, must supply the protected initial pin and
the independent `observe` context manager. observe(role) must pin and inspect
the files, ACL and publisher without executing the CLI and yield exact identity.
Unverified or unavailable observations must raise and fail closed.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

from .core import TERMINAL_TASK_STATES, canonical, digest

_HASH = re.compile(r"[a-f0-9]{64}\Z")
_REQUEST = re.compile(r"repin-[a-f0-9]{32}\Z")
_ROLES = {"dsh": {"asarSha256"}, "zcode": {"entrySha256", "providerSha256"}}
_TTL_MAX = 600


def enrolled_pin(service, role):
    """Only the installed, service-verified registration supplies the base pin."""
    pin = getattr(service, "_headless_installed_pins", {}).get(role)
    if role not in _ROLES or not isinstance(pin, dict):
        raise ValueError("repin_role_unavailable")
    return _pin(role, pin)


def runtime_idle(role):
    """Require the installed host to be closed while its resource pin is replaced."""
    if os.name != "nt" or role not in _ROLES:
        return False
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("process", wintypes.DWORD),
            ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
            ("image", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    snapshot.restype = wintypes.HANDLE
    first, next_process = kernel.Process32FirstW, kernel.Process32NextW
    for function in (first, next_process):
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        function.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    handle = snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if not handle or handle == ctypes.c_void_p(-1).value:
        return False
    image = {"dsh": "deepseek harness.exe", "zcode": "zcode.exe"}[role]
    entry = ProcessEntry()
    entry.size = ctypes.sizeof(entry)
    try:
        if not first(handle, ctypes.byref(entry)):
            return False
        while True:
            if entry.image.casefold() == image:
                return False
            if not next_process(handle, ctypes.byref(entry)):
                return ctypes.get_last_error() == 18  # ERROR_NO_MORE_FILES
    finally:
        close(handle)


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cli_repin_requests'").fetchone()


def runtime_pin(conn, role, initial_pin):
    if not _exists(conn):
        return {"generation": 0, "pin": _pin(role, initial_pin)}
    return effective(conn, role, initial_pin)


def desktop_pin(public_dir, role, *, descriptor=None, credential=None):
    """Read the effective pin through the authenticated runner protocol."""
    from .admin_auth import call_admin_pipe, load_coordinator_client, verify_protected_path

    public_dir = Path(public_dir)
    if descriptor is None:
        descriptor = load_coordinator_client(public_dir)
    if not descriptor:
        raise PermissionError("repin_role_unavailable")
    if credential is None:
        registration = public_dir / "headless-runner.json"
        if not verify_protected_path(registration):
            raise PermissionError("repin_role_unavailable")
        credential = json.loads(registration.read_bytes()).get("credential")
    if not isinstance(credential, str) or not _HASH.fullmatch(credential):
        raise PermissionError("repin_role_unavailable")
    reply = call_admin_pipe(
        descriptor["coordinator_pipe"],
        {"op": "headless_cli_pin", "role": role, "runnerProof": credential, "runId": secrets.token_hex(32)},
        timeout_sec=min(4.0, descriptor["pipe_io_timeout_sec"]),
        expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
        require_server_identity=True,
    )
    if not isinstance(reply, dict) or not reply.get("ok") or type(reply.get("generation")) is not int or reply["generation"] < 0:
        raise PermissionError("repin_role_unavailable")
    return _pin(role, reply["cliPin"]), reply["generation"]


def observe_candidate(service, role):
    from .cli_trust import inspect_repin_candidate

    return inspect_repin_candidate(role, enrolled_pin(service, role))


def pending(conn, deployment, desktop_session):
    if not _exists(conn):
        return []
    cards = []
    for (request_id,) in conn.execute(
        "SELECT request_id FROM cli_repin_requests WHERE deployment_id=? AND ledger_id=? "
        "AND desktop_session=? AND state='pending' AND expires_at>? ORDER BY expires_at LIMIT 8",
        (deployment["deployment_id"], deployment["ledger_instance_id"], desktop_session, time.time()),
    ):
        item = read_request(conn, deployment, request_id=request_id, desktop_session=desktop_session)
        if item["state"] != "pending":
            continue
        card = item["card"]
        cards.append({
            "requestId": request_id, "taskId": request_id, "tool": "cli_repin", "host": card["role"],
            "bindingGeneration": str(card["generation"]), "sessionDigest": digest(["desktop", desktop_session]),
            "displayedDigest": card["displayedDigest"], "argsSha": card["oldPinDigest"], "attempt": 0,
            "expiresAt": card["expiresAt"], "deploymentId": card["deploymentId"], "ledgerId": card["ledgerId"],
            "cliRepin": card, "artifacts": [],
        })
    return cards


def _pin(role, value):
    expected = {"path", "sha256", "version"} | _ROLES.get(role, set())
    if (role not in _ROLES or not isinstance(value, dict) or set(value) != expected
            or not isinstance(value.get("path"), str) or not Path(value["path"]).is_absolute()
            or ".." in Path(value["path"]).parts or not isinstance(value.get("version"), str)
            or not 1 <= len(value["version"]) <= 64
            or any(not isinstance(value.get(key), str) or not _HASH.fullmatch(value[key])
                   for key in {"sha256"} | _ROLES[role])):
        raise ValueError("repin_invalid_identity")
    return dict(value)


def _identity(role, value):
    if not isinstance(value, dict) or set(value) != {"pin", "files", "publisher"}:
        raise ValueError("repin_invalid_identity")
    pin = _pin(role, value["pin"])
    publisher = value["publisher"]
    files = value["files"]
    if not isinstance(publisher, str) or not publisher or len(publisher) > 512 or not isinstance(files, dict):
        raise ValueError("repin_invalid_identity")
    exe = Path(pin["path"])
    paths = {"sha256": exe}
    if role == "dsh":
        paths["asarSha256"] = exe.parent / "resources/app.asar"
    else:
        paths.update(entrySha256=exe.parent / "resources/glm/zcode.cjs",
                     providerSha256=exe.parent / "resources/config/provider/zcode-builtin.json")
    if set(files) != set(paths):
        raise ValueError("repin_invalid_identity")
    for key, path in paths.items():
        f = files[key]
        if (not isinstance(f, dict) or set(f) != {"path", "sha256", "device", "inode"}
                or f["path"] != str(path) or f["sha256"] != pin[key]
                or not isinstance(f["device"], str) or not f["device"].isdigit() or int(f["device"]) <= 0
                or not isinstance(f["inode"], str) or not f["inode"].isdigit() or int(f["inode"]) <= 0):
            raise ValueError("repin_invalid_identity")
    return {"pin": pin, "files": files, "publisher": publisher}


def ensure_tables(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS cli_repin_overlay (role TEXT PRIMARY KEY, "
                 "base_digest TEXT NOT NULL, generation INTEGER NOT NULL, pin_json TEXT NOT NULL, "
                 "pin_digest TEXT NOT NULL, request_id TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cli_repin_requests (request_id TEXT PRIMARY KEY, "
                 "role TEXT NOT NULL, deployment_id TEXT NOT NULL, ledger_id TEXT NOT NULL, "
                 "desktop_session INTEGER NOT NULL, expires_at REAL NOT NULL, "
                 "generation INTEGER NOT NULL, base_digest TEXT NOT NULL, old_digest TEXT NOT NULL, "
                 "card_json TEXT NOT NULL, displayed_digest TEXT NOT NULL, state TEXT NOT NULL, "
                 "decided_at REAL, decision_receipt TEXT, decision_sid TEXT)")


def effective(conn, role, initial_pin):
    initial = _pin(role, initial_pin)
    base_digest = digest(initial)
    row = conn.execute("SELECT base_digest,generation,pin_json,pin_digest FROM cli_repin_overlay WHERE role=?", (role,)).fetchone()
    if not row:
        return {"generation": 0, "pin": initial, "pinDigest": base_digest, "baseDigest": base_digest}
    pin = _pin(role, json.loads(row[2]))
    if row[0] != base_digest or type(row[1]) is not int or row[1] < 1 or row[3] != digest(pin):
        raise ValueError("repin_overlay_invalid")
    return {"generation": row[1], "pin": pin, "pinDigest": row[3], "baseDigest": base_digest}


def _idle(service, conn, role, verify_idle):
    # Service must freeze the role against new takes and independently confirm
    # no runner/child process remains. Ledger state alone cannot prove this.
    if not callable(verify_idle) or verify_idle(role) is not True:
        raise ValueError("repin_runtime_unverified")
    if service._unconfirmed_write_locks(binding_session_key=role, conn_override=conn):
        raise ValueError("repin_write_locked")
    for (raw,) in conn.execute("SELECT native_delivery_json FROM attempts WHERE role=?", (role,)):
        try:
            value = json.loads(raw or "{}")
        except (TypeError, ValueError):
            raise ValueError("repin_lease_unverified") from None
        if not isinstance(value, dict):
            raise ValueError("repin_lease_unverified")
        if value.get("source") == "headless_cli_job" and value.get("state") not in ("finished", "failed"):
            raise ValueError("repin_active_lease")
    if conn.execute("SELECT 1 FROM branches b JOIN tasks t ON t.task_id=b.task_id "
                    f"WHERE (b.role=? OR b.session_key=?) AND t.status NOT IN {TERMINAL_TASK_STATES} LIMIT 1",
                    (role, role)).fetchone():
        raise ValueError("repin_active_task")
    # Future approved or pending cards may freeze the old binary even before a
    # task is allocated. Malformed cards block rather than being skipped.
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_task_drafts'").fetchone()
    if table:
        rows = conn.execute("SELECT card_json FROM shared_task_drafts "
                            "WHERE state='queued' OR (state='pending' AND expires_at>?)", (time.time(),))
        for (raw,) in rows:
            try:
                card = json.loads(raw)
                plan = card["draft"]["plan"]
                if not isinstance(plan, list) or any(not isinstance(row, dict) for row in plan):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ValueError("repin_pending_unverified") from None
            if any(row.get("participant") == role for row in plan):
                raise ValueError("repin_pending_task")


def propose(service, deployment, *, role, initial_pin, desktop_session, observe, verify_idle, ttl=600,
            reuse_pending=False):
    """Trusted service calls observe; Medium supplies only the role, never pin material."""
    if (not callable(observe) or type(desktop_session) is not int or desktop_session < 1
            or type(ttl) not in (int, float) or not 0 < ttl <= _TTL_MAX
            or not isinstance(deployment, dict) or not deployment.get("deployment_id")
            or not deployment.get("ledger_instance_id")):
        raise ValueError("repin_invalid_request")
    request_id = "repin-" + secrets.token_hex(16)
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_tables(conn)
            current = effective(conn, role, initial_pin)
            _idle(service, conn, role, verify_idle)
            with observe(role) as observation:
                identity = _identity(role, observation)
                if identity["pin"]["path"] != current["pin"]["path"]:
                    raise ValueError("repin_untrusted_path")
                if all(identity["pin"][field] == current["pin"][field] for field in _ROLES[role]):
                    raise ValueError("repin_unchanged")
                if reuse_pending:
                    waiting = conn.execute(
                        "SELECT request_id FROM cli_repin_requests WHERE role=? AND deployment_id=? AND ledger_id=? "
                        "AND desktop_session=? AND generation=? AND state='pending' AND expires_at>? ORDER BY expires_at",
                        (role, deployment["deployment_id"], deployment["ledger_instance_id"],
                         desktop_session, current["generation"], time.time()),
                    )
                    for (existing_id,) in waiting:
                        item = read_request(conn, deployment, request_id=existing_id, desktop_session=desktop_session)
                        if item["state"] == "pending" and item["card"]["candidate"] == identity:
                            conn.commit()
                            return item["card"]
                expires = time.time() + ttl
                card = {"kind": "cli_repin", "requestId": request_id, "role": role,
                        "deploymentId": deployment["deployment_id"], "ledgerId": deployment["ledger_instance_id"],
                        "desktopSession": desktop_session, "expiresAt": expires,
                        "generation": current["generation"], "baseDigest": current["baseDigest"],
                        "oldPin": current["pin"], "oldPinDigest": current["pinDigest"], "candidate": identity}
                displayed = digest(card)
                conn.execute("INSERT INTO cli_repin_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',NULL,NULL,NULL)",
                             (request_id, role, card["deploymentId"], card["ledgerId"], desktop_session, expires,
                              current["generation"], current["baseDigest"], current["pinDigest"], canonical(card), displayed))
                conn.commit()
            return {**card, "displayedDigest": displayed}
        except BaseException:
            conn.rollback()
            raise


def decide(service, deployment, *, request_id, displayed_digest, decision, desktop_session, approver_sid, initial_pin, observe, verify_idle):
    """Caller must authenticate High IL approver + active desktop session first."""
    if (not isinstance(request_id, str) or not _REQUEST.fullmatch(request_id)
            or not isinstance(displayed_digest, str) or not _HASH.fullmatch(displayed_digest)
            or decision not in ("approve", "reject") or type(desktop_session) is not int
            or desktop_session < 1 or not callable(observe) or not isinstance(approver_sid, str)
            or not approver_sid or approver_sid != deployment.get("approval_client_sid")):
        raise ValueError("repin_invalid_request")
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_tables(conn)
            row = conn.execute("SELECT role,deployment_id,ledger_id,desktop_session,expires_at,generation,"
                               "base_digest,old_digest,card_json,displayed_digest,state,decision_receipt "
                               "FROM cli_repin_requests WHERE request_id=?", (request_id,)).fetchone()
            if (not row or row[1] != deployment.get("deployment_id") or row[2] != deployment.get("ledger_instance_id")
                    or row[3] != desktop_session or row[9] != displayed_digest):
                raise ValueError("repin_request_mismatch")
            card = json.loads(row[8])
            if digest(card) != row[9]:
                raise ValueError("repin_card_changed")
            if row[10] != "pending":
                # Replay is read-only; never use a changed decision to claim success.
                conn.rollback()
                return {"state": row[10], "receipt": row[11]}
            if row[4] <= time.time():
                raise ValueError("repin_expired")
            current = effective(conn, row[0], initial_pin)
            if (current["generation"] != row[5] or current["baseDigest"] != row[6]
                    or current["pinDigest"] != row[7]):
                raise ValueError("repin_stale")
            from contextlib import nullcontext
            if decision == "approve":
                _idle(service, conn, row[0], verify_idle)
            with (observe(row[0]) if decision == "approve" else nullcontext(None)) as observation:
                if decision == "approve":
                    if _identity(row[0], observation) != card["candidate"]:
                        raise ValueError("repin_identity_changed")
                    if row[4] <= time.time():
                        raise ValueError("repin_expired")
                    pin = card["candidate"]["pin"]
                    conn.execute("INSERT INTO cli_repin_overlay VALUES (?,?,?,?,?,?) "
                                 "ON CONFLICT(role) DO UPDATE SET base_digest=excluded.base_digest, "
                                 "generation=excluded.generation,pin_json=excluded.pin_json,"
                                 "pin_digest=excluded.pin_digest,request_id=excluded.request_id",
                                 (row[0], row[6], row[5] + 1, canonical(pin), digest(pin), request_id))
                state = "approved" if decision == "approve" else "rejected"
                receipt = "RPN-" + digest([request_id, displayed_digest, state])[:24]
                now = time.time()
                if conn.execute("UPDATE cli_repin_requests SET state=?,decided_at=?,decision_receipt=?,decision_sid=? "
                                "WHERE request_id=? AND state='pending' AND expires_at>?", (state, now, receipt, approver_sid, request_id, now)).rowcount != 1:
                    raise ValueError("repin_stale")
                conn.commit()
            return {"state": state, "receipt": receipt}
        except BaseException:
            conn.rollback()
            raise


def read_request(conn, deployment, *, request_id, desktop_session):
    """Read-only lost-response recovery; caller authenticates the desktop first."""
    row = conn.execute("SELECT card_json,displayed_digest,state,decision_receipt,expires_at "
                       "FROM cli_repin_requests WHERE request_id=? AND deployment_id=? AND ledger_id=? "
                       "AND desktop_session=?", (request_id, deployment["deployment_id"],
                                                  deployment["ledger_instance_id"], desktop_session)).fetchone()
    if not row:
        raise ValueError("repin_request_mismatch")
    card = json.loads(row[0])
    if digest(card) != row[1]:
        raise ValueError("repin_card_changed")
    state = "expired" if row[2] == "pending" and row[4] <= time.time() else row[2]
    return {"card": {**card, "displayedDigest": row[1]}, "state": state, "receipt": row[3]}
