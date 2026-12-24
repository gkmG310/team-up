"""Pure-stdlib tests for desktop bundle staging and sidecar preparation."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "prepare_desktop_bundle.py"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release-desktop.yml"
GITIGNORE = REPO_ROOT / ".gitignore"


def _load_module():
    spec = importlib.util.spec_from_file_location("prepare_desktop_bundle", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_module()


class TestV091DesktopBundle(unittest.TestCase):
    def _make_fake_root(self, base: Path) -> Path:
        for rel in (
            "src/teamupd/__init__.py",
            "src/teamupd/server.py",
            "src/trisession/__init__.py",
            "window/kimi_vendor/index.html",
            "scripts/teamup_cli.py",
            "SKILL.md",
        ):
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("content\n", encoding="utf-8")
        for rel in (
            "src/teamupd/__pycache__/server.cpython-312.pyc",
            "src/teamupd/junk.pyc",
            "src/trisession/junk.pyo",
            "src/trisession/__pycache__/cached.pyc",
            "window/kimi_vendor/.DS_Store",
        ):
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"junk")
        return base

    def test_stage_bundled_engine_clean_copy_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_fake_root(Path(tmp))
            stale = root / "desktop" / "src-tauri" / "bundled-engine" / "stale.txt"
            stale.parent.mkdir(parents=True)
            stale.write_text("stale", encoding="utf-8")

            dest = mod.stage_bundled_engine(root)
            self.assertFalse(stale.exists())
            self.assertTrue((dest / "src/teamupd/server.py").is_file())
            self.assertTrue((dest / "src/trisession/__init__.py").is_file())
            self.assertTrue((dest / "window/kimi_vendor/index.html").is_file())
            self.assertTrue((dest / "scripts/teamup_cli.py").is_file())
            self.assertTrue((dest / "SKILL.md").is_file())

            all_parts = [p.name for p in dest.rglob("*")]
            self.assertNotIn("__pycache__", all_parts)
            self.assertNotIn(".DS_Store", all_parts)
            self.assertFalse(list(dest.rglob("*.pyc")))
            self.assertFalse(list(dest.rglob("*.pyo")))

    def test_stub_sidecar_creates_triple_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for triple, expected_name in (
                ("x86_64-unknown-linux-gnu", "teamupd-sidecar-x86_64-unknown-linux-gnu"),
                ("aarch64-apple-darwin", "teamupd-sidecar-aarch64-apple-darwin"),
                ("x86_64-pc-windows-msvc", "teamupd-sidecar-x86_64-pc-windows-msvc.exe"),
            ):
                dest = mod.sidecar_output_path(triple, Path(tmp))
                self.assertEqual(dest.name, expected_name)
                mod.write_stub_sidecar(dest)
                self.assertTrue(dest.is_file())
                self.assertGreater(dest.stat().st_size, 0)
                if os.name != "nt":
                    self.assertTrue(os.access(dest, os.X_OK))

    def test_main_stub_sidecar_with_target_override(self) -> None:
        with mock.patch.object(mod, "ROOT", REPO_ROOT), mock.patch.object(
            mod, "stage_bundled_engine"
        ) as stage_mock, mock.patch.object(mod, "detect_rust_target_triple") as detect_mock:
            triple = "x86_64-pc-windows-msvc"
            expected = mod.sidecar_output_path(triple, REPO_ROOT)
            try:
                rc = mod.main(["--stub-sidecar", "--target", triple])
                self.assertEqual(rc, 0)
                stage_mock.assert_called_once_with(REPO_ROOT)
                detect_mock.assert_not_called()
                self.assertTrue(expected.is_file())
            finally:
                expected.unlink(missing_ok=True)
                if expected.parent.is_dir() and not any(expected.parent.iterdir()):
                    expected.parent.rmdir()

    def test_detect_rust_target_triple_parses_host(self) -> None:
        fake = mock.Mock(stdout="rustc 1.80.0\nhost: aarch64-apple-darwin\nrelease: 1.80.0\n")
        with mock.patch.object(mod.subprocess, "run", return_value=fake) as run_mock:
            self.assertEqual(mod.detect_rust_target_triple(), "aarch64-apple-darwin")
            self.assertEqual(run_mock.call_args.args[0], ["rustc", "-vV"])

    def test_gitignore_and_workflows_reference_bundle_script(self) -> None:
        gitignore = GITIGNORE.read_text(encoding="utf-8")
        self.assertIn("desktop/src-tauri/bundled-engine/", gitignore)
        self.assertIn("desktop/src-tauri/binaries/teamupd-sidecar*", gitignore)

        ci_text = CI_YML.read_text(encoding="utf-8")
        release_text = RELEASE_YML.read_text(encoding="utf-8")
        self.assertIn("prepare_desktop_bundle.py --stub-sidecar", ci_text)
        self.assertIn("prepare_desktop_bundle.py --build-sidecar", release_text)
        self.assertIn("actions/setup-python@v5", release_text)
        self.assertIn("pyinstaller", release_text.lower())
        self.assertLess(
            release_text.index("prepare_desktop_bundle.py --build-sidecar"),
            release_text.index("tauri-apps/tauri-action@v0"),
        )

        for path in (SCRIPT_PATH, CI_YML, RELEASE_YML, Path(__file__)):
            self.assertNotIn(b"\r", path.read_bytes(), f"CRLF found in {path}")


if __name__ == "__main__":
    unittest.main()
