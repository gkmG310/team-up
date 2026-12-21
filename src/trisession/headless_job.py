"""Bound the lifetime and output of a headless CLI process tree (Windows Job Objects + POSIX process groups)."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass
import itertools
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any

if os.name == "nt":
    from ctypes import wintypes as win
else:
    win = None

_ERROR_MODE_LOCK = threading.Lock()
_CHILD_ERROR_MODE = 0x0001 | 0x0002 | 0x8000  # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX

try:
    from teamupd.keep_awake import (
        DEFAULT_WAKE_JUMP_THRESHOLD_SEC,
        WAKE_GRACE_SEC,
        WakeJumpDetector,
    )
except Exception:  # pragma: no cover - trisession stays importable standalone without teamupd
    DEFAULT_WAKE_JUMP_THRESHOLD_SEC = 15.0
    WAKE_GRACE_SEC = 120.0

    class WakeJumpDetector:  # type: ignore[no-redef]
        """Lightweight fallback matching teamupd.keep_awake.WakeJumpDetector."""

        def __init__(
            self,
            wall_fn=None,
            mono_fn=None,
            jump_threshold_sec=DEFAULT_WAKE_JUMP_THRESHOLD_SEC,
            grace_sec=WAKE_GRACE_SEC,
            max_total_grace_sec=WAKE_GRACE_SEC * 2,
        ):
            self._wall_fn = wall_fn if wall_fn is not None else (lambda: time.time())
            self._mono_fn = mono_fn if mono_fn is not None else (lambda: time.monotonic())
            self._jump_threshold_sec = float(jump_threshold_sec)
            self._grace_sec = float(grace_sec)
            self.max_total_grace_sec = max(0.0, float(max_total_grace_sec))
            self.total_grace_granted = 0.0
            self._last_wall: float | None = None
            self._last_mono: float | None = None
            self._grace_until = float("-inf")

        def observe(self, *, max_expected_interval_sec=None) -> bool:
            now_wall = float(self._wall_fn())
            now_mono = float(self._mono_fn())
            if self._last_wall is None or self._last_mono is None:
                self._last_wall = now_wall
                self._last_mono = now_mono
                return False
            wall_delta = now_wall - self._last_wall
            mono_delta = now_mono - self._last_mono
            self._last_wall = now_wall
            self._last_mono = now_mono
            jumped = (wall_delta - mono_delta) >= self._jump_threshold_sec
            if max_expected_interval_sec is not None:
                threshold = max(
                    self._jump_threshold_sec,
                    float(max_expected_interval_sec) + self._jump_threshold_sec,
                )
                if wall_delta >= threshold:
                    jumped = True
            if jumped:
                base = max(now_mono, self._grace_until)
                requested = max(0.0, now_mono + self._grace_sec - base)
                remaining_budget = max(0.0, self.max_total_grace_sec - self.total_grace_granted)
                granted = min(requested, remaining_budget)
                if granted > 0.0:
                    self._grace_until = base + granted
                    self.total_grace_granted += granted
            return jumped

        def in_wake_grace(self, now_mono=None) -> bool:
            now = float(self._mono_fn()) if now_mono is None else float(now_mono)
            return now < self._grace_until

        def grace_remaining(self, now_mono=None) -> float:
            now = float(self._mono_fn()) if now_mono is None else float(now_mono)
            return max(0.0, self._grace_until - now)


def _make_wake_detector():
    try:
        return WakeJumpDetector()
    except Exception:
        return None


def _wake_observe(detector, *, max_expected_interval_sec: float) -> bool:
    if detector is None:
        return False
    try:
        return bool(detector.observe(max_expected_interval_sec=max_expected_interval_sec))
    except Exception:
        return False


def _in_wake_grace(detector, now_mono: float | None = None) -> bool:
    if detector is None:
        return False
    try:
        if now_mono is None:
            return bool(detector.in_wake_grace())
        try:
            return bool(detector.in_wake_grace(now_mono))
        except TypeError:
            return bool(detector.in_wake_grace())
    except Exception:
        return False


def _wake_total_grace_granted(detector) -> float:
    if detector is None:
        return 0.0
    try:
        raw = getattr(detector, "total_grace_granted", None)
    except Exception:
        raw = None
    if raw is not None:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(value) or value < 0.0:
            return 0.0
        return value
    try:
        return WAKE_GRACE_SEC if _in_wake_grace(detector) else 0.0
    except Exception:
        return 0.0


def _wake_hard_deadline_reached(
    now: float,
    hard_deadline: float,
    effective_hard_deadline: float,
    in_wake_grace: bool,
) -> bool:
    return now >= effective_hard_deadline or (now >= hard_deadline and not in_wake_grace)


class JobLaunchUnstarted(OSError):
    """Process creation failed before Windows returned a child process handle."""

    def __init__(self, error):
        super().__init__("headless child process was not created")
        self.winerror = getattr(error, "winerror", None)


class JobDrainUnverified(OSError):
    """The process tree could still hold handles to its work directory."""


if os.name == "nt":
    class _StartupInfo(ctypes.Structure):
        _fields_ = [
            ("size", win.DWORD), ("reserved", win.LPWSTR), ("desktop", win.LPWSTR), ("title", win.LPWSTR),
            *[(name, win.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")],
            ("show", win.WORD), ("reserved_size", win.WORD), ("reserved_bytes", ctypes.c_void_p),
            ("stdin", win.HANDLE), ("stdout", win.HANDLE), ("stderr", win.HANDLE),
        ]


    class _StartupInfoEx(ctypes.Structure):
        _fields_ = [("info", _StartupInfo), ("attributes", ctypes.c_void_p)]


    class _SecurityCapabilities(ctypes.Structure):
        _fields_ = [("appcontainer", ctypes.c_void_p), ("capabilities", ctypes.c_void_p),
                    ("capability_count", win.DWORD), ("reserved", win.DWORD)]


    class _ProcessInfo(ctypes.Structure):
        _fields_ = [("process", win.HANDLE), ("thread", win.HANDLE), ("pid", win.DWORD), ("tid", win.DWORD)]


    class _BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong), ("flags", win.DWORD),
                    ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t), ("active", win.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", win.DWORD), ("scheduling", win.DWORD)]


    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", _BasicLimits), ("io", ctypes.c_ulonglong * 6),
                    ("process_mem", ctypes.c_size_t), ("job_mem", ctypes.c_size_t),
                    ("peak_process_mem", ctypes.c_size_t), ("peak_job_mem", ctypes.c_size_t)]


    class _Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_longlong * 4), ("faults", win.DWORD), ("processes", win.DWORD),
                    ("active", win.DWORD), ("terminated", win.DWORD)]


@dataclass(frozen=True)
class HeadlessProcessResult:
    status: str
    exit_code: int
    stdout: bytes
    stderr: bytes
    elapsed_sec: float | None = None
    grace_entered: bool = False


def _validate_grace_params(active_grace_seconds: float, grace_idle_timeout: float) -> tuple[float, float]:
    for name, value in (
        ("active_grace_seconds", active_grace_seconds),
        ("grace_idle_timeout", grace_idle_timeout),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a finite number")
    active = float(active_grace_seconds)
    idle = float(grace_idle_timeout)
    if not math.isfinite(active) or not (0.0 <= active <= 1800.0):
        raise ValueError("active_grace_seconds must be in [0, 1800]")
    if not math.isfinite(idle) or not (0.0 < idle <= 600.0):
        raise ValueError("grace_idle_timeout must be in (0, 600]")
    return active, idle


def _compute_grace_deadlines(loop_started: float, timeout: float, active_grace_seconds: float) -> tuple[float, float]:
    soft_deadline = loop_started + timeout
    hard_deadline = min(loop_started + 3600.0, soft_deadline + max(0.0, float(active_grace_seconds)))
    return soft_deadline, hard_deadline


def _effective_stall_timeout(stall_timeout: float, *, waiting_bg: bool, cpu_grace_active: bool) -> float:
    stall = float(stall_timeout)
    if waiting_bg:
        return min(stall, 300.0)
    if cpu_grace_active:
        return max(stall, min(stall * 1.5, 450.0))
    return stall


def _evaluate_active_grace(
    *,
    now: float,
    soft_deadline: float,
    hard_deadline: float,
    active_grace_seconds: float,
    grace_idle_timeout: float,
    grace_active: bool,
    fs_changes: int,
    activity_output_size: int,
    last_io_activity: float,
    is_waiting_background=None,
    windows_cpu: bool = False,
    last_cpu_activity: float = 0.0,
    last_cpu_seconds: float = 0.0,
) -> tuple[bool, bool, bool]:
    """Pure soft-deadline grace decision: (timeout_now, grace_active, entered_grace)."""
    if now < soft_deadline:
        return False, grace_active, False
    if active_grace_seconds <= 0 or now >= hard_deadline:
        return True, grace_active, False
    waiting_bg = False
    if is_waiting_background is not None:
        try:
            waiting_bg = bool(is_waiting_background())
        except Exception:
            waiting_bg = False
    has_progress = (fs_changes > 0) or (activity_output_size > 0)
    idle = float(grace_idle_timeout)
    if windows_cpu and last_cpu_seconds >= 0.25:
        last_activity = max(last_io_activity, last_cpu_activity)
    else:
        last_activity = last_io_activity
    if grace_active:
        has_recent_activity = (now - last_activity) <= idle
    else:
        has_recent_io = (now - last_io_activity) <= idle
        has_recent_cpu = (
            windows_cpu
            and last_cpu_seconds >= 0.25
            and (now - last_cpu_activity) <= min(30.0, idle)
        )
        has_recent_activity = has_recent_io or has_recent_cpu
    if not waiting_bg and has_progress and has_recent_activity:
        return False, True, not grace_active
    return True, grace_active, False


def _grace_progress_fields(grace_active: bool, hard_deadline: float, now: float) -> dict[str, Any]:
    if not grace_active:
        return {}
    return {
        "timeoutGraceActive": True,
        "graceRemainingSec": round(max(0.0, hard_deadline - now), 1),
    }


def _kernel():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = win.HANDLE
    word = win.DWORD
    pointer = ctypes.c_void_p
    signatures = {
        "CreateJobObjectW": (handle, pointer, win.LPCWSTR),
        "OpenJobObjectW": (handle, word, win.BOOL, win.LPCWSTR),
        "SetInformationJobObject": (win.BOOL, handle, ctypes.c_int, pointer, word),
        "QueryInformationJobObject": (win.BOOL, handle, ctypes.c_int, pointer, word, pointer),
        "InitializeProcThreadAttributeList": (win.BOOL, pointer, word, word, ctypes.POINTER(ctypes.c_size_t)),
        "UpdateProcThreadAttribute": (win.BOOL, pointer, word, ctypes.c_size_t, pointer, ctypes.c_size_t,
                                     pointer, pointer),
        "DeleteProcThreadAttributeList": (None, pointer),
        "CreateProcessW": (win.BOOL, win.LPCWSTR, win.LPWSTR, pointer, pointer, win.BOOL, word, pointer,
                            win.LPCWSTR, ctypes.POINTER(_StartupInfoEx), ctypes.POINTER(_ProcessInfo)),
        "ResumeThread": (word, handle),
        "WaitForSingleObject": (word, handle, word),
        "GetExitCodeProcess": (win.BOOL, handle, ctypes.POINTER(word)),
        "GetProcessTimes": (
            win.BOOL,
            handle,
            ctypes.POINTER(win.FILETIME),
            ctypes.POINTER(win.FILETIME),
            ctypes.POINTER(win.FILETIME),
            ctypes.POINTER(win.FILETIME),
        ),
        "TerminateJobObject": (win.BOOL, handle, word),
        "CloseHandle": (win.BOOL, handle),
        "FindFirstChangeNotificationW": (handle, win.LPCWSTR, win.BOOL, word),
        "FindNextChangeNotification": (win.BOOL, handle),
        "FindCloseChangeNotification": (win.BOOL, handle),
        "SetErrorMode": (word, word),
        "PeekNamedPipe": (win.BOOL, handle, pointer, word, pointer, ctypes.POINTER(word), pointer),
    }
    for name, (result, *parameters) in signatures.items():
        call = getattr(api, name)
        call.restype = result
        call.argtypes = parameters
    return api


def _checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _build_unicode_env_block(env: Mapping[str, str]):
    entries: list[tuple[str, str]] = []
    for raw_key, raw_val in env.items():
        if not isinstance(raw_key, str) or not isinstance(raw_val, str):
            raise ValueError("environment keys and values must be strings")
        if not raw_key or "\0" in raw_key or "\0" in raw_val or "=" in raw_key[1:]:
            raise ValueError("invalid Windows environment entry")
        entries.append((raw_key, raw_val))
    entries.sort(key=lambda item: item[0].upper())
    payload = ("\0".join(f"{k}={v}" for k, v in entries) + "\0\0") if entries else "\0\0"
    return ctypes.create_string_buffer(payload.encode("utf-16-le"))


def _create_suspended(api, job, argv, workspace, streams, process, env=None, appcontainer=None,
                      use_default_desktop=False):
    import msvcrt

    handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in streams]
    startup = _StartupInfoEx()
    startup.info.size = ctypes.sizeof(startup)
    if use_default_desktop:
        startup.info.desktop = r"WinSta0\Default"
    startup.info.flags = 0x100  # STARTF_USESTDHANDLES
    startup.info.stdin, startup.info.stdout, startup.info.stderr = handles
    size = ctypes.c_size_t()
    count = 3 if appcontainer is not None else 2
    api.InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    _checked(api.InitializeProcThreadAttributeList(attributes, count, 0, ctypes.byref(size)))
    env_block = _build_unicode_env_block(env) if env is not None else None
    try:
        allowed = (win.HANDLE * len(handles))(*handles)
        startup.attributes = ctypes.addressof(attributes)
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        _checked(api.UpdateProcThreadAttribute(attributes, 0, 0x20002, allowed, ctypes.sizeof(allowed), None, None))
        jobs = (win.HANDLE * 1)(job)
        # PROC_THREAD_ATTRIBUTE_JOB_LIST enrolls the child before it can outlive this broker.
        _checked(api.UpdateProcThreadAttribute(attributes, 0, 0x2000D, jobs, ctypes.sizeof(jobs), None, None))
        if appcontainer is not None:
            capability = _SecurityCapabilities(appcontainer.pointer, None, 0, 0)
            _checked(api.UpdateProcThreadAttribute(attributes, 0, 0x20009, ctypes.byref(capability),
                                                  ctypes.sizeof(capability), None, None))
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        flags = 0x4 | 0x08000000 | 0x00080000  # SUSPENDED, NO_WINDOW, EXTENDED_STARTUPINFO_PRESENT
        if env_block is not None:
            flags |= 0x00000400  # CREATE_UNICODE_ENVIRONMENT
        # Windows CreateProcessW inherits the process-wide error mode (SetErrorMode),
        # NOT SetThreadErrorMode. Serialize SetErrorMode around CreateProcessW so every
        # child inherits SEM_NOGPFAULTERRORBOX without racing sibling worker threads.
        with _ERROR_MODE_LOCK:
            prev_error_mode = api.SetErrorMode(_CHILD_ERROR_MODE)
            try:
                _checked(api.CreateProcessW(argv[0], command, None, None, True, flags, env_block,
                                            str(workspace), ctypes.byref(startup), ctypes.byref(process)))
            finally:
                api.SetErrorMode(prev_error_mode)
    finally:
        for handle in handles:
            os.set_handle_inheritable(handle, False)
        api.DeleteProcThreadAttributeList(attributes)


def _job_accounting(api, job):
    counters = _Accounting()
    _checked(api.QueryInformationJobObject(job, 1, ctypes.byref(counters), ctypes.sizeof(counters), None))
    cpu_seconds = max(0.0, (int(counters.times[0]) + int(counters.times[1])) / 10_000_000.0)
    return counters.active, cpu_seconds


def _active_processes(api, job):
    return _job_accounting(api, job)[0]


def job_has_exited(name: str) -> bool:
    api = _kernel()
    job = api.OpenJobObjectW(0x0004, False, name)  # JOB_OBJECT_QUERY
    if not job:
        error = ctypes.get_last_error()
        if error == 2:
            return True
        raise ctypes.WinError(error)
    api.CloseHandle(job)
    return False


@contextmanager
def _output_streams(observer):
    """Use pipes only for callers that need live observations."""
    with ExitStack() as stack:
        if observer is None:
            yield tuple(stack.enter_context(tempfile.TemporaryFile()) for _ in range(2)), ()
            return
        readers, writers = [], []
        for _ in range(2):
            read_fd, write_fd = os.pipe()
            readers.append(stack.enter_context(os.fdopen(read_fd, "rb", buffering=0)))
            writers.append(stack.enter_context(os.fdopen(write_fd, "wb", buffering=0)))
        yield writers, readers


def _drain_observed_output(
    readers, captured, limit, observer, *, api=None, cancelled=None, per_stream_budget=64 * 1024
):
    """Read only already-available bytes with fair per-stream budget and never exceed limit."""
    import msvcrt

    del cancelled
    peek = api.PeekNamedPipe if api is not None else _kernel().PeekNamedPipe
    remaining = limit - sum(map(len, captured))
    for index, (label, reader) in enumerate(zip(("stdout", "stderr"), readers)):
        handle = msvcrt.get_osfhandle(reader.fileno())
        drained = 0
        while True:
            count = win.DWORD()
            if not peek(handle, None, 0, None, ctypes.byref(count), None):
                if ctypes.get_last_error() in (109, 233):  # Child closed its pipe.
                    break
                raise ctypes.WinError(ctypes.get_last_error())
            if not count.value:
                break
            if not remaining:
                return False
            if per_stream_budget is not None and drained >= per_stream_budget:
                break
            step = min(count.value, remaining, 4096)
            if per_stream_budget is not None:
                step = min(step, per_stream_budget - drained)
            chunk = reader.read(step)
            if not chunk:
                break
            captured[index].extend(chunk)
            remaining -= len(chunk)
            drained += len(chunk)
            observer(label, chunk)
    return True


@dataclass
class _ActiveHeadlessJob:
    entry_id: int
    pid: int
    start_ticks: int | None
    run_token: str
    done_event: threading.Event
    drained_ok: bool | None = None


_ACTIVE_JOBS_LOCK = threading.Lock()
_ACTIVE_JOBS: dict[int, _ActiveHeadlessJob] = {}
_RECENT_JOB_RECEIPTS: deque[_ActiveHeadlessJob] = deque(maxlen=256)
_UNVERIFIED_JOB_RECEIPTS: deque[_ActiveHeadlessJob] = deque(maxlen=2048)
_NEXT_JOB_ENTRY_ID = itertools.count(1)


def _read_process_start_ticks_from_handle(api: Any, process_handle: Any) -> int | None:
    if os.name != "nt" or not process_handle:
        return None
    try:
        ct = win.FILETIME()
        et = win.FILETIME()
        kt = win.FILETIME()
        ut = win.FILETIME()
        if not api.GetProcessTimes(
            process_handle,
            ctypes.byref(ct),
            ctypes.byref(et),
            ctypes.byref(kt),
            ctypes.byref(ut),
        ):
            return None
        ticks = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
        return ticks if ticks > 0 else None
    except Exception:
        return None


def _job_entry_matches(
    entry: _ActiveHeadlessJob,
    *,
    pid: int | None,
    start_ticks: int | None,
    run_token: str,
) -> bool:
    if run_token and entry.run_token and run_token != entry.run_token:
        return False
    if start_ticks is not None and entry.start_ticks is not None and start_ticks != entry.start_ticks:
        return False
    if run_token and entry.run_token == run_token:
        return True
    if pid is not None and entry.pid == pid:
        return True
    return False


def _job_entry_strong_match(
    entry: _ActiveHeadlessJob,
    *,
    pid: int | None,
    start_ticks: int | None,
    run_token: str,
) -> bool:
    if run_token and entry.run_token and run_token != entry.run_token:
        return False
    if start_ticks is not None and entry.start_ticks is not None and start_ticks != entry.start_ticks:
        return False
    if run_token and entry.run_token == run_token and (pid is None or entry.pid == pid):
        return True
    if pid is not None and entry.pid == pid and start_ticks is not None and entry.start_ticks == start_ticks:
        return True
    return False


def _evaluate_completed_job_receipts(
    *,
    pid_val: int | None,
    ticks_val: int | None,
    tok: str,
) -> str:
    """Evaluate completed receipts (caller must hold `_ACTIVE_JOBS_LOCK`)."""
    best_ok_id = -1
    for entry in _RECENT_JOB_RECEIPTS:
        if entry.drained_ok is True and _job_entry_strong_match(
            entry, pid=pid_val, start_ticks=ticks_val, run_token=tok
        ):
            if entry.entry_id > best_ok_id:
                best_ok_id = entry.entry_id
    best_bad_id = -1
    for entry in _UNVERIFIED_JOB_RECEIPTS:
        if entry.drained_ok is False and _job_entry_matches(
            entry, pid=pid_val, start_ticks=ticks_val, run_token=tok
        ):
            if entry.entry_id > best_bad_id:
                best_bad_id = entry.entry_id
    if best_ok_id > best_bad_id and best_ok_id >= 0:
        return "drained"
    if best_bad_id >= 0:
        return "unverified"
    return "not_found"


def wait_in_process_headless_job_drain(
    *,
    pid: int | None,
    start_ticks: int | None = None,
    run_token: str = "",
    timeout_sec: float = 2.0,
) -> str:
    """Wait for an in-process Windows Job Object's authoritative `_stop_and_wait` receipt.

    Returns 'drained' | 'unverified' | 'not_found'.
    Weak active matches may only defer/wait; unlocking ALWAYS requires a strong receipt match
    evaluated via `_evaluate_completed_job_receipts` after any wait completes.
    """
    if os.name != "nt":
        return "not_found"
    tok = str(run_token or "").strip()
    pid_val = pid if type(pid) is int and pid > 0 else None
    ticks_val = start_ticks if type(start_ticks) is int and start_ticks > 0 else None
    if pid_val is None and not tok:
        return "not_found"
    raw_wait = max(0.0, float(timeout_sec))
    if not math.isfinite(raw_wait):
        raw_wait = 86400.0
    deadline = time.monotonic() + min(raw_wait, 86400.0)
    waited_on_active = False
    while True:
        with _ACTIVE_JOBS_LOCK:
            active_matches = [
                entry
                for entry in _ACTIVE_JOBS.values()
                if _job_entry_matches(entry, pid=pid_val, start_ticks=ticks_val, run_token=tok)
            ]
            if len(active_matches) > 1:
                return "unverified"
            if len(active_matches) == 1:
                target = active_matches[0]
                waited_on_active = True
            else:
                res = _evaluate_completed_job_receipts(
                    pid_val=pid_val,
                    ticks_val=ticks_val,
                    tok=tok,
                )
                if res == "not_found" and waited_on_active:
                    # Never fall through from a weak-matched wait into bare-PID gone unlock.
                    return "unverified"
                return res
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not target.done_event.wait(remaining):
            return "unverified"


def _stop_and_wait(api, job, process):
    deadline = time.monotonic() + 5
    try:
        if _active_processes(api, job):
            _checked(api.TerminateJobObject(job, 1))
            while _active_processes(api, job):
                if time.monotonic() >= deadline:
                    raise OSError("headless process tree did not stop")
                time.sleep(0.02)
        wait = api.WaitForSingleObject(process, max(0, int((deadline - time.monotonic()) * 1000)))
        if wait == 258:
            raise OSError("headless process did not finish exiting")
        if wait != 0:
            raise ctypes.WinError(ctypes.get_last_error())
    except OSError as exc:
        raise JobDrainUnverified("headless process tree stop not verified") from exc


_FS_SKIP_DIRS = frozenset((
    ".git", "node_modules", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".tox", "target", "dist", "build",
))


def _workspace_fs_fingerprint(
    workspace: Path,
    *,
    max_entries: int = 2000,
    max_scan_sec: float = 0.15,
) -> tuple[int, int, int]:
    """Bounded BFS no-follow directory tree fingerprint (count, total_size, mtime_xor)."""
    count = 0
    total_size = 0
    mtime_xor = 0
    queue: deque[Path] = deque([workspace])
    scan_deadline = time.monotonic() + max_scan_sec if max_scan_sec > 0 else float("inf")
    while queue and count < max_entries:
        if time.monotonic() >= scan_deadline:
            break
        cur = queue.popleft()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.name in _FS_SKIP_DIRS:
                        continue
                    count += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total_size += int(getattr(st, "st_size", 0))
                    mtime_xor ^= int(getattr(st, "st_mtime_ns", 0))
                    if entry.is_dir(follow_symlinks=False) and count < max_entries:
                        queue.append(Path(entry.path))
                    if count >= max_entries or (count % 128 == 0 and time.monotonic() >= scan_deadline):
                        break
        except OSError:
            continue
    return (count, total_size, mtime_xor)


class _WorkspaceScanCursor:
    """Rotating chunked BFS scanner covering the entire worktree across ticks without starving the event loop."""

    def __init__(self, workspace: Path, *, chunk_entries: int = 1000, max_scan_sec: float = 0.15) -> None:
        self.workspace = workspace
        self.chunk_entries = max(64, int(chunk_entries))
        self.max_scan_sec = max(0.02, float(max_scan_sec))
        self._queue: deque[Path] = deque([workspace])
        self._cur_entries: list[Any] = []
        self._cur_offset: int = 0
        self._prev_meta: dict[str, tuple[int, int]] = {}
        self._epoch_seen: set[str] = set()
        self._seeded = False
        self._incomplete_epoch = False

    def step(self, *, full_sweep: bool = False, max_total_sec: float = 0.5) -> bool:
        """Advance scanning by one bounded chunk (or full sweep before declaring stall). Returns True if any FS change observed."""
        changed = False
        deadline = time.monotonic() + (max_total_sec if full_sweep else self.max_scan_sec)
        budget = 200_000 if full_sweep else self.chunk_entries
        scanned = 0

        if full_sweep and self._seeded:
            # Restart from root to cover the whole tree cleanly before stall verdict
            self._queue = deque([self.workspace])
            self._cur_entries = []
            self._cur_offset = 0
            self._epoch_seen.clear()

        while (self._cur_offset < len(self._cur_entries) or self._queue) and scanned < budget:
            if time.monotonic() >= deadline:
                break
            if self._cur_offset >= len(self._cur_entries):
                cur = self._queue.popleft()
                try:
                    with os.scandir(cur) as it:
                        self._cur_entries = [e for e in it if e.name not in _FS_SKIP_DIRS]
                    self._cur_offset = 0
                except OSError:
                    self._cur_entries = []
                    self._cur_offset = 0
                    continue

            while self._cur_offset < len(self._cur_entries) and scanned < budget:
                entry = self._cur_entries[self._cur_offset]
                self._cur_offset += 1
                scanned += 1
                key = entry.path
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                sig = (int(getattr(st, "st_size", 0)), int(getattr(st, "st_mtime_ns", 0)))
                self._epoch_seen.add(key)
                prev = self._prev_meta.get(key)
                if prev is None:
                    self._prev_meta[key] = sig
                    if self._seeded:
                        changed = True
                elif prev != sig:
                    self._prev_meta[key] = sig
                    changed = True
                try:
                    if entry.is_dir(follow_symlinks=False):
                        self._queue.append(Path(key))
                except OSError:
                    pass
                if scanned % 128 == 0 and time.monotonic() >= deadline:
                    break

        if self._cur_offset >= len(self._cur_entries) and not self._queue:
            # Completed a full pass of the worktree: detect deletions too
            if self._seeded and len(self._epoch_seen) < len(self._prev_meta):
                removed = [k for k in self._prev_meta if k not in self._epoch_seen]
                for k in removed:
                    self._prev_meta.pop(k, None)
                if removed:
                    changed = True
            self._seeded = True
            self._incomplete_epoch = False
            self._cur_entries = []
            self._cur_offset = 0
            self._queue = deque([self.workspace])
            self._epoch_seen.clear()
        else:
            self._incomplete_epoch = True
        return changed

    def verify_before_stall(
        self,
        *,
        deadline: float,
        cancelled: Callable[[], bool] | None = None,
        slice_sec: float = 0.15,
    ) -> tuple[bool, bool]:
        """Continue scanning from the current cursor without resetting until either a change is
        detected, a full worktree pass completes with zero changes, or deadline/cancel is hit.
        Returns (changed, completed_full_pass).
        """
        passes_needed = 2 if self._incomplete_epoch else 1
        passes_done = 0
        while passes_done < passes_needed:
            if cancelled is not None and cancelled():
                return False, False
            now = time.monotonic()
            if now >= deadline:
                return False, False
            budget_sec = min(slice_sec, max(0.01, deadline - now))
            was_incomplete = self._incomplete_epoch
            orig_max_scan = self.max_scan_sec
            try:
                self.max_scan_sec = budget_sec
                if self.step(full_sweep=False):
                    return True, False
            finally:
                self.max_scan_sec = orig_max_scan
            if not self._incomplete_epoch:
                passes_done += 1
                # If we started from root (was_incomplete == False), 1 pass covered 100% of entries.
                if not was_incomplete and passes_done >= 1:
                    break
        return False, True


def _read_linux_start_ticks(pid: int) -> int | None:
    """Return Linux /proc/<pid>/stat starttime (field 22, index 19 after ')') when available."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 1:].strip().split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _posix_group_active_state(pgid: int) -> str:
    """Return 'gone' | 'active' | 'unknown' for a POSIX process group.

    Fail-closed: never infer 'gone' from partial /proc visibility. Only return 'gone' when
    os.killpg(pgid, 0) raises ProcessLookupError (ESRCH) OR when killpg confirms the group
    exists and a complete, 100%-readable /proc scan positively confirms all members are 'Z'.
    """
    if type(pgid) is not int or pgid <= 0:
        return "gone"
    killpg_fn = getattr(os, "killpg", None)
    if killpg_fn is None:
        return "unknown"
    try:
        killpg_fn(pgid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "unknown"
    except OSError:
        return "unknown"

    # Kernel confirmed process group `pgid` exists right now.
    # On Linux, check whether every member in `pgid` is an unreaped zombie ('Z').
    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            saw_live = False
            saw_zombie = False
            unreadable_entries = 0
            with os.scandir(proc_root) as it:
                for entry in it:
                    if not entry.name.isdigit():
                        continue
                    try:
                        raw = Path(entry.path, "stat").read_text(encoding="ascii", errors="ignore")
                    except OSError:
                        unreadable_entries += 1
                        continue
                    rparen = raw.rfind(")")
                    if rparen < 0:
                        unreadable_entries += 1
                        continue
                    fields = raw[rparen + 1:].strip().split()
                    if len(fields) < 3:
                        unreadable_entries += 1
                        continue
                    state = fields[0]
                    try:
                        pgrp = int(fields[2])
                    except ValueError:
                        unreadable_entries += 1
                        continue
                    if pgrp == pgid:
                        if state != "Z":
                            saw_live = True
                            break
                        saw_zombie = True
            if saw_live:
                return "active"
            if saw_zombie and unreadable_entries == 0:
                return "gone"
            return "unknown"
        except OSError:
            return "unknown"
    return "active"


def _posix_group_alive(pgid: int) -> bool:
    return _posix_group_active_state(pgid) != "gone"


def _stop_posix_process_group(proc: subprocess.Popen[bytes], pgid: int | None) -> None:
    """Terminate an isolated POSIX process group (SIGTERM -> wait -> SIGKILL) and verify group drain."""
    own_pgid = None
    try:
        if hasattr(os, "getpgrp"):
            own_pgid = os.getpgrp()
    except OSError:
        own_pgid = None

    use_pgid = bool(pgid and pgid > 0 and pgid != own_pgid and hasattr(os, "killpg"))
    killpg_fn = getattr(os, "killpg", None)
    sigterm = getattr(signal, "SIGTERM", 15)
    sigkill = getattr(signal, "SIGKILL", 9)

    def _send(sig: int, *, force: bool = False) -> bool:
        """Returns False if target was already confirmed absent (ProcessLookupError)."""
        if use_pgid and killpg_fn is not None:
            try:
                killpg_fn(pgid, sig)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return False

    def _all_drained() -> bool:
        if proc.poll() is None:
            return False
        if use_pgid and pgid is not None and _posix_group_alive(pgid):
            return False
        return True

    if not _all_drained():
        sent_term = _send(sigterm, force=False)
        if sent_term:
            term_deadline = time.monotonic() + 2.0
            while time.monotonic() < term_deadline:
                if _all_drained():
                    break
                time.sleep(0.05)
        if not _all_drained():
            _send(sigkill, force=True)

    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        _send(sigkill, force=True)
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired as exc:
            raise JobDrainUnverified("POSIX headless process group stop not verified") from exc

    if use_pgid and pgid is not None and _posix_group_alive(pgid):
        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline and _posix_group_alive(pgid):
            time.sleep(0.05)
        if _posix_group_alive(pgid):
            raise JobDrainUnverified("POSIX headless process group stop not verified")


def _drain_posix_streams(
    streams: list[tuple[int, str, Any]],
    captured: list[bytearray],
    output_limit: int,
    on_output,
) -> bool:
    """Drain all remaining buffered bytes from closed/exited child pipes until EOF/EAGAIN or output_limit."""
    for idx, label, stream in streams:
        if stream is None:
            continue
        fd = stream.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                break
            if not chunk:
                break
            remaining = output_limit - (len(captured[0]) + len(captured[1]))
            if remaining < len(chunk):
                if remaining > 0:
                    part = chunk[:remaining]
                    captured[idx].extend(part)
                    if on_output is not None:
                        on_output(label, part)
                return False
            captured[idx].extend(chunk)
            if on_output is not None:
                on_output(label, chunk)
    return True


def _run_headless_process_posix(
    argv: list[str],
    workspace: Path,
    *,
    timeout: float,
    output_limit: int = 8 * 1024 * 1024,
    cancelled=None,
    env: Mapping[str, str] | None = None,
    on_output=None,
    stall_timeout: float | None = None,
    on_progress=None,
    is_waiting_background=None,
    no_fs_change_timeout: float | None = None,
    ignore_stderr_activity: bool = False,
    active_grace_seconds: float = 0.0,
    grace_idle_timeout: float = 90.0,
) -> HeadlessProcessResult:
    """POSIX implementation using `start_new_session=True`, `selectors` fair pipe draining, and `os.killpg`."""
    active_grace_seconds, grace_idle_timeout = _validate_grace_params(active_grace_seconds, grace_idle_timeout)
    deadline = time.monotonic() + timeout
    if cancelled is not None and cancelled():
        return HeadlessProcessResult("cancelled", 1, b"", b"")
    proc_env: dict[str, str] | None = None
    if env is not None:
        proc_env = {}
        for k, v in env.items():
            if not isinstance(k, str) or not isinstance(v, str) or "\x00" in k or "\x00" in v or "=" in k or not k:
                raise ValueError("invalid headless process environment")
            proc_env[k] = v

    # Allocate selector BEFORE spawning child so EMFILE fails cleanly before any child exists.
    try:
        sel = selectors.DefaultSelector()
    except OSError as exc:
        raise JobLaunchUnstarted(exc) from exc

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=proc_env,
            start_new_session=True,
        )
    except OSError as exc:
        try:
            sel.close()
        except Exception:
            pass
        raise JobLaunchUnstarted(exc) from exc

    pgid: int | None = proc.pid
    captured = [bytearray(), bytearray()]
    status = "exited"
    stopped = False
    stream_pairs: list[tuple[int, str, Any]] = [
        (idx, label, stream)
        for idx, (label, stream) in enumerate((("stdout", proc.stdout), ("stderr", proc.stderr)))
        if stream is not None
    ]
    try:
        try:
            if hasattr(os, "getpgid"):
                pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid

        for idx, label, stream in stream_pairs:
            if hasattr(os, "set_blocking"):
                try:
                    os.set_blocking(stream.fileno(), False)
                except OSError:
                    pass
            sel.register(stream, selectors.EVENT_READ, (idx, label))

        start_ticks = _read_linux_start_ticks(proc.pid)
        run_token = str((proc_env or {}).get("TEAMUP_RUN_TOKEN") or "")
        if on_progress is not None:
            try:
                on_progress({
                    "pid": int(proc.pid),
                    "pgid": int(pgid) if pgid is not None else int(proc.pid),
                    **({"startTicks": start_ticks} if start_ticks is not None else {}),
                    **({"runToken": run_token} if run_token else {}),
                    "cpuSeconds": 0.0,
                    "fsChanges": 0,
                    "outputBytes": 0,
                    "elapsedSec": 0.0,
                })
            except Exception:
                pass

        loop_started = time.monotonic()
        soft_deadline, hard_deadline = _compute_grace_deadlines(loop_started, timeout, active_grace_seconds)
        grace_active = False
        grace_ever_entered = False
        last_io_activity = loop_started
        last_activity_output_size = 0
        last_progress_report = loop_started
        last_fs_poll = loop_started
        watch_fs = stall_timeout is not None or no_fs_change_timeout is not None or active_grace_seconds > 0
        fs_scanner = _WorkspaceScanCursor(workspace) if watch_fs else None
        if fs_scanner is not None:
            fs_scanner.step(full_sweep=False)
        fs_changes = 0
        zero_progress_warned = False
        waiting_bg_since: float | None = None
        poll_interval = 0.1
        wake_detector = _make_wake_detector()
        effective_hard_deadline = hard_deadline

        while True:
            now_top = time.monotonic()
            wake_jump_top = _wake_observe(
                wake_detector, max_expected_interval_sec=max(5.0, poll_interval * 5)
            )
            wake_total_grace = _wake_total_grace_granted(wake_detector)
            effective_hard_deadline = hard_deadline + min(WAKE_GRACE_SEC, wake_total_grace)
            in_wake_grace = _in_wake_grace(wake_detector, now_top)
            if wake_jump_top and in_wake_grace:
                last_io_activity = now_top
                last_fs_poll = now_top
                waiting_bg_since = None
            remaining_sec = hard_deadline - now_top
            if _wake_hard_deadline_reached(
                now_top, hard_deadline, effective_hard_deadline, in_wake_grace
            ):
                status = "timeout"
                break
            if in_wake_grace:
                select_bound = effective_hard_deadline - now_top
            else:
                select_bound = remaining_sec
            select_timeout = min(poll_interval, select_bound) if select_bound > 0 else poll_interval
            events = sel.select(timeout=select_timeout)
            limit_hit = False
            for key, _ in events:
                idx, label = key.data
                stream = key.fileobj
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    try:
                        sel.unregister(stream)
                    except (KeyError, ValueError):
                        pass
                    continue
                remaining = output_limit - (len(captured[0]) + len(captured[1]))
                if remaining < len(chunk):
                    if remaining > 0:
                        part = chunk[:remaining]
                        captured[idx].extend(part)
                        if on_output is not None:
                            on_output(label, part)
                    limit_hit = True
                    break
                captured[idx].extend(chunk)
                if on_output is not None:
                    on_output(label, chunk)

            stdout_size = len(captured[0])
            output_size = stdout_size + len(captured[1])
            activity_output_size = stdout_size if ignore_stderr_activity else output_size

            if limit_hit:
                status = "output_limit"
                break
            if cancelled is not None and cancelled():
                status = "cancelled"
                break
            now = time.monotonic()
            wake_jump = _wake_observe(
                wake_detector, max_expected_interval_sec=max(5.0, poll_interval * 5)
            )
            wake_total_grace = _wake_total_grace_granted(wake_detector)
            effective_hard_deadline = hard_deadline + min(WAKE_GRACE_SEC, wake_total_grace)
            in_wake_grace = _in_wake_grace(wake_detector, now)
            if wake_jump and in_wake_grace:
                last_io_activity = now
                last_fs_poll = now
                waiting_bg_since = None
            output_changed = activity_output_size != last_activity_output_size
            if output_changed:
                last_io_activity = now
                last_activity_output_size = activity_output_size
            changed_fs = False
            if (active_grace_seconds > 0 and fs_scanner is not None
                    and now >= soft_deadline and not grace_active):
                last_fs_poll = now
                if fs_scanner.step(full_sweep=False):
                    fs_changes += 1
                    changed_fs = True
                    last_io_activity = now
                now = time.monotonic()
            timed_out, grace_active, entered_grace = _evaluate_active_grace(
                now=now,
                soft_deadline=soft_deadline,
                hard_deadline=hard_deadline,
                active_grace_seconds=active_grace_seconds,
                grace_idle_timeout=grace_idle_timeout,
                grace_active=grace_active,
                fs_changes=fs_changes,
                activity_output_size=activity_output_size,
                last_io_activity=last_io_activity,
                is_waiting_background=is_waiting_background,
            )
            if grace_active or entered_grace:
                grace_ever_entered = True
            if _wake_hard_deadline_reached(
                now, hard_deadline, effective_hard_deadline, in_wake_grace
            ) or (timed_out and not in_wake_grace):
                status = "timeout"
                break
            if proc.poll() is not None:
                break

            if fs_scanner is not None and (now - last_fs_poll) >= 0.5:
                last_fs_poll = now
                if fs_scanner.step(full_sweep=False):
                    fs_changes += 1
                    changed_fs = True
                now = time.monotonic()
                if changed_fs:
                    last_io_activity = now
                timed_out, grace_active, entered = _evaluate_active_grace(
                    now=now,
                    soft_deadline=soft_deadline,
                    hard_deadline=hard_deadline,
                    active_grace_seconds=active_grace_seconds,
                    grace_idle_timeout=grace_idle_timeout,
                    grace_active=grace_active,
                    fs_changes=fs_changes,
                    activity_output_size=activity_output_size,
                    last_io_activity=last_io_activity,
                    is_waiting_background=is_waiting_background,
                )
                entered_grace = entered_grace or entered
                if grace_active or entered_grace:
                    grace_ever_entered = True
                in_wake_grace = _in_wake_grace(wake_detector, now)
                if _wake_hard_deadline_reached(
                    now, hard_deadline, effective_hard_deadline, in_wake_grace
                ) or (timed_out and not in_wake_grace):
                    status = "timeout"
                    break

            if on_progress is not None and (entered_grace or changed_fs or now - last_progress_report >= 2.0):
                last_progress_report = now
                try:
                    on_progress({
                        "pid": int(proc.pid),
                        "pgid": int(pgid) if pgid is not None else int(proc.pid),
                        **({"startTicks": start_ticks} if start_ticks is not None else {}),
                        **({"runToken": run_token} if run_token else {}),
                        "cpuSeconds": 0.0,
                        "fsChanges": fs_changes,
                        "outputBytes": output_size,
                        "elapsedSec": round(now - loop_started, 1),
                        **({"zeroProgressWarning": True} if zero_progress_warned and fs_changes == 0 else {}),
                        **_grace_progress_fields(grace_active, hard_deadline, now),
                    })
                except Exception:
                    pass

            if (no_fs_change_timeout is not None and fs_changes == 0
                    and (now - loop_started) >= no_fs_change_timeout
                    and not in_wake_grace):
                sweep_changed = False
                sweep_done = True
                if fs_scanner is not None:
                    sweep_changed, sweep_done = fs_scanner.verify_before_stall(deadline=hard_deadline, cancelled=cancelled)
                if sweep_changed:
                    fs_changes += 1
                    last_io_activity = time.monotonic()
                elif cancelled is not None and cancelled():
                    status = "cancelled"
                    break
                elif _wake_hard_deadline_reached(
                    time.monotonic(),
                    hard_deadline,
                    effective_hard_deadline,
                    _in_wake_grace(wake_detector),
                ):
                    status = "timeout"
                    break
                elif sweep_done:
                    if not zero_progress_warned:
                        zero_progress_warned = True
                        if on_progress is not None:
                            try:
                                on_progress({
                                    "pid": int(proc.pid),
                                    "pgid": int(pgid) if pgid is not None else int(proc.pid),
                                    **({"startTicks": start_ticks} if start_ticks is not None else {}),
                                    **({"runToken": run_token} if run_token else {}),
                                    "cpuSeconds": 0.0,
                                    "fsChanges": 0,
                                    "outputBytes": output_size,
                                    "elapsedSec": round(now - loop_started, 1),
                                    "zeroProgressWarning": True,
                                    **_grace_progress_fields(grace_active, hard_deadline, now),
                                })
                            except Exception:
                                pass
                    base_nf = float(no_fs_change_timeout)
                    idle_window = min(120.0, base_nf * 0.5, float(stall_timeout) if stall_timeout is not None else base_nf)
                    io_idle = (now - last_io_activity) >= idle_window
                    if io_idle or (now - loop_started) >= base_nf * 3.0:
                        status = "zero_progress_stalled"
                        break

            if stall_timeout is not None and not in_wake_grace:
                silent_for = now - last_io_activity
                waiting_bg = False
                if is_waiting_background is not None:
                    try:
                        waiting_bg = bool(is_waiting_background())
                    except Exception:
                        waiting_bg = False
                if changed_fs or not waiting_bg:
                    waiting_bg_since = None
                elif waiting_bg_since is None:
                    waiting_bg_since = last_io_activity
                stall_due = (
                    (waiting_bg and waiting_bg_since is not None and (now - waiting_bg_since) >= min(float(stall_timeout), 300.0))
                    or (not waiting_bg and silent_for >= float(stall_timeout))
                )
                if stall_due:
                    # Continue from current cursor without resetting until full pass completes or change/timeout/cancel occurs.
                    sweep_changed = False
                    sweep_done = True
                    if fs_scanner is not None:
                        sweep_changed, sweep_done = fs_scanner.verify_before_stall(deadline=hard_deadline, cancelled=cancelled)
                    if sweep_changed:
                        fs_changes += 1
                        last_io_activity = time.monotonic()
                        waiting_bg_since = None
                    elif cancelled is not None and cancelled():
                        status = "cancelled"
                        break
                    elif _wake_hard_deadline_reached(
                        time.monotonic(),
                        hard_deadline,
                        effective_hard_deadline,
                        _in_wake_grace(wake_detector),
                    ):
                        status = "timeout"
                        break
                    elif sweep_done:
                        status = "stalled"
                        break

        child_ended_at = time.monotonic()
        child_elapsed = round(max(0.0, child_ended_at - loop_started), 1)
        stopped = True
        _stop_posix_process_group(proc, pgid)
        if status == "exited":
            if not _drain_posix_streams(stream_pairs, captured, output_limit, on_output):
                status = "output_limit"
    except BaseException:
        if not stopped:
            stopped = True
            _stop_posix_process_group(proc, pgid)
        raise
    finally:
        try:
            sel.close()
        except Exception:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    raw_rc = proc.returncode
    if raw_rc is None:
        exit_code = 1
    elif raw_rc < 0:
        exit_code = 128 + abs(int(raw_rc))
    else:
        exit_code = int(raw_rc)
    if status != "exited" and exit_code == 0:
        exit_code = 1
    return HeadlessProcessResult(
        status, exit_code, bytes(captured[0]), bytes(captured[1]),
        elapsed_sec=child_elapsed, grace_entered=grace_ever_entered,
    )


def run_headless_process(argv: list[str], workspace: Path, *, timeout: float,
                         output_limit: int = 8 * 1024 * 1024, cancelled=None,
                         env: Mapping[str, str] | None = None, appcontainer=None, job_name: str | None = None,
                         on_output=None, stall_timeout: float | None = None,
                         on_progress=None, is_waiting_background=None,
                         no_fs_change_timeout: float | None = None,
                         use_default_desktop: bool = False,
                         ignore_stderr_activity: bool = False,
                         active_grace_seconds: float = 0.0,
                         grace_idle_timeout: float = 90.0) -> HeadlessProcessResult:
    """Run an approved command after enrolling it in an OS-isolated process tree."""
    active_grace_seconds, grace_idle_timeout = _validate_grace_params(active_grace_seconds, grace_idle_timeout)
    if (not argv or not Path(argv[0]).is_absolute() or not workspace.is_absolute()
            or not 0 < timeout <= 3600 or not 0 < output_limit <= 64 * 1024 * 1024
            or (use_default_desktop and appcontainer is not None)
            or (os.name != "nt" and appcontainer is not None)
            or (env is not None and not isinstance(env, Mapping))
            or (on_output is not None and not callable(on_output))
            or (on_progress is not None and not callable(on_progress))
            or (is_waiting_background is not None and not callable(is_waiting_background))
            or (stall_timeout is not None and not 0 < stall_timeout <= 3600)
            or (no_fs_change_timeout is not None and not 0 < no_fs_change_timeout <= 3600)):
        raise ValueError("invalid headless process inputs")
    if os.name != "nt":
        return _run_headless_process_posix(
            argv,
            workspace,
            timeout=timeout,
            output_limit=output_limit,
            cancelled=cancelled,
            env=env,
            on_output=on_output,
            stall_timeout=stall_timeout,
            on_progress=on_progress,
            is_waiting_background=is_waiting_background,
            no_fs_change_timeout=no_fs_change_timeout,
            ignore_stderr_activity=ignore_stderr_activity,
            active_grace_seconds=active_grace_seconds,
            grace_idle_timeout=grace_idle_timeout,
        )
    deadline = time.monotonic() + timeout
    if cancelled is not None and cancelled():
        return HeadlessProcessResult("cancelled", 1, b"", b"")
    api = _kernel()
    process = _ProcessInfo()
    job = None
    stop_attempted = False
    stop_verified = False
    exc_in_flight = False
    active_entry: _ActiveHeadlessJob | None = None
    start_ticks: int | None = None
    change_watch = None
    try:
        ctypes.set_last_error(0)
        job = api.CreateJobObjectW(None, job_name)
        _checked(job)
        if job_name is not None and ctypes.get_last_error() == 183:
            api.CloseHandle(job)
            job = None
            raise PermissionError("verifier_job_already_exists")
        if stall_timeout is not None or no_fs_change_timeout is not None or active_grace_seconds > 0:
            # File/directory names, size and last-write changes, recursively.
            change_watch = api.FindFirstChangeNotificationW(str(workspace), True, 0x1B)
            if not change_watch or change_watch == ctypes.c_void_p(-1).value:
                change_watch = None
                raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _checked(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        with open(os.devnull, "rb") as stdin, _output_streams(on_output) as ((stdout, stderr), readers):
            launch_options = {}
            if appcontainer is not None:
                launch_options["appcontainer"] = appcontainer
            if use_default_desktop:
                launch_options["use_default_desktop"] = True
            _create_suspended(api, job, argv, workspace, (stdin, stdout, stderr), process, env=env,
                              **launch_options)
            start_ticks = _read_process_start_ticks_from_handle(api, process.process)
            run_token_val = str((env or {}).get("TEAMUP_RUN_TOKEN") or "").strip() if isinstance(env, Mapping) else ""
            active_entry = _ActiveHeadlessJob(
                entry_id=next(_NEXT_JOB_ENTRY_ID),
                pid=int(process.pid),
                start_ticks=start_ticks,
                run_token=run_token_val,
                done_event=threading.Event(),
            )
            with _ACTIVE_JOBS_LOCK:
                _ACTIVE_JOBS[active_entry.entry_id] = active_entry
            if readers:
                stdout.close()
                stderr.close()
            captured = (bytearray(), bytearray())
            if appcontainer is not None:
                appcontainer.require_child_token(process.process)
            if cancelled is not None and cancelled():
                return HeadlessProcessResult("cancelled", 1, b"", b"")
            if time.monotonic() >= deadline:
                return HeadlessProcessResult("timeout", 1, b"", b"")
            if api.ResumeThread(process.thread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            if on_progress is not None:
                try:
                    init_progress: dict[str, Any] = {
                        "pid": int(process.pid),
                        "cpuSeconds": 0.0,
                        "fsChanges": 0,
                        "outputBytes": 0,
                        "elapsedSec": 0.0,
                    }
                    if start_ticks is not None:
                        init_progress["startTicks"] = int(start_ticks)
                    on_progress(init_progress)
                except Exception:
                    pass
            status = "exited"
            loop_started = time.monotonic()
            soft_deadline, hard_deadline = _compute_grace_deadlines(loop_started, timeout, active_grace_seconds)
            grace_active = False
            grace_ever_entered = False
            grace_cpu_interval = min(0.5, max(0.05, float(grace_idle_timeout) / 3.0))
            last_io_activity = loop_started
            last_cpu_activity = loop_started
            last_cpu_sample = loop_started
            last_activity_output_size = 0
            last_cpu_seconds = 0.0
            last_progress_report = loop_started
            fs_changes = 0
            zero_progress_warned = False
            waiting_bg_since: float | None = None
            poll_interval = 0.1
            wake_detector = _make_wake_detector()
            effective_hard_deadline = hard_deadline
            while True:
                wait = api.WaitForSingleObject(process.process, 100)
                if readers:
                    within_limit = _drain_observed_output(readers, captured, output_limit, on_output,
                                                          api=api, cancelled=cancelled)
                    stdout_size = len(captured[0])
                    output_size = stdout_size + len(captured[1])
                else:
                    stdout_size = os.fstat(stdout.fileno()).st_size
                    output_size = stdout_size + os.fstat(stderr.fileno()).st_size
                    within_limit = output_size <= output_limit
                activity_output_size = stdout_size if ignore_stderr_activity else output_size
                if not within_limit:
                    status = "output_limit"
                    break
                if cancelled is not None and cancelled():
                    status = "cancelled"
                    break
                if wait == 0:
                    break
                if wait != 258:
                    raise ctypes.WinError(ctypes.get_last_error())
                now = time.monotonic()
                wake_jump = _wake_observe(
                    wake_detector, max_expected_interval_sec=max(5.0, poll_interval * 5)
                )
                wake_total_grace = _wake_total_grace_granted(wake_detector)
                effective_hard_deadline = hard_deadline + min(WAKE_GRACE_SEC, wake_total_grace)
                in_wake_grace = _in_wake_grace(wake_detector, now)
                if wake_jump and in_wake_grace:
                    last_io_activity = now
                    last_cpu_activity = now
                    waiting_bg_since = None
                output_changed = activity_output_size != last_activity_output_size
                if output_changed:
                    last_io_activity = now
                    last_activity_output_size = activity_output_size
                changed_fs = False
                prepolled_change = False
                if (change_watch and active_grace_seconds > 0 and now >= soft_deadline
                        and not grace_active):
                    prepolled_change = True
                    changed = api.WaitForSingleObject(change_watch, 0)
                    if changed == 0:
                        _checked(api.FindNextChangeNotification(change_watch))
                        fs_changes += 1
                        changed_fs = True
                        last_io_activity = now
                    elif changed != 258:
                        raise ctypes.WinError(ctypes.get_last_error())
                timed_out, grace_active, entered_grace = _evaluate_active_grace(
                    now=now,
                    soft_deadline=soft_deadline,
                    hard_deadline=hard_deadline,
                    active_grace_seconds=active_grace_seconds,
                    grace_idle_timeout=grace_idle_timeout,
                    grace_active=grace_active,
                    fs_changes=fs_changes,
                    activity_output_size=activity_output_size,
                    last_io_activity=last_io_activity,
                    is_waiting_background=is_waiting_background,
                    windows_cpu=True,
                    last_cpu_activity=last_cpu_activity,
                    last_cpu_seconds=last_cpu_seconds,
                )
                if grace_active or entered_grace:
                    grace_ever_entered = True
                if _wake_hard_deadline_reached(
                    now, hard_deadline, effective_hard_deadline, in_wake_grace
                ) or (timed_out and not in_wake_grace):
                    status = "timeout"
                    break
                if change_watch and not prepolled_change:
                    changed = api.WaitForSingleObject(change_watch, 0)
                    if changed == 0:
                        _checked(api.FindNextChangeNotification(change_watch))
                        fs_changes += 1
                        changed_fs = True
                    elif changed != 258:
                        raise ctypes.WinError(ctypes.get_last_error())
                io_changed = changed_fs or output_changed
                if changed_fs:
                    last_io_activity = now
                report_due = on_progress is not None and (
                    entered_grace or changed_fs or now - last_progress_report >= 2.0
                )
                stale_cpu_due = change_watch and not io_changed and now - last_progress_report >= 2.0
                grace_cpu_due = active_grace_seconds > 0 and now - last_cpu_sample >= grace_cpu_interval
                need_cpu = report_due or stale_cpu_due or grace_cpu_due
                if need_cpu:
                    last_cpu_sample = now
                    try:
                        _, cpu_seconds = _job_accounting(api, job)
                    except OSError:
                        cpu_seconds = last_cpu_seconds
                    if cpu_seconds - last_cpu_seconds >= 0.25:
                        last_cpu_seconds = cpu_seconds
                        last_cpu_activity = now
                    if report_due or stale_cpu_due:
                        last_progress_report = now
                    if report_due:
                        if on_progress is not None:
                            try:
                                on_progress({
                                    "pid": int(process.pid),
                                    "cpuSeconds": round(cpu_seconds, 2),
                                    "fsChanges": fs_changes,
                                    "outputBytes": output_size,
                                    "elapsedSec": round(now - loop_started, 1),
                                    **({"startTicks": int(start_ticks)} if start_ticks is not None else {}),
                                    **({"zeroProgressWarning": True} if zero_progress_warned and fs_changes == 0 else {}),
                                    **_grace_progress_fields(grace_active, hard_deadline, now),
                                })
                            except Exception:
                                pass
                if (no_fs_change_timeout is not None and fs_changes == 0
                        and (now - loop_started) >= no_fs_change_timeout
                        and not in_wake_grace):
                    if not zero_progress_warned:
                        zero_progress_warned = True
                        if on_progress is not None:
                            try:
                                on_progress({
                                    "cpuSeconds": round(last_cpu_seconds, 2),
                                    "fsChanges": 0,
                                    "outputBytes": output_size,
                                    "elapsedSec": round(now - loop_started, 1),
                                    "zeroProgressWarning": True,
                                    **_grace_progress_fields(grace_active, hard_deadline, now),
                                })
                            except Exception:
                                pass
                    # Never kill an actively reading/streaming/CPU-working agent at 360s solely for fs_changes == 0.
                    # Kill only if ALSO idle (no recent IO & no recent CPU) OR past a hard 3x grace cap (1080s for 360s).
                    base_nf = float(no_fs_change_timeout)
                    cpu_busy = (now - last_cpu_activity) <= min(15.0, base_nf * 0.5) and last_cpu_seconds >= 0.25
                    idle_window = min(120.0, base_nf * 0.5, float(stall_timeout) if stall_timeout is not None else base_nf)
                    io_idle = (now - last_io_activity) >= idle_window
                    hard_cap = base_nf * 3.0
                    if (io_idle and not cpu_busy) or (now - loop_started) >= hard_cap:
                        status = "zero_progress_stalled"
                        break
                if stall_timeout is not None and not in_wake_grace:
                    silent_for = now - last_io_activity
                    waiting_bg = False
                    if is_waiting_background is not None:
                        try:
                            waiting_bg = bool(is_waiting_background())
                        except Exception:
                            waiting_bg = False
                    if changed_fs or not waiting_bg:
                        waiting_bg_since = None
                    elif waiting_bg_since is None:
                        waiting_bg_since = last_io_activity
                    # If the root agent explicitly reported waiting on background tasks
                    # while worktree FS is frozen, do not let repeated idle heartbeats or a
                    # spinning child process extend the stall window past min(stall_timeout, 300s).
                    # Silent CPU bursts extend the stall window by at most 1.5x, capped at 450s,
                    # and never shorten an already longer stall timeout.
                    cpu_grace_active = (now - last_cpu_activity) <= 10.0 and last_cpu_seconds >= 0.25
                    if waiting_bg and waiting_bg_since is not None:
                        effective_stall = _effective_stall_timeout(
                            stall_timeout, waiting_bg=True, cpu_grace_active=cpu_grace_active)
                        if (now - waiting_bg_since) >= effective_stall:
                            status = "stalled"
                            break
                    else:
                        effective_stall = _effective_stall_timeout(
                            stall_timeout, waiting_bg=False, cpu_grace_active=cpu_grace_active)
                        if silent_for >= effective_stall:
                            status = "stalled"
                            break
            child_ended_at = time.monotonic()
            child_elapsed = round(max(0.0, child_ended_at - loop_started), 1)
            stop_attempted = True
            _stop_and_wait(api, job, process.process)
            stop_verified = True
            code = win.DWORD()
            _checked(api.GetExitCodeProcess(process.process, ctypes.byref(code)))
            if readers:
                if status == "exited":
                    while True:
                        before = len(captured[0]) + len(captured[1])
                        if not _drain_observed_output(readers, captured, output_limit, on_output, api=api):
                            status = "output_limit"
                            break
                        if len(captured[0]) + len(captured[1]) == before:
                            break
                return HeadlessProcessResult(
                    status, code.value, bytes(captured[0]), bytes(captured[1]),
                    elapsed_sec=child_elapsed, grace_entered=grace_ever_entered,
                )
            stdout.seek(0)
            stderr.seek(0)
            out = stdout.read(output_limit)
            return HeadlessProcessResult(
                status, code.value, out, stderr.read(output_limit - len(out)),
                elapsed_sec=child_elapsed, grace_entered=grace_ever_entered,
            )
    except OSError as exc:
        exc_in_flight = True
        if not process.process and str(exc) != "verifier_job_already_exists":
            raise JobLaunchUnstarted(exc) from exc
        raise
    except BaseException:
        exc_in_flight = True
        raise
    finally:
        close_ok = True
        close_exc: BaseException | None = None
        try:
            if process.process and not stop_attempted:
                # The deadline or cancellation can fire while the initial
                # process is suspended. Job close alone only requests exit.
                _stop_and_wait(api, job, process.process)
                stop_verified = True
        except BaseException:
            exc_in_flight = True
            raise
        finally:
            try:
                if change_watch:
                    try:
                        if not api.FindCloseChangeNotification(change_watch):
                            close_ok = False
                    except BaseException as exc:
                        close_ok = False
                        if close_exc is None or (isinstance(close_exc, Exception) and not isinstance(exc, Exception)):
                            close_exc = exc
                for handle in (process.thread, process.process, job):
                    if handle:
                        try:
                            if not api.CloseHandle(handle):
                                close_ok = False
                        except BaseException as exc:
                            close_ok = False
                            if close_exc is None or (isinstance(close_exc, Exception) and not isinstance(exc, Exception)):
                                close_exc = exc
            finally:
                if active_entry is not None:
                    with _ACTIVE_JOBS_LOCK:
                        _ACTIVE_JOBS.pop(active_entry.entry_id, None)
                        ok_flag = bool(stop_verified and close_ok)
                        active_entry.drained_ok = ok_flag
                        if ok_flag:
                            _RECENT_JOB_RECEIPTS.append(active_entry)
                        else:
                            _UNVERIFIED_JOB_RECEIPTS.append(active_entry)
                    active_entry.done_event.set()
            if not close_ok and not exc_in_flight and active_entry is not None:
                if close_exc is not None and not isinstance(close_exc, Exception):
                    raise close_exc
                if close_exc is not None:
                    raise JobDrainUnverified("headless handle close failed") from close_exc
                raise JobDrainUnverified("headless handle close failed")
