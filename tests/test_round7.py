"""第七轮 D04/D05/D08/M04/M06 + 两阶段送审门禁回归。"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
sys.path.insert(0, str(IMPL / "tests"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402

PY = sys.executable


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


def files(tmp: Path) -> tuple[Path, Path]:
    ev = tmp / "e.log"; ev.write_text("e", encoding="utf-8")
    art = tmp / "a.bin"; art.write_bytes(b"a")
    return ev, art


class R7D04Test(unittest.TestCase):
    def _timeout_task(self, tmp: Path):
        s = make_service(tmp / "state")
        task = s.create_task(title="D04")["task"]["task_id"]
        s.dispatch(task_id=task)
        s.timeout(task_id=task, role="dsh", note="timeout")
        s.adapters.synthetic("dsh").mark_stopped(task, 1)
        return s, task

    def test_invalid_readback_does_not_advance_state(self) -> None:
        variants = [
            ("hostEventId", None), ("stoppedAt", None),
            ("duplicate", "dup"), ("early", "early"), ("wrongTask", "task"),
            ("wrongAttempt", "attempt"), ("childAttempt", "child-attempt"),
            ("lateChild", "late-child"),
        ]
        for key, mode in variants:
            with tempfile.TemporaryDirectory() as raw:
                s, task = self._timeout_task(Path(raw))
                adapter = s.adapters.synthetic("dsh")
                original = adapter.stop
                base = original({"task_id": task, "role": "dsh", "attempt_no": 1,
                                 "host": "dsh-desktop", "session_id": "d1",
                                 "dispatch_id": "x"})["evidence"]

                def fake(envelope, base=base, key=key, mode=mode):
                    ev = copy.deepcopy(base)
                    if mode is None:
                        ev.pop(key, None)
                    elif mode == "dup":
                        ev["pendingWritesEvidence"]["eventId"] = ev["hostEventId"]
                    elif mode == "early":
                        ev["pendingWritesEvidence"]["checkedAt"] = "2000-01-01T00:00:00+00:00"
                    elif mode == "task":
                        ev["taskId"] = "T-other"
                    elif mode == "attempt":
                        ev["attemptId"] = "999"
                    elif mode in ("child-attempt", "late-child"):
                        child = {"id": "child-1", "eventId": "SIM-CHILD-1",
                                 "stoppedAt": ev["childrenStoppedAt"],
                                 "taskId": ev["taskId"], "attemptId": ev["attemptId"],
                                 "host": ev["host"], "sessionId": ev["sessionId"]}
                        if mode == "child-attempt":
                            child["attemptId"] = "999"
                        else:
                            from datetime import datetime, timezone, timedelta
                            child["stoppedAt"] = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(timespec="milliseconds")
                        ev["children"] = [child]
                    return {"state": "confirmed", "detail": "fake", "evidence": ev}

                adapter.stop = fake
                with self.assertRaises(DomainError) as ctx:
                    s.stop_confirm(task_id=task, role="dsh", evidence="stop",
                                   children_stopped=True, children_evidence="children")
                self.assertEqual(ctx.exception.code, "stop_evidence_invalid", key)
                attempt = s.attempt(task, "dsh", 1)
                self.assertEqual(attempt["state"], "timed_out")
                self.assertNotEqual(s.branch(task, "dsh")["status"], "rework")

    def test_valid_readback_preserves_timeout_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            s, task = self._timeout_task(Path(raw))
            before = s.attempt(task, "dsh", 1)["last_confirmed_at"]
            s.stop_confirm(task_id=task, role="dsh", evidence="stop",
                           children_stopped=True, children_evidence="children")
            attempt = s.attempt(task, "dsh", 1)
            self.assertEqual(attempt["state"], "stopped")
            self.assertEqual(attempt["last_confirmed_at"], before)
            self.assertEqual(s.branch(task, "dsh")["status"], "rework")
            readback = json.loads(attempt["stop_evidence_json"])
            snap = build_snapshot(s, task)
            exc = next(e for e in snap["exceptions"] if e["type"] == "ack-timeout")
            self.assertEqual(exc["stop"]["host"]["eventId"], readback["hostEventId"])
            self.assertEqual(exc["stop"]["childrenStopEvidence"]["eventId"],
                             readback["childrenEventId"])
            self.assertEqual(exc["stop"]["pendingWritesEvidence"]["eventId"],
                             readback["pendingWritesEvidence"]["eventId"])

    def test_valid_stop_renders_confirmed_in_edge(self) -> None:
        import importlib.util
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as raw:
            s, task = self._timeout_task(Path(raw))
            s.stop_confirm(task_id=task, role="dsh", evidence="stop",
                           children_stopped=True, children_evidence="children")
            snapshot = build_snapshot(s, task)
            snapshot["snapshotAt"] = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(timespec="milliseconds")
            spec = importlib.util.spec_from_file_location("board_window",
                                                          IMPL / "window" / "board_window.py")
            window = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(window)
            state = window.WindowState("http://127.0.0.1:1", "", "", 8)
            state.cache = snapshot
            server = ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, False))
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            edge = next((p for p in (
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)
            if not edge:
                server.shutdown(); self.skipTest("Edge unavailable")
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/"
                proc = subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-first-run",
                                       "--virtual-time-budget=3000", "--dump-dom", url],
                                      capture_output=True, text=True, encoding="utf-8", timeout=60)
                self.assertIn("宿主及子任务已确认", proc.stdout)
                self.assertNotIn("停写证据待核", proc.stdout)
            finally:
                server.shutdown(); server.server_close()



class R7D05Test(unittest.TestCase):
    def _message_chain(self, tmp: Path):
        s = make_service(tmp / "state")
        task = s.create_task(title="D05")["task"]["task_id"]
        s.dispatch(task_id=task)
        ev, art = files(tmp)
        sent = s.send_message(task_id=task, from_role="codex", to_role="dsh",
                              kind="question", body="q")
        msg = sent["message"]["msg_id"]
        s.answer_message(task_id=task, msg_id=msg, from_role="dsh", body="a")
        receipt = s.handback(task_id=task, role="dsh", attempt_no=1,
                             handback_state="final", summary="linked",
                             assertions=[{"name": "a", "passed": True}],
                             evidence=[{"path": str(ev)}],
                             artifacts=[{"path": str(art)}],
                             message_refs=[msg], run_no=1)["receipt"]
        s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                 handback_id=receipt["receipt_id"])
        return s, task

    def test_message_links_and_times_are_stable_public_shape(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            s, task = self._message_chain(Path(raw))
            snap = build_snapshot(s, task)
            message = next(m for m in snap["messages"] if m.get("response"))
            returned = next(r for r in next(a for a in snap["agents"] if a["id"] == "dsh")
                            ["receipts"] if r["kind"] == "returned")
            self.assertEqual(message["id"], message["binding"]["messageId"])
            self.assertEqual(message["dispatchReceipt"]["messageId"], message["id"])
            self.assertEqual(message["deliveryReceipt"]["messageId"], message["id"])
            self.assertEqual(message["response"]["deliveryReceiptId"], returned["id"])
            self.assertIn("sentAt", message)
            self.assertIn("acknowledgedAt", message)
            acceptance = next(a for a in snap["agents"] if a["id"] == "dsh")["acceptances"][-1]
            self.assertIn("verification", acceptance)
            self.assertEqual(message["deliveryReceipt"]["dispatchReceiptId"],
                             message["dispatchReceipt"]["id"])

    def test_wrong_link_only_marks_message_needs_verification(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            s, task = self._message_chain(Path(raw))
            message = next(m for m in s.store.rows("messages", task_id=task)
                           if m["state"] == "delivered")
            accepted_before = len([r for r in s.store.rows("receipts", task_id=task)
                                   if r["state"] == "accepted"])
            with s.store.connect() as conn:
                conn.execute("DELETE FROM message_receipts WHERE message_id=?", (message["msg_id"],))
                conn.commit()
            snap = build_snapshot(s, task)
            bad = next(m for m in snap["messages"] if not m.get("dispatchReceipt"))
            self.assertEqual(bad.get("verification"), {})
            self.assertFalse(bad.get("response"))
            self.assertFalse(bad.get("dispatchReceipt"))
            self.assertEqual(len([r for r in s.store.rows("receipts", task_id=task)
                                  if r["state"] == "accepted"]), accepted_before)

    def test_demo_contract_and_extension_render(self) -> None:
        spec = importlib.util.spec_from_file_location("board_window",
                                                      IMPL / "window" / "board_window.py")
        window = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(window)
        state = window.WindowState("http://127.0.0.1:1", "", "", 8)
        server = window_base = None
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, True))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        edge = next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)
        if not edge:
            server.shutdown(); self.skipTest("Edge unavailable")
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            proc = subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-first-run",
                                   "--virtual-time-budget=4000", "--dump-dom", url],
                                  capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertIn("case-grid", proc.stdout)
            self.assertIn("extension-grid", proc.stdout)
            self.assertNotIn("合成快照缺失或契约不兼容", proc.stdout)
            self.assertGreaterEqual(proc.stdout.count("case-card"), 2)
        finally:
            server.shutdown(); server.server_close()


class R7D08Test(unittest.TestCase):
    def _task(self, tmp: Path):
        s = make_service(tmp / "state")
        task = s.create_task(title="D08")["task"]["task_id"]
        s.dispatch(task_id=task)
        return s, task

    def test_explicit_empty_null_invalid_digest_rejected(self) -> None:
        for bad in ("", None, "not-a-digest"):
            with tempfile.TemporaryDirectory() as raw:
                s, task = self._task(Path(raw))
                ev, art = files(Path(raw))
                before = len(s.store.rows("receipts", task_id=task))
                with self.assertRaises(DomainError) as ctx:
                    s.handback(task_id=task, role="dsh", attempt_no=1,
                               handback_state="final", summary="bad",
                               assertions=[{"name": "a", "passed": True,
                                            "evidence": [{"path": str(ev), "sha256": bad}]}],
                               evidence=[{"path": str(ev), "sha256": bad}],
                               artifacts=[{"path": str(art), "sha256": bad}], run_no=1)
                self.assertEqual(ctx.exception.code, "needs_verification")
                accepted = [r for r in s.store.rows("receipts", task_id=task)
                            if r["kind"] == "handback" and r["state"] == "accepted"]
                self.assertFalse(accepted)


    def test_historical_empty_null_digest_blocks_review_and_final_accept(self) -> None:
        for bad in ("", None):
            for operation in ("review", "final"):
                with tempfile.TemporaryDirectory() as raw:
                    tmp = Path(raw)
                    s = make_service(tmp / "state")
                    task = s.create_task(title="D08-history")["task"]["task_id"]
                    s.dispatch(task_id=task)
                    ev, art = files(tmp)
                    receipt = s.handback(
                        task_id=task, role="dsh", attempt_no=1, handback_state="final",
                        summary="history", assertions=[{"name": "a", "passed": True}],
                        evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                        run_no=1)["receipt"]
                    if operation == "final":
                        s.review(task_id=task, role="dsh", decision="accept",
                                 attempt_no=1, handback_id=receipt["receipt_id"])
                    with s.store.connect() as conn:
                        evidence = json.loads(receipt["evidence_json"])
                        artifacts = json.loads(receipt["artifacts_json"])
                        evidence[0]["sha256"] = bad
                        artifacts[0]["sha256"] = bad
                        conn.execute(
                            "UPDATE receipts SET evidence_json=?, artifacts_json=?, content_sha256=? "
                            "WHERE receipt_id=?",
                            (json.dumps(evidence), json.dumps(artifacts), bad or "",
                             receipt["receipt_id"]))
                        conn.commit()
                    with self.assertRaises(DomainError) as ctx:
                        if operation == "review":
                            s.review(task_id=task, role="dsh", decision="accept",
                                     attempt_no=1, handback_id=receipt["receipt_id"])
                        else:
                            s.accept_task(task_id=task)
                    self.assertEqual(ctx.exception.code, "needs_verification")

    def test_already_accepted_history_recheck_and_control(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            s = make_service(tmp / "state")
            task = s.create_task(title="D08-accepted-history")["task"]["task_id"]
            s.dispatch(task_id=task, roles=["dsh"])
            ev, art = files(tmp)
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="history", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                run_no=1)["receipt"]
            s.review(task_id=task, role="dsh", decision="accept",
                     attempt_no=1, handback_id=receipt["receipt_id"])
            with s.store.connect() as conn:
                conn.execute("UPDATE tasks SET acceptance_state='accepted', accepted_at='2026-11-21T00:00:00+00:00', status='accepted', blocker='' WHERE task_id=?", (task,))
                conn.commit()
            accepted_before = len([row for row in s.store.rows("receipts", task_id=task)
                                   if row["kind"] == "acceptance" or row["kind"] == "review"
                                   and row["state"] == "accepted"])
            with s.store.connect() as conn:
                evidence = json.loads(receipt["evidence_json"])
                evidence[0]["hashMismatch"] = True
                conn.execute("UPDATE receipts SET evidence_json=? WHERE receipt_id=?",
                             (json.dumps(evidence), receipt["receipt_id"]))
                conn.commit()
            with self.assertRaises(DomainError) as ctx:
                s.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "needs_verification")
            self.assertEqual(len([row for row in s.store.rows("receipts", task_id=task)
                                  if row["kind"] == "acceptance" or row["kind"] == "review"
                                  and row["state"] == "accepted"]), accepted_before)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            s = make_service(tmp / "state")
            task = s.create_task(title="D08-accepted-control")["task"]["task_id"]
            s.dispatch(task_id=task, roles=["dsh"])
            ev, art = files(tmp)
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="history", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                run_no=1)["receipt"]
            s.review(task_id=task, role="dsh", decision="accept",
                     attempt_no=1, handback_id=receipt["receipt_id"])
            with s.store.connect() as conn:
                conn.execute("UPDATE tasks SET acceptance_state='accepted', accepted_at='2026-11-21T00:00:00+00:00', status='accepted', blocker='' WHERE task_id=?", (task,))
                conn.commit()
            before = len([row for row in s.store.rows("receipts", task_id=task)
                          if row["kind"] == "acceptance"])
            retry = s.accept_task(task_id=task)
            self.assertTrue(retry.get("duplicate"))
            self.assertEqual(len([row for row in s.store.rows("receipts", task_id=task)
                                  if row["kind"] == "acceptance"]), before)

    def test_historical_hash_mismatch_blocks_review_and_final_accept(self) -> None:
        for operation in ("review", "final"):
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                s = make_service(tmp / "state")
                task = s.create_task(title="D08-history-mismatch")["task"]["task_id"]
                s.dispatch(task_id=task)
                ev, art = files(tmp)
                receipt = s.handback(
                    task_id=task, role="dsh", attempt_no=1, handback_state="final",
                    summary="history mismatch", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                    run_no=1)["receipt"]
                if operation == "final":
                    s.review(task_id=task, role="dsh", decision="accept",
                             attempt_no=1, handback_id=receipt["receipt_id"])
                with s.store.connect() as conn:
                    evidence = json.loads(receipt["evidence_json"])
                    artifacts = json.loads(receipt["artifacts_json"])
                    evidence[0]["hashMismatch"] = True
                    artifacts[0]["hashMismatch"] = True
                    conn.execute(
                        "UPDATE receipts SET evidence_json=?, artifacts_json=? WHERE receipt_id=?",
                        (json.dumps(evidence), json.dumps(artifacts), receipt["receipt_id"]))
                    conn.commit()
                with self.assertRaises(DomainError) as ctx:
                    if operation == "review":
                        s.review(task_id=task, role="dsh", decision="accept",
                                 attempt_no=1, handback_id=receipt["receipt_id"])
                    else:
                        s.accept_task(task_id=task)
                self.assertEqual(ctx.exception.code, "needs_verification")

    def test_path_only_persists_server_digest_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            s, task = self._task(Path(raw))
            ev, art = files(Path(raw))
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="path", assertions=[{"name": "a", "passed": True,
                                             "evidence": [{"path": str(ev)}]}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}], run_no=1)["receipt"]
            ev_digest = hashlib.sha256(ev.read_bytes()).hexdigest()
            evidence_stored = json.loads(receipt["evidence_json"])[0]
            self.assertEqual(evidence_stored["sha256"], ev_digest)
            self.assertEqual(evidence_stored["hashSource"], "computed")
            nested = json.loads(receipt["assertions_json"])[0]["evidence"][0]
            self.assertEqual(nested["sha256"], ev_digest)
            ev.write_text("changed", encoding="utf-8")
            with self.assertRaises(DomainError) as ctx:
                s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                         handback_id=receipt["receipt_id"])
            self.assertEqual(ctx.exception.code, "artifact_drift")

    def test_mcp_empty_null_digest_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw); root = tmp / "state"; config = tmp / "config"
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
            from trisession.mcp_server import ToolServer
            server = ToolServer(root, config, "kimiwork")
            ev, art = files(tmp)
            for bad in ("", None):
                result = server.call("trisession_submit_result", {
                    "taskId": task, "claimReceiptId": claim["claimReceiptId"],
                    "summary": "bad", "assertions": [],
                    "evidence": [{"path": str(ev), "sha256": bad}],
                    "artifacts": [{"path": str(art), "sha256": bad}]})
                self.assertTrue(result["isError"], result)
                self.assertEqual(result["_meta"]["errorCode"], "schema_violation")



class R7M04Test(unittest.TestCase):
    def test_cross_attempt_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw); root = tmp / "state"; config = tmp / "config"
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
            ep_a = {"endpointId": "kimiwork-a", "sessionKey": "kw", "host": "kw-desktop",
                    "workspace": "w", "hostType": "kimi-work", "roots": [str(tmp)]}
            ep_b = dict(ep_a, endpointId="kimiwork-b")
            ev, art = files(tmp)
            claim_a = s.claim_mcp_task(endpoint=ep_a, task_id=task)
            first = s.submit_mcp_result(
                endpoint=ep_a, task_id=task, claim_receipt_id=claim_a["claimReceiptId"],
                summary="A", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}])
            # 交回后尚未确认停写，直接领第二轮应被保锁门禁拒绝
            with self.assertRaises(DomainError) as lock_err:
                s.claim_mcp_task(endpoint=ep_b, task_id=task)
            self.assertEqual(lock_err.exception.code, "stop_unconfirmed")
            # 经公开停写确认释放第一轮写权后，允许跨尝试领取 attempt=2
            s.adapters.synthetic("kw").mark_stopped(task, 1)
            s.stop_confirm(
                task_id=task, role="kimi-work", attempt_no=1,
                evidence="r7-m04-a1-stopped",
                children_stopped=True,
                children_evidence="r7-m04-child-stopped",
                actor="codex",
            )
            claim_b = s.claim_mcp_task(endpoint=ep_b, task_id=task)
            self.assertEqual(claim_b["attempt"], 2)
            listed = s.list_mcp_tasks(endpoint=ep_b, task_id=task)[0]
            self.assertEqual(listed["claimReceiptId"], claim_b["claimReceiptId"])
            self.assertEqual(listed["handbackReceiptId"], "")
            second = s.submit_mcp_result(
                endpoint=ep_b, task_id=task, claim_receipt_id=claim_b["claimReceiptId"],
                summary="B", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}])
            self.assertNotEqual(first["receipt"]["receipt_id"],
                                second["receipt"]["receipt_id"])
            after = s.list_mcp_tasks(endpoint=ep_b, task_id=task)[0]
            self.assertEqual(after["handbackReceiptId"], second["receipt"]["receipt_id"])
            receipts_before = len(s.store.rows("receipts", task_id=task))
            retry = s.submit_mcp_result(
                endpoint=ep_b, task_id=task, claim_receipt_id=claim_b["claimReceiptId"],
                summary="B", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}])
            self.assertTrue(retry.get("duplicate"), retry)
            self.assertEqual(retry["receipt"]["receipt_id"],
                             second["receipt"]["receipt_id"])
            self.assertEqual(len(s.store.rows("receipts", task_id=task)), receipts_before)


class R7M06Test(unittest.TestCase):
    def test_approved_root_identity_change_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw); root = tmp / "state"; config = tmp / "config"
            approved = tmp / "approved"; approved.mkdir()
            link = tmp / "authorized"
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(approved)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
            (config / "mcp").mkdir(parents=True)
            (config / "mcp" / "kimiwork.json").write_text(json.dumps({
                "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
                "host": "kw-desktop", "workspace": "w", "roots": [str(link)]}),
                encoding="utf-8")
            s = make_service(root)
            s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
                   host_version="v", transport="mcp-claim", harness="kimi-work",
                   evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
            task = s.create_task(title="M06", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex"},
                {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
            ep = {"endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
                  "workspace": "w", "hostType": "kimi-work", "roots": [str(link)]}
            claim = s.claim_mcp_task(endpoint=ep, task_id=task)
            art = approved / "a.bin"; art.write_bytes(b"same")
            ev = approved / "e.log"; ev.write_text("e", encoding="utf-8")
            result = s.submit_mcp_result(
                endpoint=ep, task_id=task, claim_receipt_id=claim["claimReceiptId"],
                summary="M06", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(link / "e.log")}],
                artifacts=[{"path": str(link / "a.bin")}])
            receipt = result["receipt"]
            s.review(task_id=task, role="kimi-work", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            outside = tmp / "outside"; outside.mkdir()
            (outside / "a.bin").write_bytes(b"same")
            (outside / "e.log").write_text("e", encoding="utf-8")
            link.unlink()
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
            with self.assertRaises(DomainError) as ctx:
                s.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "artifact_drift")


class R7GateTest(unittest.TestCase):
    def _root(self, tmp: Path) -> Path:
        root = tmp / "root"; root.mkdir()
        (root / "docs").mkdir(); (root / "window" / "vendor").mkdir(parents=True)
        (root / "dist").mkdir(); (root / "mcp" / "kimiwork-plugin" / "skills" / "using-trisession").mkdir(parents=True)
        (root / "x.txt").write_text("x", encoding="utf-8")
        digest = hashlib.sha256((root / "x.txt").read_bytes()).hexdigest().upper()
        (root / "docs" / "SEND-STANDARD.md").write_text("s", encoding="utf-8")
        (root / "docs" / "CANDIDATE.sha256").write_text(
            f"{digest}  x.txt\n{hashlib.sha256((root / 'docs' / 'SEND-STANDARD.md').read_bytes()).hexdigest().upper()}  docs/SEND-STANDARD.md\n",
            encoding="utf-8")
        (root / "window" / "vendor" / "app.js").write_text("app", encoding="utf-8")
        (root / "docs" / "KIMI-DESIGN-EVIDENCE.json").write_text(json.dumps({
            "design": "synthetic", "fixedFileCount": 112,
            "excluded": [{"path": "r2-evidence/independent-results.json", "reason": "volatile"}],
            "files": [{"path": f"file-{index}.txt", "sha256": "0" * 64}
                      for index in range(112)]}), encoding="utf-8")
        (root / "window" / "FROZEN.json").write_text(json.dumps({
            "files": {"app.js": hashlib.sha256(b"app").hexdigest().upper()}}), encoding="utf-8")
        plugin = root / "mcp" / "kimiwork-plugin"
        (plugin / "kimi.plugin.json").write_text("{}", encoding="utf-8")
        (plugin / "README.md").write_text("readme", encoding="utf-8")
        skill = plugin / "skills" / "using-trisession" / "SKILL.md"
        skill.write_text("skill", encoding="utf-8")
        import zipfile
        with zipfile.ZipFile(root / "dist" / "trisession-claim-0.2.0.zip", "w") as z:
            for name in ("kimi.plugin.json", "README.md", "skills/using-trisession/SKILL.md"):
                z.write(plugin / name, name)
        candidate_sha = hashlib.sha256((root / "docs" / "CANDIDATE.sha256").read_bytes()).hexdigest().upper()
        with zipfile.ZipFile(root / "dist" / "trisession-windows-candidate-test.zip", "w") as z:
            z.write(root / "x.txt", "x.txt")
            z.write(root / "docs" / "SEND-STANDARD.md", "docs/SEND-STANDARD.md")
            z.writestr("CANDIDATE-METADATA.json", json.dumps({
                "candidateSha256": candidate_sha, "fileCount": 2}))
        return root

    def test_preflight_and_final_negative_cases(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = self._root(Path(raw))
            script = IMPL / "scripts" / "verify_release.py"
            def call(root, *args):
                return subprocess.run([PY, str(script), "--root", str(root), *args],
                                      capture_output=True, text=True, encoding="utf-8")
            ok = call(base, "--preflight")
            self.assertEqual(ok.returncode, 0, ok.stdout)
            # 缺证据索引
            missing = call(base, "--final", "--evidence", str(Path(raw) / "missing.json"))
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("evidence index missing", missing.stdout)
            # ZIP 缺条目
            broken = Path(raw) / "broken"; shutil.copytree(base, broken)
            import zipfile
            with zipfile.ZipFile(broken / "dist" / "trisession-claim-0.2.0.zip", "w") as z:
                z.writestr("kimi.plugin.json", "{}")
            zip_bad = call(broken, "--preflight")
            self.assertNotEqual(zip_bad.returncode, 0)
            self.assertIn("plugin entries mismatch", zip_bad.stdout)
            # 证据绑定错误候选
            evidence = Path(raw) / "evidence.json"
            cand = hashlib.sha256((base / "docs" / "CANDIDATE.sha256").read_bytes()).hexdigest().upper()
            evidence.write_text(json.dumps({
                "candidateSha": "0" * 64, "frozenSha": "0" * 64, "zipSha": "0" * 64,
                "ok": True, "results": [{"name": n, "exit": 0} for n in
                                        ("unittest", "scenarios", "window-check",
                                         "window-demo-command", "window-smoke", "verify-candidate")]}),
                encoding="utf-8")
            bind = call(base, "--final", "--evidence", str(evidence))
            self.assertNotEqual(bind.returncode, 0)
            self.assertIn("evidence candidateSha mismatch", bind.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
