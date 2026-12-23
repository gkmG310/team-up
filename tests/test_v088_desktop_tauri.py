from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_FILES = [
    "desktop/package.json",
    "desktop/README.md",
    "desktop/ui/index.html",
    "desktop/ui/boot.js",
    "desktop/src-tauri/Cargo.toml",
    "desktop/src-tauri/tauri.conf.json",
    "desktop/src-tauri/capabilities/default.json",
    "desktop/src-tauri/build.rs",
    "desktop/src-tauri/src/main.rs",
    "desktop/src-tauri/src/lib.rs",
    "desktop/src-tauri/src/sidecar.rs",
    "desktop/src-tauri/src/doctor.rs",
    "packaging/homebrew/team-up.rb",
    "tests/test_v088_desktop_tauri.py",
]


class DesktopFilesAndLfTests(unittest.TestCase):
    def test_all_required_files_exist_and_use_pure_lf(self) -> None:
        for rel in REQUIRED_FILES:
            path = ROOT / rel
            self.assertTrue(path.is_file(), f"Missing required file: {rel}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {rel}; must be pure LF")


class DesktopConfigTests(unittest.TestCase):
    def test_package_json_has_tauri_cli_and_no_electron(self) -> None:
        pkg_path = ROOT / "desktop/package.json"
        raw_text = pkg_path.read_text(encoding="utf-8")
        self.assertNotIn("electron", raw_text.lower())

        pkg = json.loads(raw_text)
        scripts = pkg.get("scripts", {})
        for key in ("dev", "build", "tauri"):
            self.assertIn(key, scripts, f"Missing script '{key}' in desktop/package.json")

        dev_deps = pkg.get("devDependencies", {})
        self.assertIn("@tauri-apps/cli", dev_deps)
        self.assertTrue(str(dev_deps["@tauri-apps/cli"]).startswith("^2."))

    def test_tauri_conf_json_schema_window_csp_and_bundle(self) -> None:
        conf = json.loads((ROOT / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(conf.get("productName"), "Team Up")
        self.assertEqual(conf.get("version"), "0.8.8")
        self.assertEqual(conf.get("identifier"), "dev.teamup.workbench")
        self.assertEqual(conf.get("build", {}).get("frontendDist"), "../ui")

        windows = conf.get("app", {}).get("windows", [])
        self.assertGreaterEqual(len(windows), 1)
        win = windows[0]
        self.assertEqual(win.get("title"), "Team Up")
        self.assertEqual(win.get("width"), 1360)
        self.assertEqual(win.get("height"), 880)
        self.assertEqual(win.get("minWidth"), 960)
        self.assertEqual(win.get("minHeight"), 640)

        csp = conf.get("app", {}).get("security", {}).get("csp", "")
        self.assertIsInstance(csp, str)
        self.assertIn("'self'", csp)
        self.assertIn("http://127.0.0.1:8766", csp)
        self.assertIn("http://localhost:8766", csp)
        self.assertNotIn("unsafe-eval", csp.lower())
        self.assertNotIn("*", csp)

        bundle = conf.get("bundle", {})
        self.assertEqual(bundle.get("targets"), "all")

    def test_capabilities_default_json_is_least_privilege(self) -> None:
        cap = json.loads(
            (ROOT / "desktop/src-tauri/capabilities/default.json").read_text(encoding="utf-8")
        )
        self.assertEqual(cap.get("identifier"), "default")
        self.assertIn("main", cap.get("windows", []))
        perms = cap.get("permissions", [])
        self.assertIn("core:default", perms)
        self.assertIn("autostart:default", perms)
        for perm in perms:
            self.assertNotIn("shell:", str(perm).lower())

    def test_cargo_toml_has_tauri_v2_dependencies(self) -> None:
        cargo = tomllib.loads((ROOT / "desktop/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
        pkg = cargo.get("package", {})
        self.assertEqual(pkg.get("name"), "team-up-desktop")
        self.assertEqual(pkg.get("version"), "0.8.8")
        self.assertEqual(pkg.get("edition"), "2021")

        deps = cargo.get("dependencies", {})
        self.assertIn("tauri", deps)
        tauri_dep = deps["tauri"]
        self.assertIsInstance(tauri_dep, dict)
        self.assertEqual(str(tauri_dep.get("version")), "2")
        self.assertIn("tray-icon", tauri_dep.get("features", []))
        self.assertEqual(str(deps.get("tauri-plugin-single-instance")), "2")
        self.assertEqual(str(deps.get("tauri-plugin-autostart")), "2")
        self.assertIn("serde", deps)
        self.assertIn("serde_json", deps)

        build_deps = cargo.get("build-dependencies", {})
        self.assertIn("tauri-build", build_deps)


class DesktopBootUiTests(unittest.TestCase):
    def test_boot_html_strict_csp_and_external_script(self) -> None:
        html = (ROOT / "desktop/ui/index.html").read_text(encoding="utf-8")
        self.assertIn('<script src="boot.js"', html)
        self.assertNotRegex(html, r"\son[a-z]+\s*=")
        self.assertNotIn("https://", html)
        self.assertNotIn("http://cdn", html.lower())

    def test_boot_js_polls_snapshot_and_supports_doctor(self) -> None:
        js = (ROOT / "desktop/ui/boot.js").read_text(encoding="utf-8")
        self.assertIn("http://127.0.0.1:8766/api/snapshot", js)
        self.assertIn("run_doctor", js)
        self.assertIn("restart_sidecar", js)
        self.assertIn("addEventListener", js)


class DesktopRustSourceTests(unittest.TestCase):
    def test_build_rs_and_main_rs(self) -> None:
        build_rs = (ROOT / "desktop/src-tauri/build.rs").read_text(encoding="utf-8")
        self.assertIn("tauri_build::build()", build_rs)

        main_rs = (ROOT / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
        self.assertIn("team_up_desktop_lib::run()", main_rs)

    def test_sidecar_rs_loopback_guard_no_window_and_tests(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/sidecar.rs").read_text(encoding="utf-8")
        for token in (
            "struct SidecarConfig",
            "struct SidecarStatus",
            "struct SidecarManager",
            "fn probe_loopback_health",
            "127.0.0.1",
            "localhost",
            "::1",
            "GET /api/snapshot HTTP/1.1",
            "CREATE_NO_WINDOW",
            "0x08000000",
            "creation_flags",
            "teamupd",
            "#[cfg(test)]",
        ):
            self.assertIn(token, src, f"Expected '{token}' in sidecar.rs")

    def test_doctor_rs_checks_no_window_and_tests(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/doctor.rs").read_text(encoding="utf-8")
        for token in (
            "struct DoctorCheck",
            "struct DoctorReport",
            "CREATE_NO_WINDOW",
            "0x08000000",
            "creation_flags",
            "python3",
            "git",
            "codex",
            "agy",
            "claude",
            "kimi",
            "opencode",
            "gh",
            "#[cfg(test)]",
        ):
            self.assertIn(token, src, f"Expected '{token}' in doctor.rs")

    def test_lib_rs_plugins_tray_commands_and_cleanup(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
        for token in (
            "tauri_plugin_single_instance",
            "tauri_plugin_autostart",
            "TrayIconBuilder",
            "Open Workbench",
            "Doctor Self-Check",
            "Restart Engine",
            "Quit",
            "#[tauri::command]",
            "fn sidecar_status",
            "fn restart_sidecar",
            "fn run_doctor",
            "shutdown()",
        ):
            self.assertIn(token, src, f"Expected '{token}' in lib.rs")


class PackagingAndDocsTests(unittest.TestCase):
    def test_desktop_readme_documents_three_platform_builds(self) -> None:
        readme = (ROOT / "desktop/README.md").read_text(encoding="utf-8")
        for token in ("Tauri v2", "Windows", "macOS", "Linux", "npm run build", "cargo test"):
            self.assertIn(token, readme)

    def test_homebrew_cask_template_format(self) -> None:
        cask = (ROOT / "packaging/homebrew/team-up.rb").read_text(encoding="utf-8")
        self.assertRegex(cask, r'cask\s+"team-up"\s+do')
        self.assertIn('version "0.8.8"', cask)
        self.assertIn("https://github.com/tiboman310/team-up/releases/download/v#{version}/", cask)
        self.assertIn('homepage "https://github.com/tiboman310/team-up"', cask)
        self.assertIn('app "Team Up.app"', cask)
        self.assertTrue(cask.rstrip().endswith("end"))


if __name__ == "__main__":
    unittest.main()
