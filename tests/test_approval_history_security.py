"""Dual-tier isolation, redaction, and HTTP origin security tests for approval history."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from tests import test_shared_task_start as start_fixture
from tests.test_teamup20_workbench_api import TeamUp20WorkbenchApiTests


class ApprovalHistorySecurityTests(TeamUp20WorkbenchApiTests):
    def test_pipe_dual_tier_caller_isolation_and_project_scoping(self):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        call = svc.handle_coordinator_pipe_request

        # Drafts in two projects (proj-a with secret token in scope, proj-b)
        fixture.draft.update(
            request_id="start-" + "a" * 32,
            title="Proj A Task",
            scope="Call with Bearer sk-secret-token-value-12345678",
        )
        repo_a, _ = fixture.bind_project("proj-a")
        self.assertTrue(fixture.propose()["ok"])
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            c_a = fixture.card(fixture.draft["request_id"])
        self.assertEqual(fixture.decide(c_a, "reject")["state"], "rejected")

        fixture.draft.update(
            request_id="start-" + "b" * 32,
            title="Proj B Task",
            scope="Secret proj B scope",
        )
        repo_b = Path(repo_a).with_name("business-b")
        subprocess.run(["git", "clone", "--no-local", repo_a, str(repo_b)], check=True, capture_output=True)
        fixture.bind_project("proj-b", repo_b)
        self.assertTrue(fixture.propose()["ok"])
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            c_b = fixture.card(fixture.draft["request_id"])
        self.assertEqual(fixture.decide(c_b, "reject")["state"], "rejected")

        # Enqueue & reject an admin request in proj-b
        adm = call(
            {"op": "enqueue_policy_request", "policy": "strict", "idempotency_key": "sec-pol-b", "project_id": "proj-b"},
            fixture.medium,
        )
        self.assertTrue(adm["ok"])
        self.assertEqual(fixture.decide(fixture.card(adm["requestId"]))["state"], "committed")
        project_b = call({"op": "approval_history_summary", "project_id": "proj-b"}, fixture.medium)
        self.assertTrue(project_b["ok"])
        self.assertNotIn(adm["requestId"], {item["request_id"] for item in project_b["items"]})


        # Medium caller CANNOT call High-only approval_history (even under same_desktop_high!)
        med_denied = call({"op": "approval_history", "limit": 20}, fixture.medium)
        self.assertFalse(med_denied["ok"])

        # High caller CANNOT call Medium-only approval_history_summary
        high_denied = call({"op": "approval_history_summary", "limit": 20, "project_id": "proj-a"}, fixture.high)
        self.assertFalse(high_denied["ok"])

        # Wrong desktop session / UIAccess / foreign SID rejected
        for bad_tok in (
            replace(fixture.medium, session_id=99),
            replace(fixture.medium, user_sid="S-1-5-18"),
            replace(fixture.medium, ui_access=True),
        ):
            self.assertFalse(call({"op": "approval_history_summary", "limit": 10, "project_id": "proj-a"}, bad_tok)["ok"])

        # Medium scoped summary for proj-a ONLY sees proj-a and secret token is redacted
        res_a = call({"op": "approval_history_summary", "limit": 999, "project_id": "proj-a"}, fixture.medium)
        self.assertTrue(res_a["ok"], res_a)
        self.assertEqual([i["request_id"] for i in res_a["items"]], ["start-" + "a" * 32])
        self.assertNotIn("sk-secret-token-value-12345678", str(res_a))
        self.assertIsNone(res_a["items"][0]["desktop_session"])

        # Passing unrecognized client fields like project_root is rejected
        bad_param = call({"op": "approval_history_summary", "project_id": "proj-a", "project_root": "C:\\"}, fixture.medium)
        self.assertFalse(bad_param["ok"])

        # High caller sees both projects
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            res_high = call({"op": "approval_history", "limit": 50}, fixture.high)
        self.assertTrue(res_high["ok"])
        self.assertEqual({i["request_id"] for i in res_high["items"]}, {"start-" + "a" * 32, "start-" + "b" * 32, adm["requestId"]})

    def test_http_rejects_cross_origin_and_bad_query(self):
        call = Mock(return_value={"ok": True, "items": [], "total": 0, "truncated": False})
        server, origin, _, _ = self._start_server(draft_call=call)
        port = server.server_port

        for bad_headers in (
            {"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            {"Host": f"127.0.0.1:{port}", "Origin": "http://localhost:" + str(port), "Sec-Fetch-Site": "same-site"},
            {"Host": f"127.0.0.1:{port}"},
        ):
            st, _, _ = self._req(port, "GET", "/api/approvals/history?limit=10", headers=bad_headers)
            self.assertEqual(st, 403)
        call.assert_not_called()
