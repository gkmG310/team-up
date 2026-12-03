"""Durable admin enqueue, atomic High-IL commit, and shared_rebind controller boundary tests."""
import json
import unittest
from unittest.mock import Mock, patch

from tests import test_shared_task_start as start_fixture
from trisession.core import DomainError


class RebindAndAdminEnqueueGuardTests(unittest.TestCase):
    def _setup(self):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        svc.deployment = fixture.deployment
        with svc.store.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,verified) "
                "VALUES ('antigravity','1','mcp-claim','','antigravity','ag-desktop','ag-s1','1')"
            )
        fixture.deployment["trusted_issuers"]["shared-setup"]["allowed_roles"].append("antigravity")
        return fixture, svc

    def test_medium_enqueue_controller_switch_idempotency_and_high_commit(self):
        fixture, svc = self._setup()
        call = svc.handle_coordinator_pipe_request

        # High token cannot call Medium-only enqueue
        denied = call(
            {"op": "enqueue_controller_switch", "target_role": "antigravity", "idempotency_key": "idem-ctrl-001"},
            fixture.high,
        )
        self.assertFalse(denied["ok"])

        req1 = call(
            {"op": "enqueue_controller_switch", "target_role": "antigravity", "idempotency_key": "idem-ctrl-001", "project_id": "proj-a"},
            fixture.medium,
        )
        self.assertTrue(req1["ok"], req1)
        self.assertFalse(req1["replayed"])
        self.assertEqual(req1["state"], "pending")

        # Same key + same payload replays identically
        replay = call(
            {"op": "enqueue_controller_switch", "target_role": "antigravity", "idempotency_key": "idem-ctrl-001", "project_id": "proj-a"},
            fixture.medium,
        )
        self.assertTrue(replay["ok"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["requestId"], req1["requestId"])

        # Same key + different payload rejects cleanly for 409 mapping
        conflict = call(
            {"op": "enqueue_controller_switch", "target_role": "antigravity", "idempotency_key": "idem-ctrl-001", "project_id": "proj-b"},
            fixture.medium,
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "idempotency_conflict")

        # Pending card appears in High approval_pending
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            pending = call({"op": "approval_pending"}, fixture.high)
        card = next(c for c in pending["requests"] if c["requestId"] == req1["requestId"])
        self.assertEqual(card["adminRequest"]["kind"], "switch_lead")

        # Control state untouched before physical High approval
        self.assertEqual(svc._read_live_control_state(), ("codex", 1))

        # High physical approve switches controller + writes history atomically
        dec = call(
            {
                "op": "approval_decide",
                "request_id": card["requestId"],
                "displayed_digest": card["displayedDigest"],
                "decision": "approve",
            },
            fixture.high,
        )
        self.assertTrue(dec["ok"], dec)
        self.assertEqual(dec["control_role"], "antigravity")
        self.assertEqual(svc._read_live_control_state(), ("antigravity", 2))
        replay = call(
            {"op": "enqueue_controller_switch", "target_role": "antigravity",
             "idempotency_key": "idem-ctrl-001", "project_id": "proj-a"},
            fixture.medium,
        )
        self.assertTrue(replay["ok"], replay)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["requestId"], req1["requestId"])
        self.assertEqual(replay["state"], "approved")

        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            hist = call({"op": "approval_history", "limit": 20, "outcome": "approved"}, fixture.high)
        self.assertTrue(hist["ok"])
        matched = [it for it in hist["items"] if it["request_id"] == req1["requestId"]]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["outcome"], "used")

    def test_expired_admin_request_is_replayable_and_visible_only_to_high(self):
        fixture, svc = self._setup()
        call = svc.handle_coordinator_pipe_request
        message = {"op": "enqueue_policy_request", "policy": "strict", "idempotency_key": "idem-expired"}
        first = call(message, fixture.medium)
        self.assertTrue(first["ok"], first)
        with svc.store.connect() as conn:
            conn.execute("UPDATE pending_admin_requests SET expires_at=1 WHERE request_id=?", (first["requestId"],))
        replay = call(message, fixture.medium)
        self.assertEqual((replay["requestId"], replay["state"]), (first["requestId"], "expired"))
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            high = call({"op": "approval_history", "outcome": "expired"}, fixture.high)
            medium = call({"op": "approval_history_summary", "outcome": "expired"}, fixture.medium)
        self.assertEqual([it["request_id"] for it in high["items"]], [first["requestId"]])
        self.assertEqual(medium["items"], [])

    def test_stale_controller_generation_blocks_queued_switch(self):
        fixture, svc = self._setup()
        call = svc.handle_coordinator_pipe_request
        req = call(
            {"op": "enqueue_controller_switch", "target_role": "antigravity", "idempotency_key": "idem-stale-001"},
            fixture.medium,
        )
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            pending = call({"op": "approval_pending"}, fixture.high)
        card = next(c for c in pending["requests"] if c["requestId"] == req["requestId"])

        # Advance control_state generation independently before user clicks approve
        res = call(
            {"op": "approval_switch_controller", "expected_role": "codex", "expected_generation": 1, "new_role": "antigravity"},
            fixture.high,
        )
        self.assertTrue(res["ok"])

        dec = call(
            {
                "op": "approval_decide",
                "request_id": card["requestId"],
                "displayed_digest": card["displayedDigest"],
                "decision": "approve",
            },
            fixture.high,
        )
        self.assertFalse(dec["ok"])
        self.assertEqual(dec["code"], "stale")

    def test_policy_enqueue_and_shared_rebind_codex_guard_preserved(self):
        fixture, svc = self._setup()
        call = svc.handle_coordinator_pipe_request

        pol = call(
            {"op": "enqueue_policy_request", "policy": "strict", "idempotency_key": "idem-pol-001"},
            fixture.medium,
        )
        self.assertTrue(pol["ok"])
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            card = next(c for c in call({"op": "approval_pending"}, fixture.high)["requests"] if c["requestId"] == pol["requestId"])
        dec = call(
            {"op": "approval_decide", "request_id": card["requestId"], "displayed_digest": card["displayedDigest"], "decision": "approve"},
            fixture.high,
        )
        self.assertEqual(dec["approvalPolicy"], "strict")
        self.assertEqual(fixture.decide(card, "status")["state"], "committed")
        self.assertEqual(fixture.decide(card, "status", displayed_digest="0" * 64)["code"],
                         "admin_request_changed")


        # §6.4 contract verification: shared_rebind.py keeps codex controller requirement intact
        from pathlib import Path
        rebind_src = (Path(__file__).resolve().parents[1] / "src" / "trisession" / "shared_rebind.py").read_text(encoding="utf-8")
        self.assertIn('controller != "codex"', rebind_src)
