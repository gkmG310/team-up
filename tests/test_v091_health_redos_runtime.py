from __future__ import annotations

import ast
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import types
import threading
import time
import unittest
from unittest import mock
from urllib import error, request

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import teamupd
from teamupd import DEPLOYMENT_ID, VERSION, daemon, resolve_runtime_root
from teamupd import server as server_mod
from trisession import readable_diff


class YamlRedosTests(unittest.TestCase):
    def test_code_suffixes_include_cjs_and_mjs(self) -> None:
        self.assertIn(".cjs", readable_diff._CODE_SUFFIXES)
        self.assertIn(".mjs", readable_diff._CODE_SUFFIXES)
        self.assertIn(".cjs", readable_diff._TYPES)
        self.assertIn(".mjs", readable_diff._TYPES)

    def test_long_js_regex_line_completes_fast(self) -> None:
        bs = chr(92)
        samples = [
            "const re = /" + ("a" + bs) * 20000,
            "const re = /" + ("\\".replace("\\", bs * 2)) * 20000 + "/g",
            'const s = "' + bs * 20000,
            "  " + bs * 20000,
            " " * 3000 + "a",
            " " * 3000 + ":",
            "token-" * 400,
            "a-" * 1500,
            "?" + "token" * 800,
        ]
        for line in samples:
            start = time.perf_counter()
            readable_diff._YAML_KV_RE.match(line)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertLess(elapsed_ms, 50, f"_YAML_KV_RE took {elapsed_ms:.2f}ms")

            start = time.perf_counter()
            readable_diff._redact_document_checked(line, suffix=".cjs")
            readable_diff._redact_document_checked(line, suffix=".mjs")
            readable_diff.redact_secrets_only(line)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertLess(elapsed_ms, 200, f"document redact took {elapsed_ms:.2f}ms")

    def test_yaml_backslash_keys_do_not_leak_secrets(self) -> None:
        block_doc = "corp\\password: |\n  super-secret-value-123\n"
        out, _ = readable_diff._redact_document_checked(block_doc, suffix=".yaml")
        self.assertNotIn("super-secret-value-123", out)

        escaped_doc = "api\\u005fkey: super-secret-value-456\n"
        out2, amb2 = readable_diff._redact_document_checked(escaped_doc, suffix=".yaml")
        self.assertTrue(amb2)
        self.assertNotIn("super-secret-value-456", out2)

    def test_yaml_secret_redaction_intact(self) -> None:
        text = "\n".join([
            'password: "quoted-pass-123"',
            "api_key: 'single-pass-456'",
            "token: plain-token-789",
            '"secret_key": "json-style-secret"',
            "- client_secret: list-secret-000",
            "max_tokens: 4096",
            "color: keep-me",
        ])
        out, ambiguous = readable_diff._redact_document_checked(text, suffix=".yaml")
        self.assertFalse(ambiguous)
        for secret in (
            "quoted-pass-123", "single-pass-456", "plain-token-789",
            "json-style-secret", "list-secret-000",
        ):
            self.assertNotIn(secret, out)
        self.assertIn("[SECRET_REDACTED]", out)
        self.assertIn("max_tokens: 4096", out)
        self.assertIn("color: keep-me", out)


class _StrictForbiddenStore:
    def __getattr__(self, name: str):
        raise AssertionError(f"store.{name} must not be touched by /api/health")


class HealthEndpointTests(unittest.TestCase):
    def test_health_200_without_snapshot_or_store(self) -> None:
        build_snapshot = mock.Mock(side_effect=AssertionError("build_snapshot must not be called"))
        app = type("FakeApp", (), {})()
        app.port = 0
        app.server_epoch = "ep-test-123"
        app.cli_token = "a" * 64
        app.build_snapshot = build_snapshot
        app.store = _StrictForbiddenStore()
        app.remote_access = mock.Mock()
        app.remote_access.authorize_request.return_value = (False, 401, "remote_auth_required")

        httpd = server_mod.TeamUpHTTPServer(("127.0.0.1", 0), app)
        app.port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{app.port}/api/health"
            with request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload, {
                "ok": True,
                "status": "ok",
                "version": VERSION,
                "deploymentId": DEPLOYMENT_ID,
                "serverEpoch": "ep-test-123",
            })
            build_snapshot.assert_not_called()

            # Cross-origin loopback request must be rejected.
            req_origin = request.Request(url, headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
            with self.assertRaises(error.HTTPError) as ctx_origin:
                request.urlopen(req_origin, timeout=5)
            self.assertEqual(ctx_origin.exception.code, 403)

            # Remote forwarded unauthenticated request must be rejected (401).
            req_remote = request.Request(url, headers={"X-Forwarded-For": "203.0.113.10"})
            with self.assertRaises(error.HTTPError) as ctx_remote:
                request.urlopen(req_remote, timeout=5)
            self.assertEqual(ctx_remote.exception.code, 401)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)


class RuntimeRootTests(unittest.TestCase):
    @staticmethod
    def _make_asset_root(base: Path) -> Path:
        root = base / "assets"
        (root / "window" / "kimi_vendor").mkdir(parents=True)
        return root

    def test_env_runtime_root_preferred(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_root = self._make_asset_root(base / "env")
            meipass_root = self._make_asset_root(base / "mep")
            with mock.patch.dict(os.environ, {"TEAMUP_RUNTIME_ROOT": str(env_root)}):
                with mock.patch.object(sys, "_MEIPASS", str(meipass_root), create=True):
                    self.assertEqual(resolve_runtime_root(), env_root)

    def test_meipass_and_frozen_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            meipass_root = self._make_asset_root(base / "mep")
            with mock.patch.dict(os.environ, {"TEAMUP_RUNTIME_ROOT": str(base / "missing")}):
                with mock.patch.object(sys, "_MEIPASS", str(meipass_root), create=True):
                    self.assertEqual(resolve_runtime_root(), meipass_root)

            exe_dir = self._make_asset_root(base / "exe")
            fake_exe = exe_dir / "teamupd.exe"
            fake_exe.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"TEAMUP_RUNTIME_ROOT": ""}):
                with mock.patch.object(sys, "_MEIPASS", str(base / "empty_meipass"), create=True):
                    with mock.patch.object(sys, "frozen", True, create=True):
                        with mock.patch.object(sys, "executable", str(fake_exe)):
                            self.assertEqual(resolve_runtime_root(), exe_dir.resolve())

    def test_frozen_skips_broken_cli_shim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_root = base / "repo"
            (repo_root / "scripts").mkdir(parents=True)
            (repo_root / "scripts" / "teamup_cli.py").write_text("print('hi')\n", encoding="utf-8")
            session_dir = base / "session"
            with mock.patch.dict(os.environ, {"TEAMUP_SESSION_DIR": str(session_dir)}):
                with mock.patch.object(sys, "frozen", True, create=True):
                    daemon._publish_cli_session_and_shim(
                        repo_root=repo_root, port=18766, cli_token="b" * 64, data_root=base,
                    )
            shim_name = "teamup.cmd" if os.name == "nt" else "teamup"
            self.assertFalse((session_dir / shim_name).exists())
            self.assertTrue((session_dir / "cli-session.json").is_file())


class SidecarEntryTests(unittest.TestCase):
    def test_syntax_and_main_invocation(self) -> None:
        entry = ROOT / "scripts" / "sidecar_entry.py"
        source = entry.read_text(encoding="utf-8")
        ast.parse(source, filename=str(entry))

        spec = importlib.util.spec_from_file_location("sidecar_entry_test", entry)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with mock.patch.object(multiprocessing, "freeze_support") as freeze_mock:
            with mock.patch.object(daemon, "main", return_value=7) as daemon_main_mock:
                self.assertEqual(mod.main(), 7)
                freeze_mock.assert_called_once()
                daemon_main_mock.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
