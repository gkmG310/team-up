"""Offline unit tests for CodeBuddy CLI adapter, registry, model probe, cli_versions, and workbench UI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from teamupd.adapters.base import HostCliInfo
from teamupd.adapters.codebuddy import CodeBuddyAdapter
from teamupd.adapters.registry import (
    AdapterRegistry,
    BUILTIN_ADAPTER_CLASSES,
    CORE_BUILTIN_ROLES,
)
from teamupd.cli_versions import CLI_MIN_VERSIONS, evaluate_cli_version
from trisession.model_probe import _clean_codebuddy_meta_str, _probe_codebuddy, probe_host_models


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
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-mode",
                "bypassPermissions",
                "-p",
                "--",
                "fix bug",
            ],
        )

        argv_ro = adapter.build_argv(
            cli,
            workspace=ws,
            prompt="--review code",
            model="claude-4.5-sonnet",
            resume_session_id="sess-42",
            read_only=True,
        )
        self.assertEqual(
            argv_ro,
            [
                "/usr/local/bin/codebuddy",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-mode",
                "plan",
                "--model",
                "claude-4.5-sonnet",
                "--resume",
                "sess-42",
                "-p",
                "--",
                "--review code",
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
            self.assertTrue(adapter.capabilities.effort_override)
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
            self.assertTrue(res["supportsEffortOverride"])
            self.assertIsNone(res["defaultEffort"])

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

            # Also verify probe_host_models exposes "codebuddy" without invoking real agy.exe
            fake_agy = {
                "defaultModel": None,
                "defaultDisplayName": None,
                "availableModels": [],
                "supportsCliOverride": False,
                "supportsEffortOverride": False,
                "cliFlag": None,
                "source": "unavailable",
                "stale": True,
            }
            with mock.patch("trisession.model_probe._probe_antigravity", return_value=fake_agy):
                full_probe = probe_host_models(home_dir=home, cc_switch_dir=home / ".cc-switch")
            self.assertIn("codebuddy", full_probe["roles"])
            self.assertEqual(full_probe["roles"]["codebuddy"]["defaultModel"], "glm-4.7-cb")
            self.assertTrue(full_probe["roles"]["codebuddy"]["supportsEffortOverride"])
            full_serialized = json.dumps(full_probe["roles"]["codebuddy"], ensure_ascii=False)
            self.assertNotIn(secret_key, full_serialized)
            self.assertNotIn(secret_url, full_serialized)

    def test_probe_codebuddy_effort_support_and_default_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            cb_dir = home / ".codebuddy"
            cb_dir.mkdir(parents=True, exist_ok=True)
            (cb_dir / "settings.json").write_text(
                json.dumps({"model": "glm-4.7-cb", "effort": "High"}),
                encoding="utf-8",
            )
            (cb_dir / "models.json").write_text(
                json.dumps({"models": [{"id": "glm-4.7-cb"}]}),
                encoding="utf-8",
            )
            res = _probe_codebuddy(home, help_text="", run_subprocess=False)
            self.assertEqual(res["defaultEffort"], "high")
            self.assertEqual(res["availableModels"][0]["efforts"], [])
            self.assertNotIn("supportedEfforts", res["availableModels"][0])
            self.assertFalse(res["supportsEffortOverride"])

            (cb_dir / "settings.json").write_text(
                json.dumps({"model": "glm-4.7-cb", "effort": "--bad", "reasoningEffort": "medium"}),
                encoding="utf-8",
            )
            (cb_dir / "models.json").write_text(
                json.dumps({
                    "models": [{
                        "id": "glm-4.7-cb",
                        "reasoning": {"supportedEfforts": ["low", "medium", "high"]},
                    }]
                }),
                encoding="utf-8",
            )
            res2 = _probe_codebuddy(home, help_text="", run_subprocess=False)
            self.assertEqual(res2["defaultEffort"], "medium")
            self.assertTrue(res2["supportsEffortOverride"])
            self.assertEqual(res2["availableModels"][0]["supportedEfforts"], ["low", "medium", "high"])

            (cb_dir / "settings.json").write_text(
                json.dumps({"model": "glm-4.7-cb", "effort": "ultra"}),
                encoding="utf-8",
            )
            (cb_dir / "models.json").write_text(
                json.dumps({"models": [{"id": "glm-4.7-cb", "reasoning": {"supportedEfforts": []}}]}),
                encoding="utf-8",
            )
            res3 = _probe_codebuddy(home, help_text="", run_subprocess=False)
            self.assertIsNone(res3["defaultEffort"])
            self.assertFalse(res3["supportsEffortOverride"])

    def test_probe_codebuddy_supported_efforts_filters_unsupported_levels(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            cb_dir = home / ".codebuddy"
            cb_dir.mkdir(parents=True, exist_ok=True)
            (cb_dir / "settings.json").write_text(
                json.dumps({"model": "cb-model-x", "effort": "none"}),
                encoding="utf-8",
            )
            (cb_dir / "models.json").write_text(
                json.dumps({
                    "models": [
                        {
                            "id": "cb-model-x",
                            "reasoning": {
                                "supportedEfforts": ["none", "minimal", "low", "medium", "high", "xhigh", "ultra", "max"]
                            },
                        },
                        {
                            "id": "cb-model-none-only",
                            "reasoning": {"supportedEfforts": ["none", "ultra"]},
                        },
                    ]
                }),
                encoding="utf-8",
            )
            res = _probe_codebuddy(home, help_text="", run_subprocess=False)
            models = {m["id"]: m for m in res["availableModels"]}
            self.assertEqual(
                models["cb-model-x"]["supportedEfforts"],
                ["minimal", "low", "medium", "high", "xhigh", "max"],
            )
            self.assertEqual(models["cb-model-x"]["efforts"], ["minimal", "low", "medium", "high", "xhigh", "max"])
            self.assertIsNone(res["defaultEffort"])
            self.assertNotIn("supportedEfforts", models["cb-model-none-only"])
            self.assertEqual(models["cb-model-none-only"]["efforts"], [])

    def test_build_argv_effort_override(self) -> None:
        adapter = CodeBuddyAdapter()
        cli = HostCliInfo(role="codebuddy", configured=True, exe="/usr/local/bin/codebuddy", status="ready")
        ws = Path("/tmp/demo-ws")

        argv = adapter.build_argv(cli, workspace=ws, prompt="hi", model="deepseek-v3.2", effort="high")
        model_idx = argv.index("--model")
        self.assertEqual(argv[model_idx:model_idx + 4], ["--model", "deepseek-v3.2", "--effort", "high"])
        self.assertEqual(argv[-3:], ["-p", "--", "hi"])

        argv_upper = adapter.build_argv(cli, workspace=ws, prompt="hi", effort="HIGH")
        effort_idx = argv_upper.index("--effort")
        self.assertEqual(argv_upper[effort_idx:effort_idx + 2], ["--effort", "high"])

        for valid in ("minimal", "low", "medium", "high", "xhigh", "max"):
            out = adapter.build_argv(cli, workspace=ws, prompt="hi", effort=valid)
            idx = out.index("--effort")
            self.assertEqual(out[idx:idx + 2], ["--effort", valid])

        for bad in ("--bad", "ultra", "", "  ", "high; rm -rf /", "high\x00"):
            with self.assertRaises(ValueError, msg=f"effort {bad!r} must be rejected"):
                adapter.build_argv(cli, workspace=ws, prompt="hi", effort=bad)

    def test_parse_output_preserves_earlier_system_session_id_and_rejects_error_subtypes(self) -> None:
        adapter = CodeBuddyAdapter()
        stdout = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "session_id": "sys-sess-99"}),
            json.dumps({"type": "assistant", "message": {"model": "claude-4.5-sonnet", "content": []}}),
            json.dumps({"type": "result", "subtype": "success", "result": "completed cleanly"}),
        ]).encode("utf-8")
        completed, sid, model, summary = adapter.parse_output(stdout)
        self.assertTrue(completed)
        self.assertEqual(sid, "sys-sess-99")
        self.assertEqual(model, "claude-4.5-sonnet")
        self.assertEqual(summary, "completed cleanly")

        for bad_subtype in ("error_budget", "error_unknown", "cancelled", "aborted", "timeout"):
            err_stdout = "\n".join([
                json.dumps({"type": "system", "session_id": f"sys-{bad_subtype}"}),
                json.dumps({"type": "result", "subtype": bad_subtype, "result": "partial"}),
            ]).encode("utf-8")
            done, err_sid, _m, err_summary = adapter.parse_output(err_stdout)
            self.assertFalse(done, f"subtype {bad_subtype!r} must not be treated as completed")
            self.assertEqual(err_sid, f"sys-{bad_subtype}")
            self.assertEqual(err_summary, "")

    def test_build_argv_rejects_option_injection_and_invalid_entry_js(self) -> None:
        adapter = CodeBuddyAdapter()
        cli = HostCliInfo(role="codebuddy", configured=True, exe="/usr/local/bin/codebuddy", status="ready")
        ws = Path("/tmp/demo-ws")

        with self.assertRaises(ValueError):
            adapter.build_argv(cli, workspace=ws, prompt="hi", model="--evil-flag")
        with self.assertRaises(ValueError):
            adapter.build_argv(cli, workspace=ws, prompt="hi", resume_session_id="-r")

        for bad_entry in (
            "relative/cli.js",
            r"\\server\share\cli.js",
            "/usr/local/bin/not-js.py",
            "/usr/local/bin/../evil/cli.js",
        ):
            bad_cli = HostCliInfo(
                role="codebuddy",
                configured=True,
                exe="/usr/bin/node",
                status="ready",
                extra={"entry_js": bad_entry},
            )
            with self.assertRaises(ValueError):
                adapter.build_argv(bad_cli, workspace=ws, prompt="hi")
            with self.assertRaises(ValueError):
                adapter.build_version_argv(bad_cli)

        # Reject symlink / reparse point entry_js
        with tempfile.TemporaryDirectory() as tmpdir:
            real_js = Path(tmpdir) / "real.js"
            real_js.write_text("console.log('ok');\n", encoding="utf-8")
            fake_lstat = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            orig_lstat = os.lstat

            def patched_lstat(path: Path | str, *args: object, **kwargs: object) -> os.stat_result:
                if Path(path) == real_js:
                    return fake_lstat
                return orig_lstat(path, *args, **kwargs)

            sym_cli = HostCliInfo(
                role="codebuddy",
                configured=True,
                exe="/usr/bin/node",
                status="ready",
                extra={"entry_js": str(real_js)},
            )
            with mock.patch("teamupd.adapters.codebuddy.os.lstat", side_effect=patched_lstat):
                with self.assertRaises(ValueError):
                    adapter.build_argv(sym_cli, workspace=ws, prompt="hi")

    def test_discover_exe_skips_symlink_and_reparse_point(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            if os.name == "nt":
                cand = home / ".local" / "bin" / "codebuddy.exe"
            else:
                cand = home / ".local" / "bin" / "codebuddy"
            cand.parent.mkdir(parents=True, exist_ok=True)
            cand.write_text("fake", encoding="utf-8")

            fake_reparse = SimpleNamespace(
                st_mode=stat.S_IFREG | 0o755,
                st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400),
            )
            orig_lstat = os.lstat

            def patched_lstat(path: Path | str, *args: object, **kwargs: object) -> object:
                if Path(path) == cand:
                    return fake_reparse
                return orig_lstat(path, *args, **kwargs)

            adapter = CodeBuddyAdapter()
            with (
                mock.patch("teamupd.adapters.codebuddy.Path.home", return_value=home),
                mock.patch("teamupd.adapters.codebuddy.os.lstat", side_effect=patched_lstat),
                mock.patch("teamupd.adapters.codebuddy.resolve_executable", return_value=""),
            ):
                exe, extra, reason = adapter.discover_exe()
            self.assertEqual(exe, "")
            self.assertEqual(extra, {})
            self.assertIn("codebuddy", reason.lower())

    def test_probe_codebuddy_subprocess_isolation_and_c1_bom_cleaning(self) -> None:
        # C1 control chars and U+2028/U+2029/U+FEFF must be stripped
        dirty = "\ufeffDeepSeek\x85 V3.2\u2028\u2029\x9b"
        self.assertEqual(_clean_codebuddy_meta_str(dirty), "DeepSeek V3.2")

        with tempfile.TemporaryDirectory() as tmpdir:
            exe_path = Path(tmpdir) / ("codebuddy.exe" if os.name == "nt" else "codebuddy")
            exe_path.write_text("binary", encoding="utf-8")
            cmd_path = Path(tmpdir) / "codebuddy.cmd"
            cmd_path.write_text("@echo off", encoding="utf-8")

            captured_calls: list[dict[str, object]] = []

            def fake_run_ok(argv: list[str], cwd: Path, **kwargs: object) -> SimpleNamespace:
                captured_calls.append({"argv": argv, "cwd": cwd, "kwargs": kwargs})
                return SimpleNamespace(
                    status="exited",
                    exit_code=0,
                    stdout=b"Currently supported: (deepseek-v3.2, gpt-5.3)\n",
                    stderr=b"",
                )

            def fake_run_fail(argv: list[str], cwd: Path, **kwargs: object) -> SimpleNamespace:
                captured_calls.append({"argv": argv, "cwd": cwd, "kwargs": kwargs})
                return SimpleNamespace(
                    status="exited",
                    exit_code=1,
                    stdout=b"Currently supported: (should-be-ignored)\n",
                    stderr=b"boom",
                )

            # Respect TEAMUP_SANDBOX / TEAMUP_SKIP_CLI_VERSION_PROBE
            with (
                mock.patch.dict(os.environ, {"TEAMUP_SANDBOX": "1"}, clear=False),
                mock.patch("trisession.headless_job.run_headless_process", side_effect=fake_run_ok),
            ):
                res_sb = _probe_codebuddy(None, exe_path=str(exe_path), run_subprocess=True)
            self.assertEqual(res_sb["availableModels"], [])
            self.assertEqual(captured_calls, [])

            with (
                mock.patch.dict(os.environ, {"TEAMUP_SKIP_CLI_VERSION_PROBE": "true"}, clear=False),
                mock.patch("trisession.headless_job.run_headless_process", side_effect=fake_run_ok),
            ):
                res_skip = _probe_codebuddy(None, exe_path=str(exe_path), run_subprocess=True)
            self.assertEqual(res_skip["availableModels"], [])
            self.assertEqual(captured_calls, [])

            # Reject relative, UNC, and .cmd/.bat paths
            clean_env = {k: v for k, v in os.environ.items() if k not in ("TEAMUP_SANDBOX", "TEAMUP_SKIP_CLI_VERSION_PROBE")}
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("trisession.headless_job.run_headless_process", side_effect=fake_run_ok),
            ):
                for bad_exe in ("codebuddy.exe", r"\\server\share\codebuddy.exe", str(cmd_path)):
                    res_bad = _probe_codebuddy(None, exe_path=bad_exe, run_subprocess=True)
                    self.assertEqual(res_bad["availableModels"], [])
            self.assertEqual(captured_calls, [])

            # Non-zero exit discards stdout
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("trisession.headless_job.run_headless_process", side_effect=fake_run_fail),
            ):
                res_fail = _probe_codebuddy(None, exe_path=str(exe_path), run_subprocess=True)
            self.assertEqual(res_fail["availableModels"], [])
            self.assertEqual(len(captured_calls), 1)

            # Exit code 0 succeeds with whitelisted env, isolated temp cwd, and output_limit
            captured_calls.clear()
            env_with_secret = {**clean_env, "MY_SECRET_TOKEN": "super-secret-value"}
            with (
                mock.patch.dict(os.environ, env_with_secret, clear=True),
                mock.patch("trisession.headless_job.run_headless_process", side_effect=fake_run_ok),
            ):
                res_ok = _probe_codebuddy(None, exe_path=str(exe_path), run_subprocess=True)
            self.assertEqual([m["id"] for m in res_ok["availableModels"]], ["deepseek-v3.2", "gpt-5.3"])
            self.assertEqual(len(captured_calls), 1)
            call_kwargs = captured_calls[0]["kwargs"]
            assert isinstance(call_kwargs, dict)
            passed_env = call_kwargs.get("env")
            assert isinstance(passed_env, dict)
            self.assertNotIn("MY_SECRET_TOKEN", passed_env)
            self.assertEqual(passed_env.get("NO_COLOR"), "1")
            self.assertGreater(int(call_kwargs.get("output_limit", 0)), 0)
            self.assertNotEqual(captured_calls[0]["cwd"], Path.cwd())

    def test_workbench_js_contains_codebuddy_metadata(self) -> None:
        vendor = REPO_ROOT / "window" / "kimi_vendor"
        content = (vendor / "workbench-catalog.js").read_text(encoding="utf-8") + "\n" + (
            vendor / "workbench.js"
        ).read_text(encoding="utf-8")
        self.assertIn("codebuddy", content)
        self.assertIn("CodeBuddy", content)
        self.assertIn('codebuddy: ["CodeBuddy", "CB"]', content)

    def test_windows_npm_cmd_resolves_package_bin_via_node_for_adapter_and_model_probe(self) -> None:
        from teamupd.adapters.codebuddy import resolve_codebuddy_npm_node_entry

        with tempfile.TemporaryDirectory() as tmpdir:
            npm_dir = Path(tmpdir)
            cmd_path = npm_dir / "codebuddy.CMD"
            cmd_path.write_text("@ECHO off\r\n", encoding="utf-8")
            node_exe = npm_dir / "node.exe"
            node_exe.write_bytes(b"MZ")
            pkg_dir = npm_dir / "node_modules" / "@tencent-ai" / "codebuddy-code"
            (pkg_dir / "bin").mkdir(parents=True, exist_ok=True)
            (pkg_dir / "package.json").write_text(
                json.dumps({"name": "@tencent-ai/codebuddy-code", "bin": {"codebuddy": "./bin/codebuddy"}}),
                encoding="utf-8",
            )
            entry_bin = pkg_dir / "bin" / "codebuddy"
            entry_bin.write_text("#!/usr/bin/env node\nconsole.log('ok');\n", encoding="utf-8")

            resolved_node, resolved_entry = resolve_codebuddy_npm_node_entry(str(cmd_path))
            self.assertEqual(Path(resolved_node), node_exe)
            self.assertEqual(Path(resolved_entry), entry_bin)

            adapter = CodeBuddyAdapter(exe_override=str(cmd_path))
            with mock.patch("teamupd.adapters.base.detect_cli_version", return_value="2.191.3"):
                info = adapter.discover()
            self.assertEqual(info.status, "ready")
            self.assertTrue(info.configured)
            self.assertEqual(Path(info.exe), node_exe)
            self.assertEqual(Path(info.extra["entry_js"]), entry_bin)
            self.assertEqual(adapter.build_version_argv(info), [str(node_exe), str(entry_bin), "--version"])
            argv = adapter.build_argv(info, workspace=npm_dir, prompt="hello")
            self.assertEqual(argv[:2], [str(node_exe), str(entry_bin)])

            # Model probe must launch [node.exe, bin/codebuddy, --help] rather than raw .CMD
            captured_calls: list[list[str]] = []

            def fake_run_ok(run_argv: list[str], cwd: Path, **kwargs: object) -> SimpleNamespace:
                captured_calls.append(list(run_argv))
                return SimpleNamespace(
                    status="exited",
                    exit_code=0,
                    stdout=b"Currently supported: (deepseek-v3.2, gpt-5.3)\n",
                    stderr=b"",
                )

            clean_env = {k: v for k, v in os.environ.items() if k not in ("TEAMUP_SANDBOX", "TEAMUP_SKIP_CLI_VERSION_PROBE")}
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("trisession.headless_job.run_headless_process", side_effect=fake_run_ok),
            ):
                res = _probe_codebuddy(None, exe_path=str(cmd_path), run_subprocess=True)
            self.assertEqual([m["id"] for m in res["availableModels"]], ["deepseek-v3.2", "gpt-5.3"])
            self.assertEqual(captured_calls, [[str(node_exe), str(entry_bin), "--help"]])

            # Reject reparse point on entry_bin
            fake_reparse = SimpleNamespace(
                st_mode=stat.S_IFREG | 0o755,
                st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400),
            )
            orig_lstat = os.lstat

            def patched_lstat(path: Path | str, *args: object, **kwargs: object) -> object:
                if Path(path) == entry_bin:
                    return fake_reparse
                return orig_lstat(path, *args, **kwargs)

            with mock.patch("teamupd.adapters.codebuddy.os.lstat", side_effect=patched_lstat):
                self.assertEqual(resolve_codebuddy_npm_node_entry(str(cmd_path)), ("", ""))

    def test_parse_output_rejects_negative_status_and_accepts_explicit_success(self) -> None:
        adapter = CodeBuddyAdapter()
        for bad_status in (
            "timeout",
            "timed_out",
            "cancelled",
            "canceled",
            "aborted",
            "error",
            "failed",
            "stopped",
            "incomplete",
            "denied",
            "rejected",
        ):
            raw = json.dumps({
                "type": "result",
                "status": bad_status,
                "session_id": f"st-{bad_status}",
                "result": "partial output",
            }).encode("utf-8")
            completed, sid, _model, summary = adapter.parse_output(raw)
            self.assertFalse(completed, f"status {bad_status!r} must not return completed=True")
            self.assertEqual(sid, f"st-{bad_status}")
            self.assertEqual(summary, "")

        for bad_payload in (
            {"type": "result", "status": "success", "error": "boom"},
            {"type": "result", "status": {"code": "cancelled"}},
            {"type": "result", "subtype": 123},
        ):
            completed_bad, _sid_bad, _model_bad, summary_bad = adapter.parse_output(
                json.dumps(bad_payload).encode("utf-8")
            )
            self.assertFalse(completed_bad, f"payload {bad_payload!r} must not return completed=True")
            self.assertEqual(summary_bad, "")

        ok_raw = json.dumps({
            "type": "result",
            "status": "success",
            "subtype": "success",
            "session_id": "st-ok",
            "result": "all green",
        }).encode("utf-8")
        completed_ok, sid_ok, _model_ok, summary_ok = adapter.parse_output(ok_raw)
        self.assertTrue(completed_ok)
        self.assertEqual(sid_ok, "st-ok")
        self.assertEqual(summary_ok, "all green")

    def test_teamup_cli_accepts_codebuddy_role(self) -> None:
        import sys

        repo_str = str(REPO_ROOT)
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        from scripts import teamup_cli

        args = teamup_cli.parser().parse_args([
            "task",
            "retry-card",
            "--task",
            "TASK-12345678",
            "--card",
            "card-1",
            "--exclude-role",
            "codebuddy",
        ])
        self.assertEqual(args.exclude_role, "codebuddy")
        self.assertIn('"codebuddy"', teamup_cli.dispatch_help())

    def test_macos_system_symlink_allowlist_in_codebuddy_and_model_probe(self) -> None:
        from pathlib import PurePosixPath
        import stat as stat_mod
        from teamupd.adapters import codebuddy as cb_mod
        from trisession import model_probe as mp_mod

        lnk_root = SimpleNamespace(st_mode=stat_mod.S_IFLNK | 0o777, st_uid=0, st_file_attributes=0)
        lnk_user = SimpleNamespace(st_mode=stat_mod.S_IFLNK | 0o777, st_uid=501, st_file_attributes=0)
        for mod in (cb_mod, mp_mod):
            with (
                mock.patch.object(mod.sys, "platform", "darwin"),
                mock.patch.object(mod.os, "readlink", return_value="private/var"),
            ):
                self.assertTrue(mod._is_macos_system_symlink(PurePosixPath("/var"), lnk_root))
                self.assertFalse(mod._is_macos_system_symlink(PurePosixPath("/var"), lnk_user))
                self.assertFalse(mod._is_macos_system_symlink(PurePosixPath("/opt/evil"), lnk_root))
            with (
                mock.patch.object(mod.sys, "platform", "darwin"),
                mock.patch.object(mod.os, "readlink", return_value="/private/evil"),
            ):
                self.assertFalse(mod._is_macos_system_symlink(PurePosixPath("/var"), lnk_root))
            with (
                mock.patch.object(mod.sys, "platform", "linux"),
                mock.patch.object(mod.os, "readlink", return_value="private/var"),
            ):
                self.assertFalse(mod._is_macos_system_symlink(PurePosixPath("/var"), lnk_root))
        with (
            mock.patch.object(cb_mod.sys, "platform", "darwin"),
            mock.patch.object(cb_mod.os, "lstat", return_value=lnk_root),
            mock.patch.object(cb_mod.os, "readlink", return_value="private/var"),
        ):
            self.assertTrue(cb_mod._is_symlink_or_reparse_point(PurePosixPath("/var"), allow_macos_system_symlink=False))
            self.assertFalse(cb_mod._is_symlink_or_reparse_point(PurePosixPath("/var"), allow_macos_system_symlink=True))


if __name__ == "__main__":
    unittest.main()
