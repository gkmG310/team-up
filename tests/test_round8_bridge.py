"""R8 HostBridge 归属/丢响应回归（仿真宿主，真实投递开关仅在测试内打开）。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
from trisession.adapters import HostBridgeAdapter  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class BridgeOwnershipTest(unittest.TestCase):
    def _start(self, tmp: Path, role: str, *, drop_once: bool = False):
        config = tmp / "config"; config.mkdir()
        state = tmp / f"{role}.json"; port = free_port(); token = f"{role}-token"
        args = [sys.executable, str(IMPL / "bridges" / "host_bridge_sim.py"),
                "--role", role, "--host", f"{role}-desktop", "--session-id", f"{role}-session",
                "--account", "acct-1", "--workspace", "ws-1", "--port", str(port),
                "--state-file", str(state), "--token", token]
        if drop_once:
            args.append("--drop-response-once")
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8")
        line = proc.stdout.readline() if proc.stdout else ""
        if "ok" not in line:
            proc.terminate(); self.fail(f"bridge did not start: {line}")
        manifest = {"host": f"{role}-desktop", "account": "acct-1", "workspace": "ws-1",
                    "session_id": f"{role}-session", "base_url": f"http://127.0.0.1:{port}",
                    "token_file": str(config / f"{role}.token"),
                    "capabilities": ["deliver", "readback", "stop"]}
        (config / f"{role}.bridge.json").write_text(json.dumps(manifest), encoding="utf-8")
        (config / f"{role}.token").write_text(token, encoding="utf-8")
        adapter = HostBridgeAdapter(role, config)
        binding = {"verified": "1", "host": f"{role}-desktop", "session_id": f"{role}-session",
                   "account": "acct-1", "workspace": "ws-1"}
        return proc, state, adapter, binding

    def _stop(self, proc):
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    def _deliveries(self, path: Path) -> int:
        try:
            return len(json.loads(path.read_text(encoding="utf-8")).get("deliveries", {}))
        except (OSError, ValueError):
            return 0

    def test_four_ownership_negatives_and_lost_response(self):
        old = os.environ.get("TRISESSION_ALLOW_REAL_DELIVERY")
        os.environ["TRISESSION_ALLOW_REAL_DELIVERY"] = "1"
        try:
            for role in ("dsh", "kimi"):
                with tempfile.TemporaryDirectory() as raw:
                    proc, state, adapter, binding = self._start(Path(raw), role)
                    try:
                        self.assertEqual(adapter.probe(binding), [])
                        base = {"task_id": "T1", "role": role, "attempt_no": 1,
                                "dispatch_id": "T1/a1", "delivery_id": f"T1/{role}/a1",
                                "kind": "dispatch", "host": binding["host"],
                                "session_id": binding["session_id"], "account": "acct-1",
                                "workspace": "ws-1"}
                        for key, value in (("host", "wrong-host"), ("account", "wrong-acct"),
                                           ("workspace", "wrong-ws"),
                                           ("session_id", "wrong-session")):
                            envelope = dict(base, delivery_id=f"T1/{role}/{key}", **{key: value})
                            result = adapter.deliver(envelope)
                            self.assertNotEqual(result.get("state"), "delivered", (role, key, result))
                            self.assertEqual(self._deliveries(state), 0, (role, key))
                        good = adapter.deliver(base)
                        self.assertEqual(good.get("state"), "delivered", good)
                        self.assertEqual(self._deliveries(state), 1)
                        again = adapter.deliver(base)
                        self.assertEqual(again.get("state"), "delivered", again)
                        self.assertEqual(self._deliveries(state), 1)
                    finally:
                        self._stop(proc)
                with tempfile.TemporaryDirectory() as raw:
                    proc, state, adapter, binding = self._start(Path(raw), role, drop_once=True)
                    try:
                        envelope = {"task_id": "T2", "role": role, "attempt_no": 1,
                                    "dispatch_id": "T2/a1", "delivery_id": f"T2/{role}/a1",
                                    "kind": "dispatch", "host": binding["host"],
                                    "session_id": binding["session_id"], "account": "acct-1",
                                    "workspace": "ws-1"}
                        first = adapter.deliver(envelope)
                        self.assertEqual(first.get("state"), "unknown", first)
                        readback = adapter.verify(envelope)
                        self.assertEqual(readback.get("state"), "delivered", readback)
                        retry = adapter.deliver(envelope)
                        self.assertIn(retry.get("state"), ("delivered", "unknown"), retry)
                        self.assertEqual(self._deliveries(state), 1)
                    finally:
                        self._stop(proc)
        finally:
            if old is None:
                os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
            else:
                os.environ["TRISESSION_ALLOW_REAL_DELIVERY"] = old




class KimiBridgeWireTest(unittest.TestCase):
    """Kimi 桥线协议：显式合成开关 + 无真实投递开关，原生身份/停写证据完整。"""

    def test_kimi_bridge_deliver_readback_stop_against_fake_kimi(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit
        root = Path(tempfile.mkdtemp())
        bridge_token = "bridge-token"; kimi_token = "kimi-token"
        bridge_file = root / "bridge.token"; bridge_file.write_text(bridge_token, encoding="utf-8")
        kimi_file = root / "kimi.token"; kimi_file.write_text(kimi_token, encoding="utf-8")
        state = {"busy": True, "aborted": False}
        session_id = "kimi-session-fixed"
        native_prompt_id = "p-wire-native-1"
        stopped_at = "2026-11-20T00:00:00.000+00:00"

        class FakeKimi(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args): return
            def _send(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def _session_data(self):
                busy = state["busy"]
                subtasks = ([{"id": "s1", "state": "stopped", "stoppedAt": stopped_at},
                             {"id": "s2", "state": "stopped", "stoppedAt": stopped_at}]
                            if not busy else
                            [{"id": "s1", "state": "running"},
                             {"id": "s2", "state": "running"}])
                return {"id": session_id, "title": "你是谁", "busy": busy,
                        "main_turn_active": busy, "queue": [], "attempt": 1,
                        "expectedSubtaskIds": ["s1", "s2"],
                        "subtasks": subtasks,
                        "pendingWrites": 0 if not busy else 1,
                        "workspace_id": "ws-1", "account": "acct-1"}
            def do_GET(self):
                path = urlsplit(self.path).path
                if path == f"/api/v1/sessions/{session_id}":
                    self._send(200, {"code": 0, "data": self._session_data()}); return
                if path == f"/api/v1/sessions/{session_id}/messages/m1":
                    self._send(200, {"code": 0, "data": {"id": "m1",
                                                        "session_id": session_id,
                                                        "prompt_ids": [native_prompt_id]}}); return
                if path == f"/api/v1/sessions/{session_id}/prompts":
                    self._send(200, {"code": 0, "data": {"active": [], "queued": []}}); return
                self._send(404, {"code": 40401})
            def do_POST(self):
                path = urlsplit(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if path == f"/api/v1/sessions/{session_id}/prompts":
                    self._send(200, {"code": 0, "data": {"prompt_id": native_prompt_id,
                                                        "user_message_id": "m1",
                                                        "status": "running"}}); return
                if path.startswith(f"/api/v1/sessions/{session_id}/prompts/") and path.endswith(":abort"):
                    state["busy"] = False; state["aborted"] = True
                    self._send(200, {"code": 0, "data": {"aborted": True}}); return
                self._send(404, {"code": 40401})
        fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeKimi); fake.daemon_threads = True
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        port = free_port()
        config = {"host": "kimi-desktop", "account": "acct-1", "workspace": "ws-1",
                  "session_id": session_id, "host_version": "1.3.7", "server_version": "2.6.2",
                  "kimi_base_url": f"http://127.0.0.1:{fake.server_address[1]}",
                  "bridge_token_file": str(bridge_file), "kimi_token_file": str(kimi_file),
                  "state_file": str(root / "state.json"), "port": port,
                  # 显式合成 transport；binding_mode=off 只允许这种显式合成路径。
                  "binding_mode": "off", "synthetic_transport": True,
                  "authorization": {"source": "wire test", "operations": ["deliver"]}}
        config_path = root / "config.json"; config_path.write_text(json.dumps(config), encoding="utf-8")
        env = dict(os.environ)
        env.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)  # 真实开关不设置
        env["TRISESSION_ALLOW_SYNTHETIC_TRANSPORT"] = "1"
        env["PYTHONPATH"] = str(IMPL / "src")
        proc = subprocess.Popen([sys.executable, str(IMPL / "bridges" / "kimi_host_bridge.py"),
                                 "--config", str(config_path)], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        try:
            import urllib.request
            base = f"http://127.0.0.1:{port}"
            health = {}
            for _ in range(60):
                try:
                    request = urllib.request.Request(base + "/health",
                                                     headers={"Authorization": f"Bearer {bridge_token}"})
                    response = urllib.request.urlopen(request, timeout=1)
                    if response.status == 200:
                        health = json.loads(response.read())
                        break
                except Exception:
                    time.sleep(0.1)
            self.assertEqual(health.get("capability"), "SYNTHETIC", health)
            self.assertEqual(health.get("account"), "acct-1", health)
            envelope = {"task_id": "T-K", "role": "kimi", "attempt_no": 1,
                        "dispatch_id": "T-K/a1", "delivery_id": "T-K/kimi/a1", "kind": "dispatch",
                        "host": "kimi-desktop", "session_id": session_id, "account": "acct-1",
                        "workspace": "ws-1", "task_title": "桥接正例"}
            request = urllib.request.Request(base + "/deliver", method="POST",
                                             data=json.dumps(envelope).encode(),
                                             headers={"Authorization": f"Bearer {bridge_token}",
                                                      "Content-Type": "application/json"})
            delivered = json.loads(urllib.request.urlopen(request, timeout=5).read())
            self.assertEqual(delivered["state"], "delivered", delivered)
            self.assertEqual(delivered["native_prompt_id"], native_prompt_id)
            request = urllib.request.Request(base + "/receipt/T-K/kimi/a1",
                                             headers={"Authorization": f"Bearer {bridge_token}"})
            receipt = json.loads(urllib.request.urlopen(request, timeout=5).read())
            self.assertEqual(receipt["state"], "delivered", receipt)
            self.assertEqual(receipt["native_prompt_id"], native_prompt_id)
            request = urllib.request.Request(base + "/stop", method="POST",
                                             data=json.dumps({"task_id": "T-K", "attempt_no": 1,
                                                       "dispatch_id": "T-K/a1"}).encode(),
                                             headers={"Authorization": f"Bearer {bridge_token}",
                                                      "Content-Type": "application/json"})
            stopped = json.loads(urllib.request.urlopen(request, timeout=10).read())
            self.assertEqual(stopped["state"], "confirmed", stopped)
            self.assertTrue(stopped["evidence"]["readbackLaterThanLastSubtaskStop"])
            last_round = stopped["evidence"]["lastRound"]
            self.assertEqual(last_round["evidence"]["childIds"], ["s1", "s2"])
            self.assertEqual(last_round["evidence"]["queueLength"], 0)
            self.assertEqual(last_round["evidence"]["pendingWrites"], 0)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            fake.shutdown(); fake.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
