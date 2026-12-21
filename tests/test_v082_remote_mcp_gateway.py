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
        self.oauth = RemoteOAuthStore(self.auth_file, allow_localhost_redirect=allow_localhost_redirect)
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
        self.assertEqual(VERSION, "0.8.2")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V082-LOCAL")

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
            other_proc_store = RemoteOAuthStore(gw.auth_file)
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


if __name__ == "__main__":
    unittest.main()
