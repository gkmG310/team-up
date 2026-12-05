import ctypes
from ctypes import wintypes as win
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from trisession.headless_job import JobLaunchUnstarted, run_headless_process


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
