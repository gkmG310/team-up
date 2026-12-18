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
from types import SimpleNamespace
from unittest.mock import Mock, patch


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
                stdout=(
                    "MOTD\n__TEAMUP_PATH_BEGIN__/bin:/usr/bin:/bin:relative://server/share:/bad"
                    + chr(7)
                    + ":/opt/custom__TEAMUP_PATH_END__\ntrailing noise"
                ),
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
        self.assertEqual(
            command,
            ["/bin/zsh", "-l", "-c", 'printf "__TEAMUP_PATH_BEGIN__%s__TEAMUP_PATH_END__" "$PATH"'],
        )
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
            shell_runner=lambda *args, **kwargs: SimpleNamespace(
                returncode=0,
                stdout="__TEAMUP_PATH_BEGIN__/Tools:/tools:/TOOLS__TEAMUP_PATH_END__",
            ),
            home_dir=Path("unused"),
        )
        self.assertEqual(env["PATH"], "/Tools:/tools:/TOOLS")
        self.assertEqual(result["addedCount"], 2)

    def test_posix_missing_sentinel_uses_fallback_instead_of_marking_synced(self) -> None:
        env = {"PATH": "/custom"}
        with patch.object(env_sync, "_existing_directories", return_value=["/fallback/bin"]):
            result = env_sync.sync_login_path(
                env=env,
                platform_name="linux",
                shell_runner=lambda *args, **kwargs: SimpleNamespace(
                    returncode=0, stdout="MOTD without a path sentinel"
                ),
                home_dir=Path("unused"),
            )
        self.assertFalse(result["synced"])
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["error"], "shell_invalid")
        self.assertEqual(env["PATH"], "/custom:/fallback/bin")

    def test_posix_rejects_fish_and_accepts_allowlisted_shell(self) -> None:
        with patch.object(env_sync.os.path, "isfile", return_value=True), patch.object(
            env_sync.os, "access", return_value=True
        ):
            self.assertEqual(
                env_sync._select_login_shell({"SHELL": "/usr/local/bin/fish"}, "darwin"),
                "/bin/zsh",
            )
            self.assertEqual(
                env_sync._select_login_shell({"SHELL": "/usr/local/bin/bash"}, "darwin"),
                "/usr/local/bin/bash",
            )
            self.assertEqual(
                env_sync._select_login_shell({"SHELL": "bash"}, "darwin"),
                "/bin/zsh",
            )

    def test_posix_fish_shell_falls_back_during_sync(self) -> None:
        calls = []
        env = {"PATH": "/custom", "SHELL": "/usr/local/bin/fish"}

        def run_shell(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(
                returncode=0,
                stdout="__TEAMUP_PATH_BEGIN__/bin:/opt/tools__TEAMUP_PATH_END__",
            )

        result = env_sync.sync_login_path(
            env=env,
            platform_name="darwin",
            shell_runner=run_shell,
            home_dir=Path("unused"),
        )
        self.assertTrue(result["synced"])
        self.assertEqual(calls[0][0], "/bin/zsh")
        self.assertEqual(env["PATH"], "/custom:/bin:/opt/tools")

    def test_windows_rejects_unc_mixed_slashes_and_drive_relative_paths(self) -> None:
        valid = {
            r'"C:\Tools"': r"C:\Tools",
            r'"C:/Tools"': "C:/Tools",
            " D:\\Spaced Tools ": r"D:\Spaced Tools",
        }
        for raw, expected in valid.items():
            with self.subTest(raw=raw):
                self.assertEqual(env_sync._valid_path_entry(raw, windows=True), expected)
        for raw in (r"\/host/share", r"/\host\share", r"\foo", r"C:foo", r"\\host\share"):
            with self.subTest(raw=raw):
                self.assertEqual(env_sync._valid_path_entry(raw, windows=True), "")

    def test_windows_reg_sz_expands_variables_and_unquotes_entries(self) -> None:
        env = {"PATH": r"C:\Existing", "EXTRA": r"C:\Expanded"}

        def read_registry(root, subkey):
            if root == "HKLM":
                return (r'%EXTRA%;"D:\Quoted Tools"', 1)
            return None

        result = env_sync.sync_login_path(
            env=env,
            platform_name="nt",
            registry_reader=read_registry,
            home_dir=Path("unused"),
        )
        self.assertTrue(result["synced"])
        self.assertEqual(env["PATH"], r"C:\Existing;C:\Expanded;D:\Quoted Tools")


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.data = self.base / "data"
        self.repo = self.base / "repo"
        for relative in reloader.RUNTIME_SUBPATHS:
            directory = self.repo / relative
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{directory.name}.txt").write_text("runtime", encoding="utf-8")
        package = self.repo / "src" / "teamupd"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("VERSION = '1.2.3'\n", encoding="utf-8")
        (self.repo / "scripts" / "teamup_cli.py").write_text("# test cli\n", encoding="utf-8")
        for relative in reloader.REQUIRED_SNAPSHOT_FILES:
            if relative == Path("manifest.json"):
                continue
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("# runtime stub\n", encoding="utf-8")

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

    def test_snapshot_copy_excludes_caches_and_junk(self) -> None:
        cache = self.repo / "src" / "teamupd" / "__pycache__"
        cache.mkdir()
        (cache / "cached.pyc").write_bytes(b"cache")
        (self.repo / "src" / "teamupd" / "compiled.pyo").write_bytes(b"compiled")
        (self.repo / "scripts" / ".DS_Store").write_text("junk", encoding="utf-8")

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
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(manifest["commitSha"], "abc123def456")

    def test_nested_symlink_or_reparse_point_aborts_copy_and_preserves_last_good(self) -> None:
        initial = reloader.record_healthy_release(
            self.data,
            self.repo,
            version="1.0.0",
            deployment_id="deploy-1",
            commit_sha="abc123",
        )
        snapshot = Path(initial["lastGood"]["snapshotDir"])
        marker = snapshot / "marker"
        marker.write_text("original", encoding="utf-8")
        link_created = False
        try:
            (self.repo / "scripts" / "secret-link").symlink_to(self.repo / "scripts" / "scripts.txt")
            link_created = True
        except (OSError, NotImplementedError):
            pass
        if link_created:
            with self.assertRaisesRegex(RuntimeError, "unsafe_runtime_source"):
                reloader.record_healthy_release(
                    self.data,
                    self.repo,
                    version="2.0.0",
                    deployment_id="deploy-2",
                    commit_sha="def456",
                )
        else:
            original = reloader._is_unsafe_copy_entry
            blocked = self.repo / "src" / "teamupd" / "server.py"

            def unsafe(path):
                if Path(path) == blocked:
                    return True
                return original(path)

            with patch.object(reloader, "_is_unsafe_copy_entry", side_effect=unsafe):
                with self.assertRaisesRegex(RuntimeError, "unsafe_runtime_source"):
                    reloader.record_healthy_release(
                        self.data,
                        self.repo,
                        version="2.0.0",
                        deployment_id="deploy-2",
                        commit_sha="def456",
                    )
        self.assertEqual(reloader.read_release_state(self.data), initial)
        self.assertEqual(marker.read_text(encoding="utf-8"), "original")
        self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))
        self.assertEqual(list((self.data / "releases").glob(".staging-*")), [])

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

    def test_identical_release_clears_stale_states_and_preserves_last_reload(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        for stale_state in ("rolled_back", "failed", "reloading"):
            with self.subTest(stale_state=stale_state):
                state = json.loads(json.dumps(initial))
                state["upgrade"] = {
                    "state": stale_state,
                    "lastReloadAt": "2026-01-02T03:04:05Z",
                    "rollbackActive": True,
                    "rolledBackToVersion": "old",
                    "rolledBackToSha": "old-sha",
                    "failedAttempts": 2,
                    "reason": "boot_timeout",
                }
                state["rollbackActive"] = True
                reloader.write_release_state(self.data, state)
                returned = reloader.record_healthy_release(
                    self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
                )
                self.assertEqual(returned["upgrade"]["state"], "idle")
                self.assertEqual(returned["upgrade"]["lastReloadAt"], "2026-01-02T03:04:05Z")
                for key in reloader._RESET_UPGRADE_KEYS:
                    self.assertNotIn(key, returned["upgrade"])
                self.assertNotIn("rollbackActive", returned)

    def test_recording_rereads_state_after_copy_and_preserves_concurrent_reload_time(self) -> None:
        reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        state = reloader.read_release_state(self.data)
        state["upgrade"] = {"state": "rolled_back", "rollbackActive": True, "reason": "stale"}
        reloader.write_release_state(self.data, state)
        original_copytree = reloader.shutil.copytree

        def copytree_and_update(*args, **kwargs):
            result = original_copytree(*args, **kwargs)
            reloader._update_upgrade(self.data, lastReloadAt="concurrent-reload-time")
            return result

        with patch.object(reloader.shutil, "copytree", side_effect=copytree_and_update):
            returned = reloader.record_healthy_release(
                self.data, self.repo, version="2", deployment_id="d2", commit_sha="def"
            )
        self.assertEqual(returned["lastGood"]["version"], "2")
        self.assertEqual(returned["upgrade"]["state"], "idle")
        self.assertEqual(returned["upgrade"]["lastReloadAt"], "concurrent-reload-time")
        self.assertNotIn("rollbackActive", returned["upgrade"])
        self.assertNotIn("reason", returned["upgrade"])

    def test_intermediate_reparse_point_aborts_snapshot_creation(self) -> None:
        secret = self.repo / "window" / "kimi_vendor" / "secret.txt"
        secret.write_text("must not escape", encoding="utf-8")
        original = reloader._is_reparse_point
        blocked = self.repo / "window"

        def is_reparse(path):
            return True if Path(path) == blocked else original(path)

        with patch.object(reloader, "_is_reparse_point", side_effect=is_reparse):
            with self.assertRaisesRegex(RuntimeError, "incomplete_runtime_source"):
                reloader.record_healthy_release(
                    self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
                )
        self.assertFalse((self.data / "releases" / "last-good").exists())

    def test_snapshot_rejects_reparse_point_in_required_intermediate_directory(self) -> None:
        state = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(state["lastGood"]["snapshotDir"])
        original = reloader._is_reparse_point
        blocked = snapshot / "src" / "teamupd"

        def is_reparse(path):
            return True if Path(path) == blocked else original(path)

        with patch.object(reloader, "_is_reparse_point", side_effect=is_reparse):
            self.assertFalse(reloader.validate_snapshot_dir(self.data, snapshot))

    def test_snapshot_requires_cli_and_rejects_reparse_last_good_replacement(self) -> None:
        state = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(state["lastGood"]["snapshotDir"])
        (snapshot / "scripts" / "teamup_cli.py").unlink()
        self.assertFalse(reloader.validate_snapshot_dir(self.data, snapshot))
        (snapshot / "scripts" / "teamup_cli.py").write_text("# restored\n", encoding="utf-8")

        original = reloader._is_reparse_point

        def is_reparse(path):
            return True if Path(path) == snapshot else original(path)

        with patch.object(reloader, "_is_reparse_point", side_effect=is_reparse):
            with self.assertRaises(ValueError):
                reloader.record_healthy_release(
                    self.data, self.repo, version="2", deployment_id="d2", commit_sha="def"
                )
        self.assertEqual(reloader.read_release_state(self.data)["lastGood"]["version"], "1")

    def test_every_required_snapshot_file_is_enforced(self) -> None:
        state = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(state["lastGood"]["snapshotDir"])
        for relative in reloader.REQUIRED_SNAPSHOT_FILES:
            with self.subTest(relative=str(relative)):
                path = snapshot / relative
                contents = path.read_bytes()
                path.unlink()
                self.assertFalse(reloader.validate_snapshot_dir(self.data, snapshot))
                path.write_bytes(contents)
                self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))

    def test_required_snapshot_files_match_real_repository(self) -> None:
        import re

        repo = Path(__file__).resolve().parents[1]
        required = [
            relative
            for relative in reloader.REQUIRED_SNAPSHOT_FILES
            if relative != Path("manifest.json")
        ]
        missing = [relative.as_posix() for relative in required if not (repo / relative).is_file()]
        self.assertEqual(missing, [])

        # Independently verify every live Workbench HTML asset (with server-side window-status.js -> workbench.js)
        vendor_dir = repo / "window" / "kimi_vendor"
        html = (vendor_dir / "index.html").read_text(encoding="utf-8").replace(
            '<script defer src="window-status.js"></script>',
            '<script defer src="workbench.js"></script>',
        )
        referenced_assets: set[Path] = {Path("window/kimi_vendor/index.html")}
        for match in re.finditer(r'(?:href|src)="([^"]+)"', html):
            ref = match.group(1).strip()
            if not ref or ref.startswith(("data:", "http://", "https://", "#")):
                continue
            candidate = vendor_dir / ref
            if candidate.is_file():
                referenced_assets.add(Path("window/kimi_vendor") / ref)
        declared = set(reloader.REQUIRED_SNAPSHOT_FILES)
        self.assertTrue(
            referenced_assets.issubset(declared),
            f"Missing live Workbench assets in REQUIRED_SNAPSHOT_FILES: {sorted(p.as_posix() for p in referenced_assets - declared)}",
        )

    def test_v071_runtime_files_are_required_and_staging_imported(self) -> None:
        required = set(reloader.REQUIRED_SNAPSHOT_FILES)
        self.assertTrue({
            Path("src/teamupd/keep_awake.py"),
            Path("src/teamupd/worker_stream.py"),
            Path("src/teamupd/store_telemetry.py"),
            Path("window/kimi_vendor/workbench-sse.js"),
        }.issubset(required))
        self.assertTrue({
            "teamupd.keep_awake",
            "teamupd.worker_stream",
            "teamupd.store_telemetry",
        }.issubset(set(reloader._STAGING_IMPORT_MODULES)))

    def test_git_head_resolution_uses_no_window_creationflags(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="abc123def456\n")
        with patch.object(reloader.subprocess, "run", return_value=completed) as run:
            self.assertEqual(reloader.resolve_git_head_sha(self.repo), "abc123def456")
        flags = run.call_args.kwargs["creationflags"]
        if os.name == "nt":
            self.assertTrue(flags & 0x08000000)
        else:
            self.assertEqual(flags, 0)

    def test_promoted_snapshot_rejects_missing_transitive_dependencies(self) -> None:
        state = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(state["lastGood"]["snapshotDir"])
        for relative in (
            "src/teamupd/advisor.py",
            "src/trisession/readable_diff.py",
            "src/teamupd/adapters/codex.py",
            "window/kimi_vendor/styles.css",
            "window/kimi_vendor/public-projection.js",
            "window/kimi_vendor/dsh-adapter.js",
            "window/kimi_vendor/app.js",
        ):
            with self.subTest(relative=relative):
                path = snapshot / relative
                contents = path.read_bytes()
                path.unlink()
                self.assertFalse(reloader.validate_snapshot_dir(self.data, snapshot))
                path.write_bytes(contents)
        self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))

    def test_background_snapshot_recording_never_changes_upgrade_state(self) -> None:
        reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        state = reloader.read_release_state(self.data)
        expected_upgrade = {
            "state": "reloading",
            "reason": "candidate_start_failed",
            "pendingRollback": {
                "version": "0",
                "commitSha": "old",
                "reason": "boot_timeout",
            },
            "rollbackActive": True,
            "failedAttempts": 1,
        }
        state["upgrade"] = json.loads(json.dumps(expected_upgrade))
        state["rollbackActive"] = True
        reloader.write_release_state(self.data, state)

        fast = reloader.record_healthy_release(
            self.data,
            self.repo,
            version="1",
            deployment_id="d",
            commit_sha="abc",
            update_upgrade_state=False,
        )
        self.assertEqual(fast["upgrade"], expected_upgrade)
        self.assertTrue(fast["rollbackActive"])
        self.assertEqual(reloader.read_release_state(self.data), state)

        full = reloader.record_healthy_release(
            self.data,
            self.repo,
            version="2",
            deployment_id="d2",
            commit_sha="def",
            update_upgrade_state=False,
        )
        self.assertEqual(full["lastGood"]["version"], "2")
        self.assertEqual(full["upgrade"], expected_upgrade)
        self.assertTrue(full["rollbackActive"])
        persisted = reloader.read_release_state(self.data)
        self.assertEqual(persisted["lastGood"]["version"], "2")
        self.assertEqual(persisted["upgrade"], expected_upgrade)
        self.assertTrue(persisted["rollbackActive"])

    def test_read_release_state_repairs_stale_snapshot_dir_when_manifest_fields_match(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(initial["lastGood"]["snapshotDir"])
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(
            reloader._last_good_metadata_matches(
                initial["lastGood"], manifest, expected_snapshot_dir=str(snapshot)
            )
        )
        for stale in (None, "", str(self.base / "migrated-away" / "last-good")):
            with self.subTest(stale=stale):
                stale_last_good = dict(initial["lastGood"])
                if stale is None:
                    stale_last_good.pop("snapshotDir", None)
                else:
                    stale_last_good["snapshotDir"] = stale
                self.assertFalse(
                    reloader._last_good_metadata_matches(
                        stale_last_good, manifest, expected_snapshot_dir=str(snapshot)
                    )
                )
                stale_state = dict(initial)
                stale_state["lastGood"] = stale_last_good
                (self.data / reloader.RELEASE_STATE_FILE).write_text(
                    json.dumps(stale_state), encoding="utf-8"
                )
                repaired = reloader.read_release_state(self.data)
                self.assertEqual(repaired["lastGood"]["snapshotDir"], str(snapshot))
                for key in reloader._RECONCILE_LAST_GOOD_FIELDS:
                    self.assertEqual(
                        str(repaired["lastGood"].get(key) or ""),
                        str(manifest.get(key) or ""),
                    )
                on_disk = json.loads(
                    (self.data / reloader.RELEASE_STATE_FILE).read_text(encoding="utf-8")
                )
                self.assertEqual(on_disk["lastGood"]["snapshotDir"], str(snapshot))

    def test_relative_data_and_repo_paths_resolve_to_one_release(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        previous_cwd = Path.cwd()
        try:
            os.chdir(self.base)
            relative_data = Path("data")
            relative_repo = Path("repo")
            self.assertEqual(reloader.read_release_state(relative_data), initial)
            self.assertEqual(
                reloader.write_release_state(relative_data, initial),
                self.data / reloader.RELEASE_STATE_FILE,
            )
            self.assertTrue(
                reloader.validate_snapshot_dir(relative_data, relative_data / "releases" / "last-good")
            )
            updated = reloader.record_healthy_release(
                relative_data, relative_repo, version="2", deployment_id="d2", commit_sha="def"
            )
        finally:
            os.chdir(previous_cwd)
        self.assertEqual(updated["lastGood"]["version"], "2")
        self.assertEqual(Path(updated["lastGood"]["snapshotDir"]), self.data / "releases" / "last-good")

    def test_incomplete_staging_aborts_promotion_and_preserves_last_good(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(initial["lastGood"]["snapshotDir"])
        marker = snapshot / "marker"
        marker.write_text("original", encoding="utf-8")
        original_copytree = reloader.shutil.copytree

        def copytree_and_drop_required(*args, **kwargs):
            result = original_copytree(*args, **kwargs)
            destination = Path(args[1])
            required = destination / "teamupd" / "daemon.py"
            if required.exists():
                required.unlink()
            return result

        with patch.object(reloader.shutil, "copytree", side_effect=copytree_and_drop_required):
            with self.assertRaisesRegex(RuntimeError, "incomplete_staging_snapshot"):
                reloader.record_healthy_release(
                    self.data, self.repo, version="2", deployment_id="d2", commit_sha="def"
                )
        self.assertEqual(reloader.read_release_state(self.data), initial)
        self.assertEqual(marker.read_text(encoding="utf-8"), "original")
        self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))
        self.assertEqual(list((self.data / "releases").glob(".staging-*")), [])
        self.assertEqual(list((self.data / "releases").glob(".prev-*")), [])

    def test_missing_required_runtime_file_aborts_before_replacing_last_good(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        for relative in (
            "src/teamupd/server.py",
            "src/teamupd/scheduler.py",
            "src/teamupd/store.py",
            "src/teamupd/runtime.py",
            "src/teamupd/env_sync.py",
            "src/teamupd/quota_bridge.py",
            "src/teamupd/sound_notify.py",
            "src/teamupd/workers.py",
            "src/teamupd/kimi_auth.py",
            "src/teamupd/adapters/__init__.py",
            "src/trisession/headless_job.py",
        ):
            with self.subTest(relative=relative):
                original = (self.repo / relative).read_bytes()
                (self.repo / relative).unlink()
                try:
                    with self.assertRaisesRegex(RuntimeError, "incomplete_staging_snapshot"):
                        reloader.record_healthy_release(
                            self.data, self.repo, version="2", deployment_id="d2", commit_sha="def"
                        )
                finally:
                    (self.repo / relative).write_bytes(original)
                self.assertEqual(reloader.read_release_state(self.data), initial)
                self.assertTrue(
                    reloader.validate_snapshot_dir(self.data, Path(initial["lastGood"]["snapshotDir"]))
                )

    def test_unimportable_staging_snapshot_aborts_and_preserves_last_good(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(initial["lastGood"]["snapshotDir"])
        marker = snapshot / "marker"
        marker.write_text("original", encoding="utf-8")
        scheduler = self.repo / "src" / "teamupd" / "scheduler.py"
        original = scheduler.read_text(encoding="utf-8")
        scheduler.write_text("def broken(:\n", encoding="utf-8")
        try:
            with self.assertRaisesRegex(RuntimeError, "unimportable_staging_snapshot"):
                reloader.record_healthy_release(
                    self.data, self.repo, version="2", deployment_id="d2", commit_sha="def"
                )
        finally:
            scheduler.write_text(original, encoding="utf-8")
        self.assertEqual(reloader.read_release_state(self.data), initial)
        self.assertEqual(marker.read_text(encoding="utf-8"), "original")
        self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))
        self.assertEqual(list((self.data / "releases").glob(".staging-*")), [])

    def test_injected_staging_verifier_failure_aborts_promotion(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )

        def fail_verify(staging):
            raise ValueError("simulated import failure")

        with self.assertRaisesRegex(RuntimeError, "unimportable_staging_snapshot"):
            reloader.record_healthy_release(
                self.data,
                self.repo,
                version="2",
                deployment_id="d2",
                commit_sha="def",
                verify_staging=fail_verify,
            )
        self.assertEqual(reloader.read_release_state(self.data), initial)
        self.assertEqual(list((self.data / "releases").glob(".staging-*")), [])
        self.assertEqual(list((self.data / "releases").glob(".prev-*")), [])

    def test_interrupted_promotion_reconciles_manifest_metadata_on_read(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d1", commit_sha="abc"
        )
        snapshot = Path(initial["lastGood"]["snapshotDir"])
        manifest_path = snapshot / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.update(
            {
                "version": "2",
                "deploymentId": "d2",
                "commitSha": "def",
                "repoRoot": str(self.repo.resolve()),
                "verifiedAt": "2026-12-18T00:00:00Z",
            }
        )
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        previous = self.data / "releases" / ".prev-crash"
        previous.mkdir()

        reconciled = reloader.read_release_state(self.data)
        self.assertEqual(reconciled["lastGood"]["version"], "2")
        self.assertEqual(reconciled["lastGood"]["deploymentId"], "d2")
        self.assertEqual(reconciled["lastGood"]["commitSha"], "def")
        self.assertEqual(reconciled["lastGood"]["repoRoot"], str(self.repo.resolve()))
        self.assertEqual(reconciled["lastGood"]["verifiedAt"], "2026-12-18T00:00:00Z")
        self.assertEqual(reconciled["lastGood"]["snapshotDir"], str(snapshot))
        self.assertFalse(previous.exists())
        on_disk = json.loads((self.data / reloader.RELEASE_STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["lastGood"]["version"], "2")
        self.assertFalse(previous.exists())

    def test_rollback_metadata_prefers_authoritative_manifest(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        rollback_dir = Path(initial["lastGood"]["snapshotDir"])
        manifest_path = rollback_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["version"] = "authoritative"
        manifest["commitSha"] = "manifest-sha"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        metadata = reloader._rollback_metadata(self.data, rollback_dir)
        self.assertEqual(metadata["version"], "authoritative")
        self.assertEqual(metadata["commitSha"], "manifest-sha")
        manifest_path.unlink()
        fallback = reloader._rollback_metadata(self.data, rollback_dir)
        self.assertEqual(fallback["version"], "1")
        self.assertEqual(fallback["commitSha"], "abc")

    def test_state_write_failure_restores_previous_snapshot_and_metadata(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        snapshot = Path(initial["lastGood"]["snapshotDir"])
        marker = snapshot / "marker"
        marker.write_text("original", encoding="utf-8")
        original_write = reloader.write_release_state

        def fail_new_metadata(data_root, state):
            if state.get("lastGood", {}).get("version") == "2":
                raise OSError("simulated metadata failure")
            return original_write(data_root, state)

        with patch.object(reloader, "write_release_state", side_effect=fail_new_metadata):
            with self.assertRaisesRegex(OSError, "simulated metadata failure"):
                reloader.record_healthy_release(
                    self.data, self.repo, version="2", deployment_id="d2", commit_sha="def"
                )
        self.assertEqual(reloader.read_release_state(self.data), initial)
        self.assertEqual(marker.read_text(encoding="utf-8"), "original")
        self.assertTrue(reloader.validate_snapshot_dir(self.data, snapshot))
        self.assertEqual(list((self.data / "releases").glob(".prev-*")), [])

    def test_interrupted_promotion_recovers_previous_snapshot_on_read_and_write(self) -> None:
        initial = reloader.record_healthy_release(
            self.data, self.repo, version="1", deployment_id="d", commit_sha="abc"
        )
        releases = self.data / "releases"
        previous = releases / ".prev-interrupted"
        os.replace(releases / "last-good", previous)
        self.assertEqual(reloader.read_release_state(self.data), initial)
        self.assertTrue(reloader.validate_snapshot_dir(self.data, releases / "last-good"))
        self.assertFalse(previous.exists())

        os.replace(releases / "last-good", previous)
        self.assertEqual(reloader.write_release_state(self.data, initial), self.data / reloader.RELEASE_STATE_FILE)
        self.assertTrue(reloader.validate_snapshot_dir(self.data, releases / "last-good"))
        self.assertFalse(previous.exists())

    def test_git_head_resolution_failure_is_empty(self) -> None:
        self.assertEqual(reloader.resolve_git_head_sha(self.base / "not-a-repo"), "")


class ReloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.data = self.base / "data"
        self.repo = self.base / "repo"
        package = self.repo / "src" / "teamupd"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VERSION = 'candidate'\n", encoding="utf-8")
        for relative in ("window/kimi_vendor", "scripts"):
            (self.repo / relative).mkdir(parents=True)
        (self.repo / "scripts" / "teamup_cli.py").write_text("# test cli\n", encoding="utf-8")
        for relative in reloader.REQUIRED_SNAPSHOT_FILES:
            if relative == Path("manifest.json"):
                continue
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("# runtime stub\n", encoding="utf-8")
        (self.repo / "original-sentinel").write_text("unchanged", encoding="utf-8")

    def tearDown(self) -> None:
        self.doCleanups()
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

    def run_reload(
        self, *, probes, snapshot=True, rollback_ready=True, max_attempts=2, boot_timeout=0, accept_ready=None
    ):
        rollback = self.make_last_good() if snapshot else None
        calls = []
        terminated = []
        next_pid = iter(range(200, 220))

        def spawn_daemon(**kwargs):
            pid = next(next_pid)
            calls.append({"pid": pid, **kwargs})
            return SimpleNamespace(pid=pid)

        def is_pid_alive(pid):
            return False if pid == 100 or pid in terminated else True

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
            accept_ready=accept_ready,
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
        self.assertEqual(calls[0]["env"]["TEAMUP_SUPERVISED_BOOT"], "1")
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "idle")
        self.assertIn("lastReloadAt", state)

    def test_accept_failure_cleans_candidate_and_retries_before_success(self) -> None:
        calls = []
        terminated = []
        accepted = []
        outcomes = iter((False, True))

        def spawn_daemon(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(pid=200 + len(calls))

        def accept_ready(pid, port, data_dir, active_root):
            accepted.append((pid, port, data_dir, active_root))
            return next(outcomes)

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=2,
            exit_timeout=0,
            is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
            is_port_open=lambda port: False,
            spawn_daemon=spawn_daemon,
            probe_ready=lambda *args: "ready",
            accept_ready=accept_ready,
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(terminated, [201])
        self.assertEqual([call[0] for call in accepted], [201, 202])
        self.assertTrue(all(call[2] == self.data and call[3] == self.repo for call in accepted))
        self.assertTrue(all(call["env"]["TEAMUP_SUPERVISED_BOOT"] == "1" for call in calls))

    def test_rollback_accept_failure_preserves_last_good_and_last_rollback(self) -> None:
        rollback = self.make_last_good()
        marker = rollback / "marker"
        marker.write_text("stable", encoding="utf-8")
        historical = {"version": "older", "commitSha": "old-sha", "reason": "previous"}
        state = reloader.read_release_state(self.data)
        state["lastRollback"] = historical
        reloader.write_release_state(self.data, state)
        result, calls, terminated, _ = self.run_reload(
            probes=[], max_attempts=1, accept_ready=lambda *args: False
        )
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(terminated, [200, 201])
        final = reloader.read_release_state(self.data)
        self.assertEqual(final["upgrade"]["state"], "failed")
        self.assertEqual(final["upgrade"]["reason"], "rollback_accept_failed")
        self.assertNotIn("pendingRollback", final["upgrade"])
        self.assertEqual(final["lastRollback"], historical)
        self.assertEqual(marker.read_text(encoding="utf-8"), "stable")
        self.assertTrue(reloader.validate_snapshot_dir(self.data, rollback))

    def test_rollback_history_is_promoted_only_after_acceptance(self) -> None:
        rollback = self.make_last_good()
        historical = {"version": "older", "commitSha": "old-sha", "reason": "previous"}
        state = reloader.read_release_state(self.data)
        state["lastRollback"] = historical
        reloader.write_release_state(self.data, state)
        observed = []
        next_pid = iter((200, 201))
        terminated = []

        def probe_ready(pid, port, data_dir, active_root):
            return "ready" if active_root == rollback else "not_ready"

        def accept_ready(pid, port, data_dir, active_root):
            current = reloader.read_release_state(self.data)
            observed.append(current)
            self.assertEqual(active_root, rollback)
            return True

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=1,
            boot_timeout=0,
            exit_timeout=0,
            rollback_dir=rollback,
            is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
            is_port_open=lambda port: False,
            spawn_daemon=lambda **kwargs: SimpleNamespace(pid=next(next_pid)),
            probe_ready=probe_ready,
            accept_ready=accept_ready,
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(observed), 1)
        pending = observed[0]["upgrade"]["pendingRollback"]
        self.assertEqual(observed[0]["lastRollback"], historical)
        self.assertEqual(observed[0]["upgrade"]["state"], "reloading")
        final = reloader.read_release_state(self.data)
        self.assertEqual(final["upgrade"]["state"], "rolled_back")
        self.assertNotIn("pendingRollback", final["upgrade"])
        self.assertEqual(final["lastRollback"], pending)
        self.assertTrue(final["upgrade"]["rollbackActive"])

    def test_candidate_cleanup_port_occupancy_aborts_retries_and_rollback(self) -> None:
        self.make_last_good()
        calls = []
        terminated = []

        def spawn_daemon(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(pid=200 + len(calls))

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=2,
            boot_timeout=0,
            exit_timeout=0,
            is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
            is_port_open=lambda port: bool(terminated),
            spawn_daemon=spawn_daemon,
            probe_ready=lambda *args: "not_ready",
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(terminated, [201])
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["reason"], "child_cleanup_failed")
        self.assertEqual(state["failedAttempts"], 1)

    def test_accept_daemon_validates_session_bearer_request_and_response(self) -> None:
        session_dir = self.base / "session"
        session_dir.mkdir()
        (session_dir / "cli-session.json").write_text(
            json.dumps(
                {"pid": 200, "port": 8766, "dataDir": str(self.data), "token": "test-token"}
            ),
            encoding="utf-8",
        )

        class Response:
            status = 200

            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit):
                return json.dumps(self.payload).encode("utf-8")

        response = Response({"ok": True, "accepted": True, "pid": 200})
        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}), patch.object(
            reloader.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            self.assertTrue(reloader.accept_daemon(200, 8766, self.data, self.repo))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8766/api/ops/reload-accept")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("X-teamup-cli-token"), "test-token")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(json.loads(request.data), {"expectedPid": 200})

        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}), patch.object(
            reloader.urllib.request,
            "urlopen",
            return_value=Response({"ok": True, "accepted": False, "pid": 200}),
        ):
            self.assertFalse(reloader.accept_daemon(200, 8766, self.data, self.repo))
        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
            self.assertFalse(reloader.accept_daemon(201, 8766, self.data, self.repo))

    def _start_supervised_http_server(self, data_dir, *, token, on_accept=None):
        from teamupd.quota_bridge import QuotaAndModelBridge
        from teamupd.runtime import LocalWorktreeRuntime
        from teamupd.scheduler import DispatchScheduler
        from teamupd.server import TeamUpApp, TeamUpHTTPServer
        from teamupd.store import TeamUpStore
        from teamupd.workers import HostCliInfo

        class _Renewal:
            _lock = threading.Lock()
            _login: dict[str, object] = {}
            _worker_thread = None

            def peek_status(self):
                return None

            def stop(self, timeout: float = 5.0) -> None:
                return None

        data_dir.mkdir(parents=True, exist_ok=True)
        store = TeamUpStore(data_dir / "teamup.sqlite3")
        runtime = LocalWorktreeRuntime()
        scheduler = DispatchScheduler(
            store=store,
            runtime=runtime,
            data_root=data_dir,
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            start_paused=True,
        )
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=QuotaAndModelBridge(),
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            cli_token=token,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_Renewal(),
            data_root=data_dir,
            repo_root=self.repo,
            supervised_boot=True,
            on_reload_accept=on_accept,
        )
        httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = int(httpd.server_address[1])
        app.port = port
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()

        def stop() -> None:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3.0)

        self.addCleanup(stop)
        return app, scheduler, httpd, port

    def _write_cli_session(self, session_dir: Path, *, port: int, data_dir: Path, token: str) -> None:
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "cli-session.json").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "port": port,
                    "dataDir": str(data_dir),
                    "token": token,
                }
            ),
            encoding="utf-8",
        )

    def test_accept_daemon_round_trips_real_server_for_candidate_and_rollback(self) -> None:
        token = "a" * 64
        snapshot = self.make_last_good()
        for label, active_root in (("candidate", self.repo), ("rollback", snapshot)):
            with self.subTest(label=label):
                data_dir = self.base / f"data-{label}"
                accepted_calls: list[str] = []
                holder: dict[str, object] = {}

                def on_accept(accepted_calls=accepted_calls, holder=holder):
                    scheduler_ref = holder.get("scheduler")
                    if scheduler_ref is not None:
                        scheduler_ref.resume_admission()
                    accepted_calls.append(label)
                    return None

                app, scheduler, _httpd, port = self._start_supervised_http_server(
                    data_dir, token=token, on_accept=on_accept
                )
                holder["scheduler"] = scheduler
                self.assertTrue(scheduler.is_admission_paused())
                self.assertFalse(app._reload_accepted)
                session_dir = self.base / f"session-{label}"
                self._write_cli_session(
                    session_dir, port=port, data_dir=data_dir, token=token
                )
                with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
                    result = reloader.accept_daemon(
                        os.getpid(), port, data_dir, active_root, timeout_sec=2.0
                    )
                self.assertTrue(result)
                self.assertEqual(accepted_calls, [label])
                self.assertFalse(scheduler.is_admission_paused())
                self.assertTrue(app._reload_accepted)

    def test_accept_daemon_rejects_wrong_token_against_real_server(self) -> None:
        token = "a" * 64
        data_dir = self.base / "data-wrong-token"
        app, scheduler, _httpd, port = self._start_supervised_http_server(data_dir, token=token)
        session_dir = self.base / "session-wrong-token"
        self._write_cli_session(
            session_dir, port=port, data_dir=data_dir, token="b" * 64
        )
        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
            self.assertFalse(
                reloader.accept_daemon(
                    os.getpid(), port, data_dir, self.repo, timeout_sec=2.0
                )
            )
        self.assertTrue(scheduler.is_admission_paused())
        self.assertFalse(app._reload_accepted)

    def test_accept_daemon_reconciles_upgrade_status_after_post_timeout(self) -> None:
        token = "a" * 64
        data_dir = self.base / "data-reconcile"
        holder: dict[str, object] = {}

        def on_accept():
            scheduler_ref = holder.get("scheduler")
            if scheduler_ref is not None:
                scheduler_ref.resume_admission()
            return None

        app, scheduler, _httpd, port = self._start_supervised_http_server(
            data_dir, token=token, on_accept=on_accept
        )
        holder["scheduler"] = scheduler
        session_dir = self.base / "session-reconcile"
        self._write_cli_session(session_dir, port=port, data_dir=data_dir, token=token)
        real_urlopen = reloader.urllib.request.urlopen
        requests = []

        def flaky_urlopen(request, timeout=None):
            requests.append(request)
            if request.full_url.endswith("/api/ops/reload-accept"):
                with real_urlopen(request, timeout=timeout) as response:
                    response.read()
                raise TimeoutError("simulated response loss after delivery")
            return real_urlopen(request, timeout=timeout)

        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}), patch.object(
            reloader.urllib.request, "urlopen", side_effect=flaky_urlopen
        ):
            result = reloader.accept_daemon(
                os.getpid(), port, data_dir, self.repo, timeout_sec=2.0
            )
        self.assertTrue(result)
        self.assertEqual(len(requests), 2)
        self.assertTrue(requests[0].full_url.endswith("/api/ops/reload-accept"))
        self.assertEqual(requests[0].get_method(), "POST")
        self.assertTrue(requests[1].full_url.endswith("/api/ops/upgrade-status"))
        self.assertEqual(requests[1].get_method(), "GET")
        for request in requests:
            self.assertEqual(request.get_header("X-teamup-cli-token"), token)
        self.assertFalse(scheduler.is_admission_paused())
        self.assertTrue(app._reload_accepted)

    def test_accept_daemon_timeout_reconcile_requires_supervised_accepted(self) -> None:
        token = "a" * 64
        data_dir = self.base / "data-reconcile-pending"
        app, scheduler, _httpd, port = self._start_supervised_http_server(data_dir, token=token)
        session_dir = self.base / "session-reconcile-pending"
        self._write_cli_session(session_dir, port=port, data_dir=data_dir, token=token)
        real_urlopen = reloader.urllib.request.urlopen
        requests = []

        def drop_post(request, timeout=None):
            requests.append(request)
            if request.full_url.endswith("/api/ops/reload-accept"):
                raise TimeoutError("simulated connect timeout")
            return real_urlopen(request, timeout=timeout)

        with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}), patch.object(
            reloader.urllib.request, "urlopen", side_effect=drop_post
        ):
            result = reloader.accept_daemon(
                os.getpid(), port, data_dir, self.repo, timeout_sec=2.0
            )
        self.assertFalse(result)
        self.assertEqual(len(requests), 2)
        self.assertTrue(requests[1].full_url.endswith("/api/ops/upgrade-status"))
        self.assertTrue(scheduler.is_admission_paused())
        self.assertFalse(app._reload_accepted)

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
            is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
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
        self.assertEqual(rollback_call["env"]["TEAMUP_SUPERVISED_BOOT"], "1")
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

    def test_rollback_rejects_snapshot_missing_transitive_dependency(self) -> None:
        rollback = self.make_last_good()
        for relative in (
            "src/teamupd/advisor.py",
            "src/trisession/readable_diff.py",
            "src/teamupd/adapters/codex.py",
        ):
            with self.subTest(relative=relative):
                path = rollback / relative
                contents = path.read_bytes()
                path.unlink()
                calls = []
                terminated = []
                try:
                    result = reloader.execute_reload(
                        old_pid=100,
                        port=8766,
                        data_dir=self.data,
                        repo_root=self.repo,
                        python_exe="python-test",
                        max_attempts=1,
                        boot_timeout=0,
                        exit_timeout=0,
                        rollback_dir=rollback,
                        is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
                        is_port_open=lambda port: False,
                        spawn_daemon=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(pid=200),
                        probe_ready=lambda *args: "not_ready",
                        terminate_pid=terminated.append,
                        sleep_fn=lambda seconds: None,
                    )
                finally:
                    path.write_bytes(contents)
                self.assertEqual(result, 1)
                self.assertEqual(len(calls), 1)
                state = reloader.read_release_state(self.data)["upgrade"]
                self.assertEqual(state["state"], "failed")
                self.assertEqual(state["reason"], "rollback_snapshot_unavailable")

    def test_rollback_rejects_reparse_alias_inside_releases_before_resolving(self) -> None:
        rollback = self.make_last_good()
        releases = self.data / reloader.RELEASES_DIR_NAME
        other = releases / "other-valid"
        shutil.copytree(rollback, other)
        alias = releases / "alias"
        created = False
        try:
            try:
                alias.symlink_to(releases, target_is_directory=True)
                created = True
            except (OSError, NotImplementedError):
                if os.name == "nt":
                    proc = subprocess.run(
                        ["cmd.exe", "/c", "mklink", "/J", str(alias), str(releases)],
                        capture_output=True,
                    )
                    created = proc.returncode == 0
            if not created:
                self.skipTest("directory symlink or junction unavailable")
            selected_alias = alias / "other-valid"
            self.assertFalse(reloader.validate_snapshot_dir(self.data, selected_alias))
            self.assertTrue(reloader.validate_snapshot_dir(self.data, other))
            calls = []
            terminated = []
            result = reloader.execute_reload(
                old_pid=100,
                port=8766,
                data_dir=self.data,
                repo_root=self.repo,
                python_exe="python-test",
                max_attempts=1,
                boot_timeout=0,
                exit_timeout=0,
                rollback_dir=selected_alias,
                is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
                is_port_open=lambda port: False,
                spawn_daemon=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(pid=200),
                probe_ready=lambda *args: "not_ready",
                terminate_pid=terminated.append,
                sleep_fn=lambda seconds: None,
            )
            self.assertEqual(result, 1)
            self.assertEqual(len(calls), 1)
            state = reloader.read_release_state(self.data)["upgrade"]
            self.assertEqual(state["state"], "failed")
            self.assertEqual(state["reason"], "rollback_snapshot_unavailable")
        finally:
            if created:
                try:
                    os.rmdir(alias)
                except OSError:
                    try:
                        alias.unlink()
                    except OSError:
                        pass

    def test_rollback_snapshot_failing_import_verification_is_not_spawned(self) -> None:
        rollback = self.make_last_good()
        calls = []
        terminated = []
        verified = []

        def verify(path):
            verified.append(path)
            return False

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=1,
            boot_timeout=0,
            exit_timeout=0,
            rollback_dir=rollback,
            is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
            is_port_open=lambda port: False,
            spawn_daemon=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(pid=200),
            verify_staging=verify,
            probe_ready=lambda *args: "not_ready",
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 1)
        self.assertEqual(verified, [rollback.resolve()])
        self.assertEqual(len(calls), 1)
        state = reloader.read_release_state(self.data)["upgrade"]
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["reason"], "rollback_snapshot_unimportable")
        self.assertNotIn("pendingRollback", state)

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

    def test_relative_paths_are_normalized_by_execute_main_and_detached_spawn(self) -> None:
        previous_cwd = Path.cwd()
        spawned = []
        try:
            os.chdir(self.base)
            result = reloader.execute_reload(
                old_pid=100,
                port=8766,
                data_dir=Path("data"),
                repo_root=Path("repo"),
                python_exe="python-test",
                is_pid_alive=lambda pid: pid != 100,
                is_port_open=lambda port: False,
                spawn_daemon=lambda **kwargs: spawned.append(kwargs) or SimpleNamespace(pid=200),
                probe_ready=lambda *args: "ready",
                sleep_fn=lambda seconds: None,
            )
            self.assertEqual(result, 0)
            self.assertEqual(spawned[0]["data_dir"], self.data)
            self.assertEqual(spawned[0]["repo_root"], self.repo)

            with patch.object(reloader, "execute_reload", return_value=0) as execute:
                self.assertEqual(
                    reloader.main(
                        [
                            "--old-pid", "100", "--port", "8766", "--data-dir", "data",
                            "--repo-root", "repo", "--rollback-dir", "releases/last-good",
                        ]
                    ),
                    0,
                )
            self.assertEqual(execute.call_args.kwargs["data_dir"], self.data)
            self.assertEqual(execute.call_args.kwargs["repo_root"], self.repo)
            self.assertEqual(
                execute.call_args.kwargs["rollback_dir"], self.base / "releases" / "last-good"
            )

            with patch.object(reloader.subprocess, "Popen", return_value=SimpleNamespace(pid=4567)) as popen:
                self.assertEqual(
                    reloader.spawn_detached_reloader(
                        old_pid=100,
                        port=8766,
                        data_dir=Path("data"),
                        repo_root=Path("repo"),
                        python_exe="python-test",
                    ),
                    4567,
                )
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("--data-dir") + 1], str(self.data))
            self.assertEqual(command[command.index("--repo-root") + 1], str(self.repo))
        finally:
            os.chdir(previous_cwd)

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
        runtime_root = Path(reloader.__file__).resolve().parents[2]
        self.assertEqual(kwargs["env"]["PYTHONPATH"], str(runtime_root / "src") + os.pathsep + str(runtime_root))
        self.assertEqual(kwargs["cwd"], str(self.data))
        self.assertNotIn(str(self.data / "releases"), kwargs["cwd"])
        self.assertEqual(command[0][command[0].index("--repo-root") + 1], str(self.repo))
        if os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & 0x00000008)
            self.assertTrue(kwargs["creationflags"] & 0x00000200)
            self.assertTrue(kwargs["creationflags"] & 0x08000000)
        else:
            self.assertTrue(kwargs["start_new_session"])
    def test_detached_reloader_uses_trusted_snapshot_when_candidate_is_broken(self) -> None:
        snapshot = self.make_last_good()
        (self.repo / "src" / "teamupd" / "__init__.py").write_text(
            "this is not valid python !!!\n", encoding="utf-8"
        )
        with patch.object(reloader.subprocess, "Popen", return_value=SimpleNamespace(pid=5678)) as popen:
            pid = reloader.spawn_detached_reloader(
                old_pid=100,
                port=8766,
                data_dir=self.data,
                repo_root=self.repo,
                python_exe="python-test",
            )
        self.assertEqual(pid, 5678)
        command, kwargs = popen.call_args
        self.assertEqual(kwargs["cwd"], str(self.data))
        self.assertNotEqual(kwargs["cwd"], str(snapshot))
        self.assertNotEqual(kwargs["cwd"], str(self.repo))
        self.assertEqual(
            kwargs["env"]["PYTHONPATH"], str(snapshot / "src") + os.pathsep + str(snapshot)
        )
        self.assertEqual(command[0][command[0].index("--repo-root") + 1], str(self.repo))

    def test_spawn_daemon_uses_log_files_and_detached_process_options(self) -> None:
        with patch.object(reloader.subprocess, "Popen", return_value=SimpleNamespace(pid=2222)) as popen:
            process = reloader._spawn_daemon(
                repo_root=self.repo,
                port=8766,
                data_dir=self.data,
                python_exe="python-test",
                runtime_mode="local_worktree",
                env={},
            )
        self.assertEqual(process.pid, 2222)
        kwargs = popen.call_args.kwargs
        self.assertTrue(kwargs["close_fds"])
        self.assertIsNot(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIsNot(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["stdout"].closed)
        self.assertTrue(kwargs["stderr"].closed)
        self.assertEqual(Path(kwargs["stdout"].name).name, "teamupd-stdout.log")
        self.assertEqual(Path(kwargs["stderr"].name).name, "teamupd-stderr.log")
        if os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & 0x00000008)
            self.assertTrue(kwargs["creationflags"] & 0x00000200)
            self.assertTrue(kwargs["creationflags"] & 0x08000000)
        else:
            self.assertTrue(kwargs["start_new_session"])

    def test_pending_rollback_is_persisted_before_rollback_process_is_ready(self) -> None:
        rollback = self.make_last_good()
        terminated = []
        observed = []
        next_pid = iter((200, 201))

        def spawn_daemon(**kwargs):
            return SimpleNamespace(pid=next(next_pid))

        def probe_ready(pid, port, data_dir, active_root):
            if active_root != rollback:
                return "not_ready"
            state = reloader.read_release_state(self.data)
            observed.append(state)
            return "ready"

        result = reloader.execute_reload(
            old_pid=100,
            port=8766,
            data_dir=self.data,
            repo_root=self.repo,
            python_exe="python-test",
            max_attempts=1,
            boot_timeout=0,
            exit_timeout=0,
            rollback_dir=rollback,
            is_pid_alive=lambda pid: pid != 100 and pid not in terminated,
            is_port_open=lambda port: False,
            spawn_daemon=spawn_daemon,
            probe_ready=probe_ready,
            terminate_pid=terminated.append,
            sleep_fn=lambda seconds: None,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["upgrade"]["state"], "reloading")
        self.assertNotIn("rolledBackToVersion", observed[0]["upgrade"])
        self.assertNotIn("rolledBackToSha", observed[0]["upgrade"])
        self.assertNotIn("rollbackActive", observed[0]["upgrade"])
        self.assertEqual(
            observed[0]["upgrade"]["pendingRollback"],
            {"version": "stable", "commitSha": "123456789abc", "reason": "boot_timeout"},
        )
        self.assertNotIn("lastRollback", observed[0])
        final = reloader.read_release_state(self.data)
        self.assertNotIn("pendingRollback", final["upgrade"])
        self.assertEqual(final["lastRollback"], observed[0]["upgrade"]["pendingRollback"])

    def test_reparse_point_without_windows_file_attributes_is_safe(self) -> None:
        path = SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=0))
        with patch.object(reloader.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True):
            self.assertFalse(reloader._is_reparse_point(path))

    def test_windows_pid_alive_uses_exit_code_and_access_denied(self) -> None:
        exit_status = 259

        def get_exit_code(handle, pointer):
            pointer._obj.value = exit_status
            return True

        kernel32 = SimpleNamespace(
            OpenProcess=Mock(return_value=123),
            GetExitCodeProcess=Mock(side_effect=get_exit_code),
            CloseHandle=Mock(return_value=True),
        )
        with patch.object(reloader.os, "name", "nt"), patch(
            "ctypes.WinDLL", return_value=kernel32
        ), patch.object(reloader.os, "kill") as kill:
            self.assertTrue(reloader._default_is_pid_alive(321))
            exit_status = 0
            self.assertFalse(reloader._default_is_pid_alive(321))
            kernel32.OpenProcess.return_value = None
            with patch("ctypes.get_last_error", return_value=5):
                self.assertTrue(reloader._default_is_pid_alive(321))
            with patch("ctypes.get_last_error", return_value=87):
                self.assertFalse(reloader._default_is_pid_alive(321))
        kill.assert_not_called()

    def test_linux_zombie_is_dead_without_kill_fallback(self) -> None:
        with patch.object(reloader.os, "name", "posix"), patch.object(
            reloader.sys, "platform", "linux"
        ), patch.object(reloader.Path, "read_text", return_value="321 (team upd) Z 1 2 3"), patch.object(
            reloader.os, "kill"
        ) as kill:
            self.assertFalse(reloader._default_is_pid_alive(321))
        kill.assert_not_called()

    def test_wait_ready_detects_popen_exit_before_probing_or_sleeping(self) -> None:
        process = SimpleNamespace(poll=Mock(return_value=1))
        probe = Mock()
        alive = Mock()
        outcome = reloader._wait_ready(
            pid=200,
            port=8766,
            data_dir=self.data,
            active_root=self.repo,
            timeout_sec=20,
            is_pid_alive=alive,
            probe_ready=probe,
            sleep_fn=lambda seconds: self.fail("must not sleep after process exit"),
            process=process,
        )
        self.assertEqual(outcome, "daemon_exited")
        alive.assert_not_called()
        probe.assert_not_called()

    def test_cleanup_child_terminates_reaps_and_waits_for_port_release(self) -> None:
        class Child:
            def __init__(self):
                self.returncode = None
                self.terminate = Mock(side_effect=self.mark_stopped)
                self.kill = Mock()
                self.wait = Mock()

            def mark_stopped(self):
                self.returncode = 0

            def poll(self):
                return self.returncode

        child = Child()
        port_open = Mock(side_effect=(True, False))
        sleeps = []
        reloader._cleanup_child(
            200,
            lambda pid: True,
            lambda pid: self.fail("Popen.terminate should be used"),
            process=child,
            port=8766,
            port_open=port_open,
            timeout_sec=0.2,
            sleep_fn=sleeps.append,
        )
        child.terminate.assert_called_once_with()
        child.kill.assert_not_called()
        child.wait.assert_called_once_with(timeout=1.0)
        self.assertEqual(port_open.call_count, 2)
        self.assertTrue(sleeps)

    def test_cleanup_child_escalates_to_kill_after_timeout(self) -> None:
        class Child:
            def __init__(self):
                self.returncode = None
                self.terminate = Mock()
                self.kill = Mock(side_effect=self.mark_killed)
                self.wait = Mock()

            def mark_killed(self):
                self.returncode = -9

            def poll(self):
                return self.returncode

        child = Child()
        with patch.object(reloader, "_default_kill_pid") as kill_pid:
            reloader._cleanup_child(
                200,
                lambda pid: True,
                lambda pid: None,
                process=child,
                timeout_sec=0,
                sleep_fn=lambda seconds: None,
            )
        child.terminate.assert_called_once_with()
        child.kill.assert_called_once_with()
        child.wait.assert_called_once_with(timeout=1.0)
        kill_pid.assert_not_called()


if __name__ == "__main__":
    unittest.main()
