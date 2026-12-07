import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

from scripts import headless_desktop as desktop
from trisession import headless_coordinator as coordinator, pool_runtime, verifier_runner, verify_hooks
from trisession.admin_auth import directory_physical_identity
from trisession.core import DomainError, digest
from trisession.dispatch_spec import DispatchSpecError, normalize_dispatch_pool
from trisession.headless_job import HeadlessProcessResult

import test_dispatch_pool as pool_fixture
import test_headless_desktop as desktop_fixture


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "attempts" / ("d" * 32)
        self.workspace.mkdir(parents=True)
        (self.root / "zcode-profile").mkdir()
        identity = directory_physical_identity(str(self.workspace))
        self.run_spec = {
            "workspace": str(self.workspace),
            "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])],
            "id": "b" * 64,
            "taskId": "T-POOL-TEST",
            "poolCardId": "test-card",
            "timeoutSeconds": 2100,
            "deadline": time.time() + 2280,
            "allowTimeoutSalvage": True,
            "verifyMaterial": {"configSha256": "c" * 64},
            "maxReworkTurns": 2,
        }
        self.enterContext(patch.object(desktop, "verified_cli", return_value=desktop_fixture.fixture_cli("agy")))
        self.hooks = self.enterContext(patch.object(verify_hooks, "run_lease_verify_hooks"))
        self.failure = {
            "configured": True, "ok": False, "blockedHandback": True, "reasonCode": "verify_hook_failed",
            "checks": [{"name": "card-verify-1", "required": True, "ok": False, "exitCode": 1,
                        "outputPreview": "bad result\napi_key=sk-abcdefghijklmnopqrstuvwx\n"
                                         "File C:\\Users\\Private\\test.py\n\x1b[33mfix needed\x1b[0m"}],
        }
        self.success = {
            "configured": True, "ok": True, "blockedHandback": False,
            "configSha256": "c" * 64, "passedCount": 1, "requiredPassedCount": 1, "worktreeSha256": "a" * 64,
            "checks": [{"ok": True, "required": True}],
        }

    def test_timeout_limits_preserve_default_and_freeze_explicit_value(self):
        card = pool_fixture.definition("test-card", ["opencode"], "test/")
        self.assertNotIn("timeoutSeconds", normalize_dispatch_pool({"cards": [card]})["cards"][0])
        for value in (300, 2700):
            with self.subTest(value=value):
                normalized = normalize_dispatch_pool({"cards": [{**card, "timeoutSeconds": value}]})["cards"][0]
                self.assertEqual(normalized["timeoutSeconds"], value)
        for value in (True, None, "300", 299, 2701, 300.0):
            with self.subTest(value=value), self.assertRaisesRegex(DispatchSpecError, "^bad_card_timeout$"):
                normalize_dispatch_pool({"cards": [{**card, "timeoutSeconds": value}]})

    def test_per_role_output_limits(self):
        for role in ("codex", "opencode", "antigravity", "zcode", "kimicode"):
            run_spec = {**self.run_spec, "cliPinDigest": digest({})}
            with (self.subTest(role=role), patch.object(desktop, "command", return_value=["exe"]),
                  patch.object(desktop, "run_headless_process",
                               return_value=HeadlessProcessResult("output_limit", 1, b"", b"")) as launch):
                got = desktop.run_job(role, {}, self.root, run_spec, threading.Event(), allow_opt_in=True)
                self.assertEqual(got["outcome"], "output_limit", got)
                kwargs = launch.call_args.kwargs
                self.assertAlmostEqual(kwargs["timeout"], 2100, delta=5)
                if role in ("codex", "opencode"):
                    self.assertNotIn("output_limit", kwargs)
                else:
                    self.assertEqual(kwargs["output_limit"], 64 * 1024 * 1024)

    def test_codex_pool_keeps_session_only_when_rework_can_resume(self):
        run = {**self.run_spec, "poolTakeRequest": "a" * 64}
        launch = desktop.command("codex", Path("codex.exe"), self.workspace, run)
        self.assertNotIn("--ephemeral", launch)
        self.assertIn('windows.sandbox="mxc"', launch)
        self.assertIn("--ephemeral", desktop.command("codex", Path("codex.exe"), self.workspace,
                                                     {**run, "maxReworkTurns": 1}))
        followup = {**run, "resumeSessionId": "existing-session", "resumeTaskId": run["taskId"],
                    "resumeWorkspace": run["workspace"], "resumeTurns": 1}
        self.assertEqual(desktop.command("codex", Path("codex.exe"), self.workspace, followup)[1:3],
                         ["exec", "resume"])

    def test_context_uses_measured_ratio_instead_of_transcript_estimate(self):
        raw = json.dumps({"usage": {"input_tokens": 2500, "context_window": 10000}}).encode()
        self.assertEqual(desktop._measure_worker_context_ratio(raw, 180000), 0.25)
        self.assertLess(desktop._measure_worker_context_ratio(b"{}", 1200), 0.70)

    def test_same_session_rework_and_final_failure_diagnostic(self):
        self.run_spec.pop("allowTimeoutSalvage")
        # Frame overhead alone used to force a cold restart even with low usage.
        stdout = json.dumps({"status": "SUCCESS", "conversation_id": "same-session",
                             "transport_padding": "x" * 200000}).encode()
        for second in (self.success, self.failure):
            with (self.subTest(second_passes=second is self.success),
                  patch.object(desktop, "run_headless_process",
                               return_value=HeadlessProcessResult("exited", 0, stdout, b"")) as launch):
                self.hooks.side_effect = [self.failure, second]
                receipt = desktop.run_job("antigravity", {}, self.root, self.run_spec, threading.Event())
                self.assertEqual(launch.call_count, 2)
                argv = launch.call_args.args[0]
                self.assertEqual(argv[argv.index("--conversation") + 1], "same-session")
                prompt = argv[argv.index("--print") + 1]
                self.assertIn("card-verify-1", prompt)
                self.assertIn("fix needed", prompt)
                self.assertNotIn("sk-abc", prompt)
                self.assertNotIn("Private", prompt)
                self.assertTrue(coordinator._result_valid(receipt))
                if second is self.success:
                    self.assertEqual(receipt["outcome"], "completed")
                    self.assertEqual(receipt["reworkTurns"], 2)
                    self.assertNotIn("verifyFailure", receipt)
                else:
                    self.assertEqual(receipt["reasonCode"], "verify_hook_failed")
                    failure = coordinator._result_diagnostic(receipt)["verifyFailure"]
                    self.assertEqual(failure["exitCode"], 1)
                    self.assertIn("fix needed", failure["outputPreview"])
                    self.assertNotIn("\x1b", failure["outputPreview"])
                    self.assertNotIn("Private", failure["outputPreview"])

    def test_timeout_salvage_requires_real_change_explicit_commands_and_all_checks(self):
        for scenario in ("passed", "failed", "cancelled", "unchanged", "baseline-only", "optional-failed"):
            with self.subTest(scenario=scenario):
                target = self.workspace / "artifact.txt"
                target.unlink(missing_ok=True)
                stop = threading.Event()
                run_spec = dict(self.run_spec)
                if scenario == "baseline-only":
                    run_spec.pop("allowTimeoutSalvage")
                self.hooks.return_value = (
                    self.failure if scenario == "failed" else
                    {**self.success, "checks": [{"required": False, "ok": False}]}
                    if scenario == "optional-failed" else self.success
                )
                self.hooks.reset_mock()

                def launch(*args, **kwargs):
                    if scenario != "unchanged":
                        target.write_text("safe change", encoding="utf-8")
                    if scenario == "cancelled":
                        stop.set()
                    return HeadlessProcessResult("timeout", 1, b"", b"")

                with patch.object(desktop, "run_headless_process", side_effect=launch):
                    result = desktop.run_job("antigravity", {}, self.root, run_spec, stop)
                self.assertTrue(coordinator._result_valid(result), result)
                if scenario == "passed":
                    self.assertEqual(result["outcome"], "completed")
                    self.assertIs(result["salvagedAfterTimeout"], True)
                    self.assertEqual(result["sessionSha256"], hashlib.sha256(("salvaged:" + "b" * 64).encode()).hexdigest())
                    forged = dict(result)
                    forged.pop("verifyRunId")
                    self.assertFalse(coordinator._result_valid(forged))
                    self.assertLessEqual(self.hooks.call_args.kwargs["deadline_mono"] - time.monotonic(), 120)
                else:
                    self.assertEqual(result["outcome"], "cancelled" if scenario == "cancelled" else "timed_out")
                    self.assertNotIn("salvagedAfterTimeout", result)
                    if scenario in ("failed", "optional-failed"):
                        self.assertIn("verifyFailure", result)
                    if scenario in ("cancelled", "unchanged", "baseline-only"):
                        self.hooks.assert_not_called()

    def test_coordinator_advances_salvage_without_original_worker_poll(self):
        run = {"source": "headless_cli_job", "run": "a" * 64, "state": "issued", "salvageVerifierLeaseId": "nv-1"}
        attempt = {"state": "needs_verification", "native_delivery_json": json.dumps(run),
                   "worktree_json": json.dumps({"execution_origin": "headless_cli"})}
        service = SimpleNamespace(store=MagicMock())
        service.store.rows.return_value = [attempt]
        with (patch.object(coordinator, "reclaim_orphaned_leases"),
              patch.object(coordinator, "advance_salvage") as advance):
            coordinator.expire(service, {"deployment_id": "test"})
        advance.assert_called_once_with(service, {"deployment_id": "test"}, attempt, run)

    def test_independent_verifier_claim_cannot_extend_salvage_deadline(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE attempts(task_id,role,attempt_no,native_delivery_json)")
            cutoff = 1780000000.0
            db.execute("INSERT INTO attempts VALUES ('T-old','zcode','1',?)", (json.dumps({
                "salvageVerifierLeaseId": "nv-match",
                "deadline": cutoff + verifier_runner.STOP_GRACE + verifier_runner.SALVAGE_CLOSEOUT_GRACE,
            }),))
            claimed = datetime.fromtimestamp(cutoff - 5, timezone.utc).isoformat()
            self.assertEqual(verifier_runner._verify_deadline(db, "nv-match", claimed, "T-old", "zcode", "1"), cutoff)
            self.assertGreater(verifier_runner._verify_deadline(db, "nv-other", claimed, "T-old", "zcode", "1"), cutoff)

    def test_salvage_drains_verifier_before_retiring_and_preserves_real_stop_reason(self):
        run = {"source": "headless_cli_job", "state": "issued", "run": "a" * 64,
               "salvageVerifierLeaseId": "nv-1", "deadline": time.time() + 30,
               "result": {"verifyConfigSha256": "c" * 64, "verifyWorktreeSha256": "d" * 64}}
        attempt = {"task_id": "leaf", "role": "zcode", "attempt_no": "1", "state": "claimed"}
        dep = {"verifier_client_sid": "S-1-5-21-1-2-3-1009"}
        with closing(sqlite3.connect(":memory:")) as ledger:
            verifier_runner.ensure_table(ledger)
            ledger.execute(
                "INSERT INTO native_verify_leases VALUES "
                "('nv-1','leaf','zcode','1','','w','c','{}','1','2','run','claimed','{}','','')"
            )
            service = SimpleNamespace(store=Mock())
            service.store.connect.return_value = ledger
            service.store.row.side_effect = lambda table, task_id: {
                "status": "paused" if task_id == "parent" else "dispatched", "cancel_state": "none",
            }
            acl = Mock()
            service._manual_worktree_acl = Mock(return_value=(self.workspace, acl, (1, 2)))
            with (patch.object(coordinator, "_active", return_value=False),
                  patch.object(pool_runtime, "linked_run", return_value=("parent",)),
                  patch.object(coordinator, "_finish_salvage_failure", return_value={"state": "blocked"}) as fail,
                  patch.object(verifier_runner, "get_finished_lease", return_value=None)):
                expired = {**run, "deadline": time.time() - 1}
                self.assertEqual(coordinator.advance_salvage(service, dep, attempt, expired)["state"], "verifying")
                fail.assert_not_called()
                acl.revoke_sid.assert_not_called()

                ledger.execute("UPDATE native_verify_leases SET state='pending'")
                self.assertEqual(coordinator.advance_salvage(service, dep, attempt, run)["state"], "verifying")
                acl.revoke_sid.assert_not_called()
                acl.revoke_sid.side_effect = PermissionError("temporary sharing conflict")
                self.assertEqual(coordinator.advance_salvage(service, dep, attempt, expired)["state"], "verifying")
                self.assertEqual(ledger.execute("SELECT state FROM native_verify_leases").fetchone()[0], "pending")
                fail.assert_not_called()
                acl.revoke_sid.side_effect = None
                coordinator.advance_salvage(service, dep, attempt, expired)
                acl.verify.assert_called_once_with(self.workspace, writable=False, expected_root=(1, 2),
                                                   require_no_write_handles=True)
                self.assertEqual(ledger.execute("SELECT state FROM native_verify_leases").fetchone()[0], "rejected")
                self.assertEqual(fail.call_args.args[-1], "headless_timed_out")

                ledger.execute("UPDATE native_verify_leases SET state='finished', result_json=?", ('{"passed":true}',))
                coordinator.advance_salvage(service, dep, attempt, {**expired, "salvageCoordinatorInterrupted": True})
                self.assertEqual(fail.call_args.args[-1], "headless_coordinator_interrupted")
                service.store.row.return_value = {"cancel_reason": "pool_card_retry_requested"}
                service.store.row.side_effect = None
                self.assertEqual(coordinator.advance_salvage(service, dep, attempt, run)["state"], "blocked")
                self.assertEqual(fail.call_args.args[-1], "pool_card_retry_requested")

    def test_completed_salvage_cleans_caller_after_domain_failure_is_persisted(self):
        run = {"source": "headless_cli_job", "state": "issued", "run": "a" * 64,
               "salvageVerifierLeaseId": "nv-1", "deadline": time.time() + 30,
               "result": {"verifyConfigSha256": "c" * 64, "verifyWorktreeSha256": "d" * 64}}
        attempt = {"task_id": "leaf", "role": "zcode", "attempt_no": "1", "state": "claimed"}
        verdict = '{"passed":true,"verifyPassedCount":1}'
        with closing(sqlite3.connect(":memory:")) as ledger:
            verifier_runner.ensure_table(ledger)
            ledger.execute(
                "INSERT INTO native_verify_leases VALUES "
                "('nv-1','leaf','zcode','1','','w','c','{}','1','2','run','finished',?,'','')", (verdict,)
            )
            service = SimpleNamespace(store=Mock(), attempt=Mock(), _medium_dsh_sid="medium",
                                      _current_desktop_session=lambda: 1, _headless_salvage_callers={run["run"]: object()})
            service.store.connect.return_value = ledger
            service.store.row.return_value = {}
            service.attempt.return_value = {"native_delivery_json": json.dumps({**run, "state": "failed"})}
            receipt = {"lease_id": "nv-1", "material_json": '{"checks":[{}]}'}
            with (patch.object(coordinator, "_active", return_value=True),
                  patch.object(verifier_runner, "get_finished_lease", return_value=receipt),
                  patch.object(coordinator, "require_medium_dsh"),
                  patch.object(coordinator, "_headless_runtime_for", return_value=object()),
                  patch.object(coordinator, "_finish", side_effect=DomainError("headless_handback_unverified", "fixture"))):
                self.assertEqual(coordinator.advance_salvage(service, {}, attempt, run),
                                 {"ok": True, "state": "blocked", "code": "headless_handback_unverified"})
                self.assertEqual(service._headless_salvage_callers, {})

    def test_verify_failure_payload_is_byte_bounded_and_refuses_sensitive_fields(self):
        raw = {"checks": [{"name": "verify", "required": True, "ok": False, "exitCode": 0,
                           "outputPreview": "警" * 600}]}
        failure = verify_hooks.verify_failure_from_checks(raw)
        self.assertTrue(verify_hooks.valid_verify_failure(failure))
        self.assertLessEqual(len(json.dumps(failure, ensure_ascii=False, separators=(",", ":")).encode()), 2800)
        for value in ({**failure, "unexpected": True}, {**failure, "outputPreview": "x\x00y"},
                      {**failure, "outputPreview": r"\\server\share\private"},
                      {**failure, "exitCode": True}):
            self.assertFalse(verify_hooks.valid_verify_failure(value))

    def test_dsh_watcher_ignores_successfully_echoed_acl_diagnostics(self):
        sample = "Error: sandbox-local: windows-acl workspace grant failed: Win32Error: 5"
        successful = {"type": "tool_result", "status": "success", "output": sample}
        failed = {**successful, "status": "failed", "is_error": True}
        for event, expected in ((successful, False), (failed, True)):
            result = HeadlessProcessResult("exited", 0, (json.dumps(event) + "\n").encode(), b"")
            self.assertEqual(desktop._dsh_acl_failure(result), expected)
        self.assertFalse(desktop._dsh_acl_failure(HeadlessProcessResult("exited", 0xC0000142, b"", b"")))

    def test_dsh_cooldown_skips_allocation_and_only_matches_same_cli(self):
        identity = {"cliSha256": "b" * 64, "cliVersion": "1.2.3", "cliIdentityDigest": "a" * 64,
                    "trustMode": "pinned_sha256"}
        upgraded = {**identity, "cliVersion": "1.2.4"}
        service = SimpleNamespace(_production_mode=True, store=MagicMock())
        with patch.object(coordinator.time, "monotonic", return_value=100):
            lease = {"cliIdentity": identity}
            # A failed start without an identity cannot quarantine DSH.
            coordinator._remember_dsh_sandbox_failure(service, "dsh", lease, {}, "headless_sandbox_failed")
            self.assertFalse(coordinator.dsh_sandbox_degraded(service, identity))
            coordinator._remember_dsh_sandbox_failure(service, "dsh", lease, lease, "headless_sandbox_failed")
            self.assertFalse(coordinator.dsh_sandbox_degraded(service, identity))
            coordinator._remember_dsh_sandbox_failure(
                service, "dsh", lease, {**lease, "dshSandboxAclFailed": True}, "headless_sandbox_failed",
            )
            self.assertTrue(coordinator.dsh_sandbox_degraded(service, identity))
            service._headless_cli_identities = {"dsh": (100, identity)}
            self.assertEqual(coordinator.dsh_sandbox_status(service, "dsh"),
                             {"sandboxDegraded": True, "degradedReason": "dsh_windows_sandbox_degraded"})
            self.assertFalse(coordinator.dsh_sandbox_degraded(service, upgraded))
            self.assertEqual(pool_runtime.prepare_take(service, {}, "dsh", "request", identity), "request")
            self.assertEqual(service.store.connect.return_value.__enter__.return_value.execute.call_count, 1)
        with patch.object(coordinator.time, "monotonic", return_value=1900):
            self.assertFalse(coordinator.dsh_sandbox_degraded(service, identity))
