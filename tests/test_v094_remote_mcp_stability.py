"""Tests for v0.9.4 remote MCP token TTL, rotation grace, and tools/call diag logs."""
from __future__ import annotations

import contextlib
import hashlib
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.mcp_remote import (
    ACCESS_ROTATION_GRACE_SEC,
    ACCESS_TOKEN_TTL_MAX_SEC,
    ACCESS_TOKEN_TTL_MIN_SEC,
    ACCESS_TOKEN_TTL_SEC,
    RemoteMcpDispatcher,
    RemoteMcpServer,
    RemoteOAuthStore,
    _effective_access_token_ttl_sec,
    _pkce_s256,
)


class _FakeRemoteClient:
    _session = None

    def list_cards(self):
        return {"ok": True, "cards": []}


class RemoteMcpStabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.public_url = "https://demo.ts.net"
        self.resource = f"{self.public_url}/mcp"
        self.redirect_uri = "https://gemini.google.com/oauth/callback"
        self._orig_env = os.environ.get("TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC")
        os.environ.pop("TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC", None)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        if self._orig_env is None:
            os.environ.pop("TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC", None)
        else:
            os.environ["TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC"] = self._orig_env

    def _make_store(self, name: str = "auth.json") -> tuple[RemoteOAuthStore, dict]:
        store = RemoteOAuthStore(
            self.tmp / name,
            expected_role="geminiweb",
            expected_resource=self.resource,
        )
        creds = store.init_credentials()
        return store, creds

    def _issue_initial_pair(self, store: RemoteOAuthStore, creds: dict) -> dict:
        verifier = "v" * 64
        params = {
            "response_type": "code",
            "client_id": creds["clientId"],
            "redirect_uri": self.redirect_uri,
            "code_challenge": _pkce_s256(verifier),
            "code_challenge_method": "S256",
            "state": "st1",
            "resource": self.resource,
        }
        err, validated = store.validate_authorize_params(params)
        self.assertIsNone(err)
        csrf = store.create_csrf(validated)
        st, location, _detail = store.approve_with_pin(csrf, creds["adminPin"])
        self.assertEqual(st, 302)
        code = parse_qs(urlsplit(location).query)["code"][0]
        status, body = store.exchange_token({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": verifier,
            "client_id": creds["clientId"],
            "client_secret": creds["clientSecret"],
        })
        self.assertEqual(status, 200, body)
        return body

    def _refresh(self, store: RemoteOAuthStore, creds: dict, refresh_token: str) -> tuple[int, dict]:
        return store.exchange_token({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": creds["clientId"],
            "client_secret": creds["clientSecret"],
        })

    def test_default_ttl_and_env_clamp_and_fallback(self) -> None:
        self.assertEqual(ACCESS_TOKEN_TTL_SEC, 86400)
        self.assertEqual(ACCESS_TOKEN_TTL_MIN_SEC, 60)
        self.assertEqual(ACCESS_TOKEN_TTL_MAX_SEC, 7 * 24 * 3600)
        self.assertEqual(ACCESS_ROTATION_GRACE_SEC, 600)
        self.assertEqual(_effective_access_token_ttl_sec(), 86400)

        cases = {
            "1": 60,
            "59": 60,
            "60": 60,
            "3600": 3600,
            "604800": 604800,
            "604801": 604800,
            "99999999": 604800,
            "0": 60,
            "-100": 60,
            "abc": 86400,
            "": 86400,
            "   ": 86400,
            "12.5": 86400,
            "1e3": 86400,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                os.environ["TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC"] = raw
                self.assertEqual(_effective_access_token_ttl_sec(), expected)

        os.environ.pop("TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC", None)
        store, creds = self._make_store()
        pair = self._issue_initial_pair(store, creds)
        self.assertEqual(pair["expires_in"], 86400)
        data = json.loads(store.auth_file.read_text(encoding="utf-8"))
        entry = next(t for t in data["tokens"] if t["accessHash"])
        self.assertAlmostEqual(entry["accessExpiresAt"] - entry["issuedAt"], 86400, delta=2)

        os.environ["TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC"] = "120"
        store2, creds2 = self._make_store("auth2.json")
        pair2 = self._issue_initial_pair(store2, creds2)
        self.assertEqual(pair2["expires_in"], 120)

    def test_refresh_rotation_grace_expiry_and_revoke_all(self) -> None:
        store, creds = self._make_store()
        first = self._issue_initial_pair(store, creds)
        old_at = first["access_token"]
        old_rt = first["refresh_token"]
        self.assertTrue(store.verify_access_token(old_at))

        st, second = self._refresh(store, creds, old_rt)
        self.assertEqual(st, 200)
        new_at = second["access_token"]
        new_rt = second["refresh_token"]
        self.assertNotEqual(new_at, old_at)
        self.assertNotEqual(new_rt, old_rt)

        self.assertTrue(store.verify_access_token(old_at))
        self.assertTrue(store.verify_access_token(new_at))

        data = json.loads(store.auth_file.read_text(encoding="utf-8"))
        entries = [t for t in data["tokens"] if t.get("refreshHash")]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["prevAccessHash"], hashlib.sha256(old_at.encode()).hexdigest())
        self.assertLessEqual(entry["prevAccessExpiresAt"], time.time() + ACCESS_ROTATION_GRACE_SEC + 2)
        self.assertGreater(entry["prevAccessExpiresAt"], time.time())

        # Expire only the grace window on disk: old access fails, new access still works.
        entry["prevAccessExpiresAt"] = time.time() - 1
        store.auth_file.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(store.verify_access_token(old_at))
        self.assertTrue(store.verify_access_token(new_at))

        # Rotate again so a fresh prevAccessHash exists, then revoke_all invalidates both immediately.
        st, third = self._refresh(store, creds, new_rt)
        self.assertEqual(st, 200)
        third_at = third["access_token"]
        self.assertTrue(store.verify_access_token(new_at))
        self.assertTrue(store.verify_access_token(third_at))
        store.revoke_all_tokens()
        self.assertFalse(store.verify_access_token(old_at))
        self.assertFalse(store.verify_access_token(new_at))
        self.assertFalse(store.verify_access_token(third_at))

    def test_refresh_grace_capped_by_old_access_expiry(self) -> None:
        store, creds = self._make_store()
        first = self._issue_initial_pair(store, creds)
        old_at = first["access_token"]
        data = json.loads(store.auth_file.read_text(encoding="utf-8"))
        data["tokens"][0]["accessExpiresAt"] = time.time() + 5
        store.auth_file.write_text(json.dumps(data), encoding="utf-8")

        st, _second = self._refresh(store, creds, first["refresh_token"])
        self.assertEqual(st, 200)
        data = json.loads(store.auth_file.read_text(encoding="utf-8"))
        entry = data["tokens"][0]
        self.assertLess(entry["prevAccessExpiresAt"], time.time() + 30)
        self.assertTrue(store.verify_access_token(old_at))

    def test_old_refresh_token_replay_rejected(self) -> None:
        store, creds = self._make_store()
        first = self._issue_initial_pair(store, creds)
        st, second = self._refresh(store, creds, first["refresh_token"])
        self.assertEqual(st, 200)
        self.assertIn("access_token", second)
        st_replay, body_replay = self._refresh(store, creds, first["refresh_token"])
        self.assertEqual(st_replay, 400)
        self.assertEqual(body_replay.get("error"), "invalid_grant")
        # New refresh token is unaffected by old token replay attempt.
        st3, _third = self._refresh(store, creds, second["refresh_token"])
        self.assertEqual(st3, 200)

    def test_mcp_tools_call_diag_log_redacts_args_and_token(self) -> None:
        store, creds = self._make_store()
        pair = self._issue_initial_pair(store, creds)
        token = pair["access_token"]
        secret_arg = "SUPER_SECRET_ARG_9f8e7d6c"
        dispatcher = RemoteMcpDispatcher(role="geminiweb", client=_FakeRemoteClient())
        httpd = RemoteMcpServer(
            ("127.0.0.1", 0),
            public_url=self.public_url,
            oauth_store=store,
            dispatcher=dispatcher,
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            buf = io.StringIO()
            payloads = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "teamup_list_cards",
                        "arguments": {"message": secret_arg, "token": token},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": f"bad name\n{secret_arg}", "arguments": {"x": secret_arg}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": f"tma_{secret_arg}", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "ping status=200 forged=1",
                    "params": {},
                },
            ]
            with contextlib.redirect_stderr(buf):
                for idx, msg in enumerate(payloads):
                    raw = json.dumps(msg).encode("utf-8")
                    conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
                    conn.request("POST", "/mcp", body=raw, headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(raw)),
                        "Authorization": f"Bearer {token}",
                        "Connection": "close",
                    })
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 200)
                    conn.close()
            out = buf.getvalue()
            self.assertIn("mcp_post", out)
            self.assertIn("tool=teamup_list_cards", out)
            self.assertIn("tool=<invalid>", out)
            self.assertRegex(out, r"ms=\d+")
            self.assertNotIn(secret_arg, out)
            self.assertNotIn(token, out)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
