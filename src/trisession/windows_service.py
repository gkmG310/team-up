"""Windows SCM dispatcher for protected, single-process Team up workers."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from enum import IntEnum
import re
from threading import Event, Lock
from typing import Callable


_EVENTLOG_INIT = False


def report_service_error(service_name: str, code: str, exit_code: int) -> None:
    """Best-effort sanitized diagnostic to Windows Application Event Log (no paths/secrets)."""
    global _EVENTLOG_INIT
    try:
        from .admin_auth import _ADVAPI32

        if _ADVAPI32 is None:
            return
        safe_svc = re.sub(r"[^A-Za-z0-9_-]+", "_", str(service_name or "TeamUpService"))[:64]
        safe_code = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(code or "unknown"))[:96]
        msg = f"TeamUp service startup/runtime error: service={safe_svc} code={safe_code} exit_code={int(exit_code)}"
        api = _ADVAPI32
        if not _EVENTLOG_INIT:
            api.RegisterEventSourceW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            api.RegisterEventSourceW.restype = wintypes.HANDLE
            api.DeregisterEventSource.argtypes = [wintypes.HANDLE]
            api.DeregisterEventSource.restype = wintypes.BOOL
            api.ReportEventW.argtypes = [
                wintypes.HANDLE, wintypes.WORD, wintypes.WORD, wintypes.DWORD,
                ctypes.c_void_p, wintypes.WORD, wintypes.DWORD,
                ctypes.POINTER(wintypes.LPCWSTR), ctypes.c_void_p,
            ]
            api.ReportEventW.restype = wintypes.BOOL
            _EVENTLOG_INIT = True
        handle = api.RegisterEventSourceW(None, safe_svc)
        if not handle:
            return
        try:
            strings = (wintypes.LPCWSTR * 1)(msg)
            api.ReportEventW(handle, 1, 0, int(exit_code) & 0xFFFF, None, 1, 0, strings, None)
        finally:
            api.DeregisterEventSource(handle)
    except Exception:
        return


class ServiceExit(IntEnum):
    WORKER_IDENTITY_REJECTED = 51
    WORKER_PATH_REJECTED = 52
    INSTALL_CONFIGURATION_REJECTED = 53
    DRIVER_ACCESS_DENIED = 54
    VERIFIER_RUNTIME_UNAVAILABLE = 55
    VERIFIER_COORDINATOR_UNAVAILABLE = 56


def run_service(name: str, worker: Callable[[Event, Callable[[], None]], int]) -> int:
    """Run only inside SCM. Readiness is reported by the actual worker."""
    from .admin_auth import _ADVAPI32

    if _ADVAPI32 is None or name not in ("TeamUpCoordinator", "TeamUpSigner", "TeamUpVerifier"):
        raise ValueError("a registered Team up Windows service is required")
    dword = wintypes.DWORD
    handler_type = ctypes.WINFUNCTYPE(dword, dword, dword, ctypes.c_void_p, ctypes.c_void_p)
    main_type = ctypes.WINFUNCTYPE(None, dword, ctypes.POINTER(wintypes.LPWSTR))

    class Status(ctypes.Structure):
        _fields_ = [(field, dword) for field in (
            "service_type", "state", "controls", "win32_exit", "worker_exit", "checkpoint", "wait_hint",
        )]

    class ServiceEntry(ctypes.Structure):
        _fields_ = [("name", wintypes.LPWSTR), ("main", main_type)]

    api = _ADVAPI32
    api.RegisterServiceCtrlHandlerExW.argtypes = [wintypes.LPCWSTR, handler_type, ctypes.c_void_p]
    api.RegisterServiceCtrlHandlerExW.restype = ctypes.c_void_p
    api.SetServiceStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(Status)]
    api.SetServiceStatus.restype = wintypes.BOOL
    api.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(ServiceEntry)]
    api.StartServiceCtrlDispatcherW.restype = wintypes.BOOL
    stopped, start_pending, stop_pending, running = 1, 2, 3, 4
    service_own_process = 0x10
    stop_controls = 0x1 | 0x4
    error_specific = 1066
    stop = Event()
    lock = Lock()
    status_handle = None
    state = start_pending
    result = 1

    def report(new_state: int, *, exit_code: int = 0) -> None:
        nonlocal state
        pending = new_state in (start_pending, stop_pending)
        status = Status(service_own_process, new_state, stop_controls if new_state == running else 0,
                        error_specific if exit_code else 0, exit_code, int(pending), 60000 if pending else 0)
        if not api.SetServiceStatus(status_handle, ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        state = new_state

    def ready() -> None:
        with lock:
            if state == start_pending and not stop.is_set():
                report(running)

    @handler_type
    def on_control(control, _event_type, _data, _context):
        if control == 4:  # status interrogation
            return 0
        if control not in (1, 5):  # stop, shutdown
            return 120
        with lock:
            stop.set()
            if state == running:
                try:
                    report(stop_pending)
                except OSError as exc:
                    return exc.winerror or 1
        return 0

    @main_type
    def service_main(argument_count, _arguments):
        nonlocal status_handle, result
        status_handle = api.RegisterServiceCtrlHandlerExW(name, on_control, None)
        if not status_handle:
            return
        try:
            report(start_pending)
            if argument_count != 1:
                # SCM start permissions do not authorize overriding service arguments.
                result = 5
                report_service_error(name, "unexpected_scm_arguments", int(result))
            else:
                result = worker(stop, ready)
                if result and name != "TeamUpCoordinator":
                    report_service_error(name, f"worker_exit_{int(result)}", int(result))
        except PermissionError as exc:
            result = ServiceExit.DRIVER_ACCESS_DENIED
            report_service_error(name, type(exc).__name__, int(result))
        except Exception as exc:
            result = 1
            report_service_error(name, type(exc).__name__, int(result))
        finally:
            with lock:
                try:
                    report(stopped, exit_code=result)
                except OSError:
                    result = 1

    table = (ServiceEntry * 2)(ServiceEntry(name, service_main), ServiceEntry(None, main_type()))
    if not api.StartServiceCtrlDispatcherW(table):
        raise ctypes.WinError(ctypes.get_last_error())
    return result
