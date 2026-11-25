"""Team up R6 专项闭环验收：关闭 R5 独立复审全部 3 项 P0 + 3 项 P1。

覆盖范围：
- P0-1：真实未就绪门禁、普通未提权 CLI/MCP 禁止私建临时真实库、service_sid 唯一写权服务身份校验、
        受保护协调器管道（coordinator-serve / handle_coordinator_pipe_request）端到端闭环。
- P0-2：主控授权绑定本次任务（跨任务拒绝 + 全局动作禁带 task_id）、全部 15 类主控写动作实际公开入口验收
        （合法执行 + 跨动作拒绝 + 重复 nonce 拒绝 + 退出自动清理）、真实终验统一单次可撤销授权
        （移除静态凭证直通 + 公开 CLI accept --grant-file）、提交事务前真实交错撤销原子拒绝。
- P0-3：同一任务两分支经公开 claim_mcp_task 与公开 dispatch 核验冻结物理写锁
        （mklink /J 祖先联接改向前原物理目录、改向新目录、联接路径、损坏联接全部拒绝，冲突写权增量 0；
        独立目录正例 1 次；物理标识采集失败在授写权前明确拒绝）。
- P1-1：空库未授权首次登记拒绝前对 ledger_meta 零写入（0 -> 0）。
- P1-2：合法 cancel_stop 不触发二次 stop_confirm 动作鉴权冲突，并维持 cancel_stop 与 stop_confirm 隔离。
- P1-3：命名管道客户端最小权限掩码 0x0012018B（无 GW/GRGW）、首实例 FILE_FLAG_FIRST_PIPE_INSTANCE 失败中止、
        CLI 移除 --sddl 覆盖入口。

当通过 Run-Acceptance.ps1 / run_unified_acceptance.py 运行（存在 TRISESSION_RUN_ID）时，
自动将脱敏原始实测 JSON 写入同批 evidence/r6-closure/ 目录，由外层 EVIDENCE.sha256 同批封存。
"""
from __future__ import annotations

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
SCRIPTS = ROOT / "scripts"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from trisession.adapters import build_registry
from trisession.admin_auth import (
    AdminPipeServer,
    AdminTokenContext,
    PIPE_CLIENT_MIN_ACCESS_MASK,
    directory_physical_identity,
    get_current_windows_token_identity as read_current_process_token,
    sign_operation_grant,
    verify_operation_grant,
)
from trisession.cli import build_parser
from trisession.core import DomainError, Service
from trisession.mcp_server import EndpointError, ToolServer
from host_proof_fixture import (
    call_fixture_pipe as call_admin_pipe,
    handle_fixture_message as handle_message,
    register_fixture_connection, stub_descriptor_acl, write_fixture_descriptor, fixture_cli_prefix,
)


def _ev(host: str, session_id: str) -> dict[str, Any]:
    return {
        "method": "r6-isolated-fixture",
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


def _write_r6_evidence(name: str, payload: dict[str, Any]) -> None:
    run_id = os.environ.get("TRISESSION_RUN_ID", "").strip()
    temp_dir = os.environ.get("TEMP", "").strip()
    if not run_id or not temp_dir:
        return
    ev_dir = Path(temp_dir).resolve().parent / "evidence" / "r6-closure"
    ev_dir.mkdir(parents=True, exist_ok=True)
    out = ev_dir / f"{name}.json"
    out.write_text(
        json.dumps(
            {
                "runId": run_id,
                "recordedAt": datetime.now(timezone.utc).isoformat(),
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
    state_root: Path,
    admin_sids: list[str],
    issuer_id: str,
    issuer_secret: str,
    allowed_roles: list[str] | None = None,
    allowed_material_fps: list[str] | None = None,
    service_sid: str = "",
    omit_service_sid: bool = False,
    coordinator_pipe: str = "",
    stop_observer: dict[str, str] | None = None,
) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    eff_svc_sid = "" if omit_service_sid else (service_sid or read_current_process_token().user_sid or "S-1-5-21-1000-1000-1000-500")
    doc: dict[str, Any] = {
        "deployment_id": deployment_id,
        "ledger_instance_id": ledger_id,
        "state_root": str(state_root),
        "allowed_admin_sids": list(admin_sids),
        "trusted_issuers": {
            issuer_id: {
                "fingerprint_sha256": _sha256_text(issuer_secret),
                "key_material": issuer_secret,
                "allowed_roles": list(allowed_roles or ["codex", "antigravity", "stop_observer"]),
                **({"stop_observer": stop_observer} if stop_observer is not None else {}),
            }
        },
        "allowed_material_fingerprints": list(allowed_material_fps or []),
    }
    if eff_svc_sid:
        doc["service_sid"] = eff_svc_sid
    if coordinator_pipe:
        doc["coordinator_pipe"] = coordinator_pipe
    p = cfg_dir / "deployment.json"
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    if coordinator_pipe:
        _FIXTURE_DESCRIPTORS.add(write_fixture_descriptor(cfg_dir, doc))
    return p


def _mk_junction(link: Path, target: Path) -> None:
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"mklink /J failed: {proc.stdout} {proc.stderr}")


def _rm_junction(link: Path) -> None:
    if link.exists() or link.is_symlink():
        subprocess.run(
            ["cmd", "/c", "rmdir", str(link)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )


def _write_proof(
    proof_db: Path,
    conv_digest: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    connection_id: str,
    binding_generation: str,
    task_id: str,
    attempt_no: int = 0,
) -> str:
    args_sha = hashlib.sha256(
        json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    nonce = uuid.uuid4().hex
    now = time.time()
    with closing(sqlite3.connect(str(proof_db))) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS proofs ("
            "nonce TEXT PRIMARY KEY, conv_digest TEXT, tool_name TEXT, args_sha TEXT, "
            "issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL, "
            "connection_id TEXT, binding_generation TEXT, task_id TEXT, attempt_no INTEGER)"
        )
        conn.execute(
            "INSERT INTO proofs VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?)",
            (nonce, conv_digest, tool_name, args_sha, now - 1.0, now + 120.0,
             connection_id, str(binding_generation), str(task_id), attempt_no),
        )
        register_fixture_connection(
            conn, connection_id=connection_id, endpoint_id="kimiwork",
            conv_digest=conv_digest, client_sid=read_current_process_token().user_sid,
            binding_generation=str(binding_generation),
        )
        conn.commit()
    return nonce


def _signed_stop_evidence(
    secret: str,
    *,
    task_id: str,
    role: str,
    attempt_no: int,
    session_id: str,
    host: str,
    binding_gen: str,
    ledger_id: str,
    issuer_id: str,
    observer_type: str = "host_bridge_observer",
) -> dict[str, Any]:
    t0 = datetime.now(timezone.utc) + timedelta(seconds=2)
    t1 = t0 + timedelta(seconds=1)
    t2 = t1 + timedelta(seconds=1)
    sc = {
        "taskId": task_id,
        "role": role,
        "attemptId": str(attempt_no),
        "host": host,
        "sessionId": session_id,
    }
    out: dict[str, Any] = {
        "hostEventId": f"OBS-H-{task_id[-4:]}-{attempt_no}",
        "stoppedAt": t0.isoformat(),
        **sc,
        "bindingGeneration": str(binding_gen),
        "observerType": observer_type,
        "observerIssuerId": issuer_id,
        "childrenEventId": f"OBS-C-{task_id[-4:]}-{attempt_no}",
        "childrenStoppedAt": t1.isoformat(),
        "pendingWritesEvidence": {
            "eventId": f"OBS-R-{task_id[-4:]}-{attempt_no}",
            "checkedAt": t2.isoformat(),
            "pendingWrites": 0,
            **sc,
        },
        "expectedSubtaskIds": ["sub-1"],
        "children": [{"id": "sub-1", "eventId": f"OBS-CH-{attempt_no}", **sc, "stoppedAt": t1.isoformat()}],
    }
    obs_canon = json.dumps(
        {
            "taskId": out["taskId"],
            "role": out["role"],
            "attemptId": out["attemptId"],
            "host": out["host"],
            "sessionId": out["sessionId"],
            "bindingGeneration": out["bindingGeneration"],
            "hostEventId": out["hostEventId"],
            "stoppedAt": out["stoppedAt"],
            "childrenEventId": out["childrenEventId"],
            "childrenStoppedAt": out["childrenStoppedAt"],
            "pendingWritesEvidence": out["pendingWritesEvidence"],
            "expectedSubtaskIds": out["expectedSubtaskIds"],
            "children": out["children"],
            "ledgerInstanceId": ledger_id,
            "observerType": out["observerType"],
            "observerIssuerId": out["observerIssuerId"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    out["observerSignature"] = hmac.new(
        secret.encode("utf-8"), obs_canon.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return out


class TeamupR6ClosureTest(unittest.TestCase):
    """R6 独立返修专项闭环验收（P0-1/P0-2/P0-3 + P1-1/P1-2/P1-3）。"""

    def setUp(self) -> None:
        _FIXTURE_DESCRIPTORS.clear()
        stub_descriptor_acl(self, _FIXTURE_DESCRIPTORS)

    def test_local_hardening_rejects_invalid_grant_times(self) -> None:
        secret = "synthetic-r6-grant-time"
        now = 2000.0
        for issued, ttl in ((float("nan"), 60), (now, float("inf")), (now + 1, -1)):
            with self.subTest(issued=issued, ttl=ttl):
                grant = sign_operation_grant(
                    secret=secret, issuer_id="fixture", role="codex", action="create_task",
                    ledger_id="ledger-fixture", control_generation=1,
                    issued_at=issued, ttl_seconds=ttl,
                )
                valid, code, _ = verify_operation_grant(
                    grant, secret_lookup=lambda _: secret, allowed_roles_lookup=lambda _: ["codex"],
                    expected_role="codex", expected_action="create_task",
                    expected_ledger_id="ledger-fixture", now_ts=now,
                )
                self.assertFalse(valid)
                self.assertEqual(code, "operation_grant_invalid")

    def test_local_hardening_workspace_identity_during_delivery_recovery(self) -> None:
        for initial, entry in (("queued", "poll"), ("unknown", "verify_delivery")):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                workspace = root / "bound-workspace"
                original = root / "original-workspace"
                workspace.mkdir()
                file = root / "ordinary.txt"
                file.write_text("fixture", encoding="utf-8")
                self.assertTrue(directory_physical_identity(str(workspace))["ok"])
                file_identity = directory_physical_identity(str(file))
                self.assertTrue(file_identity["exists"])
                self.assertFalse(file_identity["ok"])

                state = root / "state"
                registry = build_registry(state / "synthetic", root / "config", mode="synthetic")
                service = Service(state, registry)
                service.bind(role="codex", host="hc", session_id="sc", account="fixture",
                             workspace=str(root), host_version="1", transport="self")
                service.bind(role="dsh", host="hd", session_id="sd", account="fixture",
                             workspace=str(workspace), host_version="1", transport="synthetic",
                             harness="dsh", verified=True, evidence=_ev("hd", "sd"))
                task_id = service.create_task(title="recovery fixture")["task"]["task_id"]
                with patch.object(registry, "deliver", return_value={"state": initial}):
                    service.dispatch(task_id=task_id, roles=["dsh"])
                before = service.attempt(task_id, "dsh", 1)
                self.assertEqual(before["state"], initial)
                self.assertTrue(before["target_workspace_ino"])
                delivery_id = before["delivery_id"]
                confirmed = {"state": "delivered", "delivery_id": delivery_id,
                             "receipt": {"delivery_id": delivery_id, "host": "hd", "session_id": "sd"}}

                workspace.rename(original)
                workspace.mkdir()
                adapter_entry = "poll" if entry == "poll" else "verify"
                with patch.object(registry, adapter_entry, return_value=confirmed) as readback:
                    if entry == "poll":
                        service.poll(task_id=task_id)
                        readback.assert_not_called()
                    else:
                        with self.assertRaises(DomainError) as rejected:
                            service.verify_delivery(task_id=task_id, role="dsh")
                        self.assertEqual(rejected.exception.code, "workspace_physical_identity_unverified")
                self.assertEqual(service.attempt(task_id, "dsh", 1), before)

                workspace.rmdir()
                original.rename(workspace)
                if entry == "poll":
                    def readback_with_replaced_workspace(*_args):
                        workspace.rename(original)
                        workspace.mkdir()
                        return confirmed

                    with patch.object(registry, adapter_entry, side_effect=readback_with_replaced_workspace):
                        service.poll(task_id=task_id)
                    self.assertEqual(service.attempt(task_id, "dsh", 1), before)
                    workspace.rmdir()
                    original.rename(workspace)
                with patch.object(registry, adapter_entry, return_value=confirmed) as readback:
                    if entry == "poll":
                        service.poll(task_id=task_id)
                    else:
                        service.verify_delivery(task_id=task_id, role="dsh")
                    readback.assert_called_once()
                self.assertEqual(service.attempt(task_id, "dsh", 1)["write_state"], "writing")

    # =========================================================================
    # P0-1: 真实未就绪门禁、单写入边界与 service_sid 校验
    # =========================================================================
    def test_r6_p0_1_real_single_writer_service_sid_and_unready_gate(self) -> None:
        env_base = {
            **os.environ,
            "PYTHONPATH": str(SRC),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        with tempfile.TemporaryDirectory(prefix="r6-p0-1-") as raw:
            tmp = Path(raw)

            # 1) 普通未提权 CLI 在无部署配置时，init / bind / task create 全部拒绝且 0 建库
            cli_state = tmp / "cli-uninit-state"
            cli_cfg = tmp / "cli-empty-cfg"
            cli_cfg.mkdir(parents=True, exist_ok=True)
            cli_denials: list[dict[str, Any]] = []
            for label, subcmd in (
                ("cli_init", ["init"]),
                ("cli_bind", ["bind", "--role", "codex", "--host", "h", "--session-id", "s", "--transport", "self"]),
                ("cli_task_create", ["task", "create", "--title", "should-fail"]),
            ):
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "trisession.cli",
                     "--state-dir", str(cli_state), "--config-dir", str(cli_cfg),
                     "--source", "real", "--mode", "native", *subcmd],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=20,
                )
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                parsed = json.loads(proc.stdout)
                self.assertEqual(parsed.get("code"), "real_single_writer_required")
                cli_denials.append({"case": label, "rc": proc.returncode, "code": parsed.get("code")})
            self.assertFalse((cli_state / "real" / "hub.sqlite3").exists())
            self.assertFalse(cli_state.exists())

            # 2) 未连接协调器管道的 ToolServer(source="real") 在空目录拒绝且 0 建库
            mcp_state = tmp / "mcp-uninit-state"
            mcp_cfg = tmp / "mcp-cfg"
            (mcp_cfg / "mcp").mkdir(parents=True, exist_ok=True)
            (mcp_cfg / "mcp" / "dsh.json").write_text(json.dumps({
                "endpointId": "dsh", "sessionKey": "dsh", "host": "h-dsh",
                "sessionId": "s-dsh-1", "workspace": str(tmp), "hostType": "dsh", "roots": [str(tmp)],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                with self.assertRaises(EndpointError) as mcp_err:
                    ToolServer(mcp_state, mcp_cfg, "dsh", source="real", mode="native")
            self.assertEqual(mcp_err.exception.code, "real_single_writer_required")
            self.assertFalse((mcp_state / "real" / "hub.sqlite3").exists())

            # 3) 无部署配置 或 缺少 service_sid 时，构造可写 Service(..., source="real", trusted_config_owners=[read_current_process_token().user_sid]) 必须 fail-closed 拒绝且 0 建库、0 写 control_state
            unready_state = tmp / "unready-state"
            unready_cfg = tmp / "unready-cfg"
            unready_cfg.mkdir(parents=True, exist_ok=True)
            with self.assertRaises(DomainError) as unready_bind_err:
                Service(unready_state, build_registry(unready_state / "real", unready_cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            self.assertEqual(unready_bind_err.exception.code, "deployment_config_missing")
            self.assertFalse((unready_state / "real" / "hub.sqlite3").exists())
            self.assertFalse(unready_state.exists())

            nosid_state = tmp / "nosid-state"
            nosid_cfg = tmp / "nosid-cfg"
            _write_deployment(
                nosid_cfg, deployment_id="DEP-NOSID", ledger_id="LEDGER-NOSID",
                state_root=nosid_state, admin_sids=["S-1-5-21-9000-8000-7000-500"],
                issuer_id="nosid-issuer", issuer_secret="nosid-sec", omit_service_sid=True,
            )
            with self.assertRaises(DomainError) as nosid_err:
                Service(nosid_state, build_registry(nosid_state / "real", nosid_cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            self.assertEqual(nosid_err.exception.code, "service_sid_required")
            self.assertFalse((nosid_state / "real" / "hub.sqlite3").exists())

            # 4) service_sid 唯一写权服务身份校验：非匹配令牌 0 建库，非匹配 CLI 启动 coordinator-serve 0 建目录，匹配服务 SID 成功
            svc_sid = "S-1-5-80-11112222-33334444-55556666-77778888-5"
            admin_sid = "S-1-5-21-9000-8000-7000-500"
            op_sid = "S-1-5-21-9000-8000-7000-1001"
            coord_state = tmp / "coord-state"
            coord_cfg = tmp / "coord-cfg"
            ws_dir = tmp / "ws-coord"
            ws_dir.mkdir(parents=True, exist_ok=True)
            ws_kw = tmp / "ws-coord-kw"
            ws_kw.mkdir(parents=True, exist_ok=True)
            issuer_sec = "r6-p0-1-issuer-secret"
            lid = "LEDGER-R6-P0-1"
            pipe_name = rf"\\.\pipe\teamup-r6-p01-{uuid.uuid4().hex[:10]}"
            _write_deployment(
                coord_cfg,
                deployment_id="DEP-R6-P0-1",
                ledger_id=lid,
                state_root=coord_state,
                admin_sids=[admin_sid],
                issuer_id="r6-p0-1-issuer",
                issuer_secret=issuer_sec,
                service_sid=svc_sid,
                coordinator_pipe=pipe_name,
            )
            # 非匹配身份的普通 CLI 启动 coordinator-serve 必须被拒且绝不提前建目录
            proc_daemon_bad = subprocess.run(
                [sys.executable, "-B", "-m", "trisession.cli",
                 "--state-dir", str(coord_state), "--config-dir", str(coord_cfg),
                 "--source", "real", "--mode", "native",
                 "coordinator-serve", "--pipe-name", pipe_name],
                env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            self.assertNotEqual(proc_daemon_bad.returncode, 0)
            self.assertEqual(json.loads(proc_daemon_bad.stdout).get("code"), "service_identity_required")
            self.assertFalse(coord_state.exists())

            non_service_denials: list[dict[str, Any]] = []
            for label, tok in (
                ("operator_token", AdminTokenContext(op_sid, False, False, "Medium", "isolated_fixture")),
                ("admin_non_service_token", AdminTokenContext(admin_sid, True, True, "High", "isolated_fixture")),
            ):
                with self.assertRaises(DomainError) as sid_err:
                    Service(
                        coord_state,
                        build_registry(coord_state / "real", coord_cfg, mode="native"),
                        source="real",
                        service_token=tok,
                    )
                self.assertEqual(sid_err.exception.code, "service_identity_required")
                non_service_denials.append({"case": label, "code": sid_err.exception.code})
            self.assertFalse((coord_state / "real" / "hub.sqlite3").exists())

            # 匹配 service_sid 的受保护协调器服务实例成功建库
            svc_token = AdminTokenContext(svc_sid, True, True, "System", "isolated_service_fixture")
            coord_svc = Service(
                coord_state,
                build_registry(coord_state / "real", coord_cfg, mode="native"),
                source="real",
                service_token=svc_token,
                coordinator_service=True,
            )
            self.assertTrue((coord_state / "real" / "hub.sqlite3").is_file())

            # 5) 唯一协调器命名管道端到端闭环（CLI bind/task create/dispatch + 写入型 MCP claim/submit 零死锁 + 伪造自报拒绝）
            cur_proc_tok = read_current_process_token()
            # 本进程作为实际运行管道的服务端，更新部署配置 service_sid 为本进程真实 SID 以通过客户端对端真实服务端身份核验
            _write_deployment(
                coord_cfg,
                deployment_id="DEP-R6-P0-1",
                ledger_id=lid,
                state_root=coord_state,
                admin_sids=[admin_sid],
                issuer_id="r6-p0-1-issuer",
                issuer_secret=issuer_sec,
                service_sid=cur_proc_tok.user_sid,
                coordinator_pipe=pipe_name,
            )
            allowed_pipe_sids = sorted({cur_proc_tok.user_sid, admin_sid})
            pipe_srv = AdminPipeServer(
                pipe_name,
                coord_svc.handle_coordinator_pipe_request,
                allowed_sids=allowed_pipe_sids,
                owner_sid=cur_proc_tok.user_sid,
            )
            pipe_srv.start()
            try:
                def _mk_grant(action: str, task_id: str = "") -> Path:
                    _, lg = coord_svc._read_live_control_state()
                    br = coord_svc.binding("codex") or {}
                    g = sign_operation_grant(
                        secret=issuer_sec, issuer_id="r6-p0-1-issuer", role="codex", action=action,
                        ledger_id=lid, control_generation=lg,
                        binding_generation=str(br.get("generation") or "0"),
                        task_id=task_id,
                    )
                    gf = tmp / f"grant-{action}-{uuid.uuid4().hex[:6]}.json"
                    gf.write_text(json.dumps(g), encoding="utf-8")
                    return gf

                # CLI 经 --coordinator-pipe 绑定 codex + kimiwork、创建任务并 dispatch --roles codex
                g_bind = _mk_grant("bind")
                ev_file = tmp / "codex-ev.json"
                ev_file.write_text(json.dumps(_ev("hc-pipe", "sc-pipe")), encoding="utf-8")
                p_bind = subprocess.run(
                    [*fixture_cli_prefix(sys.executable, coord_cfg / "coordinator-client.json"),
                     "--state-dir", str(coord_state), "--config-dir", str(coord_cfg),
                     "--source", "real", "--mode", "native",
                     "--coordinator-pipe", pipe_name, "--grant-file", str(g_bind),
                     "bind", "--role", "codex", "--host", "hc-pipe", "--session-id", "sc-pipe",
                     "--account", "a", "--workspace", str(ws_dir), "--host-version", "1",
                     "--harness", "codex", "--transport", "self", "--verified", "--evidence", str(ev_file)],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=25,
                )
                self.assertEqual(p_bind.returncode, 0, p_bind.stdout + p_bind.stderr)
                self.assertTrue(json.loads(p_bind.stdout)["ok"])

                g_bind_kw = _mk_grant("bind")
                coord_svc.set_operation_grant(json.loads(g_bind_kw.read_text(encoding="utf-8")))
                coord_svc.bind(
                    role="kimiwork", host="h-kw", session_id="s-kw-pipe", account="a",
                    workspace=str(ws_kw), host_version="1", harness="kimiwork",
                    transport="mcp-claim", verified=True, evidence=_ev("h-kw", "s-kw-pipe"),
                )

                # 已有真实库且已绑定、但未配 coordinator_pipe 的普通 MCP 进程严格本地只读且拒绝写工具
                mcp_nopipe_cfg = tmp / "coord-cfg-nopipe"
                (mcp_nopipe_cfg / "mcp").mkdir(parents=True, exist_ok=True)
                (mcp_nopipe_cfg / "mcp" / "kimiwork.json").write_text(json.dumps({
                    "endpointId": "kimiwork", "sessionKey": "kimiwork", "host": "h-kw",
                    "sessionId": "s-kw-pipe", "workspace": str(ws_kw),
                    "hostType": "kimiwork", "roots": [str(ws_kw)],
                }), encoding="utf-8")
                proof_db = tmp / "coord-proofs.sqlite3"
                conv_kw = hashlib.sha256(b"s-kw-pipe").hexdigest()[:12]
                _write_proof(proof_db, conv_kw, "trisession_claim_task", {"taskId": "T-NOPIPE"},
                             connection_id="conn-np", binding_generation="1", task_id="T-NOPIPE")
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                    nopipe_srv = ToolServer(
                        coord_state, mcp_nopipe_cfg, "kimiwork", source="real", mode="native",
                        proof_db=proof_db, expected_conv_digest=conv_kw,
                    )
                    self.assertIsNone(nopipe_srv.service)
                    np_resp = handle_message(
                        nopipe_srv,
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "trisession_claim_task", "arguments": {"taskId": "T-NOPIPE"}}},
                        connection_id="conn-np",
                    )
                self.assertTrue(np_resp["result"]["isError"])
                self.assertEqual(np_resp["result"]["_meta"]["errorCode"], "real_single_writer_required")
                with closing(_ro_sqlite(proof_db)) as conn:
                    self.assertEqual(conn.execute("SELECT used FROM proofs").fetchone()[0], 0)

                plan_file = tmp / "pipe-plan.json"
                plan_file.write_text(json.dumps([
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "write_scope": "scope:branch"},
                ]), encoding="utf-8")
                g_task = _mk_grant("create_task")
                p_task = subprocess.run(
                    [*fixture_cli_prefix(sys.executable, coord_cfg / "coordinator-client.json"),
                     "--state-dir", str(coord_state), "--config-dir", str(coord_cfg),
                     "--source", "real", "--mode", "native",
                     "--coordinator-pipe", pipe_name, "--grant-file", str(g_task),
                     "task", "create", "--title", "via-coordinator-pipe", "--plan", str(plan_file)],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=25,
                )
                self.assertEqual(p_task.returncode, 0, p_task.stdout + p_task.stderr)
                created_tid = json.loads(p_task.stdout)["task"]["task_id"]

                # CLI 经 --coordinator-pipe 执行 dispatch --roles codex（验证修复 args.roles）
                g_disp = _mk_grant("dispatch", task_id=created_tid)
                p_disp = subprocess.run(
                    [*fixture_cli_prefix(sys.executable, coord_cfg / "coordinator-client.json"),
                     "--state-dir", str(coord_state), "--config-dir", str(coord_cfg),
                     "--source", "real", "--mode", "native",
                     "--coordinator-pipe", pipe_name, "--grant-file", str(g_disp),
                     "dispatch", "--task", created_tid, "--roles", "codex"],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=25,
                )
                self.assertEqual(p_disp.returncode, 0, p_disp.stdout + p_disp.stderr)
                self.assertTrue(json.loads(p_disp.stdout)["ok"])

                # 服务端权威校验防绕过：直接往协调器管道发伪造自报 endpoint（无 endpoint_id / 无 proof）必须当场拒绝
                spoof_no_id = call_admin_pipe(pipe_name, {
                    "op": "claim_mcp_task",
                    "args": {"endpoint": {"endpointId": "kimiwork", "sessionKey": "kimiwork", "roots": ["C:\\"]}, "task_id": created_tid},
                })
                self.assertIs(spoof_no_id.get("ok"), False)
                self.assertIn(spoof_no_id.get("code"), ("endpoint_id_required", "untrusted_proof_source"))

                (coord_cfg / "mcp").mkdir(parents=True, exist_ok=True)
                (coord_cfg / "mcp" / "kimiwork.json").write_text(json.dumps({
                    "endpointId": "kimiwork", "sessionKey": "kimiwork", "host": "h-kw",
                    "sessionId": "s-kw-pipe", "workspace": str(ws_kw),
                    "hostType": "kimiwork", "roots": [str(ws_kw)],
                }), encoding="utf-8")

                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                    spoof_no_proof = call_admin_pipe(pipe_name, {
                        "op": "claim_mcp_task",
                        "endpoint_id": "kimiwork",
                        "tool_name": "trisession_claim_task",
                        "tool_args": {"taskId": created_tid},
                        "connection_id": "conn-spoof",
                    })
                    self.assertIs(spoof_no_proof.get("ok"), False)
                    self.assertIn(spoof_no_proof.get("code"), ("real_proof_required", "untrusted_proof_source"))

                    # R7：由受保护服务端本地注册权威指定 proofDb 与 expectedConvDigest，客户端不再传递证明源
                    (coord_cfg / "mcp" / "kimiwork.json").write_text(json.dumps({
                        "endpointId": "kimiwork", "sessionKey": "kimiwork", "host": "h-kw",
                        "sessionId": "s-kw-pipe", "workspace": str(ws_kw),
                        "hostType": "kimiwork", "roots": [str(ws_kw)],
                        "proofDb": str(proof_db), "expectedConvDigest": conv_kw,
                    }), encoding="utf-8")

                    # ToolServer 连接同一 coordinator_pipe：本地只读、执行 list + 写入型 claim + submit 完整闭环（零死锁！）
                    mcp_srv = ToolServer(
                        coord_state, coord_cfg, "kimiwork", source="real", mode="native",
                        coordinator_pipe=pipe_name,
                    )
                    self.assertIsNone(mcp_srv.service)
                    list_nonce = _write_proof(proof_db, conv_kw, "trisession_list_tasks", {},
                                 connection_id="conn-p01", binding_generation="1", task_id="")
                    mcp_list = handle_message(
                        mcp_srv,
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "trisession_list_tasks", "arguments": {}}},
                        proof_nonce=list_nonce, connection_id="conn-p01",
                    )
                    self.assertFalse(mcp_list["result"].get("isError", False), mcp_list)

                    claim_nonce = _write_proof(proof_db, conv_kw, "trisession_claim_task", {"taskId": created_tid},
                                 connection_id="conn-p01", binding_generation="1", task_id=created_tid,
                                 attempt_no=1)
                    mcp_claim = handle_message(
                        mcp_srv,
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "trisession_claim_task", "arguments": {"taskId": created_tid}}},
                        proof_nonce=claim_nonce, connection_id="conn-p01",
                    )
                    self.assertFalse(mcp_claim["result"].get("isError", False), mcp_claim)
                    claim_id = mcp_claim["result"]["structuredContent"]["claimReceiptId"]

                    ev_kw = ws_kw / "pipe-handback.log"
                    ev_kw.write_text("pipe-submit-ok", encoding="utf-8")
                    sub_args = {
                        "taskId": created_tid, "claimReceiptId": claim_id,
                        "summary": "via-coordinator-pipe-submit",
                        "assertions": [{"name": "ok", "passed": True}],
                        "evidence": [{"path": str(ev_kw), "sha256": _sha256_file(ev_kw)}],
                        "artifacts": [{"id": "pipe-handback.log", "path": str(ev_kw), "sha256": _sha256_file(ev_kw)}],
                        "runNo": 1,
                    }
                    submit_nonce = _write_proof(proof_db, conv_kw, "trisession_submit_result", sub_args,
                                 connection_id="conn-p01", binding_generation="1", task_id=created_tid,
                                 attempt_no=1)
                    mcp_sub = handle_message(
                        mcp_srv,
                        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                         "params": {"name": "trisession_submit_result", "arguments": sub_args}},
                        proof_nonce=submit_nonce, connection_id="conn-p01",
                    )
                    self.assertFalse(mcp_sub["result"].get("isError", False), mcp_sub)
                    self.assertEqual(mcp_sub["result"]["structuredContent"]["state"], "accepted")
            finally:
                pipe_srv.stop()

            _write_r6_evidence("r6-p0-1-single-writer-and-service-sid", {
                "item": "R6-P0-1",
                "cliUnprivilegedDenials": cli_denials,
                "cliCreatedDb": False,
                "mcpUninitErrorCode": mcp_err.exception.code,
                "mcpCreatedDb": False,
                "unreadyRealServiceInitErrorCode": unready_bind_err.exception.code,
                "missingServiceSidErrorCode": nosid_err.exception.code,
                "daemonNonServiceCliCreatedDir": False,
                "existingDbNoPipeMcpWriteErrorCode": "real_single_writer_required",
                "nonServiceSidDenials": non_service_denials,
                "serviceSidAccepted": True,
                "coordinatorPipeForwardedTaskId": created_tid,
                "coordinatorPipeForwardedDispatchOk": True,
                "coordinatorPipeSpoofEndpointDenied": spoof_no_id.get("code"),
                "coordinatorPipeSpoofNoProofDenied": spoof_no_proof.get("code"),
                "mcpForwardedOverPipeListClaimSubmitOk": True,
                "mcpLocalStoreReadOnly": True,
                "threeContextIsolationStatus": "BLOCKED",
                "threeContextBlockedReason": "current_session_not_elevated_medium_il",
            })

    # =========================================================================
    # P0-2: 任务级授权 + 15 类主控写动作实际入口 + 真实终验单次授权 + 提交前真交错撤销
    # =========================================================================
    def test_r6_p0_2_task_grants_15_entries_single_use_accept_and_interleaved_revoke(self) -> None:
        env_base = {
            **os.environ,
            "PYTHONPATH": str(SRC),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        with tempfile.TemporaryDirectory(prefix="r6-p0-2-") as raw:
            tmp = Path(raw)
            state = tmp / "state"
            cfg = tmp / "cfg"
            ws = tmp / "ws"
            ws.mkdir(parents=True, exist_ok=True)
            admin_sid = "S-1-5-21-7777-8888-9999-500"
            admin_tok = AdminTokenContext(admin_sid, True, True, "High", "isolated_admin_fixture")
            issuer_sec = "r6-p0-2-controller-secret"
            acc_sec = "r6-p0-2-acceptor-secret"
            acc_fp = _sha256_text(acc_sec)
            lid = "LEDGER-R6-P0-2"
            dep_id = "DEP-R6-P0-2"
            _write_deployment(
                cfg,
                deployment_id=dep_id,
                ledger_id=lid,
                state_root=state,
                admin_sids=[admin_sid],
                issuer_id="r6-p0-2-issuer",
                issuer_secret=issuer_sec,
                allowed_roles=["codex", "antigravity", "stop_observer"],
                allowed_material_fps=[acc_fp],
                stop_observer={"host": "hc", "type": "host_bridge_observer"},
            )
            svc = Service(
                state,
                build_registry(state / "real", cfg, mode="native"),
                source="real",
                trusted_config_owners=[read_current_process_token().user_sid],
            )

            def _g(action: str, task_id: str = "", role: str = "codex") -> dict[str, Any]:
                _, lg = svc._read_live_control_state()
                br = svc.binding(role) or {}
                return sign_operation_grant(
                    secret=issuer_sec, issuer_id="r6-p0-2-issuer", role=role, action=action,
                    ledger_id=lid, control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                    task_id=task_id,
                )

            # 记录 15 类实际公开入口验收明细
            entries_verified: dict[str, dict[str, Any]] = {}

            def _check_entry(
                action_name: str,
                wrong_action: str,
                call_fn,
                *,
                task_id: str = "",
                role: str = "codex",
                check_replay: bool = True,
            ) -> Any:
                # a) 无 grant 必拒
                with self.assertRaises(DomainError) as no_g:
                    call_fn()
                self.assertEqual(no_g.exception.code, "controller_grant_required")
                # b) 跨动作 grant 必拒且退出自动清理
                svc.set_operation_grant(_g(wrong_action, task_id=task_id, role=role))
                with self.assertRaises(DomainError) as bad_a:
                    call_fn()
                self.assertEqual(bad_a.exception.code, "operation_grant_action_mismatch")
                self.assertIsNone(svc._active_operation_grant)
                # c) 合法 grant 执行成功且退出自动清理
                good_grant = _g(action_name, task_id=task_id, role=role)
                svc.set_operation_grant(good_grant)
                res = call_fn()
                self.assertIsNone(svc._active_operation_grant)
                # d) 重放同一 nonce 必拒
                replay_code = ""
                if check_replay:
                    svc.set_operation_grant(good_grant)
                    with self.assertRaises(DomainError) as rep_err:
                        call_fn()
                    replay_code = rep_err.exception.code
                    self.assertIn(replay_code, ("grant_replayed", "binding_generation_mismatch"))
                    self.assertIsNone(svc._active_operation_grant)
                entries_verified[action_name] = {
                    "missingDenied": no_g.exception.code,
                    "wrongActionDenied": bad_a.exception.code,
                    "replayedDenied": replay_code,
                    "clearedAfterExit": True,
                    "ok": True,
                }
                return res

            # 1) bind（全局动作：先测禁带 task_id）
            svc.set_operation_grant(_g("bind", task_id="T-FORBIDDEN"))
            with self.assertRaises(DomainError) as glob_tid_err:
                svc.bind(
                    role="codex", host="hc", session_id="sc", account="a", workspace=str(ws),
                    host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"),
                )
            self.assertEqual(glob_tid_err.exception.code, "operation_grant_task_mismatch")
            _check_entry(
                "bind", "create_task",
                lambda: svc.bind(
                    role="codex", host="hc", session_id="sc", account="a", workspace=str(ws),
                    host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"),
                ),
            )
            # 顺便绑定 antigravity 与 kimicode（后续用于 switch_controller / dispatch / revoke_binding）
            svc.set_operation_grant(_g("bind"))
            svc.bind(
                role="antigravity", host="hag", session_id="sag", account="a", workspace=str(ws),
                host_version="1", harness="antigravity", transport="antigravity-wake",
                verified=True, evidence=_ev("hag", "sag"),
            )
            svc.set_operation_grant(_g("bind"))
            svc.bind(
                role="kimicode", host="hkc", session_id="skc", account="a", workspace=str(ws),
                host_version="1", harness="kimicode", transport="mcp-claim",
                verified=True, evidence=_ev("hkc", "skc"),
            )

            # 2) create_task（创建 task_a 与 task_b）
            t_a = _check_entry(
                "create_task", "bind",
                lambda: svc.create_task(
                    title="task-a-15-entries",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "antigravity", "harness": "antigravity", "session": "antigravity", "write_scope": "scope:branch"},
                    ],
                    require_plan_confirm=True,
                ),
            )["task"]["task_id"]
            svc.set_operation_grant(_g("create_task"))
            t_b = svc.create_task(
                title="task-b-cross-check",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
                allow_multiple=True,
                require_plan_confirm=True,
            )["task"]["task_id"]

            # 跨任务拒绝验证：拿 task_a 的 grant 操作 task_b 全部报 operation_grant_task_mismatch
            cross_task_denials: list[dict[str, Any]] = []
            for act_name, fn in (
                ("update_scope", lambda: svc.update_scope(task_id=t_b, scope="hijacked")),
                ("confirm_plan", lambda: svc.confirm_plan(task_id=t_b, expected_version=1)),
                ("dispatch", lambda: svc.dispatch(task_id=t_b, roles=["codex"])),
                ("cancel_request", lambda: svc.cancel_request(task_id=t_b, reason="hijack")),
            ):
                svc.set_operation_grant(_g(act_name, task_id=t_a))
                with self.assertRaises(DomainError) as ct_err:
                    fn()
                self.assertEqual(ct_err.exception.code, "operation_grant_task_mismatch")
                self.assertIsNone(svc._active_operation_grant)
                cross_task_denials.append({"action": act_name, "code": ct_err.exception.code})

            # 3) update_scope
            _check_entry("update_scope", "bind", lambda: svc.update_scope(task_id=t_a, scope="scope-v2"), task_id=t_a)

            # 4) update_candidate
            cand = {
                "commit": "abcdef123456",
                "exe_sha256": _sha256_text("exe-r6"),
                "asar_sha256": _sha256_text("asar-r6"),
            }
            _check_entry(
                "update_candidate", "update_scope",
                lambda: svc.update_candidate(task_id=t_a, candidate=cand, observed=dict(cand)),
                task_id=t_a,
            )

            # 5) confirm_plan
            with closing(_ro_sqlite(state / "real" / "hub.sqlite3")) as conn:
                plan_ver = int(conn.execute(
                    "SELECT plan_version FROM plan_confirmations WHERE task_id=?", (t_a,)
                ).fetchone()[0])
            _check_entry(
                "confirm_plan", "update_scope",
                lambda: svc.confirm_plan(task_id=t_a, expected_version=plan_ver),
                task_id=t_a,
            )

            # 6) record_wake (set_wake_state)
            _check_entry(
                "record_wake", "dispatch",
                lambda: svc.set_wake_state(task_id=t_a, role="antigravity", state="pending", detail="r6-check"),
                task_id=t_a,
            )

            # 7) dispatch（派发 codex 分支，携带已冻结候选核对证据）
            disp_a = _check_entry(
                "dispatch", "review",
                lambda: svc.dispatch(task_id=t_a, roles=["codex"], observed_candidate=dict(cand)),
                task_id=t_a,
            )
            self.assertTrue(disp_a["ok"], disp_a)

            # 8) timeout（标记 codex/a1 超时）
            _check_entry(
                "timeout", "dispatch",
                lambda: svc.timeout(task_id=t_a, role="codex", attempt_no=1, note="r6-timeout"),
                task_id=t_a,
            )

            # 9) stop_confirm（对 codex/a1 用独立可信观察者签名读回确认停写）
            codex_gen_a = str(svc.attempt(t_a, "codex", 1)["binding_generation"])
            stop_ev = _signed_stop_evidence(
                issuer_sec, task_id=t_a, role="codex", attempt_no=1, session_id="sc", host="hc",
                binding_gen=codex_gen_a, ledger_id=lid, issuer_id="r6-p0-2-issuer",
            )
            with patch.object(svc.adapters, "stop", return_value={"state": "confirmed", "evidence": stop_ev}):
                _check_entry(
                    "stop_confirm", "cancel_stop",
                    lambda: svc.stop_confirm(
                        task_id=t_a, role="codex", attempt_no=1,
                        evidence="observer-readback",
                        children_stopped=True, children_evidence="children-ok",
                    ),
                    task_id=t_a,
                )

            # 10) review（先给 t_b 确认计划、派发、交回，再通过公开 review 入口验收）
            svc.set_operation_grant(_g("confirm_plan", task_id=t_b))
            svc.confirm_plan(task_id=t_b, expected_version=1)
            svc.set_operation_grant(_g("dispatch", task_id=t_b))
            svc.dispatch(task_id=t_b, roles=["codex"])
            ev_b = ws / "tb.log"
            ev_b.write_text("tb-ok", encoding="utf-8")
            hb_b = svc.handback(
                task_id=t_b, role="codex", attempt_no=1, handback_state="final",
                summary="tb-done", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_b), "sha256": _sha256_file(ev_b)}],
                run_no=1, authorized_roots=[str(ws)], actor="codex",
            )["receipt"]
            _check_entry(
                "review", "dispatch",
                lambda: svc.review(task_id=t_b, role="codex", decision="accept", attempt_no=1, handback_id=hb_b["receipt_id"]),
                task_id=t_b,
            )

            # 11) cancel_request（对 t_a 发起取消）
            _check_entry(
                "cancel_request", "cancel_confirm",
                lambda: svc.cancel_request(task_id=t_a, reason="r6-cancel"),
                task_id=t_a,
            )

            # 12) cancel_stop（对 t_a/codex 已停写的尝试执行取消停写确认）
            with patch.object(svc.adapters, "stop", return_value={"state": "confirmed", "evidence": stop_ev}):
                _check_entry(
                    "cancel_stop", "stop_confirm",
                    lambda: svc.cancel_stop(
                        task_id=t_a, role="codex", attempt_no=1,
                        evidence="observer-readback",
                        children_stopped=True, children_evidence="children-ok",
                    ),
                    task_id=t_a,
                )

            # 13) cancel_confirm（完成 t_a 取消）
            _check_entry(
                "cancel_confirm", "cancel_request",
                lambda: svc.cancel_confirm(task_id=t_a, reason="r6-cancel-done"),
                task_id=t_a,
            )

            # 14) revoke_binding（撤销非主控绑定 kimicode）
            _check_entry(
                "revoke_binding", "bind",
                lambda: svc.revoke_binding(role="kimicode", reason="r6-revoke"),
            )

            # --- 真实终验统一单次可撤销授权（移除静态凭证直通） + 公开 CLI accept --grant-file ---
            enrolled = svc.enroll_acceptor_trust_root(
                token_sha256=acc_fp, issuer_id="r6-p0-2-issuer",
                deployment_id=dep_id, ledger_instance_id=lid, request_id="req-p02-enroll",
                caller_token=admin_tok,
            )
            self.assertTrue(enrolled["ok"])
            acc_gen = int((svc.acceptor_trust_root() or {})["generation"])

            # 仅传静态 acceptor_token 必须拒绝 acceptor_grant_required，0 接受事件
            with self.assertRaises(DomainError) as static_err:
                svc.accept_task(task_id=t_b, actor="codex", acceptor_token=acc_sec)
            self.assertEqual(static_err.exception.code, "acceptor_grant_required")
            with closing(_ro_sqlite(state / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM events WHERE type='task.accepted' AND task_id=?", (t_b,)).fetchone()[0],
                    0,
                )

            def _acc_grant(target_tid: str, *, gen: int | None = None) -> dict[str, Any]:
                _, lg = svc._read_live_control_state()
                cb = svc.binding("codex") or {}
                return sign_operation_grant(
                    secret=issuer_sec, issuer_id="r6-p0-2-issuer", role="codex", action="accept_task",
                    ledger_id=lid, deployment_id=dep_id, control_generation=lg,
                    binding_generation=str(cb.get("generation") or "0"),
                    task_id=target_tid,
                    root_generation=gen if gen is not None else acc_gen,
                    material_sha256=acc_fp,
                    session_digest=Service.codex_session_digest(str(cb.get("host") or ""), str(cb.get("session_id") or "")),
                )

            # 错任务 / 错代次 / 缺 material_sha256 的 acceptor_grant 均被拒（fail-closed）
            with self.assertRaises(DomainError) as bad_acc_task:
                svc.accept_task(task_id=t_b, actor="codex", acceptor_grant=_acc_grant(t_a))
            self.assertEqual(bad_acc_task.exception.code, "codex_identity_unverified")
            with self.assertRaises(DomainError) as bad_acc_gen:
                svc.accept_task(task_id=t_b, actor="codex", acceptor_grant=_acc_grant(t_b, gen=acc_gen + 9))
            self.assertEqual(bad_acc_gen.exception.code, "codex_identity_unverified")
            _, lg_mat = svc._read_live_control_state()
            empty_mat_grant = sign_operation_grant(
                secret=issuer_sec, issuer_id="r6-p0-2-issuer", role="codex", action="accept_task",
                ledger_id=lid, control_generation=lg_mat,
                binding_generation=str((svc.binding("codex") or {}).get("generation") or "0"),
                task_id=t_b, root_generation=acc_gen, material_sha256="",
            )
            with self.assertRaises(DomainError) as empty_mat_err:
                svc.accept_task(task_id=t_b, actor="codex", acceptor_grant=empty_mat_grant)
            self.assertEqual(empty_mat_err.exception.code, "codex_identity_unverified")

            # 通过公开 CLI accept --grant-file + --coordinator-pipe 完成单次签名终验并验证重放拒绝
            pipe_p02 = rf"\\.\pipe\teamup-r6-p02-{uuid.uuid4().hex[:10]}"
            cur_tok = read_current_process_token()
            p02_srv = AdminPipeServer(
                pipe_p02, svc.handle_coordinator_pipe_request,
                allowed_sids=sorted({cur_tok.user_sid, admin_sid}),
                owner_sid=cur_tok.user_sid,
            )
            p02_srv.start()
            descriptor = write_fixture_descriptor(
                cfg, {"deployment_id": dep_id, "service_sid": cur_tok.user_sid}, pipe=pipe_p02,
            )
            try:
                ag_file = tmp / "accept-grant-tb.json"
                ag_file.write_text(json.dumps(_acc_grant(t_b)), encoding="utf-8")
                cli_acc = subprocess.run(
                    [*fixture_cli_prefix(sys.executable, descriptor),
                     "--state-dir", str(state), "--config-dir", str(cfg),
                     "--source", "real", "--mode", "native",
                     "--actor", "codex", "--coordinator-pipe", pipe_p02,
                     "accept", "--task", t_b, "--grant-file", str(ag_file)],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=25,
                )
                self.assertEqual(cli_acc.returncode, 0, cli_acc.stdout + cli_acc.stderr)
                self.assertTrue(json.loads(cli_acc.stdout)["ok"])
                # 重放同一 grant 文件必须拒绝
                cli_rep = subprocess.run(
                    [*fixture_cli_prefix(sys.executable, descriptor),
                     "--state-dir", str(state), "--config-dir", str(cfg),
                     "--source", "real", "--mode", "native",
                     "--actor", "codex", "--coordinator-pipe", pipe_p02,
                     "accept", "--task", t_b, "--grant-file", str(ag_file)],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=25,
                )
                self.assertNotEqual(cli_rep.returncode, 0)
            finally:
                p02_srv.stop()

            # 补记 t_b 停写确认以便验证无活动任务切主控及建新任务测真交错撤销
            codex_gen_b = str(svc.attempt(t_b, "codex", 1)["binding_generation"])
            stop_ev_b = _signed_stop_evidence(
                issuer_sec, task_id=t_b, role="codex", attempt_no=1, session_id="sc", host="hc",
                binding_gen=codex_gen_b, ledger_id=lid, issuer_id="r6-p0-2-issuer",
            )
            svc.set_operation_grant(_g("stop_confirm", task_id=t_b))
            with patch.object(svc.adapters, "stop", return_value={"state": "confirmed", "evidence": stop_ev_b}):
                svc.stop_confirm(
                    task_id=t_b, role="codex", attempt_no=1,
                    evidence="observer-readback",
                    children_stopped=True, children_evidence="children-ok",
                )

            # 15) switch_controller（无活动任务时切换主控 codex -> antigravity，再由新代次 antigravity 实例切回 codex）
            _check_entry(
                "switch_controller", "bind",
                lambda: svc.set_control_role("antigravity", actor="codex"),
                check_replay=False,
            )
            svc_ag = Service(state, build_registry(state / "real", cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            svc_ag.set_operation_grant(_g("switch_controller", role="antigravity"))
            svc_ag.set_control_role("codex", actor="antigravity")
            self.assertEqual(len(entries_verified), 15)

            # --- 提交事务前真实交错撤销（Pre-commit Interleaved Revoke） ---
            svc = Service(state, build_registry(state / "real", cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            svc.set_operation_grant(_g("create_task"))
            t_race = svc.create_task(
                title="interleaved-revoke-race",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            svc.set_operation_grant(_g("dispatch", task_id=t_race))
            svc.dispatch(task_id=t_race, roles=["codex"])
            ev_r = ws / "trace.log"
            ev_r.write_text("race-ok", encoding="utf-8")
            hb_r = svc.handback(
                task_id=t_race, role="codex", attempt_no=1, handback_state="final",
                summary="race-done", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_r), "sha256": _sha256_file(ev_r)}],
                run_no=1, authorized_roots=[str(ws)], actor="codex",
            )["receipt"]
            svc.set_operation_grant(_g("review", task_id=t_race))
            svc.review(task_id=t_race, role="codex", decision="accept", attempt_no=1, handback_id=hb_r["receipt_id"])

            race_grant = _acc_grant(t_race)
            entered_pre_commit = threading.Event()
            revoke_committed = threading.Event()
            orig_record = svc._record
            race_result: dict[str, Any] = {}

            def _wrapped_record(kind: str, *args: Any, **kwargs: Any) -> Any:
                if kind == "task.accepted" and kwargs.get("task_id") == t_race:
                    # 此时 accept_task 前置 _verify_acceptor_trust_root_in_tx(consume_nonce=False) 已通过！
                    # 在进入 store.record BEGIN IMMEDIATE 提交前暂停，等待独立子进程先提交公开 revoke_acceptor_trust_root！
                    entered_pre_commit.set()
                    if not revoke_committed.wait(timeout=15):
                        raise AssertionError("revoke subprocess did not finish in time")
                return orig_record(kind, *args, **kwargs)

            def _t_accept() -> None:
                try:
                    with patch.object(svc, "_record", side_effect=_wrapped_record):
                        svc.accept_task(task_id=t_race, actor="codex", acceptor_grant=race_grant)
                    race_result["ok"] = True
                except DomainError as exc:
                    race_result["ok"] = False
                    race_result["code"] = exc.code

            def _t_revoke() -> None:
                entered_pre_commit.wait(timeout=10)
                script = (
                    "import json, sys; from pathlib import Path; "
                    "from trisession.adapters import build_registry; "
                    "from trisession.admin_auth import AdminTokenContext, get_current_windows_token_identity; "
                    "from trisession.core import Service; "
                    f"st = Path({str(state)!r}); cfg = Path({str(cfg)!r}); "
                    "cur_sid = get_current_windows_token_identity().user_sid; "
                    "s = Service(st, build_registry(st / 'real', cfg, mode='native'), source='real', trusted_config_owners=[cur_sid] if cur_sid else None); "
                    f"tok = AdminTokenContext({admin_sid!r}, True, True, 'High', 'isolated_admin_fixture'); "
                    f"r = s.revoke_acceptor_trust_root(reason='interleaved-before-commit', deployment_id={dep_id!r}, ledger_instance_id={lid!r}, caller_token=tok); "
                    "print(json.dumps(r))"
                )
                proc_rev = subprocess.run(
                    [sys.executable, "-B", "-c", script],
                    env=env_base, capture_output=True, text=True, encoding="utf-8", timeout=15,
                )
                race_result["revoke_rc"] = proc_rev.returncode
                race_result["revoke_ok"] = (proc_rev.returncode == 0 and json.loads(proc_rev.stdout).get("ok"))
                revoke_committed.set()

            th1 = threading.Thread(target=_t_accept)
            th2 = threading.Thread(target=_t_revoke)
            th1.start(); th2.start(); th1.join(timeout=15); th2.join(timeout=15)
            self.assertTrue(race_result.get("revoke_ok"))
            self.assertIs(race_result.get("ok"), False)
            self.assertEqual(race_result.get("code"), "codex_identity_unverified")
            with closing(_ro_sqlite(state / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM events WHERE type='task.accepted' AND task_id=?", (t_race,)).fetchone()[0],
                    0,
                )
                self.assertNotEqual(
                    conn.execute("SELECT status FROM tasks WHERE task_id=?", (t_race,)).fetchone()[0],
                    "accepted",
                )

            _write_r6_evidence("r6-p0-2-task-grants-15-actions-and-interleaved-revoke", {
                "item": "R6-P0-2",
                "globalActionWithTaskIdDenied": glob_tid_err.exception.code,
                "crossTaskDenials": cross_task_denials,
                "fifteenPublicEntriesVerified": entries_verified,
                "fifteenPublicEntriesCount": len(entries_verified),
                "staticAcceptorTokenDenied": static_err.exception.code,
                "wrongTaskAcceptorGrantDenied": bad_acc_task.exception.code,
                "wrongGenAcceptorGrantDenied": bad_acc_gen.exception.code,
                "cliSingleUseAcceptOk": True,
                "cliReplayAcceptDenied": True,
                "preCommitInterleavedRevoke": {
                    "enteredPreCommitAfterPrecheck": entered_pre_commit.is_set(),
                    "revokeCommitted": race_result.get("revoke_ok"),
                    "acceptRejectedAtomically": not race_result.get("ok"),
                    "acceptErrorCode": race_result.get("code"),
                    "acceptedEventsDelta": 0,
                },
            })

    # =========================================================================
    # P0-3: 同任务两分支经公开 claim_mcp_task 与公开 dispatch 的冻结物理写锁闭合
    # =========================================================================
    def test_r6_p0_3_same_task_two_branches_public_claim_dispatch_physical_lock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r6-p0-3-") as raw:
            tmp = Path(raw)
            dir_old = tmp / "dir_old"
            dir_new = tmp / "dir_new"
            dir_indep = tmp / "dir_indep"
            dir_gone = tmp / "dir_gone"
            for d in (dir_old, dir_new, dir_indep, dir_gone):
                (d / "sub").mkdir(parents=True, exist_ok=True)
            anc_link = tmp / "anc_link"
            broken_link = tmp / "broken_link"
            _mk_junction(anc_link, dir_old)
            _mk_junction(broken_link, dir_gone)
            # 删除 dir_gone/sub 与 dir_gone 制造归属未知/损坏联接
            (dir_gone / "sub").rmdir()
            dir_gone.rmdir()

            try:
                # --- A. 公开 claim_mcp_task 路径（同任务两 MCP 分支 kimiwork + kimicode） ---
                sec_c = "r6-p0-3-claim-secret"
                st_c2 = tmp / "st-claim2"
                cfg_c2 = tmp / "cfg-claim2"
                _write_deployment(
                    cfg_c2, deployment_id="DEP-R6-P0-3-C2", ledger_id="LEDGER-R6-P0-3-C2",
                    state_root=st_c2, admin_sids=["S-1-5-21-1-2-3-500"],
                    issuer_id="r6-p0-3-issuer", issuer_secret=sec_c,
                )
                svc_c2 = Service(st_c2, build_registry(st_c2 / "real", cfg_c2, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])

                def _gc2(action: str, task_id: str = "") -> dict[str, Any]:
                    _, lg = svc_c2._read_live_control_state()
                    br = svc_c2.binding("codex") or {}
                    return sign_operation_grant(
                        secret=sec_c, issuer_id="r6-p0-3-issuer", role="codex", action=action,
                        ledger_id="LEDGER-R6-P0-3-C2", control_generation=lg,
                        binding_generation=str(br.get("generation") or "0"),
                        task_id=task_id,
                    )

                svc_c2.set_operation_grant(_gc2("bind"))
                svc_c2.bind(role="codex", host="hc", session_id="sc2", account="a", workspace=str(dir_indep),
                            host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc2"))
                svc_c2.set_operation_grant(_gc2("bind"))
                svc_c2.bind(role="kimiwork", host="hkw", session_id="skw-2", account="a", workspace=str(anc_link / "sub"),
                            host_version="1", harness="kimiwork", transport="mcp-claim", verified=True, evidence=_ev("hkw", "skw-2"))
                svc_c2.set_operation_grant(_gc2("bind"))
                svc_c2.bind(role="kimicode", host="hkc", session_id="skc-2", account="a", workspace=str(dir_old / "sub"),
                            host_version="1", harness="kimicode", transport="mcp-claim", verified=True, evidence=_ev("hkc", "skc-2"))
                svc_c2.set_operation_grant(_gc2("create_task"))
                t_mc = svc_c2.create_task(
                    title="same-task-two-mcp-branches",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "write_scope": "scope:branch"},
                        {"participant": "kimicode", "harness": "kimicode", "session": "kimicode", "write_scope": "scope:branch"},
                    ],
                )["task"]["task_id"]
                svc_c2.set_operation_grant(_gc2("confirm_plan", task_id=t_mc))
                svc_c2.confirm_plan(task_id=t_mc, expected_version=1)

                # 分支 A (kimiwork) 经公开 claim_mcp_task 冻结 dir_old/sub 物理标识
                ep_a = {"endpointId": "kimiwork", "sessionKey": "kimiwork", "host": "hkw",
                        "sessionId": "skw-2", "workspace": str(anc_link / "sub"), "roots": [str(anc_link / "sub")]}
                clm_a = svc_c2.claim_mcp_task(endpoint=ep_a, task_id=t_mc)
                self.assertEqual(clm_a["state"], "claimed")
                att_a = svc_c2.attempt(t_mc, "kimiwork", 1)
                self.assertEqual(os.path.normcase(att_a["target_workspace_real"]),
                                 os.path.normcase(os.path.realpath(str(dir_old / "sub"))))
                self.assertTrue(bool(att_a["target_workspace_dev"]) and bool(att_a["target_workspace_ino"]))

                # 改向 anc_link -> dir_new
                _rm_junction(anc_link)
                _mk_junction(anc_link, dir_new)

                def _confirm_latest(svc_obj: Service, st_dir: Path, gfn, tid_val: str) -> None:
                    with closing(_ro_sqlite(st_dir / "real" / "hub.sqlite3")) as conn:
                        row = conn.execute(
                            "SELECT plan_version FROM plan_confirmations WHERE task_id=?", (tid_val,)
                        ).fetchone()
                        pv = int(row[0]) if row else 1
                    svc_obj.set_operation_grant(gfn("confirm_plan", task_id=tid_val))
                    svc_obj.confirm_plan(task_id=tid_val, expected_version=pv)

                claim_denials: list[dict[str, Any]] = []
                for case_name, target_ws in (
                    ("original_physical_dir", dir_old / "sub"),
                    ("redirected_new_dir", dir_new / "sub"),
                    ("junction_path_after_redirect", anc_link / "sub"),
                    ("broken_junction_unknown", broken_link / "sub"),
                ):
                    svc_c2.set_operation_grant(_gc2("bind"))
                    svc_c2.bind(
                        role="kimicode", host="hkc", session_id=f"skc-{case_name}", account="a",
                        workspace=str(target_ws), host_version="1", harness="kimicode",
                        transport="mcp-claim", verified=True, evidence=_ev("hkc", f"skc-{case_name}"),
                    )
                    _confirm_latest(svc_c2, st_c2, _gc2, t_mc)
                    ep_b = {"endpointId": "kimicode", "sessionKey": "kimicode", "host": "hkc",
                            "sessionId": f"skc-{case_name}", "workspace": str(target_ws), "roots": [str(target_ws)]}
                    with self.assertRaises(DomainError) as blk:
                        svc_c2.claim_mcp_task(endpoint=ep_b, task_id=t_mc)
                    self.assertIn(
                        blk.exception.code,
                        ("stop_unconfirmed", "workspace_overlap", "unconfirmed_write_lock", "workspace_physical_identity_unverified"),
                        f"unexpected code for {case_name}: {blk.exception.code}",
                    )
                    claim_denials.append({"case": case_name, "code": blk.exception.code})
                self.assertEqual(len(claim_denials), 4)
                with closing(_ro_sqlite(st_c2 / "real" / "hub.sqlite3")) as conn:
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM attempts WHERE task_id=? AND role='kimicode'", (t_mc,)).fetchone()[0],
                        0,
                    )

                # 正例：恢复联接指向原物理目录后，原物理目录仍冲突被拒、独立目录合法授权恰好 1 次
                _rm_junction(anc_link)
                _mk_junction(anc_link, dir_old)
                svc_c2.set_operation_grant(_gc2("bind"))
                svc_c2.bind(
                    role="kimicode", host="hkc", session_id="skc-same-phys", account="a",
                    workspace=str(dir_old / "sub"), host_version="1", harness="kimicode",
                    transport="mcp-claim", verified=True, evidence=_ev("hkc", "skc-same-phys"),
                )
                _confirm_latest(svc_c2, st_c2, _gc2, t_mc)
                with self.assertRaises(DomainError) as same_phys_blk:
                    svc_c2.claim_mcp_task(
                        endpoint={"endpointId": "kimicode", "sessionKey": "kimicode", "host": "hkc",
                                  "sessionId": "skc-same-phys", "workspace": str(dir_old / "sub"), "roots": [str(dir_old / "sub")]},
                        task_id=t_mc,
                    )
                self.assertIn(same_phys_blk.exception.code, ("stop_unconfirmed", "workspace_overlap", "unconfirmed_write_lock"))

                # 独立目录 dir_indep/sub 经公开 claim_mcp_task 合法授权恰好 1 次
                svc_c2.set_operation_grant(_gc2("bind"))
                svc_c2.bind(
                    role="kimicode", host="hkc", session_id="skc-indep", account="a",
                    workspace=str(dir_indep / "sub"), host_version="1", harness="kimicode",
                    transport="mcp-claim", verified=True, evidence=_ev("hkc", "skc-indep"),
                )
                _confirm_latest(svc_c2, st_c2, _gc2, t_mc)
                clm_ok = svc_c2.claim_mcp_task(
                    endpoint={"endpointId": "kimicode", "sessionKey": "kimicode", "host": "hkc",
                              "sessionId": "skc-indep", "workspace": str(dir_indep / "sub"), "roots": [str(dir_indep / "sub")]},
                    task_id=t_mc,
                )
                self.assertEqual(clm_ok["state"], "claimed")
                with closing(_ro_sqlite(st_c2 / "real" / "hub.sqlite3")) as conn:
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM attempts WHERE task_id=? AND role='kimicode'", (t_mc,)).fetchone()[0],
                        1,
                    )

                # --- B. 公开 dispatch 路径 + 物理标识采集失败前置拒绝 ---
                st_d = tmp / "st-disp"
                cfg_d = tmp / "cfg-disp"
                _write_deployment(
                    cfg_d, deployment_id="DEP-R6-P0-3-D", ledger_id="LEDGER-R6-P0-3-D",
                    state_root=st_d, admin_sids=["S-1-5-21-1-2-3-500"],
                    issuer_id="r6-p0-3-issuer", issuer_secret=sec_c,
                )
                svc_d = Service(st_d, build_registry(st_d / "real", cfg_d, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])

                def _gd(action: str, task_id: str = "") -> dict[str, Any]:
                    _, lg = svc_d._read_live_control_state()
                    br = svc_d.binding("codex") or {}
                    return sign_operation_grant(
                        secret=sec_c, issuer_id="r6-p0-3-issuer", role="codex", action=action,
                        ledger_id="LEDGER-R6-P0-3-D", control_generation=lg,
                        binding_generation=str(br.get("generation") or "0"),
                        task_id=task_id,
                    )

                # 1) 真实模式无法采集物理标识（不存在路径）在授写权前直接拒绝 workspace_physical_identity_unverified
                svc_d.set_operation_grant(_gd("bind"))
                svc_d.bind(role="codex", host="hc", session_id="sc-d", account="a", workspace=str(tmp / "nonexistent-ws"),
                           host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc-d"))
                svc_d.set_operation_grant(_gd("create_task"))
                t_bad_phys = svc_d.create_task(
                    title="unverifiable-physical-ws",
                    plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
                )["task"]["task_id"]
                svc_d.set_operation_grant(_gd("dispatch", task_id=t_bad_phys))
                bad_phys_res = svc_d.dispatch(task_id=t_bad_phys, roles=["codex"])
                self.assertFalse(bad_phys_res["ok"], bad_phys_res)
                self.assertEqual(bad_phys_res["outcomes"][0]["code"], "workspace_physical_identity_unverified")
                # 全被门禁拒绝（0 attempt）时，任务状态严格保持原 open，不得污染为 dispatched
                self.assertEqual(svc_d.task(t_bad_phys)["status"], "open")
                with closing(_ro_sqlite(st_d / "real" / "hub.sqlite3")) as conn:
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM attempts WHERE task_id=?", (t_bad_phys,)).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM events WHERE type='task.dispatched' AND task_id=?", (t_bad_phys,)).fetchone()[0],
                        0,
                    )

                # 2) 公开 dispatch 核验同任务两分支（codex 在 anc_link/sub vs antigravity 在改向前/后 4 类冲突与独立目录正例）
                svc_d.set_operation_grant(_gd("cancel_request", task_id=t_bad_phys))
                svc_d.cancel_request(task_id=t_bad_phys, reason="cleanup")
                svc_d.set_operation_grant(_gd("cancel_confirm", task_id=t_bad_phys))
                svc_d.cancel_confirm(task_id=t_bad_phys, reason="cleanup")

                _rm_junction(anc_link)
                _mk_junction(anc_link, dir_old)
                svc_d.set_operation_grant(_gd("bind"))
                svc_d.bind(role="codex", host="hc", session_id="sc-d2", account="a", workspace=str(anc_link / "sub"),
                           host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc-d2"))
                svc_d.set_operation_grant(_gd("bind"))
                svc_d.bind(role="antigravity", host="hag", session_id="sag-d2", account="a", workspace=str(dir_old / "sub"),
                           host_version="1", harness="antigravity", transport="antigravity-wake",
                           verified=True, evidence=_ev("hag", "sag-d2"))
                svc_d.set_operation_grant(_gd("create_task"))
                t_disp = svc_d.create_task(
                    title="same-task-dispatch-physical-lock",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "antigravity", "harness": "antigravity", "session": "antigravity", "write_scope": "scope:branch"},
                    ],
                )["task"]["task_id"]

                # codex 经公开 dispatch 在 anc_link/sub 获写权并冻结 dir_old/sub 物理标识
                svc_d.set_operation_grant(_gd("dispatch", task_id=t_disp))
                self.assertTrue(svc_d.dispatch(task_id=t_disp, roles=["codex"])["ok"])
                _rm_junction(anc_link)
                _mk_junction(anc_link, dir_new)

                dispatch_denials: list[dict[str, Any]] = []
                blocked_sender_calls = {"n": 0}
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
                     patch("trisession.antigravity_wakes.default_sender", side_effect=lambda *a, **kw: (blocked_sender_calls.__setitem__("n", blocked_sender_calls["n"] + 1) or (0, "should-not-run"))):
                    for case_name, target_ws in (
                        ("original_physical_dir", dir_old / "sub"),
                        ("redirected_new_dir", dir_new / "sub"),
                        ("junction_path_after_redirect", anc_link / "sub"),
                        ("broken_junction_unknown", broken_link / "sub"),
                    ):
                        svc_d.set_operation_grant(_gd("bind"))
                        svc_d.bind(
                            role="antigravity", host="hag", session_id=f"sag-{case_name}", account="a",
                            workspace=str(target_ws), host_version="1", harness="antigravity",
                            transport="antigravity-wake", verified=True, evidence=_ev("hag", f"sag-{case_name}"),
                        )
                        _confirm_latest(svc_d, st_d, _gd, t_disp)
                        svc_d.set_operation_grant(_gd("dispatch", task_id=t_disp))
                        disp_blk = svc_d.dispatch(task_id=t_disp, roles=["antigravity"])
                        self.assertFalse(disp_blk["ok"], disp_blk)
                        disp_code = disp_blk["outcomes"][0]["code"]
                        self.assertIn(
                            disp_code,
                            ("stop_unconfirmed", "workspace_overlap", "unconfirmed_write_lock", "workspace_physical_identity_unverified"),
                            f"unexpected dispatch code for {case_name}: {disp_code}",
                        )
                        dispatch_denials.append({"case": case_name, "code": disp_code})
                self.assertEqual(blocked_sender_calls["n"], 0)
                self.assertEqual(len(dispatch_denials), 4)
                with closing(_ro_sqlite(st_d / "real" / "hub.sqlite3")) as conn:
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM attempts WHERE task_id=? AND role='antigravity'", (t_disp,)).fetchone()[0],
                        0,
                    )

                # 恢复 anc_link -> dir_old 后，独立目录 dir_indep/sub 经公开 dispatch 合法授权恰好 1 次
                _rm_junction(anc_link)
                _mk_junction(anc_link, dir_old)
                svc_d.set_operation_grant(_gd("bind"))
                svc_d.bind(
                    role="antigravity", host="hag", session_id="sag-indep", account="a",
                    workspace=str(dir_indep / "sub"), host_version="1", harness="antigravity",
                    transport="antigravity-wake", verified=True, evidence=_ev("hag", "sag-indep"),
                )
                _confirm_latest(svc_d, st_d, _gd, t_disp)
                svc_d.set_operation_grant(_gd("dispatch", task_id=t_disp))
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
                     patch("trisession.antigravity_wakes.default_sender", return_value=(0, "ok-indep")):
                    disp_ok = svc_d.dispatch(task_id=t_disp, roles=["antigravity"])
                self.assertTrue(disp_ok["ok"], disp_ok)
                with closing(_ro_sqlite(st_d / "real" / "hub.sqlite3")) as conn:
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM attempts WHERE task_id=? AND role='antigravity'", (t_disp,)).fetchone()[0],
                        1,
                    )

                _write_r6_evidence("r6-p0-3-same-task-physical-lock-public-entry", {
                    "item": "R6-P0-3",
                    "publicClaimDenials": claim_denials,
                    "publicClaimSamePhysicalAfterRestoreDenied": same_phys_blk.exception.code,
                    "publicClaimIndependentOkCount": 1,
                    "publicDispatchDenials": dispatch_denials,
                    "publicDispatchIndependentOkCount": 1,
                    "unverifiedPhysicalIdentityDenied": bad_phys_res["outcomes"][0]["code"],
                    "conflictWriteGrantDelta": 0,
                })
            finally:
                _rm_junction(anc_link)
                _rm_junction(broken_link)

    # =========================================================================
    # P1-1 / P1-2 / P1-3: ledger_meta 零写入、cancel_stop 动作不冲突、命名管道收紧
    # =========================================================================
    def test_r6_p1_metadata_zero_write_cancel_stop_and_pipe_hardening(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r6-p1-") as raw:
            tmp = Path(raw)

            # --- P1-1: 未授权首次登记拒绝前 ledger_meta 行数严格 0 -> 0 ---
            st1 = tmp / "st-p1-1"
            cfg1 = tmp / "cfg-p1-1"
            admin_sid = "S-1-5-21-5000-6000-7000-500"
            op_tok = AdminTokenContext("S-1-5-21-5000-6000-7000-1001", False, False, "Medium", "isolated_op")
            sec1 = "r6-p1-secret"
            acc_fp = _sha256_text("r6-p1-acceptor")
            _write_deployment(
                cfg1, deployment_id="DEP-R6-P1-1", ledger_id="LEDGER-R6-P1-1",
                state_root=st1, admin_sids=[admin_sid], issuer_id="r6-p1-issuer",
                issuer_secret=sec1, allowed_material_fps=[acc_fp],
                stop_observer={"host": "hc", "type": "host_bridge_observer"},
            )
            svc1 = Service(
                st1, build_registry(st1 / "real", cfg1, mode="native"),
                source="real",
                trusted_config_owners=[read_current_process_token().user_sid],
            )
            with closing(_ro_sqlite(st1 / "real" / "hub.sqlite3")) as conn:
                meta_before = conn.execute("SELECT count(*) FROM ledger_meta").fetchone()[0]
                roots_before = conn.execute("SELECT count(*) FROM acceptor_trust_root").fetchone()[0]
                events_before = conn.execute("SELECT count(*) FROM events").fetchone()[0]
            self.assertEqual((meta_before, roots_before, events_before), (0, 0, 0))
            with self.assertRaises(DomainError) as p11_err:
                svc1.enroll_acceptor_trust_root(
                    token_sha256=acc_fp, issuer_id="r6-p1-issuer",
                    deployment_id="DEP-R6-P1-1", ledger_instance_id="LEDGER-R6-P1-1",
                    request_id="req-p11-unauth",
                    caller_token=op_tok,
                )
            self.assertEqual(p11_err.exception.code, "admin_elevation_required")
            with closing(_ro_sqlite(st1 / "real" / "hub.sqlite3")) as conn:
                meta_after = conn.execute("SELECT count(*) FROM ledger_meta").fetchone()[0]
                roots_after = conn.execute("SELECT count(*) FROM acceptor_trust_root").fetchone()[0]
                events_after = conn.execute("SELECT count(*) FROM events").fetchone()[0]
            self.assertEqual((meta_after, roots_after, events_after), (0, 0, 0))

            # --- P1-2: 合法 cancel_stop 不触发二次 stop_confirm 鉴权冲突且维持隔离 ---
            ws2 = tmp / "ws-p1-2"
            ws2.mkdir(parents=True, exist_ok=True)
            def _g1(action: str, task_id: str = "") -> dict[str, Any]:
                _, lg = svc1._read_live_control_state()
                br = svc1.binding("codex") or {}
                return sign_operation_grant(
                    secret=sec1, issuer_id="r6-p1-issuer", role="codex", action=action,
                    ledger_id="LEDGER-R6-P1-1", control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                    task_id=task_id,
                )

            svc1.set_operation_grant(_g1("bind"))
            svc1.bind(role="codex", host="hc", session_id="sc-p12", account="a", workspace=str(ws2),
                      host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc-p12"))
            svc1.set_operation_grant(_g1("create_task"))
            t_p12 = svc1.create_task(
                title="p1-2-cancel-stop",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            svc1.set_operation_grant(_g1("dispatch", task_id=t_p12))
            svc1.dispatch(task_id=t_p12, roles=["codex"])
            svc1.set_operation_grant(_g1("cancel_request", task_id=t_p12))
            svc1.cancel_request(task_id=t_p12, reason="p1-2-test")

            # a) 拿 stop_confirm grant 调 cancel_stop 仍被拒 operation_grant_action_mismatch
            svc1.set_operation_grant(_g1("stop_confirm", task_id=t_p12))
            with self.assertRaises(DomainError) as iso_err:
                svc1.cancel_stop(task_id=t_p12, role="codex", attempt_no=1, evidence="plain", children_stopped=True)
            self.assertEqual(iso_err.exception.code, "operation_grant_action_mismatch")

            # b) 合法 cancel_stop grant 无签名读回 -> 进入停写证据门禁抛出 stop_unverified 且保锁（不报 action mismatch）
            svc1.set_operation_grant(_g1("cancel_stop", task_id=t_p12))
            with self.assertRaises(DomainError) as unv_err:
                svc1.cancel_stop(
                    task_id=t_p12, role="codex", attempt_no=1,
                    evidence="plain-untrusted-string", children_stopped=True, children_evidence="ok",
                )
            self.assertEqual(unv_err.exception.code, "stop_unverified")
            self.assertEqual(svc1.attempt(t_p12, "codex", 1)["write_state"], "writing")

            p12_gen = str(svc1.attempt(t_p12, "codex", 1)["binding_generation"])
            wrong_source = _signed_stop_evidence(
                sec1, task_id=t_p12, role="codex", attempt_no=1, session_id="sc-p12", host="hc",
                binding_gen=p12_gen, ledger_id="LEDGER-R6-P1-1", issuer_id="r6-p1-issuer",
                observer_type="host_process_observer",
            )
            svc1.set_operation_grant(_g1("cancel_stop", task_id=t_p12))
            with patch.object(svc1.adapters, "stop", return_value={"state": "confirmed", "evidence": wrong_source}):
                with self.assertRaises(DomainError) as wrong_source_error:
                    svc1.cancel_stop(task_id=t_p12, role="codex", attempt_no=1,
                                     evidence="observer-readback", children_stopped=True, children_evidence="children-ok")
            self.assertEqual(wrong_source_error.exception.code, "stop_evidence_invalid")
            self.assertIn("冻结宿主或来源类型不匹配", wrong_source_error.exception.message)
            self.assertEqual(svc1.attempt(t_p12, "codex", 1)["write_state"], "writing")

            # 完整的合法范围签名读回夹具允许取消尝试解除写锁。
            good_ev = _signed_stop_evidence(
                sec1, task_id=t_p12, role="codex", attempt_no=1, session_id="sc-p12", host="hc",
                binding_gen=p12_gen, ledger_id="LEDGER-R6-P1-1", issuer_id="r6-p1-issuer",
            )
            svc1.set_operation_grant(_g1("cancel_stop", task_id=t_p12))
            with patch.object(svc1.adapters, "stop", return_value={"state": "confirmed", "evidence": good_ev}):
                verified_res = svc1.cancel_stop(
                    task_id=t_p12, role="codex", attempt_no=1,
                    evidence="observer-readback",
                    children_stopped=True, children_evidence="children-ok",
                )
            self.assertTrue(verified_res["ok"], verified_res)
            self.assertEqual(svc1.attempt(t_p12, "codex", 1)["write_state"], "stopped")

            # --- P1-3: 管道客户端最小掩码 0x0012018B、首实例失败中止、CLI 移除 --sddl ---
            cur_tok = read_current_process_token()
            client_sid = "S-1-5-21-5000-6000-7000-1001"
            pipe_p13 = rf"\\.\pipe\teamup-r6-p13-{uuid.uuid4().hex[:10]}"
            large_text = "x" * 70_000
            s1 = AdminPipeServer(
                pipe_p13,
                lambda req, tok: {"ok": True, "body": large_text if req.get("op") == "ping_large" else ""},
                allowed_sids=[cur_tok.user_sid, client_sid],
                owner_sid=cur_tok.user_sid,
            )
            self.assertIn(f"(A;;{PIPE_CLIENT_MIN_ACCESS_MASK};;;{client_sid})", s1.sddl)
            self.assertNotIn(f"(A;;GRGW;;;{client_sid})", s1.sddl)
            self.assertNotIn(f"(A;;GW;;;{client_sid})", s1.sddl)
            self.assertNotIn(f"(A;;GA;;;{client_sid})", s1.sddl)
            s1.start()
            first_instance_denied = False
            first_instance_msg = ""
            try:
                # 正常最小权限客户端调用成功
                ping_ok = call_admin_pipe(pipe_p13, {"op": "ping"})
                self.assertTrue(ping_ok["ok"])
                large_reply = call_admin_pipe(pipe_p13, {"op": "ping_large"})
                self.assertEqual(large_reply["body"], large_text)
                # 同名管道启动第二个服务端 -> 必须因 FILE_FLAG_FIRST_PIPE_INSTANCE 立即抛 PermissionError 中止
                s2 = AdminPipeServer(
                    pipe_p13,
                    lambda req, tok: {"ok": False},
                    allowed_sids=[cur_tok.user_sid],
                    owner_sid=cur_tok.user_sid,
                )
                with self.assertRaises(PermissionError) as dup_err:
                    s2.start()
                first_instance_denied = True
                first_instance_msg = str(dup_err.exception)
                self.assertIn("FILE_FLAG_FIRST_PIPE_INSTANCE", first_instance_msg)
            finally:
                s1.stop()

            # CLI admin-pipe-serve 不再接受 --sddl 参数
            import io
            from contextlib import redirect_stderr
            parser = build_parser()
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as sddl_exit:
                    parser.parse_args(["admin-pipe-serve", "--pipe-name", pipe_p13, "--sddl", "D:(A;;GA;;;WD)"])
            self.assertEqual(sddl_exit.exception.code, 2)

            _write_r6_evidence("r6-p1-metadata-cancelstop-and-pipe-hardening", {
                "items": ["R6-P1-1", "R6-P1-2", "R6-P1-3"],
                "p1_1_ledgerMetaBefore": meta_before,
                "p1_1_ledgerMetaAfter": meta_after,
                "p1_1_unauthEnrollCode": p11_err.exception.code,
                "p1_2_crossActionDenied": iso_err.exception.code,
                "p1_2_unverifiedCancelStopCode": unv_err.exception.code,
                "p1_2_lockPreservedOnUnverified": True,
                "p1_2_verifiedCancelStopOk": True,
                "p1_3_clientMask": PIPE_CLIENT_MIN_ACCESS_MASK,
                "p1_3_hasGrgwForClient": False,
                "p1_3_pipeLargeReplyChars": len(large_reply["body"]),
                "p1_3_firstPipeInstanceConflictAborted": first_instance_denied,
                "p1_3_cliSddlFlagRemovedExitCode": sddl_exit.exception.code,
            })


if __name__ == "__main__":
    unittest.main()
