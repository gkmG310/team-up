"""Exercise the public sealed diff with a disposable ledger and Git worktree."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from trisession.admin_auth import AdminTokenContext
from trisession.attempt_worktree import _git_binary, create_worktree, pin_worktree
from trisession.core import Service, digest
from trisession.shared_diff import (
    MAX_DIFF_BYTES, MAX_FILES, project_git_diff, validate_diff_rows, validate_unified_diff,
)
from trisession.snapshot import _public_ref


class SharedDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.staging = self.root / "staging.git"
        self.parent = self.root / "attempts"
        self.parent.mkdir()
        self.workspace = self.parent / ("1" * 32)
        self.task_id = "T-20261130-004100-abcdef"
        self.branch = f"teamup/{self.task_id}/antigravity/a1"
        self.known = "window/kimi_vendor/workbench.js"
        self.git(self.root, "init", "-q", str(self.source))
        self.git(self.root, "init", "--bare", "-q", str(self.staging))
        (self.source / self.known).parent.mkdir(parents=True)
        (self.source / self.known).write_bytes(b"const before = 'instance-only-secret';\n")
        self.git(self.source, "add", ".")
        self.git(self.source, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "commit", "-qm", "base")
        self.base = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "push", "-q", str(self.staging), "HEAD:refs/heads/baseline")
        create_worktree(self.staging, self.workspace, self.branch, self.base)

    @staticmethod
    def git(cwd, *args):
        return subprocess.run([_git_binary(), *args], cwd=cwd, capture_output=True, check=True
                              ).stdout.decode("ascii").strip()

    def pin(self):
        return pin_worktree(self.staging, self.workspace, self.branch, self.base)

    def test_diff_redacts_lines_paths_binary_and_broker_receipt(self):
        (self.workspace / self.known).write_bytes(b"const after = 'literal-sensitive-value';\nreturn;\n")
        (self.workspace / "sensitive-filename.py").write_bytes(b"api_key = 'new-secret-without-prefix'")
        (self.workspace / "secrets.pem").write_bytes(b"-----BEGIN " b"PRIVATE KEY-----\n")
        (self.workspace / ("teamup-headless-" + "a" * 20 + ".json")).write_bytes(b"broker-secret")
        (self.workspace / "images.js").write_bytes(b"\x00\x01arbitrary-binary")
        (self.workspace / "oversized.js").write_bytes(b"no-disclosure " * 2000)
        files, truncated = project_git_diff(self.staging, self.base, self.pin())
        self.assertTrue(truncated)
        self.assertEqual(len(files), 5)
        known = next(item for item in files if item["path"] == self.known)
        self.assertEqual(known["status"], "modified")
        self.assertEqual(known["content"], "redacted")
        self.assertIn("@@ -1 +1,2 @@\n-[redacted]\n+[redacted]\n+return;", known["diff"])
        self.assertEqual(known["rows"], [
            {"oldNumber": 1, "newNumber": 1, "oldText": "[redacted]", "newText": "[redacted]"},
            {"oldNumber": None, "newNumber": 2, "oldText": None, "newText": "return;"},
        ])
        self.assertTrue(all(validate_diff_rows(item["rows"]) for item in files))
        self.assertTrue(all(item["path"].startswith("FILE-") for item in files if item is not known))
        public = json.dumps(files)
        for value in ("instance-only-secret", "literal-sensitive-value", "sensitive-filename",
                      "new-secret-without-prefix", "secrets.pem", "PRIVATE KEY", "teamup-headless",
                      "broker-secret", "arbitrary-binary", "oversized.js", "no-disclosure"):
            self.assertNotIn(value, public)

    def test_limits_files_and_rejects_a_nonparent_base(self):
        for index in range(MAX_FILES + 1):
            (self.workspace / f"extra-{index:02d}.js").write_bytes(b"let x = 1;\n")
        commit = self.pin()
        files, truncated = project_git_diff(self.staging, self.base, commit)
        self.assertTrue(truncated)
        self.assertEqual(len(files), MAX_FILES)
        with self.assertRaisesRegex(ValueError, "frozen base"):
            project_git_diff(self.staging, commit, self.base)
        with self.assertRaisesRegex(OSError, "deadline expired"):
            project_git_diff(self.staging, self.base, commit, deadline=0)

    def test_side_by_side_limits_json_and_rejects_unsafe_rows(self):
        (self.workspace / self.known).unlink()
        for index in range(4):
            (self.workspace / f"large-{index}.js").write_bytes(b"safe-to-mask\n" * 350)
        files, truncated = project_git_diff(self.staging, self.base, self.pin())
        self.assertTrue(truncated)
        envelope = {"ok": True, "taskRef": "TASK-1234ABCD", "role": "antigravity",
                    "truncated": truncated, "files": files}
        self.assertLessEqual(len(json.dumps(envelope, separators=(",", ":")).encode("utf-8")), MAX_DIFF_BYTES)
        row = files[0]["rows"][0]
        self.assertEqual(row, {"oldNumber": None, "newNumber": 1,
                               "oldText": None, "newText": "[redacted]"})
        self.assertFalse(validate_diff_rows([{**row, "newText": "private-token"}]))
        self.assertFalse(validate_diff_rows([{**row, "newNumber": True}]))
        self.assertFalse(validate_diff_rows([row, row]))

    def test_unified_projection_rejects_untrusted_public_patch(self):
        path = self.known
        hunk = "@@ -1 +1 @@\n-[redacted]\n+return;\n"
        self.assertTrue(validate_unified_diff("", path=path))
        self.assertTrue(validate_unified_diff(hunk, path=path))
        self.assertTrue(validate_unified_diff(f"--- a/{path}\n+++ b/{path}\n" + hunk, path=path))
        for unsafe in (hunk + "+unpublished source\n", hunk.replace("-1", "-9000"),
                       "--- a/private.js\n+++ b/private.js\n" + hunk):
            self.assertFalse(validate_unified_diff(unsafe, path=path))

    def test_exact_workbench_paths_preview_large_files_without_widening_others(self):
        css = "window/kimi_vendor/styles.css"
        private = "another/workbench.js"
        private_source = self.source / private
        private_source.parent.mkdir()
        before = [f"private-value-{index:04d} text that must stay masked\n".encode()
                  for index in range(550)]
        for name in (self.known, css, private):
            (self.source / name).write_bytes(b"".join(before))
        self.git(self.source, "add", ".")
        self.git(self.source, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "commit", "-qm", "larger vendor base")
        base = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "push", "-q", str(self.staging), "HEAD:refs/heads/baseline")
        worktree = self.parent / ("2" * 32)
        branch = f"teamup/{self.task_id}/antigravity/a2"
        create_worktree(self.staging, worktree, branch, base)
        after = list(before)
        after[503] = b"changed private line\n"
        for name in (self.known, css, private):
            (worktree / name).write_bytes(b"".join(after))
        commit = pin_worktree(self.staging, worktree, branch, base)
        files, truncated = project_git_diff(self.staging, base, commit)
        self.assertTrue(truncated)
        self.assertEqual(files[0]["content"], "omitted")
        self.assertEqual(files[0]["rows"], [])
        for item in files[1:]:
            self.assertIn(item["path"], (self.known, css))
            self.assertEqual(item["content"], "redacted")
            self.assertEqual(item["rows"], [
                {"oldNumber": 504, "newNumber": 504, "oldText": "[redacted]", "newText": "[redacted]"},
            ])
            self.assertTrue(validate_diff_rows(item["rows"], path=item["path"]))
            self.assertFalse(validate_diff_rows(item["rows"]))
        self.assertNotIn("private-value", json.dumps(files))
        self.assertNotIn("changed private line", json.dumps(files))

    def test_pipe_diff_requires_original_receipt_acl_and_fixed_commit(self):
        (self.workspace / self.known).write_bytes(b"return;\n")
        commit = self.pin()
        ledger = self.root / "ledger"
        service = Service(ledger)
        (ledger / "synthetic").rename(ledger / "real")
        service.source = "real"
        service._coordinator_service = service._shared_ledger_test = service._production_mode = True
        service._medium_dsh_sid = "S-1-5-21-100-100-100-500"
        service._approval_deployment_matches = Mock(return_value=True)
        deployment_id = "DEP-SIX-PROD-01234567"
        service._load_deployment = Mock(return_value=({"deployment_id": deployment_id}, ""))
        service.store._lifecycle_guard = Mock(return_value=True)
        acl = Mock()
        service._manual_worktree_acl = Mock(return_value=(self.workspace, acl, (1, 2)))
        service._assert_frozen_workspace_identity = Mock()
        token = AdminTokenContext(service._medium_dsh_sid, False, False, "Medium",
                                  "windows_named_pipe_client_token", session_id=5, identity_complete=True,
                                  admin_group_present=True, admin_group_enabled=False,
                                  admin_group_deny_only=True, ui_access=False)
        role = "antigravity"
        meta = {"worktree_parent": str(self.parent), "staging_repo": str(self.staging),
                "branch": self.branch, "base": self.base, "commit": commit}
        refs = {"worktree": meta}
        digest_fields = {"refs": refs, "artifacts": [], "evidence": [], "assertions": []}
        request = {"op": "board_diff", "deployment_id": deployment_id,
                   "task_ref": _public_ref("TASK", self.task_id), "role": role}
        with closing(sqlite3.connect(ledger / "real" / "hub.sqlite3")) as conn, conn, \
                patch("trisession.admin_auth.active_console_session_id", return_value=5):
            conn.execute("INSERT INTO tasks(task_id,source) VALUES(?,?)", (self.task_id, "real"))
            conn.execute("INSERT INTO branches(task_id,role,current_attempt,handback_state) VALUES(?,?,?,?)",
                         (self.task_id, role, "1", "final"))
            conn.execute("INSERT INTO attempts(task_id,role,attempt_no,state,target_workspace,worktree_json) "
                         "VALUES(?,?,?,?,?,?)", (self.task_id, role, "1", "claimed", str(self.workspace),
                                                json.dumps(meta)))
            conn.execute("INSERT INTO receipts(receipt_id,handback_id,task_id,role,attempt_no,source,kind,state,"
                         "refs,artifacts_json,evidence_json,assertions_json,content_sha256) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("R-1", "R-1", self.task_id, role, "1", "real", "handback", "accepted",
                          json.dumps(refs), "[]", "[]", "[]", digest(digest_fields)))
            conn.commit()
            self.assertEqual(service.handle_coordinator_pipe_request(
                {**request, "task_ref": "../private"}, token)["code"], "board_bad_request")
            self.assertEqual(service.handle_coordinator_pipe_request(
                request, replace(token, session_id=6))["code"], "board_identity_denied")
            self.assertEqual(service.handle_coordinator_pipe_request(
                request, token)["code"], "board_diff_not_ready")
            acl.verify.assert_not_called()
            conn.execute("UPDATE attempts SET state='handed_back'")
            conn.commit()
            acl.verify.side_effect = OSError("private workspace ACL detail")
            with patch("trisession.shared_diff.project_git_diff") as project:
                response = service.handle_coordinator_pipe_request(request, token)
                self.assertEqual(response, {"ok": False, "code": "board_diff_unavailable"})
                project.assert_not_called()
            acl.verify.side_effect = None
            self.assertEqual(service.handle_coordinator_pipe_request(request, token)["files"][0]["path"], self.known)
            acl.verify.assert_called_with(self.workspace, writable=False, expected_root=(1, 2))
            conn.execute("UPDATE receipts SET content_sha256=?", ("a" * 64,))
            conn.commit()
            self.assertEqual(service.handle_coordinator_pipe_request(
                request, token)["code"], "board_diff_not_ready")
            conn.execute("UPDATE receipts SET content_sha256=?", (digest(digest_fields),))
            conn.commit()
            self.git(self.staging, "update-ref", f"refs/heads/{self.branch}", self.base)
            self.assertEqual(service.handle_coordinator_pipe_request(
                request, token), {"ok": False, "code": "board_diff_unavailable"})
