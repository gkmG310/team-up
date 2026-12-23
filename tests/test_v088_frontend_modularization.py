"""Pure-stdlib contract tests for v0.8.8 frontend modularization (workbench-catalog.js)."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_DIR = REPO_ROOT / "window" / "kimi_vendor"
CATALOG_JS = VENDOR_DIR / "workbench-catalog.js"
WORKBENCH_JS = VENDOR_DIR / "workbench.js"
INDEX_HTML = VENDOR_DIR / "index.html"
SW_JS = VENDOR_DIR / "sw.js"


class TestV088FrontendModularization(unittest.TestCase):
    def test_all_modularized_files_exist_and_are_pure_lf(self) -> None:
        for path in (CATALOG_JS, WORKBENCH_JS, INDEX_HTML, SW_JS, Path(__file__)):
            self.assertTrue(path.is_file(), f"Missing expected file: {path}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {path.name}")

    def test_workbench_catalog_exports_frozen_static_tables(self) -> None:
        text = CATALOG_JS.read_text(encoding="utf-8")
        self.assertIn('"use strict";', text)
        self.assertIn("Object.freeze", text)
        self.assertIn("TeamUpWorkbenchCatalog", text)
        self.assertIn("function isPullWorkerRole(", text)

        required_exports = [
            "roles",
            "optInRoles",
            "pullWorkerRoles",
            "modeRoles",
            "tierLabels",
            "bindingStates",
            "sleepStates",
            "notificationStates",
            "activityLabels",
            "reviewVerdictLabels",
            "opsOverallLabels",
            "opsHostLabels",
            "sseEventKinds",
            "isPullWorkerRole",
        ]
        for key in required_exports:
            self.assertRegex(
                text,
                rf"\b{re.escape(key)}\b",
                f"Expected catalog export/symbol missing: {key}",
            )

        # Spot-check representative entries migrated from workbench.js
        for token in (
            '"geminiweb"',
            '"kimiwork"',
            '"常规自动 · 关键确认"',
            '"已连接"',
            '"审查通过"',
            '"运行正常"',
            '"approval_decided"',
        ):
            self.assertIn(token, text, f"Expected catalog entry missing: {token}")

    def test_workbench_js_consumes_catalog_with_safe_fallbacks(self) -> None:
        text = WORKBENCH_JS.read_text(encoding="utf-8")
        self.assertIn("globalThis.TeamUpWorkbenchCatalog", text)
        self.assertIn("workbenchCatalog.roles", text)
        self.assertIn("workbenchCatalog.optInRoles", text)
        self.assertIn("workbenchCatalog.pullWorkerRoles", text)
        self.assertIn("workbenchCatalog.isPullWorkerRole", text)
        self.assertIn("workbenchCatalog.modeRoles", text)
        self.assertIn("workbenchCatalog.tierLabels", text)
        self.assertIn("workbenchCatalog.bindingStates", text)
        self.assertIn("workbenchCatalog.sleepStates", text)
        self.assertIn("workbenchCatalog.notificationStates", text)
        self.assertIn("workbenchCatalog.activityLabels", text)
        self.assertIn("workbenchCatalog.reviewVerdictLabels", text)
        self.assertIn("workbenchCatalog.opsOverallLabels", text)
        self.assertIn("workbenchCatalog.opsHostLabels", text)
        self.assertIn("workbenchCatalog.sseEventKinds", text)

    def test_index_html_loads_catalog_before_sse_and_preserves_csp(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        catalog_tag = '<script defer src="workbench-catalog.js"></script>'
        sse_tag = '<script defer src="workbench-sse.js"></script>'
        self.assertIn(catalog_tag, html)
        self.assertIn(sse_tag, html)
        self.assertLess(
            html.index(catalog_tag),
            html.index(sse_tag),
            "workbench-catalog.js must be loaded before workbench-sse.js",
        )
        # Strict CSP: no inline script tags introduced
        self.assertIn("script-src 'self'", html)
        self.assertIsNone(
            re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE),
            "Inline <script> tag violates strict CSP",
        )

    def test_sw_js_caches_workbench_catalog(self) -> None:
        sw = SW_JS.read_text(encoding="utf-8")
        shell_match = re.search(
            r"const STATIC_SHELL_PATHS = new Set\(\[([\s\S]*?)\]\);",
            sw,
        )
        self.assertIsNotNone(shell_match, "STATIC_SHELL_PATHS not found in sw.js")
        self.assertIn('"/workbench-catalog.js"', shell_match.group(1))


if __name__ == "__main__":
    unittest.main()
