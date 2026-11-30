import sys
import time
import unittest
from unittest.mock import patch

from trisession.review_runner import ReviewIsolationError, run_review


class ReviewRunnerTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "projectId": "proj-alpha",
            "task": {"id": "TASK-ABCDEF01", "goal": "private goal should not leak"},
            "approvalPolicy": "auto",
            "agents": [
                {
                    "id": "codex",
                    "activity": {"state": "executing"},
                },
                {
                    "id": "opencode",
                    "activity": {"state": "handed-back"},
                    "assignment": {"currentAttemptId": "ATT-01234567"},
                    "receipts": [
                        {
                            "kind": "returned",
                            "attemptId": "ATT-01234567",
                            "publicRef": "RCP-01234567",
                            "artifacts": [{"publicRef": "ART-01234567"}],
                        }
                    ],
                },
                {
                    "id": "antigravity",
                    "activity": {"state": "handed-back"},
                    "assignment": {"currentAttemptId": "ATT-89ABCDEF"},
                    "receipts": [
                        {
                            "kind": "returned",
                            "attemptId": "ATT-89ABCDEF",
                            "publicRef": "RCP-89ABCDEF",
                            "artifacts": [{"publicRef": "ART-89ABCDEF"}],
                        }
                    ],
                },
            ],
        }

    def test_committee_tool_isolation_and_zero_peer_leakage(self):
        seen_packets = []

        def spy_runner(packet):
            self.assertIs(packet["readOnly"], True)
            self.assertEqual(packet["tools"], [])
            self.assertNotIn("private", str(packet))
            seen_packets.append(
                {
                    "role": packet["role"],
                    "lens": packet["lens"],
                    "branches": repr(packet["branches"]),
                    "keys": set(packet.keys()),
                }
            )
            # Mutate packet in place to verify peer isolation.
            packet["branches"].append({"role": "peer-leak"})
            packet["tools"].append("forbidden_write_tool")
            return {
                "verdict": "pass",
                "findings": [{"severity": "info", "summary": f"secret-peer-note-{packet['role']}"}],
                "summary": f"peer-summary-{packet['role']}",
            }

        reviewers = {
            "dsh": ["trisession_list_tasks", "trisession_claim_task", "approve"],
            "opencode": ["trisession_submit_result", "edit_source"],
            "antigravity": ["trisession_get_intent_result", "trisession_send_message"],
        }
        result = run_review(self.snapshot, mode="committee", reviewers=reviewers, runner=spy_runner)
        self.assertEqual(result["verdict"], "pass")
        self.assertFalse(result["blocksRelease"])
        self.assertIs(result["readOnly"], True)
        self.assertEqual([p["lens"] for p in seen_packets], ["correctness", "authority", "recovery"])
        for idx, pkt in enumerate(seen_packets):
            self.assertEqual(pkt["keys"], {"kind", "taskRef", "role", "readOnly", "tools", "lens", "question", "branches"})
            self.assertNotIn("peer-leak", pkt["branches"])
            if idx > 0:
                self.assertNotIn("secret-peer-note", pkt["branches"])

    def test_isolation_invariant_rejects_leaked_tools_before_running(self):
        called = False

        def never_called(_packet):
            nonlocal called
            called = True
            return {"verdict": "pass"}

        leaked = {
            "kind": "advisor",
            "taskRef": "TASK-ABCDEF01",
            "role": "codex",
            "readOnly": True,
            "tools": ["trisession_list_tasks"],
            "lens": "second-opinion",
            "question": "q",
            "branches": [],
        }
        with patch("trisession.review_runner.advisor", return_value=leaked):
            with self.assertRaises(ReviewIsolationError):
                run_review(self.snapshot, mode="advisor", reviewers="codex", runner=never_called)
        self.assertFalse(called)

    def test_broken_timeout_and_malformed_reviewers_fail_safe_as_concern(self):
        def flaky_runner(packet):
            lens = packet["lens"]
            if lens == "correctness":
                raise RuntimeError("boom\x00internal")
            if lens == "authority":
                time.sleep(0.35)
                return {"verdict": "pass"}
            return "not-a-dict"

        started = time.monotonic()
        result = run_review(
            self.snapshot,
            mode="committee",
            reviewers=("codex", "opencode", "antigravity"),
            runner=flaky_runner,
            timeout_sec=0.05,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        self.assertEqual(result["verdict"], "concern")
        self.assertFalse(result["blocksRelease"])
        self.assertEqual([r["status"] for r in result["reviewers"]], ["error", "timed_out", "invalid"])
        self.assertEqual(len(result["findings"]), 3)
        for finding in result["findings"]:
            self.assertEqual(finding["severity"], "concern")
            self.assertNotIn("\x00", finding["summary"])

    def test_blocker_verdict_blocks_release_and_normalizes_findings(self):
        def blocking_runner(packet):
            if packet["lens"] == "authority":
                return {
                    "verdict": "blocker",
                    "findings": [{"severity": "blocker", "message": "Write scope\x07 violation"}],
                }
            return {"verdict": "pass", "findings": []}

        result = run_review(self.snapshot, mode="committee", reviewers=("dsh", "opencode"), runner=blocking_runner)
        self.assertEqual(result["verdict"], "blocker")
        self.assertTrue(result["blocksRelease"])
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(
            result["findings"][0],
            {
                "severity": "blocker",
                "lens": "authority",
                "role": "opencode",
                "summary": "Write scope violation",
            },
        )

    def test_advisor_mode_and_default_runner(self):
        blocked_snap = {
            "projectId": "proj-alpha",
            "task": {"id": "TASK-ABCDEF01"},
            "agents": [{"id": "dsh", "activity": {"state": "blocked"}}],
        }
        events = []
        res = run_review(blocked_snap, mode="advisor", reviewers="antigravity", emit_event=events.append)
        self.assertEqual(res["mode"], "advisor")
        self.assertEqual(res["verdict"], "concern")
        self.assertTrue(res["advisoryOnly"])
        self.assertFalse(res["independentReview"])
        self.assertEqual(res["reviewSource"], "snapshot_state_rules")
        self.assertIn("非独立审查", res["reviewers"][0]["summary"])
        self.assertEqual(len(res["reviewers"]), 1)
        self.assertEqual(res["reviewers"][0]["role"], "antigravity")
        # Default rule-only mode must NOT fabricate member worker_progress events
        self.assertEqual([e["kind"] for e in events], ["lead_summary"])
        self.assertTrue(events[0]["meta"]["advisoryOnly"])
        self.assertFalse(events[0]["meta"]["independentReview"])

    def test_emit_event_publishes_be02_schema_without_importing_chat_events(self):
        events = []

        def collect(ev):
            events.append(ev)

        res = run_review(
            self.snapshot,
            mode="committee",
            reviewers=("codex", "opencode"),
            runner=lambda p: {"verdict": "pass", "summary": f"ok {p['lens']}"},
            emit_event=collect,
        )
        self.assertEqual(res["verdict"], "pass")
        import ast
        from pathlib import Path
        import trisession.review_runner as rr_mod
        tree = ast.parse(Path(rr_mod.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any("chat_events" in alias.name for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("chat_events", str(node.module or ""))
                self.assertFalse(any("chat_events" in alias.name for alias in node.names))
        self.assertEqual([e["kind"] for e in events], ["worker_progress", "worker_progress", "lead_summary"])
        for ev in events:
            self.assertTrue({"id", "ts", "projectId", "taskId", "senderRole", "kind", "text", "meta"} <= ev.keys())
            self.assertEqual(ev["projectId"], "proj-alpha")
            self.assertEqual(ev["taskId"], "TASK-ABCDEF01")
        self.assertEqual(events[-1]["senderRole"], "codex")
        self.assertEqual(events[-1]["meta"]["verdict"], "pass")
        self.assertFalse(events[-1]["meta"]["blocksRelease"])

        # Event sink errors must not break review execution.
        res_err = run_review(
            self.snapshot,
            mode="advisor",
            reviewers="codex",
            runner=lambda _p: {"verdict": "blocker", "summary": "hard stop"},
            emit_event=lambda _ev: (_ for _ in ()).throw(RuntimeError("bus down")),
        )
        self.assertEqual(res_err["verdict"], "blocker")
        self.assertTrue(res_err["blocksRelease"])

    def test_critical_high_fatal_severe_error_severities_map_to_blocker(self):
        for sev in ("critical", "high", "fatal", "severe", "error", "CRITICAL", "High"):
            with self.subTest(severity=sev):
                res = run_review(
                    self.snapshot,
                    mode="advisor",
                    reviewers="codex",
                    runner=lambda _p, s=sev: {
                        "verdict": "concern",
                        "findings": [{"severity": s, "summary": f"severity {s}"}],
                    },
                )
                self.assertEqual(res["verdict"], "blocker")
                self.assertTrue(res["blocksRelease"])
                self.assertEqual(res["findings"][0]["severity"], "blocker")

    def test_timed_out_worker_runs_as_daemon_thread(self):
        import threading

        seen_daemon = []

        def slow_runner(_packet):
            seen_daemon.append(threading.current_thread().daemon)
            time.sleep(0.3)
            return {"verdict": "pass"}

        res = run_review(
            self.snapshot,
            mode="advisor",
            reviewers="codex",
            runner=slow_runner,
            timeout_sec=0.05,
        )
        self.assertEqual(res["reviewers"][0]["status"], "timed_out")
        self.assertEqual(seen_daemon, [True])


if __name__ == "__main__":
    unittest.main()
