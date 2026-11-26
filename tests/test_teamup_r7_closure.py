"""Team up R7 专项闭环验收：关闭 R6 独立复审后续三项返修与对抗审查全部 P0/P1。

当通过 Run-Acceptance.ps1 / run_unified_acceptance.py 运行（存在 TRISESSION_RUN_ID）时，
自动将脱敏原始实测 JSON 写入同批 evidence/r7-closure/ 目录，由外层 EVIDENCE.sha256 同批封存。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from trisession.adapters import build_registry
from trisession.admin_auth import (
    AdminPipeServer,
    AdminTokenContext,
    get_current_windows_token_identity,
    load_deployment_config,
    read_path_security_info,
    sign_operation_grant,
    verify_deployment_source,
    verify_service_identity,
)
from trisession.core import DomainError, Service
from trisession.mcp_server import ToolServer
from host_proof_fixture import (
    call_fixture_pipe as call_admin_pipe, fixture_connection_proof,
    handle_fixture_message as handle_message,
    register_fixture_connection, stub_descriptor_acl, write_fixture_descriptor,
)


def _ev(host: str, session_id: str) -> dict[str, Any]:
    return {
        "method": "r7-isolated-fixture",
        "host": host,
        "session_id": session_id,
        "host_version": "1.0",
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().lower()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def _ro_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _write_r7_evidence(name: str, payload: dict[str, Any]) -> None:
    run_id = os.environ.get("TRISESSION_RUN_ID", "").strip()
    temp_dir = os.environ.get("TEMP", "").strip()
    if not run_id or not temp_dir:
        return
    ev_dir = Path(temp_dir).resolve().parent / "evidence" / "r7-closure"
    ev_dir.mkdir(parents=True, exist_ok=True)
    out = ev_dir / f"{name}.json"
    out.write_text(
        json.dumps(
            {
                "runId": run_id,
                "generatedAt": datetime.now(timezone.utc).isoformat(),
                "realHostOperations": 0,
                **payload,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


_FIXTURE_DESCRIPTORS: set[Path] = set()


def _write_deployment(
    cfg_dir: Path,
    *,
    deployment_id: str,
    ledger_id: str,
    state_root: Path | str,
    admin_sids: list[str],
    issuer_id: str,
    issuer_secret: str,
    service_sid: str,
    service_sid_mode: str = "token_user",
    allowed_roles: list[str] | None = None,
    allowed_material_fps: list[str] | None = None,
    coordinator_pipe: str = "",
    protected_config_owner_sids: list[str] | None = None,
    allowed_mcp_client_sids: list[str] | None = None,
    pipe_io_timeout_sec: float = 10.0,
    stop_observer: dict[str, str] | None = None,
) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "deployment_id": deployment_id,
        "ledger_instance_id": ledger_id,
        "state_root": str(state_root),
        "service_sid": service_sid,
        "service_sid_mode": service_sid_mode,
        "allowed_admin_sids": list(admin_sids),
        "trusted_issuers": {
            issuer_id: {
                "fingerprint_sha256": _sha256_text(issuer_secret),
                "key_material": issuer_secret,
                "allowed_roles": list(allowed_roles or ["codex", "antigravity", "scheduler", "stop_observer"]),
                **({"stop_observer": stop_observer} if stop_observer is not None else {}),
            }
        },
        "allowed_material_fingerprints": list(allowed_material_fps or []),
        "pipe_io_timeout_sec": pipe_io_timeout_sec,
    }
    if coordinator_pipe:
        data["coordinator_pipe"] = coordinator_pipe
    if protected_config_owner_sids is not None:
        data["protected_config_owner_sids"] = list(protected_config_owner_sids)
    if allowed_mcp_client_sids is not None:
        data["allowed_mcp_client_sids"] = list(allowed_mcp_client_sids)
    dep_path = cfg_dir / "deployment.json"
    dep_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if coordinator_pipe:
        _FIXTURE_DESCRIPTORS.add(write_fixture_descriptor(cfg_dir, data))
    return dep_path


def _init_proof_db(proof_db: Path) -> None:
    proof_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(proof_db))) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS proofs ("
            "nonce TEXT COLLATE NOCASE PRIMARY KEY, conv_digest TEXT, tool_name TEXT, args_sha TEXT, "
            "issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL, "
            "connection_id TEXT, binding_generation TEXT, task_id TEXT, attempt_no INTEGER)"
        )
        conn.commit()


def _register_trusted_conn(
    proof_db: Path,
    *,
    connection_id: str,
    endpoint_id: str,
    conv_digest: str,
    client_sid: str = "",
    binding_generation: str = "",
    revoked_at: str = "",
    expires_offset: float = 300.0,
) -> None:
    _init_proof_db(proof_db)
    with closing(sqlite3.connect(str(proof_db))) as conn:
        register_fixture_connection(
            conn, connection_id=connection_id, endpoint_id=endpoint_id,
            conv_digest=conv_digest, client_sid=client_sid, binding_generation=binding_generation,
            revoked_at=revoked_at, expires_at=time.time() + expires_offset,
        )
        conn.commit()


def _write_proof(
    proof_db: Path,
    conv_digest: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    nonce: str = "",
    connection_id: str = "conn-r7",
    binding_generation: str = "1",
    task_id: str = "",
    attempt_no: int = 0,
    issued_offset: float = -1.0,
    expires_offset: float = 120.0,
    used: int = 0,
) -> str:
    _init_proof_db(proof_db)
    n = nonce or f"N-{uuid.uuid4().hex[:12]}"
    canon = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    args_sha = _sha256_text(canon)
    now = time.time()
    with closing(sqlite3.connect(str(proof_db))) as conn:
        conn.execute(
            "INSERT INTO proofs VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
            (n, conv_digest, tool_name, args_sha, now + issued_offset, now + expires_offset,
             used, connection_id, binding_generation, task_id, attempt_no),
        )
        conn.commit()
    return n


def _proof_used_count(proof_db: Path, nonce: str = "") -> int:
    with closing(_ro_sqlite(proof_db)) as conn:
        if nonce:
            row = conn.execute("SELECT used FROM proofs WHERE nonce = ?", (nonce,)).fetchone()
            return int(row[0]) if row else 0
        return int(conn.execute("SELECT count(*) FROM proofs WHERE used = 1").fetchone()[0])


def _sign_stop_evidence(
    evidence: dict[str, Any],
    *,
    ledger_id: str,
    issuer_secret: str,
) -> dict[str, Any]:
    out = dict(evidence)
    pwe_raw = out.get("pendingWritesEvidence")
    ch_raw = out.get("children")
    obs_canon = json.dumps(
        {
            "taskId": str(out.get("taskId") or ""),
            "role": str(out.get("role") or ""),
            "attemptId": str(out.get("attemptId") or ""),
            "host": str(out.get("host") or ""),
            "sessionId": str(out.get("sessionId") or ""),
            "bindingGeneration": str(out.get("bindingGeneration") or ""),
            "hostEventId": str(out.get("hostEventId") or ""),
            "stoppedAt": str(out.get("stoppedAt") or ""),
            "childrenEventId": str(out.get("childrenEventId") or ""),
            "childrenStoppedAt": str(out.get("childrenStoppedAt") or ""),
            "pendingWritesEvidence": pwe_raw if isinstance(pwe_raw, dict) else {},
            "expectedSubtaskIds": list(out.get("expectedSubtaskIds") or []),
            "children": sorted(
                [c for c in ch_raw if isinstance(c, dict)],
                key=lambda x: str(x.get("id") or ""),
            ) if isinstance(ch_raw, list) else [],
            "ledgerInstanceId": ledger_id,
            "observerType": str(out.get("observerType") or ""),
            "observerIssuerId": str(out.get("observerIssuerId") or ""),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    out["observerSignature"] = hmac.new(
        issuer_secret.encode("utf-8"),
        obs_canon.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    return out


class TeamupR7ClosureTest(unittest.TestCase):
    """R7 独立复审三项返修定量闭环验收（含双 Agent 对抗审查全项回归）。"""

    def setUp(self) -> None:
        _FIXTURE_DESCRIPTORS.clear()
        stub_descriptor_acl(self, _FIXTURE_DESCRIPTORS)

    def test_r7_item1_coordinator_auth_proof_source_raw_ops_and_barriers(self) -> None:
        """Item 1：授权矩阵、服务端权威证明源 8+1 拒绝、6 原始管道操作、MCP 5/5 幂等与 4 类真同步屏障。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state = tmp / "state"
            cfg = tmp / "cfg"
            ws_codex, ws_kw, ws_dsh = tmp / "ws-codex", tmp / "ws-kw", tmp / "ws-dsh"
            for d in (ws_codex, ws_kw, ws_dsh):
                d.mkdir(parents=True, exist_ok=True)
            cur_tok = get_current_windows_token_identity()
            cur_sid = cur_tok.user_sid or "S-1-5-21-1-2-3-500"
            admin_sid = "S-1-5-21-7001-7002-7003-500"
            issuer_sec = "r7-item1-issuer-secret"
            lid = "LEDGER-R7-ITEM1"
            dep_id = "DEP-R7-ITEM1"
            pipe_name = rf"\\.\pipe\teamup-r7-item1-{uuid.uuid4().hex[:10]}"

            _write_deployment(
                cfg, deployment_id=dep_id, ledger_id=lid, state_root=state,
                admin_sids=[admin_sid, cur_sid], issuer_id="r7-issuer", issuer_secret=issuer_sec,
                service_sid=cur_sid, coordinator_pipe=pipe_name,
                allowed_mcp_client_sids=[cur_sid],
                stop_observer={"host": "h-kw", "type": "host_process_observer"},
            )
            svc = Service(
                state, build_registry(state / "real", cfg, mode="native"),
                source="real", coordinator_service=True,
                trusted_config_owners=[cur_sid],
            )

            def _grant(action: str, *, role: str = "codex", task_id: str = "",
                       control_gen: int | None = None, binding_gen: str | None = None) -> dict[str, Any]:
                _, lg = svc._read_live_control_state()
                br = svc.binding(role) or {}
                bg = "" if role == "scheduler" else str(br.get("generation") or "0")
                return sign_operation_grant(
                    secret=issuer_sec, issuer_id="r7-issuer", role=role, action=action,
                    ledger_id=lid, deployment_id=dep_id,
                    control_generation=lg if control_gen is None else control_gen,
                    binding_generation=bg if binding_gen is None else binding_gen,
                    task_id=task_id,
                )

            for r_name, host, sid, ws_p, harness, tr in (
                ("codex", "h-codex", "s-codex-1", ws_codex, "codex", "self"),
                ("kimicode", "h-kw", "s-kw-1", ws_kw, "kimicode", "mcp-claim"),
                ("dsh", "h-dsh", "s-dsh-1", ws_dsh, "dsh", "bridge"),
            ):
                svc.set_operation_grant(_grant("bind"))
                svc.bind(
                    role=r_name, host=host, session_id=sid, account="acct",
                    workspace=str(ws_p), host_version="1.0", harness=harness, transport=tr,
                    verified=True, evidence=_ev(host, sid),
                    capabilities=["deliver", "readback", "stop"] if tr == "bridge" else (),
                    evidence_path=str(ws_p / "bridge.ev") if tr == "bridge" else "",
                )

            svc.set_operation_grant(_grant("create_task"))
            t_main = svc.create_task(
                title="R7-Item1-Main",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "kimicode", "harness": "kimicode", "session": "kimicode", "write_scope": "scope:branch"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                ],
                allow_multiple=True,
            )["task"]["task_id"]

            proof_db = cfg / "mcp" / "server-proofs.sqlite3"
            attacker_proof_db = tmp / "attacker-proofs.sqlite3"
            conv_kw = _sha256_text("s-kw-1")[:12]
            conv_other = _sha256_text("s-other-session")[:12]
            (cfg / "mcp").mkdir(parents=True, exist_ok=True)
            (cfg / "mcp" / "kimicode.json").write_text(json.dumps({
                "endpointId": "kimicode", "sessionKey": "kimicode", "host": "h-kw",
                "sessionId": "s-kw-1", "workspace": str(ws_kw), "hostType": "kimicode",
                "roots": [str(ws_kw)], "proofDb": str(proof_db), "expectedConvDigest": conv_kw,
                "allowedClientSids": [cur_sid], "requireTrustedConnection": True,
            }), encoding="utf-8")
            (cfg / "mcp" / "kimicode-sid-deny.json").write_text(json.dumps({
                "endpointId": "kimicode-sid-deny", "sessionKey": "kimicode", "host": "h-kw",
                "sessionId": "s-kw-1", "workspace": str(ws_kw), "hostType": "kimicode",
                "roots": [str(ws_kw)], "proofDb": str(proof_db), "expectedConvDigest": conv_kw,
                "allowedClientSids": ["S-1-5-21-9999-8888-7777-1099"], "requireTrustedConnection": True,
            }), encoding="utf-8")

            _register_trusted_conn(
                proof_db, connection_id="conn-kw-good", endpoint_id="kimicode",
                conv_digest=conv_kw, client_sid=cur_sid, binding_generation="1",
            )
            _register_trusted_conn(
                proof_db, connection_id="conn-kw-revoked", endpoint_id="kimicode",
                conv_digest=conv_kw, client_sid=cur_sid, binding_generation="1",
                revoked_at=datetime.now(timezone.utc).isoformat(),
            )

            adapter_calls: list[str] = []
            orig_deliver, orig_verify, orig_poll, orig_stop = (
                svc.adapters.deliver, svc.adapters.verify, svc.adapters.poll, svc.adapters.stop
            )

            def _track_deliver(h, s, env):
                adapter_calls.append(f"deliver:{h}")
                return orig_deliver(h, s, env)

            def _track_verify(h, s, env):
                adapter_calls.append(f"verify:{h}")
                return orig_verify(h, s, env)

            def _track_poll(h, s, env):
                adapter_calls.append(f"poll:{h}")
                return orig_poll(h, s, env)

            def _track_stop(h, s, env):
                adapter_calls.append(f"stop:{h}")
                return orig_stop(h, s, env)

            pipe_srv = AdminPipeServer(
                pipe_name, svc.handle_coordinator_pipe_request,
                allowed_sids=[cur_sid], owner_sid=cur_sid, io_timeout_sec=5.0,
            )
            pipe_srv.start()
            try:
                matrix = Service.coordinator_auth_matrix()
                self.assertGreaterEqual(len(matrix), 30)
                # 未列入矩阵的任意操作与原 _shutdown 均默认拒绝
                unk = call_admin_pipe(pipe_name, {"op": "unknown_backdoor_op", "args": {}},
                                      expected_server_sid=cur_sid, require_server_identity=True)
                sh_den = call_admin_pipe(pipe_name, {"op": "_shutdown"},
                                         expected_server_sid=cur_sid, require_server_identity=True)
                self.assertEqual(unk.get("code"), "unknown_coordinator_op")
                self.assertEqual(sh_den.get("code"), "unknown_coordinator_op")

                # 共享管道 status 对普通非特权客户端拒绝，对特权服务端脱敏不泄露消息正文
                unpriv_status = svc.handle_coordinator_pipe_request(
                    {"op": "status", "args": {"task_id": t_main}},
                    AdminTokenContext("S-1-5-21-9-9-9-1099", False, False, "Medium", "unpriv_mcp"),
                )
                self.assertIs(unpriv_status.get("ok"), False)
                self.assertEqual(unpriv_status.get("code"), "status_unauthorized")
                with patch.object(svc, "_load_deployment", return_value=(None, "fixture unavailable")), \
                     patch.object(svc, "status", wraps=svc.status) as status_read:
                    dep_unavailable_status = call_admin_pipe(
                        pipe_name, {"op": "status", "args": {"task_id": t_main}},
                        expected_server_sid=cur_sid, require_server_identity=True,
                    )
                    self.assertEqual(dep_unavailable_status.get("code"), "deployment_config_missing")
                    self.assertIs(dep_unavailable_status.get("ok"), False)
                    self.assertNotIn("task", dep_unavailable_status)
                    status_read.assert_not_called()

                # ========== Part A: 证明来源与归属 8 类拒绝 8/8（全程监控适配器调用 = 0） ==========
                proof_source_denials: dict[str, dict[str, Any]] = {}
                adapter_calls.clear()
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False), \
                     patch.object(svc.adapters, "deliver", side_effect=_track_deliver), \
                     patch.object(svc.adapters, "verify", side_effect=_track_verify), \
                     patch.object(svc.adapters, "poll", side_effect=_track_poll), \
                     patch.object(svc.adapters, "stop", side_effect=_track_stop):
                    canary_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_list_tasks", {"taskId": t_main},
                        nonce="canary-unused", connection_id="conn-kw-good",
                        binding_generation="1", task_id=t_main,
                    )
                    ev_before = svc.store.last_seq()

                    # 1) 客户端覆盖 proof_db 及 camelCase proofDb（白名单拦截）
                    _write_proof(
                        attacker_proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                        nonce="atk-n1", connection_id="conn-kw-good", binding_generation="1", task_id=t_main,
                    )
                    r1 = call_admin_pipe(pipe_name, {
                        "op": "claim_mcp_task", "endpoint_id": "kimicode",
                        "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good", "proof_db": str(attacker_proof_db),
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    r1_camel = call_admin_pipe(pipe_name, {
                        "op": "list_mcp_tasks", "endpoint_id": "kimicode",
                        "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good", "proofDb": str(attacker_proof_db),
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r1.get("code"), "untrusted_proof_source")
                    self.assertEqual(r1_camel.get("code"), "untrusted_proof_source")
                    self.assertEqual(_proof_used_count(attacker_proof_db, "atk-n1"), 0)
                    proof_source_denials["1_client_override_proof_db"] = {"snake": r1.get("code"), "camel": r1_camel.get("code")}

                    # 2) 注册不符（未登记端点 + 覆盖 roots）
                    r2a = call_admin_pipe(pipe_name, {
                        "op": "list_mcp_tasks", "endpoint_id": "ghost-endpoint",
                        "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    r2b = call_admin_pipe(pipe_name, {
                        "op": "list_mcp_tasks", "endpoint_id": "kimicode",
                        "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good", "roots": ["C:\\"],
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertIs(r2a.get("ok"), False)
                    self.assertIs(r2b.get("ok"), False)
                    self.assertNotIn("tasks", r2a)
                    self.assertNotIn("tasks", r2b)
                    proof_source_denials["2_registration_mismatch"] = {"ghost": r2a.get("code"), "rootsOverride": r2b.get("code")}

                    # 3) 连接不符（已撤销连接）+ 客户端 SID 白名单拒绝
                    r3a = call_admin_pipe(pipe_name, {
                        "op": "read_mcp_inbox", "endpoint_id": "kimicode",
                        "tool_name": "trisession_read_inbox", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-revoked",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    r3b = call_admin_pipe(pipe_name, {
                        "op": "read_mcp_inbox", "endpoint_id": "kimicode-sid-deny",
                        "tool_name": "trisession_read_inbox", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r3a.get("code"), "mcp_connection_untrusted")
                    self.assertEqual(r3b.get("code"), "mcp_client_sid_denied")
                    self.assertNotIn("messages", r3a)
                    self.assertNotIn("messages", r3b)
                    proof_source_denials["3_connection_and_sid_mismatch"] = {"conn": r3a.get("code"), "sid": r3b.get("code")}

                    # 4) 原会话不符
                    n4 = _write_proof(proof_db, conv_other, "trisession_claim_task", {"taskId": t_main},
                                      connection_id="conn-kw-good", binding_generation="1", task_id=t_main)
                    r4 = call_admin_pipe(pipe_name, {
                        "op": "claim_mcp_task", "endpoint_id": "kimicode",
                        "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_main},
                        "proof_nonce": n4, "connection_id": "conn-kw-good",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r4.get("code"), "proof_denied")
                    self.assertEqual(_proof_used_count(proof_db, n4), 0)
                    proof_source_denials["4_wrong_conv_session"] = {"code": r4.get("code"), "proofUsed": 0}

                    # 5) 错任务
                    n5 = _write_proof(proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                                      connection_id="conn-kw-good", binding_generation="1", task_id="T-OTHER")
                    r5 = call_admin_pipe(pipe_name, {
                        "op": "claim_mcp_task", "endpoint_id": "kimicode",
                        "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_main},
                        "proof_nonce": n5, "connection_id": "conn-kw-good",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r5.get("code"), "proof_denied")
                    self.assertEqual(_proof_used_count(proof_db, n5), 0)
                    proof_source_denials["5_wrong_task"] = {"code": r5.get("code"), "proofUsed": 0}

                    # 6) 错绑定代次
                    n6 = _write_proof(proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                                      connection_id="conn-kw-good", binding_generation="99", task_id=t_main)
                    r6 = call_admin_pipe(pipe_name, {
                        "op": "claim_mcp_task", "endpoint_id": "kimicode",
                        "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_main},
                        "proof_nonce": n6, "connection_id": "conn-kw-good",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r6.get("code"), "proof_denied")
                    self.assertEqual(_proof_used_count(proof_db, n6), 0)
                    proof_source_denials["6_wrong_binding_gen"] = {"code": r6.get("code"), "proofUsed": 0}

                    # 7) 已过期
                    n7 = _write_proof(proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                                      connection_id="conn-kw-good", binding_generation="1", task_id=t_main,
                                      issued_offset=-20.0, expires_offset=-5.0)
                    r7 = call_admin_pipe(pipe_name, {
                        "op": "claim_mcp_task", "endpoint_id": "kimicode",
                        "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_main},
                        "proof_nonce": n7, "connection_id": "conn-kw-good",
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r7.get("code"), "proof_denied")
                    self.assertEqual(_proof_used_count(proof_db, n7), 0)
                    proof_source_denials["7_expired_proof"] = {"code": r7.get("code"), "proofUsed": 0}

                    self.assertEqual(svc.store.last_seq(), ev_before)
                    self.assertEqual(_proof_used_count(proof_db, canary_nonce), 0)
                    self.assertEqual(len(adapter_calls), 0)

                    for token in ("", "0" * 64):
                        invalid_conn = call_admin_pipe(pipe_name, {
                            "op": "list_mcp_tasks", "endpoint_id": "kimicode",
                            "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                            "proof_nonce": canary_nonce, "connection_id": "conn-kw-good", "connection_proof": token,
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertEqual(invalid_conn.get("code"), "mcp_connection_untrusted")
                        self.assertEqual(svc.store.last_seq(), ev_before)
                        self.assertEqual(_proof_used_count(proof_db, canary_nonce), 0)

                    # 单独复核可信连接的无效过期值。保持相同会话/代次和一条未消费合法证明。
                    non_finite_expiry: dict[str, Any] = {}
                    with closing(sqlite3.connect(str(proof_db))) as conn:
                        expiry_before = conn.execute(
                            "SELECT expires_at FROM trusted_connections WHERE connection_id = ?",
                            ("conn-kw-good",),
                        ).fetchone()[0]
                        try:
                            for tag, expiry in (("positive_infinity", float("inf")), ("nan_text", "NaN")):
                                with self.subTest(trusted_connection_expiry=tag):
                                    conn.execute(
                                        "UPDATE trusted_connections SET expires_at = ? WHERE connection_id = ?",
                                        (expiry, "conn-kw-good"),
                                    )
                                    conn.commit()
                                    invalid_expiry = call_admin_pipe(pipe_name, {
                                        "op": "list_mcp_tasks", "endpoint_id": "kimicode",
                                        "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                                        "connection_id": "conn-kw-good",
                                    }, expected_server_sid=cur_sid, require_server_identity=True)
                                    self.assertIs(invalid_expiry.get("ok"), False)
                                    self.assertEqual(invalid_expiry.get("code"), "mcp_connection_untrusted")
                                    self.assertNotIn("tasks", invalid_expiry)
                                    self.assertEqual(_proof_used_count(proof_db, canary_nonce), 0)
                                    self.assertEqual(svc.store.last_seq(), ev_before)
                                    self.assertEqual(len(adapter_calls), 0)
                                    non_finite_expiry[tag] = {"code": invalid_expiry["code"], "proofConsumed": 0}
                        finally:
                            conn.execute(
                                "UPDATE trusted_connections SET expires_at = ? WHERE connection_id = ?",
                                (expiry_before, "conn-kw-good"),
                            )
                            conn.commit()

                    # 8) 重放
                    ok_list = call_admin_pipe(pipe_name, {
                        "op": "list_mcp_tasks", "endpoint_id": "kimicode",
                        "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good", "proof_nonce": canary_nonce,
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertTrue(ok_list.get("ok"), ok_list)
                    self.assertEqual(_proof_used_count(proof_db, canary_nonce), 1)
                    r8 = call_admin_pipe(pipe_name, {
                        "op": "list_mcp_tasks", "endpoint_id": "kimicode",
                        "tool_name": "trisession_list_tasks", "tool_args": {"taskId": t_main},
                        "connection_id": "conn-kw-good", "proof_nonce": canary_nonce,
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertEqual(r8.get("code"), "proof_denied")
                    self.assertNotIn("tasks", r8)
                    self.assertEqual(len(adapter_calls), 0)
                    proof_source_denials["8_replay_consumed_proof"] = {"code": r8.get("code"), "adapterCalls": 0}

                # ========== Part B: MCP 5/5 + 幂等 + 旧尝试 1/1 拒绝 + 质量缺陷拒绝不耗证明 ==========
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                    mcp_srv = ToolServer(state, cfg, "kimicode", source="real", mode="native", coordinator_pipe=pipe_name)
                    # 1/5 list_tasks
                    list_nonce = _write_proof(proof_db, conv_kw, "trisession_list_tasks", {"taskId": t_main},
                                 connection_id="conn-kw-good", binding_generation="1", task_id=t_main)
                    res_list = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "trisession_list_tasks", "arguments": {"taskId": t_main}},
                    }, proof_nonce=list_nonce, connection_id="conn-kw-good")["result"]
                    self.assertFalse(res_list.get("isError", False), res_list)

                    # 2/5 claim_task + 幂等重复（新增领取 = 0）
                    atomic_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                        connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=1,
                    )
                    before_claim = svc.store.last_seq()
                    base_apply = svc.store.apply_rows
                    observed_proof_update = threading.Event()

                    def deny_claim_commit(conn, rows):
                        base_apply(conn, rows)

                        def authorize(action, argument, extra, schema, trigger):
                            if action == sqlite3.SQLITE_UPDATE and argument == "proofs" and schema == "call_proofs" and extra == "used_at":
                                observed_proof_update.set()
                            if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
                                return sqlite3.SQLITE_DENY
                            return sqlite3.SQLITE_OK

                        conn.set_authorizer(authorize)

                    with patch.object(svc.store, "apply_rows", side_effect=deny_claim_commit):
                        failed_claim = handle_message(mcp_srv, {
                            "jsonrpc": "2.0", "id": 2002, "method": "tools/call",
                            "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                        }, proof_nonce=atomic_nonce, connection_id="conn-kw-good")["result"]
                    self.assertTrue(failed_claim["isError"])
                    self.assertTrue(observed_proof_update.is_set())
                    self.assertEqual(svc.store.last_seq(), before_claim)
                    self.assertEqual(_proof_used_count(proof_db, atomic_nonce), 0)
                    self.assertEqual(svc.store.rows("attempts", task_id=t_main, role="kimicode"), [])
                    self.assertEqual(svc.store.rows("receipts", task_id=t_main, role="kimicode"), [])

                    # 中止进程发生在两库已经收到写入且尚未 COMMIT 的边界。
                    crash_program = """
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from trisession.adapters import build_registry
from trisession.admin_auth import get_current_windows_token_identity
from trisession.core import Service
state, config = Path(sys.argv[2]), Path(sys.argv[3])
token = get_current_windows_token_identity()
svc = Service(state, build_registry(state / "real", config, mode="native"), source="real",
              coordinator_service=True, trusted_config_owners=[token.user_sid])
original = svc.store.record
def halt_after_write(event, **kwargs):
    if event == "task.claimed":
        after_apply = kwargs["after_apply"]
        def halt(conn):
            after_apply(conn)
            os._exit(78)
        kwargs["after_apply"] = halt
    return original(event, **kwargs)
svc.store.record = halt_after_write
proof = json.loads(sys.stdin.read())
svc.handle_coordinator_pipe_request({
    "op":"claim_mcp_task","endpoint_id":"kimicode","tool_name":"trisession_claim_task",
    "tool_args":{"taskId":sys.argv[4]},"connection_id":"conn-kw-good",
    "connection_proof":proof["connection_proof"],"proof_nonce":proof["proof_nonce"],
}, token)
"""
                    crashed = subprocess.run(
                        [sys.executable, "-B", "-c", crash_program, str(SRC), str(state), str(cfg), t_main],
                        input=json.dumps({"connection_proof": fixture_connection_proof("conn-kw-good"),
                                          "proof_nonce": atomic_nonce}), encoding="utf-8",
                        capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 78, crashed.stderr)
                    # 先通过正常 SQLite 连接恢复热日志，再分别读回两库。
                    self.assertEqual(svc.store.last_seq(), before_claim)
                    with closing(sqlite3.connect(str(proof_db))) as recovered:
                        self.assertEqual(recovered.execute(
                            "SELECT used FROM proofs WHERE nonce=?", (atomic_nonce,),
                        ).fetchone()[0], 0)
                    self.assertEqual(svc.store.rows("attempts", task_id=t_main, role="kimicode"), [])
                    self.assertEqual(svc.store.rows("receipts", task_id=t_main, role="kimicode"), [])

                    res_claim1 = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                    }, proof_nonce=atomic_nonce, connection_id="conn-kw-good")["result"]
                    self.assertFalse(res_claim1.get("isError", False), res_claim1)
                    self.assertEqual(_proof_used_count(proof_db, atomic_nonce), 1)
                    claim_a1 = res_claim1["structuredContent"]["claimReceiptId"]
                    attempts_after_claim1 = len(svc.store.rows("attempts", task_id=t_main, role="kimicode"))
                    retry_nonce = _write_proof(proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                                 connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=1)
                    same_args_claim = {
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                    }
                    before_replay = svc.store.last_seq()
                    for nonce, code in (
                        ("", "proof_nonce_required"),
                        ("bad nonce", "proof_nonce_required"),
                        ("unregistered-nonce", "proof_denied"),
                        (retry_nonce.lower(), "proof_denied"),
                        (atomic_nonce, "proof_denied"),
                    ):
                        with self.subTest(nonce_kind=code):
                            blocked = handle_message(
                                mcp_srv, same_args_claim, connection_id="conn-kw-good", proof_nonce=nonce,
                            )["result"]
                            self.assertEqual(blocked["_meta"]["errorCode"], code)
                            self.assertNotIn("structuredContent", blocked)
                            self.assertEqual(_proof_used_count(proof_db, retry_nonce), 0)
                            self.assertEqual(svc.store.last_seq(), before_replay)
                    res_claim_dup = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                    }, proof_nonce=retry_nonce, connection_id="conn-kw-good")["result"]
                    self.assertTrue(res_claim_dup["structuredContent"]["duplicate"])
                    self.assertEqual(_proof_used_count(proof_db, retry_nonce), 1)
                    self.assertEqual(len(svc.store.rows("attempts", task_id=t_main, role="kimicode")), attempts_after_claim1)

                    # 3/5 send_message
                    msg_args = {"taskId": t_main, "toRole": "codex", "kind": "question", "body": "SECRET_MCP_BODY_R7"}
                    send_proof = _write_proof(proof_db, conv_kw, "trisession_send_message", msg_args,
                                              connection_id="conn-kw-good", binding_generation="1", task_id=t_main,
                                              attempt_no=1)
                    seq_before_send = svc.store.last_seq()
                    original_record = svc.store.record

                    def change_target_during_send(event, **kwargs):
                        if event == "message.inbox":
                            with svc.store.connect() as conn:
                                conn.execute("UPDATE bindings SET revoked_at=? WHERE role='codex'",
                                             (datetime.now(timezone.utc).isoformat(),))
                        return original_record(event, **kwargs)

                    try:
                        with patch.object(svc.store, "record", side_effect=change_target_during_send):
                            denied_send = handle_message(mcp_srv, {
                                "jsonrpc": "2.0", "id": 4004, "method": "tools/call",
                                "params": {"name": "trisession_send_message", "arguments": msg_args},
                            }, proof_nonce=send_proof, connection_id="conn-kw-good")["result"]
                        self.assertEqual(denied_send["_meta"]["errorCode"], "mcp_binding_revoked")
                        self.assertEqual(svc.store.last_seq(), seq_before_send)
                        self.assertEqual(_proof_used_count(proof_db, send_proof), 0)
                        self.assertEqual(svc.store.rows("message_receipts", task_id=t_main), [])
                    finally:
                        with svc.store.connect() as conn:
                            conn.execute("UPDATE bindings SET revoked_at='' WHERE role='codex'")
                    res_send = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                        "params": {"name": "trisession_send_message", "arguments": msg_args},
                    }, proof_nonce=send_proof, connection_id="conn-kw-good")["result"]
                    self.assertFalse(res_send.get("isError", False), res_send)
                    q_msg_id = res_send["structuredContent"]["message"]["msg_id"]

                    # 特权管道 status 脱敏验证（绝不泄露 SECRET_MCP_BODY_R7 或原会话全量 ID）
                    priv_st = call_admin_pipe(pipe_name, {"op": "status", "args": {"task_id": t_main}},
                                              expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertTrue(priv_st.get("ok"))
                    self.assertNotIn("SECRET_MCP_BODY_R7", json.dumps(priv_st, ensure_ascii=False))

                    # 保留管道操作 answer_message + verify_message（合法公开管道调用各 1/1）
                    with patch.object(svc.adapters, "deliver", return_value={"state": "unknown", "detail": "pending-readback"}):
                        r_ans_ok = call_admin_pipe(pipe_name, {
                            "op": "answer_message",
                            "grant": _grant("answer_message", role="codex", task_id=t_main),
                            "args": {"task_id": t_main, "msg_id": q_msg_id, "from_role": "codex", "body": "A1_SECRET_ANSWER"},
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                    ans_msg = r_ans_ok.get("reply") or {}
                    self.assertTrue(bool(ans_msg.get("msg_id")), r_ans_ok)
                    ans_msg_id = str(ans_msg["msg_id"])
                    with patch.object(svc.adapters, "verify", return_value={
                        "state": "delivered",
                        "receipt": {
                            "delivery_id": ans_msg["delivery_id"],
                            "host": ans_msg["target_host"],
                            "session_id": ans_msg["target_session_id"],
                        },
                    }):
                        r_vm_ok = call_admin_pipe(pipe_name, {
                            "op": "verify_message",
                            "grant": _grant("verify_message", role="scheduler", task_id=t_main),
                            "args": {"task_id": t_main, "msg_id": ans_msg_id},
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertTrue(r_vm_ok.get("ok"), r_vm_ok)
                    self.assertEqual(r_vm_ok.get("state"), "delivered")

                    # 4/5 read_inbox（a1 期间能读到 A1_SECRET_ANSWER）
                    first_inbox_nonce = _write_proof(proof_db, conv_kw, "trisession_read_inbox", {"taskId": t_main},
                                 connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=1)
                    res_inbox = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                        "params": {"name": "trisession_read_inbox", "arguments": {"taskId": t_main}},
                    }, proof_nonce=first_inbox_nonce, connection_id="conn-kw-good")["result"]
                    self.assertFalse(res_inbox.get("isError", False), res_inbox)

                    # 同任务同绑定旧尝试 1/1 拒绝：a1 超时停写 -> 领单 a2 -> 旧 a1 claimReceiptId 提交拒绝且 a1 消息正文读回 = 0
                    svc.set_operation_grant(_grant("timeout", task_id=t_main))
                    svc.timeout(task_id=t_main, role="kimicode", attempt_no=1, note="r7-stale-test")
                    paused_at = datetime.fromisoformat(svc.branch(t_main, "kimicode")["pause_at"])
                    host_stopped_at = (paused_at + timedelta(milliseconds=1)).isoformat()
                    children_stopped_at = (paused_at + timedelta(milliseconds=2)).isoformat()
                    writes_checked_at = (paused_at + timedelta(milliseconds=3)).isoformat()
                    stop_ev = _sign_stop_evidence({
                        "taskId": t_main, "role": "kimicode", "attemptId": "1",
                        "host": "h-kw", "sessionId": "s-kw-1", "bindingGeneration": "1",
                        "hostEventId": "H-STOP-1", "stoppedAt": host_stopped_at,
                        "childrenEventId": "C-STOP-1", "childrenStoppedAt": children_stopped_at,
                        "pendingWritesEvidence": {
                            "taskId": t_main, "role": "kimicode", "attemptId": "1",
                            "host": "h-kw", "sessionId": "s-kw-1",
                            "pendingWrites": 0, "eventId": "P-CHK-1", "checkedAt": writes_checked_at,
                        },
                        "expectedSubtaskIds": ["sub-1"],
                        "children": [{
                            "id": "sub-1", "eventId": "CH-1", "stoppedAt": children_stopped_at,
                            "taskId": t_main, "role": "kimicode", "attemptId": "1",
                            "host": "h-kw", "sessionId": "s-kw-1",
                        }],
                        "observerType": "host_process_observer", "observerIssuerId": "r7-issuer",
                    }, ledger_id=lid, issuer_secret=issuer_sec)
                    svc.set_operation_grant(_grant("stop_confirm", task_id=t_main))
                    with patch.object(svc.adapters, "stop", return_value={"state": "confirmed", "evidence": stop_ev}):
                        svc.stop_confirm(
                            task_id=t_main, role="kimicode", attempt_no=1,
                            evidence="confirmed", children_stopped=True, children_evidence="sub-1 stopped",
                        )
                    stale_inbox_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_read_inbox", {"taskId": t_main},
                        connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=1,
                    )
                    stale_claim_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                        connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=1,
                    )
                    next_claim_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                        connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=2,
                    )
                    seq_before_stale_claim = svc.store.last_seq()
                    stale_claim = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 63, "method": "tools/call",
                        "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                    }, proof_nonce=stale_claim_nonce, connection_id="conn-kw-good")["result"]
                    self.assertEqual(stale_claim["_meta"]["errorCode"], "proof_denied")
                    self.assertEqual(_proof_used_count(proof_db, stale_claim_nonce), 0)
                    self.assertEqual(_proof_used_count(proof_db, next_claim_nonce), 0)
                    self.assertEqual(svc.store.last_seq(), seq_before_stale_claim)
                    self.assertEqual(svc.branch(t_main, "kimicode")["current_attempt"], "1")

                    res_claim_a2 = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                        "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                    }, proof_nonce=next_claim_nonce, connection_id="conn-kw-good")["result"]
                    claim_a2 = res_claim_a2["structuredContent"]["claimReceiptId"]
                    self.assertEqual(res_claim_a2["structuredContent"]["attempt"], 2)
                    self.assertEqual(_proof_used_count(proof_db, stale_claim_nonce), 0)
                    self.assertEqual(_proof_used_count(proof_db, next_claim_nonce), 1)

                    events_before_stale_inbox = svc.store.last_seq()
                    stale_inbox = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 60, "method": "tools/call",
                        "params": {"name": "trisession_read_inbox", "arguments": {"taskId": t_main}},
                    }, proof_nonce=stale_inbox_nonce, connection_id="conn-kw-good")["result"]
                    self.assertEqual(stale_inbox["_meta"]["errorCode"], "proof_denied")
                    self.assertNotIn("structuredContent", stale_inbox)
                    self.assertEqual(_proof_used_count(proof_db, stale_inbox_nonce), 0)
                    self.assertEqual(svc.store.last_seq(), events_before_stale_inbox)

                    unscoped_inbox_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_read_inbox", {},
                        connection_id="conn-kw-good", binding_generation="1",
                    )
                    unscoped_inbox = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 62, "method": "tools/call",
                        "params": {"name": "trisession_read_inbox", "arguments": {}},
                    }, proof_nonce=unscoped_inbox_nonce, connection_id="conn-kw-good")["result"]
                    self.assertEqual(unscoped_inbox["_meta"]["errorCode"], "bad_arguments")
                    self.assertNotIn("structuredContent", unscoped_inbox)
                    self.assertEqual(_proof_used_count(proof_db, unscoped_inbox_nonce), 0)

                    # a2 期间读收件箱绝不能读回旧尝试 a1 的消息正文 A1_SECRET_ANSWER
                    inbox_a2_nonce = _write_proof(proof_db, conv_kw, "trisession_read_inbox", {"taskId": t_main},
                                 connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=2)
                    res_inbox_a2 = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 61, "method": "tools/call",
                        "params": {"name": "trisession_read_inbox", "arguments": {"taskId": t_main}},
                    }, proof_nonce=inbox_a2_nonce, connection_id="conn-kw-good")["result"]
                    self.assertNotIn("A1_SECRET_ANSWER", json.dumps(res_inbox_a2, ensure_ascii=False))

                    ev_kw = ws_kw / "r7-kw.log"
                    ev_kw.write_text("r7-kw-evidence", encoding="utf-8")
                    stale_sub_args = {
                        "taskId": t_main, "claimReceiptId": claim_a1,
                        "summary": "stale-a1-submit",
                        "assertions": [{"name": "ok", "passed": True}],
                        "evidence": [{"path": str(ev_kw), "sha256": _sha256_file(ev_kw)}],
                        "artifacts": [{"id": "r7-kw.log", "path": str(ev_kw), "sha256": _sha256_file(ev_kw)}],
                        "runNo": 1,
                    }
                    stale_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_submit_result", stale_sub_args,
                        nonce="stale-a1-proof", connection_id="conn-kw-good",
                        binding_generation="1", task_id=t_main, attempt_no=2,
                    )
                    ev_before_stale = svc.store.last_seq()
                    stale_res = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                        "params": {"name": "trisession_submit_result", "arguments": stale_sub_args},
                    }, proof_nonce=stale_nonce, connection_id="conn-kw-good")["result"]
                    self.assertTrue(stale_res.get("isError"))
                    self.assertEqual(stale_res["_meta"]["errorCode"], "claim_mismatch")
                    self.assertEqual(svc.store.last_seq(), ev_before_stale)
                    self.assertEqual(_proof_used_count(proof_db, stale_nonce), 0)

                    # R7A P0-1 回归：质量缺陷拒绝（needs_verification）绝不消耗未用合法证明
                    bad_qual_args = dict(stale_sub_args, claimReceiptId=claim_a2,
                                         assertions=[{"name": "fail", "passed": False}])
                    bad_qual_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_submit_result", bad_qual_args,
                        nonce="bad-qual-proof", connection_id="conn-kw-good",
                        binding_generation="1", task_id=t_main, attempt_no=2,
                    )
                    bad_qual_res = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 71, "method": "tools/call",
                        "params": {"name": "trisession_submit_result", "arguments": bad_qual_args},
                    }, proof_nonce=bad_qual_nonce, connection_id="conn-kw-good")["result"]
                    self.assertTrue(bad_qual_res.get("isError"))
                    self.assertEqual(bad_qual_res["_meta"]["errorCode"], "needs_verification")
                    self.assertEqual(_proof_used_count(proof_db, bad_qual_nonce), 0)

                    # 5/5 submit_result 合法提交 + 重复幂等（新增有效交回 = 0）
                    good_sub_args = dict(stale_sub_args, claimReceiptId=claim_a2, summary="good-a2-submit")
                    submit_nonce = _write_proof(proof_db, conv_kw, "trisession_submit_result", good_sub_args,
                                 connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=2)
                    res_sub = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                        "params": {"name": "trisession_submit_result", "arguments": good_sub_args},
                    }, proof_nonce=submit_nonce, connection_id="conn-kw-good")["result"]
                    self.assertFalse(res_sub.get("isError", False), res_sub)
                    self.assertEqual(res_sub["structuredContent"]["state"], "accepted")
                    hb_count_after_sub = len([
                        r for r in svc.store.rows("receipts", task_id=t_main, role="kimicode")
                        if r["kind"] == "handback" and r["state"] == "accepted"
                    ])
                    resubmit_nonce = _write_proof(proof_db, conv_kw, "trisession_submit_result", good_sub_args,
                                 connection_id="conn-kw-good", binding_generation="1", task_id=t_main, attempt_no=2)
                    res_sub_dup = handle_message(mcp_srv, {
                        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                        "params": {"name": "trisession_submit_result", "arguments": good_sub_args},
                    }, proof_nonce=resubmit_nonce, connection_id="conn-kw-good")["result"]
                    self.assertFalse(res_sub_dup.get("isError", False), res_sub_dup)
                    self.assertEqual(len([
                        r for r in svc.store.rows("receipts", task_id=t_main, role="kimicode")
                        if r["kind"] == "handback" and r["state"] == "accepted"
                    ]), hb_count_after_sub)

                    # 无管道写工具拒绝证明 0 -> 0 回归
                    cfg_nopipe = tmp / "cfg-nopipe"
                    (cfg_nopipe / "mcp").mkdir(parents=True, exist_ok=True)
                    (cfg_nopipe / "mcp" / "kimicode.json").write_text(json.dumps({
                        "endpointId": "kimicode", "sessionKey": "kimicode", "host": "h-kw",
                        "sessionId": "s-kw-1", "workspace": str(ws_kw), "hostType": "kimicode",
                        "roots": [str(ws_kw)],
                    }), encoding="utf-8")
                    np_nonce = _write_proof(
                        proof_db, conv_kw, "trisession_claim_task", {"taskId": t_main},
                        nonce="nopipe-zero-proof", connection_id="conn-kw-good",
                        binding_generation="1", task_id=t_main,
                    )
                    np_srv = ToolServer(
                        state, cfg_nopipe, "kimicode", source="real", mode="native",
                        proof_db=proof_db, expected_conv_digest=conv_kw,
                    )
                    np_res = handle_message(np_srv, {
                        "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                        "params": {"name": "trisession_claim_task", "arguments": {"taskId": t_main}},
                    }, connection_id="conn-kw-good")["result"]
                    self.assertEqual(np_res["_meta"]["errorCode"], "real_single_writer_required")
                    self.assertEqual(_proof_used_count(proof_db, np_nonce), 0)

                # ========== Part C: 6 个额外原始管道操作逐项核验 ==========
                svc.set_operation_grant(_grant("dispatch", task_id=t_main))
                with patch.object(svc.adapters, "probe", return_value=[]), \
                     patch.object(svc.adapters, "deliver", return_value={"state": "queued", "delivery_id": "DEL-DSH-Q1"}):
                    svc.dispatch(task_id=t_main, roles=["dsh"])

                raw_ops_evidence: dict[str, Any] = {
                    "missingGrant": {}, "wrongRole": {}, "wrongActionWithValidRole": {},
                    "wrongTask": {}, "validAllowedOps": {}, "disabledOps": {},
                }
                adapter_calls.clear()
                with patch.object(svc.adapters, "deliver", side_effect=_track_deliver), \
                     patch.object(svc.adapters, "verify", side_effect=_track_verify), \
                     patch.object(svc.adapters, "poll", side_effect=_track_poll), \
                     patch.object(svc.adapters, "stop", side_effect=_track_stop):
                    ev_raw_before = svc.store.last_seq()
                    raw_cases = {
                        "poll": {"task_id": t_main},
                        "verify_delivery": {"task_id": t_main, "role": "dsh"},
                        "handback": {"task_id": t_main, "role": "dsh", "attempt_no": 1},
                        "send_message": {"task_id": t_main, "from_role": "codex", "to_role": "dsh", "kind": "note", "body": "x"},
                        "answer_message": {"task_id": t_main, "msg_id": q_msg_id, "from_role": "codex", "body": "ans"},
                        "verify_message": {"task_id": t_main, "msg_id": q_msg_id},
                    }
                    # 1) 缺授权 6/6 拒绝
                    for op_name, op_args in raw_cases.items():
                        resp = call_admin_pipe(pipe_name, {"op": op_name, "args": op_args},
                                               expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertIs(resp.get("ok"), False, (op_name, resp))
                        raw_ops_evidence["missingGrant"][op_name] = resp.get("code")
                    # 2) 错角色 6/6 拒绝
                    for op_name, op_args in raw_cases.items():
                        bad_role = "scheduler" if op_name == "answer_message" else "antigravity"
                        bad_g = _grant(op_name, role=bad_role, task_id=t_main)
                        resp = call_admin_pipe(pipe_name, {"op": op_name, "grant": bad_g, "args": op_args},
                                               expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertIs(resp.get("ok"), False, (op_name, resp))
                        raw_ops_evidence["wrongRole"][op_name] = resp.get("code")
                    # 3) 合法角色 + 错动作 独立 6/6 拒绝
                    for op_name, op_args in raw_cases.items():
                        bad_act_g = _grant("create_task", role="codex", task_id="")
                        resp = call_admin_pipe(pipe_name, {"op": op_name, "grant": bad_act_g, "args": op_args},
                                               expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertIs(resp.get("ok"), False, (op_name, resp))
                        raw_ops_evidence["wrongActionWithValidRole"][op_name] = resp.get("code")
                    # 4) 有任务作用域的保留入口另验错任务 4/4 拒绝
                    for op_name in ("poll", "verify_delivery", "answer_message", "verify_message"):
                        wt_g = _grant(op_name, role="codex", task_id="T-WRONG-SCOPE")
                        resp = call_admin_pipe(pipe_name, {"op": op_name, "grant": wt_g, "args": raw_cases[op_name]},
                                               expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertIs(resp.get("ok"), False, (op_name, resp))
                        raw_ops_evidence["wrongTask"][op_name] = resp.get("code")
                    self.assertEqual(len(adapter_calls), 0, adapter_calls)
                    self.assertEqual(svc.store.last_seq(), ev_raw_before)
                    # 5) 2 个已关闭入口明确拒绝 raw_pipe_op_disabled
                    for dis_op in ("handback", "send_message"):
                        r_dis = call_admin_pipe(pipe_name, {"op": dis_op, "grant": _grant("dispatch", task_id=t_main), "args": raw_cases[dis_op]},
                                                expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertEqual(r_dis.get("code"), "raw_pipe_op_disabled")
                        raw_ops_evidence["disabledOps"][dis_op] = {"code": r_dis.get("code"), "error": r_dis.get("error")}

                # 6) poll & verify_delivery 合法公开管道调用各 1/1
                dsh_att = svc.attempt(t_main, "dsh", 1)
                with patch.object(svc.adapters, "poll", return_value={
                    "state": "delivered", "delivery_id": dsh_att["delivery_id"],
                    "receipt": {"delivery_id": dsh_att["delivery_id"], "host": "h-dsh", "session_id": "s-dsh-1"},
                }):
                    r_poll_ok = call_admin_pipe(pipe_name, {
                        "op": "poll", "grant": _grant("poll", role="scheduler", task_id=t_main),
                        "args": {"task_id": t_main},
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                self.assertTrue(r_poll_ok.get("ok"), r_poll_ok)
                raw_ops_evidence["validAllowedOps"]["poll"] = {"ok": True, "advanced": len(r_poll_ok.get("advanced") or [])}

                with svc.store.connect() as conn:
                    conn.execute("UPDATE attempts SET state='unknown' WHERE task_id=? AND role='dsh' AND attempt_no='1'", (t_main,))
                    conn.execute("UPDATE branches SET status='blocked' WHERE task_id=? AND role='dsh'", (t_main,))
                    conn.commit()
                with patch.object(svc.adapters, "verify", return_value={
                    "state": "delivered",
                    "receipt": {"delivery_id": dsh_att["delivery_id"], "host": "h-dsh", "session_id": "s-dsh-1"},
                }):
                    r_vd_ok = call_admin_pipe(pipe_name, {
                        "op": "verify_delivery", "grant": _grant("verify_delivery", role="scheduler", task_id=t_main),
                        "args": {"task_id": t_main, "role": "dsh"},
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                self.assertTrue(r_vd_ok.get("ok"), r_vd_ok)
                self.assertEqual(r_vd_ok.get("state"), "delivered")
                raw_ops_evidence["validAllowedOps"]["verify_delivery"] = {"ok": True, "state": "delivered"}
                raw_ops_evidence["validAllowedOps"]["answer_message"] = {"ok": True, "replyMsgId": ans_msg_id}
                raw_ops_evidence["validAllowedOps"]["verify_message"] = {"ok": True, "state": "delivered"}

                # ========== Part D: 在途变化同步屏障 4/4（真适配器计数 + 真提交事务回滚 + 0 证明消费） ==========
                barrier_results: dict[str, Any] = {}
                # D1 & D2（先于首次副作用/适配器调用）：经公开管道调 verify_delivery（主控授权），
                # 在预检之后、adapters.verify 之前用同步屏障暂停，分别提交主控撤销与主控换绑，
                # 验证 _check_pending_op_guard_now 拦截且真实 adapter_calls == 0、writes == 0、consumed_grants == 0！
                for mode_change in ("revoke", "rebind"):
                    with svc.store.connect() as conn:
                        conn.execute("UPDATE attempts SET state='unknown' WHERE task_id=? AND role='dsh' AND attempt_no='1'", (t_main,))
                        conn.execute("UPDATE branches SET status='blocked' WHERE task_id=? AND role='dsh'", (t_main,))
                        conn.execute("UPDATE bindings SET revoked_at='', verified='1', generation='1', session_id='s-codex-1' WHERE role='codex'")
                        conn.commit()
                    g_vd = _grant("verify_delivery", role="codex", task_id=t_main)
                    with closing(_ro_sqlite(state / "real" / "hub.sqlite3")) as c0:
                        cg_before = int(c0.execute("SELECT count(*) FROM consumed_grants").fetchone()[0])
                    ev_before_d = svc.store.last_seq()
                    real_adapter_hits = 0
                    order_log: list[str] = []
                    entered, release = threading.Event(), threading.Event()
                    orig_vd = svc.verify_delivery

                    def _real_verify_counter(*a, **kw):
                        nonlocal real_adapter_hits
                        real_adapter_hits += 1
                        return {"state": "delivered"}

                    def _barrier_before_adapter(*a, **kw):
                        order_log.append("barrier_before_adapter")
                        entered.set()
                        self.assertTrue(release.wait(timeout=5.0))
                        order_log.append("resumed_before_adapter")
                        return orig_vd(*a, **kw)

                    def _mutator_d() -> None:
                        self.assertTrue(entered.wait(timeout=5.0))
                        with closing(sqlite3.connect(str(state / "real" / "hub.sqlite3"), isolation_level=None, timeout=5.0)) as ic:
                            ic.execute("BEGIN IMMEDIATE")
                            if mode_change == "revoke":
                                ic.execute("UPDATE bindings SET revoked_at=?, generation='2' WHERE role='codex'",
                                           (datetime.now(timezone.utc).isoformat(),))
                            else:
                                ic.execute("UPDATE bindings SET session_id='s-codex-rebound', generation='2' WHERE role='codex'")
                            ic.execute("COMMIT")
                        order_log.append(f"identity_{mode_change}_committed")
                        release.set()

                    th_d = threading.Thread(target=_mutator_d, daemon=True)
                    th_d.start()
                    with patch.object(svc, "verify_delivery", side_effect=_barrier_before_adapter), \
                         patch.object(svc.adapters, "verify", side_effect=_real_verify_counter):
                        resp_d = call_admin_pipe(pipe_name, {
                            "op": "verify_delivery", "grant": g_vd,
                            "args": {"task_id": t_main, "role": "dsh"},
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                    th_d.join(timeout=5.0)
                    with closing(_ro_sqlite(state / "real" / "hub.sqlite3")) as c1:
                        cg_after = int(c1.execute("SELECT count(*) FROM consumed_grants").fetchone()[0])
                    self.assertIs(resp_d.get("ok"), False, (mode_change, resp_d))
                    self.assertEqual(real_adapter_hits, 0)
                    self.assertEqual(svc.store.last_seq(), ev_before_d)
                    self.assertEqual(cg_after - cg_before, 0)
                    barrier_results[f"{mode_change}_before_first_side_effect"] = {
                        "entry": "verify_delivery",
                        "code": resp_d.get("code"),
                        "order": order_log,
                        "adapterCalls": real_adapter_hits,
                        "businessWrites": svc.store.last_seq() - ev_before_d,
                        "grantConsumed": cg_after - cg_before,
                    }

                # 恢复 codex 绑定以便继续 D3 & D4（先于业务提交）
                with svc.store.connect() as conn:
                    conn.execute("UPDATE bindings SET revoked_at='', verified='1', generation='1', session_id='s-codex-1' WHERE role='codex'")
                    conn.commit()
                ws_bar = tmp / "ws-bar"
                ws_bar.mkdir(parents=True, exist_ok=True)
                svc.set_operation_grant(_grant("bind"))
                svc.bind(
                    role="opencode", host="h-oc", session_id="s-oc-1", account="acct",
                    workspace=str(ws_bar), host_version="1.0", harness="kimicode", transport="mcp-claim",
                    verified=True, evidence=_ev("h-oc", "s-oc-1"),
                )
                svc.set_operation_grant(_grant("create_task"))
                t_bar = svc.create_task(
                    title="R7-Barriers",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "opencode", "harness": "kimicode", "session": "opencode", "write_scope": "scope:branch"},
                    ],
                    allow_multiple=True,
                )["task"]["task_id"]

                for idx, mode_change in enumerate(("revoke", "rebind"), start=1):
                    svc.set_operation_grant(_grant("bind"))
                    cur_b = svc.bind(
                        role="opencode", host="h-oc", session_id=f"s-oc-r{idx}", account="acct",
                        workspace=str(ws_bar), host_version="1.0", harness="kimicode", transport="mcp-claim",
                        verified=True, evidence=_ev("h-oc", f"s-oc-r{idx}"),
                    )["binding"]
                    b_gen = str(cur_b["generation"])
                    cur_conv = _sha256_text(f"s-oc-r{idx}")[:12]
                    (cfg / "mcp" / "ocbar.json").write_text(json.dumps({
                        "endpointId": "ocbar", "sessionKey": "opencode", "host": "h-oc",
                        "sessionId": f"s-oc-r{idx}", "workspace": str(ws_bar), "hostType": "kimicode",
                        "roots": [str(ws_bar)], "proofDb": str(proof_db), "expectedConvDigest": cur_conv,
                        "allowedClientSids": [cur_sid], "requireTrustedConnection": True,
                    }), encoding="utf-8")
                    cid_bar = f"conn-bar-{idx}"
                    _register_trusted_conn(
                        proof_db, connection_id=cid_bar, endpoint_id="ocbar",
                        conv_digest=cur_conv, client_sid=cur_sid, binding_generation=b_gen,
                    )
                    bar_nonce = _write_proof(
                        proof_db, cur_conv, "trisession_claim_task", {"taskId": t_bar},
                        nonce=f"bar-commit-{idx}", connection_id=cid_bar,
                        binding_generation=b_gen, task_id=t_bar, attempt_no=1,
                    )
                    ev_before_bar = svc.store.last_seq()
                    rcp_before_bar = len(svc.store.rows("receipts", task_id=t_bar))
                    order_log = []
                    entered, release = threading.Event(), threading.Event()
                    orig_record = svc.store.record

                    def _do_commit_change() -> None:
                        self.assertTrue(entered.wait(timeout=5.0))
                        with closing(sqlite3.connect(str(state / "real" / "hub.sqlite3"), isolation_level=None, timeout=5.0)) as ic:
                            ic.execute("BEGIN IMMEDIATE")
                            if mode_change == "revoke":
                                ic.execute("UPDATE bindings SET revoked_at=?, verified='0', generation=? WHERE role='opencode'",
                                           (datetime.now(timezone.utc).isoformat(), str(int(b_gen) + 1)))
                            else:
                                ic.execute("UPDATE bindings SET session_id=?, generation=? WHERE role='opencode'",
                                           (f"s-oc-rebound-{idx}", str(int(b_gen) + 1)))
                            ic.execute("COMMIT")
                        order_log.append(f"identity_{mode_change}_committed")
                        release.set()

                    def _hook_before_commit(etype, **kw):
                        if etype == "task.claimed":
                            order_log.append("barrier_before_commit")
                            entered.set()
                            self.assertTrue(release.wait(timeout=5.0))
                            order_log.append("resumed_before_commit")
                        return orig_record(etype, **kw)

                    changer = threading.Thread(target=_do_commit_change, daemon=True)
                    changer.start()
                    with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False), \
                         patch.object(svc.store, "record", side_effect=_hook_before_commit):
                        resp_bar = call_admin_pipe(pipe_name, {
                            "op": "claim_mcp_task", "endpoint_id": "ocbar",
                            "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_bar},
                            "proof_nonce": bar_nonce, "connection_id": cid_bar,
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                    changer.join(timeout=5.0)
                    self.assertIs(resp_bar.get("ok"), False, (mode_change, resp_bar))
                    self.assertEqual(svc.store.last_seq(), ev_before_bar)
                    self.assertEqual(len(svc.store.rows("receipts", task_id=t_bar)), rcp_before_bar)
                    self.assertEqual(_proof_used_count(proof_db, bar_nonce), 0)
                    barrier_results[f"{mode_change}_before_commit"] = {
                        "entry": "claim_mcp_task",
                        "code": resp_bar.get("code"),
                        "order": order_log,
                        "businessWrites": svc.store.last_seq() - ev_before_bar,
                        "receiptsAdded": len(svc.store.rows("receipts", task_id=t_bar)) - rcp_before_bar,
                        "proofConsumed": _proof_used_count(proof_db, bar_nonce),
                    }
            finally:
                pipe_srv.stop()

            _write_r7_evidence("r7-item1-coordinator-auth-and-proof-source", {
                "item": "R7-Item1",
                "matrixOpCount": len(matrix),
                "matrixCategories": sorted({v["category"] for v in matrix.values()}),
                "unknownOpDefaultDenied": unk.get("code"),
                "shutdownOpDefaultDenied": sh_den.get("code"),
                "unprivilegedStatusDenied": unpriv_status.get("code"),
                "statusWithUnavailableDeployment": dep_unavailable_status.get("code"),
                "nonFiniteTrustedConnectionExpiry": non_finite_expiry,
                "privilegedStatusRedactedNoBody": True,
                "proofSourceAndOwnershipDenials": proof_source_denials,
                "sameTaskSameBindingStaleAttempt": {
                    "code": stale_res["_meta"]["errorCode"],
                    "a1InboxBodyLeakedInA2": False,
                    "writesDelta": 0,
                    "proofConsumed": _proof_used_count(proof_db, stale_nonce),
                },
                "qualityRejectionProofDeltaZero": _proof_used_count(proof_db, bad_qual_nonce) == 0,
                "rawSixPipeOps": raw_ops_evidence,
                "atomicProofRollback": {"proofUpdateReached": observed_proof_update.is_set(),
                                        "failedCommitBusinessWrites": 0,
                                        "failedCommitProofConsumed": 0,
                                        "exitBeforeCommit": crashed.returncode,
                                        "exitBeforeCommitBusinessWrites": 0,
                                        "exitBeforeCommitProofConsumed": 0,
                                        "retrySucceeded": True},
                "recipientRevokedBeforeInboxCommit": {
                    "code": denied_send["_meta"]["errorCode"], "businessWrites": 0,
                    "proofConsumed": 0, "receiptsAdded": 0,
                },
                "mcpFiveOfFiveAndIdempotency": {
                    "listOk": True, "claimOk": True, "claimDuplicateDelta": 0,
                    "sendOk": True, "inboxOk": True, "submitOk": True, "submitDuplicateDelta": 0,
                    "noPipeWriteProofDelta": "0->0",
                },
                "inFlightSyncBarriers": barrier_results,
                "controllerMatrixEntries": sorted([k for k, v in matrix.items() if v["category"] == "controller"]),
            })

    def test_r7_item2_codex_accept_generations_and_race(self) -> None:
        """Item 2：Codex 终验全代次校验（经公开管道双主控 2/2、13 类作用域负例、3 类提交边界竞争 + 恢复重签发 2/2、历史漂移）。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cur_tok = get_current_windows_token_identity()
            cur_sid = cur_tok.user_sid or "S-1-5-21-1-2-3-500"
            admin_sid = "S-1-5-21-7010-7020-7030-500"
            admin_tok = AdminTokenContext(admin_sid, True, True, "High", "r7_item2_admin")
            issuer_sec = "r7-item2-issuer-secret"
            acc_tok_v1 = "r7-codex-accept-secret-v1"
            acc_fp_v1 = _sha256_text(acc_tok_v1)

            def _setup_ready_task(sub_name: str, *, active_controller: str) -> tuple[Service, Path, Path, str, str, str]:
                st = tmp / f"state-{sub_name}"
                cf = tmp / f"cfg-{sub_name}"
                ws = tmp / f"ws-{sub_name}"
                ws.mkdir(parents=True, exist_ok=True)
                lid = f"LEDGER-R7-2-{sub_name}"
                dep_id = f"DEP-R7-2-{sub_name}"
                _write_deployment(
                    cf, deployment_id=dep_id, ledger_id=lid, state_root=st,
                    admin_sids=[admin_sid, cur_sid], issuer_id="r7-i2-issuer",
                    issuer_secret=issuer_sec, service_sid=cur_sid,
                    allowed_roles=["codex", "antigravity", "stop_observer"],
                    allowed_material_fps=[acc_fp_v1],
                )
                (cf / "harnesses.json").write_text(json.dumps({"antigravity": {"transport": "self"}}), encoding="utf-8")
                s = Service(
                    st, build_registry(st / "real", cf, mode="native"),
                    source="real", coordinator_service=True, trusted_config_owners=[cur_sid],
                )

                def _g(act: str, role: str = "codex", tid: str = "") -> dict[str, Any]:
                    _, lg = s._read_live_control_state()
                    br = s.binding(role) or {}
                    return sign_operation_grant(
                        secret=issuer_sec, issuer_id="r7-i2-issuer", role=role, action=act,
                        ledger_id=lid, deployment_id=dep_id, control_generation=lg,
                        binding_generation=str(br.get("generation") or "0"), task_id=tid,
                    )

                s.set_operation_grant(_g("bind"))
                s.bind(role="codex", host="h-codex", session_id=f"s-codex-{sub_name}", account="a",
                       workspace=str(ws), host_version="1", harness="codex", transport="self",
                       verified=True, evidence=_ev("h-codex", f"s-codex-{sub_name}"))
                s.set_operation_grant(_g("bind"))
                s.bind(role="antigravity", host="h-ag", session_id=f"s-ag-{sub_name}", account="a",
                       workspace=str(ws), host_version="1", harness="antigravity", transport="self",
                       verified=True, evidence=_ev("h-ag", f"s-ag-{sub_name}"))
                s.enroll_acceptor_trust_root(
                    token_sha256=acc_fp_v1, issuer_id="r7-i2-issuer",
                    deployment_id=dep_id, ledger_instance_id=lid,
                    request_id=f"REQ-{sub_name}", caller_token=admin_tok,
                )
                if active_controller == "antigravity":
                    s.set_operation_grant(_g("switch_controller"))
                    s.set_control_role("antigravity", actor="codex")
                    s = Service(
                        st, build_registry(st / "real", cf, mode="native"),
                        source="real", coordinator_service=True, trusted_config_owners=[cur_sid],
                    )

                s.set_operation_grant(_g("create_task", role=active_controller))
                tid = s.create_task(
                    title=f"R7-I2-{sub_name}",
                    plan=[{"participant": active_controller, "harness": active_controller,
                           "session": active_controller, "write_scope": "scope:merge"}],
                )["task"]["task_id"]
                s.set_operation_grant(_g("dispatch", role=active_controller, tid=tid))
                s.dispatch(task_id=tid, roles=[active_controller])
                art = ws / f"art-{sub_name}.md"
                art.write_text(f"artifact-{sub_name}-v1", encoding="utf-8")
                hb = s.handback(
                    task_id=tid, role=active_controller, attempt_no=1, handback_state="final",
                    summary="done", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(art), "sha256": _sha256_file(art)}],
                    artifacts=[{"id": art.name, "path": str(art), "sha256": _sha256_file(art)}],
                    run_no=1, authorized_roots=[str(ws)], actor=active_controller,
                )["receipt"]
                s.set_operation_grant(_g("review", role=active_controller, tid=tid))
                s.review(
                    task_id=tid, role=active_controller, decision="accept",
                    attempt_no=1, handback_id=hb["receipt_id"], actor=active_controller,
                )
                return s, st, art, lid, dep_id, tid

            def _mk_accept_grant(
                s: Service, lid: str, dep_id: str, tid: str, *,
                role: str = "codex", action: str = "accept_task",
                control_gen: int | None = None, binding_gen: str | None = None,
                root_gen: int | None = None, mat_sha: str | None = None,
                sess_digest: str | None = None, ledger_override: str | None = None,
                dep_override: str | None = None,
            ) -> dict[str, Any]:
                _, lg = s._read_live_control_state()
                cb = s.binding("codex") or {}
                tr = s.acceptor_trust_root() or {}
                eff_sd = Service.codex_session_digest(str(cb.get("host") or ""), str(cb.get("session_id") or "")) if sess_digest is None else sess_digest
                return sign_operation_grant(
                    secret=issuer_sec, issuer_id="r7-i2-issuer", role=role, action=action,
                    ledger_id=lid if ledger_override is None else ledger_override,
                    deployment_id=dep_id if dep_override is None else dep_override,
                    control_generation=lg if control_gen is None else control_gen,
                    binding_generation=str(cb.get("generation") or "0") if binding_gen is None else binding_gen,
                    task_id=tid,
                    root_generation=int(tr.get("generation") or 1) if root_gen is None else root_gen,
                    material_sha256=str(tr.get("token_sha256") or "") if mat_sha is None else mat_sha,
                    session_digest=eff_sd,
                )

            def _count_accepts_and_nonces(st: Path, tid: str) -> tuple[int, int]:
                with closing(_ro_sqlite(st / "real" / "hub.sqlite3")) as c:
                    ac = int(c.execute("SELECT count(*) FROM events WHERE type='task.accepted' AND task_id=?", (tid,)).fetchone()[0])
                    nc = int(c.execute("SELECT count(*) FROM consumed_grants WHERE action='accept_task'").fetchone()[0])
                return ac, nc

            # 1) 双主控正例 2/2（经真实 AdminPipeServer 公开管道 op="accept_task"）+ 历史工件漂移回归
            dual_pos: dict[str, Any] = {}
            drift_regression: dict[str, Any] = {}
            for ctrl in ("codex", "antigravity"):
                s, st, art, lid, dep_id, tid = _setup_ready_task(f"dual-{ctrl}", active_controller=ctrl)
                p_dual = rf"\\.\pipe\teamup-r7-i2-{ctrl}-{uuid.uuid4().hex[:8]}"
                srv_d = AdminPipeServer(p_dual, s.handle_coordinator_pipe_request, allowed_sids=[cur_sid], owner_sid=cur_sid)
                srv_d.start()
                try:
                    g_ok = _mk_accept_grant(s, lid, dep_id, tid)
                    res_ok = call_admin_pipe(p_dual, {
                        "op": "accept_task", "grant": g_ok,
                        "args": {"task_id": tid, "actor": "codex", "acceptor_grant": g_ok},
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertTrue(res_ok.get("ok") and res_ok.get("applied"), res_ok)
                    rep_res = call_admin_pipe(p_dual, {
                        "op": "accept_task", "grant": g_ok,
                        "args": {"task_id": tid, "actor": "codex", "acceptor_grant": g_ok},
                    }, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertIs(rep_res.get("ok"), False)
                    ac, nc = _count_accepts_and_nonces(st, tid)
                    self.assertEqual(ac, 1)
                    self.assertEqual(nc, 1)
                    dual_pos[ctrl] = {"viaPipe": True, "applied": True, "acceptEvents": ac, "replayDenied": rep_res.get("code")}
                    if ctrl == "codex":
                        art.write_text("tampered-after-accept", encoding="utf-8")
                        g_recheck = _mk_accept_grant(s, lid, dep_id, tid)
                        dr_res = call_admin_pipe(p_dual, {
                            "op": "accept_task", "grant": g_recheck,
                            "args": {"task_id": tid, "actor": "codex", "acceptor_grant": g_recheck},
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertIs(dr_res.get("ok"), False)
                        self.assertEqual(dr_res.get("code"), "needs_verification")
                        ac_after, _ = _count_accepts_and_nonces(st, tid)
                        self.assertEqual(ac_after, 1)
                        drift_regression = {"code": dr_res.get("code"), "acceptEventsUnchanged": ac_after}
                finally:
                    srv_d.stop()

            # 2) 作用域负例 13/13（经公开管道 op="accept_task"；终验事件/授权消费/任务终态写入均为 0）
            s_neg, st_neg, _, lid_neg, dep_neg, tid_neg = _setup_ready_task("negatives", active_controller="antigravity")
            p_neg = rf"\\.\pipe\teamup-r7-i2-neg-{uuid.uuid4().hex[:8]}"
            srv_neg = AdminPipeServer(p_neg, s_neg.handle_coordinator_pipe_request, allowed_sids=[cur_sid], owner_sid=cur_sid)
            srv_neg.start()
            try:
                neg_payloads: list[tuple[str, dict[str, Any]]] = [
                    ("1_static_token_only", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_token": acc_tok_v1}}),
                    ("2_missing_control_generation", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, control_gen=0)}}),
                    ("3_missing_binding_generation", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, binding_gen="")}}),
                    ("4_missing_session_digest", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, sess_digest="")}}),
                    ("5_missing_deployment_id", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, dep_override="")}}),
                    ("6_wrong_deployment_id", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, dep_override="DEP-WRONG")}}),
                    ("7_missing_root_generation", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, root_gen=0)}}),
                    ("8_wrong_task", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, "T-OTHER")}}),
                    ("9_wrong_ledger", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, ledger_override="LEDGER-WRONG")}}),
                    ("10_wrong_material_sha256", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, mat_sha="0" * 64)}}),
                    ("11_antigravity_substitute_codex", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "antigravity", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, role="antigravity")}}),
                    ("12_stale_codex_binding_gen", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, binding_gen="999")}}),
                    ("13_stale_control_gen", {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex", "acceptor_grant": _mk_accept_grant(s_neg, lid_neg, dep_neg, tid_neg, control_gen=1)}}),
                ]
                neg_results: dict[str, str] = {}
                for cname, pl in neg_payloads:
                    r_neg = call_admin_pipe(p_neg, pl, expected_server_sid=cur_sid, require_server_identity=True)
                    self.assertIs(r_neg.get("ok"), False, (cname, r_neg))
                    neg_results[cname] = str(r_neg.get("code") or "")
                # 额外验证：提权 Windows 管理员令牌无 Codex 终验授权也无法替代 Codex 完成终验
                admin_sub = s_neg.handle_coordinator_pipe_request(
                    {"op": "accept_task", "args": {"task_id": tid_neg, "actor": "codex"}}, admin_tok,
                )
                self.assertIs(admin_sub.get("ok"), False)
                neg_results["14_elevated_admin_substitute_codex"] = str(admin_sub.get("code") or "")
            finally:
                srv_neg.stop()
            ac_neg, nc_neg = _count_accepts_and_nonces(st_neg, tid_neg)
            self.assertEqual(ac_neg, 0)
            self.assertEqual(nc_neg, 0)
            self.assertNotEqual(s_neg.task(tid_neg)["acceptance_state"], "accepted")

            # 3) 提交边界竞争 3/3 + 换绑和切主控后重签发新授权经公开管道终验各 1/1 成功
            race_results: dict[str, Any] = {}
            for race_kind in ("trust_root_revoke", "codex_rebind", "controller_switch", "artifact_drift"):
                curr = "antigravity" if race_kind == "codex_rebind" else "codex"
                sr, str_p, art_r, lid_r, dep_r, tid_r = _setup_ready_task(f"race-{race_kind}", active_controller=curr)
                frozen_attempt = sr.attempt(tid_r, curr, 1)
                g_old = _mk_accept_grant(sr, lid_r, dep_r, tid_r)
                entered, release = threading.Event(), threading.Event()
                orig_rec = sr.store.record

                def _race_commit_hook(etype, **kw):
                    if etype == "task.accepted":
                        entered.set()
                        self.assertTrue(release.wait(timeout=5.0))
                    return orig_rec(etype, **kw)

                def _racer() -> None:
                    self.assertTrue(entered.wait(timeout=5.0))
                    if race_kind == "artifact_drift":
                        art_r.write_text("changed-after-preflight", encoding="utf-8")
                        release.set()
                        return
                    with closing(sqlite3.connect(str(str_p / "real" / "hub.sqlite3"), isolation_level=None, timeout=5.0)) as ic:
                        ic.execute("BEGIN IMMEDIATE")
                        if race_kind == "trust_root_revoke":
                            ic.execute("UPDATE acceptor_trust_root SET revoked_at=? WHERE id=1", (datetime.now(timezone.utc).isoformat(),))
                        elif race_kind == "codex_rebind":
                            ic.execute("UPDATE bindings SET session_id='s-codex-rebound-new', generation='2' WHERE role='codex'")
                        else:
                            ic.execute("UPDATE control_state SET control_role='antigravity', generation=2 WHERE id=1")
                        ic.execute("COMMIT")
                    release.set()

                p_race = rf"\\.\pipe\teamup-r7-race-{race_kind}-{uuid.uuid4().hex[:6]}"
                srv_r = AdminPipeServer(p_race, sr.handle_coordinator_pipe_request, allowed_sids=[cur_sid], owner_sid=cur_sid)
                srv_r.start()
                try:
                    th = threading.Thread(target=_racer, daemon=True)
                    th.start()
                    with patch.object(sr.store, "record", side_effect=_race_commit_hook):
                        race_resp = call_admin_pipe(p_race, {
                            "op": "accept_task", "grant": g_old,
                            "args": {"task_id": tid_r, "actor": "codex", "acceptor_grant": g_old},
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                    th.join(timeout=5.0)
                    self.assertIs(race_resp.get("ok"), False, (race_kind, race_resp))
                    ac_r, nc_r = _count_accepts_and_nonces(str_p, tid_r)
                    self.assertEqual(ac_r, 0)
                    self.assertEqual(nc_r, 0)
                    entry: dict[str, Any] = {
                        "oldGrantDeniedCode": race_resp.get("code"),
                        "oldAcceptEvents": ac_r,
                        "failedNonceConsumed": nc_r,
                    }
                    self.assertEqual(race_resp.get("code"),
                                     "artifact_drift" if race_kind == "artifact_drift" else "codex_identity_unverified")
                    if race_kind in ("codex_rebind", "controller_switch"):
                        self.assertEqual(sr.attempt(tid_r, curr, 1), frozen_attempt)
                        g_reissued = _mk_accept_grant(sr, lid_r, dep_r, tid_r)
                        res_re = call_admin_pipe(p_race, {
                            "op": "accept_task", "grant": g_reissued,
                            "args": {"task_id": tid_r, "actor": "codex", "acceptor_grant": g_reissued},
                        }, expected_server_sid=cur_sid, require_server_identity=True)
                        self.assertTrue(res_re.get("ok") and res_re.get("applied"), res_re)
                        ac_after_re, _ = _count_accepts_and_nonces(str_p, tid_r)
                        self.assertEqual(ac_after_re, 1)
                        entry["reissuedAcceptApplied"] = True
                        entry["acceptEventsAfterReissue"] = ac_after_re
                    race_results[race_kind] = entry
                finally:
                    srv_r.stop()

            _write_r7_evidence("r7-item2-codex-accept-generations-and-race", {
                "item": "R7-Item2",
                "dualControllerPositives": dual_pos,
                "scopeNegatives14of14": neg_results,
                "negativesAcceptEvents": ac_neg,
                "negativesConsumedNonces": nc_neg,
                "commitBoundaryRaces3of3": {k: v for k, v in race_results.items() if k != "artifact_drift"},
                "artifactDriftAfterPreflight": race_results["artifact_drift"],
                "historicalDriftRegression": drift_regression,
            })

    def test_r8_public_descriptor_and_service_evidence(self) -> None:
        from trisession.admin_auth import (
            grant_coordinator_identity_queries, load_coordinator_client, verify_pipe_server_identity,
        )

        with self.assertRaisesRegex(ValueError, "explicit Windows account SIDs"):
            grant_coordinator_identity_queries(["S-1-1-0"])

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            sid = get_current_windows_token_identity().user_sid
            pipe = rf"\\.\pipe\teamup-r8-{uuid.uuid4().hex[:8]}"
            settings = {
                "deployment_id": "isolated-r8", "service_sid": sid, "coordinator_pipe": pipe,
            }
            descriptor = write_fixture_descriptor(cfg, settings)
            self.assertIsNone(load_coordinator_client(cfg, pipe))
            stub_descriptor_acl(self, {descriptor})
            self.assertEqual(load_coordinator_client(cfg, pipe)["service_sid"], sid)
            self.assertIsNone(load_coordinator_client(cfg, pipe + "-other"))
            descriptor.write_text(json.dumps({**settings, "trusted_issuers": {}}), encoding="utf-8")
            self.assertIsNone(load_coordinator_client(cfg, pipe))

            object_owner = AdminTokenContext(sid, False, False, "Medium", "windows_named_pipe_kernel_owner")
            self.assertFalse(verify_pipe_server_identity(object_owner, expected_server_sid=sid)[0])
            all_services = AdminTokenContext(sid, False, False, "Medium", "isolated", group_sids=("S-1-5-80-0",))
            self.assertFalse(verify_pipe_server_identity(
                all_services, expected_server_sid="S-1-5-80-0", expected_server_mode="scm_service_sid",
            )[0])
            self.assertFalse(verify_service_identity(
                {"service_sid": "S-1-5-80-0", "service_sid_mode": "scm_service_sid"}, all_services,
            )[0])

    def test_r7_item3_windows_deployment_acl_and_pipe_bounds(self) -> None:
        """Item 3：双模式服务身份、防自证受保护部署源 5/5 拒绝、管道归属/0字节拒发/恶意不发不读恢复/75K 回归。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cur_tok = get_current_windows_token_identity()
            cur_sid = cur_tok.user_sid or "S-1-5-21-1-2-3-500"
            issuer_sec = "r7-item3-issuer-secret"

            # 1) 双模式服务身份正负例
            scm_sid = "S-1-5-80-11223344-55667788-99001122-33445566-5"
            dep_scm = {"service_sid": scm_sid, "service_sid_mode": "scm_service_sid"}
            tok_with_scm = AdminTokenContext(
                user_sid=cur_sid, elevated=True, is_admin=False, integrity_level="System",
                source="r7_scm_fixture", group_sids=("S-1-5-32-545", scm_sid),
            )
            tok_no_scm = AdminTokenContext(
                user_sid=cur_sid, elevated=False, is_admin=False, integrity_level="Medium",
                source="r7_non_scm_fixture", group_sids=("S-1-5-32-545",),
            )
            ok_scm, _, _ = verify_service_identity(dep_scm, tok_with_scm)
            bad_scm, bad_scm_code, _ = verify_service_identity(dep_scm, tok_no_scm)
            self.assertTrue(ok_scm)
            self.assertFalse(bad_scm)
            self.assertEqual(bad_scm_code, "service_identity_required")
            ok_tu, _, _ = verify_service_identity({"service_sid": cur_sid, "service_sid_mode": "token_user"}, cur_tok)
            bad_tu, bad_tu_code, _ = verify_service_identity(
                {"service_sid": "S-1-5-21-9-9-9-1099", "service_sid_mode": "token_user"}, cur_tok,
            )
            self.assertTrue(ok_tu)
            self.assertFalse(bad_tu)
            self.assertEqual(bad_tu_code, "service_identity_required")

            # 2) 受保护部署源 5/5 拒绝（含防自证循环、相对路径联接与相对 state_root；0 建库、0 信任根、0 业务写入）
            source_denials: dict[str, Any] = {}
            # 2a) 无受控配置
            st_a, cfg_a = tmp / "st-a", tmp / "cfg-a"
            cfg_a.mkdir()
            with self.assertRaises(DomainError) as e_a:
                Service(st_a, build_registry(st_a / "real", cfg_a, mode="native"), source="real")
            self.assertEqual(e_a.exception.code, "deployment_config_missing")
            self.assertFalse((st_a / "real" / "hub.sqlite3").exists())
            source_denials["1_missing_config"] = {"code": e_a.exception.code, "dbCreated": False}

            # 2b) 防自证循环实证（R7B P0-1）：普通非提权进程自造 deployment.json 自填 service_sid=cur_sid & protected_config_owner_sids=[cur_sid]
            st_self, cfg_self = tmp / "st-selfcert", tmp / "cfg-selfcert"
            dep_self_path = _write_deployment(
                cfg_self, deployment_id="DEP-SELF", ledger_id="LED-SELF", state_root=st_self,
                admin_sids=[cur_sid], issuer_id="i3", issuer_secret=issuer_sec,
                service_sid=cur_sid, protected_config_owner_sids=[cur_sid],
            )
            real_sec_info = read_path_security_info(dep_self_path)
            with self.assertRaises(DomainError) as e_self:
                Service(st_self, build_registry(st_self / "real", cfg_self, mode="native"), source="real")
            self.assertEqual(e_self.exception.code, "deployment_source_untrusted")
            self.assertFalse((st_self / "real" / "hub.sqlite3").exists())
            source_denials["2_self_certified_config_blocked"] = {
                "code": e_self.exception.code,
                "realOwnerSidDigest": _sha256_text(str(real_sec_info.get("ownerSid") or ""))[:16],
                "dbCreated": False,
            }

            # 2c) 配置目录 NTFS 联接 + 相对路径穿越联接 + 相对 state_root 均拒绝（R7B P0-2）
            junc_cfg = tmp / "cfg-junction"
            subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_cfg), str(cfg_self)], check=True, capture_output=True)
            j_dep, _ = load_deployment_config(junc_cfg / "deployment.json")
            ok_j, j_code, _ = verify_deployment_source(
                junc_cfg / "deployment.json", st_self, j_dep, trusted_config_owners=[cur_sid],
            )
            self.assertFalse(ok_j)
            self.assertEqual(j_code, "deployment_source_untrusted")
            # 相对 state_root 拒绝
            cfg_rel = tmp / "cfg-rel"
            _write_deployment(
                cfg_rel, deployment_id="DEP-REL", ledger_id="LED-REL", state_root="relative-state",
                admin_sids=[cur_sid], issuer_id="i3", issuer_secret=issuer_sec, service_sid=cur_sid,
            )
            rel_dep, rel_err = load_deployment_config(cfg_rel / "deployment.json")
            self.assertIsNone(rel_dep)
            self.assertTrue("绝对路径" in rel_err)
            source_denials["3_junction_and_relative_state_root"] = {
                "junctionDeniedCode": j_code, "relativeStateRootRejected": True, "dbCreated": False,
            }

            # 2d) 状态根与受控配置 state_root 不匹配
            st_c_cfg, st_c_actual, cfg_c = tmp / "st-c-expected", tmp / "st-c-actual", tmp / "cfg-c"
            _write_deployment(
                cfg_c, deployment_id="DEP-C", ledger_id="LED-C", state_root=st_c_cfg,
                admin_sids=[cur_sid], issuer_id="i3", issuer_secret=issuer_sec, service_sid=cur_sid,
            )
            with self.assertRaises(DomainError) as e_c:
                Service(st_c_actual, build_registry(st_c_actual / "real", cfg_c, mode="native"),
                        source="real", trusted_config_owners=[cur_sid])
            self.assertEqual(e_c.exception.code, "deployment_state_root_mismatch")
            self.assertFalse((st_c_actual / "real" / "hub.sqlite3").exists())
            source_denials["4_state_root_mismatch"] = {"code": e_c.exception.code, "dbCreated": False}

            # 2e) 服务身份不匹配
            st_d, cfg_d = tmp / "st-d", tmp / "cfg-d"
            _write_deployment(
                cfg_d, deployment_id="DEP-D", ledger_id="LED-D", state_root=st_d,
                admin_sids=[cur_sid], issuer_id="i3", issuer_secret=issuer_sec,
                service_sid="S-1-5-80-1-2-3-4-5", service_sid_mode="scm_service_sid",
            )
            with self.assertRaises(DomainError) as e_d:
                Service(st_d, build_registry(st_d / "real", cfg_d, mode="native"),
                        source="real", trusted_config_owners=[cur_sid])
            self.assertEqual(e_d.exception.code, "service_identity_required")
            self.assertFalse((st_d / "real" / "hub.sqlite3").exists())
            source_denials["5_service_identity_mismatch"] = {"code": e_d.exception.code, "dbCreated": False}

            # 3) 管道归属、窗口与故障实证
            st_p, cfg_p, ws_p = tmp / "st-pipe", tmp / "cfg-pipe", tmp / "ws-pipe"
            ws_p.mkdir(parents=True, exist_ok=True)
            pipe_main = rf"\\.\pipe\teamup-r7-pipe-{uuid.uuid4().hex[:10]}"
            lid_p = "LEDGER-R7-PIPE"
            _write_deployment(
                cfg_p, deployment_id="DEP-R7-PIPE", ledger_id=lid_p, state_root=st_p,
                admin_sids=[cur_sid], issuer_id="i3", issuer_secret=issuer_sec,
                service_sid=cur_sid, coordinator_pipe=pipe_main, pipe_io_timeout_sec=1.0,
            )
            svc_p = Service(
                st_p, build_registry(st_p / "real", cfg_p, mode="native"),
                source="real", coordinator_service=True, trusted_config_owners=[cur_sid],
            )
            svc_p.set_operation_grant(sign_operation_grant(
                secret=issuer_sec, issuer_id="i3", role="codex", action="bind",
                ledger_id=lid_p, deployment_id="DEP-R7-PIPE", control_generation=1, binding_generation="0",
            ))
            svc_p.bind(role="codex", host="h-c", session_id="s-c-p", account="a", workspace=str(ws_p),
                       host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("h-c", "s-c-p"))

            received_by_server: list[dict[str, Any]] = []
            hang_mode = {"active": False}

            def _pipe_handler(req: dict[str, Any], caller_tok: Any) -> dict[str, Any]:
                received_by_server.append(dict(req))
                if req.get("op") == "_big75k":
                    return {"ok": True, "blob": "A" * 75_000}
                if hang_mode["active"] and req.get("op") == "create_task":
                    time.sleep(1.1)
                    return {"ok": False, "code": "aborted_after_timeout"}
                return svc_p.handle_coordinator_pipe_request(req, caller_tok)

            srv_main = AdminPipeServer(
                pipe_main, _pipe_handler, allowed_sids=[cur_sid], owner_sid=cur_sid, io_timeout_sec=0.6,
            )
            srv_main.start()
            try:
                # 3a) 客户端核对受信服务 SID 合法读写 1/1 + scm_service_sid 客户端核验 + 75K 完整回执
                ok_st = call_admin_pipe(pipe_main, {"op": "status"}, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=3.0)
                self.assertTrue(ok_st.get("ok"))
                ok_scm_pipe = call_admin_pipe(
                    pipe_main, {"op": "status"},
                    expected_server_sid=scm_sid, expected_server_mode="scm_service_sid",
                    require_server_identity=True, timeout_sec=3.0,
                    _server_token_probe=lambda _h: tok_with_scm,
                )
                self.assertTrue(ok_scm_pipe.get("ok"))
                big_resp = call_admin_pipe(pipe_main, {"op": "_big75k"}, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=5.0)
                self.assertEqual(len(str(big_resp.get("blob") or "")), 75_000)

                # 3b) 服务端身份不符 & 缺失 expected_server_sid (require_server_identity=True) 均拒绝且发送字节数 = 0
                cnt_before_mis = len(received_by_server)
                with self.assertRaises(PermissionError) as mis_err:
                    call_admin_pipe(
                        pipe_main, {"op": "create_task", "sensitive": "SECRET_0"},
                        expected_server_sid="S-1-5-21-99999-88888-77777-1099",
                        require_server_identity=True, timeout_sec=2.0,
                    )
                self.assertIn("pipe_server_identity_mismatch", str(mis_err.exception))
                with self.assertRaises(PermissionError) as unv_err:
                    call_admin_pipe(
                        pipe_main, {"op": "create_task", "sensitive": "SECRET_1"},
                        expected_server_sid="", require_server_identity=True, timeout_sec=2.0,
                    )
                self.assertIn("pipe_server_identity_unverifiable", str(unv_err.exception))
                time.sleep(0.1)
                self.assertEqual(len(received_by_server), cnt_before_mis)

                # 3c) 首实例冲突 1/1 拒绝且正常实例持续可用
                dup_srv = AdminPipeServer(pipe_main, _pipe_handler, allowed_sids=[cur_sid], owner_sid=cur_sid)
                with self.assertRaises(OSError):
                    dup_srv.start()
                self.assertTrue(call_admin_pipe(pipe_main, {"op": "status"}, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=2.0).get("ok"))

                # 3d) 提交前超时 1 例（期限内超时、新增业务写入 0、超时后自动恢复）
                tasks_before_to = len(svc_p.store.rows("tasks"))
                hang_mode["active"] = True
                t0 = time.monotonic()
                with self.assertRaises(TimeoutError):
                    call_admin_pipe(
                        pipe_main, {"op": "create_task", "args": {"title": "timeout-no-write"}},
                        expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=0.3,
                    )
                elapsed_to = time.monotonic() - t0
                hang_mode["active"] = False
                self.assertLess(elapsed_to, 2.0)
                self.assertEqual(len(svc_p.store.rows("tasks")), tasks_before_to)
                time.sleep(1.0)
                self.assertTrue(call_admin_pipe(pipe_main, {"op": "status"}, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=3.0).get("ok"))

                # 3e-extra) 恶意客户端连接不发数据（服务端有界读超时自动断开恢复）
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CreateFileW.argtypes = [ctypes.c_wchar_p, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
                k32.CreateFileW.restype = ctypes.c_void_p
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                inv_h = ctypes.c_void_p(-1).value

                def _open_raw_pipe(pname: str) -> Any:
                    dl = time.monotonic() + 2.0
                    h = inv_h
                    while time.monotonic() < dl:
                        h = k32.CreateFileW(pname, 0x0012018B, 0, None, 3, 0, None)
                        if h and h != inv_h:
                            return h
                        time.sleep(0.02)
                    return h

                h_silent = _open_raw_pipe(pipe_main)
                self.assertNotEqual(h_silent, inv_h)
                time.sleep(0.85)  # 超过服务端 io_timeout_sec=0.6
                k32.CloseHandle(h_silent)
                self.assertTrue(call_admin_pipe(pipe_main, {"op": "status"}, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=3.0).get("ok"))

                # 对端迟迟不读响应。同步确认服务端已经进入等待 ACK 再要求停机。
                from trisession import admin_auth as pipe_impl

                h_unread = _open_raw_pipe(pipe_main)
                self.assertNotEqual(h_unread, inv_h)
                k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
                k32.WriteFile.restype = wt.BOOL
                waiting_ack = threading.Event()
                read_message = pipe_impl._read_pipe_message_overlapped

                def watch_ack(*args, **kwargs):
                    if kwargs.get("max_bytes") == len(pipe_impl._PIPE_RESPONSE_ACK):
                        waiting_ack.set()
                    return read_message(*args, **kwargs)

                try:
                    with patch.object(pipe_impl, "_read_pipe_message_overlapped", side_effect=watch_ack):
                        wr_n = wt.DWORD(0)
                        raw_q = b'{"op":"status"}'
                        self.assertTrue(k32.WriteFile(h_unread, raw_q, len(raw_q), ctypes.byref(wr_n), None))
                        self.assertEqual(wr_n.value, len(raw_q))
                        self.assertTrue(waiting_ack.wait(timeout=2.0))
                        t_stop0 = time.monotonic()
                        srv_main.stop()
                        stop_elapsed = time.monotonic() - t_stop0
                finally:
                    k32.CloseHandle(h_unread)
                self.assertIsNone(srv_main._initial_handle)
                self.assertIsNone(srv_main._stop_event)
                self.assertLess(stop_elapsed, 1.5)
                self.assertFalse(srv_main._thread is not None and srv_main._thread.is_alive())
                # 立即重启同管道名必须成功（证明无句柄/线程泄漏）
                srv_restart = AdminPipeServer(pipe_main, _pipe_handler, allowed_sids=[cur_sid], owner_sid=cur_sid, io_timeout_sec=1.0)
                srv_restart.start()
                try:
                    self.assertTrue(call_admin_pipe(pipe_main, {"op": "status"}, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=2.0).get("ok"))
                finally:
                    srv_restart.stop()
            finally:
                srv_main.stop()

            # 3f) 服务端中途退出 1 例（提交前断连退出 -> 客户端期限内不可用、新增业务写入 0）
            pipe_crash = rf"\\.\pipe\teamup-r7-crash-{uuid.uuid4().hex[:10]}"
            crash_ready = threading.Event()

            def _crash_server() -> None:
                k = ctypes.WinDLL("kernel32", use_last_error=True)
                h = k.CreateNamedPipeW(pipe_crash, 0x00000003 | 0x00080000, 0x00000004 | 0x00000002, 1, 65536, 65536, 0, None)
                crash_ready.set()
                k.ConnectNamedPipe(h, None)
                buf = ctypes.create_string_buffer(4096)
                rd = wt.DWORD(0)
                k.ReadFile(h, buf, 4096, ctypes.byref(rd), None)
                k.CloseHandle(h)

            th_crash = threading.Thread(target=_crash_server, daemon=True)
            th_crash.start()
            self.assertTrue(crash_ready.wait(timeout=3.0))
            time.sleep(0.05)
            tasks_before_crash = len(svc_p.store.rows("tasks"))
            t_c0 = time.monotonic()
            with self.assertRaises((ConnectionError, OSError)):
                call_admin_pipe(pipe_crash, {"op": "create_task", "args": {"title": "crash"}},
                                expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=2.0)
            elapsed_crash = time.monotonic() - t_c0
            th_crash.join(timeout=3.0)
            self.assertLess(elapsed_crash, 2.5)
            self.assertEqual(len(svc_p.store.rows("tasks")), tasks_before_crash)

            # 3g) 提交后响应丢失 1 例（独立读回确认已提交 -> 经公开 AdminPipeServer 管道幂等重试，重复写入 = 0）
            ws_kw_p = tmp / "ws-kw-p"
            ws_kw_p.mkdir(parents=True, exist_ok=True)
            svc_p.set_operation_grant(sign_operation_grant(
                secret=issuer_sec, issuer_id="i3", role="codex", action="bind",
                ledger_id=lid_p, deployment_id="DEP-R7-PIPE", control_generation=1, binding_generation="1",
            ))
            svc_p.bind(role="kimicode", host="h-kw", session_id="s-kw-p", account="a", workspace=str(ws_kw_p),
                       host_version="1", harness="kimicode", transport="mcp-claim", verified=True, evidence=_ev("h-kw", "s-kw-p"))
            svc_p.set_operation_grant(sign_operation_grant(
                secret=issuer_sec, issuer_id="i3", role="codex", action="create_task",
                ledger_id=lid_p, deployment_id="DEP-R7-PIPE", control_generation=1, binding_generation="1",
            ))
            t_lost = svc_p.create_task(
                title="R7-Lost-Response",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "kimicode", "harness": "kimicode", "session": "kimicode", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            proof_db_p = cfg_p / "mcp" / "pipe-proofs.sqlite3"
            conv_kw_p = _sha256_text("s-kw-p")[:12]
            (cfg_p / "mcp").mkdir(parents=True, exist_ok=True)
            (cfg_p / "mcp" / "kimicode.json").write_text(json.dumps({
                "endpointId": "kimicode", "sessionKey": "kimicode", "host": "h-kw",
                "sessionId": "s-kw-p", "workspace": str(ws_kw_p), "hostType": "kimicode",
                "roots": [str(ws_kw_p)], "proofDb": str(proof_db_p),
                "expectedConvDigest": conv_kw_p, "allowedClientSids": [cur_sid],
            }), encoding="utf-8")
            _register_trusted_conn(
                proof_db_p, connection_id="conn-lost", endpoint_id="kimicode",
                conv_digest=conv_kw_p, client_sid=cur_sid, binding_generation="1",
            )
            lost_nonce = _write_proof(proof_db_p, conv_kw_p, "trisession_claim_task", {"taskId": t_lost},
                         connection_id="conn-lost", binding_generation="1", task_id=t_lost, attempt_no=1)

            pipe_lost = rf"\\.\pipe\teamup-r7-lost-{uuid.uuid4().hex[:10]}"
            lost_ready = threading.Event()

            def _lost_resp_server() -> None:
                k = ctypes.WinDLL("kernel32", use_last_error=True)
                h = k.CreateNamedPipeW(pipe_lost, 0x00000003 | 0x00080000, 0x00000004 | 0x00000002, 1, 65536, 65536, 0, None)
                lost_ready.set()
                k.ConnectNamedPipe(h, None)
                buf = ctypes.create_string_buffer(65536)
                rd = wt.DWORD(0)
                k.ReadFile(h, buf, 65536, ctypes.byref(rd), None)
                req = json.loads(buf.raw[:rd.value].decode("utf-8"))
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                    svc_p.handle_coordinator_pipe_request(req, cur_tok)
                k.CloseHandle(h)

            th_lost = threading.Thread(target=_lost_resp_server, daemon=True)
            th_lost.start()
            self.assertTrue(lost_ready.wait(timeout=3.0))
            time.sleep(0.05)
            with self.assertRaises((ConnectionError, OSError)):
                call_admin_pipe(pipe_lost, {
                    "op": "claim_mcp_task", "endpoint_id": "kimicode",
                    "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_lost},
                    "proof_nonce": lost_nonce, "connection_id": "conn-lost",
                }, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=3.0)
            th_lost.join(timeout=3.0)
            ro_svc = Service(st_p, build_registry(st_p / "real", cfg_p, mode="native"),
                             create=False, source="real", read_only=True)
            self.assertEqual(len(ro_svc.store.rows("attempts", task_id=t_lost, role="kimicode")), 1)
            # 经公开 AdminPipeServer 管道幂等重试
            pipe_retry = rf"\\.\pipe\teamup-r7-retry-{uuid.uuid4().hex[:10]}"
            srv_retry = AdminPipeServer(pipe_retry, svc_p.handle_coordinator_pipe_request, allowed_sids=[cur_sid], owner_sid=cur_sid)
            srv_retry.start()
            try:
                retry_lost_nonce = _write_proof(proof_db_p, conv_kw_p, "trisession_claim_task", {"taskId": t_lost},
                             connection_id="conn-lost", binding_generation="1", task_id=t_lost, attempt_no=1)
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                    retry_resp = call_admin_pipe(pipe_retry, {
                        "op": "claim_mcp_task", "endpoint_id": "kimicode",
                        "tool_name": "trisession_claim_task", "tool_args": {"taskId": t_lost},
                        "proof_nonce": retry_lost_nonce, "connection_id": "conn-lost",
                    }, expected_server_sid=cur_sid, require_server_identity=True, timeout_sec=3.0)
            finally:
                srv_retry.stop()
            self.assertTrue(retry_resp.get("ok") and retry_resp.get("duplicate"), retry_resp)
            self.assertEqual(len(ro_svc.store.rows("attempts", task_id=t_lost, role="kimicode")), 1)

            _write_r7_evidence("r7-item3-windows-deployment-and-pipe-bounds", {
                "item": "R7-Item3",
                "dualModeServiceIdentity": {
                    "tokenUserValid": ok_tu, "tokenUserMismatchCode": bad_tu_code,
                    "scmServiceSidGroupValid": ok_scm, "scmServiceSidPipeVerified": True,
                    "scmServiceSidNonServiceDeniedCode": bad_scm_code,
                },
                "protectedDeploymentSource5of5": source_denials,
                "currentProcessTokenRedacted": cur_tok.redacted(),
                "pipeOwnershipAndFailureBounds": {
                    "verifiedServerReadWriteOk": True,
                    "serverMismatchBytesSent": 0,
                    "serverUnverifiableBytesSent": 0,
                    "firstInstanceConflictRejected": True,
                    "primaryInstanceHealthyAfterConflict": True,
                    "timeoutBeforeCommitElapsedSec": round(elapsed_to, 3),
                    "timeoutBeforeCommitWritesDelta": 0,
                    "recoveredAfterTimeout": True,
                    "silentClientReadTimeoutRecovered": True,
                    "unreadClientReachedAckWait": waiting_ack.is_set(),
                    "unreadClientStopElapsedSec": round(stop_elapsed, 3),
                    "restartAfterUnreadStopOk": True,
                    "serverExitBeforeCommitElapsedSec": round(elapsed_crash, 3),
                    "serverExitBeforeCommitWritesDelta": 0,
                    "responseLostAfterCommitReadbackConfirmed": True,
                    "responseLostPipeIdempotentRetryDuplicateWritesDelta": 0,
                    "large75kPayloadChars": len(str(big_resp.get("blob") or "")),
                },
                "threeContextWindowsAclStatus": "BLOCKED",
                "threeContextWindowsAclReason": (
                    "当前执行环境为单一非提权 Medium IL Windows 会话，无法创建并切换独立 Windows 管理账号、"
                    "独立服务账号/SCM 服务 SID 与普通操作者三权限上下文及配置跨账号系统目录 NTFS DACL；"
                    "三权限上下文实机 ACL 验收与真实部署放行继续保持 BLOCKED。"
                ),
            })


if __name__ == "__main__":
    unittest.main()
