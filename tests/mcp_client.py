"""Minimal stdio MCP client for the synthetic acceptance harness."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


class McpError(RuntimeError):
    pass


class McpClient:
    def __init__(self, candidate: Path, work: Path, endpoint: str, observer: Path,
                 run_id: str, timeout: float = 20.0):
        self.candidate = Path(candidate)
        self.work = Path(work)
        self.endpoint = endpoint
        self.timeout = timeout
        base = Path(observer)
        self.observer = base.with_name(f"{endpoint}__{base.name}")
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(self.candidate / "src"),
            "TRISESSION_OBSERVER_LOG": str(self.observer),
            "TRISESSION_RUN_ID": run_id,
            "TRISESSION_MCP_MANIFEST": str(self.candidate / "mcp" / "tools.json"),
            "PYTHONIOENCODING": "utf-8",
        })
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "trisession.mcp_server", "--transport", "stdio",
             "--endpoint", endpoint, "--state-dir", str(self.work / "state"),
             "--config-dir", str(self.work / "config"), "--source", "synthetic"],
            cwd=str(self.candidate), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self._next_id = 1
        init = self.rpc("initialize", {"protocolVersion": "2025-11-25"})
        self.protocol = init["result"]["protocolVersion"]
        self.tools = [tool["name"] for tool in
                      self.rpc("tools/list", {})["result"]["tools"]]

    def rpc(self, method: str, params: dict[str, Any] | None = None,
            timeout: float | None = None) -> dict[str, Any]:
        if self.proc.poll() is not None:
            raise McpError(f"mcp[{self.endpoint}] exited: {self.proc.stderr.read()[-500:]}")
        request_id = self._next_id
        self._next_id += 1
        request = {"jsonrpc": "2.0", "id": request_id, "method": method,
                   "params": params or {}}
        try:
            self.proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
        except (BrokenPipeError, OSError) as exc:
            raise McpError(f"mcp[{self.endpoint}] pipe failed: {exc}") from exc
        if not line:
            raise McpError(f"mcp[{self.endpoint}] closed: {self.proc.stderr.read()[-500:]}")
        response = json.loads(line)
        if "error" in response:
            raise McpError(f"mcp[{self.endpoint}] rpc error: {response['error']}")
        return response

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = self.rpc("tools/call", {"name": name, "arguments": arguments})
        result = response.get("result") or {}
        if result.get("isError"):
            text = (result.get("content") or [{}])[0].get("text", "")
            return {"ok": False, "error": text, "meta": result.get("_meta") or {},
                    "raw": result}
        return result.get("structuredContent") or result

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.stdin.close()
                self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        finally:
            try:
                self.proc.stdout.close()
                self.proc.stderr.close()
            except Exception:
                pass


def start_if_possible(candidate: Path, work: Path, endpoint: str, observer: Path,
                      run_id: str) -> tuple[McpClient | None, dict[str, Any]]:
    """Return (client, startup-diagnostic); a missing endpoint is a startup rejection."""
    try:
        client = McpClient(candidate, work, endpoint, observer, run_id)
        return client, {"ok": True, "tools": client.tools}
    except Exception as exc:
        return None, {"ok": False, "error": str(exc)}
