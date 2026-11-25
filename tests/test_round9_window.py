"""R9 window live refresh, offline cache and status indicator."""
from __future__ import annotations

import importlib.util
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]


class FakeBackend:
    def __init__(self, payload: dict, port: int = 0):
        self.payload = payload
        self.down = False
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):  # noqa: N802
                if state.down:
                    self.send_response(503); self.end_headers(); return
                body = json.dumps({"ok": True, "snapshot": state.payload},
                                  ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.allow_reuse_address = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.down = True
        self.server.shutdown(); self.server.server_close()


def load_window():
    spec = importlib.util.spec_from_file_location("kimi_board_r9",
                                                   IMPL / "window" / "kimi_board.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class LiveWindowTest(unittest.TestCase):
    def test_three_changes_offline_and_reconnect(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright unavailable")
        edge = next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)
        if not edge:
            self.skipTest("Edge unavailable")
        window = load_window()
        base = window._demo_snapshot()
        backend = FakeBackend(base)
        win = ThreadingHTTPServer(("127.0.0.1", 0),
                                  window.make_handler(
                                      window.WindowState(backend.url, "", "", 8, contract="2.2"),
                                      False))
        win.daemon_threads = True
        threading.Thread(target=win.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{win.server_address[1]}/"
        try:
            with sync_playwright() as play:
                browser = play.chromium.launch(executable_path=edge, headless=True)
                page = browser.new_page()
                page.goto(url, wait_until="load")
                for index in range(3):
                    title = f"实时变更 {index + 1}"
                    backend.payload = json.loads(json.dumps(base))
                    backend.payload["task"]["title"] = title
                    backend.payload["snapshotAt"] = f"2026-11-21T05:0{index}:00.000+00:00"
                    page.wait_for_function(
                        "(title) => document.querySelector('#current-task-title')?.textContent === title",
                        arg=title, timeout=5000)
                self.assertEqual(page.locator(".agent-card").count(), 3)
                backend.close()
                page.wait_for_function(
                    "() => (document.querySelector('#window-health')?.textContent || '').includes('离线')",
                    timeout=5000)
                self.assertEqual(page.locator(".agent-card").count(), 3)
                # Restart on the same loopback port if the OS allows it; otherwise only offline is asserted.
                try:
                    backend2 = FakeBackend(backend.payload, port=backend.port)
                except OSError:
                    backend2 = None
                if backend2:
                    title = "恢复后的最新状态"
                    backend2.payload = json.loads(json.dumps(base))
                    backend2.payload["task"]["title"] = title
                    backend2.payload["snapshotAt"] = "2026-11-21T05:10:00.000+00:00"
                    page.wait_for_function(
                        "(title) => document.querySelector('#current-task-title')?.textContent === title",
                        arg=title, timeout=6000)
                    page.wait_for_function(
                        "() => (document.querySelector('#window-health')?.textContent || '').includes('在线')",
                        timeout=5000)
                    backend2.close()
                browser.close()
        finally:
            win.shutdown(); win.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
