from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.scheduler import DispatchScheduler, drain_orphaned_dispatch_process
from teamupd.store import DEFAULT_PER_ROLE_CONCURRENCY, TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


class _RuntimeStub:
    name = "local_worktree"


class _QuotaStub:
    def role_quota_score(self, role: str) -> float:
        return 50.0


class PerRoleConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.project = self.store.create_project(name="One", workspace_path=str(self.root / "one"))
        self.other_project = self.store.create_project(name="Two", workspace_path=str(self.root / "two"))

    def _create_run(
        self,
        *,
        project_id: str | None = None,
        count: int,
        prefix: str = "card",
        roles: tuple[str, ...] = ("opencode",),
        artifact_type: str = "code",
    ) -> dict[str, object]:
        cards = [
            {
                "cardId": f"{prefix}-{i}",
                "title": f"{prefix}-{i}",
                "paths": [] if artifact_type != "code" else [f"{prefix}-{i}.py"],
                "eligibleRoles": list(roles),
            }
            for i in range(1, count + 1)
        ]
        return self.store.create_run(
            project_id=project_id or self.project["project_id"],
            title=prefix,
            base_commit="a" * 40,
            cards=cards,
            artifact_type=artifact_type,
        )

    def _claim(self, roles: set[str] | None = None, **kwargs: object) -> dict[str, object] | None:
        return self.store.claim_next_dispatch(
            available_roles=roles or {"opencode"},
            **kwargs,
        )

    def test_single_role_claims_four_slots_across_projects_and_refills(self) -> None:
        self._create_run(count=3, prefix="one")
        self._create_run(project_id=self.other_project["project_id"], count=2, prefix="two")

        claimed = [self._claim() for _ in range(4)]
        self.assertTrue(all(job is not None for job in claimed))
        self.assertEqual({job["role"] for job in claimed if job}, {"opencode"})
        self.assertEqual(len({job["cardId"] for job in claimed if job}), 4)
        self.assertIsNone(self._claim())

        finished = claimed[0]
        assert finished is not None
        self.store.finish_dispatch(finished["dispatchId"], passed=True, commit_sha="b" * 40)
        refilled = self._claim()
        self.assertIsNotNone(refilled)
        self.assertEqual(refilled["cardId"], "two-2")
        self.assertIsNone(self._claim())

    def test_multiple_roles_fill_idle_end_first_then_stack_evenly(self) -> None:
        self._create_run(count=4, prefix="balanced", roles=("opencode", "kimicode"))
        roles = {"opencode", "kimicode"}
        priority = lambda role: (0 if role == "opencode" else 1,)

        claimed = [self._claim(roles, role_priority=priority) for _ in range(4)]

        self.assertEqual([job["role"] for job in claimed if job], [
            "opencode", "kimicode", "opencode", "kimicode",
        ])
        self.assertIsNone(self._claim(roles, role_priority=priority))

    def test_active_summary_aggregates_items_and_keeps_legacy_fields(self) -> None:
        run = self._create_run(count=4, prefix="summary")
        claimed = [self._claim() for _ in range(4)]
        self.assertTrue(all(job is not None for job in claimed))

        _, running_roles = self.store.get_active_summary()
        summary = running_roles["opencode"]
        self.assertEqual(summary["count"], 4)
        self.assertEqual(summary["maxConcurrency"], DEFAULT_PER_ROLE_CONCURRENCY)
        self.assertEqual(len(summary["items"]), 4)
        self.assertEqual(summary["taskRef"], run["taskRef"])
        self.assertIn(summary["cardId"], {f"summary-{i}" for i in range(1, 5)})
        self.assertEqual(summary["state"], "executing")
        self.assertEqual(
            {item["cardId"] for item in summary["items"]},
            {f"summary-{i}" for i in range(1, 5)},
        )
        self.assertTrue(all(item["taskRef"] == run["taskRef"] for item in summary["items"]))

        first = claimed[0]
        assert first is not None
        self.store.mark_dispatch_runtime(first["dispatchId"], status="verifying")
        _, running_roles = self.store.get_active_summary()
        self.assertEqual(running_roles["opencode"]["state"], "verifying")

    def test_scheduler_defaults_and_runs_four_single_role_cards_in_parallel(self) -> None:
        data_root = self.root / "scheduler-data"
        clis = {
            "opencode": HostCliInfo(
                role="opencode", configured=True, exe="opencode.exe", status="ready",
            ),
        }
        all_entered = threading.Event()
        release_workers = threading.Event()
        state_lock = threading.Lock()
        state = {"entered": 0, "active": 0, "maxActive": 0}

        def blocking_worker(cli: HostCliInfo, **kwargs: object) -> WorkerRunOutcome:
            with state_lock:
                state["entered"] += 1
                state["active"] += 1
                state["maxActive"] = max(state["maxActive"], state["active"])
                if state["entered"] == 4:
                    all_entered.set()
            release_workers.wait(timeout=10)
            with state_lock:
                state["active"] -= 1
            return WorkerRunOutcome(completed=True, exit_code=0, summary="done")

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=_RuntimeStub(),
            data_root=data_root,
            quota_bridge=_QuotaStub(),
            clis=clis,
            worker_runner=blocking_worker,
        )
        self.assertEqual(scheduler.max_concurrency, 12)
        self.assertEqual(scheduler.per_role_concurrency, 4)

        self._create_run(count=4, prefix="parallel", artifact_type="research")
        scheduler._dispatch_available()
        threads = list(scheduler._active_threads.values())
        try:
            self.assertTrue(all_entered.wait(timeout=5), state)
            self.assertGreaterEqual(state["maxActive"], 4)
            self.assertEqual(len(threads), 4)
            self.assertTrue(all(thread.is_alive() for thread in threads))
            _, running_roles = self.store.get_active_summary()
            self.assertEqual(running_roles["opencode"]["count"], 4)
        finally:
            release_workers.set()
            for thread in threads:
                thread.join(timeout=5)

        self.assertTrue(all(not thread.is_alive() for thread in threads))

    def test_cancel_drain_hold_blocks_refill_until_verified_and_other_roles_unaffected(self) -> None:
        run = self._create_run(count=6, prefix="drain")
        self._create_run(count=1, prefix="other", roles=("kimicode",))
        claimed = [self._claim() for _ in range(4)]
        self.assertTrue(all(job is not None for job in claimed))
        first = claimed[0]
        assert first is not None
        # workerEntered without pid/pgid/state must still stamp drainHeld in the cancel transaction
        self.store.mark_dispatch_runtime(first["dispatchId"], proc_meta={"workerEntered": True})
        _, _, cancelled_ids = self.store.retry_card(
            run["taskRef"],
            card_id=first["cardId"],
            drain_orphan=lambda _item: (True, []),
        )
        self.assertEqual(cancelled_ids, [first["dispatchId"]])
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT status, proc_meta_json FROM dispatches WHERE dispatch_id = ?",
                (first["dispatchId"],),
            ).fetchone()
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(json.loads(row["proc_meta_json"]).get("drainHeld"))

        # 4 slots still occupied (3 running + 1 drain-held): no 5th opencode worker
        self.assertIsNone(self._claim({"opencode"}))
        # Other roles remain unaffected while opencode is at capacity
        other_job = self._claim({"opencode", "kimicode"})
        self.assertIsNotNone(other_job)
        self.assertEqual(other_job["role"], "kimicode")

        # Failed drain verification keeps the hold and still blocks the 5th worker
        drained, unverified = self.store.drain_dispatches(
            [first["dispatchId"]],
            drain_orphan=lambda _item: (False, []),
        )
        self.assertFalse(drained)
        self.assertIn(first["dispatchId"], unverified)
        self.assertIsNone(self._claim({"opencode"}))

        # Confirmed drain clears the hold -> refill exactly one slot
        drained, unverified = self.store.drain_dispatches(
            [first["dispatchId"]],
            drain_orphan=lambda _item: (True, []),
        )
        self.assertTrue(drained)
        self.assertEqual(unverified, [])
        refill = self._claim({"opencode"})
        self.assertIsNotNone(refill)
        self.assertEqual(refill["role"], "opencode")
        self.assertIsNone(self._claim({"opencode"}))

    def test_global_concurrency_counts_previous_incarnation_drain_hold(self) -> None:
        old_run = self._create_run(
            count=1,
            prefix="old-drain",
            roles=("opencode",),
            artifact_type="research",
        )
        old_job = self._claim({"opencode"}, incarnation_id="old-incarnation")
        assert old_job is not None
        old_dispatch_id = str(old_job["dispatchId"])
        self.store.mark_dispatch_runtime(
            old_dispatch_id,
            proc_meta={"state": "launching", "workerEntered": True},
        )
        _, active_pids, cancelled_ids = self.store.cancel_run(old_run["taskRef"], prune=False)
        self.assertEqual(active_pids, [])
        self.assertEqual(cancelled_ids, [old_dispatch_id])

        self.store.recover_orphaned_dispatches(
            drain_orphan=drain_orphaned_dispatch_process,
            current_incarnation_id="new-incarnation",
        )
        with self.store._read() as conn:
            old_row = conn.execute(
                "SELECT status, pid, pgid, proc_meta_json FROM dispatches WHERE dispatch_id = ?",
                (old_dispatch_id,),
            ).fetchone()
        old_meta = json.loads(old_row["proc_meta_json"])
        self.assertEqual(old_row["status"], "cancelled")
        self.assertIsNone(old_row["pid"])
        self.assertIsNone(old_row["pgid"])
        self.assertEqual(old_meta["state"], "launching")
        self.assertTrue(old_meta["workerEntered"])
        self.assertTrue(old_meta["drainHeld"])

        roles = ("opencode", "kimicode", "antigravity", "dsh")
        self._create_run(
            project_id=self.other_project["project_id"],
            count=16,
            prefix="global-cap",
            roles=roles,
            artifact_type="research",
        )
        clis = {
            role: HostCliInfo(role=role, configured=True, exe=f"{role}.exe", status="ready")
            for role in roles
        }
        eleven_entered = threading.Event()
        twelve_entered = threading.Event()
        release_workers = threading.Event()
        state_lock = threading.Lock()
        state = {"entered": 0}

        def blocking_worker(cli: HostCliInfo, **kwargs: object) -> WorkerRunOutcome:
            with state_lock:
                state["entered"] += 1
                if state["entered"] == 11:
                    eleven_entered.set()
                if state["entered"] == 12:
                    twelve_entered.set()
            release_workers.wait(timeout=10)
            return WorkerRunOutcome(completed=True, exit_code=0, summary="done")

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=_RuntimeStub(),
            data_root=self.root / "global-cap-data",
            quota_bridge=_QuotaStub(),
            clis=clis,
            worker_runner=blocking_worker,
            incarnation_id="new-incarnation",
        )
        self.assertEqual(scheduler.max_concurrency, 12)
        self.assertEqual(scheduler.per_role_concurrency, 4)
        try:
            scheduler._dispatch_available()
            self.assertTrue(eleven_entered.wait(timeout=5), state)
            with scheduler._lock:
                active_roles = dict(scheduler._active_dispatch_roles)
                threads = list(scheduler._active_threads.values())
            self.assertEqual(state["entered"], 11)
            self.assertEqual(len(active_roles), 11)
            self.assertEqual(len(threads), 11)
            for role in roles:
                self.assertLessEqual(sum(r == role for r in active_roles.values()), 4)

            drained, unverified = self.store.drain_dispatches(
                [old_dispatch_id],
                drain_orphan=lambda _item: (True, []),
            )
            self.assertTrue(drained)
            self.assertEqual(unverified, [])
            scheduler._dispatch_available()
            self.assertTrue(twelve_entered.wait(timeout=5), state)
            with scheduler._lock:
                active_roles = dict(scheduler._active_dispatch_roles)
                threads = list(scheduler._active_threads.values())
            self.assertEqual(state["entered"], 12)
            self.assertEqual(len(active_roles), 12)
            self.assertEqual(len(threads), 12)
            for role in roles:
                self.assertLessEqual(sum(r == role for r in active_roles.values()), 4)
        finally:
            release_workers.set()
            with scheduler._lock:
                threads = list(scheduler._active_threads.values())
            for thread in threads:
                thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))

    def test_global_concurrency_dedupes_database_and_extra_active_dispatch(self) -> None:
        self._create_run(count=2, prefix="global-dedupe")
        first = self._claim()
        assert first is not None
        first_id = str(first["dispatchId"])

        second = self._claim(
            max_concurrency=2,
            extra_active_dispatches={first_id: "opencode"},
        )
        self.assertIsNotNone(second)
        self.assertIsNone(self._claim(
            max_concurrency=2,
            extra_active_dispatches={first_id: "opencode"},
        ))

    def test_inflight_extra_active_dispatch_race_window_dedupes_and_blocks_fifth(self) -> None:
        run = self._create_run(count=7, prefix="race")
        claimed = [self._claim() for _ in range(4)]
        self.assertTrue(all(job is not None for job in claimed))
        jobs = [job for job in claimed if job is not None]
        # Remove first two from DB active/held counts while their in-flight threads are still alive
        for job in jobs[:2]:
            self.store.mark_dispatch_runtime(job["dispatchId"], proc_meta={"workerEntered": True})
            _, _, cancelled_ids = self.store.retry_card(
                run["taskRef"],
                card_id=job["cardId"],
                drain_orphan=lambda _item: (True, []),
            )
            self.assertEqual(cancelled_ids, [job["dispatchId"]])
            drained, _ = self.store.drain_dispatches(
                [job["dispatchId"]],
                drain_orphan=lambda _item: (True, []),
            )
            self.assertTrue(drained)

        id0, id1, id2, id3 = (job["dispatchId"] for job in jobs)
        # DB counts 2 active; extra adds both still-inflight cancelled ids; id2 is deduped -> 4 total
        self.assertIsNone(self._claim(
            {"opencode"},
            extra_active_dispatches={id0: "opencode", id1: "opencode", id2: "opencode"},
        ))
        # One in-flight thread exited: DB 2 + extra id0 (id2 deduped) = 3 -> allows exactly one refill
        refill = self._claim(
            {"opencode"},
            extra_active_dispatches={id0: "opencode", id2: "opencode"},
        )
        self.assertIsNotNone(refill)
        self.assertEqual(refill["role"], "opencode")
        # DB now 3 active; remaining in-flight extra makes 4 -> blocks 5th
        self.assertIsNone(self._claim(
            {"opencode"},
            extra_active_dispatches={id0: "opencode"},
        ))
        # Once reset drained and thread exits, extra is empty -> one slot can be filled, then none
        self.assertIsNotNone(self._claim({"opencode"}, extra_active_dispatches={}))
        self.assertIsNone(self._claim({"opencode"}, extra_active_dispatches={}))
        self.assertIsNotNone(id3)

    def test_cooldown_survives_old_inflight_failure_and_recovers_after_expiry(self) -> None:
        data_root = self.root / "cooldown-data"
        clis = {
            "opencode": HostCliInfo(
                role="opencode", configured=True, exe="opencode.exe", status="ready",
            ),
        }
        release_workers = threading.Event()

        def blocking_worker(cli: HostCliInfo, **kwargs: object) -> WorkerRunOutcome:
            release_workers.wait(timeout=10)
            return WorkerRunOutcome(completed=True, exit_code=0, summary="done")

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=_RuntimeStub(),
            data_root=data_root,
            quota_bridge=_QuotaStub(),
            clis=clis,
            worker_runner=blocking_worker,
            fast_crash_threshold=2,
            fast_crash_window_sec=600.0,
            cooldown_sec=60.0,
        )
        try:
            # Same role 4 slots full
            self._create_run(count=4, prefix="slots", artifact_type="research")
            active_jobs = [self._claim({"opencode"}) for _ in range(4)]
            self.assertTrue(all(job is not None for job in active_jobs))
            self.assertIsNone(self._claim({"opencode"}))

            fast = WorkerRunOutcome(
                completed=False, exit_code=1, reason_code="headless_quota_exceeded",
                elapsed_sec=2.0, fs_changes=0, summary="429 too many requests",
            )
            self.assertTrue(scheduler._record_role_outcome("opencode", fast, turn=0))
            self.assertEqual(scheduler.clis()["opencode"].status, "ready")
            rev_before_trip = scheduler._publish_rev
            self.assertTrue(scheduler._record_role_outcome("opencode", fast, turn=0))
            self.assertGreater(scheduler._publish_rev, rev_before_trip)
            self.assertEqual(scheduler.clis()["opencode"].status, "cooldown")

            # Old in-flight 300s failure must NOT clear the active cooldown
            old = WorkerRunOutcome(
                completed=False, exit_code=1, reason_code="headless_cli_failed",
                elapsed_sec=300.0, fs_changes=0, summary="old in-flight failure",
            )
            self.assertFalse(scheduler._record_role_outcome("opencode", old, turn=0))
            self.assertEqual(scheduler.clis()["opencode"].status, "cooldown")
            self.assertIn("opencode", scheduler._role_cooldown_until)

            # Free all 4 DB slots so only cooldown can block new claims
            for job in active_jobs:
                assert job is not None
                self.store.finish_dispatch(job["dispatchId"], passed=False, reason_code="task_cancelled")
            queued_run = self._create_run(count=1, prefix="queued", artifact_type="research")
            scheduler._dispatch_available()
            self.assertEqual(len(scheduler._active_threads), 0)
            _, running_roles = self.store.get_active_summary()
            self.assertEqual(running_roles, {})
            detail = self.store.get_run_detail(queued_run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "queued")

            # Expire cooldown -> generation bumps and claim recovers
            rev_before_expiry = scheduler._publish_rev
            with scheduler._lock:
                scheduler._role_cooldown_until["opencode"] = (time.monotonic() - 1.0, "expired")
            self.assertEqual(scheduler.clis()["opencode"].status, "ready")
            self.assertGreater(scheduler._publish_rev, rev_before_expiry)
            scheduler._dispatch_available()
            self.assertEqual(len(scheduler._active_threads), 1)
            detail_after = self.store.get_run_detail(queued_run["taskRef"])
            self.assertEqual(detail_after["cards"][0]["status"], "executing")
        finally:
            release_workers.set()
            with scheduler._lock:
                threads = list(scheduler._active_threads.values())
            for thread in threads:
                thread.join(timeout=5)

    def test_single_dispatch_cycle_generation_blocks_second_claim_after_cooldown(self) -> None:
        data_root = self.root / "generation-data"
        clis = {
            "zcode": HostCliInfo(role="zcode", configured=True, exe="zcode.exe", status="ready"),
            "opencode": HostCliInfo(role="opencode", configured=True, exe="oc.exe", status="ready"),
        }
        release_workers = threading.Event()

        def worker(cli: HostCliInfo, **kwargs: object) -> WorkerRunOutcome:
            if cli.role == "zcode":
                return WorkerRunOutcome(
                    completed=False, exit_code=1, reason_code="headless_quota_exceeded",
                    elapsed_sec=1.0, fs_changes=0, summary="429",
                )
            release_workers.wait(timeout=10)
            return WorkerRunOutcome(completed=True, exit_code=0, summary="done")

        scheduler = DispatchScheduler(
            store=self.store,
            runtime=_RuntimeStub(),
            data_root=data_root,
            quota_bridge=_QuotaStub(),
            clis=clis,
            worker_runner=worker,
            fast_crash_threshold=1,
            cooldown_sec=60.0,
        )
        scheduler._role_priority = lambda role: (0 if role == "zcode" else 1,)

        tripped = threading.Event()
        orig_record = scheduler._record_role_outcome

        def record_spy(role: str, outcome: object, **kwargs: object) -> bool:
            result = orig_record(role, outcome, **kwargs)
            if role == "zcode" and result:
                tripped.set()
            return result

        scheduler._record_role_outcome = record_spy  # type: ignore[method-assign]
        orig_versioned = scheduler.clis_and_adapters_versioned
        calls = {"n": 0}

        def gated_versioned():
            calls["n"] += 1
            if calls["n"] >= 3:
                self.assertTrue(tripped.wait(timeout=5.0))
            return orig_versioned()

        scheduler.clis_and_adapters_versioned = gated_versioned  # type: ignore[method-assign]
        try:
            run = self._create_run(
                count=2,
                prefix="gen",
                roles=("zcode", "opencode"),
                artifact_type="research",
            )
            scheduler._dispatch_available()
            self.assertTrue(tripped.is_set())
            self.assertEqual(scheduler.clis()["zcode"].status, "cooldown")
            detail = self.store.get_run_detail(run["taskRef"])
            all_runs = [r for card in detail["cards"] for r in card["runs"]]
            zcode_runs = [r for r in all_runs if r["role"] == "zcode"]
            opencode_runs = [r for r in all_runs if r["role"] == "opencode"]
            self.assertEqual(len(zcode_runs), 1, all_runs)
            self.assertGreaterEqual(len(opencode_runs), 1, all_runs)
        finally:
            release_workers.set()
            with scheduler._lock:
                threads = list(scheduler._active_threads.values())
            for thread in threads:
                thread.join(timeout=5)

    def test_active_summary_representative_item_and_custom_max_concurrency(self) -> None:
        run = self._create_run(count=2, prefix="mix")
        claimed = [self._claim() for _ in range(2)]
        by_card = {job["cardId"]: job for job in claimed if job is not None}
        self.assertEqual(set(by_card), {"mix-1", "mix-2"})
        self.store.mark_dispatch_runtime(by_card["mix-2"]["dispatchId"], status="verifying")

        _, running_roles = self.store.get_active_summary()
        summary = running_roles["opencode"]
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["maxConcurrency"], DEFAULT_PER_ROLE_CONCURRENCY)
        self.assertEqual(summary["taskRef"], run["taskRef"])
        self.assertEqual(summary["cardId"], "mix-2")
        self.assertEqual(summary["state"], "verifying")
        self.assertIn(
            {"taskRef": run["taskRef"], "cardId": "mix-2", "state": "verifying"},
            summary["items"],
        )
        self.assertIn(
            {"taskRef": run["taskRef"], "cardId": "mix-1", "state": "executing"},
            summary["items"],
        )
        self.assertIn(
            (summary["cardId"], summary["state"]),
            {(item["cardId"], item["state"]) for item in summary["items"]},
        )

        _, custom_roles = self.store.get_active_summary(per_role_concurrency=2)
        self.assertEqual(custom_roles["opencode"]["maxConcurrency"], 2)


if __name__ == "__main__":
    unittest.main()
