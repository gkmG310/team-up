"""Unit tests for v0.8.4 RemoteAccessManager (Tailscale Serve private HTTPS + Pairing PIN)."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from teamupd.remote_access import (
    COOKIE_NAME,
    MAX_PIN_FAILURES,
    PIN_LOCKOUT_SECONDS,
    RemoteAccessManager,
    build_tailscale_serve_command,
    is_cli_or_mcp_path,
    is_public_shell_path,
    is_remote_request,
    main,
)


class TestV084RemoteAccess(unittest.TestCase):
    def test_pure_loopback_passes_without_auth_even_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            self.assertFalse(mgr.enabled)

            for ip in ("127.0.0.1", "localhost", "::1"):
                self.assertFalse(is_remote_request(ip, {"Host": "127.0.0.1:8766"}))
                ok, code, reason = mgr.authorize_request(ip, "/api/projects", {"Host": "127.0.0.1:8766"})
                self.assertTrue(ok)
                self.assertEqual(code, 200)
                self.assertEqual(reason, "loopback")

            # Loopback also allowed for CLI/MCP paths
            ok_cli, code_cli, reason_cli = mgr.authorize_request("127.0.0.1", "/api/cli/dispatch", {"Host": "localhost:8766"})
            self.assertTrue(ok_cli)
            self.assertEqual(code_cli, 200)
            self.assertEqual(reason_cli, "loopback")

    def test_remote_detection_and_host_origin_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])

            # Proxy headers mark loopback IP as remote
            self.assertTrue(is_remote_request("127.0.0.1", {"X-Forwarded-For": "100.64.0.10"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"X-Forwarded-Host": "my-pc.tail12345.ts.net"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"Tailscale-User-Login": "alice@example.com"}))
            self.assertTrue(is_remote_request("100.64.0.10", {}))

            # Wildcards and non-ts.net hosts are rejected by configure
            with self.assertRaises(ValueError):
                mgr.configure(allowed_hosts=["*.ts.net"])
            with self.assertRaises(ValueError):
                mgr.configure(allowed_hosts=["evil.example.com"])

            # Host/Origin checks
            self.assertTrue(mgr.is_allowed_host("my-pc.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_host("other.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_host("*.ts.net"))

            self.assertTrue(mgr.is_allowed_origin("https://my-pc.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_origin("http://my-pc.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_origin("https://evil.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_origin("*"))

            # Disallowed Host -> 403 remote_origin_denied
            ok_bad_host, code_bad_host, reason_bad_host = mgr.authorize_request(
                "100.64.0.10",
                "/api/projects",
                {"Host": "evil.example.com"},
            )
            self.assertFalse(ok_bad_host)
            self.assertEqual(code_bad_host, 403)
            self.assertEqual(reason_bad_host, "remote_origin_denied")

            # Disallowed Origin (http:// on remote) -> 403 remote_origin_denied
            ok_bad_orig, code_bad_orig, reason_bad_orig = mgr.authorize_request(
                "100.64.0.10",
                "/api/projects",
                {"Host": "my-pc.tail12345.ts.net", "Origin": "http://my-pc.tail12345.ts.net"},
            )
            self.assertFalse(ok_bad_orig)
            self.assertEqual(code_bad_orig, 403)
            self.assertEqual(reason_bad_orig, "remote_origin_denied")

    def test_disabled_remote_access_returns_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            ok, code, reason = mgr.authorize_request(
                "100.64.0.10",
                "/",
                {"Host": "my-pc.tail12345.ts.net"},
            )
            self.assertFalse(ok)
            self.assertEqual(code, 403)
            self.assertEqual(reason, "remote_access_disabled")

    def test_pin_lockout_after_5_failures_and_cookie_auth_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])
            mgr.set_pin("847291")

            # Plaintext PIN must never be stored on disk
            disk_text = (Path(tmpdir) / "remote_access.json").read_text(encoding="utf-8")
            self.assertNotIn("847291", disk_text)

            t0 = datetime(2026, 12, 21, 18, 0, 0, tzinfo=timezone.utc)
            # First 4 failures return 401
            for i in range(MAX_PIN_FAILURES - 1):
                res = mgr.verify_pin("000000", now=t0 + timedelta(seconds=i))
                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], 401)

            # 5th failure triggers 300s lockout (429)
            res5 = mgr.verify_pin("000000", now=t0 + timedelta(seconds=10))
            self.assertFalse(res5["ok"])
            self.assertEqual(res5["status"], 429)
            self.assertEqual(res5["retryAfter"], PIN_LOCKOUT_SECONDS)

            # Even correct PIN is rejected during lockout
            res_locked = mgr.verify_pin("847291", now=t0 + timedelta(seconds=60))
            self.assertFalse(res_locked["ok"])
            self.assertEqual(res_locked["status"], 429)
            self.assertGreater(res_locked["retryAfter"], 0)

            # After 300s lockout expires, correct PIN succeeds
            t_after = t0 + timedelta(seconds=10 + PIN_LOCKOUT_SECONDS + 1)
            res_ok = mgr.verify_pin("847291", now=t_after)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["status"], 200)

            # Unauthenticated remote request to restricted API returns 401
            remote_headers = {
                "Host": "my-pc.tail12345.ts.net",
                "Origin": "https://my-pc.tail12345.ts.net",
                "Tailscale-User-Login": "alice@example.com",
            }
            ok_unauth, code_unauth, reason_unauth = mgr.authorize_request(
                "127.0.0.1", "/api/projects", remote_headers, now=t_after
            )
            self.assertFalse(ok_unauth)
            self.assertEqual(code_unauth, 401)
            self.assertEqual(reason_unauth, "remote_auth_required")

            # Public shell paths are allowed without Cookie
            for pub in ("/", "/index.html", "/mobile.css", "/manifest.json", "/sw.js", "/api/auth/pair"):
                self.assertTrue(is_public_shell_path(pub))
                ok_pub, code_pub, reason_pub = mgr.authorize_request("127.0.0.1", pub, remote_headers, now=t_after)
                self.assertTrue(ok_pub)
                self.assertEqual(code_pub, 200)
                self.assertEqual(reason_pub, "public_shell")

            # Issue session cookie
            token, set_cookie = mgr.create_session("Mozilla/5.0 Test", is_https=True, now=t_after)
            self.assertIn(f"{COOKIE_NAME}={token}", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Strict", set_cookie)
            self.assertIn("Secure", set_cookie)

            # Plaintext token must never be stored on disk
            disk_after_sess = (Path(tmpdir) / "remote_access.json").read_text(encoding="utf-8")
            self.assertNotIn(token, disk_after_sess)

            # Authenticated remote request to restricted API succeeds
            authed_headers = {**remote_headers, "Cookie": f"{COOKIE_NAME}={token}"}
            ok_auth, code_auth, reason_auth = mgr.authorize_request(
                "127.0.0.1", "/api/projects", authed_headers, now=t_after
            )
            self.assertTrue(ok_auth)
            self.assertEqual(code_auth, 200)
            self.assertEqual(reason_auth, "authenticated")

            # Remote cookie MUST STILL be denied 403 on /api/cli/* and /api/mcp/worker/*
            for forbidden_path in ("/api/cli/run", "/api/cli", "/api/mcp/worker/wait", "/api/mcp/worker"):
                self.assertTrue(is_cli_or_mcp_path(forbidden_path))
                ok_forb, code_forb, reason_forb = mgr.authorize_request(
                    "127.0.0.1", forbidden_path, authed_headers, now=t_after
                )
                self.assertFalse(ok_forb)
                self.assertEqual(code_forb, 403)
                self.assertEqual(reason_forb, "remote_cli_denied")

            # revoke_all_sessions increments deviceGeneration and invalidates old cookie immediately
            old_gen = mgr.device_generation
            new_gen = mgr.revoke_all_sessions()
            self.assertEqual(new_gen, old_gen + 1)
            self.assertFalse(mgr.validate_session(f"{COOKIE_NAME}={token}", now=t_after))
            ok_revoked, code_revoked, reason_revoked = mgr.authorize_request(
                "127.0.0.1", "/api/projects", authed_headers, now=t_after
            )
            self.assertFalse(ok_revoked)
            self.assertEqual(code_revoked, 401)
            self.assertEqual(reason_revoked, "remote_auth_required")

    def test_redacted_status_and_tailscale_cmd_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["box.tail99.ts.net"])
            mgr.set_pin("135790")
            token, _ = mgr.create_session("iPhone Safari", is_https=True)

            status = mgr.redacted_status()
            self.assertEqual(
                set(status.keys()),
                {"enabled", "allowedHosts", "hasPin", "deviceGeneration", "activeSessionCount", "lockedOut"},
            )
            self.assertTrue(status["enabled"])
            self.assertEqual(status["allowedHosts"], ["box.tail99.ts.net"])
            self.assertTrue(status["hasPin"])
            self.assertEqual(status["activeSessionCount"], 1)
            self.assertFalse(status["lockedOut"])

            serialized = json.dumps(status)
            for secret_field in ("pinHash", "pinSalt", "sessions", "135790", token):
                self.assertNotIn(secret_field, serialized)

            # tailscale-cmd prints private serve command and never contains funnel
            cmd = build_tailscale_serve_command()
            self.assertEqual(cmd, "tailscale serve --bg --https=443 http://127.0.0.1:8766")
            self.assertNotIn("funnel", cmd.lower())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["tailscale-cmd"])
            self.assertEqual(rc, 0)
            cli_out = buf.getvalue().strip()
            self.assertEqual(cli_out, "tailscale serve --bg --https=443 http://127.0.0.1:8766")
            self.assertNotIn("funnel", cli_out.lower())


if __name__ == "__main__":
    unittest.main()
