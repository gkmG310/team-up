"""Tests for Team Up v0.5.0: B2 legacy cleanup, B3 open-source docs, and B4 POSIX cross-platform support."""
from __future__ import annotations

import errno
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import DEPLOYMENT_ID, VERSION  # noqa: E402
from teamupd import daemon as daemon_mod  # noqa: E402
from teamupd import runtime as runtime_mod  # noqa: E402
from teamupd import scheduler as scheduler_mod  # noqa: E402
from teamupd import workers as workers_mod  # noqa: E402
from teamupd.store import StoreError, TeamUpStore  # noqa: E402
from trisession import headless_job  # noqa: E402


def _load_teamup_cli():
    spec = importlib.util.spec_from_file_location("teamup_cli_v050", ROOT / "scripts" / "teamup_cli.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestV050LegacyCleanupAndDocs(unittest.TestCase):
    def test_version_anchor(self) -> None:
        self.assertEqual(VERSION, "0.9.2")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V092-LOCAL")

    def test_legacy_r1_r10_artifacts_removed(self) -> None:
        removed = (
            "dist",
            "fixtures",
            "config",
            "mcp",
            "BUNDLE-MANIFEST.json",
            "CANDIDATE-METADATA.json",
            "CONTRACT.md",
            "RESULT.md",
            "window/kimi_vendor/FROZEN.json",
            "docs/CANDIDATE.sha256",
            "docs/K07-EVIDENCE.md",
            "docs/SEND-STANDARD.md",
            "tests/Prepare-HighApprovalWindow.ps1",
            "tests/_adversarial_artifact.bin",
            "tests/dsh_lifecycle.mjs",
        )
        for rel in removed:
            self.assertFalse((ROOT / rel).exists(), f"Legacy artifact should be removed: {rel}")

    def test_open_source_docs_refreshed(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        host_matrix = (ROOT / "HOST-MATRIX.md").read_text(encoding="utf-8")
        start_stop = (ROOT / "docs" / "START-STOP.md").read_text(encoding="utf-8")
        design = (ROOT / "docs" / "DESIGN.md").read_text(encoding="utf-8")
        security = (ROOT / "docs" / "SECURITY.md").read_text(encoding="utf-8")
        notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")

        self.assertIn(f"v{VERSION}", readme)
        self.assertIn("~/.teamup/hosts.json", readme)
        self.assertIn("TEAMUP_HOST_<ROLE>_EXE", readme)
        self.assertIn("supportedModels", readme)
        self.assertIn("modelArgs", readme)
        self.assertIn("effortArgs", readme)
        self.assertIn("projects create", readme)
        self.assertIn("project.project_id", readme)
        self.assertIn('"$PROJECT_ID"', readme)
        self.assertNotIn("dispatch --project proj-default", readme)
        self.assertIn("start_teamupd.sh", readme)
        self.assertNotIn("Run-Acceptance.ps1", readme)

        self.assertIn("CliAdapter", host_matrix)
        self.assertIn("DeclarativeCliAdapter", host_matrix)
        self.assertIn("{resume_session_id}", host_matrix)
        self.assertIn("TEAMUP_HOST_<ROLE>_EXE", host_matrix)
        self.assertIn("短期熔断", host_matrix)
        self.assertNotIn("合成仅端点注册", host_matrix)

        self.assertIn("start_teamupd.sh", start_stop)
        self.assertIn("stop_teamupd.sh", start_stop)
        self.assertIn("fcntl.flock", start_stop)
        self.assertIn("8 秒", start_stop)
        self.assertIn("0700", start_stop)
        self.assertNotIn("0755", start_stop)

        self.assertIn("reviewCommittee", design)
        self.assertIn("DeclarativeCliAdapter", design)
        self.assertIn("start_new_session=True", design)

        self.assertIn("v0.5.0", security)
        self.assertIn("exclusive_paths", security)
        self.assertNotIn("tri.cmd", security)

        self.assertIn("Python 3.11+", notices)
        self.assertNotIn("window/FROZEN.json", notices)


class TestV050PosixCrossPlatform(unittest.TestCase):
    def test_all_src_modules_import_cleanly_under_simulated_posix(self) -> None:
        """Guard against top-level Windows-only imports/ctypes.wintypes crashes on macOS/Linux."""
        probe = r"""
import ctypes, importlib, os, pathlib, shutil, sqlite3, subprocess, sys, tempfile, http.server
src = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(src))
mods = []
for pkg in ('teamupd', 'trisession'):
    for py in sorted((src / pkg).rglob('*.py')):
        if py.name == '__main__.py':
            continue
        rel = py.relative_to(src).with_suffix('')
        parts = list(rel.parts)
        if parts[-1] == '__init__':
            parts = parts[:-1]
        mods.append('.'.join(parts))
# Hide Windows-only modules/symbols and simulate os.name = 'posix'
sys.modules['msvcrt'] = None
sys.modules['winreg'] = None
sys.modules['ctypes.wintypes'] = None
os.environ['HOME'] = str(src)
os.environ['TEAMUP_DATA_ROOT'] = str(src / '.tmp-data')
class _SafeWinPath(pathlib.WindowsPath):
    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)
pathlib.Path = _SafeWinPath
os.name = 'posix'
for name in mods:
    importlib.import_module(name)
print(f'POSIX_IMPORT_SWEEP_OK count={len(mods)}')
"""
        res = subprocess.run(
            [sys.executable, "-B", "-c", probe, str(SRC)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"POSIX import sweep failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
        self.assertIn("POSIX_IMPORT_SWEEP_OK", res.stdout)

    def test_posix_scripts_have_lf_and_hardened_guards(self) -> None:
        for name in ("start_teamupd.sh", "stop_teamupd.sh"):
            script = ROOT / "scripts" / name
            self.assertTrue(script.is_file(), f"Missing {name}")
            raw = script.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{name} must use LF line endings")
            text = raw.decode("utf-8")
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
            self.assertIn("set -euo pipefail", text)
            self.assertIn("[[ $# -ge 2 ]]", text)
            self.assertIn("10#${PORT}", text)
            self.assertIn("ps -ww -p", text)
            self.assertIn("ss -ltnp", text)

        start_txt = (ROOT / "scripts" / "start_teamupd.sh").read_text(encoding="utf-8")
        stop_txt = (ROOT / "scripts" / "stop_teamupd.sh").read_text(encoding="utf-8")
        self.assertIn("probe_cli_ready", start_txt)
        self.assertIn("LOCK_DIR=", start_txt)
        self.assertIn("write_pid_atomic", start_txt)
        self.assertIn("cleanup_owned_pid_file", start_txt)
        self.assertIn("port_is_open", stop_txt)
        self.assertIn("kill -TERM", stop_txt)
        self.assertIn("kill -KILL", stop_txt)

    def test_stop_posix_process_group_signals_isolated_group_verifies_drain_and_protects_self(self) -> None:
        calls: list[tuple[int, int]] = []
        group_alive = {4321: True}

        class FakeProc:
            def __init__(self, pid: int, alive_until_kill: bool = True) -> None:
                self.pid = pid
                self._alive = True
                self._alive_until_kill = alive_until_kill
                self.terminated = False
                self.killed = False
                self.waited = False

            def poll(self):
                return None if self._alive else 0

            def terminate(self):
                self.terminated = True
                if not self._alive_until_kill:
                    self._alive = False

            def kill(self):
                self.killed = True
                self._alive = False

            def wait(self, timeout=None):
                self.waited = True
                self._alive = False
                return 0

        sigkill_num = getattr(signal, "SIGKILL", 9)

        def fake_killpg(pgid: int, sig: int) -> None:
            if sig == 0:
                if not group_alive.get(pgid, False):
                    raise ProcessLookupError()
                return
            calls.append((pgid, sig))
            if sig == sigkill_num:
                proc._alive = False
                group_alive[pgid] = False

        proc = FakeProc(4321, alive_until_kill=True)
        with (
            patch.object(headless_job.os, "getpgrp", return_value=1000, create=True),
            patch.object(headless_job.os, "killpg", side_effect=fake_killpg, create=True),
            patch.object(headless_job.time, "sleep", return_value=None),
        ):
            ticks = iter([0.0, 0.5, 3.0, 3.1, 3.2])
            with patch.object(headless_job.time, "monotonic", side_effect=lambda: next(ticks, 10.0)):
                headless_job._stop_posix_process_group(proc, 4321)
        self.assertEqual(calls, [(4321, signal.SIGTERM), (4321, sigkill_num)])
        self.assertTrue(proc.waited)

        # Already-gone group (ProcessLookupError on SIGTERM) must NOT fire redundant SIGKILL
        calls.clear()
        gone_proc = FakeProc(5555, alive_until_kill=False)
        gone_proc._alive = False
        group_alive[5555] = False
        with (
            patch.object(headless_job.os, "getpgrp", return_value=1000, create=True),
            patch.object(headless_job.os, "killpg", side_effect=fake_killpg, create=True),
        ):
            headless_job._stop_posix_process_group(gone_proc, 5555)
        self.assertEqual(calls, [])

        # Self-pgid guard: NEVER call os.killpg when pgid == own_pgid, and call terminate() first
        calls.clear()
        self_proc = FakeProc(1000, alive_until_kill=False)
        with (
            patch.object(headless_job.os, "getpgrp", return_value=1000, create=True),
            patch.object(headless_job.os, "killpg", side_effect=fake_killpg, create=True),
            patch.object(headless_job.time, "sleep", return_value=None),
        ):
            headless_job._stop_posix_process_group(self_proc, 1000)
        self.assertEqual(calls, [], "Must NEVER call os.killpg on own process group")
        self.assertTrue(self_proc.terminated)
        self.assertFalse(self_proc.killed)
        self.assertTrue(self_proc.waited)

    def test_run_headless_process_dispatches_to_posix_and_rejects_appcontainer(self) -> None:
        ws = PurePosixPath("/tmp/ws")
        exe = "/tmp/ws/fake_cli"
        with (
            patch.object(headless_job.os, "name", "posix"),
            patch.object(headless_job, "Path", PurePosixPath),
        ):
            with self.assertRaises(ValueError):
                headless_job.run_headless_process([exe], ws, timeout=5, appcontainer=object())

            expected = headless_job.HeadlessProcessResult("exited", 0, b"hi\n", b"")
            with patch.object(headless_job, "_run_headless_process_posix", return_value=expected) as mock_posix:
                res = headless_job.run_headless_process([exe], ws, timeout=5)
            self.assertEqual(res, expected)
            mock_posix.assert_called_once()

    def test_run_headless_process_posix_env_isolation_output_limit_exit_codes_and_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            exe = ws / "tool"

            # 1) OSError before launch wraps into JobLaunchUnstarted
            with patch.object(headless_job.subprocess, "Popen", side_effect=FileNotFoundError("no such file")):
                with self.assertRaises(headless_job.JobLaunchUnstarted):
                    headless_job._run_headless_process_posix([str(exe)], ws, timeout=5)

            # Helper fake process/selector
            class FakeStream:
                def __init__(self, fd: int) -> None:
                    self._fd = fd
                    self.closed = False

                def fileno(self) -> int:
                    return self._fd

                def close(self) -> None:
                    self.closed = True

            def run_mock(
                *,
                reads_map: dict[int, list[bytes]],
                polls: list[int | None],
                returncode: int = 0,
                env=None,
                output_limit: int = 64,
                timeout: float = 5.0,
                stall_timeout: float | None = None,
                ignore_stderr_activity: bool = False,
                cancelled=None,
                monotonic_seq: list[float] | None = None,
            ):
                created_kwargs: list[dict] = []
                streams_created: list[FakeStream] = []

                class FakePopen:
                    def __init__(self, *args, **kwargs) -> None:
                        created_kwargs.append(kwargs)
                        self.pid = 9001
                        self.stdout = FakeStream(101)
                        self.stderr = FakeStream(102)
                        streams_created.extend([self.stdout, self.stderr])
                        self.returncode = returncode
                        self._polls = list(polls)

                    def poll(self):
                        return self._polls.pop(0) if self._polls else returncode

                class FakeKey:
                    def __init__(self, fileobj, data):
                        self.fileobj = fileobj
                        self.data = data

                class FakeSelector:
                    def __init__(self) -> None:
                        self._map: dict[int, FakeKey] = {}

                    def register(self, fileobj, events, data):
                        self._map[fileobj.fileno()] = FakeKey(fileobj, data)

                    def unregister(self, fileobj):
                        self._map.pop(fileobj.fileno(), None)

                    def get_map(self):
                        return self._map

                    def select(self, timeout=None):
                        return [(k, 1) for k in list(self._map.values())]

                    def close(self):
                        self._map.clear()

                def fake_read(fd: int, n: int) -> bytes:
                    q = reads_map.get(fd, [])
                    return q.pop(0) if q else b""

                patches = [
                    patch.object(headless_job.subprocess, "Popen", FakePopen),
                    patch.object(headless_job.selectors, "DefaultSelector", FakeSelector),
                    patch.object(headless_job.os, "read", side_effect=fake_read),
                    patch.object(headless_job.os, "set_blocking", create=True),
                    patch.object(headless_job, "_stop_posix_process_group"),
                ]
                if monotonic_seq is not None:
                    it = iter(monotonic_seq)
                    last_val = monotonic_seq[-1]
                    patches.append(patch.object(headless_job.time, "monotonic", side_effect=lambda: next(it, last_val)))
                with patches[0], patches[1], patches[2], patches[3], patches[4]:
                    if len(patches) > 5:
                        with patches[5]:
                            res = headless_job._run_headless_process_posix(
                                [str(exe)],
                                ws,
                                timeout=timeout,
                                output_limit=output_limit,
                                env=env,
                                stall_timeout=stall_timeout,
                                ignore_stderr_activity=ignore_stderr_activity,
                                cancelled=cancelled,
                            )
                    else:
                        res = headless_job._run_headless_process_posix(
                            [str(exe)],
                            ws,
                            timeout=timeout,
                            output_limit=output_limit,
                            env=env,
                            stall_timeout=stall_timeout,
                            ignore_stderr_activity=ignore_stderr_activity,
                            cancelled=cancelled,
                        )
                self.assertTrue(all(s.closed for s in streams_created))
                return res, created_kwargs[0]

            # 2) Strict env replacement (MUST NOT leak parent PYTHONPATH) + multi-chunk exit drain
            with patch.dict(os.environ, {"PYTHONPATH": "/leaked/secret", "TEAMUP_LEAK_TEST": "1"}):
                res, kw = run_mock(
                    reads_map={101: [b"chunk1-", b"chunk2-", b"chunk3", b""], 102: [b"err", b""]},
                    polls=[0],  # exits immediately after first select, remaining chunks drained post-stop!
                    returncode=0,
                    env={"PATH": "/usr/bin"},
                )
            self.assertEqual(res.status, "exited")
            self.assertEqual(res.stdout, b"chunk1-chunk2-chunk3")
            self.assertEqual(res.stderr, b"err")
            self.assertTrue(kw.get("start_new_session"))
            self.assertEqual(kw.get("env"), {"PATH": "/usr/bin"})
            self.assertNotIn("PYTHONPATH", kw.get("env") or {})

            # 3) Output limit enforcement
            res_lim, _ = run_mock(
                reads_map={101: [b"0123456789abcdef"], 102: [b""]},
                polls=[None, 0],
                returncode=0,
                output_limit=8,
            )
            self.assertEqual(res_lim.status, "output_limit")
            self.assertEqual(res_lim.stdout, b"01234567")
            self.assertEqual(res_lim.exit_code, 1)  # non-exited status never reports 0

            # 4) Negative POSIX signal returncode normalized to 128 + abs(rc)
            res_sig, _ = run_mock(
                reads_map={101: [b""], 102: [b""]},
                polls=[None, -9],
                returncode=-9,
                timeout=1.0,
                monotonic_seq=[0.0, 0.0, 2.0],
            )
            self.assertEqual(res_sig.status, "timeout")
            self.assertEqual(res_sig.exit_code, 137)

            # 5) Stall with ignore_stderr_activity=True ignores noisy stderr
            res_stall, _ = run_mock(
                reads_map={101: [], 102: [b"noise\n", b"noise\n"]},
                polls=[None, None, None],
                returncode=-15,
                timeout=10.0,
                stall_timeout=1.0,
                ignore_stderr_activity=True,
                monotonic_seq=[0.0, 0.0, 0.4, 1.5],
            )
            self.assertEqual(res_stall.status, "stalled")
            self.assertEqual(res_stall.exit_code, 143)

            # 6) Cancelled before launch returns immediately
            res_can = headless_job._run_headless_process_posix([str(exe)], ws, timeout=5, cancelled=lambda: True)
            self.assertEqual((res_can.status, res_can.exit_code), ("cancelled", 1))

    def test_workspace_fs_fingerprint_skips_vendor_dirs_and_detects_same_size_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            nm = ws / "node_modules" / "pkg"
            nm.mkdir(parents=True)
            for i in range(25):
                (nm / f"f{i}.js").write_text("x", encoding="utf-8")
            src_file = ws / "app.py"
            src_file.write_text("aaaa", encoding="utf-8")
            fp1 = headless_job._workspace_fs_fingerprint(ws, max_entries=20)
            # Same-size edit with bumped mtime must change fingerprint even though node_modules has >20 files
            src_file.write_text("bbbb", encoding="utf-8")
            st = src_file.stat()
            os.utime(src_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            fp2 = headless_job._workspace_fs_fingerprint(ws, max_entries=20)
            self.assertNotEqual(fp1, fp2)

    def test_scheduler_terminate_pids_posix_guards_self_bool_nonleader_and_kills_grandchildren(self) -> None:
        killpg_calls: list[tuple[int, int]] = []
        kill_calls: list[tuple[int, int]] = []
        group_alive = {501: True}
        pid_alive = {502: True}
        sigkill_num = getattr(signal, "SIGKILL", 9)

        def fake_killpg(pgid: int, sig: int) -> None:
            if sig == 0:
                if not group_alive.get(pgid, False):
                    raise ProcessLookupError()
                return
            killpg_calls.append((pgid, sig))
            if sig == sigkill_num:
                group_alive[pgid] = False

        def fake_kill(pid: int, sig: int) -> None:
            kill_calls.append((pid, sig))
            if sig == sigkill_num:
                pid_alive[pid] = False

        def fake_getpgid(pid: int) -> int:
            # 501 is isolated leader (pgid==501); 502 is non-leader in unrelated group 777
            return 501 if pid == 501 else 777

        own_pid = os.getpid()
        # Isolate /proc so this unit test never depends on host Linux /proc state (P2-2)
        nonexistent_proc = ROOT / "__nonexistent_proc_for_test__"
        win_path = type(ROOT)

        def _no_proc_path(p, *rest):
            if str(p) == "/proc" or (isinstance(p, str) and p.startswith("/proc/")):
                return nonexistent_proc
            return win_path(p, *rest)

        with (
            patch.object(scheduler_mod.os, "name", "posix"),
            patch.object(scheduler_mod.os, "getpgrp", return_value=1000, create=True),
            patch.object(scheduler_mod.os, "getpgid", side_effect=fake_getpgid, create=True),
            patch.object(scheduler_mod.os, "killpg", side_effect=fake_killpg, create=True),
            patch.object(scheduler_mod.os, "kill", side_effect=fake_kill),
            patch.object(scheduler_mod, "Path", side_effect=_no_proc_path),
            patch.object(scheduler_mod, "_is_pid_alive", side_effect=lambda p: pid_alive.get(p, False)),
            patch.object(scheduler_mod.time, "sleep", return_value=None),
        ):
            ticks = iter([0.0, 0.5, 2.0, 2.5])
            with patch.object(scheduler_mod.time, "monotonic", side_effect=lambda: next(ticks, 5.0)):
                # Include True (bool), own_pid, leader 501 (with surviving grandchild), non-leader 502
                drained = scheduler_mod.terminate_pids([True, own_pid, 501, 502])

        self.assertTrue(drained)
        # 501 got SIGTERM then SIGKILL on pgid 501 (grandchild escalation)
        self.assertEqual(killpg_calls, [(501, signal.SIGTERM), (501, sigkill_num)])
        # Non-leader 502 got os.kill (never killpg(777)!); own_pid & True were completely ignored
        self.assertEqual(kill_calls, [(502, signal.SIGTERM), (502, sigkill_num)])

    def test_daemon_and_cli_session_dir_posix_shim_and_flock(self) -> None:
        cli_mod = _load_teamup_cli()
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            xdg = Path(td) / "xdg_state"
            xdg.mkdir()

            # macOS path parity (keep concrete Path class usable on Windows host)
            with (
                patch.object(daemon_mod.os, "name", "posix"),
                patch.object(daemon_mod.sys, "platform", "darwin"),
                patch.object(cli_mod.os, "name", "posix"),
                patch.object(cli_mod.sys, "platform", "darwin"),
                patch.object(daemon_mod, "Path", type(home)),
                patch.object(cli_mod, "Path", type(home)),
                patch.object(type(home), "home", return_value=home),
                patch.dict(os.environ, {"TEAMUP_SESSION_DIR": ""}, clear=False),
            ):
                d_dir = daemon_mod.cli_session_dir()
                c_dir = cli_mod._cli_session_dir()
                self.assertEqual(d_dir, home / "Library" / "Application Support" / "TeamUp")
                self.assertEqual(c_dir, d_dir)

            # Linux relative XDG_STATE_HOME falls back to ~/.local/state/teamup in both daemon & cli
            with (
                patch.object(daemon_mod.os, "name", "posix"),
                patch.object(daemon_mod.sys, "platform", "linux"),
                patch.object(cli_mod.os, "name", "posix"),
                patch.object(cli_mod.sys, "platform", "linux"),
                patch.object(daemon_mod, "Path", type(home)),
                patch.object(cli_mod, "Path", type(home)),
                patch.object(type(home), "home", return_value=home),
                patch.dict(os.environ, {"TEAMUP_SESSION_DIR": "", "XDG_STATE_HOME": ".relative_state"}, clear=False),
            ):
                self.assertEqual(daemon_mod.cli_session_dir(), home / ".local" / "state" / "teamup")
                self.assertEqual(cli_mod._cli_session_dir(), home / ".local" / "state" / "teamup")

            # Linux absolute XDG_STATE_HOME + POSIX atomic shim/session publish
            with (
                patch.object(daemon_mod.os, "name", "posix"),
                patch.object(daemon_mod.sys, "platform", "linux"),
                patch.object(cli_mod.os, "name", "posix"),
                patch.object(cli_mod.sys, "platform", "linux"),
                patch.object(daemon_mod, "Path", type(home)),
                patch.object(cli_mod, "Path", type(home)),
                patch.object(type(home), "home", return_value=home),
                patch.dict(os.environ, {"TEAMUP_SESSION_DIR": "", "XDG_STATE_HOME": str(xdg)}, clear=False),
            ):
                d_dir = daemon_mod.cli_session_dir()
                sess = daemon_mod._publish_cli_session_and_shim(
                    repo_root=ROOT,
                    port=8766,
                    cli_token="a" * 64,
                )
                self.assertTrue(sess.is_file())
                shim = d_dir / "teamup"
                self.assertTrue(shim.is_file())
                shim_bytes = shim.read_bytes()
                self.assertNotIn(b"\r\n", shim_bytes)
                self.assertTrue(shim_bytes.startswith(b"#!/bin/sh\n"))
                self.assertIn(b"teamup_cli.py", shim_bytes)
                sess_data = json.loads(sess.read_text(encoding="utf-8"))
                self.assertEqual(sess_data["deploymentId"], "TEAMUP-V092-LOCAL")

                # Single-read _reload_session captures pid/port/token cleanly
                wb = cli_mod.Workbench.__new__(cli_mod.Workbench)
                wb._reload_session()
                self.assertEqual(wb.port, 8766)
                self.assertEqual(wb.token, "a" * 64)
                self.assertEqual(wb.pid, os.getpid())

            # POSIX fcntl.flock single-instance lock: contention -> SystemExit, non-contention errno -> propagates
            lock_dir = Path(td) / "lockdata"
            lock_dir.mkdir()
            fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=MagicMock())
            with (
                patch.object(daemon_mod.os, "name", "posix"),
                patch.object(daemon_mod, "Path", type(lock_dir)),
                patch.object(daemon_mod, "fcntl", fake_fcntl, create=True),
            ):
                handle = daemon_mod._acquire_single_instance_mutex(lock_dir=lock_dir)
                self.assertIsNotNone(handle)
                fake_fcntl.flock.assert_called_once_with(handle, 6)
                daemon_mod._close_mutex(handle)

                fake_fcntl.flock.reset_mock()
                fake_fcntl.flock.side_effect = OSError(errno.EAGAIN, "locked")
                with self.assertRaises(SystemExit):
                    daemon_mod._acquire_single_instance_mutex(lock_dir=lock_dir)

                fake_fcntl.flock.reset_mock()
                fake_fcntl.flock.side_effect = OSError(errno.ENOLCK, "no locks")
                with self.assertRaises(OSError):
                    daemon_mod._acquire_single_instance_mutex(lock_dir=lock_dir)

            # P2-5: Non-regular lockfile must close fd ONCE (no double-close EBADF masking PermissionError)
            closed_fds: list[int] = []
            fake_st = types.SimpleNamespace(st_mode=stat.S_IFIFO | 0o600)
            with (
                patch.object(daemon_mod.os, "name", "posix"),
                patch.object(daemon_mod, "Path", type(lock_dir)),
                patch.object(daemon_mod, "fcntl", fake_fcntl, create=True),
                patch.object(daemon_mod.os, "open", return_value=77),
                patch.object(daemon_mod.os, "fstat", return_value=fake_st),
                patch.object(daemon_mod.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
            ):
                with self.assertRaises(OSError):
                    daemon_mod._acquire_single_instance_mutex(lock_dir=lock_dir)
            self.assertEqual(closed_fds, [77])

            # P2-6: Relative TEAMUP_SESSION_DIR falls back identically in daemon and CLI
            with (
                patch.object(daemon_mod.os, "name", "posix"),
                patch.object(daemon_mod.sys, "platform", "linux"),
                patch.object(cli_mod.os, "name", "posix"),
                patch.object(cli_mod.sys, "platform", "linux"),
                patch.object(daemon_mod, "Path", type(home)),
                patch.object(cli_mod, "Path", type(home)),
                patch.object(type(home), "home", return_value=home),
                patch.dict(os.environ, {"TEAMUP_SESSION_DIR": "relative_dir", "XDG_STATE_HOME": ""}, clear=False),
            ):
                d_rel = daemon_mod.cli_session_dir()
                c_rel = cli_mod._cli_session_dir()
                self.assertEqual(d_rel, home / ".local" / "state" / "teamup")
                self.assertEqual(c_rel, d_rel)

    def test_posix_emfile_selector_and_post_launch_cleanup(self) -> None:
        """P1-1: EMFILE before Popen never leaks child; post-Popen failure stops group and closes both pipes."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            exe = str(ws / "tool")

            # Case A: DefaultSelector fails with EMFILE -> Popen is never called
            popen_mock = MagicMock()
            with (
                patch.object(headless_job.selectors, "DefaultSelector", side_effect=OSError(errno.EMFILE, "too many files")),
                patch.object(headless_job.subprocess, "Popen", popen_mock),
            ):
                with self.assertRaises(headless_job.JobLaunchUnstarted):
                    headless_job._run_headless_process_posix([exe], ws, timeout=5)
            popen_mock.assert_not_called()

            # Case B: Failure after Popen (e.g. os.set_blocking) stops process group and closes both pipes + selector
            closed_streams: list[str] = []
            selector_closed: list[bool] = []

            class FakeStream:
                def __init__(self, name: str, fd: int) -> None:
                    self._name = name
                    self._fd = fd

                def fileno(self) -> int:
                    return self._fd

                def close(self) -> None:
                    closed_streams.append(self._name)

            class FakeProc:
                def __init__(self, *a, **kw) -> None:
                    self.pid = 7777
                    self.stdout = FakeStream("stdout", 201)
                    self.stderr = FakeStream("stderr", 202)
                    self.returncode = None

                def poll(self):
                    return None

            class FakeSel:
                def register(self, *a, **kw):
                    raise OSError(errno.ENOMEM, "register failed")

                def close(self):
                    selector_closed.append(True)

            stop_mock = MagicMock()
            with (
                patch.object(headless_job.selectors, "DefaultSelector", FakeSel),
                patch.object(headless_job.subprocess, "Popen", FakeProc),
                patch.object(headless_job.os, "set_blocking", create=True),
                patch.object(headless_job, "_stop_posix_process_group", stop_mock),
            ):
                with self.assertRaises(OSError):
                    headless_job._run_headless_process_posix([exe], ws, timeout=5)
            stop_mock.assert_called_once()
            self.assertEqual(sorted(closed_streams), ["stderr", "stdout"])
            self.assertEqual(selector_closed, [True])

    def test_posix_timeout_beats_late_exit_and_rotating_fs_scan_and_zombie_drain(self) -> None:
        """P2-1 (timeout vs late exit), P2-2 (rotating >max_entries scan), P2-3 (zombie-only group + no double stop)."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            exe = str(ws / "tool")

            class FakeStream:
                def __init__(self, fd: int) -> None:
                    self._fd = fd

                def fileno(self) -> int:
                    return self._fd

                def close(self) -> None:
                    pass

            class FakeProc:
                def __init__(self, *a, **kw) -> None:
                    self.pid = 8100
                    self.stdout = FakeStream(301)
                    self.stderr = FakeStream(302)
                    self.returncode = 0

                def poll(self):
                    return 0

            class FakeSel:
                def __init__(self) -> None:
                    self._m: dict[int, object] = {}

                def register(self, f, ev, data):
                    self._m[f.fileno()] = types.SimpleNamespace(fileobj=f, data=data)

                def unregister(self, f):
                    self._m.pop(f.fileno(), None)

                def get_map(self):
                    return self._m

                def select(self, timeout=None):
                    return []

                def close(self):
                    self._m.clear()

            # P2-1: timeout=10, command exits 0 at t=14 -> MUST report timeout (non-zero), NOT exited/0
            ticks = iter([0.0, 0.0, 14.0, 14.0, 14.0, 14.0])
            with (
                patch.object(headless_job.selectors, "DefaultSelector", FakeSel),
                patch.object(headless_job.subprocess, "Popen", FakeProc),
                patch.object(headless_job.os, "set_blocking", create=True),
                patch.object(headless_job, "_stop_posix_process_group"),
                patch.object(headless_job.time, "monotonic", side_effect=lambda: next(ticks, 14.0)),
            ):
                res = headless_job._run_headless_process_posix([exe], ws, timeout=10.0)
            self.assertEqual(res.status, "timeout")
            self.assertNotEqual(res.exit_code, 0)

            # P2-2: Rotating scan cursor detects edits beyond chunk_entries (e.g. 120 files with chunk_entries=64)
            for i in range(120):
                (ws / f"file_{i:03d}.py").write_text(f"v1_{i}", encoding="utf-8")
            cursor = headless_job._WorkspaceScanCursor(ws, chunk_entries=64, max_scan_sec=1.0)
            # Exhaust initial baseline across chunks
            for _ in range(5):
                cursor.step()
            target = ws / "file_119.py"
            target.write_text("v2_modified_119", encoding="utf-8")
            st = target.stat()
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            detected = False
            for _ in range(5):
                if cursor.step():
                    detected = True
                    break
            self.assertTrue(detected, "Rotating scan cursor must detect edits past chunk_entries")

            # P2-1 (R2): verify_before_stall continues from current cursor (no reset to 0) and distinguishes timeout vs full pass
            target2 = ws / "file_118.py"
            target2.write_text("v2_modified_118", encoding="utf-8")
            st2 = target2.stat()
            os.utime(target2, ns=(st2.st_atime_ns, st2.st_mtime_ns + 5_000_000_000))
            changed_sw, done_sw = cursor.verify_before_stall(deadline=time.monotonic() + 5.0)
            self.assertTrue(changed_sw)
            # When deadline expires before pass finishes, verify_before_stall returns (False, False) (never false stall!)
            cursor2 = headless_job._WorkspaceScanCursor(ws, chunk_entries=64, max_scan_sec=0.05)
            changed_exp, done_exp = cursor2.verify_before_stall(deadline=time.monotonic() - 1.0)
            self.assertEqual((changed_exp, done_exp), (False, False))

            # P2-3a + P1-4: Linux /proc with ONLY zombie ('Z') members in pgid (and 100% readable /proc) reports 'gone'
            fake_proc_root = ws / "fake_proc"
            (fake_proc_root / "6100").mkdir(parents=True)
            (fake_proc_root / "6100" / "stat").write_text("6100 (worker) Z 1 6100 6100 0 -1\n", encoding="ascii")
            orig_path_cls = headless_job.Path

            def _fake_path(p, *rest):
                if str(p) == "/proc":
                    return fake_proc_root
                return orig_path_cls(p, *rest)

            with (
                patch.object(headless_job.os, "killpg", return_value=None, create=True),
                patch.object(headless_job, "Path", side_effect=_fake_path),
            ):
                self.assertEqual(headless_job._posix_group_active_state(6100), "gone")

            # P1-4: Partial /proc (PID 1 readable, target 6200 stat unreadable, killpg(6200,0) succeeds) MUST return 'unknown' (NEVER 'gone'!)
            partial_proc = ws / "partial_proc"
            (partial_proc / "1").mkdir(parents=True)
            (partial_proc / "1" / "stat").write_text("1 (init) S 0 1 1 0 -1\n", encoding="ascii")
            (partial_proc / "6200").mkdir(parents=True)
            # Create 'stat' as a directory so Path(entry.path, "stat").read_text() raises OSError (unreadable)
            (partial_proc / "6200" / "stat").mkdir()

            def _fake_partial_path(p, *rest):
                if str(p) == "/proc":
                    return partial_proc
                return orig_path_cls(p, *rest)

            with (
                patch.object(headless_job.os, "killpg", return_value=None, create=True),
                patch.object(headless_job, "Path", side_effect=_fake_partial_path),
            ):
                self.assertEqual(headless_job._posix_group_active_state(6200), "unknown")

            # P2-3b: If _stop_posix_process_group raises JobDrainUnverified, finally must NOT call it a second time
            drain_calls = 0

            def _fail_drain(*a, **kw):
                nonlocal drain_calls
                drain_calls += 1
                raise headless_job.JobDrainUnverified("stuck")

            ticks2 = iter([0.0, 0.0, 0.5, 0.5])
            with (
                patch.object(headless_job.selectors, "DefaultSelector", FakeSel),
                patch.object(headless_job.subprocess, "Popen", FakeProc),
                patch.object(headless_job.os, "set_blocking", create=True),
                patch.object(headless_job, "_stop_posix_process_group", side_effect=_fail_drain),
                patch.object(headless_job.time, "monotonic", side_effect=lambda: next(ticks2, 0.5)),
            ):
                with self.assertRaises(headless_job.JobDrainUnverified):
                    headless_job._run_headless_process_posix([exe], ws, timeout=10.0)
            self.assertEqual(drain_calls, 1)

    def test_orphan_recovery_dead_leader_live_grandchild_and_unverified_pid_reuse(self) -> None:
        """P1-2: Drain & verify surviving grandchild when leader is dead/zombie; hold non-retryable on unverified PID reuse."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt_a = root / "wt_a"
            wt_b = root / "wt_b"
            wt_a.mkdir()
            wt_b.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            proj = store.create_project(name="p", workspace_path=str(root), project_id="proj-orphan")
            run = store.create_run(
                project_id="proj-orphan",
                title="orphan-test",
                scope="test",
                lead_role="codex",
                base_commit="HEAD",
                cards=[
                    {"cardId": "C1", "title": "owned-grandchild", "paths": ["a.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C2", "title": "unverified-reuse", "paths": ["b.py"], "eligibleRoles": ["kimicode"]},
                ],
                approval_mode="auto",
            )
            d1 = store.claim_next_dispatch(
                available_roles={"opencode"},
                incarnation_id="old-inc",
            )
            assert d1 is not None
            tok_1 = "tok-gen-1-abc"
            store.mark_dispatch_runtime(
                d1["dispatchId"],
                worktree_path=str(wt_a),
                pid=7001,
                pgid=7001,
                proc_meta={"state": "running", "pid": 7001, "pgid": 7001, "sid": 7001, "runToken": tok_1, "workspace": str(wt_a)},
            )
            d2 = store.claim_next_dispatch(
                available_roles={"kimicode"},
                incarnation_id="old-inc",
            )
            assert d2 is not None
            store.mark_dispatch_runtime(
                d2["dispatchId"],
                worktree_path=str(wt_b),
                pid=8001,
                pgid=8001,
                proc_meta={"state": "running", "pid": 8001, "pgid": 8001, "sid": 8001, "runToken": "tok-gen-2-xyz", "workspace": str(wt_b)},
            )

            # Build fake /proc:
            # - For d1 (7001): leader 7001 is Z (zombie), grandchild 7002 is S in pgrp=7001, sid=7001 WITH matching TEAMUP_RUN_TOKEN -> owned_active!
            # - For d2 (8001): unrelated new session 8001 reusing SAME numeric pgid=8001, sid=8001 in another workspace (NO token) -> unverified_active!
            fake_proc = root / "fake_proc"
            (fake_proc / "7001").mkdir(parents=True)
            (fake_proc / "7001" / "stat").write_text("7001 (leader) Z 1 7001 7001 0 -1\n", encoding="ascii")
            (fake_proc / "7002").mkdir(parents=True)
            (fake_proc / "7002" / "stat").write_text("7002 (grandchild) S 1 7001 7001 0 -1\n", encoding="ascii")
            (fake_proc / "7002" / "environ").write_bytes(f"PATH=/usr/bin\x00TEAMUP_RUN_TOKEN={tok_1}\x00".encode("utf-8"))
            (fake_proc / "8001").mkdir(parents=True)
            (fake_proc / "8001" / "stat").write_text("8001 (recycled_sess) S 1 8001 8001 0 -1\n", encoding="ascii")
            (fake_proc / "8001" / "environ").write_bytes(b"PATH=/usr/bin\x00HOME=/tmp/other\x00")

            win_path_cls = type(root)

            def _fake_sched_path(p, *rest):
                if str(p) == "/proc":
                    return fake_proc
                if isinstance(p, str) and p.startswith("/proc/"):
                    return fake_proc / p[len("/proc/"):]
                return win_path_cls(p, *rest)

            killpg_calls: list[tuple[int, int]] = []
            sigkill_num = getattr(signal, "SIGKILL", 9)

            def _fake_killpg(pgid: int, sig: int) -> None:
                if sig == 0:
                    if pgid == 7001 and not (fake_proc / "7002").exists():
                        raise ProcessLookupError()
                    return
                killpg_calls.append((pgid, sig))
                if pgid == 7001 and sig == sigkill_num:
                    shutil.rmtree(fake_proc / "7002", ignore_errors=True)

            with (
                patch.object(scheduler_mod.os, "name", "posix"),
                patch.object(scheduler_mod.os, "getpgrp", return_value=1000, create=True),
                patch.object(scheduler_mod.os, "killpg", side_effect=_fake_killpg, create=True),
                patch.object(scheduler_mod, "Path", side_effect=_fake_sched_path),
                patch.object(scheduler_mod.time, "sleep", return_value=None),
            ):
                ticks = iter([0.0, 0.5, 2.0, 2.1, 2.2, 5.0])
                with patch.object(scheduler_mod.time, "monotonic", side_effect=lambda: next(ticks, 10.0)):
                    rec, killed = store.recover_orphaned_dispatches(
                        drain_orphan=scheduler_mod.drain_orphaned_dispatch_process,
                        current_incarnation_id="new-inc",
                    )

            self.assertEqual(rec, 2)
            # Group 7001 (owned surviving grandchild) was killed & verified drained; 8001 (recycled) was NEVER signaled!
            self.assertEqual(killed, [7001])
            self.assertEqual(killpg_calls, [(7001, signal.SIGTERM), (7001, sigkill_num)])

            detail = store.get_run_detail(run["taskRef"])
            by_card = {c["cardId"]: c for c in detail["cards"]}
            # C1 drained cleanly -> interrupted & re-queued for retry
            self.assertEqual(by_card["C1"]["status"], "queued")
            # C2 unverified recycled PID -> held non-retryable (blocked_non_retryable)
            self.assertEqual(by_card["C2"]["status"], "blocked_non_retryable")
            self.assertEqual(by_card["C2"]["reasonCode"], "orphan_process_drain_unverified")

    def test_probe_cli_ready_data_dir_matching_and_posix_scripts_behavior(self) -> None:
        """P1-3, P2-4, P2-5: data-dir canonical matching, /opt/bin/Python & pypy3 recognition, fail-closed stop, stale empty lock."""
        cli_mod = _load_teamup_cli()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dir_a = root / "dirA"
            dir_b = root / "dirB"
            dir_a.mkdir()
            dir_b.mkdir()
            sess_dir = root / "sess"
            sess_dir.mkdir()
            with patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(sess_dir)}, clear=False):
                daemon_mod._publish_cli_session_and_shim(
                    repo_root=ROOT,
                    port=8766,
                    cli_token="b" * 64,
                    data_root=dir_a,
                )
                with patch.object(cli_mod.Workbench, "_prove_connection", return_value=None):
                    # Positive: same canonical data dir (with trailing '/.') -> ready
                    self.assertEqual(
                        cli_mod.probe_cli_ready(os.getpid(), 8766, 0.5, expected_data_dir=str(dir_a / ".")),
                        "ready",
                    )
                    # Negative: different data dir B -> data_dir_mismatch (never ready!)
                    self.assertEqual(
                        cli_mod.probe_cli_ready(os.getpid(), 8766, 0.5, expected_data_dir=str(dir_b)),
                        "data_dir_mismatch",
                    )

            # Always compile-check embedded Python heredoc blocks in BOTH POSIX scripts (even without bash)
            start_src = (ROOT / "scripts" / "start_teamupd.sh").read_text(encoding="utf-8")
            stop_src = (ROOT / "scripts" / "stop_teamupd.sh").read_text(encoding="utf-8")
            for sname, ssrc in (("start_teamupd.sh", start_src), ("stop_teamupd.sh", stop_src)):
                py_blocks = re.findall(r"<<'PYEOF'\n(.*?)\nPYEOF", ssrc, flags=re.DOTALL)
                self.assertGreaterEqual(len(py_blocks), 1, f"{sname} missing PYEOF Python block")
                for idx, blk in enumerate(py_blocks):
                    compile(blk, f"{sname}:PYEOF#{idx}", "exec")

            # Locate bash reliably (on Windows, prefer Git Bash over a broken System32 WSL stub) — NEVER skip silently!
            bash_candidates: list[str] = []
            if os.name == "nt":
                for cand in (
                    r"C:\Program Files\Git\bin\bash.exe",
                    r"C:\Program Files\Git\usr\bin\bash.exe",
                    r"C:\Program Files (x86)\Git\bin\bash.exe",
                ):
                    if Path(cand).is_file():
                        bash_candidates.append(cand)
            which_bash = shutil.which("bash")
            if which_bash and which_bash not in bash_candidates:
                bash_candidates.append(which_bash)
            bash_exe: str | None = None
            for cand in bash_candidates:
                try:
                    probe = subprocess.run(
                        [cand, "-c", "true"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    if probe.returncode == 0:
                        bash_exe = cand
                        break
                except OSError:
                    continue
            if not bash_exe:
                self.skipTest("working bash executable not found on PATH or standard Git Bash paths")

            for name in ("start_teamupd.sh", "stop_teamupd.sh"):
                syn = subprocess.run(
                    [bash_exe, "-n", str(ROOT / "scripts" / name)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(syn.returncode, 0, f"bash -n failed for {name}: {syn.stderr}")

            # Extract pure function definitions from both scripts and test interpreter + A/B data-dir + spaces + apostrophe + stale lock
            dir_a_posix = dir_a.as_posix()
            dir_b_posix = dir_b.as_posix()
            py_posix = Path(sys.executable).as_posix()
            start_funcs = start_src.split("# Serialize concurrent start invocations")[0].split('ERR_LOG="${DATA_DIR_CANON}/logs/teamupd.stderr.log"')[1]
            stop_funcs = stop_src.split('if [[ -f "${PID_FILE}"')[0].split('TARGET_PID=""')[1]
            stale_lock = root / "stale_lock"
            stale_lock.mkdir()
            old_ts = time.time() - 5.0
            os.utime(stale_lock, (old_ts, old_ts))
            fresh_lock = root / "fresh_lock"
            fresh_lock.mkdir()

            # Spaced --data-dir, prefix trap, Linux NULARGV shlex.join apostrophe path,
            # and macOS flattened ps text with paired apostrophes / double quotes (P2-2 R5).
            dir_sp_full = root / "Team Up"
            dir_sp_prefix = root / "Team"
            dir_quote = root / "John's Projects"
            dir_two_quotes = root / "John's" / "Team's"
            dir_sp_full.mkdir()
            dir_sp_prefix.mkdir()
            dir_quote.mkdir()
            dir_two_quotes.mkdir(parents=True)
            dir_sp_full_posix = dir_sp_full.as_posix()
            dir_sp_prefix_posix = dir_sp_prefix.as_posix()
            dir_quote_posix = dir_quote.as_posix()
            dir_two_quotes_posix = dir_two_quotes.as_posix()
            # Virtual POSIX path containing literal double quotes + spaces (not creatable on NTFS, canonicalizable by realpath)
            dir_dquote_posix = "/Users/me/Team\" A\"/Reports"
            dir_dquote_other_posix = "/Users/me/Team\" A\"/Other"
            linux_shlex_quote_cmd = "NULARGV:" + shlex.join(
                ["/opt/bin/my-python", "-B", "-m", "teamupd", "--data-dir", dir_quote_posix, "--port", "8766"]
            )

            bash_test = f"""
set -euo pipefail
PYTHON_EXE={shlex.quote(py_posix)}
PORT="8766"
DATA_DIR_EXPLICIT="1"
DEFAULT_DATA_DIR_CANON={shlex.quote(dir_a_posix)}
DATA_DIR_CANON={shlex.quote(dir_a_posix)}
kill() {{ return 0; }}
{start_funcs}
# Positive: same canonical dir with /opt/bin/Python, pypy3, and custom my-python
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/bin/Python -B -m teamupd --data-dir {dir_a_posix}/. --port 8766")}; }}
is_teamupd_pid 12345
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/usr/local/bin/pypy3 -B -m teamupd --data-dir {dir_a_posix} --port 8766")}; }}
is_teamupd_pid 12345
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/bin/my-python -B -m teamupd --data-dir {dir_a_posix} --port 8766")}; }}
is_teamupd_pid 12345
# Negative: A running on 8766, requesting B -> is_teamupd_pid MUST fail, is_any_teamupd_pid succeeds
DATA_DIR_CANON={shlex.quote(dir_b_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/bin/Python -B -m teamupd --data-dir {dir_a_posix} --port 8766")}; }}
! is_teamupd_pid 12345
is_any_teamupd_pid 12345
# P1-5: Flattened macOS ps with spaces in --data-dir and interpreter path
DATA_DIR_CANON={shlex.quote(dir_sp_full_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_sp_full_posix} --port 8766")}; }}
is_teamupd_pid 12345
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/Applications/My Python/bin/python3 -B -m teamupd --data-dir {dir_sp_full_posix} --port 8766")}; }}
is_teamupd_pid 12345
# Prefix directory 'Team' MUST NOT match 'Team Up'!
DATA_DIR_CANON={shlex.quote(dir_sp_prefix_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_sp_full_posix} --port 8766")}; }}
! is_teamupd_pid 12345
# P2-2: Linux NULARGV shlex.join path with apostrophe (John's Projects) + custom my-python
DATA_DIR_CANON={shlex.quote(dir_quote_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(linux_shlex_quote_cmd)}; }}
is_teamupd_pid 12345
# P2-2 (R5): macOS flattened ps text with paired apostrophes (John's/Team's) and double quotes (Team" A"/Reports)
DATA_DIR_CANON={shlex.quote(dir_two_quotes_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_two_quotes_posix} --port 8766")}; }}
is_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_quote_posix)}
! is_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_dquote_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_dquote_posix} --port 8766")}; }}
is_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_dquote_other_posix)}
! is_teamupd_pid 12345
# P2-5: stale empty lock older than 2s -> recoverable (0); fresh lock -> not stale (1)
is_stale_empty_lock {shlex.quote(stale_lock.as_posix())}
! is_stale_empty_lock {shlex.quote(fresh_lock.as_posix())}
# Now test stop_teamupd.sh matcher
DATA_DIR_CANON={shlex.quote(dir_a_posix)}
{stop_funcs}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/bin/Python -B -m teamupd --data-dir {dir_a_posix}/. --port 8766")}; }}
is_matching_teamupd_pid 12345
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/usr/bin/pypy3 -B -m teamupd --data-dir {dir_a_posix} --port 8766")}; }}
is_matching_teamupd_pid 12345
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/bin/my-python -B -m teamupd --data-dir {dir_a_posix} --port 8766")}; }}
is_matching_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_b_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/bin/Python -B -m teamupd --data-dir {dir_a_posix} --port 8766")}; }}
! is_matching_teamupd_pid 12345
# P1-5 on stop_teamupd.sh: full spaced path matches; prefix 'Team' MUST NOT match (never mis-stop A!)
DATA_DIR_CANON={shlex.quote(dir_sp_full_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_sp_full_posix} --port 8766")}; }}
is_matching_teamupd_pid 12345
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/Applications/My Python/bin/python3 -B -m teamupd --data-dir {dir_sp_full_posix} --port 8766")}; }}
is_matching_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_sp_prefix_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_sp_full_posix} --port 8766")}; }}
! is_matching_teamupd_pid 12345
# P2-2 on stop_teamupd.sh: Linux NULARGV shlex.join path with apostrophe + custom my-python
DATA_DIR_CANON={shlex.quote(dir_quote_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(linux_shlex_quote_cmd)}; }}
is_matching_teamupd_pid 12345
# P2-2 (R5) on stop_teamupd.sh: macOS flattened ps text with paired apostrophes and double quotes
DATA_DIR_CANON={shlex.quote(dir_two_quotes_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_two_quotes_posix} --port 8766")}; }}
is_matching_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_quote_posix)}
! is_matching_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_dquote_posix)}
get_cmdline() {{ printf '%s\\n' {shlex.quote(f"/opt/python3 -B -m teamupd --data-dir {dir_dquote_posix} --port 8766")}; }}
is_matching_teamupd_pid 12345
DATA_DIR_CANON={shlex.quote(dir_dquote_other_posix)}
! is_matching_teamupd_pid 12345
echo "BASH_FUNCS_OK"
"""
            bash_env = {**os.environ, "MSYS_NO_PATHCONV": "1", "MSYS2_ARG_CONV_EXCL": "*"}
            bash_script_path = root / "run_bash_checks.sh"
            bash_script_path.write_bytes(bash_test.replace("\r\n", "\n").encode("utf-8"))
            bres = subprocess.run(
                [bash_exe, str(bash_script_path)],
                capture_output=True,
                text=True,
                env=bash_env,
                timeout=30,
                check=False,
            )
            self.assertEqual(bres.returncode, 0, f"Bash function test failed:\nOUT:{bres.stdout}\nERR:{bres.stderr}")
            self.assertIn("BASH_FUNCS_OK", bres.stdout)

            # Upfront rejection of unsupported --python name in start_teamupd.sh (unified start/stop contract)
            bad_py_res = subprocess.run(
                [bash_exe, str(ROOT / "scripts" / "start_teamupd.sh"), "--python", bash_exe, "--data-dir", dir_b_posix, "--port", "8766"],
                capture_output=True,
                text=True,
                env=bash_env,
                timeout=15,
                check=False,
            )
            self.assertEqual(bad_py_res.returncode, 2, f"Expected exit 2 for unsupported --python, got {bad_py_res.returncode}: {bad_py_res.stderr}")

            # End-to-end stop_teamupd.sh fail-closed test: open loopback listener -> stop --data-dir B MUST preserve PID & exit 1
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            bound_port = srv.getsockname()[1]
            try:
                pid_file_b = dir_b / f"teamupd-{bound_port}.pid"
                pid_file_b.write_text("999999\n", encoding="ascii")
                stop_res = subprocess.run(
                    [bash_exe, str(ROOT / "scripts" / "stop_teamupd.sh"), "--data-dir", dir_b_posix, "--port", str(bound_port)],
                    capture_output=True,
                    text=True,
                    env=bash_env,
                    timeout=20,
                    check=False,
                )
                self.assertNotEqual(stop_res.returncode, 0, "stop_teamupd.sh must exit non-zero when port is still open")
                self.assertTrue(pid_file_b.is_file(), "stop_teamupd.sh must preserve PID file when unable to verify/stop listener")
            finally:
                srv.close()

    def test_verify_subprocess_tracking_normal_and_salvage_and_atomic_registration_retry(self) -> None:
        """P1-1 & P1-2: Track verification subprocess groups (normal + salvage), retry failed atomic registration, fail-closed on launching/mixed state."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            wt.mkdir()
            handle = runtime_mod.WorktreeHandle(
                repo_path=root,
                worktree_dir=wt,
                branch_name="teamup/test",
                base_commit="HEAD",
            )
            rt = runtime_mod.LocalWorktreeRuntime()
            recorded_verify_metas: list[dict] = []

            def _fake_verify_run(argv, cwd, *, env=None, on_progress=None, **kw):
                self.assertIn("TEAMUP_RUN_TOKEN", env or {})
                tok = env["TEAMUP_RUN_TOKEN"]
                if on_progress:
                    # Simulate transient failure on first registration tick -> MUST retry on tick 2!
                    on_progress({"pid": 8001, "pgid": 8001, "runToken": tok})
                    on_progress({"pid": 8001, "pgid": 8001, "runToken": tok})
                return headless_job.HeadlessProcessResult("exited", 0, b"ok\n", b"")

            fail_once = {"flag": True}

            def _on_verify_meta(meta: dict) -> None:
                if meta.get("state") == "running" and fail_once["flag"]:
                    fail_once["flag"] = False
                    raise RuntimeError("sqlite busy")
                recorded_verify_metas.append(dict(meta))

            with (
                patch.object(rt, "_resolve_command", return_value=[sys.executable, "-c", "print('ok')"]),
                patch.object(runtime_mod, "run_headless_process", side_effect=_fake_verify_run),
            ):
                vres = rt.run_verification(handle, ["python -c ok"], [], on_proc_meta=_on_verify_meta)
            self.assertTrue(vres.ok)
            states = [m.get("state") for m in recorded_verify_metas]
            self.assertEqual(states, ["launching", "running", "drained"])
            self.assertEqual(recorded_verify_metas[1]["pgid"], 8001)
            self.assertEqual(recorded_verify_metas[1]["phase"], "verify")
            self.assertTrue(recorded_verify_metas[1]["runToken"])

            # P1-2: workers.py retries atomic on_proc_meta on failure and records launching -> running -> drained
            worker_metas: list[dict] = []
            w_fail_once = {"flag": True}

            def _on_worker_meta(meta: dict) -> None:
                if meta.get("state") == "running" and w_fail_once["flag"]:
                    w_fail_once["flag"] = False
                    raise RuntimeError("db locked")
                worker_metas.append(dict(meta))

            def _fake_worker_run(argv, workspace, *, env=None, on_progress=None, **kw):
                self.assertIn("TEAMUP_RUN_TOKEN", env or {})
                tok = env["TEAMUP_RUN_TOKEN"]
                if on_progress:
                    on_progress({"pid": 9101, "pgid": 9101, "runToken": tok})
                    on_progress({"pid": 9101, "pgid": 9101, "runToken": tok})
                return headless_job.HeadlessProcessResult("exited", 0, b'{"type":"result","result":"done"}\n', b"")

            cli = workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")
            with patch.object(workers_mod, "run_headless_process", side_effect=_fake_worker_run):
                workers_mod.run_worker_cli(
                    cli,
                    workspace=wt,
                    prompt="hi",
                    timeout_seconds=60,
                    on_proc_meta=_on_worker_meta,
                )
            self.assertEqual([m.get("state") for m in worker_metas], ["launching", "running", "drained"])
            self.assertEqual(worker_metas[1]["pid"], 9101)
            self.assertEqual(worker_metas[1]["pgid"], 9101)

            # Verify scheduler._execute_dispatch wires on_proc_meta into BOTH salvage & normal verification paths
            sched_src = (SRC / "teamupd" / "scheduler.py").read_text(encoding="utf-8")
            self.assertIn("salvage_verify = _run_verify_tracked()", sched_src)
            self.assertIn("verify_res = _run_verify_tracked()", sched_src)

            # P1-2 fail-closed recovery: 'launching' (unregistered PID) & mixed (pid != pgid) hold non-retryable; 'drained' is safe
            self.assertEqual(
                scheduler_mod.drain_orphaned_dispatch_process({"pid": None, "pgid": None, "procMeta": {"state": "launching"}}),
                (False, []),
            )
            self.assertEqual(
                scheduler_mod.drain_orphaned_dispatch_process({"pid": None, "pgid": None, "procMeta": {"state": "drained"}}),
                (True, []),
            )
            with patch.object(scheduler_mod.os, "name", "posix"):
                self.assertEqual(
                    scheduler_mod.drain_orphaned_dispatch_process({"pid": 8001, "pgid": 7001, "procMeta": {"state": "running"}}),
                    (False, []),
                )

            # P1-1 restart during verification: worker 7001 exited, verify group 8001 still active -> recovery holds card (cannot be re-claimed!)
            store = TeamUpStore(root / "verify_restart.sqlite3")
            store.create_project(name="vr", workspace_path=str(root), project_id="proj-vr")
            run = store.create_run(
                project_id="proj-vr",
                title="verify-restart",
                scope="s",
                lead_role="codex",
                base_commit="HEAD",
                cards=[{"cardId": "V1", "title": "v", "paths": ["a.py"], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            d = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            assert d is not None
            # Worker 7001 finished and transitioned to verifying with verify group 8001 recorded
            store.mark_dispatch_runtime(
                d["dispatchId"],
                worktree_path=str(wt),
                pid=8001,
                pgid=8001,
                proc_meta={"state": "running", "pid": 8001, "pgid": 8001, "sid": 8001, "runToken": "vtok-8001", "phase": "verify", "workspace": str(wt)},
                status="verifying",
            )
            with patch.object(scheduler_mod, "drain_orphaned_dispatch_process", return_value=(False, [])):
                store.recover_orphaned_dispatches(
                    drain_orphan=scheduler_mod.drain_orphaned_dispatch_process,
                    current_incarnation_id="inc-2",
                )
            # Card V1 MUST NOT be re-claimable while verify group 8001 drain is unverified!
            self.assertIsNone(store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-2"))
            detail = store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["reasonCode"], "orphan_process_drain_unverified")

    def test_posix_group_inspect_non_linux_ps_and_partial_proc_fail_closed(self) -> None:
        """P1-3 & P1-4: Non-Linux ps mismatch/non-zero/TimeoutExpired fail closed; partial /proc never reports gone."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            no_proc = root / "no_proc_dir"
            win_path = type(root)

            def _no_proc(p, *rest):
                if str(p) == "/proc" or (isinstance(p, str) and p.startswith("/proc/")):
                    return no_proc
                return win_path(p, *rest)

            with (
                patch.object(scheduler_mod.os, "killpg", return_value=None, create=True),
                patch.object(scheduler_mod, "Path", side_effect=_no_proc),
            ):
                # 1) ps returns mismatched numeric session (9999 != 8001) -> unverified_active
                ps_mismatch = types.SimpleNamespace(returncode=0, stdout="8001 8001 9999 S\n")
                with patch.object(scheduler_mod.subprocess, "run", return_value=ps_mismatch):
                    self.assertEqual(
                        scheduler_mod._posix_group_inspect(8001, expected_sid=8001, expected_token="tok-ok"),
                        "unverified_active",
                    )

                # 2) ps exits non-zero (1) -> unverified_active
                ps_fail = types.SimpleNamespace(returncode=1, stdout="")
                with patch.object(scheduler_mod.subprocess, "run", return_value=ps_fail):
                    self.assertEqual(
                        scheduler_mod._posix_group_inspect(8001, expected_sid=8001, expected_token="tok-ok"),
                        "unverified_active",
                    )

                # 3) ps raises TimeoutExpired -> caught, returns unverified_active (never crashes recovery)
                with patch.object(scheduler_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(["ps"], 5)):
                    self.assertEqual(
                        scheduler_mod._posix_group_inspect(8001, expected_sid=8001, expected_token="tok-ok"),
                        "unverified_active",
                    )

                # 4) Positive non-Linux: ps lists live grandchild in pgid 8001 + ps eww proves TEAMUP_RUN_TOKEN -> owned_active
                ps_calls = [
                    types.SimpleNamespace(returncode=0, stdout="8002 8001 8001 S\n"),
                    types.SimpleNamespace(returncode=0, stdout="8002 python3 TEAMUP_RUN_TOKEN=tok-ok PATH=/usr/bin\n"),
                ]
                with patch.object(scheduler_mod.subprocess, "run", side_effect=ps_calls):
                    self.assertEqual(
                        scheduler_mod._posix_group_inspect(8001, expected_sid=8001, expected_token="tok-ok"),
                        "owned_active",
                    )

            # P1-4 in scheduler._posix_group_inspect: PID 1 readable, target 6200 unreadable stat, killpg succeeds -> unverified_active (NEVER gone!)
            partial_proc = root / "partial_proc"
            (partial_proc / "1").mkdir(parents=True)
            (partial_proc / "1" / "stat").write_text("1 (init) S 0 1 1 0 -1\n", encoding="ascii")
            (partial_proc / "6200").mkdir(parents=True)
            (partial_proc / "6200" / "stat").mkdir()

            def _partial_proc_path(p, *rest):
                if str(p) == "/proc":
                    return partial_proc
                return win_path(p, *rest)

            with (
                patch.object(scheduler_mod.os, "killpg", return_value=None, create=True),
                patch.object(scheduler_mod, "Path", side_effect=_partial_proc_path),
            ):
                self.assertEqual(
                    scheduler_mod._posix_group_inspect(6200, expected_sid=6200, expected_token="tok-6200"),
                    "unverified_active",
                )

    def test_prelaunch_persist_failure_aborts_spawn_for_worker_and_verify(self) -> None:
        """P1-2 (R3): If pre-launch launching state persistence fails after retries, NEVER spawn a child process."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            wt.mkdir()
            handle = runtime_mod.WorktreeHandle(
                repo_path=root,
                worktree_dir=wt,
                branch_name="teamup/test",
                base_commit="HEAD",
            )
            rt = runtime_mod.LocalWorktreeRuntime()

            def _always_fail(_meta: dict) -> None:
                raise RuntimeError("disk full")

            # 1) Worker path: raises JobLaunchUnstarted and calls run_headless_process 0 times
            cli = workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")
            mock_spawn_w = MagicMock()
            with (
                patch.object(workers_mod, "run_headless_process", mock_spawn_w),
                patch.object(workers_mod.time, "sleep", return_value=None),
            ):
                with self.assertRaises(headless_job.JobLaunchUnstarted):
                    workers_mod.run_worker_cli(
                        cli,
                        workspace=wt,
                        prompt="hi",
                        timeout_seconds=60,
                        on_proc_meta=_always_fail,
                    )
            self.assertEqual(mock_spawn_w.call_count, 0)

            # 2) Verify path: returns VerifyResult(ok=False, reason_code="headless_launch_failed") and spawns 0 times
            mock_spawn_v = MagicMock()
            with (
                patch.object(rt, "_resolve_command", return_value=[sys.executable, "-c", "print('ok')"]),
                patch.object(runtime_mod, "run_headless_process", mock_spawn_v),
                patch.object(runtime_mod.time, "sleep", return_value=None),
            ):
                vres = rt.run_verification(handle, ["python -c ok"], [], on_proc_meta=_always_fail)
            self.assertFalse(vres.ok)
            self.assertEqual(vres.reason_code, "headless_launch_failed")
            self.assertEqual(mock_spawn_v.call_count, 0)

    def test_job_drain_unverified_freezes_mounts_holds_non_retryable_and_rechecks_on_restart(self) -> None:
        """P1-3 (R3) & P2-3 (R3): JobDrainUnverified in worker/normal-verify/salvage-verify holds non-retryable without detaching mounts, re-verifies on restart; legacy on_pid runner compatible."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            data_root = root / "data"
            data_root.mkdir()

            def _run_scenario(mode: str) -> None:
                sc_dir = root / f"sc_{mode}"
                sc_dir.mkdir()
                store = TeamUpStore(sc_dir / "teamup.sqlite3")
                store.create_project(name=f"p-{mode}", workspace_path=str(repo), project_id=f"proj-{mode}")
                run = store.create_run(
                    project_id=f"proj-{mode}",
                    title=f"drain-{mode}",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{
                        "cardId": "C1",
                        "title": "card",
                        "paths": ["a.py"],
                        "eligibleRoles": ["opencode"],
                        "verifyCommands": ["python -c ok"],
                        "maxAttempts": 3,
                    }],
                    approval_mode="auto",
                )
                job = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-old")
                assert job is not None
                wt_dir = sc_dir / "wt"
                wt_dir.mkdir()
                handle = runtime_mod.WorktreeHandle(
                    repo_path=repo,
                    worktree_dir=wt_dir,
                    branch_name="teamup/test",
                    base_commit="abc123",
                    linked_mounts=["node_modules"],
                )
                detach_calls: list[str] = []

                class _FakeRuntime:
                    def resolve_head_commit(self, _p):
                        return "abc123"

                    def prepare_worktree(self, **_kw):
                        return handle

                    def detach_mounts(self, _h):
                        detach_calls.append("detached")

                    def has_worktree_changes(self, _h):
                        return True

                    def live_diff_metrics(self, _w, _m):
                        return {"files": 1, "insertions": 1, "deletions": 0, "changedPaths": ["a.py"]}

                    def run_verification(self, _h, _cmds, _py, *, cancel_check=None, on_proc_meta=None):
                        if on_proc_meta:
                            on_proc_meta({"state": "running", "pid": 8801, "pgid": 8801, "sid": 8801, "runToken": "vtok", "workspace": str(wt_dir), "phase": "verify"})
                        if mode in ("normal_verify", "salvage_verify"):
                            raise headless_job.JobDrainUnverified(f"{mode} drain stuck")
                        return runtime_mod.VerifyResult(ok=True, passed_count=1, total_count=1)

                def _fake_worker(cli, *, on_proc_meta=None, **_kw):
                    if on_proc_meta:
                        on_proc_meta({"state": "running", "pid": 7701, "pgid": 7701, "sid": 7701, "runToken": "wtok", "workspace": str(wt_dir), "phase": "worker"})
                    if mode == "worker":
                        raise headless_job.JobDrainUnverified("worker drain stuck")
                    if mode == "salvage_verify":
                        return workers_mod.WorkerRunOutcome(completed=False, exit_code=1, reason_code="headless_timed_out")
                    return workers_mod.WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed")

                clis = {"opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")}
                sched = scheduler_mod.DispatchScheduler(
                    store,
                    _FakeRuntime(),  # type: ignore[arg-type]
                    sc_dir,
                    clis=clis,
                    worker_runner=_fake_worker,
                    incarnation_id="inc-old",
                )
                sched._execute_job(job, threading.Event())

                # 1) Mounts MUST NOT be detached while process drain is unverified
                self.assertEqual(detach_calls, [], f"[{mode}] detach_mounts must not run on JobDrainUnverified")
                # 2) Card held non-retryable even with maxAttempts=3 remaining
                detail = store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["cards"][0]["status"], "blocked_non_retryable", f"[{mode}]")
                self.assertEqual(detail["cards"][0]["reasonCode"], "orphan_process_drain_unverified", f"[{mode}]")
                self.assertIsNone(store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-old"))
                # 3) Restart recovery MUST re-check the held unverified dispatch row!
                rechecked: list[dict] = []

                def _recheck_drain(item: dict) -> tuple[bool, list[int]]:
                    rechecked.append(item)
                    return True, [int(item["pgid"])] if item.get("pgid") else []

                rec, killed = store.recover_orphaned_dispatches(
                    drain_orphan=_recheck_drain,
                    current_incarnation_id="inc-new",
                )
                self.assertEqual(rec, 1, f"[{mode}] restart must re-check unverified drain dispatch")
                self.assertEqual(len(rechecked), 1)
                expected_pgid = 7701 if mode == "worker" else 8801
                self.assertEqual(rechecked[0]["pgid"], expected_pgid)
                self.assertEqual(killed, [expected_pgid])

            for m in ("worker", "normal_verify", "salvage_verify"):
                _run_scenario(m)

            # P2-3: Legacy worker_runner(cli, *, on_pid, **kwargs) signature MUST NOT raise TypeError
            legacy_dir = root / "sc_legacy"
            legacy_dir.mkdir()
            lstore = TeamUpStore(legacy_dir / "teamup.sqlite3")
            lstore.create_project(name="leg", workspace_path=str(repo), project_id="proj-leg")
            lstore.create_run(
                project_id="proj-leg",
                title="legacy-runner",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[{"cardId": "L1", "title": "l", "paths": ["a.py"], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            ljob = lstore.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-leg")
            assert ljob is not None
            seen_legacy_pid: list[int] = []

            def _legacy_runner(cli, *, on_pid, **kwargs):
                on_pid(4242)
                seen_legacy_pid.append(4242)
                return workers_mod.WorkerRunOutcome(completed=False, exit_code=1, reason_code="headless_cli_failed")

            lwt = legacy_dir / "wt"
            lwt.mkdir()
            lhandle = runtime_mod.WorktreeHandle(repo_path=repo, worktree_dir=lwt, branch_name="teamup/leg", base_commit="abc123")

            class _MinRuntime:
                def resolve_head_commit(self, _p):
                    return "abc123"

                def prepare_worktree(self, **_kw):
                    return lhandle

                def detach_mounts(self, _h):
                    pass

                def has_worktree_changes(self, _h):
                    return False

            lsched = scheduler_mod.DispatchScheduler(
                lstore,
                _MinRuntime(),  # type: ignore[arg-type]
                legacy_dir,
                clis={"opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")},
                worker_runner=_legacy_runner,
                incarnation_id="inc-leg",
            )
            lsched._execute_job(ljob, threading.Event())
            self.assertEqual(seen_legacy_pid, [4242])

    def test_r5_drain_held_worktree_protection_and_reverse_timing(self) -> None:
        """P1-1 (R5): Never prune drain-held worktrees on cancel, partial accept, or reverse cancel->drain_unverified timing."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="p", workspace_path=str(repo), project_id="proj-r5-p11")

            # Case A + B: C1 drain-held, C2 passed -> partial accept prunes C2 only, NEVER C1 (task OR dispatch worktree)
            run = store.create_run(
                project_id="proj-r5-p11",
                title="partial-accept-drain-hold",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "C1", "title": "held", "paths": ["a.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C2", "title": "green", "paths": ["b.py"], "eligibleRoles": ["kimicode"]},
                ],
                approval_mode="auto",
                allow_partial=True,
            )
            d1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            d2 = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
            assert d1 is not None and d2 is not None
            wt_c1 = root / "wt_c1"
            wt_c2 = root / "wt_c2"
            wt_c1.mkdir()
            wt_c2.mkdir()
            store.mark_dispatch_runtime(
                d1["dispatchId"],
                worktree_path=str(wt_c1),
                pid=9101,
                pgid=9101,
                proc_meta={"state": "running", "pid": 9101, "pgid": 9101, "sid": 9101, "runToken": "tok-c1", "workspace": str(wt_c1)},
            )
            store.mark_dispatch_runtime(
                d2["dispatchId"],
                worktree_path=str(wt_c2),
                pid=9102,
                pgid=9102,
                proc_meta={"state": "drained", "pid": 9102, "pgid": 9102, "sid": 9102, "runToken": "tok-c2", "workspace": str(wt_c2)},
            )
            store.finish_dispatch(d1["dispatchId"], passed=False, reason_code="orphan_process_drain_unverified")
            store.finish_dispatch(d2["dispatchId"], passed=True, commit_sha="deadbeef")

            pruned_paths: list[str] = []

            class _FakePruneRuntime:
                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    pruned_paths.append(str(worktree_path))

            # Mark run accepted (simulating partial accept_run_safely after C2 merged) and run prune_terminal_worktrees
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (run["taskRef"],))
            store.prune_terminal_worktrees(_FakePruneRuntime(), run["taskRef"])
            self.assertEqual(pruned_paths, [str(wt_c2)])
            self.assertNotIn(str(wt_c1), pruned_paths)

            # Case C: Reverse timing — cancel_run(prune=False) runs BEFORE finish_dispatch(orphan_process_drain_unverified)
            run2 = store.create_run(
                project_id="proj-r5-p11",
                title="reverse-cancel-drain",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[{"cardId": "R1", "title": "rev", "paths": ["c.py"], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            dr = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            assert dr is not None
            wt_r1 = root / "wt_r1"
            wt_r1.mkdir()
            store.mark_dispatch_runtime(
                dr["dispatchId"],
                worktree_path=str(wt_r1),
                pid=9201,
                pgid=9201,
                proc_meta={"state": "running", "pid": 9201, "pgid": 9201, "sid": 9201, "runToken": "tok-r1", "workspace": str(wt_r1)},
            )
            store.cancel_run(run2["taskRef"], prune=False)
            # Worker thread subsequently catches JobDrainUnverified and reports finish_dispatch on already-cancelled dispatch
            store.finish_dispatch(dr["dispatchId"], passed=False, reason_code="orphan_process_drain_unverified")

            pruned_paths.clear()
            store.prune_terminal_worktrees(_FakePruneRuntime(), run2["taskRef"])
            self.assertEqual(pruned_paths, [])

            # Restart recovery MUST re-check the cancelled drain-held dispatch and clear hold once confirmed drained
            seen_restart: list[dict] = []

            def _drain_ok(item: dict) -> tuple[bool, list[int]]:
                seen_restart.append(item)
                return True, [int(item["pgid"])] if item.get("pgid") else []

            rec, killed = store.recover_orphaned_dispatches(drain_orphan=_drain_ok, current_incarnation_id="inc-2")
            self.assertEqual(rec, 2)  # both d1 (failed held) and dr (cancelled held) re-checked & cleared!
            self.assertEqual(sorted(int(x["pgid"]) for x in seen_restart), [9101, 9201])
            self.assertEqual(sorted(killed), [9101, 9201])

            # After drain is confirmed & cleared, pruning now safely removes wt_r1
            store.prune_terminal_worktrees(_FakePruneRuntime(), run2["taskRef"])
            self.assertEqual(pruned_paths, [str(wt_r1)])

    def test_r5_retry_and_rework_refuse_unverified_drain_and_fail_closed(self) -> None:
        """P1-2 (R5): retry_card & rework_cards_from_review refuse drain-held root/downstream until verified drained; reverse retry->drain_unverified & mark_dispatches_drain_held block claim."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="p", workspace_path=str(repo), project_id="proj-r5-p12")

            # DAG: C1 -> C2 (C2 depends on C1). C1 passed, C2 drain-held -> retrying C1 MUST ALSO refuse because C2 would reopen!
            run = store.create_run(
                project_id="proj-r5-p12",
                title="dag-drain-hold",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "C1", "title": "up", "paths": ["a.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C2", "title": "down", "paths": ["b.py"], "eligibleRoles": ["kimicode"], "dependsOn": ["C1"]},
                ],
                approval_mode="auto",
                allow_partial=True,
            )
            d1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            assert d1 is not None
            store.finish_dispatch(d1["dispatchId"], passed=True, commit_sha="aaa111")
            d2 = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
            assert d2 is not None
            wt_c2 = root / "wt_c2"
            wt_c2.mkdir()
            store.mark_dispatch_runtime(
                d2["dispatchId"],
                worktree_path=str(wt_c2),
                pid=9302,
                pgid=9302,
                proc_meta={"state": "running", "pid": 9302, "pgid": 9302, "sid": 9302, "runToken": "tok-c2", "workspace": str(wt_c2)},
            )
            store.finish_dispatch(d2["dispatchId"], passed=False, reason_code="orphan_process_drain_unverified")

            # 1) retry_card on C2 itself refuses when drain_orphan is None or returns False
            with self.assertRaises(StoreError) as ctx_none:
                store.retry_card(run["taskRef"], card_id="C2")
            self.assertEqual(ctx_none.exception.code, "orphan_process_drain_unverified")
            with self.assertRaises(StoreError) as ctx_false:
                store.retry_card(run["taskRef"], card_id="C2", drain_orphan=lambda _item: (False, []))
            self.assertEqual(ctx_false.exception.code, "orphan_process_drain_unverified")

            # 2) retry_card on upstream C1 ALSO refuses because downstream C2 is drain-held!
            with self.assertRaises(StoreError) as ctx_up:
                store.retry_card(run["taskRef"], card_id="C1", drain_orphan=lambda _item: (False, []))
            self.assertEqual(ctx_up.exception.code, "orphan_process_drain_unverified")

            # 3) rework_cards_from_review on C1 ALSO refuses while downstream C2 is drain-held!
            with self.assertRaises(StoreError) as ctx_rw:
                store.rework_cards_from_review(
                    run["taskRef"],
                    feedback_by_card={"C1": "fix a.py"},
                    drain_orphan=lambda _item: (False, []),
                )
            self.assertEqual(ctx_rw.exception.code, "orphan_process_drain_unverified")

            # 4) Once drain_orphan confirms C2 is physically drained, rework_cards_from_review clears hold and succeeds,
            #    and C2 itself can now be retried cleanly.
            detail, _pids, _cids, reworked = store.rework_cards_from_review(
                run["taskRef"],
                feedback_by_card={"C1": "fix a.py"},
                drain_orphan=lambda _item: (True, [9302]),
            )
            self.assertEqual(reworked, ["C1"])
            by_card = {c["cardId"]: c for c in detail["cards"]}
            self.assertEqual(by_card["C1"]["status"], "queued")
            detail_c2, _, _ = store.retry_card(run["taskRef"], card_id="C2", drain_orphan=lambda _item: (True, []))
            by_card_c2 = {c["cardId"]: c for c in detail_c2["cards"]}
            self.assertEqual(by_card_c2["C2"]["status"], "queued")

            # 5) Reverse timing: retry_card cancels active dispatch d_live -> then JobDrainUnverified arrives -> blocks racing queued task!
            d_live = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-2")
            assert d_live is not None
            store.mark_dispatch_runtime(
                d_live["dispatchId"],
                worktree_path=str(root / "wt_live"),
                pid=9401,
                pgid=9401,
                proc_meta={"state": "running", "pid": 9401, "pgid": 9401, "sid": 9401, "runToken": "tok-live"},
            )
            store.retry_card(run["taskRef"], card_id="C1", drain_orphan=lambda _item: (True, []))
            store.finish_dispatch(d_live["dispatchId"], passed=False, reason_code="orphan_process_drain_unverified")
            self.assertIsNone(store.claim_next_dispatch(available_roles={"opencode", "kimicode"}, incarnation_id="inc-2"))
            detail_after = store.get_run_detail(run["taskRef"])
            by_after = {c["cardId"]: c for c in detail_after["cards"]}
            self.assertEqual(by_after["C1"]["status"], "blocked_non_retryable")
            self.assertEqual(by_after["C1"]["reasonCode"], "orphan_process_drain_unverified")

            # 6) mark_dispatches_drain_held (when server.py terminate_pids returns False) blocks queued task & holds worktree
            run3 = store.create_run(
                project_id="proj-r5-p12",
                title="term-fail-hold",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[{"cardId": "T1", "title": "t", "paths": ["z.py"], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            dt = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-2")
            assert dt is not None
            wt_t1 = root / "wt_t1"
            wt_t1.mkdir()
            store.mark_dispatch_runtime(
                dt["dispatchId"],
                worktree_path=str(wt_t1),
                pid=9501,
                pgid=9501,
                proc_meta={"state": "running", "pid": 9501, "pgid": 9501, "sid": 9501, "runToken": "tok-t1"},
            )
            _, _, cancelled_ids = store.retry_card(run3["taskRef"], card_id="T1", drain_orphan=lambda _item: (True, []))
            store.mark_dispatches_drain_held(cancelled_ids)
            self.assertIsNone(store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-2"))
            d3 = store.get_run_detail(run3["taskRef"])
            self.assertEqual(d3["cards"][0]["reasonCode"], "orphan_process_drain_unverified")

    def test_r5_legacy_optional_on_pid_runner_receives_on_pid(self) -> None:
        """P2-1 (R5): Legacy runner(cli, *, on_pid=None, **kwargs) keeps receiving on_pid; default run_worker_cli keeps single-write on_proc_meta."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="leg2", workspace_path=str(repo), project_id="proj-leg2")
            store.create_run(
                project_id="proj-leg2",
                title="legacy-optional-on-pid",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[{"cardId": "L2", "title": "l", "paths": ["a.py"], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            job = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-leg2")
            assert job is not None
            wt = root / "wt"
            wt.mkdir()
            handle = runtime_mod.WorktreeHandle(repo_path=repo, worktree_dir=wt, branch_name="teamup/leg2", base_commit="abc123")

            class _MinRuntime:
                def resolve_head_commit(self, _p):
                    return "abc123"

                def prepare_worktree(self, **_kw):
                    return handle

                def detach_mounts(self, _h):
                    pass

                def has_worktree_changes(self, _h):
                    return False

            seen_kwargs: dict[str, bool] = {}

            def _legacy_optional_runner(cli, *, on_pid=None, **kwargs):
                seen_kwargs["has_on_pid"] = callable(on_pid)
                seen_kwargs["has_on_proc_meta"] = "on_proc_meta" in kwargs
                if on_pid is not None:
                    on_pid(5151)
                return workers_mod.WorkerRunOutcome(completed=False, exit_code=1, reason_code="headless_cli_failed")

            clis = {"opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")}
            sched = scheduler_mod.DispatchScheduler(
                store,
                _MinRuntime(),  # type: ignore[arg-type]
                root,
                clis=clis,
                worker_runner=_legacy_optional_runner,
                incarnation_id="inc-leg2",
            )
            self.assertFalse(sched._worker_runner_accepts_proc_meta)
            sched._execute_job(job, threading.Event())
            self.assertEqual(seen_kwargs, {"has_on_pid": True, "has_on_proc_meta": False})
            with store._read() as conn:
                row = conn.execute("SELECT pid FROM dispatches WHERE dispatch_id = ?", (job["dispatchId"],)).fetchone()
            self.assertEqual(int(row["pid"]), 5151)

            # Default run_worker_cli declares both on_pid and on_proc_meta -> prefers single-write on_proc_meta
            sched_default = scheduler_mod.DispatchScheduler(
                store,
                _MinRuntime(),  # type: ignore[arg-type]
                root,
                clis=clis,
                incarnation_id="inc-leg2",
            )
            self.assertTrue(sched_default._worker_runner_accepts_proc_meta)

    def test_r6_retry_and_rework_atomic_drain_hold_blocks_concurrent_claim_and_restart(self) -> None:
        """P1-1 (R6): retry_card & rework stamp drainHeld atomically in the cancelling tx so concurrent claim_next_dispatch and restart recovery cannot spawn round 2 before drain is verified."""
        from teamupd import server as server_mod
        import http.client

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            db_path = root / "teamup.sqlite3"
            store = TeamUpStore(db_path)
            store.create_project(name="p-r6", workspace_path=str(repo), project_id="proj-r6-p11")

            class _PruneSpyRuntime:
                def __init__(self) -> None:
                    self.pruned: list[str] = []

                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    self.pruned.append(str(worktree_path))

            rt = _PruneSpyRuntime()
            clis = {
                "opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready"),
                "kimicode": workers_mod.HostCliInfo(role="kimicode", configured=True, exe=sys.executable, status="ready"),
            }
            sched = scheduler_mod.DispatchScheduler(
                store,
                rt,  # type: ignore[arg-type]
                root,
                clis=clis,
                incarnation_id="inc-1",
            )
            app = server_mod.TeamUpApp(
                store=store,
                runtime=rt,  # type: ignore[arg-type]
                scheduler=sched,
                quota_bridge=sched.quota_bridge,
                static_dir=ROOT / "window" / "kimi_vendor",
                port=0,
                cli_token="c" * 64,
                enable_local_lead_cli=False,
            )
            httpd = server_mod.TeamUpHTTPServer(("127.0.0.1", 0), app)
            port = httpd.server_address[1]
            app.port = port
            t_srv = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_srv.start()

            def _post(path: str, payload: dict) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    raw = json.dumps(payload).encode("utf-8")
                    conn.request(
                        "POST",
                        path,
                        body=raw,
                        headers={
                            "Content-Type": "application/json",
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Sec-Fetch-Site": "same-origin",
                        },
                    )
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    return resp.status, data
                finally:
                    conn.close()

            try:
                # 1) Real HTTP retry_card while C1 is running (opencode, pid=pgid=7701):
                #    During drain wait, kimicode tries claim_next_dispatch -> MUST get None!
                run = store.create_run(
                    project_id="proj-r6-p11",
                    title="retry-race",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{
                        "cardId": "C1",
                        "title": "race",
                        "paths": ["a.py"],
                        "eligibleRoles": ["opencode", "kimicode"],
                    }],
                    approval_mode="auto",
                )
                d1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert d1 is not None
                store.mark_dispatch_runtime(
                    d1["dispatchId"],
                    worktree_path=str(root / "wt_c1"),
                    pid=7701,
                    pgid=7701,
                    proc_meta={"state": "running", "pid": 7701, "pgid": 7701, "sid": 7701, "runToken": "tok-7701"},
                )

                mid_drain_claims: list[object] = []

                def _drain_race_fail(item: dict) -> tuple[bool, list[int]]:
                    mid_drain_claims.append(
                        store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
                    )
                    return False, []

                with patch.object(server_mod, "drain_orphaned_dispatch_process", side_effect=_drain_race_fail):
                    st_code, body = _post(f"/api/tasks/{run['taskRef']}/manage", {"action": "retry_card", "cardId": "C1"})

                self.assertEqual(st_code, 409)
                self.assertEqual(body.get("code"), "orphan_process_drain_unverified")
                self.assertEqual(mid_drain_claims, [None], "claim_next_dispatch during retry drain MUST return None")
                detail = store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["cards"][0]["status"], "blocked_non_retryable")
                self.assertEqual(detail["cards"][0]["reasonCode"], "orphan_process_drain_unverified")
                with store._read() as conn:
                    disp_cnt = conn.execute("SELECT COUNT(*) FROM dispatches WHERE run_id = ?", (run["runId"],)).fetchone()[0]
                self.assertEqual(disp_cnt, 1, "No round-2 dispatch may exist after unverified retry drain")

                # 2) Real HTTP rework_cards_from_review on active card + active downstream card:
                #    During drain wait, claim_next_dispatch MUST return None; unverified drain returns 409!
                run_rw = store.create_run(
                    project_id="proj-r6-p11",
                    title="rework-race",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[
                        {"cardId": "R1", "title": "root", "paths": ["r1.py"], "eligibleRoles": ["opencode", "kimicode"]},
                        {"cardId": "R2", "title": "child", "paths": ["r2.py"], "dependsOn": ["R1"], "eligibleRoles": ["kimicode", "opencode"]},
                    ],
                    approval_mode="auto",
                )
                dr1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert dr1 is not None
                store.finish_dispatch(dr1["dispatchId"], passed=True, commit_sha="111aaa")
                dr2 = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
                assert dr2 is not None
                store.mark_dispatch_runtime(
                    dr2["dispatchId"],
                    worktree_path=str(root / "wt_r2"),
                    pid=7702,
                    pgid=7702,
                    proc_meta={"state": "running", "pid": 7702, "pgid": 7702, "sid": 7702, "runToken": "tok-7702"},
                )
                rw_saved = store.save_run_review_result(
                    run_rw["taskRef"],
                    {
                        "status": "changes_requested",
                        "verdict": "changes_requested",
                        "blocksRelease": True,
                        "findings": [{"cardId": "R1", "severity": "P1", "title": "fix", "detail": "fix r1"}],
                    },
                )
                saved_rev = rw_saved["reviewResult"]
                mid_rw_claims: list[object] = []

                def _drain_rw_fail(item: dict) -> tuple[bool, list[int]]:
                    mid_rw_claims.append(
                        store.claim_next_dispatch(available_roles={"opencode", "kimicode"}, incarnation_id="inc-1")
                    )
                    return False, []

                with patch.object(server_mod, "drain_orphaned_dispatch_process", side_effect=_drain_rw_fail):
                    st_rw, body_rw = _post(
                        "/api/reviews/rework",
                        {
                            "taskRef": run_rw["taskRef"],
                            "expectedReviewId": saved_rev["reviewId"],
                            "expectedDiffFingerprint": saved_rev["diffFingerprint"],
                            "cardIds": ["R1"],
                        },
                    )
                self.assertEqual(st_rw, 409)
                self.assertEqual(body_rw.get("code"), "orphan_process_drain_unverified")
                self.assertEqual(mid_rw_claims, [None])
                with store._read() as conn:
                    rw_disps = conn.execute("SELECT COUNT(*) FROM dispatches WHERE run_id = ?", (run_rw["runId"],)).fetchone()[0]
                self.assertEqual(rw_disps, 2, "Rework with unverified downstream drain must not spawn new dispatches")

                # 3) Crash/restart between retry_card tx commit and drain_dispatches completion:
                #    New store incarnation MUST scan cancelled drainHeld row, re-verify it, and refuse claiming while unverified.
                run_cr = store.create_run(
                    project_id="proj-r6-p11",
                    title="restart-mid-drain",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{"cardId": "K1", "title": "k", "paths": ["k.py"], "eligibleRoles": ["opencode", "kimicode"]}],
                    approval_mode="auto",
                )
                dk = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert dk is not None
                store.mark_dispatch_runtime(
                    dk["dispatchId"],
                    worktree_path=str(root / "wt_k1"),
                    pid=7703,
                    pgid=7703,
                    proc_meta={"state": "running", "pid": 7703, "pgid": 7703, "sid": 7703, "runToken": "tok-7703"},
                )
                # Commit retry_card tx ONLY (simulate immediate crash before drain_dispatches runs)
                store.retry_card(run_cr["taskRef"], card_id="K1", drain_orphan=lambda _i: (True, []))

                store_restarted = TeamUpStore(db_path)
                rechecked_pgids: list[int] = []

                def _restart_drain_fail(item: dict) -> tuple[bool, list[int]]:
                    if item.get("pgid"):
                        rechecked_pgids.append(int(item["pgid"]))
                    return False, []

                store_restarted.recover_orphaned_dispatches(
                    drain_orphan=_restart_drain_fail,
                    current_incarnation_id="inc-2",
                )
                self.assertIn(7703, rechecked_pgids, "Restart recovery MUST re-check cancelled drainHeld dispatch")
                self.assertIsNone(
                    store_restarted.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-2"),
                    "Incarnation 2 must NOT claim card whose cancelled round-1 drain is unverified",
                )
                k_detail = store_restarted.get_run_detail(run_cr["taskRef"])
                self.assertEqual(k_detail["cards"][0]["status"], "blocked_non_retryable")
                self.assertEqual(k_detail["cards"][0]["reasonCode"], "orphan_process_drain_unverified")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r6_cancel_during_launching_duplicate_cancel_and_posix_dead_leader_group(self) -> None:
        """P1-2 (R6): Cancel during launching (no PID), duplicate concurrent cancel, late registration, and POSIX dead-leader surviving group all stay fail-closed and never prune held worktrees."""
        from teamupd import server as server_mod
        import http.client

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            db_path = root / "teamup.sqlite3"
            store = TeamUpStore(db_path)
            store.create_project(name="p-r6-p12", workspace_path=str(repo), project_id="proj-r6-p12")

            class _PruneSpyRuntime:
                def __init__(self) -> None:
                    self.pruned: list[str] = []

                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    self.pruned.append(str(worktree_path))

            rt = _PruneSpyRuntime()
            clis = {"opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")}
            sched = scheduler_mod.DispatchScheduler(
                store,
                rt,  # type: ignore[arg-type]
                root,
                clis=clis,
                incarnation_id="inc-1",
            )
            app = server_mod.TeamUpApp(
                store=store,
                runtime=rt,  # type: ignore[arg-type]
                scheduler=sched,
                quota_bridge=sched.quota_bridge,
                static_dir=ROOT / "window" / "kimi_vendor",
                port=0,
                cli_token="d" * 64,
                enable_local_lead_cli=False,
            )
            httpd = server_mod.TeamUpHTTPServer(("127.0.0.1", 0), app)
            port = httpd.server_address[1]
            app.port = port
            t_srv = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_srv.start()

            def _post(path: str, payload: dict) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    raw = json.dumps(payload).encode("utf-8")
                    conn.request(
                        "POST",
                        path,
                        body=raw,
                        headers={
                            "Content-Type": "application/json",
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Sec-Fetch-Site": "same-origin",
                        },
                    )
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    return resp.status, data
                finally:
                    conn.close()

            try:
                # Case A: Cancel while proc_meta.state='launching' and pid=None -> worktree MUST NOT be pruned,
                # late same-dispatch PID/PGID registration IS persisted without mutating tasks, and restart re-checks it!
                run_a = store.create_run(
                    project_id="proj-r6-p12",
                    title="cancel-launching",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{"cardId": "L1", "title": "launching", "paths": ["l1.py"], "eligibleRoles": ["opencode"]}],
                    approval_mode="auto",
                )
                da = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert da is not None
                held_wt = root / "held-worktree"
                held_wt.mkdir()
                store.mark_dispatch_runtime(
                    da["dispatchId"],
                    worktree_path=str(held_wt),
                    proc_meta={"state": "launching", "runToken": "tok-launch", "workspace": str(held_wt)},
                    clear_pid=True,
                )
                st_a, _ = _post(f"/api/tasks/{run_a['taskRef']}/manage", {"action": "cancel"})
                self.assertEqual(st_a, 200)
                self.assertEqual(rt.pruned, [], "Launching dispatch worktree MUST NOT be pruned on cancel")

                # Late same-generation PID/PGID registration after cancel-during-launching MUST persist pid/pgid & keep drainHeld
                store.mark_dispatch_runtime(
                    da["dispatchId"],
                    pid=7801,
                    pgid=7801,
                    proc_meta={"state": "running", "pid": 7801, "pgid": 7801, "sid": 7801, "runToken": "tok-launch"},
                )
                # Attempting a brand-new `launching` state on an already-cancelled dispatch MUST raise fail-closed!
                with self.assertRaises(StoreError) as ctx_launch:
                    store.mark_dispatch_runtime(
                        da["dispatchId"],
                        proc_meta={"state": "launching", "runToken": "tok-new"},
                        clear_pid=True,
                    )
                self.assertEqual(ctx_launch.exception.code, "dispatch_already_cancelled")

                rechecked_a: list[dict] = []
                store.recover_orphaned_dispatches(
                    drain_orphan=lambda item: (rechecked_a.append(item) or (False, [])),
                    current_incarnation_id="inc-2",
                )
                self.assertEqual(len(rechecked_a), 1)
                self.assertEqual(rechecked_a[0]["pgid"], 7801)
                self.assertEqual(rt.pruned, [])

                # Case B: Duplicate concurrent cancel while Cancel #1 is waiting on drain -> NEITHER cancel may prune!
                run_b = store.create_run(
                    project_id="proj-r6-p12",
                    title="dup-cancel",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{"cardId": "D1", "title": "dup", "paths": ["d1.py"], "eligibleRoles": ["opencode"]}],
                    approval_mode="auto",
                )
                db = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert db is not None
                wt_dup = root / "wt_dup"
                wt_dup.mkdir()
                store.mark_dispatch_runtime(
                    db["dispatchId"],
                    worktree_path=str(wt_dup),
                    pid=7901,
                    pgid=7901,
                    proc_meta={"state": "running", "pid": 7901, "pgid": 7901, "sid": 7901, "runToken": "tok-dup"},
                )
                dup_status: list[int] = []

                def _drain_with_dup_cancel(item: dict) -> tuple[bool, list[int]]:
                    # While Cancel #1 is waiting on drain, Cancel #2 arrives and attempts prune!
                    s2, _ = _post(f"/api/tasks/{run_b['taskRef']}/manage", {"action": "cancel"})
                    dup_status.append(s2)
                    self.assertEqual(rt.pruned, [], "Duplicate cancel during drain MUST NOT prune held worktree")
                    return False, []

                with patch.object(server_mod, "drain_orphaned_dispatch_process", side_effect=_drain_with_dup_cancel):
                    s1, _ = _post(f"/api/tasks/{run_b['taskRef']}/manage", {"action": "cancel"})
                self.assertEqual(s1, 200)
                self.assertEqual(dup_status, [200])
                self.assertEqual(rt.pruned, [], "Held worktree must remain unpruned after both cancels")

                # Case C: POSIX dead leader (getpgid -> ProcessLookupError) + surviving/unverified group:
                # real drain_orphaned_dispatch_process receives persisted pgid & inspects group, failing closed!
                run_c = store.create_run(
                    project_id="proj-r6-p12",
                    title="posix-dead-leader",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{"cardId": "P1", "title": "posix", "paths": ["p1.py"], "eligibleRoles": ["opencode"]}],
                    approval_mode="auto",
                )
                dc = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert dc is not None
                wt_pos = root / "wt_pos"
                wt_pos.mkdir()
                store.mark_dispatch_runtime(
                    dc["dispatchId"],
                    worktree_path=str(wt_pos),
                    pid=8101,
                    pgid=8101,
                    proc_meta={"state": "running", "pid": 8101, "pgid": 8101, "sid": 8101, "runToken": "tok-pos", "workspace": str(wt_pos)},
                )
                inspect_calls: list[int] = []

                def _fake_inspect(pgid: int, **_kw) -> str:
                    inspect_calls.append(pgid)
                    return "unverified_active"

                with (
                    patch.object(scheduler_mod.os, "name", "posix"),
                    patch.object(scheduler_mod.os, "getpgrp", return_value=1000, create=True),
                    patch.object(scheduler_mod.os, "getpgid", side_effect=ProcessLookupError(), create=True),
                    patch.object(scheduler_mod, "_posix_group_inspect", side_effect=_fake_inspect),
                ):
                    st_c, _ = _post(f"/api/tasks/{run_c['taskRef']}/manage", {"action": "cancel"})
                self.assertEqual(st_c, 200)
                self.assertEqual(inspect_calls, [8101], "Cancel MUST inspect persisted PGID even when leader PID exited")
                self.assertEqual(rt.pruned, [], "Unverified surviving POSIX group MUST block worktree pruning")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r7_stale_drain_failure_never_reblocks_confirmed_retry_or_dag_rework(self) -> None:
        """P1 (R7): Monotonic drained CAS prevents stale drain_dispatches failures and late finish_dispatch(orphan_process_drain_unverified) from flipping confirmed drained dispatches or blocking queued retries/DAG reworks."""
        from teamupd import server as server_mod
        import http.client

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="p-r7", workspace_path=str(repo), project_id="proj-r7-p1")

            class _MinRt:
                def prune_worktree(self, **_kw):
                    pass

            rt = _MinRt()
            clis = {
                "opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready"),
                "kimicode": workers_mod.HostCliInfo(role="kimicode", configured=True, exe=sys.executable, status="ready"),
            }
            sched = scheduler_mod.DispatchScheduler(
                store,
                rt,  # type: ignore[arg-type]
                root,
                clis=clis,
                incarnation_id="inc-1",
            )
            app = server_mod.TeamUpApp(
                store=store,
                runtime=rt,  # type: ignore[arg-type]
                scheduler=sched,
                quota_bridge=sched.quota_bridge,
                static_dir=ROOT / "window" / "kimi_vendor",
                port=0,
                cli_token="e" * 64,
                enable_local_lead_cli=False,
            )
            httpd = server_mod.TeamUpHTTPServer(("127.0.0.1", 0), app)
            port = httpd.server_address[1]
            app.port = port
            t_srv = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_srv.start()

            def _post(path: str, payload: dict) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    raw = json.dumps(payload).encode("utf-8")
                    conn.request(
                        "POST",
                        path,
                        body=raw,
                        headers={
                            "Content-Type": "application/json",
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Sec-Fetch-Site": "same-origin",
                        },
                    )
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            try:
                # Case A: Request A waits on drain -> worker writes drained -> Request B retries (200 queued) -> A's stale probe returns (False, [])
                run_a = store.create_run(
                    project_id="proj-r7-p1",
                    title="req-a-b-interleave",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{"cardId": "C1", "title": "c1", "paths": ["a.py"], "eligibleRoles": ["opencode", "kimicode"]}],
                    approval_mode="auto",
                )
                d1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert d1 is not None
                store.mark_dispatch_runtime(
                    d1["dispatchId"],
                    worktree_path=str(root / "wt_c1"),
                    pid=7701,
                    pgid=7701,
                    proc_meta={"state": "running", "pid": 7701, "pgid": 7701, "sid": 7701, "runToken": "tok-a"},
                )
                req_b_res: list[tuple[int, dict]] = []

                def _req_a_stale_probe(item: dict) -> tuple[bool, list[int]]:
                    # While A is waiting, worker confirms drained & clears pid/pgid, then Request B succeeds!
                    store.mark_dispatch_runtime(
                        d1["dispatchId"],
                        proc_meta={"state": "drained", "runToken": "tok-a"},
                        clear_pid=True,
                    )
                    req_b_res.append(_post(f"/api/tasks/{run_a['taskRef']}/manage", {"action": "retry_card", "cardId": "C1"}))
                    return False, []

                with patch.object(server_mod, "drain_orphaned_dispatch_process", side_effect=_req_a_stale_probe):
                    st_a, _ = _post(f"/api/tasks/{run_a['taskRef']}/manage", {"action": "retry_card", "cardId": "C1"})

                self.assertEqual(req_b_res[0][0], 200)
                self.assertEqual(st_a, 200)
                det_a = store.get_run_detail(run_a["taskRef"])
                self.assertEqual(det_a["cards"][0]["status"], "queued")
                with store._read() as conn:
                    d1_row = conn.execute("SELECT pid, pgid, proc_meta_json FROM dispatches WHERE dispatch_id = ?", (d1["dispatchId"],)).fetchone()
                self.assertIsNone(d1_row["pid"])
                self.assertIsNone(d1_row["pgid"])
                d1_meta = json.loads(d1_row["proc_meta_json"])
                self.assertEqual(d1_meta.get("state"), "drained")
                self.assertFalse(d1_meta.get("drainHeld"))
                next_a = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
                self.assertIsNotNone(next_a, "Stale drain failure from Request A must NOT block Request B's confirmed retry")
                store.cancel_run(run_a["taskRef"], prune=False)

                # Case B: Active drain confirmed + retry returns 200 -> late finish_dispatch(orphan_process_drain_unverified) MUST NOT flip drained!
                run_b = store.create_run(
                    project_id="proj-r7-p1",
                    title="late-finish-after-drained",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[{"cardId": "C2", "title": "c2", "paths": ["b.py"], "eligibleRoles": ["opencode", "kimicode"]}],
                    approval_mode="auto",
                )
                d2 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert d2 is not None
                store.mark_dispatch_runtime(
                    d2["dispatchId"],
                    worktree_path=str(root / "wt_c2"),
                    pid=7702,
                    pgid=7702,
                    proc_meta={"state": "running", "pid": 7702, "pgid": 7702, "sid": 7702, "runToken": "tok-b"},
                )
                with patch.object(server_mod, "drain_orphaned_dispatch_process", return_value=(True, [7702])):
                    st_b, _ = _post(f"/api/tasks/{run_b['taskRef']}/manage", {"action": "retry_card", "cardId": "C2"})
                self.assertEqual(st_b, 200)
                # Late old worker callback arrives AFTER active drain already confirmed drained
                store.finish_dispatch(d2["dispatchId"], passed=False, reason_code="orphan_process_drain_unverified")
                det_b = store.get_run_detail(run_b["taskRef"])
                self.assertEqual(det_b["cards"][0]["status"], "queued")
                next_b = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
                self.assertIsNotNone(next_b, "Late finish_dispatch(orphan_process_drain_unverified) must NOT re-block confirmed drained card")
                store.cancel_run(run_b["taskRef"], prune=False)

                # Case C: Multi-card DAG A->B->C->D (A, B passed; C launching without PID):
                # retrying A probes C's old launching snapshot; before returning False, C registers PID and confirms drained!
                run_c = store.create_run(
                    project_id="proj-r7-p1",
                    title="dag-abcd-launching-to-drained",
                    scope="s",
                    lead_role="codex",
                    base_commit="abc123",
                    cards=[
                        {"cardId": "A", "title": "a", "paths": ["da.py"], "eligibleRoles": ["opencode", "kimicode"]},
                        {"cardId": "B", "title": "b", "paths": ["db.py"], "dependsOn": ["A"], "eligibleRoles": ["opencode", "kimicode"]},
                        {"cardId": "C", "title": "c", "paths": ["dc.py"], "dependsOn": ["B"], "eligibleRoles": ["opencode", "kimicode"]},
                        {"cardId": "D", "title": "d", "paths": ["dd.py"], "dependsOn": ["C"], "eligibleRoles": ["opencode", "kimicode"]},
                    ],
                    approval_mode="auto",
                    allow_partial=True,
                )
                da = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert da is not None
                store.finish_dispatch(da["dispatchId"], passed=True, commit_sha="aaa1")
                db = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert db is not None
                store.finish_dispatch(db["dispatchId"], passed=True, commit_sha="bbb2")
                dc = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
                assert dc is not None
                store.mark_dispatch_runtime(
                    dc["dispatchId"],
                    worktree_path=str(root / "wt_dc"),
                    proc_meta={"state": "launching", "runToken": "tok-dc"},
                    clear_pid=True,
                )

                def _stale_launching_probe(item: dict) -> tuple[bool, list[int]]:
                    # Before stale False returns, C completes late running registration AND confirms drained!
                    store.mark_dispatch_runtime(
                        dc["dispatchId"],
                        pid=7703,
                        pgid=7703,
                        proc_meta={"state": "running", "pid": 7703, "pgid": 7703, "sid": 7703, "runToken": "tok-dc"},
                    )
                    store.mark_dispatch_runtime(
                        dc["dispatchId"],
                        proc_meta={"state": "drained", "runToken": "tok-dc"},
                        clear_pid=True,
                    )
                    return False, []

                with patch.object(server_mod, "drain_orphaned_dispatch_process", side_effect=_stale_launching_probe):
                    st_c, _ = _post(f"/api/tasks/{run_c['taskRef']}/manage", {"action": "retry_card", "cardId": "A"})
                self.assertEqual(st_c, 200)
                det_c = store.get_run_detail(run_c["taskRef"])
                by_c = {c["cardId"]: c["status"] for c in det_c["cards"]}
                self.assertEqual(by_c["A"], "queued")
                self.assertEqual(by_c["B"], "queued")
                self.assertEqual(by_c["C"], "queued")
                self.assertEqual(by_c["D"], "queued")
                next_a_dag = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
                self.assertIsNotNone(next_a_dag)
                self.assertEqual(next_a_dag["cardId"], "A")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r7_post_cancel_late_drain_and_restart_recovery_prune_terminal_worktrees(self) -> None:
        """P2 (R7): Post-cancel late drain (scheduler._execute_job finally) and restart recovery idempotently prune newly drained cancelled worktrees while preserving unmerged passed & still-held cards."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="p-r7-p2", workspace_path=str(repo), project_id="proj-r7-p2")

            # Case A: launching -> cancel -> late running -> drained -> finish_dispatch inside scheduler._execute_job
            run = store.create_run(
                project_id="proj-r7-p2",
                title="late-drain-prune",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "P_PASS", "title": "passed", "paths": ["p.py"], "eligibleRoles": ["kimicode"]},
                    {"cardId": "C_LAUNCH", "title": "launch", "paths": ["c.py"], "eligibleRoles": ["opencode"]},
                ],
                approval_mode="auto",
            )
            dp = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
            assert dp is not None
            wt_pass = root / "wt_pass"
            wt_pass.mkdir()
            store.mark_dispatch_runtime(dp["dispatchId"], worktree_path=str(wt_pass))
            store.finish_dispatch(dp["dispatchId"], passed=True, commit_sha="pass123")

            dc = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            assert dc is not None
            wt_launch = root / "wt_launch"
            wt_launch.mkdir()
            handle_launch = runtime_mod.WorktreeHandle(
                repo_path=repo,
                worktree_dir=wt_launch,
                branch_name="teamup/c-launch",
                base_commit="abc123",
                linked_mounts=["node_modules"],
            )
            pruned_a: list[str] = []
            detached_a: list[str] = []

            class _RtA:
                def resolve_head_commit(self, _p):
                    return "abc123"

                def prepare_worktree(self, **_kw):
                    return handle_launch

                def detach_mounts(self, _h):
                    detached_a.append(str(_h.worktree_dir))

                def has_worktree_changes(self, _h):
                    return False

                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    pruned_a.append(str(worktree_path))
                    shutil.rmtree(worktree_path, ignore_errors=True)

            def _worker_launching_then_cancel_then_drain(cli, *, on_proc_meta=None, **_kw):
                assert on_proc_meta is not None
                on_proc_meta({"state": "launching", "runToken": "tok-l", "workspace": str(wt_launch)})
                # Cancel happens while launching (no PID) -> prune must skip wt_launch!
                store.cancel_run(run["taskRef"], runtime=_RtA(), prune=True)
                self.assertEqual(pruned_a, [], "Worktree must NOT be pruned while launching dispatch is still held")
                # Late same-dispatch running registration + clean drained confirmation
                on_proc_meta({"state": "running", "pid": 8201, "pgid": 8201, "sid": 8201, "runToken": "tok-l"})
                on_proc_meta({"state": "drained", "runToken": "tok-l"})
                return workers_mod.WorkerRunOutcome(completed=False, exit_code=1, reason_code="task_cancelled")

            sched = scheduler_mod.DispatchScheduler(
                store,
                _RtA(),  # type: ignore[arg-type]
                root,
                clis={"opencode": workers_mod.HostCliInfo(role="opencode", configured=True, exe=sys.executable, status="ready")},
                worker_runner=_worker_launching_then_cancel_then_drain,
                incarnation_id="inc-1",
            )
            sched._execute_job(dc, threading.Event())
            self.assertEqual(detached_a, [str(wt_launch)])
            self.assertEqual(pruned_a, [str(wt_launch)], "Late post-cancel drain must prune cancelled worktree once mounts detach")
            self.assertNotIn(str(wt_pass), pruned_a, "Unmerged passed card worktree must remain preserved")

            # Case B: Restart recovery confirms drain on C_HOLD (pruned!) while preserving C_STILL_HELD & unmerged P_UNMERGED
            run_b = store.create_run(
                project_id="proj-r7-p2",
                title="restart-prune",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "P_UNM", "title": "p", "paths": ["u.py"], "eligibleRoles": ["kimicode"]},
                    {"cardId": "C_HOLD", "title": "h1", "paths": ["h1.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C_STILL", "title": "h2", "paths": ["h2.py"], "eligibleRoles": ["dsh"]},
                ],
                approval_mode="auto",
            )
            du = store.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
            dh1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            dh2 = store.claim_next_dispatch(available_roles={"dsh"}, incarnation_id="inc-1")
            assert du and dh1 and dh2
            wt_u, wt_h1, wt_h2 = root / "wt_u", root / "wt_h1", root / "wt_h2"
            for p_dir in (wt_u, wt_h1, wt_h2):
                p_dir.mkdir()
            store.mark_dispatch_runtime(du["dispatchId"], worktree_path=str(wt_u))
            store.finish_dispatch(du["dispatchId"], passed=True, commit_sha="unm123")
            store.mark_dispatch_runtime(
                dh1["dispatchId"], worktree_path=str(wt_h1), pid=8202, pgid=8202,
                proc_meta={"state": "running", "pid": 8202, "pgid": 8202, "sid": 8202, "runToken": "tok-h1"},
            )
            store.mark_dispatch_runtime(
                dh2["dispatchId"], worktree_path=str(wt_h2), pid=8203, pgid=8203,
                proc_meta={"state": "running", "pid": 8203, "pgid": 8203, "sid": 8203, "runToken": "tok-h2"},
            )
            pruned_b: list[str] = []

            class _RtB:
                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    pruned_b.append(str(worktree_path))

            store.cancel_run(run_b["taskRef"], runtime=_RtB(), prune=True)
            self.assertEqual(pruned_b, [])

            def _restart_selective_drain(item: dict) -> tuple[bool, list[int]]:
                if item.get("pgid") == 8202:
                    return True, [8202]
                return False, []

            rec, killed = store.recover_orphaned_dispatches(
                drain_orphan=_restart_selective_drain,
                current_incarnation_id="inc-2",
                runtime=_RtB(),
            )
            self.assertEqual(rec, 1)
            self.assertEqual(killed, [8202])
            self.assertEqual(pruned_b, [str(wt_h1)], "Restart recovery must prune newly drained worktree while skipping still-held and unmerged passed worktrees")

    def test_r8_crash_between_drained_and_finally_recovers_worktree_once(self) -> None:
        """P2 (R8): If process exits after persisting drained/drainHeld=false but before finally prunes, next startup recovers the existing cancelled worktree once (preserving held & unmerged passed) and subsequent startup skips already-removed paths."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            db_path = root / "teamup.sqlite3"
            store1 = TeamUpStore(db_path)
            store1.create_project(name="p-r8", workspace_path=str(repo), project_id="proj-r8")
            run = store1.create_run(
                project_id="proj-r8",
                title="crash-between-drained-and-finally",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "P_UNM", "title": "passed", "paths": ["p.py"], "eligibleRoles": ["kimicode"]},
                    {"cardId": "C_DRAINED", "title": "drained-before-crash", "paths": ["c1.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C_HELD", "title": "still-held", "paths": ["c2.py"], "eligibleRoles": ["dsh"]},
                ],
                approval_mode="auto",
            )
            dp = store1.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
            d1 = store1.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            d2 = store1.claim_next_dispatch(available_roles={"dsh"}, incarnation_id="inc-1")
            assert dp and d1 and d2
            wt_p, wt_c1, wt_c2 = root / "wt_p", root / "wt_c1", root / "wt_c2"
            for d_path in (wt_p, wt_c1, wt_c2):
                d_path.mkdir()

            store1.mark_dispatch_runtime(dp["dispatchId"], worktree_path=str(wt_p))
            store1.finish_dispatch(dp["dispatchId"], passed=True, commit_sha="pass999")
            store1.mark_dispatch_runtime(
                d1["dispatchId"],
                worktree_path=str(wt_c1),
                proc_meta={"state": "launching", "runToken": "tok-c1", "workspace": str(wt_c1)},
                clear_pid=True,
            )
            store1.mark_dispatch_runtime(
                d2["dispatchId"],
                worktree_path=str(wt_c2),
                pid=8302,
                pgid=8302,
                proc_meta={"state": "running", "pid": 8302, "pgid": 8302, "sid": 8302, "runToken": "tok-c2"},
            )

            # Cancel while C_DRAINED is launching and C_HELD is running -> neither worktree pruned
            pruned_events: list[str] = []

            class _DeletingSpyRuntime:
                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    pruned_events.append(str(worktree_path))
                    shutil.rmtree(worktree_path, ignore_errors=True)

            spy = _DeletingSpyRuntime()
            store1.cancel_run(run["taskRef"], runtime=spy, prune=True)
            self.assertEqual(pruned_events, [])

            # Original worker registers running and then confirms drained/clear_pid=True,
            # then crashes BEFORE scheduler._execute_job finally runs!
            store1.mark_dispatch_runtime(
                d1["dispatchId"],
                pid=8301,
                pgid=8301,
                proc_meta={"state": "running", "pid": 8301, "pgid": 8301, "sid": 8301, "runToken": "tok-c1"},
            )
            store1.mark_dispatch_runtime(
                d1["dispatchId"],
                proc_meta={"state": "drained", "runToken": "tok-c1"},
                clear_pid=True,
            )

            # Restart #1 (inc-2): C_HELD still fails drain; C_DRAINED was already confirmed drained before crash -> MUST prune wt_c1 ONLY!
            store2 = TeamUpStore(db_path)
            rec2, killed2 = store2.recover_orphaned_dispatches(
                drain_orphan=lambda _item: (False, []),
                current_incarnation_id="inc-2",
                runtime=spy,
            )
            self.assertEqual((rec2, killed2), (0, []))
            self.assertEqual(pruned_events, [str(wt_c1)], "Startup #1 must prune already-drained cancelled worktree once")
            self.assertFalse(wt_c1.exists())
            self.assertTrue(wt_p.is_dir(), "Unmerged passed worktree must stay intact")
            self.assertTrue(wt_c2.is_dir(), "Still-held worktree must stay intact")

            # Restart #2 (inc-3): wt_c1 no longer exists on disk -> MUST NOT repeat prune calls!
            pruned_events.clear()
            store3 = TeamUpStore(db_path)
            store3.recover_orphaned_dispatches(
                drain_orphan=lambda _item: (False, []),
                current_incarnation_id="inc-3",
                runtime=spy,
            )
            self.assertEqual(pruned_events, [], "Startup #2 must NOT re-prune already-removed worktree")

    def test_r9_legacy_v040_cancelled_db_upgrade_protection_and_staged_prune(self) -> None:
        """P1 (R9) + non-blocking per-path filter: legacy v0.4.0 cancelled rows (pid=7701, pgid=NULL, proc_meta_json=NULL) are never blindly killed or pruned (solo or alongside drained sibling), and staged multi-restart releases never re-prune already-removed sibling paths."""
        from contextlib import closing
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            db_path = root / "legacy_upgrade.sqlite3"
            store = TeamUpStore(db_path)
            store.create_project(name="p-r9", workspace_path=str(repo), project_id="proj-r9")

            # Case 1: Single-card legacy v0.4.0 cancelled row (status='cancelled', pid=7701, pgid=NULL, proc_meta_json=NULL)
            run_solo = store.create_run(
                project_id="proj-r9",
                title="legacy-v040-solo",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[{"cardId": "L1", "title": "legacy", "paths": ["l1.py"], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            dl1 = store.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="v040-inc")
            assert dl1 is not None
            wt_solo = root / "wt_legacy_solo"
            wt_solo.mkdir()
            store.mark_dispatch_runtime(dl1["dispatchId"], worktree_path=str(wt_solo), pid=7701)
            store.cancel_run(run_solo["taskRef"], prune=False)
            # Simulate exact v0.4.0 DB schema state (pgid=NULL, proc_meta_json=NULL, pid=7701)
            with closing(sqlite3.connect(db_path)) as raw_conn:
                raw_conn.execute(
                    "UPDATE dispatches SET pid = 7701, pgid = NULL, proc_meta_json = NULL, "
                    "reason_code = 'task_cancelled' WHERE dispatch_id = ?",
                    (dl1["dispatchId"],),
                )
                raw_conn.commit()

            pruned: list[str] = []
            drain_calls: list[dict] = []

            class _DeletingSpy:
                def prune_worktree(self, *, repo_path, worktree_path, branch_name=""):
                    pruned.append(str(worktree_path))
                    shutil.rmtree(worktree_path, ignore_errors=True)

            spy = _DeletingSpy()
            store_up = TeamUpStore(db_path)
            store_up.recover_orphaned_dispatches(
                drain_orphan=lambda item: (drain_calls.append(item) or (False, [])),
                current_incarnation_id="v050-inc-1",
                runtime=spy,
            )
            self.assertEqual(drain_calls, [], "Legacy v0.4.0 cancelled PID must NOT be blindly killed/probed")
            self.assertEqual(pruned, [], "Legacy v0.4.0 unverified cancelled worktree MUST NOT enter pruner")
            self.assertTrue(wt_solo.is_dir())

            # Case 2: Same cancelled run with legacy unverified L_LEG + confirmed-drained sibling C_OK -> ONLY C_OK pruned!
            run_sib = store_up.create_run(
                project_id="proj-r9",
                title="legacy-plus-sibling",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "L_LEG", "title": "legacy", "paths": ["s1.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C_OK", "title": "drained", "paths": ["s2.py"], "eligibleRoles": ["kimicode"]},
                ],
                approval_mode="auto",
            )
            ds1 = store_up.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="v040-inc")
            ds2 = store_up.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="v050-inc-1")
            assert ds1 and ds2
            wt_leg, wt_ok = root / "wt_sib_leg", root / "wt_sib_ok"
            wt_leg.mkdir()
            wt_ok.mkdir()
            store_up.mark_dispatch_runtime(ds1["dispatchId"], worktree_path=str(wt_leg), pid=7702)
            store_up.mark_dispatch_runtime(
                ds2["dispatchId"], worktree_path=str(wt_ok), pid=7703, pgid=7703,
                proc_meta={"state": "running", "pid": 7703, "pgid": 7703, "sid": 7703, "runToken": "tok-ok"},
            )
            store_up.cancel_run(run_sib["taskRef"], prune=False)
            with closing(sqlite3.connect(db_path)) as raw_conn:
                raw_conn.execute(
                    "UPDATE dispatches SET pid = 7702, pgid = NULL, proc_meta_json = NULL, "
                    "reason_code = 'task_cancelled' WHERE dispatch_id = ?",
                    (ds1["dispatchId"],),
                )
                raw_conn.commit()
            store_up.mark_dispatch_runtime(
                ds2["dispatchId"],
                proc_meta={"state": "drained", "runToken": "tok-ok"},
                clear_pid=True,
            )

            pruned.clear()
            store_up2 = TeamUpStore(db_path)
            store_up2.recover_orphaned_dispatches(
                drain_orphan=lambda _item: (False, []),
                current_incarnation_id="v050-inc-2",
                runtime=spy,
            )
            self.assertEqual(pruned, [str(wt_ok)], "Drained sibling C_OK prunes while legacy L_LEG stays protected")
            self.assertFalse(wt_ok.exists())
            self.assertTrue(wt_leg.is_dir())

            # Case 3: Staged multi-restart drain release (P passed + C1 drained first + C2 drained later):
            # Startup #1 prunes [C1], Startup #2 prunes [], Startup #3 prunes ONLY [C2] (no repeat call on C1!), Startup #4 prunes [].
            db_staged = root / "staged.sqlite3"
            st1 = TeamUpStore(db_staged)
            st1.create_project(name="p-stg", workspace_path=str(repo), project_id="proj-stg")
            run_stg = st1.create_run(
                project_id="proj-stg",
                title="staged-release",
                scope="s",
                lead_role="codex",
                base_commit="abc123",
                cards=[
                    {"cardId": "P", "title": "passed", "paths": ["p.py"], "eligibleRoles": ["kimicode"]},
                    {"cardId": "C1", "title": "c1", "paths": ["c1.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "C2", "title": "c2", "paths": ["c2.py"], "eligibleRoles": ["dsh"]},
                ],
                approval_mode="auto",
            )
            dp = st1.claim_next_dispatch(available_roles={"kimicode"}, incarnation_id="inc-1")
            dc1 = st1.claim_next_dispatch(available_roles={"opencode"}, incarnation_id="inc-1")
            dc2 = st1.claim_next_dispatch(available_roles={"dsh"}, incarnation_id="inc-1")
            assert dp and dc1 and dc2
            wt_p, wt_c1, wt_c2 = root / "stg_p", root / "stg_c1", root / "stg_c2"
            for d_dir in (wt_p, wt_c1, wt_c2):
                d_dir.mkdir()
            st1.mark_dispatch_runtime(dp["dispatchId"], worktree_path=str(wt_p))
            st1.finish_dispatch(dp["dispatchId"], passed=True, commit_sha="p123")
            st1.mark_dispatch_runtime(
                dc1["dispatchId"], worktree_path=str(wt_c1), pid=8801, pgid=8801,
                proc_meta={"state": "running", "pid": 8801, "pgid": 8801, "sid": 8801, "runToken": "tok-s1"},
            )
            st1.mark_dispatch_runtime(
                dc2["dispatchId"], worktree_path=str(wt_c2), pid=8802, pgid=8802,
                proc_meta={"state": "running", "pid": 8802, "pgid": 8802, "sid": 8802, "runToken": "tok-s2"},
            )
            st1.cancel_run(run_stg["taskRef"], prune=False)
            st1.mark_dispatch_runtime(dc1["dispatchId"], proc_meta={"state": "drained", "runToken": "tok-s1"}, clear_pid=True)

            pruned.clear()
            TeamUpStore(db_staged).recover_orphaned_dispatches(
                drain_orphan=lambda _i: (False, []), current_incarnation_id="inc-2", runtime=spy,
            )
            self.assertEqual(pruned, [str(wt_c1)])

            pruned.clear()
            TeamUpStore(db_staged).recover_orphaned_dispatches(
                drain_orphan=lambda _i: (False, []), current_incarnation_id="inc-3", runtime=spy,
            )
            self.assertEqual(pruned, [])

            pruned.clear()
            TeamUpStore(db_staged).recover_orphaned_dispatches(
                drain_orphan=lambda item: (True, [8802]) if item.get("pgid") == 8802 else (False, []),
                current_incarnation_id="inc-4",
                runtime=spy,
            )
            self.assertEqual(pruned, [str(wt_c2)], "Startup #3 must prune ONLY C2 without re-invoking pruner on already-removed C1")

            pruned.clear()
            TeamUpStore(db_staged).recover_orphaned_dispatches(
                drain_orphan=lambda _i: (False, []), current_incarnation_id="inc-5", runtime=spy,
            )
            self.assertEqual(pruned, [])
            self.assertTrue(wt_p.is_dir(), "Unmerged passed card P stays intact across all restarts")


if __name__ == "__main__":
    unittest.main()
