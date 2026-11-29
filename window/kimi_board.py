"""Kimi R2 只读进度窗的 DSH 适配入口。

同一后端投影 → `kimi_contract.to_kimi_2_2` → Kimi R2 窗口。
窗口只读；不发起网络请求（CSP connect-src none），服务端可以 live 拉取后端或在
demo 模式使用本机合成服务。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

WINDOW_DIR = Path(__file__).resolve().parent
sys.path[:0] = [str(WINDOW_DIR.parent / "src"), str(WINDOW_DIR)]

from trisession.adapters import build_registry
from trisession.admin_auth import call_admin_pipe, get_current_windows_token_identity, load_coordinator_client
from trisession.core import Service
from trisession.kimi_contract import to_kimi_2_2
from trisession.snapshot import SHARED_ROLE_NAMES, build_snapshot

from board_window import WindowState

VENDOR = WINDOW_DIR / "kimi_vendor"
SHARED_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
              "font-src 'self'; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
SHARED_REFRESH_SECONDS = 8
SHARED_PIPE_TIMEOUT_SECONDS = 5
SHARED_ASSETS = {"styles.css", "app.js", "dsh-adapter.js", "public-projection.js"}
SHARED_STATUS_JS = """
(() => {
  const host = document.querySelector(".header-actions");
  if (!host) return;
  const meta = window.SANYUAN_WINDOW_META;
  const badge = document.createElement("span");
  badge.id = "window-health";
  badge.setAttribute("role", "status");
  badge.className = "status-badge " + (meta.online ? "status-delivered" : "status-needs-verification");
  badge.textContent = meta.online ? "在线 · " + meta.lastSuccessAt :
      (meta.lastSuccessAt ? "离线 · 最后快照 " + meta.lastSuccessAt : "离线 · 暂无快照");
  host.prepend(badge);
})();
"""


_DEMO_CACHE: dict[str, Any] | None = None


def _demo_snapshot() -> dict[str, Any]:
    global _DEMO_CACHE
    if _DEMO_CACHE is not None:
        return _DEMO_CACHE
    import tempfile
    from datetime import datetime, timezone

    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw) / "state"
        service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
        service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                     workspace="w", host_version="v", transport="self", harness="codex",
                     actor="codex")
        for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
            evidence = {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                        "host_version": "v", "host": host, "session_id": sid, "verified": True}
            service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                         host_version="v", transport="synthetic", harness=role,
                         evidence=evidence, verified=True, actor="codex")
        task = service.create_task(title="Kimi 只读窗联合调")["task"]["task_id"]
        service.dispatch(task_id=task)
        _DEMO_CACHE = to_kimi_2_2(build_snapshot(service, task))
        return _DEMO_CACHE


def make_handler(state: WindowState | SharedWindowState | None, demo: bool, *, shared: bool = False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if shared:
                self.send_header("Content-Security-Policy", SHARED_CSP)
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _snapshot(self) -> tuple[dict[str, Any] | None, bool, str]:
            if demo:
                return _demo_snapshot(), True, time.strftime("%H:%M:%S")
            snapshot, offline, last_ok = state.snapshot() if state else (None, True, "")
            return snapshot, not offline, last_ok

        def do_GET(self) -> None:  # noqa: N802
            if shared and self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self._send(400, b"bad host", "text/plain; charset=utf-8")
                return
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                page = (VENDOR / "index.html").read_bytes()
                if shared:
                    page = page.replace(b"connect-src 'self'", b"connect-src 'none'")
                    page = page.replace(b'<script defer src="window-status.js"></script>',
                                        f'<meta http-equiv="refresh" content="{SHARED_REFRESH_SECONDS}">'.encode("ascii"))
                    page = page.replace("三原协作 · 进度窗".encode(), "Team up · 六端看板".encode())
                    page = page.replace("只读设计 · 不连接原会话".encode(), "只读看板 · 同账本快照".encode())
                    page = page.replace("离线 Demo · 无网络请求".encode(), "批准请到 Team up 人工确认窗".encode())
                    page = page.replace("请启用 JavaScript 以读取本地合成样例；本页面不会联网。".encode(),
                                        "请启用 JavaScript 以读取本地只读快照。".encode())
                self._send(200, page, "text/html; charset=utf-8")
                return
            if path == "/snapshot.js":
                value, online, last_ok = self._snapshot()
                meta = {"online": bool(online), "stale": not bool(online),
                        "lastSuccessAt": last_ok}
                body = ("window.SANYUAN_WINDOW_META = " + json.dumps(meta)
                        + ";\nwindow.SANYUAN_SAMPLE = " + json.dumps(value)
                        + ";\n" + (SHARED_STATUS_JS if shared else "")).encode("utf-8")
                self._send(200, body, "text/javascript; charset=utf-8")
                return
            if path == "/api/board/snapshot" and not shared:
                value, online, last_ok = self._snapshot()
                if value is None:
                    self._send(503, json.dumps({"ok": False, "online": False,
                                                "stale": True, "lastSuccessAt": last_ok,
                                                "error": "offline"},
                                               ensure_ascii=False).encode("utf-8"),
                               "application/json; charset=utf-8")
                    return
                body = json.dumps({"ok": True, "online": bool(online),
                                   "stale": not bool(online), "lastSuccessAt": last_ok,
                                   "snapshot": value}, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return
            name = path.lstrip("/")
            target = VENDOR / name
            if (not shared or name in SHARED_ASSETS) and target.is_file() and target.parent == VENDOR:
                suffix = target.suffix
                content_type = ("text/javascript" if suffix == ".js" else
                                "text/css" if suffix == ".css" else "application/octet-stream")
                body = target.read_bytes()
                if shared and name == "app.js":
                    names = json.dumps({**SHARED_ROLE_NAMES, "kimi": "Kimi Code", "all": "六端"})
                    prior = '{ codex: "Codex", dsh: "DSH", kimi: "Kimi Code", all: "三端" }'.encode()
                    if body.count(prior) != 1:
                        self._send(503, b"board asset incompatible", "text/plain; charset=utf-8")
                        return
                    body = body.replace(prior, names.encode("ascii"), 1)
                self._send(200, body, content_type + "; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

    return Handler



class SharedWindowState:
    """Refresh the read-only cache independently of browser requests."""

    def __init__(self, reader, refresh=SHARED_REFRESH_SECONDS):
        self.reader = reader
        self.refresh = refresh
        self._value = (None, True, "")
        self._lock = threading.Lock()

    def snapshot(self):
        with self._lock:
            return self._value

    def poll(self, stop):
        while not stop.is_set():
            try:
                snapshot = self.reader()
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                with self._lock:
                    cached, _, last_ok = self._value
                    self._value = (cached, True, last_ok)
            else:
                with self._lock:
                    self._value = (snapshot, False, time.strftime("%H:%M:%S"))
            stop.wait(self.refresh)


def _shared_reader(config_dir: Path):
    token = get_current_windows_token_identity()
    if (token.source != "windows_process_token" or not token.identity_complete
            or token.integrity_level != "Medium" or token.elevated is not False
            or token.is_admin is not False or token.ui_access is not False):
        raise ValueError("共享看板必须从普通权限的 Windows 桌面启动")
    descriptor = load_coordinator_client(config_dir)
    if descriptor is None:
        raise ValueError("缺少受保护的协调器连接描述")

    def read() -> dict[str, Any]:
        result = call_admin_pipe(
            descriptor["coordinator_pipe"],
            {"op": "board_snapshot", "deployment_id": descriptor["deployment_id"]},
            expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
            require_server_identity=True, timeout_sec=min(SHARED_PIPE_TIMEOUT_SECONDS, descriptor["pipe_io_timeout_sec"]),
        )
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("deploymentId") != descriptor["deployment_id"]):
            raise ValueError("共享看板不可用")
        snapshot = result.get("snapshot")
        if not isinstance(snapshot, dict) or snapshot.get("contractVersion") != "2.2.0":
            raise ValueError("共享看板契约不匹配")
        return snapshot

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--board-url", default="http://127.0.0.1:8765")
    parser.add_argument("--token", default=os.environ.get("TRISESSION_BOARD_TOKEN", ""))
    parser.add_argument("--task", default="")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--shared-config-dir", type=Path)
    parser.add_argument("--detach-console", action="store_true")
    args = parser.parse_args(argv)
    shared = args.shared_config_dir is not None
    if shared and (args.demo or args.task):
        parser.error("共享看板使用当前任务")
    if not shared and not args.demo and not args.token:
        parser.error("实时窗口需要 TRISESSION_BOARD_TOKEN")
    if shared:
        try:
            state = SharedWindowState(_shared_reader(args.shared_config_dir))
        except ValueError as exc:
            parser.error(str(exc))
    else:
        state = None if args.demo else WindowState(args.board_url, args.token, args.task, 2, contract="2.2")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state, args.demo, shared=shared))
    server.daemon_threads = True
    if args.detach_console and shared and os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.FreeConsole()
    else:
        print(f"Kimi 只读窗: http://127.0.0.1:{server.server_port}/", flush=True)
    stop = threading.Event()
    poller = threading.Thread(target=state.poll, args=(stop,), daemon=True) if shared else None
    if poller:
        poller.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        if poller:
            poller.join(SHARED_PIPE_TIMEOUT_SECONDS + 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
