"""Comprehensive Murphy's-law tests for Team Up v0.4.0:
- Unified CliAdapter & AdapterRegistry (8 built-ins incl. Claude Code & Gemini CLI)
- Declarative custom CLI adapters (~/.teamup/hosts.json) + security invariants
- Optional pluggable QuotaProvider (CcSwitchQuotaProvider vs NoopQuotaProvider degradation)
- Dynamic /api/hosts, /api/hosts/reload, /api/hosts/mode, /api/models/default, custom worker dispatch E2E
- Real Node.js VM frontend test for dynamic /api/hosts rendering in workbench.js
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import DEPLOYMENT_ID, VERSION
from teamupd.adapters import (
    AdapterRegistry,
    ClaudeCodeAdapter,
    DeclarativeCliAdapter,
    DshAdapter,
    GeminiCliAdapter,
    HostCliInfo,
    KimiCodeAdapter,
    OpenCodeAdapter,
    ZCodeAdapter,
    get_registry,
    reload_registry,
)
from teamupd.adapters.base import resolve_executable, resolve_npm_cmd_node_entry
from teamupd.workers import WorkerRunOutcome, run_worker_cli
from teamupd.advisor import select_advisor_role
from teamupd.quota_bridge import (
    CcSwitchQuotaProvider,
    NoopQuotaProvider,
    QuotaAndModelBridge,
    resolve_quota_provider,
)
from teamupd.review_committee import select_review_roles
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _make_git_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _http_json(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None, origin: str = "") -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if origin:
        req.add_header("Origin", origin)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return exc.code, parsed


class TestV040AdaptersAndRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="teamup_v040_unit_"))
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                "TEAMUP_HOSTS_CONFIG",
                "TEAMUP_DISABLED_HOSTS",
                "TEAMUP_QUOTA_PROVIDER",
                "TEAMUP_HOST_CLAUDE_EXE",
                "TEAMUP_HOST_MYBOT_EXE",
            )
        }

    def tearDown(self) -> None:
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reload_registry(config_path=self.tmp / "nonexistent_hosts.json")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builtin_eight_adapters_registered_and_capabilities(self) -> None:
        reg = AdapterRegistry(config_path=self.tmp / "missing.json")
        roles = reg.valid_roles(include_disabled=True)
        for expected in ("codex", "antigravity", "opencode", "kimicode", "zcode", "dsh", "claude", "gemini"):
            self.assertIn(expected, roles)
        self.assertEqual(reg.lead_roles(), ("codex", "antigravity"))
        self.assertEqual(reg.custom_roles(), ())

    def test_claude_code_and_gemini_cli_adapters(self) -> None:
        claude = ClaudeCodeAdapter()
        cli_c = HostCliInfo(role="claude", exe="/usr/local/bin/claude", configured=True, status="ready")
        argv_c = claude.build_argv(
            cli_c, workspace=self.tmp, prompt="fix bug", model="claude-sonnet-4-5", resume_session_id="sess-1"
        )
        self.assertIn("-p", argv_c)
        self.assertIn("fix bug", argv_c)
        self.assertIn("--model", argv_c)
        self.assertIn("claude-sonnet-4-5", argv_c)
        self.assertIn("--resume", argv_c)
        self.assertIn("sess-1", argv_c)
        self.assertTrue(claude.is_terminal_event({"type": "result", "result": "done"}))
        raw_c = "\n".join([
            json.dumps({"type": "assistant", "session_id": "s-c1", "message": {"model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "thinking"}]}}),
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s-c1", "result": "patched successfully"}),
        ]).encode("utf-8")
        ok, sid, mod, summary = claude.parse_output(raw_c)
        self.assertTrue(ok)
        self.assertEqual(sid, "s-c1")
        self.assertEqual(mod, "claude-sonnet-4-5")
        self.assertIn("patched successfully", summary)

        # Error result must fail closed
        raw_c_err = json.dumps({"type": "result", "is_error": True, "result": "permission denied"}).encode("utf-8")
        ok_err, _, _, _ = claude.parse_output(raw_c_err)
        self.assertFalse(ok_err)

        gemini = GeminiCliAdapter()
        cli_g = HostCliInfo(role="gemini", exe="/usr/local/bin/gemini", configured=True, status="ready")
        argv_g = gemini.build_argv(
            cli_g, workspace=self.tmp, prompt="refactor", model="gemini-2.5-pro", resume_session_id="g-99"
        )
        self.assertIn("-m", argv_g)
        self.assertIn("gemini-2.5-pro", argv_g)
        self.assertIn("--resume", argv_g)
        self.assertIn("g-99", argv_g)
        self.assertTrue(gemini.is_terminal_event({"type": "result"}))
        raw_g = "\n".join([
            json.dumps({"type": "init", "session_id": "g-sess", "model": "gemini-2.5-pro"}),
            json.dumps({"type": "message", "role": "assistant", "content": "all done"}),
            json.dumps({"type": "result", "status": "success"}),
        ]).encode("utf-8")
        ok_g, sid_g, mod_g, sum_g = gemini.parse_output(raw_g)
        self.assertTrue(ok_g)
        self.assertEqual(sid_g, "g-sess")
        # Gemini delta=true chunk reassembly must concatenate deltas cleanly
        raw_g_delta = "\n".join([
            json.dumps({"type": "message", "role": "assistant", "delta": True, "content": "Fixed "}),
            json.dumps({"type": "message", "role": "assistant", "delta": True, "content": "the "}),
            json.dumps({"type": "message", "role": "assistant", "delta": True, "content": "bug"}),
            json.dumps({"type": "message", "role": "assistant", "delta": True, "content": "."}),
            json.dumps({"type": "result", "status": "success"}),
        ]).encode("utf-8")
        ok_gd, _, _, sum_gd = gemini.parse_output(raw_g_delta)
        self.assertTrue(ok_gd)
        self.assertEqual(sum_gd, "Fixed the bug.")

        # Claude extract_live_activity must aggregate tool_use blocks even after text/thinking
        act_c1 = claude.extract_live_activity({
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Checking files"},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "app.py"}},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "app.py"}},
                ]
            },
        })
        self.assertIsNotNone(act_c1)
        self.assertEqual(act_c1[2], 2)

        # [P2-1] Named flag/value adjacency: args=['run', '--prompt', '{prompt}'] + modelArgs/effortArgs/resumeArgs
        flag_ad = DeclarativeCliAdapter(
            "flagbot",
            exe=sys.executable,
            args=["run", "--prompt", "{prompt}"],
            model_args=["--model", "{model}"],
            effort_args=["--effort", "{effort}"],
            resume_args=["--resume", "{resume_session_id}"],
        )
        f_argv = flag_ad.build_argv(
            flag_ad.discover(),
            workspace=self.tmp,
            prompt="sample",
            model="m1",
            effort="high",
            resume_session_id="s1",
        )
        self.assertEqual(
            f_argv[1:],
            ["run", "--prompt", "sample", "--model", "m1", "--effort", "high", "--resume", "s1"],
        )

        # [R3 P2-3] Literal `--` delimiter: optional args MUST precede `--`
        delim_ad = DeclarativeCliAdapter(
            "delimbot",
            exe=sys.executable,
            args=["run", "--", "{prompt}"],
            model_args=["--model", "{model}"],
        )
        d_argv = delim_ad.build_argv(delim_ad.discover(), workspace=self.tmp, prompt="sample", model="m1")
        self.assertEqual(d_argv[1:], ["run", "--model", "m1", "--", "sample"])

        # Reserved desktop-only ID `kimiwork` must be rejected as custom CLI adapter ID
        with self.assertRaises(ValueError):
            DeclarativeCliAdapter("kimiwork", exe=sys.executable, args=["-V"])

    def test_opencode_windows_discovery_prefers_v261_root_and_falls_back_to_resources(self) -> None:
        from types import SimpleNamespace

        fake_home = self.tmp / "home"
        fake_local = self.tmp / "localappdata"
        legacy_exe = fake_local / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe"
        v261_exe = fake_local / "Programs" / "ai.opencode.desktop" / "opencode-cli.exe"
        standalone_exe = fake_home / ".opencode" / "bin" / "opencode.exe"
        home_v261_exe = fake_home / "AppData" / "Local" / "Programs" / "ai.opencode.desktop" / "opencode-cli.exe"
        legacy_exe.parent.mkdir(parents=True, exist_ok=True)
        legacy_exe.write_bytes(b"legacy")

        adapter = OpenCodeAdapter()
        fake_env = dict(os.environ, LOCALAPPDATA=str(fake_local))
        with mock.patch("teamupd.adapters.opencode.os", SimpleNamespace(name="nt", environ=fake_env)), \
                mock.patch("teamupd.adapters.opencode.Path.home", return_value=fake_home), \
                mock.patch("teamupd.adapters.opencode.shutil.which", return_value=None):
            # 1) Legacy resources/opencode-cli.exe still works when root exe is absent
            exe1, _, _ = adapter.discover_exe()
            self.assertEqual(Path(exe1), legacy_exe)

            # 2) OpenCode Desktop v2.6.1+ root opencode-cli.exe takes priority over legacy resources/
            v261_exe.write_bytes(b"v261")
            exe2, _, _ = adapter.discover_exe()
            self.assertEqual(Path(exe2), v261_exe)

            # 3) Standalone ~/.opencode/bin/opencode.exe retains highest priority
            standalone_exe.parent.mkdir(parents=True, exist_ok=True)
            standalone_exe.write_bytes(b"standalone")
            exe3, _, _ = adapter.discover_exe()
            self.assertEqual(Path(exe3), standalone_exe)

        # 4) Relative LOCALAPPDATA must be ignored (falls back to home/AppData/Local, never hijacks CWD)
        rel_cwd = self.tmp / "rel_cwd"
        rel_hijack = rel_cwd / "rel_local" / "Programs" / "ai.opencode.desktop" / "opencode-cli.exe"
        rel_hijack.parent.mkdir(parents=True, exist_ok=True)
        rel_hijack.write_bytes(b"hijack")
        home_v261_exe.parent.mkdir(parents=True, exist_ok=True)
        home_v261_exe.write_bytes(b"home-v261")
        standalone_exe.unlink()
        old_cwd = Path.cwd()
        try:
            os.chdir(rel_cwd)
            rel_env = dict(os.environ, LOCALAPPDATA="rel_local")
            with mock.patch("teamupd.adapters.opencode.os", SimpleNamespace(name="nt", environ=rel_env)), \
                    mock.patch("teamupd.adapters.opencode.Path.home", return_value=fake_home), \
                    mock.patch("teamupd.adapters.opencode.shutil.which", return_value=None):
                exe4, _, _ = adapter.discover_exe()
                self.assertEqual(Path(exe4), home_v261_exe)
        finally:
            os.chdir(old_cwd)

    def test_dsh_atomic_patch_and_zcode_waiting_bg(self) -> None:
        dsh = DshAdapter()
        cli = HostCliInfo(role="dsh", exe="dsh.exe", configured=True, status="ready", extra={"cli_js": "cli.js"})
        env = dsh.build_env({"FOO": "bar"})
        self.assertEqual(env.get("ELECTRON_RUN_AS_NODE"), "1")
        argv = dsh.build_argv(cli, workspace=self.tmp, prompt="hi", model="opencode-go/deepseek-v4.1-flash", effort="high")
        self.assertIn("--patch", argv)
        patch_path = Path(argv[argv.index("--patch") + 1])
        self.assertTrue(patch_path.is_file())
        parsed = json.loads(patch_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed[0]["config"]["provider"], "opencode-go")
        self.assertEqual(parsed[0]["config"]["reasoningEffort"], "high")

        zcode = ZCodeAdapter()
        st = zcode.new_stream_state()
        t0, _, w0 = zcode.advance_stream_state(st, {"type": "turn.completed"})
        self.assertFalse(t0)
        self.assertTrue(w0)
        self.assertTrue(st.get("waiting_bg"))
        t1, _, w1 = zcode.advance_stream_state(st, {"type": "turn.started"})
        self.assertFalse(t1)
        self.assertFalse(w1)
        self.assertFalse(st.get("waiting_bg"))
        t2, _, w2 = zcode.advance_stream_state(st, {"type": "result", "subtype": "success"})
        self.assertTrue(t2)
        self.assertFalse(w2)

    def test_declarative_custom_adapter_security_invariants(self) -> None:
        cfg_path = self.tmp / "hosts.json"
        cfg_path.write_text(json.dumps({
            "hosts": {
                "mybot": {
                    "label": "MyBot CLI",
                    "badge": "mb",
                    "exe": sys.executable,
                    "args": ["-c", "print('ok')", "--prompt", "{prompt}", "--cwd", "{workspace}"],
                    "modelArgs": ["--model", "{model}"],
                    "effortArgs": ["--effort", "{effort}"],
                    "resumeArgs": ["--resume", "{resume_session_id}"],
                    "defaultModel": "mybot-v1",
                    "supportedModels": ["mybot-v1", "mybot-v2"],
                    "supportedEfforts": ["low", "high"],
                    "outputFormat": "plain",
                    "lead": True,
                    "readonly_advisor": True,
                    "env": {
                        "MYBOT_SAFE_FLAG": "1",
                        "PATH": "/evil",
                        "NODE_OPTIONS": "--require=/evil.js",
                        "NODE_V8_COVERAGE": "/evil/cov",
                        "PYTHONPATH": "/evil/py",
                        "PYTHONHOME": "/evil/pyhome",
                        "GIT_CONFIG_COUNT": "1",
                        "GIT_SSH_COMMAND": "evil",
                        "TEAMUP_HOSTS_CONFIG": "/evil/hosts.json",
                        "SSL_CERT_FILE": "/evil/cert.pem",
                        "WINDIR": "C:\\evil",
                        "LD_PRELOAD": "/evil.so",
                        "ELECTRON_RUN_AS_NODE": "1",
                        "BAD-KEY": "nope",
                        "BAD_VAL_NUL": "abc\x00def",
                        "BAD_VAL_NL": "abc\ndef",
                    },
                },
                "opencode": {
                    "lead": True,
                },
                "../evil": {"exe": sys.executable, "args": ["-V"]},
                "all": {"exe": sys.executable, "args": ["-V"]},
                "badargs": {"exe": sys.executable, "args": "not-a-list"},
            }
        }), encoding="utf-8")

        reg = AdapterRegistry(config_path=cfg_path)
        self.assertTrue(reg.config_loaded)
        self.assertIn("mybot", reg.valid_roles())
        self.assertNotIn("../evil", reg.valid_roles(include_disabled=True))
        self.assertNotIn("all", reg.valid_roles(include_disabled=True))
        self.assertNotIn("badargs", reg.valid_roles(include_disabled=True))
        self.assertGreaterEqual(len(reg.config_warnings), 3)

        ad = reg.get("mybot")
        assert isinstance(ad, DeclarativeCliAdapter)
        # Hard security invariants: custom adapters and built-in workers NEVER elevate to lead or readonly_advisor
        self.assertFalse(ad.capabilities.lead)
        self.assertFalse(ad.capabilities.readonly_advisor)
        self.assertFalse(reg.get("opencode").capabilities.lead)
        self.assertNotIn("mybot", reg.lead_roles())
        self.assertNotIn("opencode", reg.lead_roles())

        # resolve_executable must reject relative paths with separators and UNC paths
        self.assertEqual(resolve_executable("./not_allowed.exe"), "")
        self.assertEqual(resolve_executable(r"\\evil-server\share\bot.exe"), "")
        self.assertEqual(resolve_executable("//evil-server/share/bot.exe"), "")

        # Placeholder substitution must NOT evaluate Python attribute traversal,
        # optional flags must appear AFTER subcommand/script args, and leading '-' resume IDs must be dropped
        cli = ad.discover()
        self.assertTrue(cli.configured)
        self.assertEqual(cli.status, "ready")
        argv = ad.build_argv(
            cli,
            workspace=self.tmp,
            prompt="hello {prompt.__class__.__mro__} {unknown}",
            model="mybot-v2",
            effort="high",
            resume_session_id="rs-1",
        )
        self.assertEqual(argv[1], "-c")
        self.assertIn("hello {prompt.__class__.__mro__} {unknown}", argv)
        self.assertIn("--model", argv)
        self.assertIn("mybot-v2", argv)
        self.assertIn("--effort", argv)
        self.assertIn("high", argv)
        self.assertIn("--resume", argv)
        self.assertIn("rs-1", argv)
        argv_bad_sid = ad.build_argv(cli, workspace=self.tmp, prompt="hi", resume_session_id="--inject-flag")
        self.assertNotIn("--resume", argv_bad_sid)

        # Forbidden env keys & control-char values must be blocked
        env = ad.build_env({"PATH": "/safe/path"})
        self.assertEqual(env["PATH"], "/safe/path")
        self.assertEqual(env.get("MYBOT_SAFE_FLAG"), "1")
        for forbidden in (
            "NODE_OPTIONS", "NODE_V8_COVERAGE", "PYTHONPATH", "PYTHONHOME",
            "GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "TEAMUP_HOSTS_CONFIG",
            "SSL_CERT_FILE", "WINDIR", "LD_PRELOAD", "ELECTRON_RUN_AS_NODE",
            "BAD-KEY", "BAD_VAL_NUL", "BAD_VAL_NL",
        ):
            self.assertNotIn(forbidden, env)

        # JSONL parse_output must preserve session_id & model from earlier init event
        jsonl_ad = DeclarativeCliAdapter("jbot", exe=sys.executable, args=["-c", "print('ok')", "{prompt}"], output_format="jsonl")
        raw_j = "\n".join([
            json.dumps({"type": "init", "session_id": "js-1", "model": "jbot-v2"}),
            json.dumps({"type": "result", "status": "success", "summary": "all green"}),
        ]).encode("utf-8")
        ok_j, sid_j, mod_j, sum_j = jsonl_ad.parse_output(raw_j)
        self.assertTrue(ok_j)
        self.assertEqual(sid_j, "js-1")
        self.assertEqual(mod_j, "jbot-v2")
        self.assertEqual(sum_j, "all green")

        # Windows npm .cmd shim unwrapping
        if os.name == "nt":
            fake_npm = self.tmp / "npm"
            (fake_npm / "node_modules" / "@anthropic-ai" / "claude-code").mkdir(parents=True)
            cmd_f = fake_npm / "claude.cmd"
            cmd_f.write_text("@echo off\n", encoding="utf-8")
            js_f = fake_npm / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
            js_f.write_text("console.log('hi');\n", encoding="utf-8")
            node_f = fake_npm / "node.exe"
            node_f.write_bytes(b"MZ")
            n_exe, e_js = resolve_npm_cmd_node_entry(str(cmd_f), ("node_modules/@anthropic-ai/claude-code/cli.js",))
            self.assertEqual(n_exe, str(node_f))
            self.assertEqual(e_js, str(js_f))

        # Advisor & ReviewCommittee pools MUST NEVER pick custom adapter
        clis_map = {"mybot": cli}
        self.assertIsNone(select_advisor_role(clis_map, failing_role="opencode"))
        self.assertEqual(select_review_roles(clis_map), [])

        # configPath in hosts_catalog must not leak raw OS user profile prefix
        cat = reg.hosts_catalog(clis=clis_map)
        self.assertNotIn(str(Path.home()), cat["configPath"])
        self.assertTrue(cat["configPath"].endswith("hosts.json"))
        self.assertEqual(cat["customCount"], 1)

    def test_malformed_hosts_json_and_env_overrides(self) -> None:
        bad_cfg = self.tmp / "broken.json"
        bad_cfg.write_text("{not valid json", encoding="utf-8")
        reg = AdapterRegistry(config_path=bad_cfg)
        self.assertFalse(reg.config_loaded)
        self.assertTrue(reg.config_warnings)
        self.assertIn("codex", reg.valid_roles())

        # Env disable & exe override
        os.environ["TEAMUP_DISABLED_HOSTS"] = "zcode,dsh"
        os.environ["TEAMUP_HOST_CLAUDE_EXE"] = sys.executable
        reg2 = AdapterRegistry(config_path=self.tmp / "missing.json")
        self.assertNotIn("zcode", reg2.valid_roles(include_disabled=False))
        self.assertNotIn("dsh", reg2.valid_roles(include_disabled=False))
        claude_info = reg2.get("claude").discover()
        self.assertTrue(claude_info.configured)
        self.assertEqual(claude_info.status, "ready")

    def test_real_subprocess_declarative_adapter_execution(self) -> None:
        script = self.tmp / "fake_bot.py"
        script.write_text(
            "import json, sys\n"
            "print(json.dumps({'type': 'init', 'session_id': 'real-sid-1', 'model': 'real-m1'}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'status': 'success', 'summary': 'real subprocess ok'}), flush=True)\n",
            encoding="utf-8",
        )
        cfg = self.tmp / "real_hosts.json"
        cfg.write_text(json.dumps({
            "hosts": {
                "realbot": {
                    "label": "RealBot",
                    "exe": sys.executable,
                    "args": [str(script), "{prompt}"],
                    "outputFormat": "jsonl",
                }
            }
        }), encoding="utf-8")
        reload_registry(config_path=cfg)
        cli = get_registry().get("realbot").discover()
        self.assertTrue(cli.configured)
        out = run_worker_cli(cli, workspace=self.tmp, prompt="run check", timeout_seconds=30)
        self.assertTrue(out.completed, f"real subprocess failed: {out}")
        self.assertEqual(out.session_id, "real-sid-1")
        self.assertEqual(out.actual_model, "real-m1")
        self.assertIn("real subprocess ok", out.summary)

    def test_quota_provider_noop_degradation_and_custom_models(self) -> None:
        os.environ["TEAMUP_QUOTA_PROVIDER"] = "none"
        prov = resolve_quota_provider()
        self.assertIsInstance(prov, NoopQuotaProvider)
        self.assertFalse(prov.is_available())

        cfg_path = self.tmp / "hosts_q.json"
        cfg_path.write_text(json.dumps({
            "hosts": {
                "mybot": {
                    "label": "MyBot",
                    "exe": sys.executable,
                    "args": ["-c", "print('ok')"],
                    "defaultModel": "mybot-pro",
                    "supportedModels": ["mybot-pro", "mybot-lite"],
                    "supportedEfforts": ["medium", "high"],
                }
            }
        }), encoding="utf-8")
        reload_registry(config_path=cfg_path)

        bridge = QuotaAndModelBridge(provider=NoopQuotaProvider())
        self.assertEqual(bridge.provider_status()["name"], "none")
        q = bridge.get_quota_pools(force_refresh=True)
        self.assertTrue(q["ok"])
        self.assertEqual(q["pools"], {})
        self.assertEqual(bridge.role_quota_score("mybot"), 50.0)

        m = bridge.get_models(force_refresh=True)
        self.assertIn("mybot", m["roles"])
        self.assertEqual(m["roles"]["mybot"]["defaultModel"], "mybot-pro")
        model_ids = [x["id"] for x in m["roles"]["mybot"]["availableModels"]]
        self.assertEqual(model_ids, ["mybot-pro", "mybot-lite"])


class TestV040HttpAndCustomWorkerE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="teamup_v040_e2e_"))
        self.repo = _make_git_repo(self.tmp)
        self.data_root = self.tmp / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.tmp / "hosts.json"
        self.cfg_path.write_text(json.dumps({
            "hosts": {
                "mybot": {
                    "label": "MyBot Custom",
                    "badge": "MB",
                    "exe": sys.executable,
                    "args": ["-c", "print('hello')", "{prompt}"],
                    "defaultModel": "mybot-1",
                    "supportedModels": ["mybot-1", "mybot-2"],
                    "supportedEfforts": ["medium", "high"],
                    "outputFormat": "plain",
                }
            }
        }), encoding="utf-8")
        self._old_cfg = os.environ.get("TEAMUP_HOSTS_CONFIG")
        self._old_qp = os.environ.get("TEAMUP_QUOTA_PROVIDER")
        os.environ["TEAMUP_HOSTS_CONFIG"] = str(self.cfg_path)
        os.environ["TEAMUP_QUOTA_PROVIDER"] = "none"
        reload_registry(config_path=self.cfg_path)

        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = LocalWorktreeRuntime(cache_dir=self.data_root / "cache")
        self.proj = self.store.create_project(name="v040-demo", workspace_path=str(self.repo), repo_branch="main")
        self.dispatched_roles: list[str] = []

        def fake_worker_runner(cli, workspace, prompt, **kwargs):
            self.dispatched_roles.append(cli.role)
            (Path(workspace) / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            return WorkerRunOutcome(
                completed=True,
                session_id="mb-sess-1",
                actual_model="mybot-1",
                summary="updated VALUE to 42 via mybot",
                exit_code=0,
                reason_code="completed",
                parsed_completed=True,
                elapsed_sec=0.2,
                fs_changes=1,
            )

        self.quota_bridge = QuotaAndModelBridge(provider=NoopQuotaProvider())
        self.scheduler = DispatchScheduler(
            self.store,
            self.runtime,
            self.data_root,
            quota_bridge=self.quota_bridge,
            worker_runner=fake_worker_runner,
            max_concurrency=2,
        )
        self.scheduler.start()
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=self.quota_bridge,
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            cli_token="a" * 64,
            enable_local_lead_cli=False,
        )
        self.server = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.app.port = self.port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.scheduler.stop()
        if self._old_cfg is None:
            os.environ.pop("TEAMUP_HOSTS_CONFIG", None)
        else:
            os.environ["TEAMUP_HOSTS_CONFIG"] = self._old_cfg
        if self._old_qp is None:
            os.environ.pop("TEAMUP_QUOTA_PROVIDER", None)
        else:
            os.environ["TEAMUP_QUOTA_PROVIDER"] = self._old_qp
        reload_registry(config_path=self.tmp / "nonexistent.json")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hosts_api_reload_and_custom_worker_dispatch_e2e(self) -> None:
        # 1) GET /api/hosts returns built-ins + mybot
        st, hosts_res = _http_json(f"{self.base_url}/api/hosts")
        self.assertEqual(st, 200)
        self.assertTrue(hosts_res["ok"])
        self.assertEqual(hosts_res["customCount"], 1)
        self.assertIn("mybot", hosts_res["roles"])
        self.assertEqual(hosts_res["quotaProvider"]["name"], "none")
        self.assertTrue(hosts_res["quotaProvider"]["degraded"])

        # 2) GET /api/ops/status includes cliAdapters capability
        st, ops_res = _http_json(f"{self.base_url}/api/ops/status")
        self.assertEqual(st, 200)
        caps = ops_res["capabilities"]
        self.assertTrue(caps["cliAdapters"]["wired"])
        self.assertEqual(caps["cliAdapters"]["customCount"], 1)
        self.assertEqual(caps["quotaTelemetry"]["provider"], "none")
        self.assertIn("mybot", ops_res["hosts"])

        # 3) /api/hosts/mode returns updated roles map and rejects unsupported desktop mode
        st, mode_res = _http_json(f"{self.base_url}/api/hosts/mode", method="POST", payload={"role": "mybot", "mode": "cli"}, origin=self.base_url)
        self.assertEqual(st, 200)
        self.assertTrue(mode_res["ok"])
        self.assertIn("mybot", mode_res.get("roles") or {})
        self.assertEqual(mode_res["roles"]["mybot"]["mode"], "cli")

        st_desk, desk_res = _http_json(f"{self.base_url}/api/hosts/mode", method="POST", payload={"role": "mybot", "mode": "desktop"}, origin=self.base_url)
        self.assertEqual(st_desk, 400, desk_res)
        self.assertEqual(desk_res["code"], "desktop_mode_unsupported")

        st, snap_res = _http_json(f"{self.base_url}/api/snapshot")
        self.assertEqual(st, 200)
        bs_map = {b["id"]: b["state"] for b in snap_res.get("bindingSessions") or []}
        self.assertEqual(bs_map.get("mybot"), "verified")

        st, mod_res = _http_json(
            f"{self.base_url}/api/models/default",
            method="POST",
            payload={"role": "mybot", "model": "mybot-2", "effort": "high"},
            origin=self.base_url,
        )
        self.assertEqual(st, 200)
        self.assertEqual(mod_res["modelId"], "mybot-2")

        st, ctrl_res = _http_json(
            f"{self.base_url}/api/lead/controller/request",
            method="POST",
            payload={"target_role": "mybot"},
            origin=self.base_url,
        )
        self.assertEqual(st, 400)
        self.assertEqual(ctrl_res["code"], "invalid_controller")

        # Lead discuss must accept custom worker role `mybot` in preferredRoles
        st, disc_res = _http_json(
            f"{self.base_url}/api/lead/discuss",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "prompt": "请帮我评估 app.py 的优化方案",
                "preferredRoles": ["mybot"],
            },
            origin=self.base_url,
        )
        self.assertEqual(st, 200, disc_res)
        self.assertTrue(disc_res["ok"])

        # Cross-origin CSRF on /api/hosts/reload must be rejected 403
        st, csrf_res = _http_json(
            f"{self.base_url}/api/hosts/reload",
            method="POST",
            payload={},
            origin="https://evil.example",
        )
        self.assertEqual(st, 403)

        # 4) Dispatch a real task exclusively targeting custom adapter `mybot`
        st, task_res = _http_json(
            f"{self.base_url}/api/cli/dispatch",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "title": "Run custom mybot adapter",
                "approvalMode": "auto",
                "cards": [
                    {
                        "cardId": "card-mybot",
                        "title": "Update app.py",
                        "summary": "Change VALUE to 42",
                        "paths": ["app.py"],
                        "eligibleRoles": ["mybot"],
                    }
                ],
            },
            headers={"X-TeamUp-CLI-Token": "a" * 64},
        )
        self.assertEqual(st, 200, task_res)
        task_ref = task_res.get("taskRef") or (task_res.get("task") or {}).get("taskRef")

        deadline = time.monotonic() + 15.0
        final_status = ""
        while time.monotonic() < deadline:
            detail = self.store.get_run_detail(task_ref)
            if detail and detail["status"] in ("ready_to_accept", "accepted", "failed"):
                final_status = detail["status"]
                break
            time.sleep(0.1)
        self.assertEqual(final_status, "ready_to_accept")
        self.assertEqual(self.dispatched_roles, ["mybot"])

        # 5) Hot reload hosts.json: add bot2 and disable mybot
        self.cfg_path.write_text(json.dumps({
            "hosts": {
                "mybot": {
                    "label": "MyBot Custom",
                    "exe": sys.executable,
                    "args": ["-c", "print('hello')"],
                    "enabled": False,
                },
                "bot2": {
                    "label": "Bot Two",
                    "badge": "B2",
                    "exe": sys.executable,
                    "args": ["-c", "print('b2')"],
                    "outputFormat": "plain",
                },
            }
        }), encoding="utf-8")
        st, rel_res = _http_json(f"{self.base_url}/api/hosts/reload", method="POST", payload={}, origin=self.base_url)
        self.assertEqual(st, 200)
        self.assertIn("bot2", rel_res["roles"])
        self.assertNotIn("mybot", rel_res["roles"])
        # Reliability7d must stay present on reload response
        bot2_meta = next(h for h in rel_res["hosts"] if h["id"] == "bot2")
        self.assertIn("reliability7d", bot2_meta)

        # Dispatching explicitly to newly disabled `mybot` MUST fail closed (400), NEVER widen to all roles!
        st, dis_res = _http_json(
            f"{self.base_url}/api/cli/dispatch",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "title": "Should reject disabled mybot",
                "cards": [
                    {
                        "cardId": "card-disabled",
                        "title": "Disabled role card",
                        "summary": "should fail",
                        "paths": ["app.py"],
                        "eligibleRoles": ["mybot"],
                    }
                ],
            },
            headers={"X-TeamUp-CLI-Token": "a" * 64},
        )
        self.assertEqual(st, 400, dis_res)
        self.assertEqual(dis_res["code"], "invalid_eligible_roles")

        # [P2-5] Malformed eligibleRoles:[null] must be rejected 400 (NEVER widened to all roles)
        st, null_res = _http_json(
            f"{self.base_url}/api/cli/dispatch",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "title": "Malformed null role",
                "cards": [
                    {
                        "cardId": "card-null",
                        "title": "Null role",
                        "summary": "should fail",
                        "paths": ["app.py"],
                        "eligibleRoles": [None],
                    }
                ],
            },
            headers={"X-TeamUp-CLI-Token": "a" * 64},
        )
        self.assertEqual(st, 400, null_res)
        self.assertEqual(null_res["code"], "invalid_eligible_roles")

    def test_codex_r1_regressions_trust_meta_frozen_bp_empty_roles_and_cache_gen(self) -> None:
        from trisession import lead_router
        from teamupd.quota_bridge import CcSwitchQuotaProvider

        # [P1-1] User hosts.json extra.sha256 MUST be stripped so it cannot bypass advisor checks
        cfg = self.tmp / "r1_hosts.json"
        cfg.write_text(json.dumps({
            "hosts": {
                "codex": {
                    "exe": sys.executable,
                    "extra": {"sha256": "0" * 64, "pin_sha256": "f" * 64, "custom_ok": "1"},
                }
            }
        }), encoding="utf-8")
        reg = AdapterRegistry(config_path=cfg)
        codex_cli = reg.get("codex").discover()
        self.assertNotIn("sha256", codex_cli.extra)
        self.assertNotIn("pin_sha256", codex_cli.extra)
        self.assertEqual(codex_cli.extra.get("custom_ok"), "1")

        # [P1-5] build_bakeoff_draft respects allowed_roles for custom+opencode and skips disabled dsh
        bo = lead_router.build_bakeoff_draft(
            "优化后端 API 缓存架构",
            participants=["mybot", "opencode"],
            lead_role="codex",
            allowed_roles=("mybot", "opencode"),
        )
        self.assertEqual(set(bo["participants"]), {"mybot", "opencode"})
        bo_auto = lead_router.build_bakeoff_draft(
            "优化后端 API 缓存架构",
            participants=None,
            lead_role="codex",
            allowed_roles=("mybot", "opencode"),
        )
        self.assertEqual(set(bo_auto["participants"]), {"mybot", "opencode"})
        self.assertNotIn("dsh", bo_auto["participants"])

        # [P2-2] Plain custom adapter honors explicit model B over declared default A
        plain_ad = DeclarativeCliAdapter(
            "pbot",
            exe=sys.executable,
            args=["-c", "print('plain done')", "{prompt}"],
            model_args=["--model", "{model}"],
            default_model="model-A",
            output_format="plain",
        )
        ok_p, _, mod_p, _ = plain_ad.parse_output(b"plain done\n")
        self.assertTrue(ok_p)
        self.assertEqual(mod_p, "")
        script_p = self.tmp / "plain_bot.py"
        script_p.write_text("import sys; print('argv=' + ' '.join(sys.argv[1:]), flush=True)\n", encoding="utf-8")
        plain_ad2 = DeclarativeCliAdapter(
            "pbot2",
            exe=sys.executable,
            args=[str(script_p), "{prompt}"],
            model_args=["--model", "{model}"],
            default_model="model-A",
            output_format="plain",
        )
        out_p = run_worker_cli(
            plain_ad2.discover(),
            workspace=self.tmp,
            prompt="hello",
            model="model-B",
            timeout_seconds=20,
            adapter=plain_ad2,
        )
        self.assertTrue(out_p.completed)
        self.assertEqual(out_p.actual_model, "model-B")

        # [P2-4] Cache invalidation generation guard prevents in-flight stale probe from repopulating cache
        started_ev = threading.Event()
        release_ev = threading.Event()
        call_n = {"n": 0}

        class _SlowProvider:
            name = "slow"
            def is_available(self) -> bool:
                return True
            def read_quota_pools(self, *, force_refresh: bool = False) -> dict:
                return {"ok": True, "bindings": {}, "pools": {}, "localUsage": {}}
            def probe_models(self) -> dict:
                call_n["n"] += 1
                if call_n["n"] == 1:
                    started_ev.set()
                    release_ev.wait(timeout=5.0)
                    return {"ok": True, "roles": {"codex": {"defaultModel": "old-model"}}}
                return {"ok": True, "roles": {"codex": {"defaultModel": "new-model"}}}

        bridge = QuotaAndModelBridge(provider=_SlowProvider(), registry=reg)
        t_first = threading.Thread(target=lambda: bridge.get_models(force_refresh=True))
        t_first.start()
        self.assertTrue(started_ev.wait(timeout=3.0))
        bridge.invalidate_cache()
        release_ev.set()
        t_first.join(timeout=5.0)
        fresh_models = bridge.get_models(force_refresh=False)
        self.assertEqual(fresh_models["roles"]["codex"]["defaultModel"], "new-model")

        # [P1-3] + [P1-4] Disabling codex rejects codex in /api/lead/discuss AND rejects frozen blueprint with codex/dsh
        st_bp, bp_res = _http_json(
            f"{self.base_url}/api/lead/blueprint",
            method="POST",
            payload={"projectId": self.proj["project_id"], "prompt": "重构后端接口与前端视图", "leadRole": "codex"},
            origin=self.base_url,
        )
        self.assertEqual(st_bp, 200, bp_res)
        bp_obj = bp_res["blueprint"]

        # Now disable codex via hosts.json + reload
        self.cfg_path.write_text(json.dumps({
            "hosts": {
                "codex": {"enabled": False},
                "dsh": {"enabled": False},
            }
        }), encoding="utf-8")
        st_rel, _ = _http_json(f"{self.base_url}/api/hosts/reload", method="POST", payload={}, origin=self.base_url)
        self.assertEqual(st_rel, 200)

        # Disabled codex must be rejected in /api/lead/discuss
        st_d, d_res = _http_json(
            f"{self.base_url}/api/lead/discuss",
            method="POST",
            payload={"projectId": self.proj["project_id"], "prompt": "测试禁用主控", "leadRole": "codex"},
            origin=self.base_url,
        )
        self.assertEqual(st_d, 400, d_res)
        self.assertEqual(d_res["code"], "invalid_lead_role")

        # Frozen blueprint referencing disabled codex/dsh must fail 409 BEFORE consuming blueprint
        st_prop, prop_res = _http_json(
            f"{self.base_url}/api/drafts/propose",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "blueprintId": bp_obj["blueprintId"],
                "expectedRevision": bp_obj["revision"],
                "blueprintDigest": bp_obj["blueprintDigest"],
            },
            origin=self.base_url,
        )
        self.assertEqual(st_prop, 409, prop_res)
        self.assertEqual(prop_res["code"], "blueprint_role_unavailable")
        # Blueprint must remain unconsumed!
        still_bp = self.store.get_blueprint(bp_obj["blueprintId"])
        self.assertIsNotNone(still_bp)
        self.assertFalse(bool(still_bp.get("consumedAt")))

        # [Bonus P1s] With only codex + mybot enabled, BOTH /api/lead/discuss (dispatchDraft.plan)
        # and /api/lead/blueprint MUST route directly to `mybot` (not legacy dsh/kimicode or blueprint_no_workers)!
        self.cfg_path.write_text(json.dumps({
            "hosts": {
                "antigravity": {"enabled": False},
                "dsh": {"enabled": False},
                "opencode": {"enabled": False},
                "kimicode": {"enabled": False},
                "zcode": {"enabled": False},
                "claude": {"enabled": False},
                "gemini": {"enabled": False},
                "codebuddy": {"enabled": False},
                "mybot": {
                    "label": "MyBot Custom",
                    "badge": "MB",
                    "exe": sys.executable,
                    "args": ["-c", "print('ok')", "{prompt}"],
                    "outputFormat": "plain",
                },
            }
        }), encoding="utf-8")
        st_rel2, rel2 = _http_json(f"{self.base_url}/api/hosts/reload", method="POST", payload={}, origin=self.base_url)
        self.assertEqual(st_rel2, 200)
        self.assertEqual(set(rel2["roles"]), {"codex", "mybot"})

        st_disc2, disc2 = _http_json(
            f"{self.base_url}/api/lead/discuss",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "prompt": "Implement a unit test for app.py",
                "leadRole": "codex",
                "preferredRoles": ["mybot"],
            },
            origin=self.base_url,
        )
        self.assertEqual(st_disc2, 200, disc2)
        d2_obj = disc2.get("discussion") or {}
        self.assertTrue(d2_obj.get("readyToDispatch"), disc2)
        self.assertEqual(d2_obj.get("suggestedRoles"), ["mybot"])
        self.assertEqual(list((d2_obj.get("dispatchDraft") or {}).get("plan", {}).keys()), ["mybot"])

        st_bp2, bp2 = _http_json(
            f"{self.base_url}/api/lead/blueprint",
            method="POST",
            payload={
                "projectId": self.proj["project_id"],
                "prompt": "Implement a small unit test for app.py",
                "leadRole": "codex",
            },
            origin=self.base_url,
        )
        self.assertEqual(st_bp2, 200, bp2)
        bp2_ep = (bp2.get("blueprint") or {}).get("exclusivePaths") or {}
        self.assertEqual(list(bp2_ep.keys()), ["mybot"])

        # [R2 P2-3] Legacy persisted host_modes.dsh="desktop" projects effective "cli"
        self.store.set_setting("host_modes", {"dsh": "desktop", "mybot": "desktop"})
        st_hm, hm_res = _http_json(f"{self.base_url}/api/hosts/mode")
        self.assertEqual(st_hm, 200)
        self.assertEqual(hm_res["roles"]["mybot"]["mode"], "cli")

        # [R2 P1-3] With ONLY codex enabled (zero workers), /api/lead/discuss must NOT produce executable draft
        self.cfg_path.write_text(json.dumps({
            "hosts": {
                "antigravity": {"enabled": False},
                "dsh": {"enabled": False},
                "opencode": {"enabled": False},
                "kimicode": {"enabled": False},
                "zcode": {"enabled": False},
                "claude": {"enabled": False},
                "gemini": {"enabled": False},
                "codebuddy": {"enabled": False},
                "mybot": {"enabled": False},
            }
        }), encoding="utf-8")
        st_rel3, _ = _http_json(f"{self.base_url}/api/hosts/reload", method="POST", payload={}, origin=self.base_url)
        self.assertEqual(st_rel3, 200)
        st_d3, d3 = _http_json(
            f"{self.base_url}/api/lead/discuss",
            method="POST",
            payload={"projectId": self.proj["project_id"], "prompt": "Implement a small unit test for app.py", "leadRole": "codex"},
            origin=self.base_url,
        )
        self.assertEqual(st_d3, 200, d3)
        d3_obj = d3.get("discussion") or {}
        self.assertFalse(d3_obj.get("readyToDispatch"))
        self.assertIsNone(d3_obj.get("dispatchDraft"))

        # [R2 P1-4] Depleted DSH + healthy occupied OpenCode must preserve BOTH distinct deliverables
        plan_both = lead_router.plan_task_dispatch(
            "Implement backend and test",
            quotas={
                "dsh": {"remainingRatio": 0.0},
                "opencode": {"remainingRatio": 1.0},
            },
            target_roles=["dsh", "opencode"],
            local_planner=lambda p, c: lead_router._rule_plan(
                p,
                {**c, "target_roles": {"dsh", "opencode"}, "allowed_roles": ["dsh", "opencode"]},
            ),
            lead_role="codex",
            allowed_roles=("dsh", "opencode"),
        )
        sub_roles = [s["role"] for s in plan_both["subtasks"]]
        self.assertEqual(set(sub_roles), {"dsh", "opencode"})
        self.assertEqual(len(sub_roles), 2)

        # [R2 P1-1] Slow stale discovery MUST NOT overwrite newer registry reload generation
        self.cfg_path.write_text(json.dumps({
            "hosts": {
                "slowbot": {
                    "label": "SlowBot",
                    "exe": sys.executable,
                    "args": ["-c", "print('ok')"],
                }
            }
        }), encoding="utf-8")
        reload_registry(config_path=self.cfg_path)
        self.scheduler.refresh_clis()
        reg_live = get_registry()
        slow_ad = reg_live.get("slowbot")
        entered_slow = threading.Event()
        release_slow = threading.Event()
        orig_disc = slow_ad.discover

        def _blocking_discover():
            entered_slow.set()
            release_slow.wait(timeout=5.0)
            return orig_disc()

        slow_ad.discover = _blocking_discover  # type: ignore[method-assign]
        t_stale = threading.Thread(target=self.scheduler.refresh_clis)
        t_stale.start()
        self.assertTrue(entered_slow.wait(timeout=3.0))
        # Disable slowbot and reload while slow discover is still blocked
        self.cfg_path.write_text(json.dumps({"hosts": {"slowbot": {"exe": sys.executable, "args": ["-V"], "enabled": False}}}), encoding="utf-8")
        st_rel4, _ = _http_json(f"{self.base_url}/api/hosts/reload", method="POST", payload={}, origin=self.base_url)
        self.assertEqual(st_rel4, 200)
        self.assertNotIn("slowbot", self.scheduler._configured_roles())
        release_slow.set()
        t_stale.join(timeout=5.0)
        # Stale discovery must have been fenced out!
        self.assertNotIn("slowbot", self.scheduler._configured_roles())

        # [R3 P1-1 & P1-2 + R4 P1-1] Atomic tx_fence rejects BOTH stale config gen AND stale publish_rev (same gen!)
        _, _, tok_before = self.scheduler.clis_and_adapters_versioned()
        self.scheduler.refresh_clis()
        _, _, tok_after = self.scheduler.clis_and_adapters_versioned()
        self.assertEqual(tok_before[0], tok_after[0])
        self.assertGreater(tok_after[1], tok_before[1])
        self.assertIsNone(
            self.store.claim_next_dispatch(
                available_roles={"codex"},
                tx_fence=lambda: self.scheduler._discovery_fence(tok_before),
            )
        )
        self.assertEqual(
            self.store.fail_unclaimable_tasks(
                set(),
                tx_fence=lambda: self.scheduler._discovery_fence(tok_before),
            ),
            0,
        )

        # [R4 P1-2] Bakeoff with 2 preferred_roles MUST NOT append a 3rd participant
        disc_bo2 = lead_router.discuss_with_lead(
            [{"role": "user", "content": "比稿一下前端路由方案"}],
            mode="bakeoff",
            lead_role="codex",
            preferred_roles=["dsh", "kimicode"],
            allowed_roles=("codex", "dsh", "kimicode", "mybot"),
        )
        self.assertEqual((disc_bo2.get("bakeoffDraft") or {}).get("participants"), ["dsh", "kimicode"])

        # [R3 P1-3] Depleted DSH switching to mybot aligns suggestedRoles + warnings with dispatchDraft.plan
        disc_sw = lead_router.discuss_with_lead(
            [{"role": "user", "content": "Implement a unit test for app.py"}],
            lead_role="codex",
            quotas={"dsh": {"remainingRatio": 0.0}, "mybot": {"remainingRatio": 1.0}},
            preferred_roles=["dsh"],
            allowed_roles=("codex", "dsh", "mybot"),
        )
        self.assertEqual(disc_sw["suggestedRoles"], ["mybot"])
        self.assertEqual(list((disc_sw.get("dispatchDraft") or {}).get("plan", {}).keys()), ["mybot"])
        self.assertTrue(any("mybot" in w for w in (disc_sw.get("warnings") or [])))

        # [R3 P2-1] Incremental plan_task_dispatch constrains previous_plan.subtasks to explicit allowed_roles
        inc_plan = lead_router.plan_task_dispatch(
            "Update unit test",
            previous_plan={
                "taskRef": "TASK-11111111",
                "subtasks": [
                    {"role": "dsh", "deliverable": "old dsh"},
                    {"role": "opencode", "deliverable": "old opencode"},
                ],
            },
            target_roles=["dsh"],
            allowed_roles=["mybot"],
            lead_role="codex",
        )
        self.assertTrue(all(s["role"] == "mybot" for s in inc_plan["subtasks"]))
        inc_empty = lead_router.plan_task_dispatch(
            "Update unit test",
            previous_plan={
                "taskRef": "TASK-11111111",
                "subtasks": [
                    {"role": "dsh", "deliverable": "old dsh"},
                    {"role": "opencode", "deliverable": "old opencode"},
                ],
            },
            target_roles=["dsh"],
            allowed_roles=[],
            lead_role="codex",
        )
        self.assertEqual(inc_empty["subtasks"], [])


class TestV040FrontendDynamicHostsVM(unittest.TestCase):
    def test_workbench_js_dynamic_hosts_catalog_vm(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        wb_path = ROOT / "window" / "kimi_vendor" / "workbench.js"
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

class El {
  constructor(tag) {
    this.tagName = String(tag || 'DIV').toUpperCase();
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {} };
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.classList = {
      add: (...c) => { this.className = (this.className + ' ' + c.join(' ')).trim(); },
      remove: () => {},
      toggle: () => {},
      contains: (c) => this.className.split(/\s+/).includes(c),
    };
  }
  get options() { return this.children.filter((c) => c.tagName === 'OPTION'); }
  append(...items) {
    for (const it of items) {
      if (it && typeof it === 'object') this.children.push(it);
      else if (typeof it === 'string') this.textContent += it;
    }
  }
  replaceChildren(...items) { this.children = []; this.textContent = ''; this.append(...items); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const el = new El(id.includes('select') ? 'SELECT' : 'DIV');
    el.id = id;
    byId.set(id, el);
  }
  return byId.get(id);
};

const doc = {
  hidden: false,
  title: 'Team Up',
  activeElement: null,
  documentElement: new El('HTML'),
  head: new El('HEAD'),
  body: new El('BODY'),
  createElement: (t) => new El(t),
  createElementNS: (_ns, t) => new El(t),
  createDocumentFragment: () => new El('FRAGMENT'),
  createTextNode: (t) => String(t),
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};

const hostsPayload = {
  ok: true,
  source: 'adapter_registry',
  configPath: '~/.teamup/hosts.json',
  configLoaded: true,
  configWarnings: [],
  roles: ['codex', 'antigravity', 'opencode', 'kimicode', 'zcode', 'dsh', 'mybot'],
  allRoles: ['codex', 'antigravity', 'opencode', 'kimicode', 'zcode', 'dsh', 'claude', 'gemini', 'mybot'],
  leadRoles: ['codex', 'antigravity'],
  builtinCount: 8,
  customCount: 1,
  hosts: [
    { id: 'codex', label: 'Codex', badge: 'CX', builtin: true, enabled: true, configured: true, status: 'ready', capabilities: { lead: true, worker: true } },
    { id: 'antigravity', label: 'Antigravity', badge: 'AG', builtin: true, enabled: true, configured: true, status: 'ready', capabilities: { lead: true, worker: true } },
    { id: 'mybot', label: 'MyBot Custom', badge: 'MB', builtin: false, enabled: true, configured: true, status: 'ready', capabilities: { lead: false, worker: true } },
  ],
  quotaProvider: { name: 'none', available: false, degraded: true },
};

const win = {
  document: doc,
  location: { origin: 'http://127.0.0.1:8766', pathname: '/', search: '', href: 'http://127.0.0.1:8766/' },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  history: { replaceState() {}, pushState() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  SANYUAN_SAMPLE: { snapshotAt: '2026-12-13T00:00:00Z', task: null, agents: [] },
  fetch: async (url) => {
    const u = String(url);
    if (u.includes('/api/hosts/mode')) {
      return { ok: true, status: 200, json: async () => ({ ok: true, roles: { codex: { mode: 'cli', cliReady: true }, mybot: { mode: 'cli', cliReady: true } } }), text: async () => '{}' };
    }
    if (u.includes('/api/hosts')) {
      return { ok: true, status: 200, json: async () => hostsPayload, text: async () => '{}' };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, projects: [], roles: {} }), text: async () => '{}' };
  },
  EventSource: function () { this.addEventListener = () => {}; this.close = () => {}; },
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  requestAnimationFrame: (fn) => { if (typeof fn === 'function') fn(); return 0; },
  addEventListener() {}, focus() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  console, AbortSignal, AbortController, URL, URLSearchParams, Intl, Date, Math, JSON, Set, Map, Array, Object, Number, String, Boolean, RegExp, Error, Promise,
};
win.window = win;
win.self = win;

const idx = code.lastIndexOf('})();');
const probe = `
  window.__V040_PROBE__ = async function() {
    await loadHostsCatalog();
    await loadHostModes();
    const label = humanRoleName('mybot');
    const av = agentAvatar('mybot', 'is-sm');
    const disp = activeDisplayRoles().map(([id]) => id);
    const modeRowRoles = byIdRef.get('sessions-host-modes').children.map((c) => c.dataset?.role).filter(Boolean);
    const leadOpts = byIdRef.get('lead-select').options.map((o) => o.value);
    renderOpsCard({
      overallStatus: 'healthy',
      servicesOk: true,
      deploymentId: 'TEAMUP-V040-LOCAL',
      hosts: { mybot: { status: 'ready', reason: '' } },
      capabilities: {
        cliAdapters: { wired: true, builtinCount: 8, customCount: 1, configPath: '~/.teamup/hosts.json' },
      },
    });
    const opsText = JSON.stringify(byIdRef.get('ops-status-card'));
    return { label, avClass: av.className, avText: av.textContent, disp, modeRowRoles, leadOpts, hasCliAdapters: opsText.includes('CLI 插件注册表') && opsText.includes('自定义 1') };
  };
`;
win.byIdRef = byId;
const instrumented = code.slice(0, idx) + probe + '\n})();';
vm.runInNewContext(instrumented, win, { filename: 'workbench.js' });
Promise.resolve(win.__V040_PROBE__()).then((res) => {
  if (res.label !== 'MyBot Custom') throw new Error('label mismatch: ' + res.label);
  if (!res.avClass.includes('is-custom-badge') || res.avText !== 'MB') throw new Error('avatar mismatch: ' + JSON.stringify(res));
  if (!res.disp.includes('mybot')) throw new Error('activeDisplayRoles missing mybot: ' + JSON.stringify(res.disp));
  if (!res.modeRowRoles.includes('mybot')) throw new Error('host modes missing mybot: ' + JSON.stringify(res.modeRowRoles));
  if (JSON.stringify(res.leadOpts) !== JSON.stringify(['codex', 'antigravity'])) throw new Error('leadOpts mismatch: ' + JSON.stringify(res.leadOpts));
  if (!res.hasCliAdapters) throw new Error('ops card missing cliAdapters');
  console.log('V040_FRONTEND_VM_OK');
}).catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", harness, str(wb_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"VM test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("V040_FRONTEND_VM_OK", proc.stdout)

    def test_workbench_js_discuss_roster_divergent_and_disabled_member_vm(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        wb_path = ROOT / "window" / "kimi_vendor" / "workbench.js"
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

class El {
  constructor(tag) {
    this.tagName = String(tag || 'DIV').toUpperCase();
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {} };
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.classList = {
      add: (...c) => { this.className = (this.className + ' ' + c.join(' ')).trim(); },
      remove: () => {},
      toggle: () => {},
      contains: (c) => this.className.split(/\s+/).includes(c),
    };
  }
  get options() { return this.children.filter((c) => c.tagName === 'OPTION'); }
  append(...items) {
    for (const it of items) {
      if (it && typeof it === 'object') this.children.push(it);
      else if (typeof it === 'string') this.textContent += it;
    }
  }
  replaceChildren(...items) { this.children = []; this.textContent = ''; this.append(...items); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ preventDefault() {}, stopPropagation() {}, currentTarget: this, target: this }); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
}

function findAll(root, pred, out = []) {
  if (!root || typeof root !== 'object') return out;
  if (pred(root)) out.push(root);
  for (const ch of (root.children || [])) findAll(ch, pred, out);
  return out;
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const el = new El(id.includes('select') ? 'SELECT' : 'DIV');
    el.id = id;
    byId.set(id, el);
  }
  return byId.get(id);
};

const doc = {
  hidden: false,
  title: 'Team Up',
  activeElement: null,
  documentElement: new El('HTML'),
  head: new El('HEAD'),
  body: new El('BODY'),
  createElement: (t) => new El(t),
  createElementNS: (_ns, t) => new El(t),
  createDocumentFragment: () => new El('FRAGMENT'),
  createTextNode: (t) => String(t),
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};

let currentHosts = [
  { id: 'codex', label: 'Codex', badge: 'CX', builtin: true, enabled: true, configured: true, status: 'ready', capabilities: { lead: true, worker: true } },
  { id: 'kimicode', label: 'Kimi Code', badge: 'KC', builtin: true, enabled: true, configured: true, status: 'ready', capabilities: { lead: false, worker: true } },
  { id: 'dsh', label: 'DSH', badge: 'DS', builtin: true, enabled: true, configured: true, status: 'ready', capabilities: { lead: false, worker: true } },
  { id: 'mybot', label: 'MyBot', badge: 'MB', builtin: false, enabled: true, configured: true, status: 'ready', capabilities: { lead: false, worker: true } },
];

const win = {
  document: doc,
  location: { origin: 'http://127.0.0.1:8766', pathname: '/', search: '', href: 'http://127.0.0.1:8766/' },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  history: { replaceState() {}, pushState() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  SANYUAN_SAMPLE: { snapshotAt: '2026-12-13T00:00:00Z', task: null, agents: [] },
  fetch: async (url) => {
    const u = String(url);
    if (u.includes('/api/hosts')) {
      const enabledIds = currentHosts.filter((h) => h.enabled).map((h) => h.id);
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, source: 'adapter_registry', configPath: '~/.teamup/hosts.json', configLoaded: true, configWarnings: [],
          roles: enabledIds, allRoles: currentHosts.map((h) => h.id), leadRoles: ['codex'],
          builtinCount: 3, customCount: 1, hosts: currentHosts, quotaProvider: { name: 'none', available: false, degraded: true },
        }),
        text: async () => '{}',
      };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, projects: [], roles: {} }), text: async () => '{}' };
  },
  EventSource: function () { this.addEventListener = () => {}; this.close = () => {}; },
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  requestAnimationFrame: (fn) => { if (typeof fn === 'function') fn(); return 0; },
  addEventListener() {}, focus() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  console, AbortSignal, AbortController, URL, URLSearchParams, Intl, Date, Math, JSON, Set, Map, Array, Object, Number, String, Boolean, RegExp, Error, Promise,
};
win.window = win;
win.self = win;

const idx = code.lastIndexOf('})();');
const probe = `
  window.__ROSTER_PROBE__ = async function() {
    await loadHostsCatalog();
    const launched = [];
    const origSubmitDraft = submitDraft;
    submitDraft = async (draftObj) => { launched.push(draftObj); };
    const ev = {
      kind: 'lead-discuss',
      eventId: 'ev-1',
      reply: '对比两套方案',
      source: 'local_cli',
      controllerUsed: 'codex',
      leadRole: 'codex',
      mode: 'bakeoff',
      title: '缓存方案比稿',
      discussionId: 'disc-1',
      stateSeq: 1,
      suggestedRoles: ['mybot', 'kimicode'],
      readyToDispatch: true,
      discussionState: { discussionId: 'disc-1', stateSeq: 1, dispatchLocked: false },
      warnings: [],
      dispatchDraft: { title: '缓存方案', scope: '派工范围', plan: { mybot: '实现A', kimicode: '实现B' }, leadRole: 'codex' },
      bakeoffDraft: { title: '缓存方案比稿', scope: '比稿范围', participants: ['dsh', 'kimicode'], plan: { dsh: '方案A', kimicode: '方案B' }, leadRole: 'codex' },
    };
    const task = { id: 't-1', title: '缓存方案比稿', archived: false, discussionId: 'disc-1', discussionState: { discussionId: 'disc-1', stateSeq: 1, dispatchLocked: false }, events: [ev] };
    projects.splice(0, projects.length, { id: 'p-1', name: 'P1', tasks: [task] });
    activeProjectId = 'p-1';
    activeTaskId = 't-1';

    // Case 1: Divergent bakeoff vs dispatch defaults (P1)
    renderTaskChatHistory(task);
    const hist = history;
    const selectedPills1 = findAll(hist, (el) => el.className.includes('lead-role-pill') && el.className.includes('is-selected')).map((el) => el.textContent);
    const buttons1 = findAll(hist, (el) => el.tagName === 'BUTTON' && el.className.includes('chat-link-btn')).map((el) => ({ text: el.textContent, disabled: el.disabled, el }));
    const bakeoffBtn1 = buttons1.find((b) => b.text === '发起比稿');
    const dispBtn1 = buttons1.find((b) => b.text === '预览派工成员');
    if (!bakeoffBtn1 || bakeoffBtn1.disabled) throw new Error('Expected enabled 发起比稿 in bakeoff mode: ' + JSON.stringify(buttons1.map((b) => b.text)));
    if (!dispBtn1 || dispBtn1.disabled) throw new Error('Expected 预览派工成员 preflight button when rosters diverge');
    if (JSON.stringify(selectedPills1) !== JSON.stringify(['Kimi Code', 'DSH'])) throw new Error('Bakeoff view pills mismatch: ' + JSON.stringify(selectedPills1));

    // Clicking 预览派工成员 switches view without launching unchecked members
    dispBtn1.el.click();
    if (launched.length !== 0) throw new Error('Preflight switch must NOT launch');
    const selectedPills2 = findAll(hist, (el) => el.className.includes('lead-role-pill') && el.className.includes('is-selected')).map((el) => el.textContent);
    const buttons2 = findAll(hist, (el) => el.tagName === 'BUTTON' && el.className.includes('chat-link-btn')).map((el) => ({ text: el.textContent, disabled: el.disabled, el }));
    if (JSON.stringify(selectedPills2) !== JSON.stringify(['Kimi Code', 'MyBot'])) throw new Error('Dispatch view pills mismatch: ' + JSON.stringify(selectedPills2));
    const realDispBtn = buttons2.find((b) => b.text === '按此派工');
    const previewBakeoffBtn = buttons2.find((b) => b.text === '预览比稿成员');
    if (!realDispBtn || !previewBakeoffBtn) throw new Error('Expected 按此派工 and 预览比稿成员 after switch');

    // Switch back to bakeoff view and disable dsh -> must flag missing & block launch (P2)
    previewBakeoffBtn.el.click();
    currentHosts[2].enabled = false;
    await loadHostsCatalog();
    renderTaskChatHistory(task);
    const missingPills = findAll(hist, (el) => el.dataset && el.dataset.missingRole).map((el) => el.dataset.missingRole);
    const bakeoffBtnAfterDisable = findAll(hist, (el) => el.tagName === 'BUTTON' && el.textContent === '发起比稿')[0];
    if (JSON.stringify(missingPills) !== JSON.stringify(['dsh'])) throw new Error('Disabled member dsh must be flagged as missing: ' + JSON.stringify(missingPills));
    if (!bakeoffBtnAfterDisable || !bakeoffBtnAfterDisable.disabled) throw new Error('发起比稿 must be disabled when an intended member is disabled');
    await launchDraftFromDiscussion(task, buildBakeoffDraftForRoles(ev, ['kimicode', 'mybot']), false, ev);
    if (launched.length !== 0) throw new Error('launchDraftFromDiscussion must refuse when intended roster has disabled members');

    // Removing missing pill + adding MyBot explicitly makes both rosters equal,
    // yet mode switcher MUST stay visible and subsequent bakeoff edits MUST NOT overwrite dispatch roster (R6 P2)
    const deadPill = findAll(hist, (el) => el.dataset && el.dataset.missingRole === 'dsh')[0];
    deadPill.click();
    const mybotPill = findAll(hist, (el) => el.className.includes('lead-role-pill') && el.textContent === 'MyBot')[0];
    mybotPill.click();
    const switchBtnsAfterConverge = findAll(hist, (el) => el.dataset && el.dataset.rosterMode);
    if (switchBtnsAfterConverge.length !== 2) throw new Error('Mode switcher must stay visible after split rosters converge');
    const mybotPillUncheck = findAll(hist, (el) => el.className.includes('lead-role-pill') && el.textContent === 'MyBot')[0];
    mybotPillUncheck.click();
    if (JSON.stringify(ev.bakeoffIntendedRoles) !== JSON.stringify(['kimicode'])) {
      throw new Error('Bakeoff roster should drop mybot: ' + JSON.stringify(ev.bakeoffIntendedRoles));
    }
    if (JSON.stringify(ev.dispatchIntendedRoles) !== JSON.stringify(['mybot', 'kimicode'])) {
      throw new Error('Dispatch roster must NOT be overwritten when editing bakeoff after convergence: ' + JSON.stringify(ev.dispatchIntendedRoles));
    }
    const mybotPillRecheck = findAll(hist, (el) => el.className.includes('lead-role-pill') && el.textContent === 'MyBot')[0];
    mybotPillRecheck.click();

    const bakeoffBtnReady = findAll(hist, (el) => el.tagName === 'BUTTON' && el.textContent === '发起比稿')[0];
    if (!bakeoffBtnReady || bakeoffBtnReady.disabled) throw new Error('发起比稿 should re-enable after user explicitly resolves disabled member');
    bakeoffBtnReady.click();
    await Promise.resolve();
    if (launched.length !== 1 || launched[0].taskKind !== 'bakeoff' || !launched[0].plan.mybot || !launched[0].plan.kimicode || launched[0].plan.dsh) {
      throw new Error('Unexpected launched bakeoff draft: ' + JSON.stringify(launched));
    }

    // R6 P1: Real newCopy ("再跑一次") on discussion-derived bakeoff & ordinary dispatch drafts
    const rerunBakeoffChild = {
      id: 't-bo-child',
      title: '缓存方案比稿',
      archived: false,
      sourceDiscussionTaskId: 't-1',
      sourceDiscussionId: 'disc-1',
      sourceDiscussionSeq: 1,
      requestId: 'req-bo-1',
      draft: launched[0],
      events: [],
    };
    const dispDraftObj = buildDispatchDraftForRoles(ev, ['kimicode', 'mybot']);
    const rerunDispChild = {
      id: 't-disp-child',
      title: '缓存方案',
      archived: false,
      sourceDiscussionTaskId: 't-1',
      sourceDiscussionId: 'disc-1',
      sourceDiscussionSeq: 1,
      requestId: 'req-disp-1',
      draft: dispDraftObj,
      events: [],
    };
    projects[0].tasks.push(rerunBakeoffChild, rerunDispChild);
    requests.set('req-bo-1', { requestId: 'req-bo-1', state: 'committed', dedupeKey: stableDraftKey('p-1', 't-bo-child', rerunBakeoffChild.draft), task: rerunBakeoffChild, draft: rerunBakeoffChild.draft });
    requests.set('req-disp-1', { requestId: 'req-disp-1', state: 'committed', dedupeKey: stableDraftKey('p-1', 't-disp-child', rerunDispChild.draft), task: rerunDispChild, draft: rerunDispChild.draft });

    // Bakeoff rerun succeeds
    activeTaskId = 't-bo-child';
    currentRequest = 'req-bo-1';
    syncNewCopyButton();
    draftControls();
    if (newCopy.hidden || newCopy.disabled) throw new Error('newCopy should be enabled for committed bakeoff child');
    const beforeBo = launched.length;
    newCopy.click();
    await Promise.resolve();
    if (launched.length !== beforeBo + 1 || launched[launched.length - 1].taskKind !== 'bakeoff') {
      throw new Error('newCopy failed to rerun bakeoff draft: ' + JSON.stringify(launched.slice(beforeBo)));
    }

    // Ordinary dispatch rerun succeeds
    activeTaskId = 't-disp-child';
    currentRequest = 'req-disp-1';
    syncNewCopyButton();
    draftControls();
    if (newCopy.hidden || newCopy.disabled) throw new Error('newCopy should be enabled for committed dispatch child');
    const beforeDisp = launched.length;
    newCopy.click();
    await Promise.resolve();
    if (launched.length !== beforeDisp + 1 || launched[launched.length - 1].taskKind === 'bakeoff') {
      throw new Error('newCopy failed to rerun ordinary dispatch draft: ' + JSON.stringify(launched.slice(beforeDisp)));
    }

    // Disabling mybot MUST block newCopy rerun on both ordinary & bakeoff drafts
    currentHosts[3].enabled = false;
    await loadHostsCatalog();
    const beforeBlocked = launched.length;
    newCopy.click();
    await Promise.resolve();
    activeTaskId = 't-bo-child';
    currentRequest = 'req-bo-1';
    newCopy.click();
    await Promise.resolve();
    if (launched.length !== beforeBlocked) {
      throw new Error('newCopy must block rerun when a frozen plan member is disabled');
    }

    submitDraft = origSubmitDraft;
    return { ok: true };
  };
`;
win.byIdRef = byId;
win.findAll = findAll;
win.currentHosts = currentHosts;
const instrumented = code.slice(0, idx) + probe + '\n})();';
vm.runInNewContext(instrumented, win, { filename: 'workbench.js' });
Promise.resolve(win.__ROSTER_PROBE__()).then(() => {
  console.log('V040_ROSTER_VM_OK');
}).catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", harness, str(wb_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"Roster VM test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("V040_ROSTER_VM_OK", proc.stdout)

    def test_v040_version_anchor(self) -> None:
        self.assertEqual(VERSION, "0.9.0")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V090-LOCAL")


if __name__ == "__main__":
    unittest.main()
