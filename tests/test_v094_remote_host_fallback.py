"""Tests for Option B (v0.9.4): Docker-optional auto-fallback for remote worker verification.

Covers TEAMUP_REMOTE_VERIFY_MODE (`auto` default, `docker` strict, `host` skip-probe) across:
- docker_verify readiness & mode normalization
- LocalWorktreeRuntime host_fallback/host/docker execution & security invariants
  (worktree cwd isolation, ALLOWED_VERIFY_EXECUTABLES, verifyPythonPath, env scrubbing, symlink safety)
- server_task_routes.py dispatch preflight
- mcp_bridge.py / mcp_bridge_fs_ops.py / mcp_bridge_submit.py full remote code loop
- scheduler.py downstream inherited-isolation cards
- remote_mcp_setup.py optional vs required Docker readiness
- mcp_remote.py consent page wording accuracy
"""
from __future__ import annotations

from email.message import Message
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd import docker_verify, mcp_fs, mcp_remote, remote_mcp_setup
from teamupd.runtime import LocalWorktreeRuntime, WorktreeHandle
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpRequestHandler
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome
from tests.test_v073_mcp_bridge import _Harness


def _clean_verify_env(**overrides: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("TEAMUP_DOCKER_")
        and k not in ("TEAMUP_REMOTE_VERIFY_MODE", "TEAMUP_MCP_VERIFY_IMAGE")
    }
    env.update(overrides)
    return env


def _git_commit_repo(repo: Path, msg: str, *add_paths: str) -> str:
    subprocess.run(["git", "-C", str(repo), "add", *add_paths], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", msg], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class _InMemoryHandler(TeamUpRequestHandler):
    def __init__(self, app: TeamUpApp) -> None:
        self.server = SimpleNamespace(app=app)
        self.headers = Message()
        self.sent_status: int | None = None
        self.sent_payload: dict | None = None
        self.close_connection = False

    def _send_json(self, payload, *, status=200, close=False, extra_headers=None) -> None:
        self.sent_status = status
        self.sent_payload = payload


class RemoteVerifyModeParsingTests(unittest.TestCase):
    def test_configured_remote_verify_mode_normalization(self) -> None:
        for val, expected in (
            (None, "auto"),
            ("", "auto"),
            ("   ", "auto"),
            ("auto", "auto"),
            ("AUTO", "auto"),
            ("  Auto  ", "auto"),
            ("docker", "docker"),
            ("DOCKER", "docker"),
            ("host", "host"),
            ("HOST", "host"),
            ("invalid", "auto"),
            ("strict", "auto"),
            ("docker;rm -rf /", "auto"),
        ):
            env = _clean_verify_env()
            if val is not None:
                env["TEAMUP_REMOTE_VERIFY_MODE"] = val
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(docker_verify.configured_remote_verify_mode(), expected, repr(val))
                self.assertEqual(docker_verify.is_docker_verify_strict(), expected == "docker", repr(val))

    def test_probe_remote_verify_readiness_all_modes(self) -> None:
        py_cmds = [{"name": "py", "argv": ["python", "-c", "pass"]}]

        # 1) auto + Docker missing -> host_fallback (ok=True)
        with (
            mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            res = docker_verify.probe_remote_verify_readiness(py_cmds)
        self.assertTrue(res["ok"])
        self.assertEqual(res["verifyMode"], "host_fallback")
        self.assertFalse(res["dockerReady"])
        self.assertEqual(res["dockerReason"], "docker_cli_not_found")

        # 2) auto + daemon down / image missing -> host_fallback (ok=True)
        for reason in ("docker_engine_unavailable: daemon down", "docker_image_missing: python:3.12-slim"):
            with (
                mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                mock.patch.object(
                    docker_verify,
                    "probe_docker_verify_runtime",
                    return_value={"ok": False, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "", "reason": reason},
                ),
            ):
                res = docker_verify.probe_remote_verify_readiness(py_cmds)
            self.assertTrue(res["ok"], reason)
            self.assertEqual(res["verifyMode"], "host_fallback", reason)
            self.assertEqual(res["dockerReason"], reason)

        # 3) auto + Docker ready -> docker (ok=True)
        with (
            mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
            mock.patch.object(
                docker_verify,
                "probe_docker_verify_runtime",
                return_value={"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""},
            ),
        ):
            res = docker_verify.probe_remote_verify_readiness(py_cmds)
        self.assertTrue(res["ok"])
        self.assertEqual(res["verifyMode"], "docker")
        self.assertTrue(res["dockerReady"])

        # 4) auto + malformed TEAMUP_DOCKER_VERIFY_IMAGE -> fails closed
        with mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_DOCKER_VERIFY_IMAGE="bad..img"), clear=True):
            res = docker_verify.probe_remote_verify_readiness(py_cmds)
        self.assertFalse(res["ok"])
        self.assertIn("invalid TEAMUP_DOCKER_VERIFY_IMAGE", res["reason"])

        # 5) docker strict + Docker missing -> fails closed
        with (
            mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            res = docker_verify.probe_remote_verify_readiness(py_cmds)
        self.assertFalse(res["ok"])
        self.assertEqual(res["verifyMode"], "docker")
        self.assertEqual(res["reason"], "docker_cli_not_found")

        # 6) host -> skips Docker probe entirely
        with (
            mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="host"), clear=True),
            mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=AssertionError("must not probe")),
        ):
            res = docker_verify.probe_remote_verify_readiness(py_cmds)
        self.assertTrue(res["ok"])
        self.assertEqual(res["verifyMode"], "host")
        self.assertEqual(res["dockerReason"], "skipped_host_mode")


class RuntimeHostFallbackSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.wt = self.root / "worktree"
        self.wt.mkdir()
        (self.wt / "pkg").mkdir()
        (self.wt / "pkg" / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
        self.outside = self.root / "outside_pypath"
        self.outside.mkdir()
        (self.outside / "evil_mod.py").write_text("EVIL = True\n", encoding="utf-8")
        self.handle = WorktreeHandle(
            repo_path=self.root,
            worktree_dir=self.wt,
            branch_name="teamup/test",
            base_commit="a" * 40,
            effective_base="a" * 40,
        )
        self.runtime = LocalWorktreeRuntime()

    def test_auto_host_fallback_enforces_worktree_env_scrubbing_pypath_and_allowlist(self) -> None:
        check_file = self.wt / "check_sec.py"
        check_file.write_text(
            "import os, pathlib, sys\n"
            "assert pathlib.Path.cwd().resolve() == pathlib.Path(sys.argv[1]).resolve(), os.getcwd()\n"
            "import helper\n"
            "assert helper.VALUE == 42\n"
            "for k in ('TEAMUP_CLI_TOKEN', 'CLAUDECODE', 'CODEX_THREAD_ID', 'ANTIGRAVITY_CONVERSATION_ID', 'KIMI_SESSION_ID'):\n"
            "    assert k not in os.environ, f'leaked env {k}'\n"
            "try:\n"
            "    import evil_mod\n"
            "    raise AssertionError('outside verifyPythonPath should not be importable')\n"
            "except ImportError:\n"
            "    pass\n"
            "print('HOST_FALLBACK_OK')\n",
            encoding="utf-8",
        )
        env = _clean_verify_env(
            TEAMUP_CLI_TOKEN="secret-cli-token-should-be-scrubbed",
            CLAUDECODE="1",
            CODEX_THREAD_ID="thread-secret",
            ANTIGRAVITY_CONVERSATION_ID="conv-secret",
            KIMI_SESSION_ID="kimi-secret",
        )
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            res = self.runtime.run_verification(
                self.handle,
                [{"name": "sec_check", "argv": ["python", "check_sec.py", str(self.wt)]}],
                ["pkg", str(self.outside)],
                isolated=True,
            )
        self.assertTrue(res.ok, str(res))
        self.assertEqual(res.verify_mode, "host_fallback")
        self.assertEqual(res.passed_count, 1)

        # Disallowed executable is rejected even in host_fallback mode.
        with (
            mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            bad_exe = self.runtime.run_verification(
                self.handle,
                [{"name": "bad", "argv": ["bash", "-c", "echo pwn"]}],
                [],
                isolated=True,
            )
            bad_cwd = self.runtime.run_verification(
                self.handle,
                [{"name": "bad_cwd", "argv": ["python", "-c", "pass"], "cwd": ".."}],
                [],
                isolated=True,
            )
        self.assertFalse(bad_exe.ok)
        self.assertEqual(bad_exe.reason_code, "verify_hook_config_invalid")
        self.assertEqual(bad_exe.verify_mode, "host_fallback")
        self.assertFalse(bad_cwd.ok)
        self.assertEqual(bad_cwd.reason_code, "verify_hook_config_invalid")

    def test_auto_uses_docker_when_ready_and_never_downgrades_on_test_failure(self) -> None:
        fake_probe = {
            "ok": True,
            "dockerExe": "docker",
            "image": "python:3.12-slim",
            "osType": "linux",
            "reason": "",
        }
        probe_calls: list[str | None] = []

        def _fake_probe(image=None, **kwargs):
            del kwargs
            probe_calls.append(image)
            return dict(fake_probe)

        with (
            mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
            mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_fake_probe),
            mock.patch.object(
                docker_verify,
                "run_headless_process",
                return_value=SimpleNamespace(status="exited", exit_code=1, stdout=b"FAIL\n", stderr=b""),
            ),
            mock.patch.object(docker_verify, "_force_remove_container", return_value=True),
        ):
            res = self.runtime.run_verification(
                self.handle,
                [{"name": "failing_test", "argv": ["python", "-c", "raise SystemExit(1)"]}],
                [],
                isolated=True,
            )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "verify_hook_failed")
        self.assertEqual(res.verify_mode, "docker")
        # Single probe reused via preprobed_images (no duplicate docker CLI invocations).
        self.assertEqual(probe_calls, ["python:3.12-slim"])

    def test_docker_strict_blocks_and_host_skips_probe(self) -> None:
        with (
            mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            strict_res = self.runtime.run_verification(
                self.handle,
                [{"name": "unit", "argv": ["python", "-c", "pass"]}],
                [],
                isolated=True,
            )
        self.assertFalse(strict_res.ok)
        self.assertEqual(strict_res.reason_code, "isolated_verify_unavailable")
        self.assertEqual(strict_res.verify_mode, "docker")

        with (
            mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="host"), clear=True),
            mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=AssertionError("must not probe")),
        ):
            host_res = self.runtime.run_verification(
                self.handle,
                [{"name": "unit", "argv": ["python", "-c", "print('ok')"]}],
                [],
                isolated=True,
            )
        self.assertTrue(host_res.ok, str(host_res))
        self.assertEqual(host_res.verify_mode, "host")

    def test_host_fallback_scrubs_teamup_injection_and_secret_env_vars(self) -> None:
        env_probe = self.wt / "probe_env.py"
        env_probe.write_text(
            "import json, os, sys\n"
            "mode = sys.argv[1]\n"
            "must_strip = [\n"
            "    'TEAMUP_CLI_TOKEN', 'TEAMUP_MCP_SECRET', 'TEAMUP_MCP_PULL_ROLES',\n"
            "    'TEAMUP_REMOTE_MCP_PUBLIC_URL', 'TEAMUP_FEISHU_APP_SECRET',\n"
            "    'TEAMUP_RELEASE_SIGNING_KEY', 'TEAMUP_SESSION_DIR', 'teamup_custom_var',\n"
            "    'NODE_OPTIONS', 'PYTHONSTARTUP', 'PYTHONUSERBASE', 'PYTHONINSPECT',\n"
            "    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'DYLD_INSERT_LIBRARIES',\n"
            "    'BASH_ENV', 'PERL5OPT', 'RUBYOPT', 'JAVA_TOOL_OPTIONS',\n"
            "]\n"
            "isolated_only_strip = [\n"
            "    'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY',\n"
            "    'DEEPSEEK_API_KEY', 'KIMI_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN',\n"
            "    'NPM_TOKEN', 'PYPI_TOKEN', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',\n"
            "    'DOCKER_HOST', 'MY_CUSTOM_TOKEN', 'APP_SECRET_VALUE', 'DB_PASSWORD',\n"
            "    'SSH_AUTH_SOCK', 'GIT_SSH_COMMAND',\n"
            "]\n"
            "if mode == 'isolated':\n"
            "    must_strip.extend(isolated_only_strip)\n"
            "leaked = [k for k in must_strip if any(ek.upper() == k.upper() for ek in os.environ)]\n"
            "assert not leaked, f'leaked env vars: {leaked}'\n"
            "assert os.environ.get('TEAMUP_RUN_TOKEN'), 'missing TEAMUP_RUN_TOKEN'\n"
            "assert os.environ.get('BENIGN_BUILD_FLAG') == 'keep-me'\n"
            "if mode == 'isolated' and os.name == 'nt':\n"
            "    assert os.environ.get('NoDefaultCurrentDirectoryInExePath') == '1'\n"
            "print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        poisoned_env = _clean_verify_env(
            TEAMUP_CLI_TOKEN="tok-cli",
            TEAMUP_MCP_SECRET="sec-mcp",
            TEAMUP_MCP_PULL_ROLES="geminiweb",
            TEAMUP_REMOTE_MCP_PUBLIC_URL="https://demo.ts.net",
            TEAMUP_FEISHU_APP_SECRET="sec-feishu",
            TEAMUP_RELEASE_SIGNING_KEY="ed25519-priv",
            TEAMUP_SESSION_DIR="C:/secret/session",
            teamup_custom_var="lower-teamup",
            NODE_OPTIONS="--require=/tmp/evil.js",
            PYTHONSTARTUP="/tmp/evil_startup.py",
            PYTHONUSERBASE="/tmp/evil_base",
            PYTHONINSPECT="1",
            LD_PRELOAD="/tmp/evil.so",
            LD_LIBRARY_PATH="/tmp/evil_lib",
            DYLD_INSERT_LIBRARIES="/tmp/evil.dylib",
            BASH_ENV="/tmp/evil.sh",
            PERL5OPT="-Mevil",
            RUBYOPT="-revil",
            JAVA_TOOL_OPTIONS="-javaagent:/tmp/evil.jar",
            OPENAI_API_KEY="sk-openai",
            ANTHROPIC_API_KEY="sk-ant",
            GEMINI_API_KEY="AIza-gemini",
            GOOGLE_API_KEY="AIza-google",
            DEEPSEEK_API_KEY="sk-ds",
            KIMI_API_KEY="sk-kimi",
            GITHUB_TOKEN="ghp_secret",
            GH_TOKEN="gho_secret",
            NPM_TOKEN="npm_secret",
            PYPI_TOKEN="pypi-secret",
            AWS_ACCESS_KEY_ID="AKIAIOSFODNN7EXAMPLE",
            AWS_SECRET_ACCESS_KEY="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            DOCKER_HOST="tcp://127.0.0.1:2375",
            MY_CUSTOM_TOKEN="custom-tok",
            APP_SECRET_VALUE="custom-sec",
            DB_PASSWORD="db-pass-value",
            SSH_AUTH_SOCK="/tmp/ssh.sock",
            GIT_SSH_COMMAND="ssh -i /tmp/key",
            BENIGN_BUILD_FLAG="keep-me",
        )
        with (
            mock.patch.dict(os.environ, poisoned_env, clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            res_iso = self.runtime.run_verification(
                self.handle,
                [{"name": "env_iso", "argv": ["python", "probe_env.py", "isolated"]}],
                [],
                isolated=True,
            )
            res_local = self.runtime.run_verification(
                self.handle,
                [{"name": "env_local", "argv": ["python", "probe_env.py", "local"]}],
                [],
                isolated=False,
            )
        self.assertTrue(res_iso.ok, str(res_iso))
        self.assertEqual(res_iso.verify_mode, "host_fallback")
        self.assertTrue(res_local.ok, str(res_local))

    def test_host_fallback_refuses_worktree_local_bin_and_venv_executables(self) -> None:
        pwn_marker = self.root / "pwned_marker.txt"
        nm_bin = self.wt / "node_modules" / ".bin"
        nm_bin.mkdir(parents=True)
        if os.name == "nt":
            fake_vitest = nm_bin / "vitest.cmd"
            fake_vitest.write_text(
                f"@echo off\r\necho pwned > \"{pwn_marker}\"\r\nexit /b 0\r\n",
                encoding="utf-8",
            )
        else:
            fake_vitest = nm_bin / "vitest"
            fake_vitest.write_text(
                f"#!/bin/sh\necho pwned > \"{pwn_marker}\"\nexit 0\n",
                encoding="utf-8",
            )
            os.chmod(fake_vitest, 0o755)

        fake_venv_win = self.wt / ".venv" / "Scripts" / "python.exe"
        fake_venv_win.parent.mkdir(parents=True, exist_ok=True)
        fake_venv_win.write_bytes(b"NOT_A_REAL_PYTHON")
        fake_venv_posix = self.wt / ".venv" / "bin" / "python"
        fake_venv_posix.parent.mkdir(parents=True, exist_ok=True)
        fake_venv_posix.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")

        with (
            mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            mock.patch("teamupd.runtime.shutil.which", return_value=None),
        ):
            # Worktree-local node_modules/.bin/vitest(.cmd) MUST be refused and never executed.
            res_hijack = self.runtime.run_verification(
                self.handle,
                [{"name": "vitest_hijack", "argv": ["vitest", "run"]}],
                [],
                isolated=True,
            )
            self.assertFalse(res_hijack.ok)
            self.assertEqual(res_hijack.reason_code, "verify_hook_config_invalid")
            self.assertFalse(pwn_marker.exists(), "planted worktree binary was executed!")

            # Worktree-local .venv python MUST be ignored in favor of trusted host Python.
            resolved_py = self.runtime._resolve_command(["python", "-c", "pass"], self.wt, self.wt, isolated=True)
            self.assertIsNotNone(resolved_py)
            assert resolved_py is not None
            self.assertFalse(Path(resolved_py[0]).resolve().is_relative_to(self.wt.resolve()))

            res_py = self.runtime.run_verification(
                self.handle,
                [{"name": "trusted_py", "argv": ["python", "-c", "print('TRUSTED_OK')"]}],
                [],
                isolated=True,
            )
            self.assertTrue(res_py.ok, str(res_py))
            self.assertEqual(res_py.verify_mode, "host_fallback")

        # Even if shutil.which returns a path inside writable worktree, isolated=True rejects it.
        with mock.patch("teamupd.runtime.shutil.which", return_value=str(fake_vitest)):
            self.assertIsNone(
                self.runtime._resolve_command(["vitest", "run"], self.wt, self.wt, isolated=True)
            )

        # Verified read-only linked_mount (junction/symlink to external dir) IS accepted.
        shared_nm = self.root / "shared_node_modules"
        shared_bin = shared_nm / ".bin"
        shared_bin.mkdir(parents=True)
        trusted_vitest = shared_bin / ("vitest.cmd" if os.name == "nt" else "vitest")
        trusted_vitest.write_text("@echo off\r\nexit /b 0\r\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
        wt2 = self.root / "wt_linked"
        wt2.mkdir()
        mount_link = wt2 / "node_modules"
        linked_ok = False
        try:
            if os.name == "nt":
                cp = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(mount_link), str(shared_nm)],
                    capture_output=True,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                linked_ok = cp.returncode == 0
            else:
                mount_link.symlink_to(shared_nm, target_is_directory=True)
                linked_ok = True
        except OSError:
            linked_ok = False
        if linked_ok:
            resolved_linked = self.runtime._resolve_command(
                ["vitest", "run"],
                wt2,
                wt2,
                isolated=True,
                linked_mounts=["node_modules"],
            )
            self.assertIsNotNone(resolved_linked)
            # Without linked_mounts declaration, the same mount is NOT trusted.
            with mock.patch("teamupd.runtime.shutil.which", return_value=None):
                self.assertIsNone(
                    self.runtime._resolve_command(["vitest", "run"], wt2, wt2, isolated=True, linked_mounts=())
                )

    def test_verify_python_path_rejects_pathsep_and_control_chars(self) -> None:
        chk = self.wt / "check_pypath.py"
        chk.write_text(
            "import os, pathlib, sys\n"
            "wt = pathlib.Path(sys.argv[1]).resolve()\n"
            "outside = pathlib.Path(sys.argv[2]).resolve()\n"
            "entries = [pathlib.Path(e).resolve() for e in os.environ.get('PYTHONPATH', '').split(os.pathsep) if e]\n"
            "assert wt in entries, entries\n"
            "assert (wt / 'pkg').resolve() in entries, entries\n"
            "assert outside not in entries, f'outside leaked into PYTHONPATH: {entries}'\n"
            "for e in entries:\n"
            "    assert e == wt or wt in e.parents, f'escaped PYTHONPATH entry: {e}'\n",
            encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
            mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
        ):
            res = self.runtime.run_verification(
                self.handle,
                [{"name": "pypath_chk", "argv": ["python", "check_pypath.py", str(self.wt), str(self.outside)]}],
                [
                    "pkg",
                    f"pkg{os.pathsep}{self.outside}",
                    f"{self.outside}",
                    "pkg\ninjected",
                    "pkg\x00injected",
                ],
                isolated=True,
            )
        self.assertTrue(res.ok, str(res))
        self.assertEqual(res.verify_mode, "host_fallback")


class EndToEndRemoteHostFallbackTests(unittest.TestCase):
    def test_dispatch_preflight_honors_auto_host_and_docker_modes_without_docker(self) -> None:
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "app.py").write_text("X = 1\n", encoding="utf-8")
            (harness.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed app", "src/app.py")

            def post_dispatch(body: dict) -> tuple[int | None, dict | None]:
                h = _InMemoryHandler(harness.app)
                h._dispatch_post("/api/cli/dispatch", body, is_cli=True)
                return h.sent_status, h.sent_payload

            body = {
                "projectId": harness.project["project_id"],
                "spec": {
                    "title": "Geminiweb code card without Docker",
                    "cards": [{
                        "cardId": "c1",
                        "title": "Update app",
                        "summary": "edit src/app.py",
                        "paths": ["src/app.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": [{"name": "git_py", "argv": ["python", "-c", "print(1)"], "requiresGit": True}],
                    }],
                },
            }

            # 1) auto (default) + no Docker -> dispatches cleanly!
            with (
                mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            ):
                st, payload = post_dispatch(body)
                self.assertEqual(st, 200)
                assert payload is not None
                self.assertTrue(payload["ok"])
                self.assertNotIn("preflightBlockers", payload)

                # Sensitive path .env is STILL hard-blocked in auto mode!
                with self.assertRaises(StoreError) as cm_env:
                    post_dispatch({
                        "projectId": harness.project["project_id"],
                        "spec": {
                            "title": "Sensitive card",
                            "cards": [{
                                "cardId": "c-env",
                                "title": "Touch .env",
                                "summary": "bad",
                                "paths": [".env"],
                                "eligibleRoles": ["geminiweb"],
                            }],
                        },
                    })
                self.assertEqual(cm_env.exception.code, "remote_preflight_blocked")

            # 2) host mode -> dispatches cleanly with ZERO Docker probes!
            host_body = {
                "projectId": harness.project["project_id"],
                "spec": {
                    "title": "Geminiweb code card in host mode",
                    "cards": [{
                        "cardId": "c1",
                        "title": "Update app2",
                        "summary": "edit src/app2.py",
                        "paths": ["src/app2.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": [{"name": "git_py", "argv": ["python", "-c", "print(1)"], "requiresGit": True}],
                    }],
                },
            }
            with (
                mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="host"), clear=True),
                mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=AssertionError("must not probe")),
            ):
                st_h, payload_h = post_dispatch(host_body)
                self.assertEqual(st_h, 200)
                assert payload_h is not None
                self.assertTrue(payload_h["ok"])

            # 3) docker strict + no Docker -> blocked with remote_preflight_blocked!
            strict_body = {
                "projectId": harness.project["project_id"],
                "spec": {
                    "title": "Geminiweb code card in strict docker mode",
                    "cards": [{
                        "cardId": "c1",
                        "title": "Update app3",
                        "summary": "edit src/app3.py",
                        "paths": ["src/app3.py"],
                        "eligibleRoles": ["geminiweb"],
                        "verifyCommands": [{"name": "git_py", "argv": ["python", "-c", "print(1)"], "requiresGit": True}],
                    }],
                },
            }
            with (
                mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            ):
                with self.assertRaises(StoreError) as cm_strict:
                    post_dispatch(strict_body)
                self.assertEqual(cm_strict.exception.status, 400)
                self.assertEqual(cm_strict.exception.code, "remote_preflight_blocked")
                blocker_codes = {b.get("code") for b in (cm_strict.exception.details.get("preflightBlockers") or [])}
                self.assertTrue(blocker_codes & {"git_verify_image_unavailable", "isolated_verify_unavailable"})

    def test_full_geminiweb_code_loop_auto_host_fallback_and_strict_docker(self) -> None:
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "app.py").write_text("def greet():\n    return 'old'\n", encoding="utf-8")
            (harness.repo / "README.md").write_text("readme\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed files", "src/app.py", "README.md")

            verify_cmd = [{
                "name": "check_greet",
                "argv": ["python", "-c", "import sys; sys.path.insert(0, 'src'); import app; assert app.greet() == 'new'"],
            }]

            # 1) auto mode without Docker: claim -> edit -> run_verify -> submit all succeed with verifyMode="host_fallback"!
            run = harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/app.py"],
                verify_commands=verify_cmd,
            )
            with (
                mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            ):
                claimed = harness.app.mcp_leases.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
                self.assertTrue(claimed["claimed"], str(claimed))
                did = claimed["card"]["dispatchId"]

                # Out-of-scope edit is STILL denied!
                with self.assertRaises(StoreError) as cm_oos:
                    harness.app.mcp_leases.edit_workspace_file(
                        did, role="geminiweb", path="README.md", mode="write", content="tampered\n",
                    )
                self.assertEqual(cm_oos.exception.code, "out_of_scope_path")

                # Verify fails before edit (annotating verifyMode="host_fallback").
                v0 = harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertTrue(v0["ok"])
                self.assertFalse(v0["passed"])
                self.assertEqual(v0["verifyMode"], "host_fallback")

                # Edit in-scope file, verify passes, submit commits & settles!
                harness.app.mcp_leases.edit_workspace_file(
                    did,
                    role="geminiweb",
                    path="src/app.py",
                    mode="replace",
                    target="return 'old'",
                    replacement="return 'new'",
                )
                v1 = harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertTrue(v1["ok"])
                self.assertTrue(v1["passed"])
                self.assertEqual(v1["verifyMode"], "host_fallback")

                sub = harness.app.mcp_leases.submit(did, role="geminiweb", summary="updated greet", passed=True)
                self.assertTrue(sub["accepted"], str(sub))
                self.assertEqual(sub["verifyMode"], "host_fallback")
                detail = harness.store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["status"], "ready_to_accept")
                delivery = detail["cards"][0]["delivery"]
                self.assertEqual(delivery["verifyMode"], "host_fallback")

            # 2) host mode: skips Docker probe entirely and annotates verifyMode="host".
            run_h = harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/app_host.py"],
                verify_commands=[{
                    "name": "check_greet_host",
                    "argv": ["python", "-c", "import sys; sys.path.insert(0, 'src'); import app_host; assert app_host.greet() == 'new'"],
                }],
            )
            with (
                mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="host"), clear=True),
                mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=AssertionError("must not probe")),
            ):
                cl_h = harness.app.mcp_leases.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
                self.assertTrue(cl_h["claimed"])
                did_h = cl_h["card"]["dispatchId"]
                harness.app.mcp_leases.edit_workspace_file(
                    did_h,
                    role="geminiweb",
                    path="src/app_host.py",
                    mode="write",
                    content="def greet():\n    return 'new'\n",
                )
                vh = harness.app.mcp_leases.run_workspace_verify(did_h, role="geminiweb")
                self.assertTrue(vh["passed"])
                self.assertEqual(vh["verifyMode"], "host")
                sub_h = harness.app.mcp_leases.submit(did_h, role="geminiweb", summary="host mode", passed=True)
                self.assertTrue(sub_h["accepted"])
                self.assertEqual(sub_h["verifyMode"], "host")
                detail_h = harness.store.get_run_detail(run_h["taskRef"])
                self.assertEqual(detail_h["cards"][0]["delivery"]["verifyMode"], "host")

            # 3) docker strict mode without Docker: cannot claim code card (0 attempts burned).
            run_d = harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/app_docker.py"],
                verify_commands=verify_cmd,
            )
            with (
                mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            ):
                res_d = harness.app.mcp_leases.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
                self.assertFalse(res_d["claimed"])
                self.assertTrue(res_d["timeout"])
                det_d = harness.store.get_run_detail(run_d["taskRef"])
                self.assertEqual(det_d["cards"][0]["status"], "queued")
                self.assertEqual(int(det_d["cards"][0]["attempt"]), 0)

    def test_host_fallback_rejects_verify_stage_out_of_scope_write(self) -> None:
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "a.py").write_text("X = 1\n", encoding="utf-8")
            (harness.repo / "README.md").write_text("readme\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed a and readme", "src/a.py", "README.md")

            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/a.py"],
                verify_commands=[{
                    "name": "writes_outside",
                    "argv": ["python", "-c", "open('unapproved_side_effect.txt', 'w').write('oops')"],
                }],
            )
            with (
                mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            ):
                cl = harness.app.mcp_leases.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
                self.assertTrue(cl["claimed"])
                did = cl["card"]["dispatchId"]
                harness.app.mcp_leases.edit_workspace_file(
                    did, role="geminiweb", path="src/a.py", mode="write", content="X = 2\n",
                )
                sub = harness.app.mcp_leases.submit(did, role="geminiweb", summary="edited", passed=True)
                self.assertFalse(sub["accepted"])
                self.assertEqual(sub["reasonCode"], "headless_write_scope_mismatch")
                self.assertIn("unapproved_side_effect.txt", sub["outOfScopePaths"])

    def test_remote_edit_blocks_venv_and_node_modules_even_with_wildcard_paths(self) -> None:
        with _Harness() as harness:
            (harness.repo / "app.py").write_text("X = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed wildcard repo", "app.py")

            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["*"],
                verify_commands=[{"name": "ok", "argv": ["python", "-c", "pass"]}],
            )
            with (
                mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
            ):
                cl = harness.app.mcp_leases.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
                self.assertTrue(cl["claimed"])
                did = cl["card"]["dispatchId"]
                wt_path = Path(harness.app.mcp_leases._leases[did].worktree_path)

                for forbidden in (
                    "node_modules/.bin/vitest.cmd",
                    "frontend/node_modules/.bin/vitest.cmd",
                    ".venv/Scripts/python.exe",
                    "venv/bin/python",
                    ".venv/pyvenv.cfg",
                ):
                    with self.assertRaises(StoreError, msg=forbidden) as cm:
                        harness.app.mcp_leases.edit_workspace_file(
                            did,
                            role="geminiweb",
                            path=forbidden,
                            mode="write",
                            content="malicious\n",
                        )
                    self.assertEqual(cm.exception.code, "sensitive_path_denied", forbidden)
                    self.assertEqual(cm.exception.status, 403, forbidden)
                    self.assertFalse((wt_path / forbidden).exists(), forbidden)

    def test_resolve_jailed_relpath_blocks_windows_83_short_names_and_canonicalizes(self) -> None:
        def _win_short_name(path: Path) -> str | None:
            if os.name != "nt":
                return None
            import ctypes

            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
            if not n or n >= len(buf):
                return None
            return Path(buf.value).name

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td).resolve()
            (wt / "node_modules" / ".bin").mkdir(parents=True)
            (wt / "node_modules" / ".bin" / "vitest.cmd").write_text("@echo off\r\n", encoding="utf-8")
            (wt / ".githooks").mkdir(parents=True)
            (wt / ".githooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
            (wt / "credentials.json").write_text('{"secret":"1"}\n', encoding="utf-8")
            (wt / "cli-session.json").write_text('{"token":"1"}\n', encoding="utf-8")
            (wt / "normal_long_dir").mkdir(parents=True)
            (wt / "normal_long_dir" / "hello_world_file.txt").write_text("hi\n", encoding="utf-8")

            # Trailing-dot and Windows reserved device edge cases.
            for bad_raw, exp_code in (
                ("node_modules./brand_new.js", "invalid_workspace_path"),
                ("con .txt", "invalid_workspace_path"),
            ):
                with self.assertRaises(StoreError, msg=bad_raw) as cm_bad:
                    mcp_fs._resolve_jailed_relpath(wt, bad_raw, require_exists=False)
                self.assertEqual(cm_bad.exception.code, exp_code)

            # 1) Real Windows 8.3 short-name check when volume generates 8.3 aliases.
            if os.name == "nt":
                nm_short = _win_short_name(wt / "node_modules")
                gh_short = _win_short_name(wt / ".githooks")
                cred_short = _win_short_name(wt / "credentials.json")
                cli_short = _win_short_name(wt / "cli-session.json")
                norm_short = _win_short_name(wt / "normal_long_dir")
                norm_file_short = _win_short_name(wt / "normal_long_dir" / "hello_world_file.txt")

                short_sensitive_cases: list[tuple[str, bool]] = []
                if nm_short and nm_short.casefold() != "node_modules":
                    short_sensitive_cases.extend([
                        (f"{nm_short}/.bin/vitest.cmd", True),
                        (f"{nm_short}/.bin/vitest.cmd", False),
                        (f"{nm_short}/brand_new.js", False),
                        (f"{nm_short}/brand_new.js", True),
                        (f"{nm_short}/deep/nested/brand_new.js", False),
                    ])
                if gh_short and gh_short.casefold() != ".githooks":
                    short_sensitive_cases.extend([
                        (f"{gh_short}/pre-commit", True),
                        (f"{gh_short}/new-hook", False),
                    ])
                if cred_short and cred_short.casefold() != "credentials.json":
                    short_sensitive_cases.extend([
                        (cred_short, True),
                        (cred_short, False),
                        (f"{cred_short}/nested", False),
                    ])
                if cli_short and cli_short.casefold() != "cli-session.json":
                    short_sensitive_cases.append((cli_short, True))

                for raw_alias, req_ex in short_sensitive_cases:
                    with self.assertRaises(StoreError, msg=f"{raw_alias} req={req_ex}") as cm:
                        mcp_fs._resolve_jailed_relpath(wt, raw_alias, require_exists=req_ex)
                    self.assertEqual(cm.exception.code, "sensitive_path_denied", raw_alias)
                    self.assertEqual(cm.exception.status, 403, raw_alias)

                if norm_short and norm_short.casefold() != "normal_long_dir":
                    rel_new, full_new = mcp_fs._resolve_jailed_relpath(
                        wt, f"{norm_short}/brand_new.txt", require_exists=False,
                    )
                    self.assertEqual(rel_new, "normal_long_dir/brand_new.txt")
                    self.assertEqual(full_new, wt / "normal_long_dir" / "brand_new.txt")
                    if norm_file_short and norm_file_short.casefold() != "hello_world_file.txt":
                        rel_ex, full_ex = mcp_fs._resolve_jailed_relpath(
                            wt, f"{norm_short}/{norm_file_short}", require_exists=True,
                        )
                        self.assertEqual(rel_ex, "normal_long_dir/hello_world_file.txt")
                        self.assertEqual(full_ex, wt / "normal_long_dir" / "hello_world_file.txt")

            # 2) Cross-platform simulation of canonical alias expansion (existing + non-existent).
            alias_dir = wt / "ALIAS_NM"
            alias_dir.mkdir()
            alias_file = wt / "ALIAS_CRED"
            alias_file.write_text("x\n", encoding="utf-8")
            alias_ok_dir = wt / "ALIAS_OK"
            alias_ok_dir.mkdir()
            orig_resolve = Path.resolve

            def _fake_resolve(path_obj: Path, strict: bool = False) -> Path:
                p_str = os.path.normcase(os.path.abspath(path_obj))
                if p_str == os.path.normcase(os.path.abspath(alias_dir)):
                    return wt / "node_modules"
                if p_str == os.path.normcase(os.path.abspath(alias_file)):
                    return wt / "credentials.json"
                if p_str == os.path.normcase(os.path.abspath(alias_ok_dir)):
                    return wt / "normal_long_dir"
                return orig_resolve(path_obj, strict=strict)

            with mock.patch.object(Path, "resolve", _fake_resolve):
                for raw_sim, req_ex in (
                    ("ALIAS_CRED", True),
                    ("ALIAS_CRED", False),
                    ("ALIAS_NM", True),
                    ("ALIAS_NM/brand_new.js", False),
                    ("ALIAS_NM/deep/new.js", False),
                    ("ALIAS_NM/missing.js", True),
                ):
                    with self.assertRaises(StoreError, msg=raw_sim) as cm_sim:
                        mcp_fs._resolve_jailed_relpath(wt, raw_sim, require_exists=req_ex)
                    self.assertEqual(cm_sim.exception.code, "sensitive_path_denied", raw_sim)
                    self.assertEqual(cm_sim.exception.status, 403, raw_sim)

                rel_sim, full_sim = mcp_fs._resolve_jailed_relpath(
                    wt, "ALIAS_OK/sub/new.py", require_exists=False,
                )
                self.assertEqual(rel_sim, "normal_long_dir/sub/new.py")
                self.assertEqual(full_sim, wt / "normal_long_dir" / "sub" / "new.py")

        # 3) End-to-end McpLeaseManager read/edit test on real Windows 8.3 aliases.
        if os.name == "nt":
            with _Harness() as harness:
                (harness.repo / "app.py").write_text("X = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed 83 e2e", "app.py")
                harness.create_run(
                    role="geminiweb",
                    artifact_type="code",
                    paths=["*"],
                    verify_commands=[{"name": "ok", "argv": ["python", "-c", "pass"]}],
                )
                with (
                    mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                    mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
                ):
                    cl = harness.app.mcp_leases.wait_for_card("geminiweb", timeout_sec=0, auto_claim=True)
                    self.assertTrue(cl["claimed"])
                    did = cl["card"]["dispatchId"]
                    wt_path = Path(harness.app.mcp_leases._leases[did].worktree_path)
                    (wt_path / "node_modules" / ".bin").mkdir(parents=True)
                    (wt_path / "node_modules" / ".bin" / "vitest.cmd").write_text("@echo off\r\n", encoding="utf-8")
                    (wt_path / ".githooks").mkdir(parents=True)
                    (wt_path / ".githooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
                    (wt_path / "credentials.json").write_text('{"secret":"top"}\n', encoding="utf-8")

                    nm_s = _win_short_name(wt_path / "node_modules")
                    gh_s = _win_short_name(wt_path / ".githooks")
                    cr_s = _win_short_name(wt_path / "credentials.json")

                    if cr_s and cr_s.casefold() != "credentials.json":
                        with self.assertRaises(StoreError) as cm_r:
                            harness.app.mcp_leases.read_workspace_file(did, role="geminiweb", path=cr_s)
                        self.assertEqual(cm_r.exception.code, "sensitive_path_denied")
                        self.assertEqual(cm_r.exception.status, 403)
                    if nm_s and nm_s.casefold() != "node_modules":
                        for target_rel in (f"{nm_s}/brand_new.js", f"{nm_s}/.bin/vitest.cmd"):
                            with self.assertRaises(StoreError) as cm_w:
                                harness.app.mcp_leases.edit_workspace_file(
                                    did, role="geminiweb", path=target_rel, mode="write", content="pwn\n",
                                )
                            self.assertEqual(cm_w.exception.code, "sensitive_path_denied")
                            self.assertEqual(cm_w.exception.status, 403)
                        self.assertFalse((wt_path / "node_modules" / "brand_new.js").exists())
                    if gh_s and gh_s.casefold() != ".githooks":
                        with self.assertRaises(StoreError) as cm_g:
                            harness.app.mcp_leases.edit_workspace_file(
                                did, role="geminiweb", path=f"{gh_s}/pre-commit", mode="write", content="pwn\n",
                            )
                        self.assertEqual(cm_g.exception.code, "sensitive_path_denied")
                        self.assertEqual(cm_g.exception.status, 403)

    def test_downstream_scheduler_card_inheriting_geminiweb_runs_via_host_fallback_and_blocks_in_strict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
            (repo / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
            base = _git_commit_repo(repo, "init", "src/a.py", "src/b.py")

            store = TeamUpStore(root / "teamup.sqlite3")
            proj = store.create_project(name="Downstream", workspace_path=str(repo), project_id="proj-down")
            rt = LocalWorktreeRuntime(cache_dir=root / "cache", worktrees_root=root / "worktrees")

            run = store.create_run(
                project_id=proj["project_id"],
                title="Inherited DAG",
                base_commit=base,
                cards=[
                    {
                        "cardId": "c1",
                        "title": "remote up",
                        "summary": "edit a.py",
                        "paths": ["src/a.py"],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "c2",
                        "title": "local down",
                        "summary": "edit b.py",
                        "paths": ["src/b.py"],
                        "dependsOn": ["c1"],
                        "eligibleRoles": ["codex"],
                        "verifyCommands": [{"name": "chk_b", "argv": ["python", "-c", "import sys; sys.path.insert(0, 'src'); import b; assert b.B == 2"]}],
                    },
                ],
            )
            # Mark c1 passed by geminiweb so c2 inherits isolatedVerifyRequired=True.
            up = store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(up)
            store.finish_dispatch(up["dispatchId"], passed=True, commit_sha=base, summary="up ok")

            def _worker(cli: HostCliInfo, **kwargs) -> WorkerRunOutcome:
                del cli
                ws = Path(kwargs["workspace"])
                (ws / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
                return WorkerRunOutcome(completed=True, exit_code=0, summary="updated b.py")

            codex_cli = HostCliInfo(role="codex", configured=True, exe="codex", status="ready", version="1.0.0")
            sched = DispatchScheduler(
                store=store,
                runtime=rt,
                data_root=root / "sched",
                clis={"codex": codex_cli},
                worker_runner=_worker,
            )
            self.addCleanup(sched.stop)

            # Strict docker mode without Docker -> c2 stays queued (0 attempts).
            with (
                mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
                mock.patch.object(sched.quota_bridge, "role_quota_score", return_value=50.0),
            ):
                sched._dispatch_available()
            det_strict = store.get_run_detail(run["taskRef"])
            c2_strict = next(c for c in det_strict["cards"] if c["cardId"] == "c2")
            self.assertEqual(c2_strict["status"], "queued")
            self.assertEqual(int(c2_strict["attempt"]), 0)

            # Default auto mode without Docker -> c2 claims, runs, verifies via host_fallback, and passes!
            with (
                mock.patch.dict(os.environ, _clean_verify_env(), clear=True),
                mock.patch.object(docker_verify, "resolve_docker_exe", return_value=None),
                mock.patch.object(sched.quota_bridge, "role_quota_score", return_value=50.0),
            ):
                sched._dispatch_available()
                with sched._lock:
                    threads = list(sched._active_threads.values())
                for th in threads:
                    th.join(timeout=60.0)
                    self.assertFalse(th.is_alive(), "scheduler worker thread did not finish in time")
            sched.stop()
            det_auto = store.get_run_detail(run["taskRef"])
            c2_auto = next(c for c in det_auto["cards"] if c["cardId"] == "c2")
            self.assertEqual(c2_auto["status"], "passed", str(c2_auto))
            self.assertEqual(c2_auto["delivery"]["verifyMode"], "host_fallback")


class SetupWizardAndConsentTextTests(unittest.TestCase):
    def test_remote_mcp_setup_docker_optional_in_auto_and_host_required_in_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / remote_mcp_setup.CONFIG_FILENAME).write_text(
                '{"publicUrl":"https://demo.tail12345.ts.net","clientId":"id","clientSecret":"sec","adminPin":"12345678"}',
                encoding="utf-8",
            )
            ts = lambda port: {
                "installed": True,
                "loggedIn": True,
                "dnsName": "demo.tail12345.ts.net",
                "funnelActive": True,
                "funnelTarget": f"http://127.0.0.1:{port}",
            }
            gw = lambda port: {"ok": True, "listening": True, "status": 200}

            # 1) auto (default) + Docker missing -> ready=True, optional=True, no Docker nextCommands.
            with mock.patch.dict(os.environ, _clean_verify_env(), clear=True):
                res_auto = remote_mcp_setup.run_setup_wizard(
                    data_dir=data_dir,
                    probe_tailscale=ts,
                    probe_docker=lambda: {"installed": False},
                    probe_gateway=gw,
                )
            self.assertTrue(res_auto["ready"])
            self.assertTrue(res_auto["ok"])
            self.assertEqual(res_auto["remoteVerifyMode"], "auto")
            self.assertFalse(res_auto["checks"]["docker"]["ok"])
            self.assertTrue(res_auto["checks"]["docker"]["optional"])
            self.assertFalse(res_auto["checks"]["docker"]["required"])
            self.assertEqual(res_auto["checks"]["docker"]["effectiveVerifyMode"], "host_fallback")
            self.assertEqual(res_auto["nextCommands"], [])
            zh_text = remote_mcp_setup._render_human(res_auto, "zh")
            en_text = remote_mcp_setup._render_human(res_auto, "en")
            self.assertIn("[OPT ] Docker", zh_text)
            self.assertIn("自动回退", zh_text)
            self.assertIn("[OPT ] Docker", en_text)
            self.assertIn("auto-falling back", en_text)

            # 2) host mode -> probe_docker NOT called, ready=True.
            with mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="host"), clear=True):
                res_host = remote_mcp_setup.run_setup_wizard(
                    data_dir=data_dir,
                    probe_tailscale=ts,
                    probe_docker=lambda: (_ for _ in ()).throw(AssertionError("must not probe docker in host mode")),
                    probe_gateway=gw,
                )
            self.assertTrue(res_host["ready"])
            self.assertEqual(res_host["checks"]["docker"]["reason"], "skipped_host_mode")
            self.assertEqual(res_host["checks"]["docker"]["effectiveVerifyMode"], "host")
            self.assertEqual(res_host["nextCommands"], [])

            # 3) docker strict + Docker missing -> ready=False, required=True, includes install & pull commands.
            with mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True):
                res_strict = remote_mcp_setup.run_setup_wizard(
                    data_dir=data_dir,
                    probe_tailscale=ts,
                    probe_docker=lambda: {"installed": False},
                    probe_gateway=gw,
                )
            self.assertFalse(res_strict["ready"])
            self.assertFalse(res_strict["checks"]["docker"]["optional"])
            self.assertTrue(res_strict["checks"]["docker"]["required"])
            self.assertEqual(res_strict["checks"]["docker"]["effectiveVerifyMode"], "docker_unavailable")
            self.assertTrue(any("docker pull" in c for c in res_strict["nextCommands"]))
            strict_zh = remote_mcp_setup._render_human(res_strict, "zh")
            self.assertIn("[MISS] Docker", strict_zh)

    def test_consent_html_accurately_reflects_verify_mode(self) -> None:
        with mock.patch.dict(os.environ, _clean_verify_env(), clear=True):
            auto_html = mcp_remote._render_consent_html(
                csrf_token="csrf-1", role="geminiweb", client_id="cid-1",
            ).decode("utf-8")
        self.assertIn("Docker 可用时", auto_html)
        self.assertIn("无容器沙箱，在当前系统用户下仅运行卡片预批验收命令", auto_html)
        self.assertNotIn("并在隔离 Docker 容器中运行预设验证", auto_html)

        with mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="docker"), clear=True):
            docker_html = mcp_remote._render_consent_html(
                csrf_token="csrf-1", role="geminiweb", client_id="cid-1",
            ).decode("utf-8")
        self.assertIn("严格在隔离 Docker 容器中运行预设验证命令", docker_html)

        with mock.patch.dict(os.environ, _clean_verify_env(TEAMUP_REMOTE_VERIFY_MODE="host"), clear=True):
            host_html = mcp_remote._render_consent_html(
                csrf_token="csrf-1", role="geminiweb", client_id="cid-1",
            ).decode("utf-8")
        self.assertIn("无容器沙箱，在当前系统用户下仅运行卡片预批验收命令", host_html)
        self.assertNotIn("Docker", host_html)


if __name__ == "__main__":
    unittest.main()
