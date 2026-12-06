"""Medium-IL desktop supervisor for Team up workbench board and headless runner.

Runs detached from IDE/terminal job objects (typically via the locked TeamUpDesktop
Windows Scheduled Task) and restarts kimi_board.py / headless_desktop.py with bounded
exponential backoff if either process exits unexpectedly.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.admin_auth import active_console_session_id, get_current_windows_token_identity

_TAG_RE = re.compile(r"^TeamUpR9SixProd-([a-f0-9]{8})$")
_BACKOFF_STEPS = (2.0, 4.0, 8.0, 15.0, 30.0)
_STABLE_UPTIME_SECONDS = 60.0
_STOP_POLL_MS = 500

_ERROR_ALREADY_EXISTS = 183
_WAIT_OBJECT_0 = 0
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def _validate_production_root(raw_root: str) -> tuple[Path, str]:
    common = os.environ.get("ProgramData") or r"C:\ProgramData"
    full = Path(os.path.abspath(raw_root))
    match = _TAG_RE.fullmatch(full.name)
    if (
        os.path.normcase(str(full.parent)) != os.path.normcase(os.path.abspath(common))
        or not match
        or not full.is_dir()
    ):
        raise ValueError("Installed Team up production root is required.")
    try:
        st = os.lstat(full)
        if getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError("Reparse point production root is rejected.")
    except OSError as exc:
        raise ValueError("Production root could not be verified.") from exc
    return full, match.group(1)


def _mutex_name(tag: str) -> str:
    return f"Local\\TeamUpDesktopSupervisor-{tag}"


def _stop_event_name(tag: str) -> str:
    return f"Local\\TeamUpDesktopSupervisorStop-{tag}"


def _win32_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenMutexW.restype = wintypes.HANDLE
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenEventW.restype = wintypes.HANDLE
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL
    k32.ResetEvent.argtypes = [wintypes.HANDLE]
    k32.ResetEvent.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k32.ReleaseMutex.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def signal_stop(tag: str) -> bool:
    if os.name != "nt":
        return False
    k32 = _win32_kernel32()
    handle = k32.OpenEventW(_EVENT_MODIFY_STATE | _SYNCHRONIZE, False, _stop_event_name(tag))
    if not handle:
        return False
    try:
        return bool(k32.SetEvent(handle))
    finally:
        k32.CloseHandle(handle)


def _named_mutex_exists(name: str) -> bool:
    if os.name != "nt" or not name:
        return False
    k32 = _win32_kernel32()
    handle = k32.OpenMutexW(_SYNCHRONIZE, False, name)
    if not handle:
        return False
    k32.CloseHandle(handle)
    return True


def _child_specs(root: Path) -> list[tuple[str, str | list[str], Path, bool, str | None]]:
    public = root / "public"
    client = public / "client"
    python_exe = client / "runtime" / "python.exe"
    if not python_exe.is_file():
        raise ValueError("Client Python runtime is missing.")
    board_script = client / "window" / "kimi_board.py"
    board_extra = " --enable-pinned-lead-cli" if (
        (public / "headless-runner.json").is_file() or (public / "lead-cli-pins.json").is_file()
    ) else ""
    board_cmd = (
        f'"{python_exe}" -I -S -B "{board_script}" --shared-config-dir "{public}" --detach-console{board_extra}'
    )
    specs: list[tuple[str, str | list[str], Path, bool, str | None]] = [("board", board_cmd, client, False, None)]
    if (public / "headless-runner.json").is_file():
        headless_script = client / "scripts" / "headless_desktop.py"
        headless_cmd = f'"{python_exe}" -I -S -B "{headless_script}" --public "{public}"'
        mutex_tag = hashlib.sha256(str(public.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        specs.append(("headless", headless_cmd, client, True, f"Local\\TeamUpHeadlessRunner-{mutex_tag}"))
    return specs


class _ManagedChild:
    def __init__(
        self,
        name: str,
        cmd: str | list[str],
        cwd: Path,
        require_active_console: bool,
        external_mutex_name: str | None = None,
    ) -> None:
        self.name = name
        self.cmd = cmd
        self.cwd = cwd
        self.require_active_console = require_active_console
        self.external_mutex_name = external_mutex_name
        self.proc: subprocess.Popen | None = None
        self.started_at: float = 0.0
        self.next_start_at: float = 0.0
        self.backoff_idx: int = 0

    def ensure(self, now: float, *, console_active: bool) -> None:
        if self.proc is not None:
            rc = self.proc.poll()
            if rc is None:
                if now - self.started_at >= _STABLE_UPTIME_SECONDS:
                    self.backoff_idx = 0
                return
            uptime = now - self.started_at
            self.proc = None
            if uptime >= _STABLE_UPTIME_SECONDS:
                self.backoff_idx = 0
            delay = _BACKOFF_STEPS[min(self.backoff_idx, len(_BACKOFF_STEPS) - 1)]
            self.backoff_idx = min(self.backoff_idx + 1, len(_BACKOFF_STEPS) - 1)
            self.next_start_at = now + delay
        if self.require_active_console and not console_active:
            return
        if self.external_mutex_name and _named_mutex_exists(self.external_mutex_name):
            return
        if now < self.next_start_at:
            return
        flags = (_CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                cwd=str(self.cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            self.started_at = now
        except OSError:
            delay = _BACKOFF_STEPS[min(self.backoff_idx, len(_BACKOFF_STEPS) - 1)]
            self.backoff_idx = min(self.backoff_idx + 1, len(_BACKOFF_STEPS) - 1)
            self.next_start_at = now + delay

    def terminate(self, timeout: float = 5.0) -> None:
        proc = self.proc
        self.proc = None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.SubprocessError):
                pass
        except OSError:
            pass


def _require_medium_desktop_session() -> int:
    token = get_current_windows_token_identity()
    if (
        token.source != "windows_process_token"
        or not token.identity_complete
        or token.integrity_level != "Medium"
        or token.elevated is not False
        or token.is_admin is not False
        or token.ui_access is not False
        or token.session_id < 1
    ):
        raise ValueError("Desktop supervisor must run at Medium IL in an interactive desktop session.")
    return int(token.session_id)


def run_supervisor(root: Path, tag: str) -> int:
    session_id = _require_medium_desktop_session()
    specs = _child_specs(root)
    k32 = _win32_kernel32()
    mutex = k32.CreateMutexW(None, True, _mutex_name(tag))
    if not mutex:
        return 1
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        k32.CloseHandle(mutex)
        return 0
    stop_event = k32.CreateEventW(None, True, False, _stop_event_name(tag))
    if not stop_event:
        k32.ReleaseMutex(mutex)
        k32.CloseHandle(mutex)
        return 1
    k32.ResetEvent(stop_event)

    stop_requested = False

    def _on_signal(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True
        k32.SetEvent(stop_event)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    children = [_ManagedChild(name, cmd, cwd, req_console, ext_mutex) for name, cmd, cwd, req_console, ext_mutex in specs]
    try:
        while not stop_requested:
            if k32.WaitForSingleObject(stop_event, 0) == _WAIT_OBJECT_0:
                break
            console_active = active_console_session_id() == session_id
            now = time.monotonic()
            for child in children:
                if stop_requested or k32.WaitForSingleObject(stop_event, 0) == _WAIT_OBJECT_0:
                    stop_requested = True
                    break
                child.ensure(now, console_active=console_active)
            if stop_requested or k32.WaitForSingleObject(stop_event, _STOP_POLL_MS) == _WAIT_OBJECT_0:
                break
    finally:
        for child in reversed(children):
            child.terminate()
        k32.CloseHandle(stop_event)
        k32.ReleaseMutex(mutex)
        k32.CloseHandle(mutex)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team up Medium-IL desktop supervisor")
    parser.add_argument("--root", required=True, help="Installed TeamUpR9SixProd-<tag> root directory")
    parser.add_argument("--signal-stop", action="store_true", help="Signal running supervisor for this root to stop")
    args = parser.parse_args(argv)
    root, tag = _validate_production_root(args.root)
    if args.signal_stop:
        signal_stop(tag)
        return 0
    return run_supervisor(root, tag)


if __name__ == "__main__":
    raise SystemExit(main())
