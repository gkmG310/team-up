"""Pure-stdlib contract tests for v0.8.8 GitHub Actions CI, desktop release workflow, and CONTRIBUTING.md."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release-desktop.yml"
CONTRIBUTING_MD = REPO_ROOT / "CONTRIBUTING.md"


class TestV088CiAndDocs(unittest.TestCase):
    def test_all_files_exist_and_are_pure_lf(self) -> None:
        for path in (CI_YML, RELEASE_YML, CONTRIBUTING_MD, Path(__file__)):
            self.assertTrue(path.is_file(), f"Missing expected file: {path}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {path.name}")

    def test_workflows_least_privilege_and_no_untrusted_event_interpolation(self) -> None:
        for path in (CI_YML, RELEASE_YML):
            text = path.read_text(encoding="utf-8")
            self.assertRegex(
                text,
                r"(?m)^permissions:\s*\n\s+contents:\s*read\b",
                f"{path.name} must declare top-level permissions: contents: read",
            )
            self.assertNotIn(
                "${{ github.event.",
                text,
                f"Unsafe github.event interpolation found in {path.name}",
            )
            self.assertNotRegex(
                text,
                r"\$\{\{\s*github\.event\.",
                f"Unsafe github.event expression found in {path.name}",
            )

    def test_ci_workflow_covers_three_platforms_hygiene_frontend_and_rust(self) -> None:
        text = CI_YML.read_text(encoding="utf-8")
        for required in (
            "ubuntu-latest",
            "macos-latest",
            "windows-latest",
            '"3.11"',
            '"3.12"',
            "scripts/repo_hygiene_check.py",
            "test_v086_*.py",
            "test_v087_*.py",
            "test_v088_*.py",
            "test_v084_mobile_pwa.py",
            "frontend-syntax:",
            "node --check",
            "window/kimi_vendor/*.js",
            "desktop/ui/*.js",
            "desktop-rust-check:",
            "desktop/src-tauri",
            "cargo check",
            "cargo test --lib",
        ):
            self.assertIn(required, text, f"Missing expected CI clause: {required}")

    def test_release_desktop_workflow_covers_wheel_checksums_and_tauri_matrix(self) -> None:
        text = RELEASE_YML.read_text(encoding="utf-8")
        for required in (
            "tags:",
            '"v*"',
            "workflow_dispatch:",
            "build-python-wheel:",
            "SHA256SUMS.txt",
            "build-tauri-desktop:",
            "windows-latest",
            "macos-latest",
            "ubuntu-22.04",
            "tauri-apps/tauri-action@v0",
            "projectPath: desktop",
            "releaseDraft: true",
            "contents: write",
        ):
            self.assertIn(required, text, f"Missing expected release workflow clause: {required}")

    def test_contributing_md_has_required_sections_and_no_dead_local_links(self) -> None:
        text = CONTRIBUTING_MD.read_text(encoding="utf-8")
        for token in (
            "desktop/",
            "src/teamupd/",
            "window/kimi_vendor/",
            "repo_hygiene_check.py",
            "pytest -p no:xonsh",
            "node --check",
            "LF",
            "Security Red Lines",
            "Pull Request Workflow",
        ):
            self.assertIn(token, text, f"Missing expected CONTRIBUTING.md content: {token}")

        # Verify all relative markdown links resolve to existing files in the repo
        link_targets = re.findall(r"\[[^\]]+\]\(([^)]+)\)", text)
        local_checked = 0
        for raw_target in link_targets:
            target = raw_target.strip()
            if not target or target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            target_path = target.split("#", 1)[0]
            if not target_path:
                continue
            resolved = (REPO_ROOT / target_path).resolve()
            self.assertTrue(
                resolved.exists(),
                f"Dead local link in CONTRIBUTING.md: {raw_target}",
            )
            local_checked += 1
        self.assertGreaterEqual(local_checked, 5, "Expected local doc links in CONTRIBUTING.md")


if __name__ == "__main__":
    unittest.main()
