import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from scripts import headless_desktop as desktop
from trisession import headless_coordinator as coordinator
from trisession.admin_auth import directory_physical_identity
from trisession.headless_job import HeadlessProcessResult, run_headless_process
from trisession.core import DomainError


class HeadlessDesktopTests(unittest.TestCase):
    def test_vendor_arguments_and_native_readback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("a" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))
            run = {"id": "b" * 64, "taskId": "task", "title": "fixture", "scope": "project",
                   "taskRole": "edit", "workspace": str(worktree),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}
            for role, readback, mode, output in (
                ("antigravity", {"status": "SUCCESS", "conversation_id": "ag-session"}, "--sandbox", "json"),
                ("kimicode", [{"role": "assistant", "content": "Done"},
                             {"type": "session.resume_hint", "session_id": "kc-session"}], "--prompt", "stream-json"),
            ):
                with self.subTest(role=role):
                    cli = root / desktop.CLI_PATHS[role]
                    cli.parent.mkdir(parents=True)
                    cli.write_bytes(b"pinned test command")
                    pin = {"path": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest()}
                    data = readback if isinstance(readback, list) else [readback]
                    result = HeadlessProcessResult("exited", 0, "\n".join(map(json.dumps, data)).encode(), b"")
                    with patch.object(Path, "home", return_value=root), \
                         patch.object(desktop, "run_headless_process", return_value=result) as process:
                        receipt = desktop.run_job(role, pin, root, run, threading.Event())
                        self.assertEqual(receipt["outcome"], "completed")
                        argv, cwd = process.call_args.args
                        self.assertEqual((argv[0], cwd), (str(cli), worktree))
                        self.assertIn(mode, argv)
                        self.assertNotIn("--auto", argv)
                        self.assertTrue(argv[2].startswith("Non-interactive Team up job approved"))
                        self.assertIn("Do not ask clarifying questions", argv[2])
                        self.assertEqual(argv[argv.index("--output-format") + 1], output)
                        self.assertEqual(argv[-2:], ["--add-dir", str(worktree)])
                        outside = desktop.run_job(role, pin, root, {**run, "workspace": str(root)}, threading.Event())
                        self.assertEqual(outside["reasonCode"], "worktree_identity")
                        with patch.object(desktop, "directory_physical_identity", return_value={"ok": False}):
                            inaccessible = desktop.run_job(role, pin, root, run, threading.Event())
                        self.assertEqual(inaccessible["reasonCode"], "worktree_identity")
                        process.assert_called_once()

    def test_model_text_or_partial_transcript_is_not_success(self):
        self.assertIsNone(desktop.session_id("antigravity", '{"status":"ERROR","conversation_id":"x"}'))
        self.assertIsNone(desktop.session_id("kimicode", '{"role":"assistant","content":"Done"}'))
        self.assertIsNone(desktop.session_id("kimicode", '{"type":"session.resume_hint","session_id":"x"}'))

    def test_failure_codes_are_bounded_and_do_not_publish_private_result(self):
        result = {"outcome": "cli_failed", "reasonCode": "cli_exit", "exitCode": 1,
                  "outputSha256": "f" * 64, "sessionSha256": ""}
        self.assertTrue(coordinator._result_valid(result))
        diagnostic = coordinator._result_diagnostic(result)
        self.assertEqual(diagnostic, {"reasonCode": "headless_cli_exit_1"})
        self.assertEqual(coordinator.public_diagnostic("antigravity", "headless_cli_exit_1",
                         {"diagnostic": diagnostic, "result": result, "run": "private-run"}), diagnostic)
        for patch in ({"reasonCode": "private raw error"}, {"exitCode": 0}, {"win32Error": 5}):
            self.assertFalse(coordinator._result_valid({**result, **patch}))
        self.assertIsNone(coordinator.public_diagnostic("antigravity", "unregistered blocker", {}))

    def test_successful_cli_with_no_changes_has_distinct_diagnostic(self):
        service = Mock()
        attempt = {"task_id": "T-fixture", "role": "antigravity", "attempt_no": "1", "state": "claimed"}
        service.attempt.return_value = attempt
        root = Path.cwd()
        service._manual_worktree_acl.return_value = (root, Mock(), (1, 2))
        service._worktree_validate.return_value = {"staging_repo": str(root), "branch": "fixture", "base": "0" * 40}
        result = {"outcome": "completed", "reasonCode": "completed", "exitCode": 0,
                  "outputSha256": "f" * 64, "sessionSha256": "a" * 64}
        with patch("trisession.attempt_worktree._verify_tree_paths"), \
             patch("trisession.attempt_worktree._worktree_metadata"), \
             patch("trisession.attempt_worktree._git", return_value=b""):
            with self.assertRaises(DomainError) as raised:
                coordinator._finish(service, Mock(), Mock(), attempt, {"source": "headless_cli_job"}, result)
        self.assertEqual(raised.exception.code, "headless_no_project_changes")
        service._hold_manual_worktree.assert_called_once()
        self.assertEqual(service._hold_manual_worktree.call_args.kwargs,
                         {"reason_code": "headless_no_project_changes"})
        self.assertIsNotNone(coordinator.public_diagnostic("antigravity", raised.exception.code, {}))

    @unittest.skipUnless(os.name == "nt", "requires Windows CreateProcessW")
    def test_utf8_child_env_isolated_and_passed_via_unicode_env_block(self):
        before = dict(os.environ)
        child_env = desktop._utf8_child_env()
        self.assertIsNot(child_env, os.environ)
        for key, expected in (
            ("PYTHONUTF8", "1"),
            ("PYTHONIOENCODING", "utf-8"),
            ("LANG", "C.UTF-8"),
            ("LC_ALL", "C.UTF-8"),
            ("NO_COLOR", "1"),
        ):
            self.assertEqual(child_env[key], expected)
        self.assertEqual(dict(os.environ), before)

        with tempfile.TemporaryDirectory() as temp:
            custom_env = {**child_env, "TRISESSION_TEST_UNICODE": "中文环境_UTF8"}
            result = run_headless_process(
                [sys.executable, "-I", "-B", "-c",
                 "import os, sys; sys.stdout.buffer.write((os.environ['PYTHONUTF8'] + '|' + os.environ['TRISESSION_TEST_UNICODE']).encode('utf-8'))"],
                Path(temp),
                timeout=10,
                env=custom_env,
            )
            self.assertEqual(result.status, "exited")
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.stdout.decode("utf-8"), "1|中文环境_UTF8")
            self.assertNotIn("TRISESSION_TEST_UNICODE", os.environ)
            self.assertEqual(dict(os.environ), before)
