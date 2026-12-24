from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import teamupd  # noqa: E402
from teamupd import VERSION, cli_entry, remote_mcp_setup, resolve_runtime_root  # noqa: E402


class _CapturedStdout:
    def __init__(self) -> None:
        self.buffer = io.BytesIO()

    def write(self, text: str) -> int:
        return self.buffer.write(text.encode("utf-8"))

    def flush(self) -> None:
        pass


class PyprojectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_build_system_and_project_metadata(self) -> None:
        build = self.data["build-system"]
        self.assertEqual(build["build-backend"], "setuptools.build_meta")
        self.assertIn("setuptools>=68", build["requires"])

        project = self.data["project"]
        self.assertEqual(project["name"], "team-up")
        self.assertIn("version", project["dynamic"])
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["license"], "LicenseRef-MITNC-1.0")
        self.assertEqual(project["license-files"], ["LICENSE", "THIRD_PARTY_NOTICES.md"])
        self.assertEqual(project["readme"], "README.en.md")
        self.assertIn("authors", project)
        urls = json.dumps(project["urls"])
        self.assertIn("https://github.com/tiboman310/team-up", urls)

    def test_scripts_packages_data_files_and_dynamic_version(self) -> None:
        self.assertEqual(self.data["project"]["scripts"], {
            "teamup": "teamupd.cli_entry:main",
            "teamupd": "teamupd.daemon:main",
        })
        tool_setuptools = self.data["tool"]["setuptools"]
        self.assertEqual(tool_setuptools["dynamic"]["version"], {"attr": "teamupd.VERSION"})
        find_cfg = tool_setuptools["packages"]["find"]
        self.assertEqual(find_cfg["where"], ["src"])
        self.assertIn("teamupd*", find_cfg["include"])
        self.assertIn("trisession*", find_cfg["include"])

        pkg_data = tool_setuptools["package-data"]
        self.assertEqual(pkg_data["trisession"], ["*.cjs"])

        data_files = tool_setuptools["data-files"]
        self.assertEqual(data_files["share/team-up/window/kimi_vendor"], ["window/kimi_vendor/*.*"])
        self.assertEqual(data_files["share/team-up/window/kimi_vendor/locales"], ["window/kimi_vendor/locales/*.js"])
        self.assertEqual(data_files["share/team-up/scripts"], ["scripts/teamup_cli.py"])
        self.assertEqual(data_files["share/team-up"], ["SKILL.md"])

        module_name, attr_name = tool_setuptools["dynamic"]["version"]["attr"].split(".")
        self.assertEqual(module_name, "teamupd")
        resolved = getattr(__import__(module_name, fromlist=[attr_name]), attr_name)
        self.assertEqual(resolved, VERSION)
        self.assertTrue(VERSION)

    def test_zero_runtime_dependencies_verified(self) -> None:
        self.assertEqual(self.data["project"]["dependencies"], [])


class RuntimeRootTests(unittest.TestCase):
    def test_resolve_runtime_root_prefers_source_checkout(self) -> None:
        self.assertEqual(resolve_runtime_root(), ROOT)

    def test_resolve_runtime_root_falls_back_to_sysconfig_data_and_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_pkg_init = base / "site-packages" / "teamupd" / "__init__.py"
            fake_pkg_init.parent.mkdir(parents=True, exist_ok=True)
            fake_pkg_init.write_text("", encoding="utf-8")

            data_root = base / "sysconfig-data"
            data_share = data_root / "share" / "team-up"
            (data_share / "window" / "kimi_vendor").mkdir(parents=True, exist_ok=True)

            prefix_root = base / "sys-prefix"
            prefix_share = prefix_root / "share" / "team-up"
            (prefix_share / "scripts").mkdir(parents=True, exist_ok=True)
            (prefix_share / "scripts" / "teamup_cli.py").write_text("# cli\n", encoding="utf-8")

            with (
                patch.object(teamupd, "__file__", str(fake_pkg_init)),
                patch.object(teamupd.sysconfig, "get_path", return_value=str(data_root)),
                patch.object(sys, "prefix", str(prefix_root)),
            ):
                self.assertEqual(resolve_runtime_root(), data_share)

            empty_data_root = base / "empty-data"
            with (
                patch.object(teamupd, "__file__", str(fake_pkg_init)),
                patch.object(teamupd.sysconfig, "get_path", return_value=str(empty_data_root)),
                patch.object(sys, "prefix", str(prefix_root)),
            ):
                self.assertEqual(resolve_runtime_root(), prefix_share)


class CliEntryTests(unittest.TestCase):
    def test_help_outputs_json_and_returns_zero(self) -> None:
        cap = _CapturedStdout()
        with patch.object(sys, "stdout", cap):
            rc = cli_entry.main(["--help"])
        self.assertEqual(rc, 0)
        raw = cap.buffer.getvalue()
        self.assertNotIn(b"\r\n", raw)
        payload = json.loads(raw.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertIn("teamup", payload["help"])

    def test_remote_mcp_setup_help_strips_setup_and_forwards(self) -> None:
        received: list[list[str]] = []
        fake_mod = types.ModuleType("teamupd.remote_mcp_setup")

        def fake_main(argv=None):
            received.append(list(argv or []))
            return 0

        fake_mod.main = fake_main
        with patch.dict(sys.modules, {"teamupd.remote_mcp_setup": fake_mod}), \
                patch.object(teamupd, "remote_mcp_setup", fake_mod, create=True):
            rc = cli_entry.main(["remote-mcp", "setup", "--help"])
        self.assertEqual(rc, 0)
        self.assertEqual(received, [["--help"]])

    def test_remote_mcp_without_subcommand_or_help_prints_usage(self) -> None:
        for argv in (["remote-mcp"], ["remote-mcp", "--help"]):
            out = io.StringIO()
            with patch.object(sys, "stdout", out):
                rc = cli_entry.main(argv)
            self.assertEqual(rc, 0)
            self.assertIn("setup", out.getvalue())

        err = io.StringIO()
        with patch.object(sys, "stderr", err):
            rc = cli_entry.main(["remote-mcp", "unknown"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown", err.getvalue())

    def test_remote_mcp_setup_real_unmocked_invocation_dry_run_json(self) -> None:
        fake_ts = {
            "installed": True,
            "loggedIn": True,
            "dnsName": "demo.tailnet.ts.net",
            "baseUrl": "https://demo.tailnet.ts.net",
            "funnelActive": True,
            "reason": "ready",
        }
        fake_docker = {
            "installed": True,
            "daemonReady": True,
            "image": "python:3.12-slim",
            "imageReady": True,
            "reason": "ready",
        }
        fake_gw = {
            "ok": True,
            "listening": True,
            "status": 200,
            "url": "http://127.0.0.1:8767/.well-known/oauth-protected-resource",
            "reason": "ready",
        }
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp_data:
            with (
                patch.object(remote_mcp_setup, "_default_probe_tailscale", return_value=fake_ts),
                patch.object(remote_mcp_setup, "_default_probe_docker", return_value=fake_docker),
                patch.object(remote_mcp_setup, "_default_probe_gateway", return_value=fake_gw),
                patch.object(sys, "stdout", out),
            ):
                rc = cli_entry.main([
                    "remote-mcp",
                    "setup",
                    "--dry-run",
                    "--json",
                    "--data-dir",
                    tmp_data,
                ])
        self.assertIn(rc, (0, 1))
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dryRun"])
        self.assertEqual(payload["port"], 8767)
        self.assertEqual(payload["mcpUrl"], "https://demo.tailnet.ts.net/mcp")

    def test_system_exit_string_prints_to_stderr_and_returns_one(self) -> None:
        def boom():
            raise SystemExit("teamupd is already running.")

        err = io.StringIO()
        with patch.object(sys, "stderr", err):
            rc = cli_entry._call_main(boom)
        self.assertEqual(rc, 1)
        self.assertIn("teamupd is already running.", err.getvalue())


class InstallScriptsTests(unittest.TestCase):
    def test_install_sh_pure_lf_and_security_contract(self) -> None:
        raw = (ROOT / "scripts" / "install.sh").read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertNotIn("eval", text)
        self.assertIn("set -eu", text)
        for token in (
            "TEAMUP_INSTALL_DIR", "${HOME:-}", "$HOME/.local/share/team-up", "TEAMUP_REPO",
            "TEAMUP_NO_START", "TEAMUP_OPEN_BROWSER", "python3", "git",
            "pull --ff-only", "start_teamupd.sh", "http://127.0.0.1:8766", "uvx",
            'git clone --depth 1 -- "$REPO_URL" "$INSTALL_DIR"',
            'ls -A -- "$INSTALL_DIR"',
            'dirname -- "$INSTALL_DIR"',
            'mkdir -p --',
            '[ -L "$INSTALL_DIR" ]',
            "command -v bash",
            "https://*|http://*|git@*|ssh://*",
            "https://*)",
        ):
            self.assertIn(token, text)

    def test_install_ps1_pure_lf_and_security_contract(self) -> None:
        raw = (ROOT / "scripts" / "install.ps1").read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertNotIn("eval", text)
        self.assertNotIn("Invoke-Expression", text)
        self.assertNotIn("2>&1", text)
        self.assertNotIn("New-Item -ItemType Directory", text)
        for token in (
            "TEAMUP_INSTALL_DIR", "LOCALAPPDATA", "TeamUp\\repo", "TEAMUP_NO_START",
            "TEAMUP_OPEN_BROWSER", "python", "git", "pull --ff-only", "start_teamupd.ps1",
            "-OpenBrowser", "http://127.0.0.1:8766",
            "StartsWith('-')",
            "git clone --depth 1 -- $RepoUrl $InstallDir",
            "[System.IO.Directory]::CreateDirectory($ParentDir)",
            "powershell.exe",
            "-ExecutionPolicy",
            "Bypass",
        ):
            self.assertIn(token, text)


if __name__ == "__main__":
    unittest.main()
