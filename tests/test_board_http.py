"""看板 HTTP 端到端：只读、token、错误码、最小字段。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
ENV = dict(os.environ, PYTHONPATH=str(IMPL / "src"), PYTHONIOENCODING="utf-8",
           TRISESSION_ADAPTER_MODE="synthetic")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def cli(state: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run([sys.executable, "-m", "trisession.cli", "--state-dir", str(state),
                           "--mode", "synthetic", *args], capture_output=True, text=True,
                          encoding="utf-8", env=ENV, cwd=str(IMPL))
    return proc.returncode, proc.stdout, proc.stderr


def get(url: str, token: str = "") -> tuple[int, dict]:
    request = urllib.request.Request(url)
    if token:
        request.add_header("X-Board-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class BoardHttpTest(unittest.TestCase):
    def test_board_http_is_read_only_and_tokenised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            code, out, err = cli(state, "init")
            self.assertEqual(code, 0, out + err)
            code, out, _ = cli(state, "task", "create", "--title", "看板")
            self.assertEqual(code, 0)
            task = json.loads(out)["task"]["task_id"]
            port = free_port()
            proc = subprocess.Popen(
                [sys.executable, "-m", "trisession.cli", "--state-dir", str(state),
                 "--mode", "synthetic", "board-serve", "--port", str(port), "--token", "secret"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                env=ENV, cwd=str(IMPL))
            try:
                line = proc.stdout.readline()
                info = json.loads(line)
                self.assertEqual(info["header"], "X-Board-Token")
                base = f"http://127.0.0.1:{port}"
                code_no_token, _ = get(f"{base}/api/board/snapshot?task={task}")
                self.assertEqual(code_no_token, 401)
                code_ok, payload = get(f"{base}/api/board/snapshot?task={task}", "secret")
                self.assertEqual(code_ok, 200)
                self.assertTrue(payload["snapshot"]["task"]["id"].startswith("TASK-"))
                self.assertNotIn(task, payload["snapshot"]["task"]["id"])
                self.assertNotIn("\"body\"", json.dumps(payload["snapshot"]["messages"]))
                code_404, _ = get(f"{base}/api/nope", "secret")
                self.assertEqual(code_404, 404)
                code_400, _ = get(f"{base}/api/events?since=abc", "secret")
                self.assertEqual(code_400, 400)
                post = urllib.request.Request(f"{base}/api/board", method="POST", data=b"{}")
                try:
                    urllib.request.urlopen(post, timeout=5)
                    self.fail("POST 不应成功")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 405)
            finally:
                proc.terminate()
                proc.wait(timeout=10)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
