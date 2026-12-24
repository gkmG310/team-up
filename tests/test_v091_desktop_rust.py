from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

TOUCHED_FILES = [
    "desktop/src-tauri/src/sidecar.rs",
    "desktop/src-tauri/src/doctor.rs",
    "desktop/src-tauri/src/lib.rs",
    "desktop/src-tauri/tauri.conf.json",
    "desktop/ui/boot.js",
    "tests/test_v091_desktop_rust.py",
]


class TauriBundleConfigTests(unittest.TestCase):
    def test_bundle_resources_and_external_bin(self) -> None:
        conf = json.loads(
            (ROOT / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8")
        )
        bundle = conf["bundle"]
        self.assertEqual(bundle.get("resources"), {"bundled-engine/": "engine/"})
        self.assertEqual(bundle.get("externalBin"), ["binaries/teamupd-sidecar"])


class RustSourceContractTests(unittest.TestCase):
    def test_sidecar_rs_dual_track_health_probe_and_versioned_ua(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/sidecar.rs").read_text(encoding="utf-8")
        for token in (
            "/api/health",
            "GET /api/snapshot HTTP/1.1",
            "is_http_404_status_line",
            "CARGO_PKG_VERSION",
            "team-up-desktop/",
            "detect_bundled_engine_root",
            "detect_bundled_sidecar_bin",
            "engine_mode",
            '"external"',
            '"system_python"',
            '"bundled_sidecar"',
            "pub resource_dir: Option<PathBuf>",
            "pub bundled_sidecar_bin: Option<PathBuf>",
            "pub fn set_resource_dir(&mut self, dir: Option<PathBuf>)",
            "TEAMUP_RUNTIME_ROOT",
            "1500",
            "Duration::from_secs(12)",
            '"-B"',
            "#[cfg(test)]",
        ):
            self.assertIn(token, src, f"Expected '{token}' in sidecar.rs")

    def test_doctor_rs_run_doctor_with_context_and_bundled_fallback(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/doctor.rs").read_text(encoding="utf-8")
        for token in (
            "run_doctor_with_context",
            "pub fn run_doctor(host: &str, port: u16) -> DoctorReport",
            "check_python_runtime",
            "detect_bundled_engine_root",
            "Duration::from_millis(1500)",
            "Bundled standalone engine ready; system Python not required",
        ):
            self.assertIn(token, src, f"Expected '{token}' in doctor.rs")

    def test_lib_rs_sets_resource_dir_and_passes_doctor_context(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
        for token in (
            "set_resource_dir",
            "resource_dir()",
            "run_doctor_with_context",
            "bundled_sidecar_bin",
        ):
            self.assertIn(token, src, f"Expected '{token}' in lib.rs")


class BootJsTests(unittest.TestCase):
    def test_boot_js_max_poll_attempts_and_node_syntax(self) -> None:
        boot_path = ROOT / "desktop/ui/boot.js"
        js = boot_path.read_text(encoding="utf-8")
        self.assertIn("MAX_POLL_ATTEMPTS = 36", js)
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for boot.js syntax check")
        result = subprocess.run(
            [node, "--check", str(boot_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"node --check failed: {result.stderr}")


class PureLfTests(unittest.TestCase):
    def test_all_touched_files_have_pure_lf(self) -> None:
        for rel in TOUCHED_FILES:
            raw = (ROOT / rel).read_bytes()
            self.assertEqual(raw.count(b"\r"), 0, f"CR byte found in {rel}")


if __name__ == "__main__":
    unittest.main()
