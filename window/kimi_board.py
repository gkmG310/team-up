"""Kimi R2 只读进度窗的 DSH 适配入口。

同一后端投影 → `kimi_contract.to_kimi_2_2` → Kimi R2 窗口。
窗口只读；不发起网络请求（CSP connect-src none），服务端可以 live 拉取后端或在
demo 模式使用本机合成服务。
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from trisession.adapters import build_registry
from trisession.core import Service
from trisession.kimi_contract import to_kimi_2_2
from trisession.snapshot import build_snapshot

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from board_window import WindowState

WINDOW_DIR = Path(__file__).resolve().parent
VENDOR = WINDOW_DIR / "kimi_vendor"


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


def make_handler(state: WindowState | None, demo: bool):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _snapshot(self) -> tuple[dict[str, Any] | None, bool, str]:
            if demo:
                return _demo_snapshot(), True, time.strftime("%H:%M:%S")
            snapshot, offline, last_ok = state.snapshot() if state else (None, True, "")
            return snapshot, not offline, last_ok

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send(200, (VENDOR / "index.html").read_bytes(), "text/html; charset=utf-8")
                return
            if path == "/snapshot.js":
                value, online, last_ok = self._snapshot()
                meta = {"online": bool(online), "stale": not bool(online),
                        "lastSuccessAt": last_ok}
                body = ("window.SANYUAN_WINDOW_META = " + json.dumps(meta, ensure_ascii=False)
                        + ";\nwindow.SANYUAN_SAMPLE = " + json.dumps(value, ensure_ascii=False)
                        + ";\n").encode("utf-8")
                self._send(200, body, "text/javascript; charset=utf-8")
                return
            if path == "/api/board/snapshot":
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
            if target.is_file() and target.parent == VENDOR:
                suffix = target.suffix
                content_type = ("text/javascript" if suffix == ".js" else
                                "text/css" if suffix == ".css" else "application/octet-stream")
                self._send(200, target.read_bytes(), content_type + "; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--board-url", default="http://127.0.0.1:8765")
    parser.add_argument("--token", default=os.environ.get("TRISESSION_BOARD_TOKEN", ""))
    parser.add_argument("--task", default="")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args(argv)
    if not args.demo and not args.token:
        parser.error("实时窗口需要 TRISESSION_BOARD_TOKEN")
    state = None if args.demo else WindowState(args.board_url, args.token, args.task, 2,
                                               contract="2.2")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state, args.demo))
    server.daemon_threads = True
    print(f"Kimi 只读窗: http://127.0.0.1:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
