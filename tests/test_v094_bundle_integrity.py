"""Tests for v0.9.4 desktop bundle integrity manifest generation, verification, and Rust wiring."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "prepare_desktop_bundle.py"
CARGO_TOML = REPO_ROOT / "desktop" / "src-tauri" / "Cargo.toml"
BUILD_RS = REPO_ROOT / "desktop" / "src-tauri" / "build.rs"
INTEGRITY_RS = REPO_ROOT / "desktop" / "src-tauri" / "src" / "integrity.rs"
LIB_RS = REPO_ROOT / "desktop" / "src-tauri" / "src" / "lib.rs"
SIDECAR_RS = REPO_ROOT / "desktop" / "src-tauri" / "src" / "sidecar.rs"


def _load_bundle_module():
    spec = importlib.util.spec_from_file_location("prepare_desktop_bundle_v094", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_bundle_module()


def _make_fake_repo(base: Path, version: str = "0.9.3") -> Path:
    files = {
        "src/teamupd/__init__.py": f'VERSION = "{version}"\n',
        "src/teamupd/server.py": "def run():\n    return 'ok'\n",
        "src/trisession/__init__.py": "READY = True\n",
        "window/kimi_vendor/index.html": "<!doctype html><html></html>\n",
        "window/kimi_vendor/app.js": "console.log('teamup');\n",
        "scripts/teamup_cli.py": "print('cli')\n",
        "SKILL.md": "# Team Up Skill\n",
    }
    for rel, content in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    return base


class BundleIntegrityManifestTests(unittest.TestCase):
    def test_stub_sidecar_generates_deterministic_pure_lf_manifest(self) -> None:
        triple = "x86_64-pc-windows-msvc"
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            root1 = _make_fake_repo(Path(tmp1))
            root2 = _make_fake_repo(Path(tmp2))

            with mock.patch.object(mod, "ROOT", root1):
                rc1 = mod.main(["--stub-sidecar", "--target", triple])
            with mock.patch.object(mod, "ROOT", root2):
                rc2 = mod.main(["--stub-sidecar", "--target", triple])

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)

            manifest1_path = root1 / "desktop" / "src-tauri" / "bundled-engine" / "INTEGRITY.json"
            manifest2_path = root2 / "desktop" / "src-tauri" / "bundled-engine" / "INTEGRITY.json"
            raw1 = manifest1_path.read_bytes()
            raw2 = manifest2_path.read_bytes()

            self.assertNotIn(b"\r", raw1, "INTEGRITY.json must be pure LF (CR=0)")
            self.assertEqual(raw1, raw2, "INTEGRITY.json generation must be byte-for-byte deterministic")

            data = json.loads(raw1.decode("utf-8"))
            self.assertEqual(data["schema"], "teamup.integrity.v1")
            self.assertEqual(data["version"], "0.9.3")
            self.assertNotIn("timestamp", raw1.decode("utf-8").lower())
            self.assertNotIn("generated_at", raw1.decode("utf-8").lower())

            sidecar = data["sidecar"]
            self.assertEqual(sidecar["filename"], "teamupd-sidecar.exe")
            self.assertIs(sidecar["stub"], True)
            expected_sidecar_sha = hashlib.sha256(
                mod.sidecar_output_path(triple, root1).read_bytes()
            ).hexdigest()
            self.assertEqual(sidecar["sha256"], expected_sidecar_sha)

            files = data["files"]
            self.assertNotIn("INTEGRITY.json", files)
            self.assertEqual(list(files.keys()), sorted(files.keys()))
            self.assertIn("src/teamupd/__init__.py", files)
            self.assertIn("src/teamupd/server.py", files)
            self.assertIn("window/kimi_vendor/app.js", files)
            self.assertIn("scripts/teamup_cli.py", files)
            self.assertIn("SKILL.md", files)
            for rel, digest in files.items():
                self.assertNotIn("\\", rel)
                self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_verify_only_passes_on_clean_bundle(self) -> None:
        triple = "aarch64-apple-darwin"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            with mock.patch.object(mod, "ROOT", root):
                self.assertEqual(mod.main(["--stub-sidecar", "--target", triple]), 0)
                self.assertEqual(mod.main(["--verify-only", "--target", triple]), 0)

    def test_verify_only_fails_on_modified_file(self) -> None:
        triple = "x86_64-pc-windows-msvc"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            with mock.patch.object(mod, "ROOT", root):
                self.assertEqual(mod.main(["--stub-sidecar", "--target", triple]), 0)
                target_py = root / "desktop" / "src-tauri" / "bundled-engine" / "src" / "teamupd" / "server.py"
                target_py.write_bytes(b"def run():\n    return 'tampered'\n")

                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    rc = mod.main(["--verify-only", "--target", triple])
                self.assertNotEqual(rc, 0)
                self.assertIn("Modified bundled engine file", stderr.getvalue())

    def test_verify_only_fails_on_missing_file(self) -> None:
        triple = "x86_64-pc-windows-msvc"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            with mock.patch.object(mod, "ROOT", root):
                self.assertEqual(mod.main(["--stub-sidecar", "--target", triple]), 0)
                (root / "desktop" / "src-tauri" / "bundled-engine" / "SKILL.md").unlink()

                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    rc = mod.main(["--verify-only", "--target", triple])
                self.assertNotEqual(rc, 0)
                self.assertIn("Missing bundled engine file", stderr.getvalue())

    def test_verify_only_fails_on_injected_extra_file(self) -> None:
        triple = "x86_64-pc-windows-msvc"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            with mock.patch.object(mod, "ROOT", root):
                self.assertEqual(mod.main(["--stub-sidecar", "--target", triple]), 0)
                rogue = root / "desktop" / "src-tauri" / "bundled-engine" / "src" / "teamupd" / "evil.py"
                rogue.write_bytes(b"print('pwned')\n")

                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    rc = mod.main(["--verify-only", "--target", triple])
                self.assertNotEqual(rc, 0)
                self.assertIn("Unexpected extra file", stderr.getvalue())

    def test_verify_only_fails_on_tampered_sidecar_binary(self) -> None:
        triple = "x86_64-pc-windows-msvc"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            with mock.patch.object(mod, "ROOT", root):
                self.assertEqual(mod.main(["--stub-sidecar", "--target", triple]), 0)
                sidecar_path = mod.sidecar_output_path(triple, root)
                sidecar_path.write_bytes(b"swapped-malicious-binary")

                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    rc = mod.main(["--verify-only", "--target", triple])
                self.assertNotEqual(rc, 0)
                self.assertIn("Sidecar binary SHA-256 mismatch", stderr.getvalue())

    def test_require_real_sidecar_rejects_stub_and_accepts_real_binary(self) -> None:
        triple = "x86_64-pc-windows-msvc"
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            with mock.patch.object(mod, "ROOT", root):
                self.assertEqual(mod.main(["--stub-sidecar", "--target", triple]), 0)
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    rc = mod.main(["--verify-only", "--require-real-sidecar", "--target", triple])
                self.assertNotEqual(rc, 0)
                self.assertIn("stub=true", stderr.getvalue())

                # Simulate a real sidecar build without invoking PyInstaller.
                sidecar_path = mod.sidecar_output_path(triple, root)
                sidecar_path.write_bytes(b"MZ-FAKE-REAL-PYINSTALLER-BINARY-PAYLOAD")
                engine_dir = mod.bundled_engine_dir(root)
                mod.write_integrity_manifest(engine_dir, sidecar_path, triple, stub=False, root=root)

                rc_real = mod.main(["--verify-only", "--require-real-sidecar", "--target", triple])
                self.assertEqual(rc_real, 0)

    def test_symlinks_are_rejected_during_staging_and_hashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            engine_dir = mod.stage_bundled_engine(root)
            sample = engine_dir / "SKILL.md"
            original_is_symlink = Path.is_symlink

            def fake_is_symlink(self_path: Path) -> bool:
                if self_path == sample:
                    return True
                return original_is_symlink(self_path)

            with mock.patch.object(Path, "is_symlink", fake_is_symlink):
                with self.assertRaisesRegex(ValueError, "Symlink"):
                    mod.sha256_file(sample)
                with self.assertRaisesRegex(ValueError, "Symlink"):
                    mod.collect_engine_file_hashes(engine_dir)

    def test_windows_junction_is_rejected_during_staging_and_hashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_fake_repo(Path(tmp))
            engine_dir = mod.stage_bundled_engine(root)

            # Always test via Path.is_junction mock (works cross-platform on Linux/macOS/Windows).
            if hasattr(Path, "is_junction"):
                target_dir = engine_dir / "src" / "teamupd"
                original_is_junction = Path.is_junction

                def fake_is_junction(self_path: Path) -> bool:
                    if self_path == target_dir:
                        return True
                    return original_is_junction(self_path)

                with mock.patch.object(Path, "is_junction", fake_is_junction):
                    with self.assertRaisesRegex(ValueError, "junction"):
                        mod.collect_engine_file_hashes(engine_dir)

            # On Windows, also create a real NTFS directory junction via mklink /J.
            if os.name == "nt":
                outside = Path(tmp) / "outside-target"
                outside.mkdir()
                (outside / "injected.py").write_bytes(b"print('junction')\n")
                junction = engine_dir / "src" / "teamupd" / "junc_dir"
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.assertEqual(res.returncode, 0, f"mklink /J failed: {res.stderr!r}")
                try:
                    self.assertTrue(mod._is_reparse_or_symlink(junction))
                    with self.assertRaisesRegex(ValueError, "junction"):
                        mod.collect_engine_file_hashes(engine_dir)
                finally:
                    subprocess.run(
                        ["cmd", "/c", "rmdir", str(junction)],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )


class RustIntegrityWiringTests(unittest.TestCase):
    def test_all_owned_files_exist_and_use_pure_lf(self) -> None:
        for path in (SCRIPT_PATH, BUILD_RS, INTEGRITY_RS, LIB_RS, SIDECAR_RS, Path(__file__)):
            self.assertTrue(path.is_file(), f"Missing file: {path}")
            self.assertNotIn(b"\r", path.read_bytes(), f"CR byte found in {path}; must be pure LF")

    def test_zero_extra_cargo_dependencies_added(self) -> None:
        cargo = tomllib.loads(CARGO_TOML.read_text(encoding="utf-8"))
        self.assertEqual(sorted(cargo.get("build-dependencies", {}).keys()), ["tauri-build"])
        self.assertEqual(
            sorted(cargo.get("dependencies", {}).keys()),
            [
                "serde",
                "serde_json",
                "tauri",
                "tauri-plugin-autostart",
                "tauri-plugin-single-instance",
            ],
        )

    def test_rust_sources_wire_manifest_hash_and_sidecar_checks(self) -> None:
        build_src = BUILD_RS.read_text(encoding="utf-8")
        self.assertIn('cargo:rerun-if-changed=bundled-engine/INTEGRITY.json', build_src)
        self.assertIn("TEAMUP_EMBEDDED_MANIFEST_SHA256", build_src)
        self.assertIn("TEAMUP_EMBEDDED_MANIFEST_STUB", build_src)
        self.assertIn("is_json_value_delimiter", build_src)
        self.assertIn("panic!(", build_src)
        self.assertIn("tauri_build::build()", build_src)

        lib_src = LIB_RS.read_text(encoding="utf-8")
        self.assertIn("pub mod integrity;", lib_src)
        self.assertLess(
            lib_src.index("mgr.set_resource_dir(resource_dir);"),
            lib_src.index("let _ = mgr.ensure_running();"),
        )

        integrity_src = INTEGRITY_RS.read_text(encoding="utf-8")
        for token in (
            "pub fn sha256_bytes",
            "pub fn sha256_file",
            "pub fn constant_time_eq",
            "pub fn verify_bundled_engine",
            "pub fn verify_bundled_sidecar",
            "pub fn should_enforce_integrity",
            "TEAMUP_ALLOW_UNVERIFIED_ENGINE",
            "IGNORED_OS_METADATA_FILENAMES",
            "symlink_metadata",
            "teamup.integrity.v1",
        ):
            self.assertIn(token, integrity_src)

        sidecar_src = SIDECAR_RS.read_text(encoding="utf-8")
        self.assertIn("crate::integrity::should_enforce_integrity()", sidecar_src)
        self.assertIn("crate::integrity::verify_bundled_engine", sidecar_src)
        self.assertIn("crate::integrity::verify_bundled_sidecar", sidecar_src)
        self.assertIn("Bundled engine integrity check failed", sidecar_src)
        self.assertIn("SpawnError::Integrity", sidecar_src)


if __name__ == "__main__":
    unittest.main()
