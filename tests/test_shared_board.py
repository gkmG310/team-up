"""Shared board projection and transport without launching a desktop host."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts.six_host_shared_pilot import make_test_plan
from trisession.admin_auth import AdminTokenContext
from trisession.core import Service, utcnow
from trisession.shared_task_start import ensure_tables, set_approval_policy


def load_window():
    spec = importlib.util.spec_from_file_location(
        "shared_kimi_board_test", Path(__file__).resolve().parents[1] / "window" / "kimi_board.py")
    window = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(window)
    return window


class SharedBoardTests(unittest.TestCase):
    def test_production_collect_ready_requires_reviewed_handbacks_and_knows_writers(self):
        from trisession.snapshot import build_shared_snapshot

        with tempfile.TemporaryDirectory() as name:
            service = Service(Path(name))
            plan = [entry for entry in make_test_plan() if entry["participant"] in ("codex", "dsh", "opencode")]
            plan[2]["write_scope"] = "scope:readonly"
            task = service.create_task(title="Fixture", scope="Fixture", plan=plan)["task"]["task_id"]
            card = {"draft": {"plan": service.plan(task), "leadRole": "codex"}}
            with patch("trisession.shared_task_start.approved_card", return_value=card):
                service.store.record("fixture.blocked", rows={"branches": [service._branch_put(
                    task, "dsh", status="blocked", blocker="headless_timed_out")]})
                pending = build_shared_snapshot(service, production=True)
                self.assertFalse(pending["task"]["historyVerification"]["collectReady"])
                self.assertEqual({a["id"]: a["writeRequired"] for a in pending["agents"]},
                                 {"codex": False, "dsh": True, "opencode": False})
                reviewed = [service._branch_put(task, role, status="reviewed", review_state="accepted",
                                               handback_state="final", current_attempt="1") for role in ("codex", "dsh")]
                attempts = [{"task_id": task, "role": role, "attempt_no": "1", "state": "handed_back"}
                            for role in ("codex", "dsh")]
                service.store.record("fixture.reviewed", rows={"branches": reviewed, "attempts": attempts})
                self.assertFalse(build_shared_snapshot(service, production=True)["task"]["historyVerification"]["collectReady"])
                receipts = []
                for role in ("codex", "dsh"):
                    base = {"task_id": task, "role": role, "attempt_no": "1", "state": "accepted",
                            "created_at": "2026-12-05T00:00:00Z"}
                    receipts.append({**base, "receipt_id": role + "-returned", "kind": "handback"})
                    receipts.append({**base, "receipt_id": role + "-review", "kind": "review",
                                     "handback_id": role + "-returned"})
                service.store.record("fixture.returned", rows={"receipts": receipts})
                ready = build_shared_snapshot(service, production=True)
                self.assertTrue(ready["task"]["historyVerification"]["collectReady"])
                self.assertEqual({a["id"]: a["handedBack"] for a in ready["agents"]},
                                 {"codex": True, "dsh": True, "opencode": False})

    def test_production_board_projects_optional_headless_roles_and_native_blockers(self):
        from trisession.snapshot import build_shared_snapshot

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            service = Service(root)
            participants = ("codex", "opencode", "dsh")
            plan = [entry for entry in make_test_plan() if entry["participant"] in participants]
            task = service.create_task(title="fixture-title", scope="fixture-scope", plan=plan)["task"]["task_id"]
            branches = [
                service._branch_put(task, "dsh", blocker="dsh_headless_dispatch_unverified"),
                service._branch_put(task, "opencode", status="blocked", current_attempt="1"),
                service._branch_put(task, "codex", status="running", current_attempt="1"),
            ]
            attempts = [
                {"task_id": task, "role": "opencode", "attempt_no": "1", "state": "unknown",
                 "worktree_json": json.dumps({"dispatch_mode": "opencode_native"})},
                {"task_id": task, "role": "codex", "attempt_no": "1", "state": "claimed",
                 "worktree_json": json.dumps({"execution_origin": "headless_cli", "privatePath": str(root)}),
                 "native_delivery_json": json.dumps({"state": "issued", "run": "private-run"})},
            ]
            service.store.record("fixture.headless_projection", rows={"branches": branches, "attempts": attempts})
            states = {role: "sleeping" for role in (*participants, "kimiwork", "unregistered-role")}
            result = build_shared_snapshot(service, production=True, runner_states=states)
            workers = {agent["id"]: agent["activity"] for agent in result["agents"]}
            self.assertEqual(workers["dsh"]["wakeDiagnostic"], "dsh_headless_dispatch_unverified")
            self.assertEqual(workers["dsh"]["reasonCode"], "dsh_headless_dispatch_unverified")
            self.assertEqual(workers["opencode"], {
                "state": "needs-verification", "wakeDiagnostic": "opencode_wake_unknown",
            })
            self.assertEqual(result["stardust"]["sessions"], {
                "codex": {"sleep": "working"}, "dsh": {"sleep": "sleeping"},
            })
            wire = json.dumps(result)
            for marker in (task, "private-run", "privatePath", "unregistered-role", "fixture-title"):
                self.assertNotIn(marker, wire)

    def test_production_board_accepts_a_codex_only_plan(self):
        from trisession.snapshot import build_shared_snapshot

        with tempfile.TemporaryDirectory() as name:
            service = Service(Path(name))
            plan = [entry for entry in make_test_plan() if entry["participant"] == "codex"]
            service.create_task(title="Codex-only fixture", scope="fixture", plan=plan)
            result = build_shared_snapshot(service, production=True, runner_states={"codex": "sleeping"})
            self.assertEqual([agent["id"] for agent in result["agents"]], ["codex"])
            self.assertEqual(result["stardust"]["sessions"], {"codex": {"sleep": "sleeping"}})
            with self.assertRaisesRegex(ValueError, "registered plan"):
                build_shared_snapshot(service, production=False)

    def test_production_board_uses_active_console_without_a_high_window(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            service = Service(root)
            (root / "synthetic").rename(root / "real")
            service.source = "real"
            service._coordinator_service = service._shared_ledger_test = service._production_mode = True
            service._medium_dsh_sid = "S-1-5-21-100-100-100-500"
            service._approval_deployment_matches = Mock(return_value=True)
            service._opencode_enabled = Mock(return_value=True)
            service._opencode_pilot = {"session_sha256": "a" * 64, "host_version": "fixture"}
            deployment = {"deployment_id": "DEP-SIX-PROD-01234567", "ledger_instance_id": "fixture-ledger",
                          "production_mode": True, "opencode_pilot": service._opencode_pilot}
            service._load_deployment = Mock(return_value=(deployment, ""))
            service.store._lifecycle_guard = Mock(return_value=True)
            service._headless_runner_roles = ("antigravity", "kimicode")
            service._headless_runner_live = {"antigravity": time.monotonic(), "kimicode": time.monotonic() - 30}
            token = AdminTokenContext(service._medium_dsh_sid, False, False, "Medium",
                                      "windows_named_pipe_client_token", session_id=5, identity_complete=True,
                                      admin_group_present=True, admin_group_enabled=False,
                                      admin_group_deny_only=True, ui_access=False)
            with closing(sqlite3.connect(root / "real" / "hub.sqlite3")) as conn, conn:
                ensure_tables(conn)
                conn.execute("INSERT INTO shared_task_drafts VALUES (?,?,?,?,?,'pending',NULL)",
                             ("private-request", "private-digest", '{"scope":"private-scope"}', 5, time.time() + 60))
                conn.execute(
                    "INSERT INTO bindings(role,session_id,generation,verified,verified_at) VALUES(?,?,?,?,?)",
                    ("antigravity", "private-host-session", "2", "1", "2000-01-01T00:00:00+00:00"),
                )
                conn.execute(
                    "INSERT INTO bindings(role,session_id,generation,verified,verified_at,harness,host,host_version,evidence_json)"
                    " VALUES ('opencode','private-rebound','2','1',?,'opencode','opencode-desktop','fixture',?)",
                    (utcnow(), json.dumps({"method": "protected-opencode-health-callback"})),
                )
                conn.execute(
                    "INSERT INTO bindings(role,session_id,generation,verified,verified_at,harness,transport,evidence_json)"
                    " VALUES ('dsh','private-mismatched','2','1',?,'opencode','mcp-claim',?)",
                    (utcnow(), json.dumps({"method": "tls13-pinned-dsh-health"})),
                )
                conn.execute("CREATE TABLE shared_session_rebinds(request_id, state, role, deployment_id, ledger_id,"
                             "installed_session_sha, target_id, generation)")
                conn.execute("INSERT INTO shared_session_rebinds VALUES ('private-rebind','committed','opencode',"
                             "?,?,?,'private-rebound','1')",
                             (deployment["deployment_id"], deployment["ledger_instance_id"], "a" * 64))
            request = {"op": "board_snapshot", "deployment_id": "DEP-SIX-PROD-01234567"}
            with patch("trisession.admin_auth.active_console_session_id", return_value=5) as console:
                with patch.object(service.store, "connect", side_effect=AssertionError("board must use its read-only view")):
                    response = service.handle_coordinator_pipe_request(request, token)
                self.assertTrue(response["ok"], response)
                bindings = response["snapshot"]["bindingSessions"]
                self.assertEqual(len(bindings), 6)
                ag = next(row for row in bindings if row["id"] == "antigravity")
                self.assertEqual((ag["state"], ag["generation"], ag["bindingMode"]), ("expired", "2", "manual"))
                self.assertFalse(ag["cliReady"])
                opencode = next(row for row in bindings if row["id"] == "opencode")
                self.assertTrue(opencode["desktopReady"])
                dsh = next(row for row in bindings if row["id"] == "dsh")
                self.assertFalse(dsh["desktopReady"])
                self.assertRegex(ag["sessionRef"], r"^SN-[A-F0-9]{8}$")
                self.assertNotIn("private-host-session", json.dumps(response))
                self.assertNotIn("private-rebound", json.dumps(response))
                self.assertEqual(response["snapshot"]["stardust"], {
                    "sessions": {"antigravity": {"sleep": "sleeping"}}, "notification": "pending_approval",
                })
                self.assertNotIn("private-request", json.dumps(response))
                self.assertNotIn("private-scope", json.dumps(response))
                self.assertIsNone(service._desktop_anchor)
                with closing(sqlite3.connect(root / "real" / "hub.sqlite3")) as conn, conn:
                    conn.execute("UPDATE bindings SET verified_at=? WHERE role='antigravity'", (utcnow(),))
                before = (root / "real" / "hub.sqlite3").read_bytes()
                live = service.handle_coordinator_pipe_request(request, token)
                current = next(row for row in live["snapshot"]["bindingSessions"] if row["id"] == "antigravity")
                self.assertTrue(current["cliReady"])
                self.assertFalse(current["desktopReady"])
                service._headless_runner_live["antigravity"] = time.monotonic() - 30
                stale = service.handle_coordinator_pipe_request(request, token)
                current = next(row for row in stale["snapshot"]["bindingSessions"] if row["id"] == "antigravity")
                self.assertFalse(current["cliReady"])
                self.assertEqual((root / "real" / "hub.sqlite3").read_bytes(), before)
                service._headless_runner_live["antigravity"] = time.monotonic()
                with closing(sqlite3.connect(root / "real" / "hub.sqlite3")) as conn, conn:
                    set_approval_policy(conn, "strict")
                    conn.execute("UPDATE shared_session_rebinds SET state='pending'")
                restricted = service.handle_coordinator_pipe_request(request, token)
                modes = {row["id"]: row for row in restricted["snapshot"]["bindingSessions"]}
                self.assertFalse(modes["antigravity"]["cliReady"])
                self.assertFalse(modes["opencode"]["desktopReady"])
                self.assertEqual(service.handle_coordinator_pipe_request(
                    request, replace(token, ui_access=True))["code"], "board_identity_denied")
                for session in (6, None):
                    console.return_value = session
                    self.assertEqual(service.handle_coordinator_pipe_request(request, token)["code"],
                                     "board_identity_denied")

    def test_only_registered_medium_desktop_can_read_redacted_six_role_view(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            service = Service(root)
            private_text = "private-board-credential C:/private/workspace"
            plan = make_test_plan()
            for role in [part["participant"] for part in plan]:
                service.bind(role=role, harness=role, host=role + "-desktop", session_id="private-session-" + role,
                             title=private_text, account="test", workspace=str(root), transport="self")
            task = service.create_task(title=private_text, scope=private_text, plan=plan)["task"]["task_id"]
            artifact = root / "private-artifact.txt"
            artifact.write_text("private content", encoding="utf-8")
            branch = {**service.branch(task, "dsh"), "current_attempt": 1, "status": "handed_back"}
            receipt = {"receipt_id": "R-f123456789012345", "task_id": task, "role": "dsh", "attempt_no": 1,
                       "kind": "handback", "state": "accepted", "content_sha256": "b" * 64,
                       "created_at": "2025-01-02T00:01:00+00:00",
                       "artifacts_json": json.dumps([{"path": str(artifact), "sha256": "a" * 64}])}
            task_row = {**service.task(task), "updated_at": "2025-01-02T00:00:00+00:00"}
            service.store.record("fixture", rows={"branches": branch, "receipts": receipt, "tasks": task_row})
            (root / "synthetic").rename(root / "real")
            ledger = root / "real" / "hub.sqlite3"
            before = ledger.read_bytes()
            service.source = "real"
            service._coordinator_service = service._shared_ledger_test = True
            service._medium_dsh_sid = "S-1-5-21-100-100-100-500"
            service._medium_dsh_session = 1
            service._approval_deployment_matches = Mock(return_value=True)
            service._load_deployment = Mock(return_value=({"deployment_id": "shared-test"}, ""))
            service.store._lifecycle_guard = Mock(return_value=True)
            token = AdminTokenContext(service._medium_dsh_sid, False, False, "Medium",
                                      "windows_named_pipe_client_token", session_id=1, identity_complete=True,
                                      admin_group_present=True, admin_group_enabled=False,
                                      admin_group_deny_only=True, ui_access=False)
            request = {"op": "board_snapshot", "deployment_id": "shared-test"}
            with patch("trisession.snapshot.digest_file", side_effect=AssertionError("board must not hash artifacts")):
                response = service.handle_coordinator_pipe_request(request, token)
            self.assertTrue(response["ok"], response)
            snapshot = response["snapshot"]
            self.assertEqual({agent["id"] for agent in snapshot["agents"]},
                             {"codex", "dsh", "opencode", "kimiwork", "kimicode", "antigravity"})
            self.assertFalse(snapshot["source"]["connectedToNativeSessions"])
            returned = next(agent for agent in snapshot["agents"] if agent["id"] == "dsh")["receipts"][0]
            self.assertEqual(returned["verification"]["comparisonStatus"], "unknown")
            self.assertGreater(snapshot["snapshotAt"], returned["time"])
            self.assertEqual(snapshot["task"]["updatedAt"], task_row["updated_at"])
            wire = json.dumps(snapshot)
            for marker in (task, "private-board-credential", "C:/private/workspace", "private-session-"):
                self.assertNotIn(marker, wire)
            for wrong in (None, replace(token, session_id=2), replace(token, integrity_level="High", elevated=True),
                          replace(token, user_sid="S-1-5-21-100-100-100-501"), replace(token, ui_access=True)):
                self.assertEqual(service.handle_coordinator_pipe_request(request, wrong)["code"], "board_identity_denied")
            self.assertEqual(service.handle_coordinator_pipe_request({**request, "task_id": task}, token)["code"],
                             "board_bad_request")
            self.assertEqual(service.handle_coordinator_pipe_request({**request, "deployment_id": "wrong"}, token)["code"],
                             "board_snapshot_unavailable")
            service.store._lifecycle_guard.return_value = False
            self.assertEqual(service.handle_coordinator_pipe_request(request, token)["code"], "board_snapshot_unavailable")
            self.assertEqual(ledger.read_bytes(), before)

    def test_medium_board_pins_pipe_identity_and_rejects_high_client(self):
        window = load_window()
        token = AdminTokenContext("S-1-5-21-100-100-100-500", False, False, "Medium",
                                  "windows_process_token", identity_complete=True, ui_access=False)
        descriptor = {"coordinator_pipe": r"\\.\pipe\test-board", "deployment_id": "shared-test",
                      "service_sid": "S-1-5-21-100-100-100-123", "service_sid_mode": "token_user",
                      "pipe_io_timeout_sec": 5}
        response = {"ok": True, "deploymentId": "shared-test", "snapshot": {"contractVersion": "2.2.0"}}
        with patch.object(window, "get_current_windows_token_identity", return_value=token) as identity, \
             patch.object(window, "load_coordinator_client", return_value=descriptor), \
             patch.object(window, "call_admin_pipe", return_value=response) as pipe:
            read = window._shared_reader(Path("fixture"))
            self.assertEqual(read(), response["snapshot"])
            self.assertEqual(pipe.call_args.args[1], {"op": "board_snapshot", "deployment_id": "shared-test"})
            self.assertEqual(pipe.call_args.kwargs["expected_server_sid"], descriptor["service_sid"])
            self.assertIs(pipe.call_args.kwargs["require_server_identity"], True)
            self.assertEqual(pipe.call_args.kwargs["timeout_sec"], 5)
            _, call = window._shared_channel(Path("fixture"))
            call("export_project_bundle", task_id="TASK-AABBCCDD")
            self.assertEqual(pipe.call_args.kwargs["timeout_sec"], 120)
            self.assertIs(pipe.call_args.kwargs["require_server_identity"], True)
            pipe.return_value = {**response, "deploymentId": "wrong"}
            with self.assertRaises(ValueError):
                read()
            identity.return_value = replace(token, elevated=True, integrity_level="High")
            with self.assertRaises(ValueError):
                window._shared_reader(Path("fixture"))

    def test_shared_poller_retains_cache_and_recovers_on_next_read(self):
        window = load_window()
        first, latest = {"snapshotAt": 1}, {"snapshotAt": 2}
        reader = Mock(side_effect=[first, ConnectionError("pipe busy"), TypeError("malformed reply"), latest])
        state = window.SharedWindowState(reader)
        observed = []

        class ControlledWait:
            def is_set(self):
                return len(observed) >= 4

            def wait(self, _seconds):
                observed.append(state.snapshot())

        state.poll(ControlledWait())
        self.assertEqual(observed[0][:2], (first, False))
        for stale in observed[1:3]:
            self.assertEqual(stale, (first, True, observed[0][2]))
        self.assertEqual(observed[-1][:2], (latest, False))

    def test_shared_renderer_injects_snapshot_with_no_browser_api_or_writes(self):
        window = load_window()
        reader = Mock(return_value={"task": {"id": "TASK-11223344"}, "contractVersion": "2.2.0"})
        state = window.WindowState("", "backend-only-token", "", 0, snapshot_reader=reader)
        server = window.ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, False, shared=True))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/", timeout=5) as response:
            html = response.read().decode("utf-8")
            self.assertIn("connect-src 'none'", response.headers["Content-Security-Policy"])
            self.assertIn("connect-src 'none'", html)
            self.assertIn('src="snapshot.js"', html)
            self.assertNotIn('src="window-status.js"', html)
            self.assertNotIn("离线 Demo", html)
        with urlopen(base + "/app.js", timeout=5) as response:
            self.assertIn('"opencode": "OpenCode"', response.read().decode("utf-8"))
        with urlopen(base + "/snapshot.js", timeout=5) as response:
            first = response.read().decode("utf-8")
        reader.side_effect = OSError("coordinator offline")
        with urlopen(base + "/snapshot.js", timeout=5) as response:
            stale = response.read().decode("utf-8")
        self.assertIn('"online": true', first)
        self.assertIn('"stale": true', stale)
        self.assertIn("TASK-11223344", stale)
        self.assertNotIn("backend-only-token", first + stale + html)
        self.assertNotIn("fetch(", first + stale)
        for request, code in ((base + "/api/board/snapshot", 404), (base + "/window-status.js", 404),
                              (Request(base + "/", data=b"{}", method="POST"), 501),
                              (Request(base + "/", headers={"Host": "unexpected.example"}), 400)):
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=5)
            self.assertEqual(error.exception.code, code)
        self.assertEqual(reader.call_count, 2)


if __name__ == "__main__":
    unittest.main()
