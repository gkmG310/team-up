"""第三轮 D01–D09 返修回归（独立于上一轮测试）。"""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import HostBridgeAdapter, build_registry  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402

import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location(
    "board_window", IMPL / "window" / "board_window.py")
_board_window = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_board_window)
fetch_snapshot = _board_window.fetch_snapshot
from trisession.board import _BoardServer  # noqa: E402


def evidence_payload(session_id: str, host: str) -> dict:
    return {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "v", "host": host, "session_id": session_id, "verified": True}


def make_service(root: Path) -> Service:
    service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", harness="codex", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                     host_version="v", transport="synthetic", harness=role,
                     evidence=evidence_payload(sid, host), verified=True, actor="codex")
    return service


def new_task(service: Service) -> str:
    return service.create_task(title="第三轮")["task"]["task_id"]


def dispatch(service: Service, task: str) -> None:
    result = service.dispatch(task_id=task)
    assert result["ok"], result


def files(tmp: Path) -> tuple[Path, str, Path, str]:
    evidence = tmp / "evidence.log"
    evidence.write_text("evidence", encoding="utf-8")
    artifact = tmp / "artifact.bin"
    artifact.write_bytes(b"artifact")
    return (evidence, hashlib.sha256(evidence.read_bytes()).hexdigest(),
            artifact, hashlib.sha256(artifact.read_bytes()).hexdigest())


class Round3DeliveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.service = make_service(self.root)
        self.task = new_task(self.service)
        dispatch(self.service, self.task)
        self.evidence, self.evidence_sha, self.artifact, self.artifact_sha = files(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_d01_delivery_without_formal_id_not_trusted(self) -> None:
        attempt = self.service.attempt(self.task, "dsh", 1)
        receipt = {"delivery_id": attempt["dispatch_id"], "host": "dsh-desktop",
                   "session_id": "d1"}
        self.assertFalse(self.service._receipt_matches(attempt, receipt))
        attempt["delivery_id"] = ""
        self.assertFalse(self.service._receipt_matches(
            attempt, {"delivery_id": attempt["dispatch_id"], "host": "dsh-desktop",
                      "session_id": "d1"}))

    def test_d02_generic_answer_bypass_rejected(self) -> None:
        sent = self.service.send_message(task_id=self.task, from_role="codex",
                                         to_role="dsh", kind="question", body="问题")
        msg = sent["message"]["msg_id"]
        marker = f"reply-to:{msg}"
        # 原问题未送达（busy 队列）时，一般 send 也不能伪装回答
        adapter = self.service.adapters.synthetic("dsh")
        adapter.set_status("busy")
        queued = self.service.send_message(task_id=self.task, from_role="codex",
                                           to_role="dsh", kind="question", body="排队问题")
        with self.assertRaises(DomainError) as ctx:
            self.service.send_message(task_id=self.task, from_role="dsh", to_role="codex",
                                      kind="answer", body="伪造",
                                      refs=[f"reply-to:{queued['message']['msg_id']}"])
        self.assertEqual(ctx.exception.code, "message_not_delivered")
        adapter.set_status("idle")
        self.service.send_message(task_id=self.task, from_role="dsh", to_role="codex",
                                  kind="answer", body="正常回答", refs=[marker])
        with self.assertRaises(DomainError) as ctx2:
            self.service.send_message(task_id=self.task, from_role="dsh", to_role="codex",
                                      kind="answer", body="重复回答", refs=[marker])
        self.assertIn(ctx2.exception.code, ("already_answered", "reserved_ref"))

    def test_d03_handback_idempotency_includes_message_refs(self) -> None:
        sent = self.service.send_message(task_id=self.task, from_role="codex",
                                         to_role="dsh", kind="question", body="问题")
        msg = sent["message"]["msg_id"]
        first = self.service.handback(
            task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
            summary="交回", assertions=[{"name": "a", "passed": True}],
            evidence=[{"path": str(self.evidence), "sha256": self.evidence_sha}],
            artifacts=[{"name": "a.bin", "path": str(self.artifact),
                        "sha256": self.artifact_sha}],
            message_refs=[msg], run_no=1)
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
                summary="交回", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(self.evidence), "sha256": self.evidence_sha}],
                artifacts=[{"name": "a.bin", "path": str(self.artifact),
                            "sha256": self.artifact_sha}],
                message_refs=[], run_no=1)
        self.assertTrue(first["ok"])
        self.assertEqual(ctx.exception.code, "stale_attempt")

    def test_d09_relative_path_not_from_caller_cwd(self) -> None:
        cwd_file = IMPL / "round3-relative-artifact.bin"
        cwd_file.write_bytes(b"cwd")
        try:
            result = self.service.handback(
                task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
                summary="相对路径", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": "round3-relative-evidence.log"}],
                artifacts=[{"name": "a.bin", "path": cwd_file.name}], run_no=1)
        except DomainError as exc:
            self.assertEqual(exc.code, "needs_verification")
        else:
            self.assertFalse(result["ok"], result)
        finally:
            cwd_file.unlink(missing_ok=True)


class Round3D04D05Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.service = make_service(self.root)
        self.task = new_task(self.service)
        dispatch(self.service, self.task)
        self.evidence, self.evidence_sha, self.artifact, self.artifact_sha = files(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_d05_public_projection_has_no_full_sha_and_has_verification(self) -> None:
        self.service.handback(
            task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
            summary="公开投影", assertions=[{"name": "a", "passed": True}],
            evidence=[{"path": str(self.evidence), "sha256": self.evidence_sha}],
            artifacts=[{"name": "a.bin", "path": str(self.artifact),
                        "sha256": self.artifact_sha}], run_no=1)
        snapshot = build_snapshot(self.service, self.task)
        text = json.dumps(snapshot, ensure_ascii=False)
        import re
        self.assertIsNone(re.search(r"\b[0-9a-fA-F]{64}\b", text), text[:500])
        dsh = next(agent for agent in snapshot["agents"] if agent["id"] == "dsh")
        returned = next(item for item in dsh["receipts"] if item["kind"] == "returned")
        self.assertEqual(returned["receiptHash"]["comparisonStatus"], "match")
        self.assertTrue(returned["artifacts"][0]["publicRef"].startswith("ART-"))
        self.assertNotIn("sha256", returned["artifacts"][0])

    def test_d04_evidence_only_is_accepted_shape(self) -> None:
        self.service.handback(
            task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
            summary="仅证据", assertions=[{"name": "a", "passed": True}],
            evidence=[{"path": str(self.evidence), "sha256": self.evidence_sha}],
            artifacts=[], run_no=1)
        snapshot = build_snapshot(self.service, self.task)
        dsh = next(agent for agent in snapshot["agents"] if agent["id"] == "dsh")
        returned = next(item for item in dsh["receipts"] if item["kind"] == "returned")
        self.assertTrue(returned["evidenceOnly"])
        self.assertEqual(returned["receiptHash"]["comparisonStatus"], "match")
        self.assertFalse(returned["artifacts"])

    def test_d04_timeout_fields_and_message_exception(self) -> None:
        adapter = self.service.adapters.synthetic("dsh")
        self.service.timeout(task_id=self.task, role="dsh", note="超时")
        snapshot = build_snapshot(self.service, self.task)
        exc = next(item for item in snapshot["exceptions"] if item["type"] == "ack-timeout")
        self.assertIn("lastConfirmedAt", exc)
        self.assertIn("timeoutAfterSeconds", exc)
        stop = exc["stop"]
        self.assertIn(stop["state"], ("unknown", "confirmed"))


class Round3D08BoundaryTest(unittest.TestCase):
    def test_window_fetch_rejects_redirect_and_does_not_leak_token(self) -> None:
        received: list[str] = []

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                received.append(self.headers.get("X-Board-Token", ""))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"snapshot": {}}')

            def log_message(self, *args):
                return

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/snap")
                self.end_headers()

            def log_message(self, *args):
                return

        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        redirect = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=target.serve_forever, daemon=True).start()
        threading.Thread(target=redirect.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(ValueError):
                fetch_snapshot(f"http://127.0.0.1:{redirect.server_address[1]}", "secret-token")
            self.assertEqual(received, [])
            with self.assertRaises(ValueError):
                fetch_snapshot("http://evil.example", "secret-token")
            with self.assertRaises(ValueError):
                fetch_snapshot("http://user:pass@127.0.0.1:1", "secret-token")
        finally:
            target.shutdown()
            redirect.shutdown()
            target.server_close()
            redirect.server_close()


class Round3D08ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "state"
        self.service = make_service(root)
        self.evidence, self.evidence_sha, self.artifact, self.artifact_sha = files(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _task(self, plan: list[dict]) -> str:
        return self.service.create_task(title="边界", plan=plan)["task"]["task_id"]

    def test_readonly_and_evidence_scope_enforced(self) -> None:
        readonly = self._task([
            {"participant": "dsh", "harness": "dsh", "session": "dsh",
             "write_scope": "scope:readonly"}])
        self.service.dispatch(task_id=readonly, roles=["dsh"])
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=readonly, role="dsh", attempt_no=1, handback_state="final",
                summary="只读", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(self.evidence), "sha256": self.evidence_sha}],
                artifacts=[{"name": "a.bin", "path": str(self.artifact),
                            "sha256": self.artifact_sha}], run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")

    def test_unknown_write_scope_rejected(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            self._task([{"participant": "dsh", "harness": "dsh", "session": "dsh",
                         "write_scope": "scope:whatever"}])
        self.assertEqual(ctx.exception.code, "bad_plan")

    def test_bad_assertion_shape_is_not_accepted(self) -> None:
        task = self._task([{"participant": "dsh", "harness": "dsh", "session": "dsh"}])
        self.service.dispatch(task_id=task, roles=["dsh"])
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="坏断言", assertions=[{"name": "", "passed": "yes"}],
                evidence=[{"path": str(self.evidence), "sha256": self.evidence_sha}],
                artifacts=[], run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")


class Round3GateTest(unittest.TestCase):
    def test_d06_health_non_object_is_controlled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            config.mkdir()
            (config / "harness.json").write_text(json.dumps({
                "base_url": "http://127.0.0.1:1", "token_file": "config.token"}),
                encoding="utf-8")
            (config / "config.token").write_text("t", encoding="utf-8")
            adapter = HostBridgeAdapter("dsh", config)
            adapter._manifest = lambda: {"host": "h", "session_id": "s", "account": "a",
                                         "workspace": "w"}
            adapter._manifest_gaps = lambda: []
            adapter._request = lambda *args, **kwargs: [1, 2, 3]
            binding = {"verified": "1", "host": "h", "session_id": "s", "account": "a",
                       "workspace": "w"}
            gaps = adapter.probe(binding)
            self.assertTrue(any("非对象" in gap or "bad_response" in gap for gap in gaps), gaps)

    def test_d07_duplicate_port_fails_and_zero_announces_bound(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

        first = _BoardServer(("127.0.0.1", 0), Handler)
        port = first.server_address[1]
        self.assertGreater(port, 0)
        try:
            second = None
            try:
                second = _BoardServer(("127.0.0.1", port), Handler)
            except OSError:
                second = None
            self.assertIsNone(second, "同端口第二实例不应成功")
        finally:
            first.server_close()
            if second is not None:
                second.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

