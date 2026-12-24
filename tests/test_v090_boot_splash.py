"""v0.9.0 unified minimal Apple dual-tone aurora boot splash contracts (Web + Tauri Desktop)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"
DESKTOP_UI = ROOT / "desktop" / "ui"

MODIFIED_FILES = [
    "window/kimi_vendor/index.html",
    "window/kimi_vendor/styles.css",
    "window/kimi_vendor/workbench.js",
    "window/kimi_vendor/i18n.js",
    "desktop/ui/index.html",
    "desktop/ui/boot.js",
    "tests/test_v085_boot_perf.py",
    "tests/test_v090_boot_splash.py",
]


def _extract_zh_to_en(src: str) -> dict[str, str]:
    start = src.index("var ZH_TO_EN =")
    open_idx = src.index("{", start)
    close_idx = src.index("};", open_idx)
    body = src[open_idx + 1 : close_idx]
    pairs = re.findall(r'("(?:\\.|[^"\\])*")\s*:\s*("(?:\\.|[^"\\])*")', body)
    return {json.loads(k): json.loads(v) for k, v in pairs}


class TestV090BootSplash(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.web_html = (VENDOR / "index.html").read_text(encoding="utf-8")
        cls.web_css = (VENDOR / "styles.css").read_text(encoding="utf-8")
        cls.web_js = (VENDOR / "workbench.js").read_text(encoding="utf-8")
        cls.i18n_js = (VENDOR / "i18n.js").read_text(encoding="utf-8")
        cls.desktop_html = (DESKTOP_UI / "index.html").read_text(encoding="utf-8")
        cls.desktop_js = (DESKTOP_UI / "boot.js").read_text(encoding="utf-8")

    def test_all_modified_files_use_pure_lf(self) -> None:
        for rel in MODIFIED_FILES:
            path = ROOT / rel
            self.assertTrue(path.is_file(), f"Missing file: {rel}")
            self.assertNotIn(b"\r", path.read_bytes(), f"{rel} must use pure LF")

    def test_web_boot_splash_markup_and_strict_csp(self) -> None:
        body_open = self.web_html.index("<body>")
        svg_defs_pos = self.web_html.index('<svg class="svg-defs"')
        loader_pos = self.web_html.index('id="v5-boot-loader"')
        skip_link_pos = self.web_html.index('<a class="skip-link"')
        app_shell_pos = self.web_html.index('<div class="app-shell"')
        self.assertGreater(svg_defs_pos, body_open)
        self.assertLess(svg_defs_pos, loader_pos, "<svg class='svg-defs'> must precede #v5-boot-loader")
        self.assertLess(loader_pos, skip_link_pos)
        self.assertLess(loader_pos, app_shell_pos)
        frag = self.web_html[loader_pos:skip_link_pos]

        for token in (
            'role="status"',
            'aria-live="polite"',
            'data-boot-stage="download"',
            'class="v5-boot-stage"',
            'class="v5-boot-emblem"',
            'class="v5-boot-glow"',
            'class="v5-boot-logo"',
            'href="#icon-teamup-logo"',
            'class="v5-boot-title v5-boot-pill"',
            "工作台正在准备中",
            'aria-label="工作台正在准备中"',
            'class="v5-boot-track"',
            'role="progressbar"',
            'class="v5-boot-bar"',
        ):
            self.assertIn(token, frag, f"Missing expected web boot markup: {token}")

        self.assertNotIn("正在连接工作台…", frag)
        self.assertNotIn("<script", frag.lower())
        self.assertNotIn("<style", self.web_html.lower())
        self.assertIsNone(re.search(r"\sstyle\s*=", self.web_html, re.I))
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", self.web_html, re.I))

    def test_web_boot_splash_css_aurora_glow_bar_exit_and_reduced_motion(self) -> None:
        start = self.web_css.index("#v5-boot-loader {")
        css = self.web_css[start:]

        for token in (
            "z-index: 105",
            "#f7f9fc",
            "#0b0f17",
            "radial-gradient(",
            'body[data-theme="dark"] #v5-boot-loader',
            'html[data-theme="dark"] #v5-boot-loader',
            'body[data-theme="dark"] #v5-boot-loader .v5-boot-title',
            'html[data-theme="dark"] #v5-boot-loader .v5-boot-title',
            "@media (prefers-color-scheme: dark)",
            'html:not([data-theme="light"]) body:not([data-theme="light"]) #v5-boot-loader',
            'html:not([data-theme="light"]) body:not([data-theme="light"]) #v5-boot-loader .v5-boot-title',
            'html:not([data-theme="light"]) body:not([data-theme="light"]) #v5-boot-loader .v5-boot-track',
            ".v5-boot-emblem",
            ".v5-boot-glow",
            ".v5-boot-logo",
            "width: 60px",
            "height: 60px",
            "font-size: 16px",
            "font-weight: 560",
            ".v5-boot-track",
            "width: 220px",
            "height: 4px",
            "scaleX(0.08)",
            "scaleX(0.65)",
            "scaleX(0.88)",
            "scaleX(1)",
            "translate3d(",
            "scale(1.028)",
            "320ms",
            "cubic-bezier(0.22, 1, 0.36, 1)",
            "body:not(.workbench-v3) #v5-boot-loader",
            "body:has(> #remote-auth-overlay:not([hidden])) #v5-boot-loader",
            "@media (prefers-reduced-motion: reduce)",
            'html[data-reduced-motion="true"] #v5-boot-loader',
            'html[data-reduced-motion="true"] #v5-boot-loader[data-boot-stage="scripts"] .v5-boot-bar { transform: scaleX(0.88); }',
        ):
            self.assertIn(token, css, f"Missing expected web boot CSS token: {token}")

        self.assertNotIn("scaleX(0.85)", css)

    def test_web_workbench_js_boot_loader_exit_timeout_exceeds_320ms(self) -> None:
        self.assertIn("window.setTimeout(hideBootLoaderNow, 340)", self.web_js)
        self.assertNotIn("window.setTimeout(hideBootLoaderNow, 200)", self.web_js)

    def test_desktop_boot_splash_markup_css_and_ipc_js(self) -> None:
        html = self.desktop_html
        for token in (
            "工作台正在准备中",
            "#f7f9fc",
            "#0b0f17",
            "radial-gradient(",
            "width: 60px",
            "height: 60px",
            "boot-glow",
            "boot-logo",
            "width: 220px",
            "height: 4px",
            "scale(1.028)",
            "prefers-reduced-motion",
            'id="recovery-panel"',
            "hidden",
            "重新连接",
            "Doctor 自检",
            "重启引擎",
            '<script src="boot.js"',
            "--accent: #4f46e5;",
            "--accent-hover: #4338ca;",
        ):
            self.assertIn(token, html, f"Missing expected desktop boot HTML/CSS token: {token}")

        self.assertNotIn("--accent-hover: #818cf8", html)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.I))
        self.assertNotIn("https://", html)
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I):
            self.assertEqual(body.strip(), "")

        js = self.desktop_js
        self.assertNotIn("fetch(", js)
        for token in (
            "工作台正在准备中",
            'invokeTauri("sidecar_status")',
            "status && status.healthy",
            "window.location.replace(",
            "hashchange",
            "pollGeneration",
            "run_doctor",
            "restart_sidecar",
            "Math.max(currentProgress",
            'setAttribute("data-boot-ready", "true")',
            "function runDoctor(failureReason)",
            "runDoctor(reason)",
            "setProgress(0.55, false)",
            "setProgress(1, false)",
            "function isDoctorWindow()",
            "syncDoctorWindowControls()",
            "retryBtn.hidden = doctorOnly",
            "retryBtn.disabled = doctorOnly",
            "}, 120);",
        ):
            self.assertIn(token, js, f"Missing expected desktop boot.js token: {token}")

    def test_i18n_contains_boot_splash_translations(self) -> None:
        zh_map = _extract_zh_to_en(self.i18n_js)
        self.assertEqual(zh_map.get("工作台正在准备中"), "Preparing Workbench")
        self.assertEqual(zh_map.get("重新连接"), "Reconnect")

    @unittest.skipUnless(shutil.which("node"), "node runtime not installed")
    def test_js_syntax_check(self) -> None:
        for path in (DESKTOP_UI / "boot.js", VENDOR / "i18n.js", VENDOR / "workbench.js"):
            proc = subprocess.run(
                [shutil.which("node"), "--check", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Syntax error in {path}: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
