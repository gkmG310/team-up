"""Tests for v0.8.7 MCP batch read and conditional / idempotent file writes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd.mcp_bridge import McpLease, McpLeaseManager
from teamupd.mcp_remote import RemoteMcpDispatcher, remote_tool_definitions
from teamupd.mcp_worker import (
    ROUTE_FS_EDIT,
    ROUTE_FS_READ_BATCH,
    InvalidParams,
    TeamUpSessionClient,
)
from teamupd.store import StoreError


class _FakeStore:
    def is_dispatch_cancelled(self, dispatch_id):
        return False

    def is_dispatch_drain_held(self, dispatch_id):
        return False


class _FakeRemoteClient:
    _session = None

    def __init__(self):
        self.batch_calls = []
        self.edit_calls = []

    def read_files_batch(self, *, dispatch_id, items):
        self.batch_calls.append({"dispatch_id": dispatch_id, "items": items})
        return {"ok": True, "count": len(items), "truncated": False, "items": []}

    def edit_file(self, **kwargs):
        self.edit_calls.append(kwargs)
        return {"ok": True, "echo": kwargs}


class _RecordingClient(TeamUpSessionClient):
    def __init__(self):
        super().__init__(role="kimiwork")
        self.requests = []

    def call(self, method, path, *, data=None, timeout=None, _retried=False):
        self.requests.append((method, path, data))
        return {"ok": True}


class TestBatchReadAndConditionalWrite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_ctx.name)
        self.root = self.tmp / "ws"
        self.root.mkdir()
        (self.root / "a.txt").write_bytes(b"hello alpha\n")
        (self.root / "b.txt").write_bytes(b"hello beta\n")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "c.txt").write_bytes(b"gamma line 1\ngamma line 2\n")
        (self.root / ".env").write_bytes(b"API_TOKEN=do_not_read_me_1234567890\n")
        (self.root / "bin.dat").write_bytes(b"abc\x00def")
        (self.tmp / "outside.txt").write_bytes(b"outside\n")

        self.mgr = McpLeaseManager(
            _FakeStore(),
            SimpleNamespace(),
            SimpleNamespace(),
            None,
            self.tmp / "data",
            sandbox_mode=False,
        )
        self.did = "disp-v087-test-1"
        self.lease = McpLease(
            dispatch_id=self.did,
            role="kimiwork",
            card_id="card-1",
            task_ref="TASK-V087",
            worktree_path=str(self.root),
            artifact_type="code",
            created_at=time.time(),
            lease_expires_at=time.time() + 3600,
            job={"paths": ["*"], "project": {"workspace_path": str(self.root)}},
        )
        self.mgr._leases[self.did] = self.lease

    def tearDown(self) -> None:
        self._tmp_ctx.cleanup()

    def _edit(self, **kwargs):
        kwargs.setdefault("path", "a.txt")
        return self.mgr.edit_workspace_file(self.did, role="kimiwork", **kwargs)

    def test_read_returns_content_sha256_and_existing_fields(self):
        res = self.mgr.read_workspace_file(self.did, role="kimiwork", path="a.txt")
        self.assertTrue(res["ok"])
        self.assertEqual(res["content"], "hello alpha\n")
        self.assertEqual(res["path"], "a.txt")
        self.assertIn("totalLines", res)
        self.assertEqual(res["contentSha256"], hashlib.sha256(b"hello alpha\n").hexdigest())
        self.assertRegex(res["contentSha256"], r"^[0-9a-f]{64}$")

    def test_batch_read_multiple_and_line_range(self):
        res = self.mgr.read_workspace_files_batch(
            self.did,
            role="kimiwork",
            items=[
                {"path": "a.txt"},
                {"path": "sub/c.txt", "start_line": 2, "end_line": 2},
                {"path": "b.txt", "startLine": 1, "endLine": 1},
            ],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 3)
        self.assertFalse(res["truncated"])
        self.assertEqual(len(res["items"]), 3)
        self.assertTrue(all(it["ok"] for it in res["items"]))
        self.assertEqual(res["items"][1]["content"], "gamma line 2\n")
        self.assertEqual(
            res["items"][1]["contentSha256"],
            hashlib.sha256(Path(self.root / "sub" / "c.txt").read_bytes()).hexdigest(),
        )

    def test_batch_read_invalid_items_rejected(self):
        for bad in (None, "a.txt", [], [{"path": "a.txt"}] * 17, ["a.txt"], [1, 2], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(StoreError) as ctx:
                    self.mgr.read_workspace_files_batch(self.did, role="kimiwork", items=bad)
                self.assertEqual(ctx.exception.code, "invalid_batch_items")
                self.assertEqual(ctx.exception.status, 400)

    def test_batch_read_error_isolation_and_security_guards(self):
        res = self.mgr.read_workspace_files_batch(
            self.did,
            role="kimiwork",
            items=[
                {"path": "a.txt"},
                {"path": "missing.txt"},
                {"path": ".env"},
                {"path": "../outside.txt"},
                {"path": str(self.tmp / "outside.txt")},
                {"path": "bin.dat"},
                {"path": "sub"},
                {"path": "b.txt"},
            ],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 8)
        self.assertFalse(res["truncated"])
        items = res["items"]
        self.assertTrue(items[0]["ok"])
        self.assertTrue(items[-1]["ok"])
        expected_errors = {
            1: "file_not_found",
            2: "sensitive_path_denied",
            3: "invalid_workspace_path",
            4: "invalid_workspace_path",
            5: "binary_file_denied",
        }
        for idx, code in expected_errors.items():
            self.assertFalse(items[idx]["ok"])
            self.assertEqual(items[idx]["error"], code)
            self.assertIsInstance(items[idx]["message"], str)
            self.assertEqual(items[idx]["path"], [
                "missing.txt", ".env", "../outside.txt",
                str(self.tmp / "outside.txt"), "bin.dat",
            ][idx - 1])
        self.assertFalse(items[6]["ok"])
        self.assertIn("error", items[6])
        self.assertNotIn("do_not_read_me", json.dumps(res))

    def test_batch_read_budget_truncation(self):
        for i in range(5):
            (self.root / f"big{i}.txt").write_bytes(b"x" * (40 * 1024) + b"\n")
        items = [{"path": f"big{i}.txt"} for i in range(5)]
        res = self.mgr.read_workspace_files_batch(self.did, role="kimiwork", items=items)
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 5)
        self.assertTrue(res["truncated"])
        self.assertTrue(res["items"][0]["ok"])
        self.assertTrue(res["items"][1]["ok"])
        self.assertTrue(res["items"][2]["ok"])
        failed = [it for it in res["items"] if not it["ok"]]
        self.assertEqual(len(failed), 2)
        for it in failed:
            self.assertEqual(it["error"], "batch_budget_exceeded")
            self.assertIn("path", it)
            self.assertIn("message", it)
        total_bytes = sum(len(it.get("content", "").encode("utf-8")) for it in res["items"])
        self.assertLessEqual(total_bytes, 128 * 1024)

    def test_expected_hash_matching_conflict_and_absent(self):
        orig_bytes = (self.root / "a.txt").read_bytes()
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()

        ok_res = self._edit(mode="replace", target="alpha", replacement="ALPHA", expected_hash=orig_sha.upper())
        self.assertTrue(ok_res["ok"])
        new_bytes = b"hello ALPHA\n"
        self.assertEqual(ok_res["contentSha256"], hashlib.sha256(new_bytes).hexdigest())
        self.assertEqual((self.root / "a.txt").read_bytes(), new_bytes)

        with self.assertRaises(StoreError) as ctx_conflict:
            self._edit(mode="write", content="bad\n", expected_hash=orig_sha)
        self.assertEqual(ctx_conflict.exception.code, "file_hash_mismatch")
        self.assertEqual(ctx_conflict.exception.status, 409)
        self.assertEqual(ctx_conflict.exception.details["expectedHash"], orig_sha.lower())
        self.assertEqual(
            ctx_conflict.exception.details["actualHash"],
            hashlib.sha256(new_bytes).hexdigest(),
        )
        self.assertEqual((self.root / "a.txt").read_bytes(), new_bytes)

        ok_absent = self._edit(
            path="new_dir/created.txt", mode="write", content="fresh\n", expected_hash="absent",
        )
        self.assertTrue(ok_absent["ok"])
        self.assertTrue((self.root / "new_dir" / "created.txt").is_file())

        with self.assertRaises(StoreError) as ctx_absent:
            self._edit(path="new_dir/created.txt", mode="write", content="overwrite\n", expected_hash="absent")
        self.assertEqual(ctx_absent.exception.code, "file_hash_mismatch")
        self.assertEqual(ctx_absent.exception.status, 409)
        self.assertEqual((self.root / "new_dir" / "created.txt").read_text(encoding="utf-8"), "fresh\n")

        with self.assertRaises(StoreError) as ctx_missing:
            self._edit(path="never_exists.txt", mode="write", content="x\n", expected_hash=orig_sha)
        self.assertEqual(ctx_missing.exception.code, "file_hash_mismatch")
        self.assertEqual(ctx_missing.exception.status, 409)
        self.assertFalse((self.root / "never_exists.txt").exists())

    def test_expected_hash_and_operation_id_validation(self):
        for bad_hash in ("short", "g" * 64, "ABSENT", 123, ""):
            with self.assertRaises(StoreError) as ctx:
                self._edit(mode="write", content="x", expected_hash=bad_hash)
            self.assertEqual(ctx.exception.code, "invalid_expected_hash")
            self.assertEqual(ctx.exception.status, 400)
        for bad_op in ("", "   ", "x" * 129, 123):
            with self.assertRaises(StoreError) as ctx:
                self._edit(mode="write", content="x", operation_id=bad_op)
            self.assertEqual(ctx.exception.code, "invalid_operation_id")
            self.assertEqual(ctx.exception.status, 400)

    def test_operation_id_idempotent_replay_no_disk_rewrite(self):
        first = self._edit(mode="replace", target="alpha", replacement="first", operation_id="op-001")
        self.assertTrue(first["ok"])
        self.assertNotIn("idempotentReplay", first)
        path_a = self.root / "a.txt"
        self.assertEqual(path_a.read_text(encoding="utf-8"), "hello first\n")

        # Mutate on disk directly; replay with the same operation_id must NOT touch disk.
        path_a.write_bytes(b"externally changed\n")
        replay = self._edit(mode="replace", target="first", replacement="second", operation_id="op-001")
        self.assertTrue(replay["idempotentReplay"])
        self.assertEqual(replay["contentSha256"], first["contentSha256"])
        self.assertEqual(path_a.read_text(encoding="utf-8"), "externally changed\n")

        # Cached result copy is returned without mutating cached entry on caller mutation.
        replay["path"] = "tampered"
        replay2 = self._edit(mode="replace", target="first", replacement="third", operation_id="op-001")
        self.assertEqual(replay2["path"], "a.txt")
        self.assertTrue(replay2["idempotentReplay"])

    def test_completed_edit_ops_bounded_256(self):
        for i in range(260):
            self._edit(mode="write", content=f"v{i}\n", operation_id=f"op-{i:04d}")
        self.assertEqual(len(self.lease.completed_edit_ops), 256)
        self.assertNotIn("op-0000", self.lease.completed_edit_ops)
        self.assertNotIn("op-0003", self.lease.completed_edit_ops)
        self.assertIn("op-0004", self.lease.completed_edit_ops)
        self.assertIn("op-0259", self.lease.completed_edit_ops)

    def test_remote_tool_definitions_and_dispatcher_contract(self):
        tools = {t["name"]: t for t in remote_tool_definitions("geminiweb")}
        self.assertIn("teamup_read_files_batch", tools)
        batch_schema = tools["teamup_read_files_batch"]["inputSchema"]
        self.assertEqual(batch_schema["properties"]["items"]["minItems"], 1)
        self.assertEqual(batch_schema["properties"]["items"]["maxItems"], 16)
        self.assertIn("dispatch_id", batch_schema["required"])
        self.assertIn("items", batch_schema["required"])
        edit_schema = tools["teamup_edit_file"]["inputSchema"]
        self.assertIn("expected_hash", edit_schema["properties"])
        self.assertIn("operation_id", edit_schema["properties"])
        self.assertNotIn("expected_hash", edit_schema["required"])
        self.assertNotIn("operation_id", edit_schema["required"])

        fake = _FakeRemoteClient()
        dispatcher = RemoteMcpDispatcher(role="geminiweb", client=fake)
        out = dispatcher._invoke_tool("teamup_read_files_batch", {
            "dispatch_id": "d-1",
            "items": [{"path": "a.txt"}, {"path": "b.txt", "start_line": 2}],
        })
        self.assertTrue(out["ok"])
        self.assertEqual(fake.batch_calls[0]["dispatch_id"], "d-1")
        self.assertEqual(len(fake.batch_calls[0]["items"]), 2)

        edit_out = dispatcher._invoke_tool("teamup_edit_file", {
            "dispatch_id": "d-1",
            "path": "src/a.py",
            "mode": "write",
            "content": "print(1)\n",
            "expected_hash": "absent",
            "operation_id": "op-xyz",
        })
        self.assertTrue(edit_out["ok"])
        self.assertEqual(fake.edit_calls[-1]["expected_hash"], "absent")
        self.assertEqual(fake.edit_calls[-1]["operation_id"], "op-xyz")

        # JSON-RPC tools/call path (covers REMOTE_TOOL_NAMES whitelist).
        st, resp = dispatcher.handle_message({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "teamup_read_files_batch",
                "arguments": {"dispatch_id": "d-1", "items": [{"path": "a.txt"}]},
            },
        })
        self.assertEqual(st, 200)
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(len(fake.batch_calls), 2)

        st, resp = dispatcher.handle_message({
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "teamup_edit_file",
                "arguments": {
                    "dispatch_id": "d-1",
                    "path": "src/a.py",
                    "mode": "replace",
                    "target": "a",
                    "replacement": "b",
                    "expected_hash": "A" * 64,
                    "operation_id": "op-rpc",
                },
            },
        })
        self.assertEqual(st, 200)
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(fake.edit_calls[-1]["expected_hash"], "A" * 64)
        self.assertEqual(fake.edit_calls[-1]["operation_id"], "op-rpc")

        # Invalid parameters rejected with InvalidParams / JSON-RPC -32602.
        for bad_args in (
            {"dispatch_id": "d-1", "items": []},
            {"dispatch_id": "d-1", "items": [{"path": "a"}] * 17},
            {"dispatch_id": "d-1", "items": ["a.txt"]},
            {"dispatch_id": "d-1", "items": [{}]},
        ):
            with self.assertRaises(InvalidParams):
                dispatcher._invoke_tool("teamup_read_files_batch", bad_args)

        for bad_edit in (
            {"expected_hash": "bad"},
            {"expected_hash": "ABSENT"},
            {"operation_id": ""},
            {"operation_id": "x" * 129},
        ):
            args = {
                "dispatch_id": "d-1",
                "path": "src/a.py",
                "mode": "write",
                "content": "x",
                **bad_edit,
            }
            with self.assertRaises(InvalidParams):
                dispatcher._invoke_tool("teamup_edit_file", args)
        st, resp = dispatcher.handle_message({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "teamup_edit_file",
                "arguments": {
                    "dispatch_id": "d-1",
                    "path": "a.txt",
                    "mode": "write",
                    "content": "x",
                    "expected_hash": "nope",
                },
            },
        })
        self.assertEqual(st, 200)
        self.assertEqual(resp["error"]["code"], -32602)

    def test_session_client_routes_and_passthrough(self):
        client = _RecordingClient()
        items = [{"path": "a.txt"}]
        client.read_files_batch(dispatch_id="d-9", items=items)
        method, path, data = client.requests[-1]
        self.assertEqual((method, path), ("POST", ROUTE_FS_READ_BATCH))
        self.assertEqual(data["items"], items)
        self.assertEqual(data["dispatchId"], "d-9")

        client.edit_file(dispatch_id="d-9", path="a.txt", mode="write", content="hi")
        _, _, edit_data = client.requests[-1]
        self.assertEqual(client.requests[-1][1], ROUTE_FS_EDIT)
        self.assertNotIn("expectedHash", edit_data)
        self.assertNotIn("operationId", edit_data)

        client.edit_file(
            dispatch_id="d-9",
            path="a.txt",
            mode="write",
            content="hi",
            expected_hash="absent",
            operation_id="op-1",
        )
        _, _, edit_data2 = client.requests[-1]
        self.assertEqual(edit_data2["expectedHash"], "absent")
        self.assertEqual(edit_data2["operationId"], "op-1")


if __name__ == "__main__":
    unittest.main()
