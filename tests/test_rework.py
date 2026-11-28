"""本轮返修回归：证据、取消、消息回执、评审绑定、分源、桥接传输、看板投影。"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.adapters import HostBridgeAdapter, build_registry  # noqa: E402
from trisession.board import BoardApp  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402

IMPL = Path(__file__).resolve().parents[1]


def evidence(session_id: str, host: str) -> dict:
    return {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "fixture", "host": host, "session_id": session_id, "verified": True}


def bind_all(service: Service) -> None:
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                     host_version="v", transport="synthetic",
                     evidence=evidence(sid, host), verified=True, actor="codex")


def new_service(root: Path, source: str = "synthetic") -> Service:
    service = Service(root, build_registry(root, mode="synthetic"), source=source)
    bind_all(service)
    return service


EVIDENCE_FILE = Path(tempfile.gettempdir()) / "trisession-rework-evidence.log"
EVIDENCE_FILE.write_text("rework-evidence", encoding="utf-8")
EVIDENCE_SHA = hashlib.sha256(EVIDENCE_FILE.read_bytes()).hexdigest()


def do_handback(service: Service, task: str, role: str, attempt: int = 1,
                assertions=None, evidence_list=None, run_no: int = 1) -> dict:
    return service.handback(
        task_id=task, role=role, attempt_no=attempt, handback_state="final",
        summary=f"{role} 交回",
        assertions=assertions if assertions is not None else [{"name": "a", "passed": True}],
        evidence=(evidence_list if evidence_list is not None
                  else [{"path": str(EVIDENCE_FILE), "sha256": EVIDENCE_SHA}]),
        run_no=run_no)


class ReworkCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = new_service(self.root)
        self.task = self.service.create_task(title="返修回归")["task"]["task_id"]
        self.service.dispatch(task_id=self.task)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_confirm_plan_proof_failure_rolls_back_business_write(self) -> None:
        proof_path = self.root / "separate-proof.sqlite3"
        with closing(sqlite3.connect(proof_path)) as conn:
            conn.execute("CREATE TABLE proof_fixture (id INTEGER PRIMARY KEY)")
            conn.commit()

        def failing_proof(conn):
            self.assertEqual(conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id=?", (self.task,)).fetchone()[0], 1)
            conn.execute("ATTACH DATABASE ? AS proof_fixture_db", (str(proof_path),))
            conn.execute("INSERT INTO proof_fixture_db.proof_fixture(id) VALUES (1)")
            raise RuntimeError("synthetic proof failure")

        with self.assertRaisesRegex(RuntimeError, "synthetic proof failure"):
            with self.service._with_proof_consumer(failing_proof):
                self.service.confirm_plan(task_id=self.task, expected_version=1)
        with self.service.store.connect() as conn:
            self.assertIsNone(conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id=?", (self.task,)).fetchone())
        with closing(sqlite3.connect(proof_path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM proof_fixture").fetchone()[0], 0)

        def successful_proof(conn):
            self.assertEqual(conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id=?", (self.task,)).fetchone()[0], 1)
            conn.execute("ATTACH DATABASE ? AS proof_fixture_db", (str(proof_path),))
            conn.execute("INSERT INTO proof_fixture_db.proof_fixture(id) VALUES (1)")

        with self.service._with_proof_consumer(successful_proof):
            self.assertTrue(self.service.confirm_plan(task_id=self.task, expected_version=1)["confirmed"])
        with self.service.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id=?", (self.task,)).fetchone()[0], 1)
        with closing(sqlite3.connect(proof_path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM proof_fixture").fetchone()[0], 1)

    def test_shared_create_and_dispatch_reject_wrong_role_scope_before_writes(self) -> None:
        from scripts.six_host_shared_pilot import make_test_plan
        self.service._shared_ledger_test = True
        before = self.service.store.last_seq()
        bad = make_test_plan()
        next(row for row in bad if row["participant"] == "dsh")["harness"] = "DSH"
        with self.assertRaises(DomainError) as creation:
            self.service.create_task(title="scope fixture", plan=bad, allow_multiple=True)
        self.assertEqual(creation.exception.code, "bad_plan")
        with self.assertRaises(DomainError) as unconfirmed:
            self.service.create_task(title="scope fixture", plan=make_test_plan(), allow_multiple=True)
        self.assertEqual(unconfirmed.exception.code, "plan_confirmation_required")
        with self.assertRaises(DomainError) as dispatch:
            self.service.dispatch(task_id=self.task, roles=["dsh"])
        self.assertEqual(dispatch.exception.code, "bad_plan")
        self.assertEqual(self.service.store.last_seq(), before)

    def test_six_completed_branches_can_prepare_shared_acceptance_statement(self) -> None:
        import base64
        from trisession.admin_auth import canonical_json
        from scripts.six_host_shared_pilot import make_test_plan
        from trisession.admin_auth import AdminTokenContext
        from trisession.core import digest

        root = self.root / "six-positive"
        svc = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
        roles = [row["participant"] for row in make_test_plan()]
        for role in roles:
            host = "codex-desktop" if role == "codex" else role + "-synthetic"
            sid = "c1" if role == "codex" else role + "-session"
            svc.bind(role=role, harness=role, host=host, session_id=sid, account="fixture",
                     workspace="fixture-" + role, host_version="fixture",
                     transport="self" if role == "codex" else "synthetic",
                     evidence=evidence(sid, host), verified=True)
        task = svc.create_task(title="six positive", plan=make_test_plan(), require_plan_confirm=True)["task"]["task_id"]
        svc.confirm_plan(task_id=task, expected_version=1)
        svc.dispatch(task_id=task)
        for role in roles:
            receipt = do_handback(svc, task, role)["receipt"]
            svc.review(task_id=task, role=role, decision="accept", attempt_no=1, handback_id=receipt["receipt_id"])

        cfg = self.root / "six-controlled"
        _, _, ledger_id = SourceIsolationTest._setup_real_deployment(root, cfg)
        dep_path = cfg / "deployment.json"
        dep = json.loads(dep_path.read_text(encoding="utf-8"))
        # Published NIST P-256 generator, used here only as an isolated public-key fixture.
        pub = ("6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"
               "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5")
        fingerprint = hashlib.sha256(bytes.fromhex(pub)).hexdigest()
        dep["trusted_issuers"]["rework-issuer"]["acceptor_p256"] = pub
        dep["trusted_issuers"]["rework-issuer"]["acceptor_session_sha256"] = digest({"host": "codex-desktop", "session_id": "c1"})
        dep["allowed_material_fingerprints"].append(fingerprint)
        signer_sid = "S-1-5-21-100-200-300-1100"
        dep["acceptor_client_sid"] = signer_sid
        dep_path.write_text(json.dumps(dep), encoding="utf-8")
        controlled = Service(root, svc.adapters, deployment_config=dep_path)
        admin = AdminTokenContext("S-1-5-21-100-200-300-500", True, True, "High", "test_fixture")
        controlled.enroll_acceptor_trust_root(token_sha256=fingerprint, issuer_id="rework-issuer",
            deployment_id=dep["deployment_id"], ledger_instance_id=ledger_id,
            request_id="SIX-POSITIVE", caller_token=admin)
        controlled._shared_ledger_test = True
        signer = AdminTokenContext(signer_sid, False, False, "Medium", "windows_named_pipe_client_token", identity_complete=True)
        before = controlled.store.last_seq()
        result = controlled.handle_coordinator_pipe_request({"op": "accept_intent", "args": {"task_id": task}}, signer)
        self.assertTrue(result.get("ok"), result)
        statement = result["statement"]
        self.assertEqual(statement["task_id"], task)
        self.assertEqual(statement["deployment_id"], dep["deployment_id"])
        self.assertEqual(statement["ledger_id"], ledger_id)
        self.assertEqual(statement["session_digest"], dep["trusted_issuers"]["rework-issuer"]["acceptor_session_sha256"])
        self.assertEqual(statement["binding_generation"], controlled.binding("codex")["generation"])
        self.assertEqual(statement["control_generation"], controlled._read_live_control_state()[1])
        self.assertEqual(statement["root_generation"], controlled.acceptor_trust_root()["generation"])
        with controlled.store.connect() as conn:
            self.assertEqual(statement["evidence_sha256"], controlled._acceptance_evidence_digest(conn, task))
            self.assertEqual({r[0] for r in conn.execute("SELECT role FROM branches WHERE task_id=?", (task,))}, set(roles))
        self.assertEqual(base64.b64decode(result["canonical_b64"]), canonical_json(statement).encode("utf-8"))
        self.assertEqual(controlled.store.last_seq(), before)

    def test_handback_without_assertions_is_needs_verification(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            do_handback(self.service, self.task, "dsh", assertions=[])
        self.assertEqual(ctx.exception.code, "needs_verification")
        receipts = [r for r in self.service.status(self.task)["receipts"] if r["role"] == "dsh"]
        self.assertEqual(receipts[-1]["state"], "needs_verification")
        branch = self.service.branch(self.task, "dsh")
        self.assertEqual(branch["status"], "blocked")

    def test_handback_exit_code_only_is_needs_verification(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            do_handback(self.service, self.task, "dsh",
                        evidence_list=[{"exit_code": 0}], run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")
        self.assertIn("退出码", ctx.exception.message)

    def test_review_requires_explicit_attempt_and_handback(self) -> None:
        receipt = do_handback(self.service, self.task, "dsh")["receipt"]
        with self.assertRaises(DomainError) as ctx:
            Service.review(self.service, task_id=self.task, role="dsh", decision="accept")
        self.assertEqual(ctx.exception.code, "review_binding_required")
        with self.assertRaises(DomainError) as ctx2:
            Service.review(self.service, task_id=self.task, role="dsh", decision="accept",
                           attempt_no=1, handback_id="R-does-not-exist")
        self.assertEqual(ctx2.exception.code, "handback_mismatch")

    def test_stale_review_after_new_attempt_rejected(self) -> None:
        first = do_handback(self.service, self.task, "dsh")["receipt"]
        # 返工后产生新尝试与新交回
        Service.review(self.service, task_id=self.task, role="dsh", decision="reject",
                       attempt_no=1, handback_id=first["receipt_id"], note="返工")
        self.service.adapters.synthetic("dsh").mark_stopped(self.task, 1)
        self.service.stop_confirm(task_id=self.task, role="dsh", attempt_no=1,
                                  evidence="stale-review-stop", children_stopped=True,
                                  children_evidence="stale-review-child")
        self.service.dispatch(task_id=self.task, roles=["dsh"])
        second = do_handback(self.service, self.task, "dsh", attempt=2)["receipt"]
        with self.assertRaises(DomainError) as ctx:
            Service.review(self.service, task_id=self.task, role="dsh", decision="accept",
                           attempt_no=2, handback_id=first["receipt_id"])
        self.assertEqual(ctx.exception.code, "handback_mismatch")
        ok = Service.review(self.service, task_id=self.task, role="dsh", decision="accept",
                            attempt_no=2, handback_id=second["receipt_id"])
        self.assertTrue(ok["applied"])

    def test_message_requires_own_receipt(self) -> None:
        sent = self.service.send_message(task_id=self.task, from_role="codex", to_role="dsh",
                                         kind="question", body="问题")
        self.assertTrue(sent["ok"], sent)
        message = sent["message"]
        self.assertEqual(message["state"], "delivered")
        self.assertTrue(message["receipt_id"].startswith("SIM-"))
        receipts = self.service.store.rows("message_receipts", message_id=message["msg_id"])
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["host"], "dsh-desktop")
        self.assertEqual(receipts[0]["attempt_no"], "1")

    def test_message_without_own_receipt_needs_verification(self) -> None:
        adapter = self.service.adapters.synthetic("dsh")
        original = adapter.deliver

        def stripped(envelope):
            result = original(envelope)
            result.pop("receipt", None)  # 分支派发记录不能代替消息回执
            return result

        adapter.deliver = stripped  # type: ignore[method-assign]
        sent = self.service.send_message(task_id=self.task, from_role="codex", to_role="dsh",
                                         kind="evidence", body="证据")
        self.assertFalse(sent["ok"])
        message = self.service.store.row("messages", msg_id=sent["message"]["msg_id"])
        self.assertEqual(message["state"], "needs_verification")

    def test_scope_change_invalidates_acceptance(self) -> None:
        for role in ("codex", "dsh", "kimi"):
            receipt = do_handback(self.service, self.task, role)["receipt"]
            Service.review(self.service, task_id=self.task, role=role, decision="accept",
                           attempt_no=1, handback_id=receipt["receipt_id"])
        accepted = self.service.accept_task(task_id=self.task)
        self.assertTrue(accepted["applied"])
        self.service.update_scope(task_id=self.task, scope="范围变更")
        task = self.service.task(self.task)
        self.assertEqual(task["acceptance_state"], "pending")
        reviews = [b["review_state"] for b in self.service.store.rows("branches", task_id=self.task)]
        self.assertNotIn("accepted", reviews)

    def test_controlled_codex_cannot_accept_before_trust_root_enrollment(self) -> None:
        for role in ("codex", "dsh", "kimi"):
            receipt = do_handback(self.service, self.task, role)["receipt"]
            self.service.review(task_id=self.task, role=role, decision="accept",
                                attempt_no=1, handback_id=receipt["receipt_id"])
        cfg = self.root / "controlled-config"
        SourceIsolationTest._setup_real_deployment(self.root, cfg)
        for deployment in (cfg / "deployment.json", cfg / "missing.json"):
            with self.subTest(deployment=deployment.name):
                controlled = Service(self.root, self.service.adapters, deployment_config=deployment)
                with self.assertRaises(DomainError) as refused:
                    controlled.accept_task(task_id=self.task, actor="codex")
                self.assertEqual(refused.exception.code, "codex_identity_unverified")
                self.assertEqual(controlled.task(self.task)["acceptance_state"], "pending")
        deployment = cfg / "deployment.json"
        controlled = Service(self.root, self.service.adapters, deployment_config=deployment)
        self.assertEqual(controlled.ledger_instance_id(create_if_missing=True), "LEDGER-REWORK")
        reopened = Service(self.root, self.service.adapters)
        with self.assertRaises(DomainError) as refused:
            reopened.accept_task(task_id=self.task, actor="codex")
        self.assertEqual(refused.exception.code, "codex_identity_unverified")
        self.assertEqual(reopened.task(self.task)["acceptance_state"], "pending")
        with reopened.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows CNG verifies the isolated public-key grant")
    def test_controlled_acceptor_verifies_p256_and_consumes_only_the_correct_grant(self) -> None:
        import base64
        from concurrent.futures import ThreadPoolExecutor

        from trisession.admin_auth import AdminTokenContext, canonical_json, sign_operation_grant
        from trisession.core import digest

        for role in ("codex", "dsh", "kimi"):
            receipt = do_handback(self.service, self.task, role)["receipt"]
            self.service.review(task_id=self.task, role=role, decision="accept",
                                attempt_no=1, handback_id=receipt["receipt_id"])
        cfg = self.root / "controlled-config"
        hmac_key, legacy_fingerprint, ledger_id = SourceIsolationTest._setup_real_deployment(self.root, cfg)
        dep_path = cfg / "deployment.json"
        dep = json.loads(dep_path.read_text(encoding="utf-8"))
        grant_args = dict(
            secret=hmac_key, issuer_id="rework-issuer", role="codex", action="accept_task",
            ledger_id=ledger_id, deployment_id=dep["deployment_id"], control_generation=1,
            binding_generation=self.service.binding("codex")["generation"], task_id=self.task,
            root_generation=1, material_sha256="0" * 64,
            session_digest=digest({"host": "codex-desktop", "session_id": "c1"}),
        )
        # The signer runs in a separate process and exports only its public key and signatures.
        signer = r"""
$ErrorActionPreference = 'Stop'
$key = [Security.Cryptography.ECDsaCng]::new(256)
try {
    function Hex([byte[]] $buf) { [BitConverter]::ToString($buf).Replace('-', '').ToLowerInvariant() }
    $public = $key.ExportParameters($false).Q
    $xy = [byte[]]($public.X + $public.Y)
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $fp = Hex ($hash.ComputeHash($xy)) } finally { $hash.Dispose() }
    $description = @{publicKey=(Hex $xy);fingerprint=$fp} | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($description)
    while (($message = [Console]::In.ReadLine()) -ne $null) {
        $data = [Convert]::FromBase64String($message)
        $sig = Hex ($key.SignData($data, [Security.Cryptography.HashAlgorithmName]::SHA256))
        [Console]::Out.WriteLine($sig)
    }
} finally { $key.Dispose() }
"""
        external = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", signer],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        def stop_signer() -> None:
            external.stdin.close()
            try:
                external.wait(timeout=5)
            except subprocess.TimeoutExpired:
                external.kill()
                external.wait(timeout=5)
            finally:
                external.stdout.close()

        self.addCleanup(stop_signer)

        def read_signer_line() -> str:
            with ThreadPoolExecutor(max_workers=1) as reader:
                pending = reader.submit(external.stdout.readline)
                try:
                    return pending.result(timeout=8)
                except TimeoutError:
                    external.kill()
                    raise

        key_record = json.loads(read_signer_line())
        self.assertEqual(set(key_record), {"publicKey", "fingerprint"})
        public_key, fp = key_record["publicKey"], key_record["fingerprint"]
        self.assertEqual(fp, hashlib.sha256(bytes.fromhex(public_key)).hexdigest())
        dep["trusted_issuers"]["rework-issuer"]["acceptor_p256"] = public_key
        dep["trusted_issuers"]["rework-issuer"]["acceptor_session_sha256"] = grant_args["session_digest"]
        dep["allowed_material_fingerprints"].append(fp)
        signer_sid = "S-1-5-21-100-200-300-1100"
        dep["acceptor_client_sid"] = signer_sid
        dep_path.write_text(json.dumps(dep), encoding="utf-8")
        controlled = Service(self.root, self.service.adapters, deployment_config=dep_path)
        admin = AdminTokenContext("S-1-5-21-100-200-300-500", True, True, "High", "test_fixture")
        enrollment = dict(issuer_id="rework-issuer", deployment_id=dep["deployment_id"],
                          ledger_instance_id=ledger_id, request_id="CNG-FIXTURE", caller_token=admin)
        with self.assertRaises(DomainError) as wrong_key:
            controlled.enroll_acceptor_trust_root(token_sha256=legacy_fingerprint, **enrollment)
        self.assertEqual(wrong_key.exception.code, "material_fingerprint_mismatch")
        controlled.enroll_acceptor_trust_root(token_sha256=fp, **enrollment)
        pipe_source = "windows_named_pipe_client_token"
        signer_token = AdminTokenContext(signer_sid, False, False, "Medium", pipe_source, identity_complete=True)
        intent_req = {"op": "accept_intent", "args": {"task_id": self.task}}
        before_events = controlled.store.last_seq()
        for denied_caller in (
            admin, None, AdminTokenContext(signer_sid, False, False, identity_complete=True),
            AdminTokenContext(signer_sid, False, False, "Medium", pipe_source),
            AdminTokenContext(signer_sid, False, False, "Medium", pipe_source,
                              identity_complete=True, admin_group_present=True),
            AdminTokenContext("S-1-5-21-100-200-300-1200", False, False, "Medium", pipe_source, identity_complete=True),
        ):
            denied_intent = controlled.handle_coordinator_pipe_request(intent_req, denied_caller)
            self.assertEqual(denied_intent["code"], "acceptor_signer_unauthorized")
        for op in ("status", "dispatch", "claim_mcp_task", "rotate"):
            denied_scope = controlled.handle_coordinator_pipe_request({"op": op, "args": {"task_id": self.task}},
                                                                      signer_token)
            self.assertEqual(denied_scope["code"], "acceptor_signer_scope")
        # A shared six-host test must never inherit the legacy missing-plan bypass.
        controlled._shared_ledger_test = True
        self.assertFalse(controlled._plan_confirmed(self.task))
        no_plan = controlled.handle_coordinator_pipe_request(intent_req, signer_token)
        self.assertEqual(no_plan["code"], "accept_intent_not_ready")
        self.assertEqual(controlled.store.last_seq(), before_events)
        # Corrupt isolated fixture only: truthy values other than integer 1 are not confirmation.
        for malformed in (2, "invalid"):
            with controlled.store.connect() as conn:
                conn.execute("INSERT INTO plan_confirmations(task_id, confirmed) VALUES (?, ?)", (self.task, malformed))
                conn.commit()
            denied = controlled.handle_coordinator_pipe_request(intent_req, signer_token)
            self.assertEqual(denied["code"], "accept_intent_not_ready")
            self.assertFalse(controlled._plan_confirmed(self.task))
            with controlled.store.connect() as conn:
                conn.execute("DELETE FROM plan_confirmations WHERE task_id=?", (self.task,))
                conn.commit()
        # Corrupt only the isolated fixture: a valid six-role plan with fewer
        # or mismatched persisted branches cannot receive a six-host grant.
        from scripts.six_host_shared_pilot import make_test_plan
        with controlled.store.connect() as conn:
            original_plan = conn.execute("SELECT plan_json FROM tasks WHERE task_id=?", (self.task,)).fetchone()[0]
            conn.execute("INSERT INTO plan_confirmations(task_id, confirmed) VALUES (?, 1)", (self.task,))
            conn.execute("UPDATE tasks SET plan_json=? WHERE task_id=?", (json.dumps(make_test_plan()), self.task))
            conn.commit()
        missing_roles = controlled.handle_coordinator_pipe_request(intent_req, signer_token)
        self.assertEqual(missing_roles["code"], "accept_intent_not_ready")
        self.assertNotIn("statement", missing_roles)
        with controlled.store.connect() as conn:
            conn.execute("DELETE FROM plan_confirmations WHERE task_id=?", (self.task,))
            conn.execute("UPDATE tasks SET plan_json=? WHERE task_id=?", (original_plan, self.task))
            conn.commit()
        controlled._shared_ledger_test = False
        intent = controlled.handle_coordinator_pipe_request(intent_req, signer_token)
        self.assertTrue(intent["ok"], intent)
        statement = intent["statement"]
        other_intent = controlled.handle_coordinator_pipe_request(intent_req, signer_token)
        self.assertNotEqual(statement["nonce"], other_intent["statement"]["nonce"])
        self.assertNotIn("session_id", statement)
        self.assertEqual(statement["session_digest"], grant_args["session_digest"])
        self.assertEqual(statement["task_id"], self.task)
        self.assertEqual(statement["expires_at"] - statement["issued_at"], 60)

        def sign(statement: dict, canonical_b64: str) -> dict:
            self.assertEqual(base64.b64decode(canonical_b64), canonical_json(statement).encode("utf-8"))
            external.stdin.write(canonical_b64 + "\n")
            external.stdin.flush()
            signature = read_signer_line().strip()
            self.assertRegex(signature, r"^[a-f0-9]{128}$")
            return {**statement, "signature": signature}

        good = sign(statement, intent["canonical_b64"])
        altered = {**statement, "evidence_sha256": "a" * 64}
        wrong_evidence = sign(altered, base64.b64encode(canonical_json(altered).encode("utf-8")).decode("ascii"))
        hmac_grant = sign_operation_grant(**{**grant_args, "material_sha256": fp})
        for invalid in (hmac_grant, wrong_evidence, {**good, "signature": "0" * 128},
                        {**good, "control_generation": True}, {**good, "evidence_sha256": "错误"},
                        {**good, "nonce": "\ud800"}):
            with self.assertRaises(DomainError) as denied:
                controlled.accept_task(task_id=self.task, actor="codex", acceptor_grant=invalid,
                                       pipe_caller_token=signer_token)
            self.assertEqual(denied.exception.code, "codex_identity_unverified")
        self.assertEqual(controlled.store.last_seq(), before_events)

        legacy_dep = json.loads(json.dumps(dep))
        issuer = legacy_dep["trusted_issuers"]["rework-issuer"]
        del issuer["acceptor_p256"], issuer["acceptor_session_sha256"]
        dep_path.write_text(json.dumps(legacy_dep), encoding="utf-8")
        reopened = Service(self.root, self.service.adapters, deployment_config=dep_path)
        legacy_scope = Service.codex_session_digest("codex-desktop", "c1")
        downgrade = sign_operation_grant(**{**grant_args, "material_sha256": fp, "session_digest": legacy_scope})
        with self.assertRaisesRegex(DomainError, "终验根未绑定当前登记公钥"):
            reopened.accept_task(task_id=self.task, actor="codex", acceptor_grant=downgrade,
                                 pipe_caller_token=signer_token)
        with self.assertRaises(DomainError) as rotate:
            reopened.rotate_acceptor_trust_root(
                token_sha256=legacy_fingerprint, issuer_id="rework-issuer", caller_token=admin,
            )
        self.assertEqual(rotate.exception.code, "acceptor_p256_required")
        without_config = Service(self.root, self.service.adapters)
        for change in (
            lambda: without_config.configure_acceptor_trust_root(token_sha256=legacy_fingerprint),
            lambda: without_config.revoke_acceptor_trust_root(reason="isolated negative fixture"),
        ):
            with self.assertRaises(DomainError) as missing:
                change()
            self.assertEqual(missing.exception.code, "deployment_config_missing")
        self.assertEqual(reopened.store.last_seq(), before_events)
        dep_path.write_text(json.dumps(dep), encoding="utf-8")

        accept_req = {"op": "accept_task", "args": {"task_id": self.task, "actor": "codex", "acceptor_grant": good}}
        unauthorized = controlled.handle_coordinator_pipe_request(accept_req, admin)
        self.assertEqual(unauthorized["code"], "acceptor_signer_unauthorized")
        self.assertEqual(controlled.store.last_seq(), before_events)
        # Model the shared gate at the commit boundary, after all earlier checks.
        # The legacy fixture intentionally has no plan-confirmation row.
        original_record = controlled._record
        def shared_at_commit(event, *args, **kwargs):
            if event != "task.accepted":
                return original_record(event, *args, **kwargs)
            controlled._shared_ledger_test = True
            try:
                return original_record(event, *args, **kwargs)
            finally:
                controlled._shared_ledger_test = False
        controlled._record = shared_at_commit
        denied_commit = controlled.handle_coordinator_pipe_request(accept_req, signer_token)
        self.assertEqual(denied_commit["code"], "plan_unconfirmed")
        self.assertEqual(controlled.store.last_seq(), before_events)
        with controlled.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants").fetchone()[0], 0)
        controlled._record = original_record
        accepted = controlled.handle_coordinator_pipe_request(accept_req, signer_token)
        self.assertTrue(accepted.get("applied"), accepted)
        self.assertEqual(set(accepted), {"ok", "applied", "duplicate", "task_id", "grant_sha256"})
        repeated = controlled.handle_coordinator_pipe_request(accept_req, signer_token)
        self.assertIn("nonce 已被消费", repeated["error"])
        late_intent = controlled.handle_coordinator_pipe_request(intent_req, signer_token)
        self.assertEqual(late_intent["code"], "accept_intent_not_ready")
        with controlled.store.connect() as conn:
            proofs = conn.execute("SELECT proof_json FROM consumed_grants").fetchall()
        self.assertEqual(len(proofs), 1)
        self.assertEqual(json.loads(proofs[0][0]), {"public_key": public_key, "grant": good})
        self.assertEqual(controlled.store.last_seq(), before_events + 1)

    def test_artifact_hash_is_computed_from_file(self) -> None:
        artifact = self.root / "artifact.txt"
        artifact.write_text("artifact-body", encoding="utf-8")
        evidence_file = self.root / "evidence.log"
        evidence_file.write_text("evidence-body", encoding="utf-8")
        import hashlib

        actual = hashlib.sha256(artifact.read_bytes()).hexdigest()
        evidence_sha = hashlib.sha256(evidence_file.read_bytes()).hexdigest()
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
                summary="错工件哈希",
                assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(evidence_file), "sha256": evidence_sha}],
                artifacts=[{"name": "artifact.txt", "path": str(artifact), "sha256": "b" * 64}],
                run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")
        self.assertTrue(any("工件哈希不匹配" in gap for gap in ctx.exception.gaps),
                        ctx.exception.gaps)
        accepted = self.service.handback(
            task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
            summary="工件哈希一致",
            assertions=[{"name": "a", "passed": True}],
            evidence=[{"path": str(evidence_file), "sha256": evidence_sha}],
            artifacts=[{"name": "artifact.txt", "path": str(artifact), "sha256": actual}],
            run_no=1)
        self.assertTrue(accepted["applied"])


class SourceIsolationTest(unittest.TestCase):
    @staticmethod
    def _setup_real_deployment(root: Path, cfg: Path, *, lid: str = "LEDGER-REWORK", tok: str = "real-test-root-tok") -> tuple[str, str, str]:
        import hashlib as _hl
        from trisession.admin_auth import get_current_windows_token_identity as _cur_tok

        cfg.mkdir(parents=True, exist_ok=True)
        iss_sec = "rework-test-issuer-sec"
        tok_sha = _hl.sha256(tok.encode("utf-8")).hexdigest()
        (cfg / "deployment.json").write_text(json.dumps({
            "deployment_id": "DEP-REWORK",
            "ledger_instance_id": lid,
            "state_root": str(root),
            "service_sid": _cur_tok().user_sid or "S-1-5-21-100-200-300-500",
            "allowed_admin_sids": ["S-1-5-21-100-200-300-500"],
            "trusted_issuers": {
                "rework-issuer": {
                    "fingerprint_sha256": _hl.sha256(iss_sec.encode()).hexdigest(),
                    "key_material": iss_sec,
                    "allowed_roles": ["codex"],
                }
            },
            "allowed_material_fingerprints": [tok_sha],
        }), encoding="utf-8")
        return iss_sec, tok_sha, lid

    @staticmethod
    def _bind_real_with_grant(real: Service, iss_sec: str, lid: str, ws: Path) -> None:
        from trisession.admin_auth import sign_operation_grant

        ws.mkdir(parents=True, exist_ok=True)
        for role, host, sid, harness, transport in (
            ("codex", "codex-desktop", "c1", "codex", "self"),
            ("dsh", "dsh-desktop", "d1", "dsh", "synthetic"),
            ("kimi", "kimi-code", "k1", "kimi", "synthetic"),
        ):
            _, lg = real._read_live_control_state()
            bg = str((real.binding("codex") or {}).get("generation") or "0")
            real.set_operation_grant(sign_operation_grant(
                secret=iss_sec, issuer_id="rework-issuer", role="codex", action="bind",
                ledger_id=lid, control_generation=lg, binding_generation=bg,
            ))
            real.bind(
                role=role, host=host, session_id=sid, account="acct",
                workspace=str(ws), host_version="1.0", harness=harness, transport=transport,
                verified=True, evidence={"host": host, "session_id": sid, "checked_at": "2026-11-24T00:00:00Z"},
            )

    def test_real_and_synthetic_are_separate_and_marked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            ws = root / "ws"
            synthetic = new_service(root, source="synthetic")
            task = synthetic.create_task(title="合成任务")["task"]["task_id"]
            # R6：无受控部署配置时，构造可写真实模式 Service 即 fail-closed 拒绝（零建库、零未就绪写入）
            with self.assertRaises(DomainError) as no_dep_bind:
                Service(root, build_registry(root / "real", cfg, mode="synthetic"), source="real")
            self.assertEqual(no_dep_bind.exception.code, "deployment_config_missing")
            self.assertFalse((root / "real" / "hub.sqlite3").exists())
            iss_sec, _, lid = self._setup_real_deployment(root, cfg)
            from trisession.admin_auth import get_current_windows_token_identity as _cur_t
            real = Service(root, build_registry(root / "real", cfg, mode="synthetic"), source="real",
                           trusted_config_owners=[_cur_t().user_sid])
            self._bind_real_with_grant(real, iss_sec, lid, ws)
            with self.assertRaises(DomainError):
                real.status(task)  # 合成任务不会进入真实库
            self.assertEqual(real.store.rows("tasks"), [])
            snapshot = build_snapshot(synthetic, task)
            self.assertTrue(snapshot["synthetic"])
            self.assertEqual(snapshot["task"]["source"], "synthetic")

    def test_real_source_rejects_synthetic_acceptance(self) -> None:
        from trisession.admin_auth import AdminTokenContext, sign_operation_grant

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            ws = root / "ws"
            # 无受控部署配置时拒绝初始化可写真实账本及配置终验信任根
            with self.assertRaises(DomainError) as no_dep_ctx:
                Service(root, build_registry(root / "real", cfg, mode="synthetic"), source="real")
            self.assertEqual(no_dep_ctx.exception.code, "deployment_config_missing")
            self.assertFalse((root / "real" / "hub.sqlite3").exists())

            iss_sec, tok_sha, lid = self._setup_real_deployment(root, cfg)
            from trisession.admin_auth import get_current_windows_token_identity as _cur_t2
            real = Service(root, build_registry(root / "real", cfg, mode="synthetic"), source="real",
                           trusted_config_owners=[_cur_t2().user_sid])
            self._bind_real_with_grant(real, iss_sec, lid, ws)
            bg = str((real.binding("codex") or {}).get("generation") or "1")
            real.set_operation_grant(sign_operation_grant(
                secret=iss_sec, issuer_id="rework-issuer", role="codex", action="create_task",
                ledger_id=lid, control_generation=1, binding_generation=bg,
            ))
            task = real.create_task(title="真实链路")["task"]["task_id"]
            real.set_operation_grant(sign_operation_grant(
                secret=iss_sec, issuer_id="rework-issuer", role="codex", action="dispatch",
                ledger_id=lid, control_generation=1, binding_generation=bg, task_id=task,
            ))
            dispatched = real.dispatch(task_id=task)
            self.assertFalse(dispatched["ok"])
            dsh = next(item for item in dispatched["outcomes"] if item["role"] == "dsh")
            self.assertEqual(dsh["code"], "binding_blocked")
            self.assertTrue(any("bridge" in gap for gap in dsh["gaps"]))
            with self.assertRaises(DomainError) as unauth_ctx:
                real.accept_task(task_id=task)
            self.assertEqual(unauth_ctx.exception.code, "codex_identity_unverified")

            admin_tok = AdminTokenContext(
                user_sid="S-1-5-21-100-200-300-500",
                elevated=True, is_admin=True, integrity_level="High", source="test_fixture",
            )
            real.enroll_acceptor_trust_root(
                token_sha256=tok_sha, issuer_id="rework-issuer",
                deployment_id="DEP-REWORK", ledger_instance_id=lid,
                request_id="REQ-REWORK-1", caller_token=admin_tok,
            )
            # R6：真实模式禁止静态 acceptor_token 直通终验，必须携带单次签名 acceptor_grant
            with self.assertRaises(DomainError) as static_denied:
                real.accept_task(task_id=task, acceptor_token="real-test-root-tok")
            self.assertEqual(static_denied.exception.code, "acceptor_grant_required")

            acc_grant = sign_operation_grant(
                secret=iss_sec, issuer_id="rework-issuer", role="codex", action="accept_task",
                ledger_id=lid, deployment_id="DEP-REWORK", control_generation=1, binding_generation=bg,
                task_id=task, root_generation=1, material_sha256=tok_sha,
                session_digest=Service.codex_session_digest("codex-desktop", "c1"),
            )
            with self.assertRaises(DomainError) as ctx:
                real.accept_task(task_id=task, acceptor_grant=acc_grant)
            self.assertTrue(any("桥接" in gap for gap in ctx.exception.gaps),
                            ctx.exception.gaps)


class BridgeTransportTest(unittest.TestCase):
    def test_bridge_deliver_readback_stop(self) -> None:
        port = _free_port()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config"
            config.mkdir()
            state_file = root / "bridge.json"
            token = "bridge-token"
            proc = subprocess.Popen(
                [sys.executable, str(IMPL / "bridges" / "host_bridge_sim.py"),
                 "--role", "dsh", "--host", "dsh-desktop", "--session-id", "d1",
                 "--account", "a", "--workspace", "w", "--port", str(port),
                 "--state-file", str(state_file), "--token", token],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            try:
                line = proc.stdout.readline()
                self.assertIn("ok", line)
                manifest = {"host": "dsh-desktop", "account": "a", "workspace": "w",
                            "session_id": "d1", "base_url": f"http://127.0.0.1:{port}",
                            "token_file": str(config / "dsh.token"),
                            "capabilities": ["deliver", "readback", "stop"]}
                (config / "dsh.bridge.json").write_text(json.dumps(manifest), encoding="utf-8")
                (config / "dsh.token").write_text(token, encoding="utf-8")
                adapter = HostBridgeAdapter("dsh", config)
                binding = {"verified": "1", "host": "dsh-desktop", "session_id": "d1",
                           "account": "a", "workspace": "w"}
                old = os.environ.get("TRISESSION_ALLOW_REAL_DELIVERY")
                os.environ["TRISESSION_ALLOW_REAL_DELIVERY"] = "1"
                try:
                    self.assertEqual(adapter.probe(binding), [])
                    envelope = {"task_id": "T1", "role": "dsh", "attempt_no": 1,
                                "dispatch_id": "T1/dsh/a1", "delivery_id": "T1/dsh/a1",
                                "kind": "dispatch", "host": "dsh-desktop", "session_id": "d1"}
                    delivered = adapter.deliver(envelope)
                    self.assertEqual(delivered["state"], "delivered", delivered)
                    readback = adapter.verify(envelope)
                    self.assertEqual(readback["state"], "delivered")
                    self.assertEqual(readback["receipt"]["session_id"], "d1")
                    stopped = adapter.stop({"task_id": "T1", "attempt_no": 1})
                    self.assertEqual(stopped["state"], "confirmed")
                finally:
                    if old is None:
                        os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
                    else:
                        os.environ["TRISESSION_ALLOW_REAL_DELIVERY"] = old
                request = urllib.request.Request(f"http://127.0.0.1:{port}/health")
                request.add_header("Authorization", f"Bearer {token}")
                health = urllib.request.urlopen(request, timeout=5)
                self.assertEqual(health.status, 200)
            finally:
                proc.terminate()
                proc.wait(timeout=10)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


class SnapshotSafetyTest(unittest.TestCase):
    def test_snapshot_contains_no_bodies_session_ids_or_raw_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = new_service(Path(tmp))
            task = service.create_task(title="快照")["task"]["task_id"]
            service.dispatch(task_id=task)
            service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                 kind="question", body="绝密正文不应出现在看板")
            snapshot = build_snapshot(service, task)
            text = json.dumps(snapshot, ensure_ascii=False)
            self.assertNotIn("绝密正文", text)
            self.assertNotIn("dsh-session-1", text)
            self.assertNotIn('"sessionId"', text)
            self.assertNotIn('"targetHost"', text)
            self.assertNotIn('"body"', text)
            self.assertEqual(snapshot["task"]["source"], "synthetic")
            app = BoardApp(Path(tmp), Path(tmp) / "config", token="")
            code, payload = app.handle("GET", f"/api/board/snapshot?task={task}")
            self.assertEqual(code, 200)
            self.assertNotIn("绝密正文", json.dumps(payload, ensure_ascii=False))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)


