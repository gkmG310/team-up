"""CC Switch (MIT) compatible quota/cache aggregator and High-IL provider switch engine.

Reads ``cc-switch.db`` strictly read-only at Medium IL to compute real Token
Cache Hit Ratios, request/cost rollups, and redacted provider catalogs without
ever returning plaintext API keys, OAuth tokens, cookies, or raw credentials.

Live config switching is strictly separated by Windows Integrity Level:
- Medium IL (workbench HTTP API) may only enqueue redacted ``pending_approval``
  requests into ``SwitchQueueStore``.
- High IL (``approval_window.py`` after physical mouse confirmation) enforces
  ``is_process_high_il()``; user-profile IO runs with standard-user access.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import base64
import ctypes
from datetime import date, datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat as _stat
import sys
import tempfile
import threading

if os.name == "nt":
    from ctypes import wintypes
    import msvcrt
else:
    wintypes = None
    msvcrt = None
import time
import tomllib
from typing import Any
from urllib.parse import urlsplit
import uuid

from .ops_engine import ALL_HOSTS, _redact_text, _sanitize_mapping

ROLE_TO_APP_TYPES: dict[str, tuple[str, ...]] = {
    "codex": ("codex",),
    "antigravity": ("agy", "gemini"),
    "kimicode": ("kimi",),
    "dsh": ("dsh",),
    "opencode": ("opencode",),
    "kimiwork": (),
    "zcode": ("zcode",),
}

APP_TYPE_TO_ROLE: dict[str, str] = {
    "codex": "codex",
    "agy": "antigravity",
    "gemini": "antigravity",
    "kimi": "kimicode",
    "dsh": "dsh",
    "opencode": "opencode",
    "zcode": "zcode",
}

_SWITCHABLE_APPS = frozenset({"codex", "kimi", "opencode"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_QUEUE_ITEMS = 50


_PROFILE_IO = threading.local()


def _profile_token_apis():
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, boolean = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    pointer = ctypes.c_void_p
    handle_out = ctypes.POINTER(handle)
    signatures = (
        (kernel.GetCurrentThread, handle, ()),
        (kernel.CloseHandle, boolean, (handle,)),
        (kernel.LocalFree, wintypes.HLOCAL, (wintypes.HLOCAL,)),
        (adv.OpenThreadToken, boolean, (handle, dword, boolean, handle_out)),
        (adv.SaferCreateLevel, boolean, (dword, dword, dword, handle_out, pointer)),
        (adv.SaferComputeTokenFromLevel, boolean, (handle, handle, handle_out, dword, pointer)),
        (adv.SaferCloseLevel, boolean, (handle,)),
        (adv.ConvertStringSidToSidW, boolean, (wintypes.LPCWSTR, ctypes.POINTER(pointer))),
        (adv.GetLengthSid, dword, (pointer,)),
        (adv.SetTokenInformation, boolean, (handle, ctypes.c_int, pointer, dword)),
        (adv.ImpersonateLoggedOnUser, boolean, (handle,)),
        (adv.RevertToSelf, boolean, ()),
    )
    for function, result, parameters in signatures:
        function.restype = result
        function.argtypes = parameters
    return adv, kernel


def _thread_token(adv, kernel):
    """Return an opened thread token, or None only for ERROR_NO_TOKEN."""
    handle = wintypes.HANDLE()
    if adv.OpenThreadToken(kernel.GetCurrentThread(), 0x0008, True, ctypes.byref(handle)):
        return handle
    if ctypes.get_last_error() != 1008:
        raise PermissionError("switch_thread_identity_unverified")
    return None


def _medium_desktop_identity(token):
    return (token.identity_complete and token.integrity_level == "Medium" and not token.elevated
            and not token.is_admin and not token.admin_group_enabled
            and token.ui_access is False and token.session_id is not None and token.session_id > 0)


@contextmanager
def _limited_profile_token(adv, kernel, identity):
    """Derive a standard-user token from this process; never borrow another process's token."""
    from .admin_auth import _parse_token_handle

    level, token = wintypes.HANDLE(), wintypes.HANDLE()
    if not adv.SaferCreateLevel(2, 0x20000, 1, ctypes.byref(level), None):  # USER, NORMALUSER, OPEN
        raise PermissionError("switch_medium_identity_required")
    try:
        if not adv.SaferComputeTokenFromLevel(level, None, ctypes.byref(token), 0, None):
            raise PermissionError("switch_medium_identity_required")
        try:
            limited = _parse_token_handle(token, source="standard_user")
            if (limited.integrity_level == "High" and not limited.is_admin):
                # Some policies restrict groups but leave the input IL on the new token.
                _set_medium_integrity(adv, kernel, token)
                limited = _parse_token_handle(token, source="standard_user")
            def matches(t):
                return _medium_desktop_identity(t) and t.user_sid == identity.user_sid and t.session_id == identity.session_id
            if not matches(limited) or not adv.ImpersonateLoggedOnUser(token):
                raise PermissionError("switch_medium_identity_required")
            try:
                effective = _thread_token(adv, kernel)
                if effective is None:
                    raise PermissionError("switch_thread_identity_unverified")
                try:
                    if not matches(_parse_token_handle(effective, source="effective_thread")):
                        raise PermissionError("switch_thread_identity_unverified")
                finally:
                    kernel.CloseHandle(effective)
                yield
            finally:
                if not adv.RevertToSelf():
                    # Never resume the approval UI with an impersonation token still attached.
                    raise SystemExit("switch_token_revert_failed")
        finally:
            kernel.CloseHandle(token)
    finally:
        adv.SaferCloseLevel(level)


def _set_medium_integrity(adv, kernel, token):
    from .admin_auth import _SID_AND_ATTRIBUTES
    sid = ctypes.c_void_p()
    if not adv.ConvertStringSidToSidW("S-1-16-8192", ctypes.byref(sid)):
        raise PermissionError("switch_medium_identity_required")
    try:
        label = _SID_AND_ATTRIBUTES(sid, 0x20)
        length = adv.GetLengthSid(sid)
        if not length or not adv.SetTokenInformation(token, 25, ctypes.byref(label), ctypes.sizeof(label) + length):
            raise PermissionError("switch_medium_identity_required")
    finally:
        kernel.LocalFree(sid)


@contextmanager
def desktop_profile_io():
    """Keep SQLite, queue and client files at the interactive user's Medium authority."""
    if os.name != "nt" or getattr(_PROFILE_IO, "active", False):
        yield
        return
    from .admin_auth import get_current_windows_token_identity
    adv, kernel = _profile_token_apis()
    existing = _thread_token(adv, kernel)
    if existing is not None:
        kernel.CloseHandle(existing)
        raise PermissionError("switch_unexpected_thread_token")
    identity = get_current_windows_token_identity()
    if _medium_desktop_identity(identity):
        yield
        return
    if (not identity.identity_complete or identity.integrity_level != "High" or not identity.is_admin
            or not identity.elevated or identity.session_id is None or identity.session_id < 1):
        raise PermissionError("switch_medium_identity_required")
    with _limited_profile_token(adv, kernel, identity):
        _PROFILE_IO.active = True
        try:
            yield
        finally:
            _PROFILE_IO.active = False


def default_cc_switch_dir(home_dir: Path | None = None) -> Path:
    return (Path(home_dir) if home_dir is not None else Path.home()) / ".cc-switch"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_float(val: object) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    elif isinstance(val, str) and val.strip():
        try:
            f = float(val.strip())
        except ValueError:
            return None
    else:
        return None
    return f if math.isfinite(f) else None


def _win32_is_reparse(probe: Path) -> bool:
    if os.name != "nt":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    attrs = kernel32.GetFileAttributesW(str(probe))
    return attrs != 0xFFFFFFFF and bool(attrs & 0x400)


_DARWIN_OS_ROOT_SYMLINKS = frozenset((Path("/var"), Path("/tmp"), Path("/etc")))


def _assert_no_reparse_ancestors(path: Path) -> None:
    resolved = Path(os.path.abspath(str(path)))
    anchor = Path(resolved.anchor)
    cur = anchor
    probes = [resolved]
    for part in resolved.parts[len(anchor.parts):]:
        cur = cur / part
        probes.append(cur)
    for idx, probe in enumerate(probes):
        if _win32_is_reparse(probe):
            kind = "reparse_point_forbidden" if idx == 0 else "reparse_point_ancestor_forbidden"
            raise PermissionError(f"{kind}:{probe}")
        if os.path.lexists(str(probe)) or probe.is_symlink():
            st = probe.lstat()
            if _stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                if (
                    idx > 0
                    and probe != resolved
                    and sys.platform == "darwin"
                    and _stat.S_ISLNK(st.st_mode)
                    and getattr(st, "st_uid", -1) == 0
                    and probe in _DARWIN_OS_ROOT_SYMLINKS
                ):
                    continue
                kind = "reparse_point_forbidden" if idx == 0 else "reparse_point_ancestor_forbidden"
                raise PermissionError(f"{kind}:{probe}")


_CACHED_USER_SID: str | None = None


def _current_user_sid() -> str:
    global _CACHED_USER_SID
    if _CACHED_USER_SID is not None:
        return _CACHED_USER_SID
    if os.name != "nt":
        return ""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_USER(ctypes.Structure):
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        buf = (ctypes.c_ubyte * max(1, needed.value))()
        if not advapi32.GetTokenInformation(token, 1, ctypes.byref(buf), needed.value, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.cast(ctypes.byref(buf), ctypes.POINTER(_TOKEN_USER)).contents.User.Sid
        sid_str = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(user, ctypes.byref(sid_str)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            _CACHED_USER_SID = str(sid_str.value)
            return _CACHED_USER_SID
        finally:
            kernel32.LocalFree(sid_str)
    finally:
        kernel32.CloseHandle(token)


if os.name == "nt":
    class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
        _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]


    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]


def _win32_final_path(handle: int) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    needed = kernel32.GetFinalPathNameByHandleW(handle, None, 0, 0)
    if not needed:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_unicode_buffer(needed + 2)
    written = kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
    if not written or written >= len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return str(buf.value)


def _strip_win32_ns(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _win32_verify_open_handle(handle: int, expected_root: Path | None = None, *, is_dir: bool = False) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL

    tag = _FILE_ATTRIBUTE_TAG_INFO()
    if kernel32.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tag), ctypes.sizeof(tag)):
        if (tag.FileAttributes & 0x400) or tag.ReparseTag != 0:
            raise PermissionError("reparse_point_forbidden")
    info = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if info.dwFileAttributes & 0x400:
        raise PermissionError("reparse_point_forbidden")
    actual_is_dir = bool(info.dwFileAttributes & 0x10)
    if is_dir != actual_is_dir:
        raise PermissionError("unexpected_file_kind")
    if not actual_is_dir and info.nNumberOfLinks > 1:
        raise PermissionError("hardlink_forbidden")

    final_norm = os.path.normcase(os.path.normpath(_strip_win32_ns(_win32_final_path(handle))))
    if expected_root is not None:
        root_norm = ""
        if expected_root.exists():
            root_h = _win32_open_handle(expected_root, access=0x80000000, share=0x7, flags=0x02200000)
            try:
                root_norm = os.path.normcase(os.path.normpath(_strip_win32_ns(_win32_final_path(root_h))))
            finally:
                kernel32.CloseHandle(root_h)
        if not root_norm:
            root_norm = os.path.normcase(os.path.normpath(os.path.abspath(str(expected_root))))
        try:
            common = os.path.commonpath([root_norm, final_norm])
        except ValueError as exc:
            raise PermissionError("path_escapes_expected_root") from exc
        if common != root_norm:
            raise PermissionError("path_escapes_expected_root")
    return final_norm


def _win32_open_handle(path: Path, *, access: int, share: int, flags: int = 0x02200000) -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(str(path), access, share, None, 3, flags, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        err = ctypes.get_last_error()
        if err == 2:
            raise FileNotFoundError(str(path))
        if err == 5:
            raise PermissionError(str(path))
        raise ctypes.WinError(err)
    return int(handle)


def _set_owner_only_dacl_handle(handle: int, *, is_dir: bool) -> None:
    if os.name != "nt":
        return
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi32.SetSecurityInfo.restype = wintypes.DWORD

    sid = _current_user_sid()
    ace_flags = "OICI" if is_dir else ""
    sddl = f"D:P(A;{ace_flags};FA;;;SY)(A;{ace_flags};FA;;;{sid})"
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        present, dacl, defaulted = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not present.value:
            raise PermissionError("security_descriptor_incomplete")
        rc = advapi32.SetSecurityInfo(handle, 1, 0x00000004 | 0x80000000, None, None, dacl, None)
        if rc:
            raise ctypes.WinError(rc)
    finally:
        if sd.value:
            kernel32.LocalFree(sd)


def _set_owner_only_dacl(target: Path, *, is_dir: bool = False) -> None:
    if os.name != "nt":
        return
    _assert_no_reparse_ancestors(target)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = _win32_open_handle(target, access=0x00040000 | 0x00020000, share=0x7, flags=0x02200000)
    try:
        _win32_verify_open_handle(handle, is_dir=is_dir)
        _set_owner_only_dacl_handle(handle, is_dir=is_dir)
    finally:
        kernel32.CloseHandle(handle)


@contextmanager
def _pinned_open_dir(dir_path: Path, expected_root: Path | None = None):
    _assert_no_reparse_ancestors(dir_path)
    if os.name != "nt":
        yield None
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = _win32_open_handle(dir_path, access=0x80000000, share=0x3, flags=0x02200000)
    try:
        _win32_verify_open_handle(handle, expected_root, is_dir=True)
        yield handle
    finally:
        kernel32.CloseHandle(handle)


def _win32_long_path(path_str: str) -> str:
    if os.name != "nt" or "~" not in path_str:
        return path_str
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetLongPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetLongPathNameW.restype = wintypes.DWORD
    cur = Path(path_str)
    tail: list[str] = []
    while not os.path.lexists(str(cur)):
        parent = cur.parent
        if parent == cur:
            return path_str
        tail.append(cur.name)
        cur = parent
    existing = str(cur)
    needed = kernel32.GetLongPathNameW(existing, None, 0)
    if not needed:
        return path_str
    buf = ctypes.create_unicode_buffer(needed + 2)
    written = kernel32.GetLongPathNameW(existing, buf, len(buf))
    if not written or written >= len(buf):
        return path_str
    expanded = Path(str(buf.value))
    for part in reversed(tail):
        expanded = expanded / part
    return str(expanded)


def _ensure_dir_pinned(dir_path: Path, *, expected_root: Path | None = None, owner_only_dacl: bool = False) -> None:
    _assert_no_reparse_ancestors(dir_path)
    resolved = Path(_win32_long_path(os.path.abspath(str(dir_path))))
    if expected_root is not None:
        root_abs = Path(_win32_long_path(os.path.abspath(str(expected_root))))
        res_parts = resolved.parts
        root_parts = root_abs.parts
        if (
            os.path.lexists(str(root_abs))
            and len(res_parts) >= len(root_parts)
            and tuple(os.path.normcase(p) for p in res_parts[:len(root_parts)])
            == tuple(os.path.normcase(p) for p in root_parts)
        ):
            # Hold root_abs pinned (share=0x3, no delete/rename) while verifying its
            # kernel-resolved final path matches lexical root_abs (catches any ancestor
            # junction/symlink even when intermediate ancestors are traverse-only).
            with _pinned_open_dir(root_abs, expected_root=root_abs) as root_h:
                if os.name == "nt" and root_h is not None:
                    actual_root = os.path.normcase(os.path.normpath(_strip_win32_ns(_win32_final_path(root_h))))
                    expected_lexical = os.path.normcase(os.path.normpath(str(root_abs)))
                    if actual_root != expected_lexical:
                        raise PermissionError("reparse_point_forbidden")
                cur = root_abs
                for part in res_parts[len(root_parts):]:
                    cur = cur / part
                    _assert_no_reparse_ancestors(cur)
                    created = False
                    if not os.path.lexists(str(cur)):
                        cur.mkdir(exist_ok=True)
                        created = True
                    with _pinned_open_dir(cur, expected_root=root_abs):
                        pass
                    if owner_only_dacl and created:
                        _set_owner_only_dacl(cur, is_dir=True)
                with _pinned_open_dir(resolved, expected_root=root_abs):
                    pass
            return
    cur = Path(resolved.anchor)
    for part in resolved.parts[len(cur.parts):]:
        cur = cur / part
        _assert_no_reparse_ancestors(cur)
        created = False
        if not os.path.lexists(str(cur)):
            cur.mkdir(exist_ok=True)
            created = True
        with _pinned_open_dir(cur):
            pass
        if owner_only_dacl and created:
            _set_owner_only_dacl(cur, is_dir=True)
    if expected_root is not None:
        with _pinned_open_dir(resolved, expected_root=expected_root):
            pass


def _pinned_read_bytes(file_path: Path, *, expected_root: Path | None = None, max_bytes: int | None = None) -> bytes:
    _assert_no_reparse_ancestors(file_path)

    def read(stream):
        data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("profile_file_too_large")
        return data

    if os.name != "nt":
        with file_path.open("rb") as stream:
            return read(stream)
    handle = _win32_open_handle(file_path, access=0x80000000, share=0x1, flags=0x02200000)
    fd = -1
    try:
        _win32_verify_open_handle(handle, expected_root, is_dir=False)
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            return read(stream)
    except Exception:
        if fd == -1:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle(handle)
        raise


@contextmanager
def _provider_database(path: Path, *, readonly: bool):
    """Pin the database entry while SQLite opens its own read/write or read-only handles."""
    _assert_no_reparse_ancestors(path)
    with _pinned_open_dir(path.parent):
        handle = None
        if os.name == "nt":
            handle = _win32_open_handle(path, access=0x80000000, share=0x3)
        try:
            if handle is not None:
                _win32_verify_open_handle(handle, path.parent)
            mode = "ro" if readonly else "rw"
            with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=1.5 if readonly else 5)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                yield conn
        finally:
            if handle is not None:
                ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))


def is_process_high_il(_high_il_override: bool | None = None) -> bool:
    """Return True only if running under Windows High/System integrity (or explicit test override)."""
    if _high_il_override is not None:
        return bool(_high_il_override)
    if os.name != "nt":
        return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return False
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(needed))
        if not needed.value:
            return False
        buf = (ctypes.c_ubyte * needed.value)()
        if not advapi32.GetTokenInformation(token, 25, ctypes.byref(buf), needed.value, ctypes.byref(needed)):
            return False
        label = ctypes.cast(ctypes.byref(buf), ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
        sid_ptr = label.Label.Sid
        if not sid_ptr:
            return False
        cnt = advapi32.GetSidSubAuthorityCount(sid_ptr)[0]
        if cnt < 1:
            return False
        rid = int(advapi32.GetSidSubAuthority(sid_ptr, cnt - 1)[0])
        return rid >= 0x3000
    except Exception:
        return False
    finally:
        kernel32.CloseHandle(token)


def _has_credentials(cfg: object) -> bool:
    if not isinstance(cfg, dict):
        return False
    auth = cfg.get("auth")
    if isinstance(auth, dict) and any(bool(auth.get(k)) for k in ("OPENAI_API_KEY", "tokens", "apiKey")):
        return True
    env = cfg.get("env")
    if isinstance(env, dict) and any(k.endswith(("KEY", "TOKEN")) and bool(v) for k, v in env.items()):
        return True
    prov = cfg.get("provider")
    if isinstance(prov, dict) and any(bool(prov.get(k)) for k in ("api_key", "oauth")):
        return True
    opts = cfg.get("options")
    if isinstance(opts, dict) and bool(opts.get("apiKey")):
        return True
    return bool(cfg.get("apiKey"))


def _sanitize_https_url(website_url: Any) -> str:
    if not isinstance(website_url, str) or not website_url.strip():
        return ""
    try:
        parsed = urlsplit(website_url.strip())
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    return f"https://{parsed.netloc}{parsed.path}"


def _settings_digest(provider_name: str, settings_raw: str) -> str:
    h = hashlib.sha256()
    h.update(provider_name.encode("utf-8", errors="replace"))
    h.update(b"\x00")
    h.update(settings_raw.encode("utf-8", errors="replace"))
    return base64.urlsafe_b64encode(h.digest()).decode("ascii").rstrip("=")


def _redacted_provider_summary(row: tuple) -> dict[str, Any]:
    pid, app_type, name, cfg_raw, website_url, category, is_current, limit_daily, limit_monthly, mult, ptype = row
    role = APP_TYPE_TO_ROLE.get(str(app_type or "").lower(), "")
    cfg: dict[str, Any] = {}
    if isinstance(cfg_raw, str) and cfg_raw.strip():
        try:
            parsed = json.loads(cfg_raw)
            if isinstance(parsed, dict):
                cfg = parsed
        except ValueError:
            pass
    raw_models = cfg.get("models")
    model_names: list[str] = []
    if isinstance(raw_models, dict):
        model_names = [str(k)[:80] for k in list(raw_models.keys())[:12]]
    elif isinstance(raw_models, list):
        model_names = [str(x)[:80] for x in raw_models[:12] if isinstance(x, str)]
    summary = {
        "id": str(pid),
        "appType": str(app_type),
        "role": role,
        "name": str(name),
        "category": str(category or ""),
        "isCurrent": bool(is_current),
        "providerType": str(ptype or ""),
        "limitDailyUsd": _safe_float(limit_daily),
        "limitMonthlyUsd": _safe_float(limit_monthly),
        "costMultiplier": _safe_float(mult),
        "websiteUrl": _sanitize_https_url(website_url),
        "models": model_names,
        "hasCredentials": _has_credentials(cfg),
        "switchSupported": app_type in _SWITCHABLE_APPS,
    }
    return _sanitize_mapping(summary)


def _parse_proxy_ts(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        if not math.isfinite(float(val)):
            return None
        iv = int(val)
        if abs(iv) > 10_000_000_000:
            iv //= 1000
        return iv if 0 < iv < 32503680000 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            fv = float(s)
            return _parse_proxy_ts(fv)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
            iv = int(dt.timestamp())
            return iv if 0 < iv < 32503680000 else None
        except ValueError:
            return None
    return None


def _finite_nonneg(val: Any) -> float:
    f = _safe_float(val)
    if f is None or f < 0.0 or f > 1e12:
        return 0.0
    return f


def read_cc_switch_snapshot(
    cc_switch_dir: Path | None = None,
    *,
    local_quotas: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Read-only projection of cc-switch.db usage, cache hit ratio, cost, and redacted providers."""
    base_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir()
    db_path = base_dir / "cc-switch.db"
    eff_today = today or datetime.now().date()
    today_iso = eff_today.isoformat()
    month_prefix = eff_today.strftime("%Y-%m-")

    native_entries = (local_quotas or {}).get("entries") if isinstance(local_quotas, dict) else {}
    if not isinstance(native_entries, dict):
        native_entries = {}

    providers_by_role: dict[str, list[dict[str, Any]]] = {r: [] for r in ALL_HOSTS}
    app_stats: dict[str, dict[str, Any]] = {}
    prov_today_cost: dict[tuple[str, str], float] = {}
    prov_mon_cost: dict[tuple[str, str], float] = {}
    unattr_today_cost: dict[str, float] = {}
    unattr_mon_cost: dict[str, float] = {}
    has_provider_id_in_logs: set[str] = set()
    db_available = False

    if db_path.is_file():
        try:
            _assert_no_reparse_ancestors(db_path)
            with _provider_database(db_path, readonly=True) as conn:
                conn.execute("BEGIN")
                db_available = True
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

                if "providers" in tables:
                    p_rows = conn.execute(
                        """
                        SELECT id, app_type, name, settings_config, website_url, category,
                               is_current, limit_daily_usd, limit_monthly_usd, cost_multiplier, provider_type
                        FROM providers
                        ORDER BY app_type, sort_index, name
                        """
                    ).fetchall()
                    for row in p_rows:
                        item = _redacted_provider_summary(row)
                        role = item.get("role")
                        if role in providers_by_role:
                            providers_by_role[role].append(item)

                seen_proxy_keys: set[tuple[str, str, str, str]] = set()
                if "proxy_request_logs" in tables:
                    pr_cols = {r[1] for r in conn.execute("PRAGMA table_info(proxy_request_logs)").fetchall()}
                    pid_expr = "COALESCE(provider_id, '')" if "provider_id" in pr_cols else "''"
                    model_expr = "COALESCE(model, '')" if "model" in pr_cols else "''"
                    ts_expr = (
                        "CASE WHEN typeof(created_at) IN ('integer', 'real') THEN "
                        "CASE WHEN ABS(created_at) > 10000000000 THEN created_at / 1000.0 ELSE created_at END "
                        "ELSE strftime('%s', created_at) END"
                    )
                    sql = f"""
                        SELECT LOWER(COALESCE(app_type, '')),
                               {pid_expr},
                               {model_expr},
                               DATE({ts_expr}, 'unixepoch', 'localtime') AS local_day,
                               COUNT(*),
                               COALESCE(SUM(MAX(0, CAST(input_tokens AS INTEGER))), 0),
                               COALESCE(SUM(MAX(0, CAST(output_tokens AS INTEGER))), 0),
                               COALESCE(SUM(MAX(0, CAST(cache_read_tokens AS INTEGER))), 0),
                               COALESCE(SUM(MAX(0, CAST(cache_creation_tokens AS INTEGER))), 0),
                               COALESCE(SUM(CASE WHEN ABS(CAST(total_cost_usd AS REAL)) < 1e12 THEN MAX(0.0, CAST(total_cost_usd AS REAL)) ELSE 0.0 END), 0.0),
                               MAX(CAST({ts_expr} AS INTEGER))
                        FROM proxy_request_logs
                        GROUP BY 1, 2, 3, 4
                    """
                    for row in conn.execute(sql).fetchall():
                        app = str(row[0] or "").lower()
                        pid = str(row[1] or "")
                        model = str(row[2] or "")
                        local_day = str(row[3] or "")
                        if not local_day or local_day > today_iso:
                            continue
                        if local_day:
                            seen_proxy_keys.add((app, local_day, pid, model))
                        st = app_stats.setdefault(app, {
                            "requestCount": 0, "inputTokens": 0, "outputTokens": 0,
                            "cacheReadTokens": 0, "cacheCreationTokens": 0,
                            "totalCostUsd": 0.0, "todayCostUsd": 0.0, "monthlyCostUsd": 0.0,
                            "lastTs": 0,
                        })
                        st["requestCount"] += max(0, int(row[4] or 0))
                        st["inputTokens"] += max(0, int(row[5] or 0))
                        st["outputTokens"] += max(0, int(row[6] or 0))
                        st["cacheReadTokens"] += max(0, int(row[7] or 0))
                        st["cacheCreationTokens"] += max(0, int(row[8] or 0))
                        cost = _finite_nonneg(row[9])
                        st["totalCostUsd"] += cost
                        if pid:
                            has_provider_id_in_logs.add(app)
                        if local_day == today_iso:
                            st["todayCostUsd"] += cost
                            if pid:
                                prov_today_cost[(app, pid)] = prov_today_cost.get((app, pid), 0.0) + cost
                            elif cost > 0.0:
                                unattr_today_cost[app] = unattr_today_cost.get(app, 0.0) + cost
                        if local_day.startswith(month_prefix) and (today is None or local_day <= today_iso):
                            st["monthlyCostUsd"] += cost
                            if pid:
                                prov_mon_cost[(app, pid)] = prov_mon_cost.get((app, pid), 0.0) + cost
                            elif cost > 0.0:
                                unattr_mon_cost[app] = unattr_mon_cost.get(app, 0.0) + cost
                        ts_val = _parse_proxy_ts(row[10])
                        if ts_val is not None:
                            st["lastTs"] = max(st["lastTs"], ts_val)

                if "usage_daily_rollups" in tables:
                    ru_cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_daily_rollups)").fetchall()}
                    ru_pid_expr = "COALESCE(provider_id, '')" if "provider_id" in ru_cols else "''"
                    ru_model_expr = "COALESCE(model, '')" if "model" in ru_cols else "''"
                    for row in conn.execute(
                        f"""
                        SELECT LOWER(COALESCE(app_type, '')), date, {ru_pid_expr}, {ru_model_expr},
                               COALESCE(request_count, 0),
                               COALESCE(input_tokens, 0),
                               COALESCE(output_tokens, 0),
                               COALESCE(cache_read_tokens, 0),
                               COALESCE(cache_creation_tokens, 0),
                               COALESCE(CAST(total_cost_usd AS REAL), 0.0)
                        FROM usage_daily_rollups
                        """
                    ).fetchall():
                        app = str(row[0] or "").lower()
                        day = str(row[1] or "")[:10]
                        pid = str(row[2] or "")
                        model = str(row[3] or "")
                        if not day:
                            continue
                        if day > today_iso:
                            continue
                        if (app, day, pid, model) in seen_proxy_keys:
                            continue
                        st = app_stats.setdefault(app, {
                            "requestCount": 0, "inputTokens": 0, "outputTokens": 0,
                            "cacheReadTokens": 0, "cacheCreationTokens": 0,
                            "totalCostUsd": 0.0, "todayCostUsd": 0.0, "monthlyCostUsd": 0.0,
                            "lastTs": 0,
                        })
                        st["requestCount"] += max(0, int(row[4] or 0))
                        st["inputTokens"] += max(0, int(row[5] or 0))
                        st["outputTokens"] += max(0, int(row[6] or 0))
                        st["cacheReadTokens"] += max(0, int(row[7] or 0))
                        st["cacheCreationTokens"] += max(0, int(row[8] or 0))
                        cost = _finite_nonneg(row[9])
                        st["totalCostUsd"] += cost
                        if pid:
                            has_provider_id_in_logs.add(app)
                        if day == today_iso:
                            st["todayCostUsd"] += cost
                            if pid:
                                prov_today_cost[(app, pid)] = prov_today_cost.get((app, pid), 0.0) + cost
                            elif cost > 0.0:
                                unattr_today_cost[app] = unattr_today_cost.get(app, 0.0) + cost
                        if day.startswith(month_prefix) and (today is None or day <= today_iso):
                            st["monthlyCostUsd"] += cost
                            if pid:
                                prov_mon_cost[(app, pid)] = prov_mon_cost.get((app, pid), 0.0) + cost
                            elif cost > 0.0:
                                unattr_mon_cost[app] = unattr_mon_cost.get(app, 0.0) + cost
                        try:
                            d_ts = int(datetime.fromisoformat(day).timestamp())
                            st["lastTs"] = max(st["lastTs"], d_ts)
                        except (ValueError, OverflowError):
                            pass
        except (sqlite3.Error, OSError, PermissionError, ValueError, OverflowError):
            db_available = False
            app_stats.clear()
            providers_by_role = {r: [] for r in ALL_HOSTS}

    quotas_out: dict[str, dict[str, Any]] = {}
    for role in ALL_HOSTS:
        apps = ROLE_TO_APP_TYPES.get(role, ())
        req_cnt = inp_tok = out_tok = cache_read = cache_create = last_ts = 0
        tot_cost = today_cost = mon_cost = 0.0
        for app in apps:
            st = app_stats.get(app)
            if not st:
                continue
            req_cnt += st["requestCount"]
            inp_tok += st["inputTokens"]
            out_tok += st["outputTokens"]
            cache_read += st["cacheReadTokens"]
            cache_create += st["cacheCreationTokens"]
            tot_cost += st["totalCostUsd"]
            today_cost += st["todayCostUsd"]
            mon_cost += st["monthlyCostUsd"]
            last_ts = max(last_ts, st["lastTs"])

        denom = inp_tok + cache_read + cache_create
        cache_hit = round(cache_read / float(denom), 4) if denom > 0 else None

        provs = providers_by_role.get(role, [])
        active = next((p for p in provs if p.get("isCurrent")), provs[0] if len(provs) == 1 else None)

        native = native_entries.get(role) if isinstance(native_entries.get(role), dict) else {}
        rem_ratio = native.get("ratio")
        if rem_ratio is None and active:
            a_app = str(active.get("appType") or "").lower()
            a_pid = str(active.get("id") or "")
            multi_provider = len(provs) > 1
            lim_d = active.get("limitDailyUsd")
            lim_m = active.get("limitMonthlyUsd")
            has_lim_d = isinstance(lim_d, (int, float)) and lim_d > 0
            has_lim_m = isinstance(lim_m, (int, float)) and lim_m > 0
            ambiguous_daily = multi_provider and has_lim_d and unattr_today_cost.get(a_app, 0.0) > 0.0
            ambiguous_monthly = multi_provider and has_lim_m and unattr_mon_cost.get(a_app, 0.0) > 0.0
            if not (ambiguous_daily or ambiguous_monthly):
                if a_app in has_provider_id_in_logs:
                    extra_d = unattr_today_cost.get(a_app, 0.0) if not multi_provider else 0.0
                    extra_m = unattr_mon_cost.get(a_app, 0.0) if not multi_provider else 0.0
                    p_today = prov_today_cost.get((a_app, a_pid), 0.0) + extra_d
                    p_mon = prov_mon_cost.get((a_app, a_pid), 0.0) + extra_m
                elif not multi_provider:
                    p_today = today_cost
                    p_mon = mon_cost
                else:
                    p_today = 0.0
                    p_mon = 0.0
                ratios: list[float] = []
                if has_lim_d:
                    ratios.append(max(0.0, min(1.0, 1.0 - p_today / float(lim_d))))
                if has_lim_m:
                    ratios.append(max(0.0, min(1.0, 1.0 - p_mon / float(lim_m))))
                if ratios:
                    rem_ratio = round(min(ratios), 4)

        has_any = bool(
            rem_ratio is not None
            or native.get("context_ratio") is not None
            or native.get("cache_hit_ratio") is not None
            or cache_hit is not None
            or req_cnt > 0
            or provs
        )
        if not has_any:
            continue

        effective_cache = native.get("cache_hit_ratio") if native.get("cache_hit_ratio") is not None else cache_hit
        last_date = datetime.fromtimestamp(last_ts).date().isoformat() if last_ts > 0 else ""
        src = "cc_switch_sqlite" if (db_available and (req_cnt > 0 or provs)) else ("native" if native else "unavailable")

        quotas_out[role] = {
            "source": src,
            "remainingRatio": rem_ratio,
            "fiveHourRatio": native.get("five_hour_ratio"),
            "weeklyRatio": native.get("weekly_ratio"),
            "contextRatio": native.get("context_ratio"),
            "cacheHitRatio": effective_cache,
            "requestCount": req_cnt,
            "inputTokens": inp_tok,
            "outputTokens": out_tok,
            "cacheReadTokens": cache_read,
            "cacheCreationTokens": cache_create,
            "todayCostUsd": round(today_cost, 4),
            "monthlyCostUsd": round(mon_cost, 4),
            "totalCostUsd": round(tot_cost, 4),
            "lastDataDate": last_date,
            "activeProvider": (
                {
                    "id": active["id"],
                    "name": active["name"],
                    "appType": active["appType"],
                    "category": active.get("category", ""),
                }
                if active
                else None
            ),
            "providerCount": len(provs),
        }

    return {
        "schema": "teamup.cc_switch_snapshot.v1",
        "dbAvailable": db_available,
        "quotas": quotas_out,
        "providersByRole": providers_by_role,
    }


_MAX_QUEUE_BYTES = 262144


def target_files_for_app_type(app_type: str, home_dir: Path) -> list[Path]:
    app = str(app_type or "").strip().lower()
    if app == "codex":
        return [home_dir / ".codex" / "config.toml", home_dir / ".codex" / "auth.json"]
    if app == "kimi":
        return [home_dir / ".kimi-code" / "config.toml"]
    if app == "opencode":
        cfg1 = home_dir / ".config" / "opencode" / "opencode.json"
        _assert_no_reparse_ancestors(cfg1)
        if cfg1.exists():
            return [cfg1]
        cfg2 = home_dir / ".opencode" / "config.json"
        _assert_no_reparse_ancestors(cfg2)
        return [cfg2 if cfg2.exists() else cfg1]
    raise ValueError("provider_switch_format_unsupported")


class SwitchQueueStore:
    """Thread-safe and process-safe atomic JSON queue for provider switch requests."""

    def __init__(self, queue_path: Path):
        self.path = Path(queue_path)
        self._lock = threading.Lock()

    @contextmanager
    def _cross_process_lock(self):
        with desktop_profile_io(), self._lock:
            _assert_no_reparse_ancestors(self.path.parent)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            _assert_no_reparse_ancestors(lock_path)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if os.name == "nt":
                    import msvcrt
                    deadline = time.monotonic() + 5.0
                    while True:
                        try:
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise TimeoutError("switch_queue_lock_timeout")
                            time.sleep(0.02)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(fd)

    def _read_unlocked(self, *, fail_on_unreadable: bool = False) -> list[dict[str, Any]]:
        _assert_no_reparse_ancestors(self.path)
        if not os.path.lexists(str(self.path)) or not self.path.is_file():
            return []
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                st = self.path.lstat()
                if st.st_size > _MAX_QUEUE_BYTES:
                    if fail_on_unreadable:
                        raise RuntimeError("switch_queue_too_large")
                    return []
                if st.st_size == 0:
                    return []
                raw_text = _pinned_read_bytes(self.path, expected_root=self.path.parent).decode("utf-8")
                if not raw_text.strip():
                    return []
                raw = json.loads(raw_text)
                if not isinstance(raw, list):
                    if fail_on_unreadable:
                        raise RuntimeError("switch_queue_corrupt")
                    return []
                return [item for item in raw if isinstance(item, dict)]
            except PermissionError as exc:
                last_exc = exc
                if attempt < 4:
                    time.sleep(0.02)
                    continue
            except (OSError, ValueError) as exc:
                last_exc = exc
                break
        if fail_on_unreadable:
            raise RuntimeError("switch_queue_unreadable") from last_exc
        return []

    def _write_unlocked(self, items: list[dict[str, Any]]) -> None:
        _assert_no_reparse_ancestors(self.path.parent)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_reparse_ancestors(self.path)
        trimmed = items[-_MAX_QUEUE_ITEMS:]
        fd, tmp = tempfile.mkstemp(prefix=".switchq-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(trimmed, stream, ensure_ascii=False, indent=2)
            _assert_no_reparse_ancestors(self.path)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def list_items(self, *, status: str | None = None) -> list[dict[str, Any]]:
        try:
            with self._cross_process_lock():
                items = self._read_unlocked(fail_on_unreadable=False)
        except (PermissionError, TimeoutError, OSError):
            return []
        if status:
            items = [it for it in items if it.get("status") == status]
        out: list[dict[str, Any]] = []
        for it in items:
            san = _sanitize_mapping(it)
            san.pop("backupDir", None)
            out.append(san)
        return out

    def enqueue(
        self,
        *,
        role: str,
        app_type: str,
        provider_id: str,
        provider_name: str,
        target_files: list[str],
        requested_by: str = "workbench",
        reason: str = "",
    ) -> dict[str, Any]:
        if app_type not in _SWITCHABLE_APPS:
            raise ValueError("provider_switch_format_unsupported")
        if APP_TYPE_TO_ROLE[app_type] != role or not _SAFE_ID_RE.fullmatch(provider_id):
            raise ValueError("invalid_switch_request")
        req = _sanitize_mapping({
            "requestId": f"SW-{uuid.uuid4().hex[:12].upper()}",
            "role": role,
            "appType": app_type,
            "providerId": provider_id,
            "providerName": str(provider_name or provider_id)[:120],
            "targetFiles": [str(p) for p in target_files],
            "status": "pending_approval",
            "requiresHighIl": True,
            "applied": False,
            "requestedBy": str(requested_by or "workbench")[:64],
            "reason": str(reason or "")[:300],
            "requestedAt": _utc_now_iso(),
            "decidedAt": "",
            "backupTag": "",
            "error": "",
        })
        with self._cross_process_lock():
            items = self._read_unlocked(fail_on_unreadable=True)
            items.append(req)
            self._write_unlocked(items)
        return req

    def decide_pending(self, request_id, decision):
        """Serialize pending-row validation and its outcome, including concurrent approvers."""
        with self._cross_process_lock():
            items = self._read_unlocked(fail_on_unreadable=True)
            matches = [i for i in items if i.get("requestId") == request_id]
            if len(matches) != 1 or matches[0].get("status") != "pending_approval":
                raise ValueError("switch_request_not_pending")
            item = matches[0]
            outcome = decision(item)
            item.update(outcome, decidedAt=_utc_now_iso())
            self._write_unlocked(items)
            return _sanitize_mapping(item)

    def update_decision(
        self,
        request_id: str,
        *,
        status: str,
        applied: bool,
        backup_dir: str = "",
        error: str = "",
    ) -> dict[str, Any] | None:
        if status not in ("pending_approval", "applied", "rejected", "failed"):
            raise ValueError("invalid_switch_status")
        backup_tag = Path(backup_dir).name[:120] if str(backup_dir or "").strip() else ""
        with self._cross_process_lock():
            items = self._read_unlocked(fail_on_unreadable=True)
            updated: dict[str, Any] | None = None
            for idx, it in enumerate(items):
                if it.get("requestId") == request_id:
                    new_it = _sanitize_mapping({
                        **it,
                        "status": status,
                        "applied": bool(applied),
                        "decidedAt": _utc_now_iso(),
                        "backupTag": backup_tag,
                        "error": _redact_text(str(error or ""))[:300],
                    })
                    new_it.pop("backupDir", None)
                    items[idx] = new_it
                    updated = new_it
                    break
            if updated is not None:
                self._write_unlocked(items)
            return updated


_PINNED_EXPECTED_ROOT_LOCAL = threading.local()


@contextmanager
def _pinned_expected_root_scope(root: Path | None):
    prev = getattr(_PINNED_EXPECTED_ROOT_LOCAL, "root", None)
    _PINNED_EXPECTED_ROOT_LOCAL.root = root
    try:
        yield
    finally:
        _PINNED_EXPECTED_ROOT_LOCAL.root = prev


def _atomic_write_bytes(
    dest: Path,
    data: bytes,
    *,
    expected_root: Path | None = None,
    owner_only_dacl: bool = False,
) -> None:
    eff_root = expected_root if expected_root is not None else getattr(_PINNED_EXPECTED_ROOT_LOCAL, "root", None)
    _ensure_dir_pinned(dest.parent, expected_root=eff_root, owner_only_dacl=owner_only_dacl)
    with _pinned_open_dir(dest.parent, expected_root=eff_root):
        _assert_no_reparse_ancestors(dest)
        if os.path.lexists(str(dest)):
            if os.name == "nt":
                h = _win32_open_handle(dest, access=0x80000000, share=0x7, flags=0x02200000)
                try:
                    _win32_verify_open_handle(h, eff_root, is_dir=False)
                finally:
                    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(h)
        fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
        try:
            with os.fdopen(fd, "wb") as stream:
                if os.name == "nt":
                    _set_owner_only_dacl(Path(tmp), is_dir=False)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            _assert_no_reparse_ancestors(dest)
            os.replace(tmp, dest)
            if os.name == "nt":
                h_after = _win32_open_handle(dest, access=0x80000000, share=0x7, flags=0x02200000)
                try:
                    _win32_verify_open_handle(h_after, eff_root, is_dir=False)
                finally:
                    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(h_after)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _atomic_write_text(dest: Path, content: str) -> None:
    _atomic_write_bytes(dest, content.encode("utf-8"))


def _fmt_toml_key(p: str) -> str:
    return p if re.fullmatch(r"[A-Za-z0-9_-]+", p) else json.dumps(p, ensure_ascii=False)


def _toml_value(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, dict):
        return "{" + ", ".join(f"{_fmt_toml_key(str(k))} = {_toml_value(v)}" for k, v in val.items()) + "}"
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(v) for v in val) + "]"
    return json.dumps(str(val), ensure_ascii=False)


def _dump_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []

    def _is_aot(v: object) -> bool:
        return isinstance(v, list) and bool(v) and all(isinstance(it, dict) for it in v)

    def _emit_table_body(prefix: list[str], obj: dict[str, Any]) -> None:
        scalars: list[tuple[str, Any]] = []
        tables: list[tuple[str, dict[str, Any]]] = []
        aot_lists: list[tuple[str, list[dict[str, Any]]]] = []
        for k, v in obj.items():
            if isinstance(v, dict):
                tables.append((k, v))
            elif _is_aot(v):
                aot_lists.append((k, v))
            else:
                scalars.append((k, v))
        for k, v in scalars:
            lines.append(f"{_fmt_toml_key(k)} = {_toml_value(v)}")
        for k, sub in tables:
            _emit_mapping(prefix + [k], sub)
        for k, items in aot_lists:
            hdr = ".".join(_fmt_toml_key(p) for p in (prefix + [k]))
            for entry in items:
                lines.append("")
                lines.append(f"[[{hdr}]]")
                _emit_table_body(prefix + [k], entry)

    def _emit_mapping(prefix: list[str], obj: dict[str, Any]) -> None:
        if prefix:
            has_direct = any(not isinstance(v, dict) and not _is_aot(v) for v in obj.values())
            if has_direct or not obj:
                lines.append("")
                lines.append("[" + ".".join(_fmt_toml_key(p) for p in prefix) + "]")
        _emit_table_body(prefix, obj)

    _emit_mapping([], data)
    return "\n".join(lines).lstrip("\n") + "\n"


def _extract_opencode_model(provider_id: str, settings_config: dict[str, Any]) -> str:
    raw = settings_config.get("model") or settings_config.get("default_model")
    if isinstance(raw, str) and raw.strip():
        cand = raw.strip()
    else:
        models = settings_config.get("models")
        cand = ""
        if isinstance(models, dict):
            first = next(iter(models.keys()), None)
            if isinstance(first, str) and first.strip():
                cand = first.strip()
        elif isinstance(models, list):
            for it in models:
                if isinstance(it, str) and it.strip():
                    cand = it.strip()
                    break
    if not cand:
        raise ValueError("opencode_provider_missing_model")
    return cand if cand.startswith(f"{provider_id}/") else f"{provider_id}/{cand}"


def _build_target_writes(
    app_type: str,
    provider_id: str,
    provider_name: str,
    settings_config: dict[str, Any],
    home_dir: Path,
) -> list[tuple[Path, str]]:
    app = str(app_type or "").strip().lower()
    if app == "codex":
        cfg_text = settings_config.get("config")
        auth_obj = settings_config.get("auth")
        if not isinstance(cfg_text, str) and not isinstance(auth_obj, dict):
            raise ValueError("codex_provider_missing_config_and_auth")
        writes: list[tuple[Path, str]] = []
        if isinstance(cfg_text, str):
            try:
                parsed_config = tomllib.loads(cfg_text)
                if not any(isinstance(parsed_config.get(k), str) and parsed_config[k].strip() for k in ("model", "model_provider")):
                    raise ValueError("codex_provider_model_missing")
            except tomllib.TOMLDecodeError as exc:
                raise ValueError("codex_config_toml_invalid") from exc
            writes.append((home_dir / ".codex" / "config.toml", cfg_text))
        if isinstance(auth_obj, dict):
            if not _has_credentials({"auth": auth_obj}):
                raise ValueError("codex_provider_auth_missing")
            writes.append((home_dir / ".codex" / "auth.json", json.dumps(auth_obj, ensure_ascii=False, indent=2) + "\n"))
        return writes

    if app == "kimi":
        target = home_dir / ".kimi-code" / "config.toml"
        _assert_no_reparse_ancestors(target)
        existing: dict[str, Any] = {}
        if os.path.lexists(str(target)):
            try:
                raw_txt = _pinned_read_bytes(target, expected_root=home_dir).decode("utf-8")
                parsed_existing = tomllib.loads(raw_txt)
            except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise ValueError("corrupt_client_config:kimi") from exc
            if not isinstance(parsed_existing, dict):
                raise ValueError("corrupt_client_config:kimi")
            existing = parsed_existing
        if any(k in existing and not isinstance(existing[k], dict) for k in ("providers", "models")):
            raise ValueError("corrupt_client_config:kimi")
        provs = existing.get("providers") if isinstance(existing.get("providers"), dict) else {}
        if not isinstance(settings_config.get("provider"), dict) or not isinstance(settings_config.get("models"), dict) or not settings_config["models"]:
            raise ValueError("kimi_provider_model_missing")
        provs[provider_id] = settings_config["provider"]
        existing["providers"] = provs
        models = existing.get("models") if isinstance(existing.get("models"), dict) else {}
        for key, model in settings_config["models"].items():
            if not isinstance(model, dict) or not key.strip() or model.get("provider", provider_id) != provider_id:
                raise ValueError("kimi_model_provider_mismatch")
            models[key] = {**model, "provider": provider_id}
        existing["default_model"] = next(iter(settings_config["models"]))
        existing["models"] = models
        rendered = _dump_toml(existing)
        try:
            roundtrip = tomllib.loads(rendered)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError("kimi_toml_roundtrip_invalid") from exc
        if roundtrip != existing:
            raise ValueError("kimi_toml_roundtrip_mismatch")
        return [(target, rendered)]

    if app == "opencode":
        target = target_files_for_app_type("opencode", home_dir)[0]
        _assert_no_reparse_ancestors(target)
        existing = {}
        if os.path.lexists(str(target)):
            try:
                loaded = json.loads(_pinned_read_bytes(target, expected_root=home_dir).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError("corrupt_client_config:opencode") from exc
            if not isinstance(loaded, dict):
                raise ValueError("corrupt_client_config:opencode")
            existing = loaded
        prov_map = existing.get("provider")
        if prov_map is None:
            prov_map = {}
        elif not isinstance(prov_map, dict):
            raise ValueError("corrupt_client_config:opencode")
        prov_map[provider_id] = settings_config
        existing["provider"] = prov_map
        existing["model"] = _extract_opencode_model(provider_id, settings_config)
        return [(target, json.dumps(existing, ensure_ascii=False, indent=2) + "\n")]

    raise ValueError(f"unsupported_app_type:{app_type}")


@desktop_profile_io()
def verify_switch_request_against_db(
    request: dict[str, Any] | None,
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Re-verify a queued switch request against read-only cc-switch.db to prevent Medium-IL tampering."""
    if not isinstance(request, dict):
        return None
    req_id = str(request.get("requestId") or "").strip()
    app_type = str(request.get("appType") or "").strip().lower()
    provider_id = str(request.get("providerId") or "").strip()
    if not _SAFE_ID_RE.fullmatch(req_id) or app_type not in _SWITCHABLE_APPS or not _SAFE_ID_RE.fullmatch(provider_id):
        return None
    role = APP_TYPE_TO_ROLE.get(app_type, "")
    if not role:
        return None
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(base_home)
    db_path = cc_dir / "cc-switch.db"
    if not db_path.is_file():
        return None
    try:
        _assert_no_reparse_ancestors(db_path)
        targets = target_files_for_app_type(app_type, base_home)
        for t in targets:
            _assert_no_reparse_ancestors(t)
        with _provider_database(db_path, readonly=True) as conn:
            row = conn.execute(
                "SELECT id, name, settings_config FROM providers WHERE app_type = ? AND id = ?",
                (app_type, provider_id),
            ).fetchone()
    except (PermissionError, sqlite3.Error, OSError, ValueError):
        return None
    if row is None:
        return None
    prov_name = str(row[1] or row[0])
    settings_raw = str(row[2] or "{}")
    try:
        parsed_settings = json.loads(settings_raw)
    except ValueError:
        return None
    if not isinstance(parsed_settings, dict):
        return None
    return _sanitize_mapping({
        **request,
        "requestId": req_id,
        "role": role,
        "appType": app_type,
        "providerId": str(row[0]),
        "providerName": prov_name[:120],
        "settingsDigest": _settings_digest(prov_name, settings_raw),
        "targetFiles": [str(t) for t in targets],
    })


def _restore_target_backups(
    backups: list[tuple[Path, Path | None]],
    *,
    cc_dir: Path,
    base_home: Path,
) -> None:
    for dest, bkp in backups:
        _assert_no_reparse_ancestors(dest)
        if bkp is not None and bkp.is_file():
            raw = _pinned_read_bytes(bkp, expected_root=cc_dir)
            _atomic_write_bytes(dest, raw, expected_root=base_home)
        elif bkp is not None:
            raise ValueError("switch_backup_missing")
        elif bkp is None and os.path.lexists(str(dest)):
            if os.name == "nt":
                h = _win32_open_handle(dest, access=0x80000000, share=0x7, flags=0x02200000)
                try:
                    _win32_verify_open_handle(h, base_home, is_dir=False)
                finally:
                    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(h)
            dest.unlink(missing_ok=True)


def _restore_prev_db_current(conn: sqlite3.Connection, app_type: str, prev_ids: list[str]) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE providers SET is_current = 0 WHERE app_type = ?", (app_type,))
    for pid in prev_ids:
        if conn.execute("UPDATE providers SET is_current = 1 WHERE app_type = ? AND id = ?", (app_type, pid)).rowcount != 1:
            raise ValueError("switch_prior_provider_missing")
    conn.commit()


def _verify_applied_targets(
    conn: sqlite3.Connection,
    *,
    app_type: str,
    provider_id: str,
    writes: list[tuple[Path, str]],
    base_home: Path,
) -> None:
    curr_rows = conn.execute(
        "SELECT id FROM providers WHERE app_type = ? AND is_current = 1", (app_type,),
    ).fetchall()
    if [str(r[0]) for r in curr_rows] != [provider_id]:
        raise ValueError("provider_post_write_db_mismatch")
    for dest, expected_content in writes:
        actual_bytes = _pinned_read_bytes(dest, expected_root=base_home)
        exp_bytes = expected_content.encode("utf-8")
        if hashlib.sha256(actual_bytes).hexdigest() != hashlib.sha256(exp_bytes).hexdigest():
            raise ValueError(f"target_post_write_digest_mismatch:{dest.name}")
        text = actual_bytes.decode("utf-8")
        if app_type == "codex":
            if dest.name == "config.toml":
                tomllib.loads(text)
            elif dest.name == "auth.json" and not isinstance(json.loads(text), dict):
                raise ValueError("codex_post_write_auth_invalid")
        elif app_type == "kimi":
            parsed = tomllib.loads(text)
            provs = parsed.get("providers") if isinstance(parsed.get("providers"), dict) else {}
            selected = parsed.get("models", {}).get(parsed.get("default_model"))
            if provider_id not in provs or not isinstance(selected, dict) or selected.get("provider") != provider_id:
                raise ValueError("kimi_post_write_provider_missing")
        elif app_type == "opencode":
            parsed = json.loads(text)
            provs = parsed.get("provider") if isinstance(parsed.get("provider"), dict) else {}
            model_val = str(parsed.get("model") or "")
            if provider_id not in provs or not model_val.startswith(f"{provider_id}/"):
                raise ValueError("opencode_post_write_mismatch")


@desktop_profile_io()
def reconcile_incomplete_switches(*, cc_switch_dir: Path | None = None, home_dir: Path | None = None):
    home = Path(home_dir) if home_dir is not None else Path.home()
    root = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(home)
    if not (root / "backups").is_dir():
        return []
    with SwitchQueueStore(root / "teamup-switch-transaction")._cross_process_lock():
        return _reconcile_incomplete_switches(cc_switch_dir=root, home_dir=home)


def _reconcile_incomplete_switches(
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Roll back any interrupted switch intent left in 'applying' state on disk."""
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(base_home)
    backups_root = cc_dir / "backups"
    if not backups_root.is_dir():
        return []
    _assert_no_reparse_ancestors(cc_dir)
    _assert_no_reparse_ancestors(backups_root)
    db_path = cc_dir / "cc-switch.db"
    reconciled: list[dict[str, Any]] = []
    for bdir in sorted(backups_root.glob("teamup-switch-*")):
        if not bdir.is_dir():
            continue
        intent_path = bdir / "intent.json"
        if not os.path.lexists(str(intent_path)):
            continue
        try:
            raw = _pinned_read_bytes(intent_path, expected_root=cc_dir)
            intent = json.loads(raw.decode("utf-8"))
        except (OSError, PermissionError, UnicodeDecodeError, ValueError):
            raise ValueError("unreadable_switch_intent") from None
        if not isinstance(intent, dict) or intent.get("schema") != "teamup.switch_intent.v1":
            raise ValueError("invalid_switch_intent")
        if intent.get("state") != "applying":
            continue
        app_type = str(intent.get("appType") or "").strip().lower()
        if app_type not in APP_TYPE_TO_ROLE or not _SAFE_ID_RE.fullmatch(str(intent.get("providerId") or "")):
            raise ValueError("invalid_switch_intent")
        prev_ids = intent.get("prevCurrentIds")
        if not isinstance(prev_ids, list) or any(not isinstance(p, str) or not _SAFE_ID_RE.fullmatch(p) for p in prev_ids):
            raise ValueError("invalid_switch_intent")
        allowed = {str(p): p for p in target_files_for_app_type(app_type, base_home)}
        entries = intent.get("targets")
        if not isinstance(entries, list) or not 0 < len(entries) <= len(allowed):
            raise ValueError("invalid_switch_intent_targets")
        backups = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict) or type(entry.get("existed")) is not bool:
                raise ValueError("reconcile_target_not_allowlisted")
            dest = allowed.pop(str(entry.get("target")), None)
            if dest is None:
                raise ValueError("reconcile_target_not_allowlisted")
            bkp_name = f"{index:02d}-{dest.name}" if entry["existed"] else ""
            if entry.get("backupFile") != bkp_name:
                raise ValueError("invalid_switch_backup")
            backup = bdir / bkp_name if bkp_name else None
            before = entry.get("beforeSha256")
            after = entry.get("afterSha256")
            if (not isinstance(after, str) or not re.fullmatch(r"[0-9a-f]{64}", after)
                    or (backup is None and before is not None)
                    or (backup is not None and hashlib.sha256(_pinned_read_bytes(backup, expected_root=bdir)).hexdigest() != before)):
                raise ValueError("invalid_switch_backup")
            _assert_no_reparse_ancestors(dest)
            current = hashlib.sha256(_pinned_read_bytes(dest, expected_root=base_home)).hexdigest() if dest.exists() else None
            if current not in (before, after):
                raise ValueError("switch_target_changed_after_interruption")
            backups.append((dest, backup))
        _assert_no_reparse_ancestors(db_path)
        with _provider_database(db_path, readonly=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current_ids = {r[0] for r in conn.execute("SELECT id FROM providers WHERE app_type=? AND is_current=1", (app_type,))}
            if current_ids not in (set(prev_ids), {intent["providerId"]}):
                raise ValueError("switch_selection_changed_after_interruption")
            _restore_target_backups(backups, cc_dir=cc_dir, base_home=base_home)
            _restore_prev_db_current(conn, app_type, prev_ids)
        intent["state"] = "rolled_back"
        intent["reconciledAt"] = _utc_now_iso()
        _atomic_write_bytes(
            intent_path,
            json.dumps(intent, ensure_ascii=False, indent=2).encode("utf-8"),
            expected_root=cc_dir,
            owner_only_dacl=True,
        )
        reconciled.append(_sanitize_mapping({
            "requestId": str(intent.get("requestId") or ""),
            "appType": app_type,
            "state": "rolled_back",
            "backupTag": bdir.name,
        }))
    return reconciled


def apply_provider_switch(
    request: dict[str, Any],
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
    require_high_il: bool = True,
    _high_il_override: bool | None = None,
    expected_settings_digest: str | None = None,
) -> dict[str, Any]:
    """Enforce High IL, back up live files (``live-first-write``), and apply switch atomically."""
    if require_high_il and not is_process_high_il(_high_il_override):
        raise PermissionError("provider_switch_requires_high_il")

    with desktop_profile_io():
        home = Path(home_dir) if home_dir is not None else Path.home()
        root = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(home)
        if not (root / "cc-switch.db").is_file():
            raise FileNotFoundError("cc_switch_db_not_found")
        with SwitchQueueStore(root / "teamup-switch-transaction")._cross_process_lock():
            return _apply_provider_switch(request, cc_switch_dir=root, home_dir=home, expected_settings_digest=expected_settings_digest)


def _apply_provider_switch(request, *, cc_switch_dir, home_dir, expected_settings_digest):
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(base_home)
    db_path = cc_dir / "cc-switch.db"
    if not db_path.is_file():
        raise FileNotFoundError("cc_switch_db_not_found")
    _assert_no_reparse_ancestors(cc_dir)
    _assert_no_reparse_ancestors(db_path)

    app_type = str(request.get("appType") or "").strip().lower()
    provider_id = str(request.get("providerId") or "").strip()
    req_id = str(request.get("requestId") or f"SW-{uuid.uuid4().hex[:10].upper()}").strip()
    want_digest = str(expected_settings_digest or request.get("settingsDigest") or "").strip()
    if app_type not in _SWITCHABLE_APPS:
        raise ValueError("provider_switch_format_unsupported")
    if not _SAFE_ID_RE.fullmatch(req_id) or not _SAFE_ID_RE.fullmatch(provider_id):
        raise ValueError("invalid_switch_request")

    _reconcile_incomplete_switches(cc_switch_dir=cc_dir, home_dir=base_home)

    targets = target_files_for_app_type(app_type, base_home)
    if request.get("targetFiles") is not None and request["targetFiles"] != [str(t) for t in targets]:
        raise ValueError("provider_targets_changed_since_preview")
    allowed_targets = {p.resolve() for p in targets}

    with _provider_database(db_path, readonly=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, name, settings_config FROM providers WHERE app_type = ? AND id = ?",
            (app_type, provider_id),
        ).fetchone()
        if row is None:
            raise ValueError("provider_not_found")
        prov_name = str(row[1] or provider_id)
        settings_raw = str(row[2] or "{}")
        if want_digest and _settings_digest(prov_name, settings_raw) != want_digest:
            raise ValueError("provider_config_changed_since_preview")
        try:
            settings_cfg = json.loads(settings_raw)
        except ValueError as exc:
            raise ValueError("provider_config_corrupt") from exc
        if not isinstance(settings_cfg, dict):
            raise ValueError("provider_config_invalid")

        prev_current_ids = [
            str(r[0]) for r in conn.execute(
                "SELECT id FROM providers WHERE app_type = ? AND is_current = 1", (app_type,),
            ).fetchall()
        ]

        _ensure_dir_pinned(base_home)
        writes = _build_target_writes(app_type, provider_id, prov_name, settings_cfg, base_home)
        for dest, _ in writes:
            _assert_no_reparse_ancestors(dest)
            if dest.resolve() not in allowed_targets:
                raise PermissionError(f"target_path_not_allowlisted:{dest}")

        backups_root = cc_dir / "backups"
        # A receipt lost between the committed journal and queue write must not reapply.
        tag = hashlib.sha256(req_id.encode()).hexdigest()[:32]
        backup_dir = backups_root / f"teamup-switch-{tag}"
        intent_path = backup_dir / "intent.json"
        if intent_path.exists():
            journal = json.loads(_pinned_read_bytes(intent_path, expected_root=cc_dir))
            if journal.get("state") == "committed":
                if (journal.get("requestId") != req_id or journal.get("appType") != app_type
                        or journal.get("providerId") != provider_id
                        or journal.get("settingsDigest") != _settings_digest(prov_name, settings_raw)):
                    raise ValueError("switch_request_identity_changed")
                _verify_applied_targets(conn, app_type=app_type, provider_id=provider_id, writes=writes, base_home=base_home)
                return {"ok": True, "applied": True, "requestId": req_id, "backupDir": str(backup_dir), "replayed": True}
            if journal.get("state") != "rolled_back":
                raise ValueError("switch_recovery_required")
        _ensure_dir_pinned(backups_root, expected_root=cc_dir, owner_only_dacl=True)
        _ensure_dir_pinned(backup_dir, expected_root=cc_dir, owner_only_dacl=True)
        _set_owner_only_dacl(backup_dir, is_dir=True)

        intent_targets: list[dict[str, Any]] = []
        for idx, (dest, content) in enumerate(writes):
            _assert_no_reparse_ancestors(dest)
            if os.path.lexists(str(dest)):
                bkp_name = f"{idx:02d}-{dest.name}"
                bkp_file = backup_dir / bkp_name
                raw_bytes = _pinned_read_bytes(dest, expected_root=base_home)
                _atomic_write_bytes(bkp_file, raw_bytes, expected_root=cc_dir, owner_only_dacl=True)
                _atomic_write_bytes(
                    backup_dir / f"{bkp_name}.source",
                    str(dest).encode("utf-8"),
                    expected_root=cc_dir,
                    owner_only_dacl=True,
                )
                intent_targets.append({"target": str(dest), "existed": True, "backupFile": bkp_name, "beforeSha256": hashlib.sha256(raw_bytes).hexdigest()})
            else:
                intent_targets.append({"target": str(dest), "existed": False, "backupFile": "", "beforeSha256": None})
            intent_targets[-1]["afterSha256"] = hashlib.sha256(content.encode("utf-8")).hexdigest()

        intent_path = backup_dir / "intent.json"
        intent_doc: dict[str, Any] = {
            "schema": "teamup.switch_intent.v1",
            "requestId": req_id,
            "appType": app_type,
            "providerId": provider_id,
            "prevCurrentIds": prev_current_ids,
            "settingsDigest": _settings_digest(prov_name, settings_raw),
            "state": "applying",
            "startedAt": _utc_now_iso(),
            "targets": intent_targets,
        }
        _atomic_write_bytes(
            intent_path,
            json.dumps(intent_doc, ensure_ascii=False, indent=2).encode("utf-8"),
            expected_root=cc_dir,
            owner_only_dacl=True,
        )

        try:
            with _pinned_open_dir(backup_dir, expected_root=cc_dir), _pinned_expected_root_scope(base_home):
                for dest, content in writes:
                    _atomic_write_text(dest, content)
                conn.execute("UPDATE providers SET is_current = 0 WHERE app_type = ?", (app_type,))
                cur = conn.execute(
                    "UPDATE providers SET is_current = 1 WHERE app_type = ? AND id = ?",
                    (app_type, provider_id),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"provider_update_rowcount_mismatch:{cur.rowcount}")
                _verify_applied_targets(
                    conn,
                    app_type=app_type,
                    provider_id=provider_id,
                    writes=writes,
                    base_home=base_home,
                )
                conn.commit()
            intent_doc["state"] = "committed"
            intent_doc["committedAt"] = _utc_now_iso()
            _atomic_write_bytes(
                intent_path,
                json.dumps(intent_doc, ensure_ascii=False, indent=2).encode("utf-8"),
                expected_root=cc_dir,
                owner_only_dacl=True,
            )
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            try:
                _reconcile_incomplete_switches(cc_switch_dir=cc_dir, home_dir=base_home)
            except (OSError, sqlite3.Error, ValueError) as recovery_error:
                raise RuntimeError("switch_recovery_required") from recovery_error
            raise

    return _sanitize_mapping({
        "ok": True,
        "requestId": req_id,
        "role": APP_TYPE_TO_ROLE.get(app_type, ""),
        "appType": app_type,
        "providerId": provider_id,
        "providerName": prov_name,
        "backupDir": str(backup_dir),
        "updatedFiles": [str(dest) for dest, _ in writes],
        "applied": True,
        "requiresHighIl": True,
    })
