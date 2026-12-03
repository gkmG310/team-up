"""Wave B verification: opt-in Z-Code 7th CLI host, dual-file SHA-256 pin, and backward compatibility."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import headless_desktop as desktop
from trisession import cc_switch_engine, headless_coordinator as broker, ops_engine, snapshot
from trisession.admin_auth import directory_physical_identity
from trisession.core import digest
from trisession.headless_job import HeadlessProcessResult


class WaveBZCodeTests(unittest.TestCase):
    def test_baseline_constants_remain_unchanged_while_opt_in_extensions_exist(self):
        self.assertEqual(broker.ALL_ROLES, ("antigravity", "kimicode", "dsh", "opencode", "codex"))
        self.assertIn("zcode", broker.SUPPORTED_CLI_ROLES)
        self.assertEqual(
            ops_engine.ALL_HOSTS,
            ("codex", "antigravity", "opencode", "kimicode", "kimiwork", "dsh"),
        )
        self.assertIn("zcode", ops_engine.EXTENDED_HOSTS)
        self.assertEqual(len(snapshot.SHARED_ROLE_NAMES), 6)
        self.assertEqual(snapshot.EXTENDED_SHARED_ROLE_NAMES["zcode"], "Z-Code")
        self.assertEqual(cc_switch_engine.ROLE_TO_APP_TYPES["zcode"], ("zcode",))
        self.assertEqual(cc_switch_engine.APP_TYPE_TO_ROLE["zcode"], "zcode")

        # Empty host_self_check preserves exact 6 missing entries for backward compatibility
        empty = ops_engine.host_self_check({})
        self.assertEqual(len(empty["hosts"]), 6)
        self.assertEqual(empty["summary"]["missing"], 6)

        # When zcode is explicitly supplied, host_self_check & sanitize_cli_health surface it
        with_zc = ops_engine.host_self_check({"zcode": {"present": True, "pin_ok": True}})
        self.assertEqual(len(with_zc["hosts"]), 7)
        self.assertEqual(with_zc["hosts"]["zcode"]["status"], "ready")

        san = ops_engine.sanitize_cli_health({
            "schema": "teamup.cli_health.v1",
            "deploymentId": "DEP-SIX-PROD-1234abcd",
            "checkedAt": 1700000000,
            "roles": {
                "zcode": {"configured": True, "pinVerified": True, "cacheStrategy": "task_scoped_session_reuse", "version": "1.0.0"}
            },
        })
        self.assertEqual(san["cliCount"], 1)
        self.assertEqual(san["roles"]["zcode"]["pinVerified"], True)

    def test_zcode_dual_file_pin_argv_env_and_stream_json_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "attempts" / ("a" * 32)
            work.mkdir(parents=True)
            profile = root / "zcode-profile"
            profile.mkdir()
            ident = directory_physical_identity(str(work))

            zc_dir = root / "Zcode"
            entry = zc_dir / "resources" / "glm" / "zcode.cjs"
            entry.parent.mkdir(parents=True)
            exe = zc_dir / "ZCode.exe"
            exe.write_bytes(b"fake-electron-binary")
            entry.write_bytes(b"console.log('zcode')")

            exe_sha = hashlib.sha256(exe.read_bytes()).hexdigest()
            entry_sha = hashlib.sha256(entry.read_bytes()).hexdigest()
            pin = {"path": str(exe), "sha256": exe_sha, "entrySha256": entry_sha, "version": "1.2.0"}

            with patch.object(desktop, "_zcode_expected_exe", return_value=exe):
                # Without allow_opt_in, reject
                with self.assertRaises(ValueError):
                    desktop._verify_pinned_cli_binary("zcode", pin, allow_opt_in=False)
                for pin_name in ("sha256", "entrySha256"):
                    with self.subTest(pin_name=pin_name), self.assertRaises(ValueError):
                        desktop._verify_pinned_cli_binary("zcode", {**pin, pin_name: "0" * 64}, allow_opt_in=True)
                self.assertEqual(desktop._verify_pinned_cli_binary("zcode", pin, allow_opt_in=True), exe)

                env = desktop._child_env("zcode")
                self.assertEqual(env.get("ELECTRON_RUN_AS_NODE"), "1")

                run = {
                    "taskId": "T-zc-1",
                    "id": "b" * 64,
                    "workspace": str(work),
                    "workspaceIdentity": [str(ident["dev"]), str(ident["ino"])],
                    "cliPinDigest": digest(pin),
                }
                sid = "zc-sess-42"
                out_bytes = (
                    json.dumps({"type": "result", "sessionId": sid, "projection": {"status": "idle"},
                                "response": "Fixture result"})
                    + "\n"
                ).encode("utf-8")

                with (
                    patch.object(desktop, "run_headless_process", return_value=HeadlessProcessResult("exited", 0, out_bytes, b"")) as proc,
                ):
                    receipt = desktop.run_job("zcode", pin, root, run, threading.Event(), allow_opt_in=True)
                    argv = proc.call_args.args[0]
                    call_env = proc.call_args.kwargs.get("env") or {}
                    self.assertEqual(call_env.get("ELECTRON_RUN_AS_NODE"), "1")
                    self.assertEqual(argv[0], str(exe))
                    self.assertEqual(argv[1], str(entry))
                    self.assertIn("-p", argv)
                    self.assertIn("--cwd", argv)
                    self.assertEqual(argv[argv.index("--cwd") + 1], str(work))
                    self.assertEqual(argv[argv.index("--mode") + 1], "guarded")
                    self.assertEqual(call_env["ZCODE_DATA_BASE_DIR"], str(profile))
                    self.assertEqual(call_env["ZCODE_STORAGE_DIR"], str(profile / ".zcode"))
                    self.assertTrue(broker._result_valid(receipt), receipt)
                with self.assertRaisesRegex(ValueError, "bad_model_override"):
                    desktop.command("zcode", exe, work, {**run, "requestedModel": "glm-4.7"})

                # Error result events with exit 0 must NOT classify as completed
                err_out = json.dumps({"type": "result", "is_error": True, "session_id": sid})
                self.assertIsNone(desktop.session_id("zcode", err_out))
                fail_out = json.dumps({"type": "result", "projection": {"status": "failed"},
                                       "sessionId": sid, "response": ""})
                self.assertIsNone(desktop.session_id("zcode", fail_out))
                self.assertIsNone(desktop.session_id("zcode", json.dumps({"type": "session.resume_hint",
                                                                        "session_id": sid})))
