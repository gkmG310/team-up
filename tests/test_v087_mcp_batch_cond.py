"""Tests for v0.8.7 MCP batch read and conditional / idempotent file writes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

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
        for bad_op in ("", "   ", "x" * 129, " " + "x" * 129 + " ", 123):
            with self.subTest(bad_op=bad_op):
                with self.assertRaises(StoreError) as ctx:
                    self._edit(mode="write", content="x", operation_id=bad_op)
                self.assertEqual(ctx.exception.code, "invalid_operation_id")
                self.assertEqual(ctx.exception.status, 400)

    def test_operation_id_idempotent_replay_no_disk_rewrite(self):
        first = self._edit(mode="replace", target="alpha", replacement="first", operation_id=" op-001 ")
        self.assertTrue(first["ok"])
        self.assertNotIn("idempotentReplay", first)
        self.assertIn("op-001", self.lease.completed_edit_ops)
        path_a = self.root / "a.txt"
        self.assertEqual(path_a.read_text(encoding="utf-8"), "hello first\n")

        # Mutate on disk directly; identical replay with same operation_id must NOT touch disk.
        path_a.write_bytes(b"externally changed\n")
        replay = self._edit(mode="replace", target="alpha", replacement="first", operation_id="op-001")
        self.assertTrue(replay["idempotentReplay"])
        self.assertEqual(replay["contentSha256"], first["contentSha256"])
        self.assertEqual(path_a.read_text(encoding="utf-8"), "externally changed\n")

        # Cached result copy is returned without mutating cached entry on caller mutation.
        replay["path"] = "tampered"
        replay2 = self._edit(mode="replace", target="alpha", replacement="first", operation_id="op-001")
        self.assertEqual(replay2["path"], "a.txt")
        self.assertTrue(replay2["idempotentReplay"])

    def test_operation_id_conflict_on_different_fingerprint(self):
        sha_orig = hashlib.sha256((self.root / "a.txt").read_bytes()).hexdigest()
        self._edit(
            mode="replace", target="alpha", replacement="one",
            expected_hash=sha_orig, operation_id="op-fixed",
        )
        # Different target/replacement/content/path/expected_hash all conflict.
        for kwargs in (
            {"mode": "replace", "target": "one", "replacement": "two"},
            {"mode": "replace", "target": "alpha", "replacement": "two"},
            {"mode": "write", "content": "hello one\n"},
            {"mode": "replace", "target": "alpha", "replacement": "one", "expected_hash": "0" * 64},
        ):
            with self.subTest(kwargs=kwargs):
                args = {"path": "a.txt", **kwargs}
                with self.assertRaises(StoreError) as ctx:
                    self._edit(**args, operation_id="op-fixed")
                self.assertEqual(ctx.exception.code, "operation_id_conflict")
                self.assertEqual(ctx.exception.status, 409)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "hello one\n")

        # Same request canonicalized (rel ./, expected_hash upper/lower) replays cleanly.
        replay = self._edit(
            path="./a.txt", mode="replace", target="alpha", replacement="one",
            expected_hash=sha_orig.upper(), operation_id=" op-fixed ",
        )
        self.assertTrue(replay["idempotentReplay"])
        self.assertEqual(replay["contentSha256"], hashlib.sha256(b"hello one\n").hexdigest())

        # Stripped length boundary: 128 chars after strip accepted.
        self._edit(mode="write", content="ok\n", operation_id=" " + "k" * 128 + " ")
        self.assertIn("k" * 128, self.lease.completed_edit_ops)

    def test_operation_id_replay_after_lease_cancel_or_drain_checks(self):
        self._edit(mode="write", content="v1\n", operation_id="op-guard")

        # First query (pre-lock lease check) reports active; second query (under submit_lock) reports cancelled.
        cancel_seq = iter((False, True))
        with mock.patch.object(self.mgr, "_query_dispatch_cancelled", side_effect=lambda _did: next(cancel_seq, True)):
            with self.assertRaises(StoreError) as ctx_cancel:
                self._edit(mode="write", content="v1\n", operation_id="op-guard")
        self.assertEqual(ctx_cancel.exception.code, "dispatch_cancelled")
        self.assertEqual(ctx_cancel.exception.status, 409)

        with mock.patch.object(self.mgr, "_guard_not_drain_held", side_effect=StoreError(
            "orphan_process_drain_unverified", "drain held", status=409,
        )):
            with self.assertRaises(StoreError) as ctx_drain:
                self._edit(mode="write", content="v1\n", operation_id="op-guard")
        self.assertEqual(ctx_drain.exception.code, "orphan_process_drain_unverified")
        self.assertEqual(ctx_drain.exception.status, 409)

        self.lease.lease_expires_at = time.time() - 5
        with mock.patch.object(self.mgr, "_settle_expired", return_value=None):
            with self.assertRaises(StoreError) as ctx_exp:
                self._edit(mode="write", content="v1\n", operation_id="op-guard")
        self.assertEqual(ctx_exp.exception.code, "mcp_lease_expired")
        self.assertEqual(ctx_exp.exception.status, 409)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "v1\n")

    def test_completed_edit_ops_bounded_256(self):
        for i in range(260):
            self._edit(mode="write", content=f"v{i}\n", operation_id=f"op-{i:04d}")
        self.assertEqual(len(self.lease.completed_edit_ops), 256)
        self.assertNotIn("op-0000", self.lease.completed_edit_ops)
        self.assertNotIn("op-0003", self.lease.completed_edit_ops)
        self.assertIn("op-0004", self.lease.completed_edit_ops)
        self.assertIn("op-0259", self.lease.completed_edit_ops)

    def test_expected_hash_size_limit_before_hash_read(self):
        huge = self.root / "huge.txt"
        with open(huge, "wb") as fh:
            fh.truncate(2 * 1024 * 1024 + 1)
        for mode, extra in (
            ("write", {"content": "small\n"}),
            ("replace", {"target": "a", "replacement": "b"}),
        ):
            with self.subTest(mode=mode):
                real_read = Path.read_bytes
                read_targets = []

                def tracking_read(p):
                    if p == huge:
                        read_targets.append(p)
                    return real_read(p)

                with mock.patch.object(Path, "read_bytes", tracking_read):
                    with self.assertRaises(StoreError) as ctx:
                        self._edit(path="huge.txt", mode=mode, expected_hash="0" * 64, **extra)
                self.assertEqual(ctx.exception.code, "file_too_large")
                self.assertEqual(ctx.exception.status, 413)
                self.assertEqual(read_targets, [])

    def test_replace_uses_single_read_for_hash_and_edit(self):
        orig = (self.root / "a.txt").read_bytes()
        orig_sha = hashlib.sha256(orig).hexdigest()
        real_read = Path.read_bytes
        calls = []

        def mutating_read(p):
            data = real_read(p)
            if Path(p) == self.root / "a.txt":
                calls.append(p)
                Path(p).write_bytes(b"external writer won race\n")
            return data

        with mock.patch.object(Path, "read_bytes", mutating_read):
            res = self._edit(mode="replace", target="alpha", replacement="ONE_SHOT", expected_hash=orig_sha)
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"hello ONE_SHOT\n")

    def test_absent_atomic_exclusive_create_race_and_cleanup(self):
        target = self.root / "race" / "new.txt"
        real_link = os.link
        linked = []

        def racing_link(src, dst, *args, **kwargs):
            linked.append(dst)
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(b"racer won\n")
            return real_link(src, dst, *args, **kwargs)

        with mock.patch("teamupd.mcp_bridge.os.link", side_effect=racing_link):
            with self.assertRaises(StoreError) as ctx:
                self._edit(path="race/new.txt", mode="write", content="mine\n", expected_hash="absent")
        self.assertEqual(ctx.exception.code, "file_hash_mismatch")
        self.assertEqual(ctx.exception.status, 409)
        self.assertTrue(linked)
        self.assertEqual(target.read_bytes(), b"racer won\n")
        leftover = list((self.root / "race").glob(".teamup-edit-*"))
        self.assertEqual(leftover, [])

    def test_batch_read_validates_lease_upfront(self):
        with self.assertRaises(StoreError) as ctx_missing:
            self.mgr.read_workspace_files_batch("no-such-dispatch", role="kimiwork", items=[{"path": ".env"}])
        self.assertEqual(ctx_missing.exception.status, 404)

        with self.assertRaises(StoreError) as ctx_role:
            self.mgr.read_workspace_files_batch(self.did, role="geminiweb", items=[{"path": ".env"}])
        self.assertEqual(ctx_role.exception.status, 403)
        self.assertEqual(ctx_role.exception.code, "mcp_role_mismatch")

        self.lease.submitting = True
        try:
            with self.assertRaises(StoreError) as ctx_busy:
                self.mgr.read_workspace_files_batch(self.did, role="kimiwork", items=[{"path": "a.txt"}])
            self.assertEqual(ctx_busy.exception.status, 409)
        finally:
            self.lease.submitting = False

        self.lease.lease_expires_at = time.time() - 1
        with mock.patch.object(self.mgr, "_settle_expired", return_value=None):
            with self.assertRaises(StoreError) as ctx_exp:
                self.mgr.read_workspace_files_batch(self.did, role="kimiwork", items=[{"path": "a.txt"}])
        self.assertEqual(ctx_exp.exception.status, 409)

    def test_batch_read_preserves_first_policy_error(self):
        res = self.mgr.read_workspace_files_batch(
            self.did,
            role="kimiwork",
            items=[
                {"path": "a.txt"},
                {"path": "bin.dat"},
                {"path": "b.txt"},
                {"path": ".env"},
            ],
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["items"][0]["ok"])
        self.assertTrue(res["items"][2]["ok"])
        self.assertEqual(res["items"][1]["error"], "binary_file_denied")
        self.assertEqual(res["items"][3]["error"], "sensitive_path_denied")
        self.assertEqual(self.lease.last_remote_policy_error, "binary_file_denied")

    def test_remote_batch_items_strict_validation(self):
        fake = _FakeRemoteClient()
        dispatcher = RemoteMcpDispatcher(role="geminiweb", client=fake)
        before = len(fake.batch_calls)
        bad_batches = [
            [{"path": "a.txt", "extra": 1}],
            [{"path": "a.txt", "startLine": 2}],
            [{"path": ""}],
            [{"path": "   "}],
            [{"path": 123}],
            [{"path": "a" * 513}],
            [{"path": "a.txt", "start_line": 0}],
            [{"path": "a.txt", "start_line": True}],
            [{"path": "a.txt", "start_line": "1"}],
            [{"path": "a.txt", "end_line": 0}],
            [{"path": "a.txt", "end_line": 1.5}],
            [{"path": "a.txt", "end_line": (1 << 63)}],
            [{"path": "a.txt", "start_line": (1 << 63)}],
        ]
        for items in bad_batches:
            with self.subTest(items=items):
                with self.assertRaises(InvalidParams):
                    dispatcher._invoke_tool("teamup_read_files_batch", {
                        "dispatch_id": "d-1",
                        "items": items,
                    })
        self.assertEqual(len(fake.batch_calls), before)

        out = dispatcher._invoke_tool("teamup_read_files_batch", {
            "dispatch_id": "d-1",
            "items": [{"path": "  a.txt  "}, {"path": "b.txt", "start_line": 3, "end_line": (1 << 63) - 1}],
        })
        self.assertTrue(out["ok"])
        sent = fake.batch_calls[-1]["items"]
        self.assertEqual(sent[0], {"path": "a.txt", "start_line": 1, "end_line": 400})
        self.assertEqual(sent[1], {"path": "b.txt", "start_line": 3, "end_line": (1 << 63) - 1})

    def test_remote_tool_definitions_and_dispatcher_contract(self):
        tools = {t["name"]: t for t in remote_tool_definitions("geminiweb")}
        self.assertIn("teamup_read_files_batch", tools)
        batch_schema = tools["teamup_read_files_batch"]["inputSchema"]
        self.assertEqual(batch_schema["properties"]["items"]["minItems"], 1)
        self.assertEqual(batch_schema["properties"]["items"]["maxItems"], 16)
        self.assertFalse(batch_schema["properties"]["items"]["items"]["additionalProperties"])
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
