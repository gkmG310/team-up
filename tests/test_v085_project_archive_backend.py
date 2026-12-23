from __future__ import annotations

import http.client
import json
from pathlib import Path
import sqlite3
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
from teamupd.store import StoreError, TeamUpStore, utcnow


class _FakeQuotaBridge:
    def role_quota_score(self, role: str) -> float:
        return 80.0

    def get_quota_pools(self, force_refresh: bool = False, roles=None) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}

    def get_cached_quota_pools(self) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}


def _insert_run(db_path: Path, project_id: str, task_ref: str, status: str, deleted: int = 0) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        now = utcnow()
        conn.execute(
            "INSERT INTO runs(run_id, task_ref, project_id, title, status, deleted, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (f"run-{task_ref}", task_ref, project_id, f"run {task_ref}", status, deleted, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _project_events(db_path: Path, project_id: str, kind: str = "workbench_sync") -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT text FROM events WHERE project_id = ? AND kind = ? ORDER BY seq",
            (project_id, kind),
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


class ProjectArchiveStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "teamup.sqlite3"
        self.store = TeamUpStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create(self, name: str = "Proj") -> dict:
        return self.store.create_project(name=name, workspace_path=str(self.root / name))

    def test_legacy_db_migration_deleted_does_not_resurrect(self) -> None:
        self.store = None
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("DROP TABLE projects")
            conn.execute(
                "CREATE TABLE projects ("
                "project_id TEXT PRIMARY KEY, name TEXT NOT NULL, workspace_path TEXT NOT NULL, "
                "repo_branch TEXT NOT NULL DEFAULT 'main', readonly_mounts_json TEXT NOT NULL DEFAULT '[]', "
                "archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            now = utcnow()
            conn.execute(
                "INSERT INTO projects(project_id, name, workspace_path, archived, created_at, updated_at) "
                "VALUES ('proj-legacy-active', 'Active', '/tmp/a', 0, ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO projects(project_id, name, workspace_path, archived, created_at, updated_at) "
                "VALUES ('proj-legacy-deleted', 'OldDeleted', '/tmp/b', 1, ?, ?)",
                (now, now),
            )
            conn.commit()
        finally:
            conn.close()

        self.store = TeamUpStore(self.db_path)
        active = self.store.get_project("proj-legacy-active")
        old_deleted = self.store.get_project("proj-legacy-deleted")
        self.assertIsNotNone(active)
        self.assertFalse(active["deleted"])
        self.assertFalse(active["archived"])
        self.assertIsNotNone(old_deleted)
        self.assertTrue(old_deleted["deleted"])
        self.assertTrue(old_deleted["archived"])

        default_ids = {p["project_id"] for p in self.store.list_projects()}
        self.assertIn("proj-legacy-active", default_ids)
        self.assertNotIn("proj-legacy-deleted", default_ids)
        inc_ids = {p["project_id"] for p in self.store.list_projects(include_archived=True)}
        self.assertIn("proj-legacy-active", inc_ids)
        self.assertNotIn("proj-legacy-deleted", inc_ids)

        reopened = TeamUpStore(self.db_path)
        self.assertTrue(reopened.get_project("proj-legacy-deleted")["deleted"])

    def test_archive_unarchive_delete_lifecycle_and_events(self) -> None:
        proj = self._create("Lifecycle")
        pid = proj["project_id"]
        self.assertFalse(proj["deleted"])
        self.assertFalse(proj["archived"])
        self.assertIn(pid, {p["project_id"] for p in self.store.list_projects()})

        archived = self.store.archive_project(pid)
        self.assertTrue(archived["archived"])
        self.assertFalse(archived["deleted"])
        self.assertNotIn(pid, {p["project_id"] for p in self.store.list_projects()})
        self.assertIn(pid, {p["project_id"] for p in self.store.list_projects(include_archived=True)})

        restored = self.store.unarchive_project(pid)
        self.assertFalse(restored["archived"])
        self.assertFalse(restored["deleted"])
        self.assertIn(pid, {p["project_id"] for p in self.store.list_projects()})

        events = _project_events(self.db_path, pid)
        self.assertIn("已归档项目文件夹", events)
        self.assertIn("已恢复项目文件夹", events)

        self.store.archive_project(pid)
        deleted = self.store.delete_project(pid)
        self.assertTrue(deleted["deleted"])
        self.assertTrue(deleted["archived"])
        self.assertNotIn(pid, {p["project_id"] for p in self.store.list_projects()})
        self.assertNotIn(pid, {p["project_id"] for p in self.store.list_projects(include_archived=True)})

        active_proj = self._create("DirectDelete")
        dp = active_proj["project_id"]
        direct_deleted = self.store.delete_project(dp)
        self.assertTrue(direct_deleted["deleted"])
        self.assertTrue(direct_deleted["archived"])
        self.assertNotIn(dp, {p["project_id"] for p in self.store.list_projects(include_archived=True)})

    def test_archive_and_delete_blocked_by_active_tasks(self) -> None:
        proj = self._create("Busy")
        pid = proj["project_id"]
        for idx, status in enumerate(("running", "pending_approval")):
            task_ref = f"TASK-ACTIVE-{idx}"
            _insert_run(self.db_path, pid, task_ref, status)
            with self.assertRaises(StoreError) as ctx:
                self.store.archive_project(pid)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "project_has_active_tasks")
            self.assertEqual(ctx.exception.message, f"项目仍有进行中任务，暂不可归档: {task_ref}")
            with self.assertRaises(StoreError) as del_ctx:
                self.store.delete_project(pid)
            self.assertEqual(del_ctx.exception.status, 409)
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute("DELETE FROM runs WHERE task_ref = ?", (task_ref,))
                conn.commit()
            finally:
                conn.close()

        _insert_run(self.db_path, pid, "TASK-DONE", "accepted")
        _insert_run(self.db_path, pid, "TASK-CANCELLED", "cancelled")
        _insert_run(self.db_path, pid, "TASK-FAILED", "failed")
        _insert_run(self.db_path, pid, "TASK-DELRUN", "running", deleted=1)
        self.assertTrue(self.store.archive_project(pid)["archived"])

    def test_deleted_project_cannot_be_archived_or_unarchived(self) -> None:
        proj = self._create("Gone")
        pid = proj["project_id"]
        self.store.delete_project(pid)
        for fn in (self.store.archive_project, self.store.unarchive_project):
            with self.assertRaises(StoreError) as ctx:
                fn(pid)
            self.assertEqual(ctx.exception.status, 404)
            self.assertEqual(ctx.exception.code, "project_not_found")
            with self.assertRaises(StoreError) as missing_ctx:
                fn("proj-does-not-exist")
            self.assertEqual(missing_ctx.exception.status, 404)
            self.assertEqual(missing_ctx.exception.code, "project_not_found")


class ProjectArchiveHttpTests(unittest.TestCase):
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
            cli_token="a" * 64,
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
        self.thread.join(timeout=3.0)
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

    def test_http_archive_unarchive_and_list_end_to_end(self) -> None:
        st, created = self._req("POST", "/api/projects", {
            "name": "HttpProj",
            "workspace_path": str(self.root / "http_ws"),
        })
        self.assertEqual(st, 201, created)
        pid = created["project"]["project_id"]
        self.assertFalse(created["project"]["deleted"])

        st, res = self._req("POST", "/api/projects/archive", {"project_id": pid})
        self.assertEqual(st, 200, res)
        self.assertTrue(res["ok"])
        self.assertTrue(res["project"]["archived"])
        self.assertFalse(res["project"]["deleted"])

        _, listed = self._req("GET", "/api/projects")
        self.assertNotIn(pid, {p["project_id"] for p in listed["projects"]})
        _, listed_inc = self._req("GET", "/api/projects?include_archived=1")
        self.assertIn(pid, {p["project_id"] for p in listed_inc["projects"]})

        st, res = self._req("POST", "/api/projects/unarchive", {"project_id": pid})
        self.assertEqual(st, 200, res)
        self.assertTrue(res["ok"])
        self.assertFalse(res["project"]["archived"])
        _, listed = self._req("GET", "/api/projects")
        self.assertIn(pid, {p["project_id"] for p in listed["projects"]})

        _insert_run(self.data_root / "teamup.sqlite3", pid, "TASK-HTTP-RUN", "running")
        st, res = self._req("POST", "/api/projects/archive", {"project_id": pid})
        self.assertEqual(st, 409, res)
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "project_has_active_tasks")

        conn = sqlite3.connect(str(self.data_root / "teamup.sqlite3"))
        try:
            conn.execute("DELETE FROM runs WHERE task_ref = 'TASK-HTTP-RUN'")
            conn.commit()
        finally:
            conn.close()

        st, res = self._req("POST", "/api/projects/archive", {"project_id": pid})
        self.assertEqual(st, 200, res)
        st, res = self._req("POST", "/api/projects/delete", {"project_id": pid})
        self.assertEqual(st, 200, res)
        self.assertTrue(res["project"]["deleted"])
        self.assertTrue(res["project"]["archived"])
        _, listed_inc = self._req("GET", "/api/projects?include_archived=1")
        self.assertNotIn(pid, {p["project_id"] for p in listed_inc["projects"]})

        st, res = self._req("POST", "/api/projects/unarchive", {"project_id": pid})
        self.assertEqual(st, 404, res)
        self.assertEqual(res["code"], "project_not_found")
        st, res = self._req("POST", "/api/projects/archive", {"project_id": pid})
        self.assertEqual(st, 404, res)
        self.assertEqual(res["code"], "project_not_found")
        st, res = self._req("POST", "/api/projects/archive", {"project_id": "nonexistent"})
        self.assertEqual(st, 404, res)


class ProjectArchiveFixP1P2StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "teamup.sqlite3"
        self.store = TeamUpStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create(self, name: str = "Proj") -> dict:
        return self.store.create_project(name=name, workspace_path=str(self.root / name))

    def test_default_project_protected(self) -> None:
        with self.assertRaises(StoreError) as ctx:
            self.store.archive_project("proj-default")
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.message), (409, "cannot_archive_default_project", "默认项目不可归档"))
        with self.assertRaises(StoreError) as ctx:
            self.store.delete_project("proj-default")
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.message), (409, "cannot_delete_default_project", "默认项目不可删除"))
        default = self.store.get_project("proj-default")
        self.assertFalse(default["archived"])
        self.assertFalse(default["deleted"])

    def test_ready_to_accept_blocks_archive_and_delete(self) -> None:
        proj = self._create("ReadyAccept")
        pid = proj["project_id"]
        _insert_run(self.db_path, pid, "TASK-RTA", "ready_to_accept")
        for fn in (self.store.archive_project, self.store.delete_project):
            with self.assertRaises(StoreError) as ctx:
                fn(pid)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "project_has_active_tasks")
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("DELETE FROM runs WHERE task_ref = 'TASK-RTA'")
            conn.commit()
        finally:
            conn.close()
        _insert_run(self.db_path, pid, "TASK-RTA-DEL", "ready_to_accept", deleted=1)
        self.assertTrue(self.store.archive_project(pid)["archived"])
        self.store.unarchive_project(pid)
        self.assertTrue(self.store.delete_project(pid)["deleted"])

    def test_archive_unarchive_idempotent_no_duplicate_events(self) -> None:
        proj = self._create("Idem")
        pid = proj["project_id"]
        before_unarchive = _project_events(self.db_path, pid)
        un1 = self.store.unarchive_project(pid)
        un2 = self.store.unarchive_project(pid)
        self.assertEqual(un1["updated_at"], un2["updated_at"])
        self.assertEqual(_project_events(self.db_path, pid), before_unarchive)

        arc1 = self.store.archive_project(pid)
        ev_after_arc = _project_events(self.db_path, pid)
        self.assertEqual(ev_after_arc.count("已归档项目文件夹"), 1)
        arc2 = self.store.archive_project(pid)
        self.assertEqual(arc1["updated_at"], arc2["updated_at"])
        self.assertEqual(_project_events(self.db_path, pid), ev_after_arc)

        self.store.unarchive_project(pid)
        ev_after_un = _project_events(self.db_path, pid)
        self.assertEqual(ev_after_un.count("已恢复项目文件夹"), 1)

    def test_import_legacy_workbench_deleted_column_and_fallback(self) -> None:
        legacy_a = self.root / "legacy_a.sqlite3"
        conn = sqlite3.connect(str(legacy_a))
        try:
            conn.execute(
                "CREATE TABLE projects (project_id TEXT PRIMARY KEY, name TEXT, workspace_path TEXT, "
                "repo_branch TEXT, archived INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0, "
                "created_at TEXT, updated_at TEXT)"
            )
            now = utcnow()
            rows = [
                ("proj-src-deleted", "SrcDeleted", "/tmp/a", "main", 0, 1, now, now),
                ("proj-src-archived", "SrcArchived", "/tmp/b", "main", 1, 0, now, now),
                ("proj-src-active", "SrcActive", "/tmp/c", "main", 0, 0, now, now),
            ]
            conn.executemany("INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()

        counts = self.store.import_legacy_workbench(legacy_a)
        self.assertEqual(counts["projects"], 3)
        p_del = self.store.get_project("proj-src-deleted")
        self.assertTrue(p_del["deleted"])
        self.assertFalse(p_del["archived"])
        self.assertNotIn("proj-src-deleted", {p["project_id"] for p in self.store.list_projects(include_archived=True)})
        p_arch = self.store.get_project("proj-src-archived")
        self.assertTrue(p_arch["archived"])
        self.assertFalse(p_arch["deleted"])
        p_act = self.store.get_project("proj-src-active")
        self.assertFalse(p_act["deleted"])
        self.assertFalse(p_act["archived"])
        # Re-import is idempotent and keeps deleted flags
        self.store.import_legacy_workbench(legacy_a)
        self.assertTrue(self.store.get_project("proj-src-deleted")["deleted"])

        legacy_b = self.root / "legacy_b.sqlite3"
        conn = sqlite3.connect(str(legacy_b))
        try:
            conn.execute(
                "CREATE TABLE projects (project_id TEXT PRIMARY KEY, name TEXT, workspace_path TEXT, "
                "repo_branch TEXT, archived INTEGER NOT NULL DEFAULT 0, created_at TEXT, updated_at TEXT)"
            )
            now = utcnow()
            conn.executemany(
                "INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("proj-old-arch", "OldArch", "/tmp/d", "main", 1, now, now),
                    ("proj-old-act", "OldAct", "/tmp/e", "main", 0, now, now),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        self.store.import_legacy_workbench(legacy_b)
        old_arch = self.store.get_project("proj-old-arch")
        self.assertTrue(old_arch["archived"])
        self.assertTrue(old_arch["deleted"])
        self.assertNotIn("proj-old-arch", {p["project_id"] for p in self.store.list_projects(include_archived=True)})
        self.assertFalse(self.store.get_project("proj-old-act")["deleted"])

    def test_deleted_and_archived_store_write_and_run_guards(self) -> None:
        proj = self._create("Guarded")
        pid = proj["project_id"]
        self.store.archive_project(pid)
        self.store.rename_project(pid, "NewName")
        self.store.set_project_readonly_mounts(pid, [])
        with self.assertRaises(StoreError) as ctx:
            self.store.create_run(project_id=pid, title="T", cards=[{"cardId": "c1", "title": "C1", "paths": ["a.py"]}])
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.message), (409, "project_archived", "项目已归档，请先在「任务管理」中恢复后再操作"))

        self.store.unarchive_project(pid)
        _insert_run(self.db_path, pid, "TASK-MOVE-1", "cancelled")
        self.store.archive_project(pid)
        with self.assertRaises(StoreError) as ctx:
            self.store.update_run_meta("TASK-MOVE-1", action="move", target_project_id=pid)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "project_archived"))

        self.store.unarchive_project(pid)
        self.store.delete_project(pid)
        for fn in (
            lambda: self.store.rename_project(pid, "NewName"),
            lambda: self.store.set_project_readonly_mounts(pid, []),
        ):
            with self.assertRaises(StoreError) as ctx:
                fn()
            self.assertEqual((ctx.exception.status, ctx.exception.code), (404, "project_not_found"))
        with self.assertRaises(StoreError) as ctx:
            self.store.create_run(project_id=pid, title="T", cards=[{"cardId": "c1", "title": "C1", "paths": ["a.py"]}])
        self.assertEqual((ctx.exception.status, ctx.exception.code), (404, "project_not_found"))
        with self.assertRaises(StoreError) as ctx:
            self.store.update_run_meta("TASK-MOVE-1", action="move", target_project_id=pid)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (404, "project_not_found"))


class ProjectArchiveFixP1P2HttpTests(ProjectArchiveHttpTests):
    def test_http_default_project_and_invalid_project_id(self) -> None:
        for path, code in (
            ("/api/projects/archive", "cannot_archive_default_project"),
            ("/api/projects/delete", "cannot_delete_default_project"),
        ):
            st, res = self._req("POST", path, {"project_id": "proj-default"})
            self.assertEqual((st, res.get("code")), (409, code))

        for path in ("/api/projects/archive", "/api/projects/unarchive", "/api/projects/delete"):
            for bad in (None, "", "   ", 123, 0, True, [], {}, ["proj-default"]):
                body = {} if bad is None else {"project_id": bad}
                st, res = self._req("POST", path, body)
                self.assertEqual((st, res.get("code")), (400, "invalid_project_id"), (path, bad, res))
            st, res = self._req("POST", path, {"project_id": 123})
            self.assertEqual((st, res.get("code")), (400, "invalid_project_id"))

    def test_http_include_archived_case_insensitive(self) -> None:
        _, created = self._req("POST", "/api/projects", {"name": "IncCase", "workspace_path": str(self.root / "inc_case")})
        pid = created["project"]["project_id"]
        self.assertEqual(self._req("POST", "/api/projects/archive", {"project_id": pid})[0], 200)
        for q in ("1", "true", "True", "TRUE", "%20TRUE%20", "yes", "YeS"):
            _, listed = self._req("GET", f"/api/projects?include_archived={q}")
            self.assertIn(pid, {p["project_id"] for p in listed["projects"]}, q)
        for q in ("0", "false", "False", "no", "off"):
            _, listed = self._req("GET", f"/api/projects?include_archived={q}")
            self.assertNotIn(pid, {p["project_id"] for p in listed["projects"]}, q)

    def test_http_entry_guards_on_deleted_and_archived_projects(self) -> None:
        def make_proj(name: str) -> str:
            _, created = self._req("POST", "/api/projects", {"name": name, "workspace_path": str(self.root / name)})
            return created["project"]["project_id"]

        def check_guards(pid: str, expected_status: int, expected_code: str) -> None:
            if expected_status == 404:
                st, res = self._req("GET", f"/api/projects/readonly-mounts?project_id={pid}")
                self.assertEqual((st, res.get("code")), (404, "project_not_found"), (pid, st, res))
                st, res = self._req("POST", "/api/projects/rename", {"project_id": pid, "name": "Renamed"})
                self.assertEqual((st, res.get("code")), (404, "project_not_found"))
                st, res = self._req("POST", "/api/projects/readonly-mounts", {"project_id": pid, "readonlyMounts": []})
                self.assertEqual((st, res.get("code")), (404, "project_not_found"))

            st, res = self._req("POST", "/api/lead/discuss", {"projectId": pid, "prompt": "hello"})
            self.assertEqual((st, res.get("code")), (expected_status, expected_code), ("discuss", pid, st, res))
            st, res = self._req("POST", "/api/lead/blueprint", {"projectId": pid, "prompt": "build something"})
            self.assertEqual((st, res.get("code")), (expected_status, expected_code), ("blueprint", pid, st, res))
            st, res = self._req("POST", "/api/drafts/propose", {"projectId": pid, "title": "t", "scope": "s", "cards": [{"cardId": "c1", "paths": ["a.py"]}]})
            self.assertEqual((st, res.get("code")), (expected_status, expected_code), ("propose", pid, st, res))
            st, res = self._req("POST", "/api/cli/dispatch", {"projectId": pid, "dryRun": True, "title": "t", "cards": [{"cardId": "c1", "paths": ["a.py"]}]}, cli=True)
            self.assertEqual((st, res.get("code")), (expected_status, expected_code), ("dispatch dryRun", pid, st, res))

        archived_pid = make_proj("HttpArchived")
        self.assertEqual(self._req("POST", "/api/projects/archive", {"project_id": archived_pid})[0], 200)
        check_guards(archived_pid, 409, "project_archived")
        # Archived project remains readable for readonly-mounts metadata
        st, res = self._req("GET", f"/api/projects/readonly-mounts?project_id={archived_pid}")
        self.assertEqual(st, 200)

        deleted_pid = make_proj("HttpDeleted")
        self.assertEqual(self._req("POST", "/api/projects/delete", {"project_id": deleted_pid})[0], 200)
        check_guards(deleted_pid, 404, "project_not_found")


if __name__ == "__main__":
    unittest.main()
