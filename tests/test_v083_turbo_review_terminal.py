"""Pure-Python unit tests for turbo post-accept/cancel review_blocked suppression."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import scheduler as scheduler_mod
from teamupd.scheduler import DispatchScheduler
from teamupd.store import StoreError, TeamUpStore


class _DummyRuntime:
    name = "fake_worktree"

    def resolve_head_commit(self, repo_path: Path) -> str:
        del repo_path
        return "a" * 40


class TurboReviewTerminalTests(unittest.TestCase):
    def _setup_ready_turbo_run(self, root: Path) -> tuple[TeamUpStore, dict]:
        repo_dir = root / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        store = TeamUpStore(db_path=root / "state.db")
        proj = store.create_project(name="demo", workspace_path=str(repo_dir))
        store.create_run(
            project_id=proj["project_id"],
            title="turbo test run",
            scope="scope",
            lead_role="codex",
            base_commit="a" * 40,
            approval_mode="turbo",
            cards=[
                {
                    "cardId": "card-1",
                    "title": "c1",
                    "summary": "work",
                    "paths": ["src/a.py"],
                    "eligibleRoles": ["codex"],
                }
            ],
        )
        job = store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job)
        settled = store.finish_dispatch(
            job["dispatchId"],
            passed=True,
            commit_sha="b" * 40,
            summary="done",
        )
        self.assertEqual(settled["status"], "ready_to_accept")
        self.assertTrue(bool(settled.get("diffFingerprint")))
        return store, settled

    def _review_blocked_events(self, store: TeamUpStore, task_ref: str) -> list[dict]:
        with store._read() as conn:
            rows = conn.execute(
                "SELECT event_id, kind, text, meta_json FROM events "
                "WHERE task_ref = ? AND kind = 'review_blocked'",
                (task_ref,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _set_run_status(self, store: TeamUpStore, task_ref: str, status: str) -> None:
        with store._tx() as (conn, _pending):
            conn.execute("UPDATE runs SET status = ? WHERE task_ref = ?", (status, task_ref))

    def test_mid_review_transition_to_accepted_or_cancelled_suppresses_review_blocked(self) -> None:
        for terminal_status, raise_after_cancel in (
            ("accepted", False),
            ("accepted", True),
            ("cancelled", False),
            ("cancelled", True),
        ):
            with self.subTest(terminal_status=terminal_status, raise_after_cancel=raise_after_cancel):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    store, detail = self._setup_ready_turbo_run(root)
                    task_ref = detail["taskRef"]
                    cancel_states: list[bool] = []

                    def _fake_review_runner(
                        run_detail,
                        repo_path,
                        clis,
                        *,
                        mode="committee",
                        triggered_by="manual",
                        timeout_seconds=None,
                        cancel_check=None,
                        contract_verifier=None,
                    ):
                        del run_detail, repo_path, clis, mode, triggered_by, timeout_seconds, contract_verifier
                        self.assertIsNotNone(cancel_check)
                        cancel_states.append(bool(cancel_check()))
                        self._set_run_status(store, task_ref, terminal_status)
                        cancel_states.append(bool(cancel_check()))
                        if raise_after_cancel:
                            raise RuntimeError("review aborted after terminal transition")
                        return {
                            "verdict": "approve",
                            "blocksRelease": False,
                            "diffFingerprint": detail["diffFingerprint"],
                            "reviewers": [],
                        }

                    sched = DispatchScheduler(
                        store=store,
                        runtime=_DummyRuntime(),
                        data_root=root / "sched",
                        clis={},
                        review_runner=_fake_review_runner,
                    )
                    with (
                        mock.patch.object(
                            scheduler_mod,
                            "should_auto_review_turbo",
                            return_value=(True, {"reason": "test"}),
                        ),
                        mock.patch.object(store, "accept_run_safely") as accept_mock,
                    ):
                        sched._maybe_auto_accept_turbo(detail)

                    self.assertEqual(cancel_states, [False, True])
                    self.assertEqual(self._review_blocked_events(store, task_ref), [])
                    accept_mock.assert_not_called()

    def test_save_run_review_result_run_already_terminal_suppresses_review_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, detail = self._setup_ready_turbo_run(root)
            task_ref = detail["taskRef"]

            def _fake_review_runner(*args, **kwargs):
                del args, kwargs
                return {
                    "verdict": "approve",
                    "blocksRelease": False,
                    "diffFingerprint": detail["diffFingerprint"],
                    "reviewers": [],
                }

            sched = DispatchScheduler(
                store=store,
                runtime=_DummyRuntime(),
                data_root=root / "sched",
                clis={},
                review_runner=_fake_review_runner,
            )
            with (
                mock.patch.object(
                    scheduler_mod,
                    "should_auto_review_turbo",
                    return_value=(True, {"reason": "test"}),
                ),
                mock.patch.object(
                    store,
                    "save_run_review_result",
                    side_effect=StoreError("run_already_terminal", "already terminal", status=409),
                ),
                mock.patch.object(store, "accept_run_safely") as accept_mock,
            ):
                sched._maybe_auto_accept_turbo(detail)

            self.assertEqual(self._review_blocked_events(store, task_ref), [])
            accept_mock.assert_not_called()

    def test_non_terminal_review_failure_still_emits_review_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, detail = self._setup_ready_turbo_run(root)
            task_ref = detail["taskRef"]

            def _failing_review_runner(*args, **kwargs):
                del args, kwargs
                raise RuntimeError("reviewer process failed")

            sched = DispatchScheduler(
                store=store,
                runtime=_DummyRuntime(),
                data_root=root / "sched",
                clis={},
                review_runner=_failing_review_runner,
            )
            with (
                mock.patch.object(
                    scheduler_mod,
                    "should_auto_review_turbo",
                    return_value=(True, {"reason": "test"}),
                ),
                mock.patch.object(store, "accept_run_safely") as accept_mock,
            ):
                sched._maybe_auto_accept_turbo(detail)

            blocked = self._review_blocked_events(store, task_ref)
            self.assertEqual(len(blocked), 1)
            self.assertIn("reviewer process failed", blocked[0]["text"])
            accept_mock.assert_not_called()

    def test_atomic_emit_event_suppresses_concurrent_accept_or_cancel_review_blocked(self) -> None:
        for terminal_status in ("accepted", "cancelled"):
            with self.subTest(terminal_status=terminal_status):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    store, detail = self._setup_ready_turbo_run(root)
                    task_ref = detail["taskRef"]
                    entered_emit = threading.Barrier(2)
                    transition_done = threading.Barrier(2)
                    orig_emit_event = store.emit_event
                    intercepted = {"count": 0}
                    emit_returns: list[object] = []

                    def _failing_review_runner(*args, **kwargs):
                        del args, kwargs
                        raise RuntimeError("reviewer failed before concurrent terminal transition")

                    def _barriering_emit_event(*args, **kwargs):
                        kind = args[1] if len(args) > 1 else kwargs.get("kind")
                        if kind == "review_blocked" and intercepted["count"] == 0:
                            intercepted["count"] += 1
                            entered_emit.wait(timeout=5.0)
                            transition_done.wait(timeout=5.0)
                        res = orig_emit_event(*args, **kwargs)
                        if kind == "review_blocked":
                            emit_returns.append(res)
                        return res

                    sched = DispatchScheduler(
                        store=store,
                        runtime=_DummyRuntime(),
                        data_root=root / "sched",
                        clis={},
                        review_runner=_failing_review_runner,
                    )
                    errors: list[BaseException] = []

                    def _run_turbo() -> None:
                        try:
                            sched._maybe_auto_accept_turbo(detail)
                        except BaseException as exc:
                            errors.append(exc)

                    def _run_terminal_transition() -> None:
                        try:
                            entered_emit.wait(timeout=5.0)
                            self._set_run_status(store, task_ref, terminal_status)
                            transition_done.wait(timeout=5.0)
                        except BaseException as exc:
                            errors.append(exc)

                    with (
                        mock.patch.object(
                            scheduler_mod,
                            "should_auto_review_turbo",
                            return_value=(True, {"reason": "test"}),
                        ),
                        mock.patch.object(store, "emit_event", side_effect=_barriering_emit_event),
                        mock.patch.object(store, "accept_run_safely") as accept_mock,
                    ):
                        t1 = threading.Thread(target=_run_turbo)
                        t2 = threading.Thread(target=_run_terminal_transition)
                        t1.start()
                        t2.start()
                        t1.join(timeout=5.0)
                        t2.join(timeout=5.0)

                    self.assertEqual(errors, [])
                    self.assertEqual(intercepted["count"], 1)
                    self.assertEqual(emit_returns, [None])
                    self.assertEqual(self._review_blocked_events(store, task_ref), [])
                    accept_mock.assert_not_called()

        # Control: active ready_to_accept run with matching fingerprint still emits 1 review_blocked.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, detail = self._setup_ready_turbo_run(root)
            task_ref = detail["taskRef"]
            res_mismatch = store.emit_event(
                task_ref=task_ref,
                kind="review_blocked",
                text="stale fp",
                only_if_status="ready_to_accept",
                require_active=True,
                expected_fingerprint="deadbeef",
            )
            self.assertIsNone(res_mismatch)
            res_ok = store.emit_event(
                task_ref=task_ref,
                kind="review_blocked",
                text="active failure",
                only_if_status="ready_to_accept",
                require_active=True,
                expected_fingerprint=str(detail["diffFingerprint"]),
            )
            self.assertIsNotNone(res_ok)
            blocked = self._review_blocked_events(store, task_ref)
            self.assertEqual(len(blocked), 1)
            self.assertEqual(blocked[0]["text"], "active failure")


if __name__ == "__main__":
    unittest.main()
