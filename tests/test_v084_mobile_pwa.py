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
DOCS_PATH = REPO / "docs" / "REMOTE-MOBILE-FEISHU.md"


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
        helper_fn = helper[: helper.index("\n  initMobilePwaAndRemoteAuth();")]
        _check_balanced_js_delimiters(helper_fn)

    def test_v084_review_hardening_pwa_auth_sw_css_and_docs(self) -> None:
        # 1) index.html: PIN input allows 64 chars and drops numeric-only inputmode.
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        pin_match = re.search(r'<input[^>]*id="remote-auth-pin"[^>]*>', html)
        self.assertIsNotNone(pin_match)
        pin_tag = pin_match.group(0) if pin_match else ""
        self.assertIn('maxlength="64"', pin_tag)
        self.assertNotIn('inputmode="numeric"', pin_tag)

        # 2) workbench.js: error codes, retryAfter, IPv6 loopback, race guard, post-pair hooks, logout failure branch.
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        helper = js[js.index("function initMobilePwaAndRemoteAuth()") :]
        self.assertIn("pin_locked_out", helper)
        self.assertIn("retryAfter", helper)
        self.assertIn("pin_not_configured", helper)
        self.assertIn('"[::1]"', helper)
        self.assertIn('"::1"', helper)
        self.assertIn("connectEventStream()", helper)
        self.assertIn("refreshQuotasApi()", helper)
        self.assertIn("loadHostsCatalog()", helper)
        self.assertIn("alreadyVisibleWithMsg", helper)
        logout_idx = helper.index("/api/auth/logout")
        logout_block = helper[logout_idx : logout_idx + 500]
        self.assertIn("!res.ok", logout_block)
        self.assertIn("showLogoutError", logout_block)

        # 3) sw.js: normalized url.pathname cache key, resilient per-item cache.add, network-only /snapshot.js.
        sw = SW_PATH.read_text(encoding="utf-8")
        self.assertIn("const cacheKey = url.pathname", sw)
        self.assertIn("cache.put(cacheKey", sw)
        self.assertIn("caches.match(cacheKey)", sw)
        self.assertIn("cache.add(path)", sw)
        self.assertNotIn("cache.addAll(", sw)
        self.assertIn('pathname === "/snapshot.js"', sw)

        # 4) mobile.css: <=768px hides legacy .mobile-pane-toggle and pads .v4-toast & .workbench-drawer.
        css = MOBILE_CSS_PATH.read_text(encoding="utf-8")
        mobile_part = css[css.index("@media (max-width: 768px)") :]
        self.assertIn(".mobile-pane-toggle", mobile_part)
        self.assertIn(".v4-toast", mobile_part)
        self.assertIn(".workbench-drawer", mobile_part)

        # 5) docs/REMOTE-MOBILE-FEISHU.md matches index.html button text.
        doc = DOCS_PATH.read_text(encoding="utf-8")
        self.assertIn("配对登录", html)
        self.assertIn("注销远端", html)
        self.assertIn("配对登录", doc)
        self.assertIn("注销远端", doc)
        self.assertNotIn("验证并进入", doc)

    def test_v084_card2_hardening_logout_sse_reorder_toast_error_sw_redirect_docs(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")

        # 1) Logout success path closes active SSE and stops event timers before showing overlay.
        logout_idx = js.index('window.fetch("/api/auth/logout"')
        overlay_idx = js.index('showAuthOverlay("已注销当前远端会话', logout_idx)
        logout_success = js[logout_idx:overlay_idx]
        self.assertIn("if (eventSource) {", logout_success)
        self.assertIn("eventSource.close()", logout_success)
        self.assertIn("eventSource = null", logout_success)
        self.assertIn("stopEventTimers()", logout_success)

        # 2) Pair success rehydrates with loadProjects().finally(connectEventStream) and fills other loaders.
        pair_idx = js.index('window.fetch("/api/auth/pair"')
        pair_logout_idx = js.index('window.fetch("/api/auth/logout"', pair_idx)
        pair_block = js[pair_idx:pair_logout_idx]
        self.assertIn("const pairEpoch = ++remoteAuthEpoch;", pair_block)
        self.assertIn("if (pairEpoch === remoteAuthEpoch && (!overlay || overlay.hidden))", pair_block)
        self.assertIn("loadProjects().finally(() => {", pair_block)
        self.assertIn("connectEventStream();", pair_block)
        self.assertNotIn("\n          connectEventStream();", pair_block)
        self.assertIn("remoteAuthEpoch += 1;", logout_success)
        for fn_name in ("loadModelsCatalog", "loadHostModes", "loadPendingDrafts", "refreshStageCacheMeter"):
            self.assertIn(f'typeof {fn_name} === "function"', pair_block)
            self.assertIn(f"void {fn_name}();", pair_block)

        # 3) showToast supports distinct error tone instead of falling back to neutral.
        toast_idx = js.index("function showToast(")
        toast_block = js[toast_idx : toast_idx + 600]
        self.assertIn('tone === "error"', toast_block)
        self.assertIn("is-error", toast_block)

        # 4) sw.js cache version bump and redirect guard before cache.put.
        sw = SW_PATH.read_text(encoding="utf-8")
        self.assertIn('const CACHE_NAME = "teamup-static-shell-v084-r2";', sw)
        self.assertIn("!res.redirected", sw)
        self.assertLess(sw.index("!res.redirected"), sw.index("cache.put(cacheKey"))

        # 5) docs include card.action.trigger callback subscription matching feishu_bot.py.
        doc = DOCS_PATH.read_text(encoding="utf-8")
        self.assertIn("card.action.trigger", doc)


if __name__ == "__main__":
    unittest.main()
