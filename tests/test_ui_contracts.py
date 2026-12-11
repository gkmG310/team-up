"""UI-contract and HTTP end-to-end tests for the Team Up v0.3.0 workbench.

Covers the four contract gaps closed by TASK-657EF9CA:
1. Local tasks must never project a non-empty origin deployment (no fake read-only).
2. Snapshot agents/bindingSessions must drive the 6+1 member drawer and rail badge.
3. Telemetry summary/report/event endpoints must read and write real SQLite data.
4. Ops status capabilities must carry the exact fields renderOpsCard consumes.
"""
from __future__ import annotations

import http.client
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd import SUPPORTED_ROLES
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo


class _StubRuntime:
    """Minimal RuntimeAdapter stand-in: UI contracts do not need real git merges."""

    name = "local_worktree"

    def resolve_head_commit(self, repo_path: Path) -> str:
        return "a" * 40

    def merge_commits(self, repo_path: Path, base_commit: str, cards: list[dict[str, object]]) -> dict[str, object]:
        return {
            "baseCommit": base_commit,
            "mergedCards": [str(c.get("cardId") or "") for c in cards],
            "merged": True,
        }

    def prune_terminal_worktrees(self, candidates: list[dict[str, object]]) -> None:
        return None

    def worktree_diff_stat(self, worktree_path: str, mount_targets: list[str]) -> str:
        return ""


def _all_ready_clis() -> dict[str, HostCliInfo]:
    return {
        role: HostCliInfo(role=role, configured=True, exe=f"{role}.exe", status="ready", version="local")
        for role in SUPPORTED_ROLES
    }


def _build_app(root: Path, clis: dict[str, HostCliInfo]) -> tuple[TeamUpStore, TeamUpApp, DispatchScheduler]:
    data_dir = root / "data"
    store = TeamUpStore(data_dir / "teamup.sqlite3")
    runtime = _StubRuntime()
    quota = QuotaAndModelBridge()
    scheduler = DispatchScheduler(
        store=store,
        runtime=runtime,
        data_root=data_dir,
        quota_bridge=quota,
        clis=clis,
    )
    app = TeamUpApp(
        store=store,
        runtime=runtime,
        scheduler=scheduler,
        quota_bridge=quota,
        static_dir=REPO / "window" / "kimi_vendor",
        port=0,
    )
    return store, app, scheduler


def _card(card_id: str, *, role: str = "codex", path: str | None = None) -> dict[str, object]:
    return {
        "cardId": card_id,
        "title": f"卡片 {card_id}",
        "summary": f"summary {card_id}",
        "paths": [path or f"{card_id}.py"],
        "eligibleRoles": [role],
    }


class UiContractProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store, self.app, self.scheduler = _build_app(self.root, _all_ready_clis())
        self.project = self.store.create_project(name="UI", workspace_path=str(self.root / "repo"))

    def test_local_tasks_project_empty_origin_and_stay_movable(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="Local Task",
            base_commit="a" * 40,
            cards=[_card("c1")],
        )
        ref = run["taskRef"]
        other = self.store.create_project(name="Other", workspace_path=str(self.root / "repo2"))

        # 1) Every projection the workbench reads must report an empty origin.
        self.assertEqual(self.store.task_states_map()[ref]["origin_deployment"], "")
        listed = {item["taskRef"]: item for item in self.store.list_runs()}
        self.assertEqual(listed[ref]["originDeployment"], "")
        self.assertEqual(self.store.get_run_detail(ref)["originDeployment"], "")

        # 2) Archived tasks are still local (the UI reads task_states_map for the tree).
        self.store.update_run_meta(ref, action="archive")
        self.assertEqual(self.store.task_states_map()[ref]["origin_deployment"], "")
        archived = {item["taskRef"]: item for item in self.store.list_runs(archived=True)}
        self.assertEqual(archived[ref]["originDeployment"], "")

        # 3) A finished local task must be movable instead of "历史版本 · 只读".
        self.store.update_run_meta(ref, action="unarchive")
        self.store.cancel_run(ref)
        moved = self.store.update_run_meta(ref, action="move", target_project_id=other["project_id"])
        self.assertEqual(moved["project_id"], other["project_id"])
        self.assertEqual(self.store.get_run_detail(ref)["originDeployment"], "")

        # 4) Terminal states keep the empty origin as well.
        accepted = self.store.create_run(
            project_id=other["project_id"],
            title="Accepted Task",
            base_commit="a" * 40,
            cards=[_card("c2", path="c2.py")],
        )
        accepted_ref = accepted["taskRef"]
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job)
        self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="b" * 40)
        self.assertEqual(self.store.get_run_detail(accepted_ref)["originDeployment"], "")
        self.assertEqual(
            {item["taskRef"]: item for item in self.store.list_runs(archived=False)}[accepted_ref]["originDeployment"],
            "",
        )

    def test_snapshot_agents_and_binding_sessions_cover_all_ends(self) -> None:
        empty = self.app.build_snapshot()
        self.assertEqual(empty["agents"], [])
        self.assertEqual(len(empty["bindingSessions"]), 7)

        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="Agents",
            base_commit="a" * 40,
            cards=[_card("c1", role="codex"), _card("c2", role="dsh", path="c2.py")],
        )
        snap = self.app.build_snapshot(run["taskRef"])

        self.assertEqual(len(snap["agents"]), 2)
        self.assertEqual({agent["id"] for agent in snap["agents"]}, {"codex", "dsh"})
        for agent in snap["agents"]:
            self.assertEqual(agent["id"], agent["role"])
            self.assertEqual(agent["executionMode"], "cli")
            self.assertEqual(agent["activity"], {"state": "pending"})
            self.assertIn("status", agent)
            self.assertIn("cardId", agent)

        bindings = {item["id"]: item for item in snap["bindingSessions"]}
        self.assertEqual(set(bindings), set(SUPPORTED_ROLES) | {"kimiwork"})
        self.assertTrue(all(item["state"] == "verified" for item in bindings.values()))
        self.assertEqual(bindings["kimiwork"]["executionMode"], "desktop")
        self.assertEqual(bindings["kimiwork"]["state"], "verified")
        for role in SUPPORTED_ROLES:
            self.assertEqual(bindings[role]["role"], role)
            self.assertEqual(bindings[role]["executionMode"], "cli")

    def test_binding_sessions_map_cli_status_to_verified_expired_unbound(self) -> None:
        clis = _all_ready_clis()
        clis["dsh"] = HostCliInfo(role="dsh", configured=False, status="missing")
        self.scheduler._clis = clis
        self.scheduler._role_cooldown_until["zcode"] = (time.monotonic() + 600.0, "contract-test")

        bindings = {item["id"]: item for item in self.app.build_snapshot()["bindingSessions"]}
        self.assertEqual(bindings["codex"]["state"], "verified")
        self.assertEqual(bindings["zcode"]["state"], "expired")
        self.assertEqual(bindings["dsh"]["state"], "unbound")
        self.assertEqual(bindings["kimiwork"]["state"], "verified")

    def test_status_card_capabilities_match_render_ops_card_contract(self) -> None:
        card = self.app.build_status_card()
        caps = card["capabilities"]

        self.assertTrue(caps["declarativeVerifyHooks"]["wiredToProduction"])
        self.assertTrue(caps["declarativeVerifyHooks"]["isolatedFromCoordinator"])
        self.assertTrue(caps["policyChange"]["wiredToCoordinator"])
        self.assertEqual(caps["approvalFocus"]["source"], "workbench_inline_v030")
        self.assertTrue(caps["reviewCommittee"]["readOnly"])
        self.assertEqual(caps["reviewCommittee"]["source"], "planned_v03x")
        self.assertEqual(caps["usageTelemetry"]["storage"], "local_sqlite")
        self.assertEqual(caps["quotaTelemetry"]["source"], "local_quota_pool")
        self.assertTrue(caps["workerSessionReuse"]["withinLeaseRework"])
        self.assertEqual(caps["workerSessionReuse"]["maxReworkTurns"], 2)
        self.assertEqual(caps["workerSessionReuse"]["contextResetThreshold"], 0.7)
        self.assertEqual(caps["nativeVerifyHooks"]["isolatedIdentity"], "local_worktree")

        # Ops card iterates hosts for all 7 ends.
        self.assertEqual(set(card["hosts"]), set(SUPPORTED_ROLES) | {"kimiwork"})
        self.assertEqual(card["hosts"]["kimiwork"]["status"], "ready")
        self.assertEqual(set(card["cliHealth"]["roles"]), set(SUPPORTED_ROLES))

    def test_snapshot_agent_activity_follows_card_state(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="Activity",
            base_commit="a" * 40,
            cards=[_card("c1")],
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job)
        running = self.app.build_snapshot(run["taskRef"])["agents"][0]
        self.assertEqual(running["activity"]["state"], "executing")
        self.assertEqual(running["executionMode"], "cli")

        self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="c" * 40)
        passed = self.app.build_snapshot(run["taskRef"])["agents"][0]
        self.assertEqual(passed["activity"]["state"], "returned")


class UiContractHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store, self.app, self.scheduler = _build_app(self.root, _all_ready_clis())
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        self._thread.start()
        self.addCleanup(self._stop_server)
        self.project = self.store.create_project(name="UI", workspace_path=str(self.root / "repo"))
        self.project2 = self.store.create_project(name="Other", workspace_path=str(self.root / "repo2"))

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        *,
        origin: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        headers["Origin"] = origin or f"http://127.0.0.1:{self.port}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            data = json.loads(raw.decode("utf-8")) if raw else {}
            return int(response.status), data
        finally:
            conn.close()

    def _manage(self, ref: str, action: str, **extra: object) -> tuple[int, dict[str, object]]:
        return self._request("POST", f"/api/tasks/{ref}/manage", {"action": action, **extra})

    def test_browser_origin_manage_actions_end_to_end(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="Manage Me",
            base_commit="a" * 40,
            cards=[_card("c1"), _card("c2", path="c2.py")],
        )
        ref = run["taskRef"]

        # GET /api/projects: taskStates feed is the exact source of the "历史版本" verdict.
        status, projects_body = self._request("GET", "/api/projects")
        self.assertEqual(status, 200)
        self.assertEqual(projects_body["taskStates"][ref]["origin_deployment"], "")

        status, body = self._manage(ref, "rename", title="Renamed Task")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"]["title"], "Renamed Task")
        self.assertEqual(body["state"]["origin_deployment"], "")

        status, body = self._manage(ref, "archive")
        self.assertEqual(status, 200)
        self.assertTrue(body["state"]["archived"])
        status, body = self._manage(ref, "unarchive")
        self.assertEqual(status, 200)
        self.assertFalse(body["state"]["archived"])

        # Move/delete are rejected while active, allowed once terminal.
        status, body = self._manage(ref, "move", targetProjectId=self.project2["project_id"])
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "cannot_move_active_task")

        self.store.cancel_run(ref)
        status, body = self._manage(ref, "move", targetProjectId=self.project2["project_id"])
        self.assertEqual(status, 200)
        self.assertEqual(body["state"]["project_id"], self.project2["project_id"])
        self.assertEqual(body["state"]["origin_deployment"], "")

        status, body = self._manage(ref, "delete")
        self.assertEqual(status, 200)
        self.assertEqual(body["taskId"], ref)
        status, projects_body = self._request("GET", "/api/projects")
        self.assertNotIn(ref, projects_body["taskStates"])

        # Strict run: browser approve flips pending_approval -> running.
        strict = self.store.create_run(
            project_id=self.project["project_id"],
            title="Approve Me",
            base_commit="a" * 40,
            approval_mode="strict",
            cards=[_card("a1", path="a1.py")],
        )
        self.assertEqual(strict["status"], "pending_approval")
        status, body = self._manage(strict["taskRef"], "approve")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "running")
        # Free the only ready CLI role before driving the accept run.
        self.store.cancel_run(strict["taskRef"])

        # Ready run: browser accept merges through the runtime adapter.
        ready = self.store.create_run(
            project_id=self.project["project_id"],
            title="Accept Me",
            base_commit="a" * 40,
            cards=[_card("d1", path="d1.py")],
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job)
        self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="b" * 40)
        self.assertEqual(self.store.get_run_detail(ready["taskRef"])["status"], "ready_to_accept")
        status, body = self._manage(ready["taskRef"], "accept")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "approved")
        self.assertTrue(body["reapplied"])
        detail = self.store.get_run_detail(ready["taskRef"])
        self.assertEqual(detail["status"], "accepted")
        self.assertEqual(detail["originDeployment"], "")

        # Snapshot over HTTP exposes agents/interactions and all 7 binding sessions.
        status, snap_body = self._request("GET", f"/api/snapshot?task_ref={ready['taskRef']}")
        self.assertEqual(status, 200)
        self.assertEqual(snap_body["task"]["id"], ready["taskRef"])
        self.assertEqual(snap_body["task"]["originDeployment"], "")
        self.assertEqual(snap_body["agents"][0]["id"], "codex")
        self.assertEqual(snap_body["agents"][0]["executionMode"], "cli")
        self.assertEqual(snap_body["agents"][0]["activity"]["state"], "returned")
        self.assertEqual(len(snap_body["bindingSessions"]), 7)

        # Foreign origins never get write access.
        status, body = self._request(
            "POST", f"/api/tasks/{ready['taskRef']}/manage",
            {"action": "rename", "title": "Evil"}, origin="https://evil.example",
        )
        self.assertEqual(status, 403)

    def test_ops_status_capabilities_http_contract(self) -> None:
        status, body = self._request("GET", "/api/ops/status")
        self.assertEqual(status, 200)
        card = body["statusCard"]
        caps = card["capabilities"]
        self.assertTrue(caps["declarativeVerifyHooks"]["wiredToProduction"])
        self.assertTrue(caps["declarativeVerifyHooks"]["isolatedFromCoordinator"])
        self.assertTrue(caps["policyChange"]["wiredToCoordinator"])
        self.assertEqual(caps["approvalFocus"]["source"], "workbench_inline_v030")
        self.assertTrue(caps["reviewCommittee"]["readOnly"])
        self.assertEqual(caps["reviewCommittee"]["source"], "planned_v03x")
        self.assertEqual(caps["usageTelemetry"]["storage"], "local_sqlite")
        self.assertEqual(caps["quotaTelemetry"]["source"], "local_quota_pool")
        self.assertTrue(caps["workerSessionReuse"]["withinLeaseRework"])
        self.assertEqual(caps["workerSessionReuse"]["maxReworkTurns"], 2)
        self.assertEqual(caps["workerSessionReuse"]["contextResetThreshold"], 0.7)
        self.assertEqual(caps["nativeVerifyHooks"]["isolatedIdentity"], "local_worktree")
        self.assertEqual(set(body["hosts"]), set(SUPPORTED_ROLES) | {"kimiwork"})

    def test_telemetry_endpoints_read_and_write_real_sqlite(self) -> None:
        status, body = self._request(
            "POST", "/api/telemetry/event",
            {
                "category": "ui",
                "action": "manage_click",
                "outcome": "ok",
                "role": "codex",
                "project_id": self.project["project_id"],
                "task_id": "TASK-UI-CONTRACT",
                "meta": {"durationMs": 12, "prompt": "TOP_SECRET"},
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertGreater(int(body["id"]), 0)

        with closing(sqlite3.connect(str(self.store.db_path))) as conn:
            row = conn.execute(
                "SELECT category, event_name, outcome, meta_json FROM telemetry_events WHERE id = ?",
                (int(body["id"]),),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "ui")
        self.assertEqual(row[1], "manage_click")
        meta = json.loads(row[3])
        self.assertEqual(meta["durationMs"], 12)
        self.assertNotIn("prompt", meta)
        self.assertNotIn("TOP_SECRET", row[3])

        # Invalid payload becomes a structured 400, not a 500.
        status, body = self._request("POST", "/api/telemetry/event", {"category": "ui"})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_telemetry_event")

        status, body = self._request("GET", "/api/telemetry/summary?window_hours=24")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        summary = body["summary"]
        self.assertEqual(summary["windowHours"], 24)
        self.assertEqual(
            set(summary["kpis"]),
            {
                "dispatchConversionRate", "convertedDiscussCount", "draftProposeCount",
                "discussCount", "verifyPassRate", "verifyTotalCount", "verifyFailedCount",
                "prefixStabilityRate", "sessionReuseRate", "completedTaskCount",
                "handbackBranchCount", "leadLatencyP50Ms", "leadLatencyP95Ms", "leadTimeoutCount",
            },
        )
        self.assertEqual([stage["key"] for stage in summary["funnel"]], [
            "task_created", "cards_dispatched", "verify_passed", "run_accepted",
        ])
        self.assertEqual({host["role"] for host in summary["hostReliability"]}, set(SUPPORTED_ROLES))
        self.assertEqual(body["breakpoints"], summary["breakpoints"])

        status, body = self._request("GET", "/api/telemetry/summary?window_hours=0")
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["windowHours"], 1)
        status, body = self._request("GET", "/api/telemetry/summary?window_hours=99999")
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"]["windowHours"], 2160)
        status, body = self._request("GET", "/api/telemetry/summary?window_hours=abc")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_query_param")

        status, body = self._request("GET", "/api/telemetry/report?window_hours=24")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn("Team Up 数据洞察与断点分析报告", body["markdown"])
        self.assertIn("核心 KPI", body["markdown"])
        self.assertIn("协作漏斗", body["markdown"])
        self.assertNotIn("TOP_SECRET", body["markdown"])

        # Telemetry writes are browser writes: foreign origins are rejected.
        status, _ = self._request(
            "POST", "/api/telemetry/event",
            {"category": "ui", "action": "evil"}, origin="https://evil.example",
        )
        self.assertEqual(status, 403)

        # Baseline reset / clear / ignore_baseline HTTP contract
        status, body = self._request("POST", "/api/telemetry/baseline", {"action": "bad"})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "invalid_baseline_action")

        status, _ = self._request(
            "POST", "/api/telemetry/baseline", {"action": "reset"}, origin="https://evil.example"
        )
        self.assertEqual(status, 403)

        status, body = self._request("GET", "/api/telemetry/baseline")
        self.assertEqual(status, 200)
        self.assertIsNone(body["baselineAt"])

        status, body = self._request("POST", "/api/telemetry/baseline", {"action": "reset"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["baselineAt"])

        status, body = self._request("GET", "/api/telemetry/baseline")
        self.assertEqual(status, 200)
        self.assertTrue(body["baselineAt"])

        status, body = self._request("GET", "/api/telemetry/summary?window_hours=24")
        self.assertEqual(status, 200)
        self.assertTrue(body["summary"]["baselineAt"])
        self.assertTrue(body["summary"]["baselineApplied"])

        status, body = self._request("GET", "/api/telemetry/summary?window_hours=24&ignore_baseline=1")
        self.assertEqual(status, 200)
        self.assertIsNone(body["summary"]["baselineAt"])
        self.assertFalse(body["summary"]["baselineApplied"])

        status, body = self._request("GET", "/api/telemetry/report?window_hours=24")
        self.assertEqual(status, 200)
        self.assertIn("统计基线", body["markdown"])

        status, body = self._request("GET", "/api/telemetry/report?window_hours=24&ignore_baseline=1")
        self.assertEqual(status, 200)
        self.assertNotIn("统计基线", body["markdown"])

        status, body = self._request("POST", "/api/telemetry/baseline", {"action": "clear"})
        self.assertEqual(status, 200)
        self.assertIsNone(body["baselineAt"])


if __name__ == "__main__":
    unittest.main()
