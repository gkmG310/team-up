"""并发回归：多个 CLI 进程同时派发同一分支，只能投递一次。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
ENV = dict(os.environ, PYTHONPATH=str(IMPL / "src"), PYTHONIOENCODING="utf-8",
           TRISESSION_ADAPTER_MODE="synthetic")


def cli(state: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run([sys.executable, "-m", "trisession.cli", "--state-dir", str(state),
                           "--mode", "synthetic", *args], capture_output=True, text=True,
                          encoding="utf-8", env=ENV, cwd=str(IMPL))
    return proc.returncode, proc.stdout, proc.stderr


class ConcurrencyTest(unittest.TestCase):
    def test_concurrent_dispatch_delivers_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for role, host, sid in (("codex", "codex-desktop", "c1"),
                                    ("dsh", "dsh-desktop", "s1"),
                                    ("kimi", "kimi-desktop", "k1")):
                evidence = state / f"{role}.ev.json"
                evidence.write_text(json.dumps({
                    "method": "concurrency-fixture",
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                    "host_version": "fixture", "host": host, "session_id": sid, "verified": True,
                }), encoding="utf-8")
                code, out, err = cli(state, "bind", "--role", role, "--host", host,
                                     "--session-id", sid, "--evidence", str(evidence), "--verified",
                                     "--account", "fixture", "--workspace", "pilot",
                                     "--host-version", "fixture")
                self.assertEqual(code, 0, f"{role} bind 失败：{out}{err}")
            code, out, _ = cli(state, "task", "create", "--title", "并发派发")
            self.assertEqual(code, 0)
            task = json.loads(out)["task"]["task_id"]
            procs = [subprocess.Popen(
                [sys.executable, "-m", "trisession.cli", "--state-dir", str(state),
                 "--mode", "synthetic", "dispatch", "--task", task, "--roles", "dsh"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                env=ENV, cwd=str(IMPL)) for _ in range(4)]
            outcomes = []
            for proc in procs:
                stdout, _ = proc.communicate()
                payload = json.loads(stdout) if stdout.strip() else {}
                outcomes.append((proc.returncode, payload.get("outcomes", [])))
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass
            successes = [item for item in outcomes if item[0] == 0]
            self.assertEqual(len(successes), 1, f"并发派发应只有一个成功：{outcomes}")
            failed = [item for item in outcomes if item[0] != 0]
            self.assertTrue(all("already_dispatched" in json.dumps(item[1], ensure_ascii=False)
                                for item in failed), outcomes)
            session = json.loads((state / "synthetic" / "synthetic" / "dsh.json")
                                 .read_text(encoding="utf-8"))
            self.assertEqual(len(session["delivered"]), 1, f"重复投递：{session['delivered']}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
