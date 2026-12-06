from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable

from .admin_auth import verify_protected_path

POLICY_LABELS: dict[str, str] = {
    "strict": "每步都问我",
    "auto": "常规自动 · 关键确认",
    "turbo": "尽量自动",
}

LEGACY_POLICIES: dict[str, str] = {
    "default": "auto",
}

WINDOW_TITLE = "Team up · 人工确认"
MANUAL_SWITCH_HINT = f"请手动切换到“{WINDOW_TITLE}”系统确认窗完成批准。"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_SECURITY_MANDATORY_HIGH_RID = 0x3000


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_policy(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_policy")
    key = value.strip().casefold()
    if key in LEGACY_POLICIES:
        key = LEGACY_POLICIES[key]
    if key not in POLICY_LABELS:
        raise ValueError("invalid_policy")
    return key


def policy_label(value: object) -> str:
    return POLICY_LABELS[normalize_policy(value)]


def queue_policy_change(
    target_policy: str,
    *,
    requested_by: str = "workbench",
    reason: str = "",
) -> dict:
    normalized = normalize_policy(target_policy)
    if not isinstance(requested_by, str) or not requested_by.strip():
        raise ValueError("requested_by_empty")
    if any(ord(ch) < 32 for ch in requested_by) or len(requested_by.strip()) > 64:
        raise ValueError("requested_by_invalid")
    if not isinstance(reason, str) or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in reason):
        raise ValueError("reason_invalid")
    clean_reason = reason.strip()
    if len(clean_reason) > 500:
        raise ValueError("reason_too_long")

    # Medium-IL callers may only enqueue a pending request; High-IL approval owns activation.
    return {
        "status": "pending_approval",
        "applied": False,
        "requires_high_il": True,
        "target_policy": normalized,
        "target_label": POLICY_LABELS[normalized],
        "requested_by": requested_by.strip(),
        "reason": clean_reason,
        "requested_at": _utc_now(),
    }


def _validate_registered_window(
    registered_window: dict | None,
    *,
    pid_arg: int | None = None,
    expected_title: str | None = None,
) -> tuple[bool, int | None, int | None]:
    if not isinstance(registered_window, dict) or registered_window.get("protected") is not True:
        return False, None, None
    reg_pid = registered_window.get("pid")
    reg_hwnd = registered_window.get("hwnd")
    reg_title = registered_window.get("title")
    reg_ctime = registered_window.get("creation_time")
    reg_exe = registered_window.get("executable_path")
    if (
        type(reg_pid) is not int
        or reg_pid <= 0
        or type(reg_hwnd) is not int
        or reg_hwnd <= 0
        or type(reg_ctime) is not int
        or reg_ctime <= 0
        or not isinstance(reg_title, str)
        or not reg_title
        or not isinstance(reg_exe, str)
        or not reg_exe.strip()
    ):
        return False, None, None
    if pid_arg is not None and (type(pid_arg) is not int or pid_arg != reg_pid):
        return False, None, None
    if expected_title is not None and reg_title != expected_title:
        return False, None, None
    reg_path = registered_window.get("registration_path")
    if not isinstance(reg_path, str) or not reg_path.strip():
        return False, None, None
    return True, reg_pid, reg_hwnd


def _win32_probe_process(pid: int, hwnd: int) -> dict | None:
    if os.name != "nt":
        return None

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    h_proc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        return None
    h_tok = wintypes.HANDLE()
    try:
        exit_code = wintypes.DWORD(0)
        alive = bool(kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code)) and exit_code.value == _STILL_ACTIVE)

        ft_create, ft_exit, ft_kernel, ft_user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        creation_time: int | None = None
        if kernel32.GetProcessTimes(
            h_proc, ctypes.byref(ft_create), ctypes.byref(ft_exit), ctypes.byref(ft_kernel), ctypes.byref(ft_user)
        ):
            creation_time = (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)

        exe_len = wintypes.DWORD(1024)
        exe_buf = ctypes.create_unicode_buffer(exe_len.value)
        executable_path = ""
        if kernel32.QueryFullProcessImageNameW(h_proc, 0, exe_buf, ctypes.byref(exe_len)):
            executable_path = exe_buf.value

        integrity_rid: int | None = None
        if advapi32.OpenProcessToken(h_proc, _TOKEN_QUERY, ctypes.byref(h_tok)):
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(h_tok, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
            if needed.value > 0:
                buf = (ctypes.c_ubyte * needed.value)()
                if advapi32.GetTokenInformation(
                    h_tok, _TOKEN_INTEGRITY_LEVEL, ctypes.byref(buf), needed.value, ctypes.byref(needed)
                ):
                    tml = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
                    sid = tml.Label.Sid
                    if sid:
                        count_ptr = advapi32.GetSidSubAuthorityCount(sid)
                        if count_ptr and count_ptr.contents.value > 0:
                            rid_ptr = advapi32.GetSidSubAuthority(sid, count_ptr.contents.value - 1)
                            if rid_ptr:
                                integrity_rid = int(rid_ptr.contents.value)

        win_visible = bool(user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd))
        win_pid_dw = wintypes.DWORD(0)
        if win_visible:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid_dw))
        win_title = ""
        if win_visible:
            txt_len = user32.GetWindowTextLengthW(hwnd)
            if 0 < txt_len <= 512:
                txt_buf = ctypes.create_unicode_buffer(txt_len + 1)
                user32.GetWindowTextW(hwnd, txt_buf, txt_len + 1)
                win_title = txt_buf.value

        return {
            "alive": alive,
            "creation_time": creation_time,
            "executable_path": executable_path,
            "integrity_rid": integrity_rid,
            "window_pid": int(win_pid_dw.value),
            "window_visible": win_visible,
            "window_title": win_title,
        }
    except Exception:
        return None
    finally:
        if h_tok.value:
            kernel32.CloseHandle(h_tok)
        kernel32.CloseHandle(h_proc)


def _normalize_exe_path(path_value: str) -> str:
    return os.path.normcase(os.path.abspath(path_value))


def _registration_payload_matches_window(payload: dict, registered_window: dict) -> bool:
    if "protected" in payload and payload.get("protected") is not True:
        return False
    file_pid = payload.get("pid")
    file_hwnd = payload.get("hwnd")
    file_title = payload.get("title")
    file_ctime = payload.get("creation_time")
    file_exe = payload.get("executable_path")
    if (
        type(file_pid) is not int
        or file_pid != registered_window["pid"]
        or type(file_hwnd) is not int
        or file_hwnd != registered_window["hwnd"]
        or type(file_ctime) is not int
        or file_ctime != registered_window["creation_time"]
        or not isinstance(file_title, str)
        or file_title != registered_window["title"]
        or not isinstance(file_exe, str)
        or not file_exe.strip()
    ):
        return False
    return _normalize_exe_path(file_exe) == _normalize_exe_path(registered_window["executable_path"])


def approval_readiness(registered_window: dict | None, public_dir: Path | None) -> str:
    """Read UI readiness without granting the separate High IL focus operation."""
    registered, pid, _ = _validate_registered_window(registered_window, expected_title=WINDOW_TITLE)
    if not registered:
        return "unverified"
    if _verify_high_il_process(pid, registered_window)[0]:
        return "verified_window"
    if os.name != "nt" or public_dir is None:
        return "unverified"
    exe = public_dir.parent / "approval-package/runtime/python.exe"
    reg_path = public_dir / "approval-window.json"
    if (Path(registered_window["registration_path"]) != reg_path
            or not verify_protected_path(reg_path)
            or _normalize_exe_path(registered_window["executable_path"]) != _normalize_exe_path(str(exe))):
        return "unverified"
    command = r"""
$ErrorActionPreference='Stop'
$env:PSModulePath=Join-Path $PSHOME 'Modules'
$service=New-Object -ComObject Schedule.Service
$service.Connect()
$t=$service.GetFolder('\').GetTask('TeamUpApproval')
$definition=$t.Definition
if($definition.Actions.Count -ne 1) { exit 1 }
$user=$definition.Principal.UserId
$sid=if($user -match '^S-1-'){$user}else{
  [Security.Principal.NTAccount]::new($user).Translate([Security.Principal.SecurityIdentifier]).Value
}
$running=@($t.GetInstances(0) | ForEach-Object { @{pid=[int]$_.EnginePID; state=[int]$_.State} })
@{
  state=$t.State
  level=$definition.Principal.RunLevel
  logon=$definition.Principal.LogonType
  result=$t.LastTaskResult
  started=[datetime]::SpecifyKind([datetime]$t.LastRunTime,[DateTimeKind]::Local).ToFileTimeUtc()
  executable=$definition.Actions.Item(1).Path
  principal=$sid
  current=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
  instances=$running
} | ConvertTo-Json -Compress -Depth 4
"""
    try:
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
            # The detached workbench has no inheritable console input handle.
            stdin=subprocess.DEVNULL,
            capture_output=True, timeout=8, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        task = json.loads(result.stdout)
        age = registered_window["creation_time"] - task["started"]
        raw_instances = task.get("instances")
        instances = (
            [raw_instances]
            if isinstance(raw_instances, dict)
            else (raw_instances if isinstance(raw_instances, list) else [])
        )
        running_pid_match = any(
            isinstance(inst, dict) and inst.get("state") == 4 and inst.get("pid") == pid
            for inst in instances
        )
        fresh_start_match = task["result"] == 0x41301 and abs(age) < 30 * 10_000_000
        if (task["state"] == 4 and task["level"] == 1 and task["logon"] == 3
                and (fresh_start_match or running_pid_match)
                and task["principal"] == task["current"]
                and _normalize_exe_path(task["executable"]) == _normalize_exe_path(str(exe))):
            return "verified_scheduled_task"
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    return "unverified"


def _verify_high_il_process(
    pid: int,
    registered_window: dict | None = None,
    *,
    _probe_process: Callable[[int, int], dict | None] | None = None,
    _path_trusted: Callable[[Path], bool] | None = None,
    _read_registration: Callable[[Path], Any] | None = None,
) -> tuple[bool, str]:
    valid, reg_pid, reg_hwnd = _validate_registered_window(registered_window, pid_arg=pid)
    if not valid or reg_pid is None or reg_hwnd is None:
        return False, "untrusted_window_identity"
    assert registered_window is not None

    reg_path = Path(registered_window["registration_path"])
    # The production public directory and descriptor intentionally allow
    # read-only consumer ACEs. No such exception applies to the process image.
    if _path_trusted is not None:
        registration_trusted = _path_trusted(reg_path)
    else:
        registration_trusted = verify_protected_path(reg_path.parent) and verify_protected_path(reg_path)
    if not registration_trusted:
        return False, "untrusted_registration_file"

    read_fn = _read_registration or (lambda p: json.loads(Path(p).read_text(encoding="utf-8")))
    try:
        file_payload = read_fn(reg_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return False, "untrusted_registration_file"
    if not isinstance(file_payload, dict) or not _registration_payload_matches_window(
        file_payload, registered_window
    ):
        return False, "registration_binding_mismatch"

    probe_fn = _probe_process or _win32_probe_process
    info = probe_fn(reg_pid, reg_hwnd)
    if not isinstance(info, dict):
        return False, "identity_unverified"

    if info.get("alive") is not True:
        return False, "process_not_alive"

    rid = info.get("integrity_rid")
    if type(rid) is not int or rid < _SECURITY_MANDATORY_HIGH_RID:
        return False, "low_or_medium_integrity_rejected"

    if info.get("creation_time") != registered_window["creation_time"]:
        return False, "process_identity_mismatch"

    live_exe = str(info.get("executable_path") or "")
    trust_fn = _path_trusted or (lambda p: verify_protected_path(p, exact_trust=True))
    if (
        not live_exe
        or _normalize_exe_path(live_exe) != _normalize_exe_path(registered_window["executable_path"])
        or not trust_fn(Path(live_exe))
    ):
        return False, "untrusted_process_image"

    if (
        info.get("window_visible") is not True
        or info.get("window_pid") != reg_pid
        or info.get("window_title") != registered_window["title"]
    ):
        return False, "window_ownership_mismatch"

    if (
        info.get("window_pid") != file_payload["pid"]
        or info.get("window_title") != file_payload["title"]
        or info.get("creation_time") != file_payload["creation_time"]
        or _normalize_exe_path(live_exe) != _normalize_exe_path(file_payload["executable_path"])
        or reg_hwnd != file_payload["hwnd"]
    ):
        return False, "registration_binding_mismatch"

    return True, "ok"


def _find_and_focus_win32(
    target_pid: int,
    title: str,
    expected_hwnd: int,
) -> dict:
    if os.name != "nt":
        return {"ok": False, "reason": "unsupported_platform", "hint": MANUAL_SWITCH_HINT}

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    matches: list[int] = []
    callback_errors: list[Exception] = []

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        try:
            if int(hwnd) != expected_hwnd or not user32.IsWindowVisible(hwnd):
                return True
            win_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) != target_pid:
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0 or length > 512:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value == title:
                matches.append(int(hwnd))
                return False
        except Exception as exc:  # pragma: no cover - guarded fail-closed
            callback_errors.append(exc)
            return False
        return True

    cb = WNDENUMPROC(_enum_cb)
    user32.EnumWindows(cb, 0)
    if callback_errors:
        return {"ok": False, "reason": "focus_failed", "hint": MANUAL_SWITCH_HINT}
    if not matches:
        return {"ok": False, "reason": "window_not_found", "hint": MANUAL_SWITCH_HINT}
    hwnd = matches[0]
    if not user32.SetForegroundWindow(hwnd):
        return {"ok": False, "reason": "foreground_denied", "hint": MANUAL_SWITCH_HINT}
    return {"ok": True, "hwnd": hwnd, "pid": target_pid, "title": title}


def focus_high_il_window(
    pid: int | None = None,
    title: str = WINDOW_TITLE,
    *,
    registered_window: dict | None = None,
    verify_identity: Callable[[int, dict | None], tuple[bool, str]] | None = None,
    _focus_impl: Callable[[int, str, int], dict] | None = None,
) -> dict:
    if not isinstance(title, str) or not title:
        return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}

    valid, target_pid, expected_hwnd = _validate_registered_window(
        registered_window,
        pid_arg=pid,
        expected_title=title,
    )
    if not valid or target_pid is None or expected_hwnd is None:
        return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}

    verifier = verify_identity or _verify_high_il_process
    try:
        verified, reason = verifier(target_pid, registered_window)
    except Exception:
        return {"ok": False, "reason": "identity_unverified", "hint": MANUAL_SWITCH_HINT}

    if not verified:
        return {
            "ok": False,
            "reason": reason or "identity_unverified",
            "hint": MANUAL_SWITCH_HINT,
        }

    focus_fn = _focus_impl or _find_and_focus_win32
    try:
        result = focus_fn(target_pid, title, expected_hwnd)
    except Exception:
        return {"ok": False, "reason": "focus_failed", "hint": MANUAL_SWITCH_HINT}

    if not isinstance(result, dict):
        return {"ok": False, "reason": "focus_failed", "hint": MANUAL_SWITCH_HINT}
    if not result.get("ok"):
        return {
            "ok": False,
            "reason": str(result.get("reason") or "focus_failed"),
            "hint": MANUAL_SWITCH_HINT,
        }
    return result
