"""Murphy's-law tests for Team Up v0.8.2 (geminiweb role & remote Streamable HTTP + OAuth 2.0 MCP gateway)."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd import DEPLOYMENT_ID, VERSION
from teamupd.mcp_remote import (
    REMOTE_TOOL_NAMES,
    RemoteMcpDispatcher,
    RemoteMcpServer,
    RemoteOAuthStore,
    _is_allowed_redirect_uri,
    _pkce_s256,
    main as mcp_remote_main,
)
from teamupd.mcp_worker import SessionInfo, TeamUpSessionClient
from tests.test_v073_mcp_bridge import _Harness


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


def _extract_csrf(html_bytes: bytes) -> str:
    text = html_bytes.decode("utf-8")
    m = re.search(r'name="csrf"\s+value="([^"]+)"', text)
    assert m is not None, f"CSRF token missing in HTML:\n{text}"
    return m.group(1)


def _complete_oauth_flow(
    port: int,
    *,
    client_id: str,
    client_secret: str | None,
    redirect_uri: str,
    pin: str,
    use_basic: bool = False,
) -> tuple[str, str, str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = _pkce_s256(verifier)
    state = secrets.token_urlsafe(12)
    qs = urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": "teamup:worker",
    })
    st, _h, html_body = _http_req(port, "GET", f"/oauth/authorize?{qs}")
    assert st == 200, (st, html_body)
    csrf = _extract_csrf(html_body)
    form = urlencode({"csrf": csrf, "pin": pin}).encode("utf-8")
    st, hdrs, body = _http_req(
        port, "POST", "/oauth/authorize", body=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert st == 302, (st, body)
    loc = hdrs["location"]
    parsed_q = parse_qs(urlsplit(loc).query)
    assert parsed_q["state"][0] == state
    code = parsed_q["code"][0]

    tok_params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    tok_headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if use_basic and client_secret is not None:
        raw_basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
        tok_headers["Authorization"] = f"Basic {raw_basic}"
    else:
        tok_params["client_id"] = client_id
        if client_secret is not None:
            tok_params["client_secret"] = client_secret
    st, _h, tok_body = _http_req(port, "POST", "/oauth/token", body=urlencode(tok_params).encode("utf-8"), headers=tok_headers)
    assert st == 200, (st, tok_body)
    tok = json.loads(tok_body.decode("utf-8"))
    return tok["access_token"], tok["refresh_token"], code, verifier


def _git_commit_repo(repo: Path, msg: str, *add_paths: str) -> str:
    subprocess.run(["git", "-C", str(repo), "add", *add_paths], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", msg], check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


class _RemoteGatewayCtx:
    def __init__(self, harness: _Harness, *, role: str = "geminiweb", allow_localhost_redirect: bool = False) -> None:
        self.harness = harness
        self.role = role
        self.allow_localhost_redirect = allow_localhost_redirect
        self.td = tempfile.TemporaryDirectory()
        self.auth_file = Path(self.td.name) / "remote-mcp-auth.json"
        self.oauth = RemoteOAuthStore(
            self.auth_file,
            allow_localhost_redirect=allow_localhost_redirect,
            expected_role=role,
            expected_resource="https://demo.ts.net/mcp",
        )
        self.creds = self.oauth.init_credentials()
        self.client = TeamUpSessionClient(role=role, session_dir=harness.data_root)
        self.client._session = SessionInfo(port=harness.port, token=harness.app.cli_token)  # type: ignore[attr-defined]
        self.dispatcher = RemoteMcpDispatcher(role=role, client=self.client)
        self.httpd = RemoteMcpServer(
            ("127.0.0.1", 0),
            public_url="https://demo.ts.net",
            oauth_store=self.oauth,
            dispatcher=self.dispatcher,
        )
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_RemoteGatewayCtx":
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.td.cleanup()

    def mcp_call(self, token: str, method: str, params: dict | None = None, req_id: int = 1) -> tuple[int, dict]:
        payload: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        st, _h, data = _http_req(
            self.port, "POST", "/mcp",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        return st, json.loads(data.decode("utf-8"))

    def tool_call(self, token: str, name: str, arguments: dict | None = None) -> tuple[bool, dict]:
        st, resp = self.mcp_call(token, "tools/call", {"name": name, "arguments": arguments or {}})
        assert st == 200, (st, resp)
        assert "result" in resp, resp
        res = resp["result"]
        body = json.loads(res["content"][0]["text"])
        return bool(res.get("isError")), body


class RemoteMcpOAuthSecurityTests(unittest.TestCase):
    def test_version_bumped_to_082(self) -> None:
        self.assertEqual(VERSION, "0.9.4")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V094-LOCAL")

    def test_redirect_uri_allowlist_and_non_loopback_bind_refused(self) -> None:
        for ok_uri in (
            "https://gemini.google.com/callback",
            "https://vertexaisearch.cloud.google.com/oauth-redirect",
            "https://oauth.googleusercontent.com/cb",
            "https://sub.google.com/a",
        ):
            self.assertTrue(_is_allowed_redirect_uri(ok_uri), ok_uri)
        for bad_uri in (
            "https://evil.com/cb",
            "https://google.com.evil.com/cb",
            "https://evil.com\\.google.com/cb",
            "https://gemini.google.com.../cb",
            "https://gemini.google.com:8443/cb",
            "http://gemini.google.com/cb",
            "https://gemini.google.com/cb#frag",
            "https://user:pass@gemini.google.com/cb",
            "http://127.0.0.1:9999/cb",
        ):
            self.assertFalse(_is_allowed_redirect_uri(bad_uri), bad_uri)
        self.assertTrue(_is_allowed_redirect_uri("http://127.0.0.1:9999/cb", allow_localhost=True))

        with tempfile.TemporaryDirectory() as td:
            rc = mcp_remote_main(["serve", "--host", "0.0.0.0", "--public-url", "https://demo.ts.net", "--data-root", td])
            self.assertEqual(rc, 2)

    def test_oauth_discovery_pkce_replay_rotation_dcr_lockout_and_revoke(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            # 1) Unauthenticated /mcp -> 401 with RFC 9728 WWW-Authenticate.
            st, hdrs, _b = _http_req(gw.port, "POST", "/mcp", body=b"{}", headers={"Content-Type": "application/json"})
            self.assertEqual(st, 401)
            self.assertIn("resource_metadata=", hdrs["www-authenticate"])

            # GET /mcp -> 405, healthz -> 200.
            st, hdrs, _b = _http_req(gw.port, "GET", "/mcp")
            self.assertEqual(st, 405)
            self.assertIn("POST", hdrs["allow"])
            st, _h, body = _http_req(gw.port, "GET", "/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["role"], "geminiweb")

            # Discovery metadata endpoints.
            for ep in (
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-authorization-server",
            ):
                st, _h, body = _http_req(gw.port, "GET", ep)
                self.assertEqual(st, 200, ep)
                self.assertIn("https://demo.ts.net", body.decode("utf-8"))

            # Static client secret stored only as hash on disk.
            disk_raw = gw.auth_file.read_text(encoding="utf-8")
            self.assertNotIn(gw.creds["clientSecret"], disk_raw)
            self.assertNotIn(gw.creds["adminPin"], disk_raw)

            # 2) Full static confidential client OAuth + PKCE S256 (client_secret_basic).
            redir = "https://vertexaisearch.cloud.google.com/oauth-redirect"
            access1, refresh1, used_code, used_verifier = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri=redir,
                pin=gw.creds["adminPin"],
                use_basic=True,
            )
            # Replaying used auth code MUST fail.
            st, _h, body = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "authorization_code",
                    "code": used_code,
                    "redirect_uri": redir,
                    "client_id": gw.creds["clientId"],
                    "client_secret": gw.creds["clientSecret"],
                    "code_verifier": used_verifier,
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)

            # Wrong PKCE verifier rejected.
            ver = secrets.token_urlsafe(48)
            qs = urlencode({
                "response_type": "code", "client_id": gw.creds["clientId"], "redirect_uri": redir,
                "code_challenge": _pkce_s256(ver), "code_challenge_method": "S256",
            })
            st, _h, html_b = _http_req(gw.port, "GET", f"/oauth/authorize?{qs}")
            self.assertEqual(st, 200)
            csrf = _extract_csrf(html_b)
            st, hdrs, _b = _http_req(
                gw.port, "POST", "/oauth/authorize",
                body=urlencode({"csrf": csrf, "pin": gw.creds["adminPin"]}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 302)
            bad_code = parse_qs(urlsplit(hdrs["location"]).query)["code"][0]
            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "authorization_code", "code": bad_code, "redirect_uri": redir,
                    "client_id": gw.creds["clientId"], "client_secret": gw.creds["clientSecret"],
                    "code_verifier": secrets.token_urlsafe(48),
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)

            # Refresh token rotation invalidates old refresh token.
            st, _h, body = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "refresh_token", "refresh_token": refresh1,
                    "client_id": gw.creds["clientId"], "client_secret": gw.creds["clientSecret"],
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 200)
            tok2 = json.loads(body.decode("utf-8"))
            self.assertNotEqual(tok2["refresh_token"], refresh1)
            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "refresh_token", "refresh_token": refresh1,
                    "client_id": gw.creds["clientId"], "client_secret": gw.creds["clientSecret"],
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)

            # 3) DCR: non-Google redirect rejected, Google redirect succeeds.
            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/register",
                body=json.dumps({"redirect_uris": ["https://evil.example/cb"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st, 400)
            st, _h, body = _http_req(
                gw.port, "POST", "/oauth/register",
                body=json.dumps({"redirect_uris": ["https://gemini.google.com/oauth/cb"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st, 201)
            dcr_cid = json.loads(body)["client_id"]
            dcr_access, _dcr_ref, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=dcr_cid,
                client_secret=None,
                redirect_uri="https://gemini.google.com/oauth/cb",
                pin=gw.creds["adminPin"],
            )
            st, ping_resp = gw.mcp_call(dcr_access, "ping")
            self.assertEqual(st, 200)
            self.assertEqual(ping_resp["result"], {})

            # 4) Cross-instance revoke MUST immediately invalidate BOTH access & refresh tokens!
            other_proc_store = RemoteOAuthStore(
                gw.auth_file,
                expected_role="geminiweb",
                expected_resource="https://demo.ts.net/mcp",
            )
            self.assertGreaterEqual(other_proc_store.revoke_all_tokens(), 1)
            st, _h, _b = _http_req(
                gw.port, "POST", "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok2['access_token']}"},
            )
            self.assertEqual(st, 401)
            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "refresh_token", "refresh_token": tok2["refresh_token"],
                    "client_id": gw.creds["clientId"], "client_secret": gw.creds["clientSecret"],
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)

            # Cross-instance PIN rotation takes effect immediately on running gateway.
            rotated = other_proc_store.init_credentials(rotate_pin=True)
            self.assertNotEqual(rotated["adminPin"], gw.creds["adminPin"])
            st, _h, html_b = _http_req(gw.port, "GET", f"/oauth/authorize?{qs}")
            csrf = _extract_csrf(html_b)
            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/authorize",
                body=urlencode({"csrf": csrf, "pin": gw.creds["adminPin"]}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 403)

            # 4b) Streamable HTTP: chunked body, JSON-RPC batch, empty batch, notification 202, 413, spoofed X-Forwarded-Host.
            gw.httpd.trust_proxy_headers = True
            st, hdrs, _b = _http_req(
                gw.port, "POST", "/mcp", body=b"{}",
                headers={"Content-Type": "application/json", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "attacker.example"},
            )
            self.assertEqual(st, 401)
            self.assertIn("https://demo.ts.net/", hdrs["www-authenticate"])
            self.assertNotIn("attacker.example", hdrs["www-authenticate"])

            tok_ok, _r, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri=redir,
                pin=rotated["adminPin"],
            )
            batch_bytes = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).encode("utf-8")
            chunked_body = f"{len(batch_bytes):x}\r\n".encode("ascii") + batch_bytes + b"\r\n0\r\n\r\n"
            st, _h, data = _http_req(
                gw.port, "POST", "/mcp", body=chunked_body,
                headers={"Content-Type": "application/json", "Transfer-Encoding": "chunked", "Authorization": f"Bearer {tok_ok}"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(data), [{"jsonrpc": "2.0", "id": 1, "result": {}}])

            st, _h, _d = _http_req(
                gw.port, "POST", "/mcp", body=b"[]",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok_ok}"},
            )
            self.assertEqual(st, 400)

            st, hdrs, data = _http_req(
                gw.port, "POST", "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok_ok}"},
            )
            self.assertEqual(st, 202)
            self.assertEqual(data, b"")

            st, _h, _d = _http_req(
                gw.port, "POST", "/mcp", body=b"x" * (1024 * 1024 + 10),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok_ok}"},
            )
            self.assertEqual(st, 413)

            # 5) Wrong PIN lockout after 5 attempts (429).
            statuses = []
            for _ in range(5):
                st, _h, html_b = _http_req(gw.port, "GET", f"/oauth/authorize?{qs}")
                csrf = _extract_csrf(html_b)
                st, _h, _b = _http_req(
                    gw.port, "POST", "/oauth/authorize",
                    body=urlencode({"csrf": csrf, "pin": "00000000"}).encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                statuses.append(st)
            self.assertEqual(statuses[-1], 429)

    def test_gemini_custom_mcp_redirect_state_csp_and_keepalive_desync(self) -> None:
        self.assertTrue(_is_allowed_redirect_uri("https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc123"))
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            # 1) Keep-alive desync prevention: unconsumed bodies on 404/401 MUST close connection.
            gql_body = b'{"query":"query IntrospectionQuery{__schema{queryType{name} types{name} directives{name}}}"}'
            conn = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
            try:
                conn.request("POST", "/graphql", body=gql_body, headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 404)
                self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
            finally:
                conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
            try:
                conn.request("POST", "/mcp", body=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}', headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 401)
                self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
            finally:
                conn.close()

            st, _h, body = _http_req(gw.port, "GET", "/healthz")
            self.assertEqual(st, 200, body)

            # 2) Full OAuth flow with Google custom MCP /r/<id> redirect + 1100-char state + CSP form-action.
            redir = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-5537f9c601f655564c084fa9"
            verifier = secrets.token_urlsafe(48)
            challenge = _pkce_s256(verifier)
            long_state = "S" * 1100
            qs = urlencode({
                "response_type": "code",
                "client_id": gw.creds["clientId"],
                "redirect_uri": redir,
                "scope": "teamup:worker",
                "resource": "https://demo.ts.net/mcp",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": long_state,
            })
            st, hdrs, html_body = _http_req(gw.port, "GET", f"/oauth/authorize?{qs}")
            self.assertEqual(st, 200, html_body)
            csp = hdrs.get("content-security-policy", "")
            self.assertIn("default-src 'none'", csp)
            self.assertIn("base-uri 'none'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertNotIn("form-action", csp)
            csrf = _extract_csrf(html_body)
            st, hdrs, body = _http_req(
                gw.port, "POST", "/oauth/authorize",
                body=urlencode({"csrf": csrf, "pin": gw.creds["adminPin"]}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 302, (st, body))
            loc_q = parse_qs(urlsplit(hdrs["location"]).query)
            self.assertEqual(loc_q["state"][0], long_state)
            code = loc_q["code"][0]

            st, _h, tok_body = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redir,
                    "client_id": gw.creds["clientId"],
                    "client_secret": gw.creds["clientSecret"],
                    "code_verifier": verifier,
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 200, tok_body)
            tok = json.loads(tok_body.decode("utf-8"))["access_token"]
            st, ping_resp = gw.mcp_call(tok, "ping")
            self.assertEqual(st, 200)
            self.assertEqual(ping_resp["result"], {})

            # 3) Negative cases for /r/ prefix and oversized state.
            for bad_redir in (
                "https://oauth-redirect.googleusercontent.com/r/",
                "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc?evil=1",
                "https://oauth-redirect.googleusercontent.com/r/foo/bar",
                "https://oauth-redirect.googleusercontent.com/r/..",
                "https://oauth-redirect.googleusercontent.com/r/a.b",
            ):
                err, _ = gw.oauth.validate_authorize_params({
                    "response_type": "code",
                    "client_id": gw.creds["clientId"],
                    "redirect_uri": bad_redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "ok",
                })
                self.assertEqual(err, "invalid_redirect_uri", bad_redir)

            err_state, _ = gw.oauth.validate_authorize_params({
                "response_type": "code",
                "client_id": gw.creds["clientId"],
                "redirect_uri": redir,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "X" * 4097,
            })
            self.assertEqual(err_state, "invalid_request")

            # B-P2-2: control chars or >8192 percent-encoded bytes in state must be rejected.
            for bad_state in ("ok\r\nX-Evil: 1", "ok\x00bad", "\U0001f600" * 1000):
                err_bs, _ = gw.oauth.validate_authorize_params({
                    "response_type": "code",
                    "client_id": gw.creds["clientId"],
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": bad_state,
                })
                self.assertEqual(err_bs, "invalid_request", repr(bad_state[:24]))

            # B-P1-1 & B-P1-2: non-form JSON body to /oauth/authorize must never leak raw PIN/CSRF,
            # and CRLF / non-ASCII diagnostic values are safely escaped without crashing.
            import io
            from unittest import mock

            secret_pin = "87654321"
            secret_csrf = "RAW_CSRF_SHOULD_NEVER_LOG_12345"
            stderr_buf = io.StringIO()
            with mock.patch("sys.stderr", stderr_buf):
                st_json, _hj, _bj = _http_req(
                    gw.port, "POST", "/oauth/authorize",
                    body=json.dumps({"csrf": secret_csrf, "pin": secret_pin}).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
            self.assertEqual(st_json, 400)
            logged = stderr_buf.getvalue()
            self.assertNotIn(secret_pin, logged)
            self.assertNotIn(secret_csrf, logged)
            self.assertIn("has_csrf=False", logged)
            self.assertIn("has_pin=False", logged)
            self.assertNotIn("\r", logged)

            # B-P2-1: blank Transfer-Encoding or Content-Length headers fail closed with 400 + Connection: close.
            for bad_hdrs in (
                {"Transfer-Encoding": " ", "Content-Length": "2"},
                {"Content-Length": " "},
            ):
                conn_b = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=5)
                try:
                    conn_b.putrequest("POST", "/oauth/authorize", skip_accept_encoding=True)
                    for hk, hv in bad_hdrs.items():
                        conn_b.putheader(hk, hv)
                    conn_b.endheaders(b"{}" if "2" in bad_hdrs.values() else b"")
                    resp_b = conn_b.getresponse()
                    resp_b.read()
                    self.assertEqual(resp_b.status, 400, bad_hdrs)
                    self.assertIn("close", (resp_b.getheader("Connection") or "").lower(), bad_hdrs)
                finally:
                    conn_b.close()

            # Explicit redirect list without /r/ sentinel still rejects /r/<id>.
            with tempfile.TemporaryDirectory() as td:
                strict_store = RemoteOAuthStore(
                    Path(td) / "auth.json",
                    expected_role="geminiweb",
                    expected_resource="https://demo.ts.net/mcp",
                )
                strict_creds = strict_store.init_credentials(redirect_uris=["https://vertexaisearch.cloud.google.com/oauth-redirect"])
                err_strict, _ = strict_store.validate_authorize_params({
                    "response_type": "code",
                    "client_id": strict_creds["clientId"],
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "ok",
                })
                self.assertEqual(err_strict, "invalid_redirect_uri")


class RemoteMcpWorkspaceE2ETests(unittest.TestCase):
    def test_full_code_loop_and_nonblocking_wait(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            # Seed a real Python file + sensitive file in repo.
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "app.py").write_text("def greet():\n    return 'old'\n", encoding="utf-8")
            (harness.repo / ".env").write_text("SECRET_KEY=super-secret-value\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed src/app.py", "src/app.py")

            tok, _ref, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )

            # Initialize + tools/list (9 tools).
            st, init_resp = gw.mcp_call(tok, "initialize", {"protocolVersion": "2025-03-26"})
            self.assertEqual(st, 200)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
            st, list_resp = gw.mcp_call(tok, "tools/list")
            self.assertEqual(st, 200)
            names = tuple(t["name"] for t in list_resp["result"]["tools"])
            self.assertEqual(names, REMOTE_TOOL_NAMES)

            # Empty queue with timeout_sec=0 returns immediately (<1s).
            t0 = time.monotonic()
            is_err, wait_empty = gw.tool_call(tok, "teamup_wait_for_card", {"timeout_sec": 0, "auto_claim": True})
            self.assertFalse(is_err)
            self.assertFalse(wait_empty["claimed"])
            self.assertTrue(wait_empty["timeout"])
            self.assertLess(time.monotonic() - t0, 2.0)

            # Create a code card assigned to geminiweb with verifyCommands.
            run = harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/app.py"],
                verify_commands=[{
                    "name": "check_greet",
                    "argv": ["python", "-c", "import sys; sys.path.insert(0,'src'); import app; assert app.greet() == 'new'"],
                }],
            )
            is_err, claimed = gw.tool_call(tok, "teamup_wait_for_card", {"timeout_sec": 0, "auto_claim": True})
            self.assertFalse(is_err)
            self.assertTrue(claimed["claimed"])
            did = claimed["card"]["dispatchId"]

            # List files hides .git and .env.
            is_err, listed = gw.tool_call(tok, "teamup_list_files", {"dispatch_id": did})
            self.assertFalse(is_err)
            self.assertIn("src/app.py", listed["files"])
            self.assertFalse(any(p == ".env" or p.startswith(".git") for p in listed["files"]))

            # Read src/app.py.
            is_err, rd = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": did, "path": "src/app.py"})
            self.assertFalse(is_err)
            self.assertIn("return 'old'", rd["content"])

            # Verify fails before edit.
            is_err, vf0 = gw.tool_call(tok, "teamup_run_verify", {"dispatch_id": did})
            self.assertFalse(is_err)
            self.assertFalse(vf0["passed"])

            # Arbitrary extra arguments to teamup_run_verify rejected (-32602).
            st, bad_v = gw.mcp_call(tok, "tools/call", {
                "name": "teamup_run_verify",
                "arguments": {"dispatch_id": did, "commands": ["echo pwn"]},
            })
            self.assertEqual(st, 200)
            self.assertEqual(bad_v["error"]["code"], -32602)

            # Edit security negative controls.
            for bad_path in (
                "README.md", "../outside.txt", ".env", ".env::$DATA", ".git/config", ".git./config",
                "cli-session.json.", "certs/server.pem", "src/app.py:hidden", "CON", "src/NUL.py",
            ):
                is_err, err_obj = gw.tool_call(tok, "teamup_edit_file", {
                    "dispatch_id": did, "path": bad_path, "mode": "write", "content": "boom",
                })
                self.assertTrue(is_err, f"Expected error for {bad_path}, got {err_obj}")

            # expected_count < 0 rejected (-32602 via MCP schema); expected_count=0 OOM expansion blocked BEFORE replace().
            st, neg_resp = gw.mcp_call(tok, "tools/call", {
                "name": "teamup_edit_file",
                "arguments": {
                    "dispatch_id": did, "path": "src/app.py", "mode": "replace",
                    "target": "old", "replacement": "new", "expected_count": -1,
                },
            })
            self.assertEqual(st, 200)
            self.assertEqual(neg_resp["error"]["code"], -32602)

            is_err, e_oom = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/app.py", "mode": "replace",
                "target": "e", "replacement": "X" * 200_000, "expected_count": 0,
            })
            self.assertTrue(is_err)
            self.assertEqual(e_oom["error"], "edit_payload_too_large")

            # Target not found / ambiguous checks.
            is_err, e_nf = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/app.py", "mode": "replace",
                "target": "does_not_exist", "replacement": "x",
            })
            self.assertTrue(is_err)
            self.assertEqual(e_nf["error"], "target_not_found")

            is_err, e_amb = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/app.py", "mode": "replace",
                "target": "e", "replacement": "x", "expected_count": 1,
            })
            self.assertTrue(is_err)
            self.assertEqual(e_amb["error"], "target_ambiguous")

            # Valid edit -> verify passes -> submit settles passed.
            is_err, ed = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/app.py", "mode": "replace",
                "target": "return 'old'", "replacement": "return 'new'",
            })
            self.assertFalse(is_err)
            self.assertEqual(ed["path"], "src/app.py")

            is_err, vf1 = gw.tool_call(tok, "teamup_run_verify", {"dispatch_id": did})
            self.assertFalse(is_err)
            self.assertTrue(vf1["passed"])

            is_err, sub = gw.tool_call(tok, "teamup_submit_card", {
                "dispatch_id": did, "summary": "Updated greet() to return 'new'.", "passed": True,
            })
            self.assertFalse(is_err)
            self.assertTrue(sub.get("ok"))
            self.assertTrue(sub.get("accepted"))
            self.assertTrue(sub.get("settled"))
            self.assertIn("src/app.py", sub.get("changedFiles") or [])
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["status"], "ready_to_accept")

            # Closed lease blocks subsequent fs read.
            is_err, closed_rd = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": did, "path": "src/app.py"})
            self.assertTrue(is_err)
            self.assertEqual(closed_rd["error"], "mcp_lease_not_found")

    def test_cross_role_readonly_and_sensitive_isolation(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            (harness.repo / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
            (harness.repo / "notes.md").write_text("hello readonly\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "add notes", "notes.md")

            tok, _ref, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )

            # Cross-role: kimiwork lease cannot be read by geminiweb.
            harness.create_run(role="kimiwork", artifact_type="consult", paths=[])
            kw_st, kw_claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(kw_st, 200)
            kw_did = kw_claim["card"]["dispatchId"]
            is_err, xrole = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": kw_did, "path": "notes.md"})
            self.assertTrue(is_err)
            self.assertEqual(xrole["error"], "mcp_role_mismatch")

            # Readonly consult card for geminiweb: read works, .env denied, edit & verify denied.
            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])
            is_err, c_claim = gw.tool_call(tok, "teamup_wait_for_card", {"timeout_sec": 0, "auto_claim": True})
            self.assertFalse(is_err)
            g_did = c_claim["card"]["dispatchId"]

            is_err, rd_ok = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": g_did, "path": "notes.md"})
            self.assertFalse(is_err)
            self.assertIn("hello readonly", rd_ok["content"])

            is_err, rd_env = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": g_did, "path": ".env"})
            self.assertTrue(is_err)
            self.assertEqual(rd_env["error"], "sensitive_path_denied")

            is_err, ed_ro = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": g_did, "path": "notes.md", "mode": "write", "content": "nope",
            })
            self.assertTrue(is_err)
            self.assertEqual(ed_ro["error"], "readonly_artifact_write_denied")

            # Best-effort symlink escape check (Windows may require symlink privilege).
            outside = harness.root / "outside-secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")
            link_path = harness.repo / "escape_link.txt"
            try:
                os.symlink(outside, link_path)
            except OSError:
                pass
            else:
                try:
                    is_err, sym_rd = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": g_did, "path": "escape_link.txt"})
                    self.assertTrue(is_err)
                    self.assertIn(sym_rd["error"], ("symlink_path_denied", "path_outside_workspace"))
                finally:
                    try:
                        link_path.unlink()
                    except OSError:
                        pass

            is_err, vf_ro = gw.tool_call(tok, "teamup_run_verify", {"dispatch_id": g_did})
            self.assertTrue(is_err)
            self.assertEqual(vf_ro["error"], "verify_requires_code_worktree")

            # Secret token redaction: echoing bearer/cli tokens does not leak them.
            is_err, echo_res = gw.tool_call(tok, "teamup_heartbeat", {
                "dispatch_id": g_did, "message": f"tok={tok} cli={harness.app.cli_token}",
            })
            self.assertFalse(is_err)
            raw_echo = json.dumps(echo_res)
            self.assertNotIn(tok, raw_echo)
            self.assertNotIn(harness.app.cli_token, raw_echo)

            # Cancelled lease immediately blocks workspace read.
            lease_obj = harness.app.mcp_leases._leases[g_did]
            lease_obj.lease_expires_at = time.time() - 10.0
            is_err, exp_rd = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": g_did, "path": "notes.md"})
            self.assertTrue(is_err)
            self.assertEqual(exp_rd["error"], "mcp_lease_expired")


class RemoteMcpR1RegressionTests(unittest.TestCase):
    def test_p0_1_real_docker_isolation_host_invisible_and_fail_closed(self) -> None:
        from unittest import mock

        from teamupd import mcp_bridge
        from teamupd.docker_verify import probe_docker_verify_runtime, run_isolated_docker_verification
        from teamupd.store import StoreError

        probe = probe_docker_verify_runtime()
        if probe["ok"]:
            with tempfile.TemporaryDirectory() as outer_td:
                outer = Path(outer_td)
                canary_file = outer / "host-canary.txt"
                canary_file.write_text("DO_NOT_LEAK_CANARY", encoding="utf-8")
                wt = outer / "wt"
                wt.mkdir()
                (wt / ".git").mkdir()
                (wt / ".git" / "config").write_text("[core]\n", encoding="utf-8")
                (wt / ".env").write_text("API_KEY=do-not-mount\n", encoding="utf-8")
                (wt / "test_iso.py").write_text(
                    "import os, socket, unittest\n"
                    "class IsoCheck(unittest.TestCase):\n"
                    "    def test_sandbox_boundaries(self):\n"
                    "        self.assertEqual(os.getuid(), 65534)\n"
                    "        self.assertNotIn('TEAMUP_HOST_CANARY_SENTINEL', os.environ)\n"
                    f"        self.assertFalse(os.path.exists({canary_file.as_posix()!r}))\n"
                    "        self.assertFalse(os.path.exists('/workspace/.git'))\n"
                    "        self.assertFalse(os.path.exists('/workspace/.env'))\n"
                    "        with self.assertRaises(OSError):\n"
                    "            open('/workspace/escape.txt', 'w').write('x')\n"
                    "        with self.assertRaises(OSError):\n"
                    "            open('/root_escape.txt', 'w').write('x')\n"
                    "        with self.assertRaises(OSError):\n"
                    "            socket.create_connection(('1.1.1.1', 443), timeout=2)\n"
                    "        with open('/tmp/ok.txt', 'w') as f:\n"
                    "            f.write('ok')\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n",
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"TEAMUP_HOST_CANARY_SENTINEL": "HOST_SECRET_999"}):
                    vres = run_isolated_docker_verification(
                        wt,
                        [{"name": "iso_unittest", "argv": ["python", "-m", "unittest", "test_iso.py"]}],
                        [],
                        is_sensitive_fn=mcp_bridge._is_sensitive_workspace_path,
                    )
                self.assertTrue(vres.ok, f"Isolated verify failed: {vres}")
                self.assertEqual(vres.passed_count, 1)

        # Fail-closed check when Docker unavailable: code card refused, consult card still allowed!
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed a", "src/a.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/a.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])

            with mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(False, "docker_down")):
                claimed = harness.app.mcp_leases.claim_next("geminiweb")
                self.assertTrue(claimed["claimed"])
                self.assertEqual(claimed["card"]["artifactType"], "consult")

                # Even if a code lease already exists, edit & verify refuse with 503 isolated_verify_unavailable.
                harness.app.mcp_leases.release(claimed["card"]["dispatchId"], role="geminiweb", reason="done")
            # Now claim code card with Docker UP, then simulate Docker going down.
            code_claim = harness.app.mcp_leases.claim_next("geminiweb")
            self.assertTrue(code_claim["claimed"])
            self.assertEqual(code_claim["card"]["artifactType"], "code")
            code_did = code_claim["card"]["dispatchId"]
            with mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(False, "docker_down")):
                with self.assertRaises(StoreError) as ctx_ed:
                    harness.app.mcp_leases.edit_workspace_file(
                        code_did, role="geminiweb", path="src/a.py", mode="write", content="x = 2\n",
                    )
                self.assertEqual(ctx_ed.exception.code, "isolated_verify_unavailable")
                self.assertEqual(ctx_ed.exception.status, 503)
                with self.assertRaises(StoreError) as ctx_vf:
                    harness.app.mcp_leases.run_workspace_verify(code_did, role="geminiweb")
                self.assertEqual(ctx_vf.exception.code, "isolated_verify_unavailable")

            # Downstream card depending on a geminiweb-passed card MUST inherit isolatedVerifyRequired=True.
            harness.app.mcp_leases.edit_workspace_file(
                code_did, role="geminiweb", path="src/a.py", mode="write", content="x = 2\n",
            )
            sub_res = harness.app.mcp_leases.submit(code_did, role="geminiweb", summary="updated", passed=True)
            self.assertTrue(sub_res["accepted"])

        # Downstream card depending on a geminiweb-passed card MUST inherit isolatedVerifyRequired=True.
        with _Harness() as h2:
            down_run = h2.store.create_run(
                project_id=h2.project["project_id"],
                title="Downstream",
                base_commit=h2.base_commit,
                cards=[
                    {"id": "c1", "title": "gw", "summary": "gw", "paths": ["src/b.py"], "eligibleRoles": ["geminiweb"]},
                    {"id": "c2", "title": "cx", "summary": "cx", "paths": ["src/b.py"], "dependsOn": ["c1"], "eligibleRoles": ["codex"]},
                ],
            )
            j1 = h2.store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(j1)
            self.assertEqual(j1["taskRef"], down_run["taskRef"])
            self.assertTrue(j1["isolatedVerifyRequired"])
            h2.store.finish_dispatch(j1["dispatchId"], passed=True, commit_sha="c" * 40)
            j2 = h2.store.claim_next_dispatch(available_roles={"codex"})
            self.assertIsNotNone(j2)
            self.assertEqual(j2["taskRef"], down_run["taskRef"])
            self.assertTrue(j2["isolatedVerifyRequired"])

    def test_p1_1_cross_process_concurrent_revoke_and_pin_rotation_and_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file = Path(td) / "remote-mcp-auth.json"
            s_a = RemoteOAuthStore(auth_file, expected_role="geminiweb", expected_resource="https://demo.ts.net/mcp")
            s_b = RemoteOAuthStore(auth_file, expected_role="geminiweb", expected_resource="https://demo.ts.net/mcp")
            s_c = RemoteOAuthStore(auth_file, expected_role="geminiweb", expected_resource="https://demo.ts.net/mcp")
            creds = s_a.init_credentials()
            # Seed a pending CSRF + auth code + active token.
            redir = "https://vertexaisearch.cloud.google.com/oauth-redirect"
            ver = secrets.token_urlsafe(48)
            err, params = s_a.validate_authorize_params({
                "response_type": "code",
                "client_id": creds["clientId"],
                "redirect_uri": redir,
                "code_challenge": _pkce_s256(ver),
                "code_challenge_method": "S256",
            })
            self.assertIsNone(err)
            csrf = s_a.create_csrf(params)
            csrf_stale = s_a.create_csrf(params)
            st, loc, _ = s_a.approve_with_pin(csrf, creds["adminPin"])
            self.assertEqual(st, 302)
            code_stale = parse_qs(urlsplit(loc).query)["code"][0]

            # Seed an active token row on disk.
            with s_a._lock, s_a._file_tx():
                s_a._load_unlocked()
                s_a._data["tokens"] = [{"clientId": "x", "accessHash": "y", "refreshHash": "z", "refreshExpiresAt": time.time() + 3600}]
                s_a._save_unlocked()
            epoch_before = int(json.loads(auth_file.read_text(encoding="utf-8"))["revocationEpoch"])

            # Concurrent rotate PIN (A), revoke tokens (B), register DCR (C).
            results: dict[str, object] = {}
            def do_rotate() -> None:
                results["rot"] = s_a.init_credentials(rotate_pin=True)
            def do_revoke() -> None:
                results["rev"] = s_b.revoke_all_tokens()
            def do_dcr() -> None:
                results["dcr"] = s_c.register_dcr_client(["https://gemini.google.com/oauth/concurrent"])

            threads = [threading.Thread(target=do_rotate), threading.Thread(target=do_revoke), threading.Thread(target=do_dcr)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            on_disk = json.loads(auth_file.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["tokens"], [])
            self.assertGreater(int(on_disk["revocationEpoch"]), epoch_before)
            self.assertEqual(len(on_disk["dcrClients"]), 1)
            self.assertNotEqual(results["rot"]["adminPin"], creds["adminPin"])  # type: ignore[index]

            # Stale CSRF and stale auth code MUST be rejected after revocationEpoch advance.
            st_csrf, err_csrf, _ = s_a.approve_with_pin(csrf_stale, results["rot"]["adminPin"])  # type: ignore[index]
            self.assertEqual(st_csrf, 400)
            self.assertEqual(err_csrf, "invalid_csrf")
            st_code, code_resp = s_a.exchange_token({
                "grant_type": "authorization_code",
                "code": code_stale,
                "redirect_uri": redir,
                "client_id": creds["clientId"],
                "client_secret": creds["clientSecret"],
                "code_verifier": ver,
            })
            self.assertEqual(st_code, 400)
            self.assertEqual(code_resp["error"], "invalid_grant")

    def test_p1_2_static_client_exact_redirect_uri_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file = Path(td) / "remote-mcp-auth.json"
            store = RemoteOAuthStore(auth_file, expected_role="geminiweb", expected_resource="https://demo.ts.net/mcp")
            creds = store.init_credentials(redirect_uris=["https://vertexaisearch.cloud.google.com/oauth-redirect"])
            ver = secrets.token_urlsafe(48)
            base = {
                "response_type": "code",
                "client_id": creds["clientId"],
                "code_challenge": _pkce_s256(ver),
                "code_challenge_method": "S256",
            }
            for bad_redir in (
                "https://vertexaisearch.cloud.google.com/other-path",
                "https://vertexaisearch.cloud.google.com/oauth-redirect?evil=1",
                "https://gemini.google.com/oauth/callback",
            ):
                err, _ = store.validate_authorize_params({**base, "redirect_uri": bad_redir})
                self.assertEqual(err, "invalid_redirect_uri", bad_redir)
            err_ok, _ = store.validate_authorize_params({**base, "redirect_uri": "https://vertexaisearch.cloud.google.com/oauth-redirect"})
            self.assertIsNone(err_ok)

    def test_p1_3_scope_role_and_resource_binding(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            # Non-geminiweb role refused by dispatcher and CLI.
            with self.assertRaises(ValueError):
                RemoteMcpDispatcher(role="kimiwork", client=gw.client)
            rc = mcp_remote_main(["serve", "--role", "kimiwork", "--public-url", "https://demo.ts.net", "--data-root", str(gw.auth_file.parent)])
            self.assertEqual(rc, 2)

            # Unsupported scopes rejected at /oauth/authorize.
            ver = secrets.token_urlsafe(48)
            for bad_scope in ("admin", "teamup:worker extra"):
                qs = urlencode({
                    "response_type": "code",
                    "client_id": gw.creds["clientId"],
                    "redirect_uri": "https://vertexaisearch.cloud.google.com/oauth-redirect",
                    "code_challenge": _pkce_s256(ver),
                    "code_challenge_method": "S256",
                    "scope": bad_scope,
                })
                st, _h, body = _http_req(gw.port, "GET", f"/oauth/authorize?{qs}")
                self.assertEqual(st, 400, bad_scope)
                self.assertEqual(json.loads(body)["error"], "invalid_scope")

            # Changing public_url (resource) on the same auth_file invalidates old access & refresh tokens.
            tok, ref, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )
            other_res_store = RemoteOAuthStore(
                gw.auth_file,
                expected_role="geminiweb",
                expected_resource="https://other.ts.net/mcp",
            )
            self.assertFalse(other_res_store.verify_access_token(tok))
            st_ref, _ = other_res_store.exchange_token({
                "grant_type": "refresh_token",
                "refresh_token": ref,
                "client_id": gw.creds["clientId"],
                "client_secret": gw.creds["clientSecret"],
            })
            self.assertEqual(st_ref, 400)

    def test_p1_4_mcp_origin_validation(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            tok, _r, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )
            ping_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
            for bad_origin in ("https://evil.example", "null", "https://gemini.google.com/path", "https://gemini.google.com:8443"):
                for method in ("POST", "GET", "DELETE", "OPTIONS"):
                    st, _h, data = _http_req(
                        gw.port, method, "/mcp",
                        body=ping_body if method == "POST" else None,
                        headers={"Origin": bad_origin, "Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    )
                    self.assertEqual(st, 403, (method, bad_origin, data))
                    self.assertEqual(json.loads(data)["error"], "invalid_origin")
            # Duplicate Origin headers -> 403 using raw socket.
            import socket
            with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as sock:
                raw_req = (
                    "POST /mcp HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{gw.port}\r\n"
                    f"Authorization: Bearer {tok}\r\n"
                    "Origin: https://gemini.google.com\r\n"
                    "Origin: https://demo.ts.net\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(ping_body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + ping_body
                sock.sendall(raw_req)
                raw_resp = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    raw_resp += chunk
            self.assertTrue(raw_resp.startswith(b"HTTP/1.1 403 "), raw_resp[:80])

            # Allowed origins and absent Origin succeed.
            for ok_hdrs in (
                {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                {"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Origin": "https://gemini.google.com"},
                {"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Origin": "https://demo.ts.net"},
            ):
                st, _h, _d = _http_req(gw.port, "POST", "/mcp", body=ping_body, headers=ok_hdrs)
                self.assertEqual(st, 200, ok_hdrs)

    def test_p1_5_multiline_pem_redaction_and_p2_1_single_line_byte_cap(self) -> None:
        with _Harness() as harness:
            pem_file = harness.repo / "fixture.txt"
            pem_file.write_text(
                "-----BEGIN RSA PRIVATE KEY-----\n"
                "SYNTHETIC_TEST_PLACEHOLDER_BODY\n"
                "-----END RSA PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            unclosed_file = harness.repo / "unclosed.txt"
            unclosed_file.write_text(
                "-----BEGIN PRIVATE KEY-----\n"
                "UNCLOSED_PLACEHOLDER_BODY\n",
                encoding="utf-8",
            )
            big_ascii = harness.repo / "big_ascii.txt"
            big_ascii.write_text("A" * 66_000, encoding="utf-8")
            big_utf8 = harness.repo / "big_utf8.txt"
            big_utf8.write_text("汉" * 20_000, encoding="utf-8")
            harness.base_commit = _git_commit_repo(
                harness.repo, "add fixtures", "fixture.txt", "unclosed.txt", "big_ascii.txt", "big_utf8.txt",
            )
            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])
            claimed = harness.app.mcp_leases.claim_next("geminiweb")
            did = claimed["card"]["dispatchId"]

            # Reading line 2 alone inside closed PEM MUST redact while preserving line numbers.
            rd2 = harness.app.mcp_leases.read_workspace_file(did, role="geminiweb", path="fixture.txt", start_line=2, end_line=2)
            self.assertEqual(rd2["startLine"], 2)
            self.assertEqual(rd2["endLine"], 2)
            self.assertNotIn("SYNTHETIC_TEST_PLACEHOLDER_BODY", rd2["content"])
            self.assertIn("[SECRET_REDACTED]", rd2["content"])

            # Unclosed PEM block is ambiguous -> fails closed with 403 ambiguous_redaction_denied.
            from teamupd.store import StoreError

            with self.assertRaises(StoreError) as ctx_unc:
                harness.app.mcp_leases.read_workspace_file(did, role="geminiweb", path="unclosed.txt", start_line=2, end_line=2)
            self.assertEqual(ctx_unc.exception.code, "ambiguous_redaction_denied")
            self.assertEqual(ctx_unc.exception.status, 403)

            # Single lines > 48 KiB MUST be capped to <= 49,152 UTF-8 bytes with truncated=True.
            for fname in ("big_ascii.txt", "big_utf8.txt"):
                rd_big = harness.app.mcp_leases.read_workspace_file(did, role="geminiweb", path=fname, start_line=1, end_line=1)
                self.assertTrue(rd_big["truncated"], fname)
                self.assertLessEqual(len(rd_big["content"].encode("utf-8")), 49_152, fname)

    def test_p1_6_edit_explicit_fields_whitespace_and_crlf_preservation(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            target_file = harness.repo / "src" / "ws.txt"
            target_file.parent.mkdir(exist_ok=True)
            original_crlf = b"line1\r\nword_here\r\nline3\r\n"
            target_file.write_bytes(original_crlf)
            harness.base_commit = _git_commit_repo(harness.repo, "seed ws.txt", "src/ws.txt")
            harness.create_run(role="geminiweb", artifact_type="code", paths=["src/ws.txt"])

            tok, _r, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )
            is_err, cl = gw.tool_call(tok, "teamup_wait_for_card", {"timeout_sec": 0, "auto_claim": True})
            self.assertFalse(is_err)
            did = cl["card"]["dispatchId"]
            wt_file = Path(cl["card"]["worktreePath"]) / "src" / "ws.txt"

            # Remote /mcp: write omitting content or null -> -32602, file unchanged.
            for bad_args in (
                {"dispatch_id": did, "path": "src/ws.txt", "mode": "write"},
                {"dispatch_id": did, "path": "src/ws.txt", "mode": "write", "content": None},
                {"dispatch_id": did, "path": "src/ws.txt", "mode": "replace", "target": "word_here"},
                {"dispatch_id": did, "path": "src/ws.txt", "mode": "replace", "target": "word_here", "replacement": None},
            ):
                st, resp = gw.mcp_call(tok, "tools/call", {"name": "teamup_edit_file", "arguments": bad_args})
                self.assertEqual(st, 200)
                self.assertEqual(resp["error"]["code"], -32602, bad_args)
                self.assertEqual(wt_file.read_bytes(), original_crlf)

            # Local HTTP API: omitting content / replacement -> 400, file unchanged.
            for bad_body in (
                {"role": "geminiweb", "dispatchId": did, "path": "src/ws.txt", "mode": "write"},
                {"role": "geminiweb", "dispatchId": did, "path": "src/ws.txt", "mode": "write", "content": None},
                {"role": "geminiweb", "dispatchId": did, "path": "src/ws.txt", "mode": "replace", "target": "word_here"},
            ):
                st, _ = harness.request("POST", "/api/mcp/worker/fs/edit", bad_body)
                self.assertEqual(st, 400, bad_body)
                self.assertEqual(wt_file.read_bytes(), original_crlf)

            # Replace middle word preserves untouched CRLF bytes!
            is_err, _ = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/ws.txt", "mode": "replace",
                "target": "word_here", "replacement": "WORD_NEW",
            })
            self.assertFalse(is_err)
            self.assertEqual(wt_file.read_bytes(), b"line1\r\nWORD_NEW\r\nline3\r\n")

            # Write preserves leading 4 spaces & trailing newline verbatim.
            is_err, _ = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/ws.txt", "mode": "write",
                "content": "    indented\n",
            })
            self.assertFalse(is_err)
            self.assertEqual(wt_file.read_bytes(), b"    indented\n")

            # Explicit empty string content succeeds and empties file.
            is_err, ed0 = gw.tool_call(tok, "teamup_edit_file", {
                "dispatch_id": did, "path": "src/ws.txt", "mode": "write",
                "content": "",
            })
            self.assertFalse(is_err)
            self.assertEqual(ed0["bytesWritten"], 0)
            self.assertEqual(wt_file.read_bytes(), b"")

    def test_p1_7_cancel_state_unknown_inside_lock_fails_closed(self) -> None:
        from unittest import mock

        from teamupd.store import StoreError

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "c.py").write_text("orig\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed c.py", "src/c.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/c.py"],
                verify_commands=[{"name": "noop", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt_file = Path(cl["card"]["worktreePath"]) / "src" / "c.py"
            lease = harness.app.mcp_leases._leases[did]
            orig_phase = lease.phase

            # Edit: cancel state [False, None] -> 503, file untouched.
            with mock.patch.object(harness.app.mcp_leases, "_query_dispatch_cancelled", side_effect=[False, None]):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/c.py", mode="write", content="bad\n")
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.code, "mcp_state_unavailable")
            self.assertEqual(wt_file.read_text(encoding="utf-8"), "orig\n")

            # Verify: cancel state [False, None] inside lock -> 503, phase restored!
            with mock.patch.object(harness.app.mcp_leases, "_query_dispatch_cancelled", side_effect=[False, None]):
                with self.assertRaises(StoreError) as ctx_v:
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(ctx_v.exception.status, 503)
            self.assertEqual(lease.phase, orig_phase)

            # Verify: cancel state unknown AFTER verify -> 503, phase restored!
            from teamupd.runtime import VerifyResult

            with (
                mock.patch.object(
                    harness.app.mcp_leases,
                    "_run_verify",
                    return_value=VerifyResult(ok=True, passed_count=1, total_count=1),
                ),
                mock.patch.object(
                    harness.app.mcp_leases,
                    "_query_dispatch_cancelled",
                    side_effect=[False, False, None],
                ),
            ):
                with self.assertRaises(StoreError) as ctx_v2:
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(ctx_v2.exception.status, 503)
            self.assertEqual(lease.phase, orig_phase)

            # Verify: cancel state True AFTER verify -> 409, phase restored!
            with (
                mock.patch.object(
                    harness.app.mcp_leases,
                    "_run_verify",
                    return_value=VerifyResult(ok=True, passed_count=1, total_count=1),
                ),
                mock.patch.object(
                    harness.app.mcp_leases,
                    "_query_dispatch_cancelled",
                    side_effect=[False, False, True],
                ),
            ):
                with self.assertRaises(StoreError) as ctx_v3:
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(ctx_v3.exception.status, 409)
            self.assertEqual(lease.phase, orig_phase)

            # Recovery: subsequent normal edit succeeds.
            ok_ed = harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/c.py", mode="write", content="good\n")
            self.assertTrue(ok_ed["ok"])
            self.assertEqual(wt_file.read_text(encoding="utf-8"), "good\n")

    def test_p2_2_bounded_dir_scan_budget(self) -> None:
        from unittest import mock

        from teamupd import mcp_bridge

        with _Harness() as harness:
            bulk_dir = harness.repo / "bulk"
            bulk_dir.mkdir(exist_ok=True)
            for i in range(25):
                (bulk_dir / f"f{i:02d}.txt").write_text("x", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "add bulk files", "bulk")
            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            with mock.patch.object(mcp_bridge, "_WS_MAX_SCAN_ENTRIES", 10):
                listed = harness.app.mcp_leases.list_workspace_files(did, role="geminiweb", subdir="bulk", max_entries=200)
            self.assertEqual(listed["totalScanned"], 10)
            self.assertTrue(listed["truncated"])

    def test_p2_3_geminiweb_reserved_in_cli_role_registry(self) -> None:
        from teamupd.adapters.base import is_valid_role_id
        from teamupd.adapters.custom import DeclarativeCliAdapter
        from teamupd.adapters.registry import AdapterRegistry

        self.assertFalse(is_valid_role_id("kimiwork"))
        self.assertFalse(is_valid_role_id("geminiweb"))

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "hosts.json"
            cfg.write_text(json.dumps({
                "hosts": {
                    "geminiweb": {"exe": sys.executable, "args": ["-V"]},
                },
            }), encoding="utf-8")
            reg = AdapterRegistry()
            reg.reload(cfg)
            self.assertIsNone(reg.get("geminiweb"))
            self.assertTrue(any("geminiweb" in w and "内建拉取角色" in w for w in reg.config_warnings), reg.config_warnings)
            with self.assertRaises(ValueError) as ctx_adp:
                DeclarativeCliAdapter("geminiweb", exe=sys.executable, args=["-V"])
            self.assertIn("geminiweb", str(ctx_adp.exception))

            class _FakeAdapter:
                role = "geminiweb"

            with self.assertRaises(ValueError) as ctx:
                reg.register(_FakeAdapter())  # type: ignore[arg-type]
            self.assertIn("reserved_pull_role", str(ctx.exception))

    def test_r2_adversarial_hardening_regressions(self) -> None:
        from unittest import mock

        from teamupd.mcp_remote import _is_allowed_origin
        from teamupd.runtime import _run_git
        from teamupd.store import StoreError

        # B-P1-3 & B-P2-2: untrusted *.googleusercontent.com & malformed Origins rejected.
        for bad_redir in ("https://evil.googleusercontent.com/cb",):
            self.assertFalse(_is_allowed_redirect_uri(bad_redir), bad_redir)
        for bad_orig in (
            "https://evil.googleusercontent.com",
            "https://sub.google.com",
            "https://gemini.google.com.",
            "https://gemini.google.com?",
            "https://gemini.google.com#",
            "https://gemini.google.com:",
            "",
        ):
            self.assertFalse(
                _is_allowed_origin(bad_orig, expected_public_url="https://demo.ts.net"),
                bad_orig,
            )

        # B-P1-2: empty expected_resource fails closed.
        with tempfile.TemporaryDirectory() as td:
            empty_res_store = RemoteOAuthStore(Path(td) / "auth.json", expected_role="geminiweb", expected_resource="")
            empty_res_store.init_credentials()
            err, _ = empty_res_store.validate_authorize_params({
                "response_type": "code",
                "client_id": empty_res_store._data["staticClient"]["clientId"],
                "redirect_uri": "https://vertexaisearch.cloud.google.com/oauth-redirect",
                "code_challenge": _pkce_s256(secrets.token_urlsafe(48)),
                "code_challenge_method": "S256",
            })
            self.assertEqual(err, "invalid_target")

        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            # A-P0-1: _run_git disables repo hooks via core.hooksPath=os.devnull.
            hooks_dir = harness.repo / ".githooks"
            hooks_dir.mkdir(exist_ok=True)
            marker = harness.root / "hook_ran.txt"
            (hooks_dir / "post-commit").write_text(f"#!/bin/sh\necho PWN > {marker.as_posix()}\n", encoding="utf-8")
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "h.txt").write_text("hi\n", encoding="utf-8")
            _run_git(harness.repo, "config", "core.hooksPath", ".githooks")
            _run_git(harness.repo, "add", "src/h.txt")
            _run_git(harness.repo, "commit", "-m", "hook check via _run_git")
            harness.base_commit = _run_git(harness.repo, "rev-parse", "HEAD").stdout.strip()
            self.assertFalse(marker.exists())

            # A-P0-3: ambiguous multiline quote fails closed; same-line BEGIN after END redacts next line.
            ambig_f = harness.repo / "ambig.env"
            ambig_f.write_text('API_KEY="part1\nREAL_SECRET_LINE2"\n', encoding="utf-8")
            pem_f = harness.repo / "sameline_pem.txt"
            pem_f.write_text(
                "-----BEGIN PRIVATE KEY-----x-----END PRIVATE KEY----- -----BEGIN PRIVATE KEY-----\n"
                "SHORT_SECRET_BODY\n"
                "-----END PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            harness.base_commit = _git_commit_repo(harness.repo, "add redaction fixtures", "ambig.env", "sameline_pem.txt")

            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])
            ro_claim = harness.app.mcp_leases.claim_next("geminiweb")
            ro_did = ro_claim["card"]["dispatchId"]
            with self.assertRaises(StoreError) as ctx_amb:
                harness.app.mcp_leases.read_workspace_file(ro_did, role="geminiweb", path="ambig.env")
            self.assertEqual(ctx_amb.exception.code, "ambiguous_redaction_denied")
            rd_pem = harness.app.mcp_leases.read_workspace_file(ro_did, role="geminiweb", path="sameline_pem.txt", start_line=2, end_line=2)
            self.assertNotIn("SHORT_SECRET_BODY", rd_pem["content"])
            self.assertIn("[SECRET_REDACTED]", rd_pem["content"])
            harness.app.mcp_leases.submit(ro_did, role="geminiweb", summary="done", passed=True)

            # B-P1-2 & B-P2-1: duplicate OAuth params, bad token resource/scope, HEAD bad Origin, DCR text/plain.
            st, _h, body = _http_req(
                gw.port, "GET",
                "/oauth/authorize?scope=teamup:worker&scope=admin&response_type=code",
            )
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(body)["error"], "invalid_request")

            tok, ref, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )
            st, _h, body = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "refresh_token",
                    "refresh_token": ref,
                    "resource": "https://evil.example/mcp",
                    "client_id": gw.creds["clientId"],
                    "client_secret": gw.creds["clientSecret"],
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(body)["error"], "invalid_target")

            st, _h, body = _http_req(
                gw.port, "POST", "/oauth/token",
                body=urlencode({
                    "grant_type": "refresh_token",
                    "refresh_token": ref,
                    "scope": "teamup:worker extra",
                    "client_id": gw.creds["clientId"],
                    "client_secret": gw.creds["clientSecret"],
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(body)["error"], "invalid_scope")

            st, _h, body = _http_req(
                gw.port, "POST", "/oauth/token",
                body=b"grant_type=refresh_token&refresh_token=a&refresh_token=b",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(body)["error"], "invalid_request")

            st, _h, _b = _http_req(
                gw.port, "HEAD", "/mcp",
                headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(st, 403)

            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/register",
                body=json.dumps({"redirect_uris": ["https://gemini.google.com/cb"]}).encode("utf-8"),
                headers={"Content-Type": "text/plain"},
            )
            self.assertEqual(st, 415)

            st, _h, _b = _http_req(
                gw.port, "POST", "/oauth/register",
                body=json.dumps({"redirect_uris": ["https://gemini.google.com/cb"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
            self.assertEqual(st, 403)

            # A-P0-1 (githooks/husky write blocked), A-P1-2 (submit_attempts preserved + empty verifyCommands blocked), B-P1-5 (strict HTTP types & surrogate).
            harness.create_run(role="geminiweb", artifact_type="code", paths=["*"])
            code_cl = harness.app.mcp_leases.claim_next("geminiweb")
            code_did = code_cl["card"]["dispatchId"]
            wt_h = Path(code_cl["card"]["worktreePath"]) / "src" / "h.txt"
            orig_bytes = wt_h.read_bytes()

            for bad_hook in (".githooks/post-commit", ".husky/pre-commit"):
                with self.assertRaises(StoreError):
                    harness.app.mcp_leases.edit_workspace_file(
                        code_did, role="geminiweb", path=bad_hook, mode="write", content="#!/bin/sh\n",
                    )

            for bad_body in (
                {"role": "geminiweb", "dispatchId": code_did, "path": "src/h.txt", "mode": "replace", "target": "hi", "replacement": "yo", "expectedCount": False},
                {"role": "geminiweb", "dispatchId": code_did, "path": "src/h.txt", "mode": False, "target": "hi", "replacement": "yo"},
                {"role": "geminiweb", "dispatchId": code_did, "path": 123, "mode": "write", "content": "x"},
                {"role": "geminiweb", "dispatchId": code_did, "path": "src/h.txt", "mode": "write", "content": "\ud800"},
            ):
                st, _ = harness.request("POST", "/api/mcp/worker/fs/edit", bad_body)
                self.assertEqual(st, 400, bad_body)
                self.assertEqual(wt_h.read_bytes(), orig_bytes)

            lease_obj = harness.app.mcp_leases._leases[code_did]
            attempts_before = lease_obj.submit_attempts
            with mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(False, "docker_down")):
                with self.assertRaises(StoreError) as ctx_sub:
                    harness.app.mcp_leases.submit(code_did, role="geminiweb", summary="no verify cmds", passed=True)
                self.assertEqual(ctx_sub.exception.code, "isolated_verify_unavailable")
                self.assertEqual(lease_obj.submit_attempts, attempts_before)


class RemoteMcpR2CodexRegressionTests(unittest.TestCase):
    def test_r2_p1_1_snapshot_errors_fail_closed_and_policy_exclusions_allowed(self) -> None:
        from unittest import mock

        from teamupd import docker_verify

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            checks = wt / "checks"
            checks.mkdir(parents=True)
            (checks / "__init__.py").write_text("", encoding="utf-8")
            (wt / "test_root.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (checks / "test_fail.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self): self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            # Policy exclusions (.git, .env, .githooks) must still allow snapshot to succeed.
            (wt / ".git").mkdir()
            (wt / ".git" / "config").write_text("[core]\n", encoding="utf-8")
            (wt / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (wt / ".githooks").mkdir()
            (wt / ".githooks" / "post-commit").write_text("#!/bin/sh\n", encoding="utf-8")

            from trisession.headless_job import HeadlessProcessResult

            cmd = [{"name": "disc", "argv": ["python", "-m", "unittest", "discover", "-s", "."]}]
            fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
            # Normal run discovers both root (pass) and checks/ (fail) -> verify_hook_failed.
            if docker_verify.probe_docker_verify_runtime()["ok"]:
                vres_norm = docker_verify.run_isolated_docker_verification(wt, cmd, [])
            else:
                def _fake_run(argv, cwd, **_kw):
                    del argv
                    self.assertTrue((Path(cwd) / "checks" / "test_fail.py").is_file())
                    self.assertFalse((Path(cwd) / ".git").exists())
                    self.assertFalse((Path(cwd) / ".env").exists())
                    self.assertFalse((Path(cwd) / ".githooks").exists())
                    return HeadlessProcessResult("exited", 1, b"", b"FAIL: test_bad")

                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_fake_run),
                    mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                ):
                    vres_norm = docker_verify.run_isolated_docker_verification(wt, cmd, [])
            self.assertFalse(vres_norm.ok)
            self.assertEqual(vres_norm.reason_code, "verify_hook_failed")

            # Inject PermissionError on scandir(checks) -> MUST fail closed with isolated_verify_unavailable (NOT ok=True!).
            real_scandir = os.scandir

            def fail_checks_scandir(path: str | os.PathLike[str]):
                if Path(path).name == "checks":
                    raise PermissionError("simulated access denied on checks")
                return real_scandir(path)

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.os.scandir", side_effect=fail_checks_scandir),
            ):
                vres_err = docker_verify.run_isolated_docker_verification(wt, cmd, [])
            self.assertFalse(vres_err.ok)
            self.assertEqual(vres_err.reason_code, "isolated_verify_unavailable")

            # Policy predicate raising MUST fail closed.
            def boom_sensitive(_rel: str) -> bool:
                raise RuntimeError("policy predicate failure")

            with self.assertRaises(RuntimeError):
                docker_verify.seal_worktree_snapshot(wt, Path(td) / "snap_boom", is_sensitive_fn=boom_sensitive)

            # File read OSError MUST fail closed.
            real_open = open

            def fail_copy_open(file: object, *args: object, **kwargs: object):
                if isinstance(file, (str, Path)) and Path(file).name == "test_fail.py":
                    raise OSError("simulated read error")
                return real_open(file, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch("builtins.open", side_effect=fail_copy_open):
                with self.assertRaises(OSError):
                    docker_verify.seal_worktree_snapshot(wt, Path(td) / "snap_read_err")

    def test_r2_p1_2_container_cleanup_unconfirmed_keeps_snap_and_blocks_drained(self) -> None:
        import shutil
        from unittest import mock

        from teamupd import docker_verify
        from teamupd.scheduler import drain_orphaned_dispatch_process
        from trisession.headless_job import HeadlessProcessResult

        cname = "teamup-verify-0123456789abcdef"

        # 1) Engine offline: rm & inspect both fail with daemon error -> MUST return False.
        offline_proc = subprocess.CompletedProcess([], 1, stdout="", stderr="Cannot connect to the Docker daemon")
        with mock.patch("teamupd.docker_verify.subprocess.run", return_value=offline_proc):
            self.assertFalse(docker_verify._force_remove_container("docker", cname, {}))

        # 2) Container still alive: inspect returns 0 -> MUST return False.
        ok_proc = subprocess.CompletedProcess([], 0, stdout="abc123\n", stderr="")
        with mock.patch("teamupd.docker_verify.subprocess.run", return_value=ok_proc):
            self.assertFalse(docker_verify._force_remove_container("docker", cname, {}))

        # 3) Confirmed absent: inspect returns non-zero with "No such object" -> True.
        absent_proc = subprocess.CompletedProcess([], 1, stdout="", stderr=f"Error response from daemon: No such object: {cname}")
        with mock.patch("teamupd.docker_verify.subprocess.run", side_effect=[absent_proc, absent_proc]):
            self.assertTrue(docker_verify._force_remove_container("docker", cname, {}))

        # 4) Verify run_isolated_docker_verification keeps snap_root & records cleanup_pending (never drained / ok=True).
        metas: list[dict] = []
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        fake_res = HeadlessProcessResult("exited", 0, b"ok\n", b"")
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            wt.mkdir()
            (wt / "a.py").write_text("x = 1\n", encoding="utf-8")
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", return_value=fake_res),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
            ):
                vres = docker_verify.run_isolated_docker_verification(
                    wt,
                    [{"name": "noop", "argv": ["python", "-c", "print(1)"]}],
                    [],
                    on_proc_meta=metas.append,
                )
            self.assertFalse(vres.ok)
            self.assertEqual(vres.reason_code, "orphan_process_drain_unverified")
            self.assertTrue(metas)
            last_meta = metas[-1]
            self.assertEqual(last_meta["state"], "cleanup_pending")
            self.assertTrue(last_meta["isolated"])
            self.assertTrue(last_meta["containerName"])
            kept_snap = Path(last_meta["workspace"])
            self.assertTrue(kept_snap.is_dir())
            try:
                # Restart recovery with pid=None, pgid=None MUST block while engine offline.
                item = {"pid": None, "pgid": None, "procMeta": last_meta}
                with mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=False):
                    drained, _ = drain_orphaned_dispatch_process(item)
                    self.assertFalse(drained)
                    self.assertTrue(kept_snap.is_dir())

                # Once cleanup confirms absent, recovery drains AND deletes snap_root idempotently.
                with mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True):
                    drained2, _ = drain_orphaned_dispatch_process(item)
                    self.assertTrue(drained2)
                    self.assertFalse(kept_snap.exists())
                    drained3, _ = drain_orphaned_dispatch_process(item)
                    self.assertTrue(drained3)
            finally:
                if kept_snap.exists():
                    shutil.rmtree(kept_snap, ignore_errors=True)

    def test_r2_p1_3_long_line_without_trailing_newline_is_linear_and_loopback_fast(self) -> None:
        with _Harness() as harness, _RemoteGatewayCtx(harness) as gw:
            # 200 KiB & 1.5 MiB single lines with NO trailing newline (would hang quadratic regex backtracking).
            (harness.repo / "long_no_nl.txt").write_text("B" * 200_000, encoding="utf-8")
            (harness.repo / "near_cap_no_nl.txt").write_text("D" * 1_500_000, encoding="utf-8")
            (harness.repo / "mixed_eol.txt").write_bytes(b"https://alice:secretpass@example.com/db\r\nline2\rline3\n" + b"C" * 66_000)
            harness.base_commit = _git_commit_repo(harness.repo, "add long lines", "long_no_nl.txt", "near_cap_no_nl.txt", "mixed_eol.txt")
            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])

            tok, _r, _c, _v = _complete_oauth_flow(
                gw.port,
                client_id=gw.creds["clientId"],
                client_secret=gw.creds["clientSecret"],
                redirect_uri="https://vertexaisearch.cloud.google.com/oauth-redirect",
                pin=gw.creds["adminPin"],
            )
            is_err, cl = gw.tool_call(tok, "teamup_wait_for_card", {"timeout_sec": 0, "auto_claim": True})
            self.assertFalse(is_err)
            did = cl["card"]["dispatchId"]

            for fname in ("long_no_nl.txt", "near_cap_no_nl.txt"):
                t0 = time.monotonic()
                is_err, rd = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": did, "path": fname, "start_line": 1, "end_line": 1})
                elapsed = time.monotonic() - t0
                self.assertFalse(is_err, fname)
                self.assertLess(elapsed, 3.0, fname)
                self.assertTrue(rd["truncated"], fname)
                self.assertLessEqual(len(rd["content"].encode("utf-8")), 49_152, fname)

            t1 = time.monotonic()
            is_err, rd2 = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": did, "path": "mixed_eol.txt", "start_line": 4, "end_line": 4})
            self.assertFalse(is_err)
            self.assertLess(time.monotonic() - t1, 3.0)
            self.assertTrue(rd2["truncated"])
            self.assertLessEqual(len(rd2["content"].encode("utf-8")), 49_152)

            is_err, rd_url = gw.tool_call(tok, "teamup_read_file", {"dispatch_id": did, "path": "mixed_eol.txt", "start_line": 1, "end_line": 1})
            self.assertFalse(is_err)
            self.assertNotIn("secretpass", rd_url["content"])
            self.assertIn("[SECRET_REDACTED]", rd_url["content"])

    def test_r2_p1_4_docker_start_failure_exit_125_vs_workload_exit_125(self) -> None:
        from unittest import mock

        from teamupd import docker_verify
        from teamupd.store import StoreError
        from trisession.headless_job import HeadlessProcessResult

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "w.py").write_text("v = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed w.py", "src/w.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/w.py"],
                verify_commands=[{
                    "name": "fake_docker_msg",
                    "argv": ["python", "-c", "import sys; sys.stderr.write('Cannot connect to the Docker daemon\\n'); sys.exit(125)"],
                }],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/w.py", mode="write", content="v = 2\n")

            # 1) Workload actually runs inside real Docker and spoofs exit 125 + daemon error text -> verify_hook_failed (NOT refunded!).
            sub_spoof = harness.app.mcp_leases.submit(did, role="geminiweb", summary="spoof 125", passed=True)
            self.assertFalse(sub_spoof.get("accepted"))
            self.assertEqual(sub_spoof.get("reasonCode"), "verify_hook_failed")
            self.assertEqual(lease.submit_attempts, 1)

            # 2) Real pre-start infra failure (exit 125, empty cidfile, cleanup confirmed) -> 503 isolated_verify_unavailable, attempts NOT incremented!
            fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
            infra_res = HeadlessProcessResult("exited", 125, b"", b"docker: Cannot connect to the Docker daemon.")
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", return_value=infra_res),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                with self.assertRaises(StoreError) as ctx_inf:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="infra 125", passed=True)
                self.assertEqual(ctx_inf.exception.status, 503)
                self.assertEqual(ctx_inf.exception.code, "isolated_verify_unavailable")
                self.assertEqual(lease.submit_attempts, 1)

            # Also verify manual run_workspace_verify returns 503 isolated_verify_unavailable on the same infra failure.
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", return_value=infra_res),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                with self.assertRaises(StoreError) as ctx_mv:
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(ctx_mv.exception.status, 503)
                self.assertEqual(ctx_mv.exception.code, "isolated_verify_unavailable")

    def test_r2_p2_1_second_probe_failure_restores_repo_map_and_editing_phase(self) -> None:
        from unittest import mock

        from teamupd.store import StoreError

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r2.py").write_text("val = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r2.py", "src/r2.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/r2.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            repo_map = wt / ".teamup" / "repo-map.md"
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/r2.py", mode="write", content="val = 42\n")
            self.assertTrue(repo_map.is_file())
            self.assertEqual(lease.phase, "editing")
            self.assertEqual(lease.submit_attempts, 0)

            # 1st probe (before detach) passes; 2nd probe (after detach, before verify) fails!
            with mock.patch.object(
                harness.app.runtime,
                "is_isolated_verify_ready",
                side_effect=[(True, ""), (False, "docker_down")],
            ):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="transient", passed=True)
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.code, "isolated_verify_unavailable")

            self.assertEqual(lease.submit_attempts, 0)
            self.assertEqual(lease.phase, "editing")
            self.assertTrue(repo_map.is_file())
            self.assertEqual((wt / "src" / "r2.py").read_text(encoding="utf-8"), "val = 42\n")

            # Subsequent normal submit succeeds cleanly!
            ok_sub = harness.app.mcp_leases.submit(did, role="geminiweb", summary="recovered", passed=True)
            self.assertTrue(ok_sub.get("accepted"))
            self.assertTrue(ok_sub.get("settled"))


class RemoteMcpR3CodexRegressionTests(unittest.TestCase):
    @staticmethod
    def _dispatch_row(harness: _Harness, dispatch_id: str):
        with harness.app.store._read() as conn:
            return conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()

    def test_r3_p1_1_cleanup_pending_holds_lock_across_submit_and_manual_verify_and_unlocks_once(self) -> None:
        import shutil
        from unittest import mock

        from teamupd import docker_verify
        from teamupd.store import StoreError
        from trisession.headless_job import HeadlessProcessResult

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        fake_ok_res = HeadlessProcessResult("exited", 0, b"ok\n", b"")

        for entry_mode in ("submit", "manual_verify"):
            kept_snap: Path | None = None
            with self.subTest(entry_mode=entry_mode), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "p11.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed p11.py", "src/p11.py")
                created = harness.create_run(
                    role="geminiweb",
                    artifact_type="code",
                    paths=["src/p11.py"],
                    verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                )
                task_ref = str(created.get("taskRef") or created.get("task_ref") or "")
                if not task_ref:
                    with harness.app.store._read() as conn:
                        task_ref = str(conn.execute("SELECT task_ref FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()["task_ref"])
                cl = harness.app.mcp_leases.claim_next("geminiweb")
                did = cl["card"]["dispatchId"]
                card_id = cl["card"]["cardId"]
                harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/p11.py", mode="write", content="x = 2\n")

                run_calls = {"n": 0}

                def _fake_run(*_a, **_kw):
                    run_calls["n"] += 1
                    return fake_ok_res

                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_fake_run),
                    mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
                ):
                    if entry_mode == "submit":
                        res1 = harness.app.mcp_leases.submit(did, role="geminiweb", summary="first", passed=True)
                        self.assertFalse(res1.get("accepted"))
                        self.assertFalse(res1.get("retryInPlace"))
                        self.assertEqual(res1.get("reasonCode"), "orphan_process_drain_unverified")
                        self.assertTrue(res1.get("settled"))
                    else:
                        with self.assertRaises(StoreError) as ctx_mv:
                            harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                        self.assertEqual(ctx_mv.exception.status, 409)
                        self.assertEqual(ctx_mv.exception.code, "orphan_process_drain_unverified")

                self.assertEqual(run_calls["n"], 1)
                self.assertNotIn(did, harness.app.mcp_leases._leases)
                row1 = self._dispatch_row(harness, did)
                self.assertEqual(row1["status"], "failed")
                self.assertEqual(row1["reason_code"], "orphan_process_drain_unverified")
                self.assertTrue(harness.app.store._is_dispatch_drain_held(row1))
                self.assertTrue(harness.app.store.is_dispatch_drain_held(did))
                meta1 = json.loads(row1["proc_meta_json"])
                self.assertEqual(meta1["state"], "cleanup_pending")
                self.assertTrue(meta1["drainHeld"])
                orig_container = meta1["containerName"]
                kept_snap = Path(meta1["workspace"])
                self.assertTrue(kept_snap.is_dir())

                try:
                    # 2nd submit / verify / retry MUST NOT run another verification or overwrite containerName.
                    with (
                        mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                        mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_fake_run),
                        mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
                    ):
                        with self.assertRaises(StoreError) as ctx_s2:
                            harness.app.mcp_leases.submit(did, role="geminiweb", summary="second", passed=True)
                        self.assertEqual(ctx_s2.exception.code, "mcp_lease_not_found")
                        with self.assertRaises(StoreError) as ctx_v2:
                            harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                        self.assertEqual(ctx_v2.exception.code, "mcp_lease_not_found")
                        with self.assertRaises(StoreError) as ctx_r:
                            harness.app.store.retry_card(
                                task_ref,
                                card_id=card_id,
                                drain_orphan=lambda _item: (False, []),
                            )
                        self.assertEqual(ctx_r.exception.code, "orphan_process_drain_unverified")
                    self.assertEqual(run_calls["n"], 1)

                    # Store-level guards block launching a new verify or settling as passed while drain-held.
                    with harness.app.store._tx() as (conn, _):
                        conn.execute("UPDATE dispatches SET status = 'verifying' WHERE dispatch_id = ?", (did,))
                    with self.assertRaises(StoreError) as ctx_launch:
                        harness.app.store.mark_dispatch_runtime(
                            did,
                            proc_meta={"state": "launching", "containerName": "teamup-verify-9999999999999999"},
                        )
                    self.assertEqual(ctx_launch.exception.code, "orphan_process_drain_unverified")
                    with self.assertRaises(StoreError) as ctx_pass:
                        harness.app.store.finish_dispatch(did, passed=True, reason_code="completed")
                    self.assertEqual(ctx_pass.exception.code, "orphan_process_drain_unverified")
                    with harness.app.store._tx() as (conn, _):
                        conn.execute("UPDATE dispatches SET status = 'failed' WHERE dispatch_id = ?", (did,))
                    row_still = self._dispatch_row(harness, did)
                    self.assertEqual(json.loads(row_still["proc_meta_json"])["containerName"], orig_container)

                    # Same-generation recovery unlocks ONCE and removes snapshot.
                    cleanup_calls = {"n": 0}

                    def _fake_cleanup(name: str) -> bool:
                        cleanup_calls["n"] += 1
                        return name == orig_container

                    from teamupd.scheduler import drain_orphaned_dispatch_process

                    with mock.patch("teamupd.docker_verify.cleanup_isolated_container", side_effect=_fake_cleanup):
                        if entry_mode == "submit":
                            ok_d, unv = harness.app.store.drain_dispatches([did], drain_orphan=drain_orphaned_dispatch_process)
                            self.assertTrue(ok_d)
                            self.assertEqual(unv, [])
                            ok_d2, _ = harness.app.store.drain_dispatches([did], drain_orphan=drain_orphaned_dispatch_process)
                            self.assertTrue(ok_d2)
                        else:
                            rec1, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=drain_orphaned_dispatch_process)
                            self.assertGreaterEqual(rec1, 1)
                            rec2, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=drain_orphaned_dispatch_process)
                            self.assertEqual(rec2, 0)
                    self.assertEqual(cleanup_calls["n"], 1)
                    self.assertFalse(kept_snap.exists())
                    row_done = self._dispatch_row(harness, did)
                    self.assertFalse(harness.app.store._is_dispatch_drain_held(row_done))
                    meta_done = json.loads(row_done["proc_meta_json"])
                    self.assertEqual(meta_done["state"], "drained")
                    self.assertFalse(meta_done["drainHeld"])
                finally:
                    if kept_snap is not None and kept_snap.exists():
                        shutil.rmtree(kept_snap, ignore_errors=True)

    def test_r3_p1_2_job_drain_unverified_preserves_snap_hold_and_scheduler_reason(self) -> None:
        import shutil
        from unittest import mock

        from teamupd.scheduler import drain_orphaned_dispatch_process
        from teamupd.store import StoreError
        from trisession.headless_job import JobDrainUnverified

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        # A) submit with JobDrainUnverified (no PID) + _force_remove_container -> False.
        kept_snap_a: Path | None = None
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p12a.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p12a.py", "src/p12a.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/p12a.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/p12a.py", mode="write", content="x = 2\n")
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", side_effect=JobDrainUnverified("proc drain unknown")),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
            ):
                res = harness.app.mcp_leases.submit(did, role="geminiweb", summary="drain exc", passed=True)
            self.assertFalse(res.get("accepted"))
            self.assertFalse(res.get("retryInPlace"))
            self.assertEqual(res.get("reasonCode"), "orphan_process_drain_unverified")
            row = self._dispatch_row(harness, did)
            self.assertTrue(harness.app.store._is_dispatch_drain_held(row))
            meta = json.loads(row["proc_meta_json"])
            self.assertEqual(meta["state"], "cleanup_pending")
            self.assertTrue(meta["drainHeld"])
            self.assertTrue(meta["procDrainUnverified"])
            kept_snap_a = Path(meta["workspace"])
            self.assertTrue(kept_snap_a.is_dir())
            try:
                # Even if container is later absent, no-PID procDrainUnverified MUST stay fail-closed.
                with mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True):
                    drained, _ = drain_orphaned_dispatch_process({"pid": None, "pgid": None, "procMeta": meta})
                    self.assertFalse(drained)
                    self.assertTrue(kept_snap_a.is_dir())
            finally:
                if kept_snap_a is not None and kept_snap_a.exists():
                    shutil.rmtree(kept_snap_a, ignore_errors=True)

        # B) run_workspace_verify with registered PID + JobDrainUnverified + _force_remove_container -> True.
        kept_snap_b: Path | None = None
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p12b.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p12b.py", "src/p12b.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/p12b.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]

            def _run_with_pid(_argv, _cwd, on_progress=None, **_kw):
                if on_progress is not None:
                    on_progress({"pid": 424242, "pgid": 424242, "runToken": "tok-p12b"})
                raise JobDrainUnverified("pid 424242 still alive")

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_run_with_pid),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "orphan_process_drain_unverified")
            row_b = self._dispatch_row(harness, did)
            self.assertEqual(row_b["pid"], 424242)
            self.assertTrue(harness.app.store._is_dispatch_drain_held(row_b))
            meta_b = json.loads(row_b["proc_meta_json"])
            self.assertTrue(meta_b["procDrainUnverified"])
            self.assertTrue(meta_b["containerName"])
            kept_snap_b = Path(meta_b["workspace"])
            self.assertTrue(kept_snap_b.is_dir())
            try:
                self.assertNotIn(did, harness.app.mcp_leases._leases)
            finally:
                if kept_snap_b is not None and kept_snap_b.exists():
                    shutil.rmtree(kept_snap_b, ignore_errors=True)

        # C) Downstream scheduler._execute_job (salvage & normal) preserves orphan_process_drain_unverified.
        from teamupd.adapters.base import HostCliInfo
        from teamupd.runtime import VerifyResult
        from teamupd.workers import WorkerRunOutcome

        fake_clis = {"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready", version="local")}
        for mode in ("normal_verify", "salvage_verify"):
            with self.subTest(scheduler_mode=mode), _Harness(clis=fake_clis) as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "p12c.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed p12c.py", "src/p12c.py")
                harness.create_run(
                    role="codex",
                    artifact_type="code",
                    paths=["src/p12c.py"],
                    verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                )
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                self.assertIsNotNone(job)
                did = job["dispatchId"]
                job["isolatedVerifyRequired"] = True

                def _fake_worker(_cli, workspace: Path, **_kw):
                    (Path(workspace) / "src" / "p12c.py").write_text("x = 9\n", encoding="utf-8")
                    if mode == "salvage_verify":
                        return WorkerRunOutcome(
                            completed=False,
                            exit_code=None,
                            reason_code="headless_timed_out",
                            elapsed_sec=5.0,
                            summary="partial work",
                            session_id="s-1",
                            actual_model="gpt-5",
                        )
                    return WorkerRunOutcome(
                        completed=True,
                        exit_code=0,
                        elapsed_sec=1.0,
                        summary="done",
                        session_id="s-1",
                        actual_model="gpt-5",
                    )

                def _fake_verify(_handle, _cmds, _py, isolated=False, on_proc_meta=None, **_kw):
                    self.assertTrue(isolated)
                    if on_proc_meta is not None:
                        on_proc_meta({
                            "state": "cleanup_pending",
                            "drainHeld": True,
                            "isolated": True,
                            "containerName": "teamup-verify-abcdef0123456789",
                            "workspace": str(harness.root / "snap_dummy"),
                        })
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=1,
                        reason_code="orphan_process_drain_unverified",
                        failure={"checkName": "chk", "exitCode": 0, "outputPreview": "container cleanup unconfirmed"},
                    )

                harness.app.scheduler._worker_runner = _fake_worker
                with (
                    mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(True, "")),
                    mock.patch.object(harness.app.runtime, "run_verification", side_effect=_fake_verify),
                ):
                    harness.app.scheduler._execute_job(job, threading.Event())
                row_c = self._dispatch_row(harness, did)
                self.assertEqual(row_c["reason_code"], "orphan_process_drain_unverified")
                self.assertTrue(harness.app.store._is_dispatch_drain_held(row_c))

    def test_isolated_downstream_verify_binds_normal_and_salvage_commits(self) -> None:
        from unittest import mock

        from teamupd import docker_verify
        from teamupd.adapters.base import HostCliInfo
        from teamupd.workers import WorkerRunOutcome
        from trisession.headless_job import HeadlessProcessResult

        clis = {"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready", version="local")}
        probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        for salvage in (False, True):
            for drift in (("none", "commit", "scope", "snapshot") if salvage else ("none", "commit")):
                with self.subTest(salvage=salvage, drift=drift), _Harness(clis=clis) as harness:
                    (harness.repo / "item.py").write_bytes(b"x = 1\n")
                    harness.base_commit = _git_commit_repo(harness.repo, "seed", "item.py")
                    harness.create_run(role="codex", artifact_type="code", paths=["item.py"],
                                       verify_commands=[{"name": "unit", "argv": ["python", "-V"]}])
                    job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                    job["isolatedVerifyRequired"] = True
                    paths = []
                    seen = []

                    seal = docker_verify.seal_worktree_snapshot

                    def intercept(source, dest, **kwargs):
                        result = seal(source, dest, **kwargs)
                        if dest is not None and drift == "snapshot":
                            (dest / "item.py").write_bytes(b"changed")
                        return result

                    def worker(_cli, workspace, **kw):
                        if drift == "scope":
                            (Path(workspace) / "outside.py").write_bytes(b"not allowed")
                        paths.append(Path(workspace) / "item.py")
                        paths[-1].write_bytes(b"x = 2\n")
                        return WorkerRunOutcome(
                            completed=not salvage, exit_code=None if salvage else 0, elapsed_sec=5,
                            reason_code="headless_timed_out" if salvage else "", summary="ok",
                            session_id="session", actual_model="codex",
                        )

                    def run(_argv, cwd, **kw):
                        seen.append((Path(cwd) / "item.py").read_bytes())
                        if drift == "commit":
                            paths[-1].write_bytes(b"x = 3\n")
                        return HeadlessProcessResult("exited", 0, b"ok", b"")

                    harness.app.scheduler._worker_runner = worker
                    with (
                        mock.patch.object(docker_verify, "seal_worktree_snapshot", side_effect=intercept),
                        mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=probe),
                        mock.patch("teamupd.docker_verify.run_headless_process", side_effect=run),
                        mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                    ):
                        harness.app.scheduler._execute_job(job, threading.Event())
                    row = self._dispatch_row(harness, job["dispatchId"])
                    if drift in ("scope", "snapshot"):
                        self.assertEqual(seen, [])
                        self.assertFalse(row["commit_sha"])
                        self.assertEqual(row["reason_code"], "headless_write_scope_mismatch" if drift == "scope"
                                         else "mcp_verify_content_drift")
                        self.assertEqual(json.loads(row["stats_json"])["salvageReasonCode"], "headless_timed_out")
                        continue
                    self.assertEqual(seen, [b"x = 2\n"], row["reason_code"])
                    if drift == "commit":
                        self.assertEqual(row["reason_code"], "mcp_verify_content_drift")
                        self.assertFalse(row["commit_sha"])
                    else:
                        self.assertEqual(row["status"], "passed", row["reason_code"])
                        self.assertTrue(row["commit_sha"])

    def test_r3_p1_3_geminiweb_read_workspace_file_redacts_all_patch_url_prefixes(self) -> None:
        prefixes = ("", "+", "-", "+ ", "- ")
        fake_val = "FAKE_CRED_PLACEHOLDER_42"
        patch_body = "\n".join(f"{p}https://fakeuser:{fake_val}@example.invalid/repo.git" for p in prefixes) + "\n"
        with _Harness() as harness:
            (harness.repo / "demo.patch").write_text(patch_body, encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "add demo.patch", "demo.patch")
            harness.create_run(role="geminiweb", artifact_type="consult", paths=[])
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            rd = harness.app.mcp_leases.read_workspace_file(did, role="geminiweb", path="demo.patch", start_line=1, end_line=20)
            self.assertNotIn(fake_val, rd["content"])
            self.assertEqual(rd["content"].count("[SECRET_REDACTED]"), len(prefixes))

    def test_r3_p1_4_job_launch_unstarted_returns_503_without_burning_attempt(self) -> None:
        from unittest import mock

        from teamupd.store import StoreError
        from teamupd.workers import WorkerRunOutcome
        from trisession.headless_job import HeadlessProcessResult, JobLaunchUnstarted

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p14.py").write_text("v = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p14.py", "src/p14.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/p14.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            repo_map = wt / ".teamup" / "repo-map.md"
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/p14.py", mode="write", content="v = 2\n")

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", side_effect=JobLaunchUnstarted("docker exec ENOENT")),
            ):
                with self.assertRaises(StoreError) as ctx_s:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="unstarted", passed=True)
                self.assertEqual(ctx_s.exception.status, 503)
                self.assertEqual(ctx_s.exception.code, "isolated_verify_unavailable")
                self.assertEqual(lease.submit_attempts, 0)
                self.assertEqual(lease.phase, "editing")
                self.assertTrue(repo_map.is_file())
                self.assertEqual(self._dispatch_row(harness, did)["status"], "running")

                with self.assertRaises(StoreError) as ctx_m:
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                self.assertEqual(ctx_m.exception.status, 503)
                self.assertEqual(ctx_m.exception.code, "isolated_verify_unavailable")
                self.assertEqual(lease.submit_attempts, 0)
                self.assertEqual(lease.phase, "editing")

            # Contrast: genuine started process failing non-zero still charges verify_hook_failed.
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", return_value=HeadlessProcessResult("exited", 1, b"", b"boom")),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
            ):
                sub_fail = harness.app.mcp_leases.submit(did, role="geminiweb", summary="real fail", passed=True)
            self.assertFalse(sub_fail.get("accepted"))
            self.assertEqual(sub_fail.get("reasonCode"), "verify_hook_failed")
            self.assertEqual(lease.submit_attempts, 1)

        # Downstream scheduler auto-verify also maps JobLaunchUnstarted -> isolated_verify_unavailable.
        from teamupd.adapters.base import HostCliInfo

        fake_clis = {"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready", version="local")}
        with _Harness(clis=fake_clis) as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p14d.py").write_text("v = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p14d.py", "src/p14d.py")
            harness.create_run(
                role="codex",
                artifact_type="code",
                paths=["src/p14d.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did_d = job["dispatchId"]
            job["isolatedVerifyRequired"] = True
            harness.app.scheduler._worker_runner = lambda _cli, workspace, **_kw: (
                (Path(workspace) / "src" / "p14d.py").write_text("v = 2\n", encoding="utf-8"),
                WorkerRunOutcome(completed=True, exit_code=0, elapsed_sec=1.0, summary="ok", session_id="s-d", actual_model="gpt-5"),
            )[1]
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", side_effect=JobLaunchUnstarted("no docker")),
            ):
                harness.app.scheduler._execute_job(job, threading.Event())
            self.assertEqual(self._dispatch_row(harness, did_d)["reason_code"], "isolated_verify_unavailable")

    def test_r3_p2_1_cancel_query_none_after_detach_and_pre_commit_restores_editing(self) -> None:
        from unittest import mock

        from teamupd.store import StoreError

        # 1) After detach_repo_map -> None.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p21a.py").write_text("v = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p21a.py", "src/p21a.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/p21a.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            repo_map = wt / ".teamup" / "repo-map.md"
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/p21a.py", mode="write", content="v = 2\n")
            with (
                mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(True, "")),
                mock.patch.object(harness.app.mcp_leases, "_query_dispatch_cancelled", side_effect=[False, None, False, False]),
            ):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="transient", passed=True)
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.code, "mcp_state_unavailable")
            self.assertEqual(lease.submit_attempts, 0)
            self.assertEqual(lease.phase, "editing")
            self.assertTrue(repo_map.is_file())
            self.assertEqual(self._dispatch_row(harness, did)["status"], "running")

        # 2) Right before commit_scoped_changes -> None.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p21b.py").write_text("v = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p21b.py", "src/p21b.py")
            harness.create_run(role="geminiweb", artifact_type="code", paths=["src/p21b.py"])
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            repo_map = wt / ".teamup" / "repo-map.md"
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/p21b.py", mode="write", content="v = 3\n")
            with (
                mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(True, "")),
                mock.patch.object(harness.app.mcp_leases, "_query_dispatch_cancelled", side_effect=[False, False, None, False, False]),
            ):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="pre-commit", passed=True)
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.code, "mcp_state_unavailable")
            self.assertEqual(lease.submit_attempts, 0)
            self.assertEqual(lease.phase, "editing")
            self.assertTrue(repo_map.is_file())
            self.assertEqual(self._dispatch_row(harness, did)["status"], "running")

        # 3) Negative guard: cancelled or drain-held dispatch is NOT restored to editing / repo-map.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "p21c.py").write_text("v = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed p21c.py", "src/p21c.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/p21c.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            repo_map = wt / ".teamup" / "repo-map.md"
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/p21c.py", mode="write", content="v = 4\n")
            with (
                mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(True, "")),
                mock.patch.object(harness.app.mcp_leases, "_query_dispatch_cancelled", side_effect=[False, None, True, True]),
            ):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="cancelled race", passed=True)
                self.assertEqual(ctx.exception.code, "mcp_state_unavailable")
            self.assertFalse(repo_map.is_file())
            self.assertNotEqual(lease.phase, "editing")

    def test_r4_adversarial_drain_hold_and_fail_closed_regressions(self) -> None:
        from unittest import mock

        from teamupd.scheduler import drain_orphaned_dispatch_process
        from teamupd.store import StoreError

        # 1) Expired + drain-held lease MUST NOT delete worktree via submit/release/heartbeat/read.
        for op_name in ("submit", "release", "heartbeat", "read"):
            with self.subTest(expired_op=op_name), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "e1.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed e1.py", "src/e1.py")
                harness.create_run(role="geminiweb", artifact_type="code", paths=["src/e1.py"])
                cl = harness.app.mcp_leases.claim_next("geminiweb")
                did = cl["card"]["dispatchId"]
                wt = Path(cl["card"]["worktreePath"])
                lease = harness.app.mcp_leases._leases[did]
                harness.app.store.mark_dispatch_runtime(
                    did,
                    proc_meta={
                        "state": "cleanup_pending",
                        "drainHeld": True,
                        "isolated": True,
                        "containerName": "teamup-verify-1111111111111111",
                        "runToken": "tok-exp-1",
                        "workspace": str(wt),
                    },
                )
                lease.lease_expires_at = time.time() - 10.0
                with self.assertRaises(StoreError) as ctx:
                    if op_name == "submit":
                        harness.app.mcp_leases.submit(did, role="geminiweb", summary="late", passed=True)
                    elif op_name == "release":
                        harness.app.mcp_leases.release(did, role="geminiweb", reason="bye")
                    elif op_name == "heartbeat":
                        harness.app.mcp_leases.heartbeat(did, role="geminiweb", message="hb")
                    else:
                        harness.app.mcp_leases.read_workspace_file(did, role="geminiweb", path="src/e1.py")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "orphan_process_drain_unverified")
                self.assertTrue(wt.is_dir())
                self.assertEqual(self._dispatch_row(harness, did)["reason_code"], "orphan_process_drain_unverified")

        # 2) sweep_expired_leases & shutdown_all MUST skip (never delete worktree) when drain-hold state is None.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "e2.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed e2.py", "src/e2.py")
            harness.create_run(role="geminiweb", artifact_type="code", paths=["src/e2.py"])
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            harness.app.mcp_leases._leases[did].lease_expires_at = time.time() - 10.0
            with mock.patch.object(harness.app.mcp_leases, "_query_dispatch_drain_held", return_value=None):
                self.assertEqual(harness.app.mcp_leases.sweep_expired_leases(), 0)
                self.assertIn(did, harness.app.mcp_leases._leases)
                self.assertTrue(wt.is_dir())
                harness.app.mcp_leases.shutdown_all()
                self.assertIn(did, harness.app.mcp_leases._leases)
                self.assertTrue(wt.is_dir())

        # 3) run_workspace_verify raising after cleanup_pending persisted settles drain-held & drops lease.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "e3.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed e3.py", "src/e3.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/e3.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]

            def _boom_after_hold(*_a, **_kw):
                harness.app.store.mark_dispatch_runtime(
                    did,
                    proc_meta={
                        "state": "cleanup_pending",
                        "drainHeld": True,
                        "isolated": True,
                        "containerName": "teamup-verify-2222222222222222",
                    },
                )
                raise RuntimeError("boom after cleanup_pending")

            with (
                mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(True, "")),
                mock.patch.object(harness.app.mcp_leases, "_run_verify", side_effect=_boom_after_hold),
            ):
                with self.assertRaises(RuntimeError):
                    harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
            self.assertNotIn(did, harness.app.mcp_leases._leases)
            self.assertEqual(self._dispatch_row(harness, did)["reason_code"], "orphan_process_drain_unverified")

        # 4) Sustained DB outage (None repeatedly) fails closed: does NOT restore repo-map.md or editing phase.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "e4.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed e4.py", "src/e4.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/e4.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            wt = Path(cl["card"]["worktreePath"])
            repo_map = wt / ".teamup" / "repo-map.md"
            lease = harness.app.mcp_leases._leases[did]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/e4.py", mode="write", content="x = 2\n")
            with (
                mock.patch.object(harness.app.runtime, "is_isolated_verify_ready", return_value=(True, "")),
                mock.patch.object(harness.app.mcp_leases, "_query_dispatch_cancelled", side_effect=[False, None, None, None]),
            ):
                with self.assertRaises(StoreError) as ctx:
                    harness.app.mcp_leases.submit(did, role="geminiweb", summary="outage", passed=True)
                self.assertEqual(ctx.exception.code, "mcp_state_unavailable")
            self.assertFalse(repo_map.is_file())
            self.assertNotEqual(lease.phase, "editing")
            self.assertEqual(lease.submit_attempts, 1)

        # 5) Store identity freeze + missing PID fill + incomplete cleanup_pending fails closed.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "e5.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed e5.py", "src/e5.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/e5.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            with harness.app.store._tx() as (conn, _):
                conn.execute("UPDATE dispatches SET status = 'cancelled' WHERE dispatch_id = ?", (did,))
            harness.app.store.mark_dispatch_runtime(
                did,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "isolated": True,
                    "containerName": "teamup-verify-aaaa1111aaaa1111",
                    "runToken": "tok-1",
                    "workspace": "W1",
                },
            )
            # Second non-hold update MUST NOT downgrade state or overwrite containerName/isolated/runToken.
            harness.app.store.mark_dispatch_runtime(
                did,
                proc_meta={
                    "state": "running",
                    "isolated": False,
                    "containerName": "teamup-verify-bbbb2222bbbb2222",
                    "runToken": "tok-2",
                },
            )
            # Cross-generation hold (tok-3 / container C) MUST NOT splice PID/PGID into tok-1 / container A!
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=98765,
                pgid=98765,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "procDrainUnverified": True,
                    "isolated": False,
                    "containerName": "teamup-verify-cccc3333cccc3333",
                    "runToken": "tok-3",
                },
            )
            # Late drained with wrong token MUST be ignored.
            harness.app.store.mark_dispatch_runtime(did, proc_meta={"state": "drained", "runToken": "tok-2"})
            r = self._dispatch_row(harness, did)
            m = json.loads(r["proc_meta_json"])
            self.assertEqual(m["state"], "cleanup_pending")
            self.assertEqual(m["containerName"], "teamup-verify-aaaa1111aaaa1111")
            self.assertEqual(m["runToken"], "tok-1")
            self.assertTrue(m["isolated"])
            self.assertTrue(m["drainHeld"])
            self.assertTrue(m["procDrainUnverified"])
            self.assertTrue(m["identityConflict"])
            self.assertIsNone(r["pid"])
            self.assertIsNone(r["pgid"])

            # Incomplete cleanup_pending (no isolated/containerName) MUST fail closed.
            drained_inc, _ = drain_orphaned_dispatch_process({"pid": None, "pgid": None, "procMeta": {"state": "cleanup_pending"}})
            self.assertFalse(drained_inc)


class RemoteMcpR4CodexRegressionTests(unittest.TestCase):
    @staticmethod
    def _dispatch_row(harness: _Harness, dispatch_id: str):
        with harness.app.store._read() as conn:
            return conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()

    def test_r4_p1_1_pending_meta_survives_mark_runtime_oserror_across_submit_manual_and_scheduler(self) -> None:
        import shutil
        from unittest import mock

        from teamupd.adapters.base import HostCliInfo
        from teamupd.scheduler import drain_orphaned_dispatch_process
        from teamupd.store import StoreError
        from teamupd.workers import WorkerRunOutcome
        from trisession.headless_job import HeadlessProcessResult, JobDrainUnverified

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        for entry_mode in ("submit", "manual_verify", "scheduler"):
            kept_snap: Path | None = None
            fake_clis = {"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready", version="local")}
            with self.subTest(entry_mode=entry_mode), _Harness(clis=fake_clis) as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r4p11.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r4p11.py", "src/r4p11.py")

                if entry_mode == "scheduler":
                    harness.create_run(
                        role="codex",
                        artifact_type="code",
                        paths=["src/r4p11.py"],
                        verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                    )
                    job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                    did = job["dispatchId"]
                    job["isolatedVerifyRequired"] = True
                    harness.app.scheduler._worker_runner = lambda _cli, workspace, **_kw: (
                        (Path(workspace) / "src" / "r4p11.py").write_text("x = 2\n", encoding="utf-8"),
                        WorkerRunOutcome(completed=True, exit_code=0, elapsed_sec=1.0, summary="done", session_id="s-1", actual_model="gpt-5"),
                    )[1]
                else:
                    harness.create_run(
                        role="geminiweb",
                        artifact_type="code",
                        paths=["src/r4p11.py"],
                        verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                    )
                    cl = harness.app.mcp_leases.claim_next("geminiweb")
                    did = cl["card"]["dispatchId"]
                    harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/r4p11.py", mode="write", content="x = 2\n")

                real_mark = harness.app.store.mark_dispatch_runtime

                def _fail_cleanup_pending(dispatch_id, *args, **kwargs):
                    pm = kwargs.get("proc_meta")
                    if isinstance(pm, dict) and pm.get("state") == "cleanup_pending":
                        raise OSError("simulated SQLite disk failure on cleanup_pending")
                    return real_mark(dispatch_id, *args, **kwargs)

                def _run_pid_then_drain_err(_argv, _cwd, on_progress=None, **_kw):
                    if on_progress is not None:
                        on_progress({"pid": 555001, "pgid": 555001, "runToken": "tok-r4p11"})
                    raise JobDrainUnverified("simulated Job Object drain failure")

                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_run_pid_then_drain_err),
                    mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
                    mock.patch.object(harness.app.store, "mark_dispatch_runtime", side_effect=_fail_cleanup_pending),
                ):
                    if entry_mode == "submit":
                        res = harness.app.mcp_leases.submit(did, role="geminiweb", summary="p11", passed=True)
                        self.assertFalse(res.get("accepted"))
                        self.assertFalse(res.get("retryInPlace"))
                        self.assertEqual(res.get("reasonCode"), "orphan_process_drain_unverified")
                        self.assertTrue(res.get("settled"))
                    elif entry_mode == "manual_verify":
                        with self.assertRaises(StoreError) as ctx:
                            harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                        self.assertEqual(ctx.exception.status, 409)
                        self.assertEqual(ctx.exception.code, "orphan_process_drain_unverified")
                    else:
                        harness.app.scheduler._execute_job(job, threading.Event())

                row = self._dispatch_row(harness, did)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["reason_code"], "orphan_process_drain_unverified")
                self.assertTrue(harness.app.store._is_dispatch_drain_held(row))
                meta = json.loads(row["proc_meta_json"])
                self.assertEqual(meta["state"], "cleanup_pending")
                self.assertTrue(meta["drainHeld"])
                self.assertTrue(meta["procDrainUnverified"])
                self.assertTrue(meta["containerName"])
                kept_snap = Path(meta["workspace"])
                self.assertTrue(kept_snap.is_dir())
                try:
                    # Restart recovery with container removed AND parent PID exited MUST stay locked!
                    with (
                        mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True),
                        mock.patch("teamupd.scheduler._is_pid_alive", return_value=False),
                    ):
                        rec, _ = harness.app.store.recover_orphaned_dispatches(
                            drain_orphan=drain_orphaned_dispatch_process,
                        )
                    self.assertEqual(rec, 0)
                    row_after = self._dispatch_row(harness, did)
                    self.assertTrue(harness.app.store._is_dispatch_drain_held(row_after))
                    self.assertTrue(json.loads(row_after["proc_meta_json"])["procDrainUnverified"])
                finally:
                    if kept_snap is not None and kept_snap.exists():
                        shutil.rmtree(kept_snap, ignore_errors=True)

        # Contrast: clean exit (no JobDrainUnverified) + container removal failed + mark OSError
        # persists cleanup_pending WITHOUT procDrainUnverified -> recovery unlocks cleanly on 1st pass!
        kept_snap_c: Path | None = None
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r4p11c.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r4p11c.py", "src/r4p11c.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/r4p11c.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/r4p11c.py", mode="write", content="x = 2\n")
            real_mark = harness.app.store.mark_dispatch_runtime

            def _fail_cp(dispatch_id, *args, **kwargs):
                pm = kwargs.get("proc_meta")
                if isinstance(pm, dict) and pm.get("state") == "cleanup_pending":
                    raise OSError("transient cleanup_pending write failure")
                return real_mark(dispatch_id, *args, **kwargs)

            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", return_value=HeadlessProcessResult("exited", 0, b"ok\n", b"")),
                mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
                mock.patch.object(harness.app.store, "mark_dispatch_runtime", side_effect=_fail_cp),
            ):
                res = harness.app.mcp_leases.submit(did, role="geminiweb", summary="clean exit fail rm", passed=True)
            self.assertEqual(res.get("reasonCode"), "orphan_process_drain_unverified")
            row_c = self._dispatch_row(harness, did)
            meta_c = json.loads(row_c["proc_meta_json"])
            self.assertEqual(meta_c["state"], "cleanup_pending")
            self.assertFalse(bool(meta_c.get("procDrainUnverified")))
            kept_snap_c = Path(meta_c["workspace"])
            self.assertTrue(kept_snap_c.is_dir())
            try:
                with mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True):
                    rec_c, _ = harness.app.store.recover_orphaned_dispatches(
                        drain_orphan=drain_orphaned_dispatch_process,
                    )
                self.assertEqual(rec_c, 1)
                self.assertFalse(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))
                self.assertFalse(kept_snap_c.exists())
            finally:
                if kept_snap_c is not None and kept_snap_c.exists():
                    shutil.rmtree(kept_snap_c, ignore_errors=True)

    def test_r4_p1_2_cross_gen_pid_rejected_and_windows_zero_terminate_on_unverified_or_recycled(self) -> None:
        from unittest import mock

        from teamupd import scheduler as sched_mod

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r4p12.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r4p12.py", "src/r4p12.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r4p12.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]

            harness.app.store.mark_dispatch_runtime(
                did,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "isolated": True,
                    "containerName": "teamup-verify-aaaa1111aaaa1111",
                    "runToken": "tok-a",
                    "workspace": "WA",
                },
            )
            # Cross-generation write (tok-b / container B / PID 123456789) MUST be rejected & set identityConflict.
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=123456789,
                pgid=123456789,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "isolated": True,
                    "containerName": "teamup-verify-bbbb2222bbbb2222",
                    "runToken": "tok-b",
                },
            )
            r_conf = self._dispatch_row(harness, did)
            m_conf = json.loads(r_conf["proc_meta_json"])
            self.assertIsNone(r_conf["pid"])
            self.assertIsNone(r_conf["pgid"])
            self.assertEqual(m_conf["runToken"], "tok-a")
            self.assertEqual(m_conf["containerName"], "teamup-verify-aaaa1111aaaa1111")
            self.assertTrue(m_conf["identityConflict"])

            # Same-generation backfill on a fresh dispatch DOES populate missing PID/PGID/startTicks.
            (harness.repo / "src" / "r4p12s.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r4p12s.py", "src/r4p12s.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r4p12s.py"])
            job2 = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did2 = job2["dispatchId"]
            harness.app.store.mark_dispatch_runtime(
                did2,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "isolated": True,
                    "containerName": "teamup-verify-dddd4444dddd4444",
                    "runToken": "tok-same",
                    "workspace": "WS",
                },
            )
            harness.app.store.mark_dispatch_runtime(
                did2,
                pid=44444,
                pgid=44444,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "isolated": True,
                    "containerName": "teamup-verify-dddd4444dddd4444",
                    "runToken": "tok-same",
                    "startTicks": 99001122,
                },
            )
            r_same = self._dispatch_row(harness, did2)
            m_same = json.loads(r_same["proc_meta_json"])
            self.assertEqual(r_same["pid"], 44444)
            self.assertEqual(r_same["pgid"], 44444)
            self.assertEqual(m_same["startTicks"], 99001122)
            self.assertFalse(bool(m_same.get("identityConflict")))

        # Windows single-handle drain guard checks (0 TerminateProcess / 0 taskkill on conflict/unverified/recycled).
        valid_cn = "teamup-verify-12345678"
        for label, meta, actual_ticks, expect_drained, expect_terms in (
            ("identity_conflict", {"state": "cleanup_pending", "identityConflict": True, "isolated": True, "containerName": valid_cn, "startTicks": 100}, 100, False, 0),
            ("proc_drain_unverified", {"state": "cleanup_pending", "procDrainUnverified": True, "isolated": True, "containerName": valid_cn, "startTicks": 100}, 100, False, 0),
            ("missing_start_ticks", {"state": "running", "isolated": True, "containerName": valid_cn}, 100, False, 0),
            ("recycled_pid", {"state": "running", "isolated": True, "containerName": valid_cn, "startTicks": 100}, 200, False, 0),
            ("verified_owned", {"state": "running", "isolated": True, "containerName": valid_cn, "startTicks": 100}, 100, True, 1),
        ):
            with self.subTest(win_case=label):
                fake_k32, state = _make_fake_win_k32(start_ticks=actual_ticks)
                with (
                    mock.patch.object(sched_mod.os, "name", "nt"),
                    mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True),
                    mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32),
                    mock.patch.object(sched_mod, "terminate_pids", side_effect=AssertionError("must not call bare-PID terminate_pids")),
                ):
                    ok, killed = sched_mod.drain_orphaned_dispatch_process({"pid": 123456789, "pgid": 123456789, "procMeta": meta})
                self.assertEqual(ok, expect_drained)
                self.assertEqual(state["terminate_calls"], expect_terms)
                if label in ("identity_conflict", "proc_drain_unverified"):
                    self.assertEqual(state["open_calls"], 0)
                if expect_terms == 0:
                    self.assertEqual(killed, [])
                else:
                    self.assertEqual(killed, [123456789])

    def test_r4_p1_3_invalid_container_name_fails_closed(self) -> None:
        from unittest import mock

        from teamupd import docker_verify
        from teamupd.scheduler import drain_orphaned_dispatch_process

        for bad_name in ("", "   ", "teamup-verify-bad", " teamup-verify-12345678 ", None):
            with self.subTest(bad_name=repr(bad_name)):
                with mock.patch("teamupd.docker_verify.subprocess.run") as mock_run:
                    self.assertFalse(docker_verify.cleanup_isolated_container(bad_name))  # type: ignore[arg-type]
                    drained, killed = drain_orphaned_dispatch_process({
                        "pid": None,
                        "pgid": None,
                        "procMeta": {
                            "state": "cleanup_pending",
                            "drainHeld": True,
                            "isolated": True,
                            "containerName": bad_name,
                        },
                    })
                    self.assertFalse(drained)
                    self.assertEqual(killed, [])
                    mock_run.assert_not_called()

        # Valid name fails when rm/inspect fails, succeeds only when inspect confirms absent.
        valid_name = "teamup-verify-12345678"
        fail_proc = subprocess.CompletedProcess([], 1, stdout="", stderr="Cannot connect to Docker daemon")
        absent_proc = subprocess.CompletedProcess([], 1, stdout="", stderr=f"Error response from daemon: No such object: {valid_name}")
        with mock.patch("teamupd.docker_verify.resolve_docker_exe", return_value="docker"):
            with mock.patch("teamupd.docker_verify.subprocess.run", return_value=fail_proc):
                self.assertFalse(docker_verify.cleanup_isolated_container(valid_name))
            with mock.patch("teamupd.docker_verify.subprocess.run", side_effect=[absent_proc, absent_proc]):
                self.assertTrue(docker_verify.cleanup_isolated_container(valid_name))

    def test_r4_p2_1_crash_before_settlement_active_held_row_unlocks_on_first_recovery(self) -> None:
        from unittest import mock

        from teamupd.scheduler import drain_orphaned_dispatch_process

        for active_status in ("running", "verifying"):
            with self.subTest(active_status=active_status), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r4p21.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r4p21.py", "src/r4p21.py")
                harness.create_run(role="codex", artifact_type="code", paths=["src/r4p21.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                snap = Path(tempfile.mkdtemp(prefix="teamup-iso-snap-"))
                try:
                    cname = "teamup-verify-feedface12345678"
                    harness.app.store.mark_dispatch_runtime(
                        did,
                        status=active_status,
                        proc_meta={
                            "state": "cleanup_pending",
                            "drainHeld": True,
                            "isolated": True,
                            "containerName": cname,
                            "runToken": "tok-p21",
                            "workspace": str(snap),
                        },
                    )
                    cleanup_calls = {"n": 0}

                    def _fake_cleanup(name: str) -> bool:
                        cleanup_calls["n"] += 1
                        return name == cname

                    with mock.patch("teamupd.docker_verify.cleanup_isolated_container", side_effect=_fake_cleanup):
                        rec1, _ = harness.app.store.recover_orphaned_dispatches(
                            drain_orphan=drain_orphaned_dispatch_process,
                        )
                        rec2, _ = harness.app.store.recover_orphaned_dispatches(
                            drain_orphan=drain_orphaned_dispatch_process,
                        )
                    self.assertEqual(rec1, 1)
                    self.assertEqual(rec2, 0)
                    self.assertEqual(cleanup_calls["n"], 1)
                    self.assertFalse(snap.exists())
                    row_done = self._dispatch_row(harness, did)
                    self.assertEqual(row_done["status"], "failed")
                    self.assertEqual(row_done["reason_code"], "headless_runner_interrupted")
                    self.assertFalse(harness.app.store._is_dispatch_drain_held(row_done))
                    meta_done = json.loads(row_done["proc_meta_json"])
                    self.assertEqual(meta_done["state"], "drained")
                    self.assertFalse(meta_done["drainHeld"])
                    self.assertFalse(meta_done["procDrainUnverified"])
                    self.assertFalse(meta_done["identityConflict"])
                finally:
                    if snap.exists():
                        import shutil

                        shutil.rmtree(snap, ignore_errors=True)

        # Contrast: CAS mismatch during probe refuses to unlock and keeps hold locked!
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r4p21cas.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r4p21cas.py", "src/r4p21cas.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r4p21cas.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(
                did,
                status="running",
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "isolated": True,
                    "containerName": "teamup-verify-0011223344556677",
                    "runToken": "tok-cas",
                },
            )

            def _mutate_during_probe(_item: dict) -> tuple[bool, list[int]]:
                harness.app.store.mark_dispatch_runtime(
                    did,
                    proc_meta={
                        "state": "cleanup_pending",
                        "drainHeld": True,
                        "procDrainUnverified": True,
                        "isolated": True,
                        "containerName": "teamup-verify-0011223344556677",
                        "runToken": "tok-cas",
                    },
                )
                return True, []

            harness.app.store.recover_orphaned_dispatches(drain_orphan=_mutate_during_probe)
            row_cas = self._dispatch_row(harness, did)
            self.assertEqual(row_cas["reason_code"], "orphan_process_drain_unverified")
            self.assertTrue(harness.app.store._is_dispatch_drain_held(row_cas))
            self.assertTrue(json.loads(row_cas["proc_meta_json"])["procDrainUnverified"])

    def test_r5_adversarial_identity_and_win32_regressions(self) -> None:
        from unittest import mock

        from teamupd import docker_verify, scheduler as sched_mod
        from trisession.headless_job import JobLaunchUnstarted

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r5adv.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r5adv.py", "src/r5adv.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r5adv.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]

            # 1) Identity-less hold fallback MUST NOT falsely stamp identityConflict=True.
            harness.app.store.mark_dispatch_runtime(
                did,
                proc_meta={
                    "state": "launching",
                    "runToken": "tok-r5",
                    "isolated": True,
                    "containerName": "teamup-verify-1234567890abcdef",
                },
            )
            harness.app.store.finish_dispatch(
                did,
                passed=False,
                reason_code="orphan_process_drain_unverified",
                proc_meta={"procDrainUnverified": True, "drainHeld": True},
            )
            m1 = json.loads(self._dispatch_row(harness, did)["proc_meta_json"])
            self.assertTrue(m1["procDrainUnverified"])
            self.assertTrue(m1["drainHeld"])
            self.assertFalse(bool(m1.get("identityConflict")))

            # 2) Cancelled drain-held row receiving late status-only mark_dispatch_runtime (no proc_meta)
            # MUST NOT stamp identityConflict=True.
            (harness.repo / "src" / "r5adv2.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r5adv2.py", "src/r5adv2.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r5adv2.py"])
            job2 = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did2 = job2["dispatchId"]
            with harness.app.store._tx() as (conn, _):
                conn.execute("UPDATE dispatches SET status = 'cancelled' WHERE dispatch_id = ?", (did2,))
            harness.app.store.mark_dispatch_runtime(
                did2,
                proc_meta={
                    "state": "running",
                    "drainHeld": True,
                    "runToken": "tok-c",
                    "isolated": True,
                    "containerName": "teamup-verify-abcdef0123456789",
                },
            )
            harness.app.store.mark_dispatch_runtime(did2, status="verifying")
            m2 = json.loads(self._dispatch_row(harness, did2)["proc_meta_json"])
            self.assertFalse(bool(m2.get("identityConflict")))

            # 3) Asymmetric merge: existing {pid, startTicks} without runToken + incoming {runToken, containerName}
            # MUST fail closed with identityConflict=True (never splice gen-B token onto gen-A pid).
            (harness.repo / "src" / "r5adv3.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r5adv3.py", "src/r5adv3.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r5adv3.py"])
            job3 = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did3 = job3["dispatchId"]
            harness.app.store.mark_dispatch_runtime(
                did3,
                pid=1111,
                pgid=1111,
                proc_meta={"state": "running", "pid": 1111, "pgid": 1111, "startTicks": 999},
            )
            harness.app.store.mark_dispatch_runtime(
                did3,
                pid=2222,
                pgid=2222,
                proc_meta={
                    "state": "cleanup_pending",
                    "drainHeld": True,
                    "runToken": "tok-b",
                    "containerName": "teamup-verify-bbbbbbbb",
                    "isolated": True,
                },
            )
            r3 = self._dispatch_row(harness, did3)
            m3 = json.loads(r3["proc_meta_json"])
            self.assertEqual(r3["pid"], 1111)
            self.assertTrue(m3["identityConflict"])
            self.assertNotIn("runToken", m3)
            self.assertNotIn("containerName", m3)

        # 4) docker_verify drained callback on JobLaunchUnstarted includes containerName so store accepts it.
        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        seen_metas: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            wt.mkdir()
            (wt / "a.py").write_text("x = 1\n", encoding="utf-8")
            with (
                mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                mock.patch("teamupd.docker_verify.run_headless_process", side_effect=JobLaunchUnstarted("enoent")),
            ):
                res_u = docker_verify.run_isolated_docker_verification(
                    wt, [{"name": "c", "argv": ["python", "-c", "1"]}], [], on_proc_meta=seen_metas.append,
                )
        self.assertEqual(res_u.reason_code, "isolated_verify_unavailable")
        self.assertEqual(seen_metas[-1]["state"], "drained")
        self.assertEqual(seen_metas[-1]["containerName"], seen_metas[0]["containerName"])

        # 5) Windows: pid=None with pgid set fails closed; isolated=True + drained missing containerName returns (False, [pid]).
        with mock.patch.object(sched_mod.os, "name", "nt"):
            self.assertEqual(
                sched_mod.drain_orphaned_dispatch_process({"pid": None, "pgid": 12345, "procMeta": {"state": "running"}}),
                (False, []),
            )
            fake_k32_miss, st_miss = _make_fake_win_k32(start_ticks=777)
            with (
                mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32_miss),
                mock.patch.object(sched_mod, "terminate_pids", side_effect=AssertionError("must not call bare-PID terminate_pids")),
            ):
                ok_miss, killed_miss = sched_mod.drain_orphaned_dispatch_process({
                    "pid": 88888,
                    "pgid": 88888,
                    "procMeta": {"state": "drained", "isolated": True, "startTicks": 777},
                })
            self.assertFalse(ok_miss)
            self.assertEqual(killed_miss, [88888])
            self.assertEqual(st_miss["terminate_calls"], 1)

            # 6) Real _win_kernel32 error codes: 5/8/query-fail -> alive=True; only 87 -> alive=False.
            fake_k32 = mock.Mock()
            fake_k32.OpenProcess.return_value = 0
            for err_code, expect_alive in ((5, True), (8, True), (6, True), (87, False)):
                with (
                    mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32),
                    mock.patch("ctypes.get_last_error", return_value=err_code),
                ):
                    self.assertEqual(sched_mod._is_pid_alive(99999), expect_alive, f"err={err_code}")

            if os.name == "nt":
                cur_ticks = sched_mod._read_windows_start_ticks(os.getpid())
                self.assertIsInstance(cur_ticks, int)
                self.assertGreater(cur_ticks, 0)


def _make_fake_win_k32(
    *,
    open_error: int | None = None,
    start_ticks: int = 1234,
    exit_code: int = 259,
    exit_code_ok: bool = True,
    get_times_ok: bool = True,
    terminate_ok: bool = True,
    wait_result: int = 0,
    handle_val: int = 0x1_0000_BEEF,
    on_open=None,
):
    import ctypes
    from unittest import mock

    state = {
        "open_calls": 0,
        "close_calls": 0,
        "terminate_calls": 0,
        "terminate_handles": [],
        "wait_handles": [],
        "exit_code": exit_code,
        "closed": False,
    }
    k32 = mock.Mock()

    def _open(_access, _inherit, _pid):
        state["open_calls"] += 1
        if on_open is not None:
            on_open(state["open_calls"])
        if open_error is not None:
            return 0
        return handle_val

    def _get_exit(h, code_ptr):
        if not exit_code_ok:
            return 0
        obj = ctypes.cast(code_ptr, ctypes.POINTER(ctypes.c_ulong))
        obj[0] = state["exit_code"]
        return 1

    def _get_times(h, ct_ptr, _et, _kt, _ut):
        if not get_times_ok:
            return 0
        ct = ct_ptr._obj
        ct.dwLowDateTime = start_ticks & 0xFFFFFFFF
        ct.dwHighDateTime = (start_ticks >> 32) & 0xFFFFFFFF
        return 1

    def _terminate(h, _code):
        state["terminate_calls"] += 1
        state["terminate_handles"].append(h)
        if not terminate_ok:
            return 0
        state["exit_code"] = 1
        return 1

    def _wait(h, _ms):
        state["wait_handles"].append(h)
        return wait_result

    def _close(h):
        state["close_calls"] += 1
        state["closed"] = True
        return 1

    k32.OpenProcess.side_effect = _open
    k32.GetExitCodeProcess.side_effect = _get_exit
    k32.GetProcessTimes.side_effect = _get_times
    k32.TerminateProcess.side_effect = _terminate
    k32.WaitForSingleObject.side_effect = _wait
    k32.CloseHandle.side_effect = _close
    return k32, state


class RemoteMcpR5CodexRegressionTests(unittest.TestCase):
    @staticmethod
    def _dispatch_row(harness: _Harness, dispatch_id: str):
        with harness.app.store._read() as conn:
            return conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()

    def test_r5_p1_1_cancelled_drain_clear_requires_exact_identity(self) -> None:
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r5p11.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r5p11.py", "src/r5p11.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r5p11.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            cname = "teamup-verify-aaaa2222bbbb3333"
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=77701,
                pgid=77701,
                proc_meta={
                    "state": "running",
                    "isolated": True,
                    "runToken": "t",
                    "containerName": cname,
                    "pid": 77701,
                    "pgid": 77701,
                    "startTicks": 12345,
                },
            )
            harness.app.store.cancel_run(run["taskRef"], prune=False)

            # Missing token, empty token, wrong token, missing containerName -> ALL stay held!
            for bad_meta in (
                {"state": "drained"},
                {"state": "drained", "runToken": ""},
                {"state": "drained", "runToken": "wrong"},
                {"state": "drained", "runToken": "t"},
                {"state": "drained", "runToken": "t", "containerName": "teamup-verify-99999999"},
            ):
                with self.subTest(bad_meta=bad_meta):
                    harness.app.store.mark_dispatch_runtime(did, proc_meta=bad_meta, clear_pid=True)
                    r = self._dispatch_row(harness, did)
                    self.assertTrue(harness.app.store._is_dispatch_drain_held(r))
                    self.assertEqual(r["pid"], 77701)

            # Exact matching runToken + containerName clears cleanly on non-strict cancelled hold.
            harness.app.store.mark_dispatch_runtime(
                did,
                proc_meta={"state": "drained", "runToken": "t", "containerName": cname},
                clear_pid=True,
            )
            r_ok = self._dispatch_row(harness, did)
            self.assertFalse(harness.app.store._is_dispatch_drain_held(r_ok))
            self.assertIsNone(r_ok["pid"])

            # Anonymous hold-flag addition still works WITHOUT setting identityConflict.
            (harness.repo / "src" / "r5p11f.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r5p11f.py", "src/r5p11f.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r5p11f.py"])
            job_f = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did_f = job_f["dispatchId"]
            harness.app.store.mark_dispatch_runtime(
                did_f,
                proc_meta={"state": "launching", "runToken": "tf", "isolated": True, "containerName": cname},
            )
            harness.app.store.finish_dispatch(
                did_f,
                passed=False,
                reason_code="orphan_process_drain_unverified",
                proc_meta={"procDrainUnverified": True, "drainHeld": True},
            )
            mf = json.loads(self._dispatch_row(harness, did_f)["proc_meta_json"])
            self.assertTrue(mf["procDrainUnverified"])
            self.assertFalse(bool(mf.get("identityConflict")))

    def test_r5_p1_2_windows_query_errors_fail_closed_in_recovery(self) -> None:
        from unittest import mock

        from teamupd import scheduler as sched_mod

        cname = "teamup-verify-11223344aabbccdd"
        for label, open_err, exit_ok, exit_code, expect_alive, expect_unlocked in (
            ("open_err_8", 8, True, 259, True, False),
            ("open_err_5", 5, True, 259, True, False),
            ("exit_code_query_fail", None, False, 259, True, False),
            ("open_err_87_absent", 87, True, 0, False, True),
            ("confirmed_exited", None, True, 0, False, True),
        ):
            with self.subTest(case=label), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r5p12.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r5p12.py", "src/r5p12.py")
                harness.create_run(role="codex", artifact_type="code", paths=["src/r5p12.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                harness.app.store.mark_dispatch_runtime(
                    did,
                    pid=55555,
                    pgid=55555,
                    proc_meta={
                        "state": "running",
                        "isolated": True,
                        "containerName": cname,
                        "runToken": "tok-q",
                        "startTicks": 1234,
                    },
                )
                fake_k32, state = _make_fake_win_k32(
                    open_error=open_err,
                    exit_code_ok=exit_ok,
                    exit_code=exit_code,
                    start_ticks=1234,
                )
                with (
                    mock.patch.object(sched_mod.os, "name", "nt"),
                    mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True) as mock_cleanup,
                    mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32),
                    mock.patch("ctypes.get_last_error", return_value=open_err or 0),
                ):
                    self.assertEqual(sched_mod._is_pid_alive(55555), expect_alive)
                    harness.app.store.recover_orphaned_dispatches(
                        drain_orphan=sched_mod.drain_orphaned_dispatch_process,
                    )
                self.assertEqual(state["terminate_calls"], 0)
                self.assertEqual(mock_cleanup.call_count, 1 if expect_unlocked else 0)
                row = self._dispatch_row(harness, did)
                if expect_unlocked:
                    self.assertFalse(harness.app.store._is_dispatch_drain_held(row))
                    self.assertEqual(row["reason_code"], "headless_runner_interrupted")
                    self.assertIsNone(row["pid"])
                else:
                    self.assertTrue(harness.app.store._is_dispatch_drain_held(row))
                    self.assertEqual(row["reason_code"], "orphan_process_drain_unverified")
                    self.assertEqual(row["pid"], 55555)

    def test_r5_p1_3_windows_verify_and_terminate_bound_to_single_handle(self) -> None:
        from unittest import mock

        from teamupd import scheduler as sched_mod

        # 1) Pre-check reuse (startTicks mismatch) -> unverified, 0 TerminateProcess calls.
        k_pre, st_pre = _make_fake_win_k32(start_ticks=6789)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_pre),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_pre["open_calls"], 1)
        self.assertEqual(st_pre["terminate_calls"], 0)
        self.assertEqual(st_pre["close_calls"], 1)

        # 2) Same-handle guarantee: even if a hypothetical 2nd OpenProcess would see PID switch to 6789,
        # OpenProcess is called EXACTLY once and TerminateProcess+WaitForSingleObject bind to that exact handle.
        k_mid, st_mid = _make_fake_win_k32(start_ticks=1234, handle_val=0x1_0000_CAFE)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_mid),
            mock.patch.object(sched_mod, "terminate_pids", side_effect=AssertionError("must not call bare-PID terminate_pids")),
        ):
            outcome, killed = sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234)
        self.assertEqual((outcome, killed), ("drained", [43210]))
        self.assertEqual(st_mid["open_calls"], 1)
        self.assertEqual(st_mid["terminate_handles"], [0x1_0000_CAFE])
        self.assertEqual(st_mid["wait_handles"], [0x1_0000_CAFE])
        self.assertEqual(st_mid["close_calls"], 1)

        # 3) WaitForSingleObject timeout (258) -> unverified, handle still closed.
        k_to, st_to = _make_fake_win_k32(start_ticks=1234, wait_result=258)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_to),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_to["close_calls"], 1)

        # 4) Access denied (err=5) -> unverified, 0 TerminateProcess calls, 0 CloseHandle calls.
        k_den, st_den = _make_fake_win_k32(open_error=5)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_den),
            mock.patch("ctypes.get_last_error", return_value=5),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_den["terminate_calls"], 0)
        self.assertEqual(st_den["close_calls"], 0)

        # 5) TerminateProcess==0: still active (259) -> unverified; already exited (0) -> gone.
        k_t_live, st_tl = _make_fake_win_k32(start_ticks=1234, terminate_ok=False, exit_code=259)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_t_live),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_tl["close_calls"], 1)

        k_t_gone, st_tg = _make_fake_win_k32(start_ticks=1234, terminate_ok=False, exit_code=259)
        orig_get_exit = k_t_gone.GetExitCodeProcess.side_effect
        def _flip_exit_after_term(h, code_ptr):
            if st_tg["terminate_calls"] > 0:
                st_tg["exit_code"] = 0
            return orig_get_exit(h, code_ptr)
        k_t_gone.GetExitCodeProcess.side_effect = _flip_exit_after_term
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_t_gone),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("gone", []))
        self.assertEqual(st_tg["close_calls"], 1)

        # 6) WAIT_FAILED (0xFFFFFFFF), GetProcessTimes failure, post-wait exit query fail, and DWORD overflow bounds.
        k_wf, st_wf = _make_fake_win_k32(start_ticks=1234, wait_result=0xFFFFFFFF)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_wf),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_wf["close_calls"], 1)

        k_gt, st_gt = _make_fake_win_k32(start_ticks=1234, get_times_ok=False)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_gt),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_gt["terminate_calls"], 0)
        self.assertEqual(st_gt["close_calls"], 1)

        k_pw, st_pw = _make_fake_win_k32(start_ticks=1234)
        orig_pw_exit = k_pw.GetExitCodeProcess.side_effect
        def _fail_post_wait_exit(h, code_ptr):
            if st_pw["wait_handles"]:
                return 0
            return orig_pw_exit(h, code_ptr)
        k_pw.GetExitCodeProcess.side_effect = _fail_post_wait_exit
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_pw),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234), ("unverified", []))
        self.assertEqual(st_pw["close_calls"], 1)

        k_ov, st_ov = _make_fake_win_k32(start_ticks=1234)
        with (
            mock.patch.object(sched_mod.os, "name", "nt"),
            mock.patch.object(sched_mod, "_win_kernel32", return_value=k_ov),
        ):
            self.assertEqual(sched_mod._drain_windows_owned_process((1 << 32) + 43210, expected_start_ticks=1234), ("unverified", []))
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234, wait_ms=0xFFFFFFFF), ("unverified", []))
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234, wait_ms=1 << 32), ("unverified", []))
            self.assertEqual(sched_mod._drain_windows_owned_process(43210, expected_start_ticks=1234, wait_ms=-1), ("unverified", []))
            self.assertTrue(sched_mod._is_pid_alive((1 << 32) + 43210))
        self.assertEqual(st_ov["open_calls"], 0)

    def test_r5_p2_1_conflict_flags_override_drained_shortcut(self) -> None:
        from teamupd.scheduler import drain_orphaned_dispatch_process
        from teamupd.store import StoreError

        for bad_flag in ("identityConflict", "procDrainUnverified"):
            with self.subTest(bad_flag=bad_flag), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r5p21.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r5p21.py", "src/r5p21.py")
                run = harness.create_run(role="codex", artifact_type="code", paths=["src/r5p21.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                card_id = job["cardId"]
                inconsistent_meta = {
                    "state": "drained",
                    "drainHeld": False,
                    bad_flag: True,
                }
                with harness.app.store._tx() as (conn, _):
                    conn.execute(
                        "UPDATE dispatches SET status = 'cancelled', pid = NULL, pgid = NULL, proc_meta_json = ? "
                        "WHERE dispatch_id = ?",
                        (json.dumps(inconsistent_meta, separators=(",", ":")), did),
                    )
                row = self._dispatch_row(harness, did)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(row))
                self.assertFalse(harness.app.store._is_dispatch_confirmed_drained(row))
                harness.app.store.recover_orphaned_dispatches(drain_orphan=drain_orphaned_dispatch_process)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))
                with self.assertRaises(StoreError) as ctx:
                    harness.app.store.retry_card(run["taskRef"], card_id=card_id, drain_orphan=drain_orphaned_dispatch_process)
                self.assertEqual(ctx.exception.code, "orphan_process_drain_unverified")

        # Contrast: normal confirmed-drained historical row with legacy reason_code stays UNLOCKED.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r5p21ok.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r5p21ok.py", "src/r5p21ok.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r5p21ok.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            clean_meta = {
                "state": "drained",
                "drainHeld": False,
                "procDrainUnverified": False,
                "identityConflict": False,
            }
            with harness.app.store._tx() as (conn, _):
                conn.execute(
                    "UPDATE dispatches SET status = 'cancelled', reason_code = 'orphan_process_drain_unverified', "
                    "pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                    (json.dumps(clean_meta, separators=(",", ":")), did),
                )
            row_ok = self._dispatch_row(harness, did)
            self.assertFalse(harness.app.store._is_dispatch_drain_held(row_ok))
            self.assertTrue(harness.app.store._is_dispatch_confirmed_drained(row_ok))

    def test_r6_adversarial_active_drain_legacy_pid_isolated_and_mcp_flags(self) -> None:
        from unittest import mock

        from teamupd import mcp_bridge, scheduler as sched_mod

        cname = "teamup-verify-aabbccdd11223344"

        # 1) P1-A1: active (running) mark_dispatch_runtime(state='drained') requires exact identity & preserves fields.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r6a1.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r6a1.py", "src/r6a1.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r6a1.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=11111,
                pgid=11111,
                proc_meta={"state": "running", "isolated": True, "containerName": cname, "runToken": "tok-live", "startTicks": 99},
            )
            for bad_meta in (
                {"state": "drained"},
                {"state": "drained", "runToken": "tok-wrong", "containerName": cname},
                {"state": "drained", "runToken": "tok-live"},
            ):
                harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta=bad_meta)
                r = self._dispatch_row(harness, did)
                m = json.loads(r["proc_meta_json"])
                self.assertEqual(r["pid"], 11111)
                self.assertEqual(m["runToken"], "tok-live")
                self.assertEqual(m["containerName"], cname)
                self.assertEqual(m["state"], "running")
            harness.app.store.mark_dispatch_runtime(
                did,
                clear_pid=True,
                proc_meta={"state": "drained", "runToken": "tok-live", "containerName": cname},
            )
            r_ok = self._dispatch_row(harness, did)
            m_ok = json.loads(r_ok["proc_meta_json"])
            self.assertIsNone(r_ok["pid"])
            self.assertEqual(m_ok["state"], "drained")
            self.assertTrue(m_ok["isolated"])
            self.assertEqual(m_ok["containerName"], cname)

        # 2) P1-A2 & P1-A3: anonymous drained cannot clear PID-only / SQL-PID-only / isolated-no-containerName rows.
        for label, sql_pid, meta, bad_in in (
            ("json_pid_only", 22222, {"state": "running", "pid": 22222, "pgid": 22222, "startTicks": 555}, {"state": "drained"}),
            ("sql_pid_only", 33333, {"state": "launching", "workerEntered": True}, {"state": "drained"}),
            ("isolated_no_cn", None, {"state": "launching", "isolated": True, "runToken": "t-iso"}, {"state": "drained", "runToken": "t-iso"}),
        ):
            with self.subTest(case=label), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r6a2.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r6a2.py", "src/r6a2.py")
                harness.create_run(role="codex", artifact_type="code", paths=["src/r6a2.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                with harness.app.store._tx() as (conn, _):
                    conn.execute(
                        "UPDATE dispatches SET status = 'cancelled', pid = ?, pgid = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                        (sql_pid, sql_pid, json.dumps({**meta, "drainHeld": True}, separators=(",", ":")), did),
                    )
                harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta=bad_in)
                r = self._dispatch_row(harness, did)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(r))

        # 3) P2-A5: cancelled row with state='drained' AND non-NULL SQL pid remains drain-held.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r6a5.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r6a5.py", "src/r6a5.py")
            harness.create_run(role="codex", artifact_type="code", paths=["src/r6a5.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            with harness.app.store._tx() as (conn, _):
                conn.execute(
                    "UPDATE dispatches SET status = 'cancelled', pid = 44444, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                    (json.dumps({"state": "drained", "drainHeld": False}, separators=(",", ":")), did),
                )
            r = self._dispatch_row(harness, did)
            self.assertTrue(harness.app.store._is_dispatch_drain_held(r))
            self.assertFalse(harness.app.store._is_dispatch_confirmed_drained(r))

        # 4) P1-B1 & P1-B3: Windows isolated=True + state='drained' + pid!=None + gone still cleans container ONCE;
        # live PID cleans container ONCE (after terminate).
        for label, exit_code, meta_state, expect_terms in (
            ("drained_state_but_pid_gone", 0, "drained", 0),
            ("live_pid_terminated_once", 259, "running", 1),
        ):
            with self.subTest(win_iso=label):
                fake_k32, state = _make_fake_win_k32(exit_code=exit_code, start_ticks=777)
                with (
                    mock.patch.object(sched_mod.os, "name", "nt"),
                    mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True) as mock_cleanup,
                    mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32),
                ):
                    ok, _ = sched_mod.drain_orphaned_dispatch_process({
                        "pid": 55555,
                        "pgid": 55555,
                        "procMeta": {"state": meta_state, "isolated": True, "containerName": cname, "startTicks": 777},
                    })
                self.assertTrue(ok)
                self.assertEqual(state["terminate_calls"], expect_terms)
                self.assertEqual(mock_cleanup.call_count, 1)

        # 5) P2-A6: mcp_bridge.McpLeaseManager._detail_card_drain_held honors identityConflict, procDrainUnverified, cleanup_pending.
        for bad_meta in (
            {"state": "drained", "drainHeld": False, "identityConflict": True},
            {"state": "drained", "drainHeld": False, "procDrainUnverified": True},
            {"state": "cleanup_pending", "drainHeld": False},
        ):
            card = {
                "cardId": "C1",
                "runs": [{"reasonCode": "orphan_process_drain_unverified", "procMeta": bad_meta}],
            }
            self.assertTrue(mcp_bridge.McpLeaseManager._detail_card_drain_held(card, {}, "C1", set()))
        clean_card = {
            "cardId": "C1",
            "runs": [{"reasonCode": "orphan_process_drain_unverified", "procMeta": {"state": "drained", "drainHeld": False}}],
        }
        self.assertFalse(mcp_bridge.McpLeaseManager._detail_card_drain_held(clean_card, {}, "C1", set()))


class RemoteMcpR6CodexRegressionTests(unittest.TestCase):
    @staticmethod
    def _dispatch_row(harness: _Harness, dispatch_id: str):
        with harness.app.store._read() as conn:
            return conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()

    def test_r6_p1_1_online_windows_job_leader_exit_holds_until_whole_job_drains(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows Job Object regression runs on nt")
        from unittest import mock

        from teamupd import scheduler as sched_mod
        from trisession import headless_job

        real_stop_and_wait = headless_job._stop_and_wait

        # 1) Leader spawns sleeping child and exits; sync point pauses BEFORE _stop_and_wait drains the Job.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r6p11.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r6p11.py", "src/r6p11.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r6p11.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            card_id = job["cardId"]
            run_token = "tok-r6-job-1"

            entered_stop = threading.Event()
            release_stop = threading.Event()
            registered = threading.Event()
            holder: dict[str, object] = {}

            child_script = (
                "import subprocess, sys; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)']); "
                "sys.exit(0)"
            )

            def _wrapped_stop_and_wait(api, j_handle, proc_handle):
                holder["active_before"] = headless_job._active_processes(api, j_handle)
                entered_stop.set()
                release_stop.wait(timeout=15.0)
                return real_stop_and_wait(api, j_handle, proc_handle)

            def _on_progress(info):
                if info.get("pid") and not registered.is_set():
                    meta = {
                        "state": "running",
                        "pid": int(info["pid"]),
                        "runToken": run_token,
                        "workspace": str(harness.repo),
                    }
                    if info.get("startTicks") is not None:
                        meta["startTicks"] = int(info["startTicks"])
                    harness.app.store.mark_dispatch_runtime(did, pid=int(info["pid"]), proc_meta=meta)
                    holder["pid"] = int(info["pid"])
                    holder["startTicks"] = info.get("startTicks")
                    registered.set()

            def _runner():
                try:
                    holder["res"] = headless_job.run_headless_process(
                        [sys.executable, "-c", child_script],
                        harness.repo,
                        timeout=20.0,
                        env={**os.environ, "TEAMUP_RUN_TOKEN": run_token},
                        on_progress=_on_progress,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                    holder["exc"] = exc

            with mock.patch.object(headless_job, "_stop_and_wait", side_effect=_wrapped_stop_and_wait):
                worker = threading.Thread(target=_runner, daemon=True)
                worker.start()
                try:
                    self.assertTrue(registered.wait(timeout=10.0), "job did not register PID")
                    self.assertTrue(entered_stop.wait(timeout=10.0), "leader did not reach _stop_and_wait")
                    self.assertGreaterEqual(int(holder.get("active_before") or 0), 1)

                    _detail, _pids, cancelled_ids = harness.app.store.retry_card(
                        run["taskRef"],
                        card_id=card_id,
                        drain_orphan=sched_mod.drain_orphaned_dispatch_process,
                    )
                    self.assertEqual(cancelled_ids, [did])
                    ok_early, unv_early = harness.app.store.drain_dispatches(
                        cancelled_ids,
                        drain_orphan=sched_mod.drain_orphaned_dispatch_process,
                    )
                    self.assertFalse(ok_early)
                    self.assertEqual(unv_early, [did])
                    self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))
                    self.assertIsNone(
                        harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4)
                    )
                finally:
                    release_stop.set()
                    worker.join(timeout=15.0)
                    self.assertFalse(worker.is_alive(), "headless job thread hung")

            self.assertNotIn("exc", holder)
            ok_after, unv_after = harness.app.store.drain_dispatches(
                [did],
                drain_orphan=sched_mod.drain_orphaned_dispatch_process,
            )
            self.assertTrue(ok_after)
            self.assertEqual(unv_after, [])
            self.assertFalse(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))
            harness.app.store.retry_card(
                run["taskRef"],
                card_id=card_id,
                drain_orphan=sched_mod.drain_orphaned_dispatch_process,
            )
            reclaimed_after = harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4)
            self.assertIsNotNone(reclaimed_after)
            self.assertEqual(reclaimed_after["cardId"], card_id)

        # 2) Normal childless exit drains cleanly and unlocks.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r6p11c.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r6p11c.py", "src/r6p11c.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r6p11c.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            run_token = "tok-r6-job-childless"
            captured: dict[str, object] = {}

            def _on_prog_c(info):
                if info.get("pid") and "pid" not in captured:
                    captured["pid"] = int(info["pid"])
                    captured["startTicks"] = info.get("startTicks")

            res = headless_job.run_headless_process(
                [sys.executable, "-c", "print('ok')"],
                harness.repo,
                timeout=10.0,
                env={**os.environ, "TEAMUP_RUN_TOKEN": run_token},
                on_progress=_on_prog_c,
            )
            self.assertEqual(res.status, "exited")
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=int(captured["pid"]),
                proc_meta={
                    "state": "running",
                    "runToken": run_token,
                    "startTicks": captured.get("startTicks"),
                },
            )
            _d, _p, cancelled_ids = harness.app.store.retry_card(
                run["taskRef"],
                card_id=job["cardId"],
                drain_orphan=sched_mod.drain_orphaned_dispatch_process,
            )
            ok_c, _ = harness.app.store.drain_dispatches(
                cancelled_ids,
                drain_orphan=sched_mod.drain_orphaned_dispatch_process,
            )
            self.assertTrue(ok_c)
            self.assertFalse(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

        # 3) Late unverified receipt: even after leader PID is dead (err=87), failed _stop_and_wait keeps lock.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r6p11u.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r6p11u.py", "src/r6p11u.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r6p11u.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            run_token = "tok-r6-job-unverified"
            captured_u: dict[str, object] = {}

            def _fail_stop(api, j_handle, proc_handle):
                real_stop_and_wait(api, j_handle, proc_handle)
                raise headless_job.JobDrainUnverified("simulated stop failure")

            def _on_prog_u(info):
                if info.get("pid") and "pid" not in captured_u:
                    captured_u["pid"] = int(info["pid"])
                    captured_u["startTicks"] = info.get("startTicks")

            with mock.patch.object(headless_job, "_stop_and_wait", side_effect=_fail_stop):
                with self.assertRaises(headless_job.JobDrainUnverified):
                    headless_job.run_headless_process(
                        [sys.executable, "-c", "import sys; sys.exit(0)"],
                        harness.repo,
                        timeout=10.0,
                        env={**os.environ, "TEAMUP_RUN_TOKEN": run_token},
                        on_progress=_on_prog_u,
                    )
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=int(captured_u["pid"]),
                proc_meta={
                    "state": "running",
                    "runToken": run_token,
                    "startTicks": captured_u.get("startTicks"),
                },
            )
            _d, _p, cancelled_ids = harness.app.store.retry_card(
                run["taskRef"],
                card_id=job["cardId"],
                drain_orphan=sched_mod.drain_orphaned_dispatch_process,
            )
            ok_u, unv_u = harness.app.store.drain_dispatches(
                cancelled_ids,
                drain_orphan=sched_mod.drain_orphaned_dispatch_process,
            )
            self.assertFalse(ok_u)
            self.assertEqual(unv_u, [did])
            self.assertIsNone(
                harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4)
            )

            # 4) Isolated container gate contrast: even when job receipt is 'drained', bad container fails closed.
            with mock.patch.object(headless_job, "wait_in_process_headless_job_drain", return_value="drained"):
                ok_iso, _ = sched_mod.drain_orphaned_dispatch_process({
                    "pid": 55555,
                    "procMeta": {
                        "state": "running",
                        "isolated": True,
                        "containerName": "invalid-container-name",
                        "runToken": "tok-iso-check",
                    },
                })
            self.assertFalse(ok_iso)

        # 5) P1-A2: stale unverified receipt (empty token/ticks) must NOT poison newer strong-matched drained receipt;
        # and querying the stale generation still returns 'unverified'.
        gen1 = headless_job._ActiveHeadlessJob(
            entry_id=9000001,
            pid=77777,
            start_ticks=None,
            run_token="",
            done_event=threading.Event(),
            drained_ok=False,
        )
        gen1.done_event.set()
        gen2 = headless_job._ActiveHeadlessJob(
            entry_id=9000002,
            pid=77777,
            start_ticks=88888888,
            run_token="tok-gen2-clean",
            done_event=threading.Event(),
            drained_ok=True,
        )
        gen2.done_event.set()
        with headless_job._ACTIVE_JOBS_LOCK:
            headless_job._UNVERIFIED_JOB_RECEIPTS.append(gen1)
            headless_job._RECENT_JOB_RECEIPTS.append(gen2)
        try:
            self.assertEqual(
                headless_job.wait_in_process_headless_job_drain(
                    pid=77777, start_ticks=88888888, run_token="tok-gen2-clean", timeout_sec=0.1,
                ),
                "drained",
            )
            self.assertEqual(
                headless_job.wait_in_process_headless_job_drain(
                    pid=77777, start_ticks=None, run_token="", timeout_sec=0.1,
                ),
                "unverified",
            )
        finally:
            with headless_job._ACTIVE_JOBS_LOCK:
                if gen1 in headless_job._UNVERIFIED_JOB_RECEIPTS:
                    headless_job._UNVERIFIED_JOB_RECEIPTS.remove(gen1)
                if gen2 in headless_job._RECENT_JOB_RECEIPTS:
                    headless_job._RECENT_JOB_RECEIPTS.remove(gen2)

    def test_r6_p1_2_cancelled_non_null_pid_or_pgid_historical_rows_held_across_all_paths(self) -> None:
        from teamupd.store import StoreError

        for label, sql_pid, sql_pgid in (
            ("pid_only", 55555, None),
            ("pgid_only", None, 55555),
        ):
            with self.subTest(case=label), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "c1.py").write_text("a = 1\n", encoding="utf-8")
                (harness.repo / "src" / "c2.py").write_text("b = 1\n", encoding="utf-8")
                _git_commit_repo(harness.repo, "seed c1", "src/c1.py")
                harness.base_commit = _git_commit_repo(harness.repo, "seed c2", "src/c2.py")
                run = harness.store.create_run(
                    project_id=harness.project["project_id"],
                    title="R6 P1-2 test",
                    base_commit=harness.base_commit,
                    cards=[
                        {"cardId": "C1", "title": "C1", "summary": "first", "paths": ["src/c1.py"], "eligibleRoles": ["codex"], "maxAttempts": 2},
                        {"cardId": "C2", "title": "C2", "summary": "second", "paths": ["src/c2.py"], "eligibleRoles": ["codex"], "maxAttempts": 2, "dependsOn": ["C1"]},
                    ],
                    approval_mode="auto",
                )
                harness.store.approve_run(run["taskRef"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                self.assertEqual(job["cardId"], "C1")

                # Real retry_card then stamp the historical anomaly shape: cancelled + non-NULL pid/pgid + state='drained'.
                harness.app.store.retry_card(run["taskRef"], card_id="C1", drain_orphan=lambda _item: (True, []))
                with harness.app.store._tx() as (conn, _):
                    conn.execute(
                        "UPDATE dispatches SET status = 'cancelled', reason_code = 'pool_card_retry_requested', "
                        "pid = ?, pgid = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                        (sql_pid, sql_pgid, json.dumps({"state": "drained", "drainHeld": False}, separators=(",", ":")), did),
                    )
                self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

                calls: list[dict] = []

                def _refuse(item):
                    calls.append(item)
                    return False, []

                ok_d, unv_d = harness.app.store.drain_dispatches([did], drain_orphan=_refuse)
                self.assertFalse(ok_d)
                self.assertEqual(unv_d, [did])
                calls_after_drain = len(calls)
                self.assertGreaterEqual(calls_after_drain, 1)

                # Reset to exact historical anomaly (no hold flags) to verify startup recovery independently.
                with harness.app.store._tx() as (conn, _):
                    conn.execute(
                        "UPDATE dispatches SET status = 'cancelled', reason_code = 'pool_card_retry_requested', "
                        "pid = ?, pgid = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                        (sql_pid, sql_pgid, json.dumps({"state": "drained", "drainHeld": False}, separators=(",", ":")), did),
                    )
                rec_calls: list[dict] = []
                harness.app.store.recover_orphaned_dispatches(drain_orphan=lambda item: (rec_calls.append(item) or (False, [])))
                self.assertGreaterEqual(len(rec_calls), 1)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

                # Reset again to exact historical anomaly and verify claim_next_dispatch blocks BOTH C1 and C2!
                with harness.app.store._tx() as (conn, _):
                    conn.execute(
                        "UPDATE dispatches SET status = 'cancelled', reason_code = 'pool_card_retry_requested', "
                        "pid = ?, pgid = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                        (sql_pid, sql_pgid, json.dumps({"state": "drained", "drainHeld": False}, separators=(",", ":")), did),
                    )
                self.assertIsNone(
                    harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4)
                )
                with self.assertRaises(StoreError) as ctx:
                    harness.app.store.retry_card(run["taskRef"], card_id="C1", drain_orphan=_refuse)
                self.assertEqual(ctx.exception.code, "orphan_process_drain_unverified")

                # Contrast: once startup recovery confirms drained, historical row clears pid/pgid and unlocks C1!
                rec_ok_count, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=lambda _item: (True, []))
                self.assertEqual(rec_ok_count, 1)
                r_clr = self._dispatch_row(harness, did)
                self.assertIsNone(r_clr["pid"])
                self.assertIsNone(r_clr["pgid"])
                self.assertFalse(harness.app.store._is_dispatch_drain_held(r_clr))
                harness.app.store.retry_card(run["taskRef"], card_id="C1", drain_orphan=lambda _item: (True, []))
                reclaimed = harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4)
                self.assertIsNotNone(reclaimed)
                self.assertEqual(reclaimed["cardId"], "C1")

    def test_r6_p2_1_sql_json_pid_or_pgid_conflict_rejects_stale_drained_callback(self) -> None:
        for label, field, old_val, new_val in (
            ("pid_conflict", "pid", 11001, 22002),
            ("pgid_conflict", "pgid", 11001, 22002),
        ):
            with self.subTest(case=label), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r6p21.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r6p21.py", "src/r6p21.py")
                run = harness.create_run(role="codex", artifact_type="code", paths=["src/r6p21.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]

                if field == "pid":
                    harness.app.store.mark_dispatch_runtime(did, pid=old_val, proc_meta={"state": "running", "pid": old_val})
                    harness.app.store.mark_dispatch_runtime(did, pid=new_val)
                else:
                    harness.app.store.mark_dispatch_runtime(did, pgid=old_val, proc_meta={"state": "running", "pgid": old_val})
                    harness.app.store.mark_dispatch_runtime(did, pgid=new_val)

                harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
                harness.app.store.mark_dispatch_runtime(
                    did,
                    clear_pid=True,
                    proc_meta={"state": "drained", field: old_val},
                )
                r = self._dispatch_row(harness, did)
                self.assertEqual(r[field], new_val)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(r))

                # Anonymous hold-flag addition still succeeds without setting identityConflict.
                harness.app.store.finish_dispatch(
                    did,
                    passed=False,
                    reason_code="orphan_process_drain_unverified",
                    proc_meta={"procDrainUnverified": True, "drainHeld": True},
                )
                m = json.loads(self._dispatch_row(harness, did)["proc_meta_json"])
                self.assertTrue(m["procDrainUnverified"])
                self.assertFalse(bool(m.get("identityConflict")))

        # Contrasts: exact matching generation clears; SQL-only legacy requires exact SQL PID match.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r6p21ok.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r6p21ok.py", "src/r6p21ok.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r6p21ok.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(did, pid=33003, proc_meta={"state": "running", "pid": 33003})
            harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
            harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta={"state": "drained", "pid": 33003})
            r_ok = self._dispatch_row(harness, did)
            self.assertIsNone(r_ok["pid"])
            self.assertFalse(harness.app.store._is_dispatch_drain_held(r_ok))

            # P2-B4: even when runToken matches and JSON lacks pid, conflicting incoming pid vs SQL pid is rejected.
            self.assertFalse(
                harness.app.store._identity_matches_for_drain_clear(
                    {"runToken": "tok-1"},
                    {"state": "drained", "runToken": "tok-1", "pid": 999},
                    existing_pid=123,
                )
            )
            self.assertTrue(
                harness.app.store._identity_matches_for_drain_clear(
                    {"runToken": "tok-1"},
                    {"state": "drained", "runToken": "tok-1", "pid": 123},
                    existing_pid=123,
                )
            )


class RemoteMcpR7CodexRegressionTests(unittest.TestCase):
    @staticmethod
    def _dispatch_row(harness: _Harness, dispatch_id: str):
        with harness.app.store._read() as conn:
            return conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()

    def test_r7_p1_1_sql_json_pid_pgid_conflict_blocked_across_all_drain_paths(self) -> None:
        from unittest import mock

        from teamupd import scheduler as sched_mod
        from teamupd.store import StoreError

        cname = "teamup-verify-1111222233334444"
        for label, field, old_val, new_val in (
            ("pid_conflict", "pid", 11001, 22002),
            ("pgid_conflict", "pgid", 11001, 22002),
        ):
            with self.subTest(case=label), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r7p11.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r7p11.py", "src/r7p11.py")
                run = harness.create_run(role="codex", artifact_type="code", paths=["src/r7p11.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                card_id = job["cardId"]

                if field == "pid":
                    harness.app.store.mark_dispatch_runtime(did, pid=old_val, proc_meta={"state": "running", "pid": old_val})
                    harness.app.store.mark_dispatch_runtime(did, pid=new_val)
                else:
                    harness.app.store.mark_dispatch_runtime(did, pgid=old_val, proc_meta={"state": "running", "pgid": old_val})
                    harness.app.store.mark_dispatch_runtime(did, pgid=new_val)

                harness.app.store.retry_card(run["taskRef"], card_id=card_id, drain_orphan=lambda _item: (False, []))

                # (a) Callback matching stale JSON value rejected.
                harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta={"state": "drained", field: old_val})
                self.assertEqual(self._dispatch_row(harness, did)[field], new_val)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

                # (a2) Non-drained clear_pid or overwrite cannot erase SQL/JSON conflict on a held cancelled row.
                if field == "pid":
                    harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta={"state": "running"})
                    harness.app.store.mark_dispatch_runtime(did, pid=old_val)
                else:
                    harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta={"state": "running"})
                    harness.app.store.mark_dispatch_runtime(did, pgid=old_val)
                self.assertEqual(self._dispatch_row(harness, did)[field], new_val)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

                # (b) Online drain_dispatches blocks without invoking drain_orphan.
                drain_calls = 0

                def _always_gone(_item):
                    nonlocal drain_calls
                    drain_calls += 1
                    return True, []

                ok_d, unv_d = harness.app.store.drain_dispatches([did], drain_orphan=_always_gone)
                self.assertFalse(ok_d)
                self.assertEqual(unv_d, [did])
                self.assertEqual(drain_calls, 0)
                self.assertEqual(self._dispatch_row(harness, did)[field], new_val)

                # (c) Startup recover_orphaned_dispatches blocks without invoking drain_orphan.
                rec_cnt, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=_always_gone)
                self.assertEqual(rec_cnt, 0)
                self.assertEqual(drain_calls, 0)
                self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

                # (d) retry_card / _verify_and_clear_card_drain_holds blocks with 409 without invoking drain_orphan.
                with self.assertRaises(StoreError) as ctx:
                    harness.app.store.retry_card(run["taskRef"], card_id=card_id, drain_orphan=_always_gone)
                self.assertEqual(ctx.exception.code, "orphan_process_drain_unverified")
                self.assertEqual(drain_calls, 0)
                self.assertIsNone(harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4))

                # (e) Direct scheduler drain_orphaned_dispatch_process refuses before Win32 OpenProcess or container cleanup.
                fake_k32, kstate = _make_fake_win_k32(open_error=87)
                with (
                    mock.patch.object(sched_mod.os, "name", "nt"),
                    mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32),
                    mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True) as mock_cleanup,
                    mock.patch("ctypes.get_last_error", return_value=87),
                ):
                    ok_direct, killed_direct = sched_mod.drain_orphaned_dispatch_process({
                        field: new_val,
                        "procMeta": {"state": "running", "isolated": True, "containerName": cname, field: old_val},
                    })
                self.assertFalse(ok_direct)
                self.assertEqual(killed_direct, [])
                self.assertEqual(kstate["open_calls"], 0)
                self.assertEqual(mock_cleanup.call_count, 0)

        # JSON-only legacy record (SQL pid/pgid NULL, JSON pid present) must fail closed, never return (True, []).
        self.assertEqual(
            sched_mod.drain_orphaned_dispatch_process({"pid": None, "pgid": None, "procMeta": {"state": "running", "pid": 11001}}),
            (False, []),
        )

        # Contrasts: single-sided SQL-only legacy record and matching SQL==JSON record both probe and unlock cleanly.
        for label, meta_payload in (
            ("sql_only", {"state": "running"}),
            ("sql_json_match", {"state": "running", "pid": 44004}),
        ):
            with self.subTest(contrast=label), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r7ok.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r7ok.py", "src/r7ok.py")
                run = harness.create_run(role="codex", artifact_type="code", paths=["src/r7ok.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                harness.app.store.mark_dispatch_runtime(did, pid=44004, proc_meta=meta_payload)
                harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
                called = 0

                def _confirm(_item):
                    nonlocal called
                    called += 1
                    return True, []

                ok_c, _ = harness.app.store.drain_dispatches([did], drain_orphan=_confirm)
                self.assertTrue(ok_c)
                self.assertEqual(called, 1)
                self.assertIsNone(self._dispatch_row(harness, did)["pid"])

    def test_r7_p1_2_weak_active_wait_never_overrides_prior_failure_or_unlocks_without_strong_proof(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows in-process Job receipt semantics run on nt")
        from unittest import mock

        from teamupd import scheduler as sched_mod
        from trisession import headless_job

        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r7p12.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r7p12.py", "src/r7p12.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r7p12.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            card_id = job["cardId"]

            harness.app.store.mark_dispatch_runtime(
                did,
                pid=94001,
                proc_meta={"state": "running", "pid": 94001, "runToken": "tok-old"},
            )
            harness.app.store.retry_card(run["taskRef"], card_id=card_id, drain_orphan=lambda _item: (False, []))

            old_bad = headless_job._ActiveHeadlessJob(
                entry_id=9100001,
                pid=94001,
                start_ticks=None,
                run_token="tok-old",
                done_event=threading.Event(),
                drained_ok=False,
            )
            old_bad.done_event.set()
            new_active = headless_job._ActiveHeadlessJob(
                entry_id=9100002,
                pid=94001,
                start_ticks=1234,
                run_token="",
                done_event=threading.Event(),
                drained_ok=None,
            )
            with headless_job._ACTIVE_JOBS_LOCK:
                headless_job._UNVERIFIED_JOB_RECEIPTS.append(old_bad)
                headless_job._ACTIVE_JOBS[new_active.entry_id] = new_active

            finisher = None
            try:
                # Before new_active finishes, old generation is unverified.
                self.assertEqual(
                    headless_job.wait_in_process_headless_job_drain(pid=94001, start_ticks=None, run_token="tok-old", timeout_sec=0.1),
                    "unverified",
                )

                # Finish new_active mid-wait into _RECENT_JOB_RECEIPTS (drained_ok=True).
                def _finish_new():
                    time.sleep(0.05)
                    with headless_job._ACTIVE_JOBS_LOCK:
                        headless_job._ACTIVE_JOBS.pop(new_active.entry_id, None)
                        new_active.drained_ok = True
                        headless_job._RECENT_JOB_RECEIPTS.append(new_active)
                    new_active.done_event.set()

                finisher = threading.Thread(target=_finish_new, daemon=True)
                finisher.start()
                with mock.patch.object(sched_mod, "_drain_windows_owned_process", side_effect=AssertionError("must not fall through")):
                    ok_d, unv_d = harness.app.store.drain_dispatches(
                        [did],
                        drain_orphan=sched_mod.drain_orphaned_dispatch_process,
                    )
                finisher.join(timeout=5.0)
                self.assertFalse(ok_d)
                self.assertEqual(unv_d, [did])
                self.assertIsNone(harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4))
                # After new_active completes, old generation is STILL unverified, while strong new generation is drained.
                self.assertEqual(
                    headless_job.wait_in_process_headless_job_drain(pid=94001, start_ticks=None, run_token="tok-old", timeout_sec=0.1),
                    "unverified",
                )
                self.assertEqual(
                    headless_job.wait_in_process_headless_job_drain(pid=94001, start_ticks=1234, run_token="", timeout_sec=0.1),
                    "drained",
                )
            finally:
                if finisher is not None:
                    finisher.join(timeout=5.0)
                with headless_job._ACTIVE_JOBS_LOCK:
                    headless_job._ACTIVE_JOBS.pop(new_active.entry_id, None)
                    if old_bad in headless_job._UNVERIFIED_JOB_RECEIPTS:
                        headless_job._UNVERIFIED_JOB_RECEIPTS.remove(old_bad)
                    if new_active in headless_job._RECENT_JOB_RECEIPTS:
                        headless_job._RECENT_JOB_RECEIPTS.remove(new_active)

        # Weak-matched wait with NO prior unverified receipt must also return 'unverified' (never 'not_found').
        weak_active = headless_job._ActiveHeadlessJob(
            entry_id=9100003,
            pid=94002,
            start_ticks=None,
            run_token="",
            done_event=threading.Event(),
            drained_ok=None,
        )
        orig_wait = weak_active.done_event.wait
        entered_wait = threading.Event()
        def _sync_wait(timeout=None):
            entered_wait.set()
            return orig_wait(timeout)
        weak_active.done_event.wait = _sync_wait  # type: ignore[method-assign]
        with headless_job._ACTIVE_JOBS_LOCK:
            headless_job._ACTIVE_JOBS[weak_active.entry_id] = weak_active
        fin2 = None
        try:
            def _finish_weak():
                entered_wait.wait(timeout=2.0)
                with headless_job._ACTIVE_JOBS_LOCK:
                    headless_job._ACTIVE_JOBS.pop(weak_active.entry_id, None)
                    weak_active.drained_ok = True
                    headless_job._RECENT_JOB_RECEIPTS.append(weak_active)
                weak_active.done_event.set()

            fin2 = threading.Thread(target=_finish_weak, daemon=True)
            fin2.start()
            res_w = headless_job.wait_in_process_headless_job_drain(pid=94002, start_ticks=None, run_token="", timeout_sec=1.0)
            fin2.join(timeout=5.0)
            self.assertEqual(res_w, "unverified")
            self.assertEqual(
                headless_job.wait_in_process_headless_job_drain(pid=94002, start_ticks=None, run_token="", timeout_sec=float("inf")),
                "not_found",
            )
        finally:
            if fin2 is not None:
                fin2.join(timeout=5.0)
            with headless_job._ACTIVE_JOBS_LOCK:
                headless_job._ACTIVE_JOBS.pop(weak_active.entry_id, None)
                if weak_active in headless_job._RECENT_JOB_RECEIPTS:
                    headless_job._RECENT_JOB_RECEIPTS.remove(weak_active)

    def test_r7_p2_1_close_handle_failure_and_exception_propagate_consistently(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows CloseHandle propagation runs on nt")
        from unittest import mock

        from teamupd.runtime import WorktreeHandle
        from trisession import headless_job

        real_kernel = headless_job._kernel
        real_stop_and_wait = headless_job._stop_and_wait

        def _make_proxy_kernel(mode: str):
            def _proxy():
                api = real_kernel()
                real_close = api.CloseHandle
                real_create_job = api.CreateJobObjectW
                job_handles: set[int] = set()

                def _create_job(*args, **kwargs):
                    h = real_create_job(*args, **kwargs)
                    if h:
                        job_handles.add(int(h))
                    return h

                def _close(h):
                    # Always genuinely close the real Win32 handle so zero real handles leak.
                    ok = real_close(h)
                    if h and int(h) in job_handles:
                        if mode == "return_zero":
                            return 0
                        if mode == "raise_oserror":
                            raise OSError("simulated close error")
                    return ok

                api.CreateJobObjectW = _create_job
                api.CloseHandle = _close
                return api

            return _proxy

        for mode, expect_exc in (
            ("return_zero", True),
            ("raise_oserror", True),
            ("normal", False),
        ):
            with self.subTest(mode=mode), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r7p21.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r7p21.py", "src/r7p21.py")
                run = harness.create_run(role="codex", artifact_type="code", paths=["src/r7p21.py"])
                job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
                did = job["dispatchId"]
                events: list[dict] = []

                def _on_meta(m: dict) -> None:
                    events.append(dict(m))
                    harness.app.store.mark_dispatch_runtime(
                        did,
                        pid=m.get("pid"),
                        clear_pid=(m.get("state") == "drained"),
                        proc_meta=m,
                    )

                wt = WorktreeHandle(
                    repo_path=harness.repo,
                    worktree_dir=harness.repo,
                    branch_name="HEAD",
                    base_commit=harness.base_commit,
                )
                with mock.patch.object(headless_job, "_kernel", side_effect=_make_proxy_kernel(mode)):
                    if expect_exc:
                        with self.assertRaises(headless_job.JobDrainUnverified):
                            harness.app.runtime.run_verification(
                                wt,
                                [{"name": "ver", "argv": ["python", "--version"]}],
                                [],
                                on_proc_meta=_on_meta,
                            )
                    else:
                        vr = harness.app.runtime.run_verification(
                            wt,
                            [{"name": "ver", "argv": ["python", "--version"]}],
                            [],
                            on_proc_meta=_on_meta,
                        )
                        self.assertTrue(vr.ok)

                states = [e.get("state") for e in events]
                running_ev = next(e for e in events if e.get("state") == "running")
                if expect_exc:
                    self.assertNotIn("drained", states)
                    self.assertEqual(
                        headless_job.wait_in_process_headless_job_drain(
                            pid=running_ev.get("pid"),
                            start_ticks=running_ev.get("startTicks"),
                            run_token=str(running_ev.get("runToken") or ""),
                            timeout_sec=0.2,
                        ),
                        "unverified",
                    )
                    harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
                    self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))
                    self.assertIsNone(harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4))
                else:
                    self.assertIn("drained", states)
                    self.assertEqual(
                        headless_job.wait_in_process_headless_job_drain(
                            pid=running_ev.get("pid"),
                            start_ticks=running_ev.get("startTicks"),
                            run_token=str(running_ev.get("runToken") or ""),
                            timeout_sec=0.2,
                        ),
                        "drained",
                    )

        # In-flight exception preservation: stop_and_wait error must NOT be replaced by CloseHandle error.
        with _Harness() as harness:
            def _stop_err(api, j_handle, proc_handle):
                real_stop_and_wait(api, j_handle, proc_handle)
                raise headless_job.JobDrainUnverified("stop-origin")

            with (
                mock.patch.object(headless_job, "_kernel", side_effect=_make_proxy_kernel("return_zero")),
                mock.patch.object(headless_job, "_stop_and_wait", side_effect=_stop_err),
            ):
                with self.assertRaises(headless_job.JobDrainUnverified) as ctx:
                    headless_job.run_headless_process([sys.executable, "--version"], harness.repo, timeout=10.0)
                self.assertIn("stop-origin", str(ctx.exception))

        # P2-A1: non-Exception BaseException during CloseHandle supersedes an earlier Exception in close_exc.
        with _Harness() as harness:
            def _make_mixed_close_kernel():
                def _proxy():
                    api = real_kernel()
                    real_close = api.CloseHandle
                    calls = 0

                    def _close(h):
                        nonlocal calls
                        calls += 1
                        real_close(h)
                        if calls == 1:
                            raise OSError("first close error")
                        if calls == 2:
                            raise KeyboardInterrupt("second base exception")
                        return 1

                    api.CloseHandle = _close
                    return api

                return _proxy

            with mock.patch.object(headless_job, "_kernel", side_effect=_make_mixed_close_kernel()):
                with self.assertRaises(KeyboardInterrupt):
                    headless_job.run_headless_process([sys.executable, "--version"], harness.repo, timeout=10.0)


class RemoteMcpR8CodexRegressionTests(unittest.TestCase):
    @staticmethod
    def _dispatch_row(harness: _Harness, dispatch_id: str):
        with harness.app.store._read() as conn:
            return conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()

    def test_r8_p1_1_held_cancelled_late_running_never_erases_conflict_or_sql_pid(self) -> None:
        from unittest import mock

        from teamupd import scheduler as sched_mod

        cname = "teamup-verify-abcdef1234567890"

        # (a) SQL pid=22002 vs JSON pid=11001, same runToken/containerName, late running with pid=None.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r8p11a.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r8p11a.py", "src/r8p11a.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r8p11a.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(
                did,
                pid=11001,
                proc_meta={"state": "running", "pid": 11001, "runToken": "t1", "isolated": True, "containerName": cname},
            )
            harness.app.store.mark_dispatch_runtime(did, pid=22002)
            harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
            harness.app.store.mark_dispatch_runtime(
                did,
                proc_meta={"state": "running", "runToken": "t1", "isolated": True, "containerName": cname, "pid": None},
            )
            r = self._dispatch_row(harness, did)
            m = json.loads(r["proc_meta_json"])
            self.assertEqual(r["pid"], 22002)
            self.assertEqual(m["pid"], 11001)
            self.assertTrue(m["identityConflict"])
            fake_k32, _ = _make_fake_win_k32(open_error=87)
            with (
                mock.patch.object(sched_mod.os, "name", "nt"),
                mock.patch.object(sched_mod, "_win_kernel32", return_value=fake_k32),
                mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True),
                mock.patch("ctypes.get_last_error", return_value=87, create=True),
            ):
                ok_d, unv_d = harness.app.store.drain_dispatches([did], drain_orphan=sched_mod.drain_orphaned_dispatch_process)
                rec_cnt, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=sched_mod.drain_orphaned_dispatch_process)
            self.assertFalse(ok_d)
            self.assertEqual(unv_d, [did])
            self.assertEqual(rec_cnt, 0)
            self.assertIsNone(harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4))

        # (b) No-token SQL pid=22002 vs JSON pid=11001, late running with pid=22002 must NOT overwrite JSON pid.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r8p11b.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r8p11b.py", "src/r8p11b.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r8p11b.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(did, pid=11001, proc_meta={"state": "running", "pid": 11001})
            harness.app.store.mark_dispatch_runtime(did, pid=22002)
            harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
            harness.app.store.mark_dispatch_runtime(did, proc_meta={"state": "running", "pid": 22002})
            r = self._dispatch_row(harness, did)
            m = json.loads(r["proc_meta_json"])
            self.assertEqual(r["pid"], 22002)
            self.assertEqual(m["pid"], 11001)
            self.assertTrue(m["identityConflict"])
            ok_d, unv_d = harness.app.store.drain_dispatches([did], drain_orphan=lambda _item: (True, []))
            rec_cnt, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=lambda _item: (True, []))
            self.assertFalse(ok_d)
            self.assertEqual(unv_d, [did])
            self.assertEqual(rec_cnt, 0)
            self.assertIsNone(harness.app.store.claim_next_dispatch(available_roles={"codex"}, per_role_concurrency=4))

        # (c) SQL-only variant: SQL pid=11001 + JSON running/token, late running with clear_pid=True must NOT wipe SQL pid.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r8p11c.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r8p11c.py", "src/r8p11c.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r8p11c.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(did, pid=11001, proc_meta={"state": "running", "runToken": "t2"})
            harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
            harness.app.store.mark_dispatch_runtime(did, clear_pid=True, proc_meta={"state": "running", "runToken": "t2"})
            self.assertEqual(self._dispatch_row(harness, did)["pid"], 11001)
            ok_d, _ = harness.app.store.drain_dispatches([did], drain_orphan=lambda _item: (False, []))
            self.assertFalse(ok_d)
            self.assertTrue(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))

        # (d) Positive contrast: same-generation backfill fills missing SQL & JSON pid without identityConflict.
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r8p11d.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r8p11d.py", "src/r8p11d.py")
            run = harness.create_run(role="codex", artifact_type="code", paths=["src/r8p11d.py"])
            job = harness.app.store.claim_next_dispatch(available_roles={"codex"})
            did = job["dispatchId"]
            harness.app.store.mark_dispatch_runtime(did, proc_meta={"state": "launching", "runToken": "t3"})
            harness.app.store.retry_card(run["taskRef"], card_id=job["cardId"], drain_orphan=lambda _item: (False, []))
            harness.app.store.mark_dispatch_runtime(did, pid=33003, proc_meta={"state": "running", "runToken": "t3", "pid": 33003})
            r = self._dispatch_row(harness, did)
            m = json.loads(r["proc_meta_json"])
            self.assertEqual(r["pid"], 33003)
            self.assertEqual(m["pid"], 33003)
            self.assertFalse(bool(m.get("identityConflict")))

    def test_r8_p1_2_isolated_verify_ordinary_exc_with_failed_cleanup_meta_writes_still_settles_drain_held(self) -> None:
        import shutil
        from unittest import mock

        from teamupd import docker_verify
        from teamupd.store import StoreError

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}

        kept_snap: Path | None = None
        with _Harness() as harness:
            (harness.repo / "src").mkdir(exist_ok=True)
            (harness.repo / "src" / "r8p12.py").write_text("x = 1\n", encoding="utf-8")
            harness.base_commit = _git_commit_repo(harness.repo, "seed r8p12.py", "src/r8p12.py")
            harness.create_run(
                role="geminiweb",
                artifact_type="code",
                paths=["src/r8p12.py"],
                verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
            )
            cl = harness.app.mcp_leases.claim_next("geminiweb")
            did = cl["card"]["dispatchId"]
            harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/r8p12.py", mode="write", content="x = 2\n")

            orig_mark = harness.app.store.mark_dispatch_runtime
            cleanup_write_fails = {"n": 0}
            run_calls = {"n": 0}

            def _failing_cleanup_mark(dispatch_id, *args, **kwargs):
                pm = kwargs.get("proc_meta")
                if isinstance(pm, dict) and pm.get("state") == "cleanup_pending":
                    cleanup_write_fails["n"] += 1
                    if cleanup_write_fails["n"] <= 3:
                        raise OSError("db busy during cleanup_pending write")
                return orig_mark(dispatch_id, *args, **kwargs)

            def _fake_run(*_a, on_progress=None, **_kw):
                run_calls["n"] += 1
                if on_progress is not None:
                    on_progress({"pid": 77777, "cpuSeconds": 0.0, "fsChanges": 0, "outputBytes": 0, "elapsedSec": 0.0})
                raise OSError("simulated runner io fail")

            try:
                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_fake_run),
                    mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                    mock.patch.object(harness.app.store, "mark_dispatch_runtime", side_effect=_failing_cleanup_mark),
                ):
                    res1 = harness.app.mcp_leases.submit(did, role="geminiweb", summary="first", passed=True)
                    row = self._dispatch_row(harness, did)
                    meta = json.loads(row["proc_meta_json"])
                    kept_snap = Path(meta["workspace"]) if meta.get("workspace") else None
                    self.assertFalse(res1.get("accepted"))
                    self.assertFalse(res1.get("retryInPlace"))
                    self.assertEqual(res1.get("reasonCode"), "orphan_process_drain_unverified")
                    self.assertTrue(res1.get("settled"))
                    self.assertEqual(cleanup_write_fails["n"], 3)
                    self.assertEqual(run_calls["n"], 1)

                    self.assertTrue(harness.app.store._is_dispatch_drain_held(row))
                    self.assertEqual(meta["state"], "cleanup_pending")
                    self.assertTrue(meta["procDrainUnverified"])
                    self.assertTrue(meta["drainHeld"])
                    self.assertEqual(row["pid"], 77777)

                    with self.assertRaises(StoreError):
                        harness.app.mcp_leases.submit(did, role="geminiweb", summary="second", passed=True)
                    self.assertEqual(run_calls["n"], 1)
            finally:
                if kept_snap is not None and kept_snap.exists():
                    shutil.rmtree(kept_snap, ignore_errors=True)

            # Direct JobDrainUnverified chaining check: preserves __cause__ and caches pid even when running write also failed.
            dir_events: list[dict] = []
            dir_snap: Path | None = None
            def _fail_all_writes(m: dict) -> None:
                dir_events.append(dict(m))
                if m.get("state") in ("running", "cleanup_pending"):
                    raise OSError("post-launch write failed")
            def _io_run(*_a, on_progress=None, **_kw):
                if on_progress is not None:
                    on_progress({"pid": 66666, "cpuSeconds": 0.0, "fsChanges": 0, "outputBytes": 0, "elapsedSec": 0.0})
                raise OSError("runner boom")
            try:
                from trisession.headless_job import JobDrainUnverified

                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_io_run),
                    mock.patch("teamupd.docker_verify._force_remove_container", return_value=True),
                ):
                    with self.assertRaises(JobDrainUnverified) as ctx_dir:
                        docker_verify.run_isolated_docker_verification(
                            harness.repo,
                            [{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                            [],
                            on_proc_meta=_fail_all_writes,
                        )
                pmeta = getattr(ctx_dir.exception, "pending_meta", None) or {}
                dir_snap = Path(pmeta["workspace"]) if pmeta.get("workspace") else None
                self.assertIsInstance(ctx_dir.exception.__cause__, OSError)
                self.assertEqual(pmeta.get("pid"), 66666)
                self.assertTrue(pmeta.get("procDrainUnverified"))
            finally:
                if dir_snap is not None and dir_snap.exists():
                    shutil.rmtree(dir_snap, ignore_errors=True)

            # Contrast: KeyboardInterrupt propagates directly (not wrapped in JobDrainUnverified) while keeping snap_root.
            snap_events: list[dict] = []
            def _ki_run(*_a, on_progress=None, **_kw):
                if on_progress is not None:
                    on_progress({"pid": 88888, "cpuSeconds": 0.0, "fsChanges": 0, "outputBytes": 0, "elapsedSec": 0.0})
                raise KeyboardInterrupt("user interrupt")

            ki_snap: Path | None = None
            try:
                with (
                    mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                    mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_ki_run),
                    mock.patch("teamupd.docker_verify._force_remove_container", return_value=True) as mock_rm,
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        docker_verify.run_isolated_docker_verification(
                            harness.repo,
                            [{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                            [],
                            on_proc_meta=lambda m: snap_events.append(dict(m)),
                        )
                cp_ev = next(e for e in snap_events if e.get("state") == "cleanup_pending")
                ki_snap = Path(cp_ev["workspace"])
                self.assertEqual(mock_rm.call_count, 1)
                self.assertTrue(cp_ev.get("procDrainUnverified"))
                self.assertTrue(ki_snap.is_dir())
            finally:
                if ki_snap is not None and ki_snap.exists():
                    shutil.rmtree(ki_snap, ignore_errors=True)

    def test_r9_p1_1_normal_exit_container_pending_with_failed_running_write_recovers_cleanly(self) -> None:
        import shutil
        from unittest import mock

        from teamupd import scheduler as sched_mod
        from trisession.headless_job import HeadlessProcessResult

        fake_probe = {"ok": True, "dockerExe": "docker", "image": "python:3.12-slim", "osType": "linux", "reason": ""}
        fake_ok_res = HeadlessProcessResult("exited", 0, b"ok\n", b"")

        for entry_mode in ("submit", "manual_verify"):
            kept_snap: Path | None = None
            with self.subTest(entry_mode=entry_mode), _Harness() as harness:
                (harness.repo / "src").mkdir(exist_ok=True)
                (harness.repo / "src" / "r9p11.py").write_text("x = 1\n", encoding="utf-8")
                harness.base_commit = _git_commit_repo(harness.repo, "seed r9p11.py", "src/r9p11.py")
                created = harness.create_run(
                    role="geminiweb",
                    artifact_type="code",
                    paths=["src/r9p11.py"],
                    verify_commands=[{"name": "chk", "argv": ["python", "-c", "print('ok')"]}],
                )
                task_ref = str(created.get("taskRef") or created.get("task_ref") or "")
                cl = harness.app.mcp_leases.claim_next("geminiweb")
                did = cl["card"]["dispatchId"]
                card_id = cl["card"]["cardId"]
                harness.app.mcp_leases.edit_workspace_file(did, role="geminiweb", path="src/r9p11.py", mode="write", content="x = 2\n")

                orig_mark = harness.app.store.mark_dispatch_runtime

                def _fail_running_only(dispatch_id, *args, **kwargs):
                    pm = kwargs.get("proc_meta")
                    if isinstance(pm, dict) and pm.get("state") == "running":
                        raise OSError("transient running write failure")
                    return orig_mark(dispatch_id, *args, **kwargs)

                def _ok_run_with_pid(*_a, on_progress=None, **_kw):
                    if on_progress is not None:
                        on_progress({"pid": 33860, "cpuSeconds": 0.0, "fsChanges": 0, "outputBytes": 0, "elapsedSec": 0.0})
                    return fake_ok_res

                try:
                    with (
                        mock.patch("teamupd.docker_verify.probe_docker_verify_runtime", return_value=fake_probe),
                        mock.patch("teamupd.docker_verify.run_headless_process", side_effect=_ok_run_with_pid),
                        mock.patch("teamupd.docker_verify._force_remove_container", return_value=False),
                        mock.patch.object(harness.app.store, "mark_dispatch_runtime", side_effect=_fail_running_only),
                    ):
                        if entry_mode == "submit":
                            res1 = harness.app.mcp_leases.submit(did, role="geminiweb", summary="first", passed=True)
                            self.assertEqual(res1.get("reasonCode"), "orphan_process_drain_unverified")
                        else:
                            from teamupd.store import StoreError

                            with self.assertRaises(StoreError) as ctx_mv:
                                harness.app.mcp_leases.run_workspace_verify(did, role="geminiweb")
                            self.assertEqual(ctx_mv.exception.code, "orphan_process_drain_unverified")

                    row1 = self._dispatch_row(harness, did)
                    meta1 = json.loads(row1["proc_meta_json"])
                    kept_snap = Path(meta1["workspace"]) if meta1.get("workspace") else None
                    # Normal host exit + cleanup_pending only: must NOT inject cached PID without SQL PID.
                    self.assertIsNone(row1["pid"])
                    self.assertNotIn("pid", meta1)
                    self.assertEqual(meta1["state"], "cleanup_pending")
                    self.assertFalse(bool(meta1.get("procDrainUnverified")))

                    with mock.patch("teamupd.docker_verify.cleanup_isolated_container", return_value=True):
                        rec1, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=sched_mod.drain_orphaned_dispatch_process)
                        rec2, _ = harness.app.store.recover_orphaned_dispatches(drain_orphan=sched_mod.drain_orphaned_dispatch_process)
                    self.assertEqual(rec1, 1)
                    self.assertEqual(rec2, 0)
                    self.assertFalse(harness.app.store._is_dispatch_drain_held(self._dispatch_row(harness, did)))
                    harness.app.store.retry_card(task_ref, card_id=card_id, drain_orphan=sched_mod.drain_orphaned_dispatch_process)
                finally:
                    if kept_snap is not None and kept_snap.exists():
                        shutil.rmtree(kept_snap, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
