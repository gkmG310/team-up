from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore


class _FakeQuotaBridge:
    def role_quota_score(self, role: str) -> float:
        return 80.0

    def get_quota_pools(self, force_refresh: bool = False, roles=None) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}

    def get_cached_quota_pools(self) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}


class StatusGeminiWebAndMountHintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_root = self.root / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = LocalWorktreeRuntime()
        self.scheduler = DispatchScheduler(self.store, self.runtime, self.data_root, clis={})
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=_FakeQuotaBridge(),
            static_dir=REPO_ROOT / "window" / "kimi_vendor",
            port=0,
            cli_token="b" * 64,
            data_root=self.data_root,
            enable_local_lead_cli=False,
            sandbox_mode=False,
        )
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5.0)
        self.scheduler.stop()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, *, cli: bool = False) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            raw = None
            hdrs = {"Host": f"127.0.0.1:{self.port}"}
            if cli:
                hdrs["X-TeamUp-CLI-Token"] = self.app.cli_token
            else:
                hdrs["Origin"] = f"http://127.0.0.1:{self.port}"
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8")
            return resp.status, json.loads(data) if data else {}
        finally:
            conn.close()

    def _assert_geminiweb_entry(self, entry: dict, *, mcp_connected: bool) -> None:
        self.assertIsInstance(entry, dict)
        self.assertEqual(entry.get("status"), "ready")
        self.assertEqual(entry.get("label"), "Gemini Web")
        self.assertIs(entry.get("builtin"), True)
        self.assertEqual(entry.get("reason"), "远程 MCP 协作端")
        self.assertEqual(entry.get("suggestedAction"), "none")
        mcp = entry.get("mcp")
        self.assertIsInstance(mcp, dict)
        for key in (
            "mcpConnected",
            "activeWatchers",
            "activeLeases",
            "activeProjects",
            "maxConcurrency",
            "perProjectConcurrency",
            "maxActiveProjects",
            "lastSeenAt",
        ):
            self.assertIn(key, mcp)
        self.assertIs(mcp["mcpConnected"], mcp_connected)

    def test_status_card_geminiweb_mcp_and_cli_dict(self) -> None:
        initial = self.app.mcp_leases.role_status("geminiweb")
        self.assertFalse(initial["mcpConnected"])

        card_cli = self.app.build_status_card(for_cli=True)
        gw_cli = card_cli["cliHealth"]["roles"]["geminiweb"]
        self._assert_geminiweb_entry(gw_cli, mcp_connected=False)
        self._assert_geminiweb_entry(card_cli["hosts"]["geminiweb"], mcp_connected=False)
        # Non-CLI card keeps legacy cliHealth role set while hosts carries geminiweb.
        card_web = self.app.build_status_card(for_cli=False)
        self.assertNotIn("geminiweb", card_web["cliHealth"]["roles"])
        self._assert_geminiweb_entry(card_web["hosts"]["geminiweb"], mcp_connected=False)

        # Simulate real MCP watcher activity and confirm status reflects it.
        self.app.mcp_leases._watchers["geminiweb"] = 1
        try:
            st, res = self._req("GET", "/api/ops/status", cli=True)
            self.assertEqual(st, 200, res)
            self.assertTrue(res["ok"])
            self._assert_geminiweb_entry(res["cli"]["geminiweb"], mcp_connected=True)
            card = res["statusCard"]
            self._assert_geminiweb_entry(card["cliHealth"]["roles"]["geminiweb"], mcp_connected=True)
            # Mirror scripts/teamup_cli.py status "cli" assembly.
            cli_out = {
                **((card.get("cliHealth") or {}).get("roles") or {}),
                "kimiwork": (card.get("hosts") or {}).get("kimiwork"),
            }
            self.assertIn("geminiweb", cli_out)
            self._assert_geminiweb_entry(cli_out["geminiweb"], mcp_connected=True)
        finally:
            self.app.mcp_leases._watchers["geminiweb"] = 0

    def test_projects_create_suggests_node_modules_mounts_non_destructive(self) -> None:
        ws = self.root / "ws_suggest"
        (ws / "node_modules").mkdir(parents=True)
        (ws / "frontend-v060" / "node_modules").mkdir(parents=True)
        (ws / "backend" / "node_modules").mkdir(parents=True)
        # Nested 2 levels deep must NOT be scanned.
        (ws / "packages" / "deep" / "node_modules").mkdir(parents=True)
        # Regular file named node_modules must NOT be suggested.
        (ws / "file_sub").mkdir()
        (ws / "file_sub" / "node_modules").write_text("not a dir", encoding="utf-8")

        st, res = self._req("POST", "/api/projects", {"name": "WsSuggest", "workspace_path": str(ws)})
        self.assertEqual(st, 201, res)
        suggested = res.get("suggestedReadonlyMounts")
        self.assertIsInstance(suggested, list)
        self.assertEqual(suggested[0], "node_modules")
        self.assertIn("frontend-v060/node_modules", suggested)
        self.assertIn("backend/node_modules", suggested)
        self.assertNotIn("packages/deep/node_modules", suggested)
        self.assertNotIn("file_sub/node_modules", suggested)
        self.assertLessEqual(len(suggested), 4)
        self.assertIn("projects mounts set", res.get("mountHint", ""))
        self.assertEqual(res["project"]["readonlyMounts"], [])
        saved = self.store.get_project(res["project"]["project_id"])
        self.assertEqual(saved["readonlyMounts"], [])

    def test_projects_create_skips_symlinks_and_caps_at_four(self) -> None:
        ws = self.root / "ws_links"
        ws.mkdir(parents=True)
        external = self.root / "external_nm"
        (external / "node_modules").mkdir(parents=True)
        for name in ("b1", "b2", "b3", "b4", "b5"):
            (ws / name / "node_modules").mkdir(parents=True)
        link_dir = ws / "a_linked_sub"
        link_nm = ws / "z_link_nm"
        symlinks_ok = True
        try:
            link_dir.symlink_to(external, target_is_directory=True)
            link_nm.symlink_to(external / "node_modules", target_is_directory=True)
        except OSError:
            symlinks_ok = False

        st, res = self._req("POST", "/api/projects", {"name": "WsLinks", "workspace_path": str(ws)})
        self.assertEqual(st, 201, res)
        suggested = res["suggestedReadonlyMounts"]
        self.assertEqual(len(suggested), 4)
        self.assertNotIn("node_modules", suggested)
        if symlinks_ok:
            self.assertNotIn("a_linked_sub/node_modules", suggested)
            self.assertTrue(all(not s.startswith("z_link_nm") for s in suggested))

    def test_projects_create_explicit_mounts_or_no_nm_omits_hint(self) -> None:
        ws = self.root / "ws_explicit"
        (ws / "sub" / "node_modules").mkdir(parents=True)
        st, res = self._req("POST", "/api/projects", {
            "name": "WsExplicit",
            "workspace_path": str(ws),
            "readonlyMounts": [{"target": "sub/node_modules", "source": "sub/node_modules"}],
        })
        self.assertEqual(st, 201, res)
        self.assertNotIn("suggestedReadonlyMounts", res)
        self.assertNotIn("mountHint", res)
        self.assertEqual(
            res["project"]["readonlyMounts"],
            [{"target": "sub/node_modules", "source": "sub/node_modules"}],
        )

        ws_clean = self.root / "ws_clean"
        ws_clean.mkdir()
        st, res = self._req("POST", "/api/projects", {"name": "WsClean", "workspace_path": str(ws_clean)})
        self.assertEqual(st, 201, res)
        self.assertNotIn("suggestedReadonlyMounts", res)
        self.assertNotIn("mountHint", res)

        # Non-existent workspace directory must not break project creation.
        ws_missing = self.root / "ws_missing"
        st, res = self._req("POST", "/api/projects", {"name": "WsMissing", "workspace_path": str(ws_missing)})
        self.assertEqual(st, 201, res)
        self.assertNotIn("suggestedReadonlyMounts", res)


if __name__ == "__main__":
    unittest.main()
