"""R10 concurrency boundaries through public APIs and two end-to-end stories."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from test_round7 import files, make_service
from trisession.adapters import build_registry
from trisession.core import DomainError, Service
from trisession.snapshot import build_snapshot


def restart(root: Path) -> Service:
    return Service(root / "state", build_registry(root / "state", mode="synthetic"),
                   source="synthetic")


class ConcurrentBoundaryTest(unittest.TestCase):
    def _dispatched(self, root: Path):
        service = make_service(root / "state")
        task = service.create_task(title="R10 concurrency")["task"]["task_id"]
        service.dispatch(task_id=task)
        return service, task

    def _handback_args(self, task: str, root: Path):
        parent = root / f"files-{threading.get_ident()}"
        parent.mkdir(parents=True, exist_ok=True)
        ev, art = files(parent)
        return dict(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                    summary="dsh", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}], run_no=1)

    def _run_with_order(self, service, first, second):
        """Hold the shared public mutation lock, run first, then release loser."""
        ready = threading.Event()
        go = threading.Event()
        errors: list[Exception] = []

        def loser() -> None:
            ready.set()
            go.wait(10)
            try:
                second()
            except Exception as exc:  # captured as observable loser outcome
                errors.append(exc)

        with service.op_lock:
            thread = threading.Thread(target=loser)
            thread.start()
            self.assertTrue(ready.wait(5))
            go.set()
            first()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        return errors

    def test_handback_and_timeout_both_orders_are_persisted(self) -> None:
        for handback_first in (True, False):
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                service, task = self._dispatched(root)
                args = self._handback_args(task, root)
                if handback_first:
                    errors = self._run_with_order(
                        service, lambda: service.handback(**args),
                        lambda: service.timeout(task_id=task, role="dsh"))
                    self.assertTrue(errors)
                    self.assertEqual(errors[0].code, "attempt_terminal")
                    self.assertEqual(service.attempt(task, "dsh", 1)["state"], "handed_back")
                else:
                    errors = self._run_with_order(
                        service, lambda: service.timeout(task_id=task, role="dsh"),
                        lambda: service.handback(**args))
                    self.assertTrue(errors)
                    self.assertEqual(errors[0].code, "stale_attempt")
                    self.assertEqual(service.attempt(task, "dsh", 1)["state"], "timed_out")
                restarted = restart(root)
                self.assertEqual(restarted.attempt(task, "dsh", 1)["state"],
                                 "handed_back" if handback_first else "timed_out")
                archived = [row for row in restarted.store.rows("receipts", task_id=task)
                            if row["kind"] == "handback" and row["state"] == "accepted"]
                self.assertEqual(len(archived), 1 if handback_first else 0)
                if handback_first:
                    with self.assertRaises(DomainError) as late_timeout:
                        restarted.timeout(task_id=task, role="dsh")
                    self.assertEqual(late_timeout.exception.code, "attempt_terminal")
                else:
                    late_handback = restarted.handback(**args)
                    self.assertFalse(late_handback.get("ok"))
                    self.assertEqual(late_handback.get("code"), "rejected")

    def _reviewed_task(self, root: Path):
        service = make_service(root / "state")
        task = service.create_task(title="R10 final race")["task"]["task_id"]
        service.dispatch(task_id=task)
        ev, art = files(root)
        for role in ("codex", "dsh", "kimi"):
            receipt = service.handback(
                task_id=task, role=role, attempt_no=1, handback_state="final",
                summary=f"{role} ok", assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}], run_no=1)["receipt"]
            service.review(task_id=task, role=role, decision="accept",
                           attempt_no=1, handback_id=receipt["receipt_id"])
        return service, task

    def test_final_accept_and_cancel_both_orders_are_persisted(self) -> None:
        for accept_first in (True, False):
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                service, task = self._reviewed_task(root)
                if accept_first:
                    errors = self._run_with_order(
                        service, lambda: service.accept_task(task_id=task),
                        lambda: service.cancel_request(task_id=task))
                    self.assertTrue(errors)
                    self.assertEqual(service.task(task)["status"], "accepted")
                else:
                    errors = self._run_with_order(
                        service, lambda: service.cancel_request(task_id=task),
                        lambda: service.accept_task(task_id=task))
                    self.assertTrue(errors)
                    self.assertEqual(service.task(task)["acceptance_state"], "pending")
                    self.assertEqual(service.task(task)["status"], "cancel_requested")
                restarted = restart(root)
                accepted = [event for event in restarted.store.events(task_id=task)
                            if event["type"] == "task.accepted"]
                self.assertEqual(len(accepted), 1 if accept_first else 0)
                if accept_first:
                    with self.assertRaises(DomainError):
                        restarted.cancel_request(task_id=task)
                else:
                    with self.assertRaises(DomainError):
                        restarted.accept_task(task_id=task)


class EndToEndStoriesTest(unittest.TestCase):
    def test_normal_story_two_roundtrips_qa_and_one_final_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service = make_service(root / "state")
            task = service.create_task(title="R10 normal e2e")["task"]["task_id"]
            service.dispatch(task_id=task)
            # DSH↔Kimi question/answer, both deliveries and native receipts.
            asked = service.send_message(task_id=task, from_role="dsh", to_role="kimi",
                                         kind="question", body="请确认工件口径")
            self.assertTrue(asked["ok"], asked)
            msg_id = asked["message"]["msg_id"]
            answered = service.answer_message(task_id=task, msg_id=msg_id, from_role="kimi",
                                              body="口径一致")
            self.assertTrue(answered["ok"], answered)
            messages = service.status(task)["messages"]
            self.assertEqual(sum(1 for item in messages if item["state"] == "delivered"), 2)
            ev, art = files(root)
            artifacts = {"codex": art, "dsh": ev, "kimi": art}
            for role in ("codex", "dsh", "kimi"):
                current = artifacts[role]
                receipt = service.handback(
                    task_id=task, role=role, attempt_no=1, handback_state="final",
                    summary=f"{role} artifact", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(ev)}], artifacts=[{"path": str(current)}],
                    run_no=1)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            self.assertEqual(len({str(path) for path in artifacts.values()}), 2)
            accepted = service.accept_task(task_id=task)
            self.assertTrue(accepted["applied"])
            self.assertEqual(len([event for event in service.store.events(task_id=task)
                                  if event["type"] == "task.accepted"]), 1)
            self.assertTrue(service.collect(task_id=task)["ready_for_acceptance"])

    def test_pause_story_late_takeover_and_artifact_stability(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service, task = ConcurrentBoundaryTest()._dispatched(root)
            ev, art = files(root)
            service.timeout(task_id=task, role="dsh")
            before = art.read_bytes()
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": {}, "detail": "missing"}
            with self.assertRaises(DomainError):
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="x", children_stopped=True,
                                     children_evidence="x")
            snapshot = build_snapshot(service, task)
            self.assertTrue(snapshot["task"]["pause"]["pauseActive"])
            # Same-scope takeover via bind/re-dispatch/new task is refused and does
            # not change the paused attempt or the artifact bytes.
            from test_round7 import evidence_payload
            frozen_binding = service.binding("dsh")
            with self.assertRaises(DomainError) as refused:
                service.bind(role="dsh", host="dsh2", session_id="d2", account="a",
                             workspace="w", host_version="v", transport="synthetic",
                             harness="dsh", evidence=evidence_payload("d2", "dsh2"),
                             verified=True, actor="codex")
            self.assertEqual(refused.exception.code, "claim_active_owner")
            self.assertEqual(service.binding("dsh"), frozen_binding)
            self.assertTrue(build_snapshot(service, task)["task"]["pause"]["pauseActive"])
            with self.assertRaises(DomainError):
                service.dispatch(task_id=task, roles=["dsh"])
            with self.assertRaises(DomainError):
                service.create_task(title="takeover")
            self.assertEqual(art.read_bytes(), before)
            self.assertEqual(service.attempt(task, "dsh", 1)["write_state"], "writing")
            restarted = restart(root)
            self.assertTrue(build_snapshot(restarted, task)["task"]["pause"]["pauseActive"])
            self.assertEqual(restarted.attempt(task, "dsh", 1)["write_state"], "writing")


if __name__ == "__main__":
    unittest.main(verbosity=2)
