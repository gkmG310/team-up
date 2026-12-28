"""Tests for v0.8.4.2 direct LAN access, VPN interface filtering, PIN generation and JSON gzip."""
from __future__ import annotations

from contextlib import redirect_stdout
from email.message import Message
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import daemon as daemon_mod
from teamupd import remote_access as ra
from teamupd import server as server_mod
from teamupd.quota_bridge import NoopQuotaProvider, QuotaAndModelBridge
from teamupd.remote_access import (
    COOKIE_NAME,
    PUBLIC_SHELL_PATHS,
    RemoteAccessManager,
    clear_lan_ip_cache,
    discover_lan_ipv4_addresses,
    is_direct_lan_request,
    is_private_lan_ip,
    main as remote_main,
)
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore


def _msg_headers(*pairs: tuple[str, str]) -> Message:
    msg = Message()
    for k, v in pairs:
        msg.add_header(k, v)
    return msg


class _SimClientHTTPServer(TeamUpHTTPServer):
    simulated_client_ip = "127.0.0.1"

    def finish_request(self, request, client_address):
        super().finish_request(request, (self.simulated_client_ip, client_address[1]))


class TestLanIpAndDiscovery(unittest.TestCase):
    def test_is_private_lan_ip_strict_rfc1918_only(self) -> None:
        for good in (
            "10.0.0.1",
            "10.255.255.254",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.0.1",
            "192.168.1.23",
            "::ffff:192.168.1.23",
            " ::FFFF:10.1.2.3 ",
        ):
            self.assertTrue(is_private_lan_ip(good), good)

        for bad in (
            "127.0.0.1",
            "127.1.2.3",
            "localhost",
            "100.64.0.1",
            "100.100.5.5",
            "100.127.255.255",
            "169.254.1.1",
            "169.254.169.254",
            "172.15.0.1",
            "172.32.0.1",
            "192.167.1.1",
            "192.169.1.1",
            "8.8.8.8",
            "1.1.1.1",
            "203.0.113.10",
            "0.0.0.0",
            "255.255.255.255",
            "224.0.0.1",
            "192.168.1.256",
            "192.168.01.1",
            "192.168.1",
            "::1",
            "fe80::1",
            "fd00::1",
            "::ffff:127.0.0.1",
            "::ffff:100.64.1.2",
            "192.168.1.1/24",
            "",
        ):
            self.assertFalse(is_private_lan_ip(bad), bad)

    def test_is_direct_lan_request_proxy_headers_fail_closed(self) -> None:
        self.assertTrue(is_direct_lan_request("192.168.31.50", {"Host": "192.168.1.23:8766"}))
        self.assertTrue(is_direct_lan_request("::ffff:192.168.31.50", None))
        self.assertFalse(is_direct_lan_request("127.0.0.1", {"Host": "192.168.1.23:8766"}))
        self.assertFalse(is_direct_lan_request("100.64.1.9", {}))
        self.assertFalse(is_direct_lan_request("8.8.8.8", {}))
        for hdr in ra._PROXY_HEADERS:
            self.assertFalse(is_direct_lan_request("192.168.31.50", {hdr: "10.0.0.1"}), hdr)
            self.assertFalse(is_direct_lan_request("192.168.31.50", {hdr: ""}), hdr)
            self.assertFalse(is_direct_lan_request("192.168.31.50", _msg_headers((hdr, ""))), hdr)

    def test_windows_ipconfig_parsing_filters_vpn_and_virtual_adapters(self) -> None:
        sample = (
            "Windows IP Configuration\n"
            "\n"
            "Wireless LAN adapter WLAN:\n"
            "   Connection-specific DNS Suffix  . : home\n"
            "   IPv4 Address. . . . . . . . . . . : 192.168.1.23(Preferred)\n"
            "   Subnet Mask . . . . . . . . . . . : 255.255.255.0\n"
            "\n"
            "以太网适配器 以太网:\n"
            "   IPv4 地址 . . . . . . . . . . . . : 10.0.0.5\n"
            "   IPv4 地址 . . . . . . . . . . . . : 202.96.128.86\n"
            "\n"
            "以太网适配器 vEthernet (WSL):\n"
            "   IPv4 Address. . . . . . . . . . . : 172.20.16.1\n"
            "\n"
            "以太网适配器 vEthernet (Hyper-V):\n"
            "   IPv4 Address. . . . . . . . . . . : 172.25.0.1\n"
            "\n"
            "未知适配器 Tailscale:\n"
            "   IPv4 Address. . . . . . . . . . . : 192.168.99.1\n"
            "\n"
            "以太网适配器 VMware Network Adapter VMnet1:\n"
            "   IPv4 Address. . . . . . . . . . . : 192.168.132.1\n"
            "\n"
            "以太网适配器 VirtualBox Host-Only Network:\n"
            "   IPv4 Address. . . . . . . . . . . : 192.168.56.1\n"
            "\n"
            "隧道适配器 isatap.local:\n"
            "   IPv4 Address. . . . . . . . . . . : 192.168.77.1\n"
            "\n"
            "以太网适配器 ClashTUN:\n"
            "   IPv4 Address. . . . . . . . . . . : 192.168.88.1\n"
        )
        pairs = ra._parse_windows_ipconfig(sample)
        cands = ra._build_lan_candidates(pairs, 8766)
        ips = [c["ip"] for c in cands]
        self.assertEqual(ips[:2], ["192.168.1.23", "10.0.0.5"])
        self.assertEqual(set(ips), {"192.168.1.23", "10.0.0.5"})
        self.assertTrue(cands[0]["preferred"])
        self.assertTrue(cands[1]["preferred"])
        for item in cands:
            self.assertEqual(set(item.keys()), {"ip", "interface", "preferred", "url"})
            self.assertEqual(item["url"], f"http://{item['ip']}:8766/")
        wlan = cands[0]
        self.assertIn("WLAN", wlan["interface"])

        extra_pairs = [
            ("OpenVPN TAP-Windows6", "10.8.0.2"),
            ("WireGuard Tunnel", "10.9.0.2"),
            ("ZeroTier One", "192.168.192.10"),
            ("Mihomo", "198.18.0.1"),
            ("Hamachi Network Interface", "25.1.2.3"),
            ("DockerNAT", "192.168.65.1"),
            ("Anycast VPN", "10.99.0.2"),
            ("Loopback Pseudo-Interface 1", "10.50.0.1"),
            ("Ethernet 2", "192.168.31.10"),
        ]
        cands2 = ra._build_lan_candidates(extra_pairs, 9000)
        self.assertEqual([c["ip"] for c in cands2], ["192.168.31.10"])
        self.assertEqual(cands2[0]["url"], "http://192.168.31.10:9000/")

    def test_linux_and_ifconfig_parsers(self) -> None:
        ip_out = (
            "1: lo    inet 127.0.0.1/8 scope host lo\n"
            "2: eth0    inet 192.168.1.20/24 brd 192.168.1.255 scope global eth0\n"
            "3: tailscale0    inet 100.64.1.5/32 scope global tailscale0\n"
            "4: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n"
            "5: wlan0@if12    inet 10.1.1.2/24 brd 10.1.1.255 scope global dynamic wlan0\n"
        )
        pairs = ra._parse_linux_ip_addr(ip_out)
        cands = ra._build_lan_candidates(pairs, 8766)
        self.assertEqual({c["ip"] for c in cands}, {"192.168.1.20", "10.1.1.2"})

        ifc_out = (
            "eth0: flags=4163<UP,BROADCAST,RUNNING,MULTICAST>  mtu 1500\n"
            "        inet 192.168.2.10  netmask 255.255.255.0  broadcast 192.168.2.255\n"
            "tun0: flags=4305<UP,POINTOPOINT,RUNNING,NOARP,MULTICAST>  mtu 1500\n"
            "        inet 10.8.0.6  netmask 255.255.255.252\n"
        )
        cands_ifc = ra._build_lan_candidates(ra._parse_unix_ifconfig(ifc_out), 8766)
        self.assertEqual([c["ip"] for c in cands_ifc], ["192.168.2.10"])

    def test_discovery_cache_ttl_and_clear(self) -> None:
        clear_lan_ip_cache()
        calls = []

        def fake_collect():
            calls.append(1)
            return [("WLAN", "192.168.31.10"), ("Tailscale", "192.168.99.1")]

        try:
            with mock.patch.object(ra, "_collect_lan_iface_pairs", side_effect=fake_collect):
                first = discover_lan_ipv4_addresses(8766)
                second = discover_lan_ipv4_addresses(8766)
                self.assertEqual(first, second)
                self.assertEqual(len(calls), 1)
                first[0]["ip"] = "tampered"
                self.assertEqual(discover_lan_ipv4_addresses(8766)[0]["ip"], "192.168.31.10")

                clear_lan_ip_cache()
                discover_lan_ipv4_addresses(8766)
                self.assertEqual(len(calls), 2)

                key = next(iter(ra._lan_ip_cache.keys()))
                ts, payload = ra._lan_ip_cache[key]
                ra._lan_ip_cache[key] = (ts - 16.0, payload)
                discover_lan_ipv4_addresses(8766)
                self.assertEqual(len(calls), 3)
        finally:
            clear_lan_ip_cache()

    def test_real_discovery_smoke(self) -> None:
        clear_lan_ip_cache()
        cands = discover_lan_ipv4_addresses(8766)
        for item in cands:
            self.assertTrue(is_private_lan_ip(item["ip"]))
            self.assertTrue(item["url"].endswith(":8766/"))
        clear_lan_ip_cache()


class TestLanManagerConfigAndAuth(unittest.TestCase):
    def test_lan_hosts_validation_atomic_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            mgr = RemoteAccessManager(root)
            self.assertFalse(mgr.lan_enabled)
            self.assertEqual(mgr.lan_hosts, [])

            st = mgr.configure(lan_enabled=True, lan_hosts=["192.168.1.23:8766", "10.0.0.8:9000"])
            self.assertTrue(st["lanEnabled"])
            self.assertEqual(st["lanHosts"], ["192.168.1.23:8766", "10.0.0.8:9000"])
            self.assertTrue(mgr.lan_enabled)
            self.assertEqual(mgr.lan_hosts, ["192.168.1.23:8766", "10.0.0.8:9000"])

            reloaded = RemoteAccessManager(root)
            self.assertTrue(reloaded.lan_enabled)
            self.assertEqual(reloaded.lan_hosts, ["192.168.1.23:8766", "10.0.0.8:9000"])

            bad_hosts = [
                "*:8766",
                "192.168.31.*:8766",
                "127.0.0.1:8766",
                "localhost:8766",
                "8.8.8.8:8766",
                "100.64.1.1:8766",
                "169.254.1.1:8766",
                "192.168.1.23",
                "192.168.1.23:",
                "192.168.1.23:0",
                "192.168.1.23:65536",
                "192.168.1.23:abc",
                "192.168.1.23:8766/extra",
                "https://192.168.1.23:8766",
                "[192.168.1.23]:8766",
                12345,
            ]
            disk_before = (root / "remote_access.json").read_bytes()
            for bad in bad_hosts:
                with self.assertRaises(ValueError, msg=repr(bad)):
                    mgr.configure(enabled=False, lan_enabled=False, lan_hosts=["192.168.1.50:8766", bad])
            self.assertEqual((root / "remote_access.json").read_bytes(), disk_before)
            self.assertTrue(mgr.lan_enabled)
            self.assertEqual(mgr.lan_hosts, ["192.168.1.23:8766", "10.0.0.8:9000"])

    def test_legacy_state_without_lan_fields_loads_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "remote_access.json").write_text(
                json.dumps({"enabled": True, "allowedHosts": ["a.tail1.ts.net"]}),
                encoding="utf-8",
            )
            mgr = RemoteAccessManager(root)
            self.assertFalse(mgr.lan_enabled)
            self.assertEqual(mgr.lan_hosts, [])
            self.assertTrue(mgr.enabled)

    def test_generate_pin_hashes_only_and_status_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            with mock.patch.object(ra.secrets, "randbelow", return_value=12345):
                plain, status = mgr.generate_pin()
            self.assertEqual(plain, "012345")
            self.assertEqual(len(plain), 6)
            self.assertTrue(status["hasPin"])
            self.assertNotIn("012345", json.dumps(status))
            raw_text = (Path(tmpdir) / "remote_access.json").read_text(encoding="utf-8")
            self.assertNotIn("012345", raw_text)
            parsed = json.loads(raw_text)
            self.assertIn("pinHash", parsed)
            self.assertIn("pinSalt", parsed)
            self.assertNotIn("pin", parsed)
            self.assertTrue(mgr.verify_pin(plain)["ok"])

            mgr2 = RemoteAccessManager(Path(tmpdir))
            plain2, _ = mgr2.generate_pin()
            self.assertRegex(plain2, r"^\d{6}$")

    def test_lan_authorize_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            port = 8766
            good_host = "192.168.1.23:8766"
            base = {"Host": good_host, "Origin": f"http://{good_host}"}

            ok, code, reason = mgr.authorize_request("192.168.31.50", "/api/projects", base, server_port=port)
            self.assertFalse(ok)
            self.assertEqual((code, reason), (403, "remote_access_disabled"))

            # Tailscale enabled=True must NOT implicitly allow direct LAN HTTP
            mgr.configure(enabled=True, allowed_hosts=["box.tail99.ts.net"])
            ok, code, reason = mgr.authorize_request("192.168.31.50", "/api/projects", base, server_port=port)
            self.assertFalse(ok)
            self.assertEqual((code, reason), (403, "remote_access_disabled"))

            mgr.configure(lan_enabled=True, lan_hosts=[good_host])
            ok, code, reason = mgr.authorize_request("192.168.31.50", "/api/projects", base, server_port=port)
            self.assertFalse(ok)
            self.assertEqual((code, reason), (401, "remote_auth_required"))

            self.assertIn("/qr-svg.js", PUBLIC_SHELL_PATHS)
            for public_path in ("/", "/remote-pair.js", "/qr-svg.js", "/api/auth/status", "/api/auth/pair"):
                ok, code, reason = mgr.authorize_request("192.168.31.50", public_path, base, server_port=port)
                self.assertTrue(ok)
                self.assertEqual((code, reason), (200, "public_shell"))

            for cli_path in ("/api/cli/tasks", "/api/mcp/worker/wait", "/api/cli", "/api/mcp/worker"):
                ok, code, reason = mgr.authorize_request("192.168.31.50", cli_path, base, server_port=port)
                self.assertEqual((ok, code, reason), (False, 403, "remote_cli_denied"))

            bad_hosts = [
                "127.0.0.1:8766",
                "localhost:8766",
                "100.64.1.5:8766",
                "8.8.8.8:8766",
                "192.168.1.23",
                "192.168.1.23:8767",
                "192.168.1.23:99999",
                "192.168.1.24:8766",
                "*.example.com:8766",
                "",
            ]
            for h in bad_hosts:
                ok, code, reason = mgr.authorize_request(
                    "192.168.31.50", "/api/projects", {"Host": h}, server_port=port
                )
                self.assertEqual((ok, code, reason), (False, 403, "remote_origin_denied"), h)

            bad_origins = [
                f"https://{good_host}",
                f"http://{good_host}/",
                "http://192.168.1.24:8766",
                "http://192.168.1.23:8767",
                "http://*.*",
                "*",
            ]
            for origin in bad_origins:
                ok, code, reason = mgr.authorize_request(
                    "192.168.31.50", "/api/projects", {"Host": good_host, "Origin": origin}, server_port=port
                )
                self.assertEqual((ok, code, reason), (False, 403, "remote_origin_denied"), origin)

            # Duplicate single-value headers rejected
            dup = _msg_headers(("Host", good_host), ("Host", good_host), ("Cookie", "a=1"), ("Cookie", "b=2"))
            ok, code, reason = mgr.authorize_request("192.168.31.50", "/api/projects", dup, server_port=port)
            self.assertFalse(ok)
            self.assertEqual((code, reason), (403, "remote_origin_denied"))

            # Forged proxy headers on LAN TCP IP fall back to Tailscale flow (never direct-LAN public shell)
            for proxy_hdr in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host", "X-Forwarded-Proto"):
                ok, code, _ = mgr.authorize_request(
                    "192.168.31.50", "/api/auth/status", {**base, proxy_hdr: "1.2.3.4"}, server_port=port
                )
                self.assertFalse(ok, proxy_hdr)
                self.assertEqual(code, 403, proxy_hdr)

            # Non-private client IPs never get direct LAN treatment
            for ip in ("127.0.0.1", "100.64.1.5", "169.254.3.4", "8.8.8.8"):
                res = mgr.authorize_request(ip, "/api/auth/status", base, server_port=port)
                self.assertNotEqual(res, (True, 200, "public_shell"), ip)

            # Authenticated session cookie passes private API
            token, _ = mgr.create_session("phone", is_https=False)
            ok, code, reason = mgr.authorize_request(
                "192.168.31.50",
                "/api/projects",
                {"Host": good_host, "Cookie": f"{COOKIE_NAME}={token}"},
                server_port=port,
            )
            self.assertEqual((ok, code, reason), (True, 200, "authenticated"))

    def test_lan_empty_hosts_uses_discovery_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(lan_enabled=True, lan_hosts=[])
            fake_cands = [{"ip": "192.168.1.23", "interface": "WLAN", "preferred": True, "url": "http://192.168.1.23:8766/"}]
            with mock.patch.object(ra, "discover_lan_ipv4_addresses", return_value=fake_cands):
                ok, _, reason = mgr.authorize_request(
                    "192.168.31.50", "/api/auth/status", {"Host": "192.168.1.23:8766"}, server_port=8766
                )
                self.assertEqual((ok, reason), (True, "public_shell"))
                ok, code, reason = mgr.authorize_request(
                    "192.168.31.50", "/api/auth/status", {"Host": "192.168.31.77:8766"}, server_port=8766
                )
                self.assertEqual((ok, code, reason), (False, 403, "remote_origin_denied"))

    def test_lan_cli_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(ra, "discover_lan_ipv4_addresses", return_value=[]):
                for flag, expected in (("--enable", True), ("--disable", False), ("--status", False)):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = remote_main(["--data-root", tmpdir, "lan", flag])
                    self.assertEqual(rc, 0)
                    out = json.loads(buf.getvalue())
                    self.assertEqual(out["lanEnabled"], expected)
                    self.assertIn("lanCandidates", out)
                    self.assertNotIn("pinHash", out)

    def test_macos_system_symlink_ancestor_allowlist_and_rejection(self) -> None:
        from pathlib import PurePosixPath
        import stat as stat_mod
        from types import SimpleNamespace

        lnk_root = SimpleNamespace(st_mode=stat_mod.S_IFLNK | 0o777, st_uid=0, st_file_attributes=0)
        lnk_user = SimpleNamespace(st_mode=stat_mod.S_IFLNK | 0o777, st_uid=501, st_file_attributes=0)
        with (
            mock.patch.object(ra.sys, "platform", "darwin"),
            mock.patch.object(ra.os, "readlink", return_value="private/var"),
        ):
            self.assertTrue(ra._is_macos_system_symlink(PurePosixPath("/var"), lnk_root))
            self.assertFalse(ra._is_macos_system_symlink(PurePosixPath("/var"), lnk_user))
            self.assertFalse(ra._is_macos_system_symlink(PurePosixPath("/Users/evil"), lnk_root))
        with (
            mock.patch.object(ra.sys, "platform", "darwin"),
            mock.patch.object(ra.os, "readlink", return_value="/tmp/evil"),
        ):
            self.assertFalse(ra._is_macos_system_symlink(PurePosixPath("/var"), lnk_root))
        with (
            mock.patch.object(ra.sys, "platform", "linux"),
            mock.patch.object(ra.os, "readlink", return_value="private/var"),
        ):
            self.assertFalse(ra._is_macos_system_symlink(PurePosixPath("/var"), lnk_root))
        with (
            mock.patch.object(ra.sys, "platform", "darwin"),
            mock.patch.object(ra.os, "lstat", return_value=lnk_root),
            mock.patch.object(ra.os, "readlink", return_value="private/var"),
        ):
            self.assertTrue(ra._is_symlink_or_reparse(PurePosixPath("/var"), allow_macos_system_symlink=False))
            self.assertFalse(ra._is_symlink_or_reparse(PurePosixPath("/var"), allow_macos_system_symlink=True))


class TestLanHTTPServerAndGzip(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_root = self.root / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = LocalWorktreeRuntime()
        self.scheduler = DispatchScheduler(self.store, self.runtime, self.data_root, clis={})
        self.quota_bridge = QuotaAndModelBridge(provider=NoopQuotaProvider())
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=self.quota_bridge,
            static_dir=REPO / "window" / "kimi_vendor",
            port=0,
            cli_token="b" * 64,
            data_root=self.data_root,
            enable_local_lead_cli=False,
            sandbox_mode=False,
        )
        self.httpd = _SimClientHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.lan_ip = "192.168.1.23"
        self.lan_host = f"{self.lan_ip}:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        self.app.remote_access.set_pin("135790")
        self.app.remote_access.configure(lan_enabled=True, lan_hosts=[self.lan_host])
        clear_lan_ip_cache()

    def tearDown(self) -> None:
        clear_lan_ip_cache()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)
        self.scheduler.stop()
        self._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict | None = None,
        *,
        client_ip: str = "192.168.31.50",
    ) -> tuple[int, dict, dict, bytes]:
        self.httpd.simulated_client_ip = client_ip
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            payload_bytes = resp.read()
            hdr_map: dict[str, str] = {}
            for k, v in resp.getheaders():
                if k.lower() in hdr_map:
                    hdr_map[k.lower()] += ", " + v
                else:
                    hdr_map[k.lower()] = v
            decoded_bytes = gzip.decompress(payload_bytes) if hdr_map.get("content-encoding") == "gzip" else payload_bytes
            parsed = json.loads(decoded_bytes.decode("utf-8")) if decoded_bytes else {}
            return resp.status, parsed, hdr_map, payload_bytes
        finally:
            conn.close()
            self.httpd.simulated_client_ip = "127.0.0.1"

    def test_lan_pair_without_secure_cookie_and_access_projects_and_logout(self) -> None:
        st, payload, hdrs, _ = self._req(
            "POST",
            "/api/auth/pair",
            body={"pin": "135790"},
            headers={"Host": self.lan_host, "Origin": f"http://{self.lan_host}"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(payload["authenticated"])
        cookie = hdrs.get("set-cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        cookie_kv = cookie.split(";", 1)[0]

        auth_hdrs = {
            "Host": self.lan_host,
            "Origin": f"http://{self.lan_host}",
            "Cookie": cookie_kv,
        }
        st_proj, proj, _, _ = self._req("GET", "/api/projects", headers=auth_hdrs)
        self.assertEqual(st_proj, 200)
        self.assertTrue(proj["ok"])

        # Wrong Origin -> 403
        st_bad, bad_payload, _, _ = self._req(
            "GET", "/api/projects", headers={**auth_hdrs, "Origin": "http://evil.local:8766"}
        )
        self.assertEqual(st_bad, 403)
        self.assertEqual(bad_payload["code"], "remote_origin_denied")

        # CLI/MCP denied over LAN even with valid session cookie
        for cli_path in ("/api/cli/tasks", "/api/mcp/worker/wait"):
            method = "POST" if cli_path.endswith("wait") else "GET"
            st_cli, p_cli, _, _ = self._req(method, cli_path, body={} if method == "POST" else None, headers=auth_hdrs)
            self.assertEqual(st_cli, 403)
            self.assertEqual(p_cli["code"], "remote_cli_denied")

        # Admin endpoints denied from LAN
        st_la, p_la, _, _ = self._req("GET", "/api/ops/lan-access", headers=auth_hdrs)
        self.assertEqual(st_la, 403)
        self.assertEqual(p_la["code"], "remote_admin_denied")

        st_gp, p_gp, _, _ = self._req(
            "POST", "/api/ops/remote-access", body={"action": "generate_pin"}, headers=auth_hdrs
        )
        self.assertEqual(st_gp, 403)
        self.assertEqual(p_gp["code"], "remote_admin_denied")

        # Logout over LAN clears cookie without Secure
        st_lo, p_lo, h_lo, _ = self._req("POST", "/api/auth/logout", body={}, headers=auth_hdrs)
        self.assertEqual(st_lo, 200)
        self.assertTrue(p_lo["ok"])
        self.assertIn("Max-Age=0", h_lo.get("set-cookie", ""))
        self.assertNotIn("Secure", h_lo["set-cookie"])

        # Unauthenticated private API -> 401
        st_un, p_un, _, _ = self._req("GET", "/api/projects", headers={"Host": self.lan_host})
        self.assertEqual(st_un, 401)
        self.assertEqual(p_un["code"], "remote_auth_required")

        # Spoofed proxy headers on LAN client -> denied 403 (not LAN public shell)
        st_spoof, _, _, _ = self._req(
            "POST",
            "/api/auth/pair",
            body={"pin": "135790"},
            headers={"Host": self.lan_host, "X-Forwarded-Proto": "http"},
        )
        self.assertEqual(st_spoof, 403)

    def test_tailscale_https_cookie_still_has_secure(self) -> None:
        self.app.remote_access.configure(enabled=True, allowed_hosts=["box.tail99.ts.net"])
        ts_hdrs = {
            "Host": "box.tail99.ts.net",
            "X-Forwarded-For": "100.64.1.20",
            "X-Forwarded-Host": "box.tail99.ts.net",
            "X-Forwarded-Proto": "https",
            "Origin": "https://box.tail99.ts.net",
        }
        # Direct non-loopback peer spoofing Tailscale Serve headers on 0.0.0.0 must be rejected 403
        st_spoof, _, _, _ = self._req(
            "POST", "/api/auth/pair", body={"pin": "135790"}, headers=ts_hdrs, client_ip="100.64.1.20"
        )
        self.assertEqual(st_spoof, 403)
        # Real Tailscale Serve proxies from loopback 127.0.0.1 with X-Forwarded-* headers
        st, _, hdrs, _ = self._req(
            "POST", "/api/auth/pair", body={"pin": "135790"}, headers=ts_hdrs, client_ip="127.0.0.1"
        )
        self.assertEqual(st, 200)
        cookie = hdrs["set-cookie"]
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        cookie_kv = cookie.split(";", 1)[0]
        st_lo, _, h_lo, _ = self._req(
            "POST",
            "/api/auth/logout",
            body={},
            headers={**ts_hdrs, "Cookie": cookie_kv},
            client_ip="127.0.0.1",
        )
        self.assertEqual(st_lo, 200)
        self.assertIn("Secure", h_lo["set-cookie"])

    def test_loopback_lan_access_and_generate_pin_and_configure(self) -> None:
        loop_hdrs = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        fake_cands = [
            {"ip": self.lan_ip, "interface": "WLAN", "preferred": True, "url": f"http://{self.lan_host}/"}
        ]
        with mock.patch("teamupd.server.discover_lan_ipv4_addresses", return_value=fake_cands):
            st, payload, _, _ = self._req("GET", "/api/ops/lan-access", headers=loop_hdrs, client_ip="127.0.0.1")
            self.assertEqual(st, 200)
            for key in (
                "ok", "lanEnabled", "listeningOnLan", "bindHost", "needsReload", "port",
                "lanHosts", "candidates", "primaryUrl", "hasPin", "activeSessionCount",
                "lockedOut", "deviceGeneration",
            ):
                self.assertIn(key, payload)
            self.assertTrue(payload["lanEnabled"])
            self.assertFalse(payload["listeningOnLan"])
            self.assertEqual(payload["bindHost"], "127.0.0.1")
            self.assertTrue(payload["needsReload"])
            self.assertEqual(payload["primaryUrl"], f"http://{self.lan_host}/")
            self.assertTrue(payload["hasPin"])

            st_cfg, cfg, _, _ = self._req(
                "POST",
                "/api/ops/remote-access",
                body={"action": "configure", "lanEnabled": False, "lanHosts": [self.lan_host]},
                headers=loop_hdrs,
                client_ip="127.0.0.1",
            )
            self.assertEqual(st_cfg, 200)
            self.assertFalse(cfg["lanEnabled"])
            self.assertFalse(cfg["needsReload"])
            self.assertIn("candidates", cfg)
            self.assertIn("listeningOnLan", cfg)

            # Invalid types / invalid lanHosts -> 400 and atomic
            for bad_body in (
                {"action": "configure", "lanEnabled": "yes"},
                {"action": "configure", "lanHosts": "192.168.1.2:8766"},
                {"action": "configure", "lanHosts": ["127.0.0.1:8766"]},
                {"action": "configure", "lanEnabled": True, "lanHosts": ["8.8.8.8:8766"]},
            ):
                st_bad, p_bad, _, _ = self._req(
                    "POST", "/api/ops/remote-access", body=bad_body, headers=loop_hdrs, client_ip="127.0.0.1"
                )
                self.assertEqual(st_bad, 400, p_bad)
            self.assertFalse(self.app.remote_access.lan_enabled)

        st_pin, p_pin, _, _ = self._req(
            "POST", "/api/ops/remote-access", body={"action": "generate_pin"}, headers=loop_hdrs, client_ip="127.0.0.1"
        )
        self.assertEqual(st_pin, 200)
        self.assertTrue(p_pin["ok"])
        self.assertRegex(p_pin["pin"], r"^\d{6}$")
        self.assertTrue(self.app.remote_access.verify_pin(p_pin["pin"])["ok"])

        # Even loopback TCP with proxy headers is remote -> 403 for lan-access
        st_h, _, _, _ = self._req(
            "GET",
            "/api/ops/lan-access",
            headers={**loop_hdrs, "X-Forwarded-For": "192.168.31.50"},
            client_ip="127.0.0.1",
        )
        self.assertEqual(st_h, 403)

    def test_json_gzip_compression_and_vary(self) -> None:
        for i in range(6):
            self.store.create_project(
                name=f"LAN测试项目-{i}-" + ("数据同步与多机协作" * 12),
                workspace_path=str(self.root),
            )
        hdrs = {"Host": self.lan_host}
        # Authenticate via cookie for private endpoint
        token, _ = self.app.remote_access.create_session("test", is_https=False)
        hdrs["Cookie"] = f"{COOKIE_NAME}={token}"

        st, payload, h_plain, raw_plain = self._req("GET", "/api/projects", headers=hdrs)
        self.assertEqual(st, 200)
        self.assertGreater(len(raw_plain), 512)
        self.assertNotIn("content-encoding", h_plain)
        self.assertEqual(h_plain.get("vary", "").lower(), "accept-encoding")

        st_gz, payload_gz, h_gz, raw_gz = self._req(
            "GET", "/api/projects", headers={**hdrs, "Accept-Encoding": "gzip, deflate"}
        )
        self.assertEqual(st_gz, 200)
        self.assertEqual(h_gz.get("content-encoding"), "gzip")
        self.assertEqual(h_gz.get("vary", "").lower(), "accept-encoding")
        self.assertEqual(int(h_gz["content-length"]), len(raw_gz))
        self.assertLess(len(raw_gz), len(raw_plain))
        self.assertEqual(json.loads(gzip.decompress(raw_gz).decode("utf-8")), payload)
        self.assertEqual(payload_gz, payload)

        st_q0, _, h_q0, raw_q0 = self._req(
            "GET", "/api/projects", headers={**hdrs, "Accept-Encoding": "gzip;q=0"}
        )
        self.assertEqual(st_q0, 200)
        self.assertNotIn("content-encoding", h_q0)
        self.assertEqual(raw_q0, raw_plain)
        self.assertEqual(h_q0.get("vary", "").lower(), "accept-encoding")

        # Small JSON (<512 bytes): no Vary and no gzip
        st_small, _, h_small, raw_small = self._req(
            "GET",
            "/api/auth/status",
            headers={"Host": self.lan_host, "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st_small, 200)
        self.assertLess(len(raw_small), 512)
        self.assertNotIn("content-encoding", h_small)
        self.assertNotIn("vary", h_small)


class _AbortDaemon(Exception):
    pass


class TestDaemonBindHost(unittest.TestCase):
    def test_resolve_bind_host_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self.assertEqual(daemon_mod._resolve_bind_host(root, False), "127.0.0.1")
            self.assertEqual(daemon_mod._resolve_bind_host(root, True), "127.0.0.1")
            mgr = RemoteAccessManager(root)
            mgr.configure(lan_enabled=True)
            self.assertEqual(daemon_mod._resolve_bind_host(root, False), "0.0.0.0")
            self.assertEqual(daemon_mod._resolve_bind_host(root, True), "127.0.0.1")

    def test_run_daemon_uses_lan_bind_and_logs_actual_address(self) -> None:
        for lan_flag, sandbox, expected_bind in (
            (True, False, "0.0.0.0"),
            (False, False, "127.0.0.1"),
            (True, True, "127.0.0.1"),
        ):
            with self.subTest(lan_flag=lan_flag, sandbox=sandbox):
                with tempfile.TemporaryDirectory() as tmpdir:
                    root = Path(tmpdir) / "data"
                    root.mkdir()
                    RemoteAccessManager(root).configure(lan_enabled=lan_flag)
                    captured: list[tuple[str, int]] = []
                    captured_app: list[object] = []

                    class _FakeHTTPServer:
                        def __init__(self, addr, app):
                            captured.append(addr)
                            captured_app.append(app)
                            app.bind_host = app.bind_host

                        def serve_forever(self, poll_interval=0.5):
                            raise _AbortDaemon()

                        def server_close(self):
                            pass

                    app_instance = mock.MagicMock()
                    app_instance.bind_host = "127.0.0.1"
                    app_instance.feishu_bot = None

                    env = {"TEAMUP_SANDBOX": "1"} if sandbox else {}
                    buf = io.StringIO()
                    with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch.object(daemon_mod, "TeamUpApp", return_value=app_instance), \
                        mock.patch.object(daemon_mod, "TeamUpHTTPServer", side_effect=_FakeHTTPServer), \
                        mock.patch.object(daemon_mod, "DispatchScheduler", return_value=mock.MagicMock()), \
                        mock.patch.object(daemon_mod, "TeamUpStore", return_value=mock.MagicMock(get_setting=lambda *a, **k: True)), \
                        mock.patch.object(daemon_mod, "KeepAwakeController", None), \
                        mock.patch.object(daemon_mod, "sync_login_path", return_value={"applied": False}), \
                        mock.patch.object(daemon_mod, "record_healthy_release", return_value=None), \
                        mock.patch.object(daemon_mod, "create_feishu_bot_service", return_value=None), \
                        mock.patch.object(daemon_mod, "TerminalNotifyService", return_value=None), \
                        mock.patch.object(daemon_mod, "SystemSoundNotifier") as snd_cls, \
                        mock.patch.object(daemon_mod.signal, "signal"):
                        snd_cls.from_env.return_value = None
                        try:
                            with redirect_stdout(buf):
                                daemon_mod.run_daemon(
                                    data_root=root, port=18977, skip_mutex=True, skip_session_publish=True
                                )
                        except _AbortDaemon:
                            pass

                    self.assertEqual(captured, [(expected_bind, 18977)])
                    self.assertEqual(app_instance.bind_host, expected_bind)
                    self.assertIn(f"listening on http://{expected_bind}:18977", buf.getvalue())


class TestLanAdversarialReviewHardening(unittest.TestCase):
    def test_excluded_vpn_ip_never_leaks_via_outbound_default(self) -> None:
        cands = ra._build_lan_candidates(
            [
                ("以太网适配器 Anycast VPN", "10.255.254.2"),
                ("无线局域网适配器 WLAN", "192.168.1.23"),
                ("outbound-default", "10.255.254.2"),
            ],
            8766,
        )
        ips = [c["ip"] for c in cands]
        self.assertEqual(ips, ["192.168.1.23"])

    def test_non_loopback_cannot_spoof_tailscale_proxy_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = RemoteAccessManager(Path(tmpdir))
            mgr.configure(enabled=True, allowed_hosts=["box.tail99.ts.net:8443"], lan_enabled=False)
            # RFC1918 LAN peer spoofing Tailscale proxy headers must be rejected
            ok, st, code = mgr.authorize_request(
                "192.168.31.50",
                "/api/auth/pair",
                {
                    "Host": "box.tail99.ts.net:8443",
                    "Origin": "https://box.tail99.ts.net:8443",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "100.64.0.1",
                },
                server_port=8766,
            )
            self.assertFalse(ok)
            self.assertEqual(st, 403)
            self.assertEqual(code, "remote_origin_denied")

    def test_accepts_gzip_rejects_nan_inf_and_out_of_range_q(self) -> None:
        self.assertFalse(server_mod._accepts_gzip("gzip;q=nan"))
        self.assertFalse(server_mod._accepts_gzip("gzip;q=inf"))
        self.assertFalse(server_mod._accepts_gzip("gzip;q=-inf"))
        self.assertFalse(server_mod._accepts_gzip("gzip;q=1.5"))
        self.assertFalse(server_mod._accepts_gzip("gzip;q=0"))
        self.assertTrue(server_mod._accepts_gzip("gzip;q=0.5"))
        self.assertTrue(server_mod._accepts_gzip("deflate, gzip"))

    def test_sse_session_ok_uses_lan_enabled_for_direct_lan_and_wakes_broadcaster(self) -> None:
        src = Path(__file__).resolve().parents[1] / "src" / "teamupd" / "server.py"
        txt = src.read_text(encoding="utf-8")
        self.assertIn("is_direct_lan_sse = is_direct_lan_request(self.client_address[0], self.headers)", txt)
        self.assertIn('if not bool(st.get("lanEnabled")):', txt)
        self.assertIn("if enabled_arg is False or lan_enabled_arg is False:", txt)
        self.assertIn('if peer_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1") and not is_direct_lan_request(peer_ip, self.headers):', txt)


if __name__ == "__main__":
    unittest.main()
