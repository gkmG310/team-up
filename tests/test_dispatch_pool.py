import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from trisession.dispatch_pool import allocate, bind_execution, final_material, initialize, projection, public_timeline, record_outcome
from trisession.dispatch_spec import normalize_dispatch_pool
from trisession.lead_router import compute_blueprint_digest


def definition(card_id, roles, path, *, limit=3):
    return {"cardId": card_id, "title": card_id, "eligibleRoles": roles, "paths": [path],
            "summary": "Implement the approved deliverable", "maxAttempts": limit}


class DispatchPoolTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger = Path(self.temp.name) / "test.sqlite3"
        self.conn = sqlite3.connect(self.ledger, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.approved = normalize_dispatch_pool({"cards": [
            definition("fast-first", ["dsh"], "fast/"),
            definition("slow-first", ["opencode", "dsh"], "slow/**"),
            definition("fast-next", ["dsh", "opencode"], "next/result.py"),
        ]}) | {"baseCommit": "c" * 40, "projectWorkspace": r"D:\fixture"}
        # Exercise the ledger joins with the same attempt, branch and receipt
        # fields as the protected coordinator. No physical seal is simulated here.
        self.conn.executescript(
            "CREATE TABLE attempts(task_id,role,attempt_no,state,write_state,worktree_json,native_delivery_json,"
            "created_at DEFAULT '2026-12-05T01:00:00Z',updated_at DEFAULT '2026-12-05T01:01:00Z');"
            "CREATE TABLE branches(task_id,role,current_attempt,status,review_state,handback_state);"
            "CREATE TABLE receipts(task_id,role,attempt_no,kind,state,source,receipt_id,handback_id,"
            "artifacts_json DEFAULT '[]',content_sha256 DEFAULT '',created_at DEFAULT '2026-12-05T01:00:00Z');"
        )
        self.conn.execute("BEGIN IMMEDIATE")
        initialize(self.conn, "test-pool", self.approved)
        self.conn.commit()

    def take(self, role, run, *, online=()):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            return allocate(self.conn, "test-pool", self.approved, role, run * 64, online_roles=online)
        finally:
            self.conn.commit()

    def finish(self, role, run, *, reason=None, sealed=True, unchanged=False):
        self.conn.execute("BEGIN IMMEDIATE")
        payload = {"reason": reason} if reason else {"commit": run * 40, "receipt_id": "R-" + run * 16}
        try:
            return record_outcome(self.conn, "test-pool", self.approved, role, run * 64,
                                  verified_sealed=sealed, verified_no_changes=unchanged, **payload)
        finally:
            self.conn.commit()

    def verified_handback(self, role, run):
        native = f"T-20261205-010100-{run * 6}"
        handback, review = "R-" + run * 16, "V-" + run * 16
        self.conn.execute("BEGIN IMMEDIATE")
        bind_execution(self.conn, "test-pool", self.approved, role, run * 64, native)
        worktree = {"commit": run * 40, "base": self.approved["baseCommit"], "execution_origin": "headless_cli"}
        self.conn.execute("INSERT INTO attempts (task_id,role,attempt_no,state,write_state,worktree_json,native_delivery_json) "
                          "VALUES (?,?,'1','handed_back','stopped',?,?)",
                          (native, role, json.dumps(worktree), json.dumps({"run": run * 64, "state": "finished"})))
        self.conn.execute("INSERT INTO branches VALUES (?,?,'1','reviewed','accepted','final')", (native, role))
        self.conn.execute("INSERT INTO receipts (task_id,role,attempt_no,kind,state,source,receipt_id,handback_id,"
                          "artifacts_json,content_sha256) VALUES (?,?,'1','handback','accepted','real',?,'',?,?)",
                          (native, role, handback, json.dumps([{"sha256": "d" * 64}]), "e" * 64))
        self.conn.execute("INSERT INTO receipts (task_id,role,attempt_no,kind,state,source,receipt_id,handback_id) "
                          "VALUES (?,?,'1','review','accepted','real',?,?)",
                          (native, role, review, handback))
        self.conn.commit()

    def stopped_failure(self, role, run, reason, *, write_state="stopped", runtime_ms=None):
        native = f"T-20261205-010100-{run * 6}"
        self.conn.execute("BEGIN IMMEDIATE")
        bind_execution(self.conn, "test-pool", self.approved, role, run * 64, native)
        delivery = {"run": run * 64, "state": "failed", "diagnostic": {"reasonCode": reason}}
        if runtime_ms is not None:
            delivery["result"] = {"runtimeMs": runtime_ms}
        self.conn.execute("INSERT INTO attempts (task_id,role,attempt_no,state,write_state,worktree_json,native_delivery_json) "
                          "VALUES (?,?,'1','needs_verification',?,'{}',?)",
                          (native, role, write_state, json.dumps(delivery)))
        self.conn.commit()

    def test_rescue_skips_invalid_hook_configuration_and_gives_lead_one_rescue(self):
        for index, role, reason in (
                ("c", "codex", "headless_no_project_changes"),
                ("d", "dsh", "verify_hook_config_invalid")):
            with self.subTest(role=role, reason=reason), self.conn:
                task = "fixture-" + index
                run = index * 64
                execution = "T-20261205-010100-" + index * 6
                approved = normalize_dispatch_pool({"rescueByLead": True, "cards": [
                    definition("only", [role], "fixture.py", limit=1),
                ]}) | {"baseCommit": "c" * 40}
                self.conn.execute("BEGIN IMMEDIATE")
                initialize(self.conn, task, approved)
                self.assertIsNotNone(allocate(self.conn, task, approved, role, run))
                bind_execution(self.conn, task, approved, role, run, execution)
                lease = {"run": run, "state": "failed", "diagnostic": {"reasonCode": reason}}
                self.conn.execute("INSERT INTO attempts (task_id,role,attempt_no,state,write_state,"
                                  "worktree_json,native_delivery_json) VALUES (?,?,'1','needs_verification',"
                                  "'stopped','{}',?)", (execution, role, json.dumps(lease)))
                self.assertEqual(record_outcome(self.conn, task, approved, role, run, verified_sealed=True,
                                                reason=reason), "failed_exhausted")
                rescue = allocate(self.conn, task, approved, "codex", "e" * 64)
                if reason == "verify_hook_config_invalid":
                    self.assertIsNone(rescue)
                    projected = projection(self.conn, task, approved)
                    self.assertTrue(projected["terminal"])
                    self.assertEqual(projected["cards"][0]["rescueSkippedReason"], reason)
                else:
                    self.assertEqual(rescue["state"], "rescuing")
                    rescued = "T-20261205-010100-eeeeee"
                    bind_execution(self.conn, task, approved, "codex", "e" * 64, rescued)
                    lease["run"] = "e" * 64
                    self.conn.execute("INSERT INTO attempts (task_id,role,attempt_no,state,write_state,"
                                      "worktree_json,native_delivery_json) VALUES (?,'codex','1','needs_verification',"
                                      "'stopped','{}',?)", (rescued, json.dumps(lease)))
                    self.assertEqual(record_outcome(self.conn, task, approved, "codex", "e" * 64,
                                                    verified_sealed=True, reason=reason), "rescue_failed")
                    self.assertIsNone(allocate(self.conn, task, approved, "codex", "f" * 64))
                    self.assertTrue(projection(self.conn, task, approved)["terminal"])

    def test_local_launch_failure_refunds_and_rotates_even_with_held_role(self):
        from unittest.mock import patch
        from datetime import datetime, timedelta, timezone

        self.assertEqual(self.take("dsh", "2")["cardId"], "fast-first")
        self.stopped_failure("dsh", "2", "headless_no_project_changes")
        self.assertEqual(self.finish("dsh", "2", reason="headless_no_project_changes"), "queued")
        self.assertEqual(self.take("dsh", "3")["cardId"], "fast-first")
        self.verified_handback("dsh", "3")
        self.finish("dsh", "3")
        self.assertEqual(self.take("opencode", "4")["cardId"], "slow-first")
        self.stopped_failure("opencode", "4", "headless_spawn_error", write_state="unknown")
        self.assertEqual(self.take("dsh", "5")["cardId"], "fast-next")
        self.stopped_failure("dsh", "5", "headless_cli_pin", runtime_ms=500)
        self.assertEqual(self.finish("dsh", "5", reason="headless_cli_pin", unchanged=True), "queued")
        self.conn.execute("CREATE TABLE tasks (task_id,status,created_at,updated_at)")
        self.conn.execute("INSERT INTO tasks VALUES ('test-pool','dispatched',?,?)",
                          ("2026-12-05T01:00:00Z", "2026-12-05T01:02:00Z"))
        timeline = public_timeline(self.conn, "test-pool", "TASK-00112233", self.approved)
        self.assertTrue(timeline["roleHealth"]["dsh"]["tripped"])
        self.assertIsNone(self.take("dsh", "6", online=("dsh", "opencode")))
        next_probe = (datetime.now(timezone.utc) + timedelta(seconds=16)).isoformat()
        with patch("trisession.dispatch_pool.utcnow", return_value=next_probe):
            card = self.take("dsh", "7", online=("dsh", "opencode"))
            self.assertEqual((card["cardId"], card["attempt"]), ("fast-next", 1))

    def test_next_card_does_not_wait_for_other_worker_and_replay_is_exact(self):
        self.assertIsNone(self.take("kimicode", "1"))
        first = self.take("dsh", "2")
        self.assertEqual(first["cardId"], "fast-first")
        self.assertIsNone(self.take("dsh", "3"))
        self.assertEqual(self.take("dsh", "2"), first)
        with self.assertRaisesRegex(ValueError, "pool_run_identity_changed"):
            self.take("opencode", "2")
        self.assertEqual(self.take("opencode", "4")["cardId"], "slow-first")
        self.verified_handback("dsh", "2")
        self.assertEqual(self.finish("dsh", "2"), "passed")
        self.assertEqual(self.take("dsh", "5")["cardId"], "fast-next")
        self.assertEqual(self.finish("dsh", "2"), "passed")
        self.assertIsNone(self.take("dsh", "2"))
        self.assertEqual(projection(self.conn, "test-pool", self.approved)["passedCount"], 1)

    def test_cancelled_timeline_keeps_passed_card_and_stops_pending_cards(self):
        self.take("dsh", "2")
        self.verified_handback("dsh", "2")
        self.finish("dsh", "2")
        self.take("opencode", "4")
        self.conn.execute("CREATE TABLE tasks (task_id,status,created_at,updated_at)")
        self.conn.execute("INSERT INTO tasks VALUES ('test-pool','cancelled',?,?)",
                          ("2026-12-05T01:00:00Z", "2026-12-05T01:02:00Z"))
        timeline = public_timeline(self.conn, "test-pool", "TASK-00112233", self.approved)
        self.assertTrue(timeline["terminal"])
        self.assertEqual((timeline["counts"]["green"], timeline["counts"]["running"], timeline["counts"]["unclaimed"]),
                         (1, 0, 0))
        self.assertEqual([card["status"] for card in timeline["cards"]],
                         ["passed", "blocked_non_retryable", "blocked_non_retryable"])
        self.assertEqual(timeline["cards"][1]["runs"][0]["reasonCode"], "task_cancelled")

    def test_no_slot_release_without_verified_seal_and_rescue_waits_for_pool(self):
        self.assertEqual(self.take("dsh", "a")["attempt"], 1)
        self.stopped_failure("dsh", "a", "verify_hook_failed", write_state="unknown")
        with self.assertRaisesRegex(ValueError, "pool_stop_evidence_required"):
            self.finish("dsh", "a", reason="headless_write_scope_mismatch", sealed=False)
        with self.assertRaisesRegex(ValueError, "pool_stop_evidence_required"):
            self.finish("dsh", "a", reason="verify_hook_failed")
        self.assertIsNone(self.take("dsh", "b"))
        self.assertIsNone(self.take("codex", "b"))
        self.conn.execute("UPDATE attempts SET write_state='stopped'")
        self.assertEqual(self.finish("dsh", "a", reason="verify_hook_failed"), "queued")
        self.assertEqual(self.take("dsh", "b")["cardId"], "fast-first")
        self.assertEqual(self.finish("dsh", "a", reason="verify_hook_failed"), "queued")
        self.stopped_failure("dsh", "b", "headless_no_project_changes")
        self.assertEqual(self.finish("dsh", "b", reason="headless_no_project_changes"), "queued")
        self.assertEqual(self.take("dsh", "c")["attempt"], 3)
        self.stopped_failure("dsh", "c", "headless_write_scope_mismatch")
        self.assertEqual(self.finish("dsh", "c", reason="headless_write_scope_mismatch"), "failed_exhausted")
        self.assertIsNone(self.take("codex", "d"))
        self.take("opencode", "d")
        self.take("dsh", "e")
        self.stopped_failure("opencode", "d", "headless_timed_out")
        self.assertEqual(self.finish("opencode", "d", reason="headless_timed_out"), "queued")
        self.assertIsNone(self.take("opencode", "9", online=("dsh", "opencode")))
        for run, attempt, outcome in (("8", 2, "queued"), ("9", 3, "failed_exhausted")):
            self.assertEqual(self.take("opencode", run)["attempt"], attempt)
            self.stopped_failure("opencode", run, "headless_timed_out")
            self.assertEqual(self.finish("opencode", run, reason="headless_timed_out"), outcome)
        self.verified_handback("dsh", "e")
        self.assertEqual(self.finish("dsh", "e"), "passed")
        self.assertFalse(projection(self.conn, "test-pool", self.approved)["canCollect"])
        rescue = self.take("codex", "f")
        self.assertEqual((rescue["cardId"], rescue["paths"], rescue["state"]),
                         ("fast-first", ["fast"], "rescuing"))
        self.verified_handback("codex", "f")
        self.assertEqual(self.finish("codex", "f"), "rescued_passed")
        self.assertEqual(self.take("codex", "0")["cardId"], "slow-first")
        self.stopped_failure("codex", "0", "verify_hook_failed")
        self.assertEqual(self.finish("codex", "0", reason="verify_hook_failed"), "rescue_failed")
        self.assertIsNone(self.take("codex", "1"))
        result = projection(self.conn, "test-pool", self.approved)
        self.assertEqual((result["passedCount"], result["failedCount"], result["terminal"],
                          result["canCollect"], result["partialSuccess"]), (2, 1, True, True, True))
        self.conn.execute("BEGIN")
        material = final_material(self.conn, "test-pool", self.approved)
        self.assertEqual([item["commit"] for item in material["cards"] if "commit" in item], ["f" * 40, "e" * 40])
        self.assertTrue(material["partialSuccess"])
        self.conn.commit()
        self.conn.execute("UPDATE receipts SET receipt_id='invalidated' WHERE receipt_id=?", ("R-" + "f" * 16,))
        self.conn.execute("BEGIN")
        with self.assertRaisesRegex(ValueError, "pool_handback_evidence_changed"):
            final_material(self.conn, "test-pool", self.approved)
        self.conn.rollback()
        with self.assertRaisesRegex(ValueError, "pool_approval_changed"):
            projection(self.conn, "test-pool", {**self.approved, "allowPartialAcceptance": False})

    def test_refunded_rescue_can_be_skipped_and_worker_failure_is_signed(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from trisession.pool_runtime import _close_unavailable_rescue

        self.take("dsh", "a")
        self.stopped_failure("dsh", "a", "verify_hook_config_invalid")
        self.assertEqual(self.finish("dsh", "a", reason="verify_hook_config_invalid"), "failed_exhausted")
        self.take("opencode", "b")
        self.verified_handback("opencode", "b")
        self.assertEqual(self.finish("opencode", "b"), "passed")
        for run in ("c", "d", "e"):
            self.take("dsh", run)
            self.stopped_failure("dsh", run, "verify_hook_failed")
            self.finish("dsh", run, reason="verify_hook_failed")
        rescue = self.take("codex", "f")
        self.assertEqual(rescue["cardId"], "fast-next")
        self.stopped_failure("codex", "f", "headless_runner_interrupted")
        self.assertEqual(self.finish("codex", "f", reason="headless_runner_interrupted"), "failed_exhausted")
        self.conn.execute("BEGIN IMMEDIATE")
        pointed = self.conn.execute(
            "SELECT run_key FROM dispatch_pool_cards WHERE task_id='test-pool' AND card_id='fast-next'"
        ).fetchone()[0]
        self.assertEqual(pointed, "e" * 64)
        # Reproduce the old ledger pointer and let the real offline closeout
        # find the effective terminal worker round without losing rescue history.
        self.conn.execute("UPDATE dispatch_pool_cards SET run_key=? WHERE task_id='test-pool' AND card_id='fast-next'",
                          ("f" * 64,))
        self.conn.execute("UPDATE dispatch_pool_runs SET ended_at='2000-01-01T00:00:00+00:00'")
        self.conn.commit()
        service = SimpleNamespace(store=SimpleNamespace(connect=lambda: nullcontext(self.conn)))
        _close_unavailable_rescue(service, "test-pool", {"draft":self.approved})
        self.conn.execute("BEGIN")
        material = final_material(self.conn, "test-pool", self.approved)
        self.assertTrue(material["partialSuccess"])
        failed = next(item for item in material["cards"] if item["cardId"] == "fast-next")
        self.assertEqual((failed["runKey"], failed["reasonCode"]), ("e" * 64, "verify_hook_failed"))
        self.conn.execute("CREATE TABLE tasks (task_id,status,created_at,updated_at)")
        self.conn.execute("INSERT INTO tasks VALUES ('test-pool','dispatched',?,?)",
                          ("2026-12-05T01:00:00Z", "2026-12-05T01:02:00Z"))
        timeline = public_timeline(self.conn, "test-pool", "TASK-00112233", self.approved)
        card = next(item for item in timeline["cards"] if item["cardId"] == "fast-next")
        self.assertEqual(card["reasonCode"], "verify_hook_failed")
        self.assertEqual(card["runs"][-1]["reasonCode"], "headless_runner_interrupted")
        self.assertEqual(card["rescueSkippedReason"], "lead_offline_or_unconfigured")
        self.conn.rollback()

    def test_failed_role_cools_down_then_yields_retry_to_untried_online_role(self):
        from unittest.mock import patch

        with patch("trisession.dispatch_pool.utcnow", return_value="2026-12-05T01:00:00+00:00"):
            self.assertEqual(self.take("opencode", "a")["cardId"], "slow-first")
            self.stopped_failure("opencode", "a", "headless_cli_exit_3")
            self.assertEqual(self.finish("opencode", "a", reason="headless_cli_exit_3", unchanged=True), "queued")
            self.assertIsNone(self.take("opencode", "b"))
        with patch("trisession.dispatch_pool.utcnow", return_value="2026-12-05T01:00:16+00:00"):
            self.assertNotEqual(self.take("opencode", "c", online=("opencode", "dsh"))["cardId"], "slow-first")
            retry = self.take("dsh", "d", online=("opencode", "dsh"))
            self.assertEqual((retry["cardId"], retry["attempt"]), ("slow-first", 1))

    def test_output_limit_rotates_to_another_ready_role(self):
        self.assertEqual(self.take("opencode", "a")["cardId"], "slow-first")
        self.stopped_failure("opencode", "a", "headless_output_limit")
        self.assertEqual(self.finish("opencode", "a", reason="headless_output_limit"), "queued")
        other = self.take("opencode", "b", online=("dsh", "opencode"))
        self.assertTrue(other is None or other["cardId"] != "slow-first")
        self.assertEqual(self.take("dsh", "c", online=("dsh", "opencode"))["cardId"], "slow-first")

    def test_infra_exemption_is_bounded_with_every_physical_run_preserved(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch

        start = datetime(2026, 12, 5, tzinfo=timezone.utc)
        for index, run in enumerate("abcdef"):
            now = (start + timedelta(seconds=360 * index)).isoformat()
            with patch("trisession.dispatch_pool.utcnow", return_value=now):
                self.assertEqual(self.take("opencode", run)["attempt"], max(1, index - 2))
                self.stopped_failure("opencode", run, "headless_sandbox_failed")
                self.assertEqual(self.finish("opencode", run, reason="headless_sandbox_failed", unchanged=True),
                                 "failed_exhausted" if index == 5 else "queued")
        records = self.conn.execute("SELECT attempt,infra_retry FROM dispatch_pool_runs ORDER BY attempt").fetchall()
        self.assertEqual(records, [(1, 1), (2, 1), (3, 1), (4, 2), (5, 2), (6, 2)])
        self.assertEqual(self.conn.execute("SELECT attempt FROM dispatch_pool_cards WHERE card_id='slow-first'").fetchone(), (3,))
        from trisession.shared_task_start import _retry_pool_draft
        self.assertIsNone(_retry_pool_draft(self.conn, "test-pool", "collecting", self.approved))

    def test_worker_runtime_cannot_override_coordinator_wall_clock(self):
        from unittest.mock import patch

        with patch("trisession.dispatch_pool.utcnow", return_value="2026-12-05T00:00:00+00:00"):
            self.take("opencode", "a")
            self.stopped_failure("opencode", "a", "headless_cli_exit_3", runtime_ms=1200)
        with patch("trisession.dispatch_pool.utcnow", return_value="2026-12-05T00:01:10+00:00"):
            self.assertEqual(self.finish("opencode", "a", reason="headless_cli_exit_3", unchanged=True), "queued")
            self.assertEqual(self.conn.execute("SELECT infra_retry FROM dispatch_pool_runs").fetchone(), (0,))
            self.assertEqual(self.take("opencode", "b")["attempt"], 2)

    def test_stall_and_modified_checkout_charge_real_attempt(self):
        from unittest.mock import patch

        with patch("trisession.dispatch_pool.utcnow", return_value="2026-12-05T01:00:00+00:00"):
            for run, reason, unchanged in (("a", "headless_stalled", True), ("b", "headless_cli_exit_3", False)):
                self.assertEqual(self.take("opencode", run)["cardId"], "slow-first")
                self.stopped_failure("opencode", run, reason)
                self.assertEqual(self.finish("opencode", run, reason=reason, unchanged=unchanged), "queued")
            self.assertIsNone(self.take("opencode", "c"))
        with patch("trisession.dispatch_pool.utcnow", return_value="2026-12-05T01:00:16+00:00"):
            self.assertEqual(self.take("opencode", "c")["attempt"], 3)

    def test_legacy_runs_schema_migrates_transactionally_and_refunds_on_its_original_pool(self):
        from trisession import dispatch_pool
        from unittest.mock import patch

        self.take("opencode", "a")
        self.stopped_failure("opencode", "a", "headless_cli_exit_3", runtime_ms=1200)
        columns = ",".join(dispatch_pool._RUN_COLUMNS)
        legacy = dispatch_pool._RUNS_DDL.format("legacy_runs").replace("BETWEEN 1 AND 9", "BETWEEN 1 AND 3")
        legacy = "\n".join(line for line in legacy.splitlines() if
                           "infra_retry INTEGER" not in line and "verified_no_changes INTEGER" not in line)
        self.conn.execute(legacy)
        self.conn.execute(f"INSERT INTO legacy_runs ({columns}) SELECT {columns} FROM dispatch_pool_runs")
        original = self.conn.execute(f"SELECT {columns} FROM legacy_runs").fetchall()
        self.conn.execute("DROP TABLE dispatch_pool_runs")
        self.conn.execute("ALTER TABLE legacy_runs RENAME TO dispatch_pool_runs")
        self.conn.execute("BEGIN IMMEDIATE")
        dispatch_pool._ensure_runs_schema(self.conn)
        self.assertEqual(self.conn.execute(f"SELECT {columns} FROM dispatch_pool_runs").fetchall(), original)
        self.conn.rollback()
        self.assertNotIn("infra_retry", dispatch_pool._run_column_names(self.conn))
        self.assertEqual(self.finish("opencode", "a", reason="headless_cli_exit_3", unchanged=True), "queued")
        self.assertEqual(self.conn.execute("SELECT infra_retry,verified_no_changes FROM dispatch_pool_runs").fetchone(), (1, 1))
        with patch("trisession.dispatch_pool._RETRY_COOLDOWN_SECONDS", (0, 0, 0)):
            for run in "bcd":
                self.assertEqual(self.take("opencode", run)["attempt"], 1)
                if run != "d":
                    self.stopped_failure("opencode", run, "headless_cli_exit_3")
                    self.finish("opencode", run, reason="headless_cli_exit_3", unchanged=True)
        self.assertEqual(self.conn.execute("SELECT max(attempt) FROM dispatch_pool_runs").fetchone(), (4,))

    def test_retry_redaction_cannot_expand_beyond_the_dispatch_limits(self):
        from trisession.shared_task_start import _retry_pool_draft, MAX_DISPATCH_TEXT
        from unittest.mock import patch

        draft = {**self.approved, "title": "Legacy", "goal": "x" * MAX_DISPATCH_TEXT,
                 "scope": "x" * MAX_DISPATCH_TEXT,
                 "cards": [{**self.approved["cards"][0], "title": "x" * 160}]}
        green = {"terminal": True, "cards": [{"cardId": "fast-first", "state": "failed_exhausted",
                                             "reasonCode": "headless_no_project_changes"}]}
        def redacted(text):
            return text.replace("x", "[SECRET_REDACTED]") if len(text) >= 160 else text

        with patch("trisession.dispatch_pool.projection", return_value=green), \
                patch("trisession.readable_diff.redact_secrets_only", side_effect=redacted):
            spec = _retry_pool_draft(self.conn, "test-pool", "pool_closed", draft)["spec"]
        self.assertEqual((len(spec["goal"]), len(spec["scope"]), len(spec["cards"][0]["title"])),
                         (MAX_DISPATCH_TEXT, MAX_DISPATCH_TEXT, 160))
        self.assertTrue(normalize_dispatch_pool(spec))

    def test_concurrent_runners_can_only_allocate_one_card(self):
        approvals = normalize_dispatch_pool({"cards": [definition("either-host", ["dsh", "opencode"], "one.py")]})
        self.conn.execute("BEGIN IMMEDIATE")
        initialize(self.conn, "concurrent", approvals)
        self.conn.commit()
        barrier = threading.Barrier(2, timeout=3)
        outcomes = []

        def take(role, run):
            try:
                with closing(sqlite3.connect(self.ledger, timeout=3, isolation_level=None)) as conn:
                    barrier.wait()
                    conn.execute("BEGIN IMMEDIATE")
                    outcomes.append(allocate(conn, "concurrent", approvals, role, run * 64))
                    conn.commit()
            except (sqlite3.Error, ValueError, threading.BrokenBarrierError) as exc:
                outcomes.append(exc)

        threads = [threading.Thread(target=take, args=pair) for pair in (("dsh", "1"), ("opencode", "2"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sum(isinstance(outcome, dict) for outcome in outcomes), 1)
        self.assertEqual(outcomes.count(None), 1)

    def test_invalid_pool_or_changed_result_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_cli_card_max_attempts"):
            normalize_dispatch_pool({"cards": [definition("limit", ["dsh"], "test.py", limit=4)]})
        with self.assertRaisesRegex(ValueError, "cli_write_paths_overlap"):
            normalize_dispatch_pool({"cards": [definition("first", ["dsh"], "Src/**"),
                                               definition("second", ["opencode"], "src/file.py")]})
        with self.assertRaisesRegex(ValueError, "invalid_cli_cards"):
            normalize_dispatch_pool({"cards": self.approved["cards"], "participants": []})
        self.take("dsh", "1")
        self.stopped_failure("dsh", "1", "verify_hook_timeout")
        self.finish("dsh", "1", reason="verify_hook_timeout")
        with self.assertRaisesRegex(ValueError, "pool_outcome_changed"):
            self.finish("dsh", "1", reason="headless_cli_failed")

    def test_pool_digest_binds_candidate_order_attempt_limit_and_acceptance_flags(self):
        blueprint = {"projectId": "proj-x", "projectWorkspace": r"D:\sandbox", "baseCommit": "a" * 40,
                     **self.approved}
        value = compute_blueprint_digest(blueprint)
        for option in ("rescueByLead", "allowPartialAcceptance"):
            self.assertNotEqual(compute_blueprint_digest({**blueprint, option: False}), value)
        variants = ({"eligibleRoles": ["dsh", "opencode"]}, {"maxAttempts": 2}, {"paths": ["different.py"]})
        for variant in variants:
            changed = {**blueprint, "cards": [blueprint["cards"][0], {**blueprint["cards"][1], **variant},
                                             blueprint["cards"][2]]}
            self.assertNotEqual(compute_blueprint_digest(changed), value)
        self.assertNotEqual(compute_blueprint_digest({**blueprint, "projectWorkspace": r"D:\other"}), value)
        self.assertNotEqual(compute_blueprint_digest({**blueprint, "baseCommit": "b" * 40}), value)

    def test_missing_or_wrong_native_handback_is_never_counted(self):
        self.take("dsh", "1")
        with self.assertRaisesRegex(ValueError, "pool_execution_identity_required"):
            self.finish("dsh", "1")
        self.verified_handback("dsh", "1")
        self.conn.execute("UPDATE receipts SET handback_id='another-receipt' WHERE kind='review'")
        with self.assertRaisesRegex(ValueError, "pool_handback_evidence_changed"):
            self.finish("dsh", "1")
        result = projection(self.conn, "test-pool", self.approved)
        self.assertEqual(result["passedCount"], 0)
        self.assertFalse(result["canCollect"])
        with self.assertRaisesRegex(ValueError, "pool_approval_changed"):
            projection(self.conn, "test-pool", {**self.approved, "baseCommit": "a" * 40})

    def test_headless_prompt_invalid_rotates_refunds_and_cools_down_role(self):
        from trisession.dispatch_pool import _retry_history

        first = self.take("dsh", "0")
        self.assertEqual(first["cardId"], "fast-first")
        self.verified_handback("dsh", "0")
        self.assertEqual(self.finish("dsh", "0"), "passed")

        card = self.take("dsh", "1")
        self.assertEqual(card["cardId"], "fast-next")
        self.stopped_failure("dsh", "1", "headless_prompt_invalid")
        outcome = self.finish("dsh", "1", reason="headless_prompt_invalid", unchanged=True)
        self.assertEqual(outcome, "queued")
        # Attempt refunded, role enters cooldown, healthy peer immediately prioritizes the failed card.
        cards = {c["cardId"]: c for c in projection(self.conn, "test-pool", self.approved)["cards"]}
        self.assertEqual(cards["fast-next"]["state"], "queued")
        self.assertEqual(cards["fast-next"]["attempt"], 0)
        _, cooling, health = _retry_history(self.conn, "test-pool")
        self.assertIn("dsh", cooling)
        self.assertEqual(health["dsh"]["consecutiveFastFailures"], 1)
        self.assertTrue(health["dsh"]["tripped"])
        self.assertIsNone(self.take("dsh", "2", online=("dsh", "opencode")))
        rotated = self.take("opencode", "3", online=("dsh", "opencode"))
        self.assertIsNotNone(rotated)
        self.assertEqual(rotated["cardId"], "fast-next")

    def test_sandbox_failed_trips_cooldown_after_60s_and_circuits_rescue_loop(self):
        from datetime import datetime, timedelta, timezone
        from trisession.dispatch_pool import _retry_history, _rescue_circuit_tripped

        pool = normalize_dispatch_pool({
            "rescueByLead": True,
            "allowPartialAcceptance": True,
            "cards": [
                definition("ok-card", ["dsh"], "ok.py", limit=1),
                definition("fail-a", ["dsh"], "a.py", limit=1),
                definition("fail-b", ["dsh"], "b.py", limit=1),
                definition("fail-c", ["dsh"], "c.py", limit=1),
            ],
        }) | {"baseCommit": "a" * 40, "projectWorkspace": r"D:\fixture"}
        self.conn.execute("BEGIN IMMEDIATE")
        initialize(self.conn, "rescue-cb", pool)
        self.conn.commit()
        old_approved = self.approved
        self.approved = pool
        try:
            def take_in(role, ch):
                self.conn.execute("BEGIN IMMEDIATE")
                item = allocate(self.conn, "rescue-cb", pool, role, ch * 64, online_roles=("dsh", "codex"))
                if item:
                    bind_execution(self.conn, "rescue-cb", pool, role, ch * 64, f"T-20260417-130000-{ch * 6}")
                self.conn.commit()
                return item

            def finish_in(role, ch, *, reason=None, duration_sec=180, age_sec=0):
                ex = f"T-20260417-130000-{ch * 6}"
                if reason is None:
                    self.conn.execute(
                        "INSERT INTO attempts (task_id,role,attempt_no,state,write_state,worktree_json,native_delivery_json) "
                        "VALUES (?,?,'1','handed_back','stopped',?,?)",
                        (ex, role, json.dumps({"base": "a" * 40, "commit": "b" * 40, "execution_origin": "headless_cli"}),
                         json.dumps({"run": ch * 64, "state": "finished"})),
                    )
                    self.conn.execute("INSERT INTO branches VALUES (?,?,'1','reviewed','accepted','final')", (ex, role))
                    self.conn.execute(
                        "INSERT INTO receipts (task_id,role,attempt_no,kind,state,source,receipt_id,handback_id,"
                        "artifacts_json,content_sha256) VALUES (?,?,'1','handback','accepted','real','R-0000000000000001','',?,?)",
                        (ex, role, json.dumps([{"sha256": "d" * 64}]), "e" * 64),
                    )
                    self.conn.execute(
                        "INSERT INTO receipts (task_id,role,attempt_no,kind,state,source,receipt_id,handback_id) "
                        "VALUES (?,?,'1','review','accepted','real','R-0000000000000002','R-0000000000000001')",
                        (ex, role),
                    )
                    self.conn.commit()
                    self.conn.execute("BEGIN IMMEDIATE")
                    st = record_outcome(self.conn, "rescue-cb", pool, role, ch * 64, verified_sealed=True,
                                        commit="b" * 40, receipt_id="R-0000000000000001")
                else:
                    self.conn.execute(
                        "INSERT INTO attempts (task_id,role,attempt_no,state,write_state,worktree_json,native_delivery_json) "
                        "VALUES (?,?,'1','stopped','stopped',?,?)",
                        (ex, role, json.dumps({"base": "a" * 40, "execution_origin": "headless_cli"}),
                         json.dumps({"run": ch * 64, "state": "failed", "diagnostic": {"reasonCode": reason}})),
                    )
                    self.conn.commit()
                    self.conn.execute("BEGIN IMMEDIATE")
                    st = record_outcome(self.conn, "rescue-cb", pool, role, ch * 64, verified_sealed=True, reason=reason)
                end_dt = datetime.now(timezone.utc) - timedelta(seconds=age_sec)
                start_dt = end_dt - timedelta(seconds=duration_sec)
                self.conn.execute(
                    "UPDATE dispatch_pool_runs SET started_at=?, ended_at=? WHERE task_id=? AND run_key=?",
                    (start_dt.isoformat(), end_dt.isoformat(), "rescue-cb", ch * 64),
                )
                self.conn.commit()
                return st

            self.assertEqual(take_in("dsh", "1")["cardId"], "ok-card")
            self.assertEqual(finish_in("dsh", "1"), "passed")
            for ch, cid in (("2", "fail-a"), ("3", "fail-b"), ("4", "fail-c")):
                self.assertEqual(take_in("dsh", ch)["cardId"], cid)
                self.assertEqual(finish_in("dsh", ch, reason="verify_hook_failed", duration_sec=180), "failed_exhausted")

            # Rescue #1 fails with headless_sandbox_failed taking 180s (>60s) -> STILL enters cooldown!
            r1 = take_in("codex", "a")
            self.assertEqual(r1["cardId"], "fail-a")
            self.assertEqual(finish_in("codex", "a", reason="headless_sandbox_failed", duration_sec=180, age_sec=0), "rescue_failed")
            _, cooling, _ = _retry_history(self.conn, "rescue-cb")
            self.assertIn("codex", cooling)
            self.assertFalse(_rescue_circuit_tripped(self.conn, "rescue-cb", "codex"))
            self.assertIsNone(take_in("codex", "b"))

            # Expire cooldown, Rescue #2 also fails with headless_sandbox_failed -> circuit trips permanently for batch!
            past = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
            self.conn.execute("UPDATE dispatch_pool_runs SET ended_at=? WHERE task_id='rescue-cb' AND run_key=?", (past, "a" * 64))
            self.conn.commit()
            r2 = take_in("codex", "b")
            self.assertEqual(r2["cardId"], "fail-b")
            self.assertEqual(finish_in("codex", "b", reason="headless_sandbox_failed", duration_sec=180, age_sec=600), "rescue_failed")
            self.assertTrue(_rescue_circuit_tripped(self.conn, "rescue-cb", "codex"))
            # Even with cooldown expired, Rescue #3 (fail-c) is NOT allocated and batch becomes terminal + collectable!
            self.assertIsNone(take_in("codex", "c"))
            proj = projection(self.conn, "rescue-cb", pool)
            self.assertTrue(proj["terminal"])
            self.assertTrue(proj["canCollect"])
            self.assertTrue(proj["partialSuccess"])
            self.conn.execute("BEGIN")
            mat = final_material(self.conn, "rescue-cb", pool)
            self.conn.rollback()
            self.assertEqual(sum(c["state"] == "passed" for c in mat["cards"]), 1)
            self.assertEqual(len(mat["cards"]), 4)
        finally:
            self.approved = old_approved
