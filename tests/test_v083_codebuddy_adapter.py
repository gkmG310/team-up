"""Offline unit tests for CodeBuddy CLI adapter, registry, model probe, cli_versions, and workbench UI."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from teamupd.adapters.base import HostCliInfo
from teamupd.adapters.codebuddy import CodeBuddyAdapter
from teamupd.adapters.registry import (
    AdapterRegistry,
    BUILTIN_ADAPTER_CLASSES,
    CORE_BUILTIN_ROLES,
)
from teamupd.cli_versions import CLI_MIN_VERSIONS, evaluate_cli_version
from trisession.model_probe import _probe_codebuddy, probe_host_models


REPO_ROOT = Path(__file__).resolve().parents[1]


class TestCodeBuddyAdapter(unittest.TestCase):
    def test_build_argv_read_only_and_writable_and_options(self) -> None:
        adapter = CodeBuddyAdapter()
        cli = HostCliInfo(role="codebuddy", configured=True, exe="/usr/local/bin/codebuddy", status="ready")
        ws = Path("/tmp/demo-ws")

        argv_rw = adapter.build_argv(cli, workspace=ws, prompt="fix bug")
        self.assertEqual(
            argv_rw,
            [
                "/usr/local/bin/codebuddy",
                "-p",
                "fix bug",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-mode",
                "bypassPermissions",
            ],
        )

        argv_ro = adapter.build_argv(
            cli,
            workspace=ws,
            prompt="review code",
            model="claude-4.5-sonnet",
            resume_session_id="sess-42",
            read_only=True,
        )
        self.assertEqual(
            argv_ro,
            [
                "/usr/local/bin/codebuddy",
                "-p",
                "review code",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-mode",
                "plan",
                "--model",
                "claude-4.5-sonnet",
                "--resume",
                "sess-42",
            ],
        )

        cli_node = HostCliInfo(
            role="codebuddy",
            configured=True,
            exe="C:/Program Files/nodejs/node.exe",
            status="ready",
            extra={"entry_js": "C:/npm/node_modules/@tencent-ai/codebuddy-code/cli.js"},
        )
        argv_node = adapter.build_argv(cli_node, workspace=ws, prompt="hello")
        self.assertEqual(argv_node[:2], ["C:/Program Files/nodejs/node.exe", "C:/npm/node_modules/@tencent-ai/codebuddy-code/cli.js"])
        self.assertEqual(
            adapter.build_version_argv(cli_node),
            ["C:/Program Files/nodejs/node.exe", "C:/npm/node_modules/@tencent-ai/codebuddy-code/cli.js", "--version"],
        )

    def test_is_terminal_event_and_parse_output_success_and_error(self) -> None:
        adapter = CodeBuddyAdapter()
        self.assertTrue(adapter.is_terminal_event({"type": "result", "result": "ok"}))
        self.assertFalse(adapter.is_terminal_event({"type": "assistant", "message": {}}))

        ok_stdout = "\n".join([
            json.dumps({"type": "assistant", "message": {"model": "deepseek-v3.2", "content": [{"type": "text", "text": "working"}]}}),
            json.dumps({"type": "result", "subtype": "success", "session_id": "cb-sess-1", "result": "all tests passed"}),
        ]).encode("utf-8")
        completed, sid, model, summary = adapter.parse_output(ok_stdout)
        self.assertTrue(completed)
        self.assertEqual(sid, "cb-sess-1")
        self.assertEqual(model, "deepseek-v3.2")
        self.assertEqual(summary, "all tests passed")

        err_is_error = "\n".join([
            json.dumps({"type": "result", "is_error": True, "session_id": "cb-sess-2", "result": "boom"}),
        ]).encode("utf-8")
        completed2, sid2, _model2, summary2 = adapter.parse_output(err_is_error)
        self.assertFalse(completed2)
        self.assertEqual(sid2, "cb-sess-2")
        self.assertEqual(summary2, "")

        err_subtype = "\n".join([
            json.dumps({"type": "result", "subtype": "error_during_execution", "session_id": "cb-sess-3"}),
        ]).encode("utf-8")
        completed3, sid3, _model3, _summary3 = adapter.parse_output(err_subtype)
        self.assertFalse(completed3)
        self.assertEqual(sid3, "cb-sess-3")

    def test_registry_registers_codebuddy_without_changing_core_roles(self) -> None:
        self.assertIn(CodeBuddyAdapter, BUILTIN_ADAPTER_CLASSES)
        self.assertEqual(
            CORE_BUILTIN_ROLES,
            ("codex", "antigravity", "opencode", "kimicode", "zcode", "dsh"),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            registry = AdapterRegistry(config_path=Path(tmpdir) / "nonexistent-hosts.json")
            adapter = registry.get("codebuddy")
            self.assertIsNotNone(adapter)
            assert adapter is not None
            self.assertEqual(adapter.role, "codebuddy")
            self.assertEqual(adapter.label, "CodeBuddy")
            self.assertEqual(adapter.badge, "CB")
            self.assertTrue(adapter.builtin)
            self.assertFalse(adapter.capabilities.lead)
            self.assertTrue(adapter.capabilities.worker)
            self.assertTrue(adapter.capabilities.resume_session)
            self.assertTrue(adapter.capabilities.model_override)
            self.assertFalse(adapter.capabilities.effort_override)
            self.assertEqual(adapter.capabilities.priority_rank, 36)

    def test_cli_versions_supports_codebuddy(self) -> None:
        self.assertIn("codebuddy", CLI_MIN_VERSIONS)
        ok_eval = evaluate_cli_version("codebuddy", "2.191.3")
        self.assertEqual(ok_eval["status"], "ok")
        self.assertFalse(ok_eval["blocked"])

        missing_eval = evaluate_cli_version("codebuddy", "")
        self.assertEqual(missing_eval["status"], "unverified")
        self.assertFalse(missing_eval["blocked"])

    def test_probe_codebuddy_merges_and_redacts_secrets(self) -> None:
        secret_key = "sk-cb-SUPERSECRET-99999999"
        secret_url = "https://private-proxy.internal.example/v1/secret-path"
        secret_header = "Bearer top-secret-header-token"

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            cb_dir = home / ".codebuddy"
            cb_dir.mkdir(parents=True, exist_ok=True)
            (cb_dir / "settings.json").write_text(
                json.dumps({"model": "glm-4.7-cb", "apiKey": secret_key, "url": secret_url}),
                encoding="utf-8",
            )
            (cb_dir / "models.json").write_text(
                json.dumps({
                    "models": [
                        {
                            "id": "deepseek-v3.2",
                            "name": "DeepSeek V3.2",
                            "vendor": "deepseek",
                            "apiKey": secret_key,
                            "url": secret_url,
                            "headers": {"Authorization": secret_header},
                            "reasoning": {"supportedEfforts": ["low", "medium", "high"]},
                        },
                        {
                            "id": "glm-4.7-cb",
                            "name": "GLM 4.7 CB",
                            "vendor": "zhipu",
                            "apiKey": secret_key,
                            "url": secret_url,
                            "reasoning": {"supportedEfforts": ["medium", "high"]},
                        },
                    ]
                }),
                encoding="utf-8",
            )
            help_text = (
                "Options:\n"
                "  --model <model>  Model to use. Currently supported: (deepseek-v3.2, claude-4.5-sonnet, gpt-5.3)\n"
            )
            res = _probe_codebuddy(home, help_text=help_text, run_subprocess=False)
            self.assertEqual(res["defaultModel"], "glm-4.7-cb")
            self.assertEqual(res["cliFlag"], "--model")
            self.assertTrue(res["supportsCliOverride"])
            self.assertFalse(res["stale"])
            self.assertIn("codebuddy_settings", res["source"])
            self.assertIn("codebuddy_models", res["source"])
            self.assertIn("codebuddy_help", res["source"])

            ids = [m["id"] for m in res["availableModels"]]
            self.assertEqual(ids, ["glm-4.7-cb", "deepseek-v3.2", "claude-4.5-sonnet", "gpt-5.3"])
            by_id = {m["id"]: m for m in res["availableModels"]}
            self.assertEqual(by_id["deepseek-v3.2"]["efforts"], ["low", "medium", "high"])
            self.assertEqual(by_id["deepseek-v3.2"]["vendor"], "deepseek")
            self.assertEqual(by_id["deepseek-v3.2"]["name"], "DeepSeek V3.2")
            self.assertEqual(by_id["glm-4.7-cb"]["efforts"], ["medium", "high"])

            serialized = json.dumps(res, ensure_ascii=False)
            self.assertNotIn(secret_key, serialized)
            self.assertNotIn(secret_url, serialized)
            self.assertNotIn(secret_header, serialized)
            self.assertNotIn("apiKey", serialized)
            self.assertNotIn("headers", serialized)

            # Also verify probe_host_models exposes "codebuddy"
            full_probe = probe_host_models(home_dir=home, cc_switch_dir=home / ".cc-switch")
            self.assertIn("codebuddy", full_probe["roles"])
            self.assertEqual(full_probe["roles"]["codebuddy"]["defaultModel"], "glm-4.7-cb")
            full_serialized = json.dumps(full_probe["roles"]["codebuddy"], ensure_ascii=False)
            self.assertNotIn(secret_key, full_serialized)
            self.assertNotIn(secret_url, full_serialized)

    def test_workbench_js_contains_codebuddy_metadata(self) -> None:
        js_path = REPO_ROOT / "window" / "kimi_vendor" / "workbench.js"
        content = js_path.read_text(encoding="utf-8")
        self.assertIn("codebuddy", content)
        self.assertIn("CodeBuddy", content)
        self.assertIn('codebuddy: ["CodeBuddy", "CB"]', content)


if __name__ == "__main__":
    unittest.main()
