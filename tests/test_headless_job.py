import ctypes
from ctypes import wintypes as win
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from trisession.headless_job import (
    JobLaunchUnstarted,
    _effective_stall_timeout,
    _evaluate_active_grace,
    run_headless_process,
)


@unittest.skipUnless(os.name == "nt", "requires Windows Job Objects")
class HeadlessJobTests(unittest.TestCase):
    def test_reports_stdout_stderr_and_exit_code(self):
        with tempfile.TemporaryDirectory() as path:
            command = [sys.executable, "-I", "-B", "-c",
                       "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]
            result = run_headless_process(command, Path(path), timeout=10)
            self.assertEqual((result.status, result.exit_code, result.stdout.strip(), result.stderr.strip()),
                             ("exited", 3, b"out", b"err"))

    def test_invalid_executable_confirms_no_child_was_created(self):
        with tempfile.TemporaryDirectory() as path:
            with self.assertRaises(JobLaunchUnstarted) as raised:
                run_headless_process([str(Path(path) / "missing.exe")], Path(path), timeout=5)
            self.assertEqual(raised.exception.winerror, 2)

    def test_prelaunch_kernel_setup_fails_with_no_child_receipt(self):
        with tempfile.TemporaryDirectory() as path:
            for operation in ("CreateJobObjectW", "FindFirstChangeNotificationW", "SetInformationJobObject"):
                with self.subTest(operation=operation):
                    kernel = Mock()
                    getattr(kernel, operation).side_effect = OSError("fixture")
                    with patch("trisession.headless_job._kernel", return_value=kernel):
                        with self.assertRaises(JobLaunchUnstarted):
                            run_headless_process([sys.executable], Path(path), timeout=5, stall_timeout=1)
                    kernel.CreateProcessW.assert_not_called()

    def test_inactivity_watch_observes_worktree_without_stdout(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            command = [sys.executable, "-I", "-B", "-c", "import time; time.sleep(6)"]
            self.assertEqual(run_headless_process(command, root, timeout=5, stall_timeout=0.7).status, "stalled")
            writer = ("import time; from pathlib import Path; p=Path('activity.txt'); "
                      "[(p.write_text(str(i)),time.sleep(0.25)) for i in range(6)]")
            outcome = run_headless_process([*command[:-1], writer], root, timeout=6, stall_timeout=1.1)
            self.assertEqual((outcome.status, outcome.stdout, (root / "activity.txt").read_text()), ("exited", b"", "5"))

    def test_timeout_and_parent_exit_leave_no_running_descendant(self):
        with tempfile.TemporaryDirectory() as path:
            for terminal, tail in (("timeout", "time.sleep(12)"), ("exited", "pass")):
                with self.subTest(terminal=terminal):
                    child = [sys.executable, "-I", "-B", "-c", "import time; time.sleep(12)"]
                    command = [sys.executable, "-I", "-B", "-c",
                               f"import sys,subprocess,time; c=subprocess.Popen({child!r},"
                               f"creationflags={subprocess.CREATE_NO_WINDOW}); print(c.pid,flush=True); {tail}"]
                    result = run_headless_process(command, Path(path), timeout=3)
                    self.assertEqual(result.status, terminal)
                    pid = int(result.stdout)
                    api = ctypes.WinDLL("kernel32", use_last_error=True)
                    api.OpenProcess.argtypes = [win.DWORD, win.BOOL, win.DWORD]
                    api.OpenProcess.restype = win.HANDLE
                    api.WaitForSingleObject.argtypes = [win.HANDLE, win.DWORD]
                    api.WaitForSingleObject.restype = win.DWORD
                    api.CloseHandle.argtypes = [win.HANDLE]
                    handle = api.OpenProcess(0x00100000, False, pid)
                    if handle:
                        try:
                            self.assertEqual(api.WaitForSingleObject(handle, 5000), 0)
                        finally:
                            api.CloseHandle(handle)
                    else:
                        self.assertEqual(ctypes.get_last_error(), 87)

    def test_ignore_stderr_activity_stalls_despite_stderr_noise(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            noisy_stderr = (
                "import sys, time\n"
                "for _ in range(40):\n"
                "    print('ZCode Built-in skipped (not-due)', file=sys.stderr, flush=True)\n"
                "    time.sleep(0.1)\n"
            )
            cmd = [sys.executable, "-I", "-B", "-c", noisy_stderr]
            seen = []
            res = run_headless_process(
                cmd,
                root,
                timeout=6,
                stall_timeout=0.7,
                ignore_stderr_activity=True,
                on_output=lambda label, chunk: seen.append(label),
            )
            self.assertEqual(res.status, "stalled")
            self.assertIn("stderr", seen)

            # Default ignore_stderr_activity=False keeps backward compatibility (stderr counts as IO)
            short_stderr = (
                "import sys, time\n"
                "for _ in range(16):\n"
                "    print('keepalive', file=sys.stderr, flush=True)\n"
                "    time.sleep(0.1)\n"
            )
            res_default = run_headless_process(
                [sys.executable, "-I", "-B", "-c", short_stderr],
                root,
                timeout=6,
                stall_timeout=1.0,
                on_output=lambda _l, _c: None,
            )
            self.assertEqual(res_default.status, "exited")

    def test_drain_observed_output_reads_buffered_bytes_before_cancel_check(self):
        from contextlib import ExitStack
        import msvcrt
        import threading
        import time
        from trisession.headless_job import _drain_observed_output, _kernel

        # 1) Already-buffered background_wait must be delivered to observer BEFORE cancelled() fires
        with ExitStack() as stack:
            r_out, w_out = os.pipe()
            wo = stack.enter_context(os.fdopen(w_out, "wb", buffering=0))
            ro = stack.enter_context(os.fdopen(r_out, "rb", buffering=0))
            r_err, w_err = os.pipe()
            we = stack.enter_context(os.fdopen(w_err, "wb", buffering=0))
            re_ = stack.enter_context(os.fdopen(r_err, "rb", buffering=0))

            payload = b'{"type":"background_wait","jobs":[{"id":"j1"}]}\n'
            wo.write(payload)
            state = {"seen_bg": False}

            def observer(label, chunk):
                if label == "stdout" and b"background_wait" in chunk:
                    state["seen_bg"] = True

            captured = (bytearray(), bytearray())
            within = _drain_observed_output(
                [ro, re_], captured, 1024 * 1024, observer,
                cancelled=lambda: not state["seen_bg"],
            )
            self.assertTrue(within)
            self.assertTrue(state["seen_bg"])
            self.assertEqual(bytes(captured[0]), payload)

            # 2) Continuous stdout flood under external cancel stops at 64 KiB AND still drains stderr
            flood = b"x" * (72 * 1024)
            we.write(b"err-tail\n")

            def _writer():
                try:
                    wo.write(flood)
                except OSError:
                    pass

            writer_thread = threading.Thread(target=_writer, daemon=True)
            writer_thread.start()
            try:
                api = _kernel()
                ro_handle = msvcrt.get_osfhandle(ro.fileno())
                deadline = time.monotonic() + 2.0
                avail = win.DWORD()
                while time.monotonic() < deadline:
                    if api.PeekNamedPipe(ro_handle, None, 0, None, ctypes.byref(avail), None) and avail.value >= 4096:
                        break
                    time.sleep(0.01)
                captured2 = (bytearray(), bytearray())
                within2 = _drain_observed_output(
                    [ro, re_], captured2, 1024 * 1024, lambda _l, _c: None,
                    cancelled=lambda: True,
                )
                self.assertTrue(within2)
                self.assertEqual(len(captured2[0]), 64 * 1024)
                self.assertEqual(bytes(captured2[1]), b"err-tail\n")
            finally:
                ro.close()
                writer_thread.join(timeout=2)

    def test_drain_per_stream_budget_independent_of_cancel_preserves_stderr(self):
        import io
        from trisession.headless_job import _drain_observed_output

        # Codex P2-2 counterexample: stdout=128 KiB, stderr=1 B, total limit=96 KiB, cancelled=False
        # Single call must cap stdout at 64 KiB and still drain stderr=1 B without tripping output_limit.
        class _FakeStream(io.BytesIO):
            def __init__(self, data: bytes, fd: int):
                super().__init__(data)
                self._fd = fd

            def fileno(self) -> int:
                return self._fd

        s_out = _FakeStream(b"A" * (128 * 1024), 101)
        s_err = _FakeStream(b"E", 102)
        streams = {101: s_out, 102: s_err}

        class _FakeApi:
            def PeekNamedPipe(self, handle, _buf, _sz, _read, avail_ptr, _left):
                st = streams[handle]
                rem = len(st.getbuffer()) - st.tell()
                ctypes.cast(avail_ptr, ctypes.POINTER(win.DWORD)).contents.value = rem
                return 1

        captured = (bytearray(), bytearray())
        with patch("msvcrt.get_osfhandle", side_effect=lambda fd: fd):
            within = _drain_observed_output(
                [s_out, s_err], captured, 96 * 1024, lambda _l, _c: None,
                api=_FakeApi(), cancelled=lambda: False,
            )
            self.assertTrue(within)
            self.assertEqual(len(captured[0]), 64 * 1024)
            self.assertEqual(bytes(captured[1]), b"E")

            # Second pass hits total 96 KiB limit once remaining drops to 0 with unread stdout bytes
            within2 = _drain_observed_output(
                [s_out, s_err], captured, 96 * 1024, lambda _l, _c: None,
                api=_FakeApi(), cancelled=lambda: False,
            )
            self.assertFalse(within2)
            self.assertEqual(len(captured[0]) + len(captured[1]), 96 * 1024)
            self.assertEqual(bytes(captured[1]), b"E")


class HeadlessWindowsTimingTests(unittest.TestCase):
    def test_effective_stall_timeout_never_shortens_long_stall_for_active_cpu(self):
        for cpu_grace_active in (False, True):
            effective = _effective_stall_timeout(
                480.0, waiting_bg=False, cpu_grace_active=cpu_grace_active)
            for elapsed in (449.0, 450.0, 479.0):
                self.assertFalse(elapsed >= effective, (cpu_grace_active, elapsed, effective))
            self.assertTrue(480.0 >= effective, (cpu_grace_active, effective))

    def test_effective_stall_timeout_grace_and_waiting_bg(self):
        self.assertEqual(_effective_stall_timeout(300.0, waiting_bg=False, cpu_grace_active=True), 450.0)
        self.assertEqual(_effective_stall_timeout(300.0, waiting_bg=False, cpu_grace_active=False), 300.0)
        for stall_timeout, expected in ((300.0, 300.0), (480.0, 300.0), (120.0, 120.0)):
            for cpu_grace_active in (False, True):
                self.assertEqual(
                    _effective_stall_timeout(
                        stall_timeout, waiting_bg=True, cpu_grace_active=cpu_grace_active),
                    expected,
                )

    def test_grace_active_unifies_cpu_and_io_idle_window(self):
        kwargs = dict(
            soft_deadline=600.0,
            hard_deadline=1500.0,
            active_grace_seconds=900.0,
            grace_idle_timeout=90.0,
            grace_active=True,
            fs_changes=1,
            activity_output_size=0,
            last_io_activity=500.0,
            windows_cpu=True,
            last_cpu_activity=700.0,
            last_cpu_seconds=5.0,
        )
        for now in (729.0, 731.0, 789.0):
            timed_out, grace_active, entered = _evaluate_active_grace(now=now, **kwargs)
            self.assertFalse(timed_out, now)
            self.assertTrue(grace_active)
            self.assertFalse(entered)
        timed_out, grace_active, entered = _evaluate_active_grace(now=790.1, **kwargs)
        self.assertTrue(timed_out)


class HeadlessActiveGraceTests(unittest.TestCase):
    def test_active_progress_extends_soft_timeout_and_reports_grace(self):
        stdout_script = (
            "import time\n"
            "for i in range(28):\n"
            "    print(i, flush=True)\n"
            "    time.sleep(0.05)\n"
        )
        file_script = (
            "import time\n"
            "from pathlib import Path\n"
            "p = Path('activity.txt')\n"
            "for i in range(28):\n"
            "    p.write_text(str(i))\n"
            "    time.sleep(0.05)\n"
        )
        for label, script in (("stdout", stdout_script), ("file", file_script)):
            with self.subTest(source=label), tempfile.TemporaryDirectory() as path:
                events = []
                result = run_headless_process(
                    [sys.executable, "-I", "-B", "-c", script],
                    Path(path),
                    timeout=1.0,
                    active_grace_seconds=2.5,
                    grace_idle_timeout=0.5,
                    on_progress=events.append,
                )
                self.assertEqual((result.status, result.exit_code), ("exited", 0))
                grace_reports = [e for e in events if e.get("timeoutGraceActive") is True]
                self.assertTrue(grace_reports)
                self.assertTrue(all("graceRemainingSec" in e for e in grace_reports))
                self.assertTrue(all(e["graceRemainingSec"] >= 0.0 for e in grace_reports))

    def test_silent_process_times_out_at_soft_deadline_without_grace(self):
        with tempfile.TemporaryDirectory() as path:
            events = []
            started = time.monotonic()
            result = run_headless_process(
                [sys.executable, "-I", "-B", "-c", "import time; time.sleep(5)"],
                Path(path),
                timeout=0.5,
                active_grace_seconds=2.5,
                grace_idle_timeout=0.5,
                on_progress=events.append,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.status, "timeout")
            self.assertLess(elapsed, 2.0)
            self.assertFalse([e for e in events if e.get("timeoutGraceActive")])

    def test_grace_stops_after_idle_exceeds_grace_idle_timeout(self):
        script = (
            "import time\n"
            "end = time.monotonic() + 0.9\n"
            "while time.monotonic() < end:\n"
            "    print('working', flush=True)\n"
            "    time.sleep(0.05)\n"
            "time.sleep(5)\n"
        )
        with tempfile.TemporaryDirectory() as path:
            events = []
            started = time.monotonic()
            result = run_headless_process(
                [sys.executable, "-I", "-B", "-c", script],
                Path(path),
                timeout=0.6,
                active_grace_seconds=2.5,
                grace_idle_timeout=0.4,
                on_progress=events.append,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.status, "timeout")
            self.assertLess(elapsed, 2.4)
            self.assertTrue(any(e.get("timeoutGraceActive") is True for e in events))

    def test_waiting_background_blocks_active_grace(self):
        script = (
            "import time\n"
            "for i in range(100):\n"
            "    print(i, flush=True)\n"
            "    time.sleep(0.05)\n"
        )
        with tempfile.TemporaryDirectory() as path:
            events = []
            started = time.monotonic()
            result = run_headless_process(
                [sys.executable, "-I", "-B", "-c", script],
                Path(path),
                timeout=0.6,
                active_grace_seconds=2.5,
                grace_idle_timeout=0.5,
                is_waiting_background=lambda: True,
                on_progress=events.append,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.status, "timeout")
            self.assertLess(elapsed, 2.0)
            self.assertFalse([e for e in events if e.get("timeoutGraceActive")])

    def test_active_process_still_stopped_at_hard_deadline(self):
        script = (
            "import time\n"
            "for i in range(100):\n"
            "    print(i, flush=True)\n"
            "    time.sleep(0.05)\n"
        )
        with tempfile.TemporaryDirectory() as path:
            events = []
            started = time.monotonic()
            result = run_headless_process(
                [sys.executable, "-I", "-B", "-c", script],
                Path(path),
                timeout=0.5,
                active_grace_seconds=0.6,
                grace_idle_timeout=0.4,
                on_progress=events.append,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.status, "timeout")
            self.assertGreaterEqual(elapsed, 0.8)
            self.assertLess(elapsed, 2.2)
            self.assertTrue(any(e.get("timeoutGraceActive") is True for e in events))

    def test_invalid_grace_parameters_raise_value_error(self):
        with tempfile.TemporaryDirectory() as path:
            for kwargs in (
                {"active_grace_seconds": -0.1},
                {"active_grace_seconds": 1800.1},
                {"active_grace_seconds": True},
                {"active_grace_seconds": float("nan")},
                {"grace_idle_timeout": 0.0},
                {"grace_idle_timeout": -1.0},
                {"grace_idle_timeout": 600.1},
                {"grace_idle_timeout": True},
                {"grace_idle_timeout": float("nan")},
            ):
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        run_headless_process(
                            [sys.executable, "-I", "-B", "-c", "pass"],
                            Path(path),
                            timeout=1.0,
                            **kwargs,
                        )
