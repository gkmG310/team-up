"""R10 anomaly-pause and shared stop validation tests."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from test_round7 import files, make_service
from trisession.core import DomainError
from trisession.snapshot import build_snapshot


def stamp(value):
    return value.isoformat(timespec="milliseconds")


def valid_evidence(service, task, role="dsh", *, before_pause=False):
    adapter = service.adapters.synthetic(role)
    adapter.mark_stopped(task, 1)
    attempt = service.attempt(task, role, 1)
    env = {"task_id": task, "role": role, "attempt_no": 1,
           "host": attempt["target_host"], "session_id": attempt["target_session_id"],
           "binding_generation": str(attempt.get("binding_generation") or "0"),
           "dispatch_id": attempt["dispatch_id"]}
    evidence = copy.deepcopy(adapter.stop(env)["evidence"])
    base = datetime.now(timezone.utc)
    pause_at = service.branch(task, role).get("pause_at")
    if pause_at:
        boundary = datetime.fromisoformat(pause_at)
        base = (boundary - timedelta(seconds=1) if before_pause
                else max(base, boundary + timedelta(milliseconds=1)))
    scope = {key: evidence[key] for key in ("taskId", "role", "attemptId", "host", "sessionId")}
    evidence.update(stoppedAt=stamp(base),
                    childrenStoppedAt=stamp(base + timedelta(milliseconds=100)))
    evidence["pendingWritesEvidence"]["checkedAt"] = stamp(base + timedelta(milliseconds=200))
    evidence["expectedSubtaskIds"] = ["writer-a", "writer-b"]
    evidence["children"] = [
        {"id": child, "eventId": f"CHILD-{index}", **scope,
         "stoppedAt": stamp(base + timedelta(milliseconds=50 * index))}
        for index, child in enumerate(evidence["expectedSubtaskIds"], 1)]
    return evidence


class R10PauseTest(unittest.TestCase):
    def _setup(self, tmp: Path, *, cancel: bool = False):
        service = make_service(tmp / "state")
        task = service.create_task(title="R10 pause")["task"]["task_id"]
        service.dispatch(task_id=task, roles=["dsh"])
        if cancel:
            service.cancel_request(task_id=task, reason="user stop")
        else:
            service.timeout(task_id=task, role="dsh")
        evidence = valid_evidence(service, task)
        adapter = service.adapters.synthetic("dsh")

        def provide(env):
            return {"state": "confirmed", "evidence": copy.deepcopy(evidence), "detail": "synthetic"}
        adapter.stop = provide
        return service, task, evidence

    def _entry(self, service, task, cancel=False):
        if cancel:
            return lambda ev: service.cancel_stop(
                task_id=task, role="dsh", attempt_no=1, evidence="host proof",
                children_stopped=True, children_evidence="child proof")
        return lambda ev: service.stop_confirm(
            task_id=task, role="dsh", attempt_no=1, evidence="host proof",
            children_stopped=True, children_evidence="child proof")

    def test_eight_invalid_stop_cases_pause_and_keep_write_lock(self) -> None:
        cases = ("missing_readback", "wrong_attempt", "missing_child", "pending_writes",
                 "empty_children", "mixed_timezone")
        for cancel in (False, True):
            for case in cases:
                with tempfile.TemporaryDirectory() as raw:
                    service, task, evidence = self._setup(Path(raw), cancel=cancel)
                    adapter = service.adapters.synthetic("dsh")
                    if case == "missing_readback":
                        adapter.stop = lambda env: {"state": "confirmed", "evidence": {}}
                    elif case == "wrong_attempt":
                        if cancel:
                            # An exact wrong attempt is rejected before adapter.
                            with self.assertRaises(DomainError) as ctx:
                                service.cancel_stop(task_id=task, role="dsh", attempt_no=999,
                                                    evidence="x", children_stopped=True,
                                                    children_evidence="x")
                            self.assertEqual(ctx.exception.code, "stale_attempt")
                            self.assertEqual(service.task(task)["status"], "cancel_requested")
                            continue
                        with self.assertRaises(DomainError) as ctx:
                            service.stop_confirm(task_id=task, role="dsh", attempt_no=999,
                                                 evidence="x", children_stopped=True,
                                                 children_evidence="x")
                        self.assertEqual(ctx.exception.code, "stale_attempt")
                        continue
                    elif case == "mixed_timezone":
                        def bad(env):
                            changed = copy.deepcopy(evidence)
                            changed["children"][0]["stoppedAt"] =                                 str(changed["children"][0]["stoppedAt"]).replace("+00:00", "")
                            return {"state": "confirmed", "evidence": changed,
                                    "detail": "mixed timezone"}
                        adapter.stop = bad
                    elif case == "empty_children":
                        def bad(env):
                            changed = copy.deepcopy(evidence)
                            changed["expectedSubtaskIds"] = []
                            changed["children"] = []
                            return {"state": "confirmed", "evidence": changed,
                                    "detail": "synthetic"}
                        adapter.stop = bad
                    elif case == "missing_child":
                        def bad(env):
                            changed = copy.deepcopy(evidence)
                            changed["children"].pop()
                            return {"state": "confirmed", "evidence": changed, "detail": "synthetic"}
                        adapter.stop = bad
                    else:
                        def bad(env):
                            changed = copy.deepcopy(evidence)
                            changed["pendingWritesEvidence"]["pendingWrites"] = 1
                            return {"state": "confirmed", "evidence": changed, "detail": "synthetic"}
                        adapter.stop = bad
                    before = service.attempt(task, "dsh", 1)
                    with self.assertRaises(DomainError) as ctx:
                        self._entry(service, task, cancel)(evidence)
                    self.assertIn(ctx.exception.code, {"stop_readback_missing",
                                                       "stop_evidence_invalid",
                                                       "children_stop_unconfirmed"})
                    after = service.attempt(task, "dsh", 1)
                    self.assertNotEqual(after["state"], "stopped")
                    self.assertEqual(before["write_state"], after["write_state"])
                    self.assertEqual(after["write_state"], "writing")
                    self.assertFalse(any(event["type"] == "attempt.stopped"
                                         for event in service.store.events(task_id=task)))
                    self.assertEqual(service.branch(task, "dsh")["status"], "blocked")
                    self.assertIn("已暂停派工", service.branch(task, "dsh")["blocker"])
                    with self.assertRaises(DomainError) as dispatch:
                        service.dispatch(task_id=task, roles=["dsh"])
                    self.assertEqual(dispatch.exception.code, "task_closed")
                    with self.assertRaises(DomainError) as new_task:
                        service.create_task(title="must not")
                    self.assertEqual(new_task.exception.code, "task_paused")

    def test_pause_survives_restart_snapshot_and_late_handback(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service, task, evidence = self._setup(root)
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": {}, "detail": "missing"}
            with self.assertRaises(DomainError):
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="x", children_stopped=True,
                                     children_evidence="x")
            before = build_snapshot(service, task)
            self.assertEqual(before["task"]["pause"]["pauseActive"], True)
            self.assertIn("dsh", before["task"]["pause"]["pauseRole"])
            # restart and re-read persisted pause
            restarted = make_service(root / "state")
            after = build_snapshot(restarted, task)
            self.assertEqual(after["task"]["pause"], before["task"]["pause"])
            self.assertEqual(restarted.poll(task_id=task)["advanced"], [])
            endpoint = {"endpointId": "synthetic-mcp", "sessionKey": "dsh",
                        "host": "dsh-desktop", "workspace": "w"}
            with self.assertRaises(DomainError) as blocked_claim:
                restarted.claim_mcp_task(endpoint=endpoint, task_id=task)
            self.assertEqual(blocked_claim.exception.code, "claim_closed")
            self.assertEqual(restarted.branch(task, "dsh")["status"], "blocked")
            self.assertIn("已暂停派工", restarted.branch(task, "dsh")["blocker"])
            ev, art = files(root)
            with self.assertRaises(DomainError) as late:
                restarted.handback(task_id=task, role="dsh", attempt_no=1,
                                   handback_state="final", summary="late",
                                   assertions=[{"name": "a", "passed": True}],
                                   evidence=[{"path": str(ev)}],
                                   artifacts=[{"path": str(art)}], run_no=1)
            self.assertEqual(late.exception.code, "stale_attempt")
            accepted = [row for row in restarted.store.rows("receipts", task_id=task)
                        if row["state"] == "accepted"]
            self.assertEqual(accepted, [])

    def test_authoritative_zero_child_inventory(self) -> None:
        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as raw:
                service, task, evidence = self._setup(Path(raw), cancel=cancel)
                evidence.update(expectedSubtaskIds=[], children=[], childrenInventoryComplete=True)
                self.assertTrue(self._entry(service, task, cancel)(evidence)["ok"])
                self.assertEqual("confirmed", service.attempt(task, "dsh", 1)["stop_state"])

    def test_all_naive_times_use_one_unambiguous_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, evidence = self._setup(Path(raw))
            naive = copy.deepcopy(evidence)
            for key in ("stoppedAt", "childrenStoppedAt"):
                naive[key] = str(naive[key]).replace("+00:00", "")
            naive["pendingWritesEvidence"]["checkedAt"] =                 str(naive["pendingWritesEvidence"]["checkedAt"]).replace("+00:00", "")
            for child in naive["children"]:
                child["stoppedAt"] = str(child["stoppedAt"]).replace("+00:00", "")
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": copy.deepcopy(naive), "detail": "naive"}
            result = service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                          evidence="host", children_stopped=True,
                                          children_evidence="children")
            self.assertTrue(result["ok"], result)
            self.assertEqual(service.attempt(task, "dsh", 1)["state"], "stopped")

    def test_bind_does_not_erase_pause_and_scope(self) -> None:
        from test_round7 import evidence_payload
        with tempfile.TemporaryDirectory() as raw:
            service, task, evidence = self._setup(Path(raw))
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": {}, "detail": "missing"}
            with self.assertRaises(DomainError):
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="x", children_stopped=True,
                                     children_evidence="x")
            before = build_snapshot(service, task)
            self.assertTrue(before["task"]["pause"]["pauseActive"])
            old_binding = service.binding("dsh")
            with self.assertRaises(DomainError) as refused:
                service.bind(role="dsh", host="dsh2", session_id="d2", account="a",
                             workspace="w", host_version="v", transport="synthetic",
                             harness="dsh", evidence=evidence_payload("d2", "dsh2"),
                             verified=True, actor="codex")
            self.assertEqual(refused.exception.code, "claim_active_owner")
            self.assertEqual(service.binding("dsh"), old_binding)
            after = build_snapshot(service, task)
            self.assertTrue(after["task"]["pause"]["pauseActive"], after["task"]["pause"])
            self.assertEqual(after["task"]["pause"]["pauseRole"], "dsh")
            self.assertIn("已暂停派工", service.branch(task, "dsh")["blocker"])
            with self.assertRaises(DomainError):
                service.create_task(title="blocked")

    def test_atomic_order_late_stop_after_final_accept_does_not_revert(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service = make_service(root / "state")
            task = service.create_task(title="atomic")["task"]["task_id"]
            service.dispatch(task_id=task)
            ev, art = files(root)
            for role in ("codex", "dsh", "kimi"):
                receipt = service.handback(
                    task_id=task, role=role, attempt_no=1, handback_state="final",
                    summary=f"{role} ok", assertions=[{"name": "a", "passed": True}],
                    evidence=[{"path": str(ev)}], artifacts=[{"path": str(art)}],
                    run_no=1)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            accepted = service.accept_task(task_id=task)
            self.assertTrue(accepted["applied"], accepted)
            self.assertEqual(service.task(task)["acceptance_state"], "accepted")
            before = build_snapshot(service, task)
            with self.assertRaises(DomainError) as late:
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="late", children_stopped=True,
                                     children_evidence="late")
            self.assertIn(late.exception.code, ("task_closed", "stop_unverified"))
            after = build_snapshot(service, task)
            self.assertEqual(after["task"]["stage"], before["task"]["stage"])
            self.assertNotEqual(after["task"]["stage"].get("label"), "已暂停派工")
            self.assertEqual(len([event for event in service.store.events(task_id=task)
                                  if event["type"] == "task.accepted"]), 1)

    def test_paused_task_rejects_late_final_accept(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, evidence = self._setup(Path(raw))
            service.adapters.synthetic("dsh").stop = lambda env: {
                "state": "confirmed", "evidence": {}, "detail": "missing"}
            with self.assertRaises(DomainError):
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="x", children_stopped=True,
                                     children_evidence="x")
            with self.assertRaises(DomainError) as closed:
                service.accept_task(task_id=task)
            self.assertEqual(closed.exception.code, "task_closed")
            self.assertIn("已暂停派工", service.branch(task, "dsh")["blocker"])

    def test_pre_pause_evidence_cannot_unlock_after_pause(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, _ = self._setup(Path(raw))
            evidence = valid_evidence(service, task, before_pause=True)
            adapter = service.adapters.synthetic("dsh")
            adapter.stop = lambda env: {"state": "confirmed",
                                        "evidence": copy.deepcopy(evidence),
                                        "detail": "stale pre-pause"}
            with self.assertRaises(DomainError) as ctx:
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="host", children_stopped=True,
                                     children_evidence="children")
            self.assertEqual(ctx.exception.code, "stop_evidence_invalid")
            snap = build_snapshot(service, task_id=task)
            self.assertTrue(snap["task"]["pause"]["pauseActive"],
                            snap["task"].get("pause"))
            branch = service.branch(task, "dsh")
            self.assertEqual(branch["pause_state"], "pending")
            self.assertEqual(service.attempt(task, "dsh", 1)["write_state"], "writing")

    def test_non_codex_cannot_recover_paused_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, evidence = self._setup(Path(raw))
            service._pause_for_stop(task, "dsh", 1, "manual pause")
            adapter = service.adapters.synthetic("dsh")
            adapter.stop = lambda env: {"state": "confirmed",
                                        "evidence": copy.deepcopy(evidence),
                                        "detail": "fresh but wrong actor"}
            with self.assertRaises(DomainError) as ctx:
                service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                     evidence="host", children_stopped=True,
                                     children_evidence="children", actor="dsh")
            self.assertEqual(ctx.exception.code, "only_codex")
            self.assertEqual(service.branch(task, "dsh")["pause_state"], "pending")

    def test_valid_two_child_positive_works_in_timeout_and_cancel_entries(self) -> None:
        for cancel in (False, True):
            with tempfile.TemporaryDirectory() as raw:
                service, task, evidence = self._setup(Path(raw), cancel=cancel)
                fn = self._entry(service, task, cancel)
                result = fn(evidence)
                self.assertTrue(result["ok"], result)
                stopped = service.attempt(task, "dsh", 1)
                self.assertEqual(stopped["state"], "stopped")
                self.assertEqual(stopped["children_stop_state"], "confirmed")
                self.assertEqual(service.task(task)["status"], "cancel_requested" if cancel else "dispatched")


    def test_failed_readback_preserves_initial_pause_for_a_fixed_native_event(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task, proof = self._setup(Path(raw))
            paused_at = service.branch(task, "dsh")["pause_at"]
            adapter = service.adapters.synthetic("dsh")
            adapter.stop = lambda _env: {"state": "unconfirmed"}
            with self.assertRaises(DomainError):
                self._entry(service, task)(proof)
            self.assertEqual(service.branch(task, "dsh")["pause_at"], paused_at)
            adapter.stop = lambda _env: {"state": "confirmed", "evidence": proof}
            self.assertTrue(self._entry(service, task)(proof)["ok"])

    def test_legacy_timed_out_branch_holds_other_branches_after_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "state"
            service, task, proof = self._setup(Path(raw))
            branch = service.branch(task, "dsh")
            branch.update(pause_state="", pause_reason="", pause_attempt="", pause_at="",
                          blocker="a1 超时且停写未确认")
            service._record("legacy.fixture", rows={"branches": branch}, task_id=task, role="dsh")
            reopened = make_service(root)
            self.assertTrue(build_snapshot(reopened, task)["task"]["pause"]["pauseActive"])
            with self.assertRaises(DomainError) as dispatch:
                reopened.dispatch(task_id=task, roles=["kimi"])
            self.assertEqual(dispatch.exception.code, "task_closed")
            with self.assertRaises(DomainError) as new_task:
                reopened.create_task(title="new writer")
            self.assertEqual(new_task.exception.code, "task_paused")
            reopened.adapters.synthetic("dsh").stop = lambda _env: {
                "state": "confirmed", "evidence": proof}
            self.assertTrue(self._entry(reopened, task)(proof)["ok"])
            self.assertFalse(build_snapshot(reopened, task)["task"]["pause"]["pauseActive"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
