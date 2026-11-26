"""Team up v2.4 第四轮四项返修全覆盖专项验收与同批 runId 原始证据生成套件。

覆盖四项必改与定量验收标准：
1. 停写保锁与公开恢复（同账本 + 跨命名空间 2/2、终验/取消公开恢复 2/2 + 历史迁移夹具、
   无效证据 >=5/5、同步屏障并发 + 存储失败、只读 SQLite 核验）
2. 重绑后的独占目录（原反例/被派重绑/旧代次 3/3、Windows 大小写/尾分隔符/父子/mklink /J 3/3、
   并发屏障 + 不重叠正向 + 安全重绑 0 泄露）
3. 主控、Codex 终验与原会话身份（初始化/迁移/切权 >=4/4、双主控独立终验信任根分权 >=3 类拒绝 +
   各 1 次合法终验、会话绑定与逐调用证明 >=9/9 拒绝 + 同步屏障撤销竞争 + 新代次 3/3）
4. v2.4 状态投影、证据漂移与草稿归属（经 window\\run_teamup.cmd 启动同包代理 + BoardApp + Edge CDP：
   端到端 4 阶段 <=5s + 暂停 + 旧回执重放、工件/顶层/嵌套证据 3/3 漂移 + 未变对照 + 重启刷新复查、
   草稿无待办→首条→清空 2/2 + 刷新 + 切任务/切来源 0 串单、首次断连 0 卡 + 7 卡断连/恢复 <=5s、
   420px/DPR2 7/7 无溢出、只读 405 与脱敏检查）
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

CAND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CAND / "src"))
sys.path.insert(0, str(CAND / "tests"))
sys.path.insert(0, str(CAND / "window"))

from setup_case import BINDINGS, binding_payload, confirm_attempt_stop  # noqa: E402
from trisession.adapters import build_registry  # noqa: E402
from trisession.board import BoardApp, _Handler  # noqa: E402
from trisession.core import DomainError, Service
from trisession.admin_auth import get_current_windows_token_identity as _r4_cur_tok  # noqa: E402
from trisession.mcp_server import ToolServer  # noqa: E402
from host_proof_fixture import (
    handle_fixture_message as handle_message,
    register_fixture_connection, stub_descriptor_acl, write_fixture_descriptor,
)
import window_timing  # noqa: E402


def _now_iso(delta_sec: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_sec)).isoformat()


def _ev(host: str, sid: str) -> dict[str, str]:
    return {
        "method": "r4-closure-fixture",
        "checked_at": _now_iso(),
        "host_version": "1.0",
        "host": host,
        "session_id": sid,
    }


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _closure_evidence_dir() -> Path | None:
    """在统一验收（run_unified_acceptance.py）同批 runId 下定位工作区 evidence/r4-closure 目录。"""
    run_id = os.environ.get("TRISESSION_RUN_ID", "").strip()
    temp_dir = os.environ.get("TEMP", "").strip()
    if not run_id or not temp_dir:
        return None
    ev_root = Path(temp_dir).resolve().parent / "evidence"
    if not ev_root.is_dir():
        return None
    out = ev_root / "r4-closure"
    out.mkdir(parents=True, exist_ok=True)
    return out


def _write_closure_record(name: str, payload: dict) -> None:
    out_dir = _closure_evidence_dir()
    if out_dir is None:
        return
    record = dict(payload)
    record["runId"] = os.environ.get("TRISESSION_RUN_ID", "")
    record["recordedAt"] = _now_iso()
    (out_dir / f"{name}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _ro_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _write_proof(
    db_path: Path,
    conv_digest: str,
    tool_name: str,
    arguments: dict,
    *,
    nonce: str,
    connection_id: str,
    binding_generation: str,
    task_id: str = "",
    attempt_no: int = 0,
    issued_offset: float = -1.0,
    expires_offset: float = 60.0,
) -> None:
    canon = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    args_sha = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    now = time.time()
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS proofs ("
            "nonce TEXT PRIMARY KEY, conv_digest TEXT NOT NULL, tool_name TEXT NOT NULL, "
            "args_sha TEXT NOT NULL, issued_at REAL NOT NULL, expires_at REAL NOT NULL, "
            "used INTEGER NOT NULL DEFAULT 0, used_at REAL, connection_id TEXT NOT NULL DEFAULT '', "
            "binding_generation TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '', "
            "attempt_no INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO proofs (nonce, conv_digest, tool_name, args_sha, issued_at, expires_at, "
            "used, connection_id, binding_generation, task_id, attempt_no) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (
                nonce, conv_digest, tool_name, args_sha,
                now + issued_offset, now + expires_offset,
                connection_id, binding_generation, task_id, attempt_no,
            ),
        )
        conn.commit()


class _LoopServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _http_json(url: str, *, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            body = {"raw": raw}
        return err.code, body


def _start_teamup_cmd(board_port: int, task_id: str, proxy_port: int, token: str, log_path: Path) -> subprocess.Popen:
    argv = [
        "cmd.exe", "/d", "/c", r"window\run_teamup.cmd",
        "--board-url", f"http://127.0.0.1:{board_port}",
        "--port", str(proxy_port),
    ]
    if task_id:
        argv += ["--task", task_id]
    env = dict(os.environ, TRISESSION_BOARD_TOKEN=token)
    with log_path.open("ab") as log_f:
        proc = subprocess.Popen(
            argv, cwd=CAND, env=env, stdout=log_f, stderr=log_f,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"run_teamup.cmd exited early with {proc.returncode}")
        try:
            code, _ = _http_json(f"http://127.0.0.1:{proxy_port}/api/board/snapshot")
            if code in (200, 503):
                return proc
        except OSError:
            time.sleep(0.1)
    window_timing.stop_window(proc)
    raise RuntimeError("run_teamup.cmd proxy did not start listening")


class TeamupR4ClosureTest(unittest.TestCase):
    # =========================================================================
    # 1. 停写保锁与公开恢复
    # =========================================================================
    def test_r4_item1_stop_write_lock_and_public_recovery(self) -> None:
        record: dict = {"item": "item1_stop_write_lock_and_public_recovery", "cases": {}}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            root = tmp / "state"
            cfg = tmp / "config"
            ws = tmp / "ws-shared"
            ws.mkdir(parents=True)
            cfg.mkdir(parents=True)

            # --- 1A. 同账本（隔离受控部署）终验后未确认停写保锁 + 真实模式 SelfAdapter 拒绝 + 公开补记恢复 ---
            from trisession.admin_auth import AdminTokenContext, sign_operation_grant
            import hmac as _hmac

            r4_admin_sid = "S-1-5-21-4040-5050-6060-500"
            r4_admin_tok = AdminTokenContext(
                user_sid=r4_admin_sid, elevated=True, is_admin=True,
                integrity_level="High", source="r4_isolated_fixture",
            )
            r4_iss_sec = "r4-item1-issuer-secret"
            r4_tok_plain = "r4-item1-codex-secret"
            r4_tok_sha = hashlib.sha256(r4_tok_plain.encode("utf-8")).hexdigest()
            r4_lid = "LEDGER-R4-ITEM1"
            from trisession.admin_auth import get_current_windows_token_identity as _cur_tok_r4
            r4_svc_sid = _cur_tok_r4().user_sid or r4_admin_sid
            cfg_1a = tmp / "config-1a"
            cfg_1a.mkdir(parents=True)
            (cfg_1a / "deployment.json").write_text(json.dumps({
                "deployment_id": "DEP-R4-ITEM1",
                "ledger_instance_id": r4_lid,
                "state_root": str(root),
                "service_sid": r4_svc_sid,
                "allowed_admin_sids": [r4_admin_sid],
                "trusted_issuers": {
                    "r4-issuer": {
                        "fingerprint_sha256": hashlib.sha256(r4_iss_sec.encode("utf-8")).hexdigest(),
                        "key_material": r4_iss_sec,
                        "allowed_roles": ["codex", "antigravity", "stop_observer"],
                        "stop_observer": {"host": "h-codex", "type": "host_bridge_observer"},
                    }
                },
                "allowed_material_fingerprints": [r4_tok_sha],
            }), encoding="utf-8")

            def _grant(svc_obj: Service, action: str, role: str = "codex", task_id_g: str = "", root_gen: int = 0) -> dict:
                live_r, live_g = svc_obj._read_live_control_state()
                b_row = svc_obj.binding(role) or {}
                mat_sha = str((svc_obj.acceptor_trust_root() or {}).get("token_sha256") or "") if action == "accept_task" else ""
                sess_dig = (
                    Service.codex_session_digest(str(b_row.get("host") or ""), str(b_row.get("session_id") or ""))
                    if action == "accept_task" and b_row else ""
                )
                return sign_operation_grant(
                    secret=r4_iss_sec, issuer_id="r4-issuer", role=role, action=action,
                    ledger_id=r4_lid, deployment_id="DEP-R4-ITEM1", control_generation=live_g,
                    binding_generation=str(b_row.get("generation") or "0"),
                    task_id=task_id_g, root_generation=root_gen, material_sha256=mat_sha,
                    session_digest=sess_dig,
                )

            svc_real = Service(root, build_registry(root / "real", cfg_1a, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
            svc_real.set_operation_grant(_grant(svc_real, "bind"))
            svc_real.bind(
                role="codex", host="h-codex", session_id="s-codex-r1", account="acct",
                workspace=str(ws), host_version="1.0", harness="codex", transport="self",
                verified=True, evidence=_ev("h-codex", "s-codex-r1"),
            )
            svc_real.enroll_acceptor_trust_root(
                token_sha256=r4_tok_sha, issuer_id="r4-issuer",
                deployment_id="DEP-R4-ITEM1", ledger_instance_id=r4_lid,
                request_id="REQ-R4-ITEM1", caller_token=r4_admin_tok,
            )
            svc_real.set_operation_grant(_grant(svc_real, "create_task"))
            t_real = svc_real.create_task(
                title="real-same-ledger-lock",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            svc_real.set_operation_grant(_grant(svc_real, "dispatch", task_id_g=t_real))
            svc_real.dispatch(task_id=t_real, roles=["codex"])
            ev_f = ws / "ev1.log"
            ev_f.write_text("ok-real", encoding="utf-8")
            art_f = ws / "art1.md"
            art_f.write_text("art-real", encoding="utf-8")
            hb = svc_real.handback(
                task_id=t_real, role="codex", attempt_no=1, handback_state="final",
                summary="done", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_f), "sha256": _sha256_file(ev_f)}],
                artifacts=[{"id": "art1", "name": "art1.md", "path": str(art_f),
                            "sha256": _sha256_file(art_f)}],
                run_no=1, authorized_roots=[str(ws)], actor="codex",
            )["receipt"]
            svc_real.set_operation_grant(_grant(svc_real, "review", task_id_g=t_real))
            svc_real.review(task_id=t_real, role="codex", decision="accept",
                            attempt_no=1, handback_id=hb["receipt_id"], actor="codex")
            acc = svc_real.accept_task(
                task_id=t_real, actor="codex", acceptor_token=r4_tok_plain,
                acceptor_grant=_grant(svc_real, "accept_task", task_id_g=t_real, root_gen=1),
            )
            self.assertTrue(acc["applied"])

            # 终验后仍为 handed_back/writing -> 同账本建单/换绑/重开/轮询/迟到交回全保锁
            svc_real.set_operation_grant(_grant(svc_real, "create_task"))
            with self.assertRaises(DomainError) as same_create:
                svc_real.create_task(title="same-ledger-blocked")
            self.assertEqual(same_create.exception.code, "unconfirmed_write_lock")
            # 重开账本后仍保锁
            svc_real_reopen = Service(root, build_registry(root / "real", cfg_1a, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "create_task"))
            with self.assertRaises(DomainError) as reopen_create:
                svc_real_reopen.create_task(title="reopen-blocked")
            self.assertEqual(reopen_create.exception.code, "unconfirmed_write_lock")
            # 轮询与迟到交回均不能隐式清锁或新增写权
            with self.assertRaises(DomainError):
                svc_real_reopen.handback(
                    task_id=t_real, role="codex", attempt_no=1, handback_state="final",
                    summary="late", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(ev_f), "sha256": _sha256_file(ev_f)}],
                    run_no=2, authorized_roots=[str(ws)], actor="codex",
                )
            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                tasks_before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
                accept_events_before = conn.execute(
                    "SELECT count(*) FROM events WHERE task_id=? AND type='task.accepted'", (t_real,)
                ).fetchone()[0]
                hb_count_before = conn.execute(
                    "SELECT count(*) FROM receipts WHERE task_id=? AND kind='handback' AND state='accepted'",
                    (t_real,),
                ).fetchone()[0]
                att_before = dict(conn.execute(
                    "SELECT state, write_state, stop_state, binding_generation FROM attempts WHERE task_id=? AND role='codex'",
                    (t_real,),
                ).fetchone())
            self.assertEqual(tasks_before, 1)
            self.assertEqual(att_before["state"], "handed_back")
            self.assertEqual(att_before["write_state"], "writing")

            # R5：真实模式下本地 SelfAdapter 不得自证停写，必须拒绝并保留旧写锁
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "stop_confirm", task_id_g=t_real))
            with self.assertRaises(DomainError) as real_self_stop_denied:
                svc_real_reopen.stop_confirm(
                    task_id=t_real, role="codex", attempt_no=1,
                    evidence="local-self-denied", children_stopped=True,
                    children_evidence="local-self-child", actor="codex",
                )
            self.assertEqual(real_self_stop_denied.exception.code, "stop_unverified")

            # 注入经受控部署签名的独立可信观察者读回 -> 公开入口补记终验后停写确认 + 重放幂等 0 增量
            def _signed_real_stop(_env: dict) -> dict:
                t0 = datetime.now(timezone.utc) + timedelta(seconds=2)
                t1 = t0 + timedelta(seconds=1)
                t2 = t1 + timedelta(seconds=1)
                sc = {"taskId": t_real, "role": "codex", "attemptId": "1",
                      "host": "h-codex", "sessionId": "s-codex-r1"}
                pwe_obj = {
                    "eventId": "OBS-R-1", "checkedAt": t2.isoformat(),
                    "pendingWrites": 0, **sc,
                }
                ch_list = [{"id": "sub-1", "eventId": "OBS-CH-1", **sc, "stoppedAt": t1.isoformat()}]
                obs_payload = json.dumps({
                    "taskId": t_real, "role": "codex", "attemptId": "1",
                    "host": "h-codex", "sessionId": "s-codex-r1",
                    "bindingGeneration": "1",
                    "hostEventId": "OBS-H-1", "stoppedAt": t0.isoformat(),
                    "childrenEventId": "OBS-C-1", "childrenStoppedAt": t1.isoformat(),
                    "pendingWritesEvidence": pwe_obj,
                    "expectedSubtaskIds": ["sub-1"],
                    "children": ch_list,
                    "ledgerInstanceId": r4_lid,
                    "observerType": "host_bridge_observer",
                    "observerIssuerId": "r4-issuer",
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                sig = _hmac.new(r4_iss_sec.encode("utf-8"), obs_payload.encode("utf-8"), hashlib.sha256).hexdigest()
                return {
                    "state": "confirmed",
                    "detail": "signed host_bridge_observer readback",
                    "evidence": {
                        "hostEventId": "OBS-H-1", "stoppedAt": t0.isoformat(), **sc,
                        "bindingGeneration": "1",
                        "observerType": "host_bridge_observer",
                        "observerIssuerId": "r4-issuer",
                        "observerSignature": sig,
                        "childrenEventId": "OBS-C-1", "childrenStoppedAt": t1.isoformat(),
                        "pendingWritesEvidence": pwe_obj,
                        "expectedSubtaskIds": ["sub-1"],
                        "children": ch_list,
                    },
                }

            svc_real_reopen.adapters._get("codex", "codex").stop = _signed_real_stop
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "stop_confirm", task_id_g=t_real))
            rec1 = svc_real_reopen.stop_confirm(
                task_id=t_real, role="codex", attempt_no=1,
                evidence="terminal-accepted-stop", children_stopped=True,
                children_evidence="terminal-accepted-child-stop", actor="codex",
            )
            self.assertTrue(rec1["ok"] and rec1["applied"] and not rec1["duplicate"])
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "stop_confirm", task_id_g=t_real))
            rec1_dup = svc_real_reopen.stop_confirm(
                task_id=t_real, role="codex", attempt_no=1,
                evidence="terminal-accepted-stop", children_stopped=True,
                children_evidence="terminal-accepted-child-stop", actor="codex",
            )
            self.assertTrue(rec1_dup["ok"] and rec1_dup["duplicate"] and not rec1_dup["applied"])
            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                stop_rcps = conn.execute(
                    "SELECT count(*) FROM receipts WHERE task_id=? AND kind='stop_confirm'", (t_real,)
                ).fetchone()[0]
                t_row = dict(conn.execute("SELECT status, acceptance_state FROM tasks WHERE task_id=?", (t_real,)).fetchone())
                acc_events_after = conn.execute(
                    "SELECT count(*) FROM events WHERE task_id=? AND type='task.accepted'", (t_real,)
                ).fetchone()[0]
                hb_count_after = conn.execute(
                    "SELECT count(*) FROM receipts WHERE task_id=? AND kind='handback' AND state='accepted'",
                    (t_real,),
                ).fetchone()[0]
            self.assertEqual(stop_rcps, 1)
            self.assertEqual(t_row, {"status": "accepted", "acceptance_state": "accepted"})
            self.assertEqual(acc_events_after, accept_events_before)
            self.assertEqual(hb_count_after, hb_count_before)
            # 解锁后同一范围合法新授权恰好 1 次，重放增量 0
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "create_task"))
            t_after = svc_real_reopen.create_task(
                title="after-terminal-stop",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "dispatch", task_id_g=t_after))
            d_once = svc_real_reopen.dispatch(task_id=t_after, roles=["codex"])
            svc_real_reopen.set_operation_grant(_grant(svc_real_reopen, "dispatch", task_id_g=t_after))
            d_rep = svc_real_reopen.dispatch(task_id=t_after, roles=["codex"])
            self.assertTrue(d_once["ok"])
            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                after_attempts = conn.execute(
                    "SELECT count(*) FROM attempts WHERE task_id=? AND role='codex'", (t_after,)
                ).fetchone()[0]
            self.assertEqual(after_attempts, 1)

            record["cases"]["sameLedgerAcceptedLockAndRecovery"] = {
                "blockedCodes": [same_create.exception.code, reopen_create.exception.code],
                "before": att_before,
                "stopReceiptsAfterReplay": stop_rcps,
                "taskStatusPreserved": t_row,
                "acceptEventsPreserved": acc_events_after,
                "postUnlockNewTask": t_after,
            }

            # --- 1B. 跨命名空间（synthetic -> real）终验保锁 + 历史旧版 cancelled 迁移夹具公开恢复 ---
            root2 = tmp / "state2"
            ws2 = tmp / "ws-cross"
            ws2.mkdir()
            svc_syn = Service(root2, build_registry(root2 / "synthetic", cfg, mode="synthetic"), source="synthetic")
            svc_syn.bind(
                role="codex", host="hc", session_id="sc", account="a", workspace=str(ws2),
                host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"),
            )
            svc_syn.bind(
                role="dsh", host="hd", session_id="sd", account="a", workspace=str(ws2),
                host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("hd", "sd"),
            )
            t_syn = svc_syn.create_task(
                title="cross-ns-accepted",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            ev2 = ws2 / "ev2.log"
            ev2.write_text("ev2", encoding="utf-8")
            svc_syn.dispatch(task_id=t_syn, roles=["codex"])
            hbc = svc_syn.handback(
                task_id=t_syn, role="codex", attempt_no=1, handback_state="final",
                summary="c", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev2), "sha256": _sha256_file(ev2)}],
                run_no=1, authorized_roots=[str(ws2)], actor="codex",
            )["receipt"]
            svc_syn.review(task_id=t_syn, role="codex", decision="accept", attempt_no=1, handback_id=hbc["receipt_id"])
            ep_dsh = {"endpointId": "dsh", "sessionKey": "dsh", "host": "hd",
                      "workspace": str(ws2), "sessionId": "sd", "roots": [str(ws2)]}
            clm = svc_syn.claim_mcp_task(endpoint=ep_dsh, task_id=t_syn)
            sub = svc_syn.submit_mcp_result(
                endpoint=ep_dsh, task_id=t_syn, claim_receipt_id=clm["claimReceiptId"],
                summary="d", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev2), "sha256": _sha256_file(ev2)}], run_no=1,
            )
            svc_syn.review(task_id=t_syn, role="dsh", decision="accept", attempt_no=1,
                           handback_id=sub["receipt"]["receipt_id"])
            svc_syn.accept_task(task_id=t_syn)

            # 跨命名空间 real 建单必须被阻断（0 新写权、0 新发送）
            from trisession.admin_auth import sign_operation_grant as _sign_g
            cfg_r2 = tmp / "cfg-real2"
            cfg_r2.mkdir(parents=True, exist_ok=True)
            sec_r2 = "r4-item1-r2-secret"
            lid_r2 = "LEDGER-R4-ITEM1-R2"
            (cfg_r2 / "deployment.json").write_text(json.dumps({
                "deployment_id": "DEP-R4-ITEM1-R2",
                "ledger_instance_id": lid_r2,
                "state_root": str(root2),
                "service_sid": r4_svc_sid,
                "allowed_admin_sids": ["S-1-5-21-3333-4444-5555-500"],
                "trusted_issuers": {
                    "r4-item1-r2-issuer": {
                        "fingerprint_sha256": hashlib.sha256(sec_r2.encode("utf-8")).hexdigest(),
                        "key_material": sec_r2,
                        "allowed_roles": ["codex"],
                    }
                },
                "allowed_material_fingerprints": [],
            }), encoding="utf-8")
            svc_real2 = Service(root2, build_registry(root2 / "real", cfg_r2, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])

            def _gr2(action: str) -> dict:
                _, lg = svc_real2._read_live_control_state()
                br = svc_real2.binding("codex") or {}
                return _sign_g(
                    secret=sec_r2, issuer_id="r4-item1-r2-issuer", role="codex", action=action,
                    ledger_id=lid_r2, control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                )

            svc_real2.set_operation_grant(_gr2("bind"))
            svc_real2.bind(
                role="codex", host="hc-r", session_id="sc-r", account="a", workspace=str(ws2),
                host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc-r", "sc-r"),
            )
            svc_real2.set_operation_grant(_gr2("create_task"))
            with self.assertRaises(DomainError) as cross_blk:
                svc_real2.create_task(title="cross-ns-blocked")
            self.assertEqual(cross_blk.exception.code, "unconfirmed_write_lock")
            # 公开入口逐一补记停写确认后解锁
            svc_syn.adapters.synthetic("dsh").mark_stopped(t_syn, 1)
            for r_name in ("codex", "dsh"):
                res_sc = svc_syn.stop_confirm(
                    task_id=t_syn, role=r_name, attempt_no=1,
                    evidence=f"cross-stop-{r_name}", children_stopped=True,
                    children_evidence="cross-child-stop", actor="codex",
                )
                self.assertTrue(res_sc["ok"] and res_sc["applied"])
            svc_real2.set_operation_grant(_gr2("create_task"))
            self.assertTrue(svc_real2.create_task(title="cross-ns-unlocked")["ok"])

            # --- 1C. 已取消（cancelled）历史迁移夹具（旧版终态仍留 writing）保锁 + 公开补记恢复 ---
            root3 = tmp / "state3"
            ws3 = tmp / "ws-legacy-cancel"
            ws3.mkdir()
            svc_mig = Service(root3, build_registry(root3 / "synthetic", cfg, mode="synthetic"), source="synthetic")
            svc_mig.bind(
                role="codex", host="hc3", session_id="sc3", account="a", workspace=str(ws3),
                host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc3", "sc3"),
            )
            svc_mig.bind(
                role="dsh", host="hd3", session_id="sd3", account="a", workspace=str(ws3),
                host_version="1", harness="dsh", transport="synthetic", verified=True, evidence=_ev("hd3", "sd3"),
            )
            t_can = svc_mig.create_task(
                title="legacy-cancelled-writing",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            svc_mig.dispatch(task_id=t_can, roles=["dsh"])
            # 模拟旧版历史迁移记录：任务已标记 cancelled，但 dsh/a1 仍保留 write_state='writing', stop_state='unconfirmed'
            with svc_mig.store.connect() as conn:
                conn.execute("UPDATE tasks SET status='cancelled', cancel_state='cancelled' WHERE task_id=?", (t_can,))
                conn.execute(
                    "UPDATE attempts SET stop_state='unconfirmed', children_stop_state='unconfirmed', "
                    "write_state='writing' WHERE task_id=? AND role='dsh' AND attempt_no='1'",
                    (t_can,),
                )
            # 重新打开服务（触发正式迁移兼容）验证历史 cancelled+writing 仍被保锁
            svc_mig2 = Service(root3, build_registry(root3 / "synthetic", cfg, mode="synthetic"), source="synthetic")
            with self.assertRaises(DomainError) as mig_blk:
                svc_mig2.create_task(title="blocked-by-legacy-cancelled")
            self.assertEqual(mig_blk.exception.code, "unconfirmed_write_lock")
            # 公开入口补记停写确认 -> 成功、重放 0 增量、终态仍 cancelled 不反转、随后合法建单 1 次
            svc_mig2.adapters.synthetic("dsh").mark_stopped(t_can, 1)
            can_rec = svc_mig2.stop_confirm(
                task_id=t_can, role="dsh", attempt_no=1,
                evidence="legacy-cancel-stop", children_stopped=True,
                children_evidence="legacy-cancel-child", actor="codex",
            )
            can_dup = svc_mig2.stop_confirm(
                task_id=t_can, role="dsh", attempt_no=1,
                evidence="legacy-cancel-stop", children_stopped=True,
                children_evidence="legacy-cancel-child", actor="codex",
            )
            self.assertTrue(can_rec["applied"] and can_dup["duplicate"])
            self.assertEqual(svc_mig2.task(t_can)["status"], "cancelled")
            self.assertTrue(svc_mig2.create_task(title="after-legacy-cancel-stop")["ok"])

            record["cases"]["crossNamespaceAndLegacyCancelled"] = {
                "crossBlockedCode": cross_blk.exception.code,
                "legacyCancelledBlockedCode": mig_blk.exception.code,
                "legacyCancelledStatusPreserved": svc_mig2.task(t_can)["status"],
                "legacyCancelledReplayDuplicate": can_dup["duplicate"],
            }

            # --- 1D. 无效证据组 >=5/5（分别走超时暂停与主动取消，共用拒绝语义） ---
            invalid_results: list[dict] = []
            for mode_name in ("timeout", "cancel"):
                root_inv = tmp / f"state-inv-{mode_name}"
                ws_inv = tmp / f"ws-inv-{mode_name}"
                ws_inv.mkdir()
                s_inv = Service(root_inv, build_registry(root_inv / "synthetic", cfg, mode="synthetic"), source="synthetic")
                s_inv.bind(
                    role="codex", host="hc", session_id="sc", account="a", workspace=str(ws_inv),
                    host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"),
                )
                s_inv.bind(
                    role="dsh", host="hd", session_id="sd", account="a", workspace=str(ws_inv),
                    host_version="1", harness="dsh", transport="synthetic", verified=True, evidence=_ev("hd", "sd"),
                )
                t_inv = s_inv.create_task(
                    title=f"invalid-stop-{mode_name}",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                    ],
                )["task"]["task_id"]
                s_inv.dispatch(task_id=t_inv, roles=["dsh"])
                if mode_name == "timeout":
                    s_inv.timeout(task_id=t_inv, role="dsh", attempt_no=1)
                else:
                    s_inv.cancel_request(task_id=t_inv, reason="user-cancel")
                base_ts = datetime.now(timezone.utc) + timedelta(seconds=5)
                scope = {"taskId": t_inv, "role": "dsh", "attemptId": "1", "host": "hd", "sessionId": "sd"}
                valid_ev = {
                    "hostEventId": "H-1", "stoppedAt": base_ts.isoformat(), **scope,
                    "childrenEventId": "C-1", "childrenStoppedAt": (base_ts + timedelta(seconds=1)).isoformat(),
                    "pendingWritesEvidence": {
                        "eventId": "R-1", "checkedAt": (base_ts + timedelta(seconds=2)).isoformat(),
                        "pendingWrites": 0, **scope,
                    },
                    "expectedSubtaskIds": ["sub-1"],
                    "children": [{"id": "sub-1", "eventId": "CH-1", **scope,
                                  "stoppedAt": (base_ts + timedelta(seconds=1)).isoformat()}],
                    "bindingGeneration": "1",
                }
                bad_cases = [
                    ("missing_readback", {"state": "confirmed", "evidence": None}),
                    ("wrong_generation", {"state": "confirmed", "evidence": {**valid_ev, "bindingGeneration": "99"}}),
                    ("event_after_readback", {
                        "state": "confirmed",
                        "evidence": {
                            **valid_ev,
                            "pendingWritesEvidence": {
                                **valid_ev["pendingWritesEvidence"],
                                "checkedAt": (base_ts + timedelta(milliseconds=500)).isoformat(),
                            },
                        },
                    }),
                    ("missing_children_empty_list", {"state": "confirmed", "evidence": {**valid_ev, "children": []}}),
                    ("pending_writes_nonzero", {
                        "state": "confirmed",
                        "evidence": {
                            **valid_ev,
                            "pendingWritesEvidence": {**valid_ev["pendingWritesEvidence"], "pendingWrites": 1},
                        },
                    }),
                ]
                for case_name, stub_ret in bad_cases:
                    s_inv.adapters.synthetic("dsh").stop = lambda _env, _r=stub_ret: _r
                    with self.assertRaises(DomainError) as err_inv:
                        if mode_name == "timeout":
                            s_inv.stop_confirm(task_id=t_inv, role="dsh", attempt_no=1,
                                               evidence="try", children_stopped=True, children_evidence="try")
                        else:
                            s_inv.cancel_stop(task_id=t_inv, role="dsh", attempt_no=1,
                                              evidence="try", children_stopped=True, children_evidence="try")
                    att_chk = s_inv.attempt(t_inv, "dsh", 1)
                    self.assertEqual(att_chk["write_state"], "writing")
                    invalid_results.append({
                        "mode": mode_name, "case": case_name, "code": err_inv.exception.code,
                        "writeStateStillWriting": att_chk["write_state"] == "writing",
                    })
            self.assertEqual(len(invalid_results), 10)
            record["cases"]["invalidEvidenceGroup"] = {
                "count": len(invalid_results),
                "allBlocked": all(x["writeStateStillWriting"] for x in invalid_results),
                "details": invalid_results,
            }

            # --- 1E. 同步屏障并发竞争（停写确认 vs 新领取）+ 存储失败 0 新增写权 ---
            root_race = tmp / "state-race"
            ws_race = tmp / "ws-race"
            ws_race.mkdir()
            s_race = Service(root_race, build_registry(root_race / "synthetic", cfg, mode="synthetic"), source="synthetic")
            s_race.bind(
                role="codex", host="hc", session_id="sc", account="a", workspace=str(ws_race),
                host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"),
            )
            s_race.bind(
                role="dsh", host="hd", session_id="sd", account="a", workspace=str(ws_race),
                host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("hd", "sd"),
            )
            t_r1 = s_race.create_task(
                title="race-t1",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            ep_r = {"endpointId": "dsh", "sessionKey": "dsh", "host": "hd",
                    "workspace": str(ws_race), "sessionId": "sd", "roots": [str(ws_race)]}
            c1 = s_race.claim_mcp_task(endpoint=ep_r, task_id=t_r1)
            ev_r = ws_race / "evr.log"
            ev_r.write_text("evr", encoding="utf-8")
            s_race.submit_mcp_result(
                endpoint=ep_r, task_id=t_r1, claim_receipt_id=c1["claimReceiptId"],
                summary="r1", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_r), "sha256": _sha256_file(ev_r)}], run_no=1,
            )
            # 存储失败注入：stop_confirm 写入前抛异常 -> 写锁保持、新增写权 0
            s_race.adapters.synthetic("dsh").mark_stopped(t_r1, 1)
            with patch.object(s_race, "_record", side_effect=OSError("simulated disk full")):
                with self.assertRaises(OSError):
                    s_race.stop_confirm(task_id=t_r1, role="dsh", attempt_no=1,
                                        evidence="fail-io", children_stopped=True, children_evidence="fail-io")
            self.assertEqual(s_race.attempt(t_r1, "dsh", 1)["write_state"], "writing")
            with self.assertRaises(DomainError) as io_lock:
                s_race.claim_mcp_task(endpoint={**ep_r, "endpointId": "dsh-2"}, task_id=t_r1)
            self.assertEqual(io_lock.exception.code, "stop_unconfirmed")

            # 同步屏障并发竞争：线程 A 执行 stop_confirm，线程 B 并发尝试新领取 a2
            barrier = threading.Barrier(2, timeout=10)
            race_out: dict = {}

            def _do_stop() -> None:
                s_a = Service(root_race, build_registry(root_race / "synthetic", cfg, mode="synthetic"), source="synthetic")
                barrier.wait()
                race_out["stop"] = s_a.stop_confirm(
                    task_id=t_r1, role="dsh", attempt_no=1,
                    evidence="race-stop", children_stopped=True, children_evidence="race-child",
                )

            def _do_claim() -> None:
                s_b = Service(root_race, build_registry(root_race / "synthetic", cfg, mode="synthetic"), source="synthetic")
                barrier.wait()
                try:
                    race_out["claim"] = s_b.claim_mcp_task(
                        endpoint={**ep_r, "endpointId": "dsh-race-b"}, task_id=t_r1
                    )
                except DomainError as exc:
                    race_out["claim_error"] = exc.code

            th_a = threading.Thread(target=_do_stop)
            th_b = threading.Thread(target=_do_claim)
            th_a.start(); th_b.start()
            th_a.join(timeout=15); th_b.join(timeout=15)
            self.assertTrue(race_out.get("stop", {}).get("ok"))
            # 确认后同一合法领取恰好 1 次，重放增量 0
            ep_b = {**ep_r, "endpointId": "dsh-race-b"}
            if "claim" in race_out:
                c2 = race_out["claim"]
                c2_rep = s_race.claim_mcp_task(endpoint=ep_b, task_id=t_r1)
            else:
                self.assertEqual(race_out.get("claim_error"), "stop_unconfirmed")
                c2 = s_race.claim_mcp_task(endpoint=ep_b, task_id=t_r1)
                c2_rep = s_race.claim_mcp_task(endpoint=ep_b, task_id=t_r1)
            self.assertEqual(c2["attempt"], 2)
            self.assertTrue(c2_rep["duplicate"])
            with closing(_ro_sqlite(root_race / "synthetic" / "hub.sqlite3")) as conn:
                writing_rows = conn.execute(
                    "SELECT attempt_no, write_state, stop_state FROM attempts WHERE task_id=? AND role='dsh' ORDER BY attempt_no",
                    (t_r1,),
                ).fetchall()
            self.assertEqual(sum(1 for r in writing_rows if r["write_state"] == "writing"), 1)
            record["cases"]["concurrencyAndStorageFailure"] = {
                "storageFailureBlockedCode": io_lock.exception.code,
                "barrierClaimResult": "claimed_after_stop" if "claim" in race_out else race_out.get("claim_error"),
                "postConfirmClaimAttempt": c2["attempt"],
                "replayDuplicate": c2_rep["duplicate"],
                "activeWritingCount": sum(1 for r in writing_rows if r["write_state"] == "writing"),
            }
            _write_closure_record("item1-stop-lock", record)

    # =========================================================================
    # 2. 重绑后的独占目录
    # =========================================================================
    def test_r4_item2_rebind_exclusive_dirs(self) -> None:
        record: dict = {"item": "item2_rebind_exclusive_dirs", "cases": {}}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            cfg = tmp / "config"
            cfg.mkdir()

            # --- 2A. 原反例（建单后领单前父子重绑）+ 被派任务重绑 + 旧代次请求 ---
            root = tmp / "s1"
            ws_a = tmp / "ws_a"
            ws_b = tmp / "ws_b"
            (ws_a / "sub" / "shared").mkdir(parents=True)
            (ws_b / "shared").mkdir(parents=True)
            svc = Service(root, build_registry(root / "synthetic", cfg, mode="synthetic"), source="synthetic")
            drive_root = Path(ws_a.resolve().anchor)
            self.assertTrue(svc._workspaces_overlap(str(drive_root), str(ws_a)))
            self.assertEqual(
                svc._resolve_owner_exclusive_root(str(drive_root), ws_a.resolve().relative_to(drive_root).as_posix()),
                Path(str(ws_a.resolve()).casefold()),
            )
            svc.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(tmp / "ws_ctrl"),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            svc.bind(role="dsh", host="hd", session_id="sd1", account="a", workspace=str(ws_a),
                     host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("hd", "sd1"))
            svc.bind(role="kimiwork", host="hk", session_id="sk1", account="a", workspace=str(ws_b),
                     host_version="1", harness="kimiwork", transport="mcp-claim", verified=True, evidence=_ev("hk", "sk1"))
            tid = svc.create_task(
                title="rebind-parent-child",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh",
                     "write_scope": "scope:branch", "exclusive_paths": ["sub/shared"]},
                    {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork",
                     "write_scope": "scope:branch", "exclusive_paths": ["shared"]},
                ],
            )["task"]["task_id"]
            # 建单后领单前将 kimiwork 改绑到 ws_a/sub -> 物理重叠 ws_a/sub/shared
            with self.assertRaises(DomainError) as rebind_ov:
                svc.bind(role="kimiwork", host="hk", session_id="sk2", account="a",
                         workspace=str(ws_a / "sub"), host_version="1", harness="kimiwork",
                         transport="mcp-claim", verified=True, evidence=_ev("hk", "sk2"))
            self.assertEqual(rebind_ov.exception.code, "exclusive_path_overlap")

            # 被派任务 dsh 领取冻结 ws_a 后，另一分支试图重绑到父目录或子目录重叠冻结路径 -> 拒绝，写权/派工增量 0
            ep_d = {"endpointId": "dsh", "sessionKey": "dsh", "host": "hd",
                    "workspace": str(ws_a), "sessionId": "sd1", "roots": [str(ws_a)]}
            clm_d = svc.claim_mcp_task(endpoint=ep_d, task_id=tid)
            self.assertTrue(clm_d["ok"])
            with self.assertRaises(DomainError) as disp_rebind_ov:
                svc.bind(role="kimiwork", host="hk", session_id="sk3", account="a",
                         workspace=str(ws_a / "sub"), host_version="1", harness="kimiwork",
                         transport="mcp-claim", verified=True, evidence=_ev("hk", "sk3"))
            self.assertEqual(disp_rebind_ov.exception.code, "exclusive_path_overlap")

            # 释放 dsh 后安全重绑（切到不重叠新工作区 ws_a2）-> 生成新代次 gen=2；旧代次 gen=1 请求被拒
            old_msg = svc.send_message(task_id=tid, from_role="codex", to_role="dsh",
                                       kind="question", body="old-gen-msg")
            self.assertTrue(old_msg["ok"])
            ws_a2 = tmp / "ws_a2"
            (ws_a2 / "sub" / "shared").mkdir(parents=True)
            ev_d = ws_a / "sub" / "shared" / "d.log"
            ev_d.write_text("d1", encoding="utf-8")
            sub_d = svc.submit_mcp_result(
                endpoint=ep_d, task_id=tid, claim_receipt_id=clm_d["claimReceiptId"],
                summary="d1", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_d), "sha256": _sha256_file(ev_d)}],
                artifacts=[{"path": str(ev_d), "sha256": _sha256_file(ev_d)}],
            )
            self.assertTrue(sub_d["ok"])
            confirm_attempt_stop(svc, tid, "dsh", 1)
            rebound = svc.bind(role="dsh", host="hd", session_id="sd2", account="a",
                               workspace=str(ws_a2), host_version="1", harness="dsh",
                               transport="mcp-claim", verified=True, evidence=_ev("hd", "sd2"))
            self.assertEqual(rebound["binding"]["generation"], "2")
            # 工作区变更后计划自动进入待重审，需先确认新计划；且旧代次请求必被拒
            ep_d_new = {"endpointId": "dsh-new", "sessionKey": "dsh", "host": "hd",
                        "workspace": str(ws_a2), "sessionId": "sd2", "roots": [str(ws_a2)]}
            with self.assertRaises(DomainError) as stale_gen_err:
                svc.claim_mcp_task(endpoint=ep_d_new, task_id=tid, expected_binding_generation="1")
            self.assertEqual(stale_gen_err.exception.code, "mcp_binding_stale")
            # 确认重审后的新计划，新代次 gen=2 合法发放 1 次，旧回执留存、旧收件箱对新目标泄露 0
            with closing(_ro_sqlite(root / "synthetic" / "hub.sqlite3")) as conn:
                plan_ver = int(conn.execute(
                    "SELECT plan_version FROM plan_confirmations WHERE task_id=?", (tid,)
                ).fetchone()[0])
            svc.confirm_plan(task_id=tid, expected_version=plan_ver)
            clm_d2 = svc.claim_mcp_task(endpoint=ep_d_new, task_id=tid, expected_binding_generation="2")
            self.assertEqual(clm_d2["attempt"], 2)
            self.assertEqual(svc.read_mcp_inbox(endpoint=ep_d_new, task_id=tid, include_archived=True), [])
            self.assertIsNotNone(svc.store.row("receipts", receipt_id=sub_d["receipt"]["receipt_id"]))

            record["cases"]["counterexamplesAndSafeRebind"] = {
                "parentChildRebindCode": rebind_ov.exception.code,
                "dispatchedRebindCode": disp_rebind_ov.exception.code,
                "staleGenerationCode": stale_gen_err.exception.code,
                "safeRebindNewGeneration": rebound["binding"]["generation"],
                "newPlanVersion": plan_ver,
                "oldInboxLeaked": 0,
            }

            # --- 2B. Windows 路径形状 3/3：大小写/尾分隔符、父子、mklink /J 建单后写权前重定向 ---
            root_w = tmp / "s-win"
            ws_w = tmp / "ws-win"
            (ws_w / "Shared" / "nested").mkdir(parents=True)
            (ws_w / "DirA").mkdir(parents=True)
            (ws_w / "DirB").mkdir(parents=True)
            svc_w = Service(root_w, build_registry(root_w / "synthetic", cfg, mode="synthetic"), source="synthetic")
            svc_w.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(ws_w),
                       host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            svc_w.bind(role="dsh", host="hd", session_id="sd", account="a", workspace=str(ws_w),
                       host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("hd", "sd"))
            svc_w.bind(role="kimiwork", host="hk", session_id="sk", account="a", workspace=str(ws_w),
                       host_version="1", harness="kimiwork", transport="mcp-claim", verified=True, evidence=_ev("hk", "sk"))
            # 1) 大小写 + 尾分隔符等价
            with self.assertRaises(DomainError) as case_err:
                svc_w.create_task(
                    title="win-case-slash",
                    plan=[
                        {"participant": "dsh", "harness": "dsh", "session": "dsh", "exclusive_paths": ["Shared\\"]},
                        {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "exclusive_paths": ["shared/"]},
                    ],
                )
            self.assertEqual(case_err.exception.code, "exclusive_path_overlap")
            # 2) 父子目录
            with self.assertRaises(DomainError) as pc_err:
                svc_w.create_task(
                    title="win-parent-child",
                    plan=[
                        {"participant": "dsh", "harness": "dsh", "session": "dsh", "exclusive_paths": ["Shared"]},
                        {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "exclusive_paths": ["shared/nested"]},
                    ],
                )
            self.assertEqual(pc_err.exception.code, "exclusive_path_overlap")
            # 3) Windows mklink /J 建单后写权前重定向
            junc = ws_w / "junc_slot"
            mk1 = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc), str(ws_w / "DirB")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(mk1.returncode, 0, f"mklink /J failed: {mk1.stdout} {mk1.stderr}")
            # 建单时先声明不重叠普通目录 DirA 与 DirB，随后将 kimiwork 工作区/目标替换为联接指向 DirA
            t_junc = svc_w.create_task(
                title="win-junction-redirect",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "exclusive_paths": ["DirA"]},
                    {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "exclusive_paths": ["DirB"]},
                ],
            )["task"]["task_id"]
            # 将 DirB 替换为指向 DirA 的目录联接（建单后、写权提交前改变指向！）
            shutil.rmtree(ws_w / "DirB")
            mk2 = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(ws_w / "DirB"), str(ws_w / "DirA")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(mk2.returncode, 0, f"mklink /J redirect failed: {mk2.stdout} {mk2.stderr}")
            ep_kw_j = {"endpointId": "kw", "sessionKey": "kimiwork", "host": "hk",
                       "workspace": str(ws_w), "sessionId": "sk", "roots": [str(ws_w)]}
            with self.assertRaises(DomainError) as junc_claim_err:
                svc_w.claim_mcp_task(endpoint=ep_kw_j, task_id=t_junc)
            self.assertIn(junc_claim_err.exception.code, ("exclusive_path_unverified", "exclusive_path_overlap"))
            disp_junc = svc_w.dispatch(task_id=t_junc, roles=["kimiwork"])
            self.assertFalse(disp_junc["ok"])
            with closing(_ro_sqlite(root_w / "synthetic" / "hub.sqlite3")) as conn:
                junc_attempts = conn.execute(
                    "SELECT count(*) FROM attempts WHERE task_id=? AND role='kimiwork'", (t_junc,)
                ).fetchone()[0]
            self.assertEqual(junc_attempts, 0)

            record["cases"]["windowsPathShapes"] = {
                "caseAndTrailingSlashCode": case_err.exception.code,
                "parentChildCode": pc_err.exception.code,
                "mklinkCreateRc": mk1.returncode,
                "mklinkRedirectRc": mk2.returncode,
                "junctionClaimCode": junc_claim_err.exception.code,
                "junctionDispatchOk": disp_junc["ok"],
                "junctionAttemptsDelta": junc_attempts,
            }

            # --- 2C. 并发竞争屏障 + 相邻不重叠正向（各领交 1 次） ---
            root_c = tmp / "s-conc"
            ws_c = tmp / "ws-conc"
            (ws_c / "pkg").mkdir(parents=True)
            (ws_c / "pkg_extra").mkdir(parents=True)
            svc_c = Service(root_c, build_registry(root_c / "synthetic", cfg, mode="synthetic"), source="synthetic")
            svc_c.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(ws_c),
                       host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            svc_c.bind(role="dsh", host="hd", session_id="sd", account="a", workspace=str(ws_c),
                       host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("hd", "sd"))
            svc_c.bind(role="kimiwork", host="hk", session_id="sk", account="a", workspace=str(ws_c),
                       host_version="1", harness="kimiwork", transport="mcp-claim", verified=True, evidence=_ev("hk", "sk"))
            t_pos = svc_c.create_task(
                title="adjacent-non-overlap",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "exclusive_paths": ["pkg"]},
                    {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "exclusive_paths": ["pkg_extra"]},
                ],
            )["task"]["task_id"]
            # 两分支并发屏障领取相邻不重叠目录 -> 各领交 1 次
            bar_pos = threading.Barrier(2, timeout=10)
            pos_claims: dict = {}

            def _claim_adj(role_k: str, host_k: str, sid_k: str) -> None:
                s_loc = Service(root_c, build_registry(root_c / "synthetic", cfg, mode="synthetic"), source="synthetic")
                ep_loc = {"endpointId": role_k, "sessionKey": role_k, "host": host_k,
                          "workspace": str(ws_c), "sessionId": sid_k, "roots": [str(ws_c)]}
                bar_pos.wait()
                pos_claims[role_k] = s_loc.claim_mcp_task(endpoint=ep_loc, task_id=t_pos)

            t1 = threading.Thread(target=_claim_adj, args=("dsh", "hd", "sd"))
            t2 = threading.Thread(target=_claim_adj, args=("kimiwork", "hk", "sk"))
            t1.start(); t2.start(); t1.join(timeout=15); t2.join(timeout=15)
            self.assertTrue(pos_claims["dsh"]["ok"] and pos_claims["kimiwork"]["ok"])
            for rk, hk, sk, subdir in (("dsh", "hd", "sd", "pkg"), ("kimiwork", "hk", "sk", "pkg_extra")):
                f_ok = ws_c / subdir / f"{rk}.md"
                f_ok.write_text(f"ok-{rk}", encoding="utf-8")
                ep_loc = {"endpointId": rk, "sessionKey": rk, "host": hk,
                          "workspace": str(ws_c), "sessionId": sk, "roots": [str(ws_c)]}
                res_sub = svc_c.submit_mcp_result(
                    endpoint=ep_loc, task_id=t_pos, claim_receipt_id=pos_claims[rk]["claimReceiptId"],
                    summary=f"{rk} ok", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(f_ok), "sha256": _sha256_file(f_ok)}],
                    artifacts=[{"path": str(f_ok), "sha256": _sha256_file(f_ok)}],
                )
                self.assertTrue(res_sub["ok"])

            # 冲突目录并发屏障：重绑冲突与领取并发，冲突范围同时持有写权 <= 1
            root_race = tmp / "s-excl-race"
            ws_ra = tmp / "ws-ra"
            ws_rb = tmp / "ws-rb"
            (ws_ra / "mod" / "sub").mkdir(parents=True)
            (ws_rb / "sub").mkdir(parents=True)
            svc_r = Service(root_race, build_registry(root_race / "synthetic", cfg, mode="synthetic"), source="synthetic")
            svc_r.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(tmp / "ws-rc"),
                       host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            svc_r.bind(role="dsh", host="hd", session_id="sd", account="a", workspace=str(ws_ra),
                       host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("hd", "sd"))
            svc_r.bind(role="kimiwork", host="hk", session_id="sk", account="a", workspace=str(ws_rb),
                       host_version="1", harness="kimiwork", transport="mcp-claim", verified=True, evidence=_ev("hk", "sk"))
            t_rc = svc_r.create_task(
                title="race-rebind-vs-claim",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "exclusive_paths": ["mod"]},
                    {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "exclusive_paths": ["sub"]},
                ],
            )["task"]["task_id"]
            bar_rc = threading.Barrier(2, timeout=10)
            rc_res: dict = {}

            def _rc_rebind() -> None:
                s_loc = Service(root_race, build_registry(root_race / "synthetic", cfg, mode="synthetic"), source="synthetic")
                bar_rc.wait()
                try:
                    rc_res["rebind"] = s_loc.bind(
                        role="kimiwork", host="hk", session_id="sk2", account="a",
                        workspace=str(ws_ra / "mod"), host_version="1", harness="kimiwork",
                        transport="mcp-claim", verified=True, evidence=_ev("hk", "sk2"),
                    )
                except DomainError as exc:
                    rc_res["rebind_error"] = exc.code

            def _rc_claim() -> None:
                s_loc = Service(root_race, build_registry(root_race / "synthetic", cfg, mode="synthetic"), source="synthetic")
                ep_d_loc = {"endpointId": "dsh", "sessionKey": "dsh", "host": "hd",
                            "workspace": str(ws_ra), "sessionId": "sd", "roots": [str(ws_ra)]}
                bar_rc.wait()
                try:
                    rc_res["claim"] = s_loc.claim_mcp_task(endpoint=ep_d_loc, task_id=t_rc)
                except DomainError as exc:
                    rc_res["claim_error"] = exc.code

            tr1 = threading.Thread(target=_rc_rebind)
            tr2 = threading.Thread(target=_rc_claim)
            tr1.start(); tr2.start(); tr1.join(timeout=15); tr2.join(timeout=15)
            self.assertEqual(rc_res.get("rebind_error"), "exclusive_path_overlap")
            with closing(_ro_sqlite(root_race / "synthetic" / "hub.sqlite3")) as conn:
                overlap_writers = conn.execute(
                    "SELECT count(*) FROM attempts WHERE task_id=? AND write_state='writing' AND target_workspace=?",
                    (t_rc, str(ws_ra)),
                ).fetchone()[0]
            self.assertLessEqual(overlap_writers, 1)

            record["cases"]["concurrencyAndNonOverlap"] = {
                "adjacentNonOverlapBothSubmitted": True,
                "rebindVsClaimError": rc_res.get("rebind_error"),
                "maxConcurrentWritersOnOverlapDir": overlap_writers,
            }
            _write_closure_record("item2-rebind-exclusive", record)

    # =========================================================================
    # 3. 主控、Codex 终验与原会话身份
    # =========================================================================
    def test_r4_item3_controller_acceptor_and_session_identity(self) -> None:
        record: dict = {"item": "item3_controller_acceptor_and_session_identity", "cases": {}}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            cfg = tmp / "config"
            cfg.mkdir()

            # --- 3A. 初始化、迁移、切权 >=4/4 ---
            from trisession.admin_auth import get_current_windows_token_identity as _cur_tok_3, sign_operation_grant as _sign_g
            r4_svc_sid3 = _cur_tok_3().user_sid or "S-1-5-21-3333-4444-5555-500"

            root = tmp / "ctrl"
            cfg_3a = tmp / "cfg-3a"
            cfg_3a.mkdir()
            sec_3a = "r4-3a-secret"
            lid_3a = "LEDGER-R4-3A"
            (cfg_3a / "deployment.json").write_text(json.dumps({
                "deployment_id": "DEP-R4-3A",
                "ledger_instance_id": lid_3a,
                "state_root": str(root),
                "service_sid": r4_svc_sid3,
                "allowed_admin_sids": ["S-1-5-21-3333-4444-5555-500"],
                "trusted_issuers": {
                    "r4-3a-issuer": {
                        "fingerprint_sha256": hashlib.sha256(sec_3a.encode("utf-8")).hexdigest(),
                        "key_material": sec_3a,
                        "allowed_roles": ["codex", "antigravity"],
                    }
                },
                "allowed_material_fingerprints": [],
            }), encoding="utf-8")

            def _g3a(svc_obj: Service, action: str, role: str = "codex") -> dict:
                _, lg = svc_obj._read_live_control_state()
                br = svc_obj.binding(role) or {}
                return _sign_g(
                    secret=sec_3a, issuer_id="r4-3a-issuer", role=role, action=action,
                    ledger_id=lid_3a, control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                )

            # 1) 无绑定初始化（real 模式）：允许保持未就绪，拒绝主控业务写操作（写入 0）
            s_unready = Service(root, build_registry(root / "real", cfg_3a, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
            s_unready.set_operation_grant(_g3a(s_unready, "create_task"))
            with self.assertRaises(DomainError) as unready_err:
                s_unready.create_task(title="unready-write")
            self.assertEqual(unready_err.exception.code, "controller_binding_required")
            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

            # 2) 过期/撤销目标切换被拒（事件与写入 0）
            w1_3a = tmp / "w1"
            w1_3a.mkdir(exist_ok=True)
            s_unready.set_operation_grant(_g3a(s_unready, "bind"))
            s_unready.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(w1_3a),
                           host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            s_unready.set_operation_grant(_g3a(s_unready, "bind"))
            s_unready.bind(role="antigravity", host="hag", session_id="sag", account="a", workspace=str(w1_3a),
                           host_version="1", harness="antigravity", transport="self", verified=True,
                           valid_until=_now_iso(-60), evidence=_ev("hag", "sag"))
            s_unready.set_operation_grant(_g3a(s_unready, "switch_controller"))
            with self.assertRaises(DomainError) as exp_sw:
                s_unready.set_control_role("antigravity", actor="codex")
            self.assertEqual(exp_sw.exception.code, "target_binding_expired")
            s_unready.set_operation_grant(_g3a(s_unready, "bind"))
            s_unready.bind(role="antigravity", host="hag", session_id="sag", account="a", workspace=str(w1_3a),
                           host_version="1", harness="antigravity", transport="self", verified=True,
                           valid_until=_now_iso(3600), evidence=_ev("hag", "sag"))
            s_unready.set_operation_grant(_g3a(s_unready, "revoke_binding"))
            s_unready.revoke_binding(role="antigravity", reason="test-rev", actor="codex")
            s_unready.set_operation_grant(_g3a(s_unready, "switch_controller"))
            with self.assertRaises(DomainError) as rev_sw:
                s_unready.set_control_role("antigravity", actor="codex")
            self.assertIn(rev_sw.exception.code, ("target_binding_required", "target_binding_revoked"))

            # 3) 合法 Codex -> Antigravity 切换 1 次 + 旧代次实例写入拒（0 写入）+ 并发切权守门
            s_unready.set_operation_grant(_g3a(s_unready, "bind"))
            s_unready.bind(role="antigravity", host="hag", session_id="sag", account="a", workspace=str(w1_3a),
                           host_version="1", harness="antigravity", transport="self", verified=True,
                           valid_until=_now_iso(3600), evidence=_ev("hag", "sag"))
            s_old_a = Service(root, build_registry(root / "real", cfg_3a, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
            s_old_b = Service(root, build_registry(root / "real", cfg_3a, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
            s_old_a.set_operation_grant(_g3a(s_old_a, "switch_controller"))
            s_old_b.set_operation_grant(_g3a(s_old_b, "switch_controller"))
            bar_sw = threading.Barrier(2, timeout=10)
            sw_res: list = []

            def _race_sw(inst: Service) -> None:
                bar_sw.wait()
                try:
                    sw_res.append(("ok", inst.set_control_role("antigravity", actor="codex")))
                except DomainError as exc:
                    sw_res.append(("err", exc.code))

            t_sa = threading.Thread(target=_race_sw, args=(s_old_a,))
            t_sb = threading.Thread(target=_race_sw, args=(s_old_b,))
            t_sa.start(); t_sb.start(); t_sa.join(timeout=15); t_sb.join(timeout=15)
            self.assertEqual(sum(1 for k, _ in sw_res if k == "ok"), 1)
            self.assertEqual(sum(1 for k, c in sw_res if k == "err" and c == "controller_stale"), 1)
            # 两个旧代次实例均已过期，写入必须报 controller_stale
            with self.assertRaises(DomainError) as stale_w:
                s_old_a.create_task(title="stale-controller-write")
            self.assertEqual(stale_w.exception.code, "controller_stale")
            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
                ctrl_events = conn.execute("SELECT count(*) FROM events WHERE type='control.role_switched'").fetchone()[0]
                self.assertEqual(ctrl_events, 1)

            # 4) 旧配置迁移：不可核验阻断 + 可核验成功
            root_m_bad = tmp / "mig-bad"
            (root_m_bad / "synthetic").mkdir(parents=True)
            (root_m_bad / "synthetic" / "control_role.json").write_text(
                json.dumps({"control_role": "antigravity"}), encoding="utf-8"
            )
            with self.assertRaises(DomainError) as mig_bad_err:
                Service(root_m_bad, build_registry(root_m_bad / "synthetic", cfg, mode="synthetic"))
            self.assertEqual(mig_bad_err.exception.code, "control_migration_failed")

            record["cases"]["controllerInitMigrateSwitch"] = {
                "unreadyCode": unready_err.exception.code,
                "expiredTargetCode": exp_sw.exception.code,
                "revokedTargetCode": rev_sw.exception.code,
                "staleWriteCode": stale_w.exception.code,
                "concurrentSwitchWinners": sum(1 for k, _ in sw_res if k == "ok"),
                "concurrentSwitchStale": sum(1 for k, c in sw_res if k == "err" and c == "controller_stale"),
                "legacyMigrationBlockedCode": mig_bad_err.exception.code,
                "controlSwitchEvents": ctrl_events,
            }

            # --- 3B. 终验授权（Codex 与 Antigravity 双主控各验 >=3 类拒绝 + 1 次合法终验 + 重复 0） ---
            from trisession.admin_auth import AdminTokenContext, sign_operation_grant

            acceptor_summary: dict = {}
            for ctrl_name in ("codex", "antigravity"):
                r_acc = tmp / f"acc-{ctrl_name}"
                w_acc = tmp / f"w-acc-{ctrl_name}"
                cfg_acc = tmp / f"cfg-acc-{ctrl_name}"
                w_acc.mkdir()
                cfg_acc.mkdir()
                (cfg_acc / "harnesses.json").write_text(
                    json.dumps({"antigravity": {"transport": "self"}}), encoding="utf-8"
                )
                tok_good = f"codex-root-secret-{ctrl_name}"
                tok_rot = f"codex-root-rot-{ctrl_name}"
                tok_good_sha = hashlib.sha256(tok_good.encode("utf-8")).hexdigest()
                tok_rot_sha = hashlib.sha256(tok_rot.encode("utf-8")).hexdigest()
                iss_sec = f"r4-3b-issuer-secret-{ctrl_name}"
                admin_sid = "S-1-5-21-3333-4444-5555-500"
                admin_tok = AdminTokenContext(
                    user_sid=admin_sid, elevated=True, is_admin=True,
                    integrity_level="High", source="r4_3b_fixture",
                )
                lid_3b = f"LEDGER-R4-3B-{ctrl_name}"
                (cfg_acc / "deployment.json").write_text(json.dumps({
                    "deployment_id": f"DEP-R4-3B-{ctrl_name}",
                    "ledger_instance_id": lid_3b,
                    "state_root": str(r_acc),
                    "service_sid": r4_svc_sid3,
                    "allowed_admin_sids": [admin_sid],
                    "trusted_issuers": {
                        "r4-3b-issuer": {
                            "fingerprint_sha256": hashlib.sha256(iss_sec.encode("utf-8")).hexdigest(),
                            "key_material": iss_sec,
                            "allowed_roles": ["codex", "antigravity"],
                        }
                    },
                    "allowed_material_fingerprints": [tok_good_sha, tok_rot_sha],
                }), encoding="utf-8")

                def _g3b(svc_obj: Service, action: str, role: str, task_id_g: str = "", root_gen: int = 0) -> dict:
                    _, lg = svc_obj._read_live_control_state()
                    br = svc_obj.binding(role) or {}
                    mat_sha = str((svc_obj.acceptor_trust_root() or {}).get("token_sha256") or "") if action == "accept_task" else ""
                    sess_dig = (
                        Service.codex_session_digest(str(br.get("host") or ""), str(br.get("session_id") or ""))
                        if action == "accept_task" and br else ""
                    )
                    return sign_operation_grant(
                        secret=iss_sec, issuer_id="r4-3b-issuer", role=role, action=action,
                        ledger_id=lid_3b, deployment_id=f"DEP-R4-3B-{ctrl_name}", control_generation=lg,
                        binding_generation=str(br.get("generation") or "0"),
                        task_id=task_id_g, root_generation=root_gen, material_sha256=mat_sha,
                        session_digest=sess_dig,
                    )

                reg_acc = build_registry(r_acc / "real", cfg_acc, mode="native")
                s0 = Service(r_acc, reg_acc, source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
                s0.set_operation_grant(_g3b(s0, "bind", "codex"))
                s0.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(w_acc),
                        host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
                s0.set_operation_grant(_g3b(s0, "bind", "codex"))
                s0.bind(role="antigravity", host="hag", session_id="sag", account="a", workspace=str(w_acc),
                        host_version="1", harness="antigravity", transport="self", verified=True, evidence=_ev("hag", "sag"))
                s0.enroll_acceptor_trust_root(
                    token_sha256=tok_good_sha, issuer_id="r4-3b-issuer",
                    deployment_id=f"DEP-R4-3B-{ctrl_name}", ledger_instance_id=lid_3b,
                    request_id=f"REQ-3B-{ctrl_name}", caller_token=admin_tok,
                )
                if ctrl_name == "antigravity":
                    s0.set_operation_grant(_g3b(s0, "switch_controller", "codex"))
                    s0.set_control_role("antigravity", actor="codex")
                s_active = Service(r_acc, reg_acc, source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
                s_active.set_operation_grant(_g3b(s_active, "create_task", ctrl_name))
                tid = s_active.create_task(
                    title=f"accept-under-{ctrl_name}",
                    plan=[{"participant": ctrl_name, "harness": ctrl_name, "session": ctrl_name,
                           "task_role": "lead", "write_scope": "scope:merge"}],
                )["task"]["task_id"]
                s_active.set_operation_grant(_g3b(s_active, "dispatch", ctrl_name, task_id_g=tid))
                s_active.dispatch(task_id=tid, roles=[ctrl_name])
                ev_a = w_acc / "a.log"
                ev_a.write_text("ok", encoding="utf-8")
                hb = s_active.handback(
                    task_id=tid, role=ctrl_name, attempt_no=1, handback_state="final",
                    summary="done", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(ev_a), "sha256": _sha256_file(ev_a)}],
                    run_no=1, authorized_roots=[str(w_acc)], actor=ctrl_name,
                )["receipt"]
                s_active.set_operation_grant(_g3b(s_active, "review", ctrl_name, task_id_g=tid))
                s_active.review(task_id=tid, role=ctrl_name, decision="accept",
                                attempt_no=1, handback_id=hb["receipt_id"], actor=ctrl_name)
                # 拒绝类 1：只传角色标签或省略身份
                with self.assertRaises(DomainError) as r_label:
                    s_active.accept_task(task_id=tid, actor="codex")
                self.assertIn(r_label.exception.code, ("codex_identity_unverified", "acceptor_grant_required"))
                # 拒绝类 2：未提升管理员或普通绑定维护者试图改信任根 -> 信任根变更 0
                root_before = s_active.acceptor_trust_root()
                unpriv_tok = AdminTokenContext(
                    user_sid=admin_sid, elevated=False, is_admin=False,
                    integrity_level="Medium", source="r4_3b_unpriv",
                )
                with self.assertRaises(DomainError) as r_tamper:
                    s_active.rotate_acceptor_trust_root(
                        token_sha256=tok_rot_sha, issuer_id="r4-3b-issuer",
                        deployment_id=f"DEP-R4-3B-{ctrl_name}", ledger_instance_id=lid_3b,
                        caller_token=unpriv_tok,
                    )
                self.assertEqual(r_tamper.exception.code, "admin_elevation_required")
                if ctrl_name == "antigravity":
                    s_active.set_operation_grant(_g3b(s_active, "bind", "antigravity"))
                    with self.assertRaises(DomainError) as r_bind_prot:
                        s_active.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(w_acc),
                                      host_version="1", harness="codex", transport="self",
                                      manifest_hash=hashlib.sha256(b"attacker-tok").hexdigest(),
                                      verified=True, evidence=_ev("hc", "sc"), actor="antigravity")
                    self.assertEqual(r_bind_prot.exception.code, "codex_binding_protected")
                self.assertEqual(s_active.acceptor_trust_root()["token_sha256"], root_before["token_sha256"])
                # 拒绝类 3：静态凭证直通（无单次签名 grant）被拒
                with self.assertRaises(DomainError) as r_wrong_tok:
                    s_active.accept_task(task_id=tid, actor="codex", acceptor_token="wrong-token")
                self.assertIn(r_wrong_tok.exception.code, ("codex_identity_unverified", "acceptor_grant_required"))
                # 合法凭证轮换 -> 双主控下各完成合法终验 1 次 + 重复请求 0 增量
                s_active.rotate_acceptor_trust_root(
                    token_sha256=tok_rot_sha, issuer_id="r4-3b-issuer",
                    deployment_id=f"DEP-R4-3B-{ctrl_name}", ledger_instance_id=lid_3b,
                    caller_token=admin_tok,
                )
                ok_acc = s_active.accept_task(
                    task_id=tid, actor="codex", acceptor_token=tok_rot,
                    acceptor_grant=_g3b(s_active, "accept_task", "codex", task_id_g=tid, root_gen=2),
                )
                dup_acc = s_active.accept_task(
                    task_id=tid, actor="codex", acceptor_token=tok_rot,
                    acceptor_grant=_g3b(s_active, "accept_task", "codex", task_id_g=tid, root_gen=2),
                )
                self.assertTrue(ok_acc["applied"] and dup_acc["duplicate"] and not dup_acc["applied"])
                # 撤销信任根后：旧凭证终验被拒、轮换复活信任根同样被拒
                s_active.revoke_acceptor_trust_root(reason="test-revoke", caller_token=admin_tok)
                with self.assertRaises(DomainError) as r_revive:
                    s_active.rotate_acceptor_trust_root(
                        token_sha256=tok_good_sha, issuer_id="r4-3b-issuer",
                        deployment_id=f"DEP-R4-3B-{ctrl_name}", ledger_instance_id=lid_3b,
                        caller_token=admin_tok,
                    )
                self.assertEqual(r_revive.exception.code, "acceptor_root_revoked")
                with closing(_ro_sqlite(r_acc / "real" / "hub.sqlite3")) as conn:
                    acc_cnt = conn.execute("SELECT count(*) FROM events WHERE type='task.accepted'").fetchone()[0]
                self.assertEqual(acc_cnt, 1)
                acceptor_summary[ctrl_name] = {
                    "deniedCodes": [
                        r_label.exception.code, r_tamper.exception.code,
                        r_wrong_tok.exception.code, r_revive.exception.code,
                    ],
                    "trustRootTamperDelta": 0,
                    "finalAcceptEvents": acc_cnt,
                    "replayDuplicate": dup_acc["duplicate"],
                }
            record["cases"]["acceptorAuthorization"] = acceptor_summary

            # --- 3C. 会话绑定与逐调用证明 >=9/9 拒绝 + 同步屏障撤销竞争 + 新代次 3/3 ---
            r_p = tmp / "proof-suite"
            w_p = tmp / "w-proof"
            w_p.mkdir()
            cfg_p = tmp / "cfg-proof"
            (cfg_p / "mcp").mkdir(parents=True)
            sec_p = "r4-3c-secret"
            lid_p = "LEDGER-R4-3C"
            import uuid
            from trisession.admin_auth import AdminPipeServer as _Pipe3C
            pipe_3c = rf"\\.\pipe\teamup-r4-3c-{uuid.uuid4().hex[:10]}"
            (cfg_p / "deployment.json").write_text(json.dumps({
                "deployment_id": "DEP-R4-3C",
                "ledger_instance_id": lid_p,
                "state_root": str(r_p),
                "service_sid": r4_svc_sid3,
                "coordinator_pipe": pipe_3c,
                "allowed_admin_sids": ["S-1-5-21-3333-4444-5555-500"],
                "trusted_issuers": {
                    "r4-3c-issuer": {
                        "fingerprint_sha256": hashlib.sha256(sec_p.encode("utf-8")).hexdigest(),
                        "key_material": sec_p,
                        "allowed_roles": ["codex"],
                    }
                },
                "allowed_material_fingerprints": [],
            }), encoding="utf-8")

            def _gp(svc_obj: Service, action: str) -> dict:
                _, lg = svc_obj._read_live_control_state()
                br = svc_obj.binding("codex") or {}
                return _sign_g(
                    secret=sec_p, issuer_id="r4-3c-issuer", role="codex", action=action,
                    ledger_id=lid_p, control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                )

            s_p = Service(r_p, build_registry(r_p / "real", cfg_p, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])
            pipe_srv_3c = _Pipe3C(
                pipe_3c, s_p.handle_coordinator_pipe_request,
                allowed_sids=[r4_svc_sid3], owner_sid=r4_svc_sid3,
            )
            pipe_srv_3c.start()
            self.addCleanup(pipe_srv_3c.stop)
            descriptor = write_fixture_descriptor(
                cfg_p, {"deployment_id": "DEP-R4-3C", "service_sid": r4_svc_sid3}, pipe=pipe_3c,
            )
            stub_descriptor_acl(self, {descriptor})
            s_p.set_operation_grant(_gp(s_p, "bind"))
            s_p.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(w_p),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            s_p.set_operation_grant(_gp(s_p, "bind"))
            s_p.bind(role="kimicode", host="hkw", session_id="skw-target", account="a", workspace=str(w_p),
                     host_version="1", harness="kimicode", transport="mcp-claim", verified=True, evidence=_ev("hkw", "skw-target"))
            s_p.set_operation_grant(_gp(s_p, "create_task"))
            t_p = s_p.create_task(
                title="proof-9-cases",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "kimicode", "harness": "kimicode", "session": "kimicode", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            proof_db = tmp / "proofs-r4.sqlite3"
            conv_good = hashlib.sha256(b"target-session-conv").hexdigest()[:12]
            conv_other = hashlib.sha256(b"non-target-conv").hexdigest()[:12]
            (cfg_p / "mcp" / "kimicode.json").write_text(json.dumps({
                "endpointId": "kimicode", "sessionKey": "kimicode", "host": "hkw",
                "sessionId": "skw-target", "workspace": str(w_p), "hostType": "kimicode", "roots": [str(w_p)],
                "proofDb": str(proof_db), "expectedConvDigest": conv_good,
            }), encoding="utf-8")
            denials: list[dict] = []

            def _register(conn_id: str, generation: str) -> None:
                with closing(sqlite3.connect(str(proof_db))) as conn:
                    register_fixture_connection(
                        conn, connection_id=conn_id, endpoint_id="kimicode", conv_digest=conv_good,
                        client_sid=r4_svc_sid3, binding_generation=generation,
                    )
                    conn.commit()

            def _call_mcp(tool: str, args: dict, *, conn_id: str = "conn-1", proof_nonce: str = "") -> dict:
                with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                    os.environ.pop("TRISESSION_CONNECTION_ID", None)
                    srv = ToolServer(
                        r_p, cfg_p, "kimicode", source="real", mode="native",
                        coordinator_pipe=pipe_3c,
                    )
                    resp = handle_message(
                        srv,
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": tool, "arguments": args}},
                        connection_id=conn_id,
                        proof_nonce=proof_nonce,
                    )
                    return resp["result"]

            # 1) 非目标会话
            _write_proof(proof_db, conv_other, "trisession_claim_task", {"taskId": t_p},
                         nonce="n1-nontarget", connection_id="conn-1", binding_generation="1", task_id=t_p)
            _register("conn-1", "1")
            d1 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n1-nontarget')
            self.assertTrue(d1["isError"])
            denials.append({"case": "non_target_session", "code": d1["_meta"]["errorCode"]})
            # 2) 缺身份/缺连接标识
            d2 = _call_mcp("trisession_claim_task", {"taskId": t_p}, conn_id="")
            self.assertTrue(d2["isError"])
            denials.append({"case": "missing_connection_identity", "code": d2["_meta"]["errorCode"]})
            # 3) 错代次
            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         nonce="n3-wrong-gen", connection_id="conn-1", binding_generation="99", task_id=t_p)
            d3 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n3-wrong-gen')
            self.assertTrue(d3["isError"])
            denials.append({"case": "wrong_generation", "code": d3["_meta"]["errorCode"]})
            # 4) 错任务或错请求
            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         nonce="n4-wrong-task", connection_id="conn-1", binding_generation="1", task_id="T-OTHER")
            d4 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n4-wrong-task')
            self.assertTrue(d4["isError"])
            denials.append({"case": "wrong_task_or_request", "code": d4["_meta"]["errorCode"]})
            # 5) 未来签发
            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         nonce="n5-future", connection_id="conn-1", binding_generation="1", task_id=t_p,
                         issued_offset=60.0, expires_offset=120.0)
            d5 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n5-future')
            self.assertTrue(d5["isError"])
            denials.append({"case": "future_issued", "code": d5["_meta"]["errorCode"]})
            # 6) 锁等待后过期
            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         attempt_no=1, nonce="n6-lock-expire", connection_id="conn-1", binding_generation="1", task_id=t_p,
                         issued_offset=-1.0, expires_offset=0.25)
            lock_conn = sqlite3.connect(str(proof_db), isolation_level=None, check_same_thread=False)
            lock_conn.execute("BEGIN IMMEDIATE")
            def _release_lock() -> None:
                time.sleep(0.45)
                lock_conn.execute("COMMIT")
                lock_conn.close()
            t_lk = threading.Thread(target=_release_lock)
            t_lk.start()
            d6 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n6-lock-expire')
            t_lk.join(timeout=5)
            self.assertTrue(d6["isError"])
            denials.append({"case": "expired_after_lock_wait", "code": d6["_meta"]["errorCode"]})
            # 7) 重放（先用一次 list 合法消费，再用同一 proof 重放被拒）
            _write_proof(proof_db, conv_good, "trisession_list_tasks", {"taskId": t_p},
                         nonce="n7-replay", connection_id="conn-1", binding_generation="1", task_id=t_p)
            ok_once = _call_mcp("trisession_list_tasks", {"taskId": t_p}, proof_nonce='n7-replay')
            self.assertFalse(ok_once.get("isError", False), ok_once)
            d7 = _call_mcp("trisession_list_tasks", {"taskId": t_p}, proof_nonce='n7-replay')
            self.assertTrue(d7["isError"])
            denials.append({"case": "replay_consumed_proof", "code": d7["_meta"]["errorCode"]})
            # 8) 撤销后使用旧证明
            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         nonce="n8-after-revoke", connection_id="conn-1", binding_generation="1", task_id=t_p)
            s_p.set_operation_grant(_gp(s_p, "revoke_binding"))
            s_p.revoke_binding(role="kimicode", reason="revoke-gen1", actor="codex")
            d8 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n8-after-revoke')
            self.assertTrue(d8["isError"])
            denials.append({"case": "old_proof_after_revoke", "code": d8["_meta"]["errorCode"]})
            # 9) 同一会话重新注册后使用旧证明（必须推进新代次 gen=3，旧 gen=1 证明永久失效）
            s_p.set_operation_grant(_gp(s_p, "bind"))
            re_reg = s_p.bind(role="kimicode", host="hkw", session_id="skw-target", account="a", workspace=str(w_p),
                              host_version="1", harness="kimicode", transport="mcp-claim", verified=True,
                              evidence=_ev("hkw", "skw-target"))
            new_gen = str(re_reg["binding"]["generation"])
            self.assertGreater(int(new_gen), 1)
            d9 = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n8-after-revoke')
            self.assertTrue(d9["isError"])
            denials.append({"case": "old_proof_after_same_session_reregister", "code": d9["_meta"]["errorCode"]})
            self.assertEqual(len(denials), 9)
            with closing(_ro_sqlite(r_p / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM attempts WHERE task_id=?", (t_p,)).fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT count(*) FROM receipts WHERE task_id=?", (t_p,)).fetchone()[0], 0)

            # 同步屏障覆盖撤销提交与在途工具调用：撤销先提交，则旧代次后续业务提交增量 0
            bar_rev = threading.Barrier(2, timeout=10)
            rev_first_done = threading.Event()
            rev_race: dict = {}
            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         attempt_no=1, nonce="n-barrier-rev", connection_id="conn-1", binding_generation=new_gen, task_id=t_p)

            def _do_revoke_first() -> None:
                bar_rev.wait()
                s_p.set_operation_grant(_gp(s_p, "revoke_binding"))
                s_p.revoke_binding(role="kimicode", reason="barrier-revoke", actor="codex")
                rev_first_done.set()

            def _do_inflight_claim() -> None:
                bar_rev.wait()
                rev_first_done.wait(timeout=5)
                rev_race["claim"] = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n-barrier-rev')

            tr_a = threading.Thread(target=_do_revoke_first)
            tr_b = threading.Thread(target=_do_inflight_claim)
            tr_a.start(); tr_b.start(); tr_a.join(timeout=15); tr_b.join(timeout=15)
            self.assertTrue(rev_race["claim"]["isError"])
            with closing(_ro_sqlite(r_p / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM attempts WHERE task_id=?", (t_p,)).fetchone()[0], 0)

            # 新代次目标会话完成 查单 / 领单 / 交回 3/3 + 重复交回幂等无第二条有效交回
            s_p.set_operation_grant(_gp(s_p, "bind"))
            final_reg = s_p.bind(role="kimicode", host="hkw", session_id="skw-target", account="a", workspace=str(w_p),
                                 host_version="1", harness="kimicode", transport="mcp-claim", verified=True,
                                 evidence=_ev("hkw", "skw-target"))
            final_gen = str(final_reg["binding"]["generation"])
            _register("conn-final", final_gen)
            _write_proof(proof_db, conv_good, "trisession_list_tasks", {"taskId": t_p},
                         nonce="n-ok-list", connection_id="conn-final", binding_generation=final_gen, task_id=t_p)
            r_list = _call_mcp("trisession_list_tasks", {"taskId": t_p}, proof_nonce='n-ok-list', conn_id="conn-final")
            self.assertFalse(r_list.get("isError", False))

            _write_proof(proof_db, conv_good, "trisession_claim_task", {"taskId": t_p},
                         nonce="n-ok-claim", connection_id="conn-final", binding_generation=final_gen, task_id=t_p,
                         attempt_no=1)
            r_claim = _call_mcp("trisession_claim_task", {"taskId": t_p}, proof_nonce='n-ok-claim', conn_id="conn-final")
            self.assertFalse(r_claim.get("isError", False), r_claim)
            claim_data = json.loads(r_claim["content"][0]["text"])

            ev_ok = w_p / "final.log"
            ev_ok.write_text("ok-final", encoding="utf-8")
            sub_args = {
                "taskId": t_p, "claimReceiptId": claim_data["claimReceiptId"],
                "summary": "final-gen-submit",
                "assertions": [{"name": "ok", "passed": True}],
                "evidence": [{"path": str(ev_ok), "sha256": _sha256_file(ev_ok)}],
                "artifacts": [{"id": "final.log", "path": str(ev_ok), "sha256": _sha256_file(ev_ok)}],
                "runNo": 1,
            }
            _write_proof(proof_db, conv_good, "trisession_submit_result", sub_args,
                         nonce="n-ok-sub1", connection_id="conn-final", binding_generation=final_gen, task_id=t_p,
                         attempt_no=1)
            r_sub1 = _call_mcp("trisession_submit_result", sub_args, proof_nonce='n-ok-sub1', conn_id="conn-final")
            self.assertFalse(r_sub1.get("isError", False))
            _write_proof(proof_db, conv_good, "trisession_submit_result", sub_args,
                         nonce="n-ok-sub2", connection_id="conn-final", binding_generation=final_gen, task_id=t_p,
                         attempt_no=1)
            r_sub2 = _call_mcp("trisession_submit_result", sub_args, proof_nonce='n-ok-sub2', conn_id="conn-final")
            self.assertFalse(r_sub2.get("isError", False))
            sub1_body = json.loads(r_sub1["content"][0]["text"])
            sub2_body = json.loads(r_sub2["content"][0]["text"])
            self.assertEqual(sub2_body.get("receiptId"), sub1_body.get("receiptId"))
            with closing(_ro_sqlite(r_p / "real" / "hub.sqlite3")) as conn:
                hb_rows = conn.execute(
                    "SELECT count(*) FROM receipts WHERE task_id=? AND kind='handback' AND state='accepted'",
                    (t_p,),
                ).fetchone()[0]
            self.assertEqual(hb_rows, 1)

            record["cases"]["sessionBindingAndProofs"] = {
                "denialsCount": len(denials),
                "denials": denials,
                "barrierRevokeBlockedCode": rev_race["claim"]["_meta"]["errorCode"],
                "finalGeneration": final_gen,
                "newGenLifecycle": {"list": True, "claim": True, "submit": True, "acceptedHandbacksAfterReplay": hb_rows},
            }
            _write_closure_record("item3-identity-trust", record)

    # =========================================================================
    # 4. v2.4 状态投影、证据漂移与草稿归属（经 run_teamup.cmd + Edge CDP）
    # =========================================================================
    def test_r4_item4_v24_projection_drift_and_draft_isolation(self) -> None:
        record: dict = {"item": "item4_v24_projection_drift_and_draft_isolation", "cases": {}}
        ev_dir = _closure_evidence_dir()
        token = "r4-v24-secret-token-never-leak"

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            root = tmp / "state"
            cfg = tmp / "config"
            ws = tmp / "ws"
            cfg.mkdir(parents=True)
            ws.mkdir(parents=True)

            roles = ["codex", "dsh", "kimicode", "kimiwork", "opencode", "zcode", "antigravity"]
            svc = Service(root, build_registry(root / "synthetic", cfg, mode="synthetic"), source="synthetic")
            for role in roles:
                host, sid, harness, _ = BINDINGS[role]
                svc.bind(**binding_payload(
                    role, host, sid, harness,
                    "self" if role == "codex" else "mcp-claim",
                    workspace=str(ws),
                ))

            plan_7 = [
                {"participant": r, "harness": BINDINGS[r][2], "session": r,
                 "task_role": "publish" if r == "codex" else "branch",
                 "write_scope": "scope:merge" if r == "codex" else "scope:branch"}
                for r in roles
            ]
            t_main = svc.create_task(title="v24-e2e-7cards", scope="r4-v24", plan=plan_7, allow_multiple=True)["task"]["task_id"]

            # 准备工件/顶层证据/嵌套断言证据文件
            art_f = ws / "dsh-art.md"
            art_f.write_text("dsh-artifact-v1", encoding="utf-8")
            ev_top = ws / "dsh-top.log"
            ev_top.write_text("dsh-top-ev-v1", encoding="utf-8")
            ev_nest = ws / "dsh-nest.log"
            ev_nest.write_text("dsh-nest-ev-v1", encoding="utf-8")
            other_f = ws / "other.log"
            other_f.write_text("other-ok", encoding="utf-8")
            secret_msg_body = "CONFIDENTIAL_BODY_NEVER_IN_DOM_9911"

            # 启动同包 BoardApp 与 run_teamup.cmd 代理
            board_port = _free_port()
            proxy_port = _free_port()
            app = BoardApp(root, cfg, token=token, mode="synthetic", source="synthetic")
            handler_cls = type("R4BoardHandler", (_Handler,), {"app": app})
            board_srv = _LoopServer(("127.0.0.1", board_port), handler_cls)
            threading.Thread(target=board_srv.serve_forever, daemon=True).start()
            proxy_proc = _start_teamup_cmd(board_port, t_main, proxy_port, token, tmp / "run_teamup.log")

            # 启动 Edge CDP
            cdp_port = _free_port()
            edge_profile = tmp / "edge-profile"
            edge_proc = subprocess.Popen(
                [window_timing.EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
                 f"--user-data-dir={edge_profile}", f"--remote-debugging-port={cdp_port}",
                 "--remote-allow-origins=*",
                 "--window-size=1280,900", f"http://127.0.0.1:{proxy_port}/"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

            try:
                cdp = window_timing.CDP(cdp_port)
                cdp.call("Page.enable")
                cdp.call("Runtime.enable")
                # 等待初始 7/7 卡就绪
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if cdp.eval("document.querySelectorAll('.agent-card').length") == 7:
                        break
                    time.sleep(0.1)
                self.assertEqual(cdp.eval("document.querySelectorAll('.agent-card').length"), 7)
                # 验证同源
                origin = cdp.eval("window.location.origin")
                self.assertEqual(origin, f"http://127.0.0.1:{proxy_port}")

                def _wait_stage(expected_label: str, *, expected_ver: str | None = None,
                                timeout_s: float = 5.0) -> dict:
                    t0 = time.monotonic()
                    deadline_s = t0 + timeout_s
                    while time.monotonic() < deadline_s:
                        code_p, body_p = _http_json(f"http://127.0.0.1:{proxy_port}/api/board/snapshot")
                        dom_state = cdp.eval(
                            "(() => { const c = document.querySelector('.agent-card[data-role=\"dsh\"]');"
                            "if (!c) return null;"
                            "const b = c.querySelector('.status-badge');"
                            "const a = c.querySelector('.artifact-line');"
                            "return {status: b ? b.textContent.trim() : '', art: a ? a.textContent.trim() : '', "
                            "cls: a ? a.className : ''}; })()"
                        )
                        if (
                            code_p == 200
                            and isinstance(dom_state, dict)
                            and dom_state.get("status") == expected_label
                            and (expected_ver is None or f"verification-{expected_ver}" in dom_state.get("cls", ""))
                        ):
                            sec = round(time.monotonic() - t0, 3)
                            dsh_api = next(
                                (a for a in body_p["snapshot"]["agents"] if a["role"] == "dsh"), {}
                            )
                            return {"seconds": sec, "proxyStatus": dsh_api.get("status"),
                                    "proxyVerification": dsh_api.get("verification"), "dom": dom_state}
                        time.sleep(0.1)
                    raise AssertionError(f"DOM 未在 {timeout_s}s 内更新到 {expected_label}")

                # --- 4A. 端到端 4 阶段（同一任务 t_main，同一尝试 a1，每步 <=5s） ---
                stages: dict = {}
                ep_dsh = {"endpointId": "dsh", "sessionKey": "dsh", "host": BINDINGS["dsh"][0],
                          "sessionId": BINDINGS["dsh"][1], "workspace": str(ws), "roots": [str(ws)]}
                # 阶段 1：领取执行
                clm_dsh = svc.claim_mcp_task(endpoint=ep_dsh, task_id=t_main)
                stages["claimed"] = _wait_stage("执行中")
                self.assertLessEqual(stages["claimed"]["seconds"], 5.0)
                svc.send_message(task_id=t_main, from_role="codex", to_role="dsh",
                                 kind="question", body=secret_msg_body)
                # 阶段 2：交回（含工件 + 顶层证据 + 嵌套断言证据）
                sub_dsh = svc.submit_mcp_result(
                    endpoint=ep_dsh, task_id=t_main, claim_receipt_id=clm_dsh["claimReceiptId"],
                    summary="dsh done",
                    assertions=[{"name": "nested-check", "passed": True,
                                 "evidence": [{"path": str(ev_nest), "sha256": _sha256_file(ev_nest)}]}],
                    evidence=[{"path": str(ev_top), "sha256": _sha256_file(ev_top)}],
                    artifacts=[{"id": "dsh-art", "name": "dsh-art.md",
                                "path": str(art_f), "sha256": _sha256_file(art_f)}],
                    run_no=1,
                )
                stages["handed_back"] = _wait_stage("已交回", expected_ver="match")
                self.assertLessEqual(stages["handed_back"]["seconds"], 5.0)
                # 阶段 3：评审待终验
                svc.review(task_id=t_main, role="dsh", decision="accept", attempt_no=1,
                           handback_id=sub_dsh["receipt"]["receipt_id"], actor="codex")
                stages["reviewed"] = _wait_stage("已评审待终验", expected_ver="match")
                self.assertLessEqual(stages["reviewed"]["seconds"], 5.0)
                # 阶段 4：其余分支交回评审 + 终验
                svc.dispatch(task_id=t_main, roles=["codex"])
                hbc = svc.handback(
                    task_id=t_main, role="codex", attempt_no=1, handback_state="final",
                    summary="c", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(other_f), "sha256": _sha256_file(other_f)}],
                    run_no=1, authorized_roots=[str(ws)], actor="codex",
                )["receipt"]
                svc.review(task_id=t_main, role="codex", decision="accept", attempt_no=1, handback_id=hbc["receipt_id"])
                for r_ext in ("kimicode", "kimiwork", "opencode", "zcode", "antigravity"):
                    ep_x = {"endpointId": r_ext, "sessionKey": r_ext, "host": BINDINGS[r_ext][0],
                            "sessionId": BINDINGS[r_ext][1], "workspace": str(ws), "roots": [str(ws)]}
                    c_x = svc.claim_mcp_task(endpoint=ep_x, task_id=t_main)
                    s_x = svc.submit_mcp_result(
                        endpoint=ep_x, task_id=t_main, claim_receipt_id=c_x["claimReceiptId"],
                        summary=f"{r_ext} ok", assertions=[{"name": "ok", "passed": True}],
                        evidence=[{"path": str(other_f), "sha256": _sha256_file(other_f)}], run_no=1,
                    )
                    svc.review(task_id=t_main, role=r_ext, decision="accept", attempt_no=1,
                               handback_id=s_x["receipt"]["receipt_id"])
                svc.accept_task(task_id=t_main, actor="codex")
                stages["accepted"] = _wait_stage("已验收", expected_ver="match")
                self.assertLessEqual(stages["accepted"]["seconds"], 5.0)
                if ev_dir is not None:
                    shot = cdp.call("Page.captureScreenshot", {"format": "png"})
                    (ev_dir / "v24-accepted.png").write_bytes(base64.b64decode(shot["data"]))

                # 验证脱敏：API 与 DOM 均不含 token、原始 session_id、原始消息正文
                dom_full = cdp.eval("document.documentElement.outerHTML") or ""
                _, api_snap = _http_json(f"http://127.0.0.1:{proxy_port}/api/board/snapshot")
                api_text = json.dumps(api_snap, ensure_ascii=False)
                for forbidden in (token, BINDINGS["dsh"][1], secret_msg_body):
                    self.assertNotIn(forbidden, dom_full)
                    self.assertNotIn(forbidden, api_text)

                # 验证只读：写方法返回 405 且账本 seq 增量 0
                with closing(_ro_sqlite(root / "synthetic" / "hub.sqlite3")) as conn:
                    seq_before_write = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
                write_codes = {}
                for m_name in ("POST", "PUT", "DELETE"):
                    w_code, _ = _http_json(f"http://127.0.0.1:{proxy_port}/api/board/snapshot", method=m_name)
                    write_codes[m_name] = w_code
                    self.assertEqual(w_code, 405)
                with closing(_ro_sqlite(root / "synthetic" / "hub.sqlite3")) as conn:
                    seq_after_write = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
                self.assertEqual(seq_before_write, seq_after_write)

                record["cases"]["endToEndStages"] = {
                    "stages": stages,
                    "allWithin5s": all(v["seconds"] <= 5.0 for v in stages.values()),
                    "writeMethod405": write_codes,
                    "ledgerSeqDeltaOnWriteMethods": seq_after_write - seq_before_write,
                    "desensitizationLeaks": 0,
                }

                # --- 4B. 暂停 + 旧回执重放（旧尝试回执推进 0） ---
                for r_all in roles:
                    confirm_attempt_stop(svc, t_main, r_all, 1)
                t_old_replay = svc.create_task(title="old-receipt-replay", scope="r4-old", plan=plan_7, allow_multiple=True)["task"]["task_id"]
                c_a1 = svc.claim_mcp_task(endpoint=ep_dsh, task_id=t_old_replay)
                s_a1 = svc.submit_mcp_result(
                    endpoint=ep_dsh, task_id=t_old_replay, claim_receipt_id=c_a1["claimReceiptId"],
                    summary="a1", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(other_f), "sha256": _sha256_file(other_f)}], run_no=1,
                )
                svc.review(task_id=t_old_replay, role="dsh", decision="accept", attempt_no=1,
                           handback_id=s_a1["receipt"]["receipt_id"])
                confirm_attempt_stop(svc, t_old_replay, "dsh", 1)
                # 开启 a2 执行中（不交回），验证代理 API 与 DOM 不会被 a1 旧回执推进
                svc.claim_mcp_task(endpoint={**ep_dsh, "endpointId": "dsh-a2"}, task_id=t_old_replay)
                _, old_snap = _http_json(f"http://127.0.0.1:{proxy_port}/api/board/snapshot?task={t_old_replay}")
                dsh_a2 = next(a for a in old_snap["snapshot"]["agents"] if a["role"] == "dsh")
                self.assertEqual(dsh_a2["activity"]["state"], "executing")
                self.assertEqual(dsh_a2["changes"], [])
                # 暂停 1 次：对 a2 触发超时暂停 -> 代理显「暂停待停写」+ Needs you 保锁提示
                svc.timeout(task_id=t_old_replay, role="dsh", attempt_no=2)
                _, p_snap = _http_json(f"http://127.0.0.1:{proxy_port}/api/board/snapshot?task={t_old_replay}")
                _, p_needs = _http_json(f"http://127.0.0.1:{proxy_port}/api/needs-you?task={t_old_replay}")
                dsh_p = next(a for a in p_snap["snapshot"]["agents"] if a["role"] == "dsh")
                self.assertEqual(dsh_p["status"], "暂停待停写")
                self.assertTrue(any(n["kind"] == "paused" for n in p_needs["items"]))
                confirm_attempt_stop(svc, t_old_replay, "dsh", 2)
                record["cases"]["pauseAndOldReceiptReplay"] = {
                    "oldReceiptAdvancedCurrentState": 0,
                    "a2State": dsh_a2["activity"]["state"],
                    "pausedStatus": dsh_p["status"],
                    "pausedNeedCount": sum(1 for n in p_needs["items"] if n["kind"] == "paused"),
                }

                # --- 4C. 三类历史漂移 3/3 + 未变对照 1/1 + 重启代理与刷新复查 3/3 ---
                drift_tasks: dict[str, tuple[str, Path, str, str]] = {}
                for kind_name in ("artifact", "top_evidence", "nested_evidence", "unchanged"):
                    d_dir = ws / f"drift-{kind_name}"
                    d_dir.mkdir()
                    f_a = d_dir / "a.md"; f_a.write_text(f"art-{kind_name}", encoding="utf-8")
                    f_t = d_dir / "t.log"; f_t.write_text(f"top-{kind_name}", encoding="utf-8")
                    f_n = d_dir / "n.log"; f_n.write_text(f"nest-{kind_name}", encoding="utf-8")
                    t_d = svc.create_task(
                        title=f"drift-{kind_name}", scope=f"drift-{kind_name}",
                        plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
                        allow_multiple=True,
                    )["task"]["task_id"]
                    svc.dispatch(task_id=t_d, roles=["codex"])
                    hb_d = svc.handback(
                        task_id=t_d, role="codex", attempt_no=1, handback_state="final",
                        summary=kind_name,
                        assertions=[{"name": "chk", "passed": True,
                                     "evidence": [{"path": str(f_n), "sha256": _sha256_file(f_n)}]}],
                        evidence=[{"path": str(f_t), "sha256": _sha256_file(f_t)}],
                        artifacts=[{"id": "a.md", "name": "a.md", "path": str(f_a), "sha256": _sha256_file(f_a)}],
                        run_no=1, authorized_roots=[str(ws)], actor="codex",
                    )["receipt"]
                    svc.review(task_id=t_d, role="codex", decision="accept", attempt_no=1, handback_id=hb_d["receipt_id"])
                    svc.accept_task(task_id=t_d, actor="codex")
                    confirm_attempt_stop(svc, t_d, "codex", 1)
                    reg_sha = {
                        "artifact": _sha256_file(f_a),
                        "top_evidence": _sha256_file(f_t),
                        "nested_evidence": _sha256_file(f_n),
                    }
                    if kind_name == "artifact":
                        f_a.write_text("MUTATED-ARTIFACT", encoding="utf-8")
                    elif kind_name == "top_evidence":
                        f_t.write_text("MUTATED-TOP-EV", encoding="utf-8")
                    elif kind_name == "nested_evidence":
                        f_n.write_text("MUTATED-NEST-EV", encoding="utf-8")
                    drift_tasks[kind_name] = (t_d, d_dir, hb_d["receipt_id"], json.dumps(reg_sha))

                def _check_drift(proxy_p: int, check_dom: bool) -> dict:
                    out_d: dict = {}
                    for kind_name, (t_d, _dir, rcp_id, reg_sha_json) in drift_tasks.items():
                        _, sn = _http_json(f"http://127.0.0.1:{proxy_p}/api/board/snapshot?task={t_d}")
                        ag_c = next(a for a in sn["snapshot"]["agents"] if a["role"] == "codex")
                        if kind_name == "unchanged":
                            self.assertEqual(ag_c["status"], "已验收")
                            self.assertEqual(ag_c["verification"], "match")
                        else:
                            self.assertEqual(ag_c["status"], "历史已验收 · 当前待核")
                            self.assertEqual(ag_c["verification"], "mismatch")
                            if kind_name in ("top_evidence", "nested_evidence"):
                                # 单项未变工件仍展示 match，整份交付展示 mismatch
                                art_items = [c for c in ag_c["changes"] if str(c["ref"]).startswith("ART-")]
                                self.assertTrue(art_items and art_items[0]["verification"] == "match")
                        # SQLite 只读校验历史验收事件仍 1、原回执登记 SHA 不改写
                        with closing(_ro_sqlite(root / "synthetic" / "hub.sqlite3")) as conn:
                            ev_cnt = conn.execute(
                                "SELECT count(*) FROM events WHERE task_id=? AND type='task.accepted'", (t_d,)
                            ).fetchone()[0]
                            rcp_row = dict(conn.execute("SELECT artifacts_json, evidence_json, assertions_json FROM receipts WHERE receipt_id=?", (rcp_id,)).fetchone())
                        self.assertEqual(ev_cnt, 1)
                        orig = json.loads(reg_sha_json)
                        self.assertEqual(json.loads(rcp_row["artifacts_json"])[0]["sha256"].lower(), orig["artifact"])
                        self.assertEqual(json.loads(rcp_row["evidence_json"])[0]["sha256"].lower(), orig["top_evidence"])
                        self.assertEqual(json.loads(rcp_row["assertions_json"])[0]["evidence"][0]["sha256"].lower(), orig["nested_evidence"])
                        dom_detail = ""
                        if check_dom:
                            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{proxy_p}/?task={t_d}"})
                            time.sleep(0.9)
                            cdp.eval("document.querySelector('.agent-card[data-role=\"codex\"]')?.click()")
                            time.sleep(0.3)
                            dom_card = cdp.eval(
                                "document.querySelector('.agent-card[data-role=\"codex\"] .status-badge')?.textContent?.trim()"
                            )
                            dom_detail = cdp.eval("document.querySelector('#drawer-content')?.textContent || ''") or ""
                            if kind_name == "unchanged":
                                self.assertEqual(dom_card, "已验收")
                            else:
                                self.assertEqual(dom_card, "历史已验收 · 当前待核")
                                self.assertIn("历史已验收 · 当前待核", dom_detail)
                                if kind_name == "nested_evidence" and ev_dir is not None:
                                    shot_d = cdp.call("Page.captureScreenshot", {"format": "png"})
                                    (ev_dir / "v24-drift.png").write_bytes(base64.b64decode(shot_d["data"]))
                        out_d[kind_name] = {
                            "status": ag_c["status"], "verification": ag_c["verification"],
                            "acceptEvents": ev_cnt, "registeredShaUnchanged": True,
                            "drawerConfirmed": ("历史已验收 · 当前待核" in dom_detail) if (check_dom and kind_name != "unchanged") else True,
                        }
                    return out_d

                drift_before_restart = _check_drift(proxy_port, check_dom=True)
                # 重启代理与刷新页面复查 3/3
                window_timing.stop_window(proxy_proc)
                proxy_proc = _start_teamup_cmd(board_port, t_main, proxy_port, token, tmp / "run_teamup.log")
                drift_after_restart = _check_drift(proxy_port, check_dom=True)
                record["cases"]["historyDrift"] = {
                    "beforeRestart": drift_before_restart,
                    "afterRestart": drift_after_restart,
                }

                # --- 4D. 草稿归属（无待办 -> 首条待办 -> 清空 2/2 + 刷新 1/1 + 切任务/切来源 0 串单） ---
                t_draft = svc.create_task(title="draft-stay-test", scope="draft", plan=plan_7, allow_multiple=True)["task"]["task_id"]
                t_other = svc.create_task(title="draft-other-task", scope="draft2", plan=plan_7, allow_multiple=True)["task"]["task_id"]
                cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{proxy_port}/?task={t_draft}"})
                time.sleep(0.9)
                # 1) 无待办时写入草稿
                cdp.eval(
                    "(() => { const i = document.querySelector('#composer-input');"
                    "i.value = 'draft-stable-check-01';"
                    "document.querySelector('#queue-submit').click(); })()"
                )
                time.sleep(0.2)
                self.assertIn("draft-stable-check-01", cdp.eval("document.querySelector('#queue-list').textContent"))
                # 2) 出现首条待办（dsh 领单后超时暂停触发 paused 待办）-> 草稿保留 (1/2)
                svc.claim_mcp_task(endpoint=ep_dsh, task_id=t_draft)
                svc.timeout(task_id=t_draft, role="dsh", attempt_no=1)
                deadline_n = time.monotonic() + 5.0
                while time.monotonic() < deadline_n:
                    if not cdp.eval("document.querySelector('#needs-top').hidden"):
                        break
                    time.sleep(0.15)
                self.assertFalse(cdp.eval("document.querySelector('#needs-top').hidden"))
                self.assertIn("draft-stable-check-01", cdp.eval("document.querySelector('#queue-list').textContent"))
                # 3) 清空待办（公开 stop_confirm 释放暂停）-> 草稿仍保留 (2/2)
                confirm_attempt_stop(svc, t_draft, "dsh", 1)
                deadline_c = time.monotonic() + 5.0
                while time.monotonic() < deadline_c:
                    if cdp.eval("document.querySelector('#needs-top').hidden"):
                        break
                    time.sleep(0.15)
                self.assertTrue(cdp.eval("document.querySelector('#needs-top').hidden"))
                self.assertIn("draft-stable-check-01", cdp.eval("document.querySelector('#queue-list').textContent"))
                # 4) 刷新页面 -> 草稿读回 1/1
                cdp.call("Page.reload")
                time.sleep(0.9)
                self.assertIn("draft-stable-check-01", cdp.eval("document.querySelector('#queue-list').textContent"))
                # 5) 切换任务 -> 无串单
                cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{proxy_port}/?task={t_other}"})
                time.sleep(0.9)
                other_q_text = cdp.eval("document.querySelector('#queue-list').textContent") or ""
                self.assertNotIn("draft-stable-check-01", other_q_text)
                # 6) 切换来源（同端口换 real 来源 BoardApp）-> 无串单
                from trisession.admin_auth import get_current_windows_token_identity as _cur_tok_4, sign_operation_grant as _sign_g4
                sec_r4 = "r4-item4-real-secret"
                lid_r4 = "LEDGER-R4-ITEM4"
                (cfg / "deployment.json").write_text(json.dumps({
                    "deployment_id": "DEP-R4-ITEM4",
                    "ledger_instance_id": lid_r4,
                    "state_root": str(root),
                    "service_sid": _cur_tok_4().user_sid or "S-1-5-21-3333-4444-5555-500",
                    "allowed_admin_sids": ["S-1-5-21-3333-4444-5555-500"],
                    "trusted_issuers": {
                        "r4-item4-issuer": {
                            "fingerprint_sha256": hashlib.sha256(sec_r4.encode("utf-8")).hexdigest(),
                            "key_material": sec_r4,
                            "allowed_roles": ["codex"],
                        }
                    },
                    "allowed_material_fingerprints": [],
                }), encoding="utf-8")
                svc_r_src = Service(root, build_registry(root / "real", cfg, mode="native"), source="real", trusted_config_owners=[_r4_cur_tok().user_sid])

                def _gr4(action: str) -> dict:
                    _, lg = svc_r_src._read_live_control_state()
                    br = svc_r_src.binding("codex") or {}
                    return _sign_g4(
                        secret=sec_r4, issuer_id="r4-item4-issuer", role="codex", action=action,
                        ledger_id=lid_r4, control_generation=lg,
                        binding_generation=str(br.get("generation") or "0"),
                    )

                svc_r_src.set_operation_grant(_gr4("bind"))
                svc_r_src.bind(role="codex", host="hc-r", session_id="sc-r", account="a", workspace=str(ws / "r-only"),
                               host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc-r", "sc-r"))
                svc_r_src.set_operation_grant(_gr4("create_task"))
                t_real_src = svc_r_src.create_task(
                    title="real-source-isolation", plan=[{"participant": "codex"}],
                )["task"]["task_id"]
                board_srv.shutdown(); board_srv.server_close()
                app_real = BoardApp(root, cfg, token=token, mode="native", source="real")
                board_srv = _LoopServer(("127.0.0.1", board_port), type("R4RealBoardH", (_Handler,), {"app": app_real}))
                threading.Thread(target=board_srv.serve_forever, daemon=True).start()
                cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{proxy_port}/?task={t_real_src}"})
                time.sleep(0.9)
                real_src_q = cdp.eval("document.querySelector('#queue-list').textContent") or ""
                self.assertNotIn("draft-stable-check-01", real_src_q)
                # 切回合成来源 BoardApp 继续断连与 420px 测试
                board_srv.shutdown(); board_srv.server_close()
                board_srv = _LoopServer(("127.0.0.1", board_port), handler_cls)
                threading.Thread(target=board_srv.serve_forever, daemon=True).start()

                # --- 4E. 首次断连 0 卡 + 已有 7 卡断连 <=5s 离线保 7 卡 0 在线灯 + 恢复 <=5s + 420px/DPR2 ---
                dead_board_port = _free_port()
                dead_proxy_port = _free_port()
                dead_proxy = _start_teamup_cmd(dead_board_port, t_main, dead_proxy_port, token, tmp / "dead_proxy.log")
                try:
                    cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{dead_proxy_port}/"})
                    time.sleep(1.0)
                    first_off_cards = cdp.eval("document.querySelectorAll('.agent-card').length")
                    first_off_health = cdp.eval("document.querySelector('#health-badge').classList.contains('is-offline')")
                    self.assertEqual(first_off_cards, 0)
                    self.assertTrue(first_off_health)
                finally:
                    window_timing.stop_window(dead_proxy)

                # 切回正常 7 卡页，测断连与恢复
                cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{proxy_port}/?task={t_main}"})
                deadline_7 = time.monotonic() + 6.0
                while time.monotonic() < deadline_7:
                    if (cdp.eval("document.querySelectorAll('.agent-card').length") == 7
                            and not cdp.eval("document.querySelector('#health-badge').classList.contains('is-offline')")):
                        break
                    time.sleep(0.1)
                self.assertEqual(cdp.eval("document.querySelectorAll('.agent-card').length"), 7)

                # 420px / DPR2 检查 7/7 卡与无横向溢出
                cdp.call("Emulation.setDeviceMetricsOverride", {
                    "width": 420, "height": 900, "deviceScaleFactor": 2, "mobile": True,
                })
                time.sleep(0.4)
                narrow_cards = cdp.eval("document.querySelectorAll('.agent-card').length")
                narrow_overflow = cdp.eval("document.documentElement.scrollWidth > window.innerWidth")
                self.assertEqual(narrow_cards, 7)
                self.assertFalse(narrow_overflow)
                if ev_dir is not None:
                    shot_n = cdp.call("Page.captureScreenshot", {"format": "png"})
                    (ev_dir / "v24-narrow-420.png").write_bytes(base64.b64decode(shot_n["data"]))
                cdp.call("Emulation.clearDeviceMetricsOverride")

                # 断开上游 BoardApp -> <=5s 离线、保留 7/7 卡、在线灯 0
                t_disc = time.monotonic()
                board_srv.shutdown(); board_srv.server_close()
                while time.monotonic() - t_disc < 5.0:
                    if cdp.eval("document.querySelector('#health-badge').classList.contains('is-offline')"):
                        break
                    time.sleep(0.1)
                disc_sec = round(time.monotonic() - t_disc, 3)
                self.assertTrue(cdp.eval("document.querySelector('#health-badge').classList.contains('is-offline')"))
                self.assertLessEqual(disc_sec, 5.0)
                disc_cards = cdp.eval("document.querySelectorAll('.agent-card').length")
                disc_online_dots = cdp.eval("document.querySelectorAll('.online-dot.is-online').length")
                self.assertEqual(disc_cards, 7)
                self.assertEqual(disc_online_dots, 0)

                # 重启上游 BoardApp -> <=5s 恢复在线
                t_rec = time.monotonic()
                board_srv = _LoopServer(("127.0.0.1", board_port), handler_cls)
                threading.Thread(target=board_srv.serve_forever, daemon=True).start()
                while time.monotonic() - t_rec < 5.0:
                    if not cdp.eval("document.querySelector('#health-badge').classList.contains('is-offline')"):
                        break
                    time.sleep(0.1)
                rec_sec = round(time.monotonic() - t_rec, 3)
                self.assertFalse(cdp.eval("document.querySelector('#health-badge').classList.contains('is-offline')"))
                self.assertLessEqual(rec_sec, 5.0)

                record["cases"]["draftDisconnectAndNarrow"] = {
                    "draftKeptAcrossNeedsTransitions": "2/2",
                    "draftReloadPreserved": "1/1",
                    "crossTaskLeak": 0,
                    "crossSourceLeak": 0,
                    "firstDisconnectCards": first_off_cards,
                    "disconnectSeconds": disc_sec,
                    "disconnectCardsPreserved": disc_cards,
                    "disconnectOnlineDots": disc_online_dots,
                    "recoverySeconds": rec_sec,
                    "narrow420Dpr2Cards": narrow_cards,
                    "narrow420Dpr2HorizontalOverflow": narrow_overflow,
                }
                _write_closure_record("item4-v24-e2e", record)
            finally:
                window_timing.stop_window(edge_proc)
                window_timing.stop_window(proxy_proc)
                try:
                    board_srv.shutdown()
                    board_srv.server_close()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
