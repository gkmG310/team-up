"""CDP timing probe for the packaged default v2.2 window (API -> DOM)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

CAND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CAND / "src"))
sys.path.insert(0, str(CAND / "tests"))
sys.path.insert(0, str(CAND / "window"))

import websocket  # type: ignore
from trisession.adapters import build_registry
from trisession.board import BoardApp, _Handler
from trisession.core import DomainError, Service

from setup_case import BINDINGS, binding_payload  # noqa: E402
from test_round10_history_drift import HistoricalEntrypointsTest
import board_window
import kimi_board

TOKEN = "local-synthetic-window-timing"
EDGE = next(str(path) for raw in board_window.EDGE_CANDIDATES
            if (path := Path(raw)).is_file())


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def free_port() -> int:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_board(root: Path, config: Path, port: int = 0) -> tuple[_Server, int]:
    app = BoardApp(root, config, token=TOKEN, mode="synthetic", source="synthetic")
    handler = type("BoardHandler", (_Handler,), {"app": app})
    server = _Server(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def start_window(board_port: int, task: str, port: int, evidence: Path) -> subprocess.Popen:
    args = ["cmd.exe", "/d", "/c", r"window\run_window.cmd", "--board-url",
            f"http://127.0.0.1:{board_port}", "--task", task, "--port", str(port)]
    env = dict(os.environ, TRISESSION_BOARD_TOKEN=TOKEN)
    with (evidence / "window-launch.log").open("ab") as log:
        proc = subprocess.Popen(args, cwd=CAND, env=env, stdout=log, stderr=log,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"default window launcher exited {proc.returncode}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/board/snapshot", timeout=2) as response:
                if json.load(response).get("online"):
                    return proc
        except OSError:
            time.sleep(0.1)
    stop_window(proc)
    raise RuntimeError("default window launcher did not connect to the protected board")


def stop_window(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        subprocess.run(["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    proc.wait(timeout=5)


class CDP:
    def __init__(self, port: int):
        self.ws = None
        self.seq = 0
        self.last_error = None
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1) as r:
                    pages = json.loads(r.read())
                pages = [p for p in pages if p.get("type") == "page"
                         and p.get("webSocketDebuggerUrl")]
                if not pages:
                    raise RuntimeError("no page target")
                self.ws = websocket.create_connection(pages[0]["webSocketDebuggerUrl"],
                                                      timeout=10)
                return
            except Exception as exc:
                self.last_error = exc
                time.sleep(0.2)
        raise RuntimeError(f"Edge CDP did not start: {self.last_error!r}")

    def call(self, method: str, params: dict | None = None) -> dict:
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == mid:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message.get("result") or {}

    def eval(self, expression: str, by_value: bool = True):
        result = self.call("Runtime.evaluate", {"expression": expression,
                                                "returnByValue": by_value,
                                                "awaitPromise": True})
        return result.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def main() -> int:
    work = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="window-timing-"))
    work.mkdir(parents=True, exist_ok=True)
    evidence = work / "evidence"
    evidence.mkdir(exist_ok=True)
    root = work / "state"
    config = work / "config"
    registry = build_registry(root / "synthetic", config, mode="synthetic")
    service = Service(root, registry, source="synthetic")
    plan = json.loads((CAND / "fixtures" / "plan-seven.example.json").read_text(encoding="utf-8"))
    roles = [entry["participant"] for entry in plan["participants"]]
    expected_cards = len(roles)
    service.bind(role="codex", host="codex-desktop", session_id="c-timing", account="a",
                 workspace="w", host_version="v", transport="self", harness="codex",
                 actor="codex")
    for role in roles:
        if role == "codex":
            continue
        host, session, harness, transport = BINDINGS[role]
        service.bind(role=role, host=host, session_id=session, harness=harness,
                     transport="synthetic", evidence=binding_payload(role, host, session, harness,
                                                                       "synthetic")["evidence"],
                     verified=True, account="a", workspace="pilot-workspace",
                     host_version="0.2.2-rc.5", actor="codex")
    task = service.create_task(title="timing seven", plan=plan["participants"],
                               allow_multiple=True)["task"]["task_id"]
    service.dispatch(task_id=task, roles=[role for role in roles if role != "dsh"])
    board, board_port = start_board(root, config)
    win_port = free_port()
    win = start_window(board_port, task, win_port, evidence)
    profile = work / "edge-profile"
    debug_port = free_port()
    edge = subprocess.Popen([EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
                             f"--remote-debugging-port={debug_port}",
                             "--remote-allow-origins=*",
                             f"--user-data-dir={profile}", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp = CDP(debug_port)
    result = {"runId": os.environ.get("TRISESSION_RUN_ID", ""), "ok": False, "updates": [], "disconnect": {}, "recovery": {},
              "cards": 0, "viewport": {}, "narrow": {}}
    try:
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{win_port}/"})
        time.sleep(2.5)
        cards = cdp.eval("document.querySelectorAll('.agent-card').length")
        result["cards"] = cards
        result["viewport"] = cdp.eval("({w:innerWidth,h:innerHeight,dpr:devicePixelRatio,"
                                      "vw:document.documentElement.clientWidth})")
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 420, "height": 900,
                                                         "deviceScaleFactor": 2,
                                                         "mobile": False})
        time.sleep(0.8)
        cdp.eval("document.querySelectorAll('details').forEach(detail => { detail.open = true; })")
        result["narrow"] = cdp.eval("({w:innerWidth,dpr:devicePixelRatio,"
                                     "cards:document.querySelectorAll('.agent-card').length,"
                                     "overflow:document.documentElement.scrollWidth>innerWidth})")
        cdp.call("Emulation.clearDeviceMetricsOverride")
        time.sleep(0.5)
        cards = int(cards or 0)
        if cards != expected_cards:
            raise RuntimeError(f"initial cards {cards} != {expected_cards}")

        def read_api():
            url = f"http://127.0.0.1:{board_port}/api/board/snapshot?task={task}&contract=2.2"
            request = urllib.request.Request(url, headers={"X-Board-Token": TOKEN})
            with urllib.request.urlopen(request, timeout=2) as response:
                return json.load(response)["snapshot"]

        def save_step(name, api):
            (evidence / f"{name}-api.json").write_text(json.dumps(api, ensure_ascii=False, indent=2),
                                                       encoding="utf-8")
            (evidence / f"{name}-dom.html").write_text(
                cdp.eval("document.documentElement.outerHTML"), encoding="utf-8")

        def wait_for(predicate, timeout=5.0):
            start = time.monotonic()
            while time.monotonic() - start <= timeout:
                if predicate():
                    return time.monotonic()
                time.sleep(0.05)
            raise RuntimeError("specific window state did not appear before deadline")

        def sees(selector, text):
            return bool(cdp.eval(f"document.querySelector({json.dumps(selector)})?.textContent?.includes({json.dumps(text, ensure_ascii=False)})"))

        def count_cards():
            return cdp.eval("document.querySelectorAll('.agent-card').length")

        def card_roles():
            return cdp.eval("[...document.querySelectorAll('.agent-card')].map(c => c.dataset.agent)")

        expected_refs = [agent["id"] for agent in read_api()["agents"]]
        result["agentRefs"] = card_roles()
        assert result["agentRefs"] == expected_refs and len(set(expected_refs)) == expected_cards

        def measure(name, expect_api, selector, text):
            api = read_api()
            start = time.monotonic()
            assert expect_api(api), name
            end = wait_for(lambda: sees(selector, text))
            result["updates"].append({"change": name, "apiAt": start, "domAt": end,
                                      "seconds": round(end - start, 3)})
            save_step(name, api)

        dsh_card = ".agent-card[data-agent=dsh] .agent-header .status-badge"
        service.dispatch(task_id=task, roles=["dsh"])
        measure("executing", lambda api: api["agents"][1]["activity"]["state"] == "executing",
                dsh_card, "执行中")
        service.timeout(task_id=task, role="dsh")
        try:
            service.stop_confirm(task_id=task, role="dsh", evidence="timing stop",
                                 children_stopped=True, children_evidence="timing children")
        except DomainError as error:
            assert error.code == "stop_unverified", error
        wait_for(lambda: sees(".pause-banner", "已暂停派工"))
        pause_text = cdp.eval("document.querySelector('.pause-banner').textContent")
        assert all(sees(sel, txt) for sel, txt in (
            (".pause-banner", "可能仍在写"), (".pause-reason", "stop_unverified"),
            (".pause-next", "不自动接管")))
        stop_window(win)
        win = start_window(board_port, task, win_port, evidence)
        cdp.call("Page.reload")
        wait_for(lambda: cdp.eval("document.querySelector('.pause-banner')?.textContent") == pause_text)
        save_step("restarted-pause", read_api())

        board.shutdown()
        board.server_close()
        t0 = time.monotonic()
        offline_at = wait_for(lambda: sees("#window-health", "离线") and count_cards() == expected_cards)
        assert cdp.eval("document.querySelector('.pause-banner')?.textContent") == pause_text
        result["disconnect"] = {"offline": True, "seconds": round(offline_at - t0, 3),
                                "cards": count_cards(), "pauseRetained": True}
        (evidence / "offline-dom.html").write_text(cdp.eval("document.documentElement.outerHTML"),
                                                  encoding="utf-8")

        service.timeout(task_id=task, role="kimicode")
        board, recovered_port = start_board(root, config, port=board_port)
        assert recovered_port == board_port
        latest = read_api()
        t0 = time.monotonic()
        assert latest["agents"][2]["activity"]["state"] == "needs-verification"
        kimi_id = latest["agents"][2]["id"]
        kimi_badge = f'.agent-card[data-agent="{kimi_id}"] .agent-header .status-badge'
        recovered_at = wait_for(lambda: sees("#window-health", "在线") and count_cards() == expected_cards
                                and sees(kimi_badge, "待核"))
        result["recovery"] = {"online": True, "seconds": round(recovered_at - t0, 3),
                              "cards": count_cards(), "latestCardState": "needs-verification"}
        save_step("recovery", latest)

        for role in ("dsh", "kimicode"):
            service.adapters.synthetic(role).mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role=role, evidence="timing stop",
                                 children_stopped=True, children_evidence="timing children")
        service.dispatch(task_id=task, roles=["dsh", "kimicode"])
        artifact = work / "synthetic-artifact.md"
        proof = work / "synthetic-evidence.txt"
        artifact.write_text("isolated seven-role timing", encoding="utf-8")
        proof.write_text("isolated acceptance evidence", encoding="utf-8")

        def handback(role):
            no = int(service.branch(task, role)["current_attempt"])
            return service.handback(task_id=task, role=role, attempt_no=no, handback_state="final",
                                    summary="synthetic result", run_no=1,
                                    assertions=[{"name": "done", "passed": True}],
                                    evidence=[{"path": str(proof)}],
                                    artifacts=[{"path": str(artifact)}],
                                    authorized_roots=[str(work)])["receipt"]

        receipt = handback("dsh")
        measure("handed_back", lambda api: any(r["kind"] == "returned"
                for r in api["agents"][1]["receipts"]), dsh_card, "已交回")
        for role in roles:
            item = receipt if role == "dsh" else handback(role)
            service.review(task_id=task, role=role, decision="accept",
                           attempt_no=int(item["attempt_no"]), handback_id=item["receipt_id"])
        service.accept_task(task_id=task)
        measure("accepted", lambda api: api["task"]["stage"]["label"] == "已验收",
                ".current-card .stage-label", "已验收")
        result["ok"] = (count_cards() == expected_cards
                        and result["narrow"]["cards"] == expected_cards
                        and card_roles() == expected_refs
                        and result["narrow"]["w"] == 420
                        and result["narrow"]["dpr"] == 2 and not result["narrow"]["overflow"]
                        and cdp.eval("document.querySelectorAll('.agent-card.is-extension').length") == 0)
        history_results = []
        for shape, reason in (
                ("artifact", "工件缺失或摘要不一致"),
                ("evidence", "交回证据缺失或摘要不一致"),
                ("nested", "嵌套断言证据缺失或摘要不一致"),
                ("intact", None)):
            history_root = work / f"history-{shape}"
            history_root.mkdir()
            history_service, past, top, art, nested, receipts = (
                HistoricalEntrypointsTest()._accepted(history_root)
            )
            if shape == "artifact":
                art.write_bytes(art.read_bytes() + b" changed")
            elif shape == "evidence":
                top.unlink()
            elif shape == "nested":
                nested.write_bytes(nested.read_bytes() + b" changed")
            if reason:
                HistoricalEntrypointsTest()._assert_current_pending(
                    history_service, past, art, top, nested, receipts)
            past_board, past_port = start_board(history_root / "state", history_root / "config")
            try:
                for contract, module in (("2.1", board_window), ("2.2", kimi_board)):
                    for restart in (False, True) if reason else (False,):
                        state = module.WindowState(f"http://127.0.0.1:{past_port}", TOKEN,
                                                   past, 2, contract=contract)
                        server = _Server(("127.0.0.1", 0), module.make_handler(state, False))
                        threading.Thread(target=server.serve_forever, daemon=True).start()
                        try:
                            cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{server.server_address[1]}/"})
                            wait_for(lambda: sees(".current-card .stage-label",
                                                  "当前待核" if reason else "已验收"))
                            if reason:
                                assert sees(".history-verification", reason), (shape, contract)
                            else:
                                assert not sees(".current-card", "当前待核")
                            snapshot, offline, _ = state.snapshot()
                            assert not offline and snapshot["task"]["historyVerification"]["current"] == (
                                "needs_verification" if reason else "accepted")
                            events = history_service.store.events(task_id=past)
                            accepted = sum(event["type"] == "task.accepted" for event in events)
                            assert accepted == 1
                            history_results.append({"shape": shape, "contract": contract,
                                                    "restart": restart, "reason": reason,
                                                    "historicalAcceptanceEvents": accepted})
                            save_step(f"history-{shape}-{contract}-{int(restart)}", snapshot)
                        finally:
                            server.shutdown()
                            server.server_close()
            finally:
                past_board.shutdown()
                past_board.server_close()
        result["history"] = history_results
        (evidence / "window-timing.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (evidence / "window-timing-dom.html").write_text(
            cdp.eval("document.documentElement.outerHTML"), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    except Exception:
        result["ok"] = False
        (evidence / "window-failure-dom.html").write_text(
            cdp.eval("document.documentElement.outerHTML") or "", encoding="utf-8")
        (evidence / "window-timing.json").write_text(json.dumps(result, ensure_ascii=False),
                                                     encoding="utf-8")
        raise
    finally:
        cdp.close()
        edge.terminate()
        try:
            edge.wait(timeout=5)
        except subprocess.TimeoutExpired:
            edge.kill()
        stop_window(win)
        board.shutdown()
        board.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
