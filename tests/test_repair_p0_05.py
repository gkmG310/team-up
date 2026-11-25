"""P0-05 repair coverage: strict same-time readback and unauthorized recovery."""
from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import test_round10_pause as pause_cases
from trisession.core import DomainError


def shift_readback(evidence, *, ms):
    changed = copy.deepcopy(evidence)
    # ISO equal-time cases are constructed by copying the target timestamp.
    if ms == "host":
        changed["pendingWritesEvidence"]["checkedAt"] = changed["stoppedAt"]
    elif ms == "summary":
        changed["pendingWritesEvidence"]["checkedAt"] = changed["childrenStoppedAt"]
    elif ms == "last_child":
        changed["pendingWritesEvidence"]["checkedAt"] = max(
            c["stoppedAt"] for c in changed["children"])
    else:
        parsed = datetime.fromisoformat(str(changed["stoppedAt"]).replace("Z", "+00:00")) + timedelta(milliseconds=ms)
        changed["pendingWritesEvidence"]["checkedAt"] = parsed.isoformat(timespec="milliseconds")
    return changed


def retime_stop(evidence, base):
    proof = copy.deepcopy(evidence)
    proof["stoppedAt"] = pause_cases.stamp(base + timedelta(milliseconds=10))
    proof["childrenStoppedAt"] = pause_cases.stamp(base + timedelta(milliseconds=60))
    for index, child in enumerate(proof["children"]):
        child["stoppedAt"] = pause_cases.stamp(base + timedelta(milliseconds=20 + index * 10))
    proof["pendingWritesEvidence"]["checkedAt"] = pause_cases.stamp(
        base + timedelta(milliseconds=90))
    return proof


class RepairStopBoundaryTest(unittest.TestCase):
    _setup = pause_cases.R10PauseTest._setup
    _entry = pause_cases.R10PauseTest._entry

    def _hold(self, cancel: bool, mutate) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, evidence = self._setup(Path(raw), cancel=cancel)
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": mutate(evidence), "detail": "repair"}
            before = service.attempt(task, "dsh", 1)
            with self.assertRaises(DomainError):
                self._entry(service, task, cancel)(evidence)
            after = service.attempt(task, "dsh", 1)
            self.assertEqual(after["write_state"], "writing")
            self.assertEqual(before["write_state"], after["write_state"])
            self.assertEqual(after["stop_state"], "unconfirmed")
            self.assertEqual(service.branch(task, "dsh")["status"], "blocked")
            self.assertFalse(any(e["type"] == "attempt.stopped"
                                 for e in service.store.events(task_id=task)))

    def test_equal_host_and_children_and_last_child_readback_stay_paused(self) -> None:
        for cancel in (False, True):
            for target in ("host", "summary", "last_child"):
                with self.subTest(cancel=cancel, target=target):
                    self._hold(cancel, lambda ev: shift_readback(ev, ms=target))

    def test_readback_before_host_stays_paused(self) -> None:
        for cancel in (False, True):
            self._hold(cancel, lambda ev: shift_readback(ev, ms=-1))

    def test_unauthorized_actor_cannot_recover_timeout_or_cancel(self) -> None:
        for cancel in (False, True):
            with tempfile.TemporaryDirectory() as raw:
                service, task, _ = self._setup(Path(raw), cancel=cancel)
                # actor is supplied by the core method wrapper; only Codex is accepted.
                with self.assertRaises(DomainError) as ctx:
                    if cancel:
                        service.cancel_stop(task_id=task, role="dsh", attempt_no=1,
                                            evidence="x", children_stopped=True,
                                            children_evidence="x", actor="dsh")
                    else:
                        service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                             evidence="x", children_stopped=True,
                                             children_evidence="x", actor="dsh")
                self.assertEqual(ctx.exception.code, "only_codex")
                self.assertEqual(service.attempt(task, "dsh", 1)["write_state"], "writing")


    def test_fresh_stop_recovery_replays_without_a_second_adapter_call(self) -> None:
        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as raw:
                service, task, proof = self._setup(Path(raw), cancel=cancel)
                adapter = service.adapters.synthetic("dsh")
                entry = self._entry(service, task, cancel)
                adapter.stop = lambda _env: {"state": "confirmed", "evidence": {}}
                with self.assertRaises(DomainError):
                    entry(proof)
                self.assertEqual(service.branch(task, "dsh")["pause_state"], "pending")
                base = datetime.fromisoformat(service.branch(task, "dsh")["pause_at"])
                stale = retime_stop(proof, base - timedelta(seconds=1))
                adapter.stop = lambda _env: {"state": "confirmed", "evidence": stale}
                with self.assertRaises(DomainError):
                    entry(proof)
                base = datetime.fromisoformat(service.branch(task, "dsh")["pause_at"])
                proof = retime_stop(proof, base)
                adapter.stop = lambda _env: {"state": "confirmed", "evidence": proof}
                self.assertTrue(entry(proof)["ok"])
                event_seq = service.store.last_seq()
                adapter.stop = lambda _env: self.fail("replayed stop called the adapter")
                self.assertTrue(entry(proof)["duplicate"])
                self.assertEqual(service.store.last_seq(), event_seq)


if __name__ == "__main__":
    unittest.main()
