"""Tests for Team Up v0.7.3: Kimi Work plugin template, installer, and quota/Ops UI."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "kimiwork-teamup"
INSTALLER = ROOT / "scripts" / "install_kimiwork_plugin.py"
WORKBENCH = ROOT / "window" / "kimi_vendor" / "workbench.js"
SUBSCRIPTION_URL = "https://www.kimi.com/settings/subscription"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _run_installer(args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(INSTALLER), *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )


def _decode_json_stdout(proc: subprocess.CompletedProcess[bytes]) -> dict:
    return json.loads(proc.stdout.decode("utf-8"))


def _load_installer_module():
    spec = importlib.util.spec_from_file_location("teamup_install_kimiwork_plugin_v073", INSTALLER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class KimiWorkPluginTemplateTests(unittest.TestCase):
    def test_plugin_manifest_contract(self) -> None:
        manifest_path = PLUGIN_DIR / "kimi.plugin.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "teamup-worker")
        self.assertEqual(manifest["version"], "0.9.2")
        self.assertEqual(manifest["license"], "LicenseRef-MITNC-1.0")
        self.assertIsInstance(manifest.get("description"), str)
        self.assertTrue(manifest["description"].strip())
        self.assertEqual(manifest["skills"], "./skills/")
        self.assertEqual(manifest["interface"], {
            "displayName": "Team Up 自动接单",
            "shortDescription": "按端认领 Team Up 卡片、看门狗自动等待与原地热自修交付",
            "category": "Productivity",
        })
        server = manifest["mcpServers"]["teamup"]
        self.assertEqual(server["command"], "<PYTHON_EXE>")
        self.assertEqual(server["args"], ["-B", "-m", "teamupd.mcp_worker", "--role", "kimiwork"])
        self.assertIs(server["deferred"], False)
        self.assertEqual(server["toolTimeoutMs"], 660000)
        self.assertEqual(server["env"], {
            "PYTHONPATH": "<TEAMUP_SRC>",
            "PYTHONIOENCODING": "utf-8",
        })

    def test_watchdog_skill_documents_required_protocol(self) -> None:
        skill_path = PLUGIN_DIR / "skills" / "teamup-watchdog" / "SKILL.md"
        self.assertTrue(skill_path.is_file())
        text = skill_path.read_text(encoding="utf-8")
        for token in (
            "name: teamup-watchdog",
            "description: 按端认领 Team Up 卡片、看门狗自动等待与原地热自修交付",
            "eligibleRoles",
            "<WORKER_ROLE>",
            "绝不抢占无头 CLI 默认池卡片",
            "按完整名称直接调用",
            "select_tools",
            "<tools_added>",
            "不重复选择",
            "Already available",
            "不猜名",
            "teamup_wait_for_card(timeout_sec=300, auto_claim=True)",
            "card.dispatchId",
            "card.worktreePath",
            "card.paths",
            "card.summary",
            "card.verifyCommands",
            "card.artifactType",
            "card.issueVersion",
            "card.confirmedDecisions",
            "card.artifactSpec",
            "card.workspacePath",
            "`code` 卡片",
            "`file` / `controlled_op` 卡片",
            "`consult` / `research` 非代码只读卡片",
            "worktreePath",
            "paths",
            "teamup_release_card",
            "teamup_heartbeat(dispatch_id, message)",
            "teamup_submit_card(dispatch_id, summary, passed=True)",
            "retryInPlace: true",
            "outOfScopePaths",
            "verifyFailure",
            "最多 3 次提交",
            "automation",
            "5-10 分钟",
            "teamup_wait_for_card(timeout_sec=60, auto_claim=True)",
            "无单秒退不占上下文",
            "当前积压",
        ):
            with self.subTest(token=token):
                self.assertIn(token, text)
        self.assertNotIn("mcp__", text)
        self.assertNotIn("若当前会话启用了 `select_tools`", text)
        self.assertIn("```text", text)

    def test_root_skill_adds_kimiwork_routing_note_and_v073_header(self) -> None:
        text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("对齐版本**：`v0.9.2`", text)
        self.assertIn(
            '如需派给 Kimi Work 等桌面端 MCP 接单，在 `eligibleRoles` 中显式写 `["kimiwork"]`'
            "（按端精确归属，默认池不包含 `kimiwork`）",
            text,
        )


class InstallKimiWorkPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _assert_skill_role_binding(self, skill_text: str, role: str) -> None:
        self.assertNotIn("<WORKER_ROLE>", skill_text)
        self.assertIn(f"`eligibleRoles` 显式指派给 `{role}` 的卡片", skill_text)
        self.assertIn(f"默认池不包含 `{role}`", skill_text)
        self.assertIn(f"若拿到的卡片未显式包含 `{role}`", skill_text)
        self.assertIn(f"不属于 `{role}` 的卡片", skill_text)
        self.assertIn("Kimi Work", skill_text)
        self.assertIn("kimi.plugin.json", skill_text)
        self.assertIn("automation", skill_text)
        other = "desktopqa" if role == "kimiwork" else "kimiwork"
        for contradiction in (
            f"显式指派给 `{other}`",
            f"默认池不包含 `{other}`",
            f"未显式包含 `{other}`",
            f"不属于 `{other}`",
        ):
            with self.subTest(contradiction=contradiction):
                self.assertNotIn(contradiction, skill_text)

    def _assert_rendered_role_files(self, out_dir: Path, role: str) -> None:
        manifest_text = (out_dir / "kimi.plugin.json").read_text(encoding="utf-8")
        self.assertIn('"--role"', manifest_text)
        manifest = json.loads(manifest_text)
        server = manifest["mcpServers"]["teamup"]
        args = server["args"]
        self.assertEqual(args[args.index("--role") + 1], role)
        self.assertEqual(args, ["-B", "-m", "teamupd.mcp_worker", "--role", role])
        self.assertEqual(manifest["name"], "teamup-worker")
        self.assertEqual(manifest["version"], "0.9.2")
        self.assertEqual(manifest["license"], "LicenseRef-MITNC-1.0")
        self.assertIs(server["deferred"], False)
        self.assertEqual(server["toolTimeoutMs"], 660000)
        rendered_skill = (out_dir / "skills" / "teamup-watchdog" / "SKILL.md").read_text(encoding="utf-8")
        self._assert_skill_role_binding(rendered_skill, role)

    def test_default_render_plugin_binds_kimiwork_role_in_manifest_and_skill(self) -> None:
        module = _load_installer_module()
        manifest, files = module.render_plugin("kimiwork")
        self.assertEqual(
            manifest["mcpServers"]["teamup"]["args"],
            ["-B", "-m", "teamupd.mcp_worker", "--role", "kimiwork"],
        )
        self.assertEqual(set(files), {"kimi.plugin.json", "skills/teamup-watchdog/SKILL.md"})
        skill = files["skills/teamup-watchdog/SKILL.md"].decode("utf-8")
        self._assert_skill_role_binding(skill, "kimiwork")
        default_manifest, default_files = module.render_plugin()
        self.assertEqual(
            default_manifest["mcpServers"]["teamup"]["args"],
            manifest["mcpServers"]["teamup"]["args"],
        )
        self.assertEqual(default_files, files)

        out_dir = self.tmp / "default-role-render"
        proc = _run_installer(["--out-dir", str(out_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        self.assertEqual(summary["role"], "kimiwork")
        self._assert_rendered_role_files(out_dir, "kimiwork")

    def test_custom_render_plugin_desktopqa_binds_skill_without_kimiwork_contradictions(self) -> None:
        module = _load_installer_module()
        manifest, files = module.render_plugin("desktopqa")
        self.assertEqual(
            manifest["mcpServers"]["teamup"]["args"],
            ["-B", "-m", "teamupd.mcp_worker", "--role", "desktopqa"],
        )
        self.assertEqual(set(files), {"kimi.plugin.json", "skills/teamup-watchdog/SKILL.md"})
        skill = files["skills/teamup-watchdog/SKILL.md"].decode("utf-8")
        self._assert_skill_role_binding(skill, "desktopqa")
        self.assertIn("desktopqa", skill)
        self.assertNotIn("kimiwork", skill)
        for contradiction in (
            "显式指派给 `kimiwork`",
            "默认池不包含 `kimiwork`",
            "未显式包含 `kimiwork`",
            "不属于 `kimiwork`",
        ):
            with self.subTest(contradiction=contradiction):
                self.assertNotIn(contradiction, skill)

        out_dir = self.tmp / "desktopqa-role-render"
        proc = _run_installer(["--out-dir", str(out_dir), "--role", "desktopqa"])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        self.assertEqual(summary["role"], "desktopqa")
        self._assert_rendered_role_files(out_dir, "desktopqa")
        self.assertEqual(
            sorted(f.name for f in out_dir.rglob("*") if f.is_file()),
            ["SKILL.md", "kimi.plugin.json"],
        )
        self.assertTrue((out_dir / "skills" / "teamup-watchdog" / "SKILL.md").is_file())

    def test_render_out_dir_replaces_placeholders_and_uses_real_paths(self) -> None:
        out_dir = self.tmp / "rendered"
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "ascii"
        proc = _run_installer(["--out-dir", str(out_dir)], env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["role"], "kimiwork")
        self.assertEqual(summary["plugin"], "teamup-worker")
        self.assertEqual(summary["version"], "0.9.2")
        self.assertEqual(Path(summary["outDir"]), out_dir.resolve())
        self.assertIn("kimi.plugin.json", summary["files"])
        self.assertIn("skills/teamup-watchdog/SKILL.md", summary["files"])

        manifest_text = (out_dir / "kimi.plugin.json").read_text(encoding="utf-8")
        self.assertNotIn("<PYTHON_EXE>", manifest_text)
        self.assertNotIn("<TEAMUP_SRC>", manifest_text)
        manifest = json.loads(manifest_text)
        server = manifest["mcpServers"]["teamup"]
        expected_python = "python" if os.name == "nt" else ("python3" if shutil.which("python3") else "python")
        self.assertEqual(server["command"], expected_python)
        self.assertFalse(Path(server["command"]).is_absolute())
        self.assertNotIn("/", server["command"])
        self.assertNotIn("\\", server["command"])
        self.assertEqual(server["args"], ["-B", "-m", "teamupd.mcp_worker", "--role", "kimiwork"])
        self.assertEqual(server["env"]["PYTHONPATH"], str((ROOT / "src").resolve()))
        self.assertTrue(Path(server["env"]["PYTHONPATH"]).is_absolute())
        self.assertEqual(server["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(manifest["name"], "teamup-worker")
        self.assertEqual(manifest["version"], "0.9.2")
        self.assertEqual(manifest["license"], "LicenseRef-MITNC-1.0")
        self.assertEqual(manifest["description"], "按端认领 Team Up 卡片、看门狗自动等待与原地热自修交付")
        self.assertEqual(manifest["interface"]["displayName"], "Team Up 自动接单")
        self.assertIs(server["deferred"], False)
        self.assertEqual(server["toolTimeoutMs"], 660000)

        rendered_skill = (out_dir / "skills" / "teamup-watchdog" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("teamup_wait_for_card(timeout_sec=300, auto_claim=True)", rendered_skill)

    def test_role_override_reuses_template_for_other_desktop_hosts(self) -> None:
        out_dir = self.tmp / "codex-out"
        proc = _run_installer(["--out-dir", str(out_dir), "--role", "codex"])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        self.assertEqual(summary["role"], "codex")
        manifest = json.loads((out_dir / "kimi.plugin.json").read_text(encoding="utf-8"))
        args = manifest["mcpServers"]["teamup"]["args"]
        self.assertEqual(args[args.index("--role") + 1], "codex")
        self.assertEqual(args[:4], ["-B", "-m", "teamupd.mcp_worker", "--role"])

    def test_default_out_dir_is_temporary_directory(self) -> None:
        proc = _run_installer([])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        out_dir = Path(summary["outDir"])
        self.addCleanup(shutil.rmtree, out_dir, True)
        self.assertTrue(out_dir.is_dir())
        self.assertTrue((out_dir / "kimi.plugin.json").is_file())
        self.assertTrue((out_dir / "skills" / "teamup-watchdog" / "SKILL.md").is_file())

    def test_print_mcp_json_outputs_pasteable_fragment(self) -> None:
        proc = _run_installer(["--print-mcp-json", "--role", "kimiwork"])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        payload = _decode_json_stdout(proc)
        self.assertEqual(list(payload), ["mcpServers"])
        server = payload["mcpServers"]["teamup"]
        expected_python = "python" if os.name == "nt" else ("python3" if shutil.which("python3") else "python")
        self.assertEqual(server["command"], expected_python)
        self.assertFalse(Path(server["command"]).is_absolute())
        self.assertEqual(server["args"], ["-B", "-m", "teamupd.mcp_worker", "--role", "kimiwork"])
        self.assertIs(server["deferred"], False)
        self.assertEqual(server["env"], {
            "PYTHONPATH": str((ROOT / "src").resolve()),
            "PYTHONIOENCODING": "utf-8",
        })

    def test_install_dir_syncs_plugin_files_without_touching_unrelated_content(self) -> None:
        out_dir = self.tmp / "rendered-sync"
        install_dir = self.tmp / "kimi-plugins" / "teamup-worker"
        install_dir.mkdir(parents=True)
        credentials = install_dir / "credentials.json"
        credentials.write_text('{"token":"keep-me"}', encoding="utf-8")
        unrelated = install_dir / "user-notes.md"
        unrelated.write_text("do not touch\n", encoding="utf-8")
        nested = install_dir / "skills" / "other-skill" / "SKILL.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("other skill\n", encoding="utf-8")

        proc = _run_installer([
            "--out-dir", str(out_dir),
            "--install-kimiwork-dir", str(install_dir),
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        self.assertTrue(summary["ok"])
        self.assertEqual(Path(summary["installDir"]), install_dir.resolve())
        self.assertEqual(
            sorted(summary["installedFiles"]),
            ["kimi.plugin.json", "skills/teamup-watchdog/SKILL.md"],
        )
        self.assertEqual(
            (install_dir / "kimi.plugin.json").read_bytes(),
            (out_dir / "kimi.plugin.json").read_bytes(),
        )
        self.assertEqual(
            (install_dir / "skills" / "teamup-watchdog" / "SKILL.md").read_bytes(),
            (out_dir / "skills" / "teamup-watchdog" / "SKILL.md").read_bytes(),
        )
        self.assertEqual(credentials.read_text(encoding="utf-8"), '{"token":"keep-me"}')
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "do not touch\n")
        self.assertEqual(nested.read_text(encoding="utf-8"), "other skill\n")

    def test_install_dir_without_out_dir_renders_to_temp_and_syncs(self) -> None:
        install_dir = self.tmp / "direct-install"
        proc = _run_installer(["--install-kimiwork-dir", str(install_dir), "--role", "codebuddy"])
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        summary = _decode_json_stdout(proc)
        out_dir = Path(summary["outDir"])
        self.addCleanup(shutil.rmtree, out_dir, True)
        self.assertTrue(out_dir.is_dir())
        manifest = json.loads((install_dir / "kimi.plugin.json").read_text(encoding="utf-8"))
        args = manifest["mcpServers"]["teamup"]["args"]
        self.assertEqual(args[args.index("--role") + 1], "codebuddy")
        self.assertTrue((install_dir / "skills" / "teamup-watchdog" / "SKILL.md").is_file())

    def test_invalid_role_and_file_install_target_fail_with_json_error(self) -> None:
        bad_role = _run_installer(["--role", "bad role", "--out-dir", str(self.tmp / "bad")])
        self.assertNotEqual(bad_role.returncode, 0)
        payload = json.loads(bad_role.stderr.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("invalid role", payload["error"])
        self.assertFalse((self.tmp / "bad").exists())

        target_file = self.tmp / "not-a-dir.txt"
        target_file.write_text("x", encoding="utf-8")
        bad_target = _run_installer([
            "--out-dir", str(self.tmp / "ok-out"),
            "--install-kimiwork-dir", str(target_file),
        ])
        self.assertNotEqual(bad_target.returncode, 0)
        payload = json.loads(bad_target.stderr.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("not a directory", payload["error"])
        self.assertEqual(target_file.read_text(encoding="utf-8"), "x")

    def test_installer_rejects_uppercase_role_kimiwork(self) -> None:
        out_dir = self.tmp / "uppercase-role"
        proc = _run_installer(["--role", "KimiWork", "--out-dir", str(out_dir)])
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stderr.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("invalid role", payload["error"])
        self.assertFalse(out_dir.exists())

    def test_resolve_python_command_is_bare_path_command_on_windows_and_posix(self) -> None:
        from unittest import mock

        module = _load_installer_module()
        with mock.patch.object(module.os, "name", "nt"):
            self.assertEqual(module._resolve_python_command(), "python")
        with mock.patch.object(module.os, "name", "posix"), mock.patch.object(
            module.shutil, "which", return_value="/usr/bin/python3"
        ):
            self.assertEqual(module._resolve_python_command(), "python3")
        with mock.patch.object(module.os, "name", "posix"), mock.patch.object(
            module.shutil, "which", return_value=None
        ):
            self.assertEqual(module._resolve_python_command(), "python")


class TeamUpCliRoleOptionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "teamup_cli_v073_plugin_ui", ROOT / "scripts" / "teamup_cli.py",
        )
        assert spec and spec.loader
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_dispatch_help_allows_kimiwork_eligible_role(self) -> None:
        with self.assertRaises(self.mod.HelpRequested) as raised:
            self.mod.parser().parse_args(["dispatch", "--help"])
        help_text = str(raised.exception)
        self.assertIn("JSON Schema", help_text)
        marker = "JSON Schema\n"
        start = help_text.index(marker) + len(marker)
        end = help_text.index("\n最小双端示例\n", start)
        schema = json.loads(help_text[start:end])
        eligible_roles = schema["properties"]["cards"]["items"]["properties"]["eligibleRoles"]["items"]["enum"]
        self.assertIn("kimiwork", eligible_roles)

    def test_retry_card_exclude_role_accepts_kimiwork(self) -> None:
        args = self.mod.parser().parse_args([
            "task", "retry-card",
            "--task", "TASK-01234567",
            "--card", "c1",
            "--exclude-role", "kimiwork",
        ])
        self.assertEqual(args.exclude_role, "kimiwork")


class WorkbenchQuotaAndOpsUiTests(unittest.TestCase):
    def test_kimiwork_quota_card_renders_official_subscription_link_regardless_of_provider_switch(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const workbench = fs.readFileSync(process.argv[1], "utf8");
function sourceBetween(start, end) {
  const from = workbench.indexOf(start);
  assert.ok(from >= 0, `missing source start: ${start}`);
  const to = workbench.indexOf(end, from);
  assert.ok(to > from, `missing source end: ${end}`);
  return workbench.slice(from, to);
}
const renderSrc = sourceBetween("  function renderQuotaPoolView(poolsData) {", "  function renderQuotaDashboard() {");

const testSource = `
function makeClassList() {
  const values = new Set();
  return {
    add(...items) { items.forEach((item) => values.add(item)); },
    remove(...items) { items.forEach((item) => values.delete(item)); },
    contains(item) { return values.has(item); },
    toggle(item, force) {
      const on = force === undefined ? !values.has(item) : Boolean(force);
      if (on) values.add(item); else values.delete(item);
      return on;
    },
  };
}
function makeElement(tag = "div", text = "", className = "") {
  const classes = makeClassList();
  String(className).split(/\\s+/).filter(Boolean).forEach((item) => classes.add(item));
  const attributes = new Map();
  return {
    tag,
    tagName: String(tag).toUpperCase(),
    textContent: String(text),
    className: String(className),
    classList: classes,
    children: [],
    dataset: {},
    disabled: false,
    hidden: false,
    open: false,
    setAttribute(key, value) { attributes.set(key, String(value)); },
    getAttribute(key) {
      if (attributes.has(key)) return attributes.get(key);
      const value = this[key];
      return value == null ? null : String(value);
    },
    addEventListener() {},
    append(...items) { this.children.push(...items.filter(Boolean)); },
    prepend(...items) { this.children.unshift(...items.filter(Boolean)); },
    replaceChildren(...items) { this.children = items.filter(Boolean); },
    querySelectorAll() { return []; },
  };
}
function node(tag, text = "", className = "") { return makeElement(tag, text, className); }
function walk(item, out = []) {
  if (!item || typeof item !== "object") return out;
  out.push(item);
  for (const child of item.children || []) walk(child, out);
  return out;
}
function textOf(item) {
  return String(item?.textContent || "") + (item?.children || []).map(textOf).join(" ");
}
let latestOpsCard = {
  capabilities: {
    providerSwitch: { wired: false },
    kimiRenewal: { wired: false, supported: false },
  },
};
const openQuotaProviders = new Set();
const quotaCardsGrid = makeElement();
const quotaSyncNote = null;
const sidebarQuotaPill = null;
const quotaSummaryGrid = null;
const quotaBindingsCard = null;
const quotaBindingsList = null;
const modelsCatalog = {};
const liveProvidersByRole = {};
const pendingProviderSwitches = [];
const poolLoginActivity = new Map();
const lastKimiSamples = new Map();
const reauthRoles = new Set();
function normalizeQuotaPoolsArray(value) { return Array.isArray(value) ? value : []; }
function validPoolSubPools(pool) { return Array.isArray(pool?.subPools) ? pool.subPools : []; }
function dynamicModeRoles() { return ["kimicode", "kimiwork", "codex"]; }
function humanRoleName(role) { return role; }
function minPoolPct() { return null; }
function formatShortTime() { return ""; }
function agentAvatar() { return makeElement("span"); }
function quotaTrack() { return makeElement("progress"); }
function validQuotaRatio() { return null; }
function shortModelLabel() { return "默认"; }
function quotaSwitchButton() { return makeElement("button"); }
function selectPoolSubPoolsForModel() { return []; }
function modelEffortText() { return ""; }
function canUseKimiRenewal() { return false; }
function kimiRenewalPending() { return false; }

${renderSrc}

function renderKimiWorkCard(providerSwitchWired) {
  latestOpsCard = {
    capabilities: {
      providerSwitch: { wired: providerSwitchWired },
      kimiRenewal: { wired: false, supported: false },
    },
  };
  quotaCardsGrid.replaceChildren();
  renderQuotaPoolView({
    pools: [{
      id: "pool-kimiwork",
      provider: "kimiwork",
      reauthRole: "kimiwork",
      account: "KIMIWORK_ACCOUNT",
      status: "ok",
    }],
    bindings: { kimiwork: "pool-kimiwork" },
  });
  const articles = walk(quotaCardsGrid).filter((item) => item.tagName === "ARTICLE");
  return articles.find((item) => textOf(item).includes("KIMIWORK_ACCOUNT"));
}

for (const wired of [false, true]) {
  const card = renderKimiWorkCard(wired);
  assert.ok(card, "missing kimiwork quota card for wired=" + wired);
  const links = walk(card).filter((item) => item.tagName === "A" && textOf(item) === "查看官方订阅页");
  assert.strictEqual(links.length, 1, "expected one subscription link for wired=" + wired);
  const link = links[0];
  assert.strictEqual(link.href, "${SUBSCRIPTION_URL}");
  assert.strictEqual(link.target, "_blank");
  assert.strictEqual(link.rel, "noopener noreferrer");
  assert.strictEqual(link.getAttribute("href"), "${SUBSCRIPTION_URL}");
  assert.strictEqual(link.getAttribute("target"), "_blank");
  assert.strictEqual(link.getAttribute("rel"), "noopener noreferrer");
  const classes = String(link.className).split(/\\s+/);
  assert.ok(classes.includes("button"), "missing button class");
  assert.ok(classes.includes("button-secondary"), "missing button-secondary class");
  assert.ok(!walk(card).some((item) => item.tagName === "BUTTON" && textOf(item) === "查看官方订阅页"));
}
console.log("V073_QUOTA_CARD_VM_OK");
`;

assert.ok(!workbench.includes("/api/ops/kimi-subscription"), "dead legacy subscription endpoint still referenced");
vm.runInNewContext(testSource, { console, assert, Map, Set, JSON, Object, Array, String, Number, Boolean, RegExp, Promise, Error });
""".replace("${SUBSCRIPTION_URL}", SUBSCRIPTION_URL)
        result = subprocess.run(
            ["node", "-e", script, str(WORKBENCH)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        self.assertEqual(
            result.returncode, 0,
            f"Node VM quota card test failed:\nOUT:{result.stdout}\nERR:{result.stderr}",
        )
        self.assertIn("V073_QUOTA_CARD_VM_OK", result.stdout)

    def test_render_ops_card_shows_kimiwork_mcp_watchdog_state(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const workbench = fs.readFileSync(process.argv[1], "utf8");
function sourceBetween(start, end) {
  const from = workbench.indexOf(start);
  assert.ok(from >= 0, `missing source start: ${start}`);
  const to = workbench.indexOf(end, from);
  assert.ok(to > from, `missing source end: ${end}`);
  return workbench.slice(from, to);
}
const renderSrc = sourceBetween("  function renderOpsCard(card) {", "  let latestRewireStatus = null;");

const testSource = `
function makeEl(tag, text, className) {
  const attrs = new Map();
  const classes = new Set(String(className || "").split(/\\s+/).filter(Boolean));
  const el = {
    tag,
    tagName: String(tag).toUpperCase(),
    textContent: text == null ? "" : String(text),
    className: className || "",
    children: [],
    listeners: {},
    dataset: {},
    classList: {
      add(...items) { items.forEach((item) => classes.add(item)); },
      remove(...items) { items.forEach((item) => classes.delete(item)); },
      contains(item) { return classes.has(item); },
      toggle(item, force) {
        const on = force === undefined ? !classes.has(item) : Boolean(force);
        if (on) classes.add(item); else classes.delete(item);
        return on;
      },
    },
    disabled: false,
    hidden: false,
    type: "",
    value: "",
    open: false,
    setAttribute(key, value) { attrs.set(key, String(value)); },
    getAttribute(key) { return attrs.has(key) ? attrs.get(key) : null; },
    append(...kids) { for (const kid of kids) if (kid != null) el.children.push(kid); },
    prepend(...kids) { el.children.unshift(...kids.filter((kid) => kid != null)); },
    replaceChildren(...kids) { el.children = kids.filter((kid) => kid != null); },
    addEventListener(type, fn) { (el.listeners[type] || (el.listeners[type] = [])).push(fn); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
  return el;
}
const node = (tag, text, className) => makeEl(tag, text, className);
let opsStatusCard = makeEl("div", "", "ops-status-card");
let opsRebindRequestBtn = null;
let opsRebindRoleSelect = null;
let opsRebindTargetInput = null;
let opsAdminFeedback = null;
let opsRefreshBtn = null;
const opsStatusMsg = null;
let sidebarOpsPill = null;
const opsOverallLabels = {};
const opsHostLabels = { ready: ["就绪", "ok"], missing: ["未配置", "danger"] };
const cliRepinSending = new Map();
let hostsCatalog = null;
let reloadingHostsCatalog = false;
let activeView = "ops";
let activeDrawer = "ops";
const opsDrawer = { hidden: false };
let latestOpsCard = null;
let latestUpgradeStatus = null;
let latestRewireStatus = null;
let apiHandler = async () => ({ ok: true, status: 200, data: { ok: true } });
async function apiJson(url, options = {}) { return apiHandler(url, options); }
function showToast() {}
async function loadOpsStatus() {}
async function loadHostsCatalog() { return null; }
async function loadHostModes() {}
async function loadModelsCatalog() {}
function renderQuotaDashboard() {}
function renderActiveWorkspace() {}
function syncReviewRunButtonState() {}
function syncOpsRebindZcodeOption() {}
function svgIcon() { return makeEl("svg"); }
function cliHealthLine() { return ""; }
function requestCliRepin() {}
function activeDisplayRoles(extraSources = []) {
  const out = [];
  const hosts = extraSources[0] || {};
  for (const [id, info] of Object.entries(hosts)) {
    out.push([id, String(info?.label || id)]);
  }
  return out;
}
function walk(el, out = []) {
  if (!el || typeof el !== "object") return out;
  out.push(el);
  for (const child of el.children || []) walk(child, out);
  return out;
}
function renderCardText(hosts) {
  opsStatusCard.replaceChildren();
  const card = {
    overallStatus: "healthy",
    servicesOk: true,
    deploymentId: "TEAMUP-V082-LOCAL",
    hosts,
    capabilities: { providerSwitch: { wired: true } },
  };
  latestOpsCard = card;
  renderOpsCard(card);
  return walk(opsStatusCard).map((el) => el.textContent || "").join(" | ");
}

${renderSrc}

let text = renderCardText({
  kimiwork: {
    status: "ready",
    label: "Kimi Work",
    reason: "",
    suggestedAction: "none",
    mcp: { mcpConnected: true, activeWatchers: 2, activeLeases: 3 },
  },
});
assert.ok(text.includes("MCP 看门狗在线（监听 2 · 执行中 3）"), text);
assert.ok(!text.includes("MCP 看门狗待连接"), text);

text = renderCardText({
  kimiwork: {
    status: "ready",
    label: "Kimi Work",
    suggestedAction: "none",
    mcp: { mcpConnected: false, activeWatchers: 5, activeLeases: 1 },
  },
});
assert.ok(text.includes("MCP 看门狗待连接"), text);
assert.ok(!text.includes("MCP 看门狗在线"), text);

text = renderCardText({
  kimiwork: {
    status: "ready",
    label: "Kimi Work",
    suggestedAction: "none",
    mcp: { mcpConnected: true },
  },
});
assert.ok(text.includes("MCP 看门狗在线（监听 0 · 执行中 0）"), text);

text = renderCardText({
  kimiwork: { status: "ready", label: "Kimi Work", suggestedAction: "none" },
});
assert.ok(!text.includes("MCP 看门狗"), text);

text = renderCardText({
  codex: {
    status: "ready",
    label: "Codex",
    suggestedAction: "none",
    mcp: { mcpConnected: true, activeWatchers: 1, activeLeases: 1 },
  },
});
assert.ok(!text.includes("MCP 看门狗"), text);

console.log("V073_OPS_CARD_VM_OK");
`;

vm.runInNewContext(testSource, { console, assert, Map, Set, JSON, Object, Array, String, Number, Boolean, RegExp, Promise, Error, Date });
"""
        result = subprocess.run(
            ["node", "-e", script, str(WORKBENCH)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        self.assertEqual(
            result.returncode, 0,
            f"Node VM ops card test failed:\nOUT:{result.stdout}\nERR:{result.stderr}",
        )
        self.assertIn("V073_OPS_CARD_VM_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
