"""Relational telemetry KPI, breakpoint, privacy, and Markdown report tests."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import SUPPORTED_ROLES
from teamupd.store import TeamUpStore
from teamupd.telemetry import (
    build_telemetry_summary,
    ensure_telemetry_schema,
    record_telemetry_event,
    render_telemetry_report,
)


class TelemetryInsightsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "teamup.sqlite3"

    def _store(self) -> TeamUpStore:
        return TeamUpStore(self.db_path)

    def _create_run(
        self,
        store: TeamUpStore,
        project_id: str,
        title: str,
        cards: list[dict[str, object]],
    ) -> dict[str, object]:
        return store.create_run(
            project_id=project_id,
            title=title,
            base_commit="a" * 40,
            cards=cards,
        )

    @staticmethod
    def _card(card_id: str, role: str, *, attempts: int = 1) -> dict[str, object]:
        return {
            "cardId": card_id,
            "title": f"RAW_CARD_TITLE_{card_id}",
            "paths": [f"{card_id}.py"],
            "eligibleRoles": [role],
            "maxAttempts": attempts,
        }

    def _record(
        self,
        category: str,
        event_name: str,
        *,
        outcome: str = "ok",
        task_id: str = "TASK-DISCUSS",
        role: str = "codex",
        meta: dict[str, object] | None = None,
        created_at: str | None = None,
    ) -> int:
        payload: dict[str, object] = {
            "category": category,
            "event_name": event_name,
            "outcome": outcome,
            "role": role,
            "mode": "discuss",
            "task_id": task_id,
            "session_id": "workbench-v4",
            "meta": meta or {},
        }
        if created_at:
            payload["created_at"] = created_at
        return record_telemetry_event(self.db_path, payload)

    def test_empty_database_schema_contract_and_window_clamps(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            ensure_telemetry_schema(conn)
            ensure_telemetry_schema(conn)
            columns = conn.execute("PRAGMA table_info(telemetry_events)").fetchall()
            self.assertEqual(
                [row[1] for row in columns],
                [
                    "id", "category", "event_name", "outcome", "role", "mode",
                    "project_id", "task_id", "session_id", "meta_json", "created_at",
                ],
            )
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(telemetry_events)")}
            self.assertIn("idx_telemetry_events_created_at", indexes)

        # No relational tables are required for an honest empty report.
        summary = build_telemetry_summary(self.db_path, window_hours=0)
        self.assertEqual(summary["windowHours"], 1)
        self.assertEqual(summary["kpis"]["verifyTotalCount"], 0)
        self.assertIsNone(summary["kpis"]["verifyPassRate"])
        self.assertIsNone(summary["kpis"]["dispatchConversionRate"])
        self.assertIsNone(summary["kpis"]["prefixStabilityRate"])
        self.assertIsNone(summary["kpis"]["sessionReuseRate"])
        self.assertEqual([row["label"] for row in summary["funnel"]], ["创建任务", "派发卡片", "验证通过", "验收合入"])
        self.assertTrue(all(row["count"] == 0 for row in summary["funnel"]))
        self.assertEqual({row["role"] for row in summary["hostReliability"]}, set(SUPPORTED_ROLES))
        self.assertTrue(all(row["total"] == 0 for row in summary["hostReliability"]))
        self.assertEqual(summary["breakpoints"], [])
        datetime.fromisoformat(summary["generatedAt"])

        self.assertEqual(build_telemetry_summary(self.db_path, window_hours=99999)["windowHours"], 2160)
        self.assertEqual(build_telemetry_summary(self.db_path, window_hours=-5)["windowHours"], 1)
        markdown = render_telemetry_report(self.db_path)
        self.assertIn("核心 KPI", markdown)
        self.assertIn("协作漏斗", markdown)
        self.assertIn("暂无样本", markdown)
        self.assertIn("没有失败或取消卡片", markdown)

    def test_record_event_truncates_tokens_and_drops_sensitive_original_text(self) -> None:
        secret = "TOP_SECRET_PROMPT_AND_API_KEY_NEVER_STORE"
        event_id = self._record(
            "Lead\nWithControls",
            "discuss!" + "x" * 100,
            meta={
                "discussionId": "disc-safe",
                "prefixSha256": "a" * 64,
                "sessionReused": True,
                "durationMs": 1234,
                "prompt": secret,
                "summary": secret,
                "nested": {"secret": secret},
            },
        )
        self.assertGreater(event_id, 0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM telemetry_events WHERE id = ?", (event_id,)).fetchone()
            self.assertLessEqual(len(row["category"]), 32)
            self.assertLessEqual(len(row["event_name"]), 64)
            self.assertNotIn("\n", row["category"])
            meta = json.loads(row["meta_json"])
            self.assertEqual(meta["discussionId"], "disc-safe")
            self.assertEqual(meta["durationMs"], 1234)
            self.assertTrue(meta["sessionReused"])
            self.assertNotIn("prompt", meta)
            self.assertNotIn("summary", meta)
            self.assertNotIn("nested", meta)
            self.assertNotIn(secret, json.dumps(dict(row), ensure_ascii=False))

        with self.assertRaises(ValueError):
            record_telemetry_event(self.db_path, {"category": "lead"})
        with self.assertRaises(ValueError):
            record_telemetry_event(self.db_path, [])  # type: ignore[arg-type]

    def test_real_relational_seed_kpis_funnel_breakpoints_hosts_and_report(self) -> None:
        store = self._store()
        project = store.create_project(name="Telemetry", workspace_path=str(self.root))
        project_id = project["project_id"]

        # One card fails verification once, then passes on a reused warm session and is accepted.
        accepted = self._create_run(
            store, project_id, "RAW_RUN_TITLE_ACCEPTED", [self._card("warm", "codex", attempts=2)]
        )
        first = store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(first)
        store.finish_dispatch(
            first["dispatchId"], passed=False, reason_code="verify_hook_failed",
            exit_code=0, session_id="session-warm",
        )
        second = store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(second)
        store.finish_dispatch(
            second["dispatchId"], passed=True, exit_code=0, commit_sha="b" * 40,
            session_id="session-warm", summary="RAW_WORKER_SUMMARY_NEVER_RENDER",
            stats={"salvaged": True, "elapsedSec": 42},
        )
        store.mark_run_accepted(accepted["taskRef"], merge_result={"mergedCards": ["warm"]})

        # Two genuinely failed cards: one timeout/stall and one verification gate block.
        failed = self._create_run(
            store,
            project_id,
            "RAW_RUN_TITLE_FAILED",
            [self._card("stall", "dsh"), self._card("gate", "opencode")],
        )
        jobs = []
        for _ in range(2):
            job = store.claim_next_dispatch(available_roles={"dsh", "opencode"})
            self.assertIsNotNone(job)
            jobs.append(job)
        for job in jobs:
            if job["role"] == "dsh":
                store.finish_dispatch(
                    job["dispatchId"], passed=False, reason_code="headless_timed_out",
                    stats={"elapsedSec": 1200},
                )
            else:
                store.finish_dispatch(
                    job["dispatchId"], passed=False, reason_code="verify_hook_failed", exit_code=0,
                )
        self.assertEqual(store.get_run_detail(failed["taskRef"])["status"], "failed")

        # A non-zero CLI exit is a distinct early-crash breakpoint.
        crashed = self._create_run(
            store, project_id, "RAW_RUN_TITLE_CRASHED", [self._card("crash", "zcode")]
        )
        crash_job = store.claim_next_dispatch(available_roles={"zcode"})
        store.finish_dispatch(
            crash_job["dispatchId"], passed=False, reason_code="headless_cli_exit_1",
            exit_code=1, stats={"elapsedSec": 2},
        )
        self.assertEqual(store.get_run_detail(crashed["taskRef"])["status"], "failed")

        cancelled = self._create_run(
            store, project_id, "RAW_RUN_TITLE_CANCELLED", [self._card("cancel", "kimicode")]
        )
        store.cancel_run(cancelled["taskRef"])

        # Three discussion sessions, two explicit draft links, stable prefixes, and one lead timeout.
        for disc_id, duration, outcome in (
            ("disc-a", 100, "ok"),
            ("disc-b", 200, "ok"),
            ("disc-c", 9000, "timeout"),
        ):
            self._record(
                "lead", "discuss", outcome=outcome,
                meta={"discussionId": disc_id, "durationMs": duration, "prefixSha256": "same-prefix"},
            )
        for request_id, disc_id in (("req-a", "disc-a"), ("req-b", "disc-b")):
            self._record(
                "draft", "propose",
                meta={"requestId": request_id, "entityId": request_id, "discussionId": disc_id},
            )

        summary = build_telemetry_summary(self.db_path, window_hours=168)
        kpis = summary["kpis"]
        self.assertEqual(kpis["discussCount"], 3)
        self.assertEqual(kpis["convertedDiscussCount"], 2)
        self.assertEqual(kpis["draftProposeCount"], 2)
        self.assertAlmostEqual(kpis["dispatchConversionRate"], 2 / 3, places=4)
        self.assertEqual(kpis["verifyTotalCount"], 3)
        self.assertEqual(kpis["verifyFailedCount"], 2)
        self.assertAlmostEqual(kpis["verifyPassRate"], 1 / 3, places=4)
        self.assertEqual(kpis["prefixStabilityRate"], 1.0)
        self.assertEqual(kpis["sessionReuseRate"], 0.5)
        self.assertEqual(kpis["completedTaskCount"], 1)
        self.assertEqual(kpis["handbackBranchCount"], 1)
        self.assertEqual(kpis["leadLatencyP50Ms"], 200)
        self.assertEqual(kpis["leadLatencyP95Ms"], 9000)
        self.assertEqual(kpis["leadTimeoutCount"], 1)

        funnel = {row["key"]: row for row in summary["funnel"]}
        self.assertEqual(funnel["task_created"]["count"], 4)
        self.assertEqual(funnel["cards_dispatched"]["count"], 3)
        self.assertEqual(funnel["cards_dispatched"]["rawCount"], 5)
        self.assertEqual(funnel["verify_passed"]["count"], 1)
        self.assertEqual(funnel["run_accepted"]["count"], 1)
        self.assertGreaterEqual(funnel["task_created"]["count"], funnel["cards_dispatched"]["count"])
        self.assertGreaterEqual(funnel["cards_dispatched"]["count"], funnel["verify_passed"]["count"])
        self.assertGreaterEqual(funnel["verify_passed"]["count"], funnel["run_accepted"]["count"])

        codes = {item["code"] for item in summary["breakpoints"]}
        self.assertEqual(
            codes,
            {
                "verify_hook_rework",
                "timeout_or_stall",
                "early_crash_or_nonzero_exit",
                "salvage_verify_fallback",
                "task_failed_or_cancelled",
            },
        )
        severity_rank = {"high": 0, "medium": 1, "low": 2}
        severities = [severity_rank[item["severity"]] for item in summary["breakpoints"]]
        self.assertEqual(severities, sorted(severities))
        for item in summary["breakpoints"]:
            self.assertIn(item["severity"], severity_rank)
            self.assertTrue(item["metric"])
            self.assertTrue(item["recommendation"])

        hosts = {item["role"]: item for item in summary["hostReliability"]}
        self.assertEqual(hosts["codex"]["total"], 2)
        self.assertEqual(hosts["codex"]["passedCount"], 1)
        self.assertEqual(hosts["codex"]["blockedCount"], 1)
        self.assertEqual(hosts["codex"]["reusedCount"], 1)
        self.assertEqual(hosts["codex"]["salvagedCount"], 1)
        self.assertEqual(hosts["dsh"]["timeoutCount"], 1)
        self.assertEqual(hosts["opencode"]["topReason"], "verify_hook_failed")
        self.assertEqual(hosts["zcode"]["blockedCount"], 1)
        self.assertEqual(hosts["antigravity"]["total"], 0)

        markdown = render_telemetry_report(self.db_path)
        for heading in ("核心 KPI", "协作漏斗", "自动断点与修复建议", "各端稳定性", "最近失败卡片"):
            self.assertIn(heading, markdown)
        self.assertIn("验证门禁拦截交回", markdown)
        self.assertIn("超时/静默兜底验收被触发", markdown)
        self.assertIn("headless_timed_out", markdown)
        self.assertIn("33%", markdown)
        self.assertNotIn("RAW_RUN_TITLE", markdown)
        self.assertNotIn("RAW_CARD_TITLE", markdown)
        self.assertNotIn("RAW_WORKER_SUMMARY_NEVER_RENDER", markdown)

    def test_time_window_filters_relational_rows_events_and_future_records(self) -> None:
        store = self._store()
        project = store.create_project(name="Window", workspace_path=str(self.root))
        run = self._create_run(store, project["project_id"], "OLD", [self._card("old", "codex")])
        job = store.claim_next_dispatch(available_roles={"codex"})
        store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="c" * 40)
        store.mark_run_accepted(run["taskRef"], merge_result={"mergedCards": ["old"]})

        now = datetime.now(timezone.utc)
        old = (now - timedelta(hours=200)).isoformat()
        recent = (now - timedelta(hours=1)).isoformat()
        future = (now + timedelta(hours=2)).isoformat()
        self._record("lead", "discuss", meta={"discussionId": "old-disc"}, created_at=old)
        self._record("lead", "discuss", meta={"discussionId": "new-disc"}, created_at=recent)
        self._record("lead", "discuss", meta={"discussionId": "future-disc"}, created_at=future)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE runs SET created_at = ?, updated_at = ?", (old, old))
            conn.execute("UPDATE tasks SET started_at = ?, ended_at = ?, updated_at = ?", (old, old, old))
            conn.execute("UPDATE dispatches SET started_at = ?, ended_at = ?", (old, old))
            conn.execute("UPDATE events SET ts = ?", (old,))
            conn.commit()

        recent_summary = build_telemetry_summary(self.db_path, window_hours=24)
        self.assertEqual(recent_summary["kpis"]["discussCount"], 1)
        self.assertEqual(recent_summary["kpis"]["verifyTotalCount"], 0)
        self.assertEqual(recent_summary["kpis"]["completedTaskCount"], 0)
        self.assertEqual(recent_summary["kpis"]["handbackBranchCount"], 0)
        self.assertEqual(recent_summary["funnel"][0]["count"], 0)
        self.assertEqual(recent_summary["funnel"][1]["count"], 0)

        wide_summary = build_telemetry_summary(self.db_path, window_hours=240)
        self.assertEqual(wide_summary["kpis"]["discussCount"], 2)
        self.assertEqual(wide_summary["kpis"]["verifyTotalCount"], 1)
        self.assertEqual(wide_summary["kpis"]["verifyFailedCount"], 0)
        self.assertEqual(wide_summary["kpis"]["completedTaskCount"], 1)
        self.assertEqual(wide_summary["kpis"]["handbackBranchCount"], 1)
        self.assertEqual(wide_summary["funnel"][0]["count"], 1)

    def test_infra_interrupts_do_not_penalize_host_reliability(self) -> None:
        store = self._store()
        project = store.create_project(name="Infra", workspace_path=str(self.root))
        run = self._create_run(store, project["project_id"], "INFRA_TEST", [self._card("c1", "dsh", attempts=2)])
        job1 = store.claim_next_dispatch(available_roles={"dsh"})
        self.assertIsNotNone(job1)
        store.finish_dispatch(job1["dispatchId"], passed=False, reason_code="headless_runner_interrupted")
        job2 = store.claim_next_dispatch(available_roles={"dsh"})
        self.assertIsNotNone(job2)
        store.finish_dispatch(job2["dispatchId"], passed=True, commit_sha="d" * 40)

        summary = build_telemetry_summary(self.db_path, window_hours=24)
        hosts = {h["role"]: h for h in summary["hostReliability"]}
        self.assertEqual(hosts["dsh"]["total"], 1)
        self.assertEqual(hosts["dsh"]["passedCount"], 1)
        self.assertEqual(hosts["dsh"]["blockedCount"], 0)
        codes = {b["code"] for b in summary["breakpoints"]}
        self.assertIn("infra_runner_interrupted", codes)
        self.assertNotIn("host_unstable_dsh", codes)
        infra_bp = next(b for b in summary["breakpoints"] if b["code"] == "infra_runner_interrupted")
        self.assertNotIn("-InstallStartup", infra_bp["recommendation"])

    def test_timeout_exit_1_not_double_counted_as_early_crash_and_baseline_cutoff(self) -> None:
        store = self._store()
        project = store.create_project(name="DeDup", workspace_path=str(self.root))
        run_old = self._create_run(
            store,
            project["project_id"],
            "OLD_TIMEOUT",
            [self._card("t1", "dsh", attempts=1)],
        )
        job_old = store.claim_next_dispatch(available_roles={"dsh"})
        self.assertIsNotNone(job_old)
        store.finish_dispatch(
            job_old["dispatchId"],
            passed=False,
            exit_code=1,
            reason_code="headless_timed_out",
            stats={"elapsedSec": 900.0},
        )
        # Also test telemetry_events timeout with exitCode=1
        self._record(
            "worker",
            "dispatch_failed",
            outcome="timeout",
            role="opencode",
            meta={"reasonCode": "headless_stalled", "exitCode": 1},
        )

        summary_before = build_telemetry_summary(self.db_path, window_hours=24)
        codes_before = {b["code"] for b in summary_before["breakpoints"]}
        self.assertIn("timeout_or_stall", codes_before)
        self.assertNotIn("early_crash_or_nonzero_exit", codes_before)
        self.assertIsNone(summary_before["baselineAt"])
        self.assertFalse(summary_before["baselineApplied"])

        # Set baseline to a timestamp strictly after run_old, then create a clean run after baseline
        baseline_dt = datetime.now(timezone.utc) - timedelta(seconds=10)
        old_ts = (baseline_dt - timedelta(minutes=30)).isoformat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE runs SET created_at = ?, updated_at = ? WHERE task_ref = ?", (old_ts, old_ts, run_old["taskRef"]))
            conn.execute("UPDATE tasks SET started_at = ?, ended_at = ?, updated_at = ?", (old_ts, old_ts, old_ts))
            conn.execute("UPDATE dispatches SET started_at = ?, ended_at = ?", (old_ts, old_ts))
            conn.execute("UPDATE telemetry_events SET created_at = ?", (old_ts,))
            conn.execute("UPDATE events SET ts = ?", (old_ts,))
            conn.commit()

        summary_after = build_telemetry_summary(
            self.db_path, window_hours=168, since_ts=baseline_dt.isoformat()
        )
        self.assertEqual(summary_after["baselineAt"], baseline_dt.isoformat())
        self.assertTrue(summary_after["baselineApplied"])
        self.assertEqual(summary_after["breakpoints"], [])
        md = render_telemetry_report(self.db_path, window_hours=168, since_ts=baseline_dt.isoformat())
        self.assertIn("统计基线", md)

        # Baseline older than window_hours must NOT set baselineApplied or print 统计基线
        very_old_baseline = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()
        summary_unapplied = build_telemetry_summary(self.db_path, window_hours=24, since_ts=very_old_baseline)
        self.assertEqual(summary_unapplied["baselineAt"], very_old_baseline)
        self.assertFalse(summary_unapplied["baselineApplied"])
        md_unapplied = render_telemetry_report(self.db_path, window_hours=24, since_ts=very_old_baseline)
        self.assertNotIn("统计基线", md_unapplied)

        # Successful/salvaged telemetry_event with exitCode=1 must NOT trigger early_crash_or_nonzero_exit
        self._record(
            "worker",
            "dispatch_passed",
            outcome="ok",
            role="kimicode",
            meta={"exitCode": 1, "salvaged": True},
        )
        summary_ok_exit = build_telemetry_summary(self.db_path, window_hours=168, since_ts=baseline_dt.isoformat())
        self.assertNotIn("early_crash_or_nonzero_exit", {b["code"] for b in summary_ok_exit["breakpoints"]})

    def test_baseline_submillisecond_old_event_excluded_and_same_second_new_run_included(self) -> None:
        store = self._store()
        project = store.create_project(name="SubSec", workspace_path=str(self.root))

        # Anchor baseline at T.123456 in the recent past
        base_sec = (datetime.now(timezone.utc) - timedelta(seconds=5)).replace(microsecond=0)
        baseline_dt = base_sec.replace(microsecond=123456)
        old_subms_ts = base_sec.replace(microsecond=123400).isoformat()
        new_samesec_ts = base_sec.replace(microsecond=500001).isoformat()

        # 1) Old event 56 microseconds BEFORE baseline (same julianday float millisecond!) must be excluded
        self._record(
            "lead",
            "discuss",
            meta={"discussionId": "old-subms"},
            created_at=old_subms_ts,
        )
        # 2) New run created via store in the SAME second AFTER baseline must have microsecond precision & be included
        run_new = self._create_run(
            store, project["project_id"], "SAME_SEC_NEW", [self._card("n1", "codex")]
        )
        # Confirm store.utcnow() itself emits microsecond-level timestamps (not truncated to :00)
        with closing(sqlite3.connect(self.db_path)) as conn:
            raw_created = conn.execute(
                "SELECT created_at FROM runs WHERE task_ref = ?", (run_new["taskRef"],)
            ).fetchone()[0]
            self.assertIn(".", raw_created)
            conn.execute(
                "UPDATE runs SET created_at = ?, updated_at = ? WHERE task_ref = ?",
                (new_samesec_ts, new_samesec_ts, run_new["taskRef"]),
            )
            conn.commit()

        summary = build_telemetry_summary(self.db_path, window_hours=24, since_ts=baseline_dt.isoformat())
        self.assertEqual(summary["kpis"]["discussCount"], 0)
        self.assertEqual(summary["funnel"][0]["count"], 1)

    def test_accept_then_baseline_reset_then_rename_does_not_recount_and_cancel_merges_early_stopped(self) -> None:
        store = self._store()
        project = store.create_project(name="ImmutableAccept", workspace_path=str(self.root))
        run = self._create_run(store, project["project_id"], "OLD_ACCEPTED", [self._card("a1", "codex")])
        job = store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job)
        store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="a" * 40)
        store.mark_run_accepted(run["taskRef"], merge_result={"mergedCards": ["a1"]})

        # Reset baseline strictly after acceptance, then rename the old accepted run
        baseline_ts = (datetime.now(timezone.utc) + timedelta(microseconds=50)).isoformat()
        import time
        time.sleep(0.01)
        store.update_run_meta(run["taskRef"], action="rename", title="OLD_ACCEPTED_RENAMED")

        summary = build_telemetry_summary(self.db_path, window_hours=24, since_ts=baseline_ts)
        self.assertEqual(summary["kpis"]["completedTaskCount"], 0)
        funnel = {stage["key"]: stage for stage in summary["funnel"]}
        self.assertEqual(funnel["run_accepted"]["count"], 0)

        # P2-1: cancel_run followed by worker finish_dispatch preserves cancelled status AND merges earlyStopped stats
        run2 = self._create_run(store, project["project_id"], "CANCEL_STATS", [self._card("c1", "opencode")])
        job2 = store.claim_next_dispatch(available_roles={"opencode"})
        self.assertIsNotNone(job2)
        store.cancel_run(run2["taskRef"], prune=False)
        store.finish_dispatch(
            job2["dispatchId"],
            passed=False,
            reason_code="task_cancelled",
            stats={"earlyStopped": True, "elapsedSec": 12.3},
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            st_row = conn.execute(
                "SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?",
                (job2["dispatchId"],),
            ).fetchone()
        self.assertEqual(st_row[0], "cancelled")
        self.assertTrue(json.loads(st_row[1])["earlyStopped"])

        # P2-2: Dual-source acceptance skew (final_accept.decided_at < baseline < approval_decided.ts)
        # must NOT re-add the already-excluded run via event fallback.
        base_sec = (datetime.now(timezone.utc) - timedelta(seconds=10)).replace(microsecond=0)
        decided_ts = base_sec.replace(microsecond=123456).isoformat()
        baseline_mid = base_sec.replace(microsecond=200000).isoformat()
        event_ts = base_sec.replace(microsecond=234567).isoformat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE runs SET created_at = ?, updated_at = ? WHERE task_ref = ?",
                (decided_ts, decided_ts, run["taskRef"]),
            )
            conn.execute(
                "UPDATE approvals SET decided_at = ?, created_at = ? WHERE task_ref = ? AND kind = 'final_accept'",
                (decided_ts, decided_ts, run["taskRef"]),
            )
            conn.execute(
                "UPDATE events SET ts = ? WHERE task_ref = ? AND kind = 'approval_decided'",
                (event_ts, run["taskRef"]),
            )
            conn.commit()
        summary_skew = build_telemetry_summary(self.db_path, window_hours=24, since_ts=baseline_mid)
        self.assertEqual(summary_skew["kpis"]["completedTaskCount"], 0)
        funnel_skew = {stage["key"]: stage for stage in summary_skew["funnel"]}
        self.assertEqual(funnel_skew["run_accepted"]["count"], 0)
        self.assertEqual(funnel_skew["run_accepted"]["rawCount"], 0)


if __name__ == "__main__":
    unittest.main()
