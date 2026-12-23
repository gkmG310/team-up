"""End-to-end integration tests for Team Up v0.8.4 (remote access, PWA, Feishu bot, reloader)."""
from __future__ import annotations

from dataclasses import replace
import gzip
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.feishu_bot import FeishuBotConfig, create_feishu_bot_service
from teamupd.quota_bridge import NoopQuotaProvider, QuotaAndModelBridge
from teamupd.reloader import REQUIRED_SNAPSHOT_FILES, _STAGING_IMPORT_MODULES
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore


class _FakeFeishuTransport:
    def __init__(self) -> None:
        self.cards: list[dict] = []
        self.texts: list[str] = []
        self.started = False
        self.stopped = False

    def start(self, *, on_message, on_card_action) -> tuple[bool, str]:
        self.on_message = on_message
        self.on_card_action = on_card_action
        self.started = True
        return True, "started"

    def stop(self) -> None:
        self.stopped = True

    def send_card(self, target_id: str, card: dict, *, receive_id_type: str = "chat_id") -> tuple[bool, str]:
        self.cards.append({"target_id": target_id, "receive_id_type": receive_id_type, "card": card})
        return True, "ok"

    def send_text(self, target_id: str, text: str, *, receive_id_type: str = "chat_id") -> tuple[bool, str]:
        self.texts.append(text)
        return True, "ok"


class TestV084Integration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_root = self.root / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = LocalWorktreeRuntime()
        self.scheduler = DispatchScheduler(self.store, self.runtime, self.data_root, clis={})
        self.quota_bridge = QuotaAndModelBridge(provider=NoopQuotaProvider())
        self.fake_transport = _FakeFeishuTransport()
        FeishuBotConfig.from_mapping({
            "enabled": True,
            "appId": "cli_test_app_id",
            "appSecret": "super_secret_feishu_value_123456",
            "allowedOpenIds": ["ou_owner_1"],
            "allowedChatIds": ["oc_owner_1"],
            "baseUrl": "https://demo.tail000000.ts.net",
        }, env={}).save(self.data_root)
        self.feishu_bot = create_feishu_bot_service(
            data_root=self.data_root, store=self.store, scheduler=self.scheduler,
            runtime=self.runtime, transport=self.fake_transport,
        )
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=self.quota_bridge,
            static_dir=REPO / "window" / "kimi_vendor",
            port=0,
            cli_token="a" * 64,
            data_root=self.data_root,
            enable_local_lead_cli=False,
            sandbox_mode=False,
            feishu_bot=self.feishu_bot,
        )
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        if self.feishu_bot.config.enabled:
            self.assertTrue(self.feishu_bot.start()[0])
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)
        self.feishu_bot.stop()
        self.scheduler.stop()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8")
            parsed = json.loads(data) if data.startswith("{") else {"raw": data}
            return resp.status, parsed, {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def test_ops_status_redacts_secrets_and_reports_capabilities(self) -> None:
        self.app.remote_access.set_pin("246810")
        self.app.remote_access.configure(enabled=True, allowed_hosts=["demo.tail000000.ts.net"])
        status, payload, _ = self._req("GET", "/api/ops/status", headers={"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)
        blob = json.dumps(payload)
        self.assertNotIn("246810", blob)
        self.assertNotIn("pinHash", blob)
        self.assertNotIn("pinSalt", blob)
        self.assertNotIn("super_secret_feishu_value_123456", blob)
        caps = payload["statusCard"]["capabilities"]
        self.assertTrue(caps["remoteAccess"]["enabled"])
        self.assertTrue(caps["remoteAccess"]["hasPin"])
        self.assertEqual(caps["feishuBot"]["enabled"], True)

    def test_remote_cookie_flow_and_cli_endpoint_denial(self) -> None:
        self.app.remote_access.set_pin("135790")
        self.app.remote_access.configure(enabled=True, allowed_hosts=["demo.tail000000.ts.net"])
        base_hdrs = {
            "Host": "demo.tail000000.ts.net",
            "X-Forwarded-Host": "demo.tail000000.ts.net",
            "X-Forwarded-Proto": "https",
            "Origin": "https://demo.tail000000.ts.net",
        }
        # Unauthenticated remote API call -> 401
        st_unauth, p_unauth, _ = self._req("GET", "/api/ops/status", headers=base_hdrs)
        self.assertEqual(st_unauth, 401)
        self.assertEqual(p_unauth["code"], "remote_auth_required")
        # Pair with PIN -> 200 + HttpOnly/SameSite=Strict/Secure Cookie
        st_pair, p_pair, hdrs_pair = self._req("POST", "/api/auth/pair", body={"pin": "135790"}, headers=base_hdrs)
        self.assertEqual(st_pair, 200)
        self.assertTrue(p_pair["authenticated"])
        set_cookie = hdrs_pair.get("set-cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertIn("Secure", set_cookie)
        cookie_kv = set_cookie.split(";", 1)[0]
        authed_hdrs = {**base_hdrs, "Cookie": cookie_kv}
        # Authenticated remote read succeeds
        st_ok, _, _ = self._req("GET", "/api/ops/status", headers=authed_hdrs)
        self.assertEqual(st_ok, 200)
        # Authenticated remote access to /api/cli/* & /api/mcp/worker/* is unconditionally 403
        for denied_path in ("/api/cli/tasks", "/api/cli/proof?challenge=" + "0" * 64, "/api/mcp/worker/wait"):
            st_deny, p_deny, _ = self._req("GET" if "wait" not in denied_path else "POST", denied_path, headers=authed_hdrs)
            self.assertEqual(st_deny, 403, (denied_path, p_deny))
        # Remote PIN overwrite & configure denied even with a valid remote Cookie (must be tested BEFORE revoke_all!)
        st_pin_deny, p_pin_deny, _ = self._req("POST", "/api/ops/remote-access", body={"action": "set_pin", "pin": "999999"}, headers=authed_hdrs)
        self.assertEqual(st_pin_deny, 403)
        self.assertEqual(p_pin_deny.get("code"), "remote_admin_denied")
        st_cfg_deny, p_cfg_deny, _ = self._req("POST", "/api/ops/remote-access", body={"action": "configure", "enabled": False}, headers=authed_hdrs)
        self.assertEqual(st_cfg_deny, 403)
        self.assertEqual(p_cfg_deny.get("code"), "remote_admin_denied")
        # Remote /api/cli/proof is denied (403) even when Host looks loopback
        st_proof_deny, _, _ = self._req(
            "GET",
            "/api/cli/proof?challenge=" + "0" * 64,
            headers={"Host": f"127.0.0.1:{self.port}", "X-Forwarded-For": "100.64.0.10"},
        )
        self.assertEqual(st_proof_deny, 403)
        # POST /api/auth/status must NOT exist (404)
        st_post_auth, _, _ = self._req("POST", "/api/auth/status", body={}, headers=base_hdrs)
        self.assertEqual(st_post_auth, 404)
        # Unauthenticated GET /api/auth/status does not leak allowedHosts/deviceGeneration/activeSessionCount
        st_pub_auth, p_pub_auth, _ = self._req("GET", "/api/auth/status", headers=base_hdrs)
        self.assertEqual(st_pub_auth, 200)
        self.assertFalse(p_pub_auth["authenticated"])
        self.assertNotIn("allowedHosts", p_pub_auth)
        self.assertNotIn("deviceGeneration", p_pub_auth)
        self.assertNotIn("activeSessionCount", p_pub_auth)
        # Revoke all via remote endpoint invalidates cookie immediately
        st_rev, _, _ = self._req("POST", "/api/ops/remote-access", body={"action": "revoke_all"}, headers=authed_hdrs)
        self.assertEqual(st_rev, 200)
        st_after, _, _ = self._req("GET", "/api/ops/status", headers=authed_hdrs)
        self.assertEqual(st_after, 401)
        # Pair without X-Forwarded-Proto still emits Secure cookie for remote requests
        st_pair2, _, hdrs_pair2 = self._req(
            "POST",
            "/api/auth/pair",
            body={"pin": "135790"},
            headers={"Host": "demo.tail000000.ts.net", "X-Forwarded-Host": "demo.tail000000.ts.net", "Origin": "https://demo.tail000000.ts.net"},
        )
        self.assertEqual(st_pair2, 200)
        self.assertIn("Secure", hdrs_pair2.get("set-cookie", ""))
        # Duplicate proxy header is rejected with 403 even when first is blank
        conn_dup = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn_dup.putrequest("GET", "/api/ops/status")
            conn_dup.putheader("Host", f"127.0.0.1:{self.port}")
            conn_dup.putheader("X-Forwarded-Host", "")
            conn_dup.putheader("X-Forwarded-Host", "demo.tail000000.ts.net")
            conn_dup.endheaders()
            dup_resp = conn_dup.getresponse()
            dup_resp.read()
            self.assertEqual(dup_resp.status, 403)
        finally:
            conn_dup.close()
        # Loopback invalid configure/set_pin returns 400 (not 500)
        st_bad_cfg, _, _ = self._req(
            "POST",
            "/api/ops/remote-access",
            body={"action": "configure", "allowedHosts": ["evil.example.com"]},
            headers={"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_bad_cfg, 400)
        # P2-8: non-bool enabled and non-list allowedHosts must return 400 (no silent coercion/drop)
        for bad_body in (
            {"action": "configure", "enabled": "false"},
            {"action": "configure", "allowedHosts": "demo.tail000000.ts.net"},
        ):
            st_type, _, _ = self._req(
                "POST",
                "/api/ops/remote-access",
                body=bad_body,
                headers={"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_type, 400, bad_body)
        # P2-9: _do_other_write rejects loopback with spoofed proxy headers with 403 (not 501)
        st_put_spoof, _, _ = self._req(
            "PUT",
            "/api/ops/status",
            headers={"Host": f"127.0.0.1:{self.port}", "X-Forwarded-For": "100.64.0.10"},
        )
        self.assertEqual(st_put_spoof, 403)
        # P1-1: open remote SSE stream exits immediately once session is revoked
        st_pair3, _, hdrs_pair3 = self._req("POST", "/api/auth/pair", body={"pin": "135790"}, headers=base_hdrs)
        self.assertEqual(st_pair3, 200)
        sse_cookie = hdrs_pair3["set-cookie"].split(";", 1)[0]
        sse_closed = threading.Event()
        def _read_sse():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                c.request("GET", "/api/events?stream=1", headers={**base_hdrs, "Cookie": sse_cookie})
                r = c.getresponse()
                while True:
                    chunk = r.read(256)
                    if not chunk:
                        break
            finally:
                c.close()
                sse_closed.set()
        sse_t = threading.Thread(target=_read_sse, daemon=True)
        sse_t.start()
        import time
        time.sleep(0.2)
        self.app.remote_access.revoke_all_sessions()
        self.app.broadcaster.notify_live_progress()
        self.assertTrue(sse_closed.wait(timeout=3.0), "SSE stream must terminate after revoke_all")

    def _raw_get(self, path: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers=dict(headers or {}))
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        finally:
            conn.close()

    def test_static_gzip_compression_and_light_remote_pair(self) -> None:
        js_path = REPO / "window" / "kimi_vendor" / "workbench.js"
        raw_js = js_path.read_bytes()

        st, hdrs, gz_body = self._raw_get("/workbench.js", {"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-encoding"), "gzip")
        self.assertIn("Accept-Encoding", hdrs.get("vary", ""))
        self.assertEqual(hdrs.get("cache-control"), "no-cache")
        self.assertRegex(hdrs.get("etag", ""), r'^"[0-9a-f]{16}"$')
        self.assertEqual(int(hdrs["content-length"]), len(gz_body))
        self.assertEqual(gzip.decompress(gz_body), raw_js)
        self.assertLess(len(gz_body) / len(raw_js), 0.35)
        self.assertGreaterEqual(len(self.app._gzip_cache), 1)

        st_q0, h_q0, body_q0 = self._raw_get("/workbench.js", {"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(st_q0, 200)
        self.assertNotIn("content-encoding", h_q0)
        self.assertIn("Accept-Encoding", h_q0.get("vary", ""))
        self.assertEqual(body_q0, raw_js)

        st_no, h_no, body_no = self._raw_get("/workbench.js")
        self.assertEqual(st_no, 200)
        self.assertNotIn("content-encoding", h_no)
        self.assertIn("Accept-Encoding", h_no.get("vary", ""))
        self.assertEqual(hdrs.get("etag"), h_no.get("etag"))
        self.assertEqual(body_no, raw_js)

        etag = h_no["etag"]
        for inm in (etag, f"W/{etag}", f'"0000000000000000", W/{etag}, "ffffffffffffffff"'):
            st_304, h_304, body_304 = self._raw_get("/workbench.js", {"If-None-Match": inm})
            self.assertEqual(st_304, 304)
            self.assertEqual(body_304, b"")
            self.assertEqual(h_304.get("etag"), etag)
            self.assertEqual(h_304.get("cache-control"), "no-cache")
            self.assertIn("Accept-Encoding", h_304.get("vary", ""))

        from teamupd.server import _accepts_gzip
        self.assertTrue(_accepts_gzip("br, gzip;q=1.0"))
        self.assertFalse(_accepts_gzip("gzip;q=0.0"))
        self.assertFalse(_accepts_gzip("br, deflate"))

        self.app.remote_access.set_pin("135790")
        self.app.remote_access.configure(enabled=True, allowed_hosts=["demo.tail000000.ts.net"])
        remote_hdrs = {
            "Host": "demo.tail000000.ts.net",
            "X-Forwarded-Host": "demo.tail000000.ts.net",
            "X-Forwarded-Proto": "https",
            "Origin": "https://demo.tail000000.ts.net",
        }
        for p in ("/", "/index.html"):
            st_r, h_r, pair_html = self._raw_get(p, remote_hdrs)
            self.assertEqual(st_r, 200)
            self.assertLess(len(pair_html), 4096)
            self.assertIn("Accept-Encoding", h_r.get("vary", ""))
            self.assertIn(b"remote-pair.js", pair_html)
            self.assertIn(b'id="remote-auth-form"', pair_html)
            self.assertNotIn(b"workbench.js", pair_html)
            self.assertNotIn(b"app.js", pair_html)
            self.assertNotIn(b"snapshot.js", pair_html)

        st_pair, p_pair, h_pair = self._req("POST", "/api/auth/pair", body={"pin": "135790"}, headers=remote_hdrs)
        self.assertEqual(st_pair, 200)
        self.assertTrue(p_pair["authenticated"])
        cookie_kv = h_pair["set-cookie"].split(";", 1)[0]
        authed_hdrs = {**remote_hdrs, "Cookie": cookie_kv}
        st_full, _, full_html = self._raw_get("/", authed_hdrs)
        self.assertEqual(st_full, 200)
        self.assertIn(b"workbench.js", full_html)
        self.assertIn(b'id="teamup-workbench"', full_html)

        st_loc, _, loc_html = self._raw_get("/", {"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(st_loc, 200)
        self.assertIn(b"workbench.js", loc_html)
        self.assertIn(b'id="teamup-workbench"', loc_html)

    def test_store_event_forwards_to_feishu_bot_redacted(self) -> None:
        self.app._on_store_event({
            "kind": "ready_to_accept",
            "taskRef": "TASK-DEMO1",
            "title": "Demo sk-secret1234567890abcd",
            "summary": "First line ok cli_token=abcdef123456",
        })
        self.assertGreaterEqual(len(self.fake_transport.cards), 1)
        card_blob = json.dumps(self.fake_transport.cards[0], ensure_ascii=False)
        self.assertNotIn("sk-secret1234567890abcd", card_blob)
        self.assertNotIn("abcdef123456", card_blob)

    def test_feishu_production_assembly_dispatch_approval_and_terminal_events(self) -> None:
        project = self.store.create_project(name="Feishu", workspace_path=str(self.root / "repo"))
        project_id = project["project_id"]
        identity = {"open_id": "ou_owner_1", "chat_id": "oc_owner_1"}

        def command(text: str, **overrides) -> dict:
            return self.fake_transport.on_message({**identity, "text": text, **overrides})

        def strict_run(title: str) -> dict:
            return self.store.create_run(
                project_id=project_id, title=title, approval_mode="strict",
                cards=[{"cardId": "c1", "title": title, "paths": [f"{title}.py"],
                        "eligibleRoles": ["opencode"], "maxAttempts": 1}],
            )

        def latest_card(label: str, task_ref: str) -> list[dict]:
            card = self.fake_transport.cards[-1]["card"]
            self.assertTrue(card["header"]["title"]["content"].startswith(f"[{label}] "))
            self.assertIn(f"任务编号：{task_ref}", json.dumps(card, ensure_ascii=False))
            return card["elements"][-1]["actions"]

        def finish(ref: str, *, passed: bool) -> None:
            job = self.store.claim_next_dispatch(available_roles={"opencode"})
            self.assertIsNotNone(job)
            self.assertEqual(job["taskRef"], ref)
            self.store.finish_dispatch(job["dispatchId"], passed=passed, summary="完成",
                                       commit_sha="b" * 40 if passed else "")
            self.assertEqual(self.store.get_run_detail(ref)["status"], "ready_to_accept" if passed else "failed")

        ready = strict_run("ready")
        ready_ref = ready["taskRef"]
        approval, rejection, link = latest_card("待批准", ready_ref)
        self.assertEqual(approval["value"]["targetId"], ready["startRequestId"])
        self.assertEqual(rejection["value"]["targetId"], ready["startRequestId"])
        self.assertEqual(self.fake_transport.cards[-1]["target_id"], identity["chat_id"])

        # Use the card's exact request target against a real loopback workbench server.
        url = urlsplit(link["url"])
        self.assertEqual((url.scheme, url.hostname), ("https", "demo.tail000000.ts.net"))
        http_status, _, headers = self._req("GET", f"{url.path}?{url.query}")
        self.assertEqual(http_status, 200)
        self.assertIn("text/html", headers["content-type"])

        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"opencode"}))
        denied = self.fake_transport.on_card_action({**identity, **approval["value"], "open_id": "ou_stranger"})
        self.assertEqual(denied["reason"], "unauthorized")
        self.scheduler._wake.clear()
        approve_click = {**identity, **approval["value"]}
        stale_click = {**approve_click, "targetId": "req-stale", "actionId": "act-stale"}
        self.assertIn("不匹配", self.fake_transport.on_card_action(stale_click)["reply"])
        self.assertEqual(self.store.get_run_detail(ready_ref)["status"], "pending_approval")
        self.assertTrue(self.fake_transport.on_card_action(approve_click)["ok"])
        self.assertTrue(self.scheduler._wake.is_set())
        self.assertTrue(self.fake_transport.on_card_action(approve_click)["deduplicated"])
        self.assertFalse(self.fake_transport.on_card_action({**identity, **rejection["value"]})["ok"])
        self.assertEqual(self.store.get_run_detail(ready_ref)["status"], "running")
        finish(ready_ref, passed=True)
        self.assertEqual(len(latest_card("待验收", ready_ref)), 1)

        failed = strict_run("failed")
        failed_ref = failed["taskRef"]
        latest_card("待批准", failed_ref)
        status = command("/status")["reply"]
        self.assertIn("运行中 0 · 待批准 1 · 待验收 1", status)
        tasks = command("/tasks")["reply"]
        self.assertIn(f"{failed_ref} · 待批准 · failed", tasks)
        self.assertIn(f"{ready_ref} · 待验收 · ready", tasks)
        self.assertFalse(command(f"/approve {ready_ref}")["ok"])
        self.assertIn("未找到", command("/approve req-missing")["reply"])
        self.assertTrue(command(f"/approve {failed['startRequestId']}")["ok"])
        self.assertFalse(command(f"/approve {failed_ref}")["ok"])
        self.assertIn("运行中 1 · 待批准 0 · 待验收 1", command("/status", event_id="msg-status-2")["reply"])
        finish(failed_ref, passed=False)
        self.assertEqual(len(latest_card("任务失败", failed_ref)), 1)

        events, _, _, _ = self.store.list_events_page(project_id=project_id)
        failed_event = next(ev for ev in events if ev["taskId"] == failed_ref and ev["meta"].get("status") == "failed")
        self.assertTrue(self.feishu_bot.handle_teamup_event(failed_event)["deduplicated"])
        count = len(self.fake_transport.cards)
        self.store.retry_card(failed_ref, card_id="c1")
        finish(failed_ref, passed=False)
        self.assertEqual(len(self.fake_transport.cards), count + 1)
        latest_card("任务失败", failed_ref)

        for task_ref in (ready_ref, failed_ref):
            before = len(self.fake_transport.cards)
            self.store.save_run_review_result(task_ref, {"blocksRelease": True, "summary": "发现阻断"})
            self.assertEqual(len(self.fake_transport.cards), before + 1)
            self.assertEqual(len(latest_card("审查阻断", task_ref)), 1)

        self.assertFalse(command("/dispatch missing-project demo")["ok"])
        dispatch_project = self.store.create_project(name="Dispatch", workspace_path=str(self.root / "dispatch"))
        dispatch_cmd = f"/dispatch {dispatch_project['project_id']} 操作说明"
        self.store.set_setting("approval_policy", "strict")
        self.scheduler._wake.clear()
        dispatched = command(dispatch_cmd, event_id="msg-dispatch-1")
        self.assertTrue(dispatched["ok"], dispatched)
        self.assertTrue(self.scheduler._wake.is_set())
        dispatched_ref = dispatched["reply"].split()[-1]
        self.assertEqual(self.store.get_run_detail(dispatched_ref)["status"], "pending_approval")
        _, reject_button, _ = latest_card("待批准", dispatched_ref)
        self.assertTrue(self.fake_transport.on_card_action({**identity, **reject_button["value"]})["ok"])
        self.assertEqual(self.store.get_run_detail(dispatched_ref)["status"], "cancelled")
        self.assertTrue(command(dispatch_cmd, event_id="msg-dispatch-1")["deduplicated"])
        reject_ref = strict_run("reject")["taskRef"]
        self.assertTrue(command(f"/reject {reject_ref}")["ok"])
        self.assertFalse(command(f"/reject {reject_ref}", event_id="msg-reject-2")["ok"])
        self.assertEqual(self.store.get_run_detail(reject_ref)["status"], "cancelled")

        self.feishu_bot.stop()
        count = len(self.fake_transport.cards)
        strict_run("stopped")
        self.assertEqual(len(self.fake_transport.cards), count)

        for enabled in (True, False):
            transport = _FakeFeishuTransport()
            bot = create_feishu_bot_service(
                data_root=self.data_root, store=self.store, scheduler=self.scheduler, runtime=self.runtime,
                config=replace(self.feishu_bot.config, enabled=enabled), transport=transport,
            )
            self.app.feishu_bot = bot
            strict_run(f"inactive-{enabled}")
            self.assertFalse(transport.started)
            self.assertEqual(transport.cards, [])

    def test_feishu_verbatim_dispatch_and_cross_restart_replay(self) -> None:
        project = self.store.create_project(name="Verbatim", workspace_path=str(self.root / "verbatim-repo"))
        pid = project["project_id"]
        self.store.set_setting("approval_policy", "strict")
        identity = {"open_id": "ou_owner_1", "chat_id": "oc_owner_1"}
        prompt = (
            "请实现导出功能，以下为参考代码：\n```python\nprint('keep me')\n```\n"
            + "边界条件说明与验收细节补充。\n" * 40
            + "DO NOT edit app.py"
        )
        self.assertGreater(len(prompt), 510)

        r1 = self.fake_transport.on_message({
            **identity, "message_id": "om_verbatim_1", "event_id": "ev_verbatim_1",
            "text": f"/dispatch {pid} {prompt}",
        })
        self.assertTrue(r1["ok"], r1)
        before = len(self.store.list_runs())
        run = next(r for r in self.store.list_runs() if r["title"].startswith("请实现导出功能"))
        detail = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail["scope"], prompt)
        self.assertEqual(detail["cards"][0]["summary"], prompt)

        # Reject the task, then rebuild a brand-new bot service against the same store (cross-restart).
        reject_ref = detail["startRequestId"]
        self.assertTrue(self.fake_transport.on_card_action({
            **identity, "action": "reject", "targetId": reject_ref, "actionId": "act-rej-verbatim",
        })["ok"])
        self.assertEqual(self.store.get_run_detail(run["taskRef"])["status"], "cancelled")
        self.feishu_bot.stop()

        transport2 = _FakeFeishuTransport()
        bot2 = create_feishu_bot_service(
            data_root=self.data_root, store=self.store, scheduler=self.scheduler,
            runtime=self.runtime, transport=transport2,
        )
        self.assertTrue(bot2.start()[0])
        try:
            replay = transport2.on_message({
                **identity, "message_id": "om_verbatim_1", "event_id": "ev_verbatim_1",
                "text": f"/dispatch {pid} {prompt}",
            })
            self.assertTrue(replay["ok"], replay)
            self.assertEqual(len(self.store.list_runs()), before)

            fresh = transport2.on_message({
                **identity, "message_id": "om_verbatim_2", "event_id": "ev_verbatim_2",
                "text": f"/dispatch {pid} {prompt}",
            })
            self.assertTrue(fresh["ok"], fresh)
            self.assertEqual(len(self.store.list_runs()), before + 1)
        finally:
            bot2.stop()

    def test_feishu_stale_generation_callbacks_and_repeat_start(self) -> None:
        bot = self.feishu_bot
        transport = self.fake_transport
        old_on_message = transport.on_message
        old_on_card_action = transport.on_card_action
        gen = bot._state_gen

        self.assertEqual(bot.start(), (True, "already_running"))
        self.assertEqual(bot._state_gen, gen)

        bot.stop()
        self.assertEqual(bot.start(), (True, "started"))
        self.assertNotEqual(bot._state_gen, gen)

        project = self.store.create_project(name="P12Int", workspace_path=str(self.root / "repo-p12"))
        approval = self.store.create_run(
            project_id=project["project_id"], title="集成审批", scope="s",
            cards=[{"cardId": "c1", "title": "t", "summary": "s", "paths": ["src/int.py"]}],
            artifact_type="consult", approval_mode="strict", request_id="req-int-p12",
        )
        identity = {"open_id": "ou_owner_1", "chat_id": "oc_owner_1"}
        msg_payload = {**identity, "message_id": "om_int_reuse", "text": "/status"}
        card_payload = {
            **identity, "actionId": "act_int_reuse", "action": "approve",
            "targetId": approval["startRequestId"], "taskRef": approval["taskRef"],
        }
        before_runs = len(self.store.list_runs())
        for stale in (
            old_on_message(dict(msg_payload)),
            old_on_card_action(dict(card_payload)),
        ):
            self.assertFalse(stale["accepted"], stale)
            self.assertEqual(stale["reason"], "stale_connection_generation")
        self.assertEqual(len(self.store.list_runs()), before_runs)
        self.assertEqual(self.store.get_run_detail(approval["taskRef"])["status"], "pending_approval")

        self.assertTrue(transport.on_message(dict(msg_payload))["accepted"])
        fresh_card = transport.on_card_action(dict(card_payload))
        self.assertTrue(fresh_card["ok"], fresh_card)
        self.assertEqual(self.store.get_run_detail(approval["taskRef"])["status"], "running")

    def test_reloader_declares_v084_snapshot_files(self) -> None:
        for rel in (
            "src/teamupd/remote_access.py",
            "src/teamupd/feishu_bot.py",
            "window/kimi_vendor/manifest.json",
            "window/kimi_vendor/sw.js",
            "window/kimi_vendor/mobile.css",
        ):
            self.assertIn(Path(rel), REQUIRED_SNAPSHOT_FILES)
        self.assertIn("teamupd.remote_access", _STAGING_IMPORT_MODULES)
        self.assertIn("teamupd.feishu_bot", _STAGING_IMPORT_MODULES)


if __name__ == "__main__":
    unittest.main()
