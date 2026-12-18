from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import env_sync, reloader


class EnvSyncTests(unittest.TestCase):
    def test_windows_registry_expansion_filtering_order_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            appdata = Path(tmp) / "roaming"
            npm = appdata / "npm"
            npm.mkdir(parents=True)
            localappdata = Path(tmp) / "local"
            opencode = localappdata / "Programs" / "ai.opencode.desktop"
            opencode.mkdir(parents=True)
            env = {
                "PATH": r"C:\Existing;c:\existing;;relative;\\server\share;//server/share;C:\Bad" + chr(1),
                "EXTRA": r"C:\Expanded",
                "APPDATA": str(appdata),
                "LOCALAPPDATA": str(localappdata),
                "SECRET": "do-not-return",
            }
            registry = {
                ("HKLM", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"): (
                    r"C:\Windows;C:\Existing;%EXTRA%",
                    2,
                ),
                ("HKCU", "Environment"): r"D:\UserTools;D:\UserTools",
            }
            calls = []

            def read_registry(root, subkey):
                calls.append((root, subkey))
                return registry.get((root, subkey))

            result = env_sync.sync_login_path(
                env=env,
                platform_name="nt",
                registry_reader=read_registry,
                home_dir=home,
            )

            self.assertEqual(len(calls), 2)
            self.assertTrue(result["synced"])
            self.assertEqual(result["source"], "windows_registry")
            self.assertEqual(result["existingCount"], 1)
            self.assertEqual(result["error"], "")
            entries = env["PATH"].split(";")
            self.assertEqual(entries[0], r"C:\Existing")
            for expected in (
                r"C:\Windows",
                r"C:\Expanded",
                r"D:\UserTools",
                str(local_bin),
                str(npm),
                str(opencode),
            ):
                self.assertIn(expected, entries)
            self.assertEqual(len(entries), len({entry.casefold() for entry in entries}))
            self.assertEqual(result["addedCount"], len(entries) - 1)
            self.assertNotIn(env["PATH"], json.dumps(result))
            self.assertNotIn("do-not-return", json.dumps(result))

    def test_windows_partial_registry_failure_still_uses_available_values(self) -> None:
        env = {"PATH": r"C:\Existing"}

        def read_registry(root, subkey):
            if root == "HKLM":
                raise OSError("registry secret must not escape")
            return r"C:\UserTools"

        result = env_sync.sync_login_path(
            env=env, platform_name="nt", registry_reader=read_registry, home_dir=Path("unused")
        )
        self.assertTrue(result["synced"])
        self.assertEqual(result["error"], "hklm_unavailable")
        self.assertEqual(env["PATH"], r"C:\Existing;C:\UserTools")

    def test_posix_login_shell_sanitizes_and_preserves_order(self) -> None:
        env = {
            "PATH": "/usr/bin:/custom",
            "TEAMUP_CLI_TOKEN": "token-secret",
            "NODE_OPTIONS": "--inspect",
            "UNCHANGED": "yes",
        }
        calls = []

        def run_shell(command, **kwargs):
            calls.append((command, kwargs))
            return SimpleNamespace(
                returncode=0,
                stdout="/bin:/usr/bin:/bin:relative://server/share:/bad" + chr(7) + ":/opt/custom",
            )

        result = env_sync.sync_login_path(
            env=env,
            platform_name="darwin",
            shell_runner=run_shell,
            home_dir=Path("unused"),
        )
        self.assertEqual(env["PATH"], "/usr/bin:/custom:/bin:/opt/custom")
        self.assertEqual(
            result,
            {"synced": True, "source": "login_shell", "addedCount": 2, "existingCount": 2, "error": ""},
        )
        command, kwargs = calls[0]
        self.assertEqual(command, ["/bin/zsh", "-l", "-c", 'printf "%s" "$PATH"'])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 3.0)
        self.assertNotIn("TEAMUP_CLI_TOKEN", kwargs["env"])
        self.assertNotIn("NODE_OPTIONS", kwargs["env"])
        self.assertEqual(kwargs["env"]["UNCHANGED"], "yes")

    def test_posix_timeout_falls_back_to_existing_tool_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            local_bin = home / ".local" / "bin"
            cargo_bin = home / ".cargo" / "bin"
            local_bin.mkdir(parents=True)
            cargo_bin.mkdir(parents=True)
            env = {"PATH": "/custom"}

            def run_shell(command, **kwargs):
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])

            def existing_directories(candidates):
                self.assertIn(home / ".local" / "bin", candidates)
                self.assertIn(home / ".cargo" / "bin", candidates)
                self.assertTrue(local_bin.is_dir())
                self.assertTrue(cargo_bin.is_dir())
                return ["/home/test/.local/bin", "/home/test/.cargo/bin"]

            with patch.object(env_sync, "_existing_directories", side_effect=existing_directories):
                result = env_sync.sync_login_path(
                    env=env,
                    platform_name="linux",
                    shell_runner=run_shell,
                    home_dir=home,
                    timeout_sec=0.25,
                )
            self.assertFalse(result["synced"])
            self.assertEqual(result["source"], "fallback")
            self.assertEqual(result["error"], "shell_timeout")
            entries = env["PATH"].split(":")
            self.assertEqual(entries[0], "/custom")
            self.assertIn("/home/test/.local/bin", entries)
            self.assertIn("/home/test/.cargo/bin", entries)
            self.assertEqual(len(entries), len(set(entries)))

    def test_posix_nonzero_shell_result_uses_fallback(self) -> None:
        env = {"PATH": "/custom"}
        result = env_sync.sync_login_path(
            env=env,
            platform_name="linux",
            shell_runner=lambda *args, **kwargs: SimpleNamespace(returncode=2, stdout="/ignored"),
            home_dir=Path("unused"),
        )
        self.assertFalse(result["synced"])
        self.assertEqual(result["error"], "shell_failed")
        self.assertNotIn("/ignored", env["PATH"])

    def test_posix_case_sensitive_dedup(self) -> None:
        env = {"PATH": "/Tools"}
        result = env_sync.sync_login_path(
            env=env,
            platform_name="linux",
            shell_runner=lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="/Tools:/tools:/TOOLS"),
            home_dir=Path("unused"),
        )
        self.assertEqual(env["PATH"], "/Tools:/tools:/TOOLS")
        self.assertEqual(result["addedCount"], 2)


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.data = self.base / "data"
        self.repo = self.base / "repo"
        for relative in reloader.RUNTIME_SUBPATHS:
            directory = self.repo / relative
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{directory.name}.txt").write_text("runtime", encoding="utf-8")
        package = self.repo / "src" / "teamupd"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("VERSION = '1.2.3'\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_state_corruption_defaults_and_atomic_write(self) -> None:
        self.data.mkdir(parents=True)
        path = self.data / reloader.RELEASE_STATE_FILE
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(reloader.read_release_state(self.data), reloader._default_release_state())
        state = {"lastGood": None, "upgrade": {"state": "reloading"}}
        with patch.object(reloader.os, "replace", wraps=os.replace) as replace:
            self.assertEqual(reloader.write_release_state(self.data, state), path)
        replace.assert_called_once()
        self.assertEqual(reloader.read_release_state(self.data), state)
        self.assertEqual(list(self.data.glob("*.tmp")), [])

    def test_snapshot_copy_excludes_caches_junk_and_symlinks(self) -> None:
        cache = self.repo / "src" / "teamupd" / "__pycache__"
        cache.mkdir()
        (cache / "cached.pyc").write_bytes(b"cache")
        (self.repo / "src" / "teamupd" / "compiled.pyo").write_bytes(b"compiled")
        (self.repo / "scripts" / ".DS_Store").write_text("junk", encoding="utf-8")
        link_created = False
        try:
            (self.repo / "scripts" / "secret-link").symlink_to(self.repo / "scripts" / "scripts.txt")
            link_created = True
        except (OSError, NotImplementedError):
            pass

        state = reloader.record_healthy_release(
            self.data,
            self.repo,
            version="1.2.3",
            deployment_id="deploy-1",
            commit_sha="abc123def456",
        )
        snapshot = Path(state["lastGood"]["snapshotDir"])
        self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))
        self.assertTrue((snapshot / "src" / "teamupd" / "__init__.py").is_file())
        self.assertFalse((snapshot / "src" / "teamupd" / "__pycache__").exists())
        self.assertFalse((snapshot / "src" / "teamupd" / "compiled.pyo").exists())
        self.assertFalse((snapshot / "scripts" / ".DS_Store").exists())
        if link_created:
            self.assertFalse((snapshot / "scripts" / "secret-link").exists())
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(manifest["commitSha"], "abc123def456")

    def test_identical_healthy_release_skips_copy(self) -> None:
        state = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        marker = Path(state["lastGood"]["snapshotDir"]) / "marker"
        marker.write_text("keep", encoding="utf-8")
        second = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        self.assertEqual(second["lastGood"]["verifiedAt"], state["lastGood"]["verifiedAt"])
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_rollback_recording_never_replaces_last_good(self) -> None:
        state = reloader.record_healthy_release(
            self.data, self.repo, version="good", deployment_id="d", commit_sha="abc"
        )
        state["upgrade"] = {"state": "rolled_back", "reason": "boot_timeout"}
        reloader.write_release_state(self.data, state)
        snapshot = Path(state["lastGood"]["snapshotDir"])
        marker = snapshot / "marker"
        marker.write_text("original", encoding="utf-8")
        (package := self.repo / "src" / "teamupd" / "__init__.py").write_text("VERSION = 'bad'\n", encoding="utf-8")
        returned = reloader.record_healthy_release(
            self.data,
            self.repo,
            version="bad",
            deployment_id="new",
            commit_sha="def",
            is_rollback=True,
        )
        self.assertEqual(returned["upgrade"]["state"], "rolled_back")
        self.assertEqual(returned["lastGood"]["version"], "good")
        self.assertEqual(marker.read_text(encoding="utf-8"), "original")
        self.assertIn("VERSION = 'bad'", package.read_text(encoding="utf-8"))

    def test_snapshot_must_be_inside_releases(self) -> None:
        outside = self.base / "outside"
        (outside / "src" / "teamupd").mkdir(parents=True)
        (outside / "src" / "teamupd" / "__init__.py").write_text("", encoding="utf-8")
        (outside / "manifest.json").write_text("{}", encoding="utf-8")
        self.assertFalse(reloader.validate_snapshot_dir(self.data, outside))
        self.assertFalse(reloader.validate_snapshot_dir(self.data, self.data / "releases" / "missing"))

    def test_git_head_resolution_failure_is_empty(self) -> None:
        self.assertEqual(reloader.resolve_git_head_sha(self.base / "not-a-repo"), "")


class ReloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.data = self.base / "data"
        self.repo = self.base / "repo"
        package = self.repo / "src" / "teamupd"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VERSION = 'candidate'\n", encoding="utf-8")
        for relative in ("window/kimi_vendor", "scripts"):
            (self.repo / relative).mkdir(parents=True)
        (self.repo / "original-sentinel").write_text("unchanged", encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def make_last_good(self) -> Path:
        state = reloader.record_healthy_release(
            self.data,
            self.repo,
            version="stable",
            deployment_id="stable-deployment",
            commit_sha="123456789abc",
        )
        snapshot = Path(state["lastGood"]["snapshotDir"])
        (snapshot / "src" / "teamupd" / "__init__.py").write_text("VERSION = 'stable'\n", encoding="utf-8")
        (self.repo / "src" / "teamupd" / "__init__.py").write_text("VERSION = 'broken'\n", encoding="utf-8")
        return snapshot

    def run_reload(self, *, probes, snapshot=True, rollback_ready=True, max_attempts=2, boot_timeout=0):
        rollback = self.make_last_good() if snapshot else None
        calls = []
        terminated = []
        next_pid = iter(range(200, 220))

        def spawn_daemon(**kwargs):
            pid = next(next_pid)
            calls.append({"pid": pid, **kwargs})
            return SimpleNamespace(pid=pid)

        def is_pid_alive(pid):
            return False if pid == 100 else True

        def probe_ready(pid, port, data_dir, active_root):
            probes.append(active_root)
            if rollback is not None and active_root == rollback:
                return "ready" if rollback_ready else "not_ready"
            return "not_ready"

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=max_attempts,
            boot_timeout=boot_timeout,
            exit_timeout=0,
            rollback_dir=rollback,
            is_pid_alive=is_pid_alive,
            is_port_open=lambda port: False,
            spawn_daemon=spawn_daemon,
            probe_ready=probe_ready,
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        return result, calls, terminated, rollback

    def test_successful_candidate_reload(self) -> None:
        calls = []

        def spawn_daemon(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(pid=200)

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            is_pid_alive=lambda pid: pid != 100,
            is_port_open=lambda port: False,
            spawn_daemon=spawn_daemon,
            probe_ready=lambda *args: "ready",
            terminate_pid=lambda pid: self.fail("healthy daemon must not be terminated"),
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 1)
        expected_pythonpath = str(self.repo / "src") + os.pathsep + str(self.repo)
        self.assertEqual(calls[0]["env"]["PYTHONPATH"], expected_pythonpath)
        self.assertNotIn("TEAMUP_ROLLBACK_ACTIVE", calls[0]["env"])
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "idle")
        self.assertIn("lastReloadAt", state)

    def test_first_failure_second_attempt_succeeds(self) -> None:
        calls = []
        terminated = []

        def spawn_daemon(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(pid=200 + len(calls))

        def probe_ready(pid, *args):
            return "ready" if pid == 202 else "not_ready"

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=2,
            boot_timeout=0,
            exit_timeout=0,
            is_pid_alive=lambda pid: pid != 100,
            is_port_open=lambda port: False,
            spawn_daemon=spawn_daemon,
            probe_ready=probe_ready,
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(terminated, [201])
        self.assertEqual(reloader.read_release_state(self.data)["upgrade"]["state"], "idle")

    def test_two_failures_roll_back_to_isolated_last_good(self) -> None:
        result, calls, terminated, rollback = self.run_reload(probes=[])
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(terminated, [200, 201])
        rollback_call = calls[-1]
        self.assertEqual(rollback_call["repo_root"], rollback)
        expected_pythonpath = str(rollback / "src") + os.pathsep + str(rollback)
        self.assertEqual(rollback_call["env"]["PYTHONPATH"], expected_pythonpath)
        self.assertEqual(rollback_call["env"]["TEAMUP_ROLLBACK_ACTIVE"], "1")
        self.assertEqual(rollback_call["env"]["TEAMUP_ORIGINAL_REPO_ROOT"], str(self.repo))
        self.assertEqual((self.repo / "original-sentinel").read_text(encoding="utf-8"), "unchanged")
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "rolled_back")
        self.assertEqual(state["rolledBackToVersion"], "stable")
        self.assertEqual(state["rolledBackToSha"], "123456789abc")
        self.assertEqual(state["failedAttempts"], 2)
        self.assertEqual(state["reason"], "boot_timeout")

    def test_no_valid_snapshot_fails_after_all_attempts(self) -> None:
        result, calls, terminated, _ = self.run_reload(probes=[], snapshot=False)
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(terminated, [200, 201])
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["reason"], "rollback_snapshot_unavailable")
        self.assertEqual(state["failedAttempts"], 2)

    def test_rollback_boot_failure_is_reported_and_cleaned_up(self) -> None:
        result, calls, terminated, _ = self.run_reload(probes=[], rollback_ready=False)
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 3)
        self.assertEqual(terminated, [200, 201, 202])
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["reason"], "rollback_boot_timeout")

    def test_old_daemon_timeout_never_terminates_old_process(self) -> None:
        spawned = []
        terminated = []
        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            exit_timeout=0,
            is_pid_alive=lambda pid: True,
            is_port_open=lambda port: False,
            spawn_daemon=lambda **kwargs: spawned.append(kwargs),
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 1)
        self.assertEqual(spawned, [])
        self.assertEqual(terminated, [])
        self.assertEqual(
            reloader.read_release_state(self.data)["upgrade"],
            {"state": "failed", "reason": "old_daemon_exit_timeout"},
        )

    def test_old_process_exit_waits_for_port_release(self) -> None:
        port_checks = iter((True, False))
        spawned = []
        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            boot_timeout=0,
            exit_timeout=1,
            is_pid_alive=lambda pid: False if pid == 100 else True,
            is_port_open=lambda port: next(port_checks),
            spawn_daemon=lambda **kwargs: spawned.append(kwargs) or SimpleNamespace(pid=200),
            probe_ready=lambda *args: "ready",
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(spawned), 1)

    def test_probe_loader_returns_not_ready_on_error(self) -> None:
        self.assertEqual(reloader.probe_daemon_ready(1, 2, self.data, self.repo), "not_ready")

    def test_detached_reloader_logs_and_returns_pid(self) -> None:
        process = SimpleNamespace(pid=4567)
        with patch.object(reloader.subprocess, "Popen", return_value=process) as popen:
            pid = reloader.spawn_detached_reloader(
                old_pid=100,
                port=8766,
                data_dir=self.data,
                repo_root=self.repo,
                python_exe="python-test",
            )
        self.assertEqual(pid, 4567)
        self.assertTrue((self.data / "logs" / "reloader.log").exists())
        command, kwargs = popen.call_args
        self.assertEqual(command[0][:3], ["python-test", "-B", "-m"])
        self.assertIn("teamupd.reloader", command[0])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.STDOUT)
        self.assertEqual(kwargs["env"]["PYTHONPATH"], str(self.repo / "src") + os.pathsep + str(self.repo))
        if os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & 0x00000008)
            self.assertTrue(kwargs["creationflags"] & 0x00000200)
            self.assertTrue(kwargs["creationflags"] & 0x08000000)
        else:
            self.assertTrue(kwargs["start_new_session"])


if __name__ == "__main__":
    unittest.main()
