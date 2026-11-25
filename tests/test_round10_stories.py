"""R10 two-story synthetic evidence: normal completion and anomaly pause."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from test_round7 import files, make_service
from trisession.adapters import build_registry
from trisession.core import Service
from trisession.core import DomainError
from trisession.snapshot import build_snapshot


class R10StoriesTest(unittest.TestCase):
    def test_normal_completion_then_restart_replay_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service = make_service(root / "state")
            task = service.create_task(title="R10 normal")["task"]["task_id"]
            dispatched = service.dispatch(task_id=task)
            self.assertTrue(dispatched["ok"], dispatched)
            ev, art = files(root)
            for role in ("codex", "dsh", "kimi"):
                receipt = service.handback(task_id=task, role=role, attempt_no=1,
                                           handback_state="final", summary=f"{role} ok",
                                           assertions=[{"name": "a", "passed": True}],
                                           evidence=[{"path": str(ev)}],
                                           artifacts=[{"path": str(art)}], run_no=1)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            accepted = service.accept_task(task_id=task)
            self.assertTrue(accepted["applied"], accepted)
            accepted_events = [event for event in service.store.events(task_id=task)
                               if event["type"] == "task.accepted"]
            self.assertEqual(len(accepted_events), 1)
            retry = service.accept_task(task_id=task)
            self.assertTrue(retry.get("duplicate"), retry)
            restarted = Service(root / "state", build_registry(root / "state", mode="synthetic"),
                                source="synthetic")
            self.assertEqual(restarted.task(task)["acceptance_state"], "accepted")
            again = restarted.accept_task(task_id=task)
            self.assertTrue(again.get("duplicate"), again)
            self.assertEqual(len([event for event in restarted.store.events(task_id=task)
                                  if event["type"] == "task.accepted"]), 1)
            with self.assertRaises(DomainError):
                restarted.dispatch(task_id=task, roles=["dsh"])

    def test_pause_story_keeps_same_attempt_after_restart_and_late_handback(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service = make_service(root / "state")
            task = service.create_task(title="R10 pause story")["task"]["task_id"]
            service.dispatch(task_id=task, roles=["dsh", "kimi"])
            # one child stopped, the other still unknown: no complete native evidence
            service.timeout(task_id=task, role="dsh")
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": {}, "detail": "missing native stop"}
            with self.assertRaises(DomainError):
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="x", children_stopped=True,
                                     children_evidence="x")
            before = build_snapshot(service, task)
            self.assertTrue(before["task"]["pause"]["pauseActive"])
            state_before = service.attempt(task, "dsh", 1)
            restarted = make_service(root / "state")
            after = build_snapshot(restarted, task)
            self.assertEqual(after["task"]["pause"]["pauseRole"], before["task"]["pause"]["pauseRole"])
            self.assertEqual(str(restarted.attempt(task, "dsh", 1)["attempt_no"]), "1")
            self.assertEqual(state_before["write_state"],
                             restarted.attempt(task, "dsh", 1)["write_state"])
            ev, art = files(root)
            with self.assertRaises(DomainError):
                restarted.handback(task_id=task, role="dsh", attempt_no=1,
                                   handback_state="final", summary="late",
                                   assertions=[{"name": "a", "passed": True}],
                                   evidence=[{"path": str(ev)}],
                                   artifacts=[{"path": str(art)}], run_no=1)
            self.assertEqual([row for row in restarted.store.rows("receipts", task_id=task)
                              if row["kind"] == "handback" and row["state"] == "accepted"], [])
            with self.assertRaises(DomainError):
                restarted.dispatch(task_id=task, roles=["dsh"])
            with self.assertRaises(DomainError):
                restarted.create_task(title="new while paused")


if __name__ == "__main__":
    unittest.main(verbosity=2)
