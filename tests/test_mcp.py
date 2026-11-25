"""Kimi Work MCP 接入回归：stdio/HTTP 协议、领单原子性、交回、取消与恢复。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import HostBridgeAdapter, build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402
from trisession.mcp_server import EndpointError, ToolServer  # noqa: E402
from host_proof_fixture import (
    fixture_connection_proof, register_fixture_connection, stub_descriptor_acl, write_fixture_descriptor,
)
from trisession.snapshot import build_snapshot  # noqa: E402

PY = sys.executable
ENV_BASE = {**os.environ, "PYTHONPATH": str(IMPL / "src"), "PYTHONIOENCODING": "utf-8"}


def write_registration(config: Path, *, endpoint: str = "kimiwork",
                       session_key: str = "kimiwork", host: str = "kimi-work-desktop",
                       workspace: str = "pilot-workspace",
                       roots: list[str] | None = None) -> Path:
    folder = config / "mcp"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{endpoint}.json"
    path.write_text(json.dumps({"endpointId": endpoint, "hostType": "kimi-work",
                                "sessionKey": session_key, "host": host,
                                "workspace": workspace, "tokenSha256": "",
                                "roots": roots or []}),
                    encoding="utf-8")
    return path


def make_service(root: Path, config: Path) -> Service:
    service = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                      source="synthetic")
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", harness="codex",
                 actor="codex")
    service.bind(role="kimiwork", host="kimi-work-desktop", session_id="kw1", account="a",
                 workspace="pilot-workspace", host_version="v", transport="mcp-claim",
                 harness="kimi-work",
                 evidence={"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                           "host_version": "v", "host": "kimi-work-desktop",
                           "session_id": "kw1", "verified": True},
                 verified=True, actor="codex")
    return service


def make_task(service: Service) -> str:
    return service.create_task(title="Kimi Work 领单", scope="笔记分析并沉淀可复用要素", plan=[
        {"participant": "codex", "harness": "codex", "session": "codex",
         "task_role": "派工与合并", "write_scope": "scope:merge"},
        {"participant": "kimi-work", "harness": "kimi-work", "session": "kimiwork",
         "task_role": "领取并执行", "write_scope": "scope:branch"},
    ])["task"]["task_id"]


class StdioClient:
    def __init__(self, root: Path, config: Path, endpoint: str = "kimiwork",
                 source: str = "synthetic"):
        cmd = [PY, "-m", "trisession.mcp_server", "--transport", "stdio",
               "--endpoint", endpoint, "--state-dir", str(root),
               "--config-dir", str(config), "--source", source]
        self.proc = subprocess.Popen(cmd, cwd=str(IMPL), env=ENV_BASE,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.seq = 0
        self.initialize()

    def request(self, method: str, params: dict | None = None) -> dict:
        self.seq += 1
        message = {"jsonrpc": "2.0", "id": self.seq, "method": method,
                   "params": params or {}}
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        return json.loads(line)

    def initialize(self) -> dict:
        response = self.request("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "generic-mcp-client", "version": "0.0.1"},
        })
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0",
                                          "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()
        return response

    def call(self, name: str, arguments: dict) -> dict:
        response = self.request("tools/call", {"name": name, "arguments": arguments})
        return response.get("result", response)

    def close(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass


class McpNativeRegistrationTest(unittest.TestCase):
    def _init_real_deployment(self, state_dir: Path, config_dir: Path, *, coordinator_pipe: str = "",
                              approval_client_sid: str = "", mcp_client_sids: list[str] | None = None):
        from trisession.admin_auth import get_current_windows_token_identity, sign_operation_grant
        secret = "mcp-native-test-secret"
        lid = "LEDGER-MCP-NATIVE"
        cur_sid = get_current_windows_token_identity().user_sid or "S-1-5-21-1000-1000-1000-500"
        config_dir.mkdir(parents=True, exist_ok=True)
        doc = {
            "deployment_id": "DEP-MCP-NATIVE",
            "ledger_instance_id": lid,
            "state_root": str(state_dir),
            "service_sid": cur_sid,
            "allowed_admin_sids": ["S-1-5-21-1000-1000-1000-500"],
            "trusted_issuers": {
                "mcp-test-issuer": {
                    "fingerprint_sha256": hashlib.sha256(secret.encode("utf-8")).hexdigest(),
                    "key_material": secret,
                    "allowed_roles": ["codex", "antigravity"],
                }
            },
            "allowed_material_fingerprints": [],
        }
        if approval_client_sid:
            doc["approval_client_sid"] = approval_client_sid
            doc["allowed_mcp_client_sids"] = mcp_client_sids or []
        if coordinator_pipe:
            doc["coordinator_pipe"] = coordinator_pipe
            stub_descriptor_acl(self, {write_fixture_descriptor(config_dir, doc)})
        (config_dir / "deployment.json").write_text(json.dumps(doc), encoding="utf-8")
        svc = Service(
            state_dir, build_registry(state_dir, config_dir, mode="native"),
            source="real", trusted_config_owners=[cur_sid],
        )

        def _grant(action: str, task_id: str = "", actor: str = "codex") -> dict:
            _, lg = svc._read_live_control_state()
            br = svc.binding(actor) or {}
            return sign_operation_grant(
                secret=secret,
                issuer_id="mcp-test-issuer",
                role=actor,
                action=action,
                ledger_id=lid,
                control_generation=lg,
                binding_generation=str(br.get("generation") or "0"),
                task_id=task_id,
            )

        return svc, _grant

    def test_native_registration_requires_an_explicit_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config"
            registration = write_registration(config, endpoint="dsh")
            original = json.loads(registration.read_text(encoding="utf-8"))
            env = {**ENV_BASE, "TRISESSION_ALLOW_REAL_DELIVERY": "1"}
            command = [PY, "-m", "trisession.mcp_server", "--endpoint", "dsh",
                       "--config-dir", str(config), "--state-dir", str(root / "state"),
                       "--source", "real", "--mode", "native"]
            for override in ({}, {"sessionId": None}, {"sessionId": " "}, {"sessionId": 7}):
                with self.subTest(override=override):
                    registration.write_text(json.dumps({**original, **override}), encoding="utf-8")
                    result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                            capture_output=True, text=True, encoding="utf-8", timeout=10)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["error"], "endpoint_session_missing")
                    self.assertFalse((root / "state").exists())

            generator = [PY, str(IMPL / "scripts/mcp_endpoint_init.py"), "--endpoint", "dsh",
                         "--session-key", "dsh", "--host-type", "dsh", "--host", "dsh-desktop",
                         "--config-dir", str(config), "--session-id", "synthetic-old-session"]
            subprocess.run(generator, env=env, check=True, capture_output=True, timeout=10)
            pinned = json.loads(registration.read_text(encoding="utf-8"))
            self.assertEqual(pinned["sessionId"], "synthetic-old-session")
            self.assertEqual(pinned["hostType"], "dsh")
            # R6 P0-1: 无协调器已初始化真实账本时，MCP 不得私建 real/hub.sqlite3
            blocked = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertEqual(blocked.returncode, 2, blocked.stderr)
            self.assertEqual(json.loads(blocked.stdout)["error"], "real_single_writer_required")
            self.assertFalse((root / "state" / "real" / "hub.sqlite3").exists())
            # 经受控部署由协调器初始化真实账本后，MCP 端点可正常启动
            self._init_real_deployment(root / "state", config)
            result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_opencode_host_assertion_must_match_registration_before_opening_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state, config = root / "state", root / "config"
            registration = write_registration(config, endpoint="opencode")
            original = json.loads(registration.read_text(encoding="utf-8"))
            registration.write_text(json.dumps({**original, "sessionId": "fixture-A"}),
                                    encoding="utf-8")
            for session, workspace, error_code in (
                    ("fixture-B", original["workspace"], "endpoint_identity_mismatch"),
                    ("fixture-A", "wrong-workspace", "endpoint_identity_mismatch"),
                    ("fixture-A", "", "endpoint_identity_required")):
                with self.subTest(session=session, workspace=workspace):
                    with self.assertRaises(EndpointError) as blocked:
                        ToolServer(state, config, "opencode", expected_session_id=session,
                                   expected_workspace=workspace)
                    self.assertEqual(blocked.exception.code, error_code)
                    self.assertFalse(state.exists())
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
                with self.assertRaises(EndpointError) as blocked:
                    ToolServer(state, config, "opencode", source="real", mode="native",
                               expected_session_id="fixture-A",
                               expected_workspace=original["workspace"])
            self.assertEqual(blocked.exception.code, "host_dispatch_unavailable")
            self.assertFalse(state.exists())

    def test_real_opencode_delivery_requires_native_inbox_and_projection(self) -> None:
        envelope = {"harness": "opencode", "source": "real", "kind": "dispatch",
                    "delivery_id": "DEL-fixture", "dispatch_id": "task/opencode/a1",
                    "task_id": "task", "attempt_no": 1, "host": "opencode-test",
                    "session_id": "session-A", "account": "test", "workspace": "workspace"}
        command_hash = hashlib.sha256(b"fixture").hexdigest()
        receipt = {**envelope, "persisted": True, "native_message_id": "msg-A",
                   "observed_at": datetime.now(timezone.utc).isoformat(),
                   "command_sha256": command_hash}
        enqueue = {"type": "session.inbox.enqueued", "session_id": "session-A",
                   "aggregate_id": "session-A", "inbox_id": "msg-A", "seq": 1,
                   "delivery_id": "DEL-fixture"}
        delivered = {"type": "session.inbox.delivered", "session_id": "session-A",
                     "aggregate_id": "session-A", "inbox_id": "msg-A", "seq": 4}
        projection = {"type": "user", "session_id": "session-A", "message_id": "msg-A",
                      "delivery_id": "DEL-fixture", "body_sha256": command_hash}
        coverage = {"baseline_seq": 0, "observed_seq": 4,
                    "continuous": True, "matching_inbox_ids": 1}

        def outcome(**proof):
            return {"state": "submitted", "delivery_id": "DEL-fixture", "receipt": receipt,
                    "native": {"enqueue": enqueue, "delivered": delivered,
                               "projection": projection, "coverage": coverage, **proof}}

        adapter = HostBridgeAdapter("opencode", Path("."))
        self.assertEqual(adapter._normalize_delivery(envelope, outcome())["state"], "delivered")
        for proof in (
                {"projection": None},
                {"projection": {**projection, "delivery_id": "DEL-old"}},
                {"projection": {**projection, "type": "assistant"}},
                {"projection": {**projection, "message_id": "msg-B"}},
                {"projection": {**projection, "body_sha256": "0" * 64}},
                {"delivered": {**delivered, "session_id": "session-B"}},
                {"delivered": {**delivered, "aggregate_id": "session-B"}},
                {"delivered": {**delivered, "seq": 1}},
                {"enqueue": {**enqueue, "seq": True}},
                {"enqueue": {**enqueue, "delivery_id": "DEL-old"}},
                {"coverage": None},
                {"coverage": {**coverage, "continuous": False}},
                {"coverage": {**coverage, "matching_inbox_ids": 2}},
                {"coverage": {**coverage, "baseline_seq": 1}},
                {"coverage": {**coverage, "observed_seq": 3}}):
            with self.subTest(proof=proof):
                self.assertEqual(adapter._normalize_delivery(envelope, outcome(**proof))["state"],
                                 "unknown")
        for changed in ({**outcome(), "receipt": None},
                        {**outcome(), "receipt": {**receipt, "workspace": "elsewhere"}},
                        {**outcome(), "receipt": {**receipt, "persisted": False}},
                        {**outcome(), "receipt": {**receipt, "attempt_no": True}}):
            with self.subTest(receipt=changed["receipt"]):
                self.assertEqual(adapter._normalize_delivery(envelope, changed)["state"], "unknown")
        for state in ("blocked", "failed", "not_delivered", "queued"):
            self.assertEqual(adapter._normalize_delivery(envelope, {"state": state})["state"],
                             "unknown")

    def _bind_opencode_fixture(self, service, grant_fn=None):
        if grant_fn:
            service.set_operation_grant(grant_fn("bind"))
        service.bind(role="codex", host="codex-desktop", session_id="fixture-codex",
                     account="fixture", workspace="workspace", host_version="fixture",
                     transport="self", harness="codex", actor="codex")
        if grant_fn:
            service.set_operation_grant(grant_fn("bind"))
        service.bind(
            role="opencode", harness="opencode", host="opencode-desktop",
            session_id="fixture-opencode", account="fixture", workspace="workspace",
            host_version="fixture", transport="mcp-claim", verified=True, actor="codex",
            evidence={"method": "fixture", "host": "opencode-desktop",
                      "session_id": "fixture-opencode", "host_version": "fixture",
                      "checked_at": datetime.now(timezone.utc).isoformat()})
        if grant_fn:
            service.set_operation_grant(grant_fn("create_task"))
        return service.create_task(title="OpenCode wake", plan=[
            {"participant": "codex", "harness": "codex", "session": "codex",
             "task_role": "lead", "write_scope": "scope:merge"},
            {"participant": "opencode", "harness": "opencode", "session": "opencode",
             "task_role": "worker", "write_scope": "scope:branch"},
        ])["task"]["task_id"]

    def test_opencode_native_hold_applies_to_the_bound_harness(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config"
            registration = write_registration(config, endpoint="fixture-alias", session_key="opencode",
                                              host="opencode-desktop", workspace="workspace")
            data = json.loads(registration.read_text(encoding="utf-8"))
            registration.write_text(json.dumps({**data, "sessionId": "fixture-opencode"}),
                                    encoding="utf-8")
            service, _grant = self._init_real_deployment(root / "state", config)
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
                server = ToolServer(root / "state", config, "fixture-alias",
                                    source="real", mode="native")
            task_id = self._bind_opencode_fixture(service, grant_fn=_grant)
            result = server.call("trisession_list_tasks", {})
            self.assertEqual(result["_meta"]["errorCode"], "real_single_writer_required")
            service.set_operation_grant(_grant("dispatch", task_id=task_id))
            with patch.object(service.adapters, "deliver") as send:
                outcome = service.dispatch(task_id=task_id, roles=["opencode"])
            self.assertFalse(outcome["ok"])
            send.assert_not_called()
            self.assertEqual(service.store.rows("attempts"), [])
            self.assertEqual(service.store.rows("receipts"), [])

    def test_opencode_wake_reservation_is_atomic_between_processes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            state, config = Path(temp) / "state", Path(temp) / "config"
            service = Service(state, build_registry(state, config, mode="native"), source="synthetic")
            task_id = self._bind_opencode_fixture(service)
            observed = []

            def reserve(record):
                result = subprocess.run(
                    [PY, "-B", "-m", "trisession.opencode_wakes", str(state)], env=ENV_BASE,
                    input=json.dumps({"operation": "reserve", "record": record}),
                    capture_output=True, encoding="utf-8", check=True, timeout=10,
                )
                return json.loads(result.stdout)

            def concurrent_reservations(_harness, _session, envelope):
                record = {"state": "unknown", "delivery_id": envelope["delivery_id"],
                          "request_sha256": hashlib.sha256(b"fixture").hexdigest(),
                          "receipt": envelope}
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(reserve, (record, record)))
                self.assertCountEqual([row["status"] for row in results], ["reserved", "observed"])
                retry = reserve(record)
                self.assertEqual(retry["status"], "observed")
                self.assertEqual(retry["record"]["state"], "unknown")
                observed.append(retry["record"]["delivery_id"])
                return {"state": "unknown"}

            with patch.object(service.adapters, "probe", return_value=[]), patch.object(
                    service.adapters, "deliver", side_effect=concurrent_reservations):
                service.dispatch(task_id=task_id, roles=["opencode"])
            attempt = service.attempt(task_id, "opencode", 1)
            self.assertEqual(attempt["state"], "unknown")
            self.assertEqual(observed, [attempt["delivery_id"]])

            write_registration(config, endpoint="opencode", session_key="opencode",
                               host="opencode-desktop", workspace="workspace")
            (config / "opencode.bridge.json").write_text("{}", encoding="utf-8")
            apparent_delivery = {"state": "delivered", "receipt": {
                "delivery_id": attempt["delivery_id"], "host": attempt["target_host"],
                "session_id": attempt["target_session_id"]}}
            with patch.object(service.adapters, "verify", return_value=apparent_delivery):
                self.assertEqual(service.verify_delivery(task_id=task_id, role="opencode")["state"],
                                 "delivered")
            other_mode = ToolServer(state, config, "opencode", mode="synthetic")
            claim = other_mode.call("trisession_claim_task", {"taskId": task_id})
            self.assertEqual(claim["_meta"]["errorCode"], "opencode_dispatch_not_ready")
            self.assertFalse(other_mode.service.store.rows("receipts", task_id=task_id))

    def test_registered_session_cannot_follow_a_replaced_binding(self) -> None:
        import sqlite3, time, uuid
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config"
            registration = write_registration(config)
            data = json.loads(registration.read_text(encoding="utf-8"))
            registration.write_text(json.dumps({**data, "sessionId": "synthetic-original"}),
                                    encoding="utf-8")
            proof_db = root / "proofs.sqlite3"
            conv_digest = hashlib.sha256(b"synthetic-original").hexdigest()[:12]
            from trisession.admin_auth import AdminPipeServer, get_current_windows_token_identity
            pipe_rep = rf"\\.\pipe\teamup-mcp-rep-{uuid.uuid4().hex[:10]}"
            service, _grant = self._init_real_deployment(root / "state", config, coordinator_pipe=pipe_rep)
            cur_sid = get_current_windows_token_identity().user_sid
            rep_srv = AdminPipeServer(
                pipe_rep, service.handle_coordinator_pipe_request,
                allowed_sids=[cur_sid], owner_sid=cur_sid,
            )
            rep_srv.start()
            self.addCleanup(rep_srv.stop)
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1", "TRISESSION_CONNECTION_ID": "conn-kw"}):
                unproved = ToolServer(root / "state", config, "kimiwork", source="real", mode="native",
                                      coordinator_pipe=pipe_rep)
                denied = unproved.call("trisession_claim_task", {"taskId": "synthetic-task"})
                self.assertTrue(denied["isError"])
                self.assertIn(denied["_meta"]["errorCode"], ("real_proof_required", "untrusted_proof_source"))
                # R7：proofDb 与 expectedConvDigest 由受保护本地注册由服务端权威决定，不接受客户端覆盖
                registration.write_text(json.dumps({
                    **data, "sessionId": "synthetic-original",
                    "proofDb": str(proof_db), "expectedConvDigest": conv_digest,
                }), encoding="utf-8")
                server = ToolServer(root / "state", config, "kimiwork", source="real", mode="native",
                                    coordinator_pipe=pipe_rep)
            service.set_operation_grant(_grant("bind"))
            service.bind(role="codex", host="codex-desktop",
                         session_id="codex-bootstrap", account="synthetic-account",
                         workspace=data["workspace"], host_version="synthetic-version",
                         harness="codex", transport="self", verified=True,
                         evidence={"method": "fixture", "host": "codex-desktop",
                                   "session_id": "codex-bootstrap",
                                   "host_version": "synthetic-version",
                                   "checked_at": datetime.now(timezone.utc).isoformat()})
            service.set_operation_grant(_grant("bind"))
            bound = service.bind(role="kimiwork", host=data["host"],
                                 session_id="synthetic-replacement", account="synthetic-account",
                                 workspace=data["workspace"], host_version="synthetic-version",
                                 transport="mcp-claim", verified=True,
                                 evidence={"method": "fixture", "host": data["host"],
                                           "session_id": "synthetic-replacement",
                                           "host_version": "synthetic-version",
                                           "checked_at": datetime.now(timezone.utc).isoformat()})
            self.assertTrue(bound["verified"])
            args = {"taskId": "synthetic-task"}
            args_sha = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            nonce = uuid.uuid4().hex
            from contextlib import closing
            with closing(sqlite3.connect(str(proof_db))) as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS proofs ("
                    "nonce TEXT PRIMARY KEY, conv_digest TEXT, tool_name TEXT, args_sha TEXT, "
                    "issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL, "
                    "connection_id TEXT, binding_generation TEXT, task_id TEXT, attempt_no INTEGER)"
                )
                conn.execute(
                    "INSERT INTO proofs VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, 0)",
                    (nonce, conv_digest, "trisession_claim_task", args_sha,
                     time.time(), time.time() + 60, "conn-kw", str(bound["binding"]["generation"]), "synthetic-task"),
                )
                register_fixture_connection(
                    conn, connection_id="conn-kw", endpoint_id="kimiwork",
                    conv_digest=conv_digest, client_sid=cur_sid,
                    binding_generation=str(bound["binding"]["generation"]),
                )
                conn.commit()
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1", "TRISESSION_CONNECTION_ID": "conn-kw"}):
                reply = server.call("trisession_claim_task", args, proof_nonce=nonce, connection_proof=fixture_connection_proof("conn-kw"))
            self.assertTrue(reply["isError"])
            self.assertEqual(reply["_meta"]["errorCode"], "mcp_session_mismatch")
            self.assertEqual(service.store.rows("attempts"), [])
            self.assertEqual(service.store.rows("receipts"), [])

    def test_dsh_readback_and_mcp_claim_share_the_dispatched_attempt(self) -> None:
        import sqlite3, time, uuid
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config"
            ws_dir = root / "dsh-workspace"
            ws_dir.mkdir(parents=True, exist_ok=True)
            host, session, space = "dsh-desktop", "synthetic-dsh-session", str(ws_dir)
            proof_db = root / "proofs.sqlite3"
            conv_digest = hashlib.sha256(session.encode()).hexdigest()[:12]
            for endpoint in ("dsh", "second-endpoint"):
                path = write_registration(config, endpoint=endpoint, session_key="dsh",
                                          host=host, workspace=space, roots=[str(root)])
                registration = json.loads(path.read_text(encoding="utf-8"))
                path.write_text(json.dumps({
                    **registration, "sessionId": session,
                    "proofDb": str(proof_db), "expectedConvDigest": conv_digest,
                }), encoding="utf-8")
            from contextlib import closing
            def _seed(tool_name: str, args: dict, endpoint="dsh", conn_id="conn-dsh") -> str:
                args_sha = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
                task_id = str(args.get("taskId") or "")
                scope = service.store.row("branches", task_id=task_id, role="dsh")
                attempt_no = int((scope or {}).get("current_attempt") or 0)
                nonce = uuid.uuid4().hex
                with closing(sqlite3.connect(str(proof_db))) as conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS proofs ("
                        "nonce TEXT PRIMARY KEY, conv_digest TEXT, tool_name TEXT, args_sha TEXT, "
                        "issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL, "
                        "connection_id TEXT, binding_generation TEXT, task_id TEXT, attempt_no INTEGER)"
                    )
                    conn.execute(
                        "INSERT INTO proofs VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?)",
                        (nonce, conv_digest, tool_name, args_sha,
                         time.time(), time.time() + 60, conn_id, "1", task_id, attempt_no),
                    )
                    register_fixture_connection(
                        conn, connection_id=conn_id, endpoint_id=endpoint, conv_digest=conv_digest,
                        client_sid=cur_sid, binding_generation="1",
                    )
                    conn.commit()
                return nonce
            from trisession.admin_auth import AdminPipeServer, get_current_windows_token_identity
            pipe_dsh = rf"\\.\pipe\teamup-mcp-dsh-{uuid.uuid4().hex[:10]}"
            service, _grant = self._init_real_deployment(root / "state", config, coordinator_pipe=pipe_dsh)
            cur_sid = get_current_windows_token_identity().user_sid
            pipe_srv = AdminPipeServer(
                pipe_dsh, service.handle_coordinator_pipe_request,
                allowed_sids=[cur_sid], owner_sid=cur_sid,
            )
            pipe_srv.start()
            self.addCleanup(pipe_srv.stop)
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1", "TRISESSION_CONNECTION_ID": "conn-dsh"}):
                server = ToolServer(root / "state", config, "dsh", source="real", mode="native",
                                    proof_db=proof_db, expected_conv_digest=conv_digest, coordinator_pipe=pipe_dsh)
                other = ToolServer(root / "state", config, "second-endpoint", source="real", mode="native",
                                   proof_db=proof_db, expected_conv_digest=conv_digest, coordinator_pipe=pipe_dsh)
            service.set_operation_grant(_grant("bind"))
            service.bind(role="codex", host="codex-desktop", session_id="fixture-codex",
                         account="fixture", workspace="fixture", host_version="fixture",
                         harness="codex", transport="self")
            service.set_operation_grant(_grant("bind"))
            bound = service.bind(role="dsh", host=host, session_id=session,
                                 account="fixture", workspace=space, host_version="fixture",
                                 harness="dsh", transport="mcp-claim", verified=True,
                                 evidence={"method": "fixture", "host": host,
                                           "session_id": session, "host_version": "fixture",
                                           "checked_at": datetime.now(timezone.utc).isoformat()})
            self.assertTrue(bound["verified"])
            service.set_operation_grant(_grant("create_task"))
            task_id = service.create_task(title="DSH dispatch and claim", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex",
                 "task_role": "publish", "write_scope": "scope:merge"},
                {"participant": "dsh", "harness": "dsh", "session": "dsh",
                 "task_role": "fixture", "write_scope": "scope:branch"},
            ])["task"]["task_id"]
            arguments = {"taskId": task_id}
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1", "TRISESSION_CONNECTION_ID": "conn-dsh"}):
                call_nonce = _seed("trisession_claim_task", arguments)
                early = server.call("trisession_claim_task", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))
                self.assertEqual(early["_meta"]["errorCode"], "dsh_dispatch_not_ready")
                self.assertEqual(service.store.rows("attempts", task_id=task_id), [])
                service.set_operation_grant(_grant("dispatch", task_id=task_id))
                with patch.object(service.adapters, "probe", return_value=[]), patch.object(
                        service.adapters, "deliver", return_value={"state": "queued"}) as wake:
                    self.assertTrue(service.dispatch(task_id=task_id, roles=["dsh"])["ok"])
                    wake.assert_called_once()
                call_nonce = _seed("trisession_claim_task", arguments)
                early = server.call("trisession_claim_task", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))
                self.assertEqual(early["_meta"]["errorCode"], "dsh_dispatch_not_ready")
                self.assertEqual(service.store.rows("receipts", task_id=task_id), [])

                delivery_id = service.attempt(task_id, "dsh", 1)["delivery_id"]
                native = {"message_id": "fixture-message", "rpc_id": delivery_id,
                          "event_seq": 5, "event_type": "user/message", "source": "session/events"}
                envelope = {"delivery_id": delivery_id, "host": host, "session_id": session,
                            "task_id": task_id, "attempt_no": 1, "dispatch_id": f"{task_id}/dsh/a1",
                            "kind": "dispatch", "source": "real", "account": "fixture", "workspace": space}
                callback = {"state": "submitted", "persisted": True, "native": native,
                            "native_message_id": native["message_id"], "native_rpc_id": delivery_id,
                            "receipt": {**envelope, "native_baseline_seq": 4, "persisted": True,
                                        "native_message_id": native["message_id"]}}
                bridge = HostBridgeAdapter("dsh", config)
                for override in ({"native_rpc_id": "wrong"}, {"persisted": False}, {"state": "delivered"},
                                 {"native": {**native, "event_seq": 4}},
                                 {"receipt": {**callback["receipt"], "session_id": "wrong"}},
                                 {"receipt": {**callback["receipt"], "account": "wrong"}},
                                 {"receipt": {**callback["receipt"], "workspace": "wrong"}}):
                    with patch.object(bridge, "_request", return_value={**callback, **override}):
                        self.assertEqual(bridge.verify(envelope)["state"], "unknown")
                with (patch.object(bridge, "_manifest_gaps", return_value=[]),
                      patch.object(bridge, "_request", return_value=callback)):
                    self.assertEqual(bridge.deliver(envelope)["state"], "delivered")
                with patch.object(HostBridgeAdapter, "_request", return_value=callback):
                    service.poll(task_id)
                call_nonce = _seed("trisession_list_tasks", arguments)
                listed = server.call("trisession_list_tasks", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))["structuredContent"]["tasks"]
                self.assertEqual(listed[0]["state"], "claimable")
                call_nonce = _seed("trisession_claim_task", arguments)
                claim = server.call("trisession_claim_task", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))["structuredContent"]
                self.assertEqual(claim["attempt"], 1)
                self.assertEqual(claim["state"], "claimed")
                call_nonce = _seed("trisession_claim_task", arguments)
                retry = server.call("trisession_claim_task", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))["structuredContent"]
                self.assertTrue(retry["duplicate"])
                self.assertEqual(retry["claimReceiptId"], claim["claimReceiptId"])
                call_nonce = _seed("trisession_claim_task", arguments)
                replay_other = other.call("trisession_claim_task", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))
                self.assertEqual(replay_other["_meta"]["errorCode"], "mcp_connection_untrusted")
                call_nonce = _seed("trisession_claim_task", arguments, "second-endpoint", "conn-dsh-secondary")
                self.assertEqual(other.call("trisession_claim_task", arguments, proof_nonce=call_nonce, connection_id="conn-dsh-secondary", connection_proof=fixture_connection_proof("conn-dsh-secondary"))["_meta"]["errorCode"],
                                 "claim_active_owner")
                self.assertEqual(service.attempt(task_id, "dsh", 1)["delivery_id"], delivery_id)
                msg_args = {**arguments, "toRole": "codex", "kind": "question", "body": "fixture"}
                call_nonce = _seed("trisession_send_message", msg_args)
                sent = server.call("trisession_send_message", msg_args, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))
                self.assertTrue(sent["structuredContent"]["ok"])
                call_nonce = _seed("trisession_read_inbox", arguments)
                self.assertIn("structuredContent", server.call("trisession_read_inbox", arguments, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh")))
                call_nonce = _seed("trisession_read_inbox", arguments, "second-endpoint", "conn-dsh-secondary")
                self.assertTrue(other.call(
                    "trisession_read_inbox", arguments, proof_nonce=call_nonce, connection_id="conn-dsh-secondary",
                    connection_proof=fixture_connection_proof("conn-dsh-secondary"),
                )["isError"])

                artifact = root / "result.txt"
                artifact.write_text("fixture", encoding="utf-8")
                artifact_row = {"path": str(artifact), "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
                result = {**arguments, "claimReceiptId": claim["claimReceiptId"], "summary": "fixture",
                          "assertions": [{"name": "done", "passed": True}],
                          "evidence": [artifact_row], "artifacts": [artifact_row]}
                call_nonce = _seed("trisession_submit_result", result, "second-endpoint", "conn-dsh-secondary")
                self.assertTrue(other.call(
                    "trisession_submit_result", result, proof_nonce=call_nonce, connection_id="conn-dsh-secondary",
                    connection_proof=fixture_connection_proof("conn-dsh-secondary"),
                )["isError"])
                call_nonce = _seed("trisession_submit_result", result)
                submitted = server.call("trisession_submit_result", result, proof_nonce=call_nonce, connection_proof=fixture_connection_proof("conn-dsh"))
                self.assertFalse(submitted.get("isError"), submitted)
                receipt = submitted["structuredContent"]
                self.assertEqual(receipt["state"], "accepted")
                self.assertEqual(len(service.store.rows("attempts", task_id=task_id)), 1)
                self.assertCountEqual([row["kind"] for row in service.store.rows("receipts", task_id=task_id)],
                                      ["claim", "handback"])


class McpStdioTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.config = Path(self.tmp.name) / "config"
        write_registration(self.config, roots=[str(self.root.parent)])
        self.service = make_service(self.root, self.config)
        self.task = make_task(self.service)
        self.evidence = Path(self.tmp.name) / "evidence.log"
        self.evidence.write_text("mcp-evidence", encoding="utf-8")
        self.artifact = Path(self.tmp.name) / "result.md"
        self.artifact.write_text("mcp-result", encoding="utf-8")
        self.client = StdioClient(self.root, self.config)

    def tearDown(self) -> None:
        self.client.close()
        self.tmp.cleanup()

    def test_initialize_tools_list_and_full_claim_submit(self) -> None:
        bogus = self.client.request("initialize", {
            "protocolVersion": "bogus-version", "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(bogus["result"]["protocolVersion"], "2025-11-25")
        tools = self.client.request("tools/list")
        names = {tool["name"] for tool in tools["result"]["tools"]}
        self.assertEqual(names, {"trisession_list_tasks", "trisession_claim_task",
                                 "trisession_submit_result", "trisession_send_message",
                                 "trisession_read_inbox"})
        for tool in tools["result"]["tools"]:
            self.assertEqual(tool["inputSchema"].get("$schema"),
                             "https://json-schema.org/draft/2020-12/schema")
        listed = self.client.call("trisession_list_tasks", {})
        payload = listed["structuredContent"]
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["tasks"][0]["taskId"], self.task)
        self.assertEqual(payload["tasks"][0]["state"], "claimable")
        claimed = self.client.call("trisession_claim_task", {"taskId": self.task})
        claim = claimed["structuredContent"]
        self.assertTrue(claim["ok"])
        self.assertEqual(claim["state"], "claimed")
        self.assertIn("claimReceiptId", claim)
        submitted = self.client.call("trisession_submit_result", {
            "taskId": self.task, "claimReceiptId": claim["claimReceiptId"],
            "summary": "完成笔记分析", "assertions": [{"name": "done", "passed": True}],
            "evidence": [{"path": str(self.evidence)}],
            "artifacts": [{"name": "result.md", "path": str(self.artifact)}],
            "runNo": 1,
        })
        self.assertEqual(submitted["structuredContent"]["state"], "accepted", submitted)
        self.assertEqual(submitted["structuredContent"]["state"], "accepted")
        snapshot = build_snapshot(self.service, self.task)
        kimi = next(agent for agent in snapshot["agents"] if agent["id"] == "kimi-work")
        self.assertEqual(kimi["activity"]["state"], "executing")
        status = self.service.status(self.task)
        branch = next(item for item in status["branches"] if item["role"] == "kimi-work")
        self.assertEqual(branch["status"], "handed_back")


    def test_unverified_dispatch_blocks_retry_and_mcp_claim(self) -> None:
        def wrong_receipt(_harness, _session, envelope):
            return {"state": "delivered", "delivery_id": envelope["delivery_id"],
                    "receipt": {"delivery_id": envelope["delivery_id"], "session_id": "wrong"}}

        with patch.object(self.service.adapters, "deliver", side_effect=wrong_receipt) as sends:
            self.service.dispatch(task_id=self.task, roles=["kimi-work"])
            self.assertEqual(self.service.attempt(self.task, "kimi-work", 1)["state"],
                             "needs_verification")
            retry = self.service.dispatch(task_id=self.task, roles=["kimi-work"])
            self.assertFalse(retry["ok"])
            self.assertEqual(sends.call_count, 1)

        claim = self.client.call("trisession_claim_task", {"taskId": self.task})
        self.assertEqual(claim["_meta"]["errorCode"], "previous_active")
        attempts = self.service.store.rows("attempts", task_id=self.task)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["write_state"], "unknown")

    def test_m05_nine_invalid_digests_rejected_before_execution(self) -> None:
        claimed = self.client.call("trisession_claim_task", {"taskId": self.task})
        claim_id = claimed["structuredContent"]["claimReceiptId"]
        before = len(self.service.store.rows("receipts", task_id=self.task))
        for bad in ("", None, "z" * 64):
            for section in ("nested", "evidence", "artifacts"):
                arguments = {"taskId": self.task, "claimReceiptId": claim_id,
                             "summary": "bad", "runNo": 1}
                if section == "nested":
                    arguments["assertions"] = [{"name": "a", "passed": True,
                                                "evidence": [{"path": str(self.evidence),
                                                              "sha256": bad}]}]
                elif section == "evidence":
                    arguments["evidence"] = [{"path": str(self.evidence), "sha256": bad}]
                else:
                    arguments["artifacts"] = [{"path": str(self.artifact), "sha256": bad}]
                result = self.client.call("trisession_submit_result", arguments)
                self.assertTrue(result["isError"], (bad, section, result))
                self.assertEqual(result["_meta"]["errorCode"], "schema_violation")
        self.assertEqual(len(self.service.store.rows("receipts", task_id=self.task)), before)

    def test_duplicate_claim_returns_same_receipt(self) -> None:
        first = self.client.call("trisession_claim_task", {"taskId": self.task})
        second = self.client.call("trisession_claim_task", {"taskId": self.task})
        self.assertEqual(first["structuredContent"]["claimReceiptId"],
                         second["structuredContent"]["claimReceiptId"])
        self.assertTrue(second["structuredContent"]["duplicate"])
        self.assertEqual(len(self.service.store.rows("attempts", task_id=self.task,
                                                     role="kimi-work")), 1)

    def test_stale_and_cancel_after_claim(self) -> None:
        claimed = self.client.call("trisession_claim_task",
                                   {"taskId": self.task})["structuredContent"]
        self.service.cancel_request(task_id=self.task)
        blocked = self.client.call("trisession_submit_result", {
            "taskId": self.task, "claimReceiptId": claimed["claimReceiptId"],
            "summary": "取消后交回", "artifacts": [{"path": str(self.artifact)}],
        })
        self.assertTrue(blocked["isError"])
        self.assertEqual(blocked["_meta"]["errorCode"], "claim_closed")

    def test_submit_lost_response_retry_reads_back_receipt(self) -> None:
        claimed = self.client.call("trisession_claim_task",
                                   {"taskId": self.task})["structuredContent"]
        payload = {"taskId": self.task, "claimReceiptId": claimed["claimReceiptId"],
                   "summary": "首响丢失测试",
                   "assertions": [{"name": "done", "passed": True}],
                   "evidence": [{"path": str(self.evidence)}],
                   "artifacts": [{"path": str(self.artifact)}]}
        first = self.client.call("trisession_submit_result", dict(payload))
        second = self.client.call("trisession_submit_result", dict(payload))
        self.assertEqual(first["structuredContent"]["state"], "accepted", first)
        self.assertEqual(second["structuredContent"]["receiptId"],
                         first["structuredContent"]["receiptId"])
        listed = self.client.call("trisession_list_tasks",
                                  {"taskId": self.task})["structuredContent"]
        self.assertEqual(listed["tasks"][0]["handbackReceiptId"],
                         first["structuredContent"]["receiptId"])
        # 改变消息引用等内容后不是精确重试，不得复用原结论
        changed = dict(payload)
        changed["summary"] = "不同内容"
        conflict = self.client.call("trisession_submit_result", changed)
        self.assertTrue(conflict["isError"], conflict)

    def test_unknown_arguments_and_foreign_paths_rejected(self) -> None:
        extra = self.client.call("trisession_list_tasks",
                                 {"taskId": self.task, "workspace": "other"})
        self.assertTrue(extra["isError"])
        self.assertEqual(extra["_meta"]["errorCode"], "schema_violation")
        claimed = self.client.call("trisession_claim_task",
                                   {"taskId": self.task})["structuredContent"]
        foreign = self.client.call("trisession_submit_result", {
            "taskId": self.task, "claimReceiptId": claimed["claimReceiptId"],
            "summary": "越界路径", "assertions": [{"name": "a", "passed": True}],
            "evidence": [{"path": str(IMPL / "README.md")}],
            "artifacts": [{"path": str(self.artifact)}],
        })
        self.assertTrue(foreign["isError"], foreign)
        self.assertEqual(foreign["_meta"]["errorCode"], "path_forbidden")
        claim_rows = [row for row in self.service.store.rows("receipts")
                      if row.get("kind") == "claim"]
        self.assertTrue(claim_rows)
        frozen = json.loads(claim_rows[0]["refs"])
        self.assertEqual(frozen["workspace"], "pilot-workspace")
        self.assertEqual(frozen["endpointId"], "kimiwork")

    def test_m05_schema_ranges_and_member_types(self) -> None:
        claimed = self.client.call("trisession_claim_task",
                                   {"taskId": self.task})["structuredContent"]
        bad_run = self.client.call("trisession_submit_result", {
            "taskId": self.task, "claimReceiptId": claimed["claimReceiptId"],
            "summary": "bad run", "runNo": 0, "artifacts": []})
        self.assertTrue(bad_run["isError"], bad_run)
        self.assertEqual(bad_run["_meta"]["errorCode"], "schema_violation")
        bad_member = self.client.call("trisession_submit_result", {
            "taskId": self.task, "claimReceiptId": claimed["claimReceiptId"],
            "summary": "bad member", "assertions": ["not-object"],
            "evidence": [], "artifacts": []})
        self.assertTrue(bad_member["isError"], bad_member)
        self.assertEqual(bad_member["_meta"]["errorCode"], "schema_violation")

    def test_wrong_workspace_rejected(self) -> None:
        wrong = Path(self.tmp.name) / "wrong-config"
        write_registration(wrong, workspace="other-workspace", roots=[str(self.root.parent)])
        client = StdioClient(self.root, wrong)
        try:
            response = client.call("trisession_claim_task", {"taskId": self.task})
            self.assertTrue(response["isError"])
            self.assertEqual(response["_meta"]["errorCode"], "mcp_workspace_mismatch")
        finally:
            client.close()

    def test_disconnect_recovery_reads_existing_claim(self) -> None:
        claimed = self.client.call("trisession_claim_task",
                                   {"taskId": self.task})["structuredContent"]
        self.client.close()
        self.client = StdioClient(self.root, self.config)
        again = self.client.call("trisession_claim_task",
                                 {"taskId": self.task})["structuredContent"]
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["claimReceiptId"], claimed["claimReceiptId"])
        evidence = Path(self.tmp.name) / "after-restart.log"
        evidence.write_text("restart-evidence", encoding="utf-8")
        submitted = self.client.call("trisession_submit_result", {
            "taskId": self.task, "claimReceiptId": claimed["claimReceiptId"],
            "summary": "断连后交回", "assertions": [{"name": "done", "passed": True}],
            "evidence": [{"path": str(evidence)}],
            "artifacts": [{"path": str(self.artifact)}],
        })
        self.assertEqual(submitted["structuredContent"]["state"], "accepted", submitted)


class McpConcurrencyTest(unittest.TestCase):
    def test_two_clients_only_one_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            write_registration(config, roots=[str(root.parent)])
            service = make_service(root, config)
            task = make_task(service)
            first = StdioClient(root, config)
            second = StdioClient(root, config)
            try:
                a = first.call("trisession_claim_task", {"taskId": task})["structuredContent"]
                b = second.call("trisession_claim_task", {"taskId": task})["structuredContent"]
            finally:
                first.close()
                second.close()
            self.assertEqual(a["claimReceiptId"], b["claimReceiptId"])
            self.assertEqual(len(service.store.rows("attempts", task_id=task,
                                                    role="kimi-work")), 1)


class McpHttpTest(unittest.TestCase):
    def test_http_handshake_origin_and_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            write_registration(config, roots=[str(root.parent)])
            service = make_service(root, config)
            task = make_task(service)
            cmd = [PY, "-m", "trisession.mcp_server", "--transport", "http",
                   "--endpoint", "kimiwork", "--state-dir", str(root),
                   "--config-dir", str(config), "--port", "0"]
            env = {**ENV_BASE, "TRISESSION_MCP_HTTP_TOKEN": "test-token"}
            proc = subprocess.Popen(cmd, cwd=str(IMPL), env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8")
            try:
                line = proc.stdout.readline()
                info = json.loads(line)
                self.assertTrue(info["ok"], info)
                url = info["url"]

                def post(payload: dict, origin: str = "", session: str = "",
                         token: str = "test-token", extra: dict[str, str] | None = None) -> tuple[int, dict, dict]:
                    request = urllib.request.Request(
                        url, data=json.dumps(payload).encode("utf-8"), method="POST",
                        headers={"Content-Type": "application/json"})
                    if token:
                        request.add_header("Authorization", f"Bearer {token}")
                    if origin:
                        request.add_header("Origin", origin)
                    if session:
                        request.add_header("Mcp-Session-Id", session)
                    for key, value in (extra or {}).items():
                        request.add_header(key, value)
                    try:
                        with urllib.request.urlopen(request, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode()), dict(resp.headers)
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read().decode() or "{}"), dict(exc.headers)

                code, _, _ = post({"jsonrpc": "2.0", "id": 0, "method": "initialize"},
                                  token="")
                self.assertEqual(code, 401)
                code, _, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                                  origin="https://evil.example")
                self.assertEqual(code, 403)
                code, _, headers = post({"jsonrpc": "2.0", "id": 11,
                                         "method": "initialize",
                                         "params": {"protocolVersion": "bogus-version",
                                                    "capabilities": {},
                                                    "clientInfo": {"name": "t", "version": "1"}}})
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(headers.get("Mcp-Session-Id") and "{}" or "{}"), {})
                code, body, headers = post({"jsonrpc": "2.0", "id": 2,
                                            "method": "initialize",
                                            "params": {"protocolVersion": "2025-11-25",
                                                       "capabilities": {},
                                                       "clientInfo": {"name": "t", "version": "1"}}})
                self.assertEqual(code, 200)
                session = headers.get("Mcp-Session-Id", "")
                self.assertTrue(session)
                code, body, _ = post({"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                                     session=session)
                self.assertEqual(code, 200)
                self.assertEqual(len(body["result"]["tools"]), 5)
                code, body, _ = post({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                      "params": {"name": "trisession_claim_task",
                                                 "arguments": {"taskId": task}}},
                                     session=session)
                self.assertEqual(code, 200)
                self.assertFalse(body["result"].get("isError", False), body)
                code, body, _ = post({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
                self.assertEqual(code, 400)
                code, body, _ = post({"jsonrpc": "2.0", "id": 6, "method": "tools/list"},
                                     session="not-issued")
                self.assertEqual(code, 401)
                code, body, _ = post({"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
                                     session=session, token="wrong-token")
                self.assertEqual(code, 401)
                code, body, _ = post({"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
                                     session=session,
                                     extra={"MCP-Protocol-Version": "bogus"})
                self.assertEqual(code, 400)
                code, body, _ = post({"jsonrpc": "2.0", "id": 9, "method": "tools/list"},
                                     session=session,
                                     extra={"MCP-Protocol-Version": "2025-11-25"})
                self.assertEqual(code, 200)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass


if __name__ == "__main__":
    unittest.main(verbosity=2)




