"""第八轮：宿主桥接入口、Kimi R2 窗口适配与 Windows 候选回归。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402
from trisession.kimi_contract import to_kimi_2_2  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402


def make_service(root: Path) -> Service:
    s = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
    s.bind(role="codex", host="codex-desktop", session_id="c1", account="a", workspace="w",
           host_version="v", transport="self", harness="codex", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        from datetime import datetime, timezone
        evidence = {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                    "host_version": "v", "host": host, "session_id": sid, "verified": True}
        s.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
               host_version="v", transport="synthetic", harness=role,
               evidence=evidence, verified=True, actor="codex")
    return s


class KimiContractTest(unittest.TestCase):
    def test_dsh_snapshot_converts_to_r2_shape(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service = make_service(Path(raw) / "state")
            task = service.create_task(title="窗口联调")["task"]["task_id"]
            service.dispatch(task_id=task)
            converted = to_kimi_2_2(build_snapshot(service, task))
            self.assertEqual(converted["contractVersion"], "2.2.0")
            self.assertEqual(converted["contractStatus"], "candidate-awaiting-dsh-confirmation")
            self.assertTrue(converted["synthetic"])
            self.assertFalse(converted["source"]["connectedToNativeSessions"])
            self.assertIsNot(converted["source"]["origin"], "trisession-state")
            self.assertEqual({a["id"] for a in converted["agents"]}, {"codex", "dsh", "kimi"})
            for agent in converted["agents"]:
                self.assertTrue(agent["hostRef"].startswith(("HOST-", "REF-")))
                self.assertTrue(agent["sessionRef"])
                self.assertTrue(agent["assignment"]["currentAttemptId"])
                for receipt in agent["receipts"]:
                    self.assertEqual(receipt["branchBinding"]["agentId"], agent["id"])
                    self.assertEqual(receipt["branchBinding"]["attemptId"],
                                     agent["assignment"]["currentAttemptId"])

    def test_kimi_vendor_frozen_matches(self) -> None:
        vendor = IMPL / "window" / "kimi_vendor"
        frozen = json.loads((vendor / "FROZEN.json").read_text(encoding="utf-8"))
        for name, expected in frozen["files"].items():
            actual = hashlib.sha256((vendor / name).read_bytes()).hexdigest().upper()
            self.assertEqual(actual, expected, name)


class KimiWindowTest(unittest.TestCase):
    def test_demo_window_renders_three_agents(self) -> None:
        spec = importlib.util.spec_from_file_location("kimi_board", IMPL / "window" / "kimi_board.py")
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), module.make_handler(None, True))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        edge = next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)
        if not edge:
            server.shutdown(); self.skipTest("Edge unavailable")
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            proc = subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-first-run",
                                   "--virtual-time-budget=3500", "--dump-dom", url],
                                  capture_output=True, text=True, encoding="utf-8", timeout=60)
            dom = proc.stdout
            self.assertNotIn("只读快照缺失或契约不兼容", dom)
            self.assertIn("agent-card", dom)
            self.assertGreaterEqual(dom.count("agent-card"), 3)
            for name in ("Codex", "DSH", "Kimi"):
                self.assertIn(name, dom)
        finally:
            server.shutdown(); server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
