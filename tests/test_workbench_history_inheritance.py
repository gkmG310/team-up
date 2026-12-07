"""Regression checks for the private, inert workbench history migration."""
from contextlib import closing
from pathlib import Path
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import test_workbench_p2_api
from trisession import project_store as ps, user_profile
from trisession.snapshot import _public_ref


NATIVE_TASK = "T-20261207-120010-aabbcc"
TASK = _public_ref("TASK", NATIVE_TASK)
DELETED = "TASK-AABB7799"
BASE = "DEP-SIX-PROD-00000001"
DEFAULT = ps.DEFAULT_PROJECT_ID


class HistoryInheritanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.enterContext(patch.object(user_profile, "_sid", return_value="S-1-5-21-100-100-100-500"))
        self.enterContext(patch.object(user_profile.cli_session, "check_acl"))
        self.enterContext(patch.object(user_profile, "verify_protected_path", return_value=True))

    def database(self, serial):
        path = self.root / f"DEP-SIX-PROD-{serial:08x}.sqlite3"
        with closing(sqlite3.connect(path)) as conn:
            ps.ensure_schema(conn)
        return path

    def fixture_row(self, conn, task, *, deleted=False):
        snap = {"task": {"id": task.removeprefix("live:"), "stage": {"label": "已验收"},
                         "finalApproval": {"requestId": "removed"}, "pause": {"active": True}},
                "agents": [{"id": "dsh", "activity": {"state": "returned"}, "handedBack": True,
                            "receipts": [{"publicRef": "RCP-AABB1234"}]}], "snapshotAt": "fixture"}
        conn.execute(
            "INSERT INTO workbench_task_state "
            "(task_id,project_id,deleted,title,updated_at,start_state,request_id,dispatch_json,snapshot_json) "
            "VALUES (?,?,?,?,?,'committed',?,?,?)",
            (task, DEFAULT, int(deleted), "Wave", "2026-12-07T01:00:00", "start-" + task[-8:].lower() * 4,
             '{"draft":{"plan":{"dsh":"Write"}}}', json.dumps(snap)),
        )
        conn.execute(
            "INSERT INTO task_messages (task_id,project_id,sender_role,msg_kind,body,created_at) "
            "VALUES (?,?,'user','user_followup','request text','2026-12-07T01:00:00')", (task, DEFAULT),
        )

    def test_multiple_generations_keep_origin_messages_and_deletion(self):
        source = self.database(1)
        with closing(sqlite3.connect(source)) as conn, conn:
            self.fixture_row(conn, "live:" + TASK)
            self.fixture_row(conn, DELETED)
            self.fixture_row(conn, "task-local")
        second = self.database(2)
        with closing(sqlite3.connect(second)) as conn:
            user_profile.seed_history(conn, second)
            self.assertEqual(conn.execute("SELECT count(*) FROM task_messages").fetchone()[0], 2)
            ps.delete_workbench_task(conn, DELETED, project_id=DEFAULT)
        os.utime(second, (time.time() + 1, time.time() + 1))
        third = self.database(3)
        with closing(sqlite3.connect(third)) as conn:
            user_profile.seed_history(conn, third)
            user_profile.seed_history(conn, third)
            data = ps.list_workbench_task_states(conn)
            self.assertEqual(set(data), {TASK, DELETED})
            self.assertEqual(data[TASK]["origin_deployment"], BASE)
            self.assertEqual(data[TASK]["start_state"], "historical")
            self.assertTrue(data[TASK]["has_snapshot"])
            self.assertEqual(conn.execute("SELECT request_id FROM workbench_task_state WHERE task_id=?", (TASK,)).fetchone()[0], "")
            self.assertEqual(conn.execute("SELECT body FROM task_messages").fetchall(), [("request text",)])
            self.assertEqual(conn.execute("SELECT task_id FROM task_projects").fetchall(), [(TASK,)])
            tomb = conn.execute("SELECT deleted,origin_deployment,title,display_title,request_id,snapshot_json,dispatch_json "
                                "FROM workbench_task_state WHERE task_id=?", (DELETED,)).fetchone()
            self.assertEqual(tomb, (1, BASE, "", "", "", "", ""))

    def test_unsafe_corrupt_and_active_sources_are_skipped(self):
        good = self.database(1)
        with closing(sqlite3.connect(good)) as conn, conn:
            self.fixture_row(conn, TASK)
        blocked = self.database(2)
        wal = self.database(3)
        journal = self.database(4)
        reparse = self.database(5)
        hardlink = self.database(6)
        for index, path in enumerate((blocked, wal, journal, reparse, hardlink)):
            with closing(sqlite3.connect(path)) as conn, conn:
                self.fixture_row(conn, f"TASK-AABB{index:04X}")
        Path(str(wal) + "-wal").touch()
        Path(str(journal) + "-journal").touch()
        os.link(hardlink, self.root / "extra-link")
        broken = self.root / "DEP-SIX-PROD-00000007.sqlite3"
        broken.write_bytes(b"not a database")
        large = self.root / "DEP-SIX-PROD-00000008.sqlite3"
        with large.open("wb") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
        current = self.database(9)
        check = user_profile.paths._assert_no_reparse_ancestors

        def physical(path):
            if Path(path) == reparse:
                raise PermissionError("reparse fixture")
            return check(path)

        with patch.object(user_profile, "verify_protected_path", side_effect=lambda path, **_: path != blocked), \
                patch.object(user_profile.paths, "_assert_no_reparse_ancestors", side_effect=physical), \
                closing(sqlite3.connect(current)) as conn:
            user_profile.seed_history(conn, current)
            self.assertEqual(set(ps.list_workbench_task_states(conn)), {TASK})

    def test_tombstone_wins_even_if_a_live_alias_in_the_same_database_is_newer(self):
        source = self.database(1)
        current = self.database(2)
        with closing(sqlite3.connect(source)) as conn, conn:
            self.fixture_row(conn, TASK, deleted=True)
            conn.execute("UPDATE workbench_task_state SET request_id='' WHERE task_id=?", (TASK,))
            self.fixture_row(conn, "live:" + TASK)
            conn.execute("UPDATE workbench_task_state SET updated_at='2026-12-07T02:00:00' "
                         "WHERE task_id=?", ("live:" + TASK,))
        with closing(sqlite3.connect(current)) as conn:
            user_profile.seed_history(conn, current)
            self.assertEqual(conn.execute("SELECT task_id,deleted FROM workbench_task_state").fetchall(), [(TASK, 1)])
            self.assertEqual(conn.execute("SELECT count(*) FROM task_messages").fetchone()[0], 0)

    def test_damaged_old_timestamp_and_message_metadata_do_not_break_replay(self):
        source = self.database(1)
        current = self.database(2)
        with closing(sqlite3.connect(source)) as conn, conn:
            self.fixture_row(conn, TASK)
            conn.execute("UPDATE workbench_task_state SET updated_at=x'80' WHERE task_id=?", (TASK,))
            conn.execute("UPDATE task_messages SET meta_json='[1]' WHERE task_id=?", (TASK,))
            conn.executemany(
                "INSERT INTO task_messages (task_id,project_id,sender_role,msg_kind,body,meta_json,created_at) "
                "VALUES (?,?,'user','user_followup','request text',?,'2026-12-07T01:00:00')",
                [(TASK, DEFAULT, value) for value in ('{"x":1e400}', '{"x":"\\ud800"}')],
            )
        with closing(sqlite3.connect(current)) as conn:
            user_profile.seed_history(conn, current)
            self.assertIsInstance(ps.list_workbench_task_states(conn)[TASK]["updated_at"], str)
            notes = ps.list_messages(conn, DEFAULT, task_id=TASK)
            self.assertEqual([(note["body"], note["meta"]) for note in notes], [("request text", {})] * 3)

    def test_local_routes_replay_history_and_keep_control_operations_off_the_pipe(self):
        fixture = test_workbench_p2_api.WorkbenchP2ApiTests()
        self.addCleanup(fixture.doCleanups)
        calls = []

        def pipe(op, **data):
            calls.append(op)
            return {"ok": False, "code": "board_task_not_found"} if op == "board_snapshot" else {"ok": True}

        server, origin, _, database = fixture._start_server(draft_call=pipe, shared_config_dir=self.root)
        headers = {"Origin": origin, "Content-Type": "application/json"}
        request = lambda method, url, body=None: fixture._req(
            server.server_port, method, url, body=body, headers=headers,
        )
        request("GET", "/api/projects")
        with closing(sqlite3.connect(database)) as conn, conn:
            self.fixture_row(conn, TASK)
            conn.execute("UPDATE workbench_task_state SET origin_deployment=?,request_id='',start_state='historical' "
                         "WHERE task_id=?", (BASE, TASK))
            ps.assign_task_project(conn, TASK, DEFAULT)
        route = "/api/snapshot?task_ref=" + TASK
        code, raw, _ = request("GET", route)
        replay = json.loads(raw)
        self.assertEqual((code, replay["historical"], replay["originDeployment"]), (200, True, BASE))
        self.assertNotIn("finalApproval", replay["snapshot"]["task"])
        self.assertNotIn("pause", replay["snapshot"]["task"])
        handler = object.__new__(server.RequestHandlerClass)
        fields = handler._cli_history_fields({"originDeployment": BASE, "phase": None}, TASK)
        self.assertEqual(fields["phase"], "已验收")
        self.assertEqual(fields["branches"][0]["receipts"], ["RCP-AABB1234"])
        code, raw, _ = request("POST", f"/api/tasks/{TASK}/gates/gate2/decide", {"decision": "approve"})
        self.assertEqual((code, json.loads(raw)["code"]), (409, "historical_task_readonly"))
        path = f"/api/tasks/{TASK}/manage"
        for action in ("accept", "cancel", "retry_card", "move"):
            code, raw, _ = request("POST", path, {"action": action})
            self.assertEqual((code, json.loads(raw)["code"]), (409, "historical_task_readonly"))
        for ref in (NATIVE_TASK, "live:" + NATIVE_TASK):
            code, raw, _ = request("POST", f"/api/tasks/{ref}/manage",
                                   {"action": "move", "targetProjectId": DEFAULT})
            self.assertEqual((code, json.loads(raw)["code"]), (409, "historical_task_readonly"))
            code, raw, _ = request("POST", f"/api/tasks/{ref}/messages", {"body": "Should not appear"})
            self.assertEqual((code, json.loads(raw)["code"]), (409, "historical_task_readonly"))
        self.assertFalse({"task_final_reapply", "cancel_managed_task", "retry_pool_card"} & set(calls))
        code, raw, _ = request("POST", path, {"action": "rename", "projectId": DEFAULT, "title": "Renamed"})
        self.assertEqual(code, 200, raw)
        code, raw, _ = request("POST", path, {"action": "archive", "projectId": DEFAULT})
        self.assertEqual(code, 200, raw)
        code, raw, _ = request("POST", path, {"action": "delete", "projectId": DEFAULT})
        self.assertEqual(code, 200, raw)
        self.assertEqual(request("GET", route)[0], 404)
        for ref in (TASK, "live:" + TASK, NATIVE_TASK, "live:" + NATIVE_TASK):
            code, raw, _ = request("POST", f"/api/tasks/{ref}/manage", {"action": "unarchive", "projectId": DEFAULT})
            self.assertEqual((code, json.loads(raw)["code"]), (409, "task_deleted"))
        with closing(sqlite3.connect(database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM workbench_gate_decisions").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT task_id,deleted FROM workbench_task_state WHERE task_id IN (?,?)",
                                          (TASK, "live:" + TASK)).fetchall(), [(TASK, 1)])
