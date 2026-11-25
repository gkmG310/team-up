"""原桌面桥接仿真器（v1 协议，仅回环）。

用于在没有真实 DSH/Kimi 宿主接入时，验证 HostBridgeAdapter 的线协议：
定向投递、该消息自己的送达回执、读回、停写确认。它不是合成捷径——
适配器走的是与真实桥完全相同的 HTTP + 回执校验路径。

启动：
  python bridges/host_bridge_sim.py --role dsh --host dsh-desktop \
      --session-id S --account A --workspace W --port 39001 \
      --state-file state/bridge-dsh.json --token secret
"""
from __future__ import annotations

import argparse
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LATEST: dict[str, dict] = {}
LOCK = threading.Lock()


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Bridge:
    def __init__(self, role: str, host: str, session_id: str, account: str,
                 workspace: str, state_file: Path, token: str):
        self.role = role
        self.host = host
        self.session_id = session_id
        self.account = account
        self.workspace = workspace
        self.state_file = Path(state_file)
        self.token = token
        self.state = {"deliveries": {}, "stopped": [], "sessions": {}}
        if self.state_file.exists():
            try:
                self.state = json.loads(self.state_file.read_text(encoding="utf-8"))
            except ValueError:
                pass

    def save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(self.state, ensure_ascii=False, indent=2),
                                   encoding="utf-8")

    def receipt(self, delivery_id: str) -> dict:
        entry = self.state["deliveries"].get(delivery_id)
        if not entry:
            return {"state": "not_delivered", "delivery_id": delivery_id}
        return {"state": "delivered", "delivery_id": delivery_id,
                "receipt": {"receipt_id": entry["receipt_id"], "delivery_id": delivery_id,
                            "host": self.host, "session_id": self.session_id,
                            "observed_at": entry["observed_at"],
                            "evidence": {"bridge": "sim", "kind": entry.get("kind", "")}}}

    def deliver(self, envelope: dict) -> dict:
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        if not delivery_id:
            return {"state": "blocked", "detail": "缺少 delivery_id"}
        if envelope.get("session_id") and str(envelope["session_id"]) != self.session_id:
            return {"state": "blocked", "detail": "错会话：桥接拒绝投递"}
        if envelope.get("host") and str(envelope["host"]) != self.host:
            return {"state": "blocked", "detail": "错宿主：桥接拒绝投递"}
        if envelope.get("account") and str(envelope["account"]) != self.account:
            return {"state": "blocked", "detail": "错账户：桥接拒绝投递"}
        if envelope.get("workspace") and str(envelope["workspace"]) != self.workspace:
            return {"state": "blocked", "detail": "错工作区：桥接拒绝投递"}
        if delivery_id in self.state["deliveries"]:
            return self.receipt(delivery_id)
        entry = {"receipt_id": f"BR-{uuid.uuid4().hex[:16]}", "observed_at": _now(),
                 "kind": envelope.get("kind", ""),
                 "msg_id": envelope.get("msg_id", ""), "attempt_no": envelope.get("attempt_no")}
        self.state["deliveries"][delivery_id] = entry
        self.save()
        return {"state": "delivered", "delivery_id": delivery_id,
                "detail": "桥接已写入原会话投递箱",
                "receipt": self.receipt(delivery_id)["receipt"]}

    def stop(self, task_id: str, attempt_no: int) -> dict:
        key = f"{task_id}/a{attempt_no}"
        if attempt_no in (None, ""):
            return {"state": "unconfirmed", "detail": "缺少尝试号"}
        self.state["stopped"].append(key)
        self.save()
        return {"state": "confirmed", "detail": f"桥接确认停写：{key}"}


class Handler(BaseHTTPRequestHandler):
    bridge: Bridge = None  # type: ignore[assignment]
    drop_response_once = False

    def _auth(self) -> bool:
        if not self.bridge.token:
            return True
        header = self.headers.get("Authorization", "")
        return header == f"Bearer {self.bridge.token}"

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if not self._auth():
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/health":
            self._send(200, {"ok": True, "host": self.bridge.host,
                             "session_id": self.bridge.session_id,
                             "account": self.bridge.account,
                             "workspace": self.bridge.workspace,
                             "capabilities": ["deliver", "readback", "stop"]})
            return
        if self.path.startswith("/receipt/"):
            self._send(200, self.bridge.receipt(self.path.split("/receipt/", 1)[1]))
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._auth():
            self._send(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send(400, {"error": "bad_json"})
            return
        if self.path == "/deliver":
            result = self.bridge.deliver(payload)
            if self.drop_response_once:
                type(self).drop_response_once = False
                self.close_connection = True
                return
            self._send(200, result)
            return
        if self.path == "/stop":
            self._send(200, self.bridge.stop(str(payload.get("task_id") or ""),
                                             int(payload.get("attempt_no") or 0)))
            return
        self._send(404, {"error": "not_found"})

    def log_message(self, fmt: str, *args) -> None:
        return


def serve(role: str, host: str, session_id: str, account: str, workspace: str,
          port: int, state_file: Path, token: str, drop_response_once: bool = False) -> None:
    bridge = Bridge(role, host, session_id, account, workspace, state_file, token)
    handler = type("BoundBridge", (Handler,), {"bridge": bridge,
                                                     "drop_response_once": drop_response_once})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    print(json.dumps({"ok": True, "role": role, "port": port,
                      "session_id": session_id}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--account", default="")
    parser.add_argument("--workspace", default="")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--token", default="")
    parser.add_argument("--drop-response-once", action="store_true")
    args = parser.parse_args()
    serve(args.role, args.host, args.session_id, args.account, args.workspace,
          args.port, Path(args.state_file), args.token, args.drop_response_once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
