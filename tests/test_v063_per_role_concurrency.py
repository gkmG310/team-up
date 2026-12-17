from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.scheduler import DispatchScheduler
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


if __name__ == "__main__":
    unittest.main()
