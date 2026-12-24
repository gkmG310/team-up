"""v0.8.5 boot perf: static ETag/304, /snapshot.js gzip, and #v5-boot-loader contracts."""
from __future__ import annotations

import gzip
import hashlib
import http.client
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.quota_bridge import NoopQuotaProvider, QuotaAndModelBridge
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore

VENDOR = REPO / "window" / "kimi_vendor"


class TestV085BootPerf(unittest.TestCase):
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
            static_dir=VENDOR,
            port=0,
            cli_token="b" * 64,
            data_root=self.data_root,
            enable_local_lead_cli=False,
            sandbox_mode=False,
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
        self.scheduler.stop()
        self._tmp.cleanup()

    def _get(self, path: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers=dict(headers or {}))
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def test_etag_strong_sha256_format_cache_and_304_variants(self) -> None:
        expected_raw = (VENDOR / "workbench.js").read_bytes()
        expected_etag = f'"{hashlib.sha256(expected_raw).hexdigest()[:16]}"'

        st, hdrs, body = self._get("/workbench.js")
        self.assertEqual(st, 200)
        self.assertEqual(body, expected_raw)
        self.assertEqual(hdrs.get("etag"), expected_etag)
        self.assertEqual(hdrs.get("cache-control"), "no-cache")
        self.assertIn("Accept-Encoding", hdrs.get("vary", ""))

        cache_key = (str((VENDOR / "workbench.js").resolve()), False)
        cached_entry = self.app._etag_cache.get(cache_key)
        self.assertIsNotNone(cached_entry)
        self.assertEqual(cached_entry[1], expected_etag)
        self._get("/workbench.js")
        self.assertIs(self.app._etag_cache.get(cache_key), cached_entry, "ETag must be cached with raw bytes")

        for inm in (
            expected_etag,
            f"W/{expected_etag}",
            f"w/{expected_etag}",
            f' "1111111111111111" , W/{expected_etag} , "2222222222222222" ',
            "*",
        ):
            st_304, h_304, b_304 = self._get("/workbench.js", {"If-None-Match": inm, "Accept-Encoding": "gzip"})
            self.assertEqual(st_304, 304, f"expected 304 for If-None-Match={inm!r}")
            self.assertEqual(b_304, b"")
            self.assertNotIn("content-length", h_304)
            self.assertNotIn("content-encoding", h_304)
            self.assertEqual(h_304.get("etag"), expected_etag)
            self.assertEqual(h_304.get("cache-control"), "no-cache")
            self.assertIn("Accept-Encoding", h_304.get("vary", ""))

        st_miss, h_miss, b_miss = self._get("/workbench.js", {"If-None-Match": '"deadbeefdeadbeef"'})
        self.assertEqual(st_miss, 200)
        self.assertEqual(b_miss, expected_raw)
        self.assertEqual(h_miss.get("etag"), expected_etag)

        # Compressed and uncompressed variants share the strong content ETag of raw bytes.
        st_gz, h_gz, b_gz = self._get("/workbench.js", {"Accept-Encoding": "gzip"})
        self.assertEqual(st_gz, 200)
        self.assertEqual(h_gz.get("etag"), expected_etag)
        self.assertEqual(gzip.decompress(b_gz), expected_raw)

        for path in ("/", "/index.html", "/styles.css"):
            st_p, h_p, b_p = self._get(path)
            self.assertEqual(st_p, 200)
            self.assertEqual(h_p.get("cache-control"), "no-cache")
            etag_p = h_p.get("etag", "")
            self.assertRegex(etag_p, r'^"[0-9a-f]{16}"$')
            self.assertEqual(etag_p, f'"{hashlib.sha256(b_p).hexdigest()[:16]}"')
            st_c, h_c, b_c = self._get(path, {"If-None-Match": etag_p})
            self.assertEqual(st_c, 304)
            self.assertEqual(b_c, b"")
            self.assertNotIn("content-length", h_c)
            self.assertEqual(h_c.get("etag"), etag_p)
            self.assertEqual(h_c.get("cache-control"), "no-cache")

    def test_etag_invalidated_on_content_change_including_same_size(self) -> None:
        static_dir = self.root / "static_site"
        static_dir.mkdir()
        target = static_dir / "app.js"
        content_a = ("// variant A " + "a" * 900).encode("utf-8")
        content_b = ("// variant B " + "b" * 900).encode("utf-8")
        self.assertEqual(len(content_a), len(content_b))
        target.write_bytes(content_a)

        prev_dir = self.app.static_dir
        self.app.static_dir = static_dir
        try:
            st_a, h_a, b_a = self._get("/app.js")
            self.assertEqual((st_a, b_a), (200, content_a))
            etag_a = h_a["etag"]
            self.assertEqual(etag_a, f'"{hashlib.sha256(content_a).hexdigest()[:16]}"')

            st_304, _, b_304 = self._get("/app.js", {"If-None-Match": etag_a})
            self.assertEqual((st_304, b_304), (304, b""))

            target.write_bytes(content_b)
            st_b, h_b, b_b = self._get("/app.js", {"If-None-Match": etag_a})
            self.assertEqual(st_b, 200)
            self.assertEqual(b_b, content_b)
            etag_b = h_b["etag"]
            self.assertNotEqual(etag_b, etag_a)
            self.assertEqual(etag_b, f'"{hashlib.sha256(content_b).hexdigest()[:16]}"')
        finally:
            self.app.static_dir = prev_dir

    def test_sw_and_remote_pair_and_api_keep_no_store(self) -> None:
        for path in ("/sw.js", "/remote-pair.html"):
            st, hdrs, body = self._get(path)
            self.assertEqual(st, 200)
            self.assertTrue(body)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertNotIn("etag", hdrs)

            etag_guess = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
            for inm in (etag_guess, "*"):
                st2, h2, b2 = self._get(path, {"If-None-Match": inm})
                self.assertEqual(st2, 200)
                self.assertEqual(h2.get("cache-control"), "no-store")
                self.assertEqual(b2, body)

        st_api, h_api, _ = self._get("/api/auth/status")
        self.assertEqual(st_api, 200)
        self.assertEqual(h_api.get("cache-control"), "no-store")
        self.assertNotIn("etag", h_api)

        # Unauthenticated remote index also serves remote-pair.html with no-store.
        self.app.remote_access.set_pin("135790")
        self.app.remote_access.configure(enabled=True, allowed_hosts=["demo.tail000000.ts.net"])
        st_rem, h_rem, rem_body = self._get("/", {
            "Host": "demo.tail000000.ts.net",
            "X-Forwarded-Host": "demo.tail000000.ts.net",
            "X-Forwarded-Proto": "https",
        })
        self.assertEqual(st_rem, 200)
        self.assertIn(b"remote-pair.js", rem_body)
        self.assertEqual(h_rem.get("cache-control"), "no-store")
        self.assertNotIn("etag", h_rem)

    def test_snapshot_js_gzip_compression_and_negotiation(self) -> None:
        big_snap = {"ok": True, "items": [{"id": i, "title": f"任务标题-{i}", "payload": "x" * 64} for i in range(80)]}
        orig_build = self.app.build_snapshot
        self.app.build_snapshot = lambda task_ref=None: big_snap
        try:
            st_raw, h_raw, b_raw = self._get("/snapshot.js")
            self.assertEqual(st_raw, 200)
            self.assertGreaterEqual(len(b_raw), 512)
            self.assertNotIn("content-encoding", h_raw)
            self.assertEqual(h_raw.get("cache-control"), "no-store")

            st_gz, h_gz, b_gz = self._get("/snapshot.js", {"Accept-Encoding": "gzip"})
            self.assertEqual(st_gz, 200)
            self.assertEqual(h_gz.get("content-encoding"), "gzip")
            self.assertEqual(h_gz.get("cache-control"), "no-store")
            self.assertIn("Accept-Encoding", h_gz.get("vary", ""))
            self.assertEqual(int(h_gz["content-length"]), len(b_gz))
            self.assertLess(len(b_gz), len(b_raw))
            self.assertEqual(gzip.decompress(b_gz), b_raw)

            st_q0, h_q0, b_q0 = self._get("/snapshot.js", {"Accept-Encoding": "gzip;q=0"})
            self.assertEqual(st_q0, 200)
            self.assertNotIn("content-encoding", h_q0)
            self.assertEqual(b_q0, b_raw)

            small_snap = {"ok": True}
            self.app.build_snapshot = lambda task_ref=None: small_snap
            st_s, h_s, b_s = self._get("/snapshot.js", {"Accept-Encoding": "gzip"})
            self.assertEqual(st_s, 200)
            self.assertLess(len(b_s), 512)
            self.assertNotIn("content-encoding", h_s)
            self.assertEqual(h_s.get("cache-control"), "no-store")
        finally:
            self.app.build_snapshot = orig_build

    def test_boot_loader_markup_css_js_and_csp_contracts(self) -> None:
        html_bytes = (VENDOR / "index.html").read_bytes()
        css_bytes = (VENDOR / "styles.css").read_bytes()
        js_bytes = (VENDOR / "workbench.js").read_bytes()
        for raw in (html_bytes, css_bytes, js_bytes):
            self.assertNotIn(b"\r", raw, "files must use pure LF")

        html = html_bytes.decode("utf-8")
        css = css_bytes.decode("utf-8")
        js = js_bytes.decode("utf-8")

        csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html)
        self.assertIsNotNone(csp)
        self.assertIn("script-src 'self'", csp.group(1))
        self.assertIn("style-src 'self'", csp.group(1))
        self.assertNotIn("unsafe-inline", csp.group(1))
        self.assertNotIn("unsafe-eval", csp.group(1))

        self.assertNotIn("<style", html.lower())
        self.assertIsNone(re.search(r"\sstyle\s*=", html, re.I))
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.I))
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I):
            self.assertEqual(body.strip(), "")
        for tag in re.findall(r"<script\b[^>]*>", html, re.I):
            self.assertIn("src=", tag)
            self.assertNotRegex(tag, r'src=["\']https?://')
        self.assertIsNone(re.search(r'<link[^>]+href=["\']https?://', html, re.I))

        body_open = html.index("<body>")
        svg_defs_pos = html.index('<svg class="svg-defs"')
        loader_pos = html.index('id="v5-boot-loader"')
        app_shell_pos = html.index('<div class="app-shell"')
        self.assertGreater(loader_pos, body_open, "boot loader must be inside <body>")
        self.assertLess(svg_defs_pos, loader_pos, "svg-defs must precede boot loader")
        self.assertLess(loader_pos, html.index('<a class="skip-link"'))
        self.assertLess(loader_pos, app_shell_pos, "boot loader must precede .app-shell")
        loader_end = html.index('<a class="skip-link"', loader_pos)
        loader_frag = html[loader_pos:loader_end]
        self.assertIn('class="v5-boot-bar"', loader_frag)
        self.assertIn("工作台正在准备中", loader_frag)
        self.assertNotIn("<script", loader_frag)
        self.assertNotIn("http://", loader_frag)
        self.assertNotIn("https://", loader_frag)

        self.assertNotIn("innerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertNotIn("document.write", js)

        loader_css_start = css.index("#v5-boot-loader {")
        loader_css = css[loader_css_start:]
        self.assertIn("z-index: 105", loader_css)
        self.assertIn("scaleX(0.65)", loader_css)
        self.assertIn('data-boot-stage="scripts"', loader_css)
        self.assertTrue(
            "scaleX(0.88)" in loader_css or "scaleX(0.85)" in loader_css,
            "scripts stage must advance progress bar to scaleX(0.88) or scaleX(0.85)",
        )
        self.assertIn("scaleX(1)", loader_css)
        self.assertIn('data-boot-ready="true"', loader_css)
        self.assertIn("200ms", loader_css)
        self.assertIn("prefers-reduced-motion", loader_css)
        self.assertIn("body:not(.workbench-v3) #v5-boot-loader", loader_css)
        self.assertNotIn("url(http", loader_css)

        mobile_css = (VENDOR / "mobile.css").read_text(encoding="utf-8")
        self.assertIn("z-index: 120", mobile_css)

        self.assertIn('"v5-boot-loader"', js)
        self.assertIn('"scripts"', js)
        self.assertIn("finishBootLoader", js)
        self.assertIn("6000", js)
        self.assertIn("200", js)
        self.assertIn('bootLoader.dataset.bootReady = "true"', js)
        show_idx = js.index("const showAuthOverlay =")
        self.assertIn("finishBootLoader(true)", js[show_idx:show_idx + 500])
        boot_idx = js.index("const startProtectedBootSync =")
        self.assertIn("finishBootLoader(false)", js[boot_idx:boot_idx + 500])

        self.assertIn("5000ms", loader_css)
        self.assertNotIn("ease 1200ms", loader_css)
        self.assertIn("body[data-theme=\"dark\"] #v5-boot-loader .v5-boot-pill", loader_css)
        self.assertIn("html[data-theme=\"dark\"] #v5-boot-loader .v5-boot-pill", loader_css)
        self.assertIn("#v5-pulse-wrap { margin: 0 12px 6px; padding: 0;", css)
        self.assertIn('"data-boot-ready", "true"', (VENDOR / "window-status.js").read_text(encoding="utf-8"))

        child_selector = (
            ".workbench-v3 .v4-shell.has-v5-sheet > .project-sidebar,\n"
            ".workbench-v3 .v4-shell.has-v5-sheet > .todos-split"
        )
        self.assertIn(child_selector, css)
        self.assertIn("html[data-reduced-motion=\"true\"] .workbench-v3 .v4-shell.has-v5-sheet > .project-sidebar", css)
        self.assertNotIn(".workbench-v3 .v4-shell.has-v5-sheet {", css)
        for m in re.finditer(r"[^{}]*\.v4-shell(?:\.has-v5-sheet)?\s*\{([^}]*)\}", css):
            self.assertNotIn("transform:", m.group(1), m.group(0))
            self.assertNotIn("filter:", m.group(1), m.group(0))

        body_v3_idx = js.index('document.body.classList.add("workbench-v3")')
        early_timer_idx = js.index("window.setTimeout(releaseEarlyBootLoader, 6000)")
        self.assertLess(early_timer_idx, body_v3_idx)
        early_block = js[js.index("const earlyBootGuard ="):body_v3_idx]
        self.assertIn('window.addEventListener("error"', early_block)
        self.assertIn('"data-boot-stage"', early_block)

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [node_bin, "--check", str(VENDOR / "workbench.js")],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
