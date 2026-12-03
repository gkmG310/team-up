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
import subprocess
import sys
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


def dispatch_tray_action(
    action: str,
    *,
    board_url: str = "http://127.0.0.1:8766/",
    open_url: Callable[[str], Any] | None = None,
    focus_fn: Callable[[], dict[str, Any]] | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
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
    if action in _SERVICE_ACTIONS:
        return _run_installed_service_control(action, service_control_sha256)
    return {"ok": False, "code": "unknown_tray_action"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team up Medium-IL tray operations")
    parser.add_argument("--board-url", default="http://127.0.0.1:8766/")
    parser.add_argument("--menu-json", action="store_true")
    parser.add_argument("--status-json", action="store_true")
    parser.add_argument("--pending-count", type=int, default=0)
    parser.add_argument("--action", choices=("open_workbench", "focus_approval", "status_refresh", *_SERVICE_ACTIONS))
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
