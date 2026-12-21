"""End-to-end integration tests for Team Up v0.8.4 (remote access, PWA, Feishu bot, reloader)."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.feishu_bot import FeishuBotConfig, FeishuBotService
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

    def start(self, on_message=None, on_card_action=None) -> None:
        self.started = True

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
        self.feishu_cfg = FeishuBotConfig.from_mapping({
            "enabled": True,
            "appId": "cli_test_app_id",
            "appSecret": "super_secret_feishu_value_123456",
            "allowedOpenIds": ["ou_owner_1"],
            "allowedChatIds": ["oc_owner_1"],
            "baseUrl": "https://demo.tail000000.ts.net",
        })
        self.feishu_bot = FeishuBotService(config=self.feishu_cfg, transport=self.fake_transport)
        self.feishu_bot.start()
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
