"""Unit tests for Antigravity targeted wake reservation and MCP server per-call proof admission."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from setup_case import BINDINGS, binding_payload, endpoint_payload, write_endpoint
from trisession.adapters import build_registry
from trisession.antigravity_wakes import dispatch_wake, recover
from trisession.core import Service
from trisession.mcp_server import EndpointError, ToolServer


def _issue_proof(db_path: Path, conv_digest: str, tool_name: str, arguments: dict,
                 *, ttl: float = 60.0) -> str:
    canon = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    args_sha = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    now = time.time()
    nonce = uuid.uuid4().hex
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS proofs ("
            "nonce TEXT PRIMARY KEY, conv_digest TEXT NOT NULL, tool_name TEXT NOT NULL, "
            "args_sha TEXT NOT NULL, issued_at REAL NOT NULL, expires_at REAL NOT NULL, "
            "used INTEGER NOT NULL DEFAULT 0, used_at REAL)"
        )
        conn.execute(
            "INSERT INTO proofs(nonce, conv_digest, tool_name, args_sha, issued_at, expires_at, used) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (nonce, conv_digest, tool_name, args_sha, now, now + ttl),
        )
    finally:
        conn.close()
    return nonce


class AntigravityWakeTests(unittest.TestCase):
    def test_concurrent_dedup_conflict_and_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "wakes.db"
            calls: list[tuple[str, str, str]] = []
            lock = threading.Lock()
            barrier = threading.Barrier(2)

            def fake_sender(target: str, title: str, content: str) -> tuple[int, str]:
                with lock:
                    calls.append((target, title, content))
                return 0, "ok"

            def worker() -> dict:
                barrier.wait()
                return dispatch_wake(
                    db, "agw-001", "conv-target-1", "hello wake", sender=fake_sender,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                r1, r2 = list(pool.map(lambda _: worker(), range(2)))
            self.assertEqual(len(calls), 1)
            self.assertEqual({r1["status"], r2["status"]}, {"sent", "replayed_original_receipt"})

            # Legal retry replays original receipt without re-sending
            r3 = dispatch_wake(db, "agw-001", "conv-target-1", "hello wake", sender=fake_sender)
            self.assertEqual(r3["status"], "replayed_original_receipt")
            self.assertEqual(len(calls), 1)

            # Same delivery_id with changed target or content -> conflict, 0 new sends
            c1 = dispatch_wake(db, "agw-001", "conv-other", "hello wake", sender=fake_sender)
            c2 = dispatch_wake(db, "agw-001", "conv-target-1", "tampered", sender=fake_sender)
            self.assertEqual(c1["status"], "conflict")
            self.assertEqual(c2["status"], "conflict")
            self.assertEqual(len(calls), 1)

            # Read-only recovery after dropped response
            rec = recover(db, "agw-001")
            self.assertEqual(rec["status"], "recovered")
            self.assertEqual(rec["record"]["send_count"], 1)
            self.assertEqual(len(calls), 1)


class AntigravityProofGateTests(unittest.TestCase):
    def _setup_env(self, tmp: Path) -> tuple[Service, ToolServer, str, Path]:
        root = tmp / "state"
        config = tmp / "config"
        proof_db = tmp / "proofs.db"
        svc = Service(root, build_registry(root, config, mode="synthetic"), source="synthetic")
        plan = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "plan-seven.example.json").read_text(encoding="utf-8"))
        for entry in plan["participants"]:
            role = entry["participant"]
            h, s, hn, t = BINDINGS[role]
            svc.bind(**binding_payload(role, h, s, hn, t))
            if role != "codex":
                write_endpoint(config, endpoint_payload(role, role, h, s, tmp))
        task_id = svc.create_task(title=plan["title"], scope=plan["scope"], plan=plan["participants"])["task"]["task_id"]
        server = ToolServer(
            root, config, "antigravity", source="synthetic", mode="synthetic",
            proof_db=proof_db, expected_conv_digest="bf3974950cd0",
        )
        return svc, server, task_id, proof_db

    def test_incomplete_proof_config_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            with self.assertRaises(EndpointError) as ctx:
                ToolServer(root, config, "antigravity", proof_db=Path(tmp) / "p.db")
            self.assertEqual(ctx.exception.code, "proof_config_incomplete")

    def test_denials_produce_zero_attempts_and_valid_proof_admits_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, server, task_id, proof_db = self._setup_env(Path(tmp))
            args = {"taskId": task_id}

            # 1. Missing proof DB -> denied, 0 attempts
            res_missing = server.call("trisession_claim_task", args)
            self.assertTrue(res_missing.get("isError"))
            self.assertEqual(res_missing["_meta"]["errorCode"], "proof_denied")

            # 2. Wrong session digest -> denied
            _issue_proof(proof_db, "33c61c629292", "trisession_claim_task", args)
            res_wrong = server.call("trisession_claim_task", args)
            self.assertTrue(res_wrong.get("isError"))
            self.assertEqual(res_wrong["_meta"]["errorCode"], "proof_denied")

            # 3. Expired proof -> denied
            _issue_proof(proof_db, "bf3974950cd0", "trisession_claim_task", args, ttl=-5.0)
            res_expired = server.call("trisession_claim_task", args)
            self.assertTrue(res_expired.get("isError"))

            # 4. Tool/args mismatch -> denied
            _issue_proof(proof_db, "bf3974950cd0", "trisession_list_tasks", args)
            res_swap = server.call("trisession_claim_task", args)
            self.assertTrue(res_swap.get("isError"))

            # Verify 0 attempts written so far
            branch = [b for b in svc.board(task_id)["branches"] if b["role"] == "antigravity"][0]
            self.assertEqual(branch.get("attempt") or 0, 0)

            # 5. Valid single-use proof -> admitted, attempt == 1
            _issue_proof(proof_db, "bf3974950cd0", "trisession_claim_task", args)
            res_ok = server.call("trisession_claim_task", args)
            self.assertFalse(res_ok.get("isError", False))
            self.assertEqual(res_ok["structuredContent"]["attempt"], 1)

            # 6. Reusing the already-consumed proof without a new hook proof -> denied
            res_reuse = server.call("trisession_claim_task", args)
            self.assertTrue(res_reuse.get("isError"))
            self.assertEqual(res_reuse["_meta"]["errorCode"], "proof_denied")


if __name__ == "__main__":
    unittest.main()
