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
        project_id: str = "",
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
            "project_id": project_id,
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

    def test_v031_discuss_abandon_excludes_locked_and_non_ready_and_tracks_unlock(self) -> None:
        # 1) Three read-only/locked discussions -> must NOT trigger discuss_abandon_high
        for idx in range(3):
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                meta={"discussionId": f"locked-{idx}", "dispatchLocked": True, "readyToDispatch": False},
            )
        # 2) Three clarification-only (readyToDispatch=False) discussions -> must NOT trigger
        for idx in range(3):
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                meta={"discussionId": f"clarify-{idx}", "dispatchLocked": False, "readyToDispatch": False},
            )
        # 3) Three timed-out discussions -> must NOT trigger discuss_abandon_high (tracked by timeout_or_stall)
        for idx in range(3):
            self._record(
                "lead",
                "discuss",
                outcome="timeout",
                meta={"discussionId": f"timeout-{idx}", "reasonCode": "lead_timeout"},
            )
        summary_quiet = build_telemetry_summary(self.db_path, window_hours=24)
        self.assertEqual(summary_quiet["kpis"]["discussCount"], 9)
        codes_quiet = {bp["code"] for bp in summary_quiet["breakpoints"]}
        self.assertNotIn("discuss_abandon_high", codes_quiet)
        self.assertIn("timeout_or_stall", codes_quiet)

        # 4) Discussions that unlock on a later turn (even if inserted out of timestamp order)
        # become actionable and DO trigger discuss_abandon_high when 0/3 convert.
        now = datetime.now(timezone.utc)
        t_earlier = (now - timedelta(minutes=5)).isoformat()
        t_later = (now - timedelta(minutes=1)).isoformat()
        for idx in range(3):
            disc_id = f"unlocked-{idx}"
            # Insert newer unlocked turn first, older locked turn second to test chronological ordering
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                meta={"discussionId": disc_id, "dispatchLocked": False, "readyToDispatch": True},
                created_at=t_later,
            )
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                meta={"discussionId": disc_id, "dispatchLocked": True, "readyToDispatch": False},
                created_at=t_earlier,
            )
        summary_unlocked = build_telemetry_summary(self.db_path, window_hours=24)
        bp_map = {bp["code"]: bp for bp in summary_unlocked["breakpoints"]}
        self.assertIn("discuss_abandon_high", bp_map)
        self.assertEqual(bp_map["discuss_abandon_high"]["severity"], "high")
        self.assertIn("0/3", bp_map["discuss_abandon_high"]["metric"])

    def test_v031_legacy_discuss_without_flags_remains_actionable(self) -> None:
        for idx in range(3):
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                meta={"discussionId": f"legacy-{idx}"},
            )
        summary = build_telemetry_summary(self.db_path, window_hours=24)
        codes = {bp["code"] for bp in summary["breakpoints"]}
        self.assertIn("discuss_abandon_high", codes)

    def test_v031_cancel_only_downgraded_to_low_and_separated_from_real_failures(self) -> None:
        store = self._store()
        project = store.create_project(name="CancelSep", workspace_path=str(self.root))
        for idx in range(2):
            cancelled = self._create_run(
                store, project["project_id"], f"CANCELLED_{idx}", [self._card(f"c{idx}", "codex")]
            )
            store.cancel_run(cancelled["taskRef"])

        # Cancel-only window -> low-severity task_cancelled_only, never high task_failed_or_cancelled
        summary_cancel = build_telemetry_summary(self.db_path, window_hours=24)
        bp_cancel = {bp["code"]: bp for bp in summary_cancel["breakpoints"]}
        self.assertNotIn("task_failed_or_cancelled", bp_cancel)
        self.assertIn("task_cancelled_only", bp_cancel)
        self.assertEqual(bp_cancel["task_cancelled_only"]["severity"], "low")
        self.assertIn("取消卡 2", bp_cancel["task_cancelled_only"]["metric"])
        self.assertIn("取消整单 2", bp_cancel["task_cancelled_only"]["metric"])

        # Add 1 failed card inside a still-active 2-card run -> medium severity (not escalated by cancelled runs)
        partial = self._create_run(
            store,
            project["project_id"],
            "PARTIAL_FAIL",
            [self._card("p1", "dsh"), self._card("p2", "opencode")],
        )
        job_p1 = store.claim_next_dispatch(available_roles={"dsh"})
        self.assertIsNotNone(job_p1)
        store.finish_dispatch(job_p1["dispatchId"], passed=False, reason_code="verify_hook_failed", exit_code=0)
        summary_med = build_telemetry_summary(self.db_path, window_hours=24)
        bp_med = {bp["code"]: bp for bp in summary_med["breakpoints"]}
        self.assertIn("task_failed_or_cancelled", bp_med)
        self.assertNotIn("task_cancelled_only", bp_med)
        self.assertEqual(bp_med["task_failed_or_cancelled"]["severity"], "medium")
        self.assertIn("失败卡 1 · 失败整单 0", bp_med["task_failed_or_cancelled"]["metric"])
        self.assertIn("另取消卡 2 · 取消整单 2", bp_med["task_failed_or_cancelled"]["metric"])

        # Finish second card as failed -> whole run fails -> escalates to high severity
        job_p2 = store.claim_next_dispatch(available_roles={"opencode"})
        self.assertIsNotNone(job_p2)
        store.finish_dispatch(job_p2["dispatchId"], passed=False, reason_code="verify_hook_failed", exit_code=0)
        self.assertEqual(store.get_run_detail(partial["taskRef"])["status"], "failed")
        summary_high = build_telemetry_summary(self.db_path, window_hours=24)
        bp_high = {bp["code"]: bp for bp in summary_high["breakpoints"]}
        self.assertEqual(bp_high["task_failed_or_cancelled"]["severity"], "high")
        self.assertIn("失败卡 2 · 失败整单 1", bp_high["task_failed_or_cancelled"]["metric"])

    def test_v031_adversarial_regressions_immutable_terminal_ts_recent_failures_superseded_and_converted(self) -> None:
        import time

        store = self._store()
        project = store.create_project(name="AdvReg", workspace_path=str(self.root))

        # P1-2: Cancel-only report must NOT list cancelled cards under 最近失败卡片
        c_only = self._create_run(
            store, project["project_id"], "CANCEL_ONLY_REPORT", [self._card("cancel-card", "codex")]
        )
        store.cancel_run(c_only["taskRef"])
        md_cancel = render_telemetry_report(self.db_path, window_hours=24)
        self.assertIn("存在主动取消任务（无失败终态）", md_cancel)
        self.assertNotIn("cancel-card", md_cancel)

        # P1-1: Pre-baseline failed & cancelled runs must NOT resurrect after rename/archive/delete
        f_old = self._create_run(
            store, project["project_id"], "OLD_FAIL", [self._card("old-fail-card", "dsh")]
        )
        job_f = store.claim_next_dispatch(available_roles={"dsh"})
        self.assertIsNotNone(job_f)
        store.finish_dispatch(job_f["dispatchId"], passed=False, reason_code="verify_hook_failed", exit_code=0)
        self.assertEqual(store.get_run_detail(f_old["taskRef"])["status"], "failed")

        baseline_ts = (datetime.now(timezone.utc) + timedelta(microseconds=50)).isoformat()
        time.sleep(0.01)
        store.update_run_meta(f_old["taskRef"], action="rename", title="OLD_FAIL_RENAMED")
        store.update_run_meta(f_old["taskRef"], action="archive")
        store.update_run_meta(c_only["taskRef"], action="delete")

        summary_post = build_telemetry_summary(self.db_path, window_hours=24, since_ts=baseline_ts)
        self.assertEqual(summary_post["breakpoints"], [])

        # P1-3: Late superseded=True response & late lower-stateSeq timeout must NOT clobber ready turn
        time.sleep(0.02)
        base_now = datetime.now(timezone.utc)
        t1 = (base_now - timedelta(milliseconds=10)).isoformat()
        t2 = (base_now - timedelta(milliseconds=8)).isoformat()
        for idx in range(3):
            disc = f"race-{idx}"
            # Turn 2 (seq=2) finishes fast with readyToDispatch=True
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                meta={"discussionId": disc, "stateSeq": 2, "superseded": False, "dispatchLocked": False, "readyToDispatch": True},
                created_at=t1,
            )
            # Turn 1 (seq=1) finishes later as superseded (or timeout) with readyToDispatch=False
            self._record(
                "lead",
                "discuss",
                outcome="ok" if idx < 2 else "timeout",
                meta={"discussionId": disc, "stateSeq": 1, "superseded": idx < 2, "dispatchLocked": False, "readyToDispatch": False},
                created_at=t2,
            )
        summary_race = build_telemetry_summary(self.db_path, window_hours=24, since_ts=baseline_ts)
        bp_race = {bp["code"]: bp for bp in summary_race["breakpoints"]}
        self.assertIn("discuss_abandon_high", bp_race)
        self.assertIn("可派发会话 0/3", bp_race["discuss_abandon_high"]["metric"])

        # P1-4: Converted discussion that later becomes locked/non-ready must stay counted as converted
        # Convert race-0 and add race-3 converted+later locked -> 2/4 = 50% >= 45% -> NO discuss_abandon_high
        t3 = (base_now - timedelta(milliseconds=5)).isoformat()
        t4 = (base_now - timedelta(milliseconds=2)).isoformat()
        self._record(
            "lead",
            "discuss",
            outcome="ok",
            meta={"discussionId": "race-3", "stateSeq": 1, "dispatchLocked": False, "readyToDispatch": True},
            created_at=t1,
        )
        self._record(
            "draft",
            "propose",
            meta={"requestId": "req-r0", "entityId": "req-r0", "discussionId": "race-0"},
            created_at=t3,
        )
        self._record(
            "draft",
            "propose",
            meta={"requestId": "req-r3", "entityId": "req-r3", "discussionId": "race-3"},
            created_at=t3,
        )
        # Follow-up on race-3 locks dispatch (using string/int bool-ish values to also test P2-3)
        self._record(
            "lead",
            "discuss",
            outcome="ok",
            meta={"discussionId": "race-3", "stateSeq": 2, "dispatchLocked": "true", "readyToDispatch": 0},
            created_at=t4,
        )
        # Also test P2-2: outcome="blocked" is excluded from actionable_discuss
        self._record(
            "lead",
            "discuss",
            outcome="blocked",
            meta={"discussionId": "blocked-only"},
            created_at=t4,
        )
        summary_conv = build_telemetry_summary(self.db_path, window_hours=24, since_ts=baseline_ts)
        self.assertNotIn("discuss_abandon_high", {bp["code"] for bp in summary_conv["breakpoints"]})

    def test_v031_codex_r1_idempotent_cancel_and_cross_project_discussion_isolation(self) -> None:
        store = self._store()
        proj_a = store.create_project(name="ProjA", workspace_path=str(self.root))
        proj_b = store.create_project(name="ProjB", workspace_path=str(self.root))

        # P2-1: Pre-baseline cancel at T1 (01:00) followed by baseline at T2 (02:00) and repeated cancel at T3 (03:00)
        now = datetime.now(timezone.utc)
        t_cancel_1 = (now - timedelta(hours=3)).isoformat()
        t_baseline = (now - timedelta(hours=2)).isoformat()
        t_cancel_2 = (now - timedelta(hours=1)).isoformat()

        run_c = self._create_run(store, proj_a["project_id"], "REPEAT_CANCEL", [self._card("rc1", "codex")])
        store.cancel_run(run_c["taskRef"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE runs SET created_at = ?, updated_at = ? WHERE task_ref = ?", (t_cancel_1, t_cancel_1, run_c["taskRef"]))
            conn.execute("UPDATE tasks SET started_at = ?, ended_at = ?, updated_at = ?", (t_cancel_1, t_cancel_1, t_cancel_1))
            conn.execute("UPDATE events SET ts = ? WHERE task_ref = ?", (t_cancel_1, run_c["taskRef"]))
            conn.commit()
            ev_count_before = conn.execute(
                "SELECT COUNT(*) FROM events WHERE task_ref = ? AND kind = 'workbench_sync'",
                (run_c["taskRef"],),
            ).fetchone()[0]

        # Idempotent second cancel_run must NOT append new workbench_sync event or update updated_at
        store.cancel_run(run_c["taskRef"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            ev_count_after = conn.execute(
                "SELECT COUNT(*) FROM events WHERE task_ref = ? AND kind = 'workbench_sync'",
                (run_c["taskRef"],),
            ).fetchone()[0]
            updated_after = conn.execute(
                "SELECT updated_at FROM runs WHERE task_ref = ?",
                (run_c["taskRef"],),
            ).fetchone()[0]
        self.assertEqual(ev_count_after, ev_count_before)
        self.assertEqual(updated_after, t_cancel_1)
        self.assertEqual(build_telemetry_summary(self.db_path, window_hours=24, since_ts=t_baseline)["breakpoints"], [])

        # Historical DB with an already-recorded duplicate cancel event at T3 > baseline must still anchor on earliest cancel T1
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO events (event_id, ts, project_id, task_ref, sender_role, kind, text, meta_json) VALUES (?, ?, ?, ?, 'system', 'workbench_sync', 'dup cancel', ?)",
                ("ev-dup-cancel", t_cancel_2, proj_a["project_id"], run_c["taskRef"], json.dumps({"status": "cancelled"})),
            )
            conn.execute("UPDATE runs SET updated_at = ? WHERE task_ref = ?", (t_cancel_2, run_c["taskRef"]))
            conn.commit()
        self.assertEqual(build_telemetry_summary(self.db_path, window_hours=24, since_ts=t_baseline)["breakpoints"], [])

        # Retry-then-fail run: failed at T1, retried and failed again at T3 > baseline MUST still count as failed
        run_rf = self._create_run(store, proj_a["project_id"], "RETRY_FAIL", [self._card("rf1", "dsh")])
        job_rf = store.claim_next_dispatch(available_roles={"dsh"})
        self.assertIsNotNone(job_rf)
        store.finish_dispatch(job_rf["dispatchId"], passed=False, reason_code="verify_hook_failed", exit_code=0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE runs SET created_at = ?, updated_at = ? WHERE task_ref = ?", (t_cancel_1, t_cancel_2, run_rf["taskRef"]))
            conn.execute("UPDATE tasks SET started_at = ?, ended_at = ?, updated_at = ? WHERE card_id = 'rf1'", (t_cancel_1, t_cancel_1, t_cancel_1))
            conn.execute("UPDATE dispatches SET started_at = ?, ended_at = ? WHERE dispatch_id = ?", (t_cancel_1, t_cancel_1, job_rf["dispatchId"]))
            conn.execute("UPDATE events SET ts = ? WHERE task_ref = ?", (t_cancel_1, run_rf["taskRef"]))
            conn.execute(
                "INSERT INTO events (event_id, ts, project_id, task_ref, sender_role, kind, text, meta_json) VALUES (?, ?, ?, ?, 'system', 'workbench_sync', 'retry failed', ?)",
                ("ev-retry-fail", t_cancel_2, proj_a["project_id"], run_rf["taskRef"], json.dumps({"status": "failed"})),
            )
            conn.commit()
        summary_rf = build_telemetry_summary(self.db_path, window_hours=24, since_ts=t_baseline)
        self.assertIn("task_failed_or_cancelled", {bp["code"] for bp in summary_rf["breakpoints"]})

        # P2-2: Cross-project identical implicit discussionIds + different stateSeq must stay isolated
        t_b = (now - timedelta(minutes=10)).isoformat()
        t_a = (now - timedelta(minutes=5)).isoformat()
        for idx in range(3):
            same_disc = f"disc-same-opening-{idx}"
            # Project B has seq=2 locked at earlier timestamp
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                project_id=proj_b["project_id"],
                meta={"discussionId": same_disc, "stateSeq": 2, "dispatchLocked": True, "readyToDispatch": False},
                created_at=t_b,
            )
            # Project A has seq=1 readyToDispatch=True at later timestamp
            self._record(
                "lead",
                "discuss",
                outcome="ok",
                project_id=proj_a["project_id"],
                meta={"discussionId": same_disc, "stateSeq": 1, "dispatchLocked": False, "readyToDispatch": True},
                created_at=t_a,
            )
        summary_iso = build_telemetry_summary(self.db_path, window_hours=24, since_ts=t_baseline)
        self.assertEqual(summary_iso["kpis"]["discussCount"], 6)
        bp_iso = {bp["code"]: bp for bp in summary_iso["breakpoints"]}
        self.assertIn("discuss_abandon_high", bp_iso)
        self.assertIn("可派发会话 0/3", bp_iso["discuss_abandon_high"]["metric"])

        # Converting disc-same-opening-0 in Project B must NOT falsely convert Project A's disc-same-opening-0
        self._record(
            "draft",
            "propose",
            project_id=proj_b["project_id"],
            meta={"requestId": "req-proj-b-0", "entityId": "req-proj-b-0", "discussionId": "disc-same-opening-0"},
            created_at=(now - timedelta(minutes=2)).isoformat(),
        )
        summary_b_conv = build_telemetry_summary(self.db_path, window_hours=24, since_ts=t_baseline)
        bp_b_conv = {bp["code"]: bp for bp in summary_b_conv["breakpoints"]}
        self.assertEqual(summary_b_conv["kpis"]["convertedDiscussCount"], 1)
        self.assertIn("discuss_abandon_high", bp_b_conv)
        self.assertIn("可派发会话 1/4", bp_b_conv["discuss_abandon_high"]["metric"])

    def test_v031_codex_r2_projectless_ambiguity_blocks_false_conversion(self) -> None:
        # Case A: 3 actionable projectless discussions + 3 locked proj-B discussions (same bare IDs)
        # + 3 projectless drafts -> candidate is ambiguous (2 candidates per bare ID) -> 0 conversions, 0/3 alarm
        db_a = self.root / "r2_case_a.sqlite3"
        for idx in range(3):
            disc = f"ambig-{idx}"
            record_telemetry_event(db_a, {
                "category": "lead", "event_name": "discuss", "outcome": "ok",
                "meta": {"discussionId": disc, "dispatchLocked": False, "readyToDispatch": True},
            })
            record_telemetry_event(db_a, {
                "category": "lead", "event_name": "discuss", "outcome": "ok", "project_id": "proj-B",
                "meta": {"discussionId": disc, "dispatchLocked": True, "readyToDispatch": False},
            })
            record_telemetry_event(db_a, {
                "category": "draft", "event_name": "propose", "outcome": "ok",
                "meta": {"requestId": f"req-a-{idx}", "entityId": f"req-a-{idx}", "discussionId": disc},
            })
        sum_a = build_telemetry_summary(db_a, window_hours=24)
        self.assertEqual(sum_a["kpis"]["discussCount"], 6)
        self.assertEqual(sum_a["kpis"]["convertedDiscussCount"], 0)
        bp_a = {bp["code"]: bp for bp in sum_a["breakpoints"]}
        self.assertIn("discuss_abandon_high", bp_a)
        self.assertIn("可派发会话 0/3", bp_a["discuss_abandon_high"]["metric"])

        # Case B: Same 6 discussions + 3 proj-A drafts -> still ambiguous -> 0 conversions, 0/3 alarm
        db_b = self.root / "r2_case_b.sqlite3"
        for idx in range(3):
            disc = f"ambig-{idx}"
            record_telemetry_event(db_b, {
                "category": "lead", "event_name": "discuss", "outcome": "ok",
                "meta": {"discussionId": disc, "dispatchLocked": False, "readyToDispatch": True},
            })
            record_telemetry_event(db_b, {
                "category": "lead", "event_name": "discuss", "outcome": "ok", "project_id": "proj-B",
                "meta": {"discussionId": disc, "dispatchLocked": True, "readyToDispatch": False},
            })
            record_telemetry_event(db_b, {
                "category": "draft", "event_name": "propose", "outcome": "ok", "project_id": "proj-A",
                "meta": {"requestId": f"req-b-{idx}", "entityId": f"req-b-{idx}", "discussionId": disc},
            })
        sum_b = build_telemetry_summary(db_b, window_hours=24)
        self.assertEqual(sum_b["kpis"]["discussCount"], 6)
        self.assertEqual(sum_b["kpis"]["convertedDiscussCount"], 0)
        bp_b = {bp["code"]: bp for bp in sum_b["breakpoints"]}
        self.assertIn("discuss_abandon_high", bp_b)
        self.assertIn("可派发会话 0/3", bp_b["discuss_abandon_high"]["metric"])

        # Case C: Unique legacy projectless discussions + proj-A drafts -> unambiguous fallback succeeds
        db_c = self.root / "r2_case_c.sqlite3"
        for idx in range(3):
            disc = f"uniq-legacy-{idx}"
            record_telemetry_event(db_c, {
                "category": "lead", "event_name": "discuss", "outcome": "ok",
                "meta": {"discussionId": disc, "dispatchLocked": False, "readyToDispatch": True},
            })
            record_telemetry_event(db_c, {
                "category": "draft", "event_name": "propose", "outcome": "ok", "project_id": "proj-A",
                "meta": {"requestId": f"req-c-{idx}", "entityId": f"req-c-{idx}", "discussionId": disc},
            })
        sum_c = build_telemetry_summary(db_c, window_hours=24)
        self.assertEqual(sum_c["kpis"]["discussCount"], 3)
        self.assertEqual(sum_c["kpis"]["convertedDiscussCount"], 3)
        self.assertNotIn("discuss_abandon_high", {bp["code"] for bp in sum_c["breakpoints"]})

    def test_v031_codex_r3_tuple_key_prevents_encoded_discussion_id_collision(self) -> None:
        # 1) Projectless literal ID "proj:proj-example::sample" vs proj-example ID "sample" must stay distinct (2 discussions)
        db_1 = self.root / "r3_tuple_1.sqlite3"
        record_telemetry_event(db_1, {
            "category": "lead", "event_name": "discuss", "outcome": "ok",
            "meta": {"discussionId": "proj:proj-example::sample", "dispatchLocked": False, "readyToDispatch": True},
        })
        record_telemetry_event(db_1, {
            "category": "lead", "event_name": "discuss", "outcome": "ok", "project_id": "proj-example",
            "meta": {"discussionId": "sample", "dispatchLocked": True, "readyToDispatch": False},
        })
        sum_1 = build_telemetry_summary(db_1, window_hours=24)
        self.assertEqual(sum_1["kpis"]["discussCount"], 2)

        # 2) Only projectless "proj:proj-example::sample" exists; proj-example draft referencing "sample" must NOT match
        db_2 = self.root / "r3_tuple_2.sqlite3"
        record_telemetry_event(db_2, {
            "category": "lead", "event_name": "discuss", "outcome": "ok",
            "meta": {"discussionId": "proj:proj-example::sample", "dispatchLocked": False, "readyToDispatch": True},
        })
        record_telemetry_event(db_2, {
            "category": "draft", "event_name": "propose", "outcome": "ok", "project_id": "proj-example",
            "meta": {"requestId": "req-ex", "entityId": "req-ex", "discussionId": "sample"},
        })
        sum_2 = build_telemetry_summary(db_2, window_hours=24)
        self.assertEqual(sum_2["kpis"]["discussCount"], 1)
        self.assertEqual(sum_2["kpis"]["convertedDiscussCount"], 0)


if __name__ == "__main__":
    unittest.main()
