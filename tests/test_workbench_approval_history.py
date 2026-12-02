"""HTTP tests for /api/approvals/history and durable admin enqueue workbench routes."""
from __future__ import annotations

import json
import unittest
from unittest.mock import Mock

from tests.test_teamup20_workbench_api import TeamUp20WorkbenchApiTests


class WorkbenchApprovalHistoryTests(TeamUp20WorkbenchApiTests):
    def test_approvals_history_no_store_limit_clamp_and_public_isolation(self):
        call = Mock(
            return_value={
                "ok": True,
                "items": [
                    {"kind": "task", "id": "start-1", "title": "启动任务", "outcome": "used", "outcome_label": "已批准 · 已使用"}
                ],
                "total": 1,
                "truncated": False,
            }
        )
        server, origin, _, _ = self._start_server(draft_call=call)
        port = server.server_port

        status, raw, headers = self._req(
            port,
            "GET",
            "/api/approvals/history?limit=999&outcome=approved&project_id=proj-a",
            headers={"Host": f"127.0.0.1:{port}", "Origin": origin, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        call.assert_called_once_with(
            "approval_history_summary", limit=50, outcome="approved", project_id="proj-a"
        )
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(body["items"]), 1)

        # Public R8 snapshot.js remains isolated with zero approval history fields
        st_snap, snap_raw, _ = self._req(port, "GET", "/snapshot.js", headers={"Host": f"127.0.0.1:{port}"})
        self.assertEqual(st_snap, 200)
        self.assertNotIn("approval_decision_history", snap_raw.decode("utf-8"))

    def test_controller_and_rebind_request_enqueue_idempotency_and_409(self):
        calls = []

        def fake_call(op, **kwargs):
            calls.append((op, kwargs))
            key = kwargs.get("idempotency_key")
            if op == "enqueue_controller_switch" and key == "idem-conflict":
                return {"ok": False, "code": "idempotency_conflict"}
            if op == "enqueue_controller_switch":
                return {"ok": True, "requestId": "adminreq-" + "a" * 32, "state": "pending", "replayed": False}
            if op == "enqueue_rebind_request":
                return {"ok": True, "requestId": "adminreq-" + "b" * 32, "state": "pending", "replayed": False}
            if op == "enqueue_policy_request":
                return {"ok": True, "requestId": "adminreq-" + "c" * 32, "state": "pending", "replayed": False}
            return {"ok": False, "code": "unknown_op"}

        server, origin, _, _ = self._start_server(draft_call=fake_call)
        port = server.server_port
        headers = {**self._post_headers(origin), "Idempotency-Key": "idem-ok-1"}

        st1, raw1, _ = self._req(
            port,
            "POST",
            "/api/lead/controller/request",
            body={"target_role": "antigravity", "project_id": "proj-default"},
            headers=headers,
        )
        self.assertEqual(st1, 202)
        self.assertTrue(json.loads(raw1)["requiresHighIl"])

        st_conf, raw_conf, _ = self._req(
            port,
            "POST",
            "/api/lead/controller/request",
            body={"target_role": "antigravity"},
            headers={**self._post_headers(origin), "Idempotency-Key": "idem-conflict"},
        )
        self.assertEqual(st_conf, 409)
        self.assertEqual(json.loads(raw_conf)["code"], "idempotency_conflict")

        st2, raw2, _ = self._req(
            port,
            "POST",
            "/api/sessions/rebind/request",
            body={"role": "dsh", "target_id": "dsh-session-2"},
            headers=headers,
        )
        self.assertEqual(st2, 202)
        self.assertEqual(json.loads(raw2)["requestId"], "adminreq-" + "b" * 32)

        st3, raw3, _ = self._req(
            port,
            "POST",
            "/api/policy/request",
            body={"target_policy": "strict", "reason": "upgrade"},
            headers=headers,
        )
        self.assertEqual(st3, 202)
        self.assertEqual(json.loads(raw3)["source"], "coordinator_durable_queue")
