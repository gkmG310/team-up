"""实时窗口 DOM 冒烟：用 Headless Edge 渲染带快照的窗口页，检查参与者/状态区不为空。

用法：set PYTHONPATH=src && python scripts/window_smoke.py
退出码 0 表示页面确实渲染了参与 Agent 与状态区；1 表示失败（输出 DOM 片段）。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402

WINDOW = IMPL / "window" / "board_window.py"


def load_window():
    import importlib.util

    spec = importlib.util.spec_from_file_location("board_window", WINDOW)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def build_state(root: Path) -> dict:
    service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        from datetime import datetime, timezone

        evidence = {"method": "smoke", "checked_at": datetime.now(timezone.utc).isoformat(),
                    "host_version": "v", "host": host, "session_id": sid, "verified": True}
        service.bind(role=role, host=host, session_id=sid, title=f"{role} 会话",
                     account="a", workspace="w", host_version="v", transport="synthetic",
                     evidence=evidence, verified=True, actor="codex")
    task = service.create_task(title="窗口冒烟")["task"]["task_id"]
    service.dispatch(task_id=task)
    for role in ("dsh", "kimi"):
        from datetime import datetime, timezone
        import hashlib

        artifact = root / f"{role}-artifact.md"
        artifact.write_text(f"{role}-artifact", encoding="utf-8")
        evidence_file = root / f"{role}-evidence.log"
        evidence_file.write_text("evidence", encoding="utf-8")
        handback = service.handback(
            task_id=task, role=role, attempt_no=1, handback_state="final",
            summary=f"{role} 交回",
            assertions=[{"name": "smoke", "passed": True}],
            evidence=[{"path": str(evidence_file),
                       "sha256": hashlib.sha256(evidence_file.read_bytes()).hexdigest()}],
            artifacts=[{"name": artifact.name, "path": str(artifact),
                        "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}],
            run_no=1)
        receipt = handback["receipt"]
        service.review(task_id=task, role=role, decision="accept", attempt_no=1,
                       handback_id=receipt["receipt_id"])
    return build_snapshot(service, task)


def find_edge() -> str:
    candidates = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                  r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    raise SystemExit("未找到 Edge")


def render_dom(window, snapshot: dict, profile: Path) -> str:
    state = window.WindowState("http://127.0.0.1:1", "", "", 8)
    state.cache = snapshot
    server = ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, False))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        proc = subprocess.run(
            [find_edge(), "--headless=new", "--disable-gpu", "--no-first-run",
             f"--user-data-dir={profile}", "--virtual-time-budget=3000",
             "--dump-dom", url],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        return proc.stdout
    finally:
        server.shutdown()
        server.server_close()


def main() -> int:
    window = load_window()
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "profile"
        normal = build_state(Path(tmp))
        dom = render_dom(window, normal, profile)
        accepted_cards = dom.count("status-codex-accepted")
        normal_ok = ("agent-progress" in dom and dom.count("agent-card") >= 3
                     and "Codex" in dom and "DSH" in dom and "Kimi" in dom
                     and accepted_cards >= 2)
        # 空库：合法空任务形状必须可渲染，不能 fatal / 0 卡。
        empty_service = Service(Path(tmp) / "empty", build_registry(Path(tmp) / "empty",
                                                                    mode="synthetic"),
                                source="synthetic")
        empty = build_snapshot(empty_service, None)
        empty_dom = render_dom(window, empty, profile)
        empty_ok = ("暂无任务" in empty_dom and "agent-card" not in empty_dom
                    and "status-legend" in empty_dom)
        # 取消中：U-CANCEL 带 branch 后必须可渲染。
        cancel_service = Service(Path(tmp) / "cancel", build_registry(Path(tmp) / "cancel",
                                                                      mode="synthetic"),
                                 source="synthetic")
        for role, sid, transport in (("codex", "c1", "self"), ("dsh", "d1", "synthetic")):
            evidence = {"method": "smoke", "checked_at": datetime.now(timezone.utc).isoformat(),
                        "host_version": "v", "host": f"{role}-desktop",
                        "session_id": sid, "verified": True}
            cancel_service.bind(role=role, host=f"{role}-desktop", session_id=sid,
                                account="a", workspace="w", host_version="v",
                                transport=transport, harness=role,
                                evidence=evidence if transport != "self" else {},
                                verified=transport != "self", actor="codex")
        cancel_task = cancel_service.create_task(title="取消冒烟")["task"]["task_id"]
        cancel_service.dispatch(task_id=cancel_task, roles=["dsh"])
        cancel_service.cancel_request(task_id=cancel_task)
        cancel_snapshot = build_snapshot(cancel_service, cancel_task)
        cancel_dom = render_dom(window, cancel_snapshot, profile)
        cancel_ok = ("agent-card" in cancel_dom and "action-card" in cancel_dom
                     and "取消收尾" in cancel_dom)
        ok = normal_ok and empty_ok and cancel_ok
        print(json.dumps({"ok": ok, "normal_cards": dom.count("agent-card"),
                          "accepted_cards": accepted_cards, "empty_ok": empty_ok,
                          "cancel_ok": cancel_ok, "dom_len": len(dom)},
                         ensure_ascii=False))
        if not ok:
            print(dom[:1500])
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())



