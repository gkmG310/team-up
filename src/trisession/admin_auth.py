"""Windows 管理身份、受控部署信任配置、本地命名管道管理入口与操作授权核验。

设计约束：
- 仅使用 Python 标准库与 Win32 API（ctypes），零第三方依赖。
- 真实模式下，管理账号身份来自 Windows 访问令牌（用户 SID + TokenElevation + BUILTIN\\Administrators 有效组）；
  同一账号下的未提升进程（TokenElevation == 0）按普通调用方拒绝。
- 绝不信任自报环境变量、CLI --actor、PID、窗口标题或看板令牌作为管理身份。
- 命名管道管理服务端强制 PIPE_REJECT_REMOTE_CLIENTS + 受限 SDDL，并通过 ImpersonateNamedPipeClient
  从系统线程令牌读取真实调用方 SID 与提升状态。
- 候选、日志、CLI 参数与配置不落盘明文私钥、真实令牌或未脱敏原会话标识。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows
    winreg = None  # type: ignore[assignment]


def detach_console() -> None:
    """Detach a Windows GUI process after replacing Python's console streams."""
    if os.name != "nt":
        return
    import sys

    previous = {getattr(sys, name) for name in
                ("stdin", "stdout", "stderr", "__stdin__", "__stdout__", "__stderr__")}
    sys.stdin = sys.__stdin__ = open(os.devnull, "r", encoding="utf-8")
    sys.stdout = sys.__stdout__ = open(os.devnull, "w", encoding="utf-8")
    sys.stderr = sys.__stderr__ = open(os.devnull, "w", encoding="utf-8")
    for stream in previous - {None}:
        try:
            stream.close()
        except (OSError, ValueError):
            pass
    free_console = ctypes.WinDLL("kernel32", use_last_error=True).FreeConsole
    free_console.argtypes = []
    free_console.restype = wt.BOOL
    free_console()


# Win32 常量
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
TOKEN_GROUPS = 2
TOKEN_SESSION_ID = 12
TOKEN_ELEVATION = 20
TOKEN_INTEGRITY_LEVEL = 25
TOKEN_UI_ACCESS = 26
SE_GROUP_ENABLED = 0x00000004
SE_GROUP_USE_FOR_DENY_ONLY = 0x00000010
BUILTIN_ADMINS_SID = "S-1-5-32-544"

PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_MESSAGE = 0x00000004
PIPE_READMODE_MESSAGE = 0x00000002
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
ERROR_PIPE_CONNECTED = 535
ERROR_IO_PENDING = 997
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_OPERATION_ABORTED = 995
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
FILE_FLAG_OVERLAPPED = 0x40000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x00000001
SDDL_REVISION_1 = 1
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SID_RE = re.compile(r"^S-1-\d+(?:-\d+)+$")
_SCM_SERVICE_SID_RE = re.compile(r"S-1-5-80(?:-[0-9]{1,10}){5}", re.I)
_SHARED_SERVICE_ACCOUNTS = frozenset({"S-1-5-18", "S-1-5-19", "S-1-5-20"})
ALLOWED_SERVICE_SID_MODES = ("token_user", "scm_service_sid")
PROTECTED_CONFIG_ANCHOR_SIDS = frozenset({"S-1-5-18", BUILTIN_ADMINS_SID})
SIX_DEPLOYMENT_RE = re.compile(r"DEP-SIX-(TEST|PROD)-([a-f0-9]{8})")


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wt.DWORD),
        ("OffsetHigh", wt.DWORD),
        ("hEvent", ctypes.c_void_p),
    ]


_K32: Any = None
_ADVAPI32: Any = None
if os.name == "nt":
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _K32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, ctypes.c_wchar_p]
    _K32.CreateEventW.restype = ctypes.c_void_p
    _K32.SetEvent.argtypes = [ctypes.c_void_p]
    _K32.SetEvent.restype = wt.BOOL
    _K32.ResetEvent.argtypes = [ctypes.c_void_p]
    _K32.ResetEvent.restype = wt.BOOL
    _K32.WaitForMultipleObjects.argtypes = [wt.DWORD, ctypes.c_void_p, wt.BOOL, wt.DWORD]
    _K32.WaitForMultipleObjects.restype = wt.DWORD
    _K32.GetOverlappedResult.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_OVERLAPPED), ctypes.POINTER(wt.DWORD), wt.BOOL,
    ]
    _K32.GetOverlappedResult.restype = wt.BOOL
    _K32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _K32.CancelIoEx.restype = wt.BOOL
    _K32.ReadFile.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(_OVERLAPPED),
    ]
    _K32.ReadFile.restype = wt.BOOL
    _K32.WriteFile.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(_OVERLAPPED),
    ]
    _K32.WriteFile.restype = wt.BOOL
    _K32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.POINTER(_OVERLAPPED)]
    _K32.ConnectNamedPipe.restype = wt.BOOL
    _K32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
    _K32.DisconnectNamedPipe.restype = wt.BOOL
    _K32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p,
    ]
    _K32.CreateFileW.restype = ctypes.c_void_p
    _K32.SetNamedPipeHandleState.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
    ]
    _K32.SetNamedPipeHandleState.restype = wt.BOOL
    _K32.GetNamedPipeServerProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.ULONG)]
    _K32.GetNamedPipeServerProcessId.restype = wt.BOOL
    _K32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _K32.OpenProcess.restype = ctypes.c_void_p
    _K32.CloseHandle.argtypes = [ctypes.c_void_p]
    _K32.CloseHandle.restype = wt.BOOL
    _K32.LocalFree.argtypes = [ctypes.c_void_p]
    _K32.LocalFree.restype = ctypes.c_void_p
    _K32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
    _K32.GetDriveTypeW.restype = wt.UINT
    _K32.GetVolumeInformationW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wt.LPWSTR, wt.DWORD,
    ]
    _K32.GetVolumeInformationW.restype = wt.BOOL
    _K32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    _K32.GetFileAttributesW.restype = wt.DWORD
    _K32.GetCurrentThread.restype = ctypes.c_void_p
    _K32.CreateNamedPipeW.argtypes = [
        ctypes.c_wchar_p, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p,
    ]
    _K32.CreateNamedPipeW.restype = ctypes.c_void_p
    _ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.ULONG),
    ]
    _ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wt.BOOL
    _ADVAPI32.ImpersonateNamedPipeClient.argtypes = [ctypes.c_void_p]
    _ADVAPI32.ImpersonateNamedPipeClient.restype = wt.BOOL
    _ADVAPI32.RevertToSelf.restype = wt.BOOL
    _ADVAPI32.OpenThreadToken.argtypes = [
        ctypes.c_void_p, wt.DWORD, wt.BOOL, ctypes.POINTER(ctypes.c_void_p),
    ]
    _ADVAPI32.OpenThreadToken.restype = wt.BOOL
    _ADVAPI32.OpenProcessToken.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _ADVAPI32.OpenProcessToken.restype = wt.BOOL
    _ADVAPI32.GetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p, wt.DWORD, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    _ADVAPI32.GetNamedSecurityInfoW.restype = wt.DWORD


@dataclass(frozen=True)
class AdminTokenContext:
    """经系统或隔离测试上下文核验的调用方 Windows 访问令牌摘要。"""

    user_sid: str
    elevated: bool
    is_admin: bool
    integrity_level: str = "Medium"
    source: str = "windows_process_token"
    account_hint: str = ""
    group_sids: tuple[str, ...] = ()
    identity_complete: bool = False
    admin_group_present: bool = False
    admin_group_deny_only: bool = False
    admin_group_enabled: bool = False
    session_id: int | None = None
    ui_access: bool | None = None
    app_container: bool | None = None

    def redacted(self) -> dict[str, Any]:
        sid = self.user_sid
        sid_hash = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:12] if sid else ""
        return {
            "sidDigest": f"SID-{sid_hash}" if sid_hash else "",
            "elevated": bool(self.elevated),
            "isAdmin": bool(self.is_admin),
            "integrityLevel": self.integrity_level,
            "source": self.source,
            "enabledGroupCount": len(self.group_sids),
            "adminGroupPresent": self.admin_group_present,
            "adminGroupDenyOnly": self.admin_group_deny_only,
            "adminGroupEnabled": self.admin_group_enabled,
            "windowsSessionId": self.session_id,
            "uiAccess": self.ui_access,
        }


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


class _TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wt.DWORD)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wt.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wt.BOOL),
    ]


def _sid_to_string(sid_ptr: ctypes.c_void_p) -> str:
    if not sid_ptr or os.name != "nt":
        return ""
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    str_ptr = ctypes.c_wchar_p()
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr)):
        return ""
    try:
        return str(str_ptr.value or "")
    finally:
        if str_ptr.value is not None:
            kernel32.LocalFree(ctypes.cast(str_ptr, ctypes.c_void_p))


def _query_token_info(h_token: ctypes.c_void_p, info_class: int) -> tuple[Any, int]:
    advapi32 = ctypes.windll.advapi32
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wt.BOOL
    needed = wt.DWORD(0)
    advapi32.GetTokenInformation(h_token, info_class, None, 0, ctypes.byref(needed))
    if needed.value <= 0:
        return None, 0
    buf = ctypes.create_string_buffer(needed.value)
    if not advapi32.GetTokenInformation(h_token, info_class, buf, needed.value, ctypes.byref(needed)):
        return None, 0
    return buf, int(needed.value)


def _parse_token_handle(h_token: ctypes.c_void_p, *, source: str) -> AdminTokenContext:
    # 1. TokenUser -> user_sid（保持 buf 存活直至 ConvertSidToStringSidW 完成）
    buf_user, sz_user = _query_token_info(h_token, TOKEN_USER)
    user_sid = ""
    if buf_user is not None and sz_user >= ctypes.sizeof(_TOKEN_USER):
        tu = _TOKEN_USER.from_buffer(buf_user)
        user_sid = _sid_to_string(tu.User.Sid)

    # 2. TokenElevation -> elevated
    buf_elev, sz_elev = _query_token_info(h_token, TOKEN_ELEVATION)
    elevated = False
    elevation_known = buf_elev is not None and sz_elev >= ctypes.sizeof(_TOKEN_ELEVATION)
    if elevation_known:
        te = _TOKEN_ELEVATION.from_buffer(buf_elev)
        elevated = bool(te.TokenIsElevated != 0)

    # 3. TokenGroups -> 收集全部已启用且非 deny-only 的有效组 SID（含 BUILTIN\Administrators 与 SCM 服务 SID S-1-5-80-*）
    buf_groups, sz_groups = _query_token_info(h_token, TOKEN_GROUPS)
    is_admin = False
    admin_group_present = False
    admin_group_deny_only = False
    admin_group_enabled = False
    groups_complete = False
    enabled_groups: list[str] = []
    if buf_groups is not None and sz_groups >= ctypes.sizeof(wt.DWORD):
        count = wt.DWORD.from_buffer(buf_groups, 0).value
        offset = ctypes.sizeof(ctypes.c_void_p)
        step = ctypes.sizeof(_SID_AND_ATTRIBUTES)
        groups_complete = offset + count * step <= sz_groups
        for idx in range(count):
            pos = offset + idx * step
            if pos + step > sz_groups:
                break
            entry = _SID_AND_ATTRIBUTES.from_buffer(buf_groups, pos)
            attrs = int(entry.Attributes)
            gsid = _sid_to_string(entry.Sid)
            if not gsid:
                groups_complete = False
                continue
            if gsid == BUILTIN_ADMINS_SID:
                if admin_group_present:
                    groups_complete = False
                admin_group_present = True
                admin_group_deny_only = bool(attrs & SE_GROUP_USE_FOR_DENY_ONLY)
                admin_group_enabled = bool(attrs & SE_GROUP_ENABLED)
            if (attrs & SE_GROUP_ENABLED) and not (attrs & SE_GROUP_USE_FOR_DENY_ONLY):
                enabled_groups.append(gsid)
                if gsid == BUILTIN_ADMINS_SID:
                    is_admin = True

    # 4. TokenIntegrityLevel
    il = "Unknown"
    buf_il, sz_il = _query_token_info(h_token, TOKEN_INTEGRITY_LEVEL)
    if buf_il is not None and sz_il >= ctypes.sizeof(_SID_AND_ATTRIBUTES):
        til = _SID_AND_ATTRIBUTES.from_buffer(buf_il)
        il_sid = _sid_to_string(til.Sid)
        il = {
            "S-1-16-4096": "Low",
            "S-1-16-8192": "Medium",
            "S-1-16-12288": "High",
            "S-1-16-16384": "System",
        }.get(il_sid, il_sid or "Unknown")

    session_buf, session_size = _query_token_info(h_token, TOKEN_SESSION_ID)
    session_id = (int(wt.DWORD.from_buffer(session_buf).value)
                  if session_buf is not None and session_size >= ctypes.sizeof(wt.DWORD) else None)
    ui_buf, ui_size = _query_token_info(h_token, TOKEN_UI_ACCESS)
    ui_access = (bool(wt.DWORD.from_buffer(ui_buf).value)
                 if ui_buf is not None and ui_size >= ctypes.sizeof(wt.DWORD) else None)
    app_buf, app_size = _query_token_info(h_token, 29)  # TokenIsAppContainer
    app_container = (bool(wt.DWORD.from_buffer(app_buf).value)
                     if app_buf is not None and app_size >= ctypes.sizeof(wt.DWORD) else None)
    return AdminTokenContext(
        user_sid=user_sid,
        elevated=elevated,
        is_admin=is_admin,
        integrity_level=il,
        source=source,
        group_sids=tuple(enabled_groups),
        identity_complete=bool(user_sid and elevation_known and groups_complete),
        admin_group_present=admin_group_present,
        admin_group_deny_only=admin_group_deny_only,
        admin_group_enabled=admin_group_enabled,
        session_id=session_id,
        ui_access=ui_access,
        app_container=app_container,
    )


def get_current_windows_token_identity() -> AdminTokenContext:
    """读取当前进程真实的 Windows 访问令牌（SID、提升状态、管理员组与完整性级别）。"""
    if os.name != "nt":
        return AdminTokenContext(
            user_sid="", elevated=False, is_admin=False,
            integrity_level="NonWindows", source="non_windows",
        )
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.OpenProcessToken.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wt.BOOL

    h_tok = ctypes.c_void_p()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(h_tok)):
        return AdminTokenContext(
            user_sid="", elevated=False, is_admin=False,
            integrity_level="Unavailable", source="windows_token_error",
        )
    try:
        return _parse_token_handle(h_tok, source="windows_process_token")
    finally:
        kernel32.CloseHandle(h_tok)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def active_console_session_id() -> int | None:
    if os.name != "nt" or _K32 is None:
        return None
    call = _K32.WTSGetActiveConsoleSessionId
    call.argtypes = []
    call.restype = wt.DWORD
    session = call()
    return session if 0 < session < 0xFFFFFFFF else None


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().lower()


def load_deployment_config(path: Path | None) -> tuple[dict[str, Any] | None, str]:
    """加载并严格校验受控部署信任配置（deployment.json）。返回 (config, error_reason)。"""
    if path is None or not path.is_file():
        return None, "缺少受控部署信任配置（deployment.json）"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"受控部署配置无法解析：{exc}"
    if not isinstance(raw, dict):
        return None, "受控部署配置顶层必须是 JSON 对象"
    dep_id = str(raw.get("deployment_id") or "").strip()
    ledger_id = str(raw.get("ledger_instance_id") or "").strip()
    state_root = str(raw.get("state_root") or "").strip()
    admin_sids = raw.get("allowed_admin_sids")
    service_sid = str(raw.get("service_sid") or "").strip()
    service_sid_mode = str(raw.get("service_sid_mode") or "token_user").strip().lower()
    if not dep_id or not ledger_id or not state_root:
        return None, "受控部署配置缺少 deployment_id / ledger_instance_id / state_root"
    state_root_path = Path(state_root)
    if not state_root_path.is_absolute() or ".." in state_root_path.parts:
        return None, "受控部署配置 state_root 必须为绝对路径且不含上级越界段"
    production_mode = raw.get("production_mode", False)
    six_profile = SIX_DEPLOYMENT_RE.fullmatch(dep_id)
    if type(production_mode) is not bool or production_mode != bool(six_profile and six_profile[1] == "PROD"):
        return None, "同账本生产标识与 production_mode 必须一致"
    if production_mode and (
        ledger_id != dep_id.replace("DEP-", "LEDGER-", 1)
        or state_root_path.name != "six-prod-" + six_profile[2]
        or service_sid_mode != "token_user"
        or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", service_sid)
    ):
        return None, "同账本生产部署需要独立账本与专用 Windows 用户 SID"
    production_preauth = raw.get("production_task_preauth", False)
    if type(production_preauth) is not bool or (
            production_preauth and (not production_mode or raw.get("shared_ledger_test") is not True)):
        return None, "任务预授权只允许在已启用的受保护生产部署内使用"
    if not isinstance(admin_sids, list) or not admin_sids or not all(
        isinstance(s, str) and _SID_RE.fullmatch(s.strip()) for s in admin_sids
    ):
        return None, "受控部署配置缺少合法 allowed_admin_sids"
    mcp_sids_raw = raw.get("allowed_mcp_client_sids")
    mcp_client_sids: list[str] = []
    if mcp_sids_raw is not None:
        if not isinstance(mcp_sids_raw, list) or not all(
            isinstance(s, str) and _SID_RE.fullmatch(s.strip()) for s in mcp_sids_raw
        ):
            return None, "受控部署配置 allowed_mcp_client_sids 格式非法"
        mcp_client_sids = [s.strip() for s in mcp_sids_raw]
    acceptor_client_sid = raw.get("acceptor_client_sid", "")
    if ("acceptor_client_sid" in raw
            and (not isinstance(acceptor_client_sid, str)
                 or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", acceptor_client_sid)
                 or acceptor_client_sid == service_sid
                 or acceptor_client_sid in mcp_client_sids
                 or acceptor_client_sid in (s.strip() for s in admin_sids))):
        return None, "acceptor_client_sid 必须是与管理员、协调器及 MCP 客户端不同的专用 Windows 用户 SID"
    approval_client_sid = raw.get("approval_client_sid", "")
    approval_desktop_mode = raw.get("approval_desktop_mode", "separate_session")
    if approval_desktop_mode not in ("separate_session", "same_desktop_high"):
        return None, "未知审批桌面模式"
    high_desktop = approval_desktop_mode == "same_desktop_high"
    if ("approval_client_sid" in raw
            and (not isinstance(approval_client_sid, str)
                 or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", approval_client_sid)
                 or approval_client_sid in {service_sid, acceptor_client_sid, *(s.strip() for s in admin_sids)}
                 or not high_desktop and approval_client_sid in mcp_client_sids
                 or service_sid_mode != "token_user")):
        return None, "approval_client_sid 必须是独立 Windows 用户，试点只支持 token_user 部署"
    limited_dsh_sid = raw.get("dsh_medium_client_sid", "")
    limited_dsh_session = raw.get("dsh_windows_session_id")
    if "dsh_medium_client_sid" in raw or "dsh_windows_session_id" in raw:
        if (not approval_client_sid or not isinstance(limited_dsh_sid, str)
                or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", limited_dsh_sid)
                or limited_dsh_sid not in mcp_client_sids
                or limited_dsh_sid in {service_sid, acceptor_client_sid, *(s.strip() for s in admin_sids)}
                or high_desktop != (limited_dsh_sid == approval_client_sid)
                or (not production_mode and (type(limited_dsh_session) is not int or limited_dsh_session <= 0))
                or (production_mode and limited_dsh_session is not None)):
            return None, "DSH 未提权试点须登记会话 SID、Windows 会话编号及独立审批/服务主体"
    if high_desktop and (not limited_dsh_sid or approval_client_sid != limited_dsh_sid):
        return None, "当前桌面高完整性审批须登记同一 DSH 用户与当前 Windows 会话"
    shared_ledger_test = raw.get("shared_ledger_test", False)
    if type(shared_ledger_test) is not bool or (
            shared_ledger_test and (not high_desktop or not acceptor_client_sid or not approval_client_sid)):
        return None, "同账本试点需要独立签发主体和当前桌面审批"
    verifier_client_sid = raw.get("verifier_client_sid", "")
    if "verifier_client_sid" in raw and (
        not production_mode
        or not shared_ledger_test
        or not isinstance(verifier_client_sid, str)
        or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", verifier_client_sid)
        or verifier_client_sid in {
            service_sid, acceptor_client_sid, approval_client_sid,
            limited_dsh_sid, *mcp_client_sids, *(sid.strip() for sid in admin_sids),
        }
    ):
        return None, "verifier_client_sid 必须是专用生产 Windows 用户 SID"
    shared_targets_sha256 = raw.get("shared_targets_sha256", "")
    if (shared_ledger_test or shared_targets_sha256) and (not isinstance(shared_targets_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", shared_targets_sha256)):
        return None, "同账本目标元数据摘要无效"
    dsh_session_sha256 = raw.get("dsh_session_sha256", "")
    if "dsh_session_sha256" in raw and (not production_mode or not shared_ledger_test
            or not isinstance(dsh_session_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", dsh_session_sha256)):
        return None, "DSH 的生产安装会话摘要无效"
    kimiwork_manual = raw.get("kimiwork_manual")
    if "kimiwork_manual" in raw:
        fields = {"key_name", "public_key_hex", "connection_id", "connection_proof"}
        if shared_ledger_test:
            fields.update(("session_sha256", "host_version"))
        if (not high_desktop or not isinstance(kimiwork_manual, dict)
                or set(kimiwork_manual) != fields
                or not all(isinstance(kimiwork_manual[field], str) for field in fields)
                or not re.fullmatch(r"teamup-kimiwork-receipt-[A-Za-z0-9_-]{1,48}", kimiwork_manual["key_name"])
                or not re.fullmatch(r"[0-9a-f]{128}", kimiwork_manual["public_key_hex"])
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kimiwork_manual["connection_id"])
                or not _SHA256_RE.fullmatch(kimiwork_manual["connection_proof"])
                or shared_ledger_test and (not _SHA256_RE.fullmatch(kimiwork_manual["session_sha256"])
                                          or kimiwork_manual["host_version"] != "3.2.29.38")):
            return None, "Kimi Work 手动试点登记无效"
    kimicode_manual = raw.get("kimicode_manual")
    if "kimicode_manual" in raw:
        fields = {"key_name", "public_key_hex", "connection_id", "connection_proof", "session_sha256", "host_version"}
        if (not high_desktop or (not shared_ledger_test and kimiwork_manual is not None) or not isinstance(kimicode_manual, dict)
                or set(kimicode_manual) != fields
                or not all(isinstance(kimicode_manual[field], str) for field in fields)
                or not re.fullmatch(r"teamup-kimicode-receipt-[A-Za-z0-9_-]{1,48}", kimicode_manual["key_name"])
                or not re.fullmatch(r"[0-9a-f]{128}", kimicode_manual["public_key_hex"])
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kimicode_manual["connection_id"])
                or not _SHA256_RE.fullmatch(kimicode_manual["connection_proof"])
                or not _SHA256_RE.fullmatch(kimicode_manual["session_sha256"])
                or kimicode_manual["host_version"] != "1.5.1"):
            return None, "Kimi Code 手动试点登记无效"
    antigravity_manual = raw.get("antigravity_manual")
    if "antigravity_manual" in raw:
        fields = {"key_name", "public_key_hex", "connection_id", "connection_proof", "session_sha256", "host_version"}
        if (not high_desktop or (not shared_ledger_test and (kimiwork_manual is not None or kimicode_manual is not None))
                or not isinstance(antigravity_manual, dict)
                or set(antigravity_manual) != fields
                or not all(isinstance(antigravity_manual[field], str) for field in fields)
                or not re.fullmatch(r"teamup-antigravity-receipt-[A-Za-z0-9_-]{1,48}", antigravity_manual["key_name"])
                or not re.fullmatch(r"[0-9a-f]{128}", antigravity_manual["public_key_hex"])
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", antigravity_manual["connection_id"])
                or not _SHA256_RE.fullmatch(antigravity_manual["connection_proof"])
                or not _SHA256_RE.fullmatch(antigravity_manual["session_sha256"])
                or antigravity_manual["host_version"] != "2.35.2.0"):
            return None, "Antigravity 手动试点登记无效"
    opencode_pilot = raw.get("opencode_pilot")
    if "opencode_pilot" in raw:
        if (not high_desktop or (not shared_ledger_test and any((kimiwork_manual, kimicode_manual, antigravity_manual)))
                or not isinstance(opencode_pilot, dict)
                or set(opencode_pilot) != {"session_sha256", "host_version"}
                or not isinstance(opencode_pilot["session_sha256"], str)
                or not _SHA256_RE.fullmatch(opencode_pilot["session_sha256"])
                or opencode_pilot["host_version"] != "2.4.2"):
            return None, "OpenCode 保护试点登记无效"
    if shared_ledger_test:
        if (not six_profile
                or ledger_id != dep_id.replace("DEP-", "LEDGER-", 1)
                or state_root_path.name != "six-" + six_profile[1].lower() + "-" + six_profile[2]):
            return None, "同账本必须使用独立且标识匹配的部署和账本"
        if any(host is None for host in (kimiwork_manual, kimicode_manual, antigravity_manual, opencode_pilot)):
            return None, "同账本试点必须完整登记手动端和 OpenCode"
        for field in ("connection_id", "connection_proof", "key_name", "public_key_hex"):
            if len({host[field] for host in (kimiwork_manual, kimicode_manual, antigravity_manual)}) != 3:
                return None, "宿主的连接或签发材料不能共用"
    if service_sid_mode not in ALLOWED_SERVICE_SID_MODES:
        return None, f"受控部署配置 service_sid_mode 非法（仅允许 {', '.join(ALLOWED_SERVICE_SID_MODES)}）"
    if service_sid and not _SID_RE.fullmatch(service_sid):
        return None, "受控部署配置 service_sid 格式非法"
    if service_sid_mode == "scm_service_sid" and service_sid and not _SCM_SERVICE_SID_RE.fullmatch(service_sid):
        return None, "scm_service_sid 模式要求 service_sid 为 S-1-5-80-* 格式"
    owner_sids_raw = raw.get("protected_config_owner_sids")
    owner_sids: list[str] = []
    if owner_sids_raw is not None:
        if not isinstance(owner_sids_raw, list) or not owner_sids_raw or not all(
            isinstance(s, str) and _SID_RE.fullmatch(s.strip()) for s in owner_sids_raw
        ):
            return None, "受控部署配置 protected_config_owner_sids 格式非法"
        owner_sids = [s.strip() for s in owner_sids_raw]
    protected_cfg_root = str(raw.get("protected_config_root") or "").strip()
    if protected_cfg_root and (not Path(protected_cfg_root).is_absolute() or ".." in Path(protected_cfg_root).parts):
        return None, "受控部署配置 protected_config_root 必须为绝对路径且不含上级越界段"
    pipe_timeout_raw = raw.get("pipe_io_timeout_sec", 5.0)
    try:
        pipe_io_timeout = float(pipe_timeout_raw)
    except (TypeError, ValueError):
        return None, "受控部署配置 pipe_io_timeout_sec 必须为正数"
    if not math.isfinite(pipe_io_timeout) or pipe_io_timeout <= 0 or pipe_io_timeout > 120.0:
        return None, "受控部署配置 pipe_io_timeout_sec 超出有效范围 (0, 120]"
    issuers = raw.get("trusted_issuers") or {}
    if not isinstance(issuers, dict):
        return None, "受控部署配置 trusted_issuers 格式非法"
    normalized_issuers: dict[str, dict[str, Any]] = {}
    for iid, meta in issuers.items():
        if not isinstance(meta, dict):
            return None, f"签发者 {iid} 配置非法"
        fp = str(meta.get("fingerprint_sha256") or "").strip().lower()
        if not _SHA256_RE.fullmatch(fp):
            return None, f"签发者 {iid} 缺少合法 64 位 fingerprint_sha256"
        roles = [str(r).strip().lower() for r in (meta.get("allowed_roles") or []) if str(r).strip()]
        acceptor_p256 = meta.get("acceptor_p256")
        acceptor_session = meta.get("acceptor_session_sha256")
        if "acceptor_p256" in meta:
            if (not isinstance(acceptor_p256, str) or not re.fullmatch(r"[0-9a-fA-F]{128}", acceptor_p256)
                    or not isinstance(acceptor_session, str) or not _SHA256_RE.fullmatch(acceptor_session)
                    or "codex" not in roles):
                return None, f"签发者 {iid} 的 Codex 终验公钥或原会话摘要非法"
            acceptor_p256 = acceptor_p256.lower()
            acceptor_session = acceptor_session.lower()
        elif "acceptor_session_sha256" in meta:
            return None, f"签发者 {iid} 的 Codex 原会话摘要缺少配对终验公钥"
        observer = meta.get("stop_observer")
        if "stop_observer" in meta:
            if (not isinstance(observer, dict) or set(observer) != {"host", "type"}
                    or any(not isinstance(value, str) or not value.strip() for value in observer.values())
                    or "stop_observer" not in roles):
                return None, f"签发者 {iid} 的停写观察者归属非法"
            observer = {"host": observer["host"].strip(), "type": observer["type"].strip().lower()}
        normalized_issuers[str(iid).strip()] = {
            "fingerprint_sha256": fp,
            "allowed_roles": roles,
            "hmac_secret_sha256": str(meta.get("hmac_secret_sha256") or "").strip().lower(),
            "key_material": str(meta.get("key_material") or ""),
            "acceptor_p256": acceptor_p256,
            "acceptor_session_sha256": acceptor_session,
            "stop_observer": observer,
        }
    if shared_ledger_test:
        allowed = {str(x).strip().lower() for x in (raw.get("allowed_material_fingerprints") or [])}
        codex_roots = [item for item in normalized_issuers.values() if item.get("acceptor_p256")
                       and item.get("acceptor_session_sha256") and "codex" in item["allowed_roles"]]
        if (len(codex_roots) != 1 or codex_roots[0]["fingerprint_sha256"] not in allowed
                or hashlib.sha256(bytes.fromhex(codex_roots[0]["acceptor_p256"])).hexdigest()
                != codex_roots[0]["fingerprint_sha256"]):
            return None, "同账本试点必须登记唯一且材料匹配的 Codex 独立终验签发根"
    return {
        "deployment_id": dep_id,
        "ledger_instance_id": ledger_id,
        "attempt_worktree": raw.get("attempt_worktree"),
        "kimiwork_manual": kimiwork_manual,
        "kimicode_manual": kimicode_manual,
        "antigravity_manual": antigravity_manual,
        "shared_ledger_test": shared_ledger_test,
        "production_mode": production_mode,
        "production_task_preauth": production_preauth,
        "shared_targets_sha256": shared_targets_sha256,
        "dsh_session_sha256": dsh_session_sha256,
        "opencode_pilot": opencode_pilot,
        "state_root_raw": state_root,
        "state_root": str(Path(os.path.realpath(state_root))),
        "config_path": str(Path(os.path.realpath(str(path)))),
        "protected_config_root_raw": protected_cfg_root,
        "protected_config_root": str(Path(os.path.realpath(protected_cfg_root))) if protected_cfg_root else "",
        "protected_config_owner_sids": owner_sids,
        "allowed_admin_sids": [s.strip() for s in admin_sids],
        "allowed_mcp_client_sids": mcp_client_sids,
        "acceptor_client_sid": acceptor_client_sid,
        **({"verifier_client_sid": verifier_client_sid} if verifier_client_sid else {}),
        "approval_client_sid": approval_client_sid,
        "approval_desktop_mode": approval_desktop_mode,
        "dsh_medium_client_sid": limited_dsh_sid,
        "dsh_windows_session_id": limited_dsh_session,
        "service_sid": service_sid,
        "service_sid_mode": service_sid_mode,
        "coordinator_pipe": str(raw.get("coordinator_pipe") or "").strip(),
        "pipe_io_timeout_sec": pipe_io_timeout,
        "trusted_issuers": normalized_issuers,
        "allowed_material_fingerprints": [
            str(x).strip().lower()
            for x in (raw.get("allowed_material_fingerprints") or [])
            if _SHA256_RE.fullmatch(str(x).strip())
        ],
    }, ""


def read_path_security_info(path: Path) -> dict[str, Any]:
    """读取路径的真实 Windows 所有者 SID 与重解析点状态（不解析联接先转 abspath 查全部祖先，并检查 lexists）。"""
    p = Path(os.path.abspath(str(path)))
    lexists = os.path.lexists(str(p))
    info: dict[str, Any] = {
        "exists": p.exists(),
        "lexists": lexists,
        "isFile": p.is_file(),
        "isDir": p.is_dir(),
        "isReparse": False,
        "reparseAncestors": [],
        "ownerSid": "",
        "realPath": "",
    }
    try:
        info["realPath"] = str(Path(os.path.realpath(str(p))))
    except OSError:
        info["realPath"] = ""
    if os.name == "nt" and _K32 is not None and _ADVAPI32 is not None:
        ancestors: list[str] = []
        probe = p
        while True:
            attrs = _K32.GetFileAttributesW(str(probe))
            if attrs != 0xFFFFFFFF and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                if probe == p:
                    info["isReparse"] = True
                ancestors.append(str(probe))
            parent = probe.parent
            if parent == probe:
                break
            probe = parent
        info["reparseAncestors"] = ancestors
        if p.exists():
            owner_ptr = ctypes.c_void_p()
            sd_ptr = ctypes.c_void_p()
            rc = _ADVAPI32.GetNamedSecurityInfoW(
                str(p), SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION,
                ctypes.byref(owner_ptr), None, None, None, ctypes.byref(sd_ptr),
            )
            if rc == 0:
                try:
                    info["ownerSid"] = _sid_to_string(owner_ptr)
                finally:
                    if sd_ptr.value:
                        _K32.LocalFree(sd_ptr)
    return info


# Windows file rights that permit replacing or changing a protected object.
_MODIFY_RIGHTS = 0x500D0156  # generic write/all, DELETE, WRITE_DAC/OWNER and file write/delete-child
_REPLACE_CHILD_RIGHTS = 0x500D0040
_READ_RIGHTS = 0x90000009  # generic read/all, FILE_READ_DATA, FILE_READ_EA
_DACL_SECURITY_INFORMATION = 0x4
_INHERIT_ONLY_ACE = 0x8
_ACCESS_ALLOWED_ACE_TYPE = 0
_ACCESS_DENIED_ACE_TYPE = 1
_ACCESS_ALLOWED_CALLBACK_ACE_TYPE = 9
_BUILTIN_USERS_SID = "S-1-5-32-545"
_FILE_GENERIC_READ_EXECUTE = 0x001200A9
_TRUSTED_INSTALL_OWNERS = frozenset(PROTECTED_CONFIG_ANCHOR_SIDS)
_WINDOWS_INSTALLER_ANCESTOR = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"


def _path_access_is_protected(path: Path, trusted_sids: set[str], denied_rights: int,
                              *, include_inherited_targets: bool = False,
                              exact_trust: bool = False,
                              allow_users_read_execute_callback: bool = False) -> bool:
    if os.name != "nt" or _ADVAPI32 is None:
        return False
    owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        rc = _ADVAPI32.GetNamedSecurityInfoW(
            str(path), SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor),
        )
        if rc or not dacl.value or _sid_to_string(owner) not in trusted_sids:
            return False
        # ACL_HEADER contains AceCount at byte 4. GetAce validates each ACE boundary.
        count = ctypes.c_ushort.from_address(dacl.value + 4).value
        get_ace = _ADVAPI32.GetAce
        get_ace.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        get_ace.restype = wt.BOOL
        for index in range(count):
            ace = ctypes.c_void_p()
            if not get_ace(dacl, index, ctypes.byref(ace)) or not ace.value:
                return False
            ace_type, flags = ctypes.string_at(ace, 2)
            if not exact_trust and (ace_type == _ACCESS_DENIED_ACE_TYPE or (
                flags & _INHERIT_ONLY_ACE and not include_inherited_targets
            )):
                continue
            known_types = (_ACCESS_ALLOWED_ACE_TYPE, _ACCESS_DENIED_ACE_TYPE)
            if ace_type not in known_types and ace_type != _ACCESS_ALLOWED_CALLBACK_ACE_TYPE:
                return False
            rights = ctypes.c_uint32.from_address(ace.value + 4).value
            sid = _sid_to_string(ctypes.c_void_p(ace.value + 8))
            if ace_type == _ACCESS_ALLOWED_CALLBACK_ACE_TYPE:
                # WindowsApps may restrict this RX grant with an additional condition.
                # The callback cannot grant rights outside its mask.
                if (allow_users_read_execute_callback and not exact_trust and flags == 0
                        and sid == _BUILTIN_USERS_SID and rights == _FILE_GENERIC_READ_EXECUTE
                        and not rights & denied_rights):
                    continue
                return False
            if not sid or (sid not in trusted_sids and (exact_trust or rights & denied_rights)):
                return False
        return True
    finally:
        if descriptor.value:
            _K32.LocalFree(descriptor)


def verify_protected_path(path: Path, *, service_sid: str = "", private: bool = False,
                          exact_trust: bool = False) -> bool:
    """Require locally anchored NTFS permissions before trusting a deployment input."""
    if not path.is_absolute() or not path.drive or ".." in path.parts or path.drive.startswith("\\"):
        return False
    if os.name != "nt" or _K32 is None or _K32.GetDriveTypeW(str(path.anchor)) != 3:  # DRIVE_FIXED
        return False
    info = read_path_security_info(path)
    if (not info["exists"] or info["isReparse"] or info["reparseAncestors"]
            or os.path.normcase(info["realPath"]) != os.path.normcase(os.path.abspath(path))):
        return False
    trusted = set(_TRUSTED_INSTALL_OWNERS)
    if service_sid:
        trusted.add(service_sid)
    # State/config parents must not permit deletion or replacement of a protected child.
    return (
        _path_access_is_protected(
            path, trusted, _MODIFY_RIGHTS | (_READ_RIGHTS if private else 0),
            include_inherited_targets=info["isDir"], exact_trust=exact_trust,
        )
        and all(
            _path_access_is_protected(parent, trusted | {_WINDOWS_INSTALLER_ANCESTOR}, _REPLACE_CHILD_RIGHTS)
            for parent in path.parents
        )
    )


_DEFAULT_PROTECTED_DATA_ROOT = Path("C:/ProgramData")
_PROTECTED_DATA_ROOT_REG_KEY = r"SOFTWARE\TeamUp"
_PROTECTED_DATA_ROOT_REG_VALUE = "ProtectedDataRoot"
_PROTECTED_DATA_ROOT_RE = re.compile(r"^[A-Za-z]:\\[^<>:\"/|?*\x00-\x1f]+$")


def _is_ntfs_volume(path: Path) -> bool:
    if os.name != "nt" or _K32 is None:
        return False
    anchor = str(path.anchor)
    if not anchor:
        return False
    fs_buf = ctypes.create_unicode_buffer(64)
    return bool(_K32.GetVolumeInformationW(anchor, None, 0, None, None, None, fs_buf, len(fs_buf))) and fs_buf.value.upper() == "NTFS"


def _read_raw_configured_protected_data_root() -> str | None:
    if os.name != "nt" or winreg is None:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            _PROTECTED_DATA_ROOT_REG_KEY,
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, reg_type = winreg.QueryValueEx(key, _PROTECTED_DATA_ROOT_REG_VALUE)
    except OSError:
        return None
    if reg_type != winreg.REG_SZ or not isinstance(value, str):
        return None
    cleaned = value.strip().rstrip("\\/")
    if not cleaned or not _PROTECTED_DATA_ROOT_RE.fullmatch(cleaned):
        return None
    candidate = Path(cleaned)
    if not candidate.is_absolute() or candidate.parent == candidate or ".." in candidate.parts:
        return None
    return cleaned


def _configured_protected_data_root() -> Path | None:
    raw = _read_raw_configured_protected_data_root()
    if not raw:
        return None
    candidate = Path(raw)
    if not _is_ntfs_volume(candidate) or not verify_protected_path(candidate) or not candidate.is_dir():
        return None
    return candidate


def protected_data_root() -> Path:
    """Return the admin-anchored protected deployment data root, defaulting to C:\\ProgramData."""
    return _configured_protected_data_root() or _DEFAULT_PROTECTED_DATA_ROOT


def allowed_protected_data_roots() -> tuple[Path, ...]:
    """Return valid protected deployment data roots (configured HKLM root + C:\\ProgramData)."""
    configured = _configured_protected_data_root()
    if configured is None:
        return (_DEFAULT_PROTECTED_DATA_ROOT,)
    if os.path.normcase(os.path.abspath(configured)) == os.path.normcase(os.path.abspath(_DEFAULT_PROTECTED_DATA_ROOT)):
        return (_DEFAULT_PROTECTED_DATA_ROOT,)
    return (configured, _DEFAULT_PROTECTED_DATA_ROOT)


def is_allowed_protected_data_root(path: Path | str) -> bool:
    """Verify whether *path* is an allowed, canonical, non-reparse protected data root."""
    candidate = Path(path)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return False
    try:
        resolved = os.path.normcase(os.path.abspath(candidate))
    except OSError:
        return False
    for allowed in allowed_protected_data_roots():
        if resolved == os.path.normcase(os.path.abspath(allowed)):
            if os.name == "nt":
                info = read_path_security_info(candidate)
                if (not info["exists"] or not info["isDir"] or info["isReparse"]
                        or info["reparseAncestors"]
                        or os.path.normcase(info["realPath"]) != resolved):
                    return False
            return True
    return False


def load_coordinator_client(config_dir: Path, requested_pipe: str = "") -> dict[str, Any] | None:
    """Read the administrator-installed public descriptor without opening deployment.json."""
    path = config_dir.absolute() / "coordinator-client.json"
    if not verify_protected_path(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    allowed = {"deployment_id", "coordinator_pipe", "service_sid", "service_sid_mode", "pipe_io_timeout_sec"}
    if not isinstance(data, dict) or set(data) - allowed:
        return None
    pipe = data.get("coordinator_pipe")
    sid = data.get("service_sid")
    mode = data.get("service_sid_mode", "token_user")
    if (
        not isinstance(data.get("deployment_id"), str) or not data["deployment_id"].strip()
        or not isinstance(pipe, str) or not re.fullmatch(r"\\\\\.\\pipe\\[a-zA-Z0-9._-]{1,160}", pipe, flags=re.I)
        or requested_pipe and requested_pipe.casefold() != pipe.casefold()
        or not isinstance(sid, str) or not _SID_RE.fullmatch(sid)
        or mode not in ALLOWED_SERVICE_SID_MODES
        or mode == "token_user" and sid.upper() in _SHARED_SERVICE_ACCOUNTS
        or mode == "scm_service_sid" and not _SCM_SERVICE_SID_RE.fullmatch(sid)
    ):
        return None
    timeout = data.get("pipe_io_timeout_sec", 10.0)
    if type(timeout) not in (float, int) or not 0 < timeout <= 120:
        return None
    return {**data, "service_sid_mode": mode, "pipe_io_timeout_sec": float(timeout)}


def verify_deployment_source(
    config_path: Path | None,
    state_root: Path,
    deployment: dict[str, Any] | None,
    *,
    enforce_owner_check: bool = True,
    trusted_config_owners: list[str] | tuple[str, ...] | set[str] | frozenset[str] | None = None,
) -> tuple[bool, str, str]:
    """核验受控部署配置文件归属（基于外部系统锚点防自证）、重解析点防逃逸以及 state_root 硬绑定。"""
    if deployment is None or config_path is None:
        return False, "deployment_config_missing", "缺少受控部署信任配置（deployment.json）"
    cfg_info = read_path_security_info(config_path)
    if not cfg_info["exists"] or not cfg_info["isFile"]:
        return False, "deployment_config_missing", "受控部署配置文件不存在或不是普通文件"
    if cfg_info["isReparse"] or cfg_info["reparseAncestors"]:
        return False, "deployment_source_untrusted", "受控部署配置路径或其祖先目录含联接/重解析点，拒绝信任"
    dir_info = read_path_security_info(config_path.parent)
    if dir_info["isReparse"] or dir_info["reparseAncestors"]:
        return False, "deployment_source_untrusted", "受控部署配置目录含联接/重解析点，拒绝信任"
    protected_root_raw = str(deployment.get("protected_config_root_raw") or deployment.get("protected_config_root") or "").strip()
    if protected_root_raw:
        pr_info = read_path_security_info(Path(protected_root_raw))
        if pr_info["isReparse"] or pr_info["reparseAncestors"]:
            return False, "deployment_source_untrusted", "受控部署声明的受保护配置根含联接/重解析点，拒绝信任"
        cfg_real = Path(cfg_info["realPath"])
        prot_real = Path(os.path.realpath(protected_root_raw))
        try:
            cfg_real.relative_to(prot_real)
        except ValueError:
            return False, "deployment_source_untrusted", "受控部署配置路径不在声明的受保护配置根内"
    # 防自证循环：锚点仅来自硬编码系统保护 SID（SYSTEM / BUILTIN\Administrators）或内存显式注入的受控锚点；
    # deployment.json 自身的 protected_config_owner_sids 只能收窄锚点（求交集），绝不可扩大或自授信任。
    anchor_owners = (
        {str(s).strip() for s in trusted_config_owners if str(s).strip()}
        if trusted_config_owners is not None
        else set(PROTECTED_CONFIG_ANCHOR_SIDS)
    )
    explicit_owners = {str(s).strip() for s in (deployment.get("protected_config_owner_sids") or []) if str(s).strip()}
    if os.name == "nt" and (explicit_owners or enforce_owner_check):
        if explicit_owners:
            allowed_owners = anchor_owners & explicit_owners
        else:
            allowed_owners = anchor_owners
        cfg_owner = str(cfg_info.get("ownerSid") or "").strip()
        dir_owner = str(dir_info.get("ownerSid") or "").strip()
        if not allowed_owners or not cfg_owner or cfg_owner not in allowed_owners:
            return False, "deployment_source_untrusted", "受控部署配置文件所有者 SID 不在受保护系统归属锚点内"
        if not dir_owner or dir_owner not in allowed_owners:
            return False, "deployment_source_untrusted", "受控部署配置目录所有者 SID 不在受保护系统归属锚点内"
    # 状态根硬绑定：配置内 state_root_raw 与实际 state_root 均须绝对且无重解析点/悬空联接
    dep_sr_raw = str(deployment.get("state_root_raw") or deployment.get("state_root") or "").strip()
    if not dep_sr_raw or not Path(dep_sr_raw).is_absolute():
        return False, "deployment_state_root_mismatch", "受控部署配置的 state_root 不是合法绝对路径"
    dep_sr_info = read_path_security_info(Path(dep_sr_raw))
    if dep_sr_info["isReparse"] or dep_sr_info["reparseAncestors"]:
        return False, "deployment_state_root_mismatch", "受控部署配置的 state_root 含联接/重解析点，拒绝打开真实账本"
    sr_info = read_path_security_info(state_root)
    if (sr_info["exists"] or sr_info["lexists"]) and (not sr_info["isDir"] or sr_info["isReparse"]):
        return False, "deployment_state_root_mismatch", "实际状态根不是常规目录或含悬空重解析点，拒绝打开真实账本"
    if sr_info["reparseAncestors"]:
        return False, "deployment_state_root_mismatch", "实际状态根祖先目录含联接/重解析点，拒绝打开真实账本"
    actual_state_real = os.path.normcase(os.path.realpath(str(Path(os.path.abspath(str(state_root))))))
    expected_state_real = os.path.normcase(os.path.realpath(dep_sr_raw))
    if not expected_state_real or actual_state_real != expected_state_real:
        return (
            False,
            "deployment_state_root_mismatch",
            "实际账本状态根与受控部署配置的 state_root 不匹配，拒绝通过启动参数替换状态目录",
        )
    real_ns = Path(os.path.abspath(str(state_root))) / "real"
    if os.path.lexists(str(real_ns)):
        ns_info = read_path_security_info(real_ns)
        if not ns_info["isDir"] or ns_info["isReparse"] or ns_info["reparseAncestors"]:
            return False, "deployment_state_root_mismatch", "真实命名空间目录不是常规目录或含重解析点/悬空联接，拒绝打开"
        real_db = real_ns / "hub.sqlite3"
        if os.path.lexists(str(real_db)):
            db_info = read_path_security_info(real_db)
            if db_info["isReparse"] or not db_info["isFile"]:
                return False, "deployment_state_root_mismatch", "真实账本文件含重解析点或不是常规文件，拒绝打开"
    if enforce_owner_check and trusted_config_owners is None:
        service_sid = str(deployment.get("service_sid") or "")
        private_paths = (config_path.absolute(), state_root.absolute(), real_ns)
        for target in private_paths:
            if not verify_protected_path(target, service_sid=service_sid, private=True):
                return False, "deployment_acl_unverified", "部署配置或账本目录的 Windows ACL 未达到保护要求"
        companions = (real_ns / name for name in (
            "hub.sqlite3", "hub.sqlite3-journal", "hub.sqlite3-wal", "hub.sqlite3-shm", "hub.lock",
        ))
        for target in (*companions, state_root.absolute() / "hub.global.lock"):
            if os.path.lexists(str(target)) and not verify_protected_path(target, service_sid=service_sid, private=True):
                return False, "deployment_acl_unverified", "账本或其伴随文件的 Windows ACL 未达到保护要求"
    if deployment.get("dsh_medium_client_sid"):
        if not verify_medium_dsh_layout(deployment, config_path, state_root, inspect_tree=True):
            return False, "approval_private_acl_unverified", "DSH 未提权试点的私有部署 ACL 不符合精确主体白名单"
    return True, "", ""


def verify_medium_dsh_layout(deployment: dict[str, Any], config_path: Path, state_root: Path,
                             *, inspect_tree: bool = False) -> bool:
    """Validate private trees. The public descriptor lives outside these roots."""
    service_sid = str(deployment.get("service_sid") or "")
    raw_root = deployment.get("protected_config_root_raw")
    if not service_sid or not raw_root:
        return False
    config_root = Path(raw_root)
    real_root = state_root / "real"
    if not config_path.is_relative_to(config_root):
        return False
    runtime_root = Path(__file__).resolve().parents[2]
    paths = [runtime_root, config_root, config_path.parent, config_path, state_root, real_root]
    for name in ("hub.sqlite3", "hub.sqlite3-journal", "hub.sqlite3-wal", "hub.sqlite3-shm", "hub.lock"):
        child = real_root / name
        if os.path.lexists(child):
            paths.append(child)
    lock = state_root / "hub.global.lock"
    if os.path.lexists(lock):
        paths.append(lock)
    if not all(verify_protected_path(p, service_sid=service_sid, private=True, exact_trust=True)
               for p in paths):
        return False
    if not inspect_tree:
        return True
    trusted = set(_TRUSTED_INSTALL_OWNERS) | {service_sid}
    pending = list(dict.fromkeys((runtime_root, config_root, state_root)))
    visited: set[Path] = set()
    try:
        while pending:
            parent = pending.pop()
            if parent in visited:
                continue
            visited.add(parent)
            for child in parent.iterdir():
                attrs = _K32.GetFileAttributesW(str(child))
                if (attrs == 0xFFFFFFFF or attrs & FILE_ATTRIBUTE_REPARSE_POINT
                        or not _path_access_is_protected(child, trusted, _MODIFY_RIGHTS | _READ_RIGHTS,
                                                         exact_trust=True)):
                    return False
                if child.is_dir():
                    pending.append(child)
    except OSError:
        return False
    return True


def verify_service_identity(
    deployment: dict[str, Any] | None,
    caller: AdminTokenContext | None = None,
) -> tuple[bool, str, str]:
    """核验协调器唯一写入服务进程身份（fail-closed：按显式 service_sid_mode 验证 TokenUser 或 SCM TokenGroups）。"""
    if deployment is None:
        return False, "deployment_config_missing", "受控部署信任配置缺失或不可验证"
    expected_sid = str(deployment.get("service_sid") or "").strip()
    mode = str(deployment.get("service_sid_mode") or "token_user").strip().lower()
    if mode not in ALLOWED_SERVICE_SID_MODES:
        return False, "service_sid_required", f"受控部署 service_sid_mode 非法：{mode}"
    if not expected_sid or not _SID_RE.fullmatch(expected_sid):
        return (
            False,
            "service_sid_required",
            "受控部署未配置合法的协调器唯一服务 SID（service_sid），拒绝打开可写真实账本",
        )
    eff = caller if isinstance(caller, AdminTokenContext) else get_current_windows_token_identity()
    if mode == "scm_service_sid":
        if not _SCM_SERVICE_SID_RE.fullmatch(expected_sid):
            return False, "service_sid_required", "scm_service_sid 模式要求 S-1-5-80-* 格式服务 SID"
        if expected_sid not in (eff.group_sids or ()) and eff.user_sid != expected_sid:
            return (
                False,
                "service_identity_required",
                "当前进程令牌有效组中不含受控部署指定的 SCM 服务 SID，拒绝直接打开可写真实账本",
            )
        return True, "", ""
    if expected_sid.upper() in _SHARED_SERVICE_ACCOUNTS:
        return False, "service_sid_required", "共用系统账户必须使用精确 SCM 服务 SID"
    if not eff.user_sid or eff.user_sid != expected_sid:
        return (
            False,
            "service_identity_required",
            "当前进程 TokenUser 与受控部署指定的协调器唯一服务 SID 不匹配，拒绝直接打开可写真实账本",
        )
    return True, "", ""


def verify_admin_caller(
    caller: AdminTokenContext | None,
    deployment: dict[str, Any] | None,
    *,
    expected_state_root: Path,
    expected_ledger_id: str = "",
    requested_deployment_id: str = "",
    requested_ledger_id: str = "",
) -> tuple[bool, str, str]:
    """校验调用方是否具备经受控部署授权的 Windows 提权本地管理员身份与作用域。"""
    if deployment is None:
        return False, "deployment_config_missing", "受控部署信任配置缺失或不可验证"
    if caller is None or not isinstance(caller, AdminTokenContext):
        return False, "admin_token_required", "缺少经 Windows 访问令牌核验的管理员身份"
    if not caller.user_sid or not _SID_RE.fullmatch(caller.user_sid):
        return False, "admin_token_invalid", "调用方 Windows SID 缺失或非法"
    if not caller.elevated or not caller.is_admin:
        return (
            False,
            "admin_elevation_required",
            "调用方未处于已提升的 Windows 管理员上下文（未提升进程按普通调用方拒绝）",
        )
    if caller.user_sid not in deployment["allowed_admin_sids"]:
        return False, "admin_sid_unauthorized", "调用方 Windows SID 不在受控部署授权管理账号白名单内"
    real_expected = str(Path(os.path.realpath(expected_state_root))).casefold()
    real_dep = str(Path(os.path.realpath(deployment["state_root"]))).casefold()
    if real_expected != real_dep:
        return False, "deployment_scope_mismatch", "受控部署 state_root 与当前协调器工作区不匹配"
    if requested_deployment_id and requested_deployment_id != deployment["deployment_id"]:
        return False, "deployment_scope_mismatch", "请求 deployment_id 与受控部署配置不匹配"
    if expected_ledger_id and deployment["ledger_instance_id"] != expected_ledger_id:
        return False, "ledger_scope_mismatch", "受控部署 ledger_instance_id 与当前账本实例不匹配"
    if requested_ledger_id and requested_ledger_id != deployment["ledger_instance_id"]:
        return False, "ledger_scope_mismatch", "请求 ledger_instance_id 与受控部署配置不匹配"
    return True, "", ""


def sign_operation_grant(
    *,
    secret: str,
    issuer_id: str,
    role: str,
    action: str,
    ledger_id: str,
    control_generation: int,
    binding_generation: str = "",
    task_id: str = "",
    root_generation: int = 0,
    material_sha256: str = "",
    session_digest: str = "",
    deployment_id: str = "",
    args_sha256: str = "",
    nonce: str = "",
    ttl_seconds: float = 60.0,
    issued_at: float | None = None,
) -> dict[str, Any]:
    """签发绑定操作、部署、账本、角色、代次、目标任务与一次性的应用/终验授权载荷。"""
    now = float(time.time() if issued_at is None else issued_at)
    payload: dict[str, Any] = {
        "issuer_id": str(issuer_id).strip(),
        "role": str(role).strip().lower(),
        "action": str(action).strip(),
        "ledger_id": str(ledger_id).strip(),
        "control_generation": int(control_generation),
        "binding_generation": str(binding_generation or "").strip(),
        "task_id": str(task_id or "").strip(),
        "root_generation": int(root_generation or 0),
        "nonce": str(nonce or f"G-{uuid.uuid4().hex[:16]}"),
        "issued_at": now,
        "expires_at": now + float(ttl_seconds),
    }
    if str(material_sha256 or "").strip():
        payload["material_sha256"] = str(material_sha256).strip().lower()
    if str(session_digest or "").strip():
        payload["session_digest"] = str(session_digest).strip().lower()
    if str(deployment_id or "").strip():
        payload["deployment_id"] = str(deployment_id).strip()
    if args_sha256:
        if not re.fullmatch(r'[a-f0-9]{64}', args_sha256):
            raise ValueError('invalid operation argument digest')
        payload['args_sha256'] = args_sha256
    sig = hmac.new(
        secret.encode("utf-8"),
        canonical_json(payload).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    return {**payload, "signature": sig}


def _verify_p256_signature(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a P-256 key (X || Y) and signature (r || s) with Windows CNG."""
    if os.name != "nt" or len(public_key) != 64 or len(signature) != 64:
        return False
    try:
        api = ctypes.WinDLL("bcrypt.dll", winmode=0x00000800)  # System32 only
    except OSError:
        return False
    handle = ctypes.c_void_p
    ptr = ctypes.POINTER(handle)
    api.BCryptOpenAlgorithmProvider.argtypes = [ptr, wt.LPCWSTR, wt.LPCWSTR, wt.ULONG]
    api.BCryptImportKeyPair.argtypes = [handle, handle, wt.LPCWSTR, ptr, ctypes.c_char_p, wt.ULONG, wt.ULONG]
    api.BCryptVerifySignature.argtypes = [
        handle, handle, ctypes.c_char_p, wt.ULONG, ctypes.c_char_p, wt.ULONG, wt.ULONG
    ]
    api.BCryptDestroyKey.argtypes = [handle]
    api.BCryptCloseAlgorithmProvider.argtypes = [handle, wt.ULONG]
    for fn in (api.BCryptOpenAlgorithmProvider, api.BCryptImportKeyPair, api.BCryptVerifySignature,
               api.BCryptDestroyKey, api.BCryptCloseAlgorithmProvider):
        fn.restype = wt.LONG  # NTSTATUS
    algorithm, key = handle(), handle()
    if api.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), "ECDSA_P256", None, 0) != 0:
        return False
    try:
        # BCRYPT_ECDSA_PUBLIC_P256_MAGIC followed by a 32-byte coordinate length.
        blob = b"ECS1" + (32).to_bytes(4, "little") + public_key
        if api.BCryptImportKeyPair(algorithm, None, "ECCPUBLICBLOB", ctypes.byref(key), blob, len(blob), 0) != 0:
            return False
        msg_hash = hashlib.sha256(message).digest()
        return api.BCryptVerifySignature(key, None, msg_hash, len(msg_hash), signature, len(signature), 0) == 0
    finally:
        if key:
            api.BCryptDestroyKey(key)
        api.BCryptCloseAlgorithmProvider(algorithm, 0)


def verify_operation_grant(
    grant: dict[str, Any] | None,
    *,
    secret_lookup: Callable[[str], str],
    allowed_roles_lookup: Callable[[str], list[str]],
    expected_role: str,
    expected_action: str,
    expected_ledger_id: str,
    expected_deployment_id: str = "",
    expected_control_gen: int | None = None,
    expected_binding_gen: str | None = None,
    expected_task_id: str = "",
    forbid_task_id: bool = False,
    expected_root_gen: int | None = None,
    expected_material_sha256: str = "",
    expected_session_digest: str = "",
    expected_evidence_sha256: str = "",
    public_key_lookup: Callable[[str], str] | None = None,
    now_ts: float | None = None,
) -> tuple[bool, str, str]:
    """核验单次操作授权签名、签发者、角色、部署、账本作用域、任务、代次、原会话摘要、材料指纹与时效。"""
    if not isinstance(grant, dict):
        return False, "operation_grant_required", "缺少可信操作授权凭证（禁止仅凭角色标签或默认主控放行）"
    if public_key_lookup is not None:
        required = {
            "issuer_id", "role", "action", "ledger_id", "deployment_id", "control_generation", "binding_generation",
            "task_id", "root_generation", "nonce", "issued_at", "expires_at", "material_sha256",
            "session_digest", "evidence_sha256", "signature",
        }
        if (set(grant) != required or expected_action != "accept_task"
                or any(type(grant.get(k)) is not int or grant[k] <= 0 for k in ("control_generation", "root_generation"))
                or not isinstance(grant.get("binding_generation"), str)
                or not isinstance(grant.get("nonce"), str) or not grant["nonce"].strip()
                or any(type(grant.get(k)) not in (int, float) for k in ("issued_at", "expires_at"))
                or any(not isinstance(grant.get(k), str) or not _SHA256_RE.fullmatch(grant[k])
                       for k in ("material_sha256", "session_digest", "evidence_sha256"))):
            return False, "operation_grant_invalid", "独立签发授权的代次、摘要、nonce 或时间类型非法"
    sig = str(grant.get("signature") or "").strip().lower()
    if not (re.fullmatch(r"[0-9a-f]{128}", sig) if public_key_lookup is not None else _SHA256_RE.fullmatch(sig)):
        return False, "operation_grant_invalid", "操作授权缺少合法签名"
    issuer_id = str(grant.get("issuer_id") or "").strip()
    if not issuer_id:
        return False, "operation_grant_invalid", "操作授权缺少 issuer_id"
    key_material = public_key_lookup(issuer_id) if public_key_lookup is not None else secret_lookup(issuer_id)
    if not key_material:
        return False, "operation_grant_untrusted", f"未认可的操作授权签发者：{issuer_id}"
    allowed_roles = allowed_roles_lookup(issuer_id)
    role = str(grant.get("role") or "").strip().lower()
    if role != expected_role.strip().lower():
        return False, "operation_grant_role_mismatch", f"授权角色 {role} 与目标角色 {expected_role} 不符"
    if not allowed_roles or role not in allowed_roles:
        return False, "operation_grant_role_forbidden", f"签发者 {issuer_id} 无权签发角色 {role}"
    if str(grant.get("action") or "").strip() != expected_action:
        return False, "operation_grant_action_mismatch", f"授权动作与 {expected_action} 不符"
    if expected_deployment_id:
        g_dep = str(grant.get("deployment_id") or "").strip()
        if not g_dep or g_dep != expected_deployment_id.strip():
            return False, "deployment_scope_mismatch", "授权缺少或未匹配受控部署 deployment_id"
    if expected_ledger_id and str(grant.get("ledger_id") or "").strip() != expected_ledger_id:
        return False, "operation_grant_ledger_mismatch", "授权账本实例与当前账本不匹配（禁止跨账本串用）"
    if expected_control_gen is not None:
        raw_cg = grant.get("control_generation")
        try:
            cg_val = int(raw_cg) if raw_cg is not None and str(raw_cg).strip() != "" else 0
        except (TypeError, ValueError):
            return False, "controller_stale", "操作授权主控代次无效"
        if cg_val <= 0 or cg_val != int(expected_control_gen):
            return False, "controller_stale", "操作授权主控代次已过期或缺失"
    if expected_binding_gen is not None:
        bg_val = str(grant.get("binding_generation") or "").strip()
        if bg_val != str(expected_binding_gen).strip():
            return False, "binding_generation_mismatch", "操作授权绑定代次不匹配"
    grant_task_id = str(grant.get("task_id") or "").strip()
    if expected_task_id and grant_task_id != expected_task_id:
        return False, "operation_grant_task_mismatch", "操作授权未绑定到目标任务"
    if forbid_task_id and grant_task_id:
        return False, "operation_grant_task_mismatch", "全局主控操作不接受任务级作用域授权"
    if expected_root_gen is not None:
        raw_rg = grant.get("root_generation")
        try:
            rg_val = int(raw_rg) if raw_rg is not None and str(raw_rg).strip() != "" else 0
        except (TypeError, ValueError):
            return False, "codex_identity_unverified", "终验授权根代次无效"
        if rg_val <= 0 or rg_val != int(expected_root_gen):
            return False, "codex_identity_unverified", "终验授权根代次与当前信任根不匹配"
    if expected_material_sha256:
        gm = str(grant.get("material_sha256") or "").strip().lower()
        if not gm or not hmac.compare_digest(gm, expected_material_sha256.strip().lower()):
            return False, "codex_identity_unverified", "终验授权缺少或未匹配当前信任根验证材料指纹"
    if expected_session_digest:
        gsd = str(grant.get("session_digest") or "").strip().lower()
        if not gsd or not hmac.compare_digest(gsd, expected_session_digest.strip().lower()):
            return False, "codex_identity_unverified", "终验授权缺少或未匹配当前 Codex 原会话摘要"
    if expected_evidence_sha256:
        evidence_sha256 = str(grant.get("evidence_sha256") or "").strip().lower()
        if evidence_sha256 != expected_evidence_sha256:
            return False, "acceptance_evidence_mismatch", "终验授权未覆盖当前计划及评审证据"
    nonce = str(grant.get("nonce") or "").strip()
    if not nonce:
        return False, "operation_grant_invalid", "操作授权缺少 nonce"
    try:
        issued = float(grant["issued_at"])
        expires = float(grant["expires_at"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False, "operation_grant_invalid", "操作授权时间戳无效"
    if not math.isfinite(issued) or not math.isfinite(expires) or expires < issued:
        return False, "operation_grant_invalid", "操作授权时间范围无效"
    if public_key_lookup is not None and expires - issued > 60:
        return False, "operation_grant_invalid", "独立签发授权的有效期不能超过 60 秒"
    now = float(time.time() if now_ts is None else now_ts)
    if issued > now + 2.0:
        return False, "operation_grant_future", "拒绝未来签发的操作授权"
    if expires < now:
        return False, "operation_grant_expired", "操作授权已过期"
    unsigned = {k: v for k, v in grant.items() if k != "signature"}
    try:
        message = canonical_json(unsigned).encode("utf-8")
    except (TypeError, ValueError):
        return False, "operation_grant_invalid", "操作授权内容不可序列化为 UTF-8 JSON"
    if public_key_lookup is not None:
        valid_signature = bool(re.fullmatch(r"[0-9a-f]{128}", key_material)) and _verify_p256_signature(
            bytes.fromhex(key_material), message, bytes.fromhex(sig)
        )
    else:
        expected_sig = hmac.new(key_material.encode("utf-8"), message, hashlib.sha256).hexdigest()
        valid_signature = hmac.compare_digest(sig, expected_sig)
    if not valid_signature:
        return False, "operation_grant_invalid", "操作授权签名校验失败"
    return True, "", ""


def directory_physical_identity(path_str: str) -> dict[str, Any]:
    """采集工作区物理目录身份（规范路径、卷/索引标识、及任意祖先目录是否含重解析点/联接）。"""
    raw = str(path_str or "").strip()
    if not raw:
        return {"ok": False, "reason": "empty_workspace", "raw": raw}
    p = Path(raw)
    try:
        real = Path(os.path.realpath(p))
    except OSError as exc:
        return {"ok": False, "reason": f"realpath_error:{exc}", "raw": raw}
    reparse_ancestors: list[str] = []
    # 检查路径本身及所有祖先目录是否包含符号链接 / Windows 目录联接 / 重解析点
    cur = p
    visited: set[str] = set()
    while True:
        key = str(cur).casefold()
        if key in visited:
            break
        visited.add(key)
        try:
            is_rep = cur.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cur))
            if not is_rep and os.name == "nt":
                try:
                    st_l = os.lstat(cur)
                    if bool(getattr(st_l, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT):
                        is_rep = True
                except OSError:
                    pass
            if is_rep:
                reparse_ancestors.append(str(cur))
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    dev = 0
    ino = 0
    exists = False
    is_directory = False
    try:
        st = os.stat(real)
        exists = True
        is_directory = stat.S_ISDIR(st.st_mode)
        dev = int(getattr(st, "st_dev", 0) or 0)
        ino = int(getattr(st, "st_ino", 0) or 0)
    except OSError:
        pass
    return {
        "ok": is_directory,
        "raw": raw,
        "realPath": str(real),
        "realCasefold": str(real).casefold(),
        "exists": exists,
        "dev": dev,
        "ino": ino,
        "device": dev,
        "inode": ino,
        "reparseAncestors": reparse_ancestors,
        "hasReparseAncestor": bool(reparse_ancestors),
    }


# Windows 命名管道最小客户端读写掩码：
# READ_CONTROL(0x20000) | SYNCHRONIZE(0x100000) | FILE_READ_DATA(0x1) | FILE_WRITE_DATA(0x2)
# | FILE_READ_EA(0x8) | FILE_READ_ATTRIBUTES(0x80) | FILE_WRITE_ATTRIBUTES(0x100) = 0x0012018B
# 显式不含 FILE_CREATE_PIPE_INSTANCE(0x4)、FILE_WRITE_EA(0x10)、DELETE(0x10000)、WRITE_DAC(0x40000) 与 WRITE_OWNER(0x80000)。
PIPE_CLIENT_MIN_ACCESS_MASK = "0x0012018B"
ERROR_MORE_DATA = 234
_MAX_PIPE_MESSAGE_BYTES = 4 * 1024 * 1024
_PIPE_RESPONSE_ACK = b"trisession-response-read-v1"


def _overlapped_wait(
    h_pipe: Any,
    ov: _OVERLAPPED,
    *,
    timeout_sec: float,
    stop_event: Any = None,
) -> tuple[bool, int, int]:
    """等待一次 OVERLAPPED 管道 IO 完成，超时或收到停止事件立即 CancelIoEx 并返回 (ok, bytes_transferred, win32_err)。"""
    handles = [ov.hEvent] + ([stop_event] if stop_event else [])
    arr = (ctypes.c_void_p * len(handles))(*handles)
    timeout_ms = max(1, int(timeout_sec * 1000))
    rc = _K32.WaitForMultipleObjects(len(handles), arr, False, timeout_ms)
    if rc == WAIT_OBJECT_0:
        transferred = wt.DWORD(0)
        ok = bool(_K32.GetOverlappedResult(h_pipe, ctypes.byref(ov), ctypes.byref(transferred), False))
        err = 0 if ok else int(ctypes.get_last_error())
        return ok, int(transferred.value), err
    # 超时或 stop_event 触发：取消挂起 IO 并同步排空
    _K32.CancelIoEx(h_pipe, ctypes.cast(ctypes.byref(ov), ctypes.c_void_p))
    transferred = wt.DWORD(0)
    _K32.GetOverlappedResult(h_pipe, ctypes.byref(ov), ctypes.byref(transferred), True)
    if rc == WAIT_TIMEOUT:
        return False, 0, WAIT_TIMEOUT
    return False, 0, ERROR_OPERATION_ABORTED


def _read_pipe_message_overlapped(
    h_pipe: Any,
    *,
    timeout_sec: float,
    stop_event: Any = None,
    max_bytes: int = _MAX_PIPE_MESSAGE_BYTES,
) -> tuple[bytes | None, int]:
    """以 FILE_FLAG_OVERLAPPED 循环读取完整消息（支持 ERROR_MORE_DATA 分片、有界超时与 4MB 上限）。"""
    ev = _K32.CreateEventW(None, True, False, None)
    if not ev:
        return None, int(ctypes.get_last_error())
    chunks: list[bytes] = []
    total = 0
    buf = ctypes.create_string_buffer(65536)
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None, WAIT_TIMEOUT
            _K32.ResetEvent(ev)
            ov = _OVERLAPPED()
            ov.hEvent = ev
            read_n = wt.DWORD(0)
            ok = bool(_K32.ReadFile(h_pipe, buf, len(buf), ctypes.byref(read_n), ctypes.byref(ov)))
            err = 0 if ok else int(ctypes.get_last_error())
            n_got = int(read_n.value)
            if not ok and err == ERROR_IO_PENDING:
                ok, n_got, err = _overlapped_wait(h_pipe, ov, timeout_sec=rem, stop_event=stop_event)
            if n_got > 0:
                total += n_got
                if total > max_bytes:
                    return None, ERROR_MORE_DATA
                chunks.append(buf.raw[:n_got])
            if ok:
                return b"".join(chunks), 0
            if err == ERROR_MORE_DATA:
                continue
            return None, err
    finally:
        _K32.CloseHandle(ev)


def _write_pipe_message_overlapped(
    h_pipe: Any,
    payload: bytes,
    *,
    timeout_sec: float,
    stop_event: Any = None,
) -> tuple[bool, int]:
    """以 FILE_FLAG_OVERLAPPED 发送完整消息并受有界截止时间约束。"""
    ev = _K32.CreateEventW(None, True, False, None)
    if not ev:
        return False, int(ctypes.get_last_error())
    try:
        ov = _OVERLAPPED()
        ov.hEvent = ev
        written = wt.DWORD(0)
        ok = bool(_K32.WriteFile(h_pipe, payload, len(payload), ctypes.byref(written), ctypes.byref(ov)))
        err = 0 if ok else int(ctypes.get_last_error())
        if not ok and err == ERROR_IO_PENDING:
            ok, n_written, err = _overlapped_wait(h_pipe, ov, timeout_sec=max(0.05, float(timeout_sec)), stop_event=stop_event)
            return ok and n_written == len(payload), err
        return ok and int(written.value) == len(payload), err
    finally:
        _K32.CloseHandle(ev)


def read_pipe_server_token(h_file: Any) -> AdminTokenContext | None:
    """Read the kernel-reported server PID's token for this connected pipe."""
    server_pid = wt.ULONG()
    if not _K32.GetNamedPipeServerProcessId(h_file, ctypes.byref(server_pid)) or not server_pid.value:
        return None
    h_proc = _K32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(server_pid.value))
    if not h_proc:
        return None
    try:
        h_token = ctypes.c_void_p()
        if not _ADVAPI32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_token)):
            return None
        try:
            return _parse_token_handle(h_token, source="windows_named_pipe_server_token")
        finally:
            _K32.CloseHandle(h_token)
    finally:
        _K32.CloseHandle(h_proc)


class _AclTrustee(ctypes.Structure):
    _fields_ = [
        ("multiple", ctypes.c_void_p), ("operation", ctypes.c_int),
        ("form", ctypes.c_int), ("type", ctypes.c_int), ("name", ctypes.c_void_p),
    ]


class _AclEntry(ctypes.Structure):
    _fields_ = [
        ("permissions", wt.DWORD), ("mode", ctypes.c_int),
        ("inheritance", wt.DWORD), ("trustee", _AclTrustee),
    ]


def grant_coordinator_identity_queries(allowed_sids: list[str]) -> None:
    """Make this coordinator's Windows identity readable to registered accounts."""
    if not allowed_sids:
        return
    if _K32 is None or _ADVAPI32 is None:
        raise OSError("Windows identity query permissions require Win32")
    # The stored callers are TokenUser SIDs. Service groups and broad user groups
    # cannot stand in for them when granting access to a process or token.
    ids = sorted(set(allowed_sids))
    if any(not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", sid) for sid in ids):
        raise ValueError("Coordinator identity readers must be explicit Windows account SIDs")
    current = _K32.GetCurrentProcess
    current.restype = ctypes.c_void_p
    process = current()
    token = ctypes.c_void_p()
    read_control, write_dac = 0x00020000, 0x00040000
    if not _ADVAPI32.OpenProcessToken(process, TOKEN_QUERY | read_control | write_dac, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())

    convert = _ADVAPI32.ConvertStringSidToSidW
    convert.argtypes = [wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    convert.restype = wt.BOOL
    lookup = _ADVAPI32.LookupAccountSidW
    lookup.argtypes = [
        wt.LPCWSTR, ctypes.c_void_p, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
        wt.LPWSTR, ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_int),
    ]
    lookup.restype = wt.BOOL
    get_security = _ADVAPI32.GetSecurityInfo
    get_security.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.DWORD] + [ctypes.c_void_p] * 5
    get_security.restype = wt.DWORD
    set_security = _ADVAPI32.SetSecurityInfo
    set_security.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.DWORD] + [ctypes.c_void_p] * 4
    set_security.restype = wt.DWORD
    merge = _ADVAPI32.SetEntriesInAclW
    merge.argtypes = [wt.ULONG, ctypes.POINTER(_AclEntry), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    merge.restype = wt.DWORD
    kernel_object = 6  # SE_KERNEL_OBJECT
    values: list[ctypes.c_void_p] = []

    def grant(handle: Any, mask: int) -> None:
        descriptor = ctypes.c_void_p()
        old_acl = ctypes.c_void_p()
        new_acl = ctypes.c_void_p()
        try:
            code = get_security(handle, kernel_object, _DACL_SECURITY_INFORMATION, None, None,
                                ctypes.byref(old_acl), None, ctypes.byref(descriptor))
            if code:
                raise ctypes.WinError(code)
            if not old_acl:
                raise PermissionError("Coordinator process or token has no restrictive DACL")
            entries = (_AclEntry * len(values))()
            for entry, sid in zip(entries, values):
                entry.permissions = mask
                entry.mode = 1  # GRANT_ACCESS
                entry.trustee.form = 0  # TRUSTEE_IS_SID
                entry.trustee.type = 1  # TRUSTEE_IS_USER
                entry.trustee.name = sid.value
            code = merge(len(values), entries, old_acl, ctypes.byref(new_acl))
            if not code:
                code = set_security(handle, kernel_object, _DACL_SECURITY_INFORMATION,
                                    None, None, new_acl, None)
            if code:
                raise ctypes.WinError(code)
        finally:
            if new_acl:
                _K32.LocalFree(new_acl)
            if descriptor:
                _K32.LocalFree(descriptor)

    try:
        for sid in ids:
            value = ctypes.c_void_p()
            if not convert(sid, ctypes.byref(value)):
                raise ctypes.WinError(ctypes.get_last_error())
            values.append(value)
            name_size, domain_size, sid_type = wt.DWORD(), wt.DWORD(), ctypes.c_int()
            if not lookup(None, value, None, ctypes.byref(name_size), None,
                          ctypes.byref(domain_size), ctypes.byref(sid_type)):
                code = ctypes.get_last_error()
                if code != 122:  # ERROR_INSUFFICIENT_BUFFER
                    raise ctypes.WinError(code)
                name = ctypes.create_unicode_buffer(max(1, name_size.value))
                domain = ctypes.create_unicode_buffer(max(1, domain_size.value))
                if not lookup(None, value, name, ctypes.byref(name_size), domain,
                              ctypes.byref(domain_size), ctypes.byref(sid_type)):
                    raise ctypes.WinError(ctypes.get_last_error())
            if sid_type.value != 1:  # SidTypeUser
                raise ValueError("Coordinator identity readers must be explicit Windows user SIDs")
        grant(token, TOKEN_QUERY)
        grant(process, PROCESS_QUERY_LIMITED_INFORMATION)
    finally:
        for sid in values:
            _K32.LocalFree(sid)
        _K32.CloseHandle(token)


def matches_service_worker_identity(token: AdminTokenContext, expected_sid: str, *, production: bool,
                                    source: str = "windows_process_token") -> bool:
    """Authenticate a dedicated worker. High IL is valid only in production Session 0."""
    medium = token.integrity_level == "Medium" and token.elevated is False
    high = token.integrity_level == "High" and type(token.elevated) is bool
    return bool(expected_sid and token.user_sid == expected_sid and token.identity_complete
                and token.source == source and token.is_admin is False
                and token.admin_group_present is False and token.ui_access is False
                and (token.session_id == 0 and (medium or high) if production else medium))


def verify_pipe_server_identity(
    server_tok: AdminTokenContext | None,
    *,
    expected_server_sid: str,
    expected_server_mode: str = "token_user",
) -> tuple[bool, str]:
    """核验同一管道对端进程的 Windows 令牌。"""
    exp_sid = str(expected_server_sid or "").strip()
    mode = str(expected_server_mode or "token_user").strip().lower()
    if mode not in ALLOWED_SERVICE_SID_MODES:
        return False, f"预期服务端身份模式非法：{mode}"
    if not exp_sid or not _SID_RE.fullmatch(exp_sid):
        return False, "预期服务端 SID 非法"
    if server_tok is None or not server_tok.user_sid or server_tok.source == "windows_named_pipe_kernel_owner":
        return False, "无法读取命名管道服务端进程令牌"
    if mode == "scm_service_sid":
        if not _SCM_SERVICE_SID_RE.fullmatch(exp_sid):
            return False, "scm_service_sid 模式要求 S-1-5-80-* 格式服务 SID"
        if exp_sid in (server_tok.group_sids or ()) or server_tok.user_sid == exp_sid:
            return True, ""
        return False, "命名管道服务端令牌不含预期 SCM 服务 SID"
    if exp_sid.upper() not in _SHARED_SERVICE_ACCOUNTS and server_tok.user_sid == exp_sid:
        return True, ""
    return False, "命名管道服务端 TokenUser 与预期服务 SID 不匹配"


def _build_pipe_sddl(
    allowed_sids: list[str],
    *,
    owner_sid: str = "",
    require_high_integrity: bool = False,
) -> str:
    """构造最小权限命名管道 SDDL：仅 SYSTEM/服务所有者持有实例控制权，客户端 SID 仅授 0x0012018B（无创建实例权）。"""
    aces = ["(A;;GA;;;SY)"]
    owner_clean = str(owner_sid or "").strip()
    if owner_clean:
        if not _SID_RE.fullmatch(owner_clean):
            raise ValueError(f"owner_sid 格式非法：{owner_clean}")
        if owner_clean != "S-1-5-18":
            aces.append(f"(A;;GA;;;{owner_clean})")
    else:
        cur_tok = get_current_windows_token_identity()
        if cur_tok.user_sid and _SID_RE.fullmatch(cur_tok.user_sid) and cur_tok.user_sid != "S-1-5-18":
            aces.append(f"(A;;GA;;;{cur_tok.user_sid})")
    for sid in allowed_sids:
        s = sid.strip()
        if _SID_RE.fullmatch(s) and s not in ("S-1-5-18", owner_clean):
            aces.append(f"(A;;{PIPE_CLIENT_MIN_ACCESS_MASK};;;{s})")
    sddl = "D:P" + "".join(aces)
    if require_high_integrity:
        sddl += "S:(ML;;NW;;;HI)"
    return sddl


FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000


class AdminPipeServer:
    """Windows 受保护本地命名管道管理/协调入口（强制拒绝远程连接、首实例失败即中止、最小客户端掩码、全异步有界超时）。"""

    def __init__(
        self,
        pipe_name: str,
        handler: Callable[[dict[str, Any], AdminTokenContext], dict[str, Any]],
        *,
        allowed_sids: list[str] | None = None,
        owner_sid: str = "",
        require_high_integrity: bool = False,
        io_timeout_sec: float = 5.0,
        max_instances: int = 8,
    ):
        if os.name != "nt":
            raise RuntimeError("AdminPipeServer 仅支持 Windows")
        low = pipe_name.lower()
        self.pipe_name = pipe_name if low.startswith("\\\\.\\pipe\\") else rf"\\.\pipe\{pipe_name}"
        self.handler = handler
        self.allowed_sids = [s.strip() for s in (allowed_sids or []) if _SID_RE.fullmatch(str(s).strip())]
        self.owner_sid = str(owner_sid or "").strip()
        self.require_high_integrity = bool(require_high_integrity)
        self.io_timeout_sec = max(0.1, float(io_timeout_sec))
        self.max_instances = max(1, min(16, int(max_instances)))
        if not self.allowed_sids:
            raise ValueError("AdminPipeServer 必须显式指定合法 allowed_sids，禁止以默认 DACL 启动")
        self.sddl = _build_pipe_sddl(
            self.allowed_sids,
            owner_sid=self.owner_sid,
            require_high_integrity=self.require_high_integrity,
        )
        self._first_instance_created = False
        self._initial_handle: ctypes.c_void_p | None = None
        self._handles: list[ctypes.c_void_p] = []
        self._io_lock = threading.Lock()
        self._handler_lock = threading.Lock()
        self._stop = threading.Event()
        self._stop_event: ctypes.c_void_p | None = None
        self._thread: threading.Thread | None = None
        self._threads: list[threading.Thread] = []
        self.io_timeout_count: int = 0

    def _create_pipe_instance(self, *, first: bool) -> ctypes.c_void_p:
        sd_ptr = ctypes.c_void_p()
        if not _ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self.sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise OSError(f"无法构造命名管道安全描述符（SDDL 非法：{self.sddl}）")
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), sd_ptr, False)
        sa_ptr = ctypes.cast(ctypes.byref(sa), ctypes.c_void_p)
        open_mode = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        try:
            h_pipe = _K32.CreateNamedPipeW(
                self.pipe_name,
                open_mode,
                PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                self.max_instances,
                65536,
                65536,
                0,
                sa_ptr,
            )
            return h_pipe
        finally:
            if sd_ptr.value:
                _K32.LocalFree(sd_ptr)

    @staticmethod
    def _read_impersonated_client_token(h_pipe: ctypes.c_void_p) -> AdminTokenContext:
        if not _ADVAPI32.ImpersonateNamedPipeClient(h_pipe):
            return AdminTokenContext(
                user_sid="", elevated=False, is_admin=False,
                integrity_level="ImpersonateFailed", source="named_pipe_error",
            )
        try:
            h_tok = ctypes.c_void_p()
            if not _ADVAPI32.OpenThreadToken(_K32.GetCurrentThread(), TOKEN_QUERY, True, ctypes.byref(h_tok)):
                return AdminTokenContext(
                    user_sid="", elevated=False, is_admin=False,
                    integrity_level="OpenThreadTokenFailed", source="named_pipe_error",
                )
            try:
                return _parse_token_handle(h_tok, source="windows_named_pipe_client_token")
            finally:
                _K32.CloseHandle(h_tok)
        finally:
            _ADVAPI32.RevertToSelf()

    def _serve_loop(self, h_pipe: ctypes.c_void_p | None = None) -> None:
        if h_pipe is None:
            h_pipe = self._initial_handle
        if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
            return
        conn_ev = _K32.CreateEventW(None, True, False, None)
        if not conn_ev:
            with self._io_lock:
                _K32.CloseHandle(h_pipe)
                if h_pipe in self._handles:
                    self._handles.remove(h_pipe)
                if self._initial_handle == h_pipe:
                    self._initial_handle = None
            return
        try:
            while not self._stop.is_set():
                _K32.ResetEvent(conn_ev)
                ov_conn = _OVERLAPPED()
                ov_conn.hEvent = conn_ev
                connected = bool(_K32.ConnectNamedPipe(h_pipe, ctypes.byref(ov_conn)))
                if not connected:
                    err = int(ctypes.get_last_error())
                    if err == ERROR_IO_PENDING:
                        ok_w, _, w_err = _overlapped_wait(
                            h_pipe, ov_conn, timeout_sec=0.5, stop_event=self._stop_event,
                        )
                        if not ok_w:
                            if self._stop.is_set() or w_err == ERROR_OPERATION_ABORTED:
                                break
                            continue
                    elif err != ERROR_PIPE_CONNECTED:
                        if self._stop.is_set():
                            break
                        time.sleep(0.02)
                        continue
                try:
                    if self._stop.is_set():
                        break
                    raw_msg, r_err = _read_pipe_message_overlapped(
                        h_pipe, timeout_sec=self.io_timeout_sec, stop_event=self._stop_event,
                    )
                    if r_err == WAIT_TIMEOUT:
                        with self._io_lock:
                            self.io_timeout_count += 1
                        continue
                    if not raw_msg:
                        continue
                    # 必须在读取数据后立即模拟客户端读取真实 Windows 令牌
                    caller = self._read_impersonated_client_token(h_pipe)
                    try:
                        req = json.loads(raw_msg.decode("utf-8"))
                        with self._handler_lock:
                            resp = self.handler(req if isinstance(req, dict) else {}, caller)
                    except Exception as exc:
                        resp = {"ok": False, "code": "pipe_handler_error", "error": type(exc).__name__}
                    out_bytes = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    ok_wr, w_err = _write_pipe_message_overlapped(
                        h_pipe, out_bytes, timeout_sec=self.io_timeout_sec, stop_event=self._stop_event,
                    )
                    if ok_wr:
                        ack, ack_error = _read_pipe_message_overlapped(
                            h_pipe, timeout_sec=self.io_timeout_sec, stop_event=self._stop_event,
                            max_bytes=len(_PIPE_RESPONSE_ACK),
                        )
                        if ack != _PIPE_RESPONSE_ACK and ack_error == WAIT_TIMEOUT:
                            with self._io_lock:
                                self.io_timeout_count += 1
                    elif w_err == WAIT_TIMEOUT:
                        with self._io_lock:
                            self.io_timeout_count += 1
                finally:
                    _K32.DisconnectNamedPipe(h_pipe)
        finally:
            _K32.CloseHandle(conn_ev)
            with self._io_lock:
                _K32.CloseHandle(h_pipe)
                if h_pipe in self._handles:
                    self._handles.remove(h_pipe)
                if self._initial_handle == h_pipe:
                    self._initial_handle = None

    def start(self) -> None:
        # 同步创建受保护首实例（携带 FILE_FLAG_FIRST_PIPE_INSTANCE 防抢注），随后创建其余并发实例消除队头阻塞
        h_first = self._create_pipe_instance(first=True)
        if h_first == INVALID_HANDLE_VALUE or not h_first:
            err = int(ctypes.get_last_error())
            raise PermissionError(
                f"FILE_FLAG_FIRST_PIPE_INSTANCE 独占创建命名管道首实例失败 {self.pipe_name}（Win32 error={err}，可能已被其他进程抢注）"
            )
        handles = [h_first]
        try:
            for _ in range(1, self.max_instances):
                h_next = self._create_pipe_instance(first=False)
                if not h_next or h_next == INVALID_HANDLE_VALUE:
                    break
                handles.append(h_next)
        except Exception:
            for h in handles:
                _K32.CloseHandle(h)
            raise
        ev = _K32.CreateEventW(None, True, False, None)
        if not ev:
            err = int(ctypes.get_last_error())
            for h in handles:
                _K32.CloseHandle(h)
            raise OSError(f"创建管道停止事件失败（Win32 error={err}）")
        with self._io_lock:
            self._stop_event = ev
            self._first_instance_created = True
            self._initial_handle = h_first
            self._handles = list(handles)
        self._threads = [
            threading.Thread(target=self._serve_loop, args=(h,), daemon=True)
            for h in handles
        ]
        self._thread = self._threads[0]
        for t in self._threads:
            t.start()
        time.sleep(0.05)

    def stop(self) -> None:
        self._stop.set()
        with self._io_lock:
            if self._stop_event:
                try:
                    _K32.SetEvent(self._stop_event)
                except Exception:
                    pass
            for h in list(self._handles):
                try:
                    _K32.CancelIoEx(h, None)
                except Exception:
                    pass
        join_deadline = time.monotonic() + 3.0
        for t in list(self._threads):
            t.join(timeout=max(0.0, join_deadline - time.monotonic()))
        if any(t.is_alive() for t in self._threads):
            raise TimeoutError("协调器管道未在期限内关闭")
        with self._io_lock:
            if self._stop_event and all(not t.is_alive() for t in self._threads):
                try:
                    _K32.CloseHandle(self._stop_event)
                except Exception:
                    pass
                self._stop_event = None


def call_admin_pipe(
    pipe_name: str,
    request: dict[str, Any],
    *,
    timeout_sec: float = 5.0,
    expected_server_sid: str = "",
    expected_server_mode: str = "token_user",
    require_server_identity: bool = False,
    _server_token_probe: Callable[[Any], AdminTokenContext | None] | None = None,
) -> dict[str, Any]:
    """向受保护的 Windows 本地命名管道管理/协调入口发送单次请求（支持发送前服务端身份核验与全链路有界超时）。"""
    if os.name != "nt":
        raise RuntimeError("call_admin_pipe 仅支持 Windows")
    if not math.isfinite(float(timeout_sec)) or float(timeout_sec) <= 0:
        raise ValueError("timeout_sec 必须为有限正数")
    exp_sid_clean = str(expected_server_sid or "").strip()
    if require_server_identity and (not exp_sid_clean or not _SID_RE.fullmatch(exp_sid_clean)):
        raise PermissionError("pipe_server_identity_unverifiable: 缺少合法预期服务端 SID，拒绝建立连接并发送任何载荷")
    low = pipe_name.lower()
    full_name = pipe_name if low.startswith("\\\\.\\pipe\\") else rf"\\.\pipe\{pipe_name}"

    deadline = time.monotonic() + float(timeout_sec)
    h_file = INVALID_HANDLE_VALUE
    client_access = int(PIPE_CLIENT_MIN_ACCESS_MASK, 16)
    while time.monotonic() < deadline:
        h_file = _K32.CreateFileW(
            full_name,
            client_access,
            0,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION,
            None,
        )
        if h_file != INVALID_HANDLE_VALUE and h_file:
            break
        err = int(ctypes.get_last_error())
        if err == 5:  # ERROR_ACCESS_DENIED
            raise PermissionError("Windows 命名管道拒绝访问（Access Denied）")
        time.sleep(0.02)
    if h_file == INVALID_HANDLE_VALUE or not h_file:
        raise TimeoutError(f"连接本地命名管道超时或不可用：{full_name}")
    try:
        # 在发送任何敏感载荷前核验同一连接对端服务端的真实 Windows 身份
        if exp_sid_clean or require_server_identity:
            probe_fn = _server_token_probe or read_pipe_server_token
            srv_tok = probe_fn(h_file)
            ok_srv, srv_reason = verify_pipe_server_identity(
                srv_tok,
                expected_server_sid=exp_sid_clean,
                expected_server_mode=expected_server_mode,
            )
            if not ok_srv:
                raise PermissionError(f"pipe_server_identity_mismatch: {srv_reason}")
        read_mode = wt.DWORD(PIPE_READMODE_MESSAGE)
        if not _K32.SetNamedPipeHandleState(h_file, ctypes.byref(read_mode), None, None):
            raise OSError("无法启用命名管道消息读取模式")
        rem_wr = deadline - time.monotonic()
        if rem_wr <= 0:
            raise TimeoutError(f"命名管道写入前已超时：{full_name}")
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
        ok_wr, w_err = _write_pipe_message_overlapped(h_file, payload, timeout_sec=rem_wr)
        if not ok_wr:
            if w_err == WAIT_TIMEOUT:
                raise TimeoutError(f"写入命名管道超时：{full_name}")
            raise ConnectionError(f"写入命名管道失败（Win32 error={w_err}）")
        rem_rd = deadline - time.monotonic()
        if rem_rd <= 0:
            raise TimeoutError(f"等待命名管道响应超时：{full_name}")
        raw_resp, r_err = _read_pipe_message_overlapped(h_file, timeout_sec=rem_rd)
        if r_err == WAIT_TIMEOUT:
            raise TimeoutError(f"读取命名管道响应超时：{full_name}")
        if not raw_resp:
            raise ConnectionError(f"命名管道对端已断开或无响应（Win32 error={r_err}）")
        response = json.loads(raw_resp.decode("utf-8"))
        rem_ack = deadline - time.monotonic()
        if rem_ack > 0:
            _write_pipe_message_overlapped(h_file, _PIPE_RESPONSE_ACK, timeout_sec=rem_ack)
        return response
    finally:
        _K32.CloseHandle(h_file)
