"""Team up R5 专项闭环验收：Windows 管理身份、首次登记维护、真实模式停写保锁、祖先联接改向与 v2.4 细项补证。

当通过 Run-Acceptance.ps1 / run_unified_acceptance.py 运行（存在 TRISESSION_RUN_ID）时，
自动将脱敏原始实测 JSON 写入同批 evidence/r5-closure/ 目录，由外层 EVIDENCE.sha256 同批封存。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from trisession.adapters import build_registry
from trisession.admin_auth import (
    AdminTokenContext,
    get_current_windows_token_identity as read_current_process_token,
    sign_operation_grant,
)
from trisession.core import DomainError, Service
import verify_windows_isolation as win_iso


def _ev(host: str, session_id: str) -> dict[str, Any]:
    return {"host": host, "session_id": session_id, "verified_by": "r5-isolated-fixture"}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().lower()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def _ro_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _write_r5_evidence(name: str, payload: dict[str, Any]) -> None:
    run_id = os.environ.get("TRISESSION_RUN_ID", "").strip()
    temp_dir = os.environ.get("TEMP", "").strip()
    if not run_id or not temp_dir:
        return
    ev_dir = Path(temp_dir).resolve().parent / "evidence" / "r5-closure"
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


def _write_deployment(
    cfg_dir: Path,
    *,
    deployment_id: str,
    ledger_id: str,
    state_root: Path,
    admin_sids: list[str],
    issuer_id: str,
    issuer_secret: str,
    allowed_fps: list[str],
    allowed_roles: list[str] | None = None,
    service_sid: str = "",
    stop_observer: dict[str, str] | None = None,
) -> Path:
    from trisession.admin_auth import get_current_windows_token_identity as _cur_tok

    cfg_dir.mkdir(parents=True, exist_ok=True)
    dep_path = cfg_dir / "deployment.json"
    eff_svc_sid = service_sid or _cur_tok().user_sid or "S-1-5-21-1000-1000-1000-500"
    dep_path.write_text(
        json.dumps(
            {
                "deployment_id": deployment_id,
                "ledger_instance_id": ledger_id,
                "state_root": str(state_root),
                "service_sid": eff_svc_sid,
                "allowed_admin_sids": admin_sids,
                "trusted_issuers": {
                    issuer_id: {
                        "fingerprint_sha256": _sha256_text(issuer_secret),
                        "key_material": issuer_secret,
                        "allowed_roles": allowed_roles or ["codex", "antigravity", "stop_observer"],
                        **({"stop_observer": stop_observer} if stop_observer is not None else {}),
                    }
                },
                "allowed_material_fingerprints": allowed_fps,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return dep_path


def _make_grant(
    svc: Service,
    *,
    secret: str,
    issuer_id: str,
    role: str,
    action: str,
    ledger_id: str,
    task_id: str = "",
    root_gen: int = 0,
    control_gen_override: int | None = None,
    binding_gen_override: str | None = None,
) -> dict[str, Any]:
    _, live_gen = svc._read_live_control_state()
    b_row = svc.binding(role) or {}
    mat_sha = ""
    sess_dig = ""
    if action == "accept_task":
        tr = svc.acceptor_trust_root() or {}
        mat_sha = str(tr.get("token_sha256") or "")
        if b_row:
            sess_dig = Service.codex_session_digest(str(b_row.get("host") or ""), str(b_row.get("session_id") or ""))
    _dep_cur, _ = svc._load_deployment()
    _dep_id = str((_dep_cur or {}).get("deployment_id") or "")
    return sign_operation_grant(
        secret=secret,
        issuer_id=issuer_id,
        role=role,
        action=action,
        ledger_id=ledger_id,
        deployment_id=_dep_id,
        control_generation=live_gen if control_gen_override is None else control_gen_override,
        binding_generation=str(b_row.get("generation") or "0") if binding_gen_override is None else binding_gen_override,
        task_id=task_id,
        root_generation=root_gen,
        material_sha256=mat_sha,
        session_digest=sess_dig,
    )


def _sign_stop_evidence(
    evidence: dict[str, Any],
    *,
    ledger_id: str,
    issuer_secret: str,
) -> dict[str, Any]:
    """按 core.py 全字段规范为停写读回证据签名（覆盖 pendingWrites / 时间戳 / children 等核心结论字段）。"""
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
            "expectedSubtaskIds": list(out.get("expectedSubtaskIds") or [])
            if isinstance(out.get("expectedSubtaskIds"), list) else [],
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
        issuer_secret.encode("utf-8"), obs_canon.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return out


def _signed_stop_payload(
    *,
    task_id: str,
    role: str,
    attempt_no: int,
    host: str,
    session_id: str,
    binding_gen: str,
    ledger_id: str,
    issuer_id: str,
    issuer_secret: str,
    observer_type: str = "host_bridge_observer",
    base_ts: datetime | None = None,
) -> dict[str, Any]:
    t0 = base_ts or (datetime.now(timezone.utc) + timedelta(seconds=2))
    t1 = t0 + timedelta(seconds=1)
    t2 = t1 + timedelta(seconds=1)
    sc = {
        "taskId": task_id,
        "role": role,
        "attemptId": str(attempt_no),
        "host": host,
        "sessionId": session_id,
    }
    h_ev = f"OBS-H-{task_id[-4:]}-{attempt_no}"
    c_ev = f"OBS-C-{task_id[-4:]}-{attempt_no}"
    r_ev = f"OBS-R-{task_id[-4:]}-{attempt_no}"
    raw = {
        "hostEventId": h_ev,
        "stoppedAt": t0.isoformat(),
        **sc,
        "bindingGeneration": binding_gen,
        "observerType": observer_type,
        "observerIssuerId": issuer_id,
        "childrenEventId": c_ev,
        "childrenStoppedAt": t1.isoformat(),
        "pendingWritesEvidence": {
            "eventId": r_ev,
            "checkedAt": t2.isoformat(),
            "pendingWrites": 0,
            **sc,
        },
        "expectedSubtaskIds": ["sub-1"],
        "children": [{"id": "sub-1", "eventId": f"OBS-CH-{attempt_no}", **sc, "stoppedAt": t1.isoformat()}],
    }
    return _sign_stop_evidence(raw, ledger_id=ledger_id, issuer_secret=issuer_secret)


def _create_junction(link_path: Path, target_path: Path) -> bool:
    if os.name != "nt":
        return False
    res = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(link_path), str(target_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return res.returncode == 0


def _remove_junction(link_path: Path) -> None:
    if os.name == "nt" and link_path.exists():
        subprocess.run(
            ["cmd.exe", "/d", "/c", "rmdir", str(link_path)],
            capture_output=True,
            text=True,
        )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TeamupR5IdentityAndStopTest(unittest.TestCase):
    # =========================================================================
    # 1. 空库首次登记 >=8/8 拒绝 + 同步屏障并发首次登记 + 幂等重放 + 重启读回 + 跨账本隔离
    # =========================================================================
    def test_r5_item1_first_enrollment_negatives_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            root_a = tmp / "state-a"
            cfg_a = tmp / "cfg-a"
            admin_sid = "S-1-5-21-1001-2002-3003-500"
            other_sid = "S-1-5-21-1001-2002-3003-1099"
            iss_sec = "r5-enroll-issuer-secret-A"
            fp_1 = _sha256_text("codex-root-material-A1")
            fp_2 = _sha256_text("codex-root-material-A2")
            fp_bad = _sha256_text("codex-unlisted-material")
            lid_a = "LEDGER-R5-A"
            _write_deployment(
                cfg_a,
                deployment_id="DEP-R5-A",
                ledger_id=lid_a,
                state_root=root_a,
                admin_sids=[admin_sid],
                issuer_id="issuer-a",
                issuer_secret=iss_sec,
                allowed_fps=[fp_1, fp_2],
            )
            svc_a = Service(root_a, build_registry(root_a / "real", cfg_a, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])

            admin_ok = AdminTokenContext(
                user_sid=admin_sid, elevated=True, is_admin=True,
                integrity_level="High", source="r5_fixture_admin",
            )
            admin_unpriv = AdminTokenContext(
                user_sid=admin_sid, elevated=False, is_admin=False,
                integrity_level="Medium", source="r5_fixture_same_user_unpriv",
            )
            admin_other_sid = AdminTokenContext(
                user_sid=other_sid, elevated=True, is_admin=True,
                integrity_level="High", source="r5_fixture_other_admin",
            )

            negatives: list[dict[str, Any]] = []

            # 1) 同账号未提升进程
            with self.assertRaises(DomainError) as e1:
                svc_a.enroll_acceptor_trust_root(
                    token_sha256=fp_1, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                    ledger_instance_id=lid_a, request_id="REQ-N1", caller_token=admin_unpriv,
                )
            self.assertEqual(e1.exception.code, "admin_elevation_required")
            negatives.append({"case": "same_account_not_elevated", "code": e1.exception.code})

            # 2) 外部 Agent / 普通 MCP（无管理员令牌，走当前真实未提升进程令牌）
            with self.assertRaises(DomainError) as e2:
                svc_a.enroll_acceptor_trust_root(
                    token_sha256=fp_1, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                    ledger_instance_id=lid_a, request_id="REQ-N2", caller_token=None,
                )
            self.assertIn(e2.exception.code, ("admin_elevation_required", "admin_sid_unauthorized"))
            negatives.append({"case": "external_agent_or_unpriv_process", "code": e2.exception.code})

            # 3) 只带 Codex 角色标签或默认主控试图经旧入口登记
            with self.assertRaises(DomainError) as e3:
                svc_a.configure_acceptor_trust_root(
                    token_sha256=fp_1, issuer_id="issuer-a", request_id="REQ-N3", caller_token=None,
                )
            self.assertIn(e3.exception.code, ("admin_elevation_required", "admin_sid_unauthorized"))
            negatives.append({"case": "codex_label_or_default_controller", "code": e3.exception.code})

            # 4) 普通绑定维护者试图篡改 codex 绑定或无授权写入其他角色绑定
            with self.assertRaises(DomainError) as e4:
                svc_a.bind(
                    role="codex", host="hc", session_id="sc", account="a", workspace=str(tmp / "w"),
                    host_version="1", harness="codex", transport="self", verified=True,
                    evidence=_ev("hc", "sc"), actor="antigravity",
                )
            self.assertEqual(e4.exception.code, "only_codex")
            negatives.append({"case": "binding_maintainer_cannot_enroll", "code": e4.exception.code})

            # 5) 作用域不符的管理员（deployment_id / ledger_instance_id 不匹配）
            with self.assertRaises(DomainError) as e5:
                svc_a.enroll_acceptor_trust_root(
                    token_sha256=fp_1, issuer_id="issuer-a", deployment_id="DEP-WRONG",
                    ledger_instance_id=lid_a, request_id="REQ-N5", caller_token=admin_ok,
                )
            self.assertEqual(e5.exception.code, "deployment_scope_mismatch")
            negatives.append({"case": "admin_scope_mismatch", "code": e5.exception.code})

            # 6) 配置来源/初始化状态不可验证（缺失部署配置）
            root_nodep = tmp / "state-nodep"
            cfg_nodep = tmp / "cfg-nodep"
            cfg_nodep.mkdir()
            with self.assertRaises(DomainError) as e6:
                Service(root_nodep, build_registry(root_nodep / "real", cfg_nodep, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            self.assertEqual(e6.exception.code, "deployment_config_missing")
            self.assertFalse((root_nodep / "real" / "hub.sqlite3").exists())
            negatives.append({"case": "unverifiable_deployment_config", "code": e6.exception.code})

            # 7) 已提升但 SID 不在受控白名单的管理员
            with self.assertRaises(DomainError) as e7:
                svc_a.enroll_acceptor_trust_root(
                    token_sha256=fp_1, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                    ledger_instance_id=lid_a, request_id="REQ-N7", caller_token=admin_other_sid,
                )
            self.assertEqual(e7.exception.code, "admin_sid_unauthorized")
            negatives.append({"case": "elevated_unauthorized_sid", "code": e7.exception.code})

            # 8) 验证材料指纹不在受控部署白名单内
            with self.assertRaises(DomainError) as e8:
                svc_a.enroll_acceptor_trust_root(
                    token_sha256=fp_bad, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                    ledger_instance_id=lid_a, request_id="REQ-N8", caller_token=admin_ok,
                )
            self.assertEqual(e8.exception.code, "material_fingerprint_mismatch")
            negatives.append({"case": "material_fingerprint_mismatch", "code": e8.exception.code})

            self.assertEqual(len(negatives), 8)
            self.assertIsNone(svc_a.acceptor_trust_root())
            with closing(_ro_sqlite(root_a / "real" / "hub.sqlite3")) as conn:
                enroll_ev_0 = conn.execute("SELECT count(*) FROM events WHERE type='acceptor_root.enrolled'").fetchone()[0]
                tasks_0 = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
            self.assertEqual(enroll_ev_0, 0)
            self.assertEqual(tasks_0, 0)

            # 同步屏障并发两份不同材料的授权首次登记 -> 恰好 1 次写入 + 1 条成功事件
            bar = threading.Barrier(2, timeout=10)
            race_res: list[tuple[str, Any]] = []

            def _do_enroll(fp_val: str, req_val: str) -> None:
                s_loc = Service(root_a, build_registry(root_a / "real", cfg_a, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
                bar.wait()
                try:
                    race_res.append(("ok", s_loc.enroll_acceptor_trust_root(
                        token_sha256=fp_val, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                        ledger_instance_id=lid_a, request_id=req_val, caller_token=admin_ok,
                    )))
                except DomainError as exc:
                    race_res.append(("err", exc.code))

            t1 = threading.Thread(target=_do_enroll, args=(fp_1, "REQ-RACE-1"))
            t2 = threading.Thread(target=_do_enroll, args=(fp_2, "REQ-RACE-2"))
            t1.start(); t2.start(); t1.join(timeout=15); t2.join(timeout=15)
            winners = [val for kind, val in race_res if kind == "ok"]
            losers = [val for kind, val in race_res if kind == "err"]
            self.assertEqual(len(winners), 1)
            self.assertEqual(losers, ["acceptor_root_already_enrolled"])

            win_fp = fp_1 if winners[0]["fingerprint_prefix"] == fp_1[:12] else fp_2
            win_req = "REQ-RACE-1" if win_fp == fp_1 else "REQ-RACE-2"
            lose_fp = fp_2 if win_fp == fp_1 else fp_1

            # 同 request_id + 同材料重放 -> duplicate=True, applied=False, 0 新增写入与事件
            rep = svc_a.enroll_acceptor_trust_root(
                token_sha256=win_fp, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                ledger_instance_id=lid_a, request_id=win_req, caller_token=admin_ok,
            )
            self.assertTrue(rep["ok"] and rep["duplicate"] and not rep["applied"])

            # 同 request_id + 异材料重放 -> 冲突拒绝
            with self.assertRaises(DomainError) as rep_conflict:
                svc_a.enroll_acceptor_trust_root(
                    token_sha256=lose_fp, issuer_id="issuer-a", deployment_id="DEP-R5-A",
                    ledger_instance_id=lid_a, request_id=win_req, caller_token=admin_ok,
                )
            self.assertEqual(rep_conflict.exception.code, "acceptor_root_conflict")

            # 重启读回同一指纹与代次
            svc_a_reopen = Service(root_a, build_registry(root_a / "real", cfg_a, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            reopened_root = svc_a_reopen.acceptor_trust_root()
            self.assertIsNotNone(reopened_root)
            self.assertEqual(reopened_root["token_sha256"], win_fp)
            self.assertEqual(int(reopened_root["generation"]), 1)

            with closing(_ro_sqlite(root_a / "real" / "hub.sqlite3")) as conn:
                enroll_ev_final = conn.execute("SELECT count(*) FROM events WHERE type='acceptor_root.enrolled'").fetchone()[0]
            self.assertEqual(enroll_ev_final, 1)

            # 两隔离账本授权不串用（Ledger B 拒绝 Ledger A 的 ledger_instance_id / deployment_id）
            root_b = tmp / "state-b"
            cfg_b = tmp / "cfg-b"
            lid_b = "LEDGER-R5-B"
            _write_deployment(
                cfg_b,
                deployment_id="DEP-R5-B",
                ledger_id=lid_b,
                state_root=root_b,
                admin_sids=[admin_sid],
                issuer_id="issuer-b",
                issuer_secret="r5-enroll-issuer-secret-B",
                allowed_fps=[fp_1],
            )
            svc_b = Service(root_b, build_registry(root_b / "real", cfg_b, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            with self.assertRaises(DomainError) as cross_ledger_err:
                svc_b.enroll_acceptor_trust_root(
                    token_sha256=fp_1, issuer_id="issuer-b", deployment_id="DEP-R5-A",
                    ledger_instance_id=lid_a, request_id="REQ-CROSS", caller_token=admin_ok,
                )
            self.assertIn(cross_ledger_err.exception.code, ("deployment_scope_mismatch", "ledger_scope_mismatch"))
            self.assertIsNone(svc_b.acceptor_trust_root())

            _write_r5_evidence(
                "r5-item1-first-enroll",
                {
                    "emptyLedgerNegativesCount": len(negatives),
                    "emptyLedgerNegatives": negatives,
                    "postNegativeRootWrites": 0,
                    "postNegativeSuccessEvents": enroll_ev_0,
                    "postNegativeBusinessWrites": tasks_0,
                    "concurrentEnrollWinners": len(winners),
                    "concurrentEnrollLoserCodes": losers,
                    "concurrentEnrollSuccessEvents": enroll_ev_final,
                    "replayDuplicate": rep["duplicate"],
                    "replayConflictCode": rep_conflict.exception.code,
                    "restartFingerprintMatch": reopened_root["token_sha256"] == win_fp,
                    "restartGeneration": int(reopened_root["generation"]),
                    "crossLedgerDeniedCode": cross_ledger_err.exception.code,
                },
            )

    # =========================================================================
    # 2. 轮换、撤销、4/4 拒绝与显式恢复新代次 1/1
    # =========================================================================
    def test_r5_item2_rotate_revoke_and_explicit_recovery(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            root = tmp / "state-rot"
            cfg = tmp / "cfg-rot"
            ws = tmp / "ws-rot"
            ws.mkdir()
            admin_sid = "S-1-5-21-2001-3002-4003-500"
            admin_ok = AdminTokenContext(
                user_sid=admin_sid, elevated=True, is_admin=True,
                integrity_level="High", source="r5_rot_admin",
            )
            iss_sec = "r5-rot-issuer-secret"
            tok_v1, tok_v2, tok_v3 = "codex-tok-v1", "codex-tok-v2", "codex-tok-v3"
            fp_v1, fp_v2, fp_v3 = _sha256_text(tok_v1), _sha256_text(tok_v2), _sha256_text(tok_v3)
            lid = "LEDGER-R5-ROT"
            _write_deployment(
                cfg,
                deployment_id="DEP-R5-ROT",
                ledger_id=lid,
                state_root=root,
                admin_sids=[admin_sid],
                issuer_id="issuer-rot",
                issuer_secret=iss_sec,
                allowed_fps=[fp_v1, fp_v2, fp_v3],
            )
            svc = Service(root, build_registry(root / "real", cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="bind", ledger_id=lid))
            svc.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(ws),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))

            # 首次登记 v1 (gen=1) -> 合法轮换 v2 (gen=2)
            svc.enroll_acceptor_trust_root(
                token_sha256=fp_v1, issuer_id="issuer-rot", deployment_id="DEP-R5-ROT",
                ledger_instance_id=lid, request_id="REQ-ROT-1", caller_token=admin_ok,
            )
            rot_res = svc.rotate_acceptor_trust_root(
                token_sha256=fp_v2, issuer_id="issuer-rot", deployment_id="DEP-R5-ROT",
                ledger_instance_id=lid, caller_token=admin_ok,
            )
            self.assertEqual(rot_res["generation"], 2)

            # 创建并评审任务准备测试终验拒绝
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="create_task", ledger_id=lid))
            tid = svc.create_task(
                title="rot-test",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="dispatch", ledger_id=lid, task_id=tid))
            svc.dispatch(task_id=tid, roles=["codex"])
            ev_f = ws / "e.log"
            ev_f.write_text("ok", encoding="utf-8")
            hb = svc.handback(
                task_id=tid, role="codex", attempt_no=1, handback_state="final",
                summary="ok", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_f), "sha256": _sha256_file(ev_f)}],
                run_no=1, authorized_roots=[str(ws)], actor="codex",
            )["receipt"]
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="review", ledger_id=lid, task_id=tid))
            svc.review(task_id=tid, role="codex", decision="accept", attempt_no=1, handback_id=hb["receipt_id"], actor="codex")

            # 4/4 拒绝：
            # (1) 旧凭证（v1）终验拒绝
            with self.assertRaises(DomainError) as d_old:
                svc.accept_task(
                    task_id=tid, actor="codex", acceptor_token=tok_v1,
                    acceptor_grant=_make_grant(svc, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="accept_task", ledger_id=lid, task_id=tid, root_gen=1),
                )
            # (2) 跨账本凭证终验拒绝
            with self.assertRaises(DomainError) as d_cross:
                svc.accept_task(
                    task_id=tid, actor="codex", acceptor_token=tok_v2,
                    acceptor_grant=_make_grant(svc, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="accept_task", ledger_id="LEDGER-OTHER", task_id=tid, root_gen=2),
                )
            # 合法撤销 1 次
            rev_res = svc.revoke_acceptor_trust_root(reason="incident-revoke", caller_token=admin_ok)
            self.assertTrue(rev_res["ok"])
            # (3) 撤销后普通绑定、重启或普通轮换不能复活旧根
            svc_re = Service(root, build_registry(root / "real", cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            self.assertTrue(bool(svc_re.acceptor_trust_root()["revoked_at"]))
            with self.assertRaises(DomainError) as d_revive:
                svc_re.rotate_acceptor_trust_root(
                    token_sha256=fp_v3, issuer_id="issuer-rot", deployment_id="DEP-R5-ROT",
                    ledger_instance_id=lid, caller_token=admin_ok,
                )
            # (4) 旧库缺根不会自动登记（真实模式无部署配置直接拒绝建库与自动登记）
            root_leg = tmp / "state-legacy"
            cfg_leg = tmp / "cfg-legacy"
            cfg_leg.mkdir()
            with self.assertRaises(DomainError) as d_legacy_auto:
                Service(root_leg, build_registry(root_leg / "real", cfg_leg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            self.assertFalse((root_leg / "real" / "hub.sqlite3").exists())

            # 显式恢复正例 1/1（推进严格新代次 gen=4 + 独立审计事件 + 独立恢复回执）
            rec_res = svc_re.recover_acceptor_trust_root(
                token_sha256=fp_v3, issuer_id="issuer-rot", reason="admin-audited-recovery",
                deployment_id="DEP-R5-ROT", ledger_instance_id=lid, caller_token=admin_ok,
            )
            self.assertEqual(rec_res["generation"], 4)
            self.assertTrue(bool(str(rec_res.get("receipt_id") or "").strip()))

            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                rec_events = conn.execute("SELECT count(*) FROM events WHERE type='acceptor_root.recovered'").fetchone()[0]
                rev_events = conn.execute("SELECT count(*) FROM events WHERE type='acceptor_root.revoked'").fetchone()[0]
            self.assertEqual(rec_events, 1)
            self.assertEqual(rev_events, 1)

            # 恢复后新代次 gen=4 可合法完成终验
            acc_ok = svc_re.accept_task(
                task_id=tid, actor="codex", acceptor_token=tok_v3,
                acceptor_grant=_make_grant(svc_re, secret=iss_sec, issuer_id="issuer-rot", role="codex", action="accept_task", ledger_id=lid, task_id=tid, root_gen=4),
            )
            self.assertTrue(acc_ok["applied"])

            _write_r5_evidence(
                "r5-item2-rotate-revoke-recover",
                {
                    "rotateGeneration": rot_res["generation"],
                    "revokeEvents": rev_events,
                    "fourDenials": {
                        "oldCredential": d_old.exception.code,
                        "crossLedgerCredential": d_cross.exception.code,
                        "reviveAfterRevoke": d_revive.exception.code,
                        "legacyMissingRootAutoEnroll": d_legacy_auto.exception.code,
                    },
                    "explicitRecoveryGeneration": rec_res["generation"],
                    "explicitRecoveryReceiptId": rec_res["receipt_id"],
                    "explicitRecoveryEvents": rec_events,
                    "postRecoveryAcceptApplied": acc_ok["applied"],
                },
            )

    # =========================================================================
    # 3. 主控与终验 >=6/6 拒绝 + 同步屏障撤销竞争 + 并发切换 + 双主控终验
    # =========================================================================
    def test_r5_item3_controller_and_dual_controller_acceptance(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            admin_sid = "S-1-5-21-5001-6002-7003-500"
            admin_ok = AdminTokenContext(
                user_sid=admin_sid, elevated=True, is_admin=True,
                integrity_level="High", source="r5_ctrl_admin",
            )
            six_denials: list[dict[str, Any]] = []
            dual_accept: dict[str, Any] = {}

            # 6/6 拒绝 + 并发切换
            r0 = tmp / "state-ctrl6"
            c0 = tmp / "cfg-ctrl6"
            w0 = tmp / "ws-ctrl6"
            w0.mkdir()
            c0.mkdir()
            (c0 / "harnesses.json").write_text(json.dumps({"antigravity": {"transport": "self"}}), encoding="utf-8")
            sec0 = "r5-ctrl6-secret"
            tok0 = "r5-ctrl6-codex-tok"
            fp0 = _sha256_text(tok0)
            lid0 = "LEDGER-R5-CTRL6"
            _write_deployment(
                c0, deployment_id="DEP-CTRL6", ledger_id=lid0, state_root=r0,
                admin_sids=[admin_sid], issuer_id="iss-ctrl6", issuer_secret=sec0, allowed_fps=[fp0],
            )
            s0 = Service(r0, build_registry(r0 / "real", c0, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            s0.set_operation_grant(_make_grant(s0, secret=sec0, issuer_id="iss-ctrl6", role="codex", action="bind", ledger_id=lid0))
            s0.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(w0),
                    host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            s0.set_operation_grant(_make_grant(s0, secret=sec0, issuer_id="iss-ctrl6", role="codex", action="bind", ledger_id=lid0))
            s0.bind(role="antigravity", host="hag", session_id="sag", account="a", workspace=str(w0),
                    host_version="1", harness="antigravity", transport="self", verified=True, evidence=_ev("hag", "sag"))
            s0.enroll_acceptor_trust_root(
                token_sha256=fp0, issuer_id="iss-ctrl6", deployment_id="DEP-CTRL6",
                ledger_instance_id=lid0, request_id="REQ-C6", caller_token=admin_ok,
            )

            # 拒绝 1：缺操作授权认证
            s0.set_operation_grant(None)
            with self.assertRaises(DomainError) as d1:
                s0.create_task(title="no-grant")
            six_denials.append({"case": "missing_operation_grant", "code": d1.exception.code})

            # 拒绝 2：角色与可信身份不符（拿 antigravity 的授权冒充 codex 主控写入）
            s0.set_operation_grant(_make_grant(s0, secret=sec0, issuer_id="iss-ctrl6", role="antigravity", action="create_task", ledger_id=lid0))
            with self.assertRaises(DomainError) as d2:
                s0.create_task(title="role-mismatch")
            six_denials.append({"case": "role_identity_mismatch", "code": d2.exception.code})

            # 拒绝 3：非当前主控写入（actor="antigravity"）
            with self.assertRaises(DomainError) as d3:
                s0.create_task(title="non-controller-write", actor="antigravity")
            six_denials.append({"case": "non_controller_write", "code": d3.exception.code})

            # 拒绝 4：旧主控代次（并发切换后，旧代次实例和旧代次授权均被拒）
            sa = Service(r0, build_registry(r0 / "real", c0, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            sb = Service(r0, build_registry(r0 / "real", c0, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            sa.set_operation_grant(_make_grant(sa, secret=sec0, issuer_id="iss-ctrl6", role="codex", action="switch_controller", ledger_id=lid0))
            sb.set_operation_grant(_make_grant(sb, secret=sec0, issuer_id="iss-ctrl6", role="codex", action="switch_controller", ledger_id=lid0))
            bar_sw = threading.Barrier(2, timeout=10)
            sw_out: list[tuple[str, Any]] = []

            def _sw(inst: Service) -> None:
                bar_sw.wait()
                try:
                    sw_out.append(("ok", inst.set_control_role("antigravity", actor="codex")))
                except DomainError as exc:
                    sw_out.append(("err", exc.code))

            ts1 = threading.Thread(target=_sw, args=(sa,))
            ts2 = threading.Thread(target=_sw, args=(sb,))
            ts1.start(); ts2.start(); ts1.join(timeout=15); ts2.join(timeout=15)
            self.assertEqual(sum(1 for k, _ in sw_out if k == "ok"), 1)
            self.assertEqual(sum(1 for k, c in sw_out if k == "err" and c == "controller_stale"), 1)

            sa.set_operation_grant(_make_grant(sa, secret=sec0, issuer_id="iss-ctrl6", role="codex", action="create_task", ledger_id=lid0, control_gen_override=1))
            with self.assertRaises(DomainError) as d4:
                sa.create_task(title="stale-gen")
            six_denials.append({"case": "stale_controller_generation", "code": d4.exception.code})

            # 拒绝 5：普通绑定维护者试图通过 bind 改 codex 绑定/终验根
            s_ag = Service(r0, build_registry(r0 / "real", c0, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            s_ag.set_operation_grant(_make_grant(s_ag, secret=sec0, issuer_id="iss-ctrl6", role="antigravity", action="bind", ledger_id=lid0))
            with self.assertRaises(DomainError) as d5:
                s_ag.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(w0),
                          host_version="1", harness="codex", transport="self", verified=True,
                          evidence=_ev("hc", "sc"), actor="antigravity")
            six_denials.append({"case": "binding_cannot_modify_codex_root", "code": d5.exception.code})

            # 拒绝 6：同步屏障撤销先提交 -> 在途终验请求被原子拒绝
            s_ag.set_operation_grant(_make_grant(s_ag, secret=sec0, issuer_id="iss-ctrl6", role="antigravity", action="create_task", ledger_id=lid0))
            t_in = s_ag.create_task(
                title="inflight-revoke",
                plan=[{"participant": "antigravity", "harness": "antigravity", "session": "antigravity",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            s_ag.set_operation_grant(_make_grant(s_ag, secret=sec0, issuer_id="iss-ctrl6", role="antigravity", action="dispatch", ledger_id=lid0, task_id=t_in))
            s_ag.dispatch(task_id=t_in, roles=["antigravity"])
            f_in = w0 / "in.log"
            f_in.write_text("ok", encoding="utf-8")
            hb_in = s_ag.handback(
                task_id=t_in, role="antigravity", attempt_no=1, handback_state="final",
                summary="ok", assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(f_in), "sha256": _sha256_file(f_in)}],
                run_no=1, authorized_roots=[str(w0)], actor="antigravity",
            )["receipt"]
            s_ag.set_operation_grant(_make_grant(s_ag, secret=sec0, issuer_id="iss-ctrl6", role="antigravity", action="review", ledger_id=lid0, task_id=t_in))
            s_ag.review(task_id=t_in, role="antigravity", decision="accept", attempt_no=1, handback_id=hb_in["receipt_id"], actor="antigravity")

            # 先撤销，再触发同步屏障后的在途终验（模拟撤销先提交）
            inflight_grant = _make_grant(s_ag, secret=sec0, issuer_id="iss-ctrl6", role="codex", action="accept_task", ledger_id=lid0, task_id=t_in, root_gen=1)
            bar_rev = threading.Barrier(2, timeout=10)
            rev_done = threading.Event()
            inflight_err: list[str] = []

            def _do_rev() -> None:
                s_loc = Service(r0, build_registry(r0 / "real", c0, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
                bar_rev.wait()
                s_loc.revoke_acceptor_trust_root(reason="barrier-revoke", caller_token=admin_ok)
                rev_done.set()

            def _do_acc() -> None:
                s_loc = Service(r0, build_registry(r0 / "real", c0, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
                bar_rev.wait()
                rev_done.wait(timeout=5)
                try:
                    s_loc.accept_task(task_id=t_in, actor="codex", acceptor_token=tok0, acceptor_grant=inflight_grant)
                except DomainError as exc:
                    inflight_err.append(exc.code)

            tr1 = threading.Thread(target=_do_rev)
            tr2 = threading.Thread(target=_do_acc)
            tr1.start(); tr2.start(); tr1.join(timeout=15); tr2.join(timeout=15)
            self.assertEqual(len(inflight_err), 1)
            six_denials.append({"case": "barrier_revoke_blocks_inflight_accept", "code": inflight_err[0]})
            self.assertEqual(len(six_denials), 6)

            # 双主控（Codex / Antigravity）各合法终验 1 次，Antigravity/仅角色标签终验 0，重放增量 0
            for ctrl in ("codex", "antigravity"):
                rd = tmp / f"dual-{ctrl}"
                cd = tmp / f"cfg-dual-{ctrl}"
                wd = tmp / f"ws-dual-{ctrl}"
                wd.mkdir(); cd.mkdir()
                (cd / "harnesses.json").write_text(json.dumps({"antigravity": {"transport": "self"}}), encoding="utf-8")
                secd = f"dual-sec-{ctrl}"
                tokd = f"dual-tok-{ctrl}"
                fpd = _sha256_text(tokd)
                lidd = f"LEDGER-DUAL-{ctrl}"
                _write_deployment(
                    cd, deployment_id=f"DEP-DUAL-{ctrl}", ledger_id=lidd, state_root=rd,
                    admin_sids=[admin_sid], issuer_id="iss-dual", issuer_secret=secd, allowed_fps=[fpd],
                )
                sd = Service(rd, build_registry(rd / "real", cd, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
                sd.set_operation_grant(_make_grant(sd, secret=secd, issuer_id="iss-dual", role="codex", action="bind", ledger_id=lidd))
                sd.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(wd),
                        host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
                sd.set_operation_grant(_make_grant(sd, secret=secd, issuer_id="iss-dual", role="codex", action="bind", ledger_id=lidd))
                sd.bind(role="antigravity", host="hag", session_id="sag", account="a", workspace=str(wd),
                        host_version="1", harness="antigravity", transport="self", verified=True, evidence=_ev("hag", "sag"))
                sd.enroll_acceptor_trust_root(
                    token_sha256=fpd, issuer_id="iss-dual", deployment_id=f"DEP-DUAL-{ctrl}",
                    ledger_instance_id=lidd, request_id=f"REQ-D-{ctrl}", caller_token=admin_ok,
                )
                if ctrl == "antigravity":
                    sd.set_operation_grant(_make_grant(sd, secret=secd, issuer_id="iss-dual", role="codex", action="switch_controller", ledger_id=lidd))
                    sd.set_control_role("antigravity", actor="codex")
                sa_cur = Service(rd, build_registry(rd / "real", cd, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
                sa_cur.set_operation_grant(_make_grant(sa_cur, secret=secd, issuer_id="iss-dual", role=ctrl, action="create_task", ledger_id=lidd))
                td = sa_cur.create_task(
                    title=f"dual-{ctrl}",
                    plan=[{"participant": ctrl, "harness": ctrl, "session": ctrl, "task_role": "lead", "write_scope": "scope:merge"}],
                )["task"]["task_id"]
                sa_cur.set_operation_grant(_make_grant(sa_cur, secret=secd, issuer_id="iss-dual", role=ctrl, action="dispatch", ledger_id=lidd, task_id=td))
                sa_cur.dispatch(task_id=td, roles=[ctrl])
                fd = wd / "d.log"
                fd.write_text("ok", encoding="utf-8")
                hbd = sa_cur.handback(
                    task_id=td, role=ctrl, attempt_no=1, handback_state="final",
                    summary="ok", assertions=[{"name": "ok", "passed": True}],
                    evidence=[{"path": str(fd), "sha256": _sha256_file(fd)}],
                    run_no=1, authorized_roots=[str(wd)], actor=ctrl,
                )["receipt"]
                sa_cur.set_operation_grant(_make_grant(sa_cur, secret=secd, issuer_id="iss-dual", role=ctrl, action="review", ledger_id=lidd, task_id=td))
                sa_cur.review(task_id=td, role=ctrl, decision="accept", attempt_no=1, handback_id=hbd["receipt_id"], actor=ctrl)

                # Antigravity 终验被拒
                with self.assertRaises(DomainError) as e_ag:
                    sa_cur.accept_task(task_id=td, actor="antigravity", acceptor_token=tokd)
                # 仅角色标签终验被拒
                with self.assertRaises(DomainError) as e_lbl:
                    sa_cur.accept_task(task_id=td, actor="codex")
                # 可信 Codex 终验 1 次 + 重放增量 0
                ok1 = sa_cur.accept_task(
                    task_id=td, actor="codex", acceptor_token=tokd,
                    acceptor_grant=_make_grant(sa_cur, secret=secd, issuer_id="iss-dual", role="codex", action="accept_task", ledger_id=lidd, task_id=td, root_gen=1),
                )
                dup1 = sa_cur.accept_task(
                    task_id=td, actor="codex", acceptor_token=tokd,
                    acceptor_grant=_make_grant(sa_cur, secret=secd, issuer_id="iss-dual", role="codex", action="accept_task", ledger_id=lidd, task_id=td, root_gen=1),
                )
                self.assertTrue(ok1["applied"] and dup1["duplicate"] and not dup1["applied"])
                with closing(_ro_sqlite(rd / "real" / "hub.sqlite3")) as conn:
                    ev_cnt = conn.execute("SELECT count(*) FROM events WHERE type='task.accepted'").fetchone()[0]
                self.assertEqual(ev_cnt, 1)
                dual_accept[ctrl] = {
                    "antigravityDenied": e_ag.exception.code,
                    "labelOnlyDenied": e_lbl.exception.code,
                    "codexAcceptEvents": ev_cnt,
                    "replayDuplicate": dup1["duplicate"],
                }

            _write_r5_evidence(
                "r5-item3-controller-and-accept",
                {
                    "sixDenialsCount": len(six_denials),
                    "sixDenials": six_denials,
                    "concurrentSwitchWinners": 1,
                    "dualControllerAcceptance": dual_accept,
                },
            )

    # =========================================================================
    # 4. 真实模式停写 >=9/9 拒绝 + 3 入口持久化 + NTFS 祖先联接改向 + 合成恢复 2/2
    # =========================================================================
    def test_r5_item4_real_stop_nine_denials_junction_and_synthetic_recovery(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
            tmp = Path(raw)
            root = tmp / "state-stop"
            cfg = tmp / "cfg-stop"
            ws = tmp / "ws-stop"
            ws.mkdir()
            admin_sid = "S-1-5-21-7001-8002-9003-500"
            admin_ok = AdminTokenContext(
                user_sid=admin_sid, elevated=True, is_admin=True,
                integrity_level="High", source="r5_stop_admin",
            )
            iss_sec = "r5-stop-issuer-secret"
            tok = "r5-stop-codex-tok"
            fp = _sha256_text(tok)
            lid = "LEDGER-R5-STOP"
            dep_path = _write_deployment(
                cfg, deployment_id="DEP-R5-STOP", ledger_id=lid, state_root=root,
                admin_sids=[admin_sid], issuer_id="iss-stop", issuer_secret=iss_sec, allowed_fps=[fp],
                stop_observer={"host": "hc", "type": "host_bridge_observer"},
            )
            other_secret = "r5-other-host-fixture"
            unscoped_secret = "r5-unscoped-fixture"
            dep_doc = json.loads(dep_path.read_text(encoding="utf-8"))
            dep_doc["trusted_issuers"].update({
                "iss-other-host": {
                    "fingerprint_sha256": _sha256_text(other_secret), "key_material": other_secret,
                    "allowed_roles": ["stop_observer"],
                    "stop_observer": {"host": "hd", "type": "host_bridge_observer"},
                },
                "iss-unscoped": {
                    "fingerprint_sha256": _sha256_text(unscoped_secret), "key_material": unscoped_secret,
                    "allowed_roles": ["stop_observer"],
                },
            })
            dep_path.write_text(json.dumps(dep_doc), encoding="utf-8")
            svc = Service(root, build_registry(root / "real", cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="iss-stop", role="codex", action="bind", ledger_id=lid))
            svc.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(ws),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
            svc.enroll_acceptor_trust_root(
                token_sha256=fp, issuer_id="iss-stop", deployment_id="DEP-R5-STOP",
                ledger_instance_id=lid, request_id="REQ-STOP", caller_token=admin_ok,
            )
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="iss-stop", role="codex", action="create_task", ledger_id=lid))
            tid = svc.create_task(
                title="real-stop-9-neg",
                plan=[{"participant": "codex", "harness": "codex", "session": "codex",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="iss-stop", role="codex", action="dispatch", ledger_id=lid, task_id=tid))
            svc.dispatch(task_id=tid, roles=["codex"])
            svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="iss-stop", role="codex", action="timeout", ledger_id=lid, task_id=tid))
            svc.timeout(task_id=tid, role="codex")

            base_ev = _signed_stop_payload(
                task_id=tid, role="codex", attempt_no=1, host="hc", session_id="sc",
                binding_gen="1", ledger_id=lid, issuer_id="iss-stop", issuer_secret=iss_sec,
            )
            adapter = svc.adapters._get("codex", "codex")
            orig_stop = adapter.stop

            # 受控夹具覆盖签名完整性、字段校验和签发者范围拒绝。
            nine_cases: list[tuple[str, Any, tuple[str, ...]]] = [
                ("1_local_self_adapter", None, ("stop_unverified",)),
                ("2_synthetic_complete_evidence", {"state": "confirmed", "evidence": {**base_ev, "observerType": "synthetic_adapter"}}, ("stop_evidence_invalid",)),
                ("3_unverifiable_source_sig", {"state": "confirmed", "evidence": {**base_ev, "observerSignature": "0" * 64}}, ("stop_evidence_invalid",)),
                ("4_missing_binding_generation", {"state": "confirmed", "evidence": {k: v for k, v in base_ev.items() if k != "bindingGeneration"}}, ("stop_evidence_invalid",)),
                ("5_wrong_attempt_id", {"state": "confirmed", "evidence": _sign_stop_evidence({**base_ev, "attemptId": "99"}, ledger_id=lid, issuer_secret=iss_sec)}, ("stop_evidence_invalid",)),
                ("6_missing_children", {"state": "confirmed", "evidence": _sign_stop_evidence({**base_ev, "children": []}, ledger_id=lid, issuer_secret=iss_sec)}, ("stop_evidence_invalid",)),
                ("7_readback_too_early", {
                    "state": "confirmed",
                    "evidence": _sign_stop_evidence({
                        **base_ev,
                        "pendingWritesEvidence": {**base_ev["pendingWritesEvidence"], "checkedAt": base_ev["stoppedAt"]},
                    }, ledger_id=lid, issuer_secret=iss_sec),
                }, ("stop_evidence_invalid",)),
                ("8_pending_writes_nonzero", {
                    "state": "confirmed",
                    "evidence": _sign_stop_evidence({
                        **base_ev,
                        "pendingWritesEvidence": {**base_ev["pendingWritesEvidence"], "pendingWrites": 1},
                    }, ledger_id=lid, issuer_secret=iss_sec),
                }, ("stop_evidence_invalid",)),
                ("9_pending_writes_bool_false", {
                    "state": "confirmed",
                    "evidence": _sign_stop_evidence({
                        **base_ev,
                        "pendingWritesEvidence": {**base_ev["pendingWritesEvidence"], "pendingWrites": False},
                    }, ledger_id=lid, issuer_secret=iss_sec),
                }, ("stop_evidence_invalid",)),
                ("10_tampered_signed_pending_writes", {
                    "state": "confirmed",
                    "evidence": {
                        **_sign_stop_evidence({
                            **base_ev,
                            "pendingWritesEvidence": {**base_ev["pendingWritesEvidence"], "pendingWrites": 3},
                        }, ledger_id=lid, issuer_secret=iss_sec),
                        "pendingWritesEvidence": {**base_ev["pendingWritesEvidence"], "pendingWrites": 0},
                    },
                }, ("stop_evidence_invalid",)),
            ]
            first_child = base_ev["children"][0]
            additional = (
                ("11_duplicate_child_id", [*base_ev["children"], {**first_child, "eventId": "DUPLICATE-CHILD-ID"}]),
                ("12_child_still_running", [{**first_child, "state": "running"}, *base_ev["children"][1:]]),
            )
            for label, child_records in additional:
                nine_cases.append((label, {
                    "state": "confirmed",
                    "evidence": _sign_stop_evidence(
                        {**base_ev, "children": child_records}, ledger_id=lid, issuer_secret=iss_sec,
                    ),
                }, ("stop_evidence_invalid",)))
            for label, updates, key in (
                ("13_other_host_observer", {"observerIssuerId": "iss-other-host"}, other_secret),
                ("14_unscoped_observer", {"observerIssuerId": "iss-unscoped"}, unscoped_secret),
                ("15_wrong_observer_type", {"observerType": "host_process_observer"}, iss_sec),
            ):
                nine_cases.append((label, {
                    "state": "confirmed",
                    "evidence": _sign_stop_evidence({**base_ev, **updates}, ledger_id=lid, issuer_secret=key),
                }, ("stop_evidence_invalid",)))
            nine_results: list[dict[str, Any]] = []
            for cname, stub, expected_codes in nine_cases:
                if stub is None:
                    adapter.stop = orig_stop
                else:
                    adapter.stop = lambda _e, _s=stub: _s
                svc.set_operation_grant(_make_grant(svc, secret=iss_sec, issuer_id="iss-stop", role="codex", action="stop_confirm", ledger_id=lid, task_id=tid))
                with self.assertRaises(DomainError) as exc_ctx:
                    svc.stop_confirm(
                        task_id=tid, role="codex", attempt_no=1,
                        evidence="try-real-stop", children_stopped=True, children_evidence="try-child",
                    )
                self.assertIn(exc_ctx.exception.code, expected_codes)
                if cname == "11_duplicate_child_id":
                    self.assertIn("重复子任务 ID", exc_ctx.exception.message)
                if cname == "12_child_still_running":
                    self.assertIn("显式状态非停写终态", exc_ctx.exception.message)
                if cname.startswith(("13_", "14_", "15_")):
                    self.assertIn("冻结宿主或来源类型不匹配", exc_ctx.exception.message)
                att_now = svc.attempt(tid, "codex", 1)
                self.assertEqual(att_now["write_state"], "writing")
                self.assertNotEqual(att_now["stop_state"], "confirmed")
                nine_results.append({"case": cname, "code": exc_ctx.exception.code, "stillWriting": True})
            self.assertEqual(len(nine_results), 15)

            # 持久化重启后仍保锁：create_task 与 dispatch 均 0 新增写权
            svc_re = Service(root, build_registry(root / "real", cfg, mode="native"), source="real", trusted_config_owners=[read_current_process_token().user_sid])
            svc_re.set_operation_grant(_make_grant(svc_re, secret=iss_sec, issuer_id="iss-stop", role="codex", action="create_task", ledger_id=lid))
            with self.assertRaises(DomainError) as persist_lock:
                svc_re.create_task(title="blocked-after-restart", allow_multiple=True)
            self.assertIn(persist_lock.exception.code, ("task_paused", "unconfirmed_write_lock"))
            svc_re.set_operation_grant(_make_grant(svc_re, secret=iss_sec, issuer_id="iss-stop", role="codex", action="dispatch", ledger_id=lid, task_id=tid))
            with self.assertRaises(DomainError) as persist_disp:
                svc_re.dispatch(task_id=tid, roles=["codex"])
            self.assertIn(persist_disp.exception.code, ("task_paused", "task_closed", "stop_unconfirmed"))
            with closing(_ro_sqlite(root / "real" / "hub.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM attempts WHERE task_id=?", (tid,)).fetchone()[0], 1)

            # --- NTFS 祖先目录联接改向测试 ---
            junction_result: dict[str, Any] = {"supported": os.name == "nt"}
            if os.name == "nt":
                root_j = tmp / "state-junc"
                cfg_j = tmp / "cfg-junc"
                cfg_j.mkdir()
                dir_old = tmp / "phys-old"
                dir_new = tmp / "phys-new"
                dir_indep = tmp / "phys-indep"
                (dir_old / "sub").mkdir(parents=True)
                (dir_new / "sub").mkdir(parents=True)
                (dir_indep / "sub").mkdir(parents=True)
                anc_link = tmp / "anc-link"
                ok_j1 = _create_junction(anc_link, dir_old)
                self.assertTrue(ok_j1, "mklink /J failed in temp dir")
                try:
                    sj = Service(root_j, build_registry(root_j / "synthetic", cfg_j, mode="synthetic"), source="synthetic")
                    sj.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(anc_link / "sub"),
                            host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
                    tj1 = sj.create_task(
                        title="frozen-under-junction",
                        plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
                    )["task"]["task_id"]
                    sj.dispatch(task_id=tj1, roles=["codex"])
                    # 确认物理身份 dev/ino 已真实冻结落盘
                    att_j = sj.attempt(tj1, "codex", 1)
                    self.assertTrue(bool(att_j.get("target_workspace_dev")) and bool(att_j.get("target_workspace_ino")))
                    # 改向祖先联接 anc_link -> dir_new
                    _remove_junction(anc_link)
                    ok_j2 = _create_junction(anc_link, dir_new)
                    self.assertTrue(ok_j2)

                    # 原物理目录 dir_old/sub 仍被锁
                    locks_old = sj._unconfirmed_write_locks(workspace=str(dir_old / "sub"))
                    # 改向后的新目标目录 dir_new/sub 及 anc_link/sub 均被锁
                    locks_new = sj._unconfirmed_write_locks(workspace=str(dir_new / "sub"))
                    locks_link = sj._unconfirmed_write_locks(workspace=str(anc_link / "sub"))
                    # 独立可验证目录 dir_indep/sub 合法放行（无写锁重叠）
                    locks_indep = sj._unconfirmed_write_locks(workspace=str(dir_indep / "sub"))
                    self.assertTrue(bool(locks_old))
                    self.assertTrue(bool(locks_new))
                    self.assertTrue(bool(locks_link))
                    self.assertEqual(locks_indep, [])

                    # 保留卷根锚点正例
                    self.assertTrue(Service._workspaces_overlap("C:\\", "C:\\Users"))
                    self.assertFalse(Service._workspaces_overlap("C:\\alpha", "C:\\beta"))

                    junction_result.update({
                        "frozenDevInoPersisted": True,
                        "originalPhysicalDirLocked": bool(locks_old),
                        "redirectedTargetDirLocked": bool(locks_new),
                        "redirectedLinkPathLocked": bool(locks_link),
                        "independentDirAllowed": len(locks_indep) == 0,
                        "volumeRootAnchorPreserved": True,
                    })
                finally:
                    _remove_junction(anc_link)

            # --- 合成恢复 2/2（已终验 + 已取消） ---
            syn_recovery: dict[str, Any] = {}
            for mode_name in ("accepted", "cancelled"):
                rs = tmp / f"state-syn-{mode_name}"
                cs = tmp / f"cfg-syn-{mode_name}"
                ws_s = tmp / f"ws-syn-{mode_name}"
                cs.mkdir(); ws_s.mkdir()
                ss = Service(rs, build_registry(rs / "synthetic", cs, mode="synthetic"), source="synthetic")
                ss.bind(role="codex", host="hc", session_id="sc", account="a", workspace=str(ws_s),
                        host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("hc", "sc"))
                ts = ss.create_task(
                    title=f"syn-rec-{mode_name}",
                    plan=[{"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"}],
                )["task"]["task_id"]
                ss.dispatch(task_id=ts, roles=["codex"])
                if mode_name == "accepted":
                    ef = ws_s / "e.log"
                    ef.write_text("ok", encoding="utf-8")
                    hb_s = ss.handback(
                        task_id=ts, role="codex", attempt_no=1, handback_state="final",
                        summary="ok", assertions=[{"name": "ok", "passed": True}],
                        evidence=[{"path": str(ef), "sha256": _sha256_file(ef)}],
                        run_no=1, authorized_roots=[str(ws_s)], actor="codex",
                    )["receipt"]
                    ss.review(task_id=ts, role="codex", decision="accept", attempt_no=1, handback_id=hb_s["receipt_id"], actor="codex")
                    ss.accept_task(task_id=ts, actor="codex")
                else:
                    # 模拟已取消任务的遗留 writing 锁
                    with ss.store.connect() as conn:
                        conn.execute("UPDATE tasks SET status='cancelled', cancel_state='confirmed' WHERE task_id=?", (ts,))
                r_ok = ss.stop_confirm(
                    task_id=ts, role="codex", attempt_no=1,
                    evidence=f"syn-{mode_name}-stop", children_stopped=True, children_evidence="syn-child",
                )
                r_dup = ss.stop_confirm(
                    task_id=ts, role="codex", attempt_no=1,
                    evidence=f"syn-{mode_name}-stop", children_stopped=True, children_evidence="syn-child",
                )
                self.assertTrue(r_ok["ok"] and r_ok["applied"] and r_dup["duplicate"] and not r_dup["applied"])
                self.assertEqual(ss.task(ts)["status"], mode_name)
                syn_recovery[mode_name] = {
                    "unlocked": True,
                    "replayDuplicate": r_dup["duplicate"],
                    "terminalStatusPreserved": ss.task(ts)["status"] == mode_name,
                }

            _write_r5_evidence(
                "r5-item4-real-stop-and-junction",
                {
                    "realStopNineDenialsCount": len(nine_results),
                    "realStopNineDenials": nine_results,
                    "restartLockCode": persist_lock.exception.code,
                    "ancestorJunctionRedirect": junction_result,
                    "syntheticRecoveryTwoOfTwo": syn_recovery,
                },
            )

    # =========================================================================
    # 5. Windows 管道实测 + v2.4 细项补充（API->DOM 时间线 / 暂停旧回执 / 同任务号跨来源草稿隔离）
    # =========================================================================
    def test_r5_item5_windows_pipe_and_v24_supplemental_evidence(self) -> None:
        win_probe = win_iso.run_windows_isolation_probe()
        self.assertTrue(win_probe["localNamedPipeProbe"]["unprivilegedElevationDenied"])
        self.assertFalse(win_probe["localNamedPipeProbe"]["acceptorRootCreated"])

        # v2.4 补充细项：使用真实 Service + BoardApp 构造暂停与旧回执快照，并用 Playwright Chromium 实测
        from trisession.board import BoardApp
        from test_round7 import make_service

        v24_dir = ROOT / "window" / "teamup_v24"
        self.assertTrue((v24_dir / "index.html").is_file())

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw_v24:
            tv = Path(raw_v24)
            rv = tv / "state"
            cv = tv / "cfg"
            wv = tv / "ws"
            cv.mkdir(); wv.mkdir()
            sv = make_service(rv)
            t_v24 = sv.create_task(
                title="R5-V24-PAUSE-AND-ISOLATION",
                scope="v2.4 细项验证",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "task_role": "lead", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "task_role": "worker", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            sv.dispatch(task_id=t_v24, roles=["dsh"])
            sv.timeout(task_id=t_v24, role="dsh")
            # 触发停写失败进入持久化暂停 + 投递迟到旧回执留档
            with self.assertRaises(DomainError):
                sv.stop_confirm(task_id=t_v24, role="dsh", attempt_no=1,
                                evidence="no-readback", children_stopped=True, children_evidence="no-readback")
            ef_late = wv / "late.log"
            ef_late.write_text("late", encoding="utf-8")
            with self.assertRaises(DomainError):
                sv.handback(task_id=t_v24, role="dsh", attempt_no=1, handback_state="final",
                            summary="late-receipt", assertions=[{"name": "ok", "passed": True}],
                            evidence=[{"path": str(ef_late), "sha256": _sha256_file(ef_late)}],
                            run_no=1, authorized_roots=[str(wv)], actor="dsh")

            board_app = BoardApp(rv, cv, token="", mode="synthetic", source="synthetic")
            _, snap_payload = board_app.handle("GET", f"/api/board/snapshot?task={t_v24}", {})
            _, needs_payload = board_app.handle("GET", f"/api/needs-you?task={t_v24}", {})
            base_inner = dict(snap_payload.get("snapshot") or snap_payload)
            base_inner["taskId"] = t_v24
            base_inner["task"] = dict(base_inner.get("task") or {}, id=t_v24)
            shared_state: dict[str, Any] = {
                "apiFirstObservedMs": 0.0,
                "snapshot": {"ok": True, "source": "synthetic", "snapshot": dict(base_inner, source="synthetic", synthetic=True)},
                "needs": dict(needs_payload, source="synthetic"),
            }

            class _V24Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    path = self.path.split("?", 1)[0]
                    if path == "/api/board/snapshot":
                        if shared_state["apiFirstObservedMs"] == 0.0:
                            shared_state["apiFirstObservedMs"] = time.time() * 1000.0
                        body = json.dumps(shared_state["snapshot"], ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if path in ("/api/needs-you", "/api/board/needs"):
                        body = json.dumps(shared_state["needs"], ensure_ascii=False).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    rel = "index.html" if path in ("/", "") else path.lstrip("/")
                    fpath = (v24_dir / rel).resolve()
                    if not fpath.is_file() or (v24_dir.resolve() not in fpath.parents and fpath != v24_dir.resolve()):
                        self.send_error(404)
                        return
                    ctype = "text/html; charset=utf-8"
                    if fpath.suffix == ".js":
                        ctype = "application/javascript; charset=utf-8"
                    elif fpath.suffix == ".css":
                        ctype = "text/css; charset=utf-8"
                    data = fpath.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            port = _free_port()
            srv = ThreadingHTTPServer(("127.0.0.1", port), _V24Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            v24_evidence: dict[str, Any] = {}
            try:
                from playwright.sync_api import sync_playwright
                import window_timing

                launch_kwargs: dict[str, Any] = {"headless": True}
                edge_bin = getattr(window_timing, "EDGE", "")
                if edge_bin and Path(edge_bin).is_file():
                    launch_kwargs["executable_path"] = edge_bin

                with sync_playwright() as pw:
                    browser = pw.chromium.launch(**launch_kwargs)
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
                    page.wait_for_function(
                        "(tid) => document.body.innerText.includes(tid) && document.querySelectorAll('.agent-card').length >= 1",
                        arg=t_v24.upper(),
                        timeout=10000,
                    )
                    dom_rendered_ms = time.time() * 1000.0
                    needs_items_cnt = page.locator("#needs-list > *, .needs-item").count()
                    needs_count_txt = page.locator("#needs-count").inner_text().strip() if page.locator("#needs-count").count() > 0 else "0"
                    all_cards = page.locator("#board .agent-card").all_inner_texts()
                    dsh_card_text = next((t for t in all_cards if "DSH" in t.upper()), " | ".join(all_cards))
                    # 精确断言：Needs 列表存在待核条目，DSH 卡片展示暂停/待核状态且未被迟到旧回执改写为已交回/已验收
                    pause_visible = (
                        (needs_items_cnt > 0 or int(needs_count_txt or "0") > 0)
                        and ("暂停" in dsh_card_text or "待核" in dsh_card_text or "阻塞" in dsh_card_text)
                        and ("已交回" not in dsh_card_text)
                        and ("已验收" not in dsh_card_text)
                    )
                    self.assertTrue(
                        pause_visible,
                        f"pause_visible=False: needs_items={needs_items_cnt}, needs_count={needs_count_txt!r}, dsh_card={dsh_card_text!r}",
                    )

                    # 在 synthetic 来源下写入一条本地 Steering 草稿
                    syn_draft = "SYNTHETIC-ONLY-DRAFT-999"
                    inp = page.locator("#steer-input, textarea").first
                    if inp.count() > 0:
                        inp.fill(syn_draft)
                        add_btn = page.locator("#steer-add, button[type='submit']").first
                        if add_btn.count() > 0:
                            add_btn.click()
                            page.wait_for_timeout(300)
                    syn_keys = page.evaluate("() => Object.keys(localStorage)")
                    syn_has_draft = page.evaluate(
                        "(txt) => Object.values(localStorage).some(v => String(v).includes(txt))",
                        syn_draft,
                    )

                    # 切换同一任务号 t_v24 到 real 来源，验证草稿隔离（real 视图不可见 synthetic 草稿）
                    shared_state["snapshot"] = {
                        "ok": True,
                        "source": "real",
                        "snapshot": dict(base_inner, source="real", synthetic=False),
                    }
                    shared_state["needs"]["source"] = "real"
                    page.reload(wait_until="domcontentloaded")
                    page.wait_for_function(
                        "(tid) => document.body.innerText.includes(tid) && document.querySelectorAll('.agent-card').length >= 1",
                        arg=t_v24.upper(),
                        timeout=10000,
                    )
                    page.wait_for_timeout(300)
                    real_body = page.inner_text("body")
                    real_shows_syn_draft = syn_draft in real_body

                    browser.close()

                v24_evidence = {
                    "taskId": t_v24,
                    "apiFirstObservedMs": round(shared_state["apiFirstObservedMs"], 2),
                    "domRenderedMs": round(dom_rendered_ms, 2),
                    "apiToDomLatencyMs": round(max(0.0, dom_rendered_ms - shared_state["apiFirstObservedMs"]), 2),
                    "pauseAndStaleReceiptDomObserved": pause_visible,
                    "sameTaskIdCrossSourceDraftIsolation": {
                        "taskId": t_v24,
                        "syntheticStorageKeys": syn_keys,
                        "syntheticDraftPersisted": bool(syn_has_draft),
                        "realViewLeaksSyntheticDraft": bool(real_shows_syn_draft),
                    },
                }
                self.assertTrue(pause_visible)
                self.assertTrue(syn_has_draft)
                self.assertFalse(real_shows_syn_draft)
            finally:
                srv.shutdown()
                srv.server_close()

        _write_r5_evidence(
            "r5-item5-win-pipe-and-v24",
            {
                "windowsIsolationProbe": win_probe,
                "v24Supplemental": v24_evidence,
            },
        )


if __name__ == "__main__":
    unittest.main()
