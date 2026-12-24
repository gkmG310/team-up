"""Unit tests for v0.8.4 RemoteAccessManager (Tailscale Serve private HTTPS + Pairing PIN)."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.message import Message
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import DEFAULT_DATA_ROOT
from teamupd.remote_access import (
    COOKIE_NAME,
    DEFAULT_TAILSCALE_HTTPS_PORT,
    MAX_PIN_FAILURES,
    PIN_LOCKOUT_SECONDS,
    RemoteAccessManager,
    _default_data_root,
    build_tailscale_serve_command,
    build_tailscale_serve_off_command,
    inspect_tailscale_serve_conflicts,
    is_cli_or_mcp_path,
    is_public_shell_path,
    is_remote_request,
    main,
)


def _http_headers(*pairs: tuple[str, str]) -> Message:
    msg = Message()
    for k, v in pairs:
        msg.add_header(k, v)
    return msg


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

            # Proxy headers mark loopback IP as remote (including forwarded, x-real-ip, x-forwarded-proto)
            self.assertTrue(is_remote_request("127.0.0.1", {"X-Forwarded-For": "100.64.0.10"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"X-Forwarded-Host": "my-pc.tail12345.ts.net"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"X-Forwarded-Proto": "https"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"Forwarded": "for=100.64.0.10;proto=https"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"X-Real-IP": "100.64.0.10"}))
            self.assertTrue(is_remote_request("127.0.0.1", {"Tailscale-User-Login": "alice@example.com"}))
            self.assertTrue(is_remote_request("100.64.0.10", {}))

            # Wildcards, non-ts.net, and loopback hosts are rejected by configure
            with self.assertRaises(ValueError):
                mgr.configure(allowed_hosts=["*.ts.net"])
            with self.assertRaises(ValueError):
                mgr.configure(allowed_hosts=["evil.example.com"])
            with self.assertRaises(ValueError):
                mgr.configure(allowed_hosts=["127.0.0.1"])
            with self.assertRaises(ValueError):
                mgr.configure(allowed_hosts=["localhost"])

            # Host/Origin checks
            self.assertTrue(mgr.is_allowed_host("my-pc.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_host("other.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_host("*.ts.net"))
            self.assertFalse(mgr.is_allowed_host("127.0.0.1", allow_loopback=False))
            self.assertFalse(mgr.is_allowed_origin("http://127.0.0.1:8766", allow_loopback=False))
            self.assertFalse(mgr.is_allowed_origin("https://127.0.0.1:8766", allow_loopback=False))

            self.assertTrue(mgr.is_allowed_origin("https://my-pc.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_origin("http://my-pc.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_origin("https://evil.tail12345.ts.net"))
            self.assertFalse(mgr.is_allowed_origin("*"))
            # Malformed / out-of-range ports rejected cleanly without raising
            self.assertFalse(mgr.is_allowed_origin("https://my-pc.tail12345.ts.net:99999"))
            self.assertFalse(mgr.is_allowed_origin("https://my-pc.tail12345.ts.net:abc"))
            self.assertFalse(mgr.is_allowed_host("my-pc.tail12345.ts.net:99999"))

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

    def test_duplicate_and_empty_proxy_headers_and_remote_origin_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["a.tail1.ts.net", "b.tail1.ts.net"])

            # Empty proxy header key STILL classifies loopback IP as remote (fail-closed)
            for hdr in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Tailscale-User-Login"):
                self.assertTrue(is_remote_request("127.0.0.1", _http_headers((hdr, ""))))

            # Duplicate headers via HTTPMessage -> immediate 403 remote_origin_denied
            dup_xff = _http_headers(
                ("Host", "a.tail1.ts.net"),
                ("X-Forwarded-For", ""),
                ("X-Forwarded-For", "100.64.0.10"),
            )
            self.assertEqual(
                mgr.authorize_request("127.0.0.1", "/", dup_xff),
                (False, 403, "remote_origin_denied"),
            )

            dup_origin = _http_headers(
                ("Host", "a.tail1.ts.net"),
                ("Origin", "https://a.tail1.ts.net"),
                ("Origin", "https://evil.com"),
                ("X-Real-IP", "100.64.0.10"),
            )
            self.assertEqual(
                mgr.authorize_request("127.0.0.1", "/", dup_origin),
                (False, 403, "remote_origin_denied"),
            )

            dup_cookie = _http_headers(
                ("Host", "a.tail1.ts.net"),
                ("Cookie", f"{COOKIE_NAME}=aaa"),
                ("Cookie", f"{COOKIE_NAME}=bbb"),
            )
            self.assertEqual(
                mgr.authorize_request("100.64.0.10", "/api/projects", dup_cookie),
                (False, 403, "remote_origin_denied"),
            )

            # Remote request with loopback Host or loopback Origin -> 403 remote_origin_denied
            self.assertEqual(
                mgr.authorize_request("100.64.0.10", "/", {"Host": "127.0.0.1:8766"}),
                (False, 403, "remote_origin_denied"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Origin": "http://127.0.0.1:8766"},
                ),
                (False, 403, "remote_origin_denied"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "X-Forwarded-Proto": "http"},
                ),
                (False, 403, "remote_origin_denied"),
            )

            # Cross-host Origin (even if both hosts are in allowedHosts) -> 403 remote_origin_denied
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Origin": "https://b.tail1.ts.net"},
                ),
                (False, 403, "remote_origin_denied"),
            )

    def test_configure_validation_failure_does_not_mutate_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            self.assertFalse(mgr.enabled)
            with self.assertRaises(ValueError):
                mgr.configure(enabled=True, allowed_hosts=["127.0.0.1"])
            self.assertFalse(mgr.enabled)
            self.assertEqual(mgr.allowed_hosts, [])

    def test_hot_reload_across_dual_instances_cli_revoke_and_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server_mgr = RemoteAccessManager(root)
            server_mgr.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])
            server_mgr.set_pin("111111")
            token, _ = server_mgr.create_session("iPhone", is_https=True)
            self.assertTrue(server_mgr.validate_session(f"{COOKIE_NAME}={token}"))

            # Second instance (simulating CLI `revoke` + `pin`) updates disk independently
            cli_mgr = RemoteAccessManager(root)
            new_gen = cli_mgr.revoke_all_sessions()
            self.assertEqual(new_gen, 2)
            cli_mgr.set_pin("222222")

            # Running server_mgr must hot-reload: old cookie is rejected and new PIN works
            self.assertFalse(server_mgr.validate_session(f"{COOKIE_NAME}={token}"))
            self.assertEqual(server_mgr.device_generation, 2)
            self.assertFalse(server_mgr.verify_pin("111111")["ok"])
            self.assertTrue(server_mgr.verify_pin("222222")["ok"])

            # Subsequent write from server_mgr must NOT clobber CLI's deviceGeneration
            token2, _ = server_mgr.create_session("iPad", is_https=True)
            self.assertEqual(server_mgr.device_generation, 2)
            self.assertTrue(cli_mgr.validate_session(f"{COOKIE_NAME}={token2}"))

            # Deleting config file resets to default disabled state on next read
            (root / "remote_access.json").unlink()
            self.assertFalse(server_mgr.enabled)
            self.assertFalse(server_mgr.validate_session(f"{COOKIE_NAME}={token2}"))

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

    def test_expired_lockout_resets_after_disk_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            mgr = RemoteAccessManager(root)
            mgr.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])
            mgr.set_pin("847291")
            t0 = datetime(2026, 12, 21, 18, 0, 0, tzinfo=timezone.utc)
            for _ in range(MAX_PIN_FAILURES):
                result = mgr.verify_pin("000000", now=t0)
            self.assertEqual(result["reason"], "pin_locked_out")

            other = RemoteAccessManager(root)
            other.configure(enabled=True)
            result = mgr.verify_pin("000000", now=t0 + timedelta(seconds=PIN_LOCKOUT_SECONDS + 1))
            self.assertEqual(result["status"], 401)
            self.assertEqual(result["reason"], "invalid_pin")
            state = json.loads((root / "remote_access.json").read_text(encoding="utf-8"))
            self.assertEqual(state["failCount"], 1)
            self.assertEqual(state["lockoutUntil"], "")

    def test_forwarded_proto_and_host_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["a.tail1.ts.net"])
            for forwarded in (
                "for=100.64.0.10;proto=http;host=a.tail1.ts.net",
                "for=100.64.0.10;proto=https;host=evil.com",
            ):
                result = mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Forwarded": forwarded},
                )
                self.assertEqual(result, (False, 403, "remote_origin_denied"))
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Forwarded": "for=100.64.0.10;proto=https;host=a.tail1.ts.net"},
                ),
                (True, 200, "public_shell"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Forwarded": 'ext="a;proto=http;b=c";proto=https;host=a.tail1.ts.net'},
                ),
                (True, 200, "public_shell"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Forwarded": 'ext="unclosed;proto=https;host=a.tail1.ts.net'},
                ),
                (False, 403, "remote_origin_denied"),
            )

    def test_origin_and_effective_host_ports_must_match_https_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["a.tail1.ts.net"])
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net", "Origin": "https://a.tail1.ts.net:8443"},
                ),
                (False, 403, "remote_origin_denied"),
            )
            self.assertEqual(
                mgr.authorize_request("100.64.0.10", "/", {"Host": "a.tail1.ts.net:8443"}),
                (False, 403, "remote_origin_denied"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "a.tail1.ts.net:443", "Origin": "https://a.tail1.ts.net"},
                ),
                (True, 200, "public_shell"),
            )

    def test_duplicate_cookie_name_in_single_header_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            token, _ = mgr.create_session()
            self.assertTrue(mgr.validate_session(f"{COOKIE_NAME}={token}"))
            duplicate = f"other=1; {COOKIE_NAME}={token}; {COOKIE_NAME}={token}"
            self.assertFalse(mgr.validate_session(duplicate))

    def test_pbkdf2_semaphore_exhaustion_returns_pin_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.set_pin("847291")
            for _ in range(4):
                self.assertTrue(mgr._pbkdf2_sem.acquire(timeout=0))
            try:
                result = mgr.verify_pin("847291")
            finally:
                for _ in range(4):
                    mgr._pbkdf2_sem.release()
            self.assertEqual(
                result,
                {"ok": False, "status": 429, "reason": "pin_busy", "retryAfter": 1},
            )
            self.assertTrue(mgr.verify_pin("847291")["ok"])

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

            # tailscale-cmd prints private serve command (defaults to 8443) and never contains funnel
            cmd = build_tailscale_serve_command()
            self.assertEqual(cmd, "tailscale serve --bg --https=8443 http://127.0.0.1:8766")
            self.assertNotIn("funnel", cmd.lower())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["tailscale-cmd"])
            self.assertEqual(rc, 0)
            cli_out = buf.getvalue().strip()
            self.assertEqual(cli_out, "tailscale serve --bg --https=8443 http://127.0.0.1:8766")
            self.assertNotIn("funnel", cli_out.lower())

    def test_tailscale_serve_8443_off_and_conflict_detection(self) -> None:
        self.assertEqual(DEFAULT_TAILSCALE_HTTPS_PORT, 8443)
        self.assertEqual(
            build_tailscale_serve_command(8766, https_port=10000),
            "tailscale serve --bg --https=10000 http://127.0.0.1:8766",
        )
        self.assertEqual(
            build_tailscale_serve_off_command(),
            "tailscale serve --https=8443 off",
        )
        self.assertEqual(
            build_tailscale_serve_off_command(10000),
            "tailscale serve --https=10000 off",
        )
        with self.assertRaises(ValueError):
            build_tailscale_serve_command(8766, https_port=0)
        with self.assertRaises(ValueError):
            build_tailscale_serve_off_command(70000)

        # Realistic status where 443 is occupied by Gemini Web Remote MCP Funnel -> 127.0.0.1:8767
        funnel_443_status = (
            "https://demo.tail000000.ts.net (Funnel on)\n"
            "|-- / proxy http://127.0.0.1:8767\n"
        )
        res = inspect_tailscale_serve_conflicts(funnel_443_status)
        self.assertTrue(res["hasConflict"])
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["port"], 443)
        self.assertTrue(res["conflicts"][0]["funnel"])
        self.assertIn("http://127.0.0.1:8767", res["conflicts"][0]["targets"])
        self.assertEqual(res["recommendedHttpsPort"], 8443)
        self.assertEqual(res["serveCommand"], "tailscale serve --bg --https=8443 http://127.0.0.1:8766")
        self.assertEqual(res["stopCommand"], "tailscale serve --https=8443 off")

        # When both 443 and 8443 are occupied by other backends, recommend 10000
        both_busy_status = (
            "https://demo.tail000000.ts.net (Funnel on)\n"
            "|-- / proxy http://127.0.0.1:8767\n\n"
            "https://demo.tail000000.ts.net:8443 (tailnet only)\n"
            "|-- / proxy http://127.0.0.1:9000\n"
        )
        res_busy = inspect_tailscale_serve_conflicts(both_busy_status)
        self.assertTrue(res_busy["hasConflict"])
        self.assertEqual(res_busy["recommendedHttpsPort"], 10000)
        self.assertEqual(res_busy["serveCommand"], "tailscale serve --bg --https=10000 http://127.0.0.1:8766")
        self.assertEqual(res_busy["stopCommand"], "tailscale serve --https=10000 off")

        # Clean status has no conflict
        res_clean = inspect_tailscale_serve_conflicts("No serve config\n")
        self.assertFalse(res_clean["hasConflict"])
        self.assertEqual(res_clean["conflicts"], [])
        self.assertEqual(res_clean["recommendedHttpsPort"], 8443)

        # Non-proxy handler (e.g. static path / text) occupies the port and triggers conflict
        non_proxy_status = (
            "https://demo.tail000000.ts.net:8443 (tailnet only)\n"
            "|-- / path /var/www\n"
        )
        res_non_proxy = inspect_tailscale_serve_conflicts(non_proxy_status)
        self.assertTrue(res_non_proxy["hasConflict"])
        self.assertEqual(len(res_non_proxy["conflicts"]), 1)
        self.assertEqual(res_non_proxy["conflicts"][0]["port"], 8443)
        self.assertEqual(res_non_proxy["recommendedHttpsPort"], 10000)

        # All candidate ports (443, 8443, 10000) occupied -> recommendedHttpsPort is None
        all_busy_status = (
            "https://demo.tail000000.ts.net (Funnel on)\n"
            "|-- / proxy http://127.0.0.1:8767\n\n"
            "https://demo.tail000000.ts.net:8443 (tailnet only)\n"
            "|-- / path /var/www\n\n"
            "https://demo.tail000000.ts.net:10000 (tailnet only)\n"
            "|-- / text \"maintenance\"\n"
        )
        res_all_busy = inspect_tailscale_serve_conflicts(all_busy_status)
        self.assertTrue(res_all_busy["hasConflict"])
        self.assertIsNone(res_all_busy["recommendedHttpsPort"])
        self.assertEqual(res_all_busy["serveCommand"], "")
        self.assertEqual(res_all_busy["stopCommand"], "")

    def test_non_443_private_port_allowed_hosts_and_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["demo.tail000000.ts.net:8443"])
            self.assertEqual(mgr.allowed_hosts, ["demo.tail000000.ts.net:8443"])
            self.assertTrue(mgr.is_allowed_host("demo.tail000000.ts.net:8443", allow_loopback=False))
            self.assertFalse(mgr.is_allowed_host("demo.tail000000.ts.net", allow_loopback=False))
            self.assertTrue(mgr.is_allowed_origin("https://demo.tail000000.ts.net:8443", allow_loopback=False))
            self.assertFalse(mgr.is_allowed_origin("https://demo.tail000000.ts.net", allow_loopback=False))
            self.assertFalse(mgr.is_allowed_origin("http://demo.tail000000.ts.net:8443", allow_loopback=False))

            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {
                        "Host": "demo.tail000000.ts.net:8443",
                        "Origin": "https://demo.tail000000.ts.net:8443",
                    },
                ),
                (True, 200, "public_shell"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {
                        "Host": "127.0.0.1:8766",
                        "Forwarded": 'for=100.64.0.10;proto=https;host="demo.tail000000.ts.net:8443"',
                        "Origin": "https://demo.tail000000.ts.net:8443",
                    },
                ),
                (True, 200, "public_shell"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {
                        "Host": "demo.tail000000.ts.net:8443",
                        "Origin": "https://demo.tail000000.ts.net",
                    },
                ),
                (False, 403, "remote_origin_denied"),
            )
            self.assertEqual(
                mgr.authorize_request(
                    "100.64.0.10",
                    "/",
                    {"Host": "demo.tail000000.ts.net"},
                ),
                (False, 403, "remote_origin_denied"),
            )

    def test_default_data_root_matches_daemon_and_cli_echoes_data_root_and_revoke(self) -> None:
        with tempfile.TemporaryDirectory() as cwd_tmp:
            base_env = {k: v for k, v in os.environ.items() if k != "TEAMUP_DATA_ROOT"}
            src_str = str(REPO / "src")
            if base_env.get("PYTHONPATH"):
                base_env["PYTHONPATH"] = src_str + os.pathsep + base_env["PYTHONPATH"]
            else:
                base_env["PYTHONPATH"] = src_str

            code_clear = (
                "import os\n"
                "from pathlib import Path\n"
                "from teamupd import DEFAULT_DATA_ROOT\n"
                "from teamupd.remote_access import _default_data_root\n"
                "assert 'TEAMUP_DATA_ROOT' not in os.environ\n"
                "resolved = _default_data_root()\n"
                "assert resolved == DEFAULT_DATA_ROOT != Path.cwd() / 'data', (resolved, DEFAULT_DATA_ROOT)\n"
            )
            proc1 = subprocess.run(
                [sys.executable, "-B", "-c", code_clear],
                cwd=cwd_tmp,
                env=dict(base_env),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(proc1.returncode, 0, f"child1 failed:\n{proc1.stdout}\n{proc1.stderr}")

            custom_tmp = str(Path(cwd_tmp) / "custom_data_root")
            env2 = dict(base_env)
            env2["TEAMUP_DATA_ROOT"] = custom_tmp
            code_custom = (
                "import os\n"
                "from pathlib import Path\n"
                "from teamupd import DEFAULT_DATA_ROOT\n"
                "from teamupd.remote_access import _default_data_root\n"
                "resolved = _default_data_root()\n"
                "assert resolved == DEFAULT_DATA_ROOT == Path(os.environ['TEAMUP_DATA_ROOT'])\n"
                f"assert resolved == Path({custom_tmp!r}), (resolved, DEFAULT_DATA_ROOT)\n"
            )
            proc2 = subprocess.run(
                [sys.executable, "-B", "-c", code_custom],
                cwd=cwd_tmp,
                env=env2,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, f"child2 failed:\n{proc2.stdout}\n{proc2.stderr}")

        # Revoke on an empty directory must report configExists=False and revokedSessions=0 without creating a file.
        with tempfile.TemporaryDirectory() as empty_tmp:
            empty_root = Path(empty_tmp)
            buf_empty = io.StringIO()
            with redirect_stdout(buf_empty):
                rc_empty = main(["--data-root", str(empty_root), "revoke"])
            self.assertEqual(rc_empty, 0)
            out_empty = json.loads(buf_empty.getvalue())
            self.assertEqual(out_empty["dataRoot"], os.path.abspath(empty_root))
            self.assertFalse(out_empty["configExists"])
            self.assertFalse(out_empty["revoked"])
            self.assertEqual(out_empty["revokedSessions"], 0)
            self.assertFalse((empty_root / "remote_access.json").exists())

        # On a real data root, status/pin/revoke echo dataRoot & configExists, and revoke invalidates active session.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server_mgr = RemoteAccessManager(root)
            server_mgr.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])

            buf_pin = io.StringIO()
            with redirect_stdout(buf_pin):
                rc_pin = main(["--data-root", str(root), "pin", "--pin", "654321"])
            self.assertEqual(rc_pin, 0)
            out_pin = json.loads(buf_pin.getvalue())
            self.assertEqual(out_pin["dataRoot"], os.path.abspath(root))
            self.assertTrue(out_pin["configExists"])
            self.assertTrue(out_pin["hasPin"])

            token, _ = server_mgr.create_session("iPhone Safari", is_https=True)
            self.assertTrue(server_mgr.validate_session(f"{COOKIE_NAME}={token}"))

            buf_status = io.StringIO()
            with redirect_stdout(buf_status):
                rc_status = main(["--data-root", str(root), "status"])
            self.assertEqual(rc_status, 0)
            out_status = json.loads(buf_status.getvalue())
            self.assertEqual(out_status["dataRoot"], os.path.abspath(root))
            self.assertTrue(out_status["configExists"])
            self.assertEqual(out_status["activeSessionCount"], 1)

            buf_revoke = io.StringIO()
            with redirect_stdout(buf_revoke):
                rc_revoke = main(["--data-root", str(root), "revoke"])
            self.assertEqual(rc_revoke, 0)
            out_revoke = json.loads(buf_revoke.getvalue())
            self.assertEqual(out_revoke["dataRoot"], os.path.abspath(root))
            self.assertTrue(out_revoke["configExists"])
            self.assertTrue(out_revoke["revoked"])
            self.assertEqual(out_revoke["revokedSessions"], 1)
            self.assertEqual(out_revoke["deviceGeneration"], 2)

            # Running daemon manager must immediately reject the revoked session cookie.
            self.assertFalse(server_mgr.validate_session(f"{COOKIE_NAME}={token}"))

    def test_cross_process_lock_interleaving_never_resurrects_revoked_session(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "TEAMUP_DATA_ROOT"}
        src_str = str(REPO / "src")
        env["PYTHONPATH"] = src_str + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        popen_kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True, "env": env}
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

        def wait_file(proc: subprocess.Popen, path: Path) -> None:
            deadline = time.monotonic() + 20.0
            while not path.exists():
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=5)
                    self.fail(f"child exited early ({proc.returncode}):\n{out}\n{err}")
                if time.monotonic() > deadline:
                    self.fail(f"timed out waiting for child signal {path}")
                time.sleep(0.02)

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)

            # Interleave 1: child1 holds cross-process lock inside revoke_session(B);
            # CLI `revoke` blocks on the lock and runs after child1 releases it.
            root1 = base / "case1"
            mgr1 = RemoteAccessManager(root1)
            mgr1.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])
            mgr1.set_pin("111111")
            token_a1, _ = mgr1.create_session("phone-A")
            token_b1, _ = mgr1.create_session("phone-B")
            cookie_a1 = f"{COOKIE_NAME}={token_a1}"
            cookie_b1 = f"{COOKIE_NAME}={token_b1}"

            ready1 = base / "ready1.flag"
            go1 = base / "go1.flag"
            child1_script = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from teamupd.remote_access import RemoteAccessManager\n"
                "root, cookie_b = Path(sys.argv[1]), sys.argv[2]\n"
                "ready, go = Path(sys.argv[3]), Path(sys.argv[4])\n"
                "mgr = RemoteAccessManager(root)\n"
                "with mgr._cross_process_lock():\n"
                "    ready.write_text('1', encoding='utf-8')\n"
                "    deadline = time.monotonic() + 20\n"
                "    while not go.exists():\n"
                "        if time.monotonic() > deadline:\n"
                "            raise SystemExit('timeout waiting for go')\n"
                "        time.sleep(0.02)\n"
                "    mgr.revoke_session(cookie_b)\n"
            )
            p_child1 = subprocess.Popen(
                [sys.executable, "-B", "-c", child1_script, str(root1), cookie_b1, str(ready1), str(go1)],
                **popen_kw,
                creationflags=no_window,
            )
            p_cli = None
            try:
                wait_file(p_child1, ready1)
                p_cli = subprocess.Popen(
                    [sys.executable, "-B", "-m", "teamupd.remote_access", "--data-root", str(root1), "revoke"],
                    **popen_kw,
                    creationflags=no_window,
                )
                time.sleep(0.3)
                self.assertIsNone(p_cli.poll(), "CLI revoke must block while child1 holds cross-process lock")
                go1.write_text("1", encoding="utf-8")
                self.assertEqual(p_child1.wait(timeout=20), 0, "child1 failed")
                cli_out, cli_err = p_cli.communicate(timeout=20)
                self.assertEqual(p_cli.returncode, 0, f"CLI revoke failed:\n{cli_out}\n{cli_err}")
            finally:
                for proc in (p_child1, p_cli):
                    if proc is not None:
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate(timeout=5)

            fresh1 = RemoteAccessManager(root1)
            for obs_mgr in (mgr1, fresh1):
                self.assertGreaterEqual(obs_mgr.device_generation, 2)
                self.assertFalse(obs_mgr.validate_session(cookie_a1))

            # Interleave 2: CLI `revoke` runs first; a stale manager in child2 then performs
            # delayed revoke_session(B), set_pin, and create_session on its old in-memory state.
            root2 = base / "case2"
            mgr2 = RemoteAccessManager(root2)
            mgr2.configure(enabled=True, allowed_hosts=["my-pc.tail12345.ts.net"])
            mgr2.set_pin("111111")
            token_a2, _ = mgr2.create_session("phone-A")
            token_b2, _ = mgr2.create_session("phone-B")
            cookie_a2 = f"{COOKIE_NAME}={token_a2}"
            cookie_b2 = f"{COOKIE_NAME}={token_b2}"

            ready2 = base / "ready2.flag"
            go2 = base / "go2.flag"
            res2_path = base / "res2.json"
            child2_script = (
                "import json, sys, time\n"
                "from pathlib import Path\n"
                "from teamupd.remote_access import COOKIE_NAME, RemoteAccessManager\n"
                "root = Path(sys.argv[1])\n"
                "cookie_a, cookie_b = sys.argv[2], sys.argv[3]\n"
                "ready, go, res = Path(sys.argv[4]), Path(sys.argv[5]), Path(sys.argv[6])\n"
                "stale = RemoteAccessManager(root)\n"
                "ready.write_text('1', encoding='utf-8')\n"
                "deadline = time.monotonic() + 20\n"
                "while not go.exists():\n"
                "    if time.monotonic() > deadline:\n"
                "        raise SystemExit('timeout waiting for go')\n"
                "    time.sleep(0.02)\n"
                "stale.revoke_session(cookie_b)\n"
                "stale.set_pin('333333')\n"
                "late_token, _ = stale.create_session('late-pair')\n"
                "obs = {\n"
                "    'gen': stale.device_generation,\n"
                "    'a_valid': stale.validate_session(cookie_a),\n"
                "    'pin_ok': stale.verify_pin('333333')['ok'],\n"
                "    'late_valid': stale.validate_session(f'{COOKIE_NAME}={late_token}'),\n"
                "}\n"
                "res.write_text(json.dumps(obs), encoding='utf-8')\n"
            )
            p_child2 = subprocess.Popen(
                [
                    sys.executable, "-B", "-c", child2_script,
                    str(root2), cookie_a2, cookie_b2, str(ready2), str(go2), str(res2_path),
                ],
                **popen_kw,
                creationflags=no_window,
            )
            try:
                wait_file(p_child2, ready2)
                cli2 = subprocess.run(
                    [sys.executable, "-B", "-m", "teamupd.remote_access", "--data-root", str(root2), "revoke"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=20,
                    check=False,
                    creationflags=no_window,
                )
                self.assertEqual(cli2.returncode, 0, f"CLI revoke failed:\n{cli2.stdout}\n{cli2.stderr}")
                go2.write_text("1", encoding="utf-8")
                self.assertEqual(p_child2.wait(timeout=20), 0, "child2 failed")
            finally:
                if p_child2.poll() is None:
                    p_child2.kill()
                p_child2.communicate(timeout=5)

            obs2 = json.loads(res2_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(obs2["gen"], 2)
            self.assertFalse(obs2["a_valid"])
            self.assertTrue(obs2["pin_ok"])
            self.assertTrue(obs2["late_valid"])

            fresh2 = RemoteAccessManager(root2)
            for obs_mgr in (mgr2, fresh2):
                self.assertGreaterEqual(obs_mgr.device_generation, 2)
                self.assertFalse(obs_mgr.validate_session(cookie_a2))
            disk_gen = json.loads((root2 / "remote_access.json").read_text(encoding="utf-8"))["deviceGeneration"]
            self.assertGreaterEqual(disk_gen, 2)

    def test_create_session_dedupes_same_device_and_replaced_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = RemoteAccessManager(Path(tmp))
            # Repeated re-pair from same phone UA replaces prior session instead of accumulating.
            tok1, _ = mgr.create_session("iPhone Safari/18", dedupe_user_agent=True)
            tok2, _ = mgr.create_session("iPhone Safari/18", dedupe_user_agent=True)
            self.assertEqual(mgr.redacted_status()["activeSessionCount"], 1)
            self.assertFalse(mgr.validate_session(f"{COOKIE_NAME}={tok1}"))
            self.assertTrue(mgr.validate_session(f"{COOKIE_NAME}={tok2}"))

            # Distinct device keeps both active.
            tok_other, _ = mgr.create_session("Android Chrome/130", dedupe_user_agent=True)
            self.assertEqual(mgr.redacted_status()["activeSessionCount"], 2)
            self.assertTrue(mgr.validate_session(f"{COOKIE_NAME}={tok2}"))
            self.assertTrue(mgr.validate_session(f"{COOKIE_NAME}={tok_other}"))

            # Blank UA without cookie does not wipe other blank-UA sessions; passing replace_cookie replaces only itself.
            tok_blank1, _ = mgr.create_session("", dedupe_user_agent=True)
            tok_blank2, _ = mgr.create_session("", replace_cookie=f"{COOKIE_NAME}={tok_blank1}", dedupe_user_agent=True)
            self.assertEqual(mgr.redacted_status()["activeSessionCount"], 3)
            self.assertFalse(mgr.validate_session(f"{COOKIE_NAME}={tok_blank1}"))
            self.assertTrue(mgr.validate_session(f"{COOKIE_NAME}={tok_blank2}"))


if __name__ == "__main__":
    unittest.main()
