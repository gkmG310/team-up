"""Isolated production approval and dispatch tests for concurrent waves."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_shared_task_start
import test_six_production_flow
import test_workbench_p2_api
from scripts import codex_final_pilot, shared_service
from trisession import dispatch_pool, headless_coordinator, pool_runtime, shared_pilot_steps, verify_hooks
from trisession import shared_task_start as start
from trisession.core import Store
from trisession.kimi_contract import to_kimi_2_2
from trisession.lead_router import compute_blueprint_digest
from trisession.project_repository import inspect_project_repository
from trisession.snapshot import _public_ref, build_shared_snapshot


class ConcurrentApprovalTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_shared_task_start.SharedTaskStartTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.svc = self.fixture.service
        self.repo = self.svc.root / "business"
        self.init_repo(self.repo)
        self.fixture.deployment["attempt_worktree"] = {"main_repo": str(self.repo), "pilot_base": self.head}
        self.enterContext(patch.object(self.svc, "_worktree_policy"))
        self.enterContext(patch.object(start, "execution_capabilities",
                                      return_value={"cliReady": True, "desktopReady": True}))

    def init_repo(self, repo):
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Team Up", "-c",
                        "user.email=team@example.test", "commit", "--allow-empty", "-m", "Fixture"],
                       check=True, capture_output=True)
        _, self.head = inspect_project_repository(str(repo))

    def request(self, number, path, role="dsh", *, project="proj-business", repo=None, desktop=False):
        workspace, head = inspect_project_repository(str(repo or self.repo))
        workflow = {"complexityTier": "L1", "strategyId": "multi", "maxReviewRounds": 2,
                    "gates": {f"gate{i}": True for i in range(1, 5)}}
        request = {
            "op": "propose_task", "request_id": f"start-{number:032x}",
            "title": f"Wave {number}", "scope": "Isolated write",
            "projectId": project, "blueprintId": f"bp-wave-{number}", "revision": 1,
            "expectedRevision": 1, "projectWorkspace": workspace, "baseCommit": head, "workflow": workflow,
            "plan": {"codex": "Summarize", role: "Write the approved path"},
            "executionModes": {role: "desktop" if desktop else "cli"}, "exclusivePaths": {},
        }
        if desktop:
            request["exclusivePaths"] = {role: [path]}
        else:
            request.update(cards=[{"cardId": "work-card", "title": "Write", "eligibleRoles": [role],
                                   "paths": [path], "summary": "Write only this path"}],
                           rescueByLead=False, allowPartialAcceptance=False)
        request["blueprintDigest"] = compute_blueprint_digest({**request, **workflow})
        return request

    def rpc(self, req):
        return self.svc.handle_coordinator_pipe_request(req, self.fixture.medium)

    def propose(self, req):
        revision = {k: req[k] for k in ("projectId", "blueprintId", "revision", "blueprintDigest")}
        got = self.rpc({"op": "register_blueprint_revision", "expectedRevision": 0, **revision})
        self.assertTrue(got["ok"], got)
        return self.rpc(req)

    def approve(self, request):
        result = self.propose(request)
        self.assertEqual(result.get("state"), "pending", result)
        result = self.fixture.decide(self.fixture.card(request["request_id"]))
        self.assertEqual(result.get("state"), "committed", result)
        return result["taskId"]

    def test_same_repo_disjoint_waves_run_and_second_role_can_claim(self):
        identity = {"cliSha256": "a" * 64, "cliVersion": "1", "trustMode": "pinned_sha256",
                    "cliIdentityDigest": "b" * 64}
        self.svc._headless_runner_roles = ("dsh", "opencode")
        self.svc._headless_runner_live = {role: time.monotonic() for role in self.svc._headless_runner_roles}
        self.svc._headless_cli_identities = {
            role: (time.monotonic(), identity) for role in self.svc._headless_runner_roles
        }
        a = self.approve(self.request(1, "backend/a"))
        b = self.approve(self.request(2, "backend/b", "opencode"))
        with patch.object(pool_runtime, "_materialize"), patch.object(pool_runtime, "_operation"), \
                patch.object(self.svc, "dispatch"):
            run_a = pool_runtime.prepare_take(self.svc, self.fixture.deployment, "dsh", "a" * 64, identity)
            run_b = pool_runtime.prepare_take(self.svc, self.fixture.deployment, "opencode", "b" * 64, identity)
            self.assertNotEqual(run_a, "a" * 64)
            self.assertNotEqual(run_b, "b" * 64)
            self.assertEqual(pool_runtime.prepare_take(self.svc, self.fixture.deployment, "dsh", "c" * 64, identity),
                             run_a)
        with self.svc.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM shared_task_queue").fetchone()[0], 0)
            self.assertEqual({row[0] for row in conn.execute("SELECT task_id FROM dispatch_pool_runs")}, {a, b})
        view = to_kimi_2_2(build_shared_snapshot(self.svc, production=True, task_id=b))
        self.assertEqual({task["taskRef"] for task in view["activeTasks"]}, {_public_ref("TASK", a), _public_ref("TASK", b)})
        self.assertEqual(view["runningRoles"]["dsh"]["taskRef"], _public_ref("TASK", a))
        self.assertEqual(view["runningRoles"]["opencode"]["taskRef"], _public_ref("TASK", b))
        self.assertEqual(view["stardust"]["sessions"]["dsh"]["sleep"], "working")
        with patch.object(start, "_advance_task") as advance, patch("trisession.final_write_closeout.reconcile") as seal:
            start.advance(self.svc, self.fixture.deployment)
        self.assertEqual({call.args[2] for call in advance.call_args_list}, {a, b})
        seal.assert_called_once()

    def test_pending_and_active_conflicts_are_read_only_with_case_alias_and_nested_repo(self):
        a = self.request(1, "Backend/Storage")
        self.assertEqual(self.propose(a)["state"], "pending")
        child = self.repo / "Backend"
        self.init_repo(child)
        for n, path, repo in ((2, "backend/storage/row.py", self.repo), (3, "STORAGE/row.py", child),
                              (4, "backend/storage", self.repo)):
            with self.subTest(path=path, repo=repo):
                request = self.request(n, path, project="proj-alias", repo=repo)
                dry = self.rpc({**request, "validate_only": True})
                self.assertEqual(dry["code"], "active_write_paths_conflict", dry)
                conflict, = dry["details"]["conflicts"]
                self.assertEqual(conflict["conflictRef"], a["request_id"])
                self.assertEqual(conflict["conflictCardId"], "work-card")
                self.assertEqual(conflict["conflictPath"], "Backend/Storage")
                if n == 2:
                    self.assertEqual(self.propose(request)["code"], dry["code"])
        draft_rows = self.svc.store.rows("tasks")
        self.assertEqual(draft_rows, [])
        card = self.fixture.card(a["request_id"])
        self.assertEqual(self.rpc(a)["state"], "pending")
        active = self.fixture.decide(card)["taskId"]
        blocked = self.rpc({**self.request(5, "backend"), "validate_only": True})
        self.assertEqual(blocked["details"]["conflictingTaskRefs"], [_public_ref("TASK", active)])
        self.assertEqual(blocked["details"]["conflicts"][0]["conflictKind"], "active_task")

    def test_two_historical_pending_cards_cannot_both_be_approved(self):
        proposals = [self.request(n, "backend/shared") for n in (1, 2)]
        with patch.object(start, "validate_start_scope"):
            for req in proposals:
                self.assertEqual(self.propose(req)["state"], "pending")
        cards = [self.fixture.card(req["request_id"]) for req in proposals]
        barrier = threading.Barrier(2)

        def decide(card):
            barrier.wait(timeout=5)
            return self.fixture.decide(card)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(decide, cards))
        good, = [r for r in results if r.get("state") == "committed"]
        bad, = [r for r in results if r.get("code") == "active_write_paths_conflict"]
        self.assertEqual(bad["details"]["conflictingTaskRefs"], [_public_ref("TASK", good["taskId"])])
        with self.svc.store.connect() as conn:
            self.assertEqual(start.queue_projection(conn, 5), {"pendingCount": 1, "queuedCount": 0})
            self.assertEqual(conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_atomic_commit_rechecks_scope_after_preflight(self):
        left, right = (self.request(n, "backend/shared") for n in (1, 2))
        with patch.object(start, "validate_start_scope"):
            for req in (left, right):
                self.assertEqual(self.propose(req)["state"], "pending")
        first = self.fixture.card(left["request_id"])
        second = self.fixture.card(right["request_id"])
        commit = start._commit_start
        writes = []

        def between_checks(*args, **kwargs):
            if args[2] == second["requestId"]:
                writes.append(self.fixture.decide(first))
            return commit(*args, **kwargs)

        with patch.object(start, "_commit_start", side_effect=between_checks):
            reply = self.fixture.decide(second)
        self.assertEqual(writes[0]["state"], "committed")
        self.assertEqual(reply["code"], "active_write_paths_conflict", reply)
        self.assertEqual(self.fixture._draft_status(second)["state"], "pending")
        self.assertEqual(len(self.svc.store.rows("tasks")), 1)
        with self.svc.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM shared_task_queue").fetchone()[0], 0)

    def test_closed_pool_releases_the_global_worker_slot(self):
        one = self.approve(self.request(1, "backend/a"))
        two = self.approve(self.request(2, "backend/b"))
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            first = start.approved_card(conn, one)["draft"]
            second = start.approved_card(conn, two)["draft"]
            self.assertIsNotNone(dispatch_pool.allocate(conn, one, first, "dsh", "a" * 64, global_role_slot=True))
            self.assertIsNone(dispatch_pool.allocate(conn, two, second, "dsh", "b" * 64, global_role_slot=True))
            self.assertTrue(pool_runtime.active_role_runs(conn, "dsh"))
            # Closeout retains per-card history but the terminal parent releases the slot.
            conn.execute("UPDATE tasks SET status='cancelled' WHERE task_id=?", (one,))
            self.assertFalse(pool_runtime.active_role_runs(conn, "dsh"))
            self.assertIsNotNone(dispatch_pool.allocate(conn, two, second, "dsh", "b" * 64, global_role_slot=True))

    def test_approval_handler_takes_store_lock_before_operation_lock(self):
        observed = []
        store_lock = self.svc.store.lock

        @contextmanager
        def track_lock():
            observed.append(self.svc.op_lock._is_owned())
            with store_lock():
                yield

        with patch.object(self.svc.store, "lock", new=track_lock), \
                patch("trisession.admin_auth.active_console_session_id", return_value=5):
            result = self.svc._handle_approval("approval_pending", {"op": "approval_pending"}, self.fixture.high)
        self.assertTrue(result["ok"], result)
        self.assertEqual(observed, [False])

    def test_legacy_unknown_attempt_blocks_new_role_assignment_until_terminal(self):
        legacy = self.approve(self.request(1, "backend/legacy", desktop=True))
        wave = self.approve(self.request(2, "backend/pool"))
        self.svc._headless_runner_live = {}
        run = "a" * 64
        self.svc.store.record("fixture", rows={"attempts": {
            "task_id": legacy, "role": "dsh", "attempt_no": "1",
            "state": "needs_verification", "write_state": "unknown",
        }})
        for state, write_state in (("needs_verification", "unknown"), ("timed_out", "not_delivered"),
                                   ("unknown", "not_delivered"), ("delivered", "writing")):
            with self.subTest(state=state), self.svc.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE attempts SET state=?,write_state=? WHERE task_id=?", (state, write_state, legacy))
                draft = start.approved_card(conn, wave)["draft"]
                self.assertIn("dsh", dispatch_pool.occupied_attempt_roles(conn))
                self.assertIsNone(dispatch_pool.allocate(conn, wave, draft, "dsh", run, global_role_slot=True))
                conn.commit()
        with patch.object(pool_runtime, "active_parent_tasks", side_effect=AssertionError("already held")):
            self.assertEqual(pool_runtime.prepare_take(self.svc, self.fixture.deployment, "dsh", run, {}), run)
        with patch.object(headless_coordinator, "_binding_fresh", return_value=True), \
                patch.object(headless_coordinator, "reclaim_orphaned_leases"), \
                patch.object(pool_runtime, "prepare_take") as prepare:
            reply = headless_coordinator._take(self.svc, self.fixture.deployment, "dsh", Mock(),
                                              self.fixture.medium, run)
            self.assertTrue(reply["ok"], reply)
            self.assertIsNone(reply["run"])
            prepare.assert_not_called()
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE tasks SET status='cancelled' WHERE task_id=?", (legacy,))
            self.assertIn("dsh", dispatch_pool.occupied_attempt_roles(conn))
            self.assertIsNone(dispatch_pool.allocate(conn, wave, draft, "dsh", run, global_role_slot=True))
            conn.execute("UPDATE attempts SET state='stopped',write_state='stopped' WHERE task_id=?", (legacy,))
            self.assertNotIn("dsh", dispatch_pool.occupied_attempt_roles(conn))
            self.assertIsNotNone(dispatch_pool.allocate(conn, wave, draft, "dsh", run, global_role_slot=True))

    def test_atomic_commit_rechecks_pause_after_the_decision_preflight(self):
        one = self.approve(self.request(1, "backend/a"))
        proposal = self.request(2, "backend/b")
        self.assertTrue(self.propose(proposal)["ok"])
        card = self.fixture.card(proposal["request_id"])
        commit = start._commit_start

        def pause_between_transactions(*args, **kwargs):
            with self.svc.store.connect() as conn:
                conn.execute("UPDATE tasks SET status='paused' WHERE task_id=?", (one,))
            return commit(*args, **kwargs)

        with patch.object(start, "_commit_start", side_effect=pause_between_transactions):
            reply = self.fixture.decide(card)
        self.assertEqual(reply.get("code"), "task_paused", reply)
        self.assertEqual(self.fixture._draft_status(card)["state"], "pending")
        self.assertEqual(len(self.svc.store.rows("tasks")), 1)

    def test_unapproved_legacy_task_without_reservations_holds_its_whole_workspace(self):
        legacy = self.approve(self.request(1, "backend/old", desktop=True))
        with self.svc.store.connect() as conn:
            conn.execute("DELETE FROM task_preauthorizations WHERE task_id=?", (legacy,))
            conn.execute("DELETE FROM shared_task_drafts WHERE task_id=?", (legacy,))
        for plan in ([{"participant": "codex", "write_scope": "scope:merge"}],
                     [{"participant": "dsh", "write_scope": "scope:readonly"}]):
            with self.subTest(plan=plan), self.svc.store.connect() as conn:
                conn.execute("UPDATE tasks SET plan_json=? WHERE task_id=?", (json.dumps(plan), legacy))
                reply = self.rpc({**self.request(2, "overlap/any"), "validate_only": True})
                self.assertEqual(reply.get("code"), "active_write_paths_conflict", reply)
                self.assertEqual(reply["details"]["conflicts"][0]["conflictPath"], "*")

    def test_card_retry_keeps_exclusion_if_the_same_run_already_requeued(self):
        request = self.request(1, "backend/pool")
        request["cards"][0]["eligibleRoles"].append("opencode")
        request["plan"]["opencode"] = "Work on the approved path"
        request["executionModes"]["opencode"] = "cli"
        request["blueprintDigest"] = compute_blueprint_digest({**request, **request["workflow"]})
        task = self.approve(request)
        first = "a" * 64
        second = "b" * 64
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            draft = start.approved_card(conn, task)["draft"]
            dispatch_pool.allocate(conn, task, draft, "dsh", first, global_role_slot=True)
            conn.commit()
        retry = {"op": "retry_pool_card", "task_ref": _public_ref("TASK", task), "card_id": "work-card"}
        self.assertEqual(self.rpc({**retry, "inspect_only": True})["targetRunKey"], first)
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE dispatch_pool_cards SET state='queued',role=NULL WHERE task_id=?", (task,))
            conn.execute("UPDATE dispatch_pool_runs SET outcome_state='queued' WHERE run_key=?", (first,))
            conn.commit()
        request = {**retry, "expected_run_key": first, "exclude_role": "dsh"}
        for _ in range(2):
            result = self.rpc(request)
            self.assertEqual((result["state"], result["excludedRoles"]), ("queued", ["dsh"]))
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.assertIsNotNone(dispatch_pool.allocate(conn, task, draft, "opencode", second, global_role_slot=True))
            conn.commit()
        result = self.rpc({**request, "exclude_role": "opencode"})
        self.assertEqual((result["state"], result["excludedRoles"]), ("executing", ["dsh"]))

    def test_card_retry_seals_unclaimed_attempt_before_replacement_can_take(self):
        request = self.request(1, "backend/pool")
        request["cards"][0]["eligibleRoles"].append("opencode")
        request["plan"]["opencode"] = "Work on the approved path"
        request["executionModes"]["opencode"] = "cli"
        request["blueprintDigest"] = compute_blueprint_digest({**request, **request["workflow"]})
        parent = self.approve(request)
        run = "a" * 64
        execution = "T-20261207-120000-aabbcc"
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            draft = start.approved_card(conn, parent)["draft"]
            dispatch_pool.allocate(conn, parent, draft, "dsh", run, global_role_slot=True)
            dispatch_pool.bind_execution(conn, parent, draft, "dsh", run, execution)
            conn.commit()
        pool_runtime._materialize(self.svc, execution, parent, draft, draft["cards"][0], "dsh", run)
        root = self.svc.root / "isolated"
        root.mkdir()
        info = root.stat()
        frozen = (str(root.resolve()), info.st_dev, info.st_ino)
        self.svc.store.record("fixture", rows={"branches": self.svc._branch_put(
            execution, "dsh", current_attempt="1", status="running"), "attempts": {
            "task_id": execution, "role": "dsh", "attempt_no": "1", "state": "manual_awaiting_claim",
            "write_state": "not_delivered", "target_workspace_real": frozen[0],
            "target_workspace_dev": str(frozen[1]), "target_workspace_ino": str(frozen[2]),
        }})
        acl = Mock()
        with patch.object(self.svc, "_manual_worktree_acl", return_value=(root, acl, frozen)):
            result = self.rpc({"op": "retry_pool_card", "task_ref": _public_ref("TASK", parent),
                               "card_id": "work-card", "expected_run_key": run, "exclude_role": "dsh"})
        self.assertEqual((result.get("state"), result.get("excludedRoles")), ("queued", ["dsh"]), result)
        attempt = self.svc.attempt(execution, "dsh", 1)
        self.assertEqual((attempt["state"], attempt["write_state"]), ("stopped", "stopped"))
        self.assertEqual(headless_coordinator._lease(attempt)["run"], run)
        self.assertIsNone(self.svc._attempt_receipt(execution, "dsh", 1, "claim", "accepted"))
        acl.verify.assert_any_call(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        with self.svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.assertIsNotNone(dispatch_pool.allocate(conn, parent, draft, "opencode", "b" * 64,
                                                        global_role_slot=True))

    def test_legacy_full_repo_and_desktop_role_conflicts(self):
        self.assertTrue(self.fixture.propose()["ok"])
        wildcard = self.rpc({**self.request(1, "any/thing"), "validate_only": True})
        self.assertEqual(wildcard.get("code"), "active_write_paths_conflict", wildcard)
        self.assertEqual(wildcard["details"]["conflicts"][0]["conflictPath"], "*")
        self.fixture.decide(self.fixture.card(), "reject")
        self.approve(self.request(2, "backend/desktop", desktop=True))
        other_repo = self.repo.with_name("independent")
        self.init_repo(other_repo)
        busy = self.rpc({**self.request(3, "new/file", repo=other_repo, project="proj-other", desktop=True),
                         "validate_only": True})
        self.assertEqual(busy["code"], "desktop_role_busy", busy)
        self.assertEqual(busy["details"]["busyRole"], "dsh")

    def test_fifth_active_parent_is_refused_in_preview_and_proposal(self):
        for n in range(1, 5):
            self.approve(self.request(n, f"scope-{n}"))
        request = self.request(5, "scope-5")
        dry = self.rpc({**request, "validate_only": True})
        self.assertEqual(dry["details"], {"activeTaskCount": 4, "maxActiveTasks": 4})
        self.assertEqual(self.propose(request)["code"], "max_active_tasks_reached")

    def test_zcode_parent_overlap_only_ignores_live_frozen_isolated_writer(self):
        dep = self.fixture.deployment
        real = Store(self.svc.root, source="real")
        with self.svc.store.connect() as source, real.connect() as target:
            source.backup(target)
        self.svc.store = real
        root = self.svc.root.resolve() / "attempts"
        root.mkdir()
        worktree = root / ("a" * 32)
        worktree.mkdir()
        dep.update(service_sid="S-1-5-21-100-100-100-1111", dsh_medium_client_sid=self.fixture.sid)
        dep["attempt_worktree"]["worktree_parent"] = str(root)
        parent = self.approve(self.request(1, "backend/a"))
        st = worktree.stat()
        lease = {"source": "headless_cli_job", "state": "issued",
                 "deadline": time.time() + 60, "desktopSession": 5}
        self.svc.store.record("fixture", rows={"branches": self.svc._branch_put(
            parent, "dsh", status="claimed", current_attempt="1"), "attempts": {
            "task_id": parent, "role": "dsh", "attempt_no": "1", "state": "claimed", "write_state": "writing",
            "target_workspace": str(worktree), "target_workspace_real": str(worktree.resolve()),
            "target_workspace_dev": str(st.st_dev), "target_workspace_ino": str(st.st_ino),
            "native_delivery_json": json.dumps(lease),
        }})
        with patch("trisession.worktree_acl.WindowsWorktreeAcl.require_protected"):
            self.assertTrue(self.svc._unconfirmed_write_locks(str(root)))
            self.assertFalse(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with patch.object(self.svc, "_current_desktop_session", return_value=6):
                self.assertTrue(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("UPDATE branches SET status='cancelled' WHERE task_id=? AND role='dsh'", (parent,))
            self.assertTrue(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("UPDATE branches SET status='claimed' WHERE task_id=? AND role='dsh'", (parent,))
                conn.execute("UPDATE tasks SET status='blocked' WHERE task_id=?", (parent,))
            self.assertTrue(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE tasks SET status='open' WHERE task_id=?", (parent,))
                conn.execute("UPDATE attempts SET state='delivered' WHERE task_id=?", (parent,))
                shared_pilot_steps.ensure_tables(conn)
                step = shared_pilot_steps.begin(conn, step_id="native-dispatch", task_id=parent,
                                                action="dispatch", args={"roles": ["dsh"]})
                conn.commit()
            self.assertTrue(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                shared_pilot_steps.finish(conn, step_id="native-dispatch", fingerprint=step["argsSha256"],
                                          state="committed", result={})
                conn.execute("DELETE FROM shared_pilot_dispatch_roles WHERE task_id=? AND role='dsh'", (parent,))
                shared_pilot_steps.begin(conn, step_id=f"run-{parent}-dispatch-dsh", task_id=parent,
                                         action="dispatch", args={"roles": ["dsh"]})
                conn.execute("DELETE FROM shared_pilot_dispatch_roles WHERE task_id=? AND role='dsh'", (parent,))
                conn.commit()
            self.assertTrue(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("UPDATE shared_pilot_steps SET state='committed' WHERE step_id=?",
                             (f"run-{parent}-dispatch-dsh",))
                conn.execute("UPDATE attempts SET state='claimed' WHERE task_id=?", (parent,))
            self.assertFalse(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("UPDATE attempts SET write_state='unknown' WHERE task_id=?", (parent,))
            self.assertTrue(self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True))
            with self.svc.store.connect() as conn:
                conn.execute("UPDATE attempts SET write_state='writing' WHERE task_id=?", (parent,))
            foreign = Store(self.svc.root, source="synthetic")
            with self.svc.store.connect() as source, foreign.connect() as target:
                source.backup(target)
            self.assertTrue(any(lock.startswith("synthetic:") for lock in
                                self.svc._unconfirmed_write_locks(str(root), ignore_healthy_active_worktrees=True)))


class ConcurrentEndToEndTests(unittest.TestCase):
    def test_same_repository_waves_sign_and_export_independently(self):
        flow = test_six_production_flow.SixProductionFlowTests()
        self.addCleanup(flow.doCleanups)
        flow.run_flow(("dsh", "opencode"), headless=True, codex_pin=True, external_project=True,
                      pool=True, parallel_wave=True)


class RuntimeStabilityTests(unittest.TestCase):
    def test_bounded_check_only_passes_environment_to_ordinary_runner(self):
        check = {"name": "probe", "required": True, "command": [sys.executable, "-V"],
                 "cwd": Path.cwd(), "timeout_sec": 3}
        if os.name != "nt":
            cmd = [sys.executable, "-c", "import os; print(os.environ['PYTHONDONTWRITEBYTECODE'])"]
            got = verify_hooks._run_bounded_check({**check, "command": cmd}, max_output_bytes=1024)
            self.assertTrue(got["ok"], got)
            self.assertEqual(got["outputPreview"].strip(), "1")
            return
        result = SimpleNamespace(stdout=b"", stderr=b"", status="exited", exit_code=0)
        isolated = Mock(return_value=result)
        with patch("trisession.headless_job.run_headless_process", return_value=result) as ordinary:
            self.assertTrue(verify_hooks._run_bounded_check(check, max_output_bytes=1024)["ok"])
            self.assertEqual(ordinary.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertTrue(verify_hooks._run_bounded_check(check, max_output_bytes=1024, windows_runner=isolated)["ok"])
        self.assertNotIn("env", isolated.call_args.kwargs)

    def test_signer_rescans_uncertain_journal_and_keeps_other_final_running(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as raw:
            root = Path(raw) / "TeamUpR9SixProd-01234567"
            journal = root / "signer-output"
            journal.mkdir(parents=True)
            task_a, task_b = (f"T-20261207-000001-{i:06x}" for i in (1, 2))
            done = []
            stop = threading.Event()
            clock = Mock()
            clock.is_set.side_effect = stop.is_set

            def wait_once(_):
                if done.count(task_a) == 2 or clock.wait.call_count > 4:
                    stop.set()
                return stop.is_set()

            clock.wait.side_effect = wait_once

            def sign(_, task, output):
                done.append(task)
                if done == [task_a]:
                    (journal / ("sign-journal-final-" + "a" * 24 + ".json")).write_text(
                        json.dumps({"state": "signed", "submission": "started",
                                    "statement": {"task_id": task, "expires_at": time.time() + 60}}),
                        encoding="utf-8",
                    )
                    raise TimeoutError("the coordinator may have received submission")
                return {"state": "historical_committed"}

            readbacks = iter((False, True))

            def rpc(_, req):
                return ({"ok": True, "committed": next(readbacks)} if "task_id" in req
                        else {"ok": True, "taskIds": [task_a, task_b]})

            with ExitStack() as stack:
                stack.enter_context(patch.object(shared_service, "get_current_windows_token_identity",
                                                return_value=SimpleNamespace(user_sid="fixture")))
                stack.enter_context(patch.object(shared_service, "verify_protected_path", return_value=True))
                stack.enter_context(patch.object(codex_final_pilot, "load_shared_signer_descriptor",
                                                return_value={"deploymentId": "DEP-SIX-PROD-01234567"}))
                stack.enter_context(patch.object(codex_final_pilot, "call", side_effect=rpc))
                stack.enter_context(patch.object(codex_final_pilot, "shared_sign_once", side_effect=sign))
                self.assertEqual(shared_service.signer(root, clock, Mock()), 0)
            self.assertEqual(done, [task_a, task_b, task_a])

    def test_web_retry_replays_only_the_frozen_run_and_reports_settled_state(self):
        fixture = test_workbench_p2_api.WorkbenchP2ApiTests()
        self.addCleanup(fixture.doCleanups)
        calls = []
        run = "a" * 64
        ref = "TASK-12345678"
        settled = "passed"

        def draft_call(op, **values):
            if op != "retry_pool_card":
                return {"ok": True}
            calls.append(values)
            result = {"ok": True, "taskRef": ref, "cardId": "test-card"}
            if values.get("inspect_only"):
                return {**result, "state": "executing", "targetRunKey": run}
            if len(calls) == 2:
                raise TimeoutError("response lost")
            if len(calls) == 3:
                return {"ok": False, "code": "approval_ledger_busy"}
            return {**result, "state": settled}

        server, origin, _, _ = fixture._start_server(draft_call=draft_call)
        for settled in ("passed", "rescue_failed"):
            with self.subTest(settled=settled):
                calls.clear()
                code, body, _ = fixture._req(server.server_port, "POST", f"/api/tasks/{ref}/manage",
                                             body={"action": "retry_card", "card_id": "test-card", "wait_timeout": 5},
                                             headers={"Origin": origin, "Content-Type": "application/json"})
                result = json.loads(body)
                self.assertEqual((code, result.get("state")), (200, settled), result)
                self.assertEqual([item["expected_run_key"] for item in calls[1:]], [run, run, run])
