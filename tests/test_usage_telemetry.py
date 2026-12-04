"""Unit and HTTP tests for local SQLite usage telemetry and breakpoint analytics."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from test_shared_board import load_window
from trisession import usage_telemetry


class UsageTelemetryUnitTests(unittest.TestCase):
    def _mem_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        usage_telemetry.ensure_schema(conn)
        return conn

    def test_record_event_rejects_pii_and_disallowed_fields(self) -> None:
        conn = self._mem_conn()
        self.addCleanup(conn.close)

        with self.assertRaisesRegex(ValueError, "invalid_telemetry_category"):
            usage_telemetry.record_event(conn, category="unknown", action="click")
        with self.assertRaisesRegex(ValueError, "invalid_telemetry_action"):
            usage_telemetry.record_event(conn, category="ui", action="Bad Action!")
        with self.assertRaisesRegex(ValueError, "invalid_telemetry_role"):
            usage_telemetry.record_event(conn, category="ui", action="click", role="hacker")
        with self.assertRaisesRegex(ValueError, "disallowed_telemetry_meta_key"):
            usage_telemetry.record_event(
                conn,
                category="ui",
                action="click",
                meta={"prompt": "secret prompt text"},
            )
        with self.assertRaisesRegex(ValueError, "invalid_telemetry_meta_value"):
            usage_telemetry.record_event(
                conn,
                category="ui",
                action="click",
                meta={"view": "hello\nworld with spaces"},
            )
        with self.assertRaisesRegex(ValueError, "invalid_telemetry_meta_value"):
            usage_telemetry.record_event(
                conn,
                category="ui",
                action="click",
                meta={"contextRatio": float("nan")},
            )

        # Non-strict mode strips unrecognized meta keys & role without storing PII.
        row_id = usage_telemetry.record_event(
            conn,
            category="ui",
            action="mode_switch",
            role="unknown_host",
            meta={"fromMode": "dispatch", "toMode": "discuss", "secretBody": "drop me"},
            strict=False,
        )
        self.assertGreater(row_id, 0)
        stored_role, stored_meta = conn.execute(
            "SELECT role, meta_json FROM telemetry_events WHERE id = ?",
            (row_id,),
        ).fetchone()
        self.assertEqual(stored_role, "")
        self.assertEqual(json.loads(stored_meta), {"fromMode": "dispatch", "toMode": "discuss"})

    def test_idle_projection_does_not_count_as_an_approval_and_zcode_is_monitored(self) -> None:
        from trisession.snapshot import _public_ref, publicize_snapshot

        idle = publicize_snapshot({"scenarioId": "no-task", "task": {"id": "no-task"}})
        self.assertEqual(idle["scenarioId"], "no-task")
        self.assertEqual(idle["task"]["id"], "no-task")

        with closing(self._mem_conn()) as conn:
            legacy_idle_ref = _public_ref("REF", "no-task")
            for ref in (legacy_idle_ref, "TASK-CF964989"):
                usage_telemetry.record_event(conn, category="draft", action="committed", task_id=ref)
            usage_telemetry.record_event(
                conn, category="ops", action="worker_blocked", role="zcode",
                task_id="TASK-CF964989", outcome="blocked", reason_code="headless_cli_exit_1",
            )
            report = usage_telemetry.analyze_breakpoints(conn)
        self.assertEqual(report["kpis"]["approvalCommittedCount"], 1)
        zcode = next(host for host in report["hostReliability"] if host["role"] == "zcode")
        self.assertEqual(zcode["blockedCount"], 1)
        self.assertEqual(zcode["topReason"], "headless_cli_exit_1")

    def test_retention_pruning_caps_events_and_snapshots(self) -> None:
        conn = self._mem_conn()
        self.addCleanup(conn.close)

        with patch.object(usage_telemetry, "MAX_EVENTS", 10), patch.object(
            usage_telemetry, "MAX_SNAPSHOTS", 6
        ), patch.object(usage_telemetry, "_PRUNE_BATCH", 2):
            for i in range(15):
                usage_telemetry.record_event(
                    conn,
                    category="ui",
                    action="view_switch",
                    meta={"view": f"v{i}"},
                )
            for i in range(10):
                usage_telemetry.record_snapshot(
                    conn,
                    {"task": {"id": f"TASK-{i:04d}"}, "agents": [], "stardust": {}},
                )

        ev_count = conn.execute("SELECT count(*) FROM telemetry_events").fetchone()[0]
        snap_count = conn.execute("SELECT count(*) FROM telemetry_snapshots").fetchone()[0]
        self.assertLessEqual(ev_count, 10)
        self.assertGreater(ev_count, 0)
        self.assertLessEqual(snap_count, 6)
        self.assertGreater(snap_count, 0)

    def test_analyze_breakpoints_triggers_all_six_rules_and_markdown(self) -> None:
        conn = self._mem_conn()
        self.addCleanup(conn.close)
        now_ms = int(time.time() * 1000)

        # 1 + 3 + 4: 5 distinct lead.discuss sessions (3 timeouts, 8 total turns with changing prefixSha256 on disc-0)
        for idx in range(5):
            is_timeout = idx < 3
            usage_telemetry.record_event(
                conn,
                category="lead",
                action="discuss",
                task_id="TASK-THRASH",
                entity_id=f"disc-{idx}",
                role="codex",
                mode="discuss",
                outcome="timeout" if is_timeout else ("reused" if idx == 4 else "ok"),
                duration_ms=1000 + idx * 500,
                meta={
                    "prefixSha256": f"sha-init-{idx}",
                    "sessionReused": idx == 4,
                    "readyToDispatch": idx == 4,
                },
                ts_ms=now_ms - (1000 * (12 - idx)),
            )
        for extra in range(3):
            usage_telemetry.record_event(
                conn,
                category="lead",
                action="discuss",
                task_id="TASK-THRASH",
                entity_id="disc-0",
                role="codex",
                mode="discuss",
                outcome="ok",
                duration_ms=1200 + extra * 100,
                meta={"prefixSha256": f"sha-drift-{extra}", "sessionReused": False},
                ts_ms=now_ms - (1000 * (6 - extra)),
            )

        # Only 1 draft propose -> 1/5 = 20% < 45% -> triggers discuss_abandon_high
        usage_telemetry.record_event(
            conn,
            category="draft",
            action="propose",
            task_id="TASK-THRASH",
            entity_id="req-thrash-1",
            role="codex",
            outcome="ok",
            meta={"discussionId": "disc-0"},
            ts_ms=now_ms - 4000,
        )

        # 2 + 5: verify rework & unstable dsh host (2 blocked + 1 ok)
        for outcome in ("blocked", "blocked", "ok"):
            usage_telemetry.record_event(
                conn,
                category="verify",
                action="worker_handback",
                task_id="TASK-VERIFY",
                role="dsh",
                outcome=outcome,
                reason_code="verify_hook_failed" if outcome == "blocked" else "",
                meta={"checkCount": 2, "passedCount": 0 if outcome == "blocked" else 2},
                ts_ms=now_ms - 2000,
            )

        # 6: 5 pending approval snapshots with 0 approval_committed events
        for i in range(5):
            usage_telemetry.record_snapshot(
                conn,
                {
                    "task": {"id": "TASK-THRASH"},
                    "agents": [{"id": "dsh", "activity": {"state": "blocked"}}],
                    "stardust": {
                        "notification": "pending_approval",
                        "queueCounts": {"pending": 1},
                        "sessions": {"dsh": {"hooks": "failed"}},
                    },
                },
                ts_ms=now_ms - 1000 + i,
            )

        summary = usage_telemetry.analyze_breakpoints(conn, window_hours=24, now_ms=now_ms)
        kpis = summary["kpis"]
        self.assertEqual(kpis["discussCount"], 5)
        self.assertEqual(kpis["discussTurnCount"], 8)
        self.assertEqual(kpis["draftProposeCount"], 1)
        self.assertEqual(kpis["leadTimeoutCount"], 3)
        self.assertEqual(kpis["verifyPassedCount"], 1)
        self.assertEqual(kpis["verifyFailedCount"], 2)
        self.assertAlmostEqual(kpis["dispatchConversionRate"], 0.2, places=3)
        self.assertAlmostEqual(kpis["prefixStabilityRate"], 0.0, places=3)
        self.assertAlmostEqual(kpis["sessionReuseRate"], 1 / 8, places=3)
        self.assertGreaterEqual(kpis["leadLatencyP95Ms"], kpis["leadLatencyP50Ms"])

        codes = [bp["code"] for bp in summary["breakpoints"]]
        self.assertEqual(
            set(codes),
            {
                "discuss_abandon_high",
                "verify_hook_rework",
                "lead_timeout_spike",
                "prefix_cache_thrash",
                "host_unstable_dsh",
                "host_unstable_codex",
                "approval_queue_stall",
            },
        )
        severities = [bp["severity"] for bp in summary["breakpoints"]]
        sev_rank = {"high": 0, "medium": 1, "low": 2}
        self.assertEqual(severities, sorted(severities, key=sev_rank.__getitem__))

        md = usage_telemetry.render_breakpoint_report_md(summary)
        self.assertIn("Team up 使用断点分析报告", md)
        self.assertIn("交回门禁触发验证返工", md)
        self.assertIn("讨论后未转化为正式派工", md)

    def test_record_snapshot_extracts_safe_state_without_raw_prompts(self) -> None:
        conn = self._mem_conn()
        self.addCleanup(conn.close)
        row_id = usage_telemetry.record_snapshot(
            conn,
            {
                "task": {"id": "TASK-SAFE1", "title": "SUPER_SECRET_USER_PROMPT"},
                "taskQueue": {"pendingCount": 2},
                "agents": [
                    {"id": "dsh", "activity": {"state": "needs-verification"}},
                    {"id": "codex", "activity": {"state": "executing"}},
                ],
                "stardust": {
                    "notification": "pending_approval",
                    "quota": {"dsh": {"remainingRatio": 0.42, "contextRatio": 0.55}},
                    "sessions": {"dsh": {"hooks": "failed", "notes": "RAW_DIFF_SHOULD_NOT_STORE"}},
                },
            },
        )
        self.assertGreater(row_id, 0)
        row = conn.execute(
            "SELECT task_id, active_roles_json, pending_approvals, blocked_roles_json, quota_pressure_json, verify_state "
            "FROM telemetry_snapshots WHERE id = ?",
            (row_id,),
        ).fetchone()
        self.assertEqual(row[0], "TASK-SAFE1")
        self.assertEqual(json.loads(row[1]), ["codex", "dsh"])
        self.assertEqual(row[2], 2)
        self.assertEqual(json.loads(row[3]), {"dsh": "needs-verification"})
        self.assertEqual(json.loads(row[4]), {"dsh": {"contextRatio": 0.55, "remainingRatio": 0.42}})
        self.assertEqual(row[5], "failed")
        dumped = json.dumps(list(row))
        self.assertNotIn("SUPER_SECRET_USER_PROMPT", dumped)
        self.assertNotIn("RAW_DIFF_SHOULD_NOT_STORE", dumped)

    def test_blocker6_browser_ui_allowlist_entity_funnel_null_rates_and_persistent_dedup(self) -> None:
        conn = self._mem_conn()
        self.addCleanup(conn.close)

        # 1. browser_ui strict allowlist rejects forged business events, bad outcomes, reason codes, durations, & bad meta
        with self.assertRaisesRegex(ValueError, "disallowed_ui_telemetry_event"):
            usage_telemetry.record_event(conn, category="verify", action="worker_handback", source="browser_ui")
        with self.assertRaisesRegex(ValueError, "disallowed_ui_telemetry_event"):
            usage_telemetry.record_event(conn, category="lead", action="discuss", source="browser_ui")
        with self.assertRaisesRegex(ValueError, "disallowed_ui_telemetry_fields"):
            usage_telemetry.record_event(conn, category="ui", action="mode_switch", source="browser_ui", outcome="blocked")
        with self.assertRaisesRegex(ValueError, "disallowed_ui_telemetry_fields"):
            usage_telemetry.record_event(conn, category="ui", action="mode_switch", source="browser_ui", reason_code="x")
        with self.assertRaisesRegex(ValueError, "disallowed_ui_telemetry_fields"):
            usage_telemetry.record_event(conn, category="ui", action="mode_switch", source="browser_ui", duration_ms=12)
        with self.assertRaisesRegex(ValueError, "invalid_telemetry_meta_value"):
            usage_telemetry.record_event(
                conn, category="ui", action="mode_switch", source="browser_ui",
                meta={"fromMode": "hacked", "toMode": "discuss"},
            )

        # Empty denominator honesty: None rates + "暂无样本" in Markdown
        empty_sum = usage_telemetry.analyze_breakpoints(conn, window_hours=24)
        self.assertIsNone(empty_sum["kpis"]["verifyPassRate"])
        self.assertIsNone(empty_sum["kpis"]["dispatchConversionRate"])
        self.assertIsNone(empty_sum["kpis"]["prefixStabilityRate"])
        self.assertIsNone(empty_sum["kpis"]["sessionReuseRate"])
        empty_md = usage_telemetry.render_breakpoint_report_md(empty_sum)
        self.assertIn("暂无样本", empty_md)
        self.assertNotIn("100%", empty_md)
        self.assertNotIn("100.0%", empty_md)

        # 2. 3 discuss turns sharing 1 discussion entity_id + 1 draft.propose -> 100% conversion (not 33.33%)
        for _turn in range(3):
            usage_telemetry.record_event(
                conn,
                category="lead",
                action="discuss",
                task_id="TASK-FUNNEL",
                entity_id="disc-shared-1",
                role="codex",
                outcome="ok",
                meta={"prefixSha256": "p" * 64, "sessionReused": _turn > 0},
            )
        usage_telemetry.record_event(
            conn,
            category="draft",
            action="propose",
            task_id="TASK-FUNNEL",
            entity_id="req-shared-1",
            role="codex",
            outcome="ok",
            meta={"discussionId": "disc-shared-1"},
        )
        # 1 branch worker_handback MUST NOT count as task_completed
        usage_telemetry.record_event(
            conn,
            category="ops",
            action="worker_handback",
            task_id="TASK-FUNNEL",
            entity_id="TASK-FUNNEL:dsh",
            role="dsh",
            outcome="ok",
        )
        funnel_mid = usage_telemetry.analyze_breakpoints(conn, window_hours=24)["kpis"]
        self.assertEqual(funnel_mid["discussTurnCount"], 3)
        self.assertEqual(funnel_mid["discussCount"], 1)
        self.assertEqual(funnel_mid["draftProposeCount"], 1)
        self.assertAlmostEqual(funnel_mid["dispatchConversionRate"], 1.0, places=4)
        self.assertEqual(funnel_mid["handbackBranchCount"], 1)
        self.assertEqual(funnel_mid["completedTaskCount"], 0)
        self.assertAlmostEqual(funnel_mid["handbackCompletionRate"], 0.0, places=4)

        # Funnel monotonicity: with 2 discuss sessions & 1 handback branch, handback_returned pct MUST be 50 (< 100)
        usage_telemetry.record_event(
            conn, category="lead", action="discuss", task_id="TASK-FUNNEL-2", entity_id="disc-shared-2", role="codex", outcome="ok",
        )
        funnel_check = usage_telemetry.analyze_breakpoints(conn, window_hours=24)["funnel"]
        hb_row = next(r for r in funnel_check if r["key"] == "handback_returned")
        self.assertEqual(hb_row["count"], 1)
        self.assertEqual(hb_row["pct"], 50)

        usage_telemetry.record_event(
            conn,
            category="ops",
            action="task_completed",
            task_id="TASK-FUNNEL",
            entity_id="TASK-FUNNEL",
            role="codex",
            outcome="ok",
        )
        funnel_done = usage_telemetry.analyze_breakpoints(conn, window_hours=24)["kpis"]
        self.assertEqual(funnel_done["completedTaskCount"], 1)
        self.assertAlmostEqual(funnel_done["handbackCompletionRate"], 1.0, places=4)

        # 3. Persistent SQLite telemetry_dedup survives connection close & reopen
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "dedup.sqlite3"
            with closing(sqlite3.connect(db_file)) as c1:
                usage_telemetry.ensure_schema(c1)
                id1 = usage_telemetry.record_event(
                    c1, category="ops", action="task_completed",
                    task_id="TASK-D1", entity_id="TASK-D1", dedup_key="snap:task_completed:TASK-D1",
                )
                c1.commit()
                self.assertGreater(id1, 0)
            with closing(sqlite3.connect(db_file)) as c2:
                usage_telemetry.ensure_schema(c2)
                id2 = usage_telemetry.record_event(
                    c2, category="ops", action="task_completed",
                    task_id="TASK-D1", entity_id="TASK-D1", dedup_key="snap:task_completed:TASK-D1",
                )
                c2.commit()
                self.assertEqual(id2, 0)
                cnt = c2.execute("SELECT count(*) FROM telemetry_events").fetchone()[0]
                self.assertEqual(cnt, 1)


class TelemetryHttpApiTests(unittest.TestCase):
    def _start_server(self):
        window = load_window()
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "workbench.sqlite3"
        snapshot = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {"id": "TASK-TELE1", "title": "Telemetry Test"},
            "approvalPolicy": "auto",
            "source": {"snapshotId": "SNAPSHOT-TELE1"},
            "stardust": {"quota": {}, "sessions": {}},
            "bindingSessions": [{"id": "codex", "state": "verified"}],
            "agents": [{"id": "codex", "activity": {"state": "executing"}}],
        }
        state = window.WindowState("", "secret-board-token", "", 0, snapshot_reader=lambda: snapshot)
        stop_event = threading.Event()
        self.addCleanup(stop_event.set)
        draft_call = Mock(return_value={
            "ok": True,
            "requestId": "start-" + ("a" * 32),
            "state": "committed",
            "taskId": "T-20261201-083500-abcdef",
        })
        handler = window.make_handler(
            state,
            False,
            shared=True,
            draft_call=draft_call,
            deployment_id="DEP-TELE-TEST",
            workbench_db_path=db_path,
            stop_event=stop_event,
        )
        server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def _req(self, port: int, method: str, path: str, *, body=None, origin: str | None = None, extra_headers=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = dict(extra_headers or {})
            payload = None
            if body is not None:
                payload = body if isinstance(body, (str, bytes)) else json.dumps(body)
                headers["Content-Type"] = "application/json"
            if origin is not None:
                headers["Origin"] = origin
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
        finally:
            conn.close()

    def test_telemetry_http_endpoints_and_security_limits(self) -> None:
        server, origin = self._start_server()
        port = server.server_port

        status, body = self._req(
            port,
            "POST",
            "/api/telemetry/event",
            origin=origin,
            body={
                "category": "ui",
                "action": "mode_switch",
                "mode": "discuss",
                "role": "codex",
                "outcome": "ok",
                "meta": {"fromMode": "dispatch", "toMode": "discuss"},
            },
        )
        self.assertEqual(status, 202)
        self.assertTrue(body["ok"])
        self.assertGreater(body["id"], 0)

        # Untrusted origin rejected
        status_bad_origin, _ = self._req(
            port,
            "POST",
            "/api/telemetry/event",
            origin="http://evil.example",
            body={"category": "ui", "action": "mode_switch"},
        )
        self.assertEqual(status_bad_origin, 403)

        # Payload > 4096 bytes rejected with 413
        oversize = json.dumps({"category": "ui", "action": "mode_switch", "session_id": "a" * 4500})
        status_big, big_body = self._req(
            port,
            "POST",
            "/api/telemetry/event",
            origin=origin,
            body=oversize,
        )
        self.assertEqual(status_big, 413)
        self.assertEqual(big_body["code"], "payload_too_large")

        # Disallowed meta key rejected with 400
        status_pii, pii_body = self._req(
            port,
            "POST",
            "/api/telemetry/event",
            origin=origin,
            body={
                "category": "ui",
                "action": "mode_switch",
                "meta": {"prompt": "leak"},
            },
        )
        self.assertEqual(status_pii, 400)
        self.assertEqual(pii_body["code"], "disallowed_telemetry_meta_key")

        # Forged business event via browser UI telemetry endpoint is rejected with HTTP 400
        st_forged, forged_body = self._req(
            port,
            "POST",
            "/api/telemetry/event",
            origin=origin,
            body={"category": "verify", "action": "worker_handback", "outcome": "ok"},
        )
        self.assertEqual(st_forged, 400)
        self.assertEqual(forged_body["code"], "disallowed_ui_telemetry_event")

        # Summary & report endpoints return valid payload; browser_ui events stay out of backend KPIs
        status_sum, sum_body = self._req(port, "GET", "/api/telemetry/summary?window_hours=24", origin=origin)
        self.assertEqual(status_sum, 200)
        self.assertTrue(sum_body["ok"])
        self.assertGreaterEqual(sum_body["summary"]["kpis"]["uiEventCount"], 1)
        self.assertEqual(sum_body["summary"]["kpis"]["totalEvents"], 0)

        status_rep, rep_body = self._req(port, "GET", "/api/telemetry/report?window_hours=24", origin=origin)
        self.assertEqual(status_rep, 200)
        self.assertTrue(rep_body["ok"])
        self.assertIn("Team up 使用断点分析报告", rep_body["markdown"])

        # Ops capabilities advertise Phase 12 wiring accurately
        status_ops, ops_body = self._req(port, "GET", "/api/ops/status", origin=origin)
        self.assertEqual(status_ops, 200)
        caps = ops_body["statusCard"]["capabilities"]
        self.assertTrue(caps["usageTelemetry"]["wired"])
        self.assertTrue(caps["declarativeVerifyHooks"]["wiredToProduction"])
        self.assertTrue(caps["declarativeVerifyHooks"]["isolatedFromCoordinator"])

        # Direct committed draft propose emits 1 propose + 1 deduplicated committed even across status polls
        req_id = "start-" + ("a" * 32)
        st_prop, _ = self._req(
            port,
            "POST",
            "/api/drafts/propose",
            origin=origin,
            body={"request_id": req_id, "title": "Direct Commit", "scope": "scope", "plan": {"dsh": "a"}},
        )
        self.assertEqual(st_prop, 200)
        for _ in range(3):
            st_poll, _ = self._req(port, "GET", f"/api/drafts/status?request_id={req_id}", origin=origin)
            self.assertEqual(st_poll, 200)
        st_sum2, sum2_body = self._req(port, "GET", "/api/telemetry/summary?window_hours=24", origin=origin)
        self.assertEqual(st_sum2, 200)
        self.assertEqual(sum2_body["summary"]["kpis"]["draftProposeCount"], 1)
        self.assertEqual(sum2_body["summary"]["kpis"]["approvalCommittedCount"], 1)

    def test_group6_conversion_denominator_canonical_task_alignment_and_legacy_unknown_migration(self) -> None:
        from trisession.snapshot import _public_ref

        # 1. Two discussions where ONLY disc-1 dispatches two drafts MUST report 50% (1/2), NEVER 100%!
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        usage_telemetry.ensure_schema(conn)
        for did in ("disc-1", "disc-2"):
            usage_telemetry.record_event(
                conn, category="lead", action="discuss", task_id="TASK-SHARED", entity_id=did, role="codex", outcome="ok",
            )
        for rid in ("req-1a", "req-1b"):
            usage_telemetry.record_event(
                conn, category="draft", action="propose", task_id="TASK-SHARED", entity_id=rid, role="codex", outcome="ok",
                meta={"discussionId": "disc-1"},
            )
        # Unlinked draft sharing TASK-SHARED with 2 discussions MUST NOT attribute disc-2
        usage_telemetry.record_event(
            conn, category="draft", action="propose", task_id="TASK-SHARED", entity_id="req-unlinked", role="codex", outcome="ok",
        )
        # Approve & complete ONLY disc-1 with 2 worker branches returned
        usage_telemetry.record_event(
            conn, category="draft", action="committed", task_id="TASK-SHARED", entity_id="TASK-SHARED", role="codex", outcome="ok",
            meta={"discussionId": "disc-1"},
        )
        for wr in ("dsh", "kimicode"):
            usage_telemetry.record_event(
                conn, category="ops", action="worker_handback", task_id="TASK-SHARED", entity_id=f"TASK-SHARED:{wr}", role=wr, outcome="ok",
                meta={"discussionId": "disc-1"},
            )
        full_sum = usage_telemetry.analyze_breakpoints(conn, window_hours=24)
        s = full_sum["kpis"]
        self.assertEqual(s["discussCount"], 2)
        self.assertEqual(s["draftProposeCount"], 3)
        self.assertEqual(s["convertedDiscussCount"], 1)
        self.assertAlmostEqual(s["dispatchConversionRate"], 0.5, places=4)
        self.assertEqual(s["handbackBranchCount"], 2)
        funnel_by_key = {row["key"]: row for row in full_sum["funnel"]}
        # Same scenario: main KPI is 50%, funnel MUST report 50% (NOT 100%) alongside raw counts!
        self.assertEqual(funnel_by_key["draft_proposed"]["count"], 1)
        self.assertEqual(funnel_by_key["draft_proposed"]["rawCount"], 3)
        self.assertEqual(funnel_by_key["draft_proposed"]["pct"], 50)
        self.assertEqual(funnel_by_key["approval_committed"]["count"], 1)
        self.assertEqual(funnel_by_key["approval_committed"]["rawCount"], 1)
        self.assertEqual(funnel_by_key["approval_committed"]["pct"], 50)
        self.assertEqual(funnel_by_key["handback_returned"]["count"], 1)
        self.assertEqual(funnel_by_key["handback_returned"]["rawCount"], 2)
        self.assertEqual(funnel_by_key["handback_returned"]["pct"], 50)
        md_report = usage_telemetry.render_breakpoint_report_md(full_sum)
        self.assertIn("（1/2 独立会话）", md_report)
        self.assertIn("| 50% | 3 请求 |", md_report)
        self.assertIn("| 50% | 2 分支 |", md_report)

        # 2. Upgrading a legacy telemetry_events table without `source` labels old rows `legacy_unknown`,
        # AND kimi_board verify state recovery ignores legacy_unknown so the FIRST real protected snapshot
        # with hooks="passed" IS recorded!
        legacy_conn = sqlite3.connect(":memory:")
        self.addCleanup(legacy_conn.close)
        legacy_conn.execute(
            """
            CREATE TABLE telemetry_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                category TEXT NOT NULL,
                action TEXT NOT NULL,
                role TEXT NOT NULL,
                mode TEXT NOT NULL,
                outcome TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                duration_ms INTEGER NOT NULL,
                meta_json TEXT NOT NULL
            )
            """
        )
        now_ms = int(time.time() * 1000)
        legacy_conn.execute(
            "INSERT INTO telemetry_events VALUES (NULL,?,'s1','proj-default','TASK-OLD','verify','worker_handback','dsh','auto','blocked','verify_hook_failed',0,'{}')",
            (now_ms,),
        )
        usage_telemetry.ensure_schema(legacy_conn)
        src_val = legacy_conn.execute("SELECT source FROM telemetry_events").fetchone()[0]
        self.assertEqual(src_val, "legacy_unknown")
        leg_sum = usage_telemetry.analyze_breakpoints(legacy_conn, window_hours=24, now_ms=now_ms)["kpis"]
        self.assertEqual(leg_sum["legacyUnknownEventCount"], 1)
        self.assertEqual(leg_sum["totalEvents"], 0)
        self.assertIsNone(leg_sum["verifyPassRate"])

        # Real file-backed legacy DB with verify/worker_handback ok row -> migrated to legacy_unknown ->
        # first protected snapshot with hooks="passed" MUST yield verifyTotalCount==1, verifyPassedCount==1
        window = load_window()
        with tempfile.TemporaryDirectory() as leg_dir:
            leg_db = Path(leg_dir) / "legacy-wb.sqlite3"
            lc = sqlite3.connect(str(leg_db))
            lc.execute(
                """
                CREATE TABLE telemetry_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    session_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL,
                    role TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    meta_json TEXT NOT NULL
                )
                """
            )
            lc.execute(
                "INSERT INTO telemetry_events VALUES (NULL,?,'s1','proj-default','TASK-LEG1','verify','worker_handback','dsh','auto','ok','',0,'{}')",
                (now_ms - 5000,),
            )
            lc.commit()
            lc.close()

            leg_snap = {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": "TASK-LEG1", "title": "Legacy Verify Test"},
                "agents": [{"id": "dsh", "assignment": {"currentAttemptId": "a1"}, "activity": {"state": "handed-back"}}],
                "stardust": {"sessions": {"dsh": {"hooks": "passed"}}},
            }
            leg_state = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: leg_snap)
            leg_stop = threading.Event()
            self.addCleanup(leg_stop.set)
            leg_handler = window.make_handler(
                leg_state, False, shared=True,
                draft_call=Mock(return_value={"ok": True, "requestId": "start-" + ("c" * 32), "state": "pending"}),
                workbench_db_path=leg_db, stop_event=leg_stop,
            )
            leg_srv = window.ThreadingHTTPServer(("127.0.0.1", 0), leg_handler)
            leg_th = threading.Thread(target=leg_srv.serve_forever, daemon=True)
            leg_th.start()
            self.addCleanup(leg_th.join, 3)
            self.addCleanup(leg_srv.server_close)
            self.addCleanup(leg_srv.shutdown)
            leg_orig = f"http://127.0.0.1:{leg_srv.server_port}"
            self.assertEqual(self._req(leg_srv.server_port, "GET", "/api/events", origin=leg_orig)[0], 200)
            st_l, body_l = self._req(leg_srv.server_port, "GET", "/api/telemetry/summary?window_hours=24", origin=leg_orig)
            self.assertEqual(st_l, 200)
            k_l = body_l["summary"]["kpis"]
            self.assertEqual(k_l["legacyUnknownEventCount"], 1)
            self.assertEqual(k_l["verifyTotalCount"], 1)
            self.assertEqual(k_l["verifyPassedCount"], 1)
            self.assertAlmostEqual(k_l["verifyPassRate"], 1.0, places=4)

        # 3. HTTP: committed internal T-... task ID + snapshot TASK-... public ref align cleanly to approvalCommittedCount == 1
        internal_tid = "T-20261201-123456-abcdef"
        pub_tid = _public_ref("TASK", internal_tid)
        snap = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {"id": pub_tid, "title": "Aligned Task"},
            "agents": [{"id": "codex", "activity": {"state": "executing"}}],
        }
        window = load_window()
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "align.sqlite3"
            state = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: snap)
            stop_ev = threading.Event()
            self.addCleanup(stop_ev.set)
            req_id = "start-" + ("b" * 32)
            handler = window.make_handler(
                state, False, shared=True,
                draft_call=Mock(return_value={"ok": True, "requestId": req_id, "state": "committed", "taskId": internal_tid}),
                workbench_db_path=db_path, stop_event=stop_ev,
            )
            srv = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            self.addCleanup(th.join, 3)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            orig = f"http://127.0.0.1:{srv.server_port}"
            self.assertEqual(
                self._req(srv.server_port, "POST", "/api/drafts/propose", origin=orig,
                          body={"request_id": req_id, "title": "Aligned", "scope": "scope", "plan": {"dsh": "a"}})[0],
                200,
            )
            self.assertEqual(self._req(srv.server_port, "GET", f"/api/drafts/status?request_id={req_id}", origin=orig)[0], 200)
            self.assertEqual(self._req(srv.server_port, "GET", "/api/events", origin=orig)[0], 200)
            st_s, s_body = self._req(srv.server_port, "GET", "/api/telemetry/summary?window_hours=24", origin=orig)
            self.assertEqual(st_s, 200)
            self.assertEqual(s_body["summary"]["kpis"]["approvalCommittedCount"], 1)

        # 4. Pending propose -> snapshot projects committed first -> status commits internal T-... -> backfill links discussionId cleanly
        with tempfile.TemporaryDirectory() as bf_dir:
            bf_db = Path(bf_dir) / "backfill.sqlite3"
            bf_tid = "T-20261201-235959-112233"
            bf_pub = _public_ref("TASK", bf_tid)
            bf_req = "start-" + ("d" * 32)
            snap_box = {"snap": {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": "no-task", "title": ""},
                "agents": [],
            }}
            bf_state = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: snap_box["snap"])
            bf_stop = threading.Event()
            self.addCleanup(bf_stop.set)
            call_box = {"state": "pending"}

            def _bf_draft_call(op, **_kw):
                if op in ("propose_task", "propose_task_draft"):
                    return {"ok": True, "requestId": bf_req, "state": "pending"}
                return {"ok": True, "requestId": bf_req, "state": "committed", "taskId": bf_tid} if call_box["state"] == "committed" else {"ok": True, "requestId": bf_req, "state": "pending"}

            bf_handler = window.make_handler(
                bf_state, False, shared=True,
                draft_call=_bf_draft_call, workbench_db_path=bf_db, stop_event=bf_stop,
            )
            bf_srv = window.ThreadingHTTPServer(("127.0.0.1", 0), bf_handler)
            bf_th = threading.Thread(target=bf_srv.serve_forever, daemon=True)
            bf_th.start()
            self.addCleanup(bf_th.join, 3)
            self.addCleanup(bf_srv.server_close)
            self.addCleanup(bf_srv.shutdown)
            bf_orig = f"http://127.0.0.1:{bf_srv.server_port}"

            # Step A: Discuss creates disc-bf1
            self.assertEqual(
                self._req(bf_srv.server_port, "POST", "/api/lead/discuss", origin=bf_orig,
                          body={"messages": [{"role": "user", "content": "方案讨论"}], "discussion_id": "disc-bf1"})[0],
                200,
            )
            # Step B: Draft propose returns pending with no taskId yet
            conn_p = HTTPConnection("127.0.0.1", bf_srv.server_port, timeout=5)
            conn_p.request(
                "POST", "/api/drafts/propose",
                body=json.dumps({"request_id": bf_req, "title": "Backfill", "scope": "scope", "plan": {"dsh": "a"}}),
                headers={"Origin": bf_orig, "Content-Type": "application/json", "X-TeamUp-Discussion-Id": "disc-bf1"},
            )
            resp_p = conn_p.getresponse()
            resp_p.read()
            conn_p.close()
            self.assertEqual(resp_p.status, 202)
            # Step C: High IL approves; snapshot polls committed task BEFORE /api/drafts/status
            snap_box["snap"] = {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": bf_pub, "title": "Backfill"},
                "agents": [{"id": "dsh", "activity": {"state": "executing"}}],
            }
            self.assertEqual(self._req(bf_srv.server_port, "GET", "/api/events", origin=bf_orig)[0], 200)
            # Step D: /api/drafts/status sees committed internal taskId and backfills discussionId link
            call_box["state"] = "committed"
            self.assertEqual(self._req(bf_srv.server_port, "GET", f"/api/drafts/status?request_id={bf_req}", origin=bf_orig)[0], 200)
            st_bf, body_bf = self._req(bf_srv.server_port, "GET", "/api/telemetry/summary?window_hours=24", origin=bf_orig)
            self.assertEqual(st_bf, 200)
            k_bf = body_bf["summary"]["kpis"]
            f_bf = {row["key"]: row for row in body_bf["summary"]["funnel"]}
            self.assertEqual(k_bf["approvalCommittedCount"], 1)
            self.assertEqual(f_bf["draft_proposed"]["count"], 1)
            self.assertEqual(f_bf["approval_committed"]["count"], 1)
            self.assertEqual(f_bf["approval_committed"]["pct"], 100)

    def test_post_completion_discussion_excluded_and_closed_page_attribution_across_restart(self) -> None:
        from http.client import HTTPConnection
        from trisession.snapshot import _public_ref

        window = load_window()

        # 1. Direct dispatch completes task -> later opening a discussion on that completed task MUST report 0% conversion/approval/completion
        with tempfile.TemporaryDirectory() as tmp1:
            db1 = Path(tmp1) / "post_done.sqlite3"
            tid1 = "T-20261201-220001-aa11bb"
            pub1 = _public_ref("TASK", tid1)
            req1 = "start-" + ("e" * 32)
            snap1 = {"snap": {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": pub1, "title": "Direct Done Task"},
                "stardust": {"notification": "completed"},
                "agents": [{"id": "dsh", "activity": {"state": "accepted"}}],
            }}
            state1 = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: snap1["snap"])
            stop1 = threading.Event()
            self.addCleanup(stop1.set)

            def _dc1(op, **kw):
                if op in ("propose_task", "propose_task_draft"):
                    return {"ok": True, "requestId": kw["request_id"], "state": "committed", "taskId": tid1}
                return {"ok": True, "requestId": kw.get("request_id", req1), "state": "committed", "taskId": tid1}

            h1 = window.make_handler(
                state1, False, shared=True, draft_call=_dc1, workbench_db_path=db1, stop_event=stop1,
            )
            srv1 = window.ThreadingHTTPServer(("127.0.0.1", 0), h1)
            th1 = threading.Thread(target=srv1.serve_forever, daemon=True)
            th1.start()
            self.addCleanup(th1.join, 3)
            self.addCleanup(srv1.server_close)
            self.addCleanup(srv1.shutdown)
            orig1 = f"http://127.0.0.1:{srv1.server_port}"

            # A preallocated discussion ID must not retroactively gain credit.
            self.assertEqual(
                self._req(srv1.server_port, "POST", "/api/drafts/propose", origin=orig1,
                          body={"request_id": req1, "title": "Direct Done Task", "scope": "s", "plan": {"dsh": "a"}},
                          extra_headers={"X-TeamUp-Discussion-Id": "disc-post-done"})[0],
                200,
            )
            self.assertEqual(self._req(srv1.server_port, "GET", "/api/events", origin=orig1)[0], 200)
            # Now open a discussion AFTER completion on that task
            self.assertEqual(
                self._req(srv1.server_port, "POST", "/api/lead/discuss", origin=orig1,
                          body={"messages": [{"role": "user", "content": "复盘这个已完成任务"}], "task_ref": pub1, "discussion_id": "disc-post-done"})[0],
                200,
            )
            st1, body1 = self._req(srv1.server_port, "GET", "/api/telemetry/summary?window_hours=24", origin=orig1)
            self.assertEqual(st1, 200)
            k1 = body1["summary"]["kpis"]
            f1 = {row["key"]: row for row in body1["summary"]["funnel"]}
            self.assertEqual(k1["discussCount"], 1)
            self.assertEqual(k1["convertedDiscussCount"], 0)
            self.assertAlmostEqual(k1["dispatchConversionRate"], 0.0, places=4)
            self.assertEqual(f1["discuss_started"]["count"], 1)
            self.assertEqual(f1["draft_proposed"]["count"], 0)
            self.assertEqual(f1["draft_proposed"]["pct"], 0)
            self.assertEqual(f1["draft_proposed"]["rawCount"], 1)
            self.assertEqual(f1["approval_committed"]["count"], 0)
            self.assertEqual(f1["approval_committed"]["pct"], 0)
            self.assertEqual(f1["approval_committed"]["rawCount"], 1)
            self.assertEqual(f1["task_completed"]["count"], 0)
            self.assertEqual(f1["task_completed"]["pct"], 0)
            self.assertEqual(f1["task_completed"]["rawCount"], 1)

        # 2. Closed page right after pending propose (NEVER calls /api/drafts/status), High IL commits + completes,
        # and even after simulated server restart on same SQLite DB, /api/telemetry/summary attributes 100%!
        with tempfile.TemporaryDirectory() as tmp2:
            db2 = Path(tmp2) / "closed_page.sqlite3"
            tid2 = "T-20261201-220002-cc33dd"
            req2 = "start-" + ("f" * 32)
            call_state = {"committed": False}

            def _dc2(op, **kw):
                if op in ("propose_task", "propose_task_draft"):
                    raise OSError("coordinator accepted the proposal before the response was lost")
                if call_state["committed"]:
                    return {"ok": True, "requestId": kw.get("request_id", req2), "state": "committed", "taskId": tid2,
                            "taskAccepted": True, "returnedRoles": ["dsh"]}
                return {"ok": True, "requestId": kw.get("request_id", req2), "state": "pending"}

            snap2 = {"snap": {"contractVersion": "2.2.0", "projectId": "proj-default", "task": {"id": "no-task", "title": ""}, "agents": []}}
            st_a = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: snap2["snap"])
            stop_a = threading.Event()
            h_a = window.make_handler(st_a, False, shared=True, draft_call=_dc2, workbench_db_path=db2, stop_event=stop_a)
            srv_a = window.ThreadingHTTPServer(("127.0.0.1", 0), h_a)
            th_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
            th_a.start()
            orig_a = f"http://127.0.0.1:{srv_a.server_port}"
            try:
                self.assertEqual(
                    self._req(srv_a.server_port, "POST", "/api/lead/discuss", origin=orig_a,
                              body={"messages": [{"role": "user", "content": "关页后归因验证"}], "discussion_id": "disc-closed"})[0],
                    200,
                )
                conn_p = HTTPConnection("127.0.0.1", srv_a.server_port, timeout=5)
                conn_p.request(
                    "POST", "/api/drafts/propose",
                    body=json.dumps({"request_id": req2, "title": "Closed Page", "scope": "s", "plan": {"dsh": "a"}}),
                    headers={"Origin": orig_a, "Content-Type": "application/json", "X-TeamUp-Discussion-Id": "disc-closed"},
                )
                resp_p = conn_p.getresponse()
                resp_p.read()
                conn_p.close()
                self.assertEqual(resp_p.status, 503)
            finally:
                stop_a.set()
                srv_a.shutdown()
                srv_a.server_close()
                th_a.join(3)

            # Page is closed; High IL commits & task finishes; new server instance boots cleanly against same DB
            call_state["committed"] = True
            snap2["snap"] = {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": "TASK-11AABBCC", "title": "Next task"},
                "agents": [],
            }
            st_b = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: snap2["snap"])
            stop_b = threading.Event()
            self.addCleanup(stop_b.set)
            h_b = window.make_handler(st_b, False, shared=True, draft_call=_dc2, workbench_db_path=db2, stop_event=stop_b)
            srv_b = window.ThreadingHTTPServer(("127.0.0.1", 0), h_b)
            th_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
            th_b.start()
            self.addCleanup(th_b.join, 3)
            self.addCleanup(srv_b.server_close)
            self.addCleanup(srv_b.shutdown)
            orig_b = f"http://127.0.0.1:{srv_b.server_port}"

            # /api/drafts/status was NEVER called; summary must reconcile & attribute all stages!
            st2, body2 = self._req(srv_b.server_port, "GET", "/api/telemetry/summary?window_hours=24", origin=orig_b)
            self.assertEqual(st2, 200)
            f2 = {row["key"]: row for row in body2["summary"]["funnel"]}
            self.assertEqual(f2["discuss_started"]["count"], 1)
            self.assertEqual(f2["draft_proposed"]["count"], 1)
            self.assertEqual(f2["draft_proposed"]["pct"], 100)
            self.assertEqual(f2["approval_committed"]["count"], 1)
            self.assertEqual(f2["approval_committed"]["pct"], 100)
            self.assertEqual(f2["task_completed"]["count"], 1)
            self.assertEqual(f2["task_completed"]["pct"], 100)


if __name__ == "__main__":
    unittest.main()
