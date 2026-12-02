"""Standalone Phase 3 P0-1 Medium-IL Desktop Tray & Zero-CLI Ops Controller.

Strictly separated from High IL ``scripts/approval_window.py``.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import urllib.parse
import webbrowser
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession import host_rewire, upgrade_engine


def _assert_loopback_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or not parsed.port:
        raise ValueError("tray_ops_requires_loopback_http_url")
    return urllib.parse.urlunsplit(("http", parsed.netloc, parsed.path or "/", parsed.query, ""))


def fetch_board_ops(board_url: str, *, path: str = "/api/ops/status", timeout: float = 2.0) -> dict[str, Any]:
    url = _assert_loopback_url(board_url)
    parsed = urllib.parse.urlsplit(url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": parsed.netloc, "Origin": f"http://{parsed.netloc}", "Sec-Fetch-Site": "same-origin"})
        resp = conn.getresponse()
        raw = resp.read(262144)
        if resp.status >= 400:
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
    upg_state = str((upgrade_status or {}).get("state") or "idle")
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
            {"id": "service_start", "label": "启动服务与端进程", "enabled": True},
            {"id": "service_stop", "label": "安全停止服务", "enabled": True},
        ],
    }


def dispatch_tray_action(
    action: str,
    *,
    board_url: str = "http://127.0.0.1:8766/",
    open_url: Callable[[str], Any] | None = None,
    focus_fn: Callable[[], dict[str, Any]] | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if action == "open_workbench":
        safe_url = _assert_loopback_url(board_url)
        (open_url or webbrowser.open)(safe_url)
        return {"ok": True, "action": action, "url": safe_url}
    if action == "focus_approval":
        if focus_fn is not None:
            res = focus_fn()
            return dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}
        return post_board_focus(board_url, action="focus_approval")
    if action == "status_refresh":
        if status_fn is not None:
            return dict(status_fn())
        return fetch_board_ops(board_url)
    return {"ok": False, "code": "unknown_tray_action"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team up standalone Medium-IL tray ops controller")
    parser.add_argument("--board-url", default="http://127.0.0.1:8766/")
    parser.add_argument("--menu-json", action="store_true")
    parser.add_argument("--status-json", action="store_true")
    parser.add_argument("--pending-count", type=int, default=0)
    args = parser.parse_args(argv)

    rewire = host_rewire.inspect_hosts(Path.home())
    upg = upgrade_engine.read_upgrade_status()
    if args.status_json:
        print(json.dumps({"ok": True, "rewire": rewire, "upgrade": upg}, ensure_ascii=False))
        return 0
    menu = build_tray_menu_model(
        {},
        rewire_status=rewire,
        upgrade_status=upg,
        pending_count=max(0, int(args.pending_count)),
    )
    if args.menu_json:
        print(json.dumps(menu, ensure_ascii=False))
        return 0
    dispatch_tray_action("open_workbench", board_url=args.board_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
