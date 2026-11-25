"""R8: /api/board 2.2 contract + Kimi R2 window consumption / wrong version."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
sys.path.insert(0, str(IMPL / "tests"))

from test_round8 import make_service  # noqa: E402
from test_round7 import files  # noqa: E402
from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402
from trisession.kimi_contract import to_kimi_2_2  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402
from trisession.board import BoardApp  # noqa: E402


def edge_path() -> str | None:
    return next((p for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)


def fixture():
    with tempfile.TemporaryDirectory() as raw:
        service = make_service(Path(raw) / "state")
        task = service.create_task(title="窗口契约")["task"]["task_id"]
        service.dispatch(task_id=task)
        return to_kimi_2_2(build_snapshot(service, task)), build_snapshot(service, task)


class BoardSourceProjectionTest(unittest.TestCase):
    def test_native_ledger_without_external_runtime_does_not_show_connected(self):
        with tempfile.TemporaryDirectory() as raw:
            import hashlib
            from trisession.admin_auth import get_current_windows_token_identity as _cur_tok, sign_operation_grant
            root = Path(raw)
            cfg = root / "config"
            cfg.mkdir(parents=True, exist_ok=True)
            sec = "round8-real-secret"
            lid = "LEDGER-ROUND8"
            (cfg / "deployment.json").write_text(json.dumps({
                "deployment_id": "DEP-ROUND8",
                "ledger_instance_id": lid,
                "state_root": str(root),
                "service_sid": _cur_tok().user_sid or "S-1-5-21-1000-1000-1000-500",
                "allowed_admin_sids": ["S-1-5-21-1000-1000-1000-500"],
                "trusted_issuers": {
                    "round8-issuer": {
                        "fingerprint_sha256": hashlib.sha256(sec.encode("utf-8")).hexdigest(),
                        "key_material": sec,
                        "allowed_roles": ["codex"],
                    }
                },
                "allowed_material_fingerprints": [],
            }), encoding="utf-8")
            service = Service(root, build_registry(root, cfg, mode="native"),
                              source="real", trusted_config_owners=[_cur_tok().user_sid])
            from datetime import datetime, timezone
            from trisession.core import DomainError

            def _gr(action: str) -> dict:
                _, lg = service._read_live_control_state()
                br = service.binding("codex") or {}
                return sign_operation_grant(
                    secret=sec, issuer_id="round8-issuer", role="codex", action=action,
                    ledger_id=lid, control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                )

            service.set_operation_grant(_gr("create_task"))
            with self.assertRaises(DomainError) as unready:
                service.create_task(title="unready", plan=[{"participant": "codex"}])
            self.assertEqual(unready.exception.code, "controller_binding_required")
            service.set_operation_grant(_gr("bind"))
            service.bind(
                role="codex", host="local", session_id="codex-self", account="a",
                workspace=str(root), host_version="1", harness="codex",
                transport="self", verified=True,
                evidence={"method": "self", "checked_at": datetime.now(timezone.utc).isoformat(),
                          "host": "local", "session_id": "codex-self", "host_version": "1"},
            )
            service.set_operation_grant(_gr("create_task"))
            task = service.create_task(title="no external connection",
                                       plan=[{"participant": "codex"}])["task"]["task_id"]
            converted = to_kimi_2_2(build_snapshot(service, task))
            self.assertEqual(converted["source"]["kind"], "native-bridge")
            self.assertIs(converted["source"]["connectedToNativeSessions"], False)

    def test_native_source_label_does_not_invent_a_connection(self):
        snapshot = {"synthetic": False, "source": {"kind": "native-bridge",
                                                   "connectedToNativeSessions": False}}
        converted = to_kimi_2_2(snapshot)
        self.assertIs(converted["synthetic"], False)
        self.assertEqual(converted["source"]["kind"], "native-bridge")
        self.assertIs(converted["source"]["testFixture"], False)
        self.assertIs(converted["source"]["connectedToNativeSessions"], False)
        snapshot["synthetic"] = True
        snapshot["source"]["connectedToNativeSessions"] = True
        contradictory = to_kimi_2_2(snapshot)
        self.assertIs(contradictory["synthetic"], True)
        self.assertIs(contradictory["source"]["connectedToNativeSessions"], False)


class FakeBoard:
    def __init__(self, payload: dict):
        self.payload = payload
        port_holder = {}

        class Handler(BaseHTTPRequestHandler):
            payload = self.payload

            def log_message(self, fmt, *args):
                return

            def do_GET(self):  # noqa: N802
                if urlparse(self.path).path != "/api/board/snapshot":
                    self.send_response(404); self.end_headers(); return
                body = json.dumps({"ok": True, "snapshot": self.payload},
                                  ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        port_holder["port"] = self.server.server_address[1]
        self.port = port_holder["port"]
        self.url = f"http://127.0.0.1:{self.port}"

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def close(self):
        self.server.shutdown(); self.server.server_close()


def run_window(url: str) -> str:
    spec = importlib.util.spec_from_file_location("kimi_board_contract",
                                                   IMPL / "window" / "kimi_board.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    state = module.WindowState(url, "", "", 8, contract="2.2")
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.make_handler(state, False))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    edge = edge_path()
    if not edge:
        server.shutdown(); server.server_close(); raise unittest.SkipTest("Edge unavailable")
    try:
        proc = subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-first-run",
                               "--virtual-time-budget=4000", "--dump-dom",
                               f"http://127.0.0.1:{server.server_address[1]}/"],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        return proc.stdout
    finally:
        server.shutdown(); server.server_close()


class BoardContractTest(unittest.TestCase):
    def test_same_contract_three_cards_exact_attempts_and_no_leaks(self) -> None:
        good, legacy = fixture()
        board = FakeBoard(good).start()
        try:
            dom = run_window(board.url)
            self.assertNotIn("只读快照缺失或契约不兼容", dom)
            self.assertEqual(dom.count("agent-card"), 3)
            for agent in good["agents"]:
                self.assertIn(agent["assignment"]["currentAttemptId"], dom)
                self.assertIn(agent["activity"]["state"], dom)
            # 不应出现第四个角色卡或旧契约的 REF- 尝试号
            self.assertNotIn("REF-", dom)
            blob = json.dumps(good, ensure_ascii=False)
            for forbidden in ('"body"', "target_session_id", "server.token"):
                self.assertNotIn(forbidden, blob)
            self.assertNotIn("SIM-SESSION", blob)
        finally:
            board.close()

    def test_wrong_version_has_zero_normal_cards(self) -> None:
        _, legacy = fixture()
        self.assertEqual(legacy["contractVersion"], "2.1.0")
        board = FakeBoard(legacy).start()
        try:
            dom = run_window(board.url)
            self.assertIn("只读快照缺失或契约不兼容", dom)
            self.assertEqual(dom.count("agent-card"), 0)
        finally:
            board.close()

    def test_actual_board_app_defaults_to_2_2_and_window_consumes_it(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "state"
            service = make_service(root)
            task = service.create_task(title="实际后端")["task"]["task_id"]
            service.dispatch(task_id=task)
            app = BoardApp(root, Path(raw) / "config", token="")
            code, payload = app.handle("GET", f"/api/board/snapshot?task={task}")
            self.assertEqual(code, 200)
            self.assertEqual(payload["snapshot"]["contractVersion"], "2.2.0")
            legacy_code, legacy = app.handle(
                "GET", f"/api/board/snapshot?task={task}&contract=2.1")
            self.assertEqual(legacy_code, 200)
            self.assertEqual(legacy["snapshot"]["contractVersion"], "2.1.0")
            board = FakeBoard(payload["snapshot"]).start()
            try:
                dom = run_window(board.url)
                self.assertEqual(dom.count("agent-card"), 3)
                self.assertNotIn("只读快照缺失或契约不兼容", dom)
            finally:
                board.close()




    def _d05_snapshot(self, raw: Path):
        from test_round7 import make_service as service_factory
        root = raw / "state"
        service = service_factory(root)
        task = service.create_task(title="D05）")["task"]["task_id"]
        service.dispatch(task_id=task)
        ev, art = files(raw)
        sent = service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                    kind="question", body="q")
        msg = sent["message"]["msg_id"]
        service.answer_message(task_id=task, msg_id=msg, from_role="dsh", body="a")
        receipt = service.handback(task_id=task, role="dsh", attempt_no=1,
                                   handback_state="final", summary="linked",
                                   assertions=[{"name": "a", "passed": True}],
                                   evidence=[{"path": str(ev)}],
                                   artifacts=[{"path": str(art)}],
                                   message_refs=[msg], run_no=1)["receipt"]
        service.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                       handback_id=receipt["receipt_id"])
        app = BoardApp(root, raw / "config", token="")
        _, payload = app.handle("GET", f"/api/board/snapshot?task={task}")
        return service, task, msg, payload["snapshot"]

    def test_d05_window_separates_returned_and_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            _, _, _, snapshot = self._d05_snapshot(Path(raw))
            board = FakeBoard(snapshot).start()
            try:
                dom = run_window(board.url)
            finally:
                board.close()
            self.assertIn("status-codex-accepted", dom)
            start = dom.find("message-card")
            self.assertGreaterEqual(start, 0)
            message_dom = dom[start:start + 3500]
            self.assertIn("status-delivered", message_dom)
            self.assertIn("已交回", message_dom)
            self.assertIn("已验收", message_dom)

    def test_d05_wrong_link_marks_only_message_needs_verification(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, msg, _ = self._d05_snapshot(Path(raw))
            with service.store.connect() as conn:
                conn.execute("DELETE FROM message_receipts WHERE message_id=?", (msg,))
                conn.commit()
            app = BoardApp(Path(raw) / "state", Path(raw) / "config", token="")
            _, payload = app.handle("GET", f"/api/board/snapshot?task={task}")
            snapshot = payload["snapshot"]
            board = FakeBoard(snapshot).start()
            try:
                dom = run_window(board.url)
            finally:
                board.close()
            start = dom.find("message-card")
            self.assertGreaterEqual(start, 0)
            message_dom = dom[start:start + 3500]
            self.assertIn("status-needs-verification", message_dom)
            self.assertNotIn("status-codex-accepted", message_dom)


if __name__ == "__main__":
    unittest.main(verbosity=2)
