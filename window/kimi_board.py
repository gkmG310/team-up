"""Kimi R2 只读进度窗的 DSH 适配入口。

同一后端投影 → `kimi_contract.to_kimi_2_2` → Kimi R2 窗口。
共享工作台提供本机同源的草案建议、草案提交、状态查询和封存差异。审批留在 High IL 窗。
其余模式使用只读后端快照或本机合成服务。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

WINDOW_DIR = Path(__file__).resolve().parent
sys.path[:0] = [str(WINDOW_DIR.parent / "src"), str(WINDOW_DIR), str(WINDOW_DIR.parent / "scripts")]

from trisession.adapters import build_registry
from trisession.admin_auth import call_admin_pipe, get_current_windows_token_identity, load_coordinator_client
from trisession.core import Service
from trisession.kimi_contract import to_kimi_2_2
from trisession.shared_task_start import DRAFT_ID
from trisession.shared_diff import MAX_DIFF_BYTES, validate_diff_rows, validate_unified_diff
from trisession.snapshot import SHARED_ROLE_NAMES, build_snapshot

from approval_window import MAX_TASK_DRAFT_BYTES, submit_task_draft
from board_window import WindowState

VENDOR = WINDOW_DIR / "kimi_vendor"
SHARED_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
              "font-src 'self'; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
WORKBENCH_CSP = SHARED_CSP.replace("connect-src 'none'", "connect-src 'self'")
DRAFT_STATUS_PATH = "/api/drafts/status"
DRAFT_PROPOSE_PATH = "/api/drafts/propose"
DRAFT_CHAT_PATH = "/api/drafts/chat"
DIFF_PATH = "/api/diff"
MAX_DRAFT_CHAT_BYTES = 32768
MAX_DRAFT_CHAT_CHARS = 2400
MAX_DRAFT_CHAT_MESSAGES = 12
_DRAFT_LABELS = {"标题": "title", "目标": "title", "范围": "scope", "目标与范围": "scope",
                 **{role: role for role in SHARED_ROLE_NAMES},
                 **{name.lower(): role for role, name in SHARED_ROLE_NAMES.items()}}
_DRAFT_ASSIGNMENT = re.compile(
    r"(?:请)?(?:让|由|安排)\s*(" + "|".join(re.escape(label) for label in _DRAFT_LABELS
                                          if _DRAFT_LABELS[label] in SHARED_ROLE_NAMES)
    + r")(?![a-z0-9_-])\s*(?:负责|来)?\s*(\S.*)", re.I,
)
_DRAFT_REMOVE = re.compile(r"(?:移除|取消|去掉)\s*([^。！？!?]+)[。！？!?]?", re.I)
DRAFT_STATES = {"pending", "queued", "stale", "expired", "rejected", "committed"}
DRAFT_ERRORS = {
    "bad_task_draft": 400,
    "worktree_base_mismatch": 409,
    "task_draft_changed": 409,
    "approval_queue_full": 409,
    "task_draft_not_found": 404,
    "task_start_disabled": 503,
}
SHARED_REFRESH_SECONDS = 8
SHARED_PIPE_TIMEOUT_SECONDS = 5
SHARED_ASSETS = {"styles.css", "app.js", "dsh-adapter.js", "public-projection.js", "workbench.js"}
SHARED_STATUS_JS = """
(() => {
  const host = document.querySelector(".header-actions");
  if (!host) return;
  const meta = window.SANYUAN_WINDOW_META;
  let badge = document.getElementById("window-health");
  if (!badge) {
    badge = document.createElement("span");
    badge.id = "window-health";
    badge.setAttribute("role", "status");
    host.prepend(badge);
  }
  badge.className = "status-badge " + (meta.online ? "status-delivered" : "status-needs-verification");
  badge.textContent = meta.online ? "在线 · " + meta.lastSuccessAt :
      (meta.lastSuccessAt ? "离线 · 最后快照 " + meta.lastSuccessAt : "离线 · 暂无快照");
})();
"""


_DEMO_CACHE: dict[str, Any] | None = None


def _draft_messages(raw: bytes) -> list[str]:
    fields = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=tuple)
    if not isinstance(fields, tuple) or len(fields) != 1:
        raise ValueError("invalid draft message")
    field, value = fields[0]
    if field == "message":
        value = [(("role", "user"), ("content", value))]
    if field not in ("message", "messages") or not isinstance(value, list) or not (
            1 <= len(value) <= MAX_DRAFT_CHAT_MESSAGES and len(value) % 2):
        raise ValueError("invalid draft conversation")
    user_turns = []
    for index, turn in enumerate(value):
        if not isinstance(turn, tuple) or len(turn) != 2 or set(dict(turn)) != {"role", "content"}:
            raise ValueError("invalid draft turn")
        entry = dict(turn)
        role = "assistant" if index % 2 else "user"
        if entry["role"] != role or not isinstance(entry["content"], str):
            raise ValueError("invalid draft role")
        content = entry["content"].replace("\r\n", "\n")
        if (not content.strip() or len(content) > MAX_DRAFT_CHAT_CHARS
                or any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in content)):
            raise ValueError("invalid draft message")
        if role == "user":
            user_turns.append(content)
    return user_turns


def _draft_turn(message: str):
    entries: dict[str, list[str]] = {"scope": []}
    removed = set()
    replace_scope = False
    current = "scope"
    for line in message.splitlines():
        remove = _DRAFT_REMOVE.fullmatch(line.strip())
        role = _DRAFT_LABELS.get(remove[1].strip().lower()) if remove else None
        if role in SHARED_ROLE_NAMES.keys() - {"codex"}:
            removed.add(role)
            entries.pop(role, None)
            current = "scope"
            continue
        labelled = re.fullmatch(r"\s*([^:：]{1,16})[:：]\s*(.*)", line)
        field = _DRAFT_LABELS.get(labelled[1].strip().lower()) if labelled else None
        if field:
            removed.discard(field)
            replace_scope = replace_scope or field == "scope"
            current, line = field, labelled[2]
        elif assignment := _DRAFT_ASSIGNMENT.fullmatch(line.strip()):
            role = _DRAFT_LABELS[assignment[1].lower()]
            removed.discard(role)
            entries.setdefault(role, []).append(assignment[2])
            current = "scope"
        if line.strip():
            entries.setdefault(current, []).append(line.strip())
        if current == "title":
            current = "scope"
    return entries, removed, replace_scope


def _compose_draft(turns: list[str]) -> dict[str, Any]:
    title = ""
    scope_parts = []
    plan = {}
    for message in turns:
        entries, removed, replace_scope = _draft_turn(message)
        if entries.get("title"):
            title = entries["title"][-1]
        if replace_scope and entries["scope"]:
            scope_parts.clear()
        scope_parts.extend(entries["scope"])
        for role in removed:
            plan.pop(role, None)
        plan.update({role: "\n".join(entries[role])[:1200] for role in SHARED_ROLE_NAMES if role in entries})
    scope = "\n".join(scope_parts) or turns[0].strip()
    title = title or scope.splitlines()[0]
    title = re.split(r"[。！？!?]", title, maxsplit=1)[0].strip() or title
    plan.setdefault("codex", "汇总已交回的成果和验收证据。")
    reply = "已整理到草案。请核对范围和分工。" if len(plan) > 1 else "已整理目标和范围。请选一个执行端并填写分工。"
    if len(scope) > MAX_DRAFT_CHAT_CHARS:
        scope = scope[-MAX_DRAFT_CHAT_CHARS:].strip()
        reply = "范围已保留最近内容。请核对前文和分工。"
    return {"ok": True, "title": title[:160], "scope": scope, "plan": plan, "reply": reply}


def _draft_suggestion(raw: bytes) -> dict[str, Any]:
    turns = _draft_messages(raw)
    try:
        return _compose_draft(turns)
    except (ValueError, RuntimeError):
        last = turns[-1].strip()
        return {"ok": True, "title": last.splitlines()[0][:160], "scope": last,
                "plan": {"codex": "汇总已交回的成果和验收证据。"},
                "reply": "已保留最后一条需求。请核对前文并填写分工。"}


def _demo_snapshot() -> dict[str, Any]:
    global _DEMO_CACHE
    if _DEMO_CACHE is not None:
        return _DEMO_CACHE
    import tempfile
    from datetime import datetime, timezone

    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw) / "state"
        service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
        service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                     workspace="w", host_version="v", transport="self", harness="codex",
                     actor="codex")
        for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
            evidence = {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                        "host_version": "v", "host": host, "session_id": sid, "verified": True}
            service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                         host_version="v", transport="synthetic", harness=role,
                         evidence=evidence, verified=True, actor="codex")
        task = service.create_task(title="Kimi 只读窗联合调")["task"]["task_id"]
        service.dispatch(task_id=task)
        _DEMO_CACHE = to_kimi_2_2(build_snapshot(service, task))
        return _DEMO_CACHE


def make_handler(state: WindowState | SharedWindowState | None, demo: bool, *,
                 shared: bool = False, draft_call=None, deployment_id=""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if shared:
                self.send_header("Content-Security-Policy", WORKBENCH_CSP if draft_call is not None else SHARED_CSP)
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _snapshot(self) -> tuple[dict[str, Any] | None, bool, str]:
            if demo:
                return _demo_snapshot(), True, time.strftime("%H:%M:%S")
            snapshot, offline, last_ok = state.snapshot() if state else (None, True, "")
            return snapshot, not offline, last_ok

        def _draft_json(self, status, body):
            self._send(status, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _draft_error(self, status, code):
            self._draft_json(status, {"ok": False, "code": code})

        def _reject_post(self, status, code):
            self._draft_error(status, code)
            # Let the browser receive the error even when Windows would otherwise
            # reset a connection closed with unread request bytes.
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(0.10)
                self.rfile.read1(MAX_TASK_DRAFT_BYTES)
            except OSError:
                pass

        def _local_host(self):
            return (self.client_address[0] == "127.0.0.1"
                    and self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"])

        def _draft_origin(self, *, browser_read=False):
            if not self._local_host():
                return False
            expected = f"http://127.0.0.1:{self.server.server_port}"
            origins = self.headers.get_all("Origin")
            site = self.headers.get_all("Sec-Fetch-Site")
            if site is not None and site != ["same-origin"]:
                return False
            if origins is not None:
                return origins == [expected]
            return browser_read and site == ["same-origin"]

        def _draft_result(self, result, *, submit=False):
            if not isinstance(result, dict):
                self._draft_error(503, "draft_unavailable")
                return
            if result.get("ok") is not True:
                code = result.get("code")
                if isinstance(code, str) and code in DRAFT_ERRORS:
                    self._draft_error(DRAFT_ERRORS[code], code)
                else:
                    self._draft_error(503, "draft_unavailable")
                return
            request_id, state = result.get("requestId"), result.get("state")
            if (not isinstance(request_id, str) or not DRAFT_ID.fullmatch(request_id)
                    or not isinstance(state, str) or state not in DRAFT_STATES):
                self._draft_error(503, "draft_unavailable")
                return
            body = {"ok": True, "requestId": request_id, "state": state}
            if state == "queued":
                position = result.get("position")
                if type(position) is not int or not 1 <= position <= 10000:
                    self._draft_error(503, "draft_unavailable")
                    return
                body["position"] = position
            if state == "committed":
                task_id = result.get("taskId")
                if not isinstance(task_id, str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", task_id):
                    self._draft_error(503, "draft_unavailable")
                    return
                body["taskId"] = task_id
            self._draft_json(202 if submit and state in ("pending", "queued") else 200, body)

        def _draft_status(self, query):
            if not self._draft_origin(browser_read=True):
                self._draft_error(403, "draft_origin_denied")
                return
            field, _, request_id = query.partition("=")
            if field != "request_id" or not DRAFT_ID.fullmatch(request_id):
                self._draft_error(400, "bad_task_draft")
                return
            try:
                result = draft_call("task_draft_status", request_id=request_id)
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "draft_unavailable")
                return
            self._draft_result(result)

        def do_POST(self) -> None:  # noqa: N802
            if not shared or draft_call is None:
                self.send_error(501)
                return
            if self.path not in (DRAFT_PROPOSE_PATH, DRAFT_CHAT_PATH):
                self._reject_post(404, "not_found")
                return
            if not self._draft_origin():
                self._reject_post(403, "draft_origin_denied")
                return
            types = self.headers.get_all("Content-Type", [])
            if len(types) != 1 or self.headers.get_content_type() != "application/json":
                self._reject_post(415, "draft_json_required")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Transfer-Encoding") is not None
                    or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,5}", lengths[0])):
                self._reject_post(400, "bad_task_draft")
                return
            size = int(lengths[0])
            chat = self.path == DRAFT_CHAT_PATH
            if size > (MAX_DRAFT_CHAT_BYTES if chat else MAX_TASK_DRAFT_BYTES):
                self._reject_post(413, "draft_too_large")
                return
            self.connection.settimeout(SHARED_PIPE_TIMEOUT_SECONDS)
            try:
                raw = self.rfile.read(size)
            except OSError:
                self._draft_error(400, "bad_task_draft")
                return
            if len(raw) != size:
                self._draft_error(400, "bad_task_draft")
                return
            try:
                result = _draft_suggestion(raw) if chat else submit_task_draft(draft_call, raw)
            except (ValueError, RecursionError):
                self._draft_error(400, "bad_task_draft")
                return
            except (OSError, RuntimeError):
                self._draft_error(503, "draft_unavailable")
                return
            if chat:
                self._draft_json(200, result)
            else:
                self._draft_result(result, submit=True)

        def _diff(self, query):
            if not self._draft_origin(browser_read=True):
                self._draft_error(403, "diff_origin_denied")
                return
            try:
                if len(query) > 128:
                    raise ValueError("invalid diff query")
                pairs = parse_qsl(query, strict_parsing=True, max_num_fields=2)
                values = dict(pairs)
                if (len(pairs) != 2 or set(values) != {"task_ref", "role"}
                        or not re.fullmatch(r"TASK-[0-9A-F]{8}", values["task_ref"])
                        or values["role"] not in SHARED_ROLE_NAMES.keys() - {"codex"}):
                    raise ValueError("invalid diff query")
            except ValueError:
                self._draft_error(400, "bad_diff_query")
                return
            try:
                result = draft_call("board_diff", deployment_id=deployment_id, **values)
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "diff_unavailable")
                return
            if not isinstance(result, dict) or result.get("ok") is not True:
                code = result.get("code") if isinstance(result, dict) else None
                self._draft_error(404 if code == "board_diff_not_ready" else 503, "diff_unavailable")
                return
            files = result.get("files")
            if (result.get("taskRef") != values["task_ref"] or result.get("role") != values["role"]
                    or not isinstance(result.get("truncated"), bool) or not isinstance(files, list)
                    or len(files) > 16 or any(
                        not isinstance(item, dict)
                        or not isinstance(item.get("path"), str)
                        or not re.fullmatch(r"[A-Za-z0-9_./-]{1,64}", item["path"])
                        or any(part in {"", ".", ".."} for part in item["path"].split("/"))
                        or not isinstance(item.get("diff"), str) or len(item["diff"]) > 49152
                        or not re.fullmatch(r"[\x20-\x7e\n]*", item["diff"])
                        or not validate_unified_diff(item["diff"], path=item["path"])
                        or ("rows" in item and not validate_diff_rows(item["rows"], path=item["path"]))
                        or item.get("status") not in ("added", "modified", "deleted")
                        or item.get("content") not in ("redacted", "omitted")
                        for item in files)):
                self._draft_error(503, "diff_unavailable")
                return
            projected = [{key: item[key] for key in ("path", "status", "content", "diff", "rows") if key in item}
                         for item in files]
            body = {"ok": True, "taskRef": values["task_ref"], "role": values["role"],
                    "truncated": result["truncated"], "files": projected}
            wire = json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            if len(wire) > MAX_DIFF_BYTES:
                self._draft_error(503, "diff_unavailable")
                return
            self._send(200, wire, "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            if shared and not self._local_host():
                self._send(400, b"bad host", "text/plain; charset=utf-8")
                return
            path, _, query = self.path.partition("?")
            if path == DRAFT_STATUS_PATH and shared and draft_call is not None:
                self._draft_status(query)
                return
            if path == DIFF_PATH and shared and draft_call is not None:
                self._diff(query)
                return
            if path in ("/", "/index.html"):
                page = (VENDOR / "index.html").read_bytes()
                if shared:
                    if draft_call is None:
                        page = page.replace(b"connect-src 'self'", b"connect-src 'none'")
                        refresh = f'<meta http-equiv="refresh" content="{SHARED_REFRESH_SECONDS}">'.encode("ascii")
                    else:
                        page = page.replace(b"connect-src 'none'", b"connect-src 'self'")
                        refresh = b'<script defer src="workbench.js"></script>'
                    page = page.replace(b'<script defer src="window-status.js"></script>', refresh)
                    page = page.replace("三原协作 · 进度窗".encode(), "Team up · 六端看板".encode())
                    page = page.replace("只读设计 · 不连接原会话".encode(), "只读看板 · 同账本快照".encode())
                    page = page.replace("离线 Demo · 无网络请求".encode(), "批准请到 Team up 人工确认窗".encode())
                    page = page.replace("请启用 JavaScript 以读取本地合成样例；本页面不会联网。".encode(),
                                        "请启用 JavaScript 以读取本地只读快照。".encode())
                self._send(200, page, "text/html; charset=utf-8")
                return
            if path == "/snapshot.js":
                value, online, last_ok = self._snapshot()
                meta = {"online": bool(online), "stale": not bool(online),
                        "lastSuccessAt": last_ok}
                body = ("window.SANYUAN_WINDOW_META = " + json.dumps(meta)
                        + ";\nwindow.SANYUAN_SAMPLE = " + json.dumps(value)
                        + ";\n" + (SHARED_STATUS_JS if shared else "")).encode("utf-8")
                self._send(200, body, "text/javascript; charset=utf-8")
                return
            if path == "/api/board/snapshot" and not shared:
                value, online, last_ok = self._snapshot()
                if value is None:
                    self._send(503, json.dumps({"ok": False, "online": False,
                                                "stale": True, "lastSuccessAt": last_ok,
                                                "error": "offline"},
                                               ensure_ascii=False).encode("utf-8"),
                               "application/json; charset=utf-8")
                    return
                body = json.dumps({"ok": True, "online": bool(online),
                                   "stale": not bool(online), "lastSuccessAt": last_ok,
                                   "snapshot": value}, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return
            name = path.lstrip("/")
            target = VENDOR / name
            if (not shared or name in SHARED_ASSETS) and target.is_file() and target.parent == VENDOR:
                suffix = target.suffix
                content_type = ("text/javascript" if suffix == ".js" else
                                "text/css" if suffix == ".css" else "application/octet-stream")
                body = target.read_bytes()
                if shared and name == "app.js":
                    names = json.dumps({**SHARED_ROLE_NAMES, "kimi": "Kimi Code", "all": "六端"})
                    prior = '{ codex: "Codex", dsh: "DSH", kimi: "Kimi Code", all: "三端" }'.encode()
                    if body.count(prior) == 1:
                        body = body.replace(prior, names.encode("ascii"), 1)
                self._send(200, body, content_type + "; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

    return Handler



class SharedWindowState:
    """Refresh the read-only cache independently of browser requests."""

    def __init__(self, reader, refresh=SHARED_REFRESH_SECONDS):
        self.reader = reader
        self.refresh = refresh
        self._value = (None, True, "")
        self._lock = threading.Lock()

    def snapshot(self):
        with self._lock:
            return self._value

    def poll(self, stop):
        while not stop.is_set():
            try:
                snapshot = self.reader()
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                with self._lock:
                    cached, _, last_ok = self._value
                    self._value = (cached, True, last_ok)
            else:
                with self._lock:
                    self._value = (snapshot, False, time.strftime("%H:%M:%S"))
            stop.wait(self.refresh)


def _shared_channel(config_dir: Path):
    token = get_current_windows_token_identity()
    if (token.source != "windows_process_token" or not token.identity_complete
            or token.integrity_level != "Medium" or token.elevated is not False
            or token.is_admin is not False or token.ui_access is not False):
        raise ValueError("共享看板必须从普通权限的 Windows 桌面启动")
    descriptor = load_coordinator_client(config_dir)
    if descriptor is None:
        raise ValueError("缺少受保护的协调器连接描述")

    def call(op, **values):
        return call_admin_pipe(
            descriptor["coordinator_pipe"], {"op": op, **values},
            expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
            require_server_identity=True, timeout_sec=min(SHARED_PIPE_TIMEOUT_SECONDS, descriptor["pipe_io_timeout_sec"]),
        )

    return descriptor, call


def _shared_reader(config_dir: Path, *, channel=None):
    descriptor, call = channel or _shared_channel(config_dir)

    def read() -> dict[str, Any]:
        result = call("board_snapshot", deployment_id=descriptor["deployment_id"])
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("deploymentId") != descriptor["deployment_id"]):
            raise ValueError("共享看板不可用")
        snapshot = result.get("snapshot")
        if not isinstance(snapshot, dict) or snapshot.get("contractVersion") != "2.2.0":
            raise ValueError("共享看板契约不匹配")
        return snapshot

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--board-url", default="http://127.0.0.1:8765")
    parser.add_argument("--token", default=os.environ.get("TRISESSION_BOARD_TOKEN", ""))
    parser.add_argument("--task", default="")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--shared-config-dir", type=Path)
    parser.add_argument("--detach-console", action="store_true")
    args = parser.parse_args(argv)
    shared = args.shared_config_dir is not None
    if shared and (args.demo or args.task):
        parser.error("共享看板使用当前任务")
    if not shared and not args.demo and not args.token:
        parser.error("实时窗口需要 TRISESSION_BOARD_TOKEN")
    draft_call = None
    if shared:
        try:
            channel = _shared_channel(args.shared_config_dir)
            state = SharedWindowState(_shared_reader(args.shared_config_dir, channel=channel))
            if channel[0]["deployment_id"].startswith("DEP-SIX-PROD-"):
                draft_call = channel[1]
        except ValueError as exc:
            parser.error(str(exc))
    else:
        state = None if args.demo else WindowState(args.board_url, args.token, args.task, 2, contract="2.2")
    handler = make_handler(state, args.demo, shared=shared, draft_call=draft_call,
                           deployment_id=channel[0]["deployment_id"] if shared else "")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    server.daemon_threads = True
    if args.detach_console and shared and os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.FreeConsole()
    else:
        print(f"Kimi 只读窗: http://127.0.0.1:{server.server_port}/", flush=True)
    stop = threading.Event()
    poller = threading.Thread(target=state.poll, args=(stop,), daemon=True) if shared else None
    if poller:
        poller.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        if poller:
            poller.join(SHARED_PIPE_TIMEOUT_SECONDS + 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
