import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from trisession.im_notify import approval_waiting, deliver_notification, notification_cards


class NotificationTests(unittest.TestCase):
    def test_pending_readback_ignores_stale_and_other_desktop_without_mutating(self):
        with sqlite3.connect(":memory:") as conn:
            self.addCleanup(conn.close)
            conn.execute("CREATE TABLE shared_task_drafts (desktop_session, state, expires_at)")
            now = time.time()
            conn.executemany("INSERT INTO shared_task_drafts VALUES (?,?,?)",
                             [(4, "pending", now + 60), (3, "pending", now - 10),
                              (3, "approved", now + 60)])
            conn.commit()
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            before = conn.total_changes
            self.assertFalse(approval_waiting(conn, 3, None))
            self.assertTrue(approval_waiting(conn, 4, None))
            self.assertFalse(approval_waiting(conn, True, None))

            server = SimpleNamespace(endpoint={"hostType": "dsh"},
                                     _caller_token=SimpleNamespace(session_id=3))
            intent = SimpleNamespace(state="pending", deadline=now + 60, server=server,
                                     last_seen=now - 3600)
            queue = SimpleNamespace(intents={"scoped": intent}, prune=Mock())
            self.assertFalse(approval_waiting(conn, 3, queue))
            intent.last_seen = now
            self.assertTrue(approval_waiting(conn, 3, queue))
            self.assertEqual(intent.state, "pending")
            self.assertEqual(conn.total_changes, before)
            queue.prune.assert_not_called()

    def test_cards_take_only_public_state_and_do_not_carry_approval_actions(self):
        snapshot = {
            "task": {"id": "TASK-ABCD0123", "title": "private project",
                     "historyVerification": {"historicalAccepted": True}},
            "agents": [{"activity": {"state": "needs-verification", "detail": "private source"}}],
            "userActions": [{"type": "approval", "grant": "private credential"}],
            "messages": [{"body": "private message"}],
        }
        blocked, = notification_cards(snapshot)
        self.assertEqual(blocked["kind"], "blocked")
        self.assertEqual(set(blocked), {"kind", "taskRef", "title", "body"})
        self.assertNotIn("private", str(blocked))
        pending, = notification_cards(snapshot, awaiting_approval=True)
        self.assertEqual((pending["kind"], pending["taskRef"]),
                         ("pending_approval", ""))
        snapshot["agents"].clear()
        completed, = notification_cards(snapshot)
        self.assertEqual(completed["kind"], "completed")
        self.assertIn("人工确认窗", pending["body"])

    def test_invalid_task_ref_and_unobserved_approval_are_not_inferred(self):
        snapshot = {"task": {"id": "T-20261130-010101-abcdef"},
                    "agents": [{"activity": {"state": "blocked"}}]}
        self.assertEqual(notification_cards(snapshot), [])
        self.assertEqual(notification_cards(snapshot, awaiting_approval=1), [])
        pending, = notification_cards({}, awaiting_approval=True)
        self.assertEqual(pending["taskRef"], "")
        self.assertEqual(notification_cards(
            {"task": {"id": "TASK-01234567"}, "userActions": [{"type": "approval"}]}), [])

    def test_failed_sink_or_forged_card_has_no_repeat_or_unsafe_delivery(self):
        card, = notification_cards({}, awaiting_approval=True)
        sink = Mock(side_effect=OSError("private diagnostic"))
        self.assertFalse(deliver_notification(card, sink))
        sink.assert_called_once_with(card)
        sink.reset_mock()
        sink.side_effect = None
        sink.return_value = None
        for forged in ({**card, "actions": ["approve"]}, {**card, "body": "private text"},
                       {**card, "taskRef": "private path"}, {**card, "kind": "unknown"}):
            self.assertFalse(deliver_notification(forged, sink))
        sink.assert_not_called()
        self.assertTrue(deliver_notification(card, sink))
        sink.assert_called_once_with(card)
