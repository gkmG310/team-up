"""Pure-Python unit tests for v0.8.4 Mobile Responsive PWA Workbench."""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

REPO = Path(__file__).resolve().parents[1]
VENDOR = REPO / "window" / "kimi_vendor"
MANIFEST_PATH = VENDOR / "manifest.json"
SW_PATH = VENDOR / "sw.js"
MOBILE_CSS_PATH = VENDOR / "mobile.css"
INDEX_HTML_PATH = VENDOR / "index.html"
WORKBENCH_JS_PATH = VENDOR / "workbench.js"


def _check_balanced_js_delimiters(source: str) -> None:
    """Verify {}, (), [] balance outside strings and comments."""
    pairs = {"{": "}", "(": ")", "[": "]"}
    closers = set(pairs.values())
    stack: list[str] = []
    i = 0
    n = len(source)
    in_str: str | None = None
    in_line_comment = False
    in_block_comment = False
    escaped = False
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            i += 1
            continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closers:
            if not stack or stack.pop() != ch:
                raise AssertionError(f"Unbalanced delimiter {ch!r} at index {i}")
        i += 1
    if stack:
        raise AssertionError(f"Unclosed delimiters: {stack}")


class TestV084MobilePwa(unittest.TestCase):
    def test_manifest_json_valid_and_required_fields(self) -> None:
        raw = MANIFEST_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(data.get("name"), "Team Up")
        self.assertEqual(data.get("short_name"), "Team Up")
        self.assertEqual(data.get("start_url"), "/")
        self.assertEqual(data.get("display"), "standalone")
        self.assertTrue(str(data.get("theme_color") or "").startswith("#"))
        self.assertTrue(str(data.get("background_color") or "").startswith("#"))

    def test_service_worker_excludes_api_and_events_and_is_balanced(self) -> None:
        sw = SW_PATH.read_text(encoding="utf-8")
        _check_balanced_js_delimiters(sw)
        self.assertIn('pathname.startsWith("/api/")', sw)
        self.assertIn('pathname === "/events"', sw)
        self.assertIn("caches.delete", sw)
        self.assertIn("CACHE_NAME", sw)
        # Ensure /api/ or /events are NOT placed inside STATIC_SHELL_PATHS
        shell_match = re.search(r"STATIC_SHELL_PATHS\s*=\s*new\s+Set\(\[(.*?)\]\)", sw, re.S)
        self.assertIsNotNone(shell_match)
        shell_body = shell_match.group(1) if shell_match else ""
        self.assertNotIn("/api/", shell_body)
        self.assertNotIn("/events", shell_body)

    def test_mobile_css_responsive_rules_and_desktop_defaults(self) -> None:
        css = MOBILE_CSS_PATH.read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 768px)", css)
        self.assertIn("env(safe-area-inset-bottom", css)
        self.assertIn(".sidebar-splitter", css)
        self.assertIn(".todos-splitter", css)
        self.assertIn("display: none !important", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("min-width: 44px", css)
        # Desktop hiding rule for mobile bottom nav must appear before @media
        media_idx = css.index("@media (max-width: 768px)")
        desktop_part = css[:media_idx]
        self.assertIn(".mobile-bottom-nav", desktop_part)
        self.assertIn("display: none", desktop_part)
        self.assertIn(".remote-auth-overlay[hidden]", desktop_part)

    def test_index_html_has_pwa_meta_links_and_bottom_tabs(self) -> None:
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("viewport-fit=cover", html)
        self.assertIn('rel="manifest" href="/manifest.json"', html)
        self.assertIn('name="theme-color"', html)
        self.assertIn('href="/mobile.css"', html)
        self.assertIn('id="mobile-bottom-nav"', html)
        for label in ("会话", "看板", "审批", "状态"):
            self.assertIn(label, html)
        self.assertIn('id="remote-auth-overlay"', html)
        self.assertIn('id="remote-auth-logout-btn"', html)

    def test_workbench_js_has_safe_sw_tabs_and_remote_auth_without_secrets(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        self.assertIn("serviceWorker", js)
        self.assertIn('register("/sw.js")', js)
        self.assertIn('"https:"', js)
        self.assertIn('"127.0.0.1"', js)
        self.assertIn('"localhost"', js)
        self.assertIn("data-mobile-tab", js)
        self.assertIn("/api/auth/status", js)
        self.assertIn("/api/auth/pair", js)
        self.assertIn("/api/auth/logout", js)
        self.assertIn("remote_auth_required", js)
        # Sanity check: no hardcoded PIN or bearer secret in added helper
        idx = js.index("function initMobilePwaAndRemoteAuth()")
        helper = js[idx:]
        self.assertNotRegex(helper, r'(?i)(api_key|secret_key|bearer\s+[a-z0-9\-_]{12,})')


if __name__ == "__main__":
    unittest.main()
