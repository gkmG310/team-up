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

REQUIRED_ICON_FILES = [
    "icons/32x32.png",
    "icons/128x128.png",
    "icons/128x128@2x.png",
    "icons/icon.icns",
    "icons/icon.ico",
]


class DesktopFilesAndLfTests(unittest.TestCase):
    def test_all_required_files_exist_and_use_pure_lf(self) -> None:
        for rel in REQUIRED_FILES:
            path = ROOT / rel
            self.assertTrue(path.is_file(), f"Missing required file: {rel}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {rel}; must be pure LF")

    def test_all_bundle_icon_files_exist_and_are_non_empty(self) -> None:
        for icon_rel in REQUIRED_ICON_FILES:
            icon_path = ROOT / "desktop/src-tauri" / icon_rel
            self.assertTrue(icon_path.is_file(), f"Missing icon file: {icon_path}")
            self.assertGreater(icon_path.stat().st_size, 0, f"Empty icon file: {icon_path}")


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

    def test_tauri_conf_json_schema_window_csp_global_tauri_and_icons(self) -> None:
        conf = json.loads((ROOT / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(conf.get("productName"), "Team Up")
        self.assertEqual(conf.get("version"), "0.9.2")
        self.assertEqual(conf.get("identifier"), "dev.teamup.workbench")
        self.assertEqual(conf.get("build", {}).get("frontendDist"), "../ui")

        app = conf.get("app", {})
        self.assertIs(app.get("withGlobalTauri"), True)

        windows = app.get("windows", [])
        self.assertGreaterEqual(len(windows), 1)
        win = windows[0]
        self.assertEqual(win.get("title"), "Team Up")
        self.assertEqual(win.get("width"), 1360)
        self.assertEqual(win.get("height"), 880)
        self.assertEqual(win.get("minWidth"), 960)
        self.assertEqual(win.get("minHeight"), 640)

        csp = app.get("security", {}).get("csp", "")
        self.assertIsInstance(csp, str)
        self.assertIn("'self'", csp)
        self.assertIn("http://127.0.0.1:8766", csp)
        self.assertIn("http://localhost:8766", csp)
        self.assertNotIn("unsafe-eval", csp.lower())
        self.assertNotIn("*", csp)

        bundle = conf.get("bundle", {})
        self.assertEqual(bundle.get("targets"), "all")
        self.assertEqual(bundle.get("icon"), REQUIRED_ICON_FILES)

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

    def test_cargo_toml_has_tauri_v2_dependencies_and_license_file(self) -> None:
        cargo = tomllib.loads((ROOT / "desktop/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
        pkg = cargo.get("package", {})
        self.assertEqual(pkg.get("name"), "team-up-desktop")
        self.assertEqual(pkg.get("version"), "0.9.2")
        self.assertEqual(pkg.get("edition"), "2021")
        self.assertEqual(pkg.get("license-file"), "../../LICENSE")
        self.assertNotIn("license", pkg)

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

    def test_boot_js_uses_tauri_ipc_not_cross_origin_fetch(self) -> None:
        js = (ROOT / "desktop/ui/boot.js").read_text(encoding="utf-8")
        self.assertNotIn("fetch(", js)
        self.assertIn('invokeTauri("sidecar_status")', js)
        self.assertIn("status && status.healthy", js)
        self.assertIn("window.location.replace(", js)
        self.assertIn("hashchange", js)
        self.assertIn("pollGeneration", js)
        self.assertIn("run_doctor", js)
        self.assertIn("restart_sidecar", js)
        self.assertIn("addEventListener", js)


class DesktopRustSourceTests(unittest.TestCase):
    def test_build_rs_and_main_rs(self) -> None:
        build_rs = (ROOT / "desktop/src-tauri/build.rs").read_text(encoding="utf-8")
        self.assertIn("tauri_build::build()", build_rs)

        main_rs = (ROOT / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
        self.assertIn("team_up_desktop_lib::run()", main_rs)

    def test_sidecar_rs_loopback_guard_port_flag_preflight_sigterm_and_tests(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/sidecar.rs").read_text(encoding="utf-8")
        for token in (
            "struct SidecarConfig",
            "struct SidecarStatus",
            "struct SidecarManager",
            "fn probe_loopback_health",
            'matches!(host, "127.0.0.1" | "localhost" | "::1" | "[::1]")',
            "HTTP/1.1 200 ",
            "HTTP/1.0 200 ",
            "ErrorKind::Interrupted",
            "GET /api/snapshot HTTP/1.1",
            "CREATE_NO_WINDOW",
            "0x08000000",
            "creation_flags",
            '"--port"',
            "import sys, teamupd; assert sys.version_info >= (3, 11)",
            "-TERM",
            "#[cfg(test)]",
        ):
            self.assertIn(token, src, f"Expected '{token}' in sidecar.rs")

    def test_doctor_rs_timeout_windows_cmd_python_check_and_tests(self) -> None:
        src = (ROOT / "desktop/src-tauri/src/doctor.rs").read_text(encoding="utf-8")
        for token in (
            "struct DoctorCheck",
            "struct DoctorReport",
            "CREATE_NO_WINDOW",
            "0x08000000",
            "creation_flags",
            "try_wait()",
            "child.kill()",
            '".cmd"',
            '".bat"',
            "cmd.exe",
            '"/D"',
            '"/C"',
            "default_python_candidates",
            "import sys, teamupd; assert sys.version_info >= (3, 11)",
            "format_loopback_url",
            "git",
            "codex",
            "agy",
            "opencode",
            "kimi",
            "zcode",
            "dsh",
            "codebuddy",
            "gemini",
            "gh",
            "#[cfg(test)]",
        ):
            self.assertIn(token, src, f"Expected '{token}' in doctor.rs")
        self.assertNotIn('"claude"', src)
        self.assertNotIn(".output()", src)

    def test_lib_rs_async_commands_spawn_blocking_and_doctor_window(self) -> None:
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
            "async fn sidecar_status",
            "async fn restart_sidecar",
            "async fn run_doctor",
            "tauri::async_runtime::spawn_blocking",
            "WebviewWindowBuilder",
            'WebviewUrl::App("index.html#doctor".into())',
            "shutdown()",
        ):
            self.assertIn(token, src, f"Expected '{token}' in lib.rs")


class PackagingAndDocsTests(unittest.TestCase):
    def test_desktop_readme_documents_three_platform_builds(self) -> None:
        readme = (ROOT / "desktop/README.md").read_text(encoding="utf-8")
        for token in ("Tauri v2", "Windows", "macOS", "Linux", "npm run build", "cargo test"):
            self.assertIn(token, readme)

    def test_homebrew_cask_template_format_and_arm64_dmg_name(self) -> None:
        cask = (ROOT / "packaging/homebrew/team-up.rb").read_text(encoding="utf-8")
        self.assertRegex(cask, r'cask\s+"team-up"\s+do')
        self.assertIn('version "0.9.2"', cask)
        self.assertIn("depends_on arch: :arm64", cask)
        self.assertIn(
            'url "https://github.com/gkmG310/team-up/releases/download/v#{version}/Team.Up_#{version}_aarch64.dmg"',
            cask,
        )
        self.assertNotIn("verified:", cask)
        self.assertIn('homepage "https://github.com/gkmG310/team-up"', cask)
        self.assertIn('app "Team Up.app"', cask)
        self.assertTrue(cask.rstrip().endswith("end"))


if __name__ == "__main__":
    unittest.main()
