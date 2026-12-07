"""Murphy's-law tests for V2.3.3 host-restart survival and orphan lease recovery."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from scripts import desktop_supervisor
from trisession import dispatch_pool, headless_coordinator, pool_runtime, task_stop_closeout
from trisession.core import canonical, digest, utcnow

REPO_ROOT = Path(__file__).resolve().parents[1]


class DesktopSupervisorUnitTests(unittest.TestCase):
    def test_validate_production_root_enforces_programdata_and_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid = Path(tmp) / "TeamUpR9SixProd-a1b2c3d4"
            valid.mkdir()
            bad_tag = Path(tmp) / "TeamUpR9SixProd-nothexzz"
            bad_tag.mkdir()
            with patch.dict(os.environ, {"ProgramData": tmp}):
                root, tag = desktop_supervisor._validate_production_root(str(valid))
                self.assertEqual(root.resolve(), valid.resolve())
                self.assertEqual(tag, "a1b2c3d4")
                with self.assertRaises(ValueError):
                    desktop_supervisor._validate_production_root(str(bad_tag))
                with self.assertRaises(ValueError):
                    desktop_supervisor._validate_production_root(str(Path(tmp) / "other"))

    def test_managed_child_backoff_reset_and_console_gating(self):
        child = desktop_supervisor._ManagedChild("headless", ["python", "-V"], REPO_ROOT, True)
        fake_proc = MagicMock()
        fake_proc.poll.return_value = 1
        with patch.object(desktop_supervisor.subprocess, "Popen", return_value=fake_proc) as popen:
            # Inactive console session must NOT spawn headless child
            child.ensure(100.0, console_active=False)
            self.assertEqual(popen.call_count, 0)

            # Active console spawns immediately
            child.ensure(100.0, console_active=True)
            self.assertEqual(popen.call_count, 1)

            # Immediate crash schedules 2s backoff
            child.ensure(101.0, console_active=True)
            self.assertIsNone(child.proc)
            self.assertAlmostEqual(child.next_start_at, 103.0)
            child.ensure(102.5, console_active=True)
            self.assertEqual(popen.call_count, 1)

            # Spawns again after backoff, then stays healthy >= 60s -> resets backoff to 0
            fake_proc.poll.return_value = None
            child.ensure(103.5, console_active=True)
            self.assertEqual(popen.call_count, 2)
            child.ensure(170.0, console_active=True)
            self.assertEqual(child.backoff_idx, 0)

    def test_require_medium_desktop_session_rejects_elevated_and_session0(self):
        bad_elevated = SimpleNamespace(
            source="windows_process_token", identity_complete=True,
            integrity_level="High", elevated=True, is_admin=True, ui_access=False, session_id=1,
        )
        bad_session0 = SimpleNamespace(
            source="windows_process_token", identity_complete=True,
            integrity_level="Medium", elevated=False, is_admin=False, ui_access=False, session_id=0,
        )
        good_medium = SimpleNamespace(
            source="windows_process_token", identity_complete=True,
            integrity_level="Medium", elevated=False, is_admin=False, ui_access=False, session_id=2,
        )
        with patch.object(desktop_supervisor, "get_current_windows_token_identity", return_value=bad_elevated):
            with self.assertRaises(ValueError):
                desktop_supervisor._require_medium_desktop_session()
        with patch.object(desktop_supervisor, "get_current_windows_token_identity", return_value=bad_session0):
            with self.assertRaises(ValueError):
                desktop_supervisor._require_medium_desktop_session()
        with patch.object(desktop_supervisor, "get_current_windows_token_identity", return_value=good_medium):
            self.assertEqual(desktop_supervisor._require_medium_desktop_session(), 2)


class DispatchPoolInterruptedRecoveryTests(unittest.TestCase):
    def _make_pool_db(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE attempts (task_id TEXT, role TEXT, attempt_no TEXT, state TEXT, "
            "write_state TEXT, worktree_json TEXT, native_delivery_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE branches (task_id TEXT, role TEXT, current_attempt TEXT, status TEXT, "
            "review_state TEXT, handback_state TEXT)"
        )
        conn.execute(
            "CREATE TABLE receipts (receipt_id TEXT, task_id TEXT, role TEXT, attempt_no TEXT, "
            "source TEXT, kind TEXT, state TEXT, handback_id TEXT, artifacts_json TEXT, content_sha256 TEXT)"
        )
        approved = {
            "mode": "dynamic_pool",
            "leadRole": "antigravity",
            "rescueByLead": True,
            "allowPartialAcceptance": True,
            "baseCommit": "1" * 40,
            "cards": [{
                "cardId": "card-1",
                "title": "Test card",
                "summary": "Do work",
                "paths": ["src/a.py"],
                "eligibleRoles": ["opencode", "dsh"],
                "maxAttempts": 3,
            }],
        }
        conn.execute("BEGIN IMMEDIATE")
        dispatch_pool.initialize(conn, "T-parent", approved)
        conn.commit()
        return conn, approved

    def _run_attempt(self, conn, approved, role, run_idx, *, reason=None, verified_no_changes=False):
        run_key = digest(f"run-{run_idx}")
        exec_id = f"T-20261206-14{run_idx:04d}-abcdef"
        conn.execute("BEGIN IMMEDIATE")
        item = dispatch_pool.allocate(conn, "T-parent", approved, role, run_key, online_roles={"opencode", "dsh", "antigravity"})
        self.assertIsNotNone(item)
        dispatch_pool.bind_execution(conn, "T-parent", approved, role, run_key, exec_id)
        if reason is None:
            commit = "2" * 40
            hb_id = f"R-{run_idx:016x}"
            rv_id = f"R-{(run_idx + 1000):016x}"
            lease = {"source": "headless_cli_job", "state": "finished", "run": run_key}
            wt = {"commit": commit, "base": "1" * 40, "execution_origin": "headless_cli"}
            conn.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
                (exec_id, role, "1", "handed_back", "stopped", canonical(wt), canonical(lease)),
            )
            conn.execute(
                "INSERT INTO branches VALUES (?,?,?,?,?,?)",
                (exec_id, role, "1", "reviewed", "accepted", "final"),
            )
            conn.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
                (hb_id, exec_id, role, "1", "real", "handback", "accepted", None,
                 json.dumps([{"sha256": "5" * 64}]), "3" * 64),
            )
            conn.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rv_id, exec_id, role, "1", "real", "review", "accepted", hb_id, "[]", "4" * 64),
            )
            outcome = dispatch_pool.record_outcome(
                conn, "T-parent", approved, role, run_key,
                verified_sealed=True, commit=commit, receipt_id=hb_id,
            )
        else:
            lease = {
                "source": "headless_cli_job",
                "state": "failed",
                "run": run_key,
                "interruptedRecovery": reason == "headless_runner_interrupted",
                "diagnostic": {"reasonCode": reason},
            }
            conn.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
                (exec_id, role, "1", "stopped", "stopped", "{}", canonical(lease)),
            )
            outcome = dispatch_pool.record_outcome(
                conn, "T-parent", approved, role, run_key,
                verified_sealed=True, verified_no_changes=verified_no_changes, reason=reason,
            )
        conn.commit()
        return outcome

    def test_interrupted_recovery_refunds_attempt_without_cooldown_and_caps_dirty_loops(self):
        conn, approved = self._make_pool_db()
        # Burn attempts 1 and 2 on real rework failures so card is now on attempt 2 (next allocate -> 3/3)
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 1, reason="headless_timed_out", verified_no_changes=False), "queued")
        self.assertEqual(self._run_attempt(conn, approved, "dsh", 2, reason="headless_timed_out", verified_no_changes=False), "queued")

        # Dirty host interrupt #1 -> refunded to attempt 2, state queued, NO role cooldown!
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 3, reason="headless_runner_interrupted", verified_no_changes=False), "queued")
        attempt_val = conn.execute("SELECT attempt FROM dispatch_pool_cards WHERE card_id='card-1'").fetchone()[0]
        self.assertEqual(attempt_val, 2)
        _, cooling, _ = dispatch_pool._retry_history(conn, "T-parent")
        self.assertNotIn("opencode", cooling)

        # Clean worktree host interrupt -> infra_retry=1, refunded to attempt 2
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 4, reason="headless_runner_interrupted", verified_no_changes=True), "queued")
        attempt_val = conn.execute("SELECT attempt FROM dispatch_pool_cards WHERE card_id='card-1'").fetchone()[0]
        self.assertEqual(attempt_val, 2)

        # Coordinator-only restart (dirty #2) -> refunded to attempt 2 (reaches cap of 2)
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 5, reason="headless_coordinator_interrupted", verified_no_changes=False), "queued")
        # Dirty interrupt #3 on attempt 3/3 -> exceeds _MAX_INTERRUPTED_RECOVERIES (2), fails exhausted
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 6, reason="headless_runner_interrupted", verified_no_changes=False), "failed_exhausted")

        # A new pool never launches a second rescue after a stopped rescue round.
        self.assertEqual(self._run_attempt(conn, approved, "antigravity", 7, reason="headless_runner_interrupted",
                                           verified_no_changes=False), "rescue_failed")
        conn.execute("BEGIN IMMEDIATE")
        self.assertIsNone(dispatch_pool.allocate(conn, "T-parent", approved, "antigravity", "a" * 64))
        self.assertTrue(dispatch_pool.projection(conn, "T-parent", approved)["terminal"])
        conn.rollback()

        # Older releases refunded an interrupted rescue. Seed that historical
        # state and complete its second rescue to verify legacy final readback.
        conn.execute("UPDATE dispatch_pool_runs SET outcome_state='queued' WHERE rescue=1")
        conn.execute("UPDATE dispatch_pool_cards SET state='failed_exhausted',role='opencode' WHERE card_id='card-1'")
        conn.commit()
        with patch.object(dispatch_pool, "_rescue_attempted", return_value=set()):
            self.assertEqual(self._run_attempt(conn, approved, "antigravity", 8, reason=None), "rescued_passed")
        conn.execute("BEGIN")
        material = dispatch_pool.final_material(conn, "T-parent", approved)
        conn.rollback()
        self.assertEqual(material["cards"][0]["state"], "rescued_passed")

    def test_final_material_passes_after_clean_and_dirty_worker_interrupts(self):
        conn, approved = self._make_pool_db()
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 11, reason="headless_runner_interrupted", verified_no_changes=False), "queued")
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 12, reason="headless_runner_interrupted", verified_no_changes=True), "queued")
        self.assertEqual(self._run_attempt(conn, approved, "opencode", 13, reason=None), "passed")
        conn.execute("BEGIN")
        material = dispatch_pool.final_material(conn, "T-parent", approved)
        conn.rollback()
        self.assertEqual(material["cards"][0]["state"], "passed")
        self.assertTrue(material["runHistoryDigest"])


class OrphanReclamationUnitTests(unittest.TestCase):
    def _make_fake_service(self, *, phase="claimed", blocker="", lease_runner="1" * 32,
                           run_id=None, issued_at=None, seal_error=None):
        run_id = run_id or ("a" * 64)
        issued_at = time.time() - 30.0 if issued_at is None else issued_at
        lease = {
            "source": "headless_cli_job",
            "state": "issued",
            "run": run_id,
            "desktopSession": 1,
            "deadline": time.time() + 1800,
            "poolCardId": "w2-electron-slim",
            "runnerInstanceId": lease_runner,
            "issuedAt": issued_at,
        }
        attempt = {
            "task_id": "T-20261206-140000-123456",
            "role": "opencode",
            "attempt_no": "1",
            "state": phase,
            "write_state": "open",
            "worktree_json": json.dumps({"dispatch_mode": "manual_wake", "execution_origin": "headless_cli"}),
            "native_delivery_json": canonical(lease),
        }
        acl = MagicMock()
        if seal_error:
            acl.verify.side_effect = seal_error
        svc = MagicMock()
        svc.store.rows.return_value = [attempt]
        svc.branch.return_value = {"blocker": blocker}
        svc._manual_worktree_acl.return_value = (Path("C:/fake/wt"), acl, (1, 2))
        svc._load_deployment.return_value = (None, None)
        svc._record.side_effect = lambda event, rows, **kw: rows["attempts"]
        svc._headless_run_heartbeats = {}
        return svc, attempt, acl, run_id

    def test_reclaim_respects_grace_window_and_fails_closed_when_writer_open(self):
        svc, _, acl, run_id = self._make_fake_service(phase="claimed", lease_runner="1" * 32)
        svc._headless_run_heartbeats[run_id] = time.monotonic() - 5.0  # Active heartbeat 5s ago
        # Different runner arrives within 15s grace -> MUST NOT steal active lease
        self.assertEqual(
            headless_coordinator.reclaim_orphaned_leases(
                svc, role="opencode", runner_instance_id="2" * 32, desktop_session=1,
            ),
            0,
        )

        # Past 15s grace, but open write handle remains -> MUST fail closed
        svc._headless_run_heartbeats[run_id] = time.monotonic() - 20.0
        acl.verify.side_effect = PermissionError("open handle")
        self.assertEqual(
            headless_coordinator.reclaim_orphaned_leases(
                svc, role="opencode", runner_instance_id="2" * 32, desktop_session=1,
            ),
            0,
        )

        # Once writer handle is closed -> reclaims cleanly and marks runner_interrupted_sealed
        acl.verify.side_effect = None
        self.assertEqual(
            headless_coordinator.reclaim_orphaned_leases(
                svc, role="opencode", runner_instance_id="2" * 32, desktop_session=1,
            ),
            1,
        )
        recorded_attempt = svc._hold_manual_worktree.call_args.args[0]
        self.assertEqual(svc._hold_manual_worktree.call_args.kwargs["reason_code"], "headless_runner_interrupted")
        recorded_lease = json.loads(recorded_attempt["native_delivery_json"])
        self.assertTrue(task_stop_closeout.runner_interrupted_sealed(recorded_lease))

    def test_reclaim_post_reboot_needs_verification_and_stale_heartbeat(self):
        # Post-reboot held worktree (needs_verification + headless_coordinator_interrupted) reclaims immediately
        # even across a desktop session ID change (Session 1 -> Session 2) and across roles (role=None)
        svc, _, _, _ = self._make_fake_service(
            phase="needs_verification", blocker="headless_coordinator_interrupted",
            lease_runner="1" * 32, issued_at=time.time() - 2.0,
        )
        self.assertEqual(
            headless_coordinator.reclaim_orphaned_leases(
                svc, role=None, runner_instance_id="2" * 32, desktop_session=2,
            ),
            1,
        )

        # Stale >= 180s heartbeat with NO replacement runner reclaims BOTH claimed and needs_verification
        svc2, _, _, run_id2 = self._make_fake_service(phase="claimed", lease_runner="1" * 32)
        svc2._headless_run_heartbeats[run_id2] = time.monotonic() - 185.0
        self.assertEqual(headless_coordinator.reclaim_orphaned_leases(svc2), 1)

        svc3, _, _, _ = self._make_fake_service(
            phase="needs_verification", blocker="headless_coordinator_interrupted",
            lease_runner="1" * 32, issued_at=time.time() - 185.0,
        )
        self.assertEqual(headless_coordinator.reclaim_orphaned_leases(svc3), 1)

        # expire() recovers crash window where state='claimed' already has runner_interrupted_sealed(lease)
        svc4, attempt4, _, _ = self._make_fake_service(phase="claimed", lease_runner="1" * 32)
        attempt4["native_delivery_json"] = canonical({
            "source": "headless_cli_job", "state": "failed", "run": "a" * 64,
            "interruptedRecovery": True, "diagnostic": {"reasonCode": "headless_runner_interrupted"},
        })
        headless_coordinator.expire(svc4)
        self.assertTrue(svc4._hold_manual_worktree.called)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 syntax check")
    def test_powershell_scripts_parse_cleanly_and_keep_medium_il_boundary(self):
        from trisession import ops_engine

        self.assertEqual(
            ops_engine._classify_component("python.exe", "python.exe desktop_supervisor.py --root x", "", False),
            ("desktop_supervisor", "stop_plugin_components"),
        )
        install_ps = (REPO_ROOT / "scripts" / "TeamUpProductionInstall.ps1").read_text(encoding="utf-8")
        self.assertIn("function New-TeamUpDesktopTask", install_ps)
        self.assertIn("$definition.Principal.RunLevel = 0", install_ps)
        self.assertIn("RegisterTaskDefinition('TeamUpDesktop'", install_ps)
        ops_ps = (REPO_ROOT / "scripts" / "TeamUpOps.ps1").read_text(encoding="utf-8")
        self.assertIn("'desktop_supervisor'", ops_ps)
        ctl_ps = (REPO_ROOT / "scripts" / "TeamUpServiceControl.ps1").read_text(encoding="utf-8")
        self.assertIn("$normExp = ' ' + $headlessArgs.Replace('\"', '')", ctl_ps)
        self.assertIn("$principal.RunLevel -eq 0", ctl_ps)
        self.assertIn("if ($null -eq $item -or $null -eq $item.ProcessId) { continue }", ctl_ps)

        for rel in (
            "scripts/TeamUpProductionInstall.ps1",
            "scripts/Start-SixHostSharedPilot.ps1",
            "scripts/TeamUpOps.ps1",
            "scripts/TeamUpServiceControl.ps1",
        ):
            full = str(REPO_ROOT / rel)
            proc = subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"$e=$null; [System.Management.Automation.Language.Parser]::ParseFile('{full}', [ref]$null, [ref]$e) | Out-Null; exit $e.Count",
                ],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"PS 5.1 parse error in {rel}: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
