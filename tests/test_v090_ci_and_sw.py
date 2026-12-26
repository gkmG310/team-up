"""Regression tests for v0.9.0 CI workflow, Service Worker cache bump, and README links."""

from __future__ import annotations

from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent

CHANGED_FILES = (
    ".github/workflows/ci.yml",
    "window/kimi_vendor/sw.js",
    "tests/test_v084_mobile_pwa.py",
    "tests/test_v086_i18n.py",
    "README.md",
    "README.zh-CN.md",
    "tests/test_v090_ci_and_sw.py",
)


class TestV090CiAndSw(unittest.TestCase):
    def test_ci_includes_v090_tests(self) -> None:
        ci_text = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("'test_v090_*.py'", ci_text)

    def test_sw_cache_bumped_to_v090_r1(self) -> None:
        sw_text = (REPO_ROOT / "window/kimi_vendor/sw.js").read_text(encoding="utf-8")
        self.assertRegex(sw_text, r'const CACHE_NAME = "teamup-static-shell-v09\d+-r\d+";')
        self.assertNotIn("teamup-static-shell-v088-r1", sw_text)

    def test_readmes_link_worker_protocol(self) -> None:
        for rel_path in ("README.md", "README.zh-CN.md"):
            text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            self.assertIn(
                "[docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md)",
                text,
                msg=f"{rel_path} must link docs/WORKER-PROTOCOL.md",
            )

    def test_changed_files_use_pure_lf(self) -> None:
        for rel_path in CHANGED_FILES:
            raw = (REPO_ROOT / rel_path).read_bytes()
            self.assertNotIn(b"\r", raw, msg=f"{rel_path} must use pure LF line endings")


if __name__ == "__main__":
    unittest.main()
