"""独立 Windows 只读进度窗。

以 Kimi 冻结设计（window/vendor + FROZEN.json，contractVersion 2.0.0）为渲染层：
- live：本进程用受控 token 从看板 API 取只读快照；页面加载同源 `/snapshot.js`（满足
  冻结页面的 CSP `script-src 'self'`，不使用内联脚本）。看板不可用时保留最后有效
  快照并在页面标注「离线」；服务在窗口生命周期内持续运行。
- demo：直接使用冻结的合成样例，明确标注「合成 Demo」。

不启动远控/调试端口；窗口只展示信息，审批仍回原应用。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import html as _html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

WINDOW_DIR = Path(__file__).resolve().parent
VENDOR = WINDOW_DIR / "vendor"
FROZEN = WINDOW_DIR / "FROZEN.json"
EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

LABELS_JS = """
document.addEventListener('DOMContentLoaded', function () {
  var source = window.SANYUAN_SNAPSHOT_SOURCE || 'synthetic';
  var offline = window.SANYUAN_OFFLINE || '';
  var real = source === 'real';
  var header = document.querySelector('.synthetic-badge');
  if (header) {
    header.textContent = real
      ? (window.SANYUAN_CONNECTED ? '真实只读 · 桥接已连接' : '真实只读 · 桥接未连接')
      : '合成演示 · 未连接原会话';
  }
  var footer = document.querySelectorAll('.app-footer span');
  if (footer.length > 1) {
    footer[footer.length - 1].textContent = real ? '只读窗口 · 不转发审批' : '离线 Demo · 无网络请求';
  }
  document.querySelectorAll('body *').forEach(function (el) {
    if (el.children.length > 0) return;
    var text = el.textContent;
    if (!text) return;
    if (real) {
      if (text.indexOf('合成快照') !== -1) el.textContent = text.replace('合成快照', '只读快照');
      if (text.indexOf('真实试点') !== -1) el.textContent = text.replace('真实试点 · 三端', '真实试点');
      if (text.indexOf('离线 Demo') !== -1) el.textContent = text.replace('离线 Demo', '只读窗口');
    }
    if (offline && el.id !== 'window-status') {
      var strip = document.getElementById('window-status');
      if (strip) strip.textContent = '离线：显示最后快照（' + offline + '）';
    }
  });
});
"""


def frozen_manifest() -> dict[str, Any]:
    return json.loads(FROZEN.read_text(encoding="utf-8"))


def verify_frozen() -> list[str]:
    problems: list[str] = []
    manifest = frozen_manifest()
    for name, digest in manifest.get("files", {}).items():
        path = VENDOR / name
        if not path.exists():
            problems.append(f"missing:{name}")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest().upper()
        if actual != str(digest).upper():
            problems.append(f"drift:{name}")
    return problems


def _validated_board_target(board_url: str) -> str:
    parsed = urllib.parse.urlparse(board_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("看板地址必须是 http(s)")
    if (parsed.hostname or "").lower() not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("看板地址必须是回环")
    if parsed.username or parsed.password:
        raise ValueError("看板地址不得携带凭据")
    return board_url.rstrip("/") + "/api/board/snapshot"


def fetch_snapshot(board_url: str, token: str, task: str = "", timeout: float = 5.0,
                   contract: str = "2.1") -> dict[str, Any]:
    url = _validated_board_target(board_url)
    separator = "&" if "?" in url else "?"
    if task:
        url += f"{separator}task={task}&contract={contract}"
    else:
        url += f"{separator}contract={contract}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
            return None

    request = urllib.request.Request(url)
    if token:  # 目标已校验为回环，之后才允许发送令牌
        request.add_header("X-Board-Token", token)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ValueError(f"看板 HTTP {exc.code}（拒绝重定向）") from exc
    return payload["snapshot"]


def source_label(snapshot: dict[str, Any] | None) -> str:
    if not snapshot:
        return "合成 Demo · 只读"
    if snapshot.get("synthetic"):
        return "合成演示 · 未连接原会话"
    connected = bool((snapshot.get("source") or {}).get("connectedToNativeSessions"))
    return "真实只读 · 桥接已连接" if connected else "真实只读 · 桥接未连接"


def demo_compatible(snapshot: dict[str, Any] | None) -> bool:
    """冻结设计 2.1 只接受合成 Demo 快照；其他形状必须显式降级，不能崩成 0 卡。"""
    if not isinstance(snapshot, dict):
        return False
    source = snapshot.get("source") or {}
    return (snapshot.get("contractVersion") == "2.1.0"
            and snapshot.get("contractStatus") == "frozen-for-codex-review"
            and snapshot.get("synthetic") is True
            and source.get("kind") == "synthetic"
            and source.get("connectedToNativeSessions") is False
            and isinstance(snapshot.get("task"), dict))


def fallback_html(snapshot: dict[str, Any] | None, *, label: str) -> str:
    """非 Demo 契约（真实来源/夹具/取消/空态）的只读降级页：明确标注，不伪造完成。"""
    task = (snapshot or {}).get("task") or {}
    agents = (snapshot or {}).get("agents") or []
    rows = "".join(
        f"<li><strong>{_html.escape(str(agent.get('name') or agent.get('id') or '未知'))}</strong>"
        f" · {_html.escape(str((agent.get('activity') or {}).get('state') or '状态未记录'))}"
        f" · 尝试 {_html.escape(str((agent.get('assignment') or {}).get('currentAttemptId') or '未记录'))}</li>"
        for agent in agents)
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="8">
<title>三原协作 · 只读降级</title>
<style>body{{font:14px/1.6 Segoe UI,Microsoft YaHei,sans-serif;margin:0;background:#f5f7f8;color:#1d2925}}
main{{max-width:880px;margin:0 auto;padding:24px}}h1{{font-size:20px}}li{{margin:6px 0}}
.badge{{display:inline-block;background:#e9edf4;border-radius:8px;padding:4px 10px;margin-bottom:12px}}
.note{{color:#5b6875}}</style></head><body><main>
<div class="badge">{_html.escape(label)}</div>
<h1>{_html.escape(str(task.get('title') or '暂无任务'))}</h1>
<p class="note">任务 {_html.escape(str(task.get('id') or 'no-task'))} · 状态
{_html.escape(str((task.get('stage') or {}).get('label') or '未记录'))} · 更新
{_html.escape(str(task.get('updatedAt') or '未记录'))}</p>
<p class="note">真实只读窗口：仅展示，不转发审批；真实宿主未接入时不得当作已完成。</p>
<h2>参与者 {len(agents)}</h2><ul>{rows or '<li>暂无参与 Agent</li>'}</ul>
</main></body></html>"""


def page_html(snapshot: dict[str, Any] | None, *, offline: bool, last_ok: str,
              refresh_seconds: int, demo: bool) -> str:
    label = "合成 Demo · 只读" if demo else source_label(snapshot)
    if offline and not demo:
        label += f" · 离线（最后快照 {last_ok or '未记录'}）"
    if not demo and not demo_compatible(snapshot):
        if snapshot and not snapshot.get("synthetic"):
            label = label + " · 夹具/真实来源未接入冻结设计"
        return fallback_html(snapshot, label=label)
    template = (VENDOR / "index.html").read_text(encoding="utf-8")
    template = template.replace('<script defer src="sample-data.js"></script>',
                                '<script defer src="snapshot.js"></script>')
    template = template.replace('<script defer src="app.js"></script>',
                                '<script defer src="app.js"></script>'
                                '<script defer src="labels.js"></script>')
    if not demo and refresh_seconds > 0:
        template = template.replace(
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta http-equiv="refresh" content="{int(refresh_seconds)}">')
    template = template.replace('<span class="synthetic-badge">合成演示 · 未连接原会话</span>',
                                f'<span class="synthetic-badge">{label}</span>')
    template = template.replace(
        "<body>",
        "<body>"
        "<div id=\"window-status\" role=\"status\" style=\"position:fixed;left:12px;"
        "bottom:10px;z-index:60;font:12px/1.5 Segoe UI,Microsoft YaHei,sans-serif;"
        "background:#fff;border:1px solid #c7d2cc;border-radius:8px;padding:4px 8px;"
        f"color:#1d2925\">{label}</div>", 1)
    return template


class WindowState:
    def __init__(self, board_url: str, token: str, task: str, refresh: int,
                 contract: str = "2.1", *, snapshot_reader: Callable[[], dict[str, Any]] | None = None):
        self.board_url = board_url
        self.token = token
        self.task = task
        self.refresh = refresh
        self.contract = contract
        self.snapshot_reader = snapshot_reader
        self.next_read = 0.0
        self.cache: dict[str, Any] | None = None
        self.last_ok = ""
        self.offline = False
        self.lock = threading.Lock()

    def snapshot(self) -> tuple[dict[str, Any] | None, bool, str]:
        with self.lock:
            if self.snapshot_reader is not None and time.monotonic() < self.next_read:
                return self.cache, self.offline, self.last_ok
            try:
                value = (self.snapshot_reader() if self.snapshot_reader is not None else
                         fetch_snapshot(self.board_url, self.token, self.task,
                                        timeout=2.0, contract=self.contract))
                self.cache = value
                self.last_ok = time.strftime("%H:%M:%S")
                self.offline = False
            except (urllib.error.URLError, OSError, ValueError, KeyError):
                self.offline = True
            if self.snapshot_reader is not None:
                self.next_read = time.monotonic() + self.refresh
            return self.cache, self.offline, self.last_ok


def make_handler(state: WindowState, demo: bool):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                if demo:
                    from trisession.snapshot import publicize_snapshot
                    snapshot = publicize_snapshot(json.loads(
                        (VENDOR / "sample-scenario.json").read_text(encoding="utf-8")))
                    html = page_html(snapshot, offline=False, last_ok="",
                                     refresh_seconds=0, demo=True)
                else:
                    snapshot, offline, last_ok = state.snapshot()
                    if snapshot is None and offline:
                        html = ("<!doctype html><meta charset='utf-8'>"
                                "<meta http-equiv='refresh' content='5'>"
                                "<title>看板不可用</title><p>看板暂不可用，正在重试…</p>")
                        self._send(503, html.encode("utf-8"), "text/html; charset=utf-8")
                        return
                    html = page_html(snapshot, offline=offline, last_ok=last_ok,
                                     refresh_seconds=state.refresh, demo=False)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/snapshot.js":
                if demo:
                    from trisession.snapshot import publicize_snapshot
                    snapshot = publicize_snapshot(json.loads(
                        (VENDOR / "sample-scenario.json").read_text(encoding="utf-8")))
                    js = ("window.SANYUAN_SAMPLE=" + json.dumps(snapshot, ensure_ascii=False)
                          + ";window.SANYUAN_SNAPSHOT_SOURCE='synthetic';")
                else:
                    snapshot, offline, last_ok = state.snapshot()
                    if snapshot is None:
                        js = ("window.SANYUAN_SAMPLE=null;"
                              "window.SANYUAN_OFFLINE='board-unavailable';")
                    else:
                        js = ("window.SANYUAN_SAMPLE="
                              + json.dumps(snapshot, ensure_ascii=False).replace("</", "<\\/")
                              + ";window.SANYUAN_SNAPSHOT_SOURCE="
                              + json.dumps("synthetic" if snapshot.get("synthetic") else "real")
                              + ";window.SANYUAN_CONNECTED="
                              + ("true" if (snapshot.get("source") or {})
                                 .get("connectedToNativeSessions") else "false")
                              + ";window.SANYUAN_OFFLINE="
                              + json.dumps(last_ok if offline else "") + ";")
                self._send(200, js.encode("utf-8"), "application/javascript; charset=utf-8")
                return
            if path == "/labels.js":
                self._send(200, LABELS_JS.encode("utf-8"),
                           "application/javascript; charset=utf-8")
                return
            name = path.lstrip("/")
            if name in ("styles.css", "app.js"):
                target = VENDOR / name
                if target.exists():
                    mime = "text/css" if name.endswith(".css") else "text/javascript"
                    body = target.read_bytes()
                    body = (VENDOR / name).read_bytes()
                    self._send(200, body, f"{mime}; charset=utf-8")
                    return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return Handler


def find_edge() -> str | None:
    for candidate in EDGE_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    try:
        found = subprocess.run(["where", "msedge"], capture_output=True, text=True,
                               encoding="utf-8", timeout=10)
        if found.returncode == 0 and found.stdout.strip():
            return found.stdout.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def browser_env() -> dict[str, str]:
    """浏览器进程不继承看板/桥接 token 等 TRISESSION_* 环境变量。"""
    return {key: value for key, value in os.environ.items()
            if not key.startswith("TRISESSION_")}


def launch_window(width: int, height: int, url: str, profile_dir: Path,
                  no_launch: bool = False) -> tuple[int, subprocess.Popen | None]:
    edge = find_edge()
    if edge is None:
        print(json.dumps({"ok": False, "error": "未找到 Microsoft Edge/WebView2 运行时"},
                         ensure_ascii=False))
        return 2, None
    command = [edge, f"--app={url}", f"--window-size={width},{height}",
               f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check",
               "--disable-sync", "--disable-extensions"]
    if no_launch:
        print(json.dumps({"ok": True, "command": command}, ensure_ascii=False))
        return 0, None
    process = subprocess.Popen(command, close_fds=True, env=browser_env())
    print(json.dumps({"ok": True, "url": url, "edge": edge}, ensure_ascii=False))
    return 0, process


def run(board_url: str = "http://127.0.0.1:8765", token: str = "", task: str = "",
        port: int = 0, refresh: int = 8, width: int = 1120, height: int = 800,
        demo: bool = False, no_launch: bool = False) -> int:
    problems = verify_frozen()
    if problems:
        print(json.dumps({"ok": False, "error": "冻结设计资产不匹配", "problems": problems},
                         ensure_ascii=False))
        return 2
    state = WindowState(board_url, token, task, refresh)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state, demo))
    server.daemon_threads = True
    actual_port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{actual_port}/"
    profile = Path(tempfile.mkdtemp(prefix="trisession-window-"))
    try:
        code, process = launch_window(width, height, url, profile, no_launch=no_launch)
        if code != 0 or no_launch:
            return code
        # 服务必须活过窗口生命周期：页面刷新/离线降级都依赖它。
        assert process is not None
        try:
            process.wait()
        except KeyboardInterrupt:
            pass
        return 0
    finally:
        server.shutdown()
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="trisession-window")
    parser.add_argument("--board-url", default=os.environ.get("TRISESSION_BOARD_URL",
                                                              "http://127.0.0.1:8765"))
    parser.add_argument("--task", default="")
    parser.add_argument("--refresh", type=int, default=8)
    parser.add_argument("--width", type=int, default=1120)
    parser.add_argument("--height", type=int, default=800)
    parser.add_argument("--demo", action="store_true", help="合成 Demo 入口（明确标注）")
    parser.add_argument("--no-launch", action="store_true", help="只打印启动命令（测试用）")
    args = parser.parse_args(argv)
    token = os.environ.get("TRISESSION_BOARD_TOKEN", "")
    return run(board_url=args.board_url, token=token, task=args.task,
               refresh=args.refresh, width=args.width, height=args.height,
               demo=args.demo, no_launch=args.no_launch)


if __name__ == "__main__":
    raise SystemExit(main())
