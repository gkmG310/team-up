"""第六轮 M04/D05/D08/M06/D03/D04/M05 独立回归（按送审标准四组）。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
sys.path.insert(0, str(IMPL / "tests"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.mcp_server import ToolServer  # noqa: E402
from trisession.snapshot import build_snapshot, publicize_snapshot  # noqa: E402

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


def files(tmp: Path, data=b"a") -> tuple[Path, str, Path, str]:
    ev = tmp / "e.log"; ev.write_text("e", encoding="utf-8")
    art = tmp / "a.bin"; art.write_bytes(data)
    return ev, hashlib.sha256(ev.read_bytes()).hexdigest(), art, hashlib.sha256(art.read_bytes()).hexdigest()


class R6M04Test(unittest.TestCase):
    def _setup(self, tmp: Path):
        root = tmp / "state"; config = tmp / "config"
        (config / "mcp").mkdir(parents=True)
        (config / "mcp" / "kimiwork.json").write_text(json.dumps({
            "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
            "host": "kw-desktop", "workspace": "w", "roots": [str(tmp / "authorized")]}),
            encoding="utf-8")
        (tmp / "authorized").mkdir(exist_ok=True)
        s = make_service(root)
        s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
               host_version="v", transport="mcp-claim", harness="kimi-work",
               evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
        task = s.create_task(title="M04", plan=[
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
        ep = {"endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
              "workspace": "w", "hostType": "kimi-work", "roots": [str(tmp / "authorized")]}
        claim = s.claim_mcp_task(endpoint=ep, task_id=task)
        ev = tmp / "authorized" / "e.log"; ev.write_text("e", encoding="utf-8")
        art = tmp / "authorized" / "a.bin"; art.write_bytes(b"a")
        payload = {"taskId": task, "claimReceiptId": claim["claimReceiptId"],
                   "summary": "submit", "assertions": [{"name": "a", "passed": True}],
                   "evidence": [{"path": str(ev)}], "artifacts": [{"path": str(art)}]}
        return root, config, task, ep, claim, payload

    def test_active_claim_cannot_be_overridden_by_other_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, ep, claim, payload = self._setup(Path(tmp))
            s = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                        source="synthetic")
            other = dict(ep, endpointId="other-endpoint")
            with self.assertRaises(DomainError) as ctx:
                s.claim_mcp_task(endpoint=other, task_id=task)
            self.assertEqual(ctx.exception.code, "claim_active_owner")
            self.assertEqual(s.attempt(task, "kimi-work", 1)["delivery_id"],
                             claim["claimReceiptId"])

    def test_wrong_owner_readback_rejected_and_owner_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, ep, claim, payload = self._setup(Path(tmp))
            s = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                        source="synthetic")
            s.submit_mcp_result(endpoint=ep, task_id=task,
                                claim_receipt_id=claim["claimReceiptId"],
                                summary=payload["summary"], assertions=payload["assertions"],
                                evidence=payload["evidence"], artifacts=payload["artifacts"])
            other = dict(ep, endpointId="other-endpoint")
            with self.assertRaises(DomainError) as ctx:
                s.submit_mcp_result(endpoint=other, task_id=task,
                                    claim_receipt_id=claim["claimReceiptId"],
                                    summary=payload["summary"],
                                    assertions=payload["assertions"],
                                    evidence=payload["evidence"],
                                    artifacts=payload["artifacts"])
            self.assertIn(ctx.exception.code, ("claim_mismatch", "claim_active_owner"))
            listed = s.list_mcp_tasks(endpoint=ep)[0]
            self.assertTrue(listed["claimReceiptId"])
            self.assertTrue(listed["handbackReceiptId"])

    def test_cancel_exact_retry_wrong_claim_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, ep, claim, payload = self._setup(Path(tmp))
            s = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                        source="synthetic")
            first = s.submit_mcp_result(
                endpoint=ep, task_id=task, claim_receipt_id=claim["claimReceiptId"],
                summary=payload["summary"], assertions=payload["assertions"],
                evidence=payload["evidence"], artifacts=payload["artifacts"])
            s.cancel_request(task_id=task, reason="race")
            retry = s.submit_mcp_result(
                endpoint=ep, task_id=task, claim_receipt_id=claim["claimReceiptId"],
                summary=payload["summary"], assertions=payload["assertions"],
                evidence=payload["evidence"], artifacts=payload["artifacts"])
            self.assertTrue(retry.get("duplicate"), retry)
            self.assertEqual(retry["receipt"]["receipt_id"], first["receipt"]["receipt_id"])
            with self.assertRaises(DomainError):
                s.submit_mcp_result(
                    endpoint=ep, task_id=task,
                    claim_receipt_id=claim["claimReceiptId"] + "X",
                    summary=payload["summary"], assertions=payload["assertions"],
                    evidence=payload["evidence"], artifacts=payload["artifacts"])


class R6D05Test(unittest.TestCase):
    def test_message_and_acceptance_public_refs_consistent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="D05")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            sent = s.send_message(task_id=task, from_role="codex", to_role="dsh",
                                  kind="question", body="q")
            msg = sent["message"]["msg_id"]
            s.answer_message(task_id=task, msg_id=msg, from_role="dsh", body="a")
            receipt = s.handback(task_id=task, role="dsh", attempt_no=1,
                                 handback_state="final", summary="linked",
                                 assertions=[{"name": "a", "passed": True}],
                                 evidence=[{"path": str(ev)}],
                                 artifacts=[{"path": str(art)}],
                                 message_refs=[msg], run_no=1,
                                 receipt_id="CUSTOM-" + "ab" * 8)["receipt"]
            s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            snap = build_snapshot(s, task)
            returned = next(r for r in next(a for a in snap["agents"] if a["id"] == "dsh")
                            ["receipts"] if r["kind"] == "returned")
            message = next(m for m in snap["messages"] if m.get("response"))
            self.assertEqual(message["response"]["deliveryReceiptId"], returned["id"])
            acceptance = next(a for a in snap["agents"] if a["id"] == "dsh")["acceptances"][-1]
            self.assertIn("verification", acceptance)
            text = json.dumps(snap, ensure_ascii=False)
            self.assertNotIn("CUSTOM-" + "ab" * 8, text)
            sample = json.loads((IMPL / "window" / "vendor" / "sample-scenario.json")
                                .read_text(encoding="utf-8"))
            public_sample = publicize_snapshot(sample)

            def keys(value):
                if isinstance(value, dict):
                    return list(value) + [k for item in value.values() for k in keys(item)]
                if isinstance(value, list):
                    return [k for item in value for k in keys(item)]
                return []
            self.assertIn("participantRefs", keys(public_sample))


class R6D08M06Test(unittest.TestCase):
    def test_nested_path_only_evidence_computed_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="nested")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="nested path", assertions=[{
                    "name": "a", "passed": True,
                    "evidence": [{"path": str(ev)}]}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                run_no=1)["receipt"]
            stored = json.loads(receipt["assertions_json"])[0]["evidence"][0]
            self.assertEqual(stored["sha256"], ev_sha)
            self.assertEqual(stored["hashSource"], "computed")
            ev.write_text("changed", encoding="utf-8")
            with self.assertRaises(DomainError) as ctx:
                s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                         handback_id=receipt["receipt_id"])
            self.assertEqual(ctx.exception.code, "artifact_drift")

    def test_top_evidence_object_name_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="ev")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            with self.assertRaises(DomainError) as ctx:
                s.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                           summary="bad evidence", assertions=[{"name": "a", "passed": True}],
                           evidence=[{"name": {"x": 1}, "path": str(ev)}],
                           artifacts=[{"path": str(art)}], run_no=1)
            self.assertEqual(ctx.exception.code, "needs_verification")

    def test_endpoint_root_bound_through_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); root = tmp / "state"; config = tmp / "config"
            authorized = tmp / "authorized"; authorized.mkdir()
            (config / "mcp").mkdir(parents=True)
            (config / "mcp" / "kimiwork.json").write_text(json.dumps({
                "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
                "host": "kw-desktop", "workspace": "w", "roots": [str(authorized)]}),
                encoding="utf-8")
            s = make_service(root)
            s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
                   host_version="v", transport="mcp-claim", harness="kimi-work",
                   evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
            task = s.create_task(title="M06", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex"},
                {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
            ep = {"endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
                  "workspace": "w", "hostType": "kimi-work", "roots": [str(authorized)]}
            claim = s.claim_mcp_task(endpoint=ep, task_id=task)
            ev = authorized / "e.log"; ev.write_text("e", encoding="utf-8")
            art = authorized / "a.bin"; art.write_bytes(b"a")
            result = s.submit_mcp_result(
                endpoint=ep, task_id=task, claim_receipt_id=claim["claimReceiptId"],
                summary="root bound", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}])
            receipt = result["receipt"]
            s.review(task_id=task, role="kimi-work", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            # 证据仍在任务一般 project/temp 根内，但 junction 指向接入端根外
            outside = Path(tempfile.gettempdir()).parent / "r6-outside"; outside.mkdir(exist_ok=True)
            (outside / "e.log").write_text("e", encoding="utf-8")
            import shutil
            shutil.rmtree(authorized)
            created = subprocess.run(["cmd", "/c", "mklink", "/J", str(authorized), str(outside)],
                                     capture_output=True, text=True, encoding="utf-8", errors="replace")
            if created.returncode != 0:
                self.skipTest("junction unavailable")
            with self.assertRaises(DomainError) as ctx:
                s.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "artifact_drift")

    def test_mcp_nested_invalid_sha_schema_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); root = tmp / "state"; config = tmp / "config"
            (config / "mcp").mkdir(parents=True)
            (config / "mcp" / "kimiwork.json").write_text(json.dumps({
                "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
                "host": "kw-desktop", "workspace": "w", "roots": [str(tmp)]}),
                encoding="utf-8")
            s = make_service(root)
            s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
                   host_version="v", transport="mcp-claim", harness="kimi-work",
                   evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
            task = s.create_task(title="M05", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex"},
                {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
            ep = {"endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
                  "workspace": "w", "hostType": "kimi-work", "roots": [str(tmp)]}
            claim = s.claim_mcp_task(endpoint=ep, task_id=task)
            server = ToolServer(root, config, "kimiwork")
            ev = tmp / "e.log"; ev.write_text("e", encoding="utf-8")
            art = tmp / "a.bin"; art.write_bytes(b"a")
            result = server.call("trisession_submit_result", {
                "taskId": task, "claimReceiptId": claim["claimReceiptId"],
                "summary": "bad sha", "assertions": [{
                    "name": "a", "passed": True,
                    "evidence": [{"path": str(ev), "sha256": "bad"}]}],
                "evidence": [{"path": str(ev)}], "artifacts": [{"path": str(art)}]})
            self.assertTrue(result["isError"], result)
            self.assertEqual(result["_meta"]["errorCode"], "schema_violation")


class R6D03D04Test(unittest.TestCase):
    def test_general_refs_generator_materialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="D03")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            refs = (item for item in ["ref-a", "ref-b"])
            result = s.handback(task_id=task, role="dsh", attempt_no=1,
                                handback_state="final", summary="refs",
                                assertions=[{"name": "a", "passed": True}],
                                evidence=[{"path": str(ev)}],
                                artifacts=[{"path": str(art)}],
                                refs=refs, run_no=1)
            self.assertEqual(json.loads(result["receipt"]["refs"])["refs"],
                             ["ref-a", "ref-b"])

    def test_stop_evidence_ids_used_in_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="D04")["task"]["task_id"]
            s.dispatch(task_id=task)
            s.timeout(task_id=task, role="dsh", note="timeout")
            s.adapters.synthetic("dsh").mark_stopped(task, 1)
            s.stop_confirm(task_id=task, role="dsh", evidence="stop",
                           children_stopped=True, children_evidence="children")
            attempt = s.attempt(task, "dsh", 1)
            readback = json.loads(attempt["stop_evidence_json"])
            snap = build_snapshot(s, task)
            exc = next(e for e in snap["exceptions"] if e["type"] == "ack-timeout")
            self.assertEqual(exc["stop"]["host"]["eventId"], readback["hostEventId"])
            self.assertEqual(exc["stop"]["pendingWritesEvidence"]["eventId"],
                             readback["pendingWritesEvidence"]["eventId"])
            self.assertEqual(exc["stop"]["pendingWritesEvidence"]["pendingWrites"], 0)


class R6D05DemoDomTest(unittest.TestCase):
    def test_demo_extension_renders_without_fatal(self) -> None:
        import importlib.util
        import threading
        from http.server import ThreadingHTTPServer
        window_path = IMPL / "window" / "board_window.py"
        spec = importlib.util.spec_from_file_location("board_window", window_path)
        window = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(window)
        state = window.WindowState("http://127.0.0.1:1", "", "", 8)
        server = ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, True))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        edge = next((path for path in (
            r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
            r"C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe") if Path(path).exists()), None)
        if not edge:
            server.shutdown(); self.skipTest("Edge unavailable")
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            proc = subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-first-run",
                                   "--virtual-time-budget=3000", "--dump-dom", url],
                                  capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertIn("extension-grid", proc.stdout)
            self.assertNotIn("合成快照缺失或契约不兼容", proc.stdout)
        finally:
            server.shutdown(); server.server_close()



if __name__ == "__main__":
    unittest.main(verbosity=2)
