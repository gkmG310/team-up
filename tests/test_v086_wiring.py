from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd import reloader  # noqa: E402
from teamupd import remote_mcp_setup  # noqa: E402


def _load_teamup_cli():
    cli_path = REPO_ROOT / "scripts" / "teamup_cli.py"
    spec = importlib.util.spec_from_file_location("teamup_cli_v086_test", cli_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class V086ReloaderSnapshotWiringTests(unittest.TestCase):
    def test_required_snapshot_files_include_v086_entries_and_all_exist(self) -> None:
        required = set(reloader.REQUIRED_SNAPSHOT_FILES)
        expected_new = {
            Path("src/teamupd/cli_entry.py"),
            Path("src/teamupd/remote_mcp_setup.py"),
            Path("window/kimi_vendor/i18n.js"),
        }
        missing_entries = expected_new - required
        self.assertEqual(missing_entries, set(), f"Missing from REQUIRED_SNAPSHOT_FILES: {missing_entries}")

        missing_new_on_disk = [
            rel.as_posix()
            for rel in sorted(expected_new)
            if not (REPO_ROOT / rel).is_file()
        ]
        self.assertEqual(missing_new_on_disk, [], f"v0.8.6 snapshot files missing on disk: {missing_new_on_disk}")

        # `manifest.json` at snapshot root is generated during staging; all repo-sourced paths must exist.
        missing_on_disk = [
            rel.as_posix()
            for rel in reloader.REQUIRED_SNAPSHOT_FILES
            if rel != Path("manifest.json") and not (REPO_ROOT / rel).is_file()
        ]
        self.assertEqual(missing_on_disk, [], f"REQUIRED_SNAPSHOT_FILES missing on disk: {missing_on_disk}")

    def test_staging_import_modules_include_v086_modules(self) -> None:
        modules = set(reloader._STAGING_IMPORT_MODULES)
        self.assertIn("teamupd.cli_entry", modules)
        self.assertIn("teamupd.remote_mcp_setup", modules)


class V086CliRemoteMcpSetupWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_teamup_cli()

    def test_parser_accepts_remote_mcp_setup_defaults_and_flags(self) -> None:
        args = self.cli.parser().parse_args(["remote-mcp", "setup", "--dry-run", "--json"])
        self.assertEqual(args.command, "remote-mcp")
        self.assertEqual(args.action, "setup")
        self.assertEqual(args.port, 8767)
        self.assertEqual(args.public_url, "")
        self.assertEqual(args.data_dir, "")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.json)
        self.assertEqual(args.lang, "zh")

        custom = self.cli.parser().parse_args([
            "remote-mcp",
            "setup",
            "--port",
            "9001",
            "--public-url",
            "https://demo.tailnet.ts.net",
            "--data-dir",
            "/tmp/teamup-data",
            "--lang",
            "en",
        ])
        self.assertEqual(custom.port, 9001)
        self.assertEqual(custom.public_url, "https://demo.tailnet.ts.net")
        self.assertEqual(custom.data_dir, "/tmp/teamup-data")
        self.assertFalse(custom.dry_run)
        self.assertFalse(custom.json)
        self.assertEqual(custom.lang, "en")

    def test_main_runs_remote_mcp_setup_offline_without_workbench_or_session(self) -> None:
        captured_argv: list[list[str]] = []
        sample_payload = {"ok": True, "ready": True, "dryRun": True, "port": 8767}

        def fake_setup_main(argv: list[str] | None = None) -> int:
            captured_argv.append(list(argv or []))
            sys.stdout.write(json.dumps(sample_payload, ensure_ascii=False) + "\n")
            return 0

        with tempfile.TemporaryDirectory() as empty_session_dir:
            env = {
                "TEAMUP_SESSION_DIR": empty_session_dir,
                "TEAMUP_NO_AUTO_START": "1",
            }
            stdout_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(
                    self.cli,
                    "Workbench",
                    side_effect=AssertionError("Workbench() must not be instantiated for remote-mcp setup"),
                ),
                mock.patch.object(remote_mcp_setup, "main", side_effect=fake_setup_main) as mock_setup_main,
                mock.patch.object(sys, "argv", ["teamup_cli.py", "remote-mcp", "setup", "--dry-run", "--json"]),
                mock.patch.object(sys, "stdout", stdout_buf),
            ):
                rc = self.cli.main()

        self.assertEqual(rc, 0)
        self.assertEqual(mock_setup_main.call_count, 1)
        self.assertEqual(captured_argv, [["--port", "8767", "--lang", "zh", "--dry-run", "--json"]])
        parsed = json.loads(stdout_buf.getvalue())
        self.assertEqual(parsed, sample_payload)

    def test_main_forwards_all_options_and_exit_code_offline(self) -> None:
        captured_argv: list[list[str]] = []

        def fake_setup_main(argv: list[str] | None = None) -> int:
            captured_argv.append(list(argv or []))
            return 1

        with tempfile.TemporaryDirectory() as empty_session_dir:
            env = {
                "TEAMUP_SESSION_DIR": empty_session_dir,
                "TEAMUP_NO_AUTO_START": "1",
            }
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(
                    self.cli,
                    "Workbench",
                    side_effect=AssertionError("Workbench() must not be instantiated for remote-mcp setup"),
                ),
                mock.patch.object(remote_mcp_setup, "main", side_effect=fake_setup_main),
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "teamup_cli.py",
                        "remote-mcp",
                        "setup",
                        "--port",
                        "8888",
                        "--public-url",
                        "https://node.ts.net",
                        "--data-dir",
                        empty_session_dir,
                        "--lang",
                        "en",
                        "--dry-run",
                        "--json",
                    ],
                ),
            ):
                rc = self.cli.main()

        self.assertEqual(rc, 1)
        self.assertEqual(
            captured_argv,
            [[
                "--port",
                "8888",
                "--lang",
                "en",
                "--public-url",
                "https://node.ts.net",
                "--data-dir",
                empty_session_dir,
                "--dry-run",
                "--json",
            ]],
        )


if __name__ == "__main__":
    unittest.main()
