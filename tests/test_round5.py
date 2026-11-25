"""第五轮 M04/D05/D08/D09/M06/D02/D04/M05 独立回归。"""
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


def files(tmp: Path) -> tuple[Path, str, Path, str]:
    ev = tmp / "e.log"; ev.write_text("e", encoding="utf-8")
    art = tmp / "a.bin"; art.write_bytes(b"a")
    return ev, hashlib.sha256(ev.read_bytes()).hexdigest(), art, hashlib.sha256(art.read_bytes()).hexdigest()


class R5M04Test(unittest.TestCase):
    def _setup(self, tmp: Path):
        root = tmp / "state"; config = tmp / "config"
        (config / "mcp").mkdir(parents=True)
        (config / "mcp" / "kimiwork.json").write_text(json.dumps({
            "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
            "host": "kw-desktop", "workspace": "w", "roots": [str(tmp)]}), encoding="utf-8")
        s = make_service(root)
        s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
               host_version="v", transport="mcp-claim", harness="kimi-work",
               evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
        task = s.create_task(title="M04", plan=[
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
        endpoint = {"endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
                    "workspace": "w", "hostType": "kimi-work"}
        claim = s.claim_mcp_task(endpoint=endpoint, task_id=task)
        ev, ev_sha, art, art_sha = files(tmp)
        payload = {"taskId": task, "claimReceiptId": claim["claimReceiptId"],
                   "summary": "submit", "assertions": [{"name": "a", "passed": True}],
                   "evidence": [{"path": str(ev)}], "artifacts": [{"path": str(art)}]}
        return root, config, task, endpoint, claim, payload

    def test_owner_readback_and_other_endpoint_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, endpoint, claim, payload = self._setup(Path(tmp))
            s = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                        source="synthetic")
            s.submit_mcp_result(endpoint=endpoint, task_id=task,
                                claim_receipt_id=claim["claimReceiptId"],
                                summary=payload["summary"], assertions=payload["assertions"],
                                evidence=payload["evidence"], artifacts=payload["artifacts"])
            owner = s.list_mcp_tasks(endpoint=endpoint)[0]
            self.assertEqual(owner["claimReceiptId"], claim["claimReceiptId"])
            self.assertTrue(owner["handbackReceiptId"])
            other = dict(endpoint, endpointId="other-endpoint")
            other_list = s.list_mcp_tasks(endpoint=other)
            self.assertEqual(other_list[0]["claimReceiptId"], "")
            self.assertEqual(other_list[0]["handbackReceiptId"], "")

    def test_active_claim_blocks_rebind_without_changing_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, endpoint, claim, _ = self._setup(Path(tmp))
            service = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                              source="synthetic")
            with self.assertRaises(DomainError) as ctx:
                service.bind(role="kw", host="kw-desktop", session_id="kw2", account="a",
                             workspace="w", host_version="v", transport="mcp-claim",
                             harness="kimi-work",
                             evidence=evidence_payload("kw2", "kw-desktop"), verified=True)
            self.assertEqual(ctx.exception.code, "claim_active_owner")
            self.assertEqual(service.binding("kw")["session_id"], "kw1")
            replay = service.claim_mcp_task(endpoint=endpoint, task_id=task)
            self.assertTrue(replay["duplicate"])
            self.assertEqual(replay["claimReceiptId"], claim["claimReceiptId"])

    def test_submit_then_cancel_exact_retry_reads_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, task, endpoint, claim, payload = self._setup(Path(tmp))
            s = Service(root, build_registry(root / "synthetic", config, mode="synthetic"),
                        source="synthetic")
            first = s.submit_mcp_result(
                endpoint=endpoint, task_id=task, claim_receipt_id=claim["claimReceiptId"],
                summary=payload["summary"], assertions=payload["assertions"],
                evidence=payload["evidence"], artifacts=payload["artifacts"])
            s.cancel_request(task_id=task, reason="race")
            retry = s.submit_mcp_result(
                endpoint=endpoint, task_id=task, claim_receipt_id=claim["claimReceiptId"],
                summary=payload["summary"], assertions=payload["assertions"],
                evidence=payload["evidence"], artifacts=payload["artifacts"])
            self.assertTrue(retry.get("duplicate"), retry)
            self.assertEqual(retry["receipt"]["receipt_id"], first["receipt"]["receipt_id"])
            with self.assertRaises(DomainError) as ctx:
                s.submit_mcp_result(
                    endpoint=endpoint, task_id=task,
                    claim_receipt_id=claim["claimReceiptId"],
                    summary="changed", assertions=payload["assertions"],
                    evidence=payload["evidence"], artifacts=payload["artifacts"])
            self.assertEqual(ctx.exception.code, "claim_closed")


class R5D05Test(unittest.TestCase):
    def test_custom_ids_and_artifact_map_keys_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="D05")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            digest = hashlib.sha256(b"custom").hexdigest()
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="custom", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev), "sha256": ev_sha}],
                artifacts=[{"name": digest, "id": f"custom-{digest}", "path": str(art),
                            "sha256": art_sha}], run_no=1,
                receipt_id=f"CUSTOM-RCP-{digest[:8]}")["receipt"]
            s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            snap = build_snapshot(s, task)
            text = json.dumps(snap, ensure_ascii=False)
            self.assertIsNone(__import__("re").search(r"[0-9a-fA-F]{64}", text))
            self.assertNotIn(f"CUSTOM-RCP-{digest[:8]}", text)
            dsh = next(a for a in snap["agents"] if a["id"] == "dsh")
            returned = next(r for r in dsh["receipts"] if r["kind"] == "returned")
            self.assertTrue(returned["id"].startswith("RCP-"))
            self.assertTrue(returned["artifacts"][0]["id"].startswith("ART-"))
            self.assertTrue(all(key.startswith(("ART-", "EVD-"))
                                for key in returned["receiptHash"]["artifactRefs"]))
            unknown = publicize_snapshot({"task": {"title": "x", "private": {"raw": "y"}},
                                          "agents": []})
            self.assertNotIn("private", unknown["task"])


class R5D08D09M06Test(unittest.TestCase):
    def test_nested_assertion_evidence_digest_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="nested")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            with self.assertRaises(DomainError) as ctx:
                s.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                           summary="nested bad", assertions=[{
                               "name": "a", "passed": True,
                               "evidence": [{"path": str(ev), "sha256": "not-a-digest"}]}],
                           evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                           run_no=1)
            self.assertEqual(ctx.exception.code, "needs_verification")
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="nested", assertions=[{
                    "name": "a", "passed": True,
                    "evidence": [{"path": str(ev), "sha256": ev_sha}]}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                run_no=1)["receipt"]
            s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            ev.write_text("changed", encoding="utf-8")
            with self.assertRaises(DomainError) as ctx2:
                s.accept_task(task_id=task)
            self.assertEqual(ctx2.exception.code, "artifact_drift")

    def test_artifact_junction_swap_after_handback_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"; root.mkdir()
            outside = Path(tempfile.gettempdir()).parent / "r5-outside"; outside.mkdir(exist_ok=True)
            outside_file = outside / "same.bin"; outside_file.write_bytes(b"same")
            sub = root / "sub"; sub.mkdir()
            art = sub / "a.bin"; art.write_bytes(b"same")
            s = make_service(root / "state")
            task = s.create_task(title="junction swap")["task"]["task_id"]
            s.dispatch(task_id=task)
            ev = root / "e.log"; ev.write_text("e", encoding="utf-8")
            receipt = s.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="junction", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}],
                artifacts=[{"path": str(art),
                            "sha256": hashlib.sha256(b"same").hexdigest()}], run_no=1)["receipt"]
            s.review(task_id=task, role="dsh", decision="accept", attempt_no=1,
                     handback_id=receipt["receipt_id"])
            # 把 sub 换成指向外的 junction；字节相同，但实际目标越权
            import shutil
            shutil.rmtree(sub)
            created = subprocess.run(["cmd", "/c", "mklink", "/J", str(sub), str(outside)],
                                     capture_output=True, text=True, encoding="utf-8", errors="replace")
            if created.returncode != 0:
                self.skipTest("junction unavailable")
            with self.assertRaises(DomainError) as ctx:
                s.accept_task(task_id=task)
            self.assertEqual(ctx.exception.code, "artifact_drift")

    def test_mcp_nested_assertion_evidence_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"; config = Path(tmp) / "config"
            (config / "mcp").mkdir(parents=True)
            (config / "mcp" / "kimiwork.json").write_text(json.dumps({
                "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kw",
                "host": "kw-desktop", "workspace": "w", "roots": [str(root.parent)]}),
                encoding="utf-8")
            s = make_service(root)
            s.bind(role="kw", host="kw-desktop", session_id="kw1", account="a", workspace="w",
                   host_version="v", transport="mcp-claim", harness="kimi-work",
                   evidence=evidence_payload("kw1", "kw-desktop"), verified=True, actor="codex")
            task = s.create_task(title="M06", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex"},
                {"participant": "kimi-work", "harness": "kimi-work", "session": "kw"}])["task"]["task_id"]
            ep = {"endpointId": "kimiwork", "sessionKey": "kw", "host": "kw-desktop",
                  "workspace": "w", "hostType": "kimi-work"}
            claim = s.claim_mcp_task(endpoint=ep, task_id=task)
            ev, ev_sha, art, art_sha = files(Path(tmp))
            outside = IMPL / "README.md"
            from trisession.mcp_server import ToolServer
            server = ToolServer(root, config, "kimiwork")
            result = server.call("trisession_submit_result", {
                "taskId": task, "claimReceiptId": claim["claimReceiptId"],
                "summary": "nested root",
                "assertions": [{"name": "a", "passed": True,
                                "evidence": [{"path": str(outside)}]}],
                "evidence": [{"path": str(ev)}], "artifacts": [{"path": str(art)}]})
            self.assertTrue(result["isError"], result)
            self.assertEqual(result["_meta"]["errorCode"], "path_forbidden")


class R5D02Test(unittest.TestCase):
    def test_one_shot_reply_refs_persisted_and_duplicate_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = make_service(Path(tmp) / "state")
            task = s.create_task(title="D02")["task"]["task_id"]
            s.dispatch(task_id=task)
            sent = s.send_message(task_id=task, from_role="codex", to_role="dsh",
                                  kind="question", body="q")
            msg = sent["message"]["msg_id"]
            reply = s.send_message(task_id=task, from_role="dsh", to_role="codex",
                                   kind="answer", body="a",
                                   refs=(ref for ref in [f"reply-to:{msg}"]))
            self.assertEqual(json.loads(reply["message"]["refs"]), [f"reply-to:{msg}"])
            with self.assertRaises(DomainError):
                s.answer_message(task_id=task, msg_id=msg, from_role="dsh", body="again")


if __name__ == "__main__":
    unittest.main(verbosity=2)
