"""Team up v2.4.0 控制台与真实 BoardApp 端到端集成与对抗回归测试。"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
sys.path.insert(0, str(IMPL / "tests"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.board import BoardApp, _Handler  # noqa: E402
from trisession.core import Service  # noqa: E402
from setup_case import BINDINGS, binding_payload  # noqa: E402


def _load_teamup_board():
    spec = importlib.util.spec_from_file_location("teamup_board", IMPL / "window" / "teamup_board.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _edge_path() -> str | None:
    return next((p for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)


class _LoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class TeamupV24IntegrationTest(unittest.TestCase):
    def test_readonly_security_and_exclusive_port(self) -> None:
        mod = _load_teamup_board()
        for rel in ("index.html", "styles.css", "app.js", "sample-data.js", "CHANGELOG.md", "THIRD-PARTY-NOTICES.md"):
            self.assertTrue((IMPL / "window" / "teamup_v24" / rel).is_file(), rel)
        for bad in (
            "http://example.com:8765",
            "http://user:pass@127.0.0.1:8765",
            "ftp://127.0.0.1:8765",
            "http://127.0.0.1:8765/api?x=1",
            "http://127.0.0.1:8765/#frag",
            "http://127.0.0.1:notaport",
        ):
            with self.assertRaises(ValueError, msg=bad):
                mod.validate_loopback_url(bad)

        # 上游畸形/重定向桩
        upstream_mode = {"kind": "redirect"}

        class BadUpstream(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if upstream_mode["kind"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://example.com/steal")
                    self.end_headers()
                else:
                    body = b"\xff\xfe not-json"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        bad_up = _LoopbackServer(("127.0.0.1", 0), BadUpstream)
        threading.Thread(target=bad_up.serve_forever, daemon=True).start()

        server = mod._ExclusiveLoopbackServer(
            ("127.0.0.1", 0),
            mod.make_handler(f"http://127.0.0.1:{bad_up.server_address[1]}", "upstream-tok", ui_token="ui-secret"),
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            # Windows 排他端口：第二实例绑定同端口必失败
            if os.name == "nt":
                with self.assertRaises(OSError):
                    dup = mod._ExclusiveLoopbackServer(("127.0.0.1", port), BaseHTTPRequestHandler)
                    dup.server_close()

            # 所有非 GET/HEAD 方法（含 PATCH/OPTIONS/TRACE）必须 405 JSON + Allow: GET, HEAD
            for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request(method, "/api/board/snapshot")
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 405, method)
                self.assertEqual(resp.getheader("Allow"), "GET, HEAD")
                self.assertFalse(body["ok"])
                conn.close()

            # HEAD 静态入口返回 200 及安全响应头
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("HEAD", "/")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
            conn.close()

            # 防 DNS Rebinding：非法 Host 返回 403
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/", headers={"Host": f"evil.example:{port}"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
            conn.close()

            # 静态路径穿越与非白名单文档返回 404
            for forbidden_path in ("/../teamup_board.py", "/CHANGELOG.md", "/THIRD-PARTY-NOTICES.md"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", forbidden_path)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 404, forbidden_path)
                conn.close()

            # 缺少 ui-token 返回 401
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/board/snapshot")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
            conn.close()

            # 上游 302 重定向与畸形非 JSON 均返回 502
            for mode_name in ("redirect", "bad_json"):
                upstream_mode["kind"] = mode_name
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", "/api/board/snapshot", headers={"X-Board-Token": "ui-secret"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 502, mode_name)
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            bad_up.shutdown()
            bad_up.server_close()

    def test_fail_closed_source_cross_task_and_public_ref_mapping(self) -> None:
        mod = _load_teamup_board()
        # 1. 裸 snapshot（无外层 envelope）与缺失 source 字段绝不伪造 synthetic/online
        bare_real = {
            "synthetic": False,
            "source": {"kind": "native-bridge", "connectedToNativeSessions": False},
            "task": {"id": "TASK-11223344"},
            "agents": [{"id": "codex", "activity": {"state": "executing"}}],
        }
        adapted_bare, _ = mod.adapt_snapshot_and_needs(bare_real, {"items": []})
        self.assertEqual(adapted_bare["source"], "real")
        self.assertIs(adapted_bare["snapshot"]["health"]["online"], False)

        missing_src = {"task": {"id": "TASK-11223344"}, "agents": []}
        adapted_missing, _ = mod.adapt_snapshot_and_needs(missing_src, {"items": []})
        self.assertEqual(adapted_missing["source"], "real")
        self.assertIs(adapted_missing["snapshot"]["health"]["online"], False)

        # 2. 跨任务待办绝不错配；伪名 TASK-XXXX 待办正确保留；缓存防止待办清零漂移
        t1 = "T-20261124-010101-aaaaaa"
        t2 = "T-20261124-010202-bbbbbb"
        cache: dict[str, str] = {}
        snap_t2 = {
            "ok": True,
            "source": "synthetic",
            "snapshot": {
                "synthetic": True,
                "source": {"kind": "synthetic"},
                "task": {"id": mod._task_pseudo_id(t2), "title": "task two"},
                "agents": [],
                "messages": [],
            },
        }
        needs_t1_only = {
            "ok": True,
            "items": [
                {"kind": "plan_unconfirmed", "taskId": t1, "role": "codex", "summary": "old task1", "action": "confirm_plan"}
            ],
        }
        # 即便传入 requested_task=t1，快照实际是 t2 时也绝不混入 t1 待办
        s_out, n_out = mod.adapt_snapshot_and_needs(snap_t2, needs_t1_only, requested_task=t1, task_ref_cache=cache)
        self.assertNotEqual(s_out["snapshot"]["task"]["id"], t1.upper())
        self.assertEqual(n_out["count"], 0)

        # TASK-XXXX 伪名待办保留
        pseudo_tid = "TASK-AABBCCDD"
        snap_pseudo = {
            "ok": True,
            "source": "synthetic",
            "snapshot": {
                "synthetic": True,
                "source": {"kind": "synthetic"},
                "task": {"id": pseudo_tid},
                "agents": [],
                "messages": [],
            },
        }
        _, n_pseudo = mod.adapt_snapshot_and_needs(
            snap_pseudo,
            {"ok": True, "items": [{"kind": "paused", "taskId": pseudo_tid, "role": "dsh", "action": "verify_and_resume"}]},
        )
        self.assertEqual(n_pseudo["count"], 1)
        self.assertEqual(n_pseudo["items"][0]["taskId"], "T-AABBCCDD")

        # 稳定缓存：先见到 t2 待办，随后待办清零，taskRef 保持 t2.upper() 不漂移
        s_before, _ = mod.adapt_snapshot_and_needs(
            snap_t2,
            {"ok": True, "items": [{"kind": "plan_unconfirmed", "taskId": t2, "role": "codex", "action": "confirm_plan"}]},
            task_ref_cache=cache,
        )
        s_after, _ = mod.adapt_snapshot_and_needs(snap_t2, {"ok": True, "items": []}, task_ref_cache=cache)
        self.assertEqual(s_before["snapshot"]["task"]["id"], t2.upper())
        self.assertEqual(s_after["snapshot"]["task"]["id"], t2.upper())

        # 3. RCP-/REF-/MSG- 引用前缀映射 + 畸形容器/非 ASCII 数字防呆 + 大写 task 查询归一化
        self.assertEqual(mod.normalize_upstream_task_query("T-20261124-010203-ABCDEF"), "T-20261124-010203-abcdef")
        snap_refs = {
            "ok": True,
            "source": "synthetic",
            "snapshot": {
                "synthetic": True,
                "source": {"kind": "synthetic"},
                "task": {"id": mod._task_pseudo_id(t1)},
                "agents": [{
                    "id": "dsh",
                    "sessionRef": "REF-1234ABCD",
                    "attemptNo": "²",
                    "activity": {"state": "handed_back"},
                    "receipts": [{
                        "kind": "returned",
                        "publicRef": "RCP-99887766",
                        "attemptNo": 2,
                        "evidence": [{"publicRef": "EVD-11223344"}],
                        "artifacts": [{"publicRef": "ART-55667788", "verification": {"comparisonStatus": "match"}}],
                    }],
                }],
                "messages": [{"id": "MSG-AABB1122", "from": "dsh", "to": "codex", "state": "returned", "time": "12:00"}],
            },
        }
        s_ref, _ = mod.adapt_snapshot_and_needs(snap_refs, {"items": []})
        ch = s_ref["snapshot"]["agents"][0]["changes"][0]
        self.assertEqual(ch["ref"], "ART-55667788")
        self.assertEqual(ch["evidenceRef"], "EVD-11223344")
        self.assertEqual(ch["sessionRef"], "MSK-1234ABCD")
        self.assertEqual(s_ref["snapshot"]["agents"][0]["assignment"]["currentAttemptNo"], 2)
        self.assertEqual(s_ref["snapshot"]["messages"][0]["id"], "Q-AABB1122")

        # 畸形容器不抛异常
        s_bad_types, _ = mod.adapt_snapshot_and_needs(
            {"ok": True, "source": "synthetic", "snapshot": {"agents": 123, "messages": "bad"}},
            {"items": 456},
        )
        self.assertEqual(s_bad_types["snapshot"]["agents"], [])

    def test_real_source_never_fabricates_online(self) -> None:
        mod = _load_teamup_board()
        from trisession.admin_auth import get_current_windows_token_identity as _cur_tok, sign_operation_grant
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "state"
            config = Path(raw) / "config"
            config.mkdir(parents=True, exist_ok=True)
            sec = "v24-real-secret"
            lid = "LEDGER-V24-REAL"
            (config / "deployment.json").write_text(json.dumps({
                "deployment_id": "DEP-V24-REAL",
                "ledger_instance_id": lid,
                "state_root": str(root),
                "service_sid": _cur_tok().user_sid or "S-1-5-21-1000-1000-1000-500",
                "allowed_admin_sids": ["S-1-5-21-1000-1000-1000-500"],
                "trusted_issuers": {
                    "v24-issuer": {
                        "fingerprint_sha256": hashlib.sha256(sec.encode("utf-8")).hexdigest(),
                        "key_material": sec,
                        "allowed_roles": ["codex"],
                    }
                },
                "allowed_material_fingerprints": [],
            }), encoding="utf-8")
            service = Service(root, build_registry(root / "real", config, mode="native"),
                              source="real", trusted_config_owners=[_cur_tok().user_sid])

            def _gr(action: str) -> dict:
                _, lg = service._read_live_control_state()
                br = service.binding("codex") or {}
                return sign_operation_grant(
                    secret=sec, issuer_id="v24-issuer", role="codex", action=action,
                    ledger_id=lid, control_generation=lg,
                    binding_generation=str(br.get("generation") or "0"),
                )

            from datetime import datetime, timezone
            service.set_operation_grant(_gr("bind"))
            service.bind(
                role="codex", host="local", session_id="codex-real-v24", account="a",
                workspace=str(root), host_version="1", harness="codex", transport="self", verified=True,
                evidence={"method": "self", "checked_at": datetime.now(timezone.utc).isoformat(),
                          "host": "local", "session_id": "codex-real-v24", "host_version": "1"},
            )
            service.set_operation_grant(_gr("create_task"))
            task = service.create_task(title="real offline check", plan=[{"participant": "codex"}])["task"]["task_id"]
            app = BoardApp(root, config, token="real-tok", mode="native", source="real")
            handler = type("RealBoardHandler", (_Handler,), {"app": app})
            board = _LoopbackServer(("127.0.0.1", 0), handler)
            threading.Thread(target=board.serve_forever, daemon=True).start()
            proxy = _LoopbackServer(
                ("127.0.0.1", 0),
                mod.make_handler(f"http://127.0.0.1:{board.server_address[1]}", "real-tok", default_task=task),
            )
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{proxy.server_address[1]}/api/board/snapshot", timeout=3
                ) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["source"], "real")
                self.assertIs(data["snapshot"]["health"]["online"], False)
                self.assertIs(data["snapshot"]["source"]["connectedToNativeSessions"], False)
            finally:
                proxy.shutdown()
                proxy.server_close()
                board.shutdown()
                board.server_close()

    def test_seven_hosts_end_to_end_live_browser(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright unavailable")
        edge = _edge_path()
        if not edge:
            self.skipTest("Edge unavailable")

        mod = _load_teamup_board()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "state"
            config = Path(raw) / "config"
            config.mkdir(parents=True, exist_ok=True)
            service = Service(root, build_registry(root / "synthetic", config, mode="synthetic"), source="synthetic")
            plan = json.loads((IMPL / "fixtures" / "plan-seven.example.json").read_text(encoding="utf-8"))
            roles = [entry["participant"] for entry in plan["participants"]]
            service.bind(role="codex", host="codex-desktop", session_id="c-v24", account="a",
                         workspace="w", host_version="v", transport="self", harness="codex",
                         evidence=binding_payload("codex", "codex-desktop", "c-v24", "codex", "self")["evidence"],
                         verified=True, actor="codex")
            for role in roles:
                if role == "codex":
                    continue
                host, session, harness, _ = BINDINGS[role]
                service.bind(role=role, host=host, session_id=session, harness=harness,
                             transport="synthetic",
                             evidence=binding_payload(role, host, session, harness, "synthetic")["evidence"],
                             verified=True, account="a", workspace="pilot-workspace",
                             host_version="0.2.2-rc.5", actor="codex")
            created1 = service.create_task(title="Team up v2.4 七端联调", plan=plan["participants"],
                                           allow_multiple=True, require_plan_confirm=True)
            task1 = created1["task"]["task_id"]
            plan_ver1 = int(created1.get("plan_version") or 1)

            token = "synthetic-v24-board-token"
            app = BoardApp(root, config, token=token, mode="synthetic", source="synthetic")
            handler = type("V24BoardHandler", (_Handler,), {"app": app})
            board = _LoopbackServer(("127.0.0.1", 0), handler)
            threading.Thread(target=board.serve_forever, daemon=True).start()
            proxy = _LoopbackServer(
                ("127.0.0.1", 0),
                mod.make_handler(f"http://127.0.0.1:{board.server_address[1]}", token),
            )
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            origin = f"http://127.0.0.1:{proxy.server_address[1]}"
            try:
                # 验证大写 ?task= 查询参数经代理归一化后正常返回 200（不 404）
                with urllib.request.urlopen(f"{origin}/api/board/snapshot?task={task1.upper()}", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)

                with sync_playwright() as p:
                    browser = p.chromium.launch(executable_path=edge, headless=True,
                                                args=["--disable-background-networking", "--no-first-run"])
                    context = browser.new_context(viewport={"width": 1280, "height": 800})
                    page = context.new_page()
                    methods = []
                    urls = []
                    page_errors = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on("request", lambda r: (methods.append(r.method), urls.append(r.url)))

                    page.goto(origin, wait_until="load")
                    page.wait_for_function(
                        "() => document.querySelectorAll('.agent-card').length === 7 && document.querySelector('#health-badge').innerText.includes('在线')",
                        timeout=8000,
                    )
                    body_text = page.locator("body").inner_text()
                    self.assertNotIn("未知端", body_text)
                    for expected_label in ("Codex", "Antigravity", "OpenCode", "DSH", "Kimi Code", "Kimi Work", "Z-Code"):
                        self.assertIn(expected_label, body_text)
                    self.assertNotRegex(body_text, r"\ba\d{2,}\b")
                    self.assertNotIn(token, body_text)
                    self.assertIn("主控: Codex", page.locator("#control-role").inner_text())
                    action = page.locator("#needs-list .need-action").inner_text()
                    self.assertIn(task1.upper(), action)
                    self.assertIn("核对当前计划版本后确认", action)
                    self.assertNotIn("tri task confirm-plan", action)
                    self.assertGreater(page.locator(".online-dot.is-online").count(), 0)

                    # 任务 1 添加本地 Steering 条目
                    page.locator("#composer-input").fill("仅任务一草稿")
                    page.locator("#queue-submit").click()
                    self.assertIn("仅任务一草稿", page.locator("#queue-list").inner_text())

                    # 后端确认任务 1 计划 -> confirm_plan 待办消失，且同任务 Steering 草稿绝不丢失（防 taskRef 漂移）
                    service.confirm_plan(task_id=task1, expected_version=plan_ver1)
                    page.wait_for_function(
                        "() => document.querySelector('#needs-section').hidden",
                        timeout=8000,
                    )
                    self.assertIn("仅任务一草稿", page.locator("#queue-list").inner_text())

                    # 创建任务 2（最新活跃任务变更）-> Steering 自动隔离为空
                    created2 = service.create_task(title="Team up v2.4 第二任务", plan=plan["participants"],
                                                   allow_multiple=True, require_plan_confirm=True)
                    task2 = created2["task"]["task_id"]
                    page.wait_for_function(
                        "(t2) => document.querySelector('#needs-list').innerText.includes(t2)",
                        arg=task2.upper(),
                        timeout=8000,
                    )
                    self.assertNotIn("仅任务一草稿", page.locator("#queue-list").inner_text())

                    # 范围变化失效旧评审，原尝试的历史回执不得覆盖待核状态。
                    service.confirm_plan(task_id=task2, expected_version=created2["plan_version"])
                    artifact_root = Path(raw)
                    handback_evidence = artifact_root / "scope-review.log"
                    handback_evidence.write_bytes(b"fixture")
                    host, session, _, _ = BINDINGS["dsh"]
                    endpoint = {"endpointId": "dsh", "sessionKey": "dsh", "host": host,
                                "sessionId": session, "workspace": "pilot-workspace", "roots": [str(artifact_root)]}
                    claim = service.claim_mcp_task(endpoint=endpoint, task_id=task2)
                    returned = service.submit_mcp_result(
                        endpoint=endpoint, task_id=task2, claim_receipt_id=claim["claimReceiptId"],
                        summary="scope review fixture", assertions=[{"name": "ok", "passed": True}],
                        evidence=[{"path": str(handback_evidence),
                                   "sha256": hashlib.sha256(b"fixture").hexdigest()}],
                    )
                    service.review(task_id=task2, role="dsh", decision="accept", attempt_no=1,
                                   handback_id=returned["receipt"]["receipt_id"])
                    card = page.locator('.agent-card[data-role="dsh"] .status-badge')
                    card.filter(has_text="已评审待终验").wait_for(timeout=8000)
                    service.update_scope(task_id=task2, scope="needs a new review")
                    card.filter(has_text="待核").wait_for(timeout=8000)
                    self.assertNotIn("已评审待终验", card.inner_text())

                    # 关闭上游 board-serve -> 前端保留 7 卡并切离线
                    board.shutdown()
                    board.server_close()
                    page.wait_for_function(
                        "() => document.querySelector('#health-badge').innerText.includes('离线')",
                        timeout=8000,
                    )
                    self.assertEqual(page.locator(".agent-card").count(), 7)
                    self.assertEqual(page.locator(".online-dot.is-online").count(), 0)
                    cold = context.new_page()
                    try:
                        with cold.expect_response("**/api/board/snapshot", timeout=8000) as first:
                            cold.goto(origin, wait_until="load")
                        self.assertEqual(first.value.status, 503)
                        with cold.expect_response("**/api/board/snapshot", timeout=8000):
                            pass  # 第二轮已开始，上一轮失败回退已完成。
                        self.assertEqual(cold.locator(".agent-card").count(), 0)
                        self.assertIn("离线", cold.locator("#health-badge").inner_text())
                    finally:
                        cold.close()
                    self.assertEqual(sorted(set(methods)), ["GET"])
                    self.assertTrue(all(u.startswith(origin) for u in urls))
                    self.assertEqual(page_errors, [])
                    browser.close()
            finally:
                proxy.shutdown()
                proxy.server_close()
                try:
                    board.shutdown()
                    board.server_close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
