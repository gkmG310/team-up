"""R10 window pause state, restart and disconnect display."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from test_round7 import make_service
from trisession.core import DomainError
from trisession.snapshot import build_snapshot

IMPL = Path(__file__).resolve().parents[1]


class PauseWindowTest(unittest.TestCase):
    def _paused_snapshot(self, root: Path):
        service = make_service(root / "state")
        task = service.create_task(title="R10 window pause")["task"]["task_id"]
        service.dispatch(task_id=task, roles=["dsh"])
        service.timeout(task_id=task, role="dsh")
        service.adapters.synthetic("dsh").stop = lambda env: {
            "state": "confirmed", "evidence": {}, "detail": "missing native stop"}
        with self.assertRaises(DomainError):
            service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                 evidence="x", children_stopped=True,
                                 children_evidence="x")
        snapshot = build_snapshot(service, task)
        snapshot = dict(snapshot)
        snapshot["contractVersion"] = "2.2.0"
        snapshot["contractStatus"] = "candidate-awaiting-dsh-confirmation"
        return service, task, snapshot

    def test_pause_banner_restart_and_disconnect(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright unavailable")
        edge = next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)
        if not edge:
            self.skipTest("Edge unavailable")
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _, _, snapshot = self._paused_snapshot(root)
            state = {"payload": snapshot, "down": False}

            class Backend(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_GET(self):
                    if state["down"]:
                        self.send_response(503); self.end_headers(); return
                    body = json.dumps({"ok": True, "snapshot": state["payload"]},
                                      ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers(); self.wfile.write(body)

            backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
            threading.Thread(target=backend.serve_forever, daemon=True).start()
            import importlib.util
            spec = importlib.util.spec_from_file_location("kb10", IMPL / "window" / "kimi_board.py")
            window = importlib.util.module_from_spec(spec); spec.loader.exec_module(window)
            win = ThreadingHTTPServer(("127.0.0.1", 0),
                                      window.make_handler(window.WindowState(
                                          f"http://127.0.0.1:{backend.server_address[1]}",
                                          "", "", 8, contract="2.2"), False))
            win.daemon_threads = True
            threading.Thread(target=win.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as play:
                    browser = play.chromium.launch(executable_path=edge, headless=True)
                    page = browser.new_page()
                    page.goto(f"http://127.0.0.1:{win.server_address[1]}/", wait_until="load")
                    page.wait_for_timeout(500)
                    body = page.locator("body").inner_text()
                    self.assertIn("已暂停派工", body)
                    self.assertIn("dsh", body.lower())
                    self.assertIn("请到原窗口查看", body)
                    self.assertEqual(page.locator(".agent-card").count(), 3)
                    # window/backend restart keeps the same persisted snapshot/banner
                    page.reload(wait_until="load")
                    self.assertIn("已暂停派工", page.locator("body").inner_text())
                    state["down"] = True
                    page.wait_for_function("() => (document.querySelector('#window-health')?.textContent || '').includes('离线')",
                                           timeout=5000)
                    self.assertIn("已暂停派工", page.locator("body").inner_text())
                    self.assertEqual(page.locator(".agent-card").count(), 3)
                    state["down"] = False
                    page.wait_for_function("() => (document.querySelector('#window-health')?.textContent || '').includes('在线')",
                                           timeout=5000)
                    self.assertIn("已暂停派工", page.locator("body").inner_text())
                    browser.close()
            finally:
                win.shutdown(); win.server_close(); backend.shutdown(); backend.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
