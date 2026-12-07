"""Persistent shared deployment identity, without Windows service registration."""
from dataclasses import replace
from contextlib import closing, nullcontext
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scripts.six_host_shared_pilot import (make_bootstrap_policy, make_coordinator_descriptor, make_policy,
                                          run_bootstrap_coordinator, run_shared_coordinator)
from trisession.admin_auth import AdminTokenContext, load_deployment_config, matches_service_worker_identity
from trisession.approval import require_medium_dsh
from trisession.core import DomainError, Service


class ProductionSessionTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(ctypes, "WINFUNCTYPE"), "requires Windows SCM")
    def test_verifier_entrypoint_reaches_scm_from_console(self):
        from scripts import shared_service

        with patch("sys.argv", ["shared_service.py", "verifier", "--root", str(Path.cwd())]), \
             patch.object(shared_service, "run_service", wraps=shared_service.run_service) as dispatch:
            with self.assertRaises(OSError) as error:
                shared_service.main()
        self.assertEqual(dispatch.call_args.args[0], "TeamUpVerifier")
        # ERROR_FAILED_SERVICE_CONTROLLER_CONNECT proves Windows received the dispatch table.
        self.assertEqual(error.exception.winerror, 1063)

    def test_verifier_start_reports_failed_phase_without_announcing_readiness(self):
        from types import SimpleNamespace

        from scripts import shared_service, verifier_service
        from trisession import admin_auth, verifier_sandbox

        descriptor = {"verifierSid": "S-1-5-21-100-100-100-1002",
                      "pipeName": "test", "coordinatorSid": "S-1-5-21-100-100-100-1003"}
        cases = (
            ("descriptor", 52),
            ("lock", 52),
            ("runtime", 55),
            ("pipe", 56),
            ("malformed", 56),
            ("denied", 51),
            ("peer_identity", 51),
            ("ready", 0),
        )
        for failure, expected in cases:
            with self.subTest(failure=failure):
                ready = Mock()
                stop = Mock()
                stop.is_set.return_value = True
                reply = None if failure == "malformed" else {"ok": failure != "denied"}
                pipe_error = {"pipe": OSError, "peer_identity": PermissionError}.get(failure)
                with patch.dict(os.environ, {"SystemRoot": str(Path.cwd())}), \
                     patch.object(verifier_service, "_load_verifier_descriptor", return_value=descriptor,
                                  side_effect=OSError if failure == "descriptor" else None), \
                     patch.object(verifier_service, "verifier_worker_lock", return_value=nullcontext(),
                                  side_effect=OSError if failure == "lock" else None), \
                     patch.object(shared_service, "get_current_windows_token_identity",
                                  return_value=SimpleNamespace(user_sid=descriptor["verifierSid"])), \
                     patch.object(verifier_sandbox, "probe_runtime",
                                  side_effect=OSError if failure == "runtime" else None), \
                     patch.object(admin_auth, "call_admin_pipe", return_value=reply,
                                  side_effect=pipe_error):
                    self.assertEqual(shared_service.verifier(Path.cwd(), stop, ready), expected)
                self.assertEqual(ready.call_count, int(failure == "ready"))

    def test_verifier_retries_transient_coordinator_pipe_on_boot(self):
        from types import SimpleNamespace

        from scripts import shared_service, verifier_service
        from trisession import admin_auth, verifier_sandbox

        descriptor = {"verifierSid": "S-1-5-21-100-100-100-1002",
                      "pipeName": "test", "coordinatorSid": "S-1-5-21-100-100-100-1003"}
        ready = Mock()
        stop = Mock()
        calls = {"n": 0, "timeouts": []}

        def pipe_side_effect(*_args, **kwargs):
            calls["n"] += 1
            calls["timeouts"].append(kwargs.get("timeout_sec"))
            if calls["n"] < 3:
                raise OSError("pipe not ready")
            return {"ok": True}

        stop.is_set.side_effect = [False, False, True]
        stop.wait.return_value = False
        with patch.dict(os.environ, {"SystemRoot": str(Path.cwd())}), \
             patch.object(verifier_service, "_load_verifier_descriptor", return_value=descriptor), \
             patch.object(verifier_service, "verifier_worker_lock", return_value=nullcontext()), \
             patch.object(shared_service, "get_current_windows_token_identity",
                          return_value=SimpleNamespace(user_sid=descriptor["verifierSid"])), \
             patch.object(verifier_sandbox, "probe_runtime"), \
             patch.object(admin_auth, "call_admin_pipe", side_effect=pipe_side_effect):
            self.assertEqual(shared_service.verifier(Path.cwd(), stop, ready), 0)
        self.assertEqual(calls["n"], 3)
        self.assertTrue(all(isinstance(t, float) and 0.2 <= t <= 2.0 for t in calls["timeouts"]), calls["timeouts"])
        self.assertEqual(ready.call_count, 1)

    def test_production_install_registers_automatic_services_with_coordinator_dependency(self):
        repo_root = Path(__file__).resolve().parents[1]
        script = (repo_root / "scripts" / "TeamUpProductionInstall.ps1").read_text(encoding="utf-8")
        self.assertIn("StartupType = 'Automatic'", script)
        self.assertNotIn("-StartupType Manual", script)
        self.assertIn("DependsOn = @('TeamUpCoordinator')", script)
        launcher = (repo_root / "scripts" / "Start-SixHostSharedPilot.ps1").read_text(encoding="utf-8")
        self.assertIn("for ($svcIdx = $productionServices.Count - 1; $svcIdx -ge 0; $svcIdx--)", launcher)

    def test_scm_rejects_unknown_name_before_dispatch(self):
        from trisession.windows_service import run_service

        with patch("trisession.admin_auth._ADVAPI32") as api:
            with self.assertRaisesRegex(ValueError, "registered Team up Windows service"):
                run_service("TeamUpVerifierUnexpected", Mock())
            api.StartServiceCtrlDispatcherW.assert_not_called()

    @unittest.skipUnless(hasattr(ctypes, "WINFUNCTYPE"), "requires Windows ctypes callbacks")
    def test_scm_reports_start_pending_before_preflight_and_stops_cleanly_on_rejection(self):
        from scripts import shared_service

        root = Path("C:/ProgramData/TeamUpR9SixProd-3a801cb0")
        sid = "S-1-5-21-100-100-100-1002"
        high = AdminTokenContext(sid, False, False, "High", "windows_process_token",
                                 identity_complete=True, session_id=0, ui_access=False)
        statuses = []
        api = Mock()
        api.RegisterServiceCtrlHandlerExW.return_value = 123

        def dispatch(table):
            self.assertEqual(statuses, [])
            table[0].main(1, None)
            return True

        def report(handle, pointer):
            self.assertEqual(handle, 123)
            row = tuple(ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD * 7)).contents)
            statuses.append((row[1], row[3], row[4]))
            return True

        api.StartServiceCtrlDispatcherW.side_effect = dispatch
        api.SetServiceStatus.side_effect = report
        cases = (({}, 0), ({"elevated": True}, 0), ({"integrity_level": "Medium"}, 0),
                 ({"elevated": True, "is_admin": True}, 51),
                 ({"elevated": True, "admin_group_present": True}, 51),
                 ({"elevated": True, "integrity_level": "Medium"}, 51),
                 ({"session_id": 1}, 51), ({"ui_access": True}, 51), ({}, 52), ({}, 53), ({}, 54))
        for role, folder in (("coordinator", "package"), ("signer", "signer-package")):
            actual_driver = getattr(shared_service, role)
            for change, code in cases:
                with self.subTest(role=role, change=change, exit_code=code):
                    statuses.clear()

                    def token_after_registration():
                        self.assertEqual(statuses, [(2, 0, 0)])
                        return replace(high, **change)

                    def worker(root, stop, ready):
                        if code == 53:
                            return actual_driver(root, stop, ready)
                        if code == 54:
                            raise PermissionError("fixture driver access denied")
                        ready()
                        return 0

                    with patch("trisession.admin_auth._ADVAPI32", api), \
                         patch("sys.argv", ["shared_service.py", role, "--root", str(root)]), \
                         patch.object(shared_service, "PACKAGE", (root / folder).resolve()), \
                         patch.object(shared_service, "get_current_windows_token_identity", side_effect=token_after_registration), \
                         patch.object(shared_service, "verify_protected_path", return_value=code != 52), \
                         patch.object(shared_service, "load_deployment_config", return_value=(None, "")), \
                         patch("scripts.codex_final_pilot.load_shared_signer_descriptor",
                               side_effect=PermissionError), \
                         patch.object(shared_service, role, side_effect=worker) as driver:
                        self.assertEqual(shared_service.main(), code)
                        self.assertEqual(driver.call_count, int(code not in (51, 52)))
                    self.assertEqual(statuses, [(2, 0, 0), (4, 0, 0), (1, 0, 0)] if code == 0
                                     else [(2, 0, 0), (1, 1066, code)])

    def test_high_worker_identity_is_limited_to_expected_production_session_zero_token(self):
        sid = "S-1-5-21-100-100-100-1002"
        token = AdminTokenContext(sid, True, False, "High", "windows_named_pipe_client_token",
                                  identity_complete=True, session_id=0, ui_access=False)
        production = {"production_mode": True, "acceptor_client_sid": sid}
        Service._require_acceptor_signer(production, token)
        Service._require_acceptor_signer(production, replace(token, elevated=False))
        Service._require_acceptor_signer(production, replace(token, integrity_level="Medium", elevated=False))
        for change in ({"user_sid": "S-1-5-18"}, {"integrity_level": "Medium"}, {"is_admin": True},
                       {"admin_group_present": True}, {"session_id": 1}, {"ui_access": True},
                       {"integrity_level": "System"}):
            with self.subTest(change=change), self.assertRaises(DomainError):
                Service._require_acceptor_signer(production, replace(token, **change))
        self.assertFalse(matches_service_worker_identity(
            replace(token, source="windows_process_token"), sid, production=False))

    def test_production_configuration_has_separate_ledger_and_no_static_session(self):
        def account(number):
            return f"S-1-5-21-100-100-100-{number}"

        with tempfile.TemporaryDirectory() as raw:
            location = Path(raw) / "TeamUpR9SixProd-3a801cb0"
            config = make_policy(
                location, "3a801cb0", service_sid=account(1001), signer_sid=account(1002),
                desktop_sid=account(500), desktop_session=42, codex_key="01" * 64,
                codex_session_digest="02" * 32, opencode_session_digest="03" * 32,
                targets_sha256="04" * 32, pilot_base="5" * 40, verifier_sid=account(1003),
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
            self.assertEqual(parsed["verifier_client_sid"], account(1003))
            for sid in (account(500), account(1001), account(1002), "S-1-5-18", ""):
                path.write_text(json.dumps({**config, "verifier_client_sid": sid}), encoding="utf-8")
                self.assertIsNone(load_deployment_config(path)[0])
            for change in ({"dsh_windows_session_id": 42}, {"production_mode": False},
                           {"ledger_instance_id": "LEDGER-SIX-TEST-3a801cb0"},
                           {"state_root": str(location / "six-test-3a801cb0")}):
                path.write_text(json.dumps({**config, **change}), encoding="utf-8")
                self.assertIsNone(load_deployment_config(path)[0])
            bootstrap = make_bootstrap_policy({**config, "production_task_preauth": True},
                                              elevated_desktop_sid=account(500))
            self.assertNotIn("production_task_preauth", bootstrap)
            self.assertNotIn("verifier_client_sid", bootstrap)
            path.write_text(json.dumps(bootstrap), encoding="utf-8")
            self.assertTrue(load_deployment_config(path)[0])
            self.assertEqual(bootstrap["ledger_instance_id"], config["ledger_instance_id"])
            private = location / "private"
            private.mkdir(parents=True)
            coordinator = AdminTokenContext(account(1001), True, False, "High", "windows_process_token",
                                            identity_complete=True, session_id=0, ui_access=False)
            with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.admin_auth.get_current_windows_token_identity", return_value=coordinator) as identity, \
                 patch("trisession.cli.main", return_value=0) as cli:
                for driver, policy in ((run_bootstrap_coordinator, bootstrap), (run_shared_coordinator, config)):
                    (private / "deployment.json").write_text(json.dumps(policy), encoding="utf-8")
                    self.assertEqual(driver(policy, config_dir=private), 0)
                    identity.return_value = replace(coordinator, session_id=1)
                    with self.assertRaises(PermissionError):
                        driver(policy, config_dir=private)
                    identity.return_value = coordinator
                self.assertEqual(cli.call_count, 2)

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
                    CREATE TABLE branches(task_id, status, review_state, handback_state, write_scope);
                    CREATE TABLE final_acceptance_approvals(
                        task_id, request_id, used, state, created_at, expires_at, statement_expires_at);
                """)
                rejected, expired, ready, done = (f"T-20261129-123456-{i:06x}" for i in range(4))
                for task in (rejected, expired, ready, done):
                    db.execute("INSERT INTO tasks VALUES(?, 'real', ?, 'reviewed', 'none')",
                               (task, "accepted" if task == done else ""))
                    db.executemany("INSERT INTO branches VALUES(?, 'reviewed','accepted','final',?)",
                                   [(task, "scope:merge"), (task, "scope:branch")])
                    db.execute("INSERT INTO branches VALUES(?, 'pending','pending','','scope:readonly')", (task,))
                db.execute("INSERT INTO final_acceptance_approvals VALUES(?, 'reject', 0, 'rejected', 1, ?, NULL)",
                           (rejected, time.time() + 60))
                db.execute("INSERT INTO final_acceptance_approvals VALUES(?, 'expire', 0, 'approved', 2, ?, ?)",
                           (expired, time.time() + 60, time.time() - 1))
            op = {"op": "accept_ready"}
            with patch("trisession.shared_final.shared_final_summary_from_snapshot") as summary:
                self.assertEqual(service._production_accept_ready(op, signer), {"ok": True, "taskId": ready, "taskIds": [ready]})
                self.assertEqual(summary.call_args.args[1], ready)
                summary.side_effect = ValueError("a message is awaiting readback")
                self.assertEqual(service._production_accept_ready(op, signer), {"ok": True, "taskId": "", "taskIds": []})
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
