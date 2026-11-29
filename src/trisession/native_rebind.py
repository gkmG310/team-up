"""Authenticated native rebind selection and proof connection rotation."""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import re
import sqlite3

from .approval import ApprovalQueue
from .core import DomainError, EXIT_BLOCKED
from .mcp_server import EndpointError


def _native_server(service, role, caller, *, installed=False, setup=False):
    server, _, _, _ = service._load_coordinator_mcp_tool(
        "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": role, "tool_args": {}}, caller,
        native_installed=installed, approval_setup=setup,
    )
    return server


def _installed_connection(server):
    with closing(sqlite3.connect(server.proof_db.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute("SELECT connection_id,credential_sha256,client_sid,expires_at FROM trusted_connections "
                            "WHERE endpoint_id=? AND binding_generation='1' AND conv_digest=? "
                            "AND revoked_at=''", (server.endpoint_id, server.expected_conv_digest)).fetchall()
    prefix = "OC" if server.endpoint_id == "opencode" else "DSH"
    if (len(rows) != 1 or not re.fullmatch(prefix + r"-[a-f0-9]{24}", rows[0][0])
            or not re.fullmatch(r"[a-f0-9]{64}", rows[0][1])
            or rows[0][2] != server.endpoint["allowedClientSids"][0]):
        raise DomainError("mcp_connection_untrusted", "宿主安装登记不可核验", exit_code=EXIT_BLOCKED)
    return rows[0]


def _epoch_credentials(role, installed, session, generation):
    if generation == "1":
        return installed[0], installed[1]
    scope = f"teamup-{role}-rebind:{generation}:{session}".encode("ascii")
    prefix = installed[0].split("-", 1)[0]
    connection = prefix + "-" + hmac.new(installed[0].encode("ascii"), scope, hashlib.sha256).hexdigest()[:24]
    proof = hmac.new(installed[1].encode("ascii"), scope, hashlib.sha256).hexdigest()
    return connection, hashlib.sha256(proof.encode("ascii")).hexdigest()


def prepare_connection_rotation(service, role, caller, session, generation):
    server = _native_server(service, role, caller, installed=True, setup=True)
    installed = _installed_connection(server)
    proof_db = server.proof_db.resolve(strict=True)
    ledger = service.store.db_path.resolve(strict=True)
    if proof_db.stat().st_dev != ledger.stat().st_dev or proof_db.samefile(ledger):
        raise DomainError("proof_store_invalid", "宿主证明库必须与账本同卷且相互独立", exit_code=EXIT_BLOCKED)
    connection_id, secret_sha = _epoch_credentials(role, installed, session, generation)
    session_digest = hashlib.sha256(session.encode("ascii")).hexdigest()[:12]

    def attach(conn):
        conn.execute("ATTACH DATABASE ? AS rebind_proofs", (proof_db.as_uri() + "?mode=rw",))
        if (conn.execute("PRAGMA rebind_proofs.journal_mode").fetchone()[0] != "delete"
                or conn.execute("PRAGMA rebind_proofs.synchronous").fetchone()[0] < 2):
            raise DomainError("proof_store_invalid", "宿主证明库必须使用 DELETE 和 FULL", exit_code=EXIT_BLOCKED)

    def rotate(conn):
        conn.execute("INSERT INTO rebind_proofs.trusted_connections (connection_id,endpoint_id,conv_digest,client_sid,"
                     "binding_generation,revoked_at,expires_at,credential_sha256) VALUES (?,?,?,?,?,'',?,?)",
                     (connection_id, role, session_digest, installed[2], generation, installed[3], secret_sha))

    return attach, rotate


def verify_production_registration(service, role, caller, connection_id, credential_sha):
    """A rebound ledger may restart only with both the installed and current proof epochs intact."""
    binding = service.binding(role) or {}
    if binding.get("generation") == "1":
        return False
    installed = _installed_connection(_native_server(service, role, caller, installed=True, setup=True))
    server = _native_server(service, role, caller, setup=True)
    session, generation = binding["session_id"], binding["generation"]
    expected_id, expected_sha = _epoch_credentials(role, installed, session, generation)
    with closing(sqlite3.connect(server.proof_db.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT endpoint_id,conv_digest,client_sid,binding_generation,revoked_at,expires_at,"
                           "credential_sha256 FROM trusted_connections WHERE connection_id=?", (expected_id,)).fetchone()
    if (installed[:2] != (connection_id, credential_sha)
            or row != (role, server.expected_conv_digest, installed[2], generation, "", installed[3], expected_sha)):
        raise PermissionError("Native rebound connection does not match protected registration")
    return True


def handle_binding(service, req, caller, role):
    from . import shared_rebind

    if not getattr(service, "_production_mode", False):
        return {"ok": False, "code": "rebind_endpoint_unavailable"}
    capture = req["op"] == "opencode_rebind"
    fields = {"op", "connection_id", "connection_proof"}
    if role == "opencode":
        fields.add("host_version")
    if capture:
        fields |= {"request_id", "session_id"}
    if set(req) != fields or any(not isinstance(req[field], str) or len(req[field]) > 256 for field in fields):
        return {"ok": False, "code": "native_binding_bad_request"}
    try:
        with service.store.lock(), service.op_lock:
            server = _native_server(service, role, caller, installed=True)
            installed = _installed_connection(server)
            if req["connection_id"] != installed[0]:
                return {"ok": False, "code": "mcp_connection_untrusted"}
            ApprovalQueue.connection(server, installed[0], req["connection_proof"], "1")
            binding = service.binding(role) or {}
            deployment, _ = service._load_deployment()
            if (binding.get("revoked_at") or not shared_rebind.effective_session_sha(service, deployment, role, binding)
                    or (role == "opencode" and (not service._opencode_matches(binding)
                                               or req["host_version"] != binding["host_version"]))):
                return {"ok": False, "code": "native_binding_mismatch"}
            session, generation = binding["session_id"], binding["generation"]
            candidate = (shared_rebind.native_candidate(service, deployment, binding, caller.session_id)
                         if role == "opencode" else None)
            if capture:
                return shared_rebind.observe_opencode(service, deployment, binding, candidate, req, caller.session_id)
            connection_id, _ = _epoch_credentials(role, installed, session, generation)
            public_candidate = {key: candidate[key] for key in ("requestId", "sessionId")} if candidate else None
            return {"ok": True, "sessionId": session, "generation": generation, "connectionId": connection_id,
                    "candidate": public_candidate}
    except (DomainError, EndpointError) as exc:
        return {"ok": False, "code": exc.code}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return {"ok": False, "code": "native_binding_unverified"}
