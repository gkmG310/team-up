from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from trisession import project_store


class ProjectStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "projects.db"
        self.conn = sqlite3.connect(self.db_path)
        project_store.ensure_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_rename_preserves_archive_and_rejects_deleted_or_other_project(self) -> None:
        pid = project_store.DEFAULT_PROJECT_ID
        project_store.create_project(self.conn, "Other", "D:/Other", project_id="proj-other")
        project_store.set_task_archived(self.conn, "task-fixture", True, project_id=pid, title="Old")
        self.assertEqual(project_store.rename_workbench_task(self.conn, "task-fixture", pid, "  New  ")["display_title"], "New")
        with self.assertRaisesRegex(ValueError, "project_id_mismatch"):
            project_store.rename_workbench_task(self.conn, "task-fixture", "proj-other", "Wrong")
        unarchived = project_store.set_task_archived(self.conn, "task-fixture", False, project_id=pid, title="Old")
        self.assertEqual((unarchived["title"], unarchived["display_title"]), ("Old", "New"))
        moved = project_store.move_task_to_project(self.conn, "task-fixture", "proj-other", title="Old")
        self.assertEqual((moved["title"], moved["display_title"]), ("Old", "New"))
        project_store.delete_workbench_task(self.conn, "task-fixture", project_id="proj-other")
        with self.assertRaisesRegex(ValueError, "task_deleted"):
            project_store.rename_workbench_task(self.conn, "task-fixture", "proj-other", "No")

    def test_default_project_seeded_and_read_queries_do_not_commit(self) -> None:
        default = project_store.get_project(self.conn, project_store.DEFAULT_PROJECT_ID)
        self.assertIsNotNone(default)
        assert default is not None
        self.assertEqual(default["name"], project_store.DEFAULT_PROJECT_NAME)

        self.conn.execute("BEGIN")
        self.conn.execute(
            "INSERT INTO projects (project_id, name, workspace_path, repo_branch, archived, created_at) "
            "VALUES ('proj-tx', 'TxProj', 'D:/tx', '', 0, '2026-11-30T00:00:00+00:00')"
        )
        self.assertTrue(self.conn.in_transaction)
        self.assertIsNotNone(project_store.get_project(self.conn, "proj-tx"))
        self.assertTrue(any(p["project_id"] == "proj-tx" for p in project_store.list_projects(self.conn)))
        self.assertEqual(project_store.list_messages(self.conn, "proj-tx"), [])
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertIsNone(project_store.get_project(self.conn, "proj-tx"))

    def test_cross_project_isolation_and_rebind_history_guard(self) -> None:
        project_store.create_project(self.conn, "Alpha", "D:/Work/alpha", project_id="proj-a")
        project_store.create_project(self.conn, "Beta", "D:/Work/beta", project_id="proj-b")

        project_store.assign_task_project(self.conn, "T-001", "proj-a")
        m1 = project_store.append_message(
            self.conn,
            "proj-a",
            "T-001",
            "coordinator",
            "dispatch",
            title="Start",
            body="hello",
            meta={"step": 1},
        )
        self.assertEqual(m1["project_id"], "proj-a")

        with self.assertRaisesRegex(ValueError, "task_project_mismatch"):
            project_store.append_message(
                self.conn,
                "proj-b",
                "T-001",
                "worker",
                "status",
                body="spoof",
            )

        with self.assertRaisesRegex(ValueError, "task_has_history_cannot_rebind"):
            project_store.assign_task_project(self.conn, "T-001", "proj-b")

        self.assertEqual(len(project_store.list_messages(self.conn, "proj-a")), 1)
        self.assertEqual(project_store.list_messages(self.conn, "proj-b"), [])

        # Unused task without message history can still be rebound cleanly.
        project_store.assign_task_project(self.conn, "T-002", "proj-a")
        rebound = project_store.assign_task_project(self.conn, "T-002", "proj-b")
        self.assertEqual(rebound["project_id"], "proj-b")

    def test_list_messages_ignores_stale_cross_project_rows(self) -> None:
        project_store.create_project(self.conn, "Alpha", "D:/Work/alpha", project_id="proj-a")
        project_store.create_project(self.conn, "Beta", "D:/Work/beta", project_id="proj-b")
        project_store.assign_task_project(self.conn, "T-001", "proj-a")
        self.conn.execute(
            """
            INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at)
            VALUES ('proj-b', 'T-001', 'attacker', 'leak', 't', 'b', '{}', '2026-11-30T00:00:00+00:00')
            """
        )
        self.conn.commit()
        self.assertEqual(project_store.list_messages(self.conn, "proj-b"), [])

    def test_windows_and_invalid_workspace_paths_rejected(self) -> None:
        bad_paths = [
            "",
            "relative/path",
            "C:relative\\path",
            r"\\server\share\repo",
            r"\\?\D:\repo",
            "D:\\repo\\..",
            "D:\\repo \\sub",
            "D:\\repo.\\sub",
            "D:\\Work\\CON",
            "D:\\Work\\nul.txt",
            "D:\\Work\\bad*name",
            "D:\\Work\\bad:seg",
            " D:\\Work\\leadspace",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    project_store.create_project(self.conn, "Bad", bad)

        ok = project_store.create_project(self.conn, "Win", r"D:\Documents\Work-Dir\repo_1")
        self.assertEqual(ok["workspace_path"], r"D:\Documents\Work-Dir\repo_1")

    def test_concurrent_create_same_project_id_is_idempotent(self) -> None:
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(2)

        def worker() -> None:
            conn = sqlite3.connect(self.db_path, timeout=5.0)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            try:
                barrier.wait()
                res = project_store.create_project(
                    conn,
                    "Concurrent",
                    "D:/Work/concurrent",
                    project_id="proj-same",
                    repo_branch="main",
                )
                results.append(res)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                conn.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["project_id"], "proj-same")
        self.assertEqual(results[1]["project_id"], "proj-same")

        with self.assertRaisesRegex(ValueError, "project_id_conflict"):
            project_store.create_project(
                self.conn,
                "Other",
                "D:/Work/other",
                project_id="proj-same",
            )

    def test_ensure_schema_migrates_legacy_tasks_and_blocks_cross_project_claim(self) -> None:
        legacy_db = Path(self._tmp.name) / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        try:
            conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, title TEXT)")
            conn.execute("INSERT INTO tasks (task_id, title) VALUES ('T-LEGACY-1', 'old task')")
            conn.commit()

            project_store.ensure_schema(conn)
            project_store.create_project(conn, "Beta", "D:/Work/beta", project_id="proj-b")

            with self.assertRaisesRegex(ValueError, "task_project_mismatch"):
                project_store.append_message(
                    conn,
                    "proj-b",
                    "T-LEGACY-1",
                    "worker",
                    "status",
                    body="hijack",
                )

            ok = project_store.append_message(
                conn,
                project_store.DEFAULT_PROJECT_ID,
                "T-LEGACY-1",
                "coordinator",
                "dispatch",
                body="legacy default ok",
            )
            self.assertEqual(ok["project_id"], project_store.DEFAULT_PROJECT_ID)

            conn.execute("INSERT INTO tasks (task_id, title) VALUES ('T-LEGACY-2', 'late unowned')")
            conn.commit()
            with self.assertRaisesRegex(ValueError, "task_project_mismatch"):
                project_store.append_message(
                    conn,
                    "proj-b",
                    "T-LEGACY-2",
                    "worker",
                    "status",
                    body="hijack after schema",
                )
        finally:
            conn.close()

    def test_migrate_unassigned_tasks_migrates_legacy_messages_and_preserves_bound_projects(self) -> None:
        legacy_db = Path(self._tmp.name) / "legacy_msgs.db"
        conn = sqlite3.connect(legacy_db)
        try:
            project_store.ensure_schema(conn)
            project_store.create_project(conn, "Older", "D:/Work/older", project_id="proj-old")
            project_store.assign_task_project(conn, "T-BOUND", "proj-old")
            project_store.append_message(
                conn,
                "proj-old",
                "T-BOUND",
                "coordinator",
                "dispatch",
                title="Bound",
                body="bound message",
            )

            conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, title TEXT)")
            conn.execute("INSERT INTO tasks (task_id, title) VALUES ('T-LEGACY', 'legacy task')")
            conn.commit()
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute(
                """
                INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at)
                VALUES ('legacy-unmigrated', 'T-LEGACY', 'worker', 'note', 'Old', 'historical legacy body', '{}', '2026-11-29T00:00:00+00:00')
                """
            )
            conn.execute(
                """
                INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at)
                VALUES ('proj-old', 'T-MSG-ONLY', 'worker', 'note', 'Orphan', 'orphan message body', '{}', '2026-11-29T00:01:00+00:00')
                """
            )
            conn.execute(
                """
                INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at)
                VALUES ('legacy-unmigrated', 'T-BOUND', 'attacker', 'note', 'Stale', 'must stay untouched', '{}', '2026-11-29T00:02:00+00:00')
                """
            )
            conn.commit()
            conn.execute("PRAGMA foreign_keys = ON")

            project_store.ensure_schema(conn)

            default_msgs = project_store.list_messages(conn, project_store.DEFAULT_PROJECT_ID)
            self.assertEqual(
                [(m["task_id"], m["project_id"], m["body"]) for m in default_msgs],
                [
                    ("T-LEGACY", project_store.DEFAULT_PROJECT_ID, "historical legacy body"),
                    ("T-MSG-ONLY", project_store.DEFAULT_PROJECT_ID, "orphan message body"),
                ],
            )

            old_msgs = project_store.list_messages(conn, "proj-old")
            self.assertEqual(
                [(m["task_id"], m["project_id"], m["body"]) for m in old_msgs],
                [("T-BOUND", "proj-old", "bound message")],
            )

            bound_raw = conn.execute(
                "SELECT project_id, body FROM task_messages WHERE task_id = 'T-BOUND' ORDER BY id ASC"
            ).fetchall()
            self.assertEqual(
                bound_raw,
                [("proj-old", "bound message"), ("legacy-unmigrated", "must stay untouched")],
            )
        finally:
            conn.close()

    def test_commit_failure_rolls_back_without_leaving_open_tx(self) -> None:
        class _FailingCommitConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner
                self.fail_next_commit = False

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def commit(self) -> None:
                if self.fail_next_commit:
                    raise sqlite3.OperationalError("simulated disk full on commit")
                self._inner.commit()

        proxy = _FailingCommitConn(self.conn)
        proxy.fail_next_commit = True
        with self.assertRaisesRegex(sqlite3.OperationalError, "simulated disk full"):
            project_store.create_project(proxy, "Ghost", "D:/Work/ghost", project_id="proj-ghost")

        self.assertFalse(self.conn.in_transaction)
        self.assertIsNone(project_store.get_project(self.conn, "proj-ghost"))

        # Caller-owned outer transaction must stay intact if inner savepoint fails.
        self.conn.execute("BEGIN")
        project_store.create_project(self.conn, "Outer", "D:/Work/outer", project_id="proj-outer")
        self.assertTrue(self.conn.in_transaction)
        with self.assertRaisesRegex(ValueError, "unknown_project"):
            project_store.append_message(self.conn, "proj-missing", "T-9", "lead", "note", body="x")
        self.assertTrue(self.conn.in_transaction)
        self.conn.commit()
        self.assertIsNotNone(project_store.get_project(self.conn, "proj-outer"))

    def test_assign_task_project_blocks_unmigrated_orphan_message_history_conflict(self) -> None:
        project_store.create_project(self.conn, "Alpha", "D:/Work/alpha", project_id="proj-a")
        project_store.create_project(self.conn, "Beta", "D:/Work/beta", project_id="proj-b")
        # Insert orphan task_messages row before any task_projects mapping exists.
        self.conn.execute(
            """
            INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at)
            VALUES ('proj-a', 'T-ORPHAN-1', 'worker', 'note', 'Old', 'orphan body', '{}', '2026-11-30T00:00:00+00:00')
            """
        )
        self.conn.commit()

        with self.assertRaisesRegex(ValueError, "task_has_history_cannot_rebind"):
            project_store.assign_task_project(self.conn, "T-ORPHAN-1", "proj-b")

        # Binding to the same project_id that owns the existing history succeeds.
        bound = project_store.assign_task_project(self.conn, "T-ORPHAN-1", "proj-a")
        self.assertEqual(bound["project_id"], "proj-a")

    def test_ensure_schema_rejects_active_transaction(self) -> None:
        self.conn.execute("BEGIN")
        try:
            with self.assertRaises(RuntimeError):
                project_store.ensure_schema(self.conn)
        finally:
            self.conn.rollback()

    def test_savepoint_cleanup_error_does_not_mask_original_exception(self) -> None:
        class _BrokenSavepointCleanupConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def execute(self, sql: str, *args, **kwargs):
                if sql.startswith("ROLLBACK TO SAVEPOINT") or sql.startswith("RELEASE SAVEPOINT"):
                    raise sqlite3.OperationalError("simulated savepoint cleanup failure")
                return self._inner.execute(sql, *args, **kwargs)

        self.conn.execute("BEGIN")
        try:
            proxy = _BrokenSavepointCleanupConn(self.conn)
            with self.assertRaisesRegex(ValueError, "unknown_project"):
                project_store.append_message(proxy, "proj-missing", "T-SP", "lead", "note", body="x")
        finally:
            self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
