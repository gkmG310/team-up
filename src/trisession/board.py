"""只读看板数据接口。

- 所有读取路由走同一个安全投影（snapshot.build_snapshot）：不返回原始会话 ID、
  消息正文、回执/工件原始内容或完整哈希。
- 数据库以只读方式打开；库不存在时返回 503，且不创建目录或库。
- 仅 GET/HEAD；默认回环 + token；token 只在受控进程内使用（窗口代理自行注入标头）。
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .adapters import build_registry
from datetime import datetime, timedelta, timezone
from .core import TERMINAL_TASK_STATES, DomainError, Service, SOURCES, parse_timestamp
from .kimi_contract import to_kimi_2_2
from .snapshot import _public_ref, build_snapshot

_KNOWN_PUBLIC_ROLES = frozenset({
    "codex", "antigravity", "opencode", "dsh", "kimicode", "kimiwork", "zcode", "kimi",
})


def _safe_public_role(role: Any) -> str:
    text = str(role or "").strip().lower()
    if text in _KNOWN_PUBLIC_ROLES:
        return text
    return _public_ref("REF", text or "unknown")


def _safe_public_task_id(tid: Any) -> str:
    import re
    text = str(tid or "").strip()
    if re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", text):
        return text
    return _public_ref("TASK", text or "unknown")


class _BoardServer(ThreadingHTTPServer):
    """Windows 上排他占用端口，第二实例必须明确失败而非静默共享。"""

    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self) -> None:  # noqa: D401
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _build_needs_you(service: Service, task_id: str | None, source: str) -> dict[str, Any]:
    """聚合需要用户或主控立即介入的事项（严格字段白名单脱敏投影，不透出原始宿主错误文本）。"""
    items: list[dict[str, Any]] = []
    tasks = [service.task(task_id)] if task_id else list(service.store.rows("tasks"))
    active_tasks = [t for t in tasks if t and t.get("status") not in TERMINAL_TASK_STATES]
    for task in active_tasks:
        tid = task["task_id"]
        pub_tid = _safe_public_task_id(tid)
        # 1. 计划未确认（P3 双闸门）
        if not service._plan_confirmed(tid):
            items.append({
                "kind": "plan_unconfirmed",
                "reasonCategory": "plan_unconfirmed",
                "severity": "high",
                "taskId": pub_tid,
                "role": _safe_public_role(service.control_role),
                "summary": "任务计划尚未确认，派工与领单已阻断",
                "action": "confirm_plan",
            })
        branches = service.store.rows("branches", task_id=tid)
        non_controller = [b for b in branches if b["role"] != service.control_role]
        all_ready_for_accept = bool(non_controller)
        for branch in branches:
            role = branch["role"]
            pub_role = _safe_public_role(role)
            pause_reason = service.branch_pause_reason(branch)
            if pause_reason:
                items.append({
                    "kind": "paused",
                    "reasonCategory": "write_lock_unconfirmed",
                    "severity": "critical",
                    "taskId": pub_tid,
                    "role": pub_role,
                    "summary": "分支已暂停等待停写核对（详情见受控证据）",
                    "action": "verify_and_resume",
                })
            binding = service.binding(branch.get("session_key") or role) or {}
            now_utc = datetime.now(timezone.utc)
            b_expired = False
            if binding:
                valid_until = parse_timestamp(str(binding.get("valid_until") or ""))
                if valid_until is not None and now_utc > valid_until:
                    b_expired = True
                if binding.get("transport") != "self":
                    verified_at = parse_timestamp(str(binding.get("verified_at") or ""))
                    if verified_at is None or (now_utc - verified_at) > timedelta(hours=24):
                        b_expired = True
            if (not binding or str(binding.get("verified") or "") != "1"
                    or str(binding.get("revoked_at") or "").strip() or b_expired):
                items.append({
                    "kind": "binding_unverified",
                    "reasonCategory": "binding_issue",
                    "severity": "high",
                    "taskId": pub_tid,
                    "role": pub_role,
                    "summary": "会话绑定缺失、未核验、已撤销或已过期",
                    "action": "verify_binding",
                })
            if branch.get("status") in ("blocked", "rework", "failed") and branch.get("blocker"):
                items.append({
                    "kind": "blocked",
                    "reasonCategory": "branch_blocked",
                    "severity": "medium",
                    "taskId": pub_tid,
                    "role": pub_role,
                    "summary": "分支存在阻塞或待返工项（原始错误留在受控证据）",
                    "action": "inspect_branch",
                })
            if role != service.control_role and branch.get("status") not in ("handed_back", "reviewed"):
                all_ready_for_accept = False
        if all_ready_for_accept and task.get("acceptance_state") != "accepted":
            items.append({
                "kind": "awaiting_codex_acceptance",
                "reasonCategory": "awaiting_acceptance",
                "severity": "medium",
                "taskId": pub_tid,
                "role": "codex",
                "summary": "外部分支已交回，待 Codex 独立终验",
                "action": "accept_task",
            })
    return {
        "ok": True,
        "product": "Team up",
        "source": source,
        "controlRole": _safe_public_role(service.control_role),
        "finalAcceptor": "codex",
        "count": len(items),
        "items": items,
    }


class BoardApp:
    def __init__(self, root: Path, config_dir: Path, token: str = "",
                 mode: str = "synthetic", source: str = "synthetic"):
        self.root = Path(root)
        self.config_dir = Path(config_dir)
        self.token = token
        self.mode = mode
        self.source = source

    def db_path(self) -> Path:
        return self.root / self.source / "hub.sqlite3"

    def service(self) -> Service:
        return Service(self.root, build_registry(self.root / self.source, self.config_dir,
                                                 mode=self.mode),
                       create=False, source=self.source, read_only=True)

    def handle(self, method: str, raw_path: str,
               headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        if method not in ("GET", "HEAD"):
            return 405, {"ok": False, "error": "read-only board：只接受 GET/HEAD"}
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        if self.token:
            supplied = headers.get("x-board-token", "")
            if not hmac.compare_digest(supplied.encode("utf-8"), self.token.encode("utf-8")):
                return 401, {"ok": False, "error": "unauthorized"}
        if not self.db_path().exists():
            return 503, {"ok": False, "error": "state_not_initialized"}
        parsed = urlparse(raw_path)
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        path = parsed.path.rstrip("/") or "/"
        try:
            service = self.service()
            if path == "/healthz":
                return 200, {"ok": True}
            if path in ("/api/board/snapshot", "/api/board"):
                snapshot = build_snapshot(service, query.get("task") or None)
                if query.get("contract") != "2.1":
                    snapshot = to_kimi_2_2(snapshot)
                return 200, {"ok": True, "snapshot": snapshot, "source": self.source}
            if path.startswith("/api/task/"):
                task_id = path.split("/api/task/", 1)[1]
                snapshot = build_snapshot(service, task_id)
                if query.get("contract") != "2.1":
                    snapshot = to_kimi_2_2(snapshot)
                return 200, {"ok": True, "snapshot": snapshot, "source": self.source}
            if path == "/api/events":
                try:
                    since = int(query.get("since") or 0)
                except ValueError:
                    return 400, {"ok": False, "error": "bad_request"}
                # 游标只取本次实际返回的最大序号：并发写入时不会跳过未返回事件。
                store = service.store
                with store.connect() as conn:
                    rows = conn.execute(
                        "SELECT seq, ts, type, task_id, role FROM events WHERE seq>? ORDER BY seq",
                        (since,)).fetchall()
                if query.get("task"):
                    rows = [row for row in rows if row["task_id"] == query["task"]]
                cursor = int(rows[-1]["seq"]) if rows else since
                events = [{"seq": row["seq"], "ts": row["ts"], "type": row["type"],
                           "task_id": row["task_id"], "role": row["role"]} for row in rows]
                return 200, {"ok": True, "events": events, "cursor": cursor}
            if path == "/api/messages":
                task = query.get("task") or ""
                if not task:
                    return 400, {"ok": False, "error": "bad_request"}
                snapshot = build_snapshot(service, task)
                if query.get("contract") != "2.1":
                    snapshot = to_kimi_2_2(snapshot)
                return 200, {"ok": True, "messages": snapshot["messages"]}
            if path == "/api/needs-you":
                return 200, _build_needs_you(service, query.get("task") or None, self.source)
            return 404, {"ok": False, "error": "not_found"}
        except DomainError as exc:
            code = 404 if exc.code in ("task_not_found", "message_not_found") else 400
            return code, {"ok": False, "error": exc.code}
        except Exception:
            return 500, {"ok": False, "error": "internal_error"}


class _Handler(BaseHTTPRequestHandler):
    server_version = "trisession-board/0.3"
    app: BoardApp

    def _send(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        code, payload = self.app.handle("GET", self.path, dict(self.headers.items()))
        self._send(code, payload)

    def do_HEAD(self) -> None:  # noqa: N802
        code, payload = self.app.handle("HEAD", self.path, dict(self.headers.items()))
        self._send(code, payload)

    def _reject(self) -> None:
        self._send(405, {"ok": False, "error": "read-only board：只接受 GET/HEAD"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _reject  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def init_token(root: Path, config_dir: Path, token: str = "") -> dict[str, Any]:
    """显式初始化看板 token：创建 config/board-token，不启动服务、不建状态库。"""
    config_path = Path(config_dir)
    if not config_path.is_dir():
        raise DomainError("config_dir_missing",
                          "config 目录不存在：board-init 不创建目录", exit_code=2)
    value = (token or os.environ.get("TRISESSION_BOARD_TOKEN", "")
             or secrets.token_urlsafe(24))
    token_file = config_path / "board-token"
    token_file.write_text(value, encoding="utf-8")
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass
    return {"ok": True, "header": "X-Board-Token", "token_file": str(token_file)}


def serve(root: Path, config_dir: Path, host: str = "127.0.0.1", port: int = 8765,
          token: str = "", mode: str = "synthetic", source: str = "synthetic",
          allow_remote: bool = False, insecure_loopback: bool = False) -> None:
    loopback = host in ("127.0.0.1", "::1", "localhost")
    if source not in SOURCES:
        raise DomainError("bad_source", "来源只能是 real/synthetic", exit_code=2)
    if not loopback and not allow_remote:
        raise DomainError("non_loopback_host", "默认只允许绑定回环地址（确需远程请显式 --allow-remote）",
                          exit_code=2)
    config_path = Path(config_dir)
    if not config_path.is_dir():
        raise DomainError("config_dir_missing",
                          "config 目录不存在：board-serve 不在启动时创建目录或令牌文件",
                          exit_code=2)
    if not token:
        if insecure_loopback and loopback:
            token = ""
        else:
            token_file = config_path / "board-token"
            if token_file.exists():
                token = token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise DomainError("token_missing",
                                  "未找到看板 token：先运行 board-init（或设置 TRISESSION_BOARD_TOKEN）",
                                  exit_code=2)
    app = BoardApp(root, config_dir, token=token, mode=mode, source=source)
    handler = type("BoundHandler", (_Handler,), {"app": app})
    server = _BoardServer((host, port), handler)
    server.daemon_threads = True
    bound_port = server.server_address[1]
    info: dict[str, Any] = {"ok": True, "source": source,
                            "url": f"http://{host}:{bound_port}/api/board/snapshot"}
    token_file: Path | None = None
    if token:
        token_file = config_path / "board-token"
        info["header"] = "X-Board-Token"
        info["token_file"] = str(token_file)  # token 本身不进终端日志
    print(json.dumps(info, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()



