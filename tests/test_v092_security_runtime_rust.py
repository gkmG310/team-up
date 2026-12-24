"""v0.9.2 security, runtime isolation, telemetry cache, remote locale paths, and Rust no-bytecode tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib import request

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import daemon, docker_verify, remote_access, remote_mcp_setup
from teamupd import server as server_mod
from trisession import readable_diff


class EscapedKeyRedactionTests(unittest.TestCase):
    def test_redact_and_secrets_only_block_escaped_keys(self) -> None:
        samples = [
            (r"api\u005fkey: super-secret-123", "super-secret-123"),
            (r"api\x5fkey=super-secret-456", "super-secret-456"),
            (r"pass\u0077ord: 'quoted-secret-789'", "quoted-secret-789"),
            (r'api\u{5f}token: "brace-secret-000"', "brace-secret-000"),
            (r"corp\password: corp-secret-abc", "corp-secret-abc"),
            (r'api\u005fkey: "unclosed-secret-xyz', "unclosed-secret-xyz"),
            (r'"api\x5fkey": "dq-hex-secret-1"', "dq-hex-secret-1"),
            (r'"api\u{5f}key": "dq-brace-secret-2"', "dq-brace-secret-2"),
            (r'"api\U0000005fkey": "dq-u8-secret-3"', "dq-u8-secret-3"),
            (r"api\U0000005fkey: u8-secret-5", "u8-secret-5"),
            (r"pass\U00000077ord: u8-secret-6", "u8-secret-6"),
            (r"api\u005fkey: `unclosed-bt-secret-10", "unclosed-bt-secret-10"),
            (r"api\u005fkey: \leading-bs-secret-11", "leading-bs-secret-11"),
            (r"api\u005fkey: part1\part2-secret-12", "part2-secret-12"),
            (r'api\u005fkey: ["arr-secret-15", "arr-secret-16"]', "arr-secret-16"),
            (r'api\u005fkey: {a: "obj-secret-13", b: "obj-secret-14"}', "obj-secret-14"),
        ]
        for raw, secret in samples:
            with self.subTest(raw=raw):
                out_redact = readable_diff.redact(raw)
                out_secrets = readable_diff.redact_secrets_only(raw)
                self.assertNotIn(secret, out_redact, f"redact leaked secret: {out_redact}")
                self.assertNotIn(secret, out_secrets, f"redact_secrets_only leaked secret: {out_secrets}")
                self.assertIn("[SECRET_REDACTED]", out_redact)
                self.assertIn("[SECRET_REDACTED]", out_secrets)

    def test_multiline_escaped_identifiers_redacted_in_document(self) -> None:
        docs = [
            ('const pass\\u0077ord = `\nsuper-secret-multiline-js\n`;', ".js", "super-secret-multiline-js"),
            ('const api\\u005fkey = [\n  "super-secret-arr-1"\n];', ".js", "super-secret-arr-1"),
            ('api\\u005fkey = """\nsuper-secret-py\n"""', ".py", "super-secret-py"),
            ('"api\\U0000005fkey": "super-secret-json"', ".json", "super-secret-json"),
        ]
        for doc, suffix, secret in docs:
            with self.subTest(suffix=suffix, secret=secret):
                out, _ = readable_diff._redact_document_checked(doc, suffix=suffix)
                self.assertNotIn(secret, out, f"multiline doc leaked secret: {out}")

    def test_escaped_key_redactor_preserves_windows_paths_and_metrics(self) -> None:
        safe_samples = [
            r"C:\Users\Administrator\notes: ok",
            r"C:\users\demo\config: ready",
            r"C:\Users\alice\secret\notes: ok",
            r"D:\Teamup\src\token_manager\config: ready",
            "max_tokens: 4096",
        ]
        for raw in safe_samples:
            with self.subTest(raw=raw):
                self.assertEqual(readable_diff.redact_secrets_only(raw), raw)

    def test_escaped_key_redactor_linear_time_no_redos(self) -> None:
        adversarial = [
            ("a\\b" * 10000),
            ("a\\b" * 10000) + ": value",
            ("\\" * 20000) + ": secret",
            ("api\\u005f" * 5000) + "=1",
        ]
        for line in adversarial:
            start = time.perf_counter()
            readable_diff.redact(line)
            readable_diff.redact_secrets_only(line)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertLess(elapsed_ms, 80, f"escaped-key redactor slow: {elapsed_ms:.2f}ms")


class WindowsMutexScopingTests(unittest.TestCase):
    def test_mutex_name_scoped_by_lock_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            n1 = daemon._resolve_windows_mutex_name(lock_dir=Path(tmp1))
            n2 = daemon._resolve_windows_mutex_name(lock_dir=Path(tmp2))
            self.assertTrue(n1.startswith("Local\\TeamUpDaemonV030_"))
            self.assertTrue(n2.startswith("Local\\TeamUpDaemonV030_"))
            self.assertNotEqual(n1, n2)
            # Same path with different casing resolves identically.
            n1_upper = daemon._resolve_windows_mutex_name(lock_dir=Path(tmp1.upper()))
            self.assertEqual(n1, n1_upper)
            # Custom explicit mutex name is preserved verbatim.
            custom = daemon._resolve_windows_mutex_name("Local\\CustomMutex", lock_dir=Path(tmp1))
            self.assertEqual(custom, "Local\\CustomMutex")
            # No lock_dir preserves legacy default.
            legacy = daemon._resolve_windows_mutex_name(lock_dir=None)
            self.assertEqual(legacy, "Local\\TeamUpDaemonV030")


class TelemetrySummaryCacheTests(unittest.TestCase):
    def test_summary_cache_hits_within_ttl_and_invalidates_on_baseline(self) -> None:
        class _FakeStore:
            def __init__(self) -> None:
                self.db_path = Path("fake.db")
                self.settings: dict[str, str] = {}

            def get_setting(self, key: str, default: str = "") -> str:
                return self.settings.get(key, default)

            def set_setting(self, key: str, value: str) -> None:
                self.settings[key] = value

        app = type("FakeApp", (), {})()
        app.port = 0
        app.server_epoch = "ep-cache-test"
        app.cli_token = "c" * 64
        app.sandbox_mode = False
        app.store = _FakeStore()
        app.remote_access = mock.Mock()
        app.remote_access.authorize_request.return_value = (False, 401, "remote_auth_required")
        app._telemetry_summary_cache_lock = threading.Lock()
        app._telemetry_summary_cache = {}
        app._telemetry_summary_cache_ttl_sec = 8.0

        fake_summary = {
            "windowHours": 168,
            "breakpoints": [],
            "hostReliability": {},
            "cacheLedger": {},
        }
        calls = 0

        def _fake_build(*args, **kwargs):
            nonlocal calls
            calls += 1
            return {**fake_summary, "callCount": calls}

        httpd = server_mod.TeamUpHTTPServer(("127.0.0.1", 0), app)
        app.port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            with mock.patch.object(server_mod, "build_telemetry_summary", side_effect=_fake_build), \
                 mock.patch.object(server_mod.TeamUpRequestHandler, "_unit_cost_summary", return_value={"acceptedTasks": 1}):
                base = f"http://127.0.0.1:{app.port}"
                with request.urlopen(f"{base}/api/telemetry/summary?window_hours=168", timeout=5) as r1:
                    p1 = json.loads(r1.read().decode("utf-8"))
                with request.urlopen(f"{base}/api/telemetry/summary?window_hours=168", timeout=5) as r2:
                    p2 = json.loads(r2.read().decode("utf-8"))
                self.assertEqual(calls, 1)
                self.assertEqual(p1["summary"]["callCount"], 1)
                self.assertEqual(p2["summary"]["callCount"], 1)

                # Reset baseline clears cache immediately.
                req = request.Request(
                    f"{base}/api/telemetry/baseline",
                    data=json.dumps({"action": "reset"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": base,
                    },
                    method="POST",
                )
                with request.urlopen(req, timeout=5) as rb:
                    self.assertEqual(rb.status, 200)

                with request.urlopen(f"{base}/api/telemetry/summary?window_hours=168", timeout=5) as r3:
                    p3 = json.loads(r3.read().decode("utf-8"))
                self.assertEqual(calls, 2)
                self.assertEqual(p3["summary"]["callCount"], 2)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)


class RemoteLocaleAndRustBytecodeContractTests(unittest.TestCase):
    def test_public_shell_paths_include_all_six_locales(self) -> None:
        for code in ("zh-CN", "en", "ja", "ko", "es", "de"):
            self.assertIn(f"/locales/{code}.js", remote_access.PUBLIC_SHELL_PATHS)

    def test_rust_sidecar_and_doctor_prevent_bytecode_writes(self) -> None:
        sidecar_rs = (ROOT / "desktop" / "src-tauri" / "src" / "sidecar.rs").read_text(encoding="utf-8")
        doctor_rs = (ROOT / "desktop" / "src-tauri" / "src" / "doctor.rs").read_text(encoding="utf-8")
        self.assertIn('cmd.env("PYTHONDONTWRITEBYTECODE", "1");', sidecar_rs)
        self.assertIn('"-B",\n        "-c",\n        "import sys, teamupd; assert sys.version_info >= (3, 11)"', sidecar_rs)
        self.assertIn('"-B",\n            "-c",\n            "import sys, teamupd; assert sys.version_info >= (3, 11);', doctor_rs)

    def test_pure_lf(self) -> None:
        for rel in (
            "src/trisession/readable_diff.py",
            "src/teamupd/daemon.py",
            "src/teamupd/docker_verify.py",
            "src/teamupd/remote_mcp_setup.py",
            "src/teamupd/server.py",
            "src/teamupd/remote_access.py",
            "desktop/src-tauri/src/sidecar.rs",
            "desktop/src-tauri/src/doctor.rs",
            "tests/test_v092_security_runtime_rust.py",
        ):
            raw = (ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", raw, f"{rel} must be pure LF")


class DockerGitVerifyImageBuildTests(unittest.TestCase):
    def test_build_python_git_verify_image_invokes_docker_build_and_validates_inputs(self) -> None:
        bad = docker_verify.build_python_git_verify_image(image="bad;rm -rf /")
        self.assertFalse(bad["ok"])
        self.assertIn("invalid", bad["reason"])

        bad_base = docker_verify.build_python_git_verify_image(base_image="../evil")
        self.assertFalse(bad_base["ok"])
        self.assertIn("invalid", bad_base["reason"])

        with mock.patch.object(docker_verify, "resolve_docker_exe", return_value=""):
            no_cli = docker_verify.build_python_git_verify_image()
            self.assertFalse(no_cli["ok"])
            self.assertEqual(no_cli["reason"], "docker_cli_not_found")

        fake_proc = mock.Mock(returncode=0, stdout="built ok", stderr="")
        with mock.patch.object(docker_verify, "resolve_docker_exe", return_value="docker"), \
             mock.patch.object(docker_verify.subprocess, "run", return_value=fake_proc) as run_mock:
            res = docker_verify.build_python_git_verify_image()
            self.assertTrue(res["ok"])
            self.assertEqual(res["image"], docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE)
            argv = run_mock.call_args.args[0]
            self.assertEqual(argv, ["docker", "build", "-t", "teamup-python-git:3.12-slim", "-"])
            self.assertIn("FROM python:3.12-slim", run_mock.call_args.kwargs["input"])
            self.assertIn("git", run_mock.call_args.kwargs["input"])

    def test_remote_mcp_setup_recommends_git_image_build_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = remote_mcp_setup.run_setup_wizard(
                data_dir=Path(tmp),
                probe_tailscale=lambda _p: {"installed": True, "loggedIn": True, "dnsName": "demo.ts.net", "funnelActive": True},
                probe_docker=lambda: {"installed": True, "daemonReady": True, "imageReady": True, "gitImageReady": False},
                probe_gateway=lambda _p: {"ok": True, "listening": True, "status": 200},
            )
            self.assertIn(remote_mcp_setup.GIT_IMAGE_BUILD_COMMAND, res["nextCommands"])
            self.assertIs(res["checks"]["docker"]["gitImageReady"], False)


if __name__ == "__main__":
    unittest.main()
