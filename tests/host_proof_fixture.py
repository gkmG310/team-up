"""Issue synthetic host connection credentials for isolated acceptance."""
import hashlib
import secrets
import time
from functools import lru_cache

from trisession.admin_auth import call_admin_pipe
from trisession.mcp_server import handle_message


@lru_cache(maxsize=128)
def fixture_connection_proof(connection_id: str) -> str:
    return secrets.token_hex(32)


def register_fixture_connection(conn, *, connection_id, endpoint_id, conv_digest, client_sid,
                                binding_generation, revoked_at="", expires_at=None):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trusted_connections ("
        "connection_id TEXT PRIMARY KEY, endpoint_id TEXT NOT NULL, conv_digest TEXT NOT NULL, "
        "client_sid TEXT NOT NULL, binding_generation TEXT NOT NULL, revoked_at TEXT NOT NULL, "
        "expires_at REAL, credential_sha256 TEXT NOT NULL)"
    )
    secret = fixture_connection_proof(connection_id)
    conn.execute(
        "INSERT OR REPLACE INTO trusted_connections VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (connection_id, endpoint_id, conv_digest, client_sid, binding_generation, revoked_at,
         time.time() + 300 if expires_at is None else expires_at,
         hashlib.sha256(secret.encode("ascii")).hexdigest()),
    )


def call_fixture_pipe(pipe, request, **kwargs):
    if request.get("connection_id"):
        request = dict(request)
        request.setdefault("connection_proof", fixture_connection_proof(request["connection_id"]))
    return call_admin_pipe(pipe, request, **kwargs)


def handle_fixture_message(server, message, *, connection_id="", proof_nonce=""):
    if message.get("method") == "tools/call" and connection_id:
        message = dict(message)
        params = dict(message.get("params") or {})
        meta = dict(params.get("_meta") or {})
        meta.setdefault("trisessionConnectionProof", fixture_connection_proof(connection_id))
        if proof_nonce:
            meta["trisessionProofNonce"] = proof_nonce
        params["_meta"] = meta
        message["params"] = params
    return handle_message(server, message, connection_id=connection_id)


def write_fixture_descriptor(config, deployment, *, pipe=None):
    import json

    names = ("deployment_id", "service_sid", "service_sid_mode", "pipe_io_timeout_sec")
    descriptor = {name: deployment[name] for name in names if name in deployment}
    descriptor["coordinator_pipe"] = pipe or deployment.get("coordinator_pipe")
    path = config / "coordinator-client.json"
    path.write_text(json.dumps(descriptor), encoding="utf-8")
    return path.absolute()


def stub_descriptor_acl(test, allowed_paths):
    from unittest.mock import patch
    from trisession import admin_auth

    original = admin_auth.verify_protected_path
    mocker = patch.object(admin_auth, "verify_protected_path",
                          side_effect=lambda path, **kw: path in allowed_paths or original(path, **kw))
    test.addCleanup(mocker.stop)
    mocker.start()


def fixture_cli_prefix(python, descriptor):
    path = repr(str(descriptor.absolute()))
    program = (
        "from pathlib import Path;"
        "from unittest.mock import patch;"
        "from trisession import admin_auth, cli;"
        "original = admin_auth.verify_protected_path;"
        f"descriptor = Path({path});"
        "with_fixture = patch.object(admin_auth, 'verify_protected_path', "
        "side_effect=lambda p, **kw: p == descriptor or original(p, **kw));"
        "with_fixture.start();"
        "raise SystemExit(cli.main())"
    )
    return [python, "-B", "-c", program]
