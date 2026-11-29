import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import headless_desktop as desktop
from trisession import headless_coordinator as coordinator
from trisession.admin_auth import directory_physical_identity
from trisession.headless_job import HeadlessProcessResult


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
                             {"type": "session.resume_hint", "session_id": "kc-session"}], "--auto", "stream-json"),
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
