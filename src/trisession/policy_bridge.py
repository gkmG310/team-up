from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import os
from typing import Callable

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


def _verify_high_il_process(
    pid: int,
    registered_window: dict | None = None,
) -> tuple[bool, str]:
    del registered_window
    if os.name != "nt":
        return False, "unsupported_platform"

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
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

    h_proc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        return False, "identity_unverified"
    h_tok = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(h_proc, _TOKEN_QUERY, ctypes.byref(h_tok)):
            return False, "identity_unverified"
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(h_tok, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return False, "identity_unverified"
        buf = (ctypes.c_ubyte * needed.value)()
        if not advapi32.GetTokenInformation(
            h_tok, _TOKEN_INTEGRITY_LEVEL, ctypes.byref(buf), needed.value, ctypes.byref(needed)
        ):
            return False, "identity_unverified"
        tml = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
        sid = tml.Label.Sid
        if not sid:
            return False, "identity_unverified"
        count_ptr = advapi32.GetSidSubAuthorityCount(sid)
        if not count_ptr or count_ptr.contents.value == 0:
            return False, "identity_unverified"
        rid_ptr = advapi32.GetSidSubAuthority(sid, count_ptr.contents.value - 1)
        if not rid_ptr:
            return False, "identity_unverified"
        if rid_ptr.contents.value < _SECURITY_MANDATORY_HIGH_RID:
            return False, "low_or_medium_integrity_rejected"
        return True, "ok"
    except Exception:
        return False, "identity_unverified"
    finally:
        if h_tok.value:
            kernel32.CloseHandle(h_tok)
        kernel32.CloseHandle(h_proc)


def _find_and_focus_win32(
    target_pid: int,
    title: str,
    expected_hwnd: int | None,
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
            if not user32.IsWindowVisible(hwnd):
                return True
            if expected_hwnd is not None and int(hwnd) != expected_hwnd:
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
    _focus_impl: Callable[[int, str, int | None], dict] | None = None,
) -> dict:
    if not isinstance(title, str) or not title:
        return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}

    expected_hwnd: int | None = None
    if registered_window is not None:
        if not isinstance(registered_window, dict):
            return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}
        reg_pid = registered_window.get("pid")
        if type(reg_pid) is not int or reg_pid <= 0:
            return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}
        if pid is not None and (type(pid) is not int or pid != reg_pid):
            return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}
        reg_title = registered_window.get("title")
        if reg_title is not None and reg_title != title:
            return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}
        reg_hwnd = registered_window.get("hwnd")
        if reg_hwnd is not None:
            if type(reg_hwnd) is not int or reg_hwnd <= 0:
                return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}
            expected_hwnd = reg_hwnd
        target_pid = reg_pid
    else:
        if type(pid) is not int or pid <= 0:
            return {"ok": False, "reason": "untrusted_window_identity", "hint": MANUAL_SWITCH_HINT}
        target_pid = pid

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
