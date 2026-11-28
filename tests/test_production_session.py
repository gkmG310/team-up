"""Persistent shared deployment identity, without Windows service registration."""
from dataclasses import replace
from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scripts.six_host_shared_pilot import make_bootstrap_policy, make_coordinator_descriptor, make_policy
from trisession.admin_auth import AdminTokenContext, load_deployment_config
from trisession.approval import require_medium_dsh
from trisession.core import DomainError, Service


class ProductionSessionTests(unittest.TestCase):
    def test_production_configuration_has_separate_ledger_and_no_static_session(self):
        def account(number):
            return f"S-1-5-21-100-100-100-{number}"

        with tempfile.TemporaryDirectory() as raw:
            location = Path(raw) / "TeamUpR9SixProd-3a801cb0"
            config = make_policy(
                location, "3a801cb0", service_sid=account(1001), signer_sid=account(1002),
                desktop_sid=account(500), desktop_session=42, codex_key="01" * 64,
                codex_session_digest="02" * 32, opencode_session_digest="03" * 32,
                targets_sha256="04" * 32, pilot_base="5" * 40,
                manual_hosts={host: {"public_key_hex": (f"{i:02x}") * 64, "session_sha256": (f"{i:02x}") * 32}
                              for i, host in enumerate(("kimiwork", "kimicode", "antigravity"), 6)},
            )
            descriptor = make_coordinator_descriptor(config)
            self.assertEqual(descriptor["deployment_id"], "DEP-SIX-PROD-3a801cb0")
            self.assertNotIn("dsh_windows_session_id", config)
            path = Path(raw) / "deployment.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            parsed, error = load_deployment_config(path)
            self.assertTrue(parsed, error)
            self.assertIsNone(parsed["dsh_windows_session_id"])
            self.assertTrue(parsed["production_mode"])
            self.assertTrue(parsed["production_task_preauth"])
            for change in ({"dsh_windows_session_id": 42}, {"production_mode": False},
                           {"ledger_instance_id": "LEDGER-SIX-TEST-3a801cb0"},
                           {"state_root": str(location / "six-test-3a801cb0")}):
                path.write_text(json.dumps({**config, **change}), encoding="utf-8")
                self.assertIsNone(load_deployment_config(path)[0])
            bootstrap = make_bootstrap_policy({**config, "production_task_preauth": True},
                                              elevated_desktop_sid=account(500))
            self.assertNotIn("production_task_preauth", bootstrap)
            self.assertEqual(bootstrap["ledger_instance_id"], config["ledger_instance_id"])

    def test_high_poll_anchors_until_the_physical_console_changes(self):
        with tempfile.TemporaryDirectory() as raw:
            service = Service(Path(raw))
            sid = "S-1-5-21-100-100-100-500"
            service._production_mode = service._shared_ledger_test = True
            with service.store.connect() as conn:
                service._ensure_control_tables(conn)
            service._medium_dsh_sid = service._approval_sid = sid
            service._approval_desktop_mode = "same_desktop_high"
            service._approval_queue = Mock()
            service._approval_queue.pending.return_value = {"ok": True, "requests": []}
            service._load_deployment = Mock(return_value=({"production_mode": True}, ""))
            service._approval_deployment_matches = Mock(return_value=True)
            high = AdminTokenContext(sid, True, True, "High", "windows_named_pipe_client_token",
                                     session_id=5, identity_complete=True, admin_group_present=True,
                                     admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
            medium = replace(high, elevated=False, is_admin=False, integrity_level="Medium",
                             admin_group_enabled=False, admin_group_deny_only=True)
            with patch("trisession.admin_auth.active_console_session_id", return_value=5) as console, \
                 patch("trisession.core.time.monotonic", return_value=100) as clock:
                self.assertIsNone(service._current_desktop_session())
                request = {"op": "approval_pending"}
                for invalid in (medium, replace(high, session_id=6), replace(high, ui_access=True)):
                    self.assertEqual(service._handle_approval("approval_pending", request, invalid)["code"],
                                     "approval_high_token_required")
                self.assertIsNone(service._current_desktop_session())
                self.assertTrue(service._handle_approval("approval_pending", request, high)["ok"])
                require_medium_dsh(medium, sid, service._current_desktop_session(), no_ui_access=True)
                clock.return_value = 121
                self.assertEqual(service._current_desktop_session(), 5)
                console.return_value = 6
                self.assertIsNone(service._current_desktop_session())
                console.return_value = 5
                self.assertIsNone(service._current_desktop_session())
                console.return_value = 6
                self.assertTrue(service._handle_approval("approval_pending", request, replace(high, session_id=6))["ok"])
                with self.assertRaises(DomainError):
                    require_medium_dsh(medium, sid, service._current_desktop_session(), no_ui_access=True)
                console.return_value = None
                self.assertIsNone(service._current_desktop_session())

    def test_signer_skips_rejected_or_expired_cards_and_reads_committed_state(self):
        with tempfile.TemporaryDirectory() as raw:
            db_path = Path(raw) / "acceptance.sqlite3"
            signer_sid = "S-1-5-21-100-100-100-1002"
            service = Service.__new__(Service)
            service._production_mode = service._shared_ledger_test = True
            service.store = Mock()
            service.store.connect.side_effect = lambda: closing(sqlite3.connect(db_path))
            service._load_deployment = Mock(return_value=({
                "acceptor_client_sid": signer_sid, "production_mode": True,
                "deployment_id": "DEP-SIX-PROD-3a801cb0", "ledger_instance_id": "LEDGER-SIX-PROD-3a801cb0",
            }, ""))
            service._approval_deployment_matches = Mock(return_value=True)
            signer = AdminTokenContext(signer_sid, False, False, "Medium", "windows_named_pipe_client_token",
                                       identity_complete=True, session_id=0, ui_access=False)
            with closing(sqlite3.connect(db_path)) as db, db:
                db.executescript("""
                    CREATE TABLE tasks(task_id, source, acceptance_state, status, cancel_state);
                    CREATE TABLE branches(task_id, status, review_state, handback_state);
                    CREATE TABLE final_acceptance_approvals(
                        task_id, request_id, used, state, created_at, expires_at, statement_expires_at);
                """)
                rejected, expired, ready, done = (f"T-20261129-123456-{i:06x}" for i in range(4))
                for task in (rejected, expired, ready, done):
                    db.execute("INSERT INTO tasks VALUES(?, 'real', ?, 'reviewed', 'none')",
                               (task, "accepted" if task == done else ""))
                    db.executemany("INSERT INTO branches VALUES(?, 'reviewed','accepted','final')", [(task,)] * 6)
                db.execute("INSERT INTO final_acceptance_approvals VALUES(?, 'reject', 0, 'rejected', 1, ?, NULL)",
                           (rejected, time.time() + 60))
                db.execute("INSERT INTO final_acceptance_approvals VALUES(?, 'expire', 0, 'approved', 2, ?, ?)",
                           (expired, time.time() + 60, time.time() - 1))
            op = {"op": "accept_ready"}
            with patch("trisession.shared_final.shared_final_summary_from_snapshot") as summary:
                self.assertEqual(service._production_accept_ready(op, signer), {"ok": True, "taskId": ready})
                self.assertEqual(summary.call_args.args[1], ready)
                summary.side_effect = ValueError("a message is awaiting readback")
                self.assertEqual(service._production_accept_ready(op, signer), {"ok": True, "taskId": ""})
            self.assertEqual(service._production_accept_ready({**op, "task_id": done}, signer),
                             {"ok": True, "committed": True})
            self.assertFalse(service._production_accept_ready({**op, "task_id": ready}, signer)["committed"])
            self.assertEqual(service._production_accept_ready(op, replace(signer, user_sid="S-1-5-18"))["code"],
                             "acceptor_signer_unauthorized")
            self.assertEqual(service._production_accept_ready(op, replace(signer, session_id=5))["code"],
                             "acceptor_signer_unauthorized")

    def test_only_authenticated_idle_opencode_health_refreshes_stale_binding(self):
        from trisession.mcp_server import EndpointError
        from trisession.opencode_pilot import handle_wake
        service = Mock()
        service._production_mode = service._shared_ledger_test = True
        service.store.lock.return_value = service.op_lock = nullcontext()
        binding = {"verified": "1", "verified_at": "2024-01-01T00:00:00Z",
                   "session_id": "target", "generation": "1", "host_version": "2.4.2"}
        service.binding.return_value = service._mcp_binding.return_value = binding
        endpoint = {"endpointId": "opencode"}
        service._load_coordinator_mcp_tool.return_value = Mock(endpoint=endpoint), None, None, None
        request = {"op": "opencode_health", "session_id": "target", "host_version": "2.4.2",
                   "connection_id": "conn", "connection_proof": "proof", "running": False}
        with patch("trisession.opencode_pilot.ApprovalQueue.connection") as connection:
            self.assertFalse(handle_wake(service, {**request, "session_id": "other"}, object())["ok"])
            connection.side_effect = EndpointError("connection_unverified", "invalid credential")
            self.assertFalse(handle_wake(service, request, object())["ok"])
            service._verify_shared_live_binding.assert_not_called()
            connection.side_effect = None
            self.assertTrue(handle_wake(service, request, object())["ok"])
            service._verify_shared_live_binding.assert_called_once_with(
                "opencode", endpoint, method="protected-opencode-health-callback")
