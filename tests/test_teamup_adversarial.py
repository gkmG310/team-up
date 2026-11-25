"""Adversarial regression tests proving closure of all Codex review counterexamples (P0-1..P0-4, P1, P2, P3)."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

TESTS_DIR = Path(__file__).resolve().parent
WORK_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(WORK_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(WORK_ROOT / "scripts"))

import config_rollback
from trisession.adapters import AntigravityWakeAdapter, build_registry
from trisession.antigravity_wakes import dispatch_wake, main as wakes_cli_main
from trisession.board import BoardApp
from trisession.core import DomainError, Service
from trisession.mcp_server import ToolServer
from trisession.admin_auth import get_current_windows_token_identity
from host_proof_fixture import fixture_connection_proof, handle_fixture_message as handle_message, register_fixture_connection
from trisession.scheduler import (
    load_quotas,
    probe_presence,
    recommend_controller,
    schedule_plan,
    sync_quotas_from_ccswitch,
)


def _ev(host: str, sid: str) -> dict:
    return {
        "method": "fixture",
        "host": host,
        "session_id": sid,
        "host_version": "1.0",
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def _init_real_svc(state_root: Path, config_dir: Path):
    from trisession.admin_auth import get_current_windows_token_identity as _cur_tok, sign_operation_grant
    sec = "adv-real-secret"
    lid = f"LEDGER-ADV-{uuid.uuid4().hex[:8]}"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "deployment.json").write_text(json.dumps({
        "deployment_id": f"DEP-ADV-{uuid.uuid4().hex[:8]}",
        "ledger_instance_id": lid,
        "state_root": str(state_root),
        "service_sid": _cur_tok().user_sid or "S-1-5-21-1000-1000-1000-500",
        "allowed_admin_sids": ["S-1-5-21-1000-1000-1000-500"],
        "trusted_issuers": {
            "adv-issuer": {
                "fingerprint_sha256": hashlib.sha256(sec.encode("utf-8")).hexdigest(),
                "key_material": sec,
                "allowed_roles": ["codex", "antigravity"],
            }
        },
        "allowed_material_fingerprints": [],
    }), encoding="utf-8")
    reg = build_registry(state_root / "real", config_dir, mode="native")
    svc = Service(state_root, reg, source="real", trusted_config_owners=[_cur_tok().user_sid])

    def _grant(action: str, task_id: str = "", role: str = "codex") -> dict:
        _, lg = svc._read_live_control_state()
        br = svc.binding(role) or {}
        return sign_operation_grant(
            secret=sec, issuer_id="adv-issuer", role=role, action=action,
            ledger_id=lid, control_generation=lg,
            binding_generation=str(br.get("generation") or "0"),
            task_id=task_id,
        )

    return svc, reg, _grant


def _proof_service(root: Path, config: Path, session_id: str):
    svc, _, grant = _init_real_svc(root, config)
    for role, host, sid, transport in (
        ("codex", "codex-desktop", "fixture-controller", "self"),
        ("antigravity", "antigravity-desktop", session_id, "mcp-claim"),
    ):
        svc.set_operation_grant(grant("bind"))
        svc.bind(
            role=role, host=host, session_id=sid, account="fixture", workspace=str(config.parent),
            host_version="1", harness=role, transport=transport, verified=True, evidence=_ev(host, sid),
        )
    return svc, get_current_windows_token_identity()



def _write_proof(
    db: Path,
    conv_digest: str,
    tool_name: str,
    arguments: dict,
    *,
    connection_id: str = "",
    binding_generation: str = "",
    task_id: str = "",
    legacy_schema: bool = False,
) -> str:
    canon = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    args_sha = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    now = time.time()
    nonce = uuid.uuid4().hex
    with closing(sqlite3.connect(str(db))) as conn:
        if legacy_schema:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS proofs ("
                "nonce TEXT PRIMARY KEY, conv_digest TEXT, tool_name TEXT, args_sha TEXT, "
                "issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL)"
            )
            conn.execute(
                "INSERT INTO proofs VALUES (?, ?, ?, ?, ?, ?, 0, NULL)",
                (nonce, conv_digest, tool_name, args_sha, now, now + 60),
            )
        else:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS proofs ("
                "nonce TEXT PRIMARY KEY, conv_digest TEXT, tool_name TEXT, args_sha TEXT, "
                "issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL, "
                "connection_id TEXT, binding_generation TEXT, task_id TEXT, attempt_no INTEGER)"
            )
            conn.execute(
                "INSERT INTO proofs VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, 0)",
                (nonce, conv_digest, tool_name, args_sha, now, now + 60,
                 connection_id, binding_generation, task_id),
            )
        conn.commit()
    return nonce


class TeamUpAdversarialTests(unittest.TestCase):
    def test_p0_1_legacy_proof_schema_rejected_and_http_session_bound(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config"
            (cfg / "mcp").mkdir(parents=True)
            ep = {
                "endpointId": "antigravity",
                "sessionKey": "antigravity",
                "host": "antigravity-desktop",
                "workspace": str(root),
                "sessionId": "conv-real-1",
                "bindingGeneration": "1",
                "roots": [str(root)],
            }
            (cfg / "mcp" / "antigravity.json").write_text(json.dumps(ep), encoding="utf-8")
            digest = hashlib.sha256(b"conv-real-1").hexdigest()[:12]

            # 1. Legacy proof table missing connection_id / binding_generation / task_id MUST be rejected, proof untouched
            service, token = _proof_service(root / "state", cfg, "conv-real-1")
            legacy_db = root / "legacy.sqlite3"
            _write_proof(legacy_db, digest, "trisession_list_tasks", {}, legacy_schema=True)
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1", "TRISESSION_CONNECTION_ID": "conn-A"}):
                srv_legacy = ToolServer(root / "state", cfg, "antigravity", source="real", mode="native",
                                        proof_db=legacy_db, expected_conv_digest=digest,
                                        _coordinator_service=service, _caller_token=token)
                res = srv_legacy.call("trisession_list_tasks", {}, connection_id="conn-A")
                self.assertTrue(res["isError"])
                self.assertEqual(res["_meta"]["errorCode"], "proof_schema_invalid")
            with closing(sqlite3.connect(str(legacy_db))) as conn:
                used = conn.execute("SELECT used FROM proofs").fetchone()[0]
                self.assertEqual(used, 0)

            # 2. Missing connection_id in real mode MUST be rejected
            proof_db = root / "proofs.sqlite3"
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}, clear=False):
                os.environ.pop("TRISESSION_CONNECTION_ID", None)
                srv_no_conn = ToolServer(root / "state", cfg, "antigravity", source="real", mode="native",
                                         proof_db=proof_db, expected_conv_digest=digest,
                                          _coordinator_service=service, _caller_token=token)
                no_conn = srv_no_conn.call("trisession_list_tasks", {})
                self.assertTrue(no_conn["isError"])
                self.assertEqual(no_conn["_meta"]["errorCode"], "proof_connection_required")

                # 3. HTTP Mcp-Session-Id forwarded via handle_message(..., connection_id=...)
                _write_proof(proof_db, digest, "trisession_list_tasks", {},
                             connection_id="http-sess-1", binding_generation="1", task_id="")
                with closing(sqlite3.connect(str(proof_db))) as conn:
                    register_fixture_connection(
                        conn, connection_id="http-sess-1", endpoint_id="antigravity", conv_digest=digest,
                        client_sid=token.user_sid, binding_generation="1",
                    )
                    conn.commit()
                wrong_sess = handle_message(
                    srv_no_conn,
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "trisession_list_tasks", "arguments": {}}},
                    connection_id="http-sess-WRONG",
                )
                self.assertTrue(wrong_sess["result"]["isError"])
                self.assertEqual(wrong_sess["result"]["_meta"]["errorCode"], "mcp_connection_untrusted")

                # 4. Wrong task_id rejected (empty task_id in proof cannot wildcard a specific taskId)
                wrong_task_nonce = _write_proof(proof_db, digest, "trisession_list_tasks", {"taskId": "T-1"},
                             connection_id="http-sess-1", binding_generation="1", task_id="")
                wrong_task = handle_message(
                    srv_no_conn,
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "trisession_list_tasks", "arguments": {"taskId": "T-1"}}},
                    proof_nonce=wrong_task_nonce, connection_id="http-sess-1",
                )
                self.assertTrue(wrong_task["result"]["isError"])
                self.assertEqual(wrong_task["result"]["_meta"]["errorCode"], "proof_denied")

    def test_p0_2_concurrent_barrier_switch_omitted_actor_accept_and_legacy_migration(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            s_codex = Service(root, reg)
            s_switcher = Service(root, reg)

            # 1. Invalid target controller 'dsh' rejected
            with self.assertRaises(DomainError) as bad_target:
                s_switcher.set_control_role("dsh", actor="codex")
            self.assertEqual(bad_target.exception.code, "bad_role")

            # 2. Concurrent barrier test: pause s_codex.create_task AFTER auth check and BEFORE Store.record commit;
            #    simulate another process advancing control_state to antigravity#g2 directly in SQLite (even bypassing file lock)
            auth_done = threading.Event()
            switched_done = threading.Event()
            orig_record = s_codex._record
            errors: list[DomainError] = []

            def _barrier_record(*args, **kwargs):
                auth_done.set()
                switched_done.wait(timeout=5.0)
                return orig_record(*args, **kwargs)

            def _old_writer():
                try:
                    with patch.object(s_codex, "_record", side_effect=_barrier_record):
                        s_codex.create_task(title="stale concurrent task")
                except DomainError as exc:
                    errors.append(exc)

            t = threading.Thread(target=_old_writer)
            t.start()
            self.assertTrue(auth_done.wait(timeout=5.0))
            with closing(sqlite3.connect(str(s_switcher.store.db_path))) as conn:
                conn.execute(
                    "UPDATE control_state SET control_role='antigravity', generation=2, updated_at=? WHERE id=1",
                    (datetime.now(timezone.utc).isoformat(),),
                )
                conn.commit()
            switched_done.set()
            t.join(timeout=5.0)
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0].code, "controller_stale")
            self.assertEqual(s_switcher.store.rows("tasks"), [])

            # 3. With Antigravity as live controller, omitted actor (None) on accept_task MUST fail with only_codex
            s_ag = Service(root, reg)
            s_ag.bind(role="antigravity", host="ag", session_id="s-ag", account="a", workspace=str(root),
                      host_version="1", harness="antigravity", transport="self", verified=True,
                      evidence=_ev("ag", "s-ag"))
            tid = s_ag.create_task(
                title="ag led task",
                plan=[{"participant": "antigravity", "harness": "antigravity", "session": "antigravity",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            with self.assertRaises(DomainError) as omitted_err:
                s_ag.accept_task(task_id=tid, actor=None)
            self.assertEqual(omitted_err.exception.code, "only_codex")

        # 4. Legacy control_role.json migration requires verified target binding (rejects unbound & corrupt JSON)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "synthetic").mkdir(parents=True)
            (root / "synthetic" / "control_role.json").write_text(
                json.dumps({"control_role": "antigravity"}), encoding="utf-8"
            )
            with self.assertRaises(DomainError) as unbound_mig:
                Service(root, build_registry(root / "synthetic", root / "config", mode="synthetic"))
            self.assertEqual(unbound_mig.exception.code, "control_migration_failed")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg_pre = build_registry(root / "synthetic", root / "config", mode="synthetic")
            pre = Service(root, reg_pre)
            pre.bind(role="antigravity", host="ag", session_id="s-ag-mig", account="a", workspace=str(root),
                     host_version="1", harness="antigravity", transport="self", verified=True,
                     evidence=_ev("ag", "s-ag-mig"))
            with pre.store.connect() as conn:
                conn.execute("DELETE FROM control_state")
            (root / "synthetic" / "control_role.json").write_text(
                json.dumps({"control_role": "antigravity"}), encoding="utf-8"
            )
            migrated = Service(root, reg_pre)
            self.assertEqual(migrated.control_role, "antigravity")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "synthetic").mkdir(parents=True)
            (root / "synthetic" / "control_role.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(DomainError) as mig_err:
                Service(root, build_registry(root / "synthetic", root / "config", mode="synthetic"))
            self.assertEqual(mig_err.exception.code, "control_migration_failed")

    def test_p0_3_formal_antigravity_dispatch_readback_and_reserved_unknown_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # 1. Reserved state (crashed before send) replay MUST return reserved_unknown & non-zero CLI exit, send_count=0
            db = root / "wakes.sqlite3"
            with closing(sqlite3.connect(str(db))) as conn:
                conn.execute(
                    "CREATE TABLE antigravity_wakes ("
                    "delivery_id TEXT PRIMARY KEY, target_sha TEXT NOT NULL, content_sha TEXT NOT NULL, "
                    "state TEXT NOT NULL, reserved_at REAL NOT NULL, sent_at REAL, exit_code INTEGER, "
                    "stdout_sha TEXT, send_count INTEGER NOT NULL DEFAULT 0)"
                )
                conn.execute(
                    "INSERT INTO antigravity_wakes VALUES (?, ?, ?, 'reserved', ?, NULL, NULL, NULL, 0)",
                    ("DEL-res-1", hashlib.sha256(b"conv-1").hexdigest(),
                     hashlib.sha256(b"hello").hexdigest(), time.time()),
                )
                conn.commit()
            res = dispatch_wake(db, "DEL-res-1", "conv-1", "hello", sender=lambda *_: (0, "should-not-run"))
            self.assertEqual(res["status"], "reserved_unknown")
            self.assertEqual(res["record"]["send_count"], 0)
            cli_rc = wakes_cli_main(["--db", str(db), "--delivery-id", "DEL-res-1",
                                     "--target-id", "conv-1", "--content", "hello"])
            self.assertNotEqual(cli_rc, 0)

            # 2. Formal coordinator real/native dispatch + independent verify via AntigravityWakeAdapter
            cfg = root / "config"
            cfg.mkdir(parents=True)
            svc, reg, _gr = _init_real_svc(root, cfg)
            svc.set_operation_grant(_gr("bind"))
            svc.bind(role="codex", host="codex-desktop", session_id="codex-s1", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", verified=True,
                     evidence=_ev("codex-desktop", "codex-s1"))
            svc.set_operation_grant(_gr("bind"))
            svc.bind(role="antigravity", host="antigravity-desktop", session_id="ag-conv-1",
                     account="a", workspace=str(root), host_version="1", harness="antigravity",
                     transport="antigravity-wake", verified=True,
                     evidence=_ev("antigravity-desktop", "ag-conv-1"))
            svc.set_operation_grant(_gr("create_task"))
            tid = svc.create_task(
                title="formal ag wake",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex",
                     "task_role": "lead", "write_scope": "scope:merge"},
                    {"participant": "antigravity", "harness": "antigravity", "session": "antigravity",
                     "task_role": "worker", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]

            calls: list[tuple[str, str, str]] = []
            def _stub_sender(target_id: str, title: str, content: str, **_kwargs):
                calls.append((target_id, title, content))
                return 0, "ok-sent"

            svc.set_operation_grant(_gr("dispatch", task_id=tid))
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
                 patch("trisession.antigravity_wakes.default_sender", side_effect=_stub_sender):
                dispatched = svc.dispatch(task_id=tid, roles=["antigravity"])
                self.assertTrue(dispatched["ok"], dispatched)
                self.assertEqual(len(calls), 1)
                att = svc.attempt(tid, "antigravity", 1)
                self.assertEqual(att["state"], "delivered")
                verified = reg.verify("antigravity", "antigravity", {
                    "delivery_id": att["delivery_id"],
                    "host": "antigravity-desktop",
                    "session_id": "ag-conv-1",
                })
                self.assertEqual(verified["state"], "delivered")
                missing = reg.verify("antigravity", "antigravity", {
                    "delivery_id": "DEL-missing-fixture",
                    "host": "antigravity-desktop",
                    "session_id": "ag-conv-1",
                })
                self.assertEqual(missing["state"], "unknown")
                self.assertEqual(len(calls), 1)

    def test_p0_4_write_lock_after_handback_cross_source_and_atomic_rollback_guards(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc = Service(root, reg, source="synthetic")
            svc.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("c", "sc"))
            svc.bind(role="dsh", host="d", session_id="sd1", account="a", workspace=str(root),
                     host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("d", "sd1"))
            tid = svc.create_task(
                title="lock test",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex",
                     "task_role": "lead", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh",
                     "task_role": "be", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            # Simulate handed_back attempt that still has write_state='writing' and unconfirmed stop
            now_iso = datetime.now(timezone.utc).isoformat()
            with svc.store.connect() as conn:
                conn.execute(
                    "INSERT INTO attempts (task_id, role, attempt_no, dispatch_id, state, detail, "
                    "target_host, target_session_id, binding_generation, stop_state, children_stop_state, "
                    "host_stop_evidence, children_evidence, stop_evidence_json, last_confirmed_at, "
                    "timeout_after_seconds, write_state, delivery_id, receipt_id, run_no, created_at, updated_at) "
                    "VALUES (?, 'dsh', 1, ?, 'handed_back', '', 'd', 'sd1', 1, "
                    "'unconfirmed', 'unconfirmed', '', '', '', '', 60, 'writing', 'DEL-1', 'REC-1', 1, ?, ?)",
                    (tid, f"{tid}/dsh/a1", now_iso, now_iso),
                )
                conn.execute("UPDATE branches SET current_attempt='1', status='handed_back' WHERE task_id=? AND role='dsh'", (tid,))
                conn.execute(
                    "INSERT INTO receipts (receipt_id, task_id, role, attempt_no, kind, payload_sha256, state, "
                    "detail, refs, assertions_json, evidence_json, artifacts_json, content_sha256, run_no, handback_id, source, created_at) "
                    "VALUES ('REC-1', ?, 'dsh', 1, 'handback', 'sha', 'accepted', '', '', '[]', '[]', '[]', '', 1, '', 'synthetic', ?)",
                    (tid, now_iso),
                )
            # 1. Rebind in same workspace MUST be blocked by writing lock even though handed_back
            with self.assertRaises(DomainError) as rebind_err:
                svc.bind(role="dsh", host="d", session_id="sd2", account="a", workspace=str(root),
                         host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("d", "sd2"))
            self.assertEqual(rebind_err.exception.code, "claim_active_owner")

            # 2. New 'real' source ledger under same root MUST see synthetic unconfirmed write lock
            svc_real, _, _gr_real = _init_real_svc(root, root / "config-real")
            svc_real.set_operation_grant(_gr_real("bind"))
            svc_real.bind(role="codex", host="c-real", session_id="sc-real", account="a", workspace=str(root),
                          host_version="1", harness="codex", transport="self", verified=True,
                          evidence=_ev("c-real", "sc-real"))
            svc_real.set_operation_grant(_gr_real("create_task"))
            with self.assertRaises(DomainError) as cross_err:
                svc_real.create_task(title="bypass via real ledger")
            self.assertEqual(cross_err.exception.code, "unconfirmed_write_lock")

        # 3. config_rollback negative cases: corrupt backup 0-byte target change, newly user-created file preserved, exact list strip
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "opencode.json"
            original = {"plugin": ["user-teamup-helper", "teamup-bridge"]}
            cfg.write_text(json.dumps(original), encoding="utf-8")
            bk = config_rollback.backup_config_file(cfg, root / "bk", label="oc")

            # Exact list strip must NOT harm 'user-teamup-helper'
            config_rollback.strip_json_keys(cfg, top_key="plugin", remove_names=["teamup-bridge"])
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["plugin"], ["user-teamup-helper"])
            before_corrupt_bytes = cfg.read_bytes()

            # Corrupt backup must raise WITHOUT touching target file
            Path(bk["backup_path"]).write_text("CORRUPTED", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                config_rollback.restore_from_manifest(Path(bk["manifest_path"]))
            self.assertEqual(cfg.read_bytes(), before_corrupt_bytes)

            # File absent at backup time, later created by user -> restore MUST NOT delete user file
            later = root / "user-later.json"
            bk2 = config_rollback.backup_config_file(later, root / "bk", label="later")
            later.write_text('{"user": true}', encoding="utf-8")
            with self.assertRaises(RuntimeError):
                config_rollback.restore_from_manifest(Path(bk2["manifest_path"]))
            self.assertTrue(later.is_file())
            self.assertEqual(later.read_text(encoding="utf-8"), '{"user": true}')

    def test_new_features_plan_gate_mcp_overlap_root_path_and_needs_you_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc = Service(root, reg)
            svc.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("c", "sc"))
            svc.bind(role="dsh", host="d", session_id="sd", account="a", workspace=str(root),
                     host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("d", "sd"))
            svc.bind(role="kimi", host="k", session_id="sk", account="a", workspace=str(root),
                     host_version="1", harness="kimi", transport="mcp-claim", verified=True, evidence=_ev("k", "sk"))

            # 1. Overlapping exclusive_paths rejected at create_task
            with self.assertRaises(DomainError) as ov_err:
                svc.create_task(
                    title="overlap",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex",
                         "task_role": "lead", "write_scope": "scope:merge"},
                        {"participant": "dsh", "harness": "dsh", "session": "dsh",
                         "task_role": "a", "write_scope": "scope:branch", "exclusive_paths": ["src/allowed"]},
                        {"participant": "kimi", "harness": "kimi", "session": "kimi",
                         "task_role": "b", "write_scope": "scope:branch", "exclusive_paths": ["src/allowed/sub"]},
                    ],
                )
            self.assertEqual(ov_err.exception.code, "exclusive_path_overlap")

            # 2. Plan confirm gate blocks BOTH dispatch AND MCP claim_mcp_task, and invalidates after update_scope
            tid = svc.create_task(
                title="gated",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex",
                     "task_role": "lead", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh",
                     "task_role": "be", "write_scope": "scope:branch", "exclusive_paths": ["src/allowed"]},
                ],
                require_plan_confirm=True,
            )["task"]["task_id"]
            ep = {"endpointId": "dsh", "sessionKey": "dsh", "host": "d", "workspace": str(root),
                  "sessionId": "sd", "roots": [str(root)]}
            with self.assertRaises(DomainError) as mcp_err:
                svc.claim_mcp_task(endpoint=ep, task_id=tid)
            self.assertEqual(mcp_err.exception.code, "plan_unconfirmed")

            # Confirm plan (with explicit version) -> update_scope -> stale v1 confirmation rejected!
            svc.confirm_plan(task_id=tid, expected_version=1)
            svc.update_scope(task_id=tid, scope="changed scope")
            with self.assertRaises(DomainError) as re_err:
                svc.claim_mcp_task(endpoint=ep, task_id=tid)
            self.assertEqual(re_err.exception.code, "plan_unconfirmed")

            # Stale v1 confirmation must NOT confirm v2!
            with self.assertRaises(DomainError) as stale_ver:
                svc.confirm_plan(task_id=tid, expected_version=1)
            self.assertEqual(stale_ver.exception.code, "plan_version_mismatch")
            with self.assertRaises(DomainError) as no_ver:
                svc.confirm_plan(task_id=tid)
            self.assertEqual(no_ver.exception.code, "plan_version_required")

            # Confirm again with v2, claim, then test exclusive_paths rejects 'other/src/allowed/fixture.txt'
            svc.confirm_plan(task_id=tid, expected_version=2)
            claimed = svc.claim_mcp_task(endpoint=ep, task_id=tid)
            sneaky = root / "other" / "src" / "allowed" / "fixture.txt"
            sneaky.parent.mkdir(parents=True)
            sneaky.write_text("sneaky", encoding="utf-8")
            with self.assertRaises(DomainError) as path_err:
                svc.submit_mcp_result(
                    endpoint=ep, task_id=tid, claim_receipt_id=claimed["claimReceiptId"],
                    summary="bad path",
                    assertions=[{"name": "ok", "passed": True}],
                    artifacts=[{"path": str(sneaky), "sha256": hashlib.sha256(b"sneaky").hexdigest()}],
                )
            self.assertEqual(path_err.exception.code, "exclusive_path_violation")

            # 3. /api/needs-you must NOT leak Bearer tokens or session UUIDs from branch blocker/pause_reason
            secret_tok = "Bearer sk-sim-secret-99999"
            secret_uuid = "12345678-1234-5678-1234-567812345678"
            with svc.store.connect() as conn:
                conn.execute(
                    "UPDATE branches SET status='blocked', blocker=?, pause_state='pending', pause_reason=? "
                    "WHERE task_id=? AND role='dsh'",
                    (f"err {secret_tok} sid={secret_uuid}", f"pause {secret_tok} {secret_uuid}", tid),
                )
            board = BoardApp(root, root / "config", mode="synthetic", source="synthetic")
            code, payload = board.handle("GET", "/api/needs-you")
            self.assertEqual(code, 200)
            dumped = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(secret_tok, dumped)
            self.assertNotIn(secret_uuid, dumped)
            self.assertNotIn("sk-sim-secret", dumped)

    def test_p1_stale_ccswitch_cannot_change_recommendation_and_presence_probe(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "cc-switch.db"
            qpath = root / "quotas.json"
            with closing(sqlite3.connect(str(db))) as conn:
                conn.execute("CREATE TABLE usage_daily_rollups (date TEXT, app_type TEXT, total_cost_usd REAL, request_count INTEGER)")
                # Stale data claims codex spent 95/100 (5% left) and antigravity 0/20 (100% left)
                conn.execute("INSERT INTO usage_daily_rollups VALUES ('2025-01-01', 'codex', 95.0, 10)")
                conn.execute("INSERT INTO usage_daily_rollups VALUES ('2025-01-01', 'antigravity', 0.0, 5)")
                conn.commit()
            res = sync_quotas_from_ccswitch(db, qpath, since_date="2025-01-01", stale_days=7)
            self.assertTrue(res["stale"])
            self.assertTrue(res["advisory_only"])
            # load_quotas MUST ignore stale entries so recommendation stays 'codex'
            loaded = load_quotas(qpath)
            self.assertEqual(loaded, {})
            plan = schedule_plan(
                "demoapp_backend_parallel",
                control_role="auto",
                quotas=loaded or None,
                available_agents=["codex", "antigravity", "opencode", "dsh"],
            )
            self.assertEqual(plan["control_role"], "codex")

        # Presence probe
        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
            def log_message(self, *_):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            pres = probe_presence({"dsh": f"http://127.0.0.1:{port}/health", "dead": "http://127.0.0.1:1/health"}, timeout=1.0)
            self.assertTrue(pres["dsh"]["online"])
            self.assertFalse(pres["dead"]["online"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_audit_followups_batch_injection_manifest_nan_and_cross_branch_exclusive(self) -> None:
        # 1. BatBadBut cmd.exe metacharacter rejection
        from trisession.antigravity_wakes import default_sender
        with self.assertRaises(ValueError):
            default_sender("conv-1", "T1", 'hi"&whoami&"', agentapi_path=Path("agentapi.bat"))

        # 2. Adapter conflict -> unknown (never failed/not_delivered); 0-byte db verify -> not_delivered
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "real", root / "config", mode="native")
            adapter = reg._get("antigravity", "antigravity")
            self.assertIsInstance(adapter, AntigravityWakeAdapter)
            # 0-byte empty sqlite db -> schema_missing -> MUST return 'unknown' (never not_delivered!)
            wake_db = root / "real" / "antigravity_wakes.sqlite3"
            wake_db.parent.mkdir(parents=True, exist_ok=True)
            wake_db.write_bytes(b"")
            self.assertEqual(adapter.verify({"delivery_id": "DEL-0", "session_id": "c1"})["state"], "unknown")
            wake_db.unlink()
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
                 patch("trisession.antigravity_wakes.default_sender", return_value=(0, "ok")):
                r1 = adapter.deliver({"delivery_id": "DEL-c", "session_id": "c1", "body": "body-1"})
                self.assertEqual(r1["state"], "delivered")
                r2 = adapter.deliver({"delivery_id": "DEL-c", "session_id": "c1", "body": "body-DIFFERENT"})
                self.assertEqual(r2["state"], "unknown")

        # 3. config_rollback missing existed_before must NOT unlink target; strip None & no-op leaves file intact
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "opencode.json"
            target.write_text('{"plugin": ["keep", "None"]}', encoding="utf-8")
            before = target.read_bytes()
            res = config_rollback.strip_json_keys(target, top_key="plugin", remove_names=[None, "missing"])
            self.assertFalse(res["modified"])
            self.assertEqual(target.read_bytes(), before)
            bad_manifest = root / "bad.manifest.json"
            bad_manifest.write_text(json.dumps({
                "target": str(target),
                "applied_sha256": config_rollback.sha256_file(target),
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                config_rollback.restore_from_manifest(bad_manifest)
            self.assertTrue(target.is_file())

        # 4. scheduler future date + 0-req laundering + NaN guard
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "cc.db"
            qpath = root / "quotas.json"
            today_str = datetime.now(timezone.utc).date().isoformat()
            with closing(sqlite3.connect(str(db))) as conn:
                conn.execute("CREATE TABLE usage_daily_rollups (date TEXT, app_type TEXT, total_cost_usd REAL, request_count INTEGER)")
                conn.execute("INSERT INTO usage_daily_rollups VALUES ('2025-01-01', 'codex', 95.0, 50)")
                conn.execute("INSERT INTO usage_daily_rollups VALUES (?, 'codex', 0.0, 0)", (today_str,))
                conn.execute("INSERT INTO usage_daily_rollups VALUES ('2099-12-31', 'dsh', 50.0, 10)")
                conn.commit()
            synced = sync_quotas_from_ccswitch(db, qpath, since_date="2025-01-01", stale_days=7)
            self.assertTrue(synced["stale"])
            self.assertEqual(load_quotas(qpath), {})
            ctrl, _ = recommend_controller({"codex": 0.05, "antigravity": float("nan")})
            self.assertEqual(ctrl, "codex")

        # 5. Case-insensitive exclusive_paths overlap & undeclared branch blocked from other's exclusive dir
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc = Service(root, reg)
            for r, t_mode in (("codex", "self"), ("dsh", "mcp-claim"), ("kimi", "mcp-claim")):
                svc.bind(role=r, host=r, session_id=f"s-{r}", account="a", workspace=str(root),
                         host_version="1", harness=r, transport=t_mode, verified=True, evidence=_ev(r, f"s-{r}"))
            with self.assertRaises(DomainError) as ci_err:
                svc.create_task(
                    title="ci overlap",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch", "exclusive_paths": ["src/Core"]},
                        {"participant": "kimi", "harness": "kimi", "session": "kimi", "write_scope": "scope:branch", "exclusive_paths": ["src/core"]},
                    ],
                )
            self.assertEqual(ci_err.exception.code, "exclusive_path_overlap")

            tid = svc.create_task(
                title="cross branch guard",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch", "exclusive_paths": ["src/backend"]},
                    {"participant": "kimi", "harness": "kimi", "session": "kimi", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            kimi_ep = {"endpointId": "kimi", "sessionKey": "kimi", "host": "kimi", "workspace": str(root),
                       "sessionId": "s-kimi", "roots": [str(root)]}
            clm = svc.claim_mcp_task(endpoint=kimi_ep, task_id=tid)
            target_be = root / "src" / "backend" / "secret.py"
            target_be.parent.mkdir(parents=True)
            target_be.write_text("x=1", encoding="utf-8")
            with self.assertRaises(DomainError) as cross_ex:
                svc.submit_mcp_result(
                    endpoint=kimi_ep, task_id=tid, claim_receipt_id=clm["claimReceiptId"],
                    summary="trespass",
                    assertions=[{"name": "ok", "passed": True}],
                    artifacts=[{"path": str(target_be), "sha256": hashlib.sha256(b"x=1").hexdigest()}],
                )
            self.assertEqual(cross_ex.exception.code, "exclusive_path_violation")

    def test_codex_round3_counterexamples_all_closed(self) -> None:
        from datetime import timedelta
        from trisession.scheduler import save_quotas

        # 1. P0-1: Future-issued proof (+60s) must NOT be consumed or enter business logic
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config"
            (cfg / "mcp").mkdir(parents=True)
            ep = {
                "endpointId": "antigravity", "sessionKey": "antigravity",
                "host": "antigravity-desktop", "workspace": str(root),
                "sessionId": "conv-f1", "bindingGeneration": "1", "roots": [str(root)],
            }
            (cfg / "mcp" / "antigravity.json").write_text(json.dumps(ep), encoding="utf-8")
            proof_db = root / "future.sqlite3"
            digest = hashlib.sha256(b"conv-f1").hexdigest()[:12]
            args_sha = hashlib.sha256(b"{}").hexdigest()
            now = time.time()
            with closing(sqlite3.connect(str(proof_db))) as conn:
                conn.execute(
                    "CREATE TABLE proofs (nonce TEXT PRIMARY KEY, conv_digest TEXT, tool_name TEXT, "
                    "args_sha TEXT, issued_at REAL, expires_at REAL, used INTEGER DEFAULT 0, used_at REAL, "
                    "connection_id TEXT, binding_generation TEXT, task_id TEXT)"
                )
                conn.execute(
                    "INSERT INTO proofs VALUES (?, ?, 'trisession_list_tasks', ?, ?, ?, 0, NULL, 'conn-f', '1', '')",
                    ("n-future", digest, args_sha, now + 60.0, now + 120.0),
                )
                conn.commit()
            service, token = _proof_service(root / "state", cfg, "conv-f1")
            with closing(sqlite3.connect(str(proof_db))) as conn:
                register_fixture_connection(
                    conn, connection_id="conn-f", endpoint_id="antigravity", conv_digest=digest,
                    client_sid=token.user_sid, binding_generation="1",
                )
                conn.commit()
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1", "TRISESSION_CONNECTION_ID": "conn-f"}):
                srv = ToolServer(root / "state", cfg, "antigravity", source="real", mode="native",
                                 proof_db=proof_db, expected_conv_digest=digest,
                                  _coordinator_service=service, _caller_token=token)
                res = srv.call("trisession_list_tasks", {}, connection_id="conn-f",
                               connection_proof=fixture_connection_proof("conn-f"), proof_nonce="n-future")
                self.assertTrue(res["isError"])
                self.assertEqual(res["_meta"]["errorCode"], "proof_denied")
            with closing(sqlite3.connect(str(proof_db))) as conn:
                self.assertEqual(conn.execute("SELECT used FROM proofs WHERE nonce='n-future'").fetchone()[0], 0)

        # 2. P0-2: Unbound target controller rejected; rotated controller cannot accept with plain role label 'codex'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc = Service(root, reg)
            with self.assertRaises(DomainError) as unbound_err:
                svc.set_control_role("antigravity", actor="codex")
            self.assertEqual(unbound_err.exception.code, "target_binding_required")

            secret_tok = "codex-acceptor-secret-2026"
            tok_hash = hashlib.sha256(secret_tok.encode()).hexdigest()
            svc.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", manifest_hash=tok_hash,
                     verified=True, evidence=_ev("c", "sc"))
            svc.configure_acceptor_trust_root(token=secret_tok)
            svc.bind(role="antigravity", host="ag", session_id="sag", account="a", workspace=str(root),
                     host_version="1", harness="antigravity", transport="self", verified=True,
                     evidence=_ev("ag", "sag"))
            svc.set_control_role("antigravity", actor="codex")

            s_ag = Service(root, reg)
            tid = s_ag.create_task(
                title="ag task",
                plan=[{"participant": "antigravity", "harness": "antigravity", "session": "antigravity",
                       "task_role": "lead", "write_scope": "scope:merge"}],
            )["task"]["task_id"]
            s_ag.dispatch(task_id=tid)
            ev_f = root / "ag.log"
            ev_f.write_text("ok", encoding="utf-8")
            ev_row = {"path": str(ev_f), "sha256": hashlib.sha256(b"ok").hexdigest()}
            hb = s_ag.handback(task_id=tid, role="antigravity", attempt_no=1, handback_state="final",
                               summary="done", assertions=[{"name": "ok", "passed": True}],
                               evidence=[ev_row], run_no=1, actor="antigravity")["receipt"]
            s_ag.review(task_id=tid, role="antigravity", decision="accept", attempt_no=1,
                        handback_id=hb["receipt_id"], actor="antigravity")
            # Plain 'codex' role label WITHOUT trusted token MUST be denied (0 accept events)
            with self.assertRaises(DomainError) as lbl_err:
                s_ag.accept_task(task_id=tid, actor="codex")
            self.assertEqual(lbl_err.exception.code, "codex_identity_unverified")
            # With matching trusted token -> succeeds
            acc = s_ag.accept_task(task_id=tid, actor="codex", acceptor_token=secret_tok)
            self.assertTrue(acc["ok"])

        # 3. P0-3: Non-zero exit code (exit 7) after process launched -> stays 'unknown', re-dispatch blocked (send count stays 1!)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config"
            cfg.mkdir(parents=True)
            svc, reg, _gr3 = _init_real_svc(root, cfg)
            svc.set_operation_grant(_gr3("bind"))
            svc.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("c", "sc"))
            svc.set_operation_grant(_gr3("bind"))
            svc.bind(role="antigravity", host="ag", session_id="ag-7", account="a", workspace=str(root),
                     host_version="1", harness="antigravity", transport="antigravity-wake", verified=True,
                     evidence=_ev("ag", "ag-7"))
            svc.set_operation_grant(_gr3("create_task"))
            tid = svc.create_task(
                title="exit7 uncertain",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "antigravity", "harness": "antigravity", "session": "antigravity", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            send_calls = {"n": 0}
            def _exit7_sender(*_args, **_kwargs):
                send_calls["n"] += 1
                return 7, "maybe-sent-then-crashed"
            with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
                 patch("trisession.antigravity_wakes.default_sender", side_effect=_exit7_sender):
                svc.set_operation_grant(_gr3("dispatch", task_id=tid))
                d1 = svc.dispatch(task_id=tid, roles=["antigravity"])
                self.assertFalse(d1["ok"])
                self.assertEqual(svc.attempt(tid, "antigravity", 1)["state"], "unknown")
                # Second dispatch MUST be blocked without invoking sender again
                svc.set_operation_grant(_gr3("dispatch", task_id=tid))
                d2 = svc.dispatch(task_id=tid, roles=["antigravity"])
                self.assertFalse(d2["ok"])
                self.assertEqual(send_calls["n"], 1)

        # 4. P0-4: Post-acceptance cross-namespace write lock persists until stop_confirm; rollback refuses missing applied_sha256
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg_syn = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc_syn = Service(root, reg_syn, source="synthetic")
            svc_syn.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                         host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("c", "sc"))
            svc_syn.bind(role="dsh", host="d", session_id="sd", account="a", workspace=str(root),
                         host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("d", "sd"))
            tid = svc_syn.create_task(
                title="post-accept lock",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                ],
            )["task"]["task_id"]
            ev_f = root / "syn.log"
            ev_f.write_text("ok", encoding="utf-8")
            ev_row = {"path": str(ev_f), "sha256": hashlib.sha256(b"ok").hexdigest()}
            svc_syn.dispatch(task_id=tid, roles=["codex"])
            hb_c = svc_syn.handback(task_id=tid, role="codex", attempt_no=1, handback_state="final",
                                    summary="ok", assertions=[{"name": "ok", "passed": True}],
                                    evidence=[ev_row], run_no=1, actor="codex")["receipt"]
            svc_syn.review(task_id=tid, role="codex", decision="accept", attempt_no=1, handback_id=hb_c["receipt_id"])
            ep = {"endpointId": "dsh", "sessionKey": "dsh", "host": "d", "workspace": str(root),
                  "sessionId": "sd", "roots": [str(root)]}
            clm = svc_syn.claim_mcp_task(endpoint=ep, task_id=tid)
            sub = svc_syn.submit_mcp_result(endpoint=ep, task_id=tid, claim_receipt_id=clm["claimReceiptId"],
                                            summary="ok", assertions=[{"name": "ok", "passed": True}],
                                            evidence=[ev_row], run_no=1)
            svc_syn.review(task_id=tid, role="dsh", decision="accept", attempt_no=1,
                           handback_id=sub["receipt"]["receipt_id"])
            svc_syn.accept_task(task_id=tid)
            # Even AFTER accepted, attempts are still write_state='writing' without stop_confirm -> cross-source blocked!
            svc_real, _, _gr4 = _init_real_svc(root, root / "config-real4")
            svc_real.set_operation_grant(_gr4("bind"))
            svc_real.bind(role="codex", host="c-real2", session_id="sc-real2", account="a", workspace=str(root),
                          host_version="1", harness="codex", transport="self", verified=True,
                          evidence=_ev("c-real2", "sc-real2"))
            svc_real.set_operation_grant(_gr4("create_task"))
            with self.assertRaises(DomainError) as post_err:
                svc_real.create_task(title="blocked after accept")
            self.assertEqual(post_err.exception.code, "unconfirmed_write_lock")
            # After public stop_confirm clears write locks -> cross-source succeeds
            svc_syn.adapters.synthetic("dsh").mark_stopped(tid, 1)
            for _role_s in ("codex", "dsh"):
                svc_syn.stop_confirm(
                    task_id=tid, role=_role_s, attempt_no=1,
                    evidence=f"post-accept-stop:{_role_s}",
                    children_stopped=True,
                    children_evidence="child-stopped",
                    actor="codex",
                )
            svc_real.set_operation_grant(_gr4("create_task"))
            self.assertTrue(svc_real.create_task(title="recovered after stop")["ok"])

            # Existing config edited by user when applied_sha256 is missing -> MUST refuse & preserve user edit
            cfg_f = root / "user.json"
            cfg_f.write_text('{"v": 1}', encoding="utf-8")
            bk = config_rollback.backup_config_file(cfg_f, root / "bks", label="u1")
            cfg_f.write_text('{"v": "user-edit"}', encoding="utf-8")
            with self.assertRaises(RuntimeError):
                config_rollback.restore_from_manifest(Path(bk["manifest_path"]))
            self.assertEqual(cfg_f.read_text(encoding="utf-8"), '{"v": "user-edit"}')
            config_rollback.record_applied_change(Path(bk["manifest_path"]))
            restored = config_rollback.restore_from_manifest(Path(bk["manifest_path"]))
            self.assertEqual(restored["action"], "restored_exact_bytes")
            self.assertEqual(cfg_f.read_text(encoding="utf-8"), '{"v": 1}')
            cfg_f.unlink()
            with self.assertRaisesRegex(RuntimeError, "文件已缺失"):
                config_rollback.restore_from_manifest(Path(bk["manifest_path"]))
            self.assertFalse(cfg_f.exists())

        # 5. Parent-child workspace physical exclusive directory overlap blocked at create_task
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sub = root / "sub"
            (sub / "shared").mkdir(parents=True)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc = Service(root, reg)
            svc.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("c", "sc"))
            svc.bind(role="dsh", host="d", session_id="sd", account="a", workspace=str(root),
                     host_version="1", harness="dsh", transport="mcp-claim", verified=True, evidence=_ev("d", "sd"))
            svc.bind(role="kimi", host="k", session_id="sk", account="a", workspace=str(sub),
                     host_version="1", harness="kimi", transport="mcp-claim", verified=True, evidence=_ev("k", "sk"))
            with self.assertRaises(DomainError) as pc_err:
                svc.create_task(
                    title="parent child overlap",
                    plan=[
                        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                        {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch", "exclusive_paths": ["sub/shared"]},
                        {"participant": "kimi", "harness": "kimi", "session": "kimi", "write_scope": "scope:branch", "exclusive_paths": ["shared"]},
                    ],
                )
            self.assertEqual(pc_err.exception.code, "exclusive_path_overlap")

        # 6. Board /api/needs-you detects expired binding and clears after renewal
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reg = build_registry(root / "synthetic", root / "config", mode="synthetic")
            svc = Service(root, reg)
            past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            future = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
            svc.bind(role="codex", host="c", session_id="sc", account="a", workspace=str(root),
                     host_version="1", harness="codex", transport="self", verified=True, evidence=_ev("c", "sc"))
            svc.bind(role="dsh", host="d", session_id="sd", account="a", workspace=str(root),
                     host_version="1", harness="dsh", transport="mcp-claim", verified=True,
                     valid_until=past, evidence=_ev("d", "sd"))
            svc.create_task(
                title="expired binding board check",
                plan=[
                    {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
                    {"participant": "dsh", "harness": "dsh", "session": "dsh", "write_scope": "scope:branch"},
                ],
            )
            board = BoardApp(root, root / "config", mode="synthetic", source="synthetic")
            _, p1 = board.handle("GET", "/api/needs-you")
            self.assertTrue(any(i["kind"] == "binding_unverified" and i["role"] == "dsh" for i in p1["items"]))
            svc.bind(role="dsh", host="d", session_id="sd", account="a", workspace=str(root),
                     host_version="1", harness="dsh", transport="mcp-claim", verified=True,
                     valid_until=future, evidence=_ev("d", "sd"))
            _, p2 = board.handle("GET", "/api/needs-you")
            self.assertFalse(any(i["kind"] == "binding_unverified" and i["role"] == "dsh" for i in p2["items"]))

        # 7. Scheduler: 300K context must NOT select 272K Codex; cc-switch estimate must NOT overwrite fresh manual quota
        plan_300k = schedule_plan(
            "demoapp_backend_parallel",
            control_role="auto",
            quotas={"codex": 0.9, "antigravity": 0.8, "dsh": 0.9},
            available_agents=["codex", "antigravity", "dsh"],
            estimated_context=300_000,
        )
        self.assertEqual(plan_300k["control_role"], "antigravity")
        self.assertFalse(plan_300k["blocked"])
        plan_300k_codex_only = schedule_plan(
            "demoapp_backend_parallel",
            control_role="auto",
            quotas={"codex": 0.9, "dsh": 0.9},
            available_agents=["codex", "dsh"],
            estimated_context=300_000,
        )
        self.assertTrue(plan_300k_codex_only["blocked"])

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "cc.db"
            qpath = root / "quotas.json"
            save_quotas(qpath, {"codex": 0.85}, source="manual")
            today_str = datetime.now(timezone.utc).date().isoformat()
            with closing(sqlite3.connect(str(db))) as conn:
                conn.execute("CREATE TABLE usage_daily_rollups (date TEXT, app_type TEXT, total_cost_usd REAL, request_count INTEGER)")
                conn.execute("INSERT INTO usage_daily_rollups VALUES (?, 'codex', 95.0, 50)", (today_str,))
                conn.commit()
            sync_quotas_from_ccswitch(db, qpath, since_date=today_str, stale_days=7)
            # Manual quota (0.85) MUST take precedence over cc-switch cost estimate (0.05)
            self.assertAlmostEqual(load_quotas(qpath)["codex"], 0.85, places=3)


if __name__ == "__main__":
    unittest.main()
