"""窗口冻结设计、只读渲染与降级行为。"""
from __future__ import annotations

import importlib.util
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("board_window", IMPL / "window" / "board_window.py")
window = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(window)


def sample_snapshot(agents: int = 3, synthetic: bool = True) -> dict:
    names = ["codex", "dsh", "kimi", "extra"][:agents]
    return {
        "contractVersion": "2.1.0", "contractStatus": "frozen-for-codex-review",
        "synthetic": synthetic, "scenarioId": "T-DEMO", "snapshotAt": "2026-11-20T14:00:00+08:00",
        "source": {"kind": "synthetic" if synthetic else "native-bridge",
                   "snapshotId": "SN-T",
                   "connectedToNativeSessions": not synthetic},
        "task": {"id": "T-DEMO", "title": "演示"},
        "agents": [{"id": name, "name": name, "shortName": name[:1].upper(),
                    "harness": name, "sessionTitle": f"{name}-session",
                    "role": "合成", "activity": {"state": "executing"},
                    "assignment": {"id": f"T-DEMO/{name}", "currentAttemptId": "a1",
                                   "title": "分支", "summary": "", "next": None},
                    "receipts": [], "acceptances": [], "subagents": []}
                   for name in names],
        "userActions": [], "messages": [], "exceptions": [],
    }


class FrozenDesignTest(unittest.TestCase):
    def test_frozen_manifest_matches_assets(self) -> None:
        self.assertEqual(window.verify_frozen(), [])
        manifest = window.frozen_manifest()
        self.assertEqual(manifest["contractVersion"], "2.1.0")
        self.assertIn("index.html", manifest["files"])

    def test_demo_page_is_marked_synthetic_and_uses_external_script(self) -> None:
        html = window.page_html(sample_snapshot(), offline=False, last_ok="",
                                refresh_seconds=0, demo=True)
        self.assertIn("合成 Demo", html)
        self.assertIn('src="snapshot.js"', html)
        self.assertNotIn("SANYUAN_SAMPLE=", html)  # CSP 不允许内联脚本
        self.assertNotIn("location.reload", html)
        self.assertIn('src="labels.js"', html)

    def test_live_page_marks_real_source_and_offline(self) -> None:
        html = window.page_html(sample_snapshot(synthetic=False), offline=True,
                                last_ok="12:00:00", refresh_seconds=5, demo=False)
        self.assertIn("真实只读", html)
        self.assertIn("离线", html)
        self.assertIn('http-equiv="refresh"', html)
        self.assertNotIn("TRISESSION_BOARD_TOKEN", html)

    def test_four_participant_snapshot_passes_through(self) -> None:
        snapshot = sample_snapshot(agents=4)
        payload = json.dumps(snapshot, ensure_ascii=False)
        self.assertIn('"extra"', payload)
        self.assertEqual(len(snapshot["agents"]), 4)


class WindowServerTest(unittest.TestCase):
    def _start(self, demo: bool, snapshot: dict | None = None):
        state = window.WindowState("http://127.0.0.1:1", "", "", 8)
        if snapshot is not None:
            state.cache = snapshot
            state.offline = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, demo))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def test_demo_serves_page_script_and_assets(self) -> None:
        server, base = self._start(demo=True)
        try:
            html = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
            self.assertIn("合成 Demo", html)
            js = urllib.request.urlopen(base + "/snapshot.js", timeout=5).read().decode("utf-8")
            self.assertIn("SANYUAN_SAMPLE", js)
            self.assertIn("synthetic", js)
            self.assertEqual(urllib.request.urlopen(base + "/app.js", timeout=5).status, 200)
            self.assertEqual(urllib.request.urlopen(base + "/labels.js", timeout=5).status, 200)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/nope", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_live_degrades_when_board_unreachable(self) -> None:
        server, base = self._start(demo=False)
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/", timeout=5)
            self.assertEqual(ctx.exception.code, 503)
            js = urllib.request.urlopen(base + "/snapshot.js", timeout=5).read().decode("utf-8")
            self.assertIn("board-unavailable", js)
        finally:
            server.shutdown()
            server.server_close()

    def test_live_serves_cached_four_participant_snapshot(self) -> None:
        server, base = self._start(demo=False, snapshot=sample_snapshot(agents=4))
        try:
            js = urllib.request.urlopen(base + "/snapshot.js", timeout=5).read().decode("utf-8")
            self.assertIn('"extra"', js)
            self.assertEqual(len(window.verify_frozen()), 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_window_state_recovers_after_disconnect(self) -> None:
        state = window.WindowState("http://127.0.0.1:1", "", "", 8)
        calls = {"count": 0}
        original = window.fetch_snapshot

        def flaky(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("board down")
            return sample_snapshot()

        window.fetch_snapshot = flaky  # type: ignore[assignment]
        try:
            first = state.snapshot()
            second = state.snapshot()
        finally:
            window.fetch_snapshot = original
        self.assertIsNone(first[0])
        self.assertTrue(first[1])
        self.assertEqual(second[0]["scenarioId"], "T-DEMO")
        self.assertFalse(second[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)

