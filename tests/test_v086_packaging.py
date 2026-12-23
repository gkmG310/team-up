from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tomllib
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import VERSION, cli_entry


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
        self.assertEqual(project["license"], {"text": "LicenseRef-MITNC-1.0"})
        self.assertEqual(project["readme"], "README.en.md")
        self.assertIn("authors", project)
        urls = json.dumps(project["urls"])
        self.assertIn("https://github.com/tiboman310/team-up", urls)

    def test_scripts_packages_and_dynamic_version(self) -> None:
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

        module_name, attr_name = tool_setuptools["dynamic"]["version"]["attr"].split(".")
        self.assertEqual(module_name, "teamupd")
        resolved = getattr(__import__(module_name, fromlist=[attr_name]), attr_name)
        self.assertEqual(resolved, VERSION)
        self.assertTrue(VERSION)

    def test_zero_runtime_dependencies_verified(self) -> None:
        self.assertEqual(self.data["project"]["dependencies"], [])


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

    def test_remote_mcp_setup_help_forwards(self) -> None:
        received: list[list[str]] = []
        fake_mod = types.ModuleType("teamupd.remote_mcp_setup")

        def fake_main(argv=None):
            received.append(list(argv or []))
            return 0

        fake_mod.main = fake_main
        import teamupd
        with patch.dict(sys.modules, {"teamupd.remote_mcp_setup": fake_mod}), \
                patch.object(teamupd, "remote_mcp_setup", fake_mod, create=True):
            rc = cli_entry.main(["remote-mcp", "setup", "--help"])
        self.assertEqual(rc, 0)
        self.assertEqual(received, [["setup", "--help"]])


class InstallScriptsTests(unittest.TestCase):
    def test_install_sh_pure_lf_and_contract(self) -> None:
        raw = (ROOT / "scripts" / "install.sh").read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertNotIn("eval", text)
        self.assertIn("set -eu", text)
        for token in (
            "TEAMUP_INSTALL_DIR", "$HOME/.local/share/team-up", "TEAMUP_REPO",
            "TEAMUP_NO_START", "TEAMUP_OPEN_BROWSER", "python3", "git",
            "pull --ff-only", "start_teamupd.sh", "http://127.0.0.1:8766", "uvx",
        ):
            self.assertIn(token, text)

    def test_install_ps1_pure_lf_and_contract(self) -> None:
        raw = (ROOT / "scripts" / "install.ps1").read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertNotIn("eval", text)
        self.assertNotIn("Invoke-Expression", text)
        for token in (
            "TEAMUP_INSTALL_DIR", "LOCALAPPDATA", "TeamUp\\repo", "TEAMUP_NO_START",
            "python", "git", "pull --ff-only", "start_teamupd.ps1", "-OpenBrowser",
            "http://127.0.0.1:8766",
        ):
            self.assertIn(token, text)


if __name__ == "__main__":
    unittest.main()
