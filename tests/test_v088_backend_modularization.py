"""Offline stdlib tests for v0.8.8 backend core modularization."""
from __future__ import annotations

import gzip
import http.client
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd import mcp_bridge, reloader, remote_access, server, store  # noqa: E402
from teamupd import mcp_fs, server_helpers, store_projects  # noqa: E402
from teamupd.store import StoreError, TeamUpStore  # noqa: E402


class ReExportIdentityTests(unittest.TestCase):
    def test_store_projects_mixin_methods_owned_and_inherited(self) -> None:
        for name in (
            "_project_dict",
            "list_projects",
            "get_project",
            "create_project",
            "rename_project",
            "archive_project",
            "unarchive_project",
            "delete_project",
            "set_project_readonly_mounts",
            "_normalize_mounts",
        ):
            with self.subTest(name=name):
                self.assertIs(
                    getattr(TeamUpStore, name),
                    getattr(store_projects.StoreProjectsMixin, name),
                )
        self.assertTrue(issubclass(TeamUpStore, store_projects.StoreProjectsMixin))
        self.assertTrue(issubclass(TeamUpStore, store.StoreTelemetryMixin))

    def test_server_helpers_symbols_reexported(self) -> None:
        for name in (
            "_extract_compact_exception_frames",
            "_idempotency_token",
            "_canonical_idempotency_fingerprint",
            "_parse_client_discussion_state",
            "_parse_optional_bool",
            "_normalize_exclusive_paths",
            "_pick_alias",
            "_accepts_gzip",
            "_GZIP_COMPRESSIBLE_SUFFIXES",
            "_GZIP_CACHE_MAX_ITEMS",
            "_SERVER_REPO_ROOT",
            "EventBroadcaster",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(server, name), getattr(server_helpers, name))

    def test_mcp_fs_symbols_reexported(self) -> None:
        for name in (
            "_WS_SENSITIVE_DIRS",
            "_WS_SENSITIVE_NAMES",
            "_WS_SENSITIVE_SUFFIXES",
            "_WS_SENSITIVE_PREFIXES",
            "_WIN_RESERVED_DEVICE_RE",
            "_FP_SKIP_DIRS",
            "_is_sensitive_workspace_path",
            "_resolve_jailed_relpath",
            "_is_link_or_reparse_stat",
            "_git_blob_sha1",
            "_git_allows_crlf_normalization",
            "_git_hash_object_bytes",
            "_fingerprint_scoped_worktree",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(mcp_bridge, name), getattr(mcp_fs, name))


class TeamUpStoreProjectsRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.db = TeamUpStore(self.tmp_path / "state.db")

    def test_create_rename_archive_unarchive_delete_cycle(self) -> None:
        proj = self.db.create_project(
            name="  Demo Project  ",
            workspace_path=str(self.tmp_path),
            repo_branch="dev",
            project_id="proj-demo-1",
        )
        self.assertEqual(proj["name"], "Demo Project")
        self.assertEqual(proj["repo_branch"], "dev")
        self.assertFalse(proj["archived"])

        self.assertEqual(self.db.get_project("proj-demo-1"), proj)
        self.assertIsNone(self.db.get_project("proj-missing"))
        listed_ids = [p["id"] for p in self.db.list_projects()]
        self.assertIn("proj-demo-1", listed_ids)

        renamed = self.db.rename_project("proj-demo-1", "Renamed")
        self.assertEqual(renamed["name"], "Renamed")

        archived = self.db.archive_project("proj-demo-1")
        self.assertTrue(archived["archived"])
        self.assertNotIn("proj-demo-1", [p["id"] for p in self.db.list_projects()])
        self.assertIn(
            "proj-demo-1",
            [p["id"] for p in self.db.list_projects(include_archived=True)],
        )

        unarchived = self.db.unarchive_project("proj-demo-1")
        self.assertFalse(unarchived["archived"])
        self.assertIn("proj-demo-1", [p["id"] for p in self.db.list_projects()])

        mounts = self.db.set_project_readonly_mounts(
            "proj-demo-1", ["deps/shared"]
        )
        self.assertEqual(mounts, [{"target": "deps/shared", "source": "deps/shared"}])
        self.assertEqual(
            self.db.get_project("proj-demo-1")["readonlyMounts"], mounts
        )

        deleted = self.db.delete_project("proj-demo-1")
        self.assertTrue(deleted["deleted"])
        self.assertTrue(deleted["archived"])
        self.assertNotIn(
            "proj-demo-1",
            [p["id"] for p in self.db.list_projects(include_archived=True)],
        )

    def test_project_error_contracts_preserved(self) -> None:
        self.db.create_project(
            name="Fixed", workspace_path=str(self.tmp_path), project_id="proj-fixed"
        )
        with self.assertRaises(StoreError) as ctx:
            self.db.create_project(
                name="Dup", workspace_path=str(self.tmp_path), project_id="proj-fixed"
            )
        self.assertEqual(ctx.exception.code, "project_already_exists")
        self.assertEqual(ctx.exception.status, 409)

        with self.assertRaises(StoreError) as ctx:
            self.db.archive_project("proj-default")
        self.assertEqual(ctx.exception.code, "cannot_archive_default_project")

        with self.assertRaises(StoreError) as ctx:
            self.db._normalize_mounts(["a/b", "A/B"])
        self.assertEqual(ctx.exception.code, "invalid_readonly_mounts")

        with self.assertRaises(StoreError) as ctx:
            self.db.rename_project("proj-missing", "Nope")
        self.assertEqual(ctx.exception.code, "project_not_found")
        self.assertEqual(ctx.exception.status, 404)


class ServerHelpersStandaloneTests(unittest.TestCase):
    def test_idempotency_and_bool_and_alias_helpers(self) -> None:
        self.assertEqual(server_helpers._idempotency_token({"a": " x "}, "a", "b"), "x")
        self.assertEqual(server_helpers._idempotency_token({"a": []}, "a"), "")
        fp1 = server_helpers._canonical_idempotency_fingerprint(
            action=" Retry ", card_id="C1", extra={"k": ["a", "b"], "n": None}
        )
        fp2 = server_helpers._canonical_idempotency_fingerprint(
            action="retry", card_id="C1", extra={"k": ("a", "b")}
        )
        self.assertEqual(fp1, fp2)
        self.assertEqual(len(fp1), 64)

        self.assertTrue(
            server_helpers._parse_optional_bool(
                {"flag": "yes"}, ("flag",), default=False, field_name="flag"
            )
        )
        with self.assertRaises(StoreError):
            server_helpers._parse_optional_bool(
                {"flag": "maybe"}, ("flag",), default=False, field_name="flag"
            )
        with self.assertRaises(StoreError):
            server_helpers._pick_alias(
                {"fooBar": 1, "foo_bar": 2}, "fooBar", "foo_bar", code="conflict"
            )
        self.assertEqual(
            server_helpers._pick_alias({}, "fooBar", "foo_bar", code="c"), (False, None)
        )
        self.assertEqual(
            server_helpers._normalize_exclusive_paths([" a ", "", 3]), ["a"]
        )

    def test_discussion_state_gzip_broadcaster_and_frames(self) -> None:
        state = server_helpers._parse_client_discussion_state(
            {"dispatchLocked": True, "constraints": ["keep scope", "keep scope"], "pinnedGoal": "goal"}
        )
        self.assertEqual(
            state,
            {"dispatchLocked": True, "constraints": ["keep scope"], "pinnedGoal": "goal"},
        )
        with self.assertRaises(ValueError):
            server_helpers._parse_client_discussion_state({"dispatchLocked": "yes"})

        self.assertTrue(server_helpers._accepts_gzip("br, gzip;q=0.5"))
        self.assertFalse(server_helpers._accepts_gzip("gzip;q=0"))
        self.assertFalse(server_helpers._accepts_gzip("deflate"))

        bc = server_helpers.EventBroadcaster()
        seq, _tick = bc.wait_after(0, timeout=0.01)
        self.assertEqual(seq, 0)
        bc.notify({"seq": 7})
        self.assertEqual(bc.wait_after(0, timeout=0.01)[0], 7)

        try:
            raise ValueError("token=secret_value")
        except ValueError as exc:
            frames = server_helpers._extract_compact_exception_frames(exc)
        self.assertTrue(frames)
        self.assertTrue(all(" in " in f for f in frames))


class McpFsStandaloneTests(unittest.TestCase):
    def test_sensitive_and_jailed_paths(self) -> None:
        self.assertTrue(mcp_fs._is_sensitive_workspace_path(".env.local"))
        self.assertTrue(mcp_fs._is_sensitive_workspace_path("a/.git/config"))
        self.assertFalse(mcp_fs._is_sensitive_workspace_path("src/main.py"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.txt").write_text("hi", encoding="utf-8")
            rel, full = mcp_fs._resolve_jailed_relpath(root, "./ok.txt", require_exists=True)
            self.assertEqual(rel, "ok.txt")
            self.assertEqual(full, root / "ok.txt")
            for bad in ("../escape.txt", ".env", "NUL.txt", "a:b"):
                with self.subTest(bad=bad):
                    with self.assertRaises(StoreError):
                        mcp_fs._resolve_jailed_relpath(root, bad)

    def test_blob_sha1_and_worktree_fingerprint(self) -> None:
        self.assertEqual(mcp_fs._git_blob_sha1(b"test content\n"), "d670460b4b4aece5915caf5c68d12f560a9fe3e4")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            fp1 = mcp_fs._fingerprint_scoped_worktree(str(root), ["src/a.py"])
            self.assertEqual(len(fp1), 64)
            int(fp1, 16)
            fp1b = mcp_fs._fingerprint_scoped_worktree(str(root), ["src/a.py"])
            self.assertEqual(fp1, fp1b)
            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            fp2 = mcp_fs._fingerprint_scoped_worktree(str(root), ["src/a.py"])
            self.assertNotEqual(fp1, fp2)


class ServerStaticGzipRegressionTests(unittest.TestCase):
    def test_gzip_constants_values_and_reexports(self) -> None:
        expected = frozenset((".js", ".css", ".html", ".json", ".svg"))
        self.assertEqual(server_helpers._GZIP_COMPRESSIBLE_SUFFIXES, expected)
        self.assertEqual(server._GZIP_COMPRESSIBLE_SUFFIXES, expected)
        self.assertEqual(server_helpers._GZIP_CACHE_MAX_ITEMS, 32)
        self.assertEqual(server._GZIP_CACHE_MAX_ITEMS, 32)
        self.assertIs(server._SERVER_REPO_ROOT, server_helpers._SERVER_REPO_ROOT)

    def test_static_routes_and_gzip_end_to_end(self) -> None:
        static_dir = REPO_ROOT / "window" / "kimi_vendor"
        app = SimpleNamespace(
            port=0,
            static_dir=static_dir,
            _gzip_cache={},
            _etag_cache={},
            _gzip_cache_lock=threading.Lock(),
            diagnostics=server.DiagnosticsTracker(),
        )
        httpd = server.TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = httpd.server_address[1]
        app.port = port
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def fetch(path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", path, headers=headers or {})
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
            finally:
                conn.close()

        try:
            for path in ("/", "/workbench-catalog.js", "/workbench.js"):
                status, headers, body = fetch(path, {"Accept-Encoding": "gzip"})
                self.assertEqual(status, 200, path)
                self.assertTrue(headers.get("etag"), path)
                if headers.get("content-encoding") == "gzip":
                    body = gzip.decompress(body)
                self.assertTrue(body, path)

            status, headers, body = fetch("/workbench-catalog.js", {"Accept-Encoding": "gzip"})
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("content-encoding"), "gzip")
            self.assertIn(b"TeamUpWorkbenchCatalog", gzip.decompress(body))
            self.assertTrue(app._gzip_cache)
            self.assertTrue(app._etag_cache)

            etag = headers["etag"]
            status, _, body = fetch(
                "/workbench-catalog.js",
                {"Accept-Encoding": "gzip", "If-None-Match": etag},
            )
            self.assertEqual(status, 304)
            self.assertEqual(body, b"")
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


class RegistrationAndLineEndingTests(unittest.TestCase):
    def test_reloader_and_remote_access_registrations(self) -> None:
        for rel in (
            Path("src/teamupd/store_projects.py"),
            Path("src/teamupd/server_helpers.py"),
            Path("src/teamupd/mcp_fs.py"),
            Path("window/kimi_vendor/workbench-catalog.js"),
        ):
            self.assertIn(rel, reloader.REQUIRED_SNAPSHOT_FILES)
        for mod in (
            "teamupd.store_projects",
            "teamupd.server_helpers",
            "teamupd.mcp_fs",
        ):
            self.assertIn(mod, reloader._STAGING_IMPORT_MODULES)
        self.assertIn("/workbench-catalog.js", remote_access.PUBLIC_SHELL_PATHS)
        self.assertTrue(remote_access.is_public_shell_path("/workbench-catalog.js"))

    def test_all_touched_files_are_pure_lf(self) -> None:
        for rel in (
            "src/teamupd/store_projects.py",
            "src/teamupd/store.py",
            "src/teamupd/server_helpers.py",
            "src/teamupd/server.py",
            "src/teamupd/mcp_fs.py",
            "src/teamupd/mcp_bridge.py",
            "src/teamupd/reloader.py",
            "src/teamupd/remote_access.py",
            "tests/test_v088_backend_modularization.py",
        ):
            with self.subTest(rel=rel):
                raw = (REPO_ROOT / rel).read_bytes()
                self.assertNotIn(b"\r", raw)
                self.assertTrue(raw.endswith(b"\n"))


if __name__ == "__main__":
    unittest.main()
