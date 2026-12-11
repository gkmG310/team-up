"""Bound the lifetime and output of a desktop CLI process tree on Windows."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes as win
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

_ERROR_MODE_LOCK = threading.Lock()
_CHILD_ERROR_MODE = 0x0001 | 0x0002 | 0x8000  # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX


class JobLaunchUnstarted(OSError):
    """Process creation failed before Windows returned a child process handle."""

    def __init__(self, error):
        super().__init__("headless child process was not created")
        self.winerror = getattr(error, "winerror", None)


class JobDrainUnverified(OSError):
    """The process tree could still hold handles to its work directory."""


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


def run_headless_process(argv: list[str], workspace: Path, *, timeout: float,
                         output_limit: int = 8 * 1024 * 1024, cancelled=None,
                         env: Mapping[str, str] | None = None, appcontainer=None, job_name: str | None = None,
                         on_output=None, stall_timeout: float | None = None,
                         on_progress=None, is_waiting_background=None,
                         no_fs_change_timeout: float | None = None,
                         use_default_desktop: bool = False,
                         ignore_stderr_activity: bool = False) -> HeadlessProcessResult:
    """Run an approved command after enrolling it in a non-breakaway job."""
    if (os.name != "nt" or not argv or not Path(argv[0]).is_absolute() or not workspace.is_absolute()
            or not 0 < timeout <= 3600 or not 0 < output_limit <= 64 * 1024 * 1024
            or (use_default_desktop and appcontainer is not None)
            or (env is not None and not isinstance(env, Mapping))
            or (on_output is not None and not callable(on_output))
            or (on_progress is not None and not callable(on_progress))
            or (is_waiting_background is not None and not callable(is_waiting_background))
            or (stall_timeout is not None and not 0 < stall_timeout <= 3600)
            or (no_fs_change_timeout is not None and not 0 < no_fs_change_timeout <= 3600)):
        raise ValueError("invalid Windows headless process inputs")
    deadline = time.monotonic() + timeout
    if cancelled is not None and cancelled():
        return HeadlessProcessResult("cancelled", 1, b"", b"")
    api = _kernel()
    process = _ProcessInfo()
    job = None
    stop_attempted = False
    change_watch = None
    try:
        ctypes.set_last_error(0)
        job = api.CreateJobObjectW(None, job_name)
        _checked(job)
        if job_name is not None and ctypes.get_last_error() == 183:
            api.CloseHandle(job)
            job = None
            raise PermissionError("verifier_job_already_exists")
        if stall_timeout is not None or no_fs_change_timeout is not None:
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
                    on_progress({"pid": int(process.pid), "cpuSeconds": 0.0, "fsChanges": 0, "outputBytes": 0, "elapsedSec": 0.0})
                except Exception:
                    pass
            status = "exited"
            loop_started = time.monotonic()
            last_io_activity = loop_started
            last_cpu_activity = loop_started
            last_activity_output_size = 0
            last_cpu_seconds = 0.0
            last_progress_report = loop_started
            fs_changes = 0
            zero_progress_warned = False
            waiting_bg_since: float | None = None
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
                if now >= deadline:
                    status = "timeout"
                    break
                changed_fs = False
                if change_watch:
                    changed = api.WaitForSingleObject(change_watch, 0)
                    if changed == 0:
                        _checked(api.FindNextChangeNotification(change_watch))
                        fs_changes += 1
                        changed_fs = True
                    elif changed != 258:
                        raise ctypes.WinError(ctypes.get_last_error())
                io_changed = changed_fs or activity_output_size != last_activity_output_size
                if io_changed:
                    last_io_activity = now
                    last_activity_output_size = activity_output_size
                need_cpu = (on_progress is not None and (changed_fs or now - last_progress_report >= 2.0)) or (
                    change_watch and not io_changed and now - last_progress_report >= 2.0
                )
                if need_cpu:
                    try:
                        _, cpu_seconds = _job_accounting(api, job)
                    except OSError:
                        cpu_seconds = last_cpu_seconds
                    if cpu_seconds - last_cpu_seconds >= 0.25:
                        last_cpu_seconds = cpu_seconds
                        last_cpu_activity = now
                    last_progress_report = now
                    if on_progress is not None:
                        try:
                            on_progress({
                                "pid": int(process.pid),
                                "cpuSeconds": round(cpu_seconds, 2),
                                "fsChanges": fs_changes,
                                "outputBytes": output_size,
                                "elapsedSec": round(now - loop_started, 1),
                                **({"zeroProgressWarning": True} if zero_progress_warned and fs_changes == 0 else {}),
                            })
                        except Exception:
                            pass
                if no_fs_change_timeout is not None and fs_changes == 0 and (now - loop_started) >= no_fs_change_timeout:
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
                if stall_timeout is not None:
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
                    if waiting_bg and waiting_bg_since is not None:
                        effective_stall = min(float(stall_timeout), 300.0)
                        if (now - waiting_bg_since) >= effective_stall:
                            status = "stalled"
                            break
                    else:
                        # Silent CPU bursts extend the stall window by at most 1.5x, capped at 450s.
                        cpu_grace_active = (now - last_cpu_activity) <= 10.0 and last_cpu_seconds >= 0.25
                        effective_stall = min(stall_timeout * 1.5, 450.0) if cpu_grace_active else stall_timeout
                        if silent_for >= effective_stall:
                            status = "stalled"
                            break
            stop_attempted = True
            _stop_and_wait(api, job, process.process)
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
                return HeadlessProcessResult(status, code.value, bytes(captured[0]), bytes(captured[1]))
            stdout.seek(0)
            stderr.seek(0)
            out = stdout.read(output_limit)
            return HeadlessProcessResult(status, code.value, out, stderr.read(output_limit - len(out)))
    except OSError as exc:
        if not process.process and str(exc) != "verifier_job_already_exists":
            raise JobLaunchUnstarted(exc) from exc
        raise
    finally:
        try:
            if process.process and not stop_attempted:
                # The deadline or cancellation can fire while the initial
                # process is suspended. Job close alone only requests exit.
                _stop_and_wait(api, job, process.process)
        finally:
            if change_watch:
                api.FindCloseChangeNotification(change_watch)
            for handle in (process.thread, process.process, job):
                if handle:
                    api.CloseHandle(handle)
