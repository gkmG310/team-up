"""Medium-IL controller for the tray menu and its fixed actions.

Strictly separated from High IL ``scripts/approval_window.py``.
"""
from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping
import ctypes
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession import host_rewire, upgrade_engine
from trisession.admin_auth import get_current_windows_token_identity, verify_protected_path
from trisession.cc_switch_engine import _medium_desktop_identity

_SERVICE_ACTIONS = {"service_start": "Start", "service_stop": "Stop"}
_PIN = re.compile(r"[0-9a-fA-F]{64}")


def _installed_service_helper(pin: str) -> tuple[Path | None, str]:
    if os.name != "nt" or not _medium_desktop_identity(get_current_windows_token_identity()):
        return None, "tray_medium_desktop_required"
    if not _PIN.fullmatch(pin):
        return None, "tray_service_control_pin_required"
    entry = Path(__file__).absolute()
    if len(entry.parents) <= 3:
        return None, "tray_installed_service_control_required"
    root = entry.parents[3]
    helper = entry.with_name("TeamUpServiceControl.ps1")
    if (not re.fullmatch(r"TeamUpR9SixProd-[0-9a-f]{8}", root.name)
            or entry.parent != root / "public" / "client" / "scripts"
            or not verify_protected_path(helper)):
        return None, "tray_installed_service_control_required"
    return helper, ""


def _run_installed_service_control(action: str, pin: str) -> dict[str, Any]:
    helper, error = _installed_service_helper(pin)
    if helper is None:
        return {"ok": False, "code": error}
    root = helper.parents[3]
    system_dir = ctypes.create_unicode_buffer(32768)
    system_len = ctypes.windll.kernel32.GetSystemDirectoryW(system_dir, len(system_dir))
    if not 0 < system_len < len(system_dir):
        return {"ok": False, "code": "tray_system_powershell_unavailable"}
    shell = Path(system_dir.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    helper_arg = str(helper).replace("'", "''")
    root_arg = str(root).replace("'", "''")
    verb = _SERVICE_ACTIONS[action]
    target_state = "Running" if verb == "Start" else "Stopped"
    readback = "TEAMUP_SCM_READBACK_OK"
    # Verify the same bytes PowerShell executes, then independently read SCM state.
    command = f'''
    $ErrorActionPreference = 'Stop'
    $bytes = [IO.File]::ReadAllBytes('{helper_arg}')
    $sha = [Security.Cryptography.SHA256]::Create()
    try {{ $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '') }}
    finally {{ $sha.Dispose() }}
    if ($actual -cne '{pin.upper()}') {{ throw 'Service control pin mismatch.' }}
    & ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($bytes).TrimStart([char]0xFEFF))) -Action {verb} -Root '{root_arg}' | Out-Null
    $ErrorActionPreference = 'Stop'
    $services = @(Get-Service -Name TeamUpCoordinator,TeamUpSigner)
    $verifier = Get-Service -Name TeamUpVerifier -ErrorAction SilentlyContinue
    if ($verifier) {{ $services += $verifier }}
    elseif (Test-Path -LiteralPath (Join-Path '{root_arg}' 'public\verifier-required')) {{
        throw 'Required verifier service is missing.'
    }}
    if ($services.Count -lt 2 -or @($services | Where-Object {{ $_.Status -ne '{target_state}' }}).Count -ne 0) {{
        throw 'Service state readback mismatch.'
    }}
    Write-Output '{readback}'
    '''
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, check=False, timeout=300,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "tray_service_outcome_unknown"}
    except OSError:
        return {"ok": False, "code": "tray_system_powershell_unavailable"}
    if result.returncode != 0 or readback.encode("ascii") not in result.stdout.splitlines():
        return {"ok": False, "code": "tray_service_outcome_unverified"}
    return {"ok": True, "scmState": target_state, "desktopHealthVerified": False}


def _assert_loopback_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or not parsed.port
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("tray_ops_requires_loopback_http_url")
    return urllib.parse.urlunsplit(("http", f"127.0.0.1:{parsed.port}", parsed.path or "/", parsed.query, ""))


def fetch_board_ops(board_url: str, *, path: str = "/api/ops/status", timeout: float = 2.0) -> dict[str, Any]:
    url = _assert_loopback_url(board_url)
    parsed = urllib.parse.urlsplit(url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": parsed.netloc, "Origin": f"http://{parsed.netloc}", "Sec-Fetch-Site": "same-origin"})
        resp = conn.getresponse()
        raw = resp.read(262144)
        if not 200 <= resp.status < 300:
            return {"ok": False, "status": resp.status}
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {"ok": False}
    finally:
        conn.close()


def post_board_focus(board_url: str, *, action: str = "focus_approval", timeout: float = 2.0) -> dict[str, Any]:
    url = _assert_loopback_url(board_url)
    parsed = urllib.parse.urlsplit(url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        body = json.dumps({"action": action}).encode("utf-8")
        conn.request(
            "POST",
            "/api/approval/focus" if action == "focus_approval" else "/api/ops/tray-focus",
            body=body,
            headers={
                "Host": parsed.netloc,
                "Origin": f"http://{parsed.netloc}",
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(65536)
        if not 200 <= resp.status < 300:
            return {"ok": False, "status": resp.status}
        data = json.loads(raw.decode("utf-8")) if raw else {}
        return data if isinstance(data, dict) else {"ok": False, "status": resp.status}
    finally:
        conn.close()


def build_tray_menu_model(
    status_card: Mapping[str, Any] | None = None,
    *,
    rewire_status: Mapping[str, Any] | None = None,
    upgrade_status: Mapping[str, Any] | None = None,
    pending_count: int = 0,
    service_controls_available: bool = False,
) -> dict[str, Any]:
    card = status_card if isinstance(status_card, Mapping) else {}
    overall = str(card.get("overallStatus") or "unverified")
    summary_text = {
        "healthy": "运行正常",
        "action_required": "待处理",
        "unverified": "待核验",
        "locked": "存在占用锁",
        "degraded": "服务异常",
    }.get(overall, "待核验")
    if pending_count > 0:
        summary_text = f"待确认 {int(pending_count)} 项"
    rewire_summary = (rewire_status or {}).get("summary") if isinstance(rewire_status, Mapping) else {}
    upg_state = str((upgrade_status or {}).get("state") or "unverified")
    return {
        "schema": "teamup.tray_ops_menu.v1",
        "title": "Team up 运维托盘",
        "overallStatus": overall,
        "summaryBadge": summary_text,
        "rewireSynced": int((rewire_summary or {}).get("synced", 0)),
        "rewireTotal": int((rewire_summary or {}).get("total", 6)),
        "upgradeState": upg_state,
        "items": [
            {"id": "open_workbench", "label": "打开工作台", "enabled": True},
            {"id": "focus_approval", "label": f"打开确认窗 ({int(pending_count)})" if pending_count > 0 else "打开确认窗", "enabled": True},
            {"id": "status_refresh", "label": "刷新六端状态", "enabled": True},
            {"id": "service_start", "label": "启动服务与端进程", "enabled": service_controls_available},
            {"id": "service_stop", "label": "安全停止服务", "enabled": service_controls_available},
        ],
    }


TRAY_STATE_PALETTE: dict[str, dict[str, Any]] = {
    "healthy": {"hex": "#2f6070", "rgb": (47, 96, 112), "headline": "运行正常"},
    "pending": {"hex": "#365f86", "rgb": (54, 95, 134), "headline": "有待确认事项"},
    "attention": {"hex": "#655b49", "rgb": (101, 91, 73), "headline": "需要留意或处理"},
    "stopped": {"hex": "#606d7a", "rgb": (96, 109, 122), "headline": "服务已停止"},
}


def resolve_tray_visual_state(
    status_card: Mapping[str, Any] | None = None,
    *,
    pending_count: int = 0,
) -> dict[str, Any]:
    """Compute the 4-state tray badge/icon representation without inventing unverified health."""
    card = status_card if isinstance(status_card, Mapping) else {}
    pending = max(0, int(pending_count))
    overall = str(card.get("overallStatus") or "unverified")
    services_ok = bool(card.get("servicesOk"))
    if pending > 0:
        state_key = "pending"
        headline = f"有 {pending} 项待你确认"
    elif overall == "healthy" and services_ok:
        state_key = "healthy"
        headline = "运行正常"
    elif card and not services_ok and overall in ("degraded", "stopped", "offline"):
        state_key = "stopped"
        headline = "服务未启动"
    else:
        state_key = "attention"
        headline = {
            "action_required": "有端待接入或处理",
            "locked": "存在工作区占用锁",
            "degraded": "服务状态异常",
        }.get(overall, "等待状态刷新")
    palette = TRAY_STATE_PALETTE[state_key]
    return {
        "state": state_key,
        "colorHex": palette["hex"],
        "colorRgb": palette["rgb"],
        "headline": headline,
        "pendingCount": pending,
        "servicesOk": services_ok,
    }


def build_tray_popover_model(
    status_card: Mapping[str, Any] | None = None,
    *,
    rewire_status: Mapping[str, Any] | None = None,
    pending_count: int = 0,
    service_controls_available: bool = False,
) -> dict[str, Any]:
    """Build the minimal L1+L2 tray popover model hiding irrelevant service buttons."""
    vis = resolve_tray_visual_state(status_card, pending_count=pending_count)
    rewire_summary = (rewire_status or {}).get("summary") if isinstance(rewire_status, Mapping) else {}
    synced = int((rewire_summary or {}).get("synced", 0))
    total = int((rewire_summary or {}).get("total", 6))
    items: list[dict[str, Any]] = [
        {"id": "open_workbench", "label": "打开工作台", "primary": True, "enabled": True},
        {
            "id": "focus_approval",
            "label": f"打开系统确认窗 ({vis['pendingCount']})" if vis["pendingCount"] > 0 else "打开系统确认窗",
            "primary": vis["pendingCount"] > 0,
            "enabled": True,
        },
        {"id": "credential_dialog", "label": "端侧接入配置", "primary": False, "enabled": True},
    ]
    if service_controls_available:
        if vis["servicesOk"]:
            items.append({"id": "service_stop", "label": "安全停止服务", "primary": False, "enabled": True})
        else:
            items.append({"id": "service_start", "label": "启动服务与端进程", "primary": False, "enabled": True})
    items.append({"id": "status_refresh", "label": "刷新状态", "primary": False, "enabled": True})
    return {
        "schema": "teamup.tray_popover.v1",
        "visual": vis,
        "subline": f"{total} 端已连 {synced} 端",
        "items": items,
        "footer": {"id": "hide_tray", "label": "仅收起图标，不关闭服务"},
    }


def _build_ico_bytes(rgb: tuple[int, int, int], size: int = 16) -> bytes:
    """Generate an uncompressed 32-bit BGRA Windows .ico circle dot with antialiased edges."""
    if size not in (16, 24, 32):
        raise ValueError("unsupported_ico_size")
    r_c, g_c, b_c = (max(0, min(255, int(c))) for c in rgb)
    center = (size - 1) / 2.0
    radius = (size / 2.0) - 1.5
    pixels = bytearray()
    for y in range(size - 1, -1, -1):  # DIB bottom-up scanlines
        for x in range(size):
            dist = ((x - center) ** 2 + (y - center) ** 2) ** 0.5
            alpha_f = max(0.0, min(1.0, radius + 0.65 - dist))
            alpha = int(round(alpha_f * 255))
            # Subtle white inner highlight near top-left
            if dist < radius * 0.55 and (x - center) + (y - center) < 0:
                blend = 0.16
                rr = int(r_c + (255 - r_c) * blend)
                gg = int(g_c + (255 - g_c) * blend)
                bb = int(b_c + (255 - b_c) * blend)
            else:
                rr, gg, bb = r_c, g_c, b_c
            pixels.extend((bb, gg, rr, alpha))
    row_bytes = ((size + 31) // 32) * 4
    and_mask = bytes(row_bytes * size)
    # BITMAPINFOHEADER (40 bytes) with doubled height for color + mask
    dib_hdr = struct.pack("<IIIHHIIIIII", 40, size, size * 2, 1, 32, 0, len(pixels) + len(and_mask), 0, 0, 0, 0)
    image_data = dib_hdr + bytes(pixels) + and_mask
    icon_dir = struct.pack("<HHH", 0, 1, 1)
    dir_entry = struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(image_data), 22)
    return icon_dir + dir_entry + image_data


def _post_credential_dialog(board_url: str, *, role: str = "zcode", timeout: float = 2.0) -> dict[str, Any]:
    url = _assert_loopback_url(board_url)
    parsed = urllib.parse.urlsplit(url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request(
            "POST",
            "/api/ops/credential-dialog",
            body=json.dumps({"role": role}).encode("utf-8"),
            headers={
                "Host": parsed.netloc,
                "Origin": f"http://{parsed.netloc}",
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(16384)
        data = json.loads(raw.decode("utf-8")) if raw else {}
        return data if isinstance(data, dict) else {"ok": False, "status": resp.status}
    finally:
        conn.close()


def _installed_deployment_root() -> Path | None:
    entry = Path(__file__).absolute()
    if len(entry.parents) <= 3:
        return None
    root = entry.parents[3]
    if re.fullmatch(r"TeamUpR9SixProd-[0-9a-f]{8}", root.name) and entry.parent == root / "public" / "client" / "scripts":
        return root
    return None


def _configure_win32_tray_apis(kernel32: Any, user32: Any, shell32: Any, notify_struct_ptr: Any, msg_ptr: Any, wc_ptr: Any) -> None:
    """Bind explicit 64-bit Win32 ctypes argtypes/restype to prevent pointer/LPARAM truncation."""
    from ctypes import wintypes

    lresult = ctypes.c_ssize_t
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = lresult
    user32.RegisterClassW.argtypes = [wc_ptr]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.DestroyIcon.argtypes = [wintypes.HANDLE]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PeekMessageW.argtypes = [msg_ptr, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [msg_ptr]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [msg_ptr]
    user32.DispatchMessageW.restype = lresult
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, notify_struct_ptr]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def dispatch_tray_action(
    action: str,
    *,
    board_url: str = "http://127.0.0.1:8766/",
    open_url: Callable[[str], Any] | None = None,
    focus_fn: Callable[[], dict[str, Any]] | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
    credential_fn: Callable[[], dict[str, Any]] | None = None,
    service_control_sha256: str = "",
) -> dict[str, Any]:
    if action == "open_workbench":
        safe_url = _assert_loopback_url(board_url)
        opened = (open_url or webbrowser.open)(safe_url)
        return {"ok": opened is not False, "action": action, "url": safe_url}
    if action == "focus_approval":
        if focus_fn is not None:
            res = focus_fn()
            return dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}
        return post_board_focus(board_url, action="focus_approval")
    if action == "status_refresh":
        if status_fn is not None:
            return dict(status_fn())
        return fetch_board_ops(board_url)
    if action == "credential_dialog":
        if credential_fn is not None:
            res = credential_fn()
            return dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}
        try:
            out = _post_credential_dialog(board_url, role="zcode")
            if out.get("ok") or out.get("code") == "zcode_profile_not_provisioned":
                return out
        except (OSError, ValueError):
            pass
        dlg_script = Path(__file__).with_name("host_credential_dialog.py")
        if not dlg_script.is_file():
            return {"ok": False, "code": "credential_dialog_unavailable"}
        args = [sys.executable, "-I", "-S", "-B", str(dlg_script), "--gui", "--role", "zcode"]
        root = _installed_deployment_root()
        if root is not None:
            prof = root / "zcode-profile"
            if not prof.is_dir():
                return {"ok": False, "code": "zcode_profile_not_provisioned"}
            args.extend(["--profile-dir", str(prof), "--status-file", str(prof / "host-credentials-status.json")])
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=creation,
        )
        return {"ok": True, "action": action, "launched": True}
    if action in _SERVICE_ACTIONS:
        return _run_installed_service_control(action, service_control_sha256)
    return {"ok": False, "code": "unknown_tray_action"}


def run_tray_gui(
    *,
    board_url: str = "http://127.0.0.1:8766/",
    service_control_sha256: str = "",
) -> int:
    """Launch the Medium-IL Windows system tray icon and 280px visual state card."""
    if os.name != "nt":
        return 1
    if not _medium_desktop_identity(get_current_windows_token_identity()):
        print("托盘入口必须在普通桌面权限下运行", file=sys.stderr)
        return 1

    import tkinter as tk
    from ctypes import wintypes

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HANDLE),
            ("szTip", ctypes.c_wchar * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", ctypes.c_wchar * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", ctypes.c_wchar * 64),
            ("dwInfoFlags", wintypes.DWORD),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _configure_win32_tray_apis(
        kernel32, user32, shell32,
        ctypes.POINTER(NOTIFYICONDATAW), ctypes.POINTER(wintypes.MSG), ctypes.POINTER(WNDCLASSW),
    )

    mutex = kernel32.CreateMutexW(None, False, "Local\\TeamUpTrayOpsShellV1")
    if not mutex or ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        if mutex:
            kernel32.CloseHandle(mutex)
        return 0

    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

    app = tk.Tk()
    app.withdraw()
    app.overrideredirect(True)
    app.attributes("-topmost", True)
    app.configure(bg="#dce3ea")

    scale = max(1.0, float(app.winfo_fpixels("1i")) / 96.0)
    pw = int(round(284 * scale))

    card = tk.Frame(app, bg="#ffffff", padx=int(14 * scale), pady=int(12 * scale))
    card.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

    head = tk.Frame(card, bg="#ffffff")
    head.pack(fill=tk.X)
    dot_lbl = tk.Label(head, text="●", bg="#ffffff", fg="#2f6070", font=("Microsoft YaHei UI", 10))
    dot_lbl.pack(side=tk.LEFT, padx=(0, 6))
    headline_var = tk.StringVar(value="等待状态刷新")
    subline_var = tk.StringVar(value="Team up 运维托盘")
    tk.Label(head, textvariable=headline_var, bg="#ffffff", fg="#20262e",
             font=("Microsoft YaHei UI", 9, "bold"), anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)
    tk.Label(card, textvariable=subline_var, bg="#ffffff", fg="#55626f",
             font=("Microsoft YaHei UI", 8), anchor="w").pack(fill=tk.X, pady=(2, 8))
    tk.Frame(card, bg="#dce3ea", height=1).pack(fill=tk.X, pady=(0, 6))

    actions_wrap = tk.Frame(card, bg="#ffffff")
    actions_wrap.pack(fill=tk.X)
    feedback_var = tk.StringVar(value="")
    feedback_lbl = tk.Label(card, textvariable=feedback_var, bg="#ffffff", fg="#55626f",
                            font=("Microsoft YaHei UI", 8), anchor="w",
                            wraplength=int(round(252 * scale)), justify=tk.LEFT)
    feedback_lbl.pack(fill=tk.X, pady=(6, 4))

    tk.Frame(card, bg="#dce3ea", height=1).pack(fill=tk.X, pady=(2, 6))
    hide_btn = tk.Label(card, text="仅收起图标，不关闭服务", bg="#ffffff", fg="#606d7a",
                        font=("Microsoft YaHei UI", 8), anchor="w", pady=3, cursor="hand2", takefocus=1)
    hide_btn.pack(fill=tk.X)

    helper_path = _installed_service_helper(service_control_sha256)[0] if service_control_sha256 else None
    svc_avail = helper_path is not None
    state_lock = threading.Lock()
    latest_card: dict[str, Any] = {}
    latest_rewire: dict[str, Any] = {}
    latest_pending: int = 0
    action_busy = {"flag": False}
    alive = {"open": True}
    stop_flag = threading.Event()
    tray_events: dict[str, Any] = {"hwnd": None, "icon_rgb": TRAY_STATE_PALETTE["attention"]["rgb"], "updater": None}

    def _safe_after(fn):
        if not alive["open"]:
            return
        try:
            app.after(0, fn)
        except (tk.TclError, RuntimeError):
            pass

    def _refresh_state_background():
        rewire = host_rewire.inspect_hosts(Path.home())
        card_data: dict[str, Any] = {}
        pending = 0
        try:
            ops = fetch_board_ops(board_url)
            if isinstance(ops, dict) and ops.get("ok"):
                card_data = ops.get("statusCard") or ops.get("card") or {}
                caps = ops.get("capabilities") or card_data.get("capabilities") or {}
                ps = caps.get("providerSwitch") if isinstance(caps, dict) else {}
                pending = max(0, int((ps or {}).get("pendingCount") or 0))
        except (OSError, ValueError, TypeError):
            pass
        with state_lock:
            nonlocal latest_card, latest_rewire, latest_pending
            if card_data:
                latest_card = card_data
            latest_rewire = rewire
            latest_pending = pending

    def _run_action_async(act_id: str):
        if action_busy["flag"]:
            return
        action_busy["flag"] = True
        feedback_var.set("正在处理…")

        def _work():
            try:
                res = dispatch_tray_action(
                    act_id, board_url=board_url, service_control_sha256=service_control_sha256,
                )
            except Exception:
                res = {"ok": False, "code": "tray_action_unavailable"}
            if act_id == "status_refresh" and res.get("ok"):
                _refresh_state_background()
                msg = "状态已更新"
            elif res.get("ok"):
                if act_id in _SERVICE_ACTIONS:
                    _refresh_state_background()
                msg = "已执行"
            elif res.get("code") == "zcode_profile_not_provisioned":
                msg = "当前部署未启用 Z-Code 隔离目录"
            elif res.get("code") == "tray_service_outcome_unverified":
                msg = "服务状态切换中，请稍后点「刷新状态」"
            else:
                msg = "当前不可用，请确认工作台或服务状态"

            def _done():
                action_busy["flag"] = False
                feedback_var.set(msg)
                _render_popover()

            _safe_after(_done)

        threading.Thread(target=_work, daemon=True).start()

    def _render_popover():
        with state_lock:
            sc = dict(latest_card)
            rw = dict(latest_rewire)
            pc = int(latest_pending)
            updater = tray_events.get("updater")
            prev_rgb = tray_events.get("icon_rgb")
        model = build_tray_popover_model(
            sc, rewire_status=rw, pending_count=pc, service_controls_available=svc_avail,
        )
        vis = model["visual"]
        dot_lbl.configure(fg=vis["colorHex"])
        if prev_rgb != vis["colorRgb"] and callable(updater):
            with state_lock:
                tray_events["icon_rgb"] = vis["colorRgb"]
            updater(vis["colorRgb"])
        headline_var.set(vis["headline"])
        subline_var.set(model["subline"])
        for child in actions_wrap.winfo_children():
            child.destroy()
        for item in model["items"]:
            bg = "#365f86" if item.get("primary") else "#f6f8fb"
            fg = "#ffffff" if item.get("primary") else "#20262e"
            btn = tk.Label(
                actions_wrap, text=item["label"], bg=bg, fg=fg,
                font=("Microsoft YaHei UI", 9, "bold" if item.get("primary") else "normal"),
                padx=10, pady=6, anchor="w", cursor="hand2", takefocus=1,
            )
            btn.pack(fill=tk.X, pady=2)
            for seq in ("<Button-1>", "<Return>", "<space>"):
                btn.bind(seq, lambda _e, aid=item["id"]: _run_action_async(aid))

    def _show_popover():
        if not alive["open"]:
            return
        _render_popover()
        app.update_idletasks()
        ph = max(int(round(220 * scale)), app.winfo_reqheight())
        sw, sh = app.winfo_screenwidth(), app.winfo_screenheight()
        app.geometry(f"{pw}x{ph}+{max(8, sw - pw - 16)}+{max(8, sh - ph - 52)}")
        app.deiconify()
        app.lift()
        app.focus_force()

    def _shutdown():
        alive["open"] = False
        stop_flag.set()
        try:
            app.quit()
        except tk.TclError:
            pass

    for seq in ("<Button-1>", "<Return>", "<space>"):
        hide_btn.bind(seq, lambda _e: _shutdown())
    app.bind("<FocusOut>", lambda e: app.withdraw() if e.widget is app else None)
    app.bind("<Escape>", lambda _e: app.withdraw())

    def _tray_thread():
        WM_APP_TRAY = 0x8000 + 1
        NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x01, 0x02, 0x04
        NIM_ADD, NIM_MODIFY, NIM_DELETE = 0x00, 0x01, 0x02

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_APP_TRAY and lparam in (0x0202, 0x0205, 0x0203):
                user32.SetForegroundWindow(hwnd)
                _safe_after(_show_popover)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        proc_cb = WNDPROC(_wnd_proc)
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = "TeamUpTrayMessageWindow"
        wc = WNDCLASSW()
        wc.lpfnWndProc = proc_cb
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(0, cls_name, "TeamUpTray", 0, 0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            _safe_after(_shutdown)
            return
        with state_lock:
            tray_events["hwnd"] = hwnd

        def _load_hicon(rgb_val: tuple[int, int, int]):
            ico_bytes = _build_ico_bytes(rgb_val)
            with tempfile.NamedTemporaryFile(suffix=".ico", delete=False) as tf:
                tf.write(ico_bytes)
                tmp_ico = tf.name
            try:
                return user32.LoadImageW(None, tmp_ico, 1, 16, 16, 0x0010)
            finally:
                try:
                    Path(tmp_ico).unlink(missing_ok=True)
                except OSError:
                    pass

        hicon = _load_hicon(TRAY_STATE_PALETTE["attention"]["rgb"])
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_APP_TRAY
        nid.hIcon = hicon
        nid.szTip = "Team up 运维托盘"
        if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            if hicon:
                user32.DestroyIcon(hicon)
            user32.DestroyWindow(hwnd)
            _safe_after(_shutdown)
            return

        pending_rgb_lock = threading.Lock()
        pending_rgb: list[tuple[int, int, int] | None] = [None]

        def _queue_icon_update(rgb_val: tuple[int, int, int]):
            with pending_rgb_lock:
                pending_rgb[0] = rgb_val

        with state_lock:
            tray_events["updater"] = _queue_icon_update
        try:
            msg_st = wintypes.MSG()
            while not stop_flag.is_set():
                next_rgb = None
                with pending_rgb_lock:
                    if pending_rgb[0] is not None:
                        next_rgb = pending_rgb[0]
                        pending_rgb[0] = None
                if next_rgb is not None:
                    new_hicon = _load_hicon(next_rgb)
                    if new_hicon:
                        old_hicon = hicon
                        hicon = new_hicon
                        nid.hIcon = hicon
                        nid.uFlags = NIF_ICON | NIF_TIP
                        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
                        if old_hicon:
                            user32.DestroyIcon(old_hicon)
                while user32.PeekMessageW(ctypes.byref(msg_st), hwnd, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg_st))
                    user32.DispatchMessageW(ctypes.byref(msg_st))
                stop_flag.wait(0.15)
        finally:
            with state_lock:
                tray_events["updater"] = None
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            if hicon:
                user32.DestroyIcon(hicon)
            if hwnd:
                user32.DestroyWindow(hwnd)

    def _startup_refresh():
        _refresh_state_background()
        _safe_after(_render_popover)

    tray_thread = threading.Thread(target=_tray_thread, daemon=False)
    tray_thread.start()
    threading.Thread(target=_startup_refresh, daemon=True).start()
    try:
        app.mainloop()
    finally:
        alive["open"] = False
        stop_flag.set()
        tray_thread.join(timeout=2.0)
        try:
            app.destroy()
        except tk.TclError:
            pass
        kernel32.CloseHandle(mutex)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team up Medium-IL tray operations")
    parser.add_argument("--board-url", default="http://127.0.0.1:8766/")
    parser.add_argument("--menu-json", action="store_true")
    parser.add_argument("--status-json", action="store_true")
    parser.add_argument("--gui", action="store_true")
    parser.add_argument("--pending-count", type=int, default=0)
    parser.add_argument("--action", choices=("open_workbench", "focus_approval", "status_refresh", "credential_dialog", *_SERVICE_ACTIONS))
    parser.add_argument("--service-control-sha256", default="")
    args = parser.parse_args(argv)

    if args.action:
        try:
            result = dispatch_tray_action(
                args.action, board_url=args.board_url, service_control_sha256=args.service_control_sha256,
            )
        except (OSError, ValueError):
            result = {"ok": False, "code": "tray_action_unavailable"}
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.gui:
        return run_tray_gui(board_url=args.board_url, service_control_sha256=args.service_control_sha256)

    if not args.status_json and not args.menu_json:
        return 0 if dispatch_tray_action("open_workbench", board_url=args.board_url)["ok"] else 1

    rewire = host_rewire.inspect_hosts(Path.home())
    upg = upgrade_engine.read_upgrade_status()
    if args.status_json:
        print(json.dumps({"ok": True, "rewire": rewire, "upgrade": upg}, ensure_ascii=False))
        return 0
    helper = None
    if args.service_control_sha256:
        helper, _ = _installed_service_helper(args.service_control_sha256)
    try:
        board_status = fetch_board_ops(args.board_url).get("statusCard", {})
    except (OSError, ValueError):
        board_status = {}
    menu = build_tray_menu_model(
        board_status,
        rewire_status=rewire,
        upgrade_status=upg,
        pending_count=max(0, int(args.pending_count)),
        service_controls_available=helper is not None,
    )
    print(json.dumps(menu, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
