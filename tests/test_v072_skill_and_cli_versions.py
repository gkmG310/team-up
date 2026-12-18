"""Tests for Team Up v0.7.2 (E6): version-bound SKILL.md and CLI minimum version gate."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import cli_versions  # noqa: E402
from teamupd.adapters.base import HostCliInfo  # noqa: E402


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
        expected_roles = {"codex", "opencode", "kimicode", "zcode", "dsh", "antigravity", "claude", "gemini"}
        self.assertTrue(expected_roles.issubset(cli_versions.CLI_MIN_VERSIONS))
        self.assertTrue(expected_roles.issubset(cli_versions.CLI_UPGRADE_HINTS))
        for role in expected_roles:
            self.assertIsNotNone(cli_versions.parse_semver(cli_versions.CLI_MIN_VERSIONS[role]), role)
            self.assertTrue(cli_versions.CLI_UPGRADE_HINTS[role].strip(), role)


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
            "v0.7.2",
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
