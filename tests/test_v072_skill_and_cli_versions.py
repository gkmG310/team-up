"""Tests for Team Up v0.7.2 (E6): version-bound SKILL.md and CLI minimum version gate."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import cli_versions  # noqa: E402
from teamupd.adapters.base import CliAdapter, HostCliInfo  # noqa: E402
from teamupd.adapters.dsh import DshAdapter  # noqa: E402
from teamupd.adapters.zcode import ZCodeAdapter  # noqa: E402


class ParseSemverTests(unittest.TestCase):
    def test_real_cli_version_outputs(self) -> None:
        cases = {
            "codex-cli 0.179.0-alpha.5.1": (0, 179, 0),
            "v2.6.1": (2, 6, 1),
            "1.4": (1, 4, 0),
            "opencode 0.1.0": (0, 1, 0),
            "kimi, version 0.5.12": (0, 5, 12),
            "  V10.20.30  ": (10, 20, 30),
            "2.0.0-rc.1": (2, 0, 0),
            "1.2.3+build.2026": (1, 2, 3),
            "1.2.3-beta.1+build.7": (1, 2, 3),
            "Version: 1.2.3 (wrapper)": (1, 2, 3),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(cli_versions.parse_semver(raw), expected)

    def test_local_unknown_and_empty_are_not_versions(self) -> None:
        for raw in ("local", "", "   ", "unknown", "UNKNOWN", "n/a", "dev", "wrapper-script"):
            with self.subTest(raw=raw):
                self.assertIsNone(cli_versions.parse_semver(raw))

    def test_malformed_or_non_string_returns_none(self) -> None:
        for raw in ("1", "1.x.3", "1.2.3.4", "v", "release-"):  # type: ignore[assignment]
            with self.subTest(raw=raw):
                self.assertIsNone(cli_versions.parse_semver(raw))
        self.assertIsNone(cli_versions.parse_semver(None))  # type: ignore[arg-type]
        self.assertIsNone(cli_versions.parse_semver(123))  # type: ignore[arg-type]


class EvaluateCliVersionTests(unittest.TestCase):
    def test_declared_ok_when_equal_or_newer(self) -> None:
        newer = cli_versions.evaluate_cli_version("codex", "codex-cli 0.179.0-alpha.5.1")
        self.assertEqual(newer["role"], "codex")
        self.assertEqual(newer["detectedVersion"], "codex-cli 0.179.0-alpha.5.1")
        self.assertEqual(newer["minVersion"], "0.100.0")
        self.assertEqual(newer["status"], "ok")
        self.assertFalse(newer["blocked"])
        self.assertEqual(newer["upgradeCommand"], cli_versions.CLI_UPGRADE_HINTS["codex"])
        self.assertIn("满足", newer["message"])
        self.assertEqual(set(newer), {
            "role", "detectedVersion", "minVersion", "status",
            "blocked", "upgradeCommand", "message",
        })

        exact = cli_versions.evaluate_cli_version("codex", "0.100.0")
        self.assertEqual(exact["status"], "ok")
        self.assertFalse(exact["blocked"])

        # Prerelease suffix compares on the SemVer core only.
        prerelease = cli_versions.evaluate_cli_version("codex", "0.100.0-alpha.1")
        self.assertEqual(prerelease["status"], "ok")
        self.assertFalse(prerelease["blocked"])

    def test_older_version_is_outdated_and_blocked_with_upgrade_hint(self) -> None:
        for raw in ("codex-cli 0.99.0", "0.99", "v0.1.2"):
            with self.subTest(raw=raw):
                result = cli_versions.evaluate_cli_version("codex", raw)
                self.assertEqual(result["status"], "outdated")
                self.assertTrue(result["blocked"])
                self.assertEqual(result["minVersion"], "0.100.0")
                self.assertEqual(result["upgradeCommand"], cli_versions.CLI_UPGRADE_HINTS["codex"])
                self.assertIn("0.100.0", result["message"])
                self.assertIn(result["upgradeCommand"], result["message"])

    def test_role_lookup_is_case_insensitive(self) -> None:
        upper = cli_versions.evaluate_cli_version("Codex", "codex-cli 0.179.0")
        self.assertEqual(upper["role"], "codex")
        self.assertEqual(upper["status"], "ok")
        self.assertFalse(upper["blocked"])
        self.assertEqual(upper["minVersion"], "0.100.0")
        self.assertEqual(upper["upgradeCommand"], cli_versions.CLI_UPGRADE_HINTS["codex"])

        outdated = cli_versions.evaluate_cli_version("  OpEnCoDe ", "0.0.9")
        self.assertEqual(outdated["role"], "opencode")
        self.assertEqual(outdated["status"], "outdated")
        self.assertTrue(outdated["blocked"])

        custom = cli_versions.evaluate_cli_version("CoDeX", "1.9.9", min_versions={"Codex": "2.0.0"})
        self.assertEqual(custom["status"], "outdated")
        self.assertEqual(custom["minVersion"], "2.0.0")

        exact_first = cli_versions.evaluate_cli_version(
            "Codex", "2.5.0", min_versions={"codex": "2.0.0", "Codex": "3.0.0"},
        )
        self.assertEqual(exact_first["minVersion"], "2.0.0")
        self.assertEqual(exact_first["status"], "ok")

    def test_undeclared_role_is_allowed_as_unverified(self) -> None:
        result = cli_versions.evaluate_cli_version("my-local-bot", "1.2.3")
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["blocked"])
        self.assertEqual(result["minVersion"], "")
        self.assertEqual(result["upgradeCommand"], "")
        self.assertIn("未声明", result["message"])

    def test_unparseable_detected_version_is_allowed_as_unverified(self) -> None:
        for raw in ("local", "", "unknown"):
            with self.subTest(raw=raw):
                result = cli_versions.evaluate_cli_version("opencode", raw)
                self.assertEqual(result["status"], "unverified")
                self.assertFalse(result["blocked"])
                self.assertEqual(result["minVersion"], "0.1.0")
                self.assertEqual(result["upgradeCommand"], cli_versions.CLI_UPGRADE_HINTS["opencode"])

    def test_custom_min_versions_override_default_table(self) -> None:
        custom = {"codex": "2.0.0", "custom": "1.2"}
        outdated = cli_versions.evaluate_cli_version("codex", "1.9.9", min_versions=custom)
        self.assertEqual(outdated["status"], "outdated")
        self.assertTrue(outdated["blocked"])
        self.assertEqual(outdated["minVersion"], "2.0.0")

        ok = cli_versions.evaluate_cli_version("custom", "1.2.0", min_versions=custom)
        self.assertEqual(ok["status"], "ok")
        self.assertFalse(ok["blocked"])

        older = cli_versions.evaluate_cli_version("custom", "1.1.9", min_versions=custom)
        self.assertEqual(older["status"], "outdated")
        self.assertTrue(older["blocked"])

        undeclared = cli_versions.evaluate_cli_version("gemini", "0.1.0", min_versions=custom)
        self.assertEqual(undeclared["status"], "unverified")
        self.assertFalse(undeclared["blocked"])

    def test_invalid_minimum_baseline_is_unverified_and_not_blocked(self) -> None:
        result = cli_versions.evaluate_cli_version("codex", "0.1.0", min_versions={"codex": "latest"})
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["blocked"])
        self.assertIn("无效", result["message"])

    def test_builtin_baselines_and_upgrade_hints_cover_all_builtin_roles(self) -> None:
        expected_roles = {"codex", "opencode", "kimicode", "zcode", "dsh", "antigravity", "codebuddy", "gemini"}
        self.assertEqual(set(cli_versions.CLI_MIN_VERSIONS), expected_roles)
        self.assertEqual(set(cli_versions.CLI_UPGRADE_HINTS), expected_roles)
        self.assertNotIn("claude", cli_versions.CLI_MIN_VERSIONS)
        self.assertNotIn("claude", cli_versions.CLI_UPGRADE_HINTS)
        for role in expected_roles:
            self.assertIsNotNone(cli_versions.parse_semver(cli_versions.CLI_MIN_VERSIONS[role]), role)
            self.assertTrue(cli_versions.CLI_UPGRADE_HINTS[role].strip(), role)


class DetectCliVersionTests(unittest.TestCase):
    def test_sandbox_and_missing_path_skip_without_subprocess(self) -> None:
        with patch("teamupd.cli_versions.subprocess.run") as run_mock:
            self.assertEqual(
                cli_versions.detect_cli_version(["fake", "--version"], env={"TEAMUP_SANDBOX": "1"}),
                "",
            )
            self.assertEqual(
                cli_versions.detect_cli_version(
                    ["fake", "--version"], env={"TEAMUP_SKIP_CLI_VERSION_PROBE": "true"},
                ),
                "",
            )
            self.assertEqual(
                cli_versions.detect_cli_version(
                    ["fake", "--version"], env={"TEAMUP_SKIP_CLI_VERSION_PROBE": "YES"},
                ),
                "",
            )
            self.assertEqual(cli_versions.detect_cli_version([], env={}), "")
            self.assertEqual(cli_versions.detect_cli_version(["fake"], env={}), "")
            with tempfile.TemporaryDirectory() as tmp:
                missing = Path(tmp) / "does-not-exist" / "tool.exe"
                self.assertEqual(
                    cli_versions.detect_cli_version([str(missing), "--version"], env={"PATH": ""}),
                    "",
                )
                self.assertEqual(cli_versions.detect_cli_version([tmp], env={"PATH": ""}), "")
            run_mock.assert_not_called()

    def test_probe_reads_first_line_and_caches_by_stat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "fake-cli.exe"
            exe.write_text("stub", encoding="utf-8")
            completed = SimpleNamespace(returncode=0, stdout="\ncodex-cli 0.179.0\nsecond line\n", stderr="")
            clean_env = {"PATH": "", "TEAMUP_SANDBOX": "", "TEAMUP_SKIP_CLI_VERSION_PROBE": ""}
            with patch.dict(os.environ, {"TEAMUP_SANDBOX": "", "TEAMUP_SKIP_CLI_VERSION_PROBE": ""}, clear=False), \
                    patch("teamupd.cli_versions.subprocess.run", return_value=completed) as run_mock:
                first = cli_versions.detect_cli_version([str(exe), "--version"], env=clean_env)
                second = cli_versions.detect_cli_version([str(exe), "--version"], env=clean_env)
            self.assertEqual(first, "codex-cli 0.179.0")
            self.assertEqual(second, "codex-cli 0.179.0")
            self.assertEqual(run_mock.call_count, 1)

    def test_nonzero_exit_stderr_version_is_ignored_and_recovers_on_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "probe_cli.py"
            script.write_text(
                "import sys\nsys.exit('startup failed - bad component 0.0.1')\n",
                encoding="utf-8",
            )
            argv = [sys.executable, str(script), "--version"]
            with patch.dict(os.environ, {"TEAMUP_SANDBOX": "", "TEAMUP_SKIP_CLI_VERSION_PROBE": ""}, clear=False):
                failed_ver = cli_versions.detect_cli_version(argv)
                self.assertEqual(failed_ver, "")
                ev_failed = cli_versions.evaluate_cli_version("codex", failed_ver)
                self.assertEqual(ev_failed["status"], "unverified")
                self.assertFalse(ev_failed["blocked"])

                # Same path fixed to exit 0 with valid version must recover immediately
                script.write_text("print('codex-cli 9.0.0')\n", encoding="utf-8")
                fixed_ver = cli_versions.detect_cli_version(argv)
                self.assertEqual(fixed_ver, "codex-cli 9.0.0")
                self.assertEqual(cli_versions.evaluate_cli_version("codex", fixed_ver)["status"], "ok")

                # Real exit 0 with genuinely outdated version must still be blocked
                script.write_text("print('0.0.1-outdated')\n", encoding="utf-8")
                outdated_ver = cli_versions.detect_cli_version(argv)
                self.assertEqual(outdated_ver, "0.0.1-outdated")
                ev_outdated = cli_versions.evaluate_cli_version("codex", outdated_ver)
                self.assertEqual(ev_outdated["status"], "outdated")
                self.assertTrue(ev_outdated["blocked"])

    def test_script_inplace_upgrade_downgrade_cache_and_timeout_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "entry.py"
            counter = Path(tmp) / "runs.txt"
            script.write_text(
                f"from pathlib import Path\n"
                f"Path({str(counter)!r}).open('a', encoding='utf-8').write('1\\n')\n"
                f"print('v9.0.0')\n",
                encoding="utf-8",
            )
            argv = [sys.executable, str(script), "--version"]
            with patch.dict(os.environ, {"TEAMUP_SANDBOX": "", "TEAMUP_SKIP_CLI_VERSION_PROBE": ""}, clear=False):
                self.assertEqual(cli_versions.detect_cli_version(argv), "v9.0.0")
                # Unchanged script hits cache (no second subprocess spawn)
                self.assertEqual(cli_versions.detect_cli_version(argv), "v9.0.0")
                self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 1)

                # In-place downgrade (host exe unchanged, script changed) invalidates cache
                script.write_text("print('v0.0.1-downgraded')\n", encoding="utf-8")
                downgraded = cli_versions.detect_cli_version(argv)
                self.assertEqual(downgraded, "v0.0.1-downgraded")
                self.assertTrue(cli_versions.evaluate_cli_version("dsh", downgraded)["blocked"])

                # In-place upgrade back invalidates cache
                script.write_text("print('v9.1.0-upgraded-ok')\n", encoding="utf-8")
                upgraded = cli_versions.detect_cli_version(argv)
                self.assertEqual(upgraded, "v9.1.0-upgraded-ok")
                self.assertFalse(cli_versions.evaluate_cli_version("dsh", upgraded)["blocked"])

            # Timeout on first probe must NOT permanently cache empty string
            slow_script = Path(tmp) / "slow_entry.py"
            slow_script.write_text("import time\ntime.sleep(0.35)\nprint('0.0.1')\n", encoding="utf-8")
            slow_argv = [sys.executable, str(slow_script), "--version"]
            with patch.dict(os.environ, {"TEAMUP_SANDBOX": "", "TEAMUP_SKIP_CLI_VERSION_PROBE": ""}, clear=False):
                self.assertEqual(cli_versions.detect_cli_version(slow_argv, timeout=0.1), "")
                self.assertEqual(cli_versions.detect_cli_version(slow_argv, timeout=2.5), "0.0.1")


class BuildVersionArgvTests(unittest.TestCase):
    def test_default_builtin_and_custom_plugin(self) -> None:
        info = HostCliInfo(role="codex", configured=True, exe="/opt/codex", status="ready")
        self.assertEqual(CliAdapter().build_version_argv(info), ["/opt/codex", "--version"])
        custom = CliAdapter()
        custom.builtin = False
        self.assertEqual(custom.build_version_argv(info), [])
        self.assertEqual(
            CliAdapter().build_version_argv(
                HostCliInfo(role="codex", configured=True, exe="", status="missing"),
            ),
            [],
        )

    def test_zcode_and_dsh_version_argv_never_launch_gui_directly(self) -> None:
        zcode = ZCodeAdapter()
        z_info = HostCliInfo(
            role="zcode",
            configured=True,
            exe=r"C:\Zcode\ZCode.exe",
            status="ready",
            extra={
                "cjs": r"C:\Zcode\resources\glm\zcode.cjs",
                "builtin": r"C:\Zcode\resources\config\provider\zcode-builtin.json",
            },
        )
        z_argv = zcode.build_version_argv(z_info)
        self.assertEqual(
            z_argv,
            [r"C:\Zcode\ZCode.exe", r"C:\Zcode\resources\glm\zcode.cjs", "--version"],
        )
        self.assertEqual(len(z_argv), 3)
        self.assertEqual(
            zcode.build_version_argv(
                HostCliInfo(role="zcode", configured=True, exe=r"C:\Zcode\ZCode.exe", status="ready", extra={}),
            ),
            [],
        )
        self.assertEqual(
            zcode.build_env({"PATH": ""}, cli_info=z_info).get("ELECTRON_RUN_AS_NODE"),
            "1",
        )

        dsh = DshAdapter()
        d_info = HostCliInfo(
            role="dsh",
            configured=True,
            exe=r"C:\DSH\DeepSeek Harness.exe",
            status="ready",
            extra={"cli_js": r"C:\DSH\resources\app.asar\dsh\cli.js"},
        )
        self.assertEqual(
            dsh.build_version_argv(d_info),
            [r"C:\DSH\DeepSeek Harness.exe", r"C:\DSH\resources\app.asar\dsh\cli.js", "--version"],
        )
        self.assertEqual(
            dsh.build_version_argv(
                HostCliInfo(
                    role="dsh",
                    configured=True,
                    exe=r"C:\DSH\DeepSeek Harness.exe",
                    status="ready",
                    extra={},
                ),
            ),
            [],
        )
        self.assertEqual(
            dsh.build_env({"PATH": ""}, cli_info=d_info).get("ELECTRON_RUN_AS_NODE"),
            "1",
        )

    def test_discover_probes_version_with_adapter_env(self) -> None:
        adapter = DshAdapter()
        with patch.object(
            adapter,
            "discover_exe",
            return_value=(r"C:\fake\dsh.exe", {"cli_js": r"C:\fake\cli.js"}, ""),
        ), patch("teamupd.adapters.base.detect_cli_version", return_value="dsh 0.2.0") as probe:
            info = adapter.discover()
        self.assertEqual(info.version, "dsh 0.2.0")
        probe.assert_called_once()
        called_argv = probe.call_args.args[0]
        self.assertEqual(called_argv, [r"C:\fake\dsh.exe", r"C:\fake\cli.js", "--version"])
        self.assertEqual(probe.call_args.kwargs["env"].get("ELECTRON_RUN_AS_NODE"), "1")


class EvaluateAllCliVersionsTests(unittest.TestCase):
    def test_accepts_host_cli_info_objects_and_simple_namespaces(self) -> None:
        clis = {
            "codex": HostCliInfo(role="codex", configured=True, version="0.179.0"),
            "opencode": HostCliInfo(role="opencode", configured=True, version="0.0.9"),
            "custom": SimpleNamespace(role="custom", version="local"),
        }
        result = cli_versions.evaluate_all_cli_versions(clis)
        self.assertEqual(set(result), {"codex", "opencode", "custom"})
        self.assertEqual(result["codex"]["status"], "ok")
        self.assertFalse(result["codex"]["blocked"])
        self.assertEqual(result["opencode"]["status"], "outdated")
        self.assertTrue(result["opencode"]["blocked"])
        self.assertEqual(result["custom"]["status"], "unverified")
        self.assertFalse(result["custom"]["blocked"])

    def test_accepts_dict_entries_and_falls_back_to_mapping_key(self) -> None:
        clis = {
            "codex": {"role": "codex", "version": "codex-cli 0.150.0"},
            "kimicode": {"version": "kimi 0.5.0"},
            "zcode": {"version": "0.0.9"},
            "mystery": {"version": "local"},
            "empty": {},
        }
        result = cli_versions.evaluate_all_cli_versions(clis)
        self.assertEqual(result["codex"]["status"], "ok")
        self.assertEqual(result["kimicode"]["role"], "kimicode")
        self.assertEqual(result["kimicode"]["status"], "ok")
        self.assertEqual(result["zcode"]["status"], "outdated")
        self.assertTrue(result["zcode"]["blocked"])
        self.assertEqual(result["mystery"]["status"], "unverified")
        self.assertFalse(result["mystery"]["blocked"])
        self.assertEqual(result["empty"]["status"], "unverified")
        self.assertFalse(result["empty"]["blocked"])
        self.assertEqual(result["empty"]["detectedVersion"], "")

    def test_accepts_detected_version_dict_alias_and_empty_mapping(self) -> None:
        result = cli_versions.evaluate_all_cli_versions({"codex": {"detectedVersion": "0.90.0"}})
        self.assertEqual(result["codex"]["status"], "outdated")
        self.assertEqual(result["codex"]["detectedVersion"], "0.90.0")
        self.assertEqual(cli_versions.evaluate_all_cli_versions({}), {})


class BundledSkillMarkdownTests(unittest.TestCase):
    def test_loads_real_skill_markdown_with_required_sections(self) -> None:
        markdown = cli_versions.load_bundled_skill_markdown()
        self.assertEqual(markdown, (ROOT / "SKILL.md").read_text(encoding="utf-8"))
        required_tokens = (
            "v0.9.2",
            "外部主控",
            "teamup --skill",
            "teamup status",
            "teamup quota",
            "paths",
            "--approval-mode",
            "turbo",
            "auto",
            "strict",
            "teamup wait",
            "--until collect_ready",
            "teamup task inspect",
            "--task <REF>",
            "--full",
            "首行结论",
            "按需展开",
            "teamup reload --wait",
            "额度",
            "禁止把高价主控端当杂工池",
        )
        for token in required_tokens:
            with self.subTest(token=token):
                self.assertIn(token, markdown)

    def test_missing_skill_markdown_raises_clear_file_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError) as ctx:
                cli_versions.load_bundled_skill_markdown(Path(tmp))
            self.assertIn("SKILL.md", str(ctx.exception))
            self.assertIn(tmp, str(ctx.exception))

    def test_loads_from_explicit_repo_root_with_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = "# 规范 v0.7.2\n\n`teamup --skill`\n"
            (root / "SKILL.md").write_text(expected, encoding="utf-8")
            self.assertEqual(cli_versions.load_bundled_skill_markdown(root), expected)


if __name__ == "__main__":
    unittest.main()
