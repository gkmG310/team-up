"""第二轮复验 F01–F10 回归：每个发现一条可复现断言。"""
from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import SyntheticAdapter, build_registry  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402

EVIDENCE = IMPL / "tests" / "_retest_evidence.log"
EVIDENCE.write_text("retest-evidence", encoding="utf-8")
EVIDENCE_SHA = hashlib.sha256(EVIDENCE.read_bytes()).hexdigest()
ARTIFACT = IMPL / "tests" / "_retest_artifact.bin"
ARTIFACT.write_bytes(b"retest-artifact")
ARTIFACT_SHA = hashlib.sha256(ARTIFACT.read_bytes()).hexdigest()


def evidence_payload(session_id: str, host: str) -> dict:
    return {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "fixture", "host": host, "session_id": session_id, "verified": True}


def make_service(root: Path) -> Service:
    service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", harness="codex", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                     host_version="v", transport="synthetic", harness=role,
                     evidence=evidence_payload(sid, host), verified=True, actor="codex")
    return service


def handback(service: Service, task: str, role: str, *, message_refs=(), artifacts=None,
             evidence=None, state="final") -> dict:
    return service.handback(
        task_id=task, role=role, attempt_no=1, handback_state=state, summary="交回",
        assertions=[{"name": "a", "passed": True}],
        evidence=evidence if evidence is not None
        else [{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
        artifacts=artifacts if artifacts is not None
        else [{"name": "a.bin", "path": str(ARTIFACT), "sha256": ARTIFACT_SHA}],
        message_refs=message_refs, run_no=1)


def dispatch_all(service: Service, task: str) -> None:
    result = service.dispatch(task_id=task)
    if not result["ok"]:
        raise AssertionError(json.dumps(result, ensure_ascii=False))


class F01CancelGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))
        self.task = self.service.create_task(title="F01")["task"]["task_id"]
        self.service.dispatch(task_id=self.task, roles=["dsh"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_late_handback_does_not_clear_cancel_and_dispatch_stays_blocked(self) -> None:
        self.service.cancel_request(task_id=self.task)
        handback(self.service, self.task, "dsh")
        task = self.service.task(self.task)
        self.assertEqual(task["status"], "cancel_requested")
        self.assertEqual(task["cancel_state"], "requested")
        with self.assertRaises(DomainError) as ctx:
            self.service.dispatch(task_id=self.task, roles=["kimi"])
        self.assertEqual(ctx.exception.code, "task_closed")

    def test_new_message_blocked_during_cancel(self) -> None:
        self.service.cancel_request(task_id=self.task)
        sent = self.service.send_message(task_id=self.task, from_role="codex", to_role="dsh",
                                         kind="question", body="取消中的消息")
        self.assertFalse(sent["ok"])
        self.assertEqual(sent["code"], "cancel_locked")

    def test_children_boolean_without_evidence_is_rejected(self) -> None:
        self.service.cancel_request(task_id=self.task)
        self.service.adapters.synthetic("dsh").mark_stopped(self.task, 1)
        with self.assertRaises(DomainError) as ctx:
            self.service.cancel_stop(task_id=self.task, role="dsh", evidence="进程退出",
                                     children_stopped=True)
        self.assertEqual(ctx.exception.code, "children_evidence_missing")

    def test_late_review_preserves_cancel_state(self) -> None:
        handback(self.service, self.task, "dsh")
        self.service.cancel_request(task_id=self.task)
        receipt = self.service._latest_receipt(self.task, "dsh", "handback", "accepted")
        self.service.review(task_id=self.task, role="dsh", decision="accept",
                            attempt_no=1, handback_id=receipt["receipt_id"])
        task = self.service.task(self.task)
        self.assertEqual(task["status"], "cancel_requested")
        self.assertEqual(task["cancel_state"], "requested")

    def test_readback_not_delivered_does_not_release_without_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F01-unknown")["task"]["task_id"]
            service.adapters.synthetic("dsh").inject_unknown()
            service.dispatch(task_id=task, roles=["dsh"])
            branch = service.branch(task, "dsh")

            class NotDelivered:
                role = "dsh"

                def verify(self, envelope):
                    return {"state": "not_delivered", "detail": "宿主称未送达"}

            service.adapters._cache[(branch["harness"] or "dsh",
                                     branch["session_key"] or "dsh")] = NotDelivered()
            service.verify_delivery(task_id=task, role="dsh")
            attempt = service.attempt(task, "dsh", 1)
            self.assertEqual(attempt["write_state"], "unknown")
            service.cancel_request(task_id=task)
            with self.assertRaises(DomainError) as ctx:
                service.cancel_confirm(task_id=task)
            self.assertEqual(ctx.exception.code, "cancel_stop_unconfirmed")


class F02AttributionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))
        self.task = self.service.create_task(title="F02")["task"]["task_id"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _install(self, wrapper) -> None:
        branch = self.service.branch(self.task, "dsh")
        key = (branch["harness"] or "dsh", branch["session_key"] or "dsh")
        inner = self.service.adapters.synthetic("dsh")
        self.service.adapters._cache[key] = wrapper(inner)

    def test_wrong_receipt_on_first_delivery_is_needs_verification(self) -> None:
        class Wrong(SyntheticAdapter):
            def deliver(self, envelope):
                result = super().deliver(envelope)
                if result.get("receipt"):
                    result["receipt"]["session_id"] = "other-session"
                return result

        self._install(lambda inner: Wrong("dsh", Path(self.tmp.name) / "synthetic"))
        result = self.service.dispatch(task_id=self.task, roles=["dsh"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcomes"][0]["code"], "needs_verification")
        attempt = self.service.attempt(self.task, "dsh", 1)
        self.assertEqual(attempt["state"], "needs_verification")

    def test_wrong_readback_receipt_is_needs_verification(self) -> None:
        dispatch_all(self.service, self.task)
        branch = self.service.branch(self.task, "dsh")

        class BadVerify:
            role = "dsh"

            def verify(self, envelope):
                return {"state": "delivered", "detail": "读到旧回执",
                        "receipt": {"delivery_id": envelope["dispatch_id"],
                                    "host": envelope["host"],
                                    "session_id": "other-session"}}

        self.service.adapters._cache[(branch["harness"] or "dsh",
                                      branch["session_key"] or "dsh")] = BadVerify()
        # 直接把尝试标记为 unknown 以进入 verify 路径
        with self.service.store.connect() as conn:
            conn.execute("UPDATE attempts SET state='unknown' WHERE task_id=? AND role='dsh' AND attempt_no=1",
                         (self.task,))
        with self.service.store.connect() as conn:
            conn.execute("UPDATE branches SET status='blocked' WHERE task_id=? AND role='dsh'",
                         (self.task,))
        result = self.service.verify_delivery(task_id=self.task, role="dsh")
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "needs_verification")

    def test_rebound_message_requires_new_attempt(self) -> None:
        dispatch_all(self.service, self.task)
        service = self.service
        service.timeout(task_id=self.task, role="dsh")
        service.adapters.synthetic("dsh").mark_stopped(self.task, 1)
        service.stop_confirm(task_id=self.task, role="dsh", evidence="fixture",
                             children_stopped=True, children_evidence="fixture")
        service.bind(role="dsh", host="dsh-desktop", session_id="d2", account="a",
                     workspace="w", host_version="v", transport="synthetic", harness="dsh",
                     evidence=evidence_payload("d2", "dsh-desktop"), verified=True, actor="codex")
        sent = service.send_message(task_id=self.task, from_role="codex", to_role="dsh",
                                    kind="question", body="换绑后")
        self.assertFalse(sent["ok"])
        self.assertEqual(sent["code"], "rebound_requires_new_attempt")


class F03IdentityTest(unittest.TestCase):
    def test_same_host_session_different_keys_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            with self.assertRaises(DomainError) as ctx_bind:
                service.bind(role="dsh2", host="dsh-desktop", session_id="d1", account="a",
                             workspace="w", host_version="v", transport="synthetic", harness="dsh",
                             evidence=evidence_payload("d1", "dsh-desktop"), verified=True,
                             actor="codex")
            self.assertEqual(ctx_bind.exception.code, "duplicate_binding_identity")
            # 已存在的重复身份无法通过后续换绑绕过：另一键绑定必被拒绝
            with self.assertRaises(DomainError) as ctx_second:
                service.bind(role="kimi", host="DSH-DESKTOP", session_id="d1", account="a",
                             workspace="w", host_version="v", transport="synthetic",
                             harness="kimi", evidence=evidence_payload("d1", "DSH-DESKTOP"),
                             verified=True, actor="codex")
            self.assertEqual(ctx_second.exception.code, "duplicate_binding_identity")


class F03CanonicalIdentityTest(unittest.TestCase):
    def test_unicode_and_case_variants_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            for host, sid in (("DSH-DESKTOP", "d1"), ("dsh-desktop", "d１"),
                              ("dsh-desktop", "d1\u200b")):
                with self.assertRaises(DomainError) as ctx:
                    service.bind(role="dsh-x", host=host, session_id=sid, account="a",
                                 workspace="w", host_version="v", transport="synthetic",
                                 harness="dsh", evidence=evidence_payload(sid, host),
                                 verified=True, actor="codex")
                self.assertEqual(ctx.exception.code, "duplicate_binding_identity")

    def test_bind_after_create_cannot_create_duplicate_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            service.create_task(title="后绑冲突", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex"},
                {"participant": "dsh", "harness": "dsh", "session": "dsh"},
                {"participant": "kimi", "harness": "kimi", "session": "kimi"},
            ])
            with self.assertRaises(DomainError) as ctx:
                service.bind(role="kimi", host="dsh-desktop", session_id="d1", account="a",
                             workspace="w", host_version="v", transport="synthetic",
                             harness="kimi", evidence=evidence_payload("d1", "dsh-desktop"),
                             verified=True, actor="codex")
            self.assertIn(ctx.exception.code,
                          ("duplicate_binding_identity", "duplicate_identity_in_plan"))


class F04MessageBindingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))
        self.task = self.service.create_task(title="F04")["task"]["task_id"]
        dispatch_all(self.service, self.task)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_message_response_uses_explicit_message_binding(self) -> None:
        sent = self.service.send_message(task_id=self.task, from_role="codex", to_role="dsh",
                                         kind="question", body="问题")
        self.assertTrue(sent["ok"], sent)
        msg_id = sent["message"]["msg_id"]
        self.service.answer_message(task_id=self.task, msg_id=msg_id, from_role="dsh",
                                    body="回答")
        receipt = handback(self.service, self.task, "dsh", message_refs=[msg_id])["receipt"]
        snapshot = build_snapshot(self.service, self.task)
        message = next(item for item in snapshot["messages"] if item.get("response"))
        self.assertIsNotNone(message["response"])
        self.assertTrue(message["response"]["deliveryReceiptId"])
        self.assertEqual(message["binding"]["messageId"], message["id"])
        self.assertEqual(message["dispatchReceipt"]["id"],
                         message["binding"]["dispatchReceiptId"])
        returned = next(r for r in snapshot["agents"][1]["receipts"] if r["kind"] == "returned")
        self.assertTrue(returned["messageBinding"]["messageId"])

    def test_unbound_message_has_no_response(self) -> None:
        sent = self.service.send_message(task_id=self.task, from_role="codex", to_role="dsh",
                                         kind="question", body="没有交回绑定")
        msg_id = sent["message"]["msg_id"]
        self.service.answer_message(task_id=self.task, msg_id=msg_id, from_role="dsh",
                                    body="回答")
        handback(self.service, self.task, "dsh")
        snapshot = build_snapshot(self.service, self.task)
        message = next(item for item in snapshot["messages"] if not item.get("response"))
        self.assertIsNone(message["response"])


class F05EvidenceBindingTest(unittest.TestCase):
    def test_path_only_evidence_stores_computed_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F05")["task"]["task_id"]
            service.dispatch(task_id=task, roles=["dsh"])
            receipt = service.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="仅路径证据", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(EVIDENCE)}],
                artifacts=[{"name": "a.bin", "path": str(ARTIFACT)}], run_no=1)["receipt"]
            stored = json.loads(receipt["evidence_json"])
            self.assertEqual(stored[0]["sha256"], EVIDENCE_SHA)
            self.assertEqual(stored[0]["hashSource"], "computed")
            self.assertTrue(receipt["content_sha256"])


class F06ProjectionShapesTest(unittest.TestCase):
    def test_cancel_and_empty_snapshots_are_contract_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            empty = build_snapshot(service, None)
            self.assertEqual(empty["contractVersion"], "2.1.0")
            self.assertIsInstance(empty["task"], dict)
            task = service.create_task(title="F06")["task"]["task_id"]
            service.dispatch(task_id=task, roles=["dsh"])
            service.cancel_request(task_id=task)
            snapshot = build_snapshot(service, task)
            cancel = next(item for item in snapshot["userActions"]
                          if item.get("type") == "cancel")
            self.assertIn("branch", cancel)
            self.assertIsNone(cancel.get("branch"))
            self.assertEqual(cancel["agentId"], "codex")

    def test_window_fallback_for_real_shaped_fixture(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "board_window_retest", IMPL / "window" / "board_window.py")
        window = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(window)
        fixture = {"contractVersion": "2.1.0", "contractStatus": "frozen-for-codex-review",
                   "synthetic": False, "task": {"id": "T-FIXTURE", "title": "真实来源夹具"},
                   "source": {"kind": "native-bridge", "connectedToNativeSessions": False},
                   "agents": []}
        page = window.page_html(fixture, offline=False, last_ok="", refresh_seconds=8,
                                demo=False)
        self.assertIn("未接入", page)
        self.assertIn("只读", page)
        self.assertNotIn("app.js", page)
        self.assertFalse(window.demo_compatible(fixture))
        synthetic = {"contractVersion": "2.1.0",
                     "contractStatus": "frozen-for-codex-review",
                     "synthetic": True, "task": {"id": "T"},
                     "source": {"kind": "synthetic", "connectedToNativeSessions": False},
                     "agents": []}
        self.assertTrue(window.demo_compatible(synthetic))


class F07ProjectionDegradeTest(unittest.TestCase):
    def test_missing_artifact_does_not_break_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F07")["task"]["task_id"]
            dispatch_all(service, task)
            artifact = Path(tmp) / "gone.bin"
            artifact.write_bytes(b"gone")
            receipt = service.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="工件随后删除", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                artifacts=[{"name": "gone.bin", "path": str(artifact),
                            "sha256": hashlib.sha256(b"gone").hexdigest()}], run_no=1)["receipt"]
            artifact.unlink()
            snapshot = build_snapshot(service, task)
            self.assertEqual(len(snapshot["agents"]), 3)
            dsh = snapshot["agents"][1]
            returned = next(r for r in dsh["receipts"] if r["kind"] == "returned")
            self.assertNotEqual(returned["receiptHash"]["comparisonStatus"], "match")
            self.assertTrue(returned["id"].startswith(("REF-", "RCP-")))


class F07ReceiptHashPositiveTest(unittest.TestCase):
    def test_accepted_receipt_outputs_grounded_receipt_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F07 正例")["task"]["task_id"]
            dispatch_all(service, task)
            handback(service, task, "dsh")
            from trisession.snapshot import build_snapshot

            snapshot = build_snapshot(service, task)
            dsh = next(agent for agent in snapshot["agents"] if agent["id"] == "dsh")
            returned = next(item for item in dsh["receipts"] if item["kind"] == "returned")
            self.assertIn("receiptHash", returned)
            self.assertEqual(returned["receiptHash"]["registeredStatus"], "verified")
            self.assertEqual(returned["receiptHash"]["currentStatus"], "verified")
            self.assertEqual(returned["receiptHash"]["comparisonStatus"], "match")
            self.assertNotIn("sha256", returned["artifacts"][0])


class F10RecoveryTest(unittest.TestCase):
    def test_accept_drift_cannot_bypass_cancel_and_branch_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F10 恢复")["task"]["task_id"]
            dispatch_all(service, task)
            artifact = Path(tmp) / "drift.bin"
            artifact.write_bytes(b"original")
            for role in ("codex", "dsh", "kimi"):
                receipt = service.handback(
                    task_id=task, role=role, attempt_no=1, handback_state="final",
                    summary="交回", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                    artifacts=[{"name": "drift.bin", "path": str(artifact),
                                "sha256": hashlib.sha256(b"original").hexdigest()}],
                    run_no=1)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            artifact.write_bytes(b"tampered")
            with self.assertRaises(DomainError) as ctx:
                service.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "artifact_drift")
            branch = service.branch(task, "dsh")
            self.assertEqual(branch["status"], "rework")
            self.assertEqual(branch["review_state"], "pending")
            # 恢复工件后经公开停写确认释放旧轮写锁，随后可重派/重新交回/验收（不再死锁）
            artifact.write_bytes(b"original")
            service.adapters.synthetic("dsh").mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                 evidence="drift-rework-stop", children_stopped=True,
                                 children_evidence="drift-rework-child")
            self.assertTrue(service.dispatch(task_id=task, roles=["dsh"])["ok"])
            receipt = service.handback(
                task_id=task, role="dsh", attempt_no=2, handback_state="final",
                summary="重新交回", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                artifacts=[{"name": "drift.bin", "path": str(artifact),
                            "sha256": hashlib.sha256(b"original").hexdigest()}],
                run_no=2)["receipt"]
            service.review(task_id=task, role="dsh", decision="accept", attempt_no=2,
                           handback_id=receipt["receipt_id"])
            self.assertEqual(service.branch(task, "dsh")["status"], "reviewed")

    def test_cancel_then_accept_cannot_flip_task_or_unlock_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F01 取消锁")["task"]["task_id"]
            dispatch_all(service, task)
            artifact = Path(tmp) / "cancel.bin"
            artifact.write_bytes(b"original")
            for role in ("codex", "dsh", "kimi"):
                receipt = service.handback(
                    task_id=task, role=role, attempt_no=1, handback_state="final",
                    summary="交回", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                    artifacts=[{"name": "cancel.bin", "path": str(artifact),
                                "sha256": hashlib.sha256(b"original").hexdigest()}],
                    run_no=1)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            service.cancel_request(task_id=task)
            artifact.write_bytes(b"tampered")
            with self.assertRaises(DomainError) as ctx:
                service.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "task_closed")
            task_row = service.task(task)
            self.assertEqual(task_row["status"], "cancel_requested")
            self.assertEqual(task_row["cancel_state"], "requested")
            with self.assertRaises(DomainError):
                service.dispatch(task_id=task, roles=["dsh"])


class F08BridgeGateTest(unittest.TestCase):
    def _start_health(self, payload: dict):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, server.server_address[1]

    def test_health_missing_field_and_missing_token_rejected(self) -> None:
        from trisession.adapters import HostBridgeAdapter

        server, port = self._start_health({"host": "dsh-desktop", "session_id": "d1",
                                           "workspace": "w"})  # 缺 account
        try:
            with tempfile.TemporaryDirectory() as tmp:
                config = Path(tmp)
                (config / "dsh.bridge.json").write_text(json.dumps({
                    "host": "dsh-desktop", "account": "a", "workspace": "w",
                    "session_id": "d1", "base_url": f"http://127.0.0.1:{port}",
                    "token_file": "dsh.token",
                    "capabilities": ["deliver", "readback", "stop"]}), encoding="utf-8")
                (config / "dsh.token").write_text("tok", encoding="utf-8")
                adapter = HostBridgeAdapter("dsh", config)
                binding = {"verified": "1", "host": "dsh-desktop", "session_id": "d1",
                           "account": "a", "workspace": "w"}
                self.assertTrue(adapter.probe(binding))  # health 缺 account
                (config / "dsh.token").unlink()
                self.assertTrue(any("令牌" in gap for gap in adapter.probe(binding)))
        finally:
            server.shutdown()
            server.server_close()

    def test_token_file_outside_config_rejected(self) -> None:
        from trisession.adapters import HostBridgeAdapter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config"
            sibling = root / "config-evil"
            config.mkdir()
            sibling.mkdir()
            token = sibling / "tok"
            token.write_text("secret", encoding="utf-8")
            (config / "dsh.bridge.json").write_text(json.dumps({
                "host": "dsh-desktop", "account": "a", "workspace": "w", "session_id": "d1",
                "base_url": "http://127.0.0.1:9",
                "token_file": "../config-evil/tok",
                "capabilities": ["deliver", "readback", "stop"]}), encoding="utf-8")
            adapter = HostBridgeAdapter("dsh", config)
            self.assertEqual(adapter._token(), "")


class F09BoardStartupTest(unittest.TestCase):
    def test_board_serve_missing_config_does_not_create_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "missing-config"
            cmd = [sys.executable, "-m", "trisession.cli", "--state-dir", str(root),
                   "--config-dir", str(config), "--source", "synthetic",
                   "board-serve", "--port", "0"]
            env = {"PYTHONPATH": str(IMPL / "src"), "PYTHONIOENCODING": "utf-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  env=env, cwd=str(IMPL), timeout=30)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertFalse(root.exists())
            self.assertFalse(config.exists())

    def test_board_init_is_explicit_and_board_serve_requires_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            config.mkdir()
            env = {"PYTHONPATH": str(IMPL / "src"), "PYTHONIOENCODING": "utf-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            init = subprocess.run(
                [sys.executable, "-m", "trisession.cli", "--state-dir", str(root),
                 "--config-dir", str(config), "board-init"],
                capture_output=True, text=True, encoding="utf-8", env=env,
                cwd=str(IMPL), timeout=30)
            self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
            self.assertTrue((config / "board-token").exists())
            self.assertFalse(root.exists(), "board-init 不应创建状态库")
            # 清掉 token 后 board-serve 必须拒绝启动且不写任何文件
            (config / "board-token").unlink()
            missing = subprocess.run(
                [sys.executable, "-m", "trisession.cli", "--state-dir", str(root),
                 "--config-dir", str(config), "board-serve", "--port", "0"],
                capture_output=True, text=True, encoding="utf-8", env=env,
                cwd=str(IMPL), timeout=30)
            self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
            self.assertIn("token_missing", missing.stdout)
            self.assertFalse((config / "board-token").exists())
            self.assertFalse(root.exists())


class F10ArtifactDriftTest(unittest.TestCase):
    def test_accept_rejects_artifact_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="F10")["task"]["task_id"]
            dispatch_all(service, task)
            artifact = Path(tmp) / "drift.bin"
            artifact.write_bytes(b"original")
            for role in ("codex", "dsh", "kimi"):
                receipt = service.handback(
                    task_id=task, role=role, attempt_no=1, handback_state="final",
                    summary="交回", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                    artifacts=[{"name": "drift.bin", "path": str(artifact),
                                "sha256": hashlib.sha256(b"original").hexdigest()}],
                    run_no=1)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            artifact.write_bytes(b"tampered")
            with self.assertRaises(DomainError) as ctx:
                service.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "artifact_drift")
            self.assertEqual(service.task(task)["acceptance_state"], "pending")
            reviews = [r for r in service.store.rows("receipts", task_id=task)
                       if r["kind"] == "review"]
            self.assertTrue(any(r["state"] == "superseded" for r in reviews))


if __name__ == "__main__":
    unittest.main(verbosity=2)

