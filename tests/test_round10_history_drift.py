"""R10 historical drift must be consistent at all public read entrypoints."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from test_round7 import files, make_service
from trisession.core import DomainError
from trisession.snapshot import _build_snapshot_inner, build_snapshot


class HistoricalEntrypointsTest(unittest.TestCase):
    def _accepted(self, root: Path):
        service = make_service(root / "state")
        task = service.create_task(title="R10 drift entrypoints")["task"]["task_id"]
        service.dispatch(task_id=task)
        ev, artifact = files(root)
        nested = root / "nested.log"
        nested.write_text("nested-evidence", encoding="utf-8")
        receipts = {}
        for role in ("codex", "dsh", "kimi"):
            receipts[role] = service.handback(
                task_id=task, role=role, attempt_no=1, handback_state="final",
                summary=f"{role} ok",
                assertions=[{"name": "a", "passed": True,
                             "evidence": [{"path": str(nested)}]}],
                evidence=[{"path": str(ev)}],
                artifacts=[{"path": str(artifact)}], run_no=1,
                authorized_roots=[str(root)])["receipt"]
            service.review(task_id=task, role=role, decision="accept",
                           attempt_no=1, handback_id=receipts[role]["receipt_id"])
        service.accept_task(task_id=task)
        return service, task, ev, artifact, nested, receipts

    def test_shared_board_distinguishes_signed_acceptance_from_current_file_verification(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            service, task, _, artifact, _, _ = self._accepted(Path(tmp))
            artifact.unlink()
            with patch.object(service, "collect", side_effect=AssertionError("shared board read artifacts")) as collect:
                view = _build_snapshot_inner(service, task, verify_files=False)["task"]
            collect.assert_not_called()
            self.assertEqual(view["stage"]["label"], "已验收")
            self.assertEqual(view["historyVerification"], {
                "historicalAccepted": True, "current": "not_checked", "gaps": [],
                "receiptRequired": True, "collectReady": False,
            })
            self.assertEqual(build_snapshot(service, task)["task"]["historyVerification"]["current"],
                             "needs_verification")

    def _assert_current_pending(self, service, task, artifact, ev, nested, receipts) -> None:
        handback = receipts["dsh"]
        common = dict(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                      summary="dsh ok",
                      assertions=[{"name": "a", "passed": True,
                                   "evidence": [{"path": str(nested)}]}],
                      evidence=[{"path": str(ev)}],
                      artifacts=[{"path": str(artifact)}], run_no=1,
                      authorized_roots=[str(artifact.parent)])
        accepted_before = len([event for event in service.store.events(task_id=task)
                               if event["type"] == "task.accepted"])
        with self.assertRaises(DomainError) as replay:
            service.handback(**common, receipt_id=handback["receipt_id"])
        self.assertEqual(replay.exception.code, "needs_verification")
        with self.assertRaises(DomainError) as final:
            service.accept_task(task_id=task)
        self.assertEqual(final.exception.code, "needs_verification")
        collected = service.collect(task_id=task)
        self.assertFalse(collected["ready_for_acceptance"], collected)
        snapshot = build_snapshot(service, task)
        self.assertIn("当前待核", snapshot["task"]["stage"]["label"])
        self.assertEqual(snapshot["task"]["historyVerification"]["current"],
                         "needs_verification")
        self.assertFalse(snapshot["task"]["historyVerification"]["collectReady"])
        dsh = next(agent for agent in snapshot["agents"] if agent["id"] == "dsh")
        self.assertNotEqual(dsh["receipts"][0]["verification"]["comparisonStatus"], "match")
        accepted_after = len([event for event in service.store.events(task_id=task)
                              if event["type"] == "task.accepted"])
        self.assertEqual(accepted_before, accepted_after)

    def test_three_drift_shapes_at_four_entrypoints(self) -> None:
        shapes = ("artifact_bytes", "top_evidence_missing", "nested_evidence_drift")
        for shape in shapes:
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                service, task, ev, artifact, nested, receipts = self._accepted(root)
                if shape == "artifact_bytes":
                    artifact.write_bytes(artifact.read_bytes() + b"drift")
                elif shape == "top_evidence_missing":
                    ev.unlink()
                else:
                    nested.write_bytes(nested.read_bytes() + b"nested-drift")
                self._assert_current_pending(service, task, artifact, ev, nested, receipts)

    def test_unchanged_control_is_idempotent_and_one_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service, task, ev, artifact, nested, receipts = self._accepted(root)
            accepted = [event for event in service.store.events(task_id=task)
                        if event["type"] == "task.accepted"]
            self.assertEqual(len(accepted), 1)
            original = receipts["dsh"]
            replay = service.handback(
                task_id=task, role="dsh", attempt_no=1, handback_state="final",
                summary="dsh ok",
                assertions=[{"name": "a", "passed": True,
                             "evidence": [{"path": str(nested)}]}],
                evidence=[{"path": str(ev)}],
                artifacts=[{"path": str(artifact)}], run_no=1,
                receipt_id=original["receipt_id"], authorized_roots=[str(root)])
            self.assertTrue(replay["duplicate"])
            self.assertTrue(replay["ok"])
            self.assertTrue(service.collect(task_id=task)["ready_for_acceptance"])
            clean = build_snapshot(service, task)
            self.assertNotIn("当前待核", clean["task"]["stage"]["label"])
            self.assertEqual(clean["task"]["historyVerification"]["current"], "accepted")
            repeated = service.accept_task(task_id=task)
            self.assertTrue(repeated.get("duplicate"))
            self.assertEqual(len([event for event in service.store.events(task_id=task)
                                  if event["type"] == "task.accepted"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
