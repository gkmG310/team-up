
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from trisession.adapters import build_registry
from trisession.core import DomainError, Service
from trisession.mcp_server import ToolServer


class IsolatedAttemptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="独立 工作树 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.main = self.root / "main"
        self.stage = self.root / "stage.git"
        self.parent = self.root / "attempts"
        self.old = self.root / "old"
        for p in (self.main, self.parent, self.old):
            p.mkdir()
        self.git(self.main, "init")
        (self.main / "base.txt").write_bytes(b"base\n")
        self.git(self.main, "add", "base.txt")
        self.git(self.main, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-m", "base")
        self.base = self.git(self.main, "rev-parse", "HEAD")
        self.git(self.root, "clone", "--bare", "--no-hardlinks", str(self.main), str(self.stage))
        self.git(self.stage, "remote", "remove", "origin")
        self.state = self.root / "state"
        self.config = self.root / "config"
        self.config.mkdir()
        self.svc = self.restart()
        self.svc.bind(role="dsh", host="dsh-desktop", session_id="synthetic-old-dsh",
                      account="fixture", workspace=str(self.old), host_version="fixture",
                      transport="mcp-claim", harness="dsh", actor="codex", verified=True,
                      evidence={"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                                "host_version": "fixture", "host": "dsh-desktop",
                                "session_id": "synthetic-old-dsh", "verified": True})
        self.task = self.svc.create_task(title="isolated recovery", actor="codex", plan=[
            {"participant": "dsh", "harness": "dsh", "session": "dsh", "task_role": "execute",
             "write_scope": "scope:branch"}])["task"]["task_id"]
        self.endpoint = {"endpointId": "dsh", "sessionKey": "dsh", "host": "dsh-desktop",
                         "hostType": "dsh", "workspace": str(self.old), "roots": [str(self.old)]}
        self.spec = {"expected_attempt": 1, "base": self.base, "staging_repo": str(self.stage),
                     "worktree_parent": str(self.parent), "main_repo": str(self.main)}

    def claim_legacy_a1(self):
        self.a1_claim = self.svc.claim_mcp_task(endpoint=self.endpoint, task_id=self.task)
        self.a1 = self.svc.attempt(self.task, "dsh", 1)

    def git(self, cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.PIPE,
                                       encoding="utf-8").strip()

    def restart(self):
        return Service(self.state, build_registry(self.state / "synthetic", self.config), source="synthetic")

    def dispatch(self, **change):
        return self.svc.dispatch(task_id=self.task, roles=["dsh"], isolated_retry={**self.spec, **change},
                                 actor="codex")

    def submit(self, claim, path):
        return self.svc.submit_mcp_result(endpoint=self.endpoint, task_id=self.task,
                                          claim_receipt_id=claim["claimReceiptId"], summary="done", run_no=2,
                                          assertions=[{"name": "read byte", "passed": True}],
                                          evidence=[{"path": str(path)}], artifacts=[{"path": str(path)}])

    def prepare_manual_worktree(self):
        self.state = self.root / "manual-state"
        self.svc = self.restart()
        stamp = datetime.now(timezone.utc).isoformat()
        self.svc.bind(role="kimiwork", host="kimiwork-desktop", session_id="synthetic-kimiwork",
                      account="fixture", workspace=str(self.old), host_version="fixture",
                      transport="mcp-claim", harness="kimiwork", actor="codex", verified=True,
                      evidence={"method": "fixture", "checked_at": stamp, "host_version": "fixture",
                                "host": "kimiwork-desktop", "session_id": "synthetic-kimiwork",
                                "verified": True})
        task = self.svc.create_task(title="manual worktree fixture", actor="codex", plan=[
            {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork",
             "task_role": "execute", "write_scope": "scope:branch"},
        ])["task"]["task_id"]
        spec = dict(self.spec, expected_attempt=0, manual_wake=True)
        with patch.object(self.svc.adapters, "worktree_idle") as idle, patch.object(
                self.svc.adapters, "deliver") as deliver:
            result = self.svc.dispatch(task_id=task, roles=["kimiwork"],
                                      isolated_retry=spec, actor="codex")
        self.assertTrue(result["ok"], result)
        idle.assert_not_called()
        deliver.assert_not_called()
        self.svc = self.restart()
        branch = self.svc.branch(task, "kimiwork")
        attempt = self.svc.attempt(task, "kimiwork", 1)
        self.assertEqual("1", branch["current_attempt"])
        self.assertEqual("manual_awaiting_claim", attempt["state"])
        self.assertEqual("not_delivered", attempt["write_state"])
        root = Path(attempt["target_workspace"])
        self.assertEqual(self.base, self.git(root, "rev-parse", "HEAD"))
        endpoint = {**self.endpoint, "endpointId": "kimiwork", "sessionKey": "kimiwork",
                    "host": "kimiwork-desktop", "hostType": "kimiwork"}
        return task, endpoint, root

    def test_kimiwork_manual_reservation_has_no_delivery_or_unapproved_claim(self):
        task, endpoint, _ = self.prepare_manual_worktree()
        with self.assertRaises(DomainError):
            self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
        self.assertEqual([], self.svc.store.rows("receipts", task_id=task))

    def manual_proof(self, task):
        with self.svc.store.connect() as conn:
            conn.execute("CREATE TABLE fixture_proof (used INTEGER NOT NULL)")
            conn.execute("INSERT INTO fixture_proof VALUES (0)")

        def consume(conn):
            self.assertEqual("claim_activating", conn.execute(
                "SELECT state FROM attempts WHERE task_id=?", (task,)
            ).fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM receipts WHERE task_id=?", (task,)).fetchone()[0])
            self.assertEqual(1, conn.execute("UPDATE fixture_proof SET used=1 WHERE used=0").rowcount)

        return consume

    def assert_manual_proof_once(self, task):
        with self.svc.store.connect() as conn:
            self.assertEqual(1, conn.execute("SELECT used FROM fixture_proof").fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM receipts WHERE task_id=?", (task,)).fetchone()[0])

    def test_manual_claim_commits_proof_before_acl_and_activates_once(self):
        task, endpoint, root = self.prepare_manual_worktree()
        consume = self.manual_proof(task)
        acl = Mock()

        def activate(path, **_):
            self.assertEqual(root, path)
            self.assertEqual("unknown", self.svc.attempt(task, "kimiwork", 1)["write_state"])
            self.assert_manual_proof_once(task)

        acl.activate.side_effect = activate
        def original_approval_guard(conn):
            self.assertEqual("manual_awaiting_claim", conn.execute(
                "SELECT state FROM attempts WHERE task_id=?", (task,)
            ).fetchone()[0])

        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)), self.svc._with_proof_consumer(
                consume, state_guard=original_approval_guard):
            result = self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
            with self.assertRaises(DomainError):
                self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
        self.assertEqual(str(root), result["workspace"])
        self.assertEqual("claimed", self.svc.attempt(task, "kimiwork", 1)["state"])
        acl.activate.assert_called_once()
        acl.seal.assert_not_called()
        self.assert_manual_proof_once(task)
        self.svc = self.restart()
        generation = self.svc.binding("kimiwork")["generation"]
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)):
            self.assertEqual({"held": 0, "sealed": 0}, self.svc.recover_manual_worktrees())
            self.assertEqual(str(root), self.svc._read_manual_worktree(
                endpoint=endpoint, task_id=task, attempt_no=1,
                receipt_id=result["claimReceiptId"], generation=generation))
            with self.assertRaises(DomainError):
                self.svc._read_manual_worktree(endpoint=endpoint, task_id=task, attempt_no=1,
                                               receipt_id=result["claimReceiptId"], generation="wrong")
        acl.activate.assert_called_once()
        self.assert_manual_proof_once(task)

    def test_manual_recovery_blocks_if_git_advanced_before_handback_was_recorded(self):
        task, endpoint, root = self.prepare_manual_worktree()
        consume = self.manual_proof(task)
        acl = Mock()
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)), self.svc._with_proof_consumer(consume):
            result = self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
        self.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                 "commit", "--allow-empty", "-m", "simulated already-pinned commit")
        self.svc = self.restart()
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)):
            self.assertEqual({"held": 1, "sealed": 1}, self.svc.recover_manual_worktrees())
            with self.assertRaises(DomainError):
                self.svc._read_manual_worktree(endpoint=endpoint, task_id=task, attempt_no=1,
                    receipt_id=result["claimReceiptId"], generation=self.svc.binding("kimiwork")["generation"])
        self.assertEqual("needs_verification", self.svc.attempt(task, "kimiwork", 1)["state"])
        self.assertEqual("unknown", self.svc.attempt(task, "kimiwork", 1)["write_state"])
        acl.activate.assert_called_once()
        acl.seal.assert_called_once()
        self.assert_manual_proof_once(task)

    def test_manual_activation_crash_recovers_same_claim_with_no_path_release(self):
        task, endpoint, _ = self.prepare_manual_worktree()
        consume = self.manual_proof(task)
        acl = Mock()
        class Interruption(BaseException):
            pass

        acl.activate.side_effect = Interruption
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)), self.svc._with_proof_consumer(consume):
            with self.assertRaises(Interruption):
                self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
        self.assert_manual_proof_once(task)
        self.assertEqual("claim_activating", self.svc.attempt(task, "kimiwork", 1)["state"])
        self.svc = self.restart()
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)):
            self.assertEqual({"held": 1, "sealed": 1}, self.svc.recover_manual_worktrees())
            self.assertEqual({"held": 0, "sealed": 0}, self.svc.recover_manual_worktrees())
        self.assertEqual("needs_verification", self.svc.attempt(task, "kimiwork", 1)["state"])
        self.assertEqual("unknown", self.svc.attempt(task, "kimiwork", 1)["write_state"])
        acl.seal.assert_called_once()
        acl.activate.assert_called_once()
        self.assert_manual_proof_once(task)

    def test_manual_claim_identity_drift_preserves_lock_and_does_not_touch_replacement(self):
        task, endpoint, root = self.prepare_manual_worktree()
        consume = self.manual_proof(task)
        root.rename(root.with_name("drifted-manual-root"))
        root.mkdir()
        acl = Mock()
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)), self.svc._with_proof_consumer(consume):
            with self.assertRaises(DomainError) as error:
                self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
        self.assertEqual("manual_claim_workspace_unverified", error.exception.code)
        self.assertEqual([], list(root.iterdir()))
        self.assertEqual([], acl.mock_calls)
        self.assertEqual("unknown", self.svc.attempt(task, "kimiwork", 1)["write_state"])
        self.assertEqual("needs_verification", self.svc.attempt(task, "kimiwork", 1)["state"])
        with self.svc.store.connect() as conn:
            self.assertEqual(0, conn.execute("SELECT used FROM fixture_proof").fetchone()[0])
        self.assertEqual([], self.svc.store.rows("receipts", task_id=task))

    def test_manual_acl_failure_retains_write_lock_when_no_writers_check_fails(self):
        task, endpoint, root = self.prepare_manual_worktree()
        consume = self.manual_proof(task)
        acl = Mock()
        acl.activate.side_effect = PermissionError("fixture interrupted ACL grant")
        acl.seal.side_effect = PermissionError("fixture open writer")
        with patch.object(self.svc, "_worktree_policy", return_value=({}, acl)), self.svc._with_proof_consumer(consume):
            with self.assertRaises(DomainError) as error:
                self.svc.claim_mcp_task(endpoint=endpoint, task_id=task)
        self.assertEqual("manual_claim_activation_unverified", error.exception.code)
        self.assertTrue(self.svc._unconfirmed_write_locks(workspace=str(root)))
        self.assertEqual("needs_verification", self.svc.attempt(task, "kimiwork", 1)["state"])
        acl.seal.assert_called_once()
        self.assert_manual_proof_once(task)

    def test_old_frozen_new_claim_and_fixed_review(self):
        self.claim_legacy_a1()
        self.assertEqual("writing", self.a1["write_state"])
        self.assertFalse(self.svc.dispatch(task_id=self.task, roles=["dsh"], actor="codex")["ok"])
        self.assertTrue(self.dispatch()["ok"])
        self.assertEqual(self.a1, self.svc.attempt(self.task, "dsh", 1))
        with self.assertRaisesRegex(DomainError, "不是当前"):
            self.dispatch()
        claim = self.svc.claim_mcp_task(endpoint=self.endpoint, task_id=self.task)
        self.assertEqual(2, claim["attempt"])
        self.assertTrue(self.svc.claim_mcp_task(endpoint=self.endpoint, task_id=self.task)["duplicate"])
        root = Path(claim["workspace"])
        self.assertEqual(self.parent.resolve(), root.parent.resolve())
        server = ToolServer.__new__(ToolServer)
        server.endpoint = self.endpoint
        server.service = self.svc
        path = root / "result.txt"
        path.write_bytes(b"attempt2\n")
        server._check_roots({"taskId": self.task, "artifacts": [{"path": str(path)}]})
        for bad in (self.old / "bad.txt", self.main / "base.txt", root / ".git"):
            if bad.parent == self.old:
                bad.write_bytes(b"old\n")
            with self.assertRaises(DomainError):
                self.submit(claim, bad)
        with self.assertRaises(DomainError):
            self.submit(self.a1_claim, path)
        result = self.submit(claim, path)
        receipt = result["receipt"]
        self.assertEqual("accepted", receipt["state"])
        pin = json.loads(receipt["refs"])["worktree"]
        self.assertEqual(self.git(self.stage, "rev-parse", pin["branch"]), pin["commit"])
        self.assertEqual(self.git(self.stage, "show", pin["commit"] + ":result.txt"), "attempt2")
        self.assertEqual(self.base, self.git(self.main, "rev-parse", "HEAD"))
        self.svc.review(task_id=self.task, role="dsh", decision="accept", attempt_no=2, handback_id=receipt["receipt_id"],
                        note="bytes match", actor="codex")
        self.git(self.stage, "update-ref", f"refs/heads/{pin['branch']}", self.base, pin["commit"])
        with self.assertRaises(DomainError):
            self.svc.accept_task(task_id=self.task, actor="codex")
        self.git(self.stage, "update-ref", f"refs/heads/{pin['branch']}", pin["commit"], self.base)
        self.assertTrue(self.svc.accept_task(task_id=self.task, actor="codex")["ok"])
        self.assertEqual(self.a1, self.svc.attempt(self.task, "dsh", 1))

    def test_busy_unknown_and_directory_overlap(self):
        self.claim_legacy_a1()
        for status in ("busy", "offline"):
            self.svc.adapters.synthetic("dsh").set_status(status)
            with self.assertRaises(DomainError) as caught:
                self.dispatch()
            self.assertEqual("worktree_session_busy", caught.exception.code)
        self.svc.adapters.synthetic("dsh").set_status("idle")
        nested = self.old / "nested"
        nested.mkdir()
        for root in (self.old, nested):
            with self.assertRaises(DomainError) as caught:
                self.dispatch(worktree_parent=str(root))
            self.assertEqual("worktree_path_overlap", caught.exception.code)
        if os.name == "nt":
            junction = self.root / "junction"
            subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(junction), str(self.old)],
                           check=True, capture_output=True)
            try:
                with self.assertRaises(DomainError):
                    self.dispatch(worktree_parent=str(junction))
            finally:
                junction.rmdir()
        self.assertEqual(1, len(self.svc.store.rows("attempts", task_id=self.task)))
        self.assertEqual(self.a1, self.svc.attempt(self.task, "dsh", 1))

    def test_reservation_restart_and_unknown_never_resends(self):
        self.claim_legacy_a1()
        with patch("trisession.attempt_worktree.create_worktree", side_effect=OSError("fixture crash")):
            with self.assertRaises(DomainError):
                self.dispatch()
        reserved = self.svc.attempt(self.task, "dsh", 2)
        self.assertEqual("worktree_reserved", reserved["state"])
        self.assertEqual("1", self.svc.branch(self.task, "dsh")["current_attempt"])
        self.svc = self.restart()
        with patch.object(self.svc.adapters, "deliver", side_effect=OSError("transport response lost")) as sent:
            with self.assertRaises(DomainError):
                self.dispatch()
        self.assertEqual(1, sent.call_count)
        self.svc = self.restart()
        with patch.object(self.svc.adapters, "deliver") as sent:
            with self.assertRaises(DomainError):
                self.dispatch()
            sent.assert_not_called()
        self.assertEqual(reserved["target_workspace"], self.svc.attempt(self.task, "dsh", 2)["target_workspace"])
        self.assertEqual(self.a1, self.svc.attempt(self.task, "dsh", 1))

    def test_concurrent_requests_grant_one_attempt(self):
        self.claim_legacy_a1()
        barrier = Barrier(2)

        def retry():
            barrier.wait(timeout=15)
            try:
                return self.dispatch()["ok"]
            except DomainError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(lambda _: retry(), range(2)))
        self.assertCountEqual([True, "worktree_retry_stale"], outcomes)
        self.assertEqual(2, len(self.svc.store.rows("attempts", task_id=self.task)))
        self.assertEqual(1, len(list(self.parent.iterdir())))
        self.assertEqual(self.a1, self.svc.attempt(self.task, "dsh", 1))


    def test_fresh_task_a1_and_a2_both_use_independent_worktrees(self):
        self.assertEqual([], self.svc.store.rows("attempts"))
        self.svc.adapters.synthetic("dsh").set_status("busy")
        with self.assertRaises(DomainError) as caught:
            self.dispatch(expected_attempt=0)
        self.assertEqual("worktree_session_busy", caught.exception.code)
        self.assertEqual([], self.svc.store.rows("attempts"))
        self.svc.adapters.synthetic("dsh").set_status("idle")
        self.assertTrue(self.dispatch(expected_attempt=0)["ok"])
        a1 = self.svc.attempt(self.task, "dsh", 1)
        a1_root = Path(a1["target_workspace"])
        self.assertEqual(self.parent.resolve(), a1_root.parent.resolve())
        self.assertEqual("writing", a1["write_state"])
        one = self.svc.claim_mcp_task(endpoint=self.endpoint, task_id=self.task)
        self.assertEqual(a1_root, Path(one["workspace"]))
        self.assertTrue(self.dispatch()["ok"])
        self.assertEqual(a1, self.svc.attempt(self.task, "dsh", 1))
        two = self.svc.claim_mcp_task(endpoint=self.endpoint, task_id=self.task)
        self.assertEqual(2, two["attempt"])
        a2_root = Path(two["workspace"])
        self.assertEqual(self.parent.resolve(), a2_root.parent.resolve())
        self.assertNotEqual(a1_root, a2_root)
        result = a2_root / "result.txt"
        result.write_bytes(b"a2 native file\n")
        with self.assertRaises(DomainError):
            self.submit(one, result)
        handback = self.submit(two, result)["receipt"]
        self.assertEqual("accepted", handback["state"])
        meta = json.loads(handback["refs"])["worktree"]
        self.assertEqual("a2 native file", self.git(self.stage, "show", meta["commit"] + ":result.txt"))
        self.assertEqual([], list(self.old.iterdir()))
        self.assertEqual(a1, self.svc.attempt(self.task, "dsh", 1))
