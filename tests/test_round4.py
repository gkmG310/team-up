"""第四轮 M04/D05/D08/D09/D01/D02/D03/D04/M03/M05 独立回归。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.snapshot import build_snapshot, publicize_snapshot  # noqa: E402

_spec = importlib.util.spec_from_file_location("board_window", IMPL / "window" / "board_window.py")
_bw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_bw)
fetch_snapshot = _bw.fetch_snapshot

PY = sys.executable
ENV = {**os.environ, "PYTHONPATH": str(IMPL / "src"), "PYTHONIOENCODING": "utf-8"}


def evidence_payload(sid: str, host: str) -> dict:
    return {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "v", "host": host, "session_id": sid, "verified": True}


def make_service(root: Path) -> Service:
    s = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
    s.bind(role="codex", host="codex-desktop", session_id="c1", account="a", workspace="w",
           host_version="v", transport="self", harness="codex", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        s.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
               host_version="v", transport="synthetic", harness=role,
               evidence=evidence_payload(sid, host), verified=True, actor="codex")
    return s


def new_task(s: Service) -> str:
    return s.create_task(title="R4")["task"]["task_id"]


def dispatch(s: Service, task: str) -> None:
    result = s.dispatch(task_id=task)
    assert result["ok"], result


def files(tmp: Path) -> tuple[Path, str, Path, str]:
    ev = tmp / "e.log"; ev.write_text("e", encoding="utf-8")
    art = tmp / "a.bin"; art.write_bytes(b"a")
    return ev, hashlib.sha256(ev.read_bytes()).hexdigest(), art, hashlib.sha256(art.read_bytes()).hexdigest()


class R4D05Test(unittest.TestCase):
    def test_public_projection_redacts_nested_digests_and_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            digest = hashlib.sha256(b"secret-metadata").hexdigest()
            task = s.create_task(title=f"title-{digest}", scope=f"scope-{digest}")["task"]["task_id"]
            dispatch(s, task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            # 工件展示名用摘要形状 + 嵌套字典键也放摘要
            s.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                       summary="digest", assertions=[{"name": "a", "passed": True}],
                       evidence=[{"path": str(ev), "sha256": ev_sha}],
                       artifacts=[{"name": digest, "id": digest, "path": str(art),
                                   "sha256": art_sha}], run_no=1)
            snapshot = build_snapshot(s, task)
            text = json.dumps(snapshot, ensure_ascii=False)
            self.assertIsNone(__import__("re").search(r"\b[0-9a-fA-F]{64}\b", text), text[:400])
            self.assertNotIn(task, text)
            self.assertNotIn(digest, text)
            dsh = next(a for a in snapshot["agents"] if a["id"] == "dsh")
            returned = next(r for r in dsh["receipts"] if r["kind"] == "returned")
            self.assertIn("publicRef", returned)
            self.assertIn("registeredStatus", returned["receiptHash"])
            self.assertTrue(returned["evidence"][0]["publicRef"].startswith("EVD-"))
            self.assertEqual(returned["artifacts"][0]["name"], "artifact-1")
            progress = [r for r in dsh["receipts"] if r["kind"] == "progress"]
            for item in progress:
                self.assertIn("publicRef", item)
                self.assertIn("verification", item)
            # 内部证据层仍保留完整登记摘要
            receipt = s.store.row("receipts", receipt_id=returned["id"])
            if receipt is None:
                receipts = [r for r in s.store.rows("receipts", task_id=task)
                            if r["kind"] == "handback"]
                self.assertTrue(receipts[0]["content_sha256"])

    def test_evidence_only_acceptance_has_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            receipt = s.handback(task_id=task, role="dsh", attempt_no=1,
                                 handback_state="final", summary="only evidence",
                                 assertions=[{"name": "a", "passed": True}],
                                 evidence=[{"path": str(ev), "sha256": ev_sha}],
                                 artifacts=[], run_no=1)["receipt"]
            s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            snap = build_snapshot(s, task)
            dsh = next(a for a in snap["agents"] if a["id"] == "dsh")
            acceptance = dsh["acceptances"][-1]
            self.assertIn("evidenceVerifications", acceptance)
            self.assertTrue(acceptance["evidenceRefs"])
            for state in acceptance["evidenceVerifications"].values():
                self.assertEqual(state["comparisonStatus"], "match")

    def test_board_http_public_projection_has_no_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            s = make_service(root)
            task = new_task(s); dispatch(s, task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            s.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                       summary="http", assertions=[{"name": "a", "passed": True}],
                       evidence=[{"path": str(ev), "sha256": ev_sha}],
                       artifacts=[{"path": str(art), "sha256": art_sha}], run_no=1)
            from trisession.board import BoardApp
            app = BoardApp(root, Path(tmp) / "config", token="")
            code, payload = app.handle("GET", f"/api/board/snapshot?task={task}")
            self.assertEqual(code, 200)
            text = json.dumps(payload, ensure_ascii=False)
            self.assertIsNone(__import__("re").search(r"\b[0-9a-fA-F]{64}\b", text))
            self.assertNotIn(task, text)

    def test_demo_scenario_publicized(self) -> None:
        sample = json.loads((IMPL / "window" / "vendor" / "sample-scenario.json")
                            .read_text(encoding="utf-8"))
        public = publicize_snapshot(sample)
        text = json.dumps(public, ensure_ascii=False)
        self.assertIsNone(__import__("re").search(r"\b[0-9a-fA-F]{64}\b", text))
        self.assertNotIn("PT-", text)


class R4D08D09Test(unittest.TestCase):
    def test_proxy_is_ignored_and_token_not_sent_to_proxy(self) -> None:
        received: list[tuple[str, str]] = []

        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                received.append(("proxy", self.headers.get("X-Board-Token", "")))
                self.send_response(502)
                self.end_headers()

            def log_message(self, *args):
                return

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                received.append(("target", self.headers.get("X-Board-Token", "")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"snapshot": {}}')

            def log_message(self, *args):
                return

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        threading.Thread(target=target.serve_forever, daemon=True).start()
        old_proxy = {key: os.environ.get(key) for key in
                     ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")}
        os.environ["HTTP_PROXY"] = f"http://127.0.0.1:{proxy.server_address[1]}"
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"]
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)
        try:
            fetch_snapshot(f"http://127.0.0.1:{target.server_address[1]}", "secret-token")
            self.assertEqual([kind for kind, _ in received], ["target"])
            self.assertEqual(received[0][1], "secret-token")
        finally:
            for key, value in old_proxy.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            proxy.shutdown(); target.shutdown()
            proxy.server_close(); target.server_close()

    def test_junction_or_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"; root.mkdir()
            outside = Path(tempfile.gettempdir()).parent / "r4-outside"; outside.mkdir(exist_ok=True)
            (outside / "artifact.bin").write_bytes(b"outside")
            link = root / "link"
            created = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                     capture_output=True, text=True, encoding="utf-8", errors="replace")
            if created.returncode != 0:
                self.skipTest("junction unavailable")
            service = make_service(root / "state")
            task = service.create_task(title="junction")["task"]["task_id"]
            service.dispatch(task_id=task, roles=["dsh"])
            with self.assertRaises(DomainError) as ctx:
                service.handback(task_id=task, role="dsh", attempt_no=1,
                                 handback_state="final", summary="escape",
                                 assertions=[{"name": "a", "passed": True}],
                                 evidence=[{"path": str(link / "artifact.bin")}],
                                 artifacts=[], run_no=1)
            self.assertEqual(ctx.exception.code, "needs_verification")

    def test_assertion_object_name_and_one_shot_generator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            assertions = (item for item in [{"name": {"bad": 1}, "passed": True}])
            with self.assertRaises(DomainError) as ctx:
                s.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                           summary="bad", assertions=assertions,
                           evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}], run_no=1)
            self.assertEqual(ctx.exception.code, "needs_verification")

    def test_one_shot_valid_assertions_materialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            receipt = s.handback(task_id=task, role="dsh", attempt_no=1,
                                 handback_state="final", summary="gen assertions",
                                 assertions=({"name": "a", "passed": True} for _ in range(1)),
                                 evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                                 run_no=1)["receipt"]
            stored = json.loads(receipt["assertions_json"])
            self.assertEqual(stored[0]["name"], "a")

    def test_one_shot_message_refs_materialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            sent = s.send_message(task_id=task, from_role="codex", to_role="dsh",
                                  kind="question", body="q")
            msg = sent["message"]["msg_id"]
            ev, ev_sha, art, art_sha = files(Path(tmp))
            result = s.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                                summary="gen", assertions=[{"name": "a", "passed": True}],
                                evidence=[{"path": str(ev)}],
                                artifacts=[{"path": str(art)}],
                                message_refs=(m for m in [msg]), run_no=1)
            stored = json.loads(result["receipt"]["refs"])
            self.assertEqual(stored["messageIds"], [msg])


class R4D01D02D03Test(unittest.TestCase):
    def test_unknown_keeps_frozen_delivery_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            attempt = s.attempt(task, "dsh", 1)
            frozen = attempt["delivery_id"]
            s._apply_delivery(task, "dsh", 1, {"state": "unknown", "delivery_id": ""}, "system")
            self.assertEqual(s.attempt(task, "dsh", 1)["delivery_id"], frozen)

    def test_trusted_readback_recovers_delivered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s)
            adapter = s.adapters.synthetic("dsh")
            adapter.inject_unknown()
            s.dispatch(task_id=task, roles=["dsh"])
            attempt = s.attempt(task, "dsh", 1)
            frozen = attempt["delivery_id"]
            data = adapter._load()
            data["delivered"].append(frozen)
            adapter._save(data)
            verified = s.verify_delivery(task_id=task, role="dsh")
            self.assertEqual(verified["state"], "delivered")
            self.assertEqual(s.attempt(task, "dsh", 1)["delivery_id"], frozen)

    def test_answer_without_binding_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            with self.assertRaises(DomainError) as ctx:
                s.send_message(task_id=task, from_role="dsh", to_role="codex",
                               kind="answer", body="无绑定")
            self.assertEqual(ctx.exception.code, "answer_binding_required")


class R4D04Test(unittest.TestCase):
    def test_timeout_fields_and_stopped_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            s.timeout(task_id=task, role="dsh", note="timeout")
            snap = build_snapshot(s, task)
            exc = next(e for e in snap["exceptions"] if e["type"] == "ack-timeout")
            self.assertLessEqual(exc["lastConfirmedAt"], snap["snapshotAt"])
            self.assertGreater(exc["timeoutAfterSeconds"], 0)
            s.adapters.synthetic("dsh").mark_stopped(task, 1)
            s.stop_confirm(task_id=task, role="dsh", evidence="stop",
                           children_stopped=True, children_evidence="children stopped")
            snap2 = build_snapshot(s, task)
            exc2 = next(e for e in snap2["exceptions"] if e["type"] == "ack-timeout")
            self.assertEqual(exc2["stop"]["state"], "confirmed")


class R4D04MessageTest(unittest.TestCase):
    def test_needs_verification_message_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = new_task(s); dispatch(s, task)
            sent = s.send_message(task_id=task, from_role="codex", to_role="dsh",
                                  kind="question", body="q")
            msg = sent["message"]
            msg = dict(msg)
            msg["state"] = "needs_verification"
            msg["updated_at"] = msg["created_at"]
            s._record("message.needs_verification", rows={"messages": msg},
                      task_id=task, actor="system")
            snap = build_snapshot(s, task)
            exc = next(e for e in snap["exceptions"] if e["type"] == "message-verification")
            self.assertEqual(exc["type"], "message-verification")


class R4M04AtomicTest(unittest.TestCase):
    def _setup(self, tmp: Path) -> tuple[Path, Path, str, str]:
        root = tmp / "state"; config = tmp / "config"
        (config / "mcp").mkdir(parents=True)
        (config / "mcp" / "kimiwork.json").write_text(json.dumps({
            "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
            "host": "kw-desktop", "workspace": "w", "roots": [str(tmp)]}),
            encoding="utf-8")
        s = make_service(root)
        s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
               host_version="v", transport="mcp-claim", harness="kimi-work",
               evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
        task = s.create_task(title="M04", plan=[
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
        claim = s.claim_mcp_task(endpoint={
            "endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
            "workspace": "w", "hostType": "kimi-work"}, task_id=task)
        ev, ev_sha, art, art_sha = files(tmp)
        payload = {"taskId": task, "claimReceiptId": claim["claimReceiptId"],
                   "summary": "race", "assertions": [{"name": "a", "passed": True}],
                   "evidence": [{"path": str(ev)}], "artifacts": [{"path": str(art)}]}
        return root, config, task, json.dumps(payload)

    def test_submit_first_then_cancel_keeps_single_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, payload = self._setup(Path(tmp))
            payload_path = Path(tmp) / "payload.json"
            payload_path.write_text(payload, encoding="utf-8")
            helper = (
                "import json; from pathlib import Path;"
                "from trisession.core import Service;from trisession.adapters import build_registry;"
                f"root=Path(r'{root}');cfg=Path(r'{config}');"
                "s=Service(root,build_registry(root/'synthetic',cfg,mode='synthetic'),source='synthetic');"
                f"ep=json.loads((cfg/'mcp'/'kimiwork.json').read_text(encoding='utf-8'));"
                f"p=json.loads(Path(r'{payload_path}').read_text(encoding='utf-8'));"
                "s.submit_mcp_result(endpoint=ep,task_id=p['taskId'],claim_receipt_id=p['claimReceiptId'],summary=p['summary'],assertions=p['assertions'],evidence=p['evidence'],artifacts=p['artifacts'])")
            proc = subprocess.run([PY, "-c", helper], env=ENV, cwd=str(IMPL),
                                  capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            subprocess.run([PY, "-m", "trisession.cli", "--state-dir", str(root),
                            "--source", "synthetic", "task", "cancel", "--task", task],
                           env=ENV, cwd=str(IMPL), check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
            service = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                              source="synthetic")
            accepted = [r for r in service.store.rows("receipts", task_id=task)
                        if r["kind"] == "handback" and r["state"] == "accepted"]
            self.assertEqual(len(accepted), 1)

    def test_rebind_hides_old_claim_from_current_listing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, payload = self._setup(Path(tmp))
            service = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                              source="synthetic")
            old_endpoint = json.loads((config / "mcp" / "kimiwork.json").read_text(encoding="utf-8"))
            submission = json.loads(payload)
            accepted = service.submit_mcp_result(
                endpoint=old_endpoint, task_id=task, claim_receipt_id=submission["claimReceiptId"],
                summary=submission["summary"], assertions=submission["assertions"],
                evidence=submission["evidence"], artifacts=submission["artifacts"])
            self.assertTrue(accepted["ok"])
            service.adapters.synthetic("kw").mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role="kimi-work", attempt_no=1,
                                 evidence="r4-rebind-stop", children_stopped=True,
                                 children_evidence="r4-rebind-child", actor="codex")
            service.bind(role="kw", host="kw-desktop", session_id="kw2", account="a",
                         workspace="w", host_version="v", transport="mcp-claim",
                         harness="kimi-work", evidence=evidence_payload("kw2", "kw-desktop"),
                         verified=True, actor="codex")
            endpoint = {"endpointId": "kimiwork", "sessionKey": "kw",
                        "host": "kw-desktop", "workspace": "w", "hostType": "kimi-work"}
            listed = service.list_mcp_tasks(endpoint=endpoint)
            self.assertTrue(listed)
            self.assertEqual(listed[0]["claimReceiptId"], "")
            self.assertEqual(listed[0]["state"], "stale_claim")

    def test_cancel_first_then_submit_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, payload = self._setup(Path(tmp))
            subprocess.run([PY, "-m", "trisession.cli", "--state-dir", str(root),
                            "--source", "synthetic", "task", "cancel", "--task", task],
                           env=ENV, cwd=str(IMPL), check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
            helper = (
                "import json,sys; from pathlib import Path;"
                "from trisession.core import Service;from trisession.adapters import build_registry;"
                f"root=Path(r'{root}');cfg=Path(r'{config}');"
                "s=Service(root,build_registry(root/'synthetic',cfg,mode='synthetic'),source='synthetic');"
                f"ep=json.loads((cfg/'mcp'/'kimiwork.json').read_text(encoding='utf-8'));"
                f"p=json.loads(r'''{payload}''');"
                "s.submit_mcp_result(endpoint=ep,task_id=p['taskId'],claim_receipt_id=p['claimReceiptId'],summary=p['summary'],assertions=p['assertions'],evidence=p['evidence'],artifacts=p['artifacts'])")
            proc = subprocess.run([PY, "-c", helper], env=ENV, cwd=str(IMPL),
                                  capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(proc.returncode, 0)
            receipts = [r for r in Service(root, build_registry(root / "synthetic", config,
                                                                mode="synthetic"),
                                           source="synthetic").store.rows("receipts")
                        if r["kind"] == "handback" and r["state"] == "accepted"]
            self.assertEqual(receipts, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
