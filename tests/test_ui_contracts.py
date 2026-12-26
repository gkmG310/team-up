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

    def __init__(self) -> None:
        self.diffs_by_commit: dict[str, list[dict[str, object]]] = {}

    def resolve_head_commit(self, repo_path: Path) -> str:
        return "a" * 40

    def read_diff(
        self,
        repo_path: Path,
        base_commit: str,
        commit_sha: str,
        *,
        worktree_dir: Path | None = None,
        file_filter: str = "",
    ) -> dict[str, object]:
        return {"files": list(self.diffs_by_commit.get(commit_sha, [])), "truncated": False}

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
        self.assertEqual(len(empty["bindingSessions"]), 8)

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
        self.assertEqual(set(bindings), set(SUPPORTED_ROLES) | {"kimiwork", "geminiweb"})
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
        self.assertTrue(caps["reviewCommittee"]["wired"])
        self.assertTrue(caps["reviewCommittee"]["readOnly"])
        self.assertEqual(caps["reviewCommittee"]["source"], "local_readonly_committee")
        self.assertTrue(caps["notifySinks"]["wired"])
        self.assertEqual(caps["usageTelemetry"]["storage"], "local_sqlite")
        self.assertEqual(caps["quotaTelemetry"]["source"], "local_quota_pool")
        self.assertTrue(caps["workerSessionReuse"]["withinLeaseRework"])
        self.assertEqual(caps["workerSessionReuse"]["maxReworkTurns"], 2)
        self.assertEqual(caps["workerSessionReuse"]["contextResetThreshold"], 0.7)
        self.assertEqual(caps["nativeVerifyHooks"]["isolatedIdentity"], "local_worktree")

        # Ops card iterates hosts for all 7 ends.
        self.assertEqual(set(card["hosts"]), set(SUPPORTED_ROLES) | {"kimiwork", "geminiweb"})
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
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        headers["Origin"] = origin or f"http://127.0.0.1:{self.port}"
        if extra_headers:
            headers.update(extra_headers)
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

        # Snapshot over HTTP exposes agents/interactions and all 8 binding sessions.
        status, snap_body = self._request("GET", f"/api/snapshot?task_ref={ready['taskRef']}")
        self.assertEqual(status, 200)
        self.assertEqual(snap_body["task"]["id"], ready["taskRef"])
        self.assertEqual(snap_body["task"]["originDeployment"], "")
        self.assertEqual(snap_body["agents"][0]["id"], "codex")
        self.assertEqual(snap_body["agents"][0]["executionMode"], "cli")
        self.assertEqual(snap_body["agents"][0]["activity"]["state"], "returned")
        self.assertEqual(len(snap_body["bindingSessions"]), 8)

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
        self.assertTrue(caps["reviewCommittee"]["wired"])
        self.assertTrue(caps["reviewCommittee"]["readOnly"])
        self.assertEqual(caps["reviewCommittee"]["source"], "local_readonly_committee")
        self.assertTrue(caps["notifySinks"]["wired"])
        self.assertEqual(caps["usageTelemetry"]["storage"], "local_sqlite")
        self.assertEqual(caps["quotaTelemetry"]["source"], "local_quota_pool")
        self.assertTrue(caps["workerSessionReuse"]["withinLeaseRework"])
        self.assertEqual(caps["workerSessionReuse"]["maxReworkTurns"], 2)
        self.assertEqual(caps["workerSessionReuse"]["contextResetThreshold"], 0.7)
        self.assertEqual(caps["nativeVerifyHooks"]["isolatedIdentity"], "local_worktree")
        self.assertEqual(set(body["hosts"]), set(SUPPORTED_ROLES) | {"kimiwork", "geminiweb"})

        # Real absolute controller binary exercises _lead_cli_pins_cache on cold TeamUpApp
        fake_codex = self.root / "codex.exe"
        fake_codex.write_bytes(b"MZ-fake-codex-binary")
        orig_cli = self.scheduler._clis["codex"]
        self.scheduler._clis["codex"] = HostCliInfo(
            role="codex", configured=True, exe=str(fake_codex), status="ready", version="local",
        )
        try:
            st_real, body_real = self._request("GET", "/api/ops/status")
            self.assertEqual(st_real, 200)
            ld_cap = body_real["statusCard"]["capabilities"]["leadDiscuss"]
            self.assertTrue(ld_cap["pinnedCliReady"])
            self.assertIn("codex", ld_cap["controllers"])
        finally:
            self.scheduler._clis["codex"] = orig_cli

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

    def test_lead_discuss_lock_unlock_propose_and_telemetry_conversion(self) -> None:
        self.app.enable_local_lead_cli = False

        # Capabilities advertise leadDiscuss & bakeoffSynthesis as wired
        status, ops_body = self._request("GET", "/api/ops/status")
        self.assertEqual(status, 200)
        caps = ops_body["statusCard"]["capabilities"]
        self.assertTrue(caps["leadDiscuss"]["wired"])
        self.assertTrue(caps["bakeoffSynthesis"]["wired"])

        # Foreign origin is rejected
        status, _ = self._request(
            "POST", "/api/lead/discuss",
            {"messages": [{"role": "user", "content": "hi"}], "project_id": self.project["project_id"]},
            origin="https://evil.example",
        )
        self.assertEqual(status, 403)

        # Validation failures fail closed with 400/404
        status, err = self._request("POST", "/api/lead/discuss", {"mode": "invalid", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 400)
        self.assertEqual(err["code"], "invalid_discuss_mode")
        status, err = self._request("POST", "/api/lead/discuss", {"messages": [{"role": "user", "content": "hi"}], "discussion_id": "TASK-1234ABCD"})
        self.assertEqual(status, 400)
        self.assertEqual(err["code"], "invalid_discussion_id")
        status, err = self._request("POST", "/api/lead/discuss", {"messages": [{"role": "user", "content": "hi"}], "project_id": "proj-missing"})
        self.assertEqual(status, 404)
        self.assertEqual(err["code"], "project_not_found")

        # Turn 1: initial discuss
        disc_id = "disc-e2e-lock01"
        t1_msgs = [{"role": "user", "content": "重构登录接口并同步更新前端弹窗，要求保留向后兼容"}]
        status, r1 = self._request("POST", "/api/lead/discuss", {
            "messages": t1_msgs,
            "mode": "discuss",
            "lead_role": "codex",
            "project_id": self.project["project_id"],
            "discussion_id": disc_id,
        })
        self.assertEqual(status, 200)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["discussion"]["readyToDispatch"])
        self.assertFalse(r1["discussion"]["discussionState"]["dispatchLocked"])
        self.assertEqual(r1["discussion"]["discussionState"]["stateSeq"], 1)
        self.assertIsNotNone(r1["discussion"]["dispatchDraft"])
        self.assertIsNotNone(r1["discussion"]["bakeoffDraft"])
        self.assertTrue(r1["event"]["id"])

        # Turn 2: lock dispatch
        t2_msgs = [
            *t1_msgs,
            {"role": "assistant", "content": r1["discussion"]["reply"]},
            {"role": "user", "content": "先别派工，先比较方案A和方案B的风险"},
        ]
        status, r2 = self._request("POST", "/api/lead/discuss", {
            "messages": t2_msgs,
            "mode": "discuss",
            "lead_role": "codex",
            "project_id": self.project["project_id"],
            "discussion_id": disc_id,
            "discussion_state": r1["discussion"]["discussionState"],
        })
        self.assertEqual(status, 200)
        self.assertFalse(r2["discussion"]["readyToDispatch"])
        self.assertTrue(r2["discussion"]["discussionState"]["dispatchLocked"])
        self.assertEqual(r2["discussion"]["discussionState"]["stateSeq"], 2)
        self.assertIsNone(r2["discussion"]["dispatchDraft"])
        self.assertIsNone(r2["discussion"]["bakeoffDraft"])

        # GET /api/events projects persisted discussionStates
        status, ev_body = self._request("GET", f"/api/events?since=0&project_id={self.project['project_id']}")
        self.assertEqual(status, 200)
        matched_ds = [d for d in ev_body["discussionStates"] if d["discussionId"] == disc_id]
        self.assertEqual(len(matched_ds), 1)
        self.assertTrue(matched_ds[0]["discussionState"]["dispatchLocked"])
        self.assertEqual(matched_ds[0]["stateSeq"], 2)

        # /api/drafts/propose MUST reject while locked
        status, err = self._request(
            "POST", "/api/drafts/propose",
            {
                "projectId": self.project["project_id"],
                "title": "Blocked Proposal",
                "scope": "should fail",
                "plan": {"dsh": "后端", "kimicode": "前端", "codex": "统筹复核、集成验证与独立终验"},
            },
            extra_headers={"X-TeamUp-Discussion-Id": disc_id},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "discussion_dispatch_locked")

        # Cross-project reuse of the same discussion_id is rejected
        status, err = self._request("POST", "/api/lead/discuss", {
            "messages": [{"role": "user", "content": "hi"}],
            "project_id": self.project2["project_id"],
            "discussion_id": disc_id,
        })
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "project_id_mismatch")

        status, err = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project2["project_id"], "title": "Cross Proj", "plan": {"dsh": "后端"}},
            extra_headers={"X-TeamUp-Discussion-Id": disc_id},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "project_id_mismatch")

        # Turn 3: unlock dispatch
        t3_msgs = [
            *t2_msgs,
            {"role": "assistant", "content": r2["discussion"]["reply"]},
            {"role": "user", "content": "现在可以派工，按方案A推进"},
        ]
        status, r3 = self._request("POST", "/api/lead/discuss", {
            "messages": t3_msgs,
            "mode": "discuss",
            "lead_role": "codex",
            "project_id": self.project["project_id"],
            "discussion_id": disc_id,
            "discussion_state": r2["discussion"]["discussionState"],
        })
        self.assertEqual(status, 200)
        self.assertTrue(r3["discussion"]["readyToDispatch"])
        self.assertFalse(r3["discussion"]["discussionState"]["dispatchLocked"])
        self.assertEqual(r3["discussion"]["discussionState"]["stateSeq"], 3)

        # Multi-role propose with coordinator-only lead entry skips wildcard lead card & chains implicit wildcards
        status, prop = self._request(
            "POST", "/api/drafts/propose",
            {
                "projectId": self.project["project_id"],
                "title": "Login Refactor",
                "scope": "multi role",
                "plan": {
                    "dsh": "重构后端登录接口",
                    "kimicode": "更新前端弹窗",
                    "codex": "统筹复核、集成验证与独立终验",
                },
            },
            extra_headers={"X-TeamUp-Discussion-Id": disc_id},
        )
        self.assertEqual(status, 200)
        self.assertTrue(prop["ok"])
        detail = self.store.get_run_detail(prop["taskRef"])
        self.assertEqual([c["cardId"] for c in detail["cards"]], ["card-dsh", "card-kimicode"])
        self.assertEqual(detail["cards"][0]["dependsOn"], [])
        self.assertEqual(detail["cards"][1]["dependsOn"], ["card-dsh"])

        # Data Insights KPIs reflect discuss -> propose conversion and lead latency
        status, tel = self._request("GET", "/api/telemetry/summary?window_hours=24")
        self.assertEqual(status, 200)
        kpis = tel["summary"]["kpis"]
        self.assertGreaterEqual(kpis["discussCount"], 1)
        self.assertGreaterEqual(kpis["convertedDiscussCount"], 1)
        self.assertIsNotNone(kpis["dispatchConversionRate"])
        self.assertGreater(kpis["dispatchConversionRate"], 0.0)
        self.assertIsNotNone(kpis["leadLatencyP50Ms"])

    def test_lead_discuss_timeout_and_out_of_order_lock_reconciliation(self) -> None:
        self.app.enable_local_lead_cli = False
        self.app.lead_request_budget_sec = 0.25
        self.app.lead_discusser = lambda prompt, ctx: (time.sleep(0.5), {"reply": "too late"})[1]

        disc_timeout = "disc-timeout-lock"
        status, err = self._request("POST", "/api/lead/discuss", {
            "messages": [{"role": "user", "content": "先别派工，给我分析一下超时保护"}],
            "project_id": self.project["project_id"],
            "discussion_id": disc_timeout,
        })
        self.assertEqual(status, 504)
        self.assertEqual(err["code"], "lead_timeout")

        # Lock persisted even though CLI timed out
        status, prop_err = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "After Timeout", "plan": {"dsh": "后端"}},
            extra_headers={"X-TeamUp-Discussion-Id": disc_timeout},
        )
        self.assertEqual(status, 409)
        self.assertEqual(prop_err["code"], "discussion_dispatch_locked")

        status, tel = self._request("GET", "/api/telemetry/summary?window_hours=24")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(tel["summary"]["kpis"]["leadTimeoutCount"], 1)

        # Out-of-order concurrent turn: slow unlock MUST reconcile to newer lock
        entered_slow = threading.Event()
        release_slow = threading.Event()

        def _racy_discusser(prompt: str, ctx: dict[str, object]) -> dict[str, object]:
            if "可以派工" in prompt:
                entered_slow.set()
                release_slow.wait(timeout=3.0)
                return {"reply": "好的，准备派工", "readyToDispatch": True}
            return {"reply": "收到，暂停派工", "readyToDispatch": False}

        self.app.lead_request_budget_sec = 5.0
        self.app.lead_discusser = _racy_discusser
        disc_race = "disc-race-reconcile"
        slow_out: list[tuple[int, dict[str, object]]] = []

        def _run_slow() -> None:
            slow_out.append(self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": "重构调度器，现在可以派工"}],
                "project_id": self.project["project_id"],
                "discussion_id": disc_race,
            }))

        th = threading.Thread(target=_run_slow, daemon=True)
        th.start()
        self.assertTrue(entered_slow.wait(timeout=3.0))

        # Newer request locks the discussion while slow request is still in-flight
        status_fast, body_fast = self._request("POST", "/api/lead/discuss", {
            "messages": [
                {"role": "user", "content": "重构调度器，现在可以派工"},
                {"role": "user", "content": "等等，先别派工"},
            ],
            "project_id": self.project["project_id"],
            "discussion_id": disc_race,
        })
        self.assertEqual(status_fast, 200)
        self.assertTrue(body_fast["discussion"]["discussionState"]["dispatchLocked"])

        release_slow.set()
        th.join(timeout=5.0)
        self.assertEqual(len(slow_out), 1)
        status_slow, body_slow = slow_out[0]
        self.assertEqual(status_slow, 200)
        self.assertTrue(body_slow["discussion"]["discussionState"]["dispatchLocked"])
        self.assertFalse(body_slow["discussion"]["readyToDispatch"])
        self.assertIsNone(body_slow["discussion"]["dispatchDraft"])
        self.assertTrue(any("较新讨论状态" in w for w in body_slow["discussion"]["warnings"]))

    def test_bakeoff_propose_snapshot_and_readonly_summary_filtering(self) -> None:
        self.app.enable_local_lead_cli = False
        repo_dir = self.root / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)

        # Reject bakeoff with wildcard paths
        status, err = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：缓存策略",
            "taskKind": "bakeoff",
            "plan": {"dsh": "方案1", "opencode": "方案2", "codex": "主控汇总"},
        })
        self.assertEqual(status, 400)
        self.assertEqual(err["code"], "invalid_bakeoff_paths")

        # Create valid bakeoff run with 2 isolated proposal files
        dsh_path = "docs/proposals/bakeoff-aabbccdd-dsh.md"
        oc_path = "docs/proposals/bakeoff-aabbccdd-opencode.md"
        status, bo_prop = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：缓存策略",
            "scope": "多端独立比稿",
            "taskKind": "bakeoff",
            "plan": {
                "dsh": f"写入 {dsh_path}",
                "opencode": f"写入 {oc_path}",
                "codex": "主控汇总各端独立比稿产出、对比权衡并提交人审",
            },
            "exclusivePaths": {
                "dsh": [dsh_path],
                "opencode": [oc_path],
            },
        })
        self.assertEqual(status, 200)
        bo_ref = bo_prop["taskRef"]

        # Snapshot projects task.bakeoff.enabled == True (unlocks chatBakeoffBtn)
        status, snap = self._request("GET", f"/api/snapshot?task_ref={bo_ref}")
        self.assertEqual(status, 200)
        self.assertTrue(snap["task"]["bakeoff"]["enabled"])
        self.assertEqual(sorted(snap["task"]["bakeoff"]["participants"]), ["dsh", "opencode"])

        # Non-bakeoff task rejected with 409 not_a_bakeoff_task
        normal_run = self.store.create_run(
            project_id=self.project["project_id"],
            title="Normal Task",
            base_commit="a" * 40,
            cards=[_card("n1", path="n1.py")],
        )
        status, err = self._request("POST", "/api/lead/bakeoff-summary", {"task_ref": normal_run["taskRef"]})
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "not_a_bakeoff_task")

        # Complete both bakeoff cards with stub diffs (including an out-of-scope file that MUST be filtered)
        self.app.runtime.diffs_by_commit["1" * 40] = [
            {"path": dsh_path, "status": "added", "unified": "+# DSH 方案\n+## 风险与验证\n+- 灰度回滚\n", "truncated": False},
            {"path": "secret_out_of_scope.py", "status": "modified", "unified": "+# MUST NOT LEAK\n", "truncated": False},
        ]
        self.app.runtime.diffs_by_commit["2" * 40] = [
            {"path": oc_path, "status": "added", "unified": "+# OpenCode 方案\n+## 架构设计\n+- 轻量缓存\n", "truncated": False},
        ]
        j1 = self.store.claim_next_dispatch(available_roles={"dsh"})
        j2 = self.store.claim_next_dispatch(available_roles={"opencode"})
        self.assertIsNotNone(j1)
        self.assertIsNotNone(j2)
        self.store.finish_dispatch(j1["dispatchId"], passed=True, commit_sha="1" * 40)
        self.store.finish_dispatch(j2["dispatchId"], passed=True, commit_sha="2" * 40)

        status, syn = self._request("POST", "/api/lead/bakeoff-summary", {
            "task_ref": bo_ref,
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(status, 200)
        self.assertTrue(syn["ok"])
        bo = syn["bakeoff"]
        self.assertEqual(set(bo["participants"]), {"dsh", "opencode"})
        self.assertIn(bo["recommendedRole"], ("dsh", "opencode"))
        self.assertTrue(syn["event"]["id"])
        all_files = [f for item in bo["comparison"] for f in (item.get("files") or [])]
        self.assertIn(dsh_path, all_files)
        self.assertIn(oc_path, all_files)
        self.assertNotIn("secret_out_of_scope.py", all_files)

    def test_adversarial_review_regressions_spoof_transition_filter_and_mix(self) -> None:
        self.app.enable_local_lead_cli = False

        # 1. Spoofing client_state={"dispatchLocked": False} cannot bypass Turn-0 lock
        disc_spoof = "disc-spoof-01"
        status, rs = self._request("POST", "/api/lead/discuss", {
            "messages": [
                {"role": "user", "content": "先别派工，先比较方案A和方案B"},
                {"role": "user", "content": "请展开说明方案A的优缺点"},
            ],
            "project_id": self.project["project_id"],
            "discussion_id": disc_spoof,
            "discussion_state": {"dispatchLocked": False, "constraints": [], "pinnedGoal": ""},
        })
        self.assertEqual(status, 200)
        self.assertTrue(rs["discussion"]["discussionState"]["dispatchLocked"])
        self.assertFalse(rs["discussion"]["readyToDispatch"])
        self.assertIsNone(rs["discussion"]["dispatchDraft"])
        self.assertNotIn("直接「发起比稿」", rs["discussion"]["reply"])

        # 2. Locking on draft (task_ref="") then unlocking on live task_ref clears lock (no deadlock)
        live_run = self.store.create_run(
            project_id=self.project["project_id"],
            title="Transition Run",
            base_commit="a" * 40,
            cards=[_card("t1", path="t1.py")],
        )
        status, ru = self._request("POST", "/api/lead/discuss", {
            "messages": [
                {"role": "user", "content": "先别派工，先比较方案A和方案B"},
                {"role": "user", "content": "现在可以派工，按方案A推进"},
            ],
            "project_id": self.project["project_id"],
            "task_ref": live_run["taskRef"],
            "discussion_id": disc_spoof,
        })
        self.assertEqual(status, 200)
        self.assertFalse(ru["discussion"]["discussionState"]["dispatchLocked"])
        self.store.cancel_run(live_run["taskRef"])
        # Unlock succeeded; propose with mixed explicit + implicit wildcard succeeds and preserves real codex coding card
        status, prop = self._request(
            "POST", "/api/drafts/propose",
            {
                "projectId": self.project["project_id"],
                "title": "Mixed Paths & Real Codex Card",
                "leadRole": "codex",
                "plan": {
                    "dsh": "重构 src/a.py",
                    "codex": "实现核心状态机并发锁",
                    "kimicode": "补充前端交互",
                },
                "exclusivePaths": {"dsh": ["src/a.py"]},
            },
            extra_headers={"X-TeamUp-Discussion-Id": disc_spoof},
        )
        self.assertEqual(status, 200)
        det = self.store.get_run_detail(prop["taskRef"])
        self.assertEqual([c["cardId"] for c in det["cards"]], ["card-dsh", "card-codex", "card-kimicode"])
        self.assertIn("card-dsh", det["cards"][1]["dependsOn"])
        self.assertIn("card-codex", det["cards"][2]["dependsOn"])
        self.store.cancel_run(prop["taskRef"])

        # 3. Derived first_turn_sig on two different projects does not cause cross-project 409
        for proj_obj in (self.project, self.project2):
            st_d, rd = self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": "优化登录页响应速度"}],
                "project_id": proj_obj["project_id"],
            })
            self.assertEqual(st_d, 200)
            sig = rd["discussion"]["discussionState"]["discussionId"]
            st_p, _ = self._request(
                "POST", "/api/drafts/propose",
                {"projectId": proj_obj["project_id"], "title": "Derived OK", "plan": {"dsh": "优化"}, "exclusivePaths": {"dsh": ["login.py"]}},
                extra_headers={"X-TeamUp-Discussion-Id": sig},
            )
            self.assertEqual(st_p, 200)

        # 4. Frontend/design prompt never suggests unexecutable kimiwork and keeps >= 2 roles for bakeoff
        status, rfe = self._request("POST", "/api/lead/discuss", {
            "messages": [{"role": "user", "content": "设计前端登录弹窗样式和文案规范"}],
            "mode": "discuss",
            "lead_role": "codex",
            "project_id": self.project["project_id"],
            "discussion_id": "disc-fe-roles",
        })
        self.assertEqual(status, 200)
        sroles = rfe["discussion"]["suggestedRoles"]
        self.assertNotIn("kimiwork", sroles)
        self.assertGreaterEqual(len(sroles), 2)
        self.assertTrue(all(r in SUPPORTED_ROLES for r in sroles))

        # 5. Bakeoff path bypass ("./*" and "./") and unsupported participant ("kimiwork") fail closed with 400
        status, err_dot = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：绕过测试",
            "taskKind": "bakeoff",
            "plan": {"dsh": "a", "opencode": "b"},
            "exclusivePaths": {"dsh": ["./*"], "opencode": ["docs/proposals/bakeoff-11112222-opencode.md"]},
        })
        self.assertEqual(status, 400)
        self.assertIn(err_dot["code"], ("invalid_bakeoff_paths", "invalid_cli_write_paths"))

        status, err_root = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：根目录绕过测试",
            "taskKind": "bakeoff",
            "plan": {"dsh": "a", "opencode": "b"},
            "exclusivePaths": {"dsh": ["./"], "opencode": ["docs/proposals/bakeoff-11112222-opencode.md"]},
        })
        self.assertEqual(status, 400)
        self.assertEqual(err_root["code"], "invalid_bakeoff_paths")

        status, err_kw = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：无效端",
            "taskKind": "bakeoff",
            "plan": {"unknown_role": "a", "kimicode": "b"},
            "exclusivePaths": {
                "unknown_role": ["docs/proposals/bakeoff-11112222-unknown.md"],
                "kimicode": ["docs/proposals/bakeoff-11112222-kimicode.md"],
            },
        })
        self.assertEqual(status, 400)
        self.assertEqual(err_kw["code"], "invalid_bakeoff_participants")

    def test_codex_r1_review_regressions_atomic_lock_session_gen_order_sse_stale_utf8(self) -> None:
        from unittest.mock import patch
        from teamupd.runtime import LocalWorktreeRuntime, _path_within_allowed, _run_git

        self.app.enable_local_lead_cli = False

        # P1-1: TOCTOU between unlock pre-check and resolve_head_commit -> atomic check inside create_run blocks it
        disc_toctou = "disc-toctou-atomic"
        st1, _ = self._request("POST", "/api/lead/discuss", {
            "messages": [{"role": "user", "content": "准备重构调度器"}],
            "project_id": self.project["project_id"],
            "discussion_id": disc_toctou,
        })
        self.assertEqual(st1, 200)

        entered_git = threading.Event()
        release_git = threading.Event()
        orig_resolve = self.app.runtime.resolve_head_commit

        def _blocking_resolve(repo_path: Path) -> str:
            entered_git.set()
            release_git.wait(timeout=4.0)
            return orig_resolve(repo_path)

        propose_out: list[tuple[int, dict[str, object]]] = []
        self.app.runtime.resolve_head_commit = _blocking_resolve  # type: ignore[method-assign]
        try:
            th = threading.Thread(
                target=lambda: propose_out.append(self._request(
                    "POST", "/api/drafts/propose",
                    {"projectId": self.project["project_id"], "title": "TOCTOU Run", "plan": {"dsh": "后端"}},
                    extra_headers={"X-TeamUp-Discussion-Id": disc_toctou},
                )),
                daemon=True,
            )
            th.start()
            self.assertTrue(entered_git.wait(timeout=3.0))

            # Lock the discussion while propose is blocked inside resolve_head_commit
            st_lock, body_lock = self._request("POST", "/api/lead/discuss", {
                "messages": [
                    {"role": "user", "content": "准备重构调度器"},
                    {"role": "user", "content": "先别派工"},
                ],
                "project_id": self.project["project_id"],
                "discussion_id": disc_toctou,
            })
            self.assertEqual(st_lock, 200)
            self.assertTrue(body_lock["discussion"]["discussionState"]["dispatchLocked"])

            release_git.set()
            th.join(timeout=5.0)
        finally:
            self.app.runtime.resolve_head_commit = orig_resolve  # type: ignore[method-assign]

        self.assertEqual(len(propose_out), 1)
        self.assertEqual(propose_out[0][0], 409)
        self.assertEqual(propose_out[0][1]["code"], "discussion_dispatch_locked")
        # Confirm ZERO runs were created for TOCTOU Run
        self.assertEqual(self.store.list_runs(project_id=self.project["project_id"]), [])

        # P2-1: SSE initial event: discussion_states emits a bare JSON array for applyDiscussionSnapshots
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "GET",
                f"/api/events?stream=1&since=0&project_id={self.project['project_id']}",
                headers={"Origin": f"http://127.0.0.1:{self.port}"},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            sse_buf = b""
            while b"event: discussion_states\n" not in sse_buf or sse_buf.count(b"\n\n") < 2:
                chunk = resp.read1(4096)
                if not chunk:
                    break
                sse_buf += chunk
            frames = sse_buf.decode("utf-8", errors="replace").split("\n\n")
            ds_frames = [f for f in frames if "event: discussion_states" in f]
            self.assertEqual(len(ds_frames), 1)
            data_line = next(ln for ln in ds_frames[0].splitlines() if ln.startswith("data:"))
            parsed_ds = json.loads(data_line[5:].strip())
            self.assertIsInstance(parsed_ds, list)
            self.assertTrue(any(d.get("discussionId") == disc_toctou and d["discussionState"]["dispatchLocked"] for d in parsed_ds))
        finally:
            conn.close()

        # P1-2a: Superseded slow reply MUST strip readyToDispatch & drafts even when latest turn is unlocked
        entered_a = threading.Event()
        release_a = threading.Event()

        def _slow_first(prompt: str, ctx: dict[str, object]) -> dict[str, object]:
            if "LEGACY-AUDIT-OUTPUT" not in prompt:
                entered_a.set()
                release_a.wait(timeout=3.0)
                return {"reply": "旧草案回复", "readyToDispatch": True}
            return {"reply": "含新约束回复", "readyToDispatch": True}

        self.app.lead_discusser = _slow_first
        disc_sup = "disc-superseded-draft"
        slow_res: list[tuple[int, dict[str, object]]] = []
        th_a = threading.Thread(
            target=lambda: slow_res.append(self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": "重构日志模块，现在可以派工"}],
                "project_id": self.project["project_id"],
                "discussion_id": disc_sup,
            })),
            daemon=True,
        )
        th_a.start()
        self.assertTrue(entered_a.wait(timeout=3.0))

        st_b, body_b = self._request("POST", "/api/lead/discuss", {
            "messages": [
                {"role": "user", "content": "重构日志模块，现在可以派工"},
                {"role": "user", "content": "必须保留 LEGACY-AUDIT-OUTPUT，现在可以派工"},
            ],
            "project_id": self.project["project_id"],
            "discussion_id": disc_sup,
        })
        self.assertEqual(st_b, 200)
        self.assertTrue(body_b["discussion"]["readyToDispatch"])

        release_a.set()
        th_a.join(timeout=5.0)
        self.assertEqual(slow_res[0][0], 200)
        stale_disc = slow_res[0][1]["discussion"]
        self.assertFalse(stale_disc["readyToDispatch"])
        self.assertFalse(stale_disc["bakeoffSuggested"])
        self.assertIsNone(stale_disc["dispatchDraft"])
        self.assertIsNone(stale_disc["bakeoffDraft"])

        # P1-2b: Late Antigravity local CLI reply MUST NOT overwrite newer session-B in cache
        self.app.lead_discusser = None
        self.app.enable_local_lead_cli = True
        entered_cli_a = threading.Event()
        release_cli_a = threading.Event()
        seen_resume_sids: list[str] = []

        def _mock_local_cli(controller: str, prompt_text: str, **kwargs: object) -> tuple[dict[str, object] | None, str]:
            seen_resume_sids.append(str(kwargs.get("resume_session_id") or ""))
            if "TURN_A_SLOW" in prompt_text:
                entered_cli_a.set()
                release_cli_a.wait(timeout=3.0)
                return {"reply": "resp-A", "_capturedSessionId": "session-A-0001"}, ""
            if "TURN_B_FAST" in prompt_text:
                return {"reply": "resp-B", "_capturedSessionId": "session-B-0002"}, ""
            return {"reply": "resp-C", "_capturedSessionId": "session-C-0003"}, ""

        disc_sess = "disc-sess-gen"
        with patch.object(self.app, "lead_cli_pins", return_value={"antigravity": {"path": "agy.exe", "sha256": "0" * 64}}), \
             patch("trisession.lead_router._run_local_lead_cli", side_effect=_mock_local_cli):
            out_a: list[tuple[int, dict[str, object]]] = []
            th_ca = threading.Thread(
                target=lambda: out_a.append(self._request("POST", "/api/lead/discuss", {
                    "messages": [{"role": "user", "content": "目标：验证缓存代际"}, {"role": "user", "content": "TURN_A_SLOW"}],
                    "lead_role": "antigravity",
                    "project_id": self.project["project_id"],
                    "discussion_id": disc_sess,
                })),
                daemon=True,
            )
            th_ca.start()
            self.assertTrue(entered_cli_a.wait(timeout=3.0))

            st_cb, _ = self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": "目标：验证缓存代际"}, {"role": "user", "content": "TURN_B_FAST"}],
                "lead_role": "antigravity",
                "project_id": self.project["project_id"],
                "discussion_id": disc_sess,
            })
            self.assertEqual(st_cb, 200)
            release_cli_a.set()
            th_ca.join(timeout=5.0)
            self.assertEqual(out_a[0][0], 200)

            st_cc, _ = self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": "目标：验证缓存代际"}, {"role": "user", "content": "TURN_C_CHECK"}],
                "lead_role": "antigravity",
                "project_id": self.project["project_id"],
                "discussion_id": disc_sess,
            })
            self.assertEqual(st_cc, 200)
        self.assertEqual(seen_resume_sids[-1], "session-B-0002")
        self.app.enable_local_lead_cli = False

        # P1-3: Mixed wildcard-first order works for BOTH dict plan AND list plan, while explicit overlap still 409s
        st_wf, body_wf = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "Wildcard First Dict",
            "plan": {"opencode": "通用重构", "zcode": "更新示例文档"},
            "exclusivePaths": {"zcode": ["docs/example.md"]},
        })
        self.assertEqual(st_wf, 200)
        det_wf = self.store.get_run_detail(body_wf["taskRef"])
        self.assertEqual([c["cardId"] for c in det_wf["cards"]], ["card-opencode", "card-zcode"])
        self.assertEqual(det_wf["cards"][1]["dependsOn"], ["card-opencode"])
        self.store.cancel_run(body_wf["taskRef"])

        st_wl, body_wl = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "Wildcard First List",
            "plan": [
                {"participant": "opencode", "task_role": "通用重构"},
                {"participant": "zcode", "task_role": "更新文档", "exclusive_paths": ["docs/example.md"]},
            ],
        })
        self.assertEqual(st_wl, 200)
        det_wl = self.store.get_run_detail(body_wl["taskRef"])
        self.assertEqual(det_wl["cards"][1]["dependsOn"], ["card-1"])
        self.store.cancel_run(body_wl["taskRef"])

        st_ov, body_ov = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "Explicit Overlap Still Fails",
            "plan": {"dsh": "改 A", "opencode": "也改 A"},
            "exclusivePaths": {"dsh": ["src/a.py"], "opencode": ["src/a.py"]},
        })
        self.assertEqual(st_ov, 409)
        self.assertEqual(body_ov["code"], "cli_write_paths_overlap")

        # P2-2: Stale (>60s TTL) cached quota is marked cache.stale=True and ignored by live_lead_quotas()
        with self.app.quota_bridge._lock:
            self.app.quota_bridge._quota_cache = {
                "ok": True,
                "bindings": {"codex": "pool-codex"},
                "pools": {"pool-codex": {"stale": False, "subPools": [{"name": "5小时", "remainingRatio": 0.0}]}},
                "cache": {"stale": False},
            }
            self.app.quota_bridge._quota_ts = time.monotonic() - 3600.0
            self.app.quota_bridge._quota_refreshing = True  # block bg refresh so stale copy is tested directly
        try:
            self.assertEqual(self.app.live_lead_quotas(), {})
        finally:
            with self.app.quota_bridge._lock:
                self.app.quota_bridge._quota_cache = None
                self.app.quota_bridge._quota_ts = 0.0
                self.app.quota_bridge._quota_refreshing = False

        # P2-3: Real Git read_diff with Chinese filename under default core.quotepath=true + _path_within_allowed
        real_repo = self.root / "utf8_repo"
        real_repo.mkdir(parents=True, exist_ok=True)
        _run_git(real_repo, "init")
        _run_git(real_repo, "config", "user.email", "test@local")
        _run_git(real_repo, "config", "user.name", "Test")
        (real_repo / "README.md").write_text("init\n", encoding="utf-8")
        _run_git(real_repo, "add", "README.md")
        _run_git(real_repo, "commit", "-m", "init")
        base_sha = _run_git(real_repo, "rev-parse", "HEAD").stdout.strip()

        (real_repo / "docs").mkdir(exist_ok=True)
        (real_repo / "docs" / "方案.md").write_text("# 中文比稿方案\n- 关键权衡\n", encoding="utf-8")
        (real_repo / "outside").mkdir(exist_ok=True)
        (real_repo / "outside" / "越界.md").write_text("# 越界文件\n", encoding="utf-8")
        _run_git(real_repo, "add", ".")
        _run_git(real_repo, "commit", "-m", "add utf8 docs")
        head_sha = _run_git(real_repo, "rev-parse", "HEAD").stdout.strip()

        rt = LocalWorktreeRuntime()
        diff_res = rt.read_diff(real_repo, base_sha, head_sha)
        by_path = {f["path"]: f for f in diff_res["files"]}
        self.assertIn("docs/方案.md", by_path)
        self.assertIn("中文比稿方案", by_path["docs/方案.md"]["unified"])
        self.assertTrue(_path_within_allowed("docs/方案.md", ["docs/"]))
        self.assertFalse(_path_within_allowed("outside/越界.md", ["docs/"]))

    def test_codex_r2_regressions_stale_seq_bakeoff_isolation_and_gen_cap(self) -> None:
        self.app.enable_local_lead_cli = False

        # P1-1: Pause Turn 1 AFTER real finalize_discussion_state SELECT; Turn 2 advances to seq=2;
        # submitting Turn 1's draft with X-TeamUp-Discussion-Seq: 1 MUST fail with 409 discussion_state_stale
        # on BOTH Web (/api/drafts/propose) and CLI (/api/cli/dispatch), while seq=2 succeeds.
        disc_stale = "disc-post-select-stale"
        paused_after_select = threading.Event()
        release_turn1 = threading.Event()
        orig_finalize = self.app.store.finalize_discussion_state

        def _pause_turn1_finalize(**kwargs: object):
            res = orig_finalize(**kwargs)
            if kwargs.get("discussion_id") == disc_stale and kwargs.get("ingress_seq") == 1:
                paused_after_select.set()
                release_turn1.wait(timeout=4.0)
            return res

        t1_out: list[tuple[int, dict[str, object]]] = []
        self.app.store.finalize_discussion_state = _pause_turn1_finalize  # type: ignore[method-assign]
        try:
            th1 = threading.Thread(
                target=lambda: t1_out.append(self._request("POST", "/api/lead/discuss", {
                    "messages": [{"role": "user", "content": "重构审计模块，现在可以派工"}],
                    "project_id": self.project["project_id"],
                    "discussion_id": disc_stale,
                })),
                daemon=True,
            )
            th1.start()
            self.assertTrue(paused_after_select.wait(timeout=3.0))

            st2, r2 = self._request("POST", "/api/lead/discuss", {
                "messages": [
                    {"role": "user", "content": "重构审计模块，现在可以派工"},
                    {"role": "user", "content": "必须保留 LEGACY-AUDIT-OUTPUT，现在可以派工"},
                ],
                "project_id": self.project["project_id"],
                "discussion_id": disc_stale,
            })
            self.assertEqual(st2, 200)
            self.assertEqual(r2["discussion"]["discussionState"]["stateSeq"], 2)

            release_turn1.set()
            th1.join(timeout=5.0)
        finally:
            self.app.store.finalize_discussion_state = orig_finalize  # type: ignore[method-assign]

        self.assertEqual(t1_out[0][0], 200)
        t1_seq = t1_out[0][1]["discussion"]["discussionState"]["stateSeq"]
        self.assertEqual(t1_seq, 1)

        # Web propose with stale seq=1 MUST fail closed with 409 discussion_state_stale
        st_stale_web, body_stale_web = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "Stale Draft", "plan": {"dsh": "后端"}},
            extra_headers={"X-TeamUp-Discussion-Id": disc_stale, "X-TeamUp-Discussion-Seq": str(t1_seq)},
        )
        self.assertEqual(st_stale_web, 409)
        self.assertEqual(body_stale_web["code"], "discussion_state_stale")

        # CLI dispatch with stale seq=1 MUST also fail closed with 409 discussion_state_stale
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            cli_payload = json.dumps({
                "projectId": self.project["project_id"],
                "title": "Stale CLI Dispatch",
                "discussionId": disc_stale,
                "discussionStateSeq": t1_seq,
                "cards": [_card("cli1", role="dsh", path="src/cli1.py")],
            }).encode("utf-8")
            conn.request("POST", "/api/cli/dispatch", body=cli_payload, headers={
                "Content-Type": "application/json",
                "X-TeamUp-CLI-Token": self.app.cli_token,
            })
            resp = conn.getresponse()
            cli_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 409)
            self.assertEqual(cli_body["code"], "discussion_state_stale")
        finally:
            conn.close()

        self.assertEqual(self.store.list_runs(project_id=self.project["project_id"]), [])

        # Submitting with current seq=2 succeeds
        st_fresh, body_fresh = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "Fresh Draft", "plan": {"dsh": "后端"}},
            extra_headers={"X-TeamUp-Discussion-Id": disc_stale, "X-TeamUp-Discussion-Seq": "2"},
        )
        self.assertEqual(st_fresh, 200)
        self.store.cancel_run(body_fresh["taskRef"])

        # P1-2: Bakeoff rejects dependsOn smuggling and overlapping paths independently of normal DAG rules
        st_dep, body_dep = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：依赖走私测试",
            "taskKind": "bakeoff",
            "cards": [
                {"cardId": "card-dsh", "title": "dsh", "summary": "a", "paths": ["docs/p.md"], "eligibleRoles": ["dsh"]},
                {"cardId": "card-opencode", "title": "oc", "summary": "b", "paths": ["docs/p.md"], "eligibleRoles": ["opencode"], "dependsOn": ["card-dsh"]},
            ],
        })
        self.assertEqual(st_dep, 400)
        self.assertEqual(body_dep["code"], "invalid_bakeoff_dependencies")

        st_ov, body_ov = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "title": "比稿：路径重叠测试",
            "taskKind": "bakeoff",
            "cards": [
                {"cardId": "card-dsh", "title": "dsh", "summary": "a", "paths": ["docs/"], "eligibleRoles": ["dsh"]},
                {"cardId": "card-opencode", "title": "oc", "summary": "b", "paths": ["docs/p.md"], "eligibleRoles": ["opencode"]},
            ],
        })
        self.assertEqual(st_ov, 409)
        self.assertEqual(body_ov["code"], "bakeoff_write_paths_overlap")

        # P2: _lead_session_gen stays bounded <= 128 across 135 distinct discussions while preserving in-flight keys
        entered_inf = threading.Event()
        release_inf = threading.Event()

        def _inf_discusser(prompt: str, ctx: dict[str, object]) -> dict[str, object]:
            if "INFLIGHT_HOLD" in prompt:
                entered_inf.set()
                release_inf.wait(timeout=30.0)
            return {"reply": "ok", "readyToDispatch": True}

        self.app.lead_discusser = _inf_discusser
        inf_out: list[tuple[int, dict[str, object]]] = []
        th_inf = threading.Thread(
            target=lambda: inf_out.append(self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": "INFLIGHT_HOLD"}],
                "project_id": self.project["project_id"],
                "discussion_id": "disc-inflight-pinned",
            })),
            daemon=True,
        )
        th_inf.start()
        self.assertTrue(entered_inf.wait(timeout=3.0))

        for i in range(135):
            st_i, _ = self._request("POST", "/api/lead/discuss", {
                "messages": [{"role": "user", "content": f"讨论主题 {i}"}],
                "project_id": self.project["project_id"],
                "discussion_id": f"disc-cap-{i:03d}",
            })
            self.assertEqual(st_i, 200)

        inf_key = (self.project["project_id"], "", "disc-inflight-pinned", "discuss", "codex")
        with self.app._lead_session_lock:
            self.assertIn(inf_key, self.app._lead_session_gen)
            self.assertLessEqual(len(self.app._lead_session_gen), 129)

        release_inf.set()
        th_inf.join(timeout=5.0)
        self.assertEqual(inf_out[0][0], 200)
        with self.app._lead_session_lock:
            self.assertLessEqual(len(self.app._lead_session_gen), 128)
            self.assertEqual(self.app._lead_session_inflight, {})

    def test_codex_r3_regressions_js_stale_seq_cli_bakeoff_and_unknown_source(self) -> None:
        import subprocess

        self.app.enable_local_lead_cli = False

        def _cli_post(payload: dict[str, object], extra_headers: dict[str, str] | None = None) -> tuple[int, dict[str, object]]:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                hdrs = {
                    "Content-Type": "application/json",
                    "X-TeamUp-CLI-Token": self.app.cli_token,
                }
                if extra_headers:
                    hdrs.update(extra_headers)
                conn.request("POST", "/api/cli/dispatch", body=json.dumps(payload).encode("utf-8"), headers=hdrs)
                resp = conn.getresponse()
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        # P1-2: CLI bakeoff enforces distinct participants & zero dependsOn in BOTH dryRun and real commit
        same_role_spec = {
            "title": "CLI Single-Role Bakeoff",
            "bakeoff": {"enabled": True},
            "cards": [
                _card("b1", role="dsh", path="docs/proposals/a.md"),
                _card("b2", role="dsh", path="docs/proposals/b.md"),
            ],
        }
        for dry_flag in (True, False):
            st, body = _cli_post({"projectId": self.project["project_id"], "dryRun": dry_flag, "spec": same_role_spec})
            self.assertEqual(st, 400, f"dryRun={dry_flag} body={body}")
            self.assertEqual(body["code"], "invalid_bakeoff_participants")

        dep_bakeoff_spec = {
            "title": "CLI Dependent Bakeoff",
            "bakeoff": {"enabled": True},
            "cards": [
                _card("b1", role="dsh", path="docs/proposals/a.md"),
                {**_card("b2", role="opencode", path="docs/proposals/b.md"), "dependsOn": ["b1"]},
            ],
        }
        for dry_flag in (True, False):
            st, body = _cli_post({"projectId": self.project["project_id"], "dryRun": dry_flag, "spec": dep_bakeoff_spec})
            self.assertEqual(st, 400, f"dryRun={dry_flag} body={body}")
            self.assertEqual(body["code"], "invalid_bakeoff_dependencies")

        # R4 P1: Top-level taskKind='bakeoff' matches identically between dryRun and real commit (valid, invalid, conflicting)
        top_invalid_cards = [
            _card("tb1", role="dsh", path="docs/proposals/tb1.md"),
            _card("tb2", role="dsh", path="docs/proposals/tb2.md"),
        ]
        for dry_flag in (True, False):
            st, body = _cli_post({
                "projectId": self.project["project_id"],
                "taskKind": "bakeoff",
                "dryRun": dry_flag,
                "cards": top_invalid_cards,
            })
            self.assertEqual(st, 400, f"top invalid dryRun={dry_flag} body={body}")
            self.assertEqual(body["code"], "invalid_bakeoff_participants")

        (self.root / "repo").mkdir(parents=True, exist_ok=True)
        top_valid_cards = [
            _card("tv1", role="dsh", path="docs/proposals/tv1.md"),
            _card("tv2", role="opencode", path="docs/proposals/tv2.md"),
        ]
        st_tdry, body_tdry = _cli_post({
            "projectId": self.project["project_id"],
            "taskKind": "bakeoff",
            "dryRun": True,
            "cards": top_valid_cards,
        })
        self.assertEqual(st_tdry, 200, body_tdry)
        st_tcom, body_tcom = _cli_post({
            "projectId": self.project["project_id"],
            "taskKind": "bakeoff",
            "dryRun": False,
            "cards": top_valid_cards,
        })
        self.assertEqual(st_tcom, 200, body_tcom)
        tv_ref = body_tcom["taskRef"]
        tv_detail = self.store.get_run_detail(tv_ref)
        self.assertTrue(tv_detail["bakeoff"]["enabled"])
        st_tsyn, body_tsyn = self._request("POST", "/api/lead/bakeoff-summary", {"task_ref": tv_ref})
        self.assertEqual(st_tsyn, 200, body_tsyn)
        self.assertEqual(set(body_tsyn["bakeoff"]["participants"]), {"dsh", "opencode"})
        self.store.cancel_run(tv_ref)

        for conflict_payload in (
            {"projectId": self.project["project_id"], "taskKind": "bakeoff", "spec": {"taskKind": "dispatch"}, "cards": top_valid_cards},
            {"projectId": self.project["project_id"], "taskKind": "bakeoff", "spec": {"bakeoff": {"enabled": False}}, "cards": top_valid_cards},
            {"projectId": self.project["project_id"], "taskKind": "dispatch", "spec": {"bakeoff": {"enabled": True}}, "cards": top_valid_cards},
        ):
            for dry_flag in (True, False):
                st_c, body_c = _cli_post({**conflict_payload, "dryRun": dry_flag})
                self.assertEqual(st_c, 400, f"conflict dryRun={dry_flag} body={body_c}")
                self.assertEqual(body_c["code"], "conflicting_task_kind")

        # P2: Unknown source discussion with positive Seq -> 409 discussion_state_stale;
        # scope-only with Seq -> 400 invalid_discussion_id;
        # known source + unpersisted child scope + matching Seq -> 200 ok.
        st_unk, body_unk = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "Unknown Source", "plan": {"dsh": "后端"}},
            extra_headers={"X-TeamUp-Discussion-Id": "disc-never-existed", "X-TeamUp-Discussion-Seq": "2"},
        )
        self.assertEqual(st_unk, 409)
        self.assertEqual(body_unk["code"], "discussion_state_stale")

        st_sc_only, body_sc_only = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "Scope Only Seq", "plan": {"dsh": "后端"}},
            extra_headers={"X-TeamUp-Discussion-Scope": "disc-only-scope", "X-TeamUp-Discussion-Seq": "1"},
        )
        self.assertEqual(st_sc_only, 400)
        self.assertEqual(body_sc_only["code"], "invalid_discussion_id")

        disc_known = "disc-known-src-r3"
        st_d1, r_d1 = self._request("POST", "/api/lead/discuss", {
            "messages": [{"role": "user", "content": "实现缓存模块，现在可以派工"}],
            "project_id": self.project["project_id"],
            "discussion_id": disc_known,
        })
        self.assertEqual(st_d1, 200)
        self.assertEqual(r_d1["discussion"]["discussionState"]["stateSeq"], 1)

        st_child_ok, body_child_ok = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "Known Source + Fresh Child Scope", "plan": {"dsh": "后端"}},
            extra_headers={
                "X-TeamUp-Discussion-Id": disc_known,
                "X-TeamUp-Discussion-Scope": "disc-child-unpersisted-01",
                "X-TeamUp-Discussion-Seq": "1",
            },
        )
        self.assertEqual(st_child_ok, 200)
        self.store.cancel_run(body_child_ok["taskRef"])

        # P1-1: Real workbench.js stale response handling via Node.js -> late seq=1 response keeps stateSeq=1 & blocked
        # even when seq=2 already applied, and submitting with child scope fails with 409 discussion_state_stale.
        st_d2, r_d2 = self._request("POST", "/api/lead/discuss", {
            "messages": [
                {"role": "user", "content": "实现缓存模块，现在可以派工"},
                {"role": "user", "content": "必须保留 LEGACY-AUDIT-OUTPUT，现在可以派工"},
            ],
            "project_id": self.project["project_id"],
            "discussion_id": disc_known,
        })
        self.assertEqual(st_d2, 200)
        self.assertEqual(r_d2["discussion"]["discussionState"]["stateSeq"], 2)

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        # Extract real applyDiscussionStateToTask function and verify late seq=1 response projection
        start_fn = wb_src.index("function applyDiscussionStateToTask(")
        end_fn = wb_src.index("\n  function ", start_fn + 1)
        fn_src = wb_src[start_fn:end_fn]
        # Verify workbench.js response handler preserves responseStateSeq and computes isStaleResponse
        self.assertIn("const responseStateSeq =", wb_src)
        self.assertIn("const isStaleResponse =", wb_src)
        self.assertIn("stateSeq: responseStateSeq,", wb_src)

        node_script = (
            fn_src + "\n"
            "const disc1 = " + json.dumps(r_d1["discussion"], ensure_ascii=False) + ";\n"
            "const disc2 = " + json.dumps(r_d2["discussion"], ensure_ascii=False) + ";\n"
            "const sentTask = { id: 't1', discussionId: disc1.discussionState.discussionId, discussionStates: {}, discussionState: null, events: [] };\n"
            "applyDiscussionStateToTask(sentTask, disc2.discussionState, { discussionId: disc2.discussionState.discussionId, stateSeq: disc2.discussionState.stateSeq });\n"
            "const incomingDiscState = disc1.discussionState;\n"
            "const responseStateSeq = Number.isInteger(incomingDiscState.stateSeq) && incomingDiscState.stateSeq > 0 ? incomingDiscState.stateSeq : 0;\n"
            "const appliedDiscState = applyDiscussionStateToTask(sentTask, incomingDiscState, { discussionId: incomingDiscState.discussionId, stateSeq: responseStateSeq }) || incomingDiscState;\n"
            "const latestAppliedSeq = Number.isInteger(appliedDiscState.stateSeq) ? appliedDiscState.stateSeq : 0;\n"
            "const isStaleResponse = Boolean(responseStateSeq > 0 && latestAppliedSeq > responseStateSeq);\n"
            "const cardBlocked = Boolean(appliedDiscState.dispatchLocked || incomingDiscState.dispatchLocked || isStaleResponse);\n"
            "console.log(JSON.stringify({ responseStateSeq, latestAppliedSeq, isStaleResponse, cardBlocked }));\n"
        )
        cp = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
        js_out = json.loads(cp.stdout.strip())
        self.assertEqual(js_out["responseStateSeq"], 1)
        self.assertEqual(js_out["latestAppliedSeq"], 2)
        self.assertTrue(js_out["isStaleResponse"])
        self.assertTrue(js_out["cardBlocked"])

        # Even if a stale seq=1 card were submitted with child scope, server rejects 409 discussion_state_stale
        st_stale_sub, body_stale_sub = self._request(
            "POST", "/api/drafts/propose",
            {"projectId": self.project["project_id"], "title": "Stale Card Submit", "plan": {"dsh": "后端"}},
            extra_headers={
                "X-TeamUp-Discussion-Id": disc_known,
                "X-TeamUp-Discussion-Scope": "disc-child-unpersisted-02",
                "X-TeamUp-Discussion-Seq": str(js_out["responseStateSeq"]),
            },
        )
        self.assertEqual(st_stale_sub, 409)
        self.assertEqual(body_stale_sub["code"], "discussion_state_stale")

    def test_lead_blueprint_auto_complexity_and_role_filtering(self) -> None:
        from trisession import lead_router
        for sub in ("src", "window", "tests"):
            (self.root / "repo" / sub).mkdir(parents=True, exist_ok=True)

        # Capability advertised in /api/ops/status
        st_ops, ops_body = self._request("GET", "/api/ops/status")
        self.assertEqual(st_ops, 200)
        self.assertTrue(ops_body["capabilities"]["leadBlueprint"]["wired"])

        # L0 short backend demand -> dual strategy, gate2/gate3 off
        st0, b0 = self._request("POST", "/api/lead/blueprint", {
            "prompt": "修复后端接口时间戳格式",
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(st0, 200, b0)
        bp0 = b0["blueprint"]
        self.assertEqual(bp0["complexityTier"], "L0")
        self.assertEqual(bp0["strategyId"], "dual")
        self.assertTrue(bp0["gates"]["gate1"])
        self.assertFalse(bp0["gates"]["gate2"])
        self.assertFalse(bp0["gates"]["gate3"])
        self.assertTrue(bp0["gates"]["gate4"])
        self.assertEqual(bp0["blueprintDigest"], lead_router.compute_blueprint_digest(bp0))
        self.assertEqual(set(bp0["executionModes"].keys()), set(bp0["exclusivePaths"].keys()))
        self.assertTrue(all(v == "cli" for v in bp0["executionModes"].values()))
        self.assertNotIn("kimiwork", bp0["plan"])

        # L0 short frontend demand -> dual strategy with gate2 UI gate enabled automatically
        st0_ui, b0_ui = self._request("POST", "/api/lead/blueprint", {
            "prompt": "修复前端界面清除按钮",
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(st0_ui, 200, b0_ui)
        self.assertEqual(b0_ui["blueprint"]["complexityTier"], "L0")
        self.assertEqual(b0_ui["blueprint"]["strategyId"], "dual")
        self.assertTrue(b0_ui["blueprint"]["gates"]["gate2"])
        self.assertFalse(b0_ui["blueprint"]["gates"]["gate3"])

        # L1 medium demand -> multi strategy, gate3 on
        st1, b1 = self._request("POST", "/api/lead/blueprint", {
            "prompt": "为任务详情页增加按时间范围筛选与导出 CSV 报表的功能，并补齐单元测试与接口文档",
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(st1, 200, b1)
        bp1 = b1["blueprint"]
        self.assertEqual(bp1["complexityTier"], "L1")
        self.assertEqual(bp1["strategyId"], "multi")
        self.assertTrue(bp1["gates"]["gate3"])

        # L2 complex fullstack demand -> multi strategy, gate2 & gate3 on, never suggests kimiwork
        st2, b2 = self._request("POST", "/api/lead/blueprint", {
            "prompt": "重构前端工作台页面与弹窗样式，同时新增后端 API 鉴权接口与数据库 schema 迁移架构",
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(st2, 200, b2)
        bp2 = b2["blueprint"]
        self.assertEqual(bp2["complexityTier"], "L2")
        self.assertEqual(bp2["strategyId"], "multi")
        self.assertTrue(bp2["gates"]["gate2"])
        self.assertTrue(bp2["gates"]["gate3"])
        for strat in bp2["strategies"]:
            self.assertNotIn("kimiwork", strat["plan"])
            for role_id in strat["exclusivePaths"]:
                self.assertIn(role_id, SUPPORTED_ROLES)

        # Explicit zcode mention -> zcode included once (no duplicate insertion bug)
        st_z, bz = self._request("POST", "/api/lead/blueprint", {
            "prompt": "请安排 zcode 和 dsh 一起实现缓存层重构与压测脚本",
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(st_z, 200, bz)
        bpz = bz["blueprint"]
        self.assertIn("zcode", bpz["exclusivePaths"])
        self.assertIn("dsh", bpz["exclusivePaths"])
        multi_s = next(s for s in bpz["strategies"] if s["id"] == "multi")
        self.assertEqual(list(multi_s["exclusivePaths"].keys()).count("zcode"), 1)

        # Non-git proj-default supports read-only blueprint preview (200), but propose fails cleanly (400)
        from unittest.mock import patch
        with patch.object(self.app.runtime, "resolve_head_commit", side_effect=RuntimeError("not a git repo")):
            st_def, bdef = self._request("POST", "/api/lead/blueprint", {
                "prompt": "给工作台加个快捷键说明",
                "project_id": "proj-default",
                "lead_role": "codex",
            })
            self.assertEqual(st_def, 200, bdef)
            self.assertEqual(bdef["blueprint"]["baseCommit"], "")
            st_def_prop, err_def_prop = self._request("POST", "/api/drafts/propose", {
                "projectId": "proj-default",
                "title": bdef["blueprint"]["title"],
                "scope": bdef["blueprint"]["scope"],
                "plan": bdef["blueprint"]["plan"],
                "exclusivePaths": bdef["blueprint"]["exclusivePaths"],
                "leadRole": bdef["blueprint"]["leadRole"],
                "blueprintId": bdef["blueprint"]["blueprintId"],
                "revision": bdef["blueprint"]["revision"],
                "expectedRevision": bdef["blueprint"]["revision"],
                "blueprintDigest": bdef["blueprint"]["blueprintDigest"],
            })
            self.assertEqual(st_def_prop, 400)
            self.assertEqual(err_def_prop["code"], "invalid_workspace_repo")

        # Unknown field / empty prompt rejected cleanly
        st_unk, body_unk = self._request("POST", "/api/lead/blueprint", {
            "prompt": "ok", "project_id": self.project["project_id"], "evil": 1,
        })
        self.assertEqual(st_unk, 400)
        self.assertEqual(body_unk["code"], "unknown_field")
        st_empty, body_empty = self._request("POST", "/api/lead/blueprint", {
            "prompt": "   ", "project_id": self.project["project_id"],
        })
        self.assertEqual(st_empty, 400)
        self.assertEqual(body_empty["code"], "blueprint_prompt_required")

    def test_lead_blueprint_revise_concurrency_overrides_and_propose_integrity(self) -> None:
        from unittest.mock import patch
        for sub in ("src", "window", "tests"):
            (self.root / "repo" / sub).mkdir(parents=True, exist_ok=True)

        mock_catalog = {
            "ok": True,
            "roles": {
                r: {
                    "defaultModel": "m-default",
                    "selectedModel": "m-default",
                    "supportsCliOverride": r != "zcode",
                    "supportsEffortOverride": True,
                    "stale": False,
                    "availableModels": [
                        {"id": "m-default", "displayName": "默认", "supportedEfforts": ["low", "medium", "high"]},
                        {"id": "m-fast", "displayName": "高速", "supportedEfforts": ["low", "high"]},
                    ],
                }
                for r in SUPPORTED_ROLES
            },
        }
        with patch.object(self.app.quota_bridge, "get_models", return_value=mock_catalog):
            st_c, bc = self._request("POST", "/api/lead/blueprint", {
                "prompt": "重构前端卡片布局并新增后端接口与数据库迁移方案",
                "project_id": self.project["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_c, 200, bc)
            bp = bc["blueprint"]
            bp_id = bp["blueprintId"]
            self.assertEqual(bp["revision"], 1)
            self.assertEqual(bp["strategyId"], "multi")

            # 1. Switch strategy multi -> dual (v1 -> v2)
            st_r1, br1 = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 1,
                "strategyId": "dual",
            })
            self.assertEqual(st_r1, 200, br1)
            bp = br1["blueprint"]
            self.assertEqual(bp["revision"], 2)
            self.assertEqual(bp["strategyId"], "dual")
            self.assertIn("strategyId", br1["diffSummary"]["changedFields"])

            # 2. Switch back to multi + toggle gate2 + switch leadRole to antigravity (v2 -> v3)
            st_r2, br2 = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 2,
                "strategyId": "multi",
                "leadRole": "antigravity",
                "mutations": {"gates": {"gate2": False}},
            })
            self.assertEqual(st_r2, 200, br2)
            bp = br2["blueprint"]
            self.assertEqual(bp["revision"], 3)
            self.assertEqual(bp["leadRole"], "antigravity")
            self.assertFalse(bp["gates"]["gate2"])
            self.assertNotIn("kimiwork", bp["plan"])

            # 3. Hard gate disable -> 403 hard_gate_cannot_be_disabled
            st_hg, bhg = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 3,
                "mutations": {"gates": {"gate1": False}},
            })
            self.assertEqual(st_hg, 403)
            self.assertEqual(bhg["code"], "hard_gate_cannot_be_disabled")

            # 4. Stale expectedRevision -> 409 blueprint_revision_conflict with currentRevision
            st_conf, bconf = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 1,
                "strategyId": "dual",
            })
            self.assertEqual(st_conf, 409)
            self.assertEqual(bconf["code"], "blueprint_revision_conflict")
            self.assertEqual(bconf["currentRevision"], 3)

            # 5. Model + effort overrides + inlineComments (v3 -> v4), invalid model -> 400
            workers = [w for w in bp["exclusivePaths"].keys() if w != "zcode"]
            self.assertGreaterEqual(len(workers), 2)
            w0 = workers[0]
            st_badm, bbadm = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 3,
                "mutations": {"modelOverrides": {w0: "nonexistent-model"}},
            })
            self.assertEqual(st_badm, 400)
            self.assertEqual(bbadm["code"], "bad_model_override")

            st_r3, br3 = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 3,
                "inlineComments": [{"text": "务必保留现有错误码兼容性", "role": w0}],
                "mutations": {
                    "modelOverrides": {w0: "m-fast"},
                    "effortOverrides": {w0: "high"},
                },
            })
            self.assertEqual(st_r3, 200, br3)
            bp = br3["blueprint"]
            self.assertEqual(bp["revision"], 4)
            self.assertEqual(bp["modelOverrides"][w0], "m-fast")
            self.assertEqual(bp["effortOverrides"][w0], "high")

            # 6. workerRoles removal (v4 -> v5)
            keep_workers = [w0]
            st_r4, br4 = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 4,
                "mutations": {"workerRoles": keep_workers},
            })
            self.assertEqual(st_r4, 200, br4)
            bp = br4["blueprint"]
            self.assertEqual(bp["revision"], 5)
            self.assertEqual(list(bp["exclusivePaths"].keys()), [w0])

            # 7. Propose security checks: cross-project, stale rev, tampered plan/paths/gates, bakeoff mix
            base_propose = {
                "projectId": self.project["project_id"],
                "title": bp["title"],
                "scope": bp["scope"],
                "plan": bp["plan"],
                "exclusivePaths": bp["exclusivePaths"],
                "baseCommit": bp["baseCommit"],
                "leadRole": bp["leadRole"],
                "blueprintId": bp_id,
                "revision": bp["revision"],
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
                "modelOverrides": bp["modelOverrides"],
                "effortOverrides": bp["effortOverrides"],
                "workflow": {
                    "complexityTier": bp["complexityTier"],
                    "strategyId": bp["strategyId"],
                    "gates": bp["gates"],
                    "maxReviewRounds": bp["maxReviewRounds"],
                },
            }

            st_xp, bxp = self._request("POST", "/api/drafts/propose", {**base_propose, "projectId": self.project2["project_id"]})
            self.assertEqual(st_xp, 409)
            self.assertEqual(bxp["code"], "project_id_mismatch")

            st_sr, bsr = self._request("POST", "/api/drafts/propose", {**base_propose, "revision": 4, "expectedRevision": 4})
            self.assertEqual(st_sr, 409)
            self.assertEqual(bsr["code"], "blueprint_revision_conflict")

            st_td, btd = self._request("POST", "/api/drafts/propose", {**base_propose, "blueprintDigest": "f" * 64})
            self.assertEqual(st_td, 409)
            self.assertEqual(btd["code"], "blueprint_revision_conflict")

            st_tp, btp = self._request("POST", "/api/drafts/propose", {**base_propose, "exclusivePaths": {w0: ["*"]}})
            self.assertEqual(st_tp, 409)
            self.assertEqual(btp["code"], "blueprint_revision_conflict")

            st_tw, btw = self._request("POST", "/api/drafts/propose", {
                **base_propose,
                "workflow": {**base_propose["workflow"], "gates": {**bp["gates"], "gate2": True}},
            })
            self.assertEqual(st_tw, 409)
            self.assertEqual(btw["code"], "blueprint_revision_conflict")

            st_bm, bbm = self._request("POST", "/api/drafts/propose", {**base_propose, "taskKind": "bakeoff"})
            self.assertEqual(st_bm, 400)
            self.assertEqual(bbm["code"], "invalid_blueprint_task_kind")

            # 8. TOCTOU test: revise blueprint while propose is inside resolve_head_commit -> atomic 409
            entered_git = threading.Event()
            release_git = threading.Event()
            orig_resolve = self.app.runtime.resolve_head_commit

            def _slow_resolve(repo_path: Path) -> str:
                entered_git.set()
                release_git.wait(timeout=4.0)
                return orig_resolve(repo_path)

            toctou_out: list[tuple[int, dict[str, object]]] = []
            self.app.runtime.resolve_head_commit = _slow_resolve  # type: ignore[method-assign]
            try:
                th = threading.Thread(
                    target=lambda: toctou_out.append(self._request("POST", "/api/drafts/propose", base_propose)),
                    daemon=True,
                )
                th.start()
                self.assertTrue(entered_git.wait(timeout=3.0))
                st_r5, br5 = self._request("POST", "/api/lead/blueprint/revise", {
                    "blueprintId": bp_id,
                    "expectedRevision": 5,
                    "inlineComments": ["并发新增备注"],
                })
                self.assertEqual(st_r5, 200)
                bp = br5["blueprint"]
                release_git.set()
                th.join(timeout=5.0)
            finally:
                self.app.runtime.resolve_head_commit = orig_resolve  # type: ignore[method-assign]

            self.assertEqual(len(toctou_out), 1)
            self.assertEqual(toctou_out[0][0], 409)
            self.assertEqual(toctou_out[0][1]["code"], "blueprint_revision_conflict")
            self.assertEqual(self.store.list_runs(project_id=self.project["project_id"]), [])

            # 9. Valid propose at v6 -> 200, skips coordinator lead card, forwards overrides + inlineComments + workflow
            final_propose = {
                **base_propose,
                "revision": bp["revision"],
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            }
            st_ok, bok = self._request("POST", "/api/drafts/propose", final_propose)
            self.assertEqual(st_ok, 200, bok)
            det = self.store.get_run_detail(bok["taskRef"])
            self.assertIsNotNone(det)
            self.assertEqual([c["cardId"] for c in det["cards"]], [f"card-{w0}"])
            self.assertNotIn("card-antigravity", [c["cardId"] for c in det["cards"]])
            # Inspect DB card overrides & summary remarks directly
            with self.store._read() as conn:
                trow = conn.execute(
                    "SELECT summary, model_overrides_json, effort_overrides_json FROM tasks WHERE card_id = ?",
                    (f"card-{w0}",),
                ).fetchone()
                self.assertIn("务必保留现有错误码兼容性", trow["summary"])
                self.assertIn("并发新增备注", trow["summary"])
                self.assertEqual(json.loads(trow["model_overrides_json"]).get(w0), "m-fast")
                self.assertEqual(json.loads(trow["effort_overrides_json"]).get(w0), "high")
            self.store.cancel_run(bok["taskRef"])

    def test_unified_natural_composer_routing_js_contract(self) -> None:
        import subprocess
        html_src = (REPO / "window" / "kimi_vendor" / "index.html").read_text(encoding="utf-8")
        self.assertIn('class="composer-mode-control approval-tier-control" hidden', html_src)
        self.assertIn('<option value="dispatch" selected>直接派工</option>', html_src)

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]

        node_script = (
            router_src + "\n"
            "const cases = {\n"
            "  l0: resolveNaturalComposerRoute('修复顶部搜索框按钮', {}),\n"
            "  l2: resolveNaturalComposerRoute('重构前端页面与后端鉴权架构', {}),\n"
            "  discussExplicit: resolveNaturalComposerRoute('先别派工，先讨论一下限流方案', {}),\n"
            "  discussFollowup: resolveNaturalComposerRoute('那我们选方案A吧', { activeTask: { events: [{ kind: 'lead-discuss', mode: 'discuss' }] } }),\n"
            "  discussToBlueprint: resolveNaturalComposerRoute('直接生成行动方案', { activeTask: { events: [{ kind: 'lead-discuss', mode: 'discuss' }] } }),\n"
            "  bakeoffExplicit: resolveNaturalComposerRoute('做一个多端比稿对比缓存方案', {}),\n"
            "  liveTask: resolveNaturalComposerRoute('先讨论一下这个报错', { isLiveTask: true }),\n"
            "  afterBlueprint: resolveNaturalComposerRoute('补充一下权限校验', { activeTask: { events: [{ kind: 'lead-discuss', mode: 'discuss' }, { kind: 'action-plan' }] } }),\n"
            "};\n"
            "console.log(JSON.stringify(cases));\n"
        )
        cp = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
        out = json.loads(cp.stdout.strip())
        self.assertEqual(out["l0"], "dispatch")
        self.assertEqual(out["l2"], "dispatch")
        self.assertEqual(out["discussExplicit"], "discuss")
        self.assertEqual(out["discussFollowup"], "discuss")
        self.assertEqual(out["discussToBlueprint"], "dispatch")
        self.assertEqual(out["bakeoffExplicit"], "bakeoff")
        self.assertEqual(out["liveTask"], "dispatch")
        self.assertEqual(out["afterBlueprint"], "dispatch")

    def test_blueprint_adversarial_a_and_b_regressions(self) -> None:
        import subprocess
        from unittest.mock import patch

        # B/P0-1 + B/P2-9: locked discussion cannot be deadlocked by EXPLICIT_BLUEPRINT_INTENT_RE;
        # coding prompts with "只比较 JSON" are NOT hijacked; "不先讨论了，直接生成行动方案" routes to blueprint.
        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]
        node_script = (
            router_src + "\n"
            "const lockedTask = { discussionId: 'disc-1', discussionStates: { 'disc-1': { dispatchLocked: true } }, events: [{ kind: 'action-plan' }] };\n"
            "console.log(JSON.stringify({\n"
            "  lockedBlueprintBypass: resolveNaturalComposerRoute('直接生成行动方案', { activeTask: lockedTask }),\n"
            "  lockedUnlockPhrase: resolveNaturalComposerRoute('可以派工了', { activeTask: lockedTask }),\n"
            "  codingCompareJson: resolveNaturalComposerRoute('写一个只比较 JSON 结构的工具函数', {}),\n"
            "  overrideToBlueprint: resolveNaturalComposerRoute('不先讨论了，直接生成行动方案', {}),\n"
            "}));\n"
        )
        cp = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
        js_res = json.loads(cp.stdout.strip())
        self.assertEqual(js_res["lockedBlueprintBypass"], "discuss")
        self.assertEqual(js_res["lockedUnlockPhrase"], "discuss")
        self.assertEqual(js_res["codingCompareJson"], "dispatch")
        self.assertEqual(js_res["overrideToBlueprint"], "dispatch")

        for sub in ("src", "window", "tests"):
            (self.root / "repo" / sub).mkdir(parents=True, exist_ok=True)

        mock_catalog = {
            "ok": True,
            "roles": {
                r: {
                    "defaultModel": "m-default",
                    "selectedModel": "m-default",
                    "supportsCliOverride": r != "zcode",
                    "supportsEffortOverride": True,
                    "stale": False,
                    "availableModels": [
                        {"id": "m-default", "displayName": "默认", "supportedEfforts": ["low", "medium", "high"]},
                        {"id": "m-fast", "displayName": "高速", "supportedEfforts": ["low", "high"]},
                    ],
                }
                for r in SUPPORTED_ROLES
            },
        }
        with patch.object(self.app.quota_bridge, "get_models", return_value=mock_catalog):
            # A/P1-2: non-git project rejects --orphan (400 invalid_base_commit) and valid hex without git HEAD (409)
            with patch.object(self.app.runtime, "resolve_head_commit", side_effect=RuntimeError("no git")):
                st_opt, b_opt = self._request("POST", "/api/lead/blueprint", {
                    "prompt": "修复后端接口", "project_id": "proj-default", "baseCommit": "--orphan",
                })
                self.assertEqual(st_opt, 400)
                self.assertEqual(b_opt["code"], "invalid_base_commit")
                st_hex, b_hex = self._request("POST", "/api/lead/blueprint", {
                    "prompt": "修复后端接口", "project_id": "proj-default", "baseCommit": "a" * 40,
                })
                self.assertEqual(st_hex, 409)
                self.assertEqual(b_hex["code"], "worktree_base_mismatch")

            # Create blueprint on real project
            st_bp, b_bp = self._request("POST", "/api/lead/blueprint", {
                "prompt": "重构前端卡片布局并新增后端接口与数据库迁移方案",
                "project_id": self.project["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_bp, 200, b_bp)
            bp = b_bp["blueprint"]
            bp_id = bp["blueprintId"]

            # A/P2-1: Read-only coordinator leadRole cannot receive modelOverrides; uppercase worker effort key works;
            # A/P2-4: role="kimiwork" in inlineComments is stripped instead of persisted as unmatchable role
            st_lead_ov, b_lead_ov = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 1,
                "mutations": {"modelOverrides": {"codex": "m-fast"}},
            })
            self.assertEqual(st_lead_ov, 400)
            self.assertEqual(b_lead_ov["code"], "bad_model_override")

            w0 = next(iter(bp["exclusivePaths"].keys()))
            st_uc, b_uc = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": 1,
                "inlineComments": [{"text": "全局备注检查", "role": "kimiwork"}],
                "mutations": {
                    "modelOverrides": {w0.upper(): "m-fast"},
                    "effortOverrides": {w0.upper(): "high"},
                },
            })
            self.assertEqual(st_uc, 200, b_uc)
            bp = b_uc["blueprint"]
            self.assertEqual(bp["modelOverrides"][w0], "m-fast")
            self.assertEqual(bp["effortOverrides"][w0], "high")
            self.assertNotIn("role", bp["inlineComments"][-1])

            # A/P1-1: Malformed / falsy / float workflow.maxReviewRounds -> 409 (never 500, never bypass)
            for bad_mrr in ("abc", [2], 0, False, 2.9):
                st_mrr, b_mrr = self._request("POST", "/api/drafts/propose", {
                    "projectId": self.project["project_id"],
                    "blueprintId": bp_id,
                    "expectedRevision": bp["revision"],
                    "blueprintDigest": bp["blueprintDigest"],
                    "workflow": {
                        "complexityTier": bp["complexityTier"],
                        "strategyId": bp["strategyId"],
                        "gates": bp["gates"],
                        "maxReviewRounds": bad_mrr,
                    },
                })
                self.assertEqual(st_mrr, 409, f"bad_mrr={bad_mrr!r} got {st_mrr} {b_mrr}")
                self.assertEqual(b_mrr["code"], "blueprint_revision_conflict")

            # A/P2-2: bool revision, non-str blueprintId, conflicting alias keys -> 400
            st_bool, b_bool = self._request("POST", "/api/drafts/propose", {
                "projectId": self.project["project_id"],
                "blueprintId": bp_id,
                "expectedRevision": bp["revision"],
                "revision": True,
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_bool, 400)
            self.assertEqual(b_bool["code"], "invalid_blueprint_revision")

            st_nstr, b_nstr = self._request("POST", "/api/drafts/propose", {
                "projectId": self.project["project_id"],
                "blueprintId": 12345,
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_nstr, 400)
            self.assertEqual(b_nstr["code"], "invalid_blueprint_id")

            st_alias, b_alias = self._request("POST", "/api/drafts/propose", {
                "projectId": self.project["project_id"],
                "blueprintId": "",
                "blueprint_id": bp_id,
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_alias, 400)
            self.assertEqual(b_alias["code"], "invalid_blueprint_id")

            # A/P1-2: HEAD drift after blueprint creation -> 409 worktree_base_mismatch
            with patch.object(self.app.runtime, "resolve_head_commit", return_value="b" * 40):
                st_hd, b_hd = self._request("POST", "/api/drafts/propose", {
                    "projectId": self.project["project_id"],
                    "blueprintId": bp_id,
                    "expectedRevision": bp["revision"],
                    "blueprintDigest": bp["blueprintDigest"],
                })
                self.assertEqual(st_hd, 409)
                self.assertEqual(b_hd["code"], "worktree_base_mismatch")

            # A/P2-3 + B/P0-2 + A/P1-3: Minimal payload inherits stored title/scope, locks blueprint against revision,
            # replays idempotently on same request_id, blocks cross-project request_id and new-request_id resubmission.
            req_id = "start-idem-bp-0001"
            st_sub, b_sub = self._request("POST", "/api/drafts/propose", {
                "request_id": req_id,
                "projectId": self.project["project_id"],
                "blueprintId": bp_id,
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_sub, 200, b_sub)
            det = self.store.get_run_detail(b_sub["taskRef"])
            self.assertEqual(det["title"], bp["title"])
            self.assertIn("重构前端卡片布局", det["scope"])

            # Post-submit revise -> 409 blueprint_already_submitted
            st_rev_after, b_rev_after = self._request("POST", "/api/lead/blueprint/revise", {
                "blueprintId": bp_id,
                "expectedRevision": bp["revision"],
                "strategyId": "dual",
            })
            self.assertEqual(st_rev_after, 409)
            self.assertEqual(b_rev_after["code"], "blueprint_already_submitted")

            # Idempotent replay with same request_id + matching blueprint -> 200 same taskRef
            st_rep, b_rep = self._request("POST", "/api/drafts/propose", {
                "request_id": req_id,
                "projectId": self.project["project_id"],
                "blueprintId": bp_id,
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_rep, 200, b_rep)
            self.assertEqual(b_rep["taskRef"], b_sub["taskRef"])

            # Cross-project replay with same request_id -> 409 request_id_conflict
            st_xreq, b_xreq = self._request("POST", "/api/drafts/propose", {
                "request_id": req_id,
                "projectId": self.project2["project_id"],
                "blueprintId": bp_id,
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_xreq, 409)
            self.assertEqual(b_xreq["code"], "request_id_conflict")

            # New request_id reusing already-submitted blueprint -> 409 blueprint_already_submitted
            st_dup, b_dup = self._request("POST", "/api/drafts/propose", {
                "request_id": "start-idem-bp-0002",
                "projectId": self.project["project_id"],
                "blueprintId": bp_id,
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_dup, 409)
            self.assertEqual(b_dup["code"], "blueprint_already_submitted")

            self.store.cancel_run(b_sub["taskRef"])

    def test_codex_optA_r1_regressions_readonly_real_paths_baseline_and_polling(self) -> None:
        import subprocess
        from unittest.mock import patch
        from teamupd.runtime import LocalWorktreeRuntime, _path_within_allowed, _run_git

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")

        # P1-1: Explicit read-only / negated / hold-question prompts route to "discuss" BEFORE bakeoff/dispatch
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]
        node_p11 = (
            router_src + "\n"
            "console.log(JSON.stringify({\n"
            "  readonlyTypo: resolveNaturalComposerRoute('请只读检查 README 里的错别字，不要修改任何文件。', {}),\n"
            "  holdBakeoffQ: resolveNaturalComposerRoute('先别派工，先讨论是否需要多端比稿', {}),\n"
            "  askBakeoffQ: resolveNaturalComposerRoute('先讨论是否需要多端比稿', {}),\n"
            "  realBakeoff: resolveNaturalComposerRoute('做一个多端比稿对比缓存方案', {}),\n"
            "  realL0Write: resolveNaturalComposerRoute('只修改 README.md 首行', {}),\n"
            "}));\n"
        )
        r11 = json.loads(subprocess.run(["node", "-e", node_p11], capture_output=True, text=True, check=True).stdout.strip())
        self.assertEqual(r11["readonlyTypo"], "discuss")
        self.assertEqual(r11["holdBakeoffQ"], "discuss")
        self.assertEqual(r11["askBakeoffQ"], "discuss")
        self.assertEqual(r11["realBakeoff"], "bakeoff")
        self.assertEqual(r11["realL0Write"], "dispatch")
        # Blueprint execution always binds to explicit confirmation (no prose-adverb auto-submit)
        self.assertIn("const needsPlanReview = activeTier === \"strict\" || Boolean(composed.blueprintId);", wb_src)

        # P1-2: Real isolated single-file git repo (README.md only) -> blueprint assigns real ["README.md"],
        # NEVER fake src/worktrees/*_slice_1.py, passes real _path_within_allowed, AND preserves long tail constraints.
        single_repo = self.root / "readme_only_repo"
        single_repo.mkdir(parents=True, exist_ok=True)
        (single_repo / "README.md").write_text("# Old Title\nBody\n", encoding="utf-8")
        _run_git(single_repo, "init", "-b", "main")
        _run_git(single_repo, "config", "user.email", "t@example.com")
        _run_git(single_repo, "config", "user.name", "Test")
        _run_git(single_repo, "add", "README.md")
        _run_git(single_repo, "commit", "-m", "init")
        real_rt = LocalWorktreeRuntime()
        real_head = real_rt.resolve_head_commit(single_repo)
        p_readme = self.store.create_project(name="ReadmeOnly", workspace_path=str(single_repo))

        long_prompt = (
            "只修改 README.md 首行标题，不要改动其它段落。"
            + ("保持现有文档结构与章节编号清晰一致，" * 10)
            + "尾部硬约束：TAIL_MUST_PRESERVE_9911 必须保留。"
        )
        with patch.object(self.app.runtime, "resolve_head_commit", return_value=real_head):
            st_r, br = self._request("POST", "/api/lead/blueprint", {
                "prompt": long_prompt,
                "project_id": p_readme["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_r, 200, br)
            bp_r = br["blueprint"]
            self.assertTrue(bp_r["pathsResolved"])
            self.assertEqual(bp_r["strategyId"], "dual")
            workers_r = list(bp_r["exclusivePaths"].keys())
            self.assertEqual(len(workers_r), 1)
            self.assertEqual(bp_r["exclusivePaths"][workers_r[0]], ["README.md"])
            self.assertTrue(_path_within_allowed("README.md", bp_r["exclusivePaths"][workers_r[0]]))
            for paths in bp_r["exclusivePaths"].values():
                for p in paths:
                    self.assertNotIn("src/worktrees/", p)

            # Propose and confirm card summary preserves tail constraint TAIL_MUST_PRESERVE_9911
            st_sub, b_sub = self._request("POST", "/api/drafts/propose", {
                "projectId": p_readme["project_id"],
                "blueprintId": bp_r["blueprintId"],
                "expectedRevision": bp_r["revision"],
                "blueprintDigest": bp_r["blueprintDigest"],
            })
            self.assertEqual(st_sub, 200, b_sub)
            with self.store._read() as conn:
                row = conn.execute(
                    "SELECT summary, paths_json FROM tasks WHERE run_id = (SELECT run_id FROM runs WHERE task_ref = ?)",
                    (b_sub["taskRef"],),
                ).fetchone()
                self.assertEqual(json.loads(row["paths_json"]), ["README.md"])
                self.assertIn("TAIL_MUST_PRESERVE_9911", row["summary"])
            self.store.cancel_run(b_sub["taskRef"])

        # P1-2b: Editable exclusivePaths in revise_blueprint (real paths resolved + overlap rejected 409)
        for sub in ("src", "window", "tests"):
            (self.root / "repo" / sub).mkdir(parents=True, exist_ok=True)
        st_amb, b_amb = self._request("POST", "/api/lead/blueprint", {
            "prompt": "优化后端接口性能并升级前端交互体验与测试覆盖",
            "project_id": self.project["project_id"],
            "lead_role": "codex",
        })
        self.assertEqual(st_amb, 200, b_amb)
        bp_amb = b_amb["blueprint"]
        self.assertFalse(bp_amb["pathsResolved"])
        w_list = list(bp_amb["exclusivePaths"].keys())
        self.assertGreaterEqual(len(w_list), 2)
        for paths in bp_amb["exclusivePaths"].values():
            for p in paths:
                self.assertNotIn("src/worktrees/", p)
        # Overlap rejected 409
        st_ov, b_ov = self._request("POST", "/api/lead/blueprint/revise", {
            "blueprintId": bp_amb["blueprintId"],
            "expectedRevision": 1,
            "mutations": {"exclusivePaths": {w_list[0]: ["src"], w_list[1]: ["src/app.py"]}},
        })
        self.assertEqual(st_ov, 409)
        self.assertEqual(b_ov["code"], "cli_write_paths_overlap")
        # Disjoint user-confirmed paths succeed and flip pathsResolved -> True
        st_ed, b_ed = self._request("POST", "/api/lead/blueprint/revise", {
            "blueprintId": bp_amb["blueprintId"],
            "expectedRevision": 1,
            "mutations": {"exclusivePaths": {w_list[0]: ["src/auth.py"], w_list[1]: ["window/app.js"]}},
        })
        self.assertEqual(st_ed, 200, b_ed)
        self.assertTrue(b_ed["blueprint"]["pathsResolved"])
        self.assertEqual(b_ed["blueprint"]["exclusivePaths"][w_list[0]], ["src/auth.py"])

        # P1-3: Blueprint preview created with empty baseCommit CANNOT be submitted even after git HEAD recovers
        with patch.object(self.app.runtime, "resolve_head_commit", side_effect=RuntimeError("temp git err")):
            st_eb, b_eb = self._request("POST", "/api/lead/blueprint", {
                "prompt": "修复 src/app.py 异常处理",
                "project_id": self.project["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_eb, 200)
            self.assertEqual(b_eb["blueprint"]["baseCommit"], "")
        # Now HEAD recovers -> submitting empty-baseline blueprint must fail 409 blueprint_missing_base_commit
        st_eb_sub, b_eb_sub = self._request("POST", "/api/drafts/propose", {
            "projectId": self.project["project_id"],
            "blueprintId": b_eb["blueprint"]["blueprintId"],
            "expectedRevision": b_eb["blueprint"]["revision"],
            "blueprintDigest": b_eb["blueprint"]["blueprintDigest"],
        })
        self.assertEqual(st_eb_sub, 409)
        self.assertEqual(b_eb_sub["code"], "blueprint_missing_base_commit")

        # P1-4 + P2: Real workbench.js verification of unknown-outcome catch polling & hidden newCopy for blueprints
        self.assertIn('value.code === "draft_not_found"', wb_src)
        self.assertIn("if (task?.archived || !draft?.title || draft?.blueprintId)", wb_src)
        # Ensure catch block in submitDraft does NOT call restoreBlueprintReview
        catch_start = wb_src.index("} catch (_) {\n      if (task) task.statusNote = \"网络波动")
        catch_end = wb_src.index("} finally {", catch_start)
        self.assertNotIn("restoreBlueprintReview", wb_src[catch_start:catch_end])

    def test_codex_optA_r2_regressions_readonly_ref_paths_spaced_and_inflight_reconcile(self) -> None:
        import subprocess
        from unittest.mock import patch
        from teamupd.runtime import LocalWorktreeRuntime, _path_within_allowed, _run_git

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")

        # R2/P1-1: Clause-level negated/readonly intent routes to "discuss" (Turbo zero-write)
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]
        node_p11 = (
            router_src + "\n"
            "console.log(JSON.stringify({\n"
            "  dontEditIt: resolveNaturalComposerRoute('请检查 README.md，不要修改它。', {}),\n"
            "  dontEditReadme: resolveNaturalComposerRoute('请查看 README.md，不要修改 README.md。', {}),\n"
            "  inspectOnly: resolveNaturalComposerRoute('帮我检查一下 README.md 有没有错别字', {}),\n"
            "  refAndWrite: resolveNaturalComposerRoute('参考 docs/template.md，只改 README.md', {}),\n"
            "  writeAffDontEditIt: hasAffirmativeWriteIntent('请检查 README.md，不要修改它。'),\n"
            "  writeAffRefAndWrite: hasAffirmativeWriteIntent('参考 docs/template.md，只改 README.md'),\n"
            "}));\n"
        )
        r11 = json.loads(subprocess.run(["node", "-e", node_p11], capture_output=True, text=True, check=True).stdout.strip())
        self.assertEqual(r11["dontEditIt"], "discuss")
        self.assertEqual(r11["dontEditReadme"], "discuss")
        self.assertEqual(r11["inspectOnly"], "discuss")
        self.assertEqual(r11["refAndWrite"], "dispatch")
        self.assertFalse(r11["writeAffDontEditIt"])
        self.assertTrue(r11["writeAffRefAndWrite"])

        # R2/P1-2: Real isolated repo with docs/template.md, README.md, and space-named ui/Button View.tsx
        r2_repo = self.root / "r2_paths_repo"
        (r2_repo / "docs").mkdir(parents=True, exist_ok=True)
        (r2_repo / "ui").mkdir(parents=True, exist_ok=True)
        (r2_repo / "README.md").write_text("# Old\n", encoding="utf-8")
        (r2_repo / "docs" / "template.md").write_text("# Template\n", encoding="utf-8")
        (r2_repo / "ui" / "Button View.tsx").write_text("export const ButtonView = () => null;\n", encoding="utf-8")
        _run_git(r2_repo, "init", "-b", "main")
        _run_git(r2_repo, "config", "user.email", "t@example.com")
        _run_git(r2_repo, "config", "user.name", "Test")
        _run_git(r2_repo, "add", ".")
        _run_git(r2_repo, "commit", "-m", "init")
        r2_head = LocalWorktreeRuntime().resolve_head_commit(r2_repo)
        p_r2 = self.store.create_project(name="R2Paths", workspace_path=str(r2_repo))

        with patch.object(self.app.runtime, "resolve_head_commit", return_value=r2_head):
            # Reference file MUST NOT enter exclusivePaths
            st_ref, b_ref = self._request("POST", "/api/lead/blueprint", {
                "prompt": "参考 docs/template.md，只改 README.md",
                "project_id": p_r2["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_ref, 200, b_ref)
            bp_ref = b_ref["blueprint"]
            self.assertTrue(bp_ref["pathsResolved"])
            all_ref_paths = [p for ps in bp_ref["exclusivePaths"].values() for p in ps]
            self.assertEqual(all_ref_paths, ["README.md"])
            self.assertFalse(_path_within_allowed("docs/template.md", all_ref_paths))
            self.assertTrue(_path_within_allowed("README.md", all_ref_paths))

            # Space-containing real target (both unquoted and quoted) preserved as ONE path, never split
            for spaced_prompt in (
                "修改 ui/Button View.tsx 的按钮颜色",
                '修改 "ui/Button View.tsx" 的按钮颜色',
            ):
                st_sp, b_sp = self._request("POST", "/api/lead/blueprint", {
                    "prompt": spaced_prompt,
                    "project_id": p_r2["project_id"],
                    "lead_role": "codex",
                })
                self.assertEqual(st_sp, 200, b_sp)
                bp_sp = b_sp["blueprint"]
                self.assertTrue(bp_sp["pathsResolved"], spaced_prompt)
                sp_paths = [p for ps in bp_sp["exclusivePaths"].values() for p in ps]
                self.assertEqual(sp_paths, ["ui/Button View.tsx"], spaced_prompt)
                self.assertTrue(_path_within_allowed("ui/Button View.tsx", sp_paths))

            # Non-existent space-containing path -> NEVER split and pathsResolved == False (human review)
            st_miss, b_miss = self._request("POST", "/api/lead/blueprint", {
                "prompt": "修改 ui/Missing View.tsx 的按钮颜色",
                "project_id": p_r2["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_miss, 200, b_miss)
            bp_miss = b_miss["blueprint"]
            self.assertFalse(bp_miss["pathsResolved"])
            miss_paths = [p for ps in bp_miss["exclusivePaths"].values() for p in ps]
            self.assertNotIn("ui/Missing", miss_paths)
            self.assertNotIn("View.tsx", miss_paths)

            # R2/P1-3a: Server-side in-flight propose tracking prevents premature 404 while resolve_head_commit runs
            entered = threading.Event()
            release = threading.Event()

            def _slow_head(repo_path: Path) -> str:
                entered.set()
                release.wait(timeout=4.0)
                return r2_head

            req_inf = "start-inflight-r2-0001"
            post_res: list[tuple[int, dict[str, object]]] = []
            with patch.object(self.app.runtime, "resolve_head_commit", side_effect=_slow_head):
                th = threading.Thread(
                    target=lambda: post_res.append(self._request("POST", "/api/drafts/propose", {
                        "request_id": req_inf,
                        "projectId": p_r2["project_id"],
                        "blueprintId": bp_ref["blueprintId"],
                        "expectedRevision": bp_ref["revision"],
                        "blueprintDigest": bp_ref["blueprintDigest"],
                    })),
                    daemon=True,
                )
                th.start()
                self.assertTrue(entered.wait(timeout=3.0))
                # While POST is still inside resolve_head_commit, GET /api/drafts/status returns 200 submitting (NOT 404!)
                st_mid, b_mid = self._request("GET", f"/api/drafts/status?request_id={req_inf}")
                self.assertEqual(st_mid, 200, b_mid)
                self.assertTrue(b_mid["ok"])
                self.assertEqual(b_mid["state"], "submitting")
                self.assertTrue(b_mid["inFlight"])
                release.set()
                th.join(timeout=5.0)

            self.assertEqual(len(post_res), 1)
            self.assertEqual(post_res[0][0], 200, post_res[0][1])
            st_after, b_after = self._request("GET", f"/api/drafts/status?request_id={req_inf}")
            self.assertEqual(st_after, 200, b_after)
            self.assertEqual(b_after["state"], "committed")
            self.assertEqual(b_after["taskRef"], post_res[0][1]["taskRef"])
            self.store.cancel_run(post_res[0][1]["taskRef"])

        # R2/P1-3b: Real workbench.js readDraftStatus handles 404 -> committed without premature stop,
        # and only restores blueprint review after 2 consecutive 404s.
        rd_start = wb_src.index("async function readDraftStatus()")
        rd_end = wb_src.index("\n  let workbenchSyncRunning", rd_start)
        rd_src = wb_src[rd_start:rd_end]
        node_p13 = (
            "let submitting = false, readingDrafts = false, pollOffset = 0, currentRequest = 'req-1';\n"
            "const outstanding = new Set(['', 'submitting', 'pending', 'queued']);\n"
            "const requests = new Map([['req-1', { state: '', task: { pendingStrict: false }, sourceProjectId: 'p1', sourceTaskId: 't1' }]]);\n"
            "let reported = [], restored = 0, fetched = 0;\n"
            "const seq = [\n"
            "  { ok: false, status: 404, json: async () => ({ ok: false, code: 'draft_not_found' }) },\n"
            "  { ok: true, status: 200, json: async () => ({ ok: true, state: 'committed', taskRef: 'TASK-12345678' }) },\n"
            "];\n"
            "globalThis.fetch = async () => seq[fetched++];\n"
            "function report(id, v) { requests.get(id).state = v.state; reported.push(v); }\n"
            "function restoreBlueprintReview() { restored++; }\n"
            "function renderSidebarTree() {}\n"
            "function isCurrentlyViewing() { return false; }\n"
            "function renderActiveWorkspace() {}\n"
            + rd_src + "\n"
            "(async () => {\n"
            "  await readDraftStatus();\n"
            "  const after1 = { state: requests.get('req-1').state, restored, fetched };\n"
            "  await readDraftStatus();\n"
            "  const after2 = { state: requests.get('req-1').state, restored, fetched, reportedLen: reported.length };\n"
            "  // Second case: two consecutive 404s safely restore\n"
            "  requests.set('req-2', { state: '', task: { pendingStrict: false }, sourceProjectId: 'p1', sourceTaskId: 't2' });\n"
            "  currentRequest = 'req-2';\n"
            "  globalThis.fetch = async () => ({ ok: false, status: 404, json: async () => ({ ok: false, code: 'draft_not_found' }) });\n"
            "  await readDraftStatus();\n"
            "  const nf1 = { state: requests.get('req-2').state, restored };\n"
            "  await readDraftStatus();\n"
            "  const nf2 = { state: requests.get('req-2').state, restored };\n"
            "  console.log(JSON.stringify({ after1, after2, nf1, nf2 }));\n"
            "})();\n"
        )
        r13 = json.loads(subprocess.run(["node", "-e", node_p13], capture_output=True, text=True, check=True).stdout.strip())
        self.assertEqual(r13["after1"]["state"], "")
        self.assertEqual(r13["after1"]["restored"], 0)
        self.assertEqual(r13["after2"]["state"], "committed")
        self.assertEqual(r13["after2"]["restored"], 0)
        self.assertEqual(r13["after2"]["reportedLen"], 1)
        self.assertEqual(r13["nf1"]["state"], "")
        self.assertEqual(r13["nf1"]["restored"], 0)
        self.assertEqual(r13["nf2"]["state"], "unsubmitted")
        self.assertEqual(r13["nf2"]["restored"], 1)

    def test_codex_optA_r3_regressions_question_subpath_exclusion_and_concurrent_retry_token_set(self) -> None:
        import subprocess
        from unittest.mock import patch
        from teamupd.runtime import LocalWorktreeRuntime, _path_within_allowed, _run_git

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")

        # R3/P1-1: Interrogative / evaluative write question -> "discuss" + hasAffirmativeWriteIntent === false
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]
        node_q = (
            router_src + "\n"
            "console.log(JSON.stringify({\n"
            "  askEdit: resolveNaturalComposerRoute('检查 README.md 是否需要修改', {}),\n"
            "  askEditAff: hasAffirmativeWriteIntent('检查 README.md 是否需要修改'),\n"
            "  askRefactor: resolveNaturalComposerRoute('评估一下要不要重构 auth.py', {}),\n"
            "  askMa: resolveNaturalComposerRoute('README.md 需要修改吗？', {}),\n"
            "  realWrite: resolveNaturalComposerRoute('docs/template.md 作为参考来修改 README.md', {}),\n"
            "  realWriteAff: hasAffirmativeWriteIntent('docs/template.md 作为参考来修改 README.md'),\n"
            "}));\n"
        )
        rq = json.loads(subprocess.run(["node", "-e", node_q], capture_output=True, text=True, check=True).stdout.strip())
        self.assertEqual(rq["askEdit"], "discuss")
        self.assertFalse(rq["askEditAff"])
        self.assertEqual(rq["askRefactor"], "discuss")
        self.assertEqual(rq["askMa"], "discuss")
        self.assertEqual(rq["realWrite"], "dispatch")
        self.assertTrue(rq["realWriteAff"])

        # R3/P1-2: Real git repo with docs/a/x.md, docs/a/y.md, docs/template.md, README.md
        r3_repo = self.root / "r3_paths_repo"
        (r3_repo / "docs" / "a").mkdir(parents=True, exist_ok=True)
        (r3_repo / "docs" / "a" / "x.md").write_text("# Keep\n", encoding="utf-8")
        (r3_repo / "docs" / "a" / "y.md").write_text("# Edit\n", encoding="utf-8")
        (r3_repo / "docs" / "template.md").write_text("# Ref\n", encoding="utf-8")
        (r3_repo / "README.md").write_text("# Readme\n", encoding="utf-8")
        _run_git(r3_repo, "init", "-b", "main")
        _run_git(r3_repo, "config", "user.email", "t@example.com")
        _run_git(r3_repo, "config", "user.name", "Test")
        _run_git(r3_repo, "add", ".")
        _run_git(r3_repo, "commit", "-m", "init")
        r3_head = LocalWorktreeRuntime().resolve_head_commit(r3_repo)
        p_r3 = self.store.create_project(name="R3Paths", workspace_path=str(r3_repo))

        with patch.object(self.app.runtime, "resolve_head_commit", return_value=r3_head):
            # Directory minus child subpath exclusion -> CANNOT be resolved -> pathsResolved == False (human review)
            st_sub, b_sub = self._request("POST", "/api/lead/blueprint", {
                "prompt": "只改 docs/a，别动 docs/a/x.md",
                "project_id": p_r3["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_sub, 200, b_sub)
            self.assertFalse(b_sub["blueprint"]["pathsResolved"])

            # Mixed-clause prefix before reference marker -> reference prefix excluded, ONLY README.md writable
            st_mix, b_mix = self._request("POST", "/api/lead/blueprint", {
                "prompt": "docs/template.md 作为参考来修改 README.md",
                "project_id": p_r3["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_mix, 200, b_mix)
            bp_mix = b_mix["blueprint"]
            self.assertTrue(bp_mix["pathsResolved"])
            mix_paths = [p for ps in bp_mix["exclusivePaths"].values() for p in ps]
            self.assertEqual(mix_paths, ["README.md"])
            self.assertFalse(_path_within_allowed("docs/template.md", mix_paths))
            self.assertTrue(_path_within_allowed("README.md", mix_paths))

            # R3/P1-3: Concurrent retry B failing 400 MUST NOT evict in-flight token of original A
            entered_a = threading.Event()
            release_a = threading.Event()
            call_count = {"n": 0}
            count_lock = threading.Lock()

            def _resolve_ab(repo_path: Path) -> str:
                with count_lock:
                    call_count["n"] += 1
                    idx = call_count["n"]
                if idx == 1:
                    entered_a.set()
                    release_a.wait(timeout=4.0)
                    return r3_head
                raise RuntimeError("transient git failure on retry B")

            req_same = "start-concurrent-r3-0001"
            payload_same = {
                "request_id": req_same,
                "projectId": p_r3["project_id"],
                "blueprintId": bp_mix["blueprintId"],
                "expectedRevision": bp_mix["revision"],
                "blueprintDigest": bp_mix["blueprintDigest"],
            }
            out_a: list[tuple[int, dict[str, object]]] = []
            with patch.object(self.app.runtime, "resolve_head_commit", side_effect=_resolve_ab):
                th_a = threading.Thread(
                    target=lambda: out_a.append(self._request("POST", "/api/drafts/propose", payload_same)),
                    daemon=True,
                )
                th_a.start()
                self.assertTrue(entered_a.wait(timeout=3.0))

                # Retry B arrives with same request_id and fails 400 invalid_workspace_repo
                st_b, b_b = self._request("POST", "/api/drafts/propose", payload_same)
                self.assertEqual(st_b, 400, b_b)

                # While A is still in-flight, two consecutive status polls MUST still return 200 submitting (never 404)
                for _ in range(2):
                    st_chk, b_chk = self._request("GET", f"/api/drafts/status?request_id={req_same}")
                    self.assertEqual(st_chk, 200, b_chk)
                    self.assertEqual(b_chk["state"], "submitting")
                    self.assertTrue(b_chk["inFlight"])

                release_a.set()
                th_a.join(timeout=5.0)

            self.assertEqual(len(out_a), 1)
            self.assertEqual(out_a[0][0], 200, out_a[0][1])
            st_fin, b_fin = self._request("GET", f"/api/drafts/status?request_id={req_same}")
            self.assertEqual(st_fin, 200, b_fin)
            self.assertEqual(b_fin["state"], "committed")
            self.assertEqual(b_fin["taskRef"], out_a[0][1]["taskRef"])
            self.store.cancel_run(out_a[0][1]["taskRef"])

    def test_codex_optA_r4_regressions_question_mark_choice_and_trailing_ref_modifier(self) -> None:
        import subprocess
        from unittest.mock import patch
        from teamupd.runtime import LocalWorktreeRuntime, _path_within_allowed, _run_git

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]

        # R4/P1-1: Trailing question mark and alternative "还是" route to "discuss" with hasAffirmativeWriteIntent === false
        node_r4 = (
            router_src + "\n"
            "console.log(JSON.stringify({\n"
            "  choiceQ: resolveNaturalComposerRoute('要先检查还是修改 README.md？', {}),\n"
            "  choiceQAff: hasAffirmativeWriteIntent('要先检查还是修改 README.md？'),\n"
            "  bareQ: resolveNaturalComposerRoute('现在修改 README.md？', {}),\n"
            "  bareQAff: hasAffirmativeWriteIntent('现在修改 README.md？'),\n"
            "  asciiQ: resolveNaturalComposerRoute('现在修改 README.md?', {}),\n"
            "  asciiQAff: hasAffirmativeWriteIntent('现在修改 README.md?'),\n"
            "}));\n"
        )
        r4 = json.loads(subprocess.run(["node", "-e", node_r4], capture_output=True, text=True, check=True).stdout.strip())
        self.assertEqual(r4["choiceQ"], "discuss")
        self.assertFalse(r4["choiceQAff"])
        self.assertEqual(r4["bareQ"], "discuss")
        self.assertFalse(r4["bareQAff"])
        self.assertEqual(r4["asciiQ"], "discuss")
        self.assertFalse(r4["asciiQAff"])

        # R4/P1-2: Trailing suffix modifier "仅作参考" excludes docs/template.md and keeps pathsResolved == False (human review)
        r4_repo = self.root / "r4_paths_repo"
        (r4_repo / "docs").mkdir(parents=True, exist_ok=True)
        (r4_repo / "docs" / "template.md").write_text("# Template\n", encoding="utf-8")
        (r4_repo / "README.md").write_text("# Readme\n", encoding="utf-8")
        _run_git(r4_repo, "init", "-b", "main")
        _run_git(r4_repo, "config", "user.email", "t@example.com")
        _run_git(r4_repo, "config", "user.name", "Test")
        _run_git(r4_repo, "add", ".")
        _run_git(r4_repo, "commit", "-m", "init")
        r4_head = LocalWorktreeRuntime().resolve_head_commit(r4_repo)
        p_r4 = self.store.create_project(name="R4Paths", workspace_path=str(r4_repo))

        with patch.object(self.app.runtime, "resolve_head_commit", return_value=r4_head):
            st_t, b_t = self._request("POST", "/api/lead/blueprint", {
                "prompt": "修改 README.md 时 docs/template.md 仅作参考",
                "project_id": p_r4["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_t, 200, b_t)
            bp_t = b_t["blueprint"]
            self.assertFalse(bp_t["pathsResolved"])
            t_paths = [p for ps in bp_t["exclusivePaths"].values() for p in ps]
            self.assertEqual(t_paths, ["README.md"])
            self.assertFalse(_path_within_allowed("docs/template.md", t_paths))
            self.assertTrue(_path_within_allowed("README.md", t_paths))

    def test_codex_optA_r5_regressions_cross_clause_question_and_wait_confirm_turbo_veto(self) -> None:
        import subprocess
        from unittest.mock import patch
        from teamupd.runtime import LocalWorktreeRuntime, _run_git

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        start_idx = wb_src.index("const EXPLICIT_READONLY_HOLD_RE =")
        end_idx = wb_src.index("\n  async function handleChatSend()", start_idx)
        router_src = wb_src[start_idx:end_idx]

        # Extract the exact needsPlanReview decision line from workbench.js (binds execution to explicit confirmation)
        self.assertIn('const needsPlanReview = activeTier === "strict" || Boolean(composed.blueprintId);', wb_src)
        self.assertNotIn("isTurboFastPath", wb_src)

        node_r7 = (
            router_src + "\n"
            "function evalCase(txt) {\n"
            "  const route = resolveNaturalComposerRoute(txt, {});\n"
            "  const activeTier = 'turbo';\n"
            "  const composed = route === 'dispatch' ? { blueprintId: 'bp-test', workflow: { complexityTier: 'L0' } } : {};\n"
            "  const needsPlanReview = activeTier === 'strict' || Boolean(composed.blueprintId);\n"
            "  const autoSubmitWithoutClick = route === 'dispatch' && !needsPlanReview;\n"
            "  return { route, needsPlanReview, autoSubmitWithoutClick };\n"
            "}\n"
            "console.log(JSON.stringify({\n"
            "  crossChoiceQ: evalCase('现在修改 README.md，还是先检查？'),\n"
            "  negatedAdverb: evalCase('不要立即修改 README.md。'),\n"
            "  noImmediateExec: evalCase('修复 README.md，不需要立刻执行。'),\n"
            "  descriptiveAdverb: evalCase('修改 README.md，让读者立即看到安装命令。'),\n"
            "  waitConfirm: evalCase('修改 README.md，等我确认再执行。'),\n"
            "  needApproval: evalCase('修改 README.md，未经我批准不要执行。'),\n"
            "  directWrite: evalCase('立即修改 README.md。'),\n"
            "}));\n"
        )
        r7 = json.loads(subprocess.run(["node", "-e", node_r7], capture_output=True, text=True, check=True).stdout.strip())
        # Negated adverb & cross-clause question route directly to read-only "discuss"
        self.assertEqual(r7["crossChoiceQ"]["route"], "discuss")
        self.assertEqual(r7["negatedAdverb"]["route"], "discuss")
        # ALL blueprint routes (descriptive adverb, negated exec, wait-confirm, approval, direct write) pause at reviewable card;
        # execution NEVER auto-submits without explicit user confirmation click.
        for key in ("crossChoiceQ", "negatedAdverb", "noImmediateExec", "descriptiveAdverb", "waitConfirm", "needApproval", "directWrite"):
            self.assertFalse(r7[key]["autoSubmitWithoutClick"], key)
        for key in ("noImmediateExec", "descriptiveAdverb", "waitConfirm", "needApproval", "directWrite"):
            self.assertEqual(r7[key]["route"], "dispatch", key)
            self.assertTrue(r7[key]["needsPlanReview"], key)

        # End-to-end chain: explicit confirmation on a real repo blueprint submits and starts immediately in turbo
        r7_repo = self.root / "r7_confirm_repo"
        r7_repo.mkdir(parents=True, exist_ok=True)
        (r7_repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        _run_git(r7_repo, "init", "-b", "main")
        _run_git(r7_repo, "config", "user.email", "t@example.com")
        _run_git(r7_repo, "config", "user.name", "Test")
        _run_git(r7_repo, "add", "README.md")
        _run_git(r7_repo, "commit", "-m", "init")
        r7_head = LocalWorktreeRuntime().resolve_head_commit(r7_repo)
        p_r7 = self.store.create_project(name="R7Confirm", workspace_path=str(r7_repo))
        self.store.set_setting("approval_policy", "turbo")

        with patch.object(self.app.runtime, "resolve_head_commit", return_value=r7_head):
            st_bp, b_bp = self._request("POST", "/api/lead/blueprint", {
                "prompt": "修改 README.md，让读者立即看到安装命令。",
                "project_id": p_r7["project_id"],
                "lead_role": "codex",
            })
            self.assertEqual(st_bp, 200, b_bp)
            bp = b_bp["blueprint"]
            # Before explicit user click on 确认分工, zero runs exist
            self.assertEqual(self.store.list_runs(project_id=p_r7["project_id"]), [])
            # After explicit confirmation click -> POST /api/drafts/propose commits immediately in turbo
            st_ok, b_ok = self._request("POST", "/api/drafts/propose", {
                "projectId": p_r7["project_id"],
                "blueprintId": bp["blueprintId"],
                "expectedRevision": bp["revision"],
                "blueprintDigest": bp["blueprintDigest"],
            })
            self.assertEqual(st_ok, 200, b_ok)
            self.assertEqual(b_ok["state"], "committed")
            self.store.cancel_run(b_ok["taskRef"])
        self.store.set_setting("approval_policy", "auto")

    def test_v031_version_deployment_and_locked_discuss_telemetry_no_false_alarm(self) -> None:
        from teamupd import DEPLOYMENT_ID, VERSION

        self.assertEqual(VERSION, "0.9.3")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V093-LOCAL")

        st_ops, ops_body = self._request("GET", "/api/ops/status")
        self.assertEqual(st_ops, 200)
        self.assertEqual(ops_body["statusCard"]["version"], VERSION)
        self.assertEqual(ops_body["statusCard"]["deploymentId"], DEPLOYMENT_ID)
        self.assertEqual(ops_body["statusCard"]["cliHealth"]["deploymentId"], DEPLOYMENT_ID)
        self.assertIn(f"v{VERSION}", ops_body["statusCard"]["probes"]["daemon"]["label"])
        self.assertTrue(ops_body["capabilities"]["leadDiscuss"]["streaming"])

        st_up, up_body = self._request("GET", "/api/ops/upgrade-status")
        self.assertEqual(st_up, 200)
        self.assertEqual(up_body["version"], VERSION)

        st_rw, rw_body = self._request("GET", "/api/ops/rewire-status")
        self.assertEqual(st_rw, 200)
        self.assertIn(f"v{VERSION}", rw_body["message"])

        st_hm, hm_body = self._request("GET", "/api/hosts/mode")
        self.assertEqual(st_hm, 200)
        for role_info in hm_body["roles"].values():
            self.assertIn(f"v{VERSION}", role_info["desktopReason"])

        # Three read-only/locked discussions via HTTP must persist dispatchLocked=true
        # and must NOT trigger discuss_abandon_high in /api/telemetry/summary.
        for idx in range(3):
            st_d, b_d = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": f"v031-ro-{idx}",
                "prompt": "只讨论方案思路，先不要派工",
            })
            self.assertEqual(st_d, 200, b_d)
            self.assertTrue(b_d["discussion"]["discussionState"]["dispatchLocked"])

        st_tel, tel_body = self._request("GET", "/api/telemetry/summary?window_hours=24")
        self.assertEqual(st_tel, 200, tel_body)
        bp_codes = {bp["code"] for bp in tel_body["summary"]["breakpoints"]}
        self.assertNotIn("discuss_abandon_high", bp_codes)

    def test_v032_lead_discuss_sse_stream_thinking_persistence_and_frontend_contract(self) -> None:
        import subprocess
        from unittest.mock import patch

        # 1) Validation error before SSE headers returns normal HTTP 400 JSON
        st_bad, b_bad = self._request("POST", "/api/lead/discuss/stream", {
            "project_id": self.project["project_id"],
            "mode": "invalid_mode",
            "prompt": "hi",
        })
        self.assertEqual(st_bad, 400)
        self.assertEqual(b_bad["code"], "invalid_discuss_mode")

        # 2) Real HTTP POST /api/lead/discuss/stream streams started/status/thinking_delta/reply_delta/done
        #    and persists meta.thinking to SQLite events for page reload hydration.
        def _mock_stream_cli(controller: str, prompt_text: str, **kwargs: object) -> tuple[dict[str, object] | None, str]:
            cb = kwargs.get("on_event")
            if callable(cb):
                cb({"type": "thinking_delta", "controller": controller, "delta": "先判断意图，"})
                cb({"type": "thinking_delta", "controller": controller, "delta": "再给出回答"})
                cb({"type": "reply_delta", "controller": controller, "delta": "这是实时"})
                cb({"type": "reply_delta", "controller": controller, "delta": "流式回复。"})
            return {
                "reply": "这是实时流式回复。",
                "thinking": "先判断意图，再给出回答",
                "title": "流式思考验证",
                "readyToDispatch": False,
                "bakeoffSuggested": False,
                "suggestedRoles": ["opencode"],
            }, ""

        old_enable = self.app.enable_local_lead_cli
        self.app.enable_local_lead_cli = True
        try:
            with patch.object(self.app, "lead_cli_pins", return_value={"antigravity": {"path": "agy.exe", "sha256": "0" * 64}}), \
                 patch("trisession.lead_router._run_local_lead_cli", side_effect=_mock_stream_cli):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                try:
                    raw_req = json.dumps({
                        "project_id": self.project["project_id"],
                        "lead_role": "antigravity",
                        "discussion_id": "v032-sse-01",
                        "prompt": "你的思考过程为什么没展示？",
                    }, ensure_ascii=False).encode("utf-8")
                    conn.request(
                        "POST",
                        "/api/lead/discuss/stream",
                        body=raw_req,
                        headers={
                            "Content-Type": "application/json",
                            "Origin": f"http://127.0.0.1:{self.port}",
                        },
                    )
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/event-stream", resp.getheader("Content-Type") or "")
                    sse_raw = resp.read().decode("utf-8")
                finally:
                    conn.close()
        finally:
            self.app.enable_local_lead_cli = old_enable

        frames: list[tuple[str, dict[str, object]]] = []
        for block in sse_raw.replace("\r\n", "\n").split("\n\n"):
            if not block.strip():
                continue
            ev_name = ""
            data_str = ""
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_str += line[5:].strip()
            if ev_name and data_str:
                frames.append((ev_name, json.loads(data_str)))

        names = [n for n, _ in frames]
        self.assertEqual(names[0], "started")
        self.assertIn("status", names)
        self.assertIn("thinking_delta", names)
        self.assertIn("reply_delta", names)
        self.assertEqual(names[-1], "done")
        done_payload = frames[-1][1]
        self.assertTrue(done_payload["ok"])
        self.assertEqual(done_payload["discussion"]["thinking"], "先判断意图，再给出回答")
        self.assertEqual(done_payload["discussion"]["reply"], "这是实时流式回复。")
        self.assertEqual(done_payload["event"]["meta"]["thinking"], "先判断意图，再给出回答")

        # Persisted event in /api/events preserves meta.thinking across page reloads
        st_ev, ev_body = self._request("GET", f"/api/events?project_id={self.project['project_id']}")
        self.assertEqual(st_ev, 200)
        persisted = [
            e for e in ev_body["events"]
            if e.get("kind") == "lead_summary" and (e.get("meta") or {}).get("discussionId") == "v032-sse-01"
        ]
        self.assertTrue(persisted)
        self.assertEqual(persisted[-1]["meta"]["thinking"], "先判断意图，再给出回答")

        # 3) Frontend contract checks (SSE stream endpoint, thinking body, warning banner, retry & stop controls)
        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        for token in (
            "/api/lead/discuss/stream",
            "chat-thought-body",
            "lead-discuss-warning",
            "重试主控",
            "停止生成",
            "thinking_delta",
            "reply_delta",
            "suppressInitToggle",
            "retryLeadDiscussCard",
            "executeLeadDiscussTurn",
            "drainSseBlocks",
        ):
            self.assertIn(token, wb_src)
        cp = subprocess.run(["node", "--check", str(REPO / "window" / "kimi_vendor" / "workbench.js")], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stderr)

    def test_v032_adversarial_sse_disconnect_deadline_inflight_and_secret_redaction(self) -> None:
        import socket
        import threading
        import time
        from unittest.mock import patch

        # A-P1-3: Secret in thinking & reply redacted before persisting to SQLite events
        old_disc = self.app.lead_discusser
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "正常答复 api_key=sk-proj-REPLYSECRET1234567890",
            "thinking": "推理步骤 token=sk-proj-THINKSECRET1234567890",
            "title": "脱敏验证",
            "readyToDispatch": False,
        }
        try:
            st_r, body_r = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-redact-01",
                "prompt": "检查脱敏",
            })
            self.assertEqual(st_r, 200, body_r)
            self.assertNotIn("sk-proj-REPLYSECRET1234567890", body_r["discussion"]["reply"])
            self.assertNotIn("sk-proj-THINKSECRET1234567890", body_r["discussion"]["thinking"])
            self.assertNotIn("sk-proj-THINKSECRET1234567890", body_r["event"]["meta"]["thinking"])
        finally:
            self.app.lead_discusser = old_disc

        # A-P1-5: Closing raw TCP socket mid-stream prevents phantom SQLite event persistence
        entered = threading.Event()
        release = threading.Event()

        def _slow_disc(_p: object, _c: object) -> dict[str, object]:
            entered.set()
            release.wait(timeout=3.0)
            return {"reply": "不应该落库的幽灵回复", "thinking": "幽灵思考", "readyToDispatch": False}

        self.app.lead_discusser = _slow_disc
        try:
            raw_body = json.dumps({
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-disc-abort",
                "prompt": "测试中途断开",
            }, ensure_ascii=False).encode("utf-8")
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            req = (
                f"POST /api/lead/discuss/stream HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(raw_body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii") + raw_body
            sock.sendall(req)
            self.assertTrue(entered.wait(timeout=3.0))
            sock.close()
            # Give server poll (0.25s) time to detect peer close before releasing worker
            time.sleep(0.4)
            release.set()
            time.sleep(0.3)
            st_ev, ev_body = self._request("GET", f"/api/events?project_id={self.project['project_id']}")
            self.assertEqual(st_ev, 200)
            phantoms = [
                e for e in ev_body["events"]
                if (e.get("meta") or {}).get("discussionId") == "v032-disc-abort"
                and "不应该落库的幽灵回复" in str(e.get("text") or "")
            ]
            self.assertEqual(phantoms, [])
            # Verify no leaked inflight entry
            self.assertEqual(self.app._lead_session_inflight, {})
        finally:
            release.set()
            self.app.lead_discusser = old_disc

        # A-P1-6: req_deadline enforced in SSE consumer loop even when worker stalls past budget
        old_budget = self.app.lead_request_budget_sec
        self.app.lead_request_budget_sec = 0.4
        block_ev = threading.Event()
        self.app.lead_discusser = lambda _p, _c: (block_ev.wait(timeout=3.0), {"reply": "too late"})[1]
        try:
            t0 = time.monotonic()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                raw_req = json.dumps({
                    "project_id": self.project["project_id"],
                    "lead_role": "codex",
                    "discussion_id": "v032-sse-deadline",
                    "prompt": "测试超时",
                }, ensure_ascii=False).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/lead/discuss/stream",
                    body=raw_req,
                    headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
                )
                resp = conn.getresponse()
                body_sse = resp.read().decode("utf-8")
            finally:
                conn.close()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            self.assertIn("lead_timeout", body_sse)
        finally:
            block_ev.set()
            time.sleep(0.15)
            self.app.lead_request_budget_sec = old_budget
            self.app.lead_discusser = old_disc

    def test_v032_codex_r1_sse_single_verdict_and_reload_discuss_replay(self) -> None:
        import re as _re
        import socket
        import threading
        import time

        old_disc = self.app.lead_discusser
        old_budget = self.app.lead_request_budget_sec

        # P1-3a: Slow emit_event crossing req_deadline MUST still have a single consistent verdict
        # (never both SQLite success reply and SSE lead_timeout).
        orig_emit = self.app.store.emit_event
        orig_finalize = self.app.store.finalize_discussion_state

        def _slow_emit(*args: object, **kwargs: object) -> dict[str, object]:
            meta = kwargs.get("meta") if isinstance(kwargs.get("meta"), dict) else {}
            if meta.get("discussionId") == "v032-r1-verdict-commit":
                time.sleep(0.55)
            return orig_emit(*args, **kwargs)

        self.app.lead_request_budget_sec = 0.35
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "已提交的最终回复",
            "thinking": "推理步骤",
            "readyToDispatch": False,
        }
        self.app.store.emit_event = _slow_emit  # type: ignore[method-assign]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                raw_req = json.dumps({
                    "project_id": self.project["project_id"],
                    "lead_role": "codex",
                    "discussion_id": "v032-r1-verdict-commit",
                    "prompt": "测试单判决提交",
                }, ensure_ascii=False).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/lead/discuss/stream",
                    body=raw_req,
                    headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
                )
                resp = conn.getresponse()
                body_sse = resp.read().decode("utf-8")
            finally:
                conn.close()
            st_ev, ev_body = self._request("GET", f"/api/events?project_id={self.project['project_id']}")
            self.assertEqual(st_ev, 200)
            persisted = [
                e for e in ev_body["events"]
                if (e.get("meta") or {}).get("discussionId") == "v032-r1-verdict-commit"
                and (e.get("meta") or {}).get("subkind") == "lead_discuss"
            ]
            has_done = "event: done\n" in body_sse
            has_timeout = "lead_timeout" in body_sse
            self.assertNotEqual(has_done, has_timeout, f"Split SSE verdict: {body_sse!r}")
            if has_done:
                self.assertEqual(len(persisted), 1)
                self.assertEqual(persisted[0]["text"], "已提交的最终回复")
            else:
                self.assertEqual(persisted, [])
        finally:
            self.app.store.emit_event = orig_emit  # type: ignore[method-assign]
            self.app.lead_request_budget_sec = old_budget
            self.app.lead_discusser = old_disc

        # P1-3b: Client disconnect during read-only finalize_discussion_state MUST NOT persist reply,
        # while preserving the ingress dispatchLocked state in SQLite.
        fin_entered = threading.Event()
        fin_release = threading.Event()

        def _paused_finalize(*args: object, **kwargs: object):
            if kwargs.get("discussion_id") == "v032-r1-fin-disconnect":
                fin_entered.set()
                fin_release.wait(timeout=3.0)
            return orig_finalize(*args, **kwargs)

        self.app.lead_discusser = lambda _p, _c: {
            "reply": "断连后不得落库的回复",
            "thinking": "断连思考",
            "readyToDispatch": True,
        }
        self.app.store.finalize_discussion_state = _paused_finalize  # type: ignore[method-assign]
        try:
            raw_body = json.dumps({
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r1-fin-disconnect",
                "prompt": "只讨论方案，暂不派工",
            }, ensure_ascii=False).encode("utf-8")
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            req = (
                f"POST /api/lead/discuss/stream HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(raw_body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii") + raw_body
            sock.sendall(req)
            self.assertTrue(fin_entered.wait(timeout=3.0))
            sock.close()
            time.sleep(0.35)
            fin_release.set()
            time.sleep(0.3)
            st_ev2, ev_body2 = self._request("GET", f"/api/events?project_id={self.project['project_id']}")
            self.assertEqual(st_ev2, 200)
            ghosts = [
                e for e in ev_body2["events"]
                if (e.get("meta") or {}).get("discussionId") == "v032-r1-fin-disconnect"
                and (e.get("meta") or {}).get("subkind") == "lead_discuss"
            ]
            self.assertEqual(ghosts, [])
            # Ingress dispatchLocked state must remain persisted
            dstates = self.app.store.list_discussion_states(project_id=self.project["project_id"])
            matched = [s for s in dstates if s.get("discussionId") == "v032-r1-fin-disconnect"]
            self.assertEqual(len(matched), 1)
            self.assertTrue(matched[0]["discussionState"]["dispatchLocked"])
        finally:
            fin_release.set()
            self.app.store.finalize_discussion_state = orig_finalize  # type: ignore[method-assign]
            self.app.lead_discusser = old_disc

        # P1-4: Persist redacted userPrompt in lead_discuss meta (both TASK-00000000 and TASK-*)
        # and verify workbench.js reload/replay + showToast contracts.
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "已记录讨论要点。",
            "thinking": "分析中",
            "title": "草稿讨论复原",
            "readyToDispatch": False,
        }
        try:
            st_d, body_d = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r1-userprompt",
                "prompt": "帮我检查 api_key=sk-proj-USERPROMPT1234567890 的存储方案",
            })
            self.assertEqual(st_d, 200, body_d)
            ev_meta = body_d["event"]["meta"]
            self.assertIn("帮我检查", ev_meta["userPrompt"])
            self.assertNotIn("sk-proj-USERPROMPT1234567890", ev_meta["userPrompt"])
        finally:
            self.app.lead_discusser = old_disc

        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        self.assertIsNone(_re.search(r"\btoast\(", wb_src), "Undefined bare toast(...) call found in workbench.js")
        for token in (
            'showToast("未找到可重试的上一条提问", "warn")',
            'ev.meta?.subkind === "lead_discuss" && evTaskId === "TASK-00000000"',
            'meta.userPrompt',
            'loadProjects().finally(() => {',
        ):
            self.assertIn(token, wb_src)

    def test_v032_codex_r2_consumer_first_timeout_retry_replay_and_draft_delete(self) -> None:
        import time

        old_disc = self.app.lead_discusser
        old_budget = self.app.lead_request_budget_sec
        orig_finalize = self.app.store.finalize_discussion_state

        # P1-1: Deterministic consumer-first timeout (0.5s deadline, read-only finalize held 0.85s)
        # MUST deliver HTTP 200 + started + error(lead_timeout) and NEVER persist a reply.
        def _slow_finalize(*args: object, **kwargs: object):
            if kwargs.get("discussion_id") == "v032-r2-consumer-timeout":
                time.sleep(0.85)
            return orig_finalize(*args, **kwargs)

        self.app.lead_request_budget_sec = 0.5
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "不应该提交的超时回复",
            "thinking": "思考",
            "readyToDispatch": False,
        }
        self.app.store.finalize_discussion_state = _slow_finalize  # type: ignore[method-assign]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                raw_req = json.dumps({
                    "project_id": self.project["project_id"],
                    "lead_role": "codex",
                    "discussion_id": "v032-r2-consumer-timeout",
                    "prompt": "测试 consumer-first 超时终帧",
                }, ensure_ascii=False).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/lead/discuss/stream",
                    body=raw_req,
                    headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
                )
                resp = conn.getresponse()
                status_c = resp.status
                body_sse = resp.read().decode("utf-8")
            finally:
                conn.close()
            self.assertEqual(status_c, 200)
            self.assertIn("event: started\n", body_sse)
            self.assertIn("event: error\n", body_sse)
            self.assertIn("lead_timeout", body_sse)
            self.assertNotIn("event: done\n", body_sse)
            time.sleep(0.45)
            st_ev, ev_body = self._request("GET", f"/api/events?project_id={self.project['project_id']}")
            self.assertEqual(st_ev, 200)
            leaked = [
                e for e in ev_body["events"]
                if (e.get("meta") or {}).get("discussionId") == "v032-r2-consumer-timeout"
                and (e.get("meta") or {}).get("subkind") == "lead_discuss"
            ]
            self.assertEqual(leaked, [])
        finally:
            self.app.store.finalize_discussion_state = orig_finalize  # type: ignore[method-assign]
            self.app.lead_request_budget_sec = old_budget
            self.app.lead_discusser = old_disc

        # P2-1: Retry carries replaces_event_id into persisted event meta while keeping historical events
        self.app.lead_discusser = None
        old_cli = self.app.enable_local_lead_cli
        self.app.enable_local_lead_cli = False
        try:
            st_fb, body_fb = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r2-retry-pair",
                "prompt": "请帮我评估离线存储方案",
            })
            self.assertEqual(st_fb, 200, body_fb)
            fb_ev_id = body_fb["event"]["id"]
            self.app.lead_discusser = lambda _p, _c: {
                "reply": "建议先用 SQLite WAL。",
                "thinking": "对比了 SQLite 和 JSON",
                "readyToDispatch": False,
            }
            st_ok, body_ok = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r2-retry-pair",
                "replaces_event_id": fb_ev_id,
                "prompt": "请帮我评估离线存储方案",
            })
            self.assertEqual(st_ok, 200, body_ok)
            self.assertEqual(body_ok["event"]["meta"]["replacesEventId"], fb_ev_id)
        finally:
            self.app.enable_local_lead_cli = old_cli
            self.app.lead_discusser = old_disc

        # P2-2: Deleting a draft discussion persists durable deletion marker and broadcasts lead_discuss_deleted
        st_del, body_del = self._request("POST", "/api/tasks/draft-v032-r2-retry-pair/manage", {
            "action": "delete",
            "projectId": self.project["project_id"],
        })
        self.assertEqual(st_del, 200, body_del)
        self.assertTrue(body_del["deleted"])
        st_proj, body_proj = self._request("GET", "/api/projects")
        self.assertEqual(st_proj, 200)
        self.assertIn(
            f"{self.project['project_id']}::v032-r2-retry-pair",
            body_proj.get("deletedDraftDiscussions") or [],
        )
        wb_src = (REPO / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        for token in (
            "replacesEventId",
            "replaces_event_id",
            "isDraftDiscussionDeleted",
            "markDraftDiscussionDeleted",
            "lead_discuss_deleted",
            "deletedDraftDiscussions",
        ):
            self.assertIn(token, wb_src)

    def test_v032_codex_r3_independent_same_prompt_and_move_delete_reload(self) -> None:
        old_disc = self.app.lead_discusser
        old_cli = self.app.enable_local_lead_cli

        # P2-1: Two independent same-prompt requests without replaces_event_id must stay distinct
        self.app.lead_discusser = None
        self.app.enable_local_lead_cli = False
        try:
            st1, b1 = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r3-indep-same",
                "prompt": "继续帮我看下这个方案",
            })
            self.assertEqual(st1, 200, b1)
            self.assertNotIn("replacesEventId", b1["event"]["meta"])

            self.app.lead_discusser = lambda _p, _c: {
                "reply": "第二轮独立回复。",
                "thinking": "独立分析",
                "readyToDispatch": False,
            }
            st2, b2 = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r3-indep-same",
                "prompt": "继续帮我看下这个方案",
            })
            self.assertEqual(st2, 200, b2)
            self.assertNotIn("replacesEventId", b2["event"]["meta"])
        finally:
            self.app.enable_local_lead_cli = old_cli
            self.app.lead_discusser = old_disc

        wb_src = "\n".join(
            (REPO / "window" / "kimi_vendor" / name).read_text(encoding="utf-8")
            for name in ("workbench.js", "workbench-ops-quota.js")
        )
        # Heuristic same-prompt fallback replacement must NOT exist; only explicit replacesEventId replaces
        self.assertNotIn('tailEv.source === "rules_fallback"', wb_src)
        self.assertIn("task.originProjectId", wb_src)

        # P2-2: Draft created in project A, moved to project B in UI, then deleted via project B
        # MUST mark original project A deleted in SQLite so reload never resurrects under project A.
        proj_b = self.app.store.create_project(
            name="Move Target Project",
            workspace_path=str(self.project["workspace_path"]),
            repo_branch="main",
        )
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "原项目草稿讨论",
            "thinking": "分析",
            "title": "跨项目移动删除测试",
            "readyToDispatch": False,
        }
        try:
            st_a, b_a = self._request("POST", "/api/lead/discuss", {
                "project_id": self.project["project_id"],
                "lead_role": "codex",
                "discussion_id": "v032-r3-move-del",
                "prompt": "在项目A发起草稿讨论",
            })
            self.assertEqual(st_a, 200, b_a)
        finally:
            self.app.lead_discusser = old_disc

        # Delete sending ONLY target project B (worst case: server still resolves original owner A from SQLite)
        st_del, b_del = self._request("POST", "/api/tasks/draft-v032-r3-move-del/manage", {
            "action": "delete",
            "projectId": proj_b["project_id"],
        })
        self.assertEqual(st_del, 200, b_del)
        st_p, b_p = self._request("GET", "/api/projects")
        self.assertEqual(st_p, 200)
        del_list = b_p.get("deletedDraftDiscussions") or []
        self.assertIn(f"{self.project['project_id']}::v032-r3-move-del", del_list)
        self.assertNotIn(f"{proj_b['project_id']}::v032-r3-move-del", del_list)

    def test_v032_codex_r4_implicit_draft_isolation_and_over_100_owner_lookup(self) -> None:
        old_disc = self.app.lead_discusser
        proj_a = self.project
        proj_b = self.app.store.create_project(
            name="Peer Project B",
            workspace_path=str(proj_a["workspace_path"]),
            repo_branch="main",
        )
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "收到讨论。",
            "thinking": "思考",
            "title": "隐式讨论",
            "readyToDispatch": False,
        }
        try:
            # P1-2: Two independent discussions in A & B omitting discussion_id with identical first turn
            shared_prompt = "帮我设计一套本地离线缓存策略"
            st_a, ba = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_a["project_id"],
                "lead_role": "codex",
                "prompt": shared_prompt,
            })
            st_b, bb = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_b["project_id"],
                "lead_role": "codex",
                "prompt": shared_prompt,
            })
            self.assertEqual(st_a, 200, ba)
            self.assertEqual(st_b, 200, bb)
            implicit_did = ba["event"]["meta"]["discussionId"]
            self.assertEqual(implicit_did, bb["event"]["meta"]["discussionId"])

            # Deleting without projectId when discussion_id is implicit/ambiguous MUST fail (refuse to guess)
            st_amb, b_amb = self._request("POST", f"/api/tasks/draft-{implicit_did}/manage", {
                "action": "delete",
            })
            self.assertEqual(st_amb, 400, b_amb)
            self.assertEqual(b_amb.get("code"), "project_id_required")

            # Deleting with explicit projectId=A MUST tombstone ONLY A and NOT B
            st_del_a, b_del_a = self._request("POST", f"/api/tasks/draft-{implicit_did}/manage", {
                "action": "delete",
                "projectId": proj_a["project_id"],
            })
            self.assertEqual(st_del_a, 200, b_del_a)
            st_pr, b_pr = self._request("GET", "/api/projects")
            self.assertEqual(st_pr, 200)
            del_keys = b_pr.get("deletedDraftDiscussions") or []
            self.assertIn(f"{proj_a['project_id']}::{implicit_did}", del_keys)
            self.assertNotIn(f"{proj_b['project_id']}::{implicit_did}", del_keys)

            # P2: Explicit draft in A followed by 105 newer discussions (>100 window),
            # then deleted via compatibility target-only projectId=B -> MUST STILL tombstone A!
            old_explicit = "v032-r4-old-explicit-001"
            st_old, b_old = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_a["project_id"],
                "lead_role": "codex",
                "discussion_id": old_explicit,
                "prompt": "早期显式草稿",
            })
            self.assertEqual(st_old, 200, b_old)
            for idx in range(105):
                self.app.store.begin_discussion_ingress(
                    project_id=proj_a["project_id"],
                    task_ref="",
                    discussion_id=f"v032-r4-filler-{idx:03d}",
                    messages=[{"role": "user", "content": f"填充讨论 {idx}"}],
                    client_state=None,
                    has_explicit_disc_id=True,
                )
            st_del_old, b_del_old = self._request("POST", f"/api/tasks/draft-{old_explicit}/manage", {
                "action": "delete",
                "projectId": proj_b["project_id"],
            })
            self.assertEqual(st_del_old, 200, b_del_old)
            st_pr2, b_pr2 = self._request("GET", "/api/projects")
            self.assertEqual(st_pr2, 200)
            del_keys2 = b_pr2.get("deletedDraftDiscussions") or []
            self.assertIn(f"{proj_a['project_id']}::{old_explicit}", del_keys2)
            self.assertNotIn(f"{proj_b['project_id']}::{old_explicit}", del_keys2)
        finally:
            self.app.lead_discusser = old_disc

    def test_v032_codex_r5_mixed_implicit_explicit_draft_delete_isolation(self) -> None:
        old_disc = self.app.lead_discusser
        proj_a = self.project
        proj_b = self.app.store.create_project(
            name="Mixed Peer B",
            workspace_path=str(proj_a["workspace_path"]),
            repo_branch="main",
        )
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "收到讨论。",
            "thinking": "思考",
            "title": "混合隐式显式测试",
            "readyToDispatch": False,
        }
        try:
            shared_first = "比较 SQLite 与 DuckDB 的嵌入式查询性能"
            st_a1, ba1 = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_a["project_id"],
                "lead_role": "codex",
                "prompt": shared_first,
            })
            st_b1, bb1 = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_b["project_id"],
                "lead_role": "codex",
                "prompt": shared_first,
            })
            self.assertEqual(st_a1, 200, ba1)
            self.assertEqual(st_b1, 200, bb1)
            shared_did = ba1["event"]["meta"]["discussionId"]
            self.assertEqual(shared_did, bb1["event"]["meta"]["discussionId"])

            # A continues with its own receipt discussionId -> upgrades A's row to is_explicit=1
            st_a2, ba2 = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_a["project_id"],
                "lead_role": "codex",
                "discussion_id": shared_did,
                "messages": [
                    {"role": "user", "content": shared_first},
                    {"role": "assistant", "content": "收到讨论。"},
                    {"role": "user", "content": "继续看写入并发表现"},
                ],
            })
            self.assertEqual(st_a2, 200, ba2)

            # Deleting with NO projectId MUST still refuse (HTTP 400) because shared_did exists in 2 projects
            st_amb, b_amb = self._request("POST", f"/api/tasks/draft-{shared_did}/manage", {
                "action": "delete",
            })
            self.assertEqual(st_amb, 400, b_amb)
            self.assertEqual(b_amb.get("code"), "project_id_required")

            # Deleting B with explicit projectId=B MUST tombstone ONLY B and NEVER touch A
            st_del_b, b_del_b = self._request("POST", f"/api/tasks/draft-{shared_did}/manage", {
                "action": "delete",
                "projectId": proj_b["project_id"],
                "projectIds": [proj_b["project_id"]],
            })
            self.assertEqual(st_del_b, 200, b_del_b)
            st_pr, b_pr = self._request("GET", "/api/projects")
            self.assertEqual(st_pr, 200)
            del_keys = b_pr.get("deletedDraftDiscussions") or []
            self.assertIn(f"{proj_b['project_id']}::{shared_did}", del_keys)
            self.assertNotIn(f"{proj_a['project_id']}::{shared_did}", del_keys)
        finally:
            self.app.lead_discusser = old_disc

    def test_v032_codex_r6_conflict_move_delete_preserves_destination_independent_draft(self) -> None:
        old_disc = self.app.lead_discusser
        proj_a = self.project
        proj_b = self.app.store.create_project(
            name="Conflict Dest B",
            workspace_path=str(proj_a["workspace_path"]),
            repo_branch="main",
        )
        self.app.lead_discusser = lambda _p, _c: {
            "reply": "收到讨论。",
            "thinking": "思考",
            "title": "冲突移动删除测试",
            "readyToDispatch": False,
        }
        try:
            same_first = "对比本地文件索引与内存缓存的启动开销"
            st_a1, ba1 = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_a["project_id"],
                "lead_role": "codex",
                "prompt": same_first,
            })
            st_b1, bb1 = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_b["project_id"],
                "lead_role": "codex",
                "prompt": same_first,
            })
            self.assertEqual(st_a1, 200, ba1)
            self.assertEqual(st_b1, 200, bb1)
            shared_did = ba1["event"]["meta"]["discussionId"]
            self.assertEqual(shared_did, bb1["event"]["meta"]["discussionId"])

            # Continue A with its own discussionId -> A upgraded to is_explicit=1 while B keeps its own independent row
            st_a2, ba2 = self._request("POST", "/api/lead/discuss", {
                "project_id": proj_a["project_id"],
                "lead_role": "codex",
                "discussion_id": shared_did,
                "messages": [
                    {"role": "user", "content": same_first},
                    {"role": "assistant", "content": "收到讨论。"},
                    {"role": "user", "content": "补充看冷启动耗时"},
                ],
            })
            self.assertEqual(st_a2, 200, ba2)

            # Even if a client sends projectId=A and projectIds=[A, B] after a local move A->B,
            # deletion MUST anchor solely on persisted owner A and NEVER tombstone B's independent draft.
            st_del, b_del = self._request("POST", f"/api/tasks/draft-{shared_did}/manage", {
                "action": "delete",
                "projectId": proj_a["project_id"],
                "projectIds": [proj_a["project_id"], proj_b["project_id"]],
            })
            self.assertEqual(st_del, 200, b_del)
            self.assertEqual(b_del.get("projectId"), proj_a["project_id"])
            st_pr, b_pr = self._request("GET", "/api/projects")
            self.assertEqual(st_pr, 200)
            del_keys = b_pr.get("deletedDraftDiscussions") or []
            self.assertIn(f"{proj_a['project_id']}::{shared_did}", del_keys)
            self.assertNotIn(f"{proj_b['project_id']}::{shared_did}", del_keys)

            # Frontend blocks conflicting move and anchors delete on single primaryPid
            wb_src = "\n".join(
                (REPO / "window" / "kimi_vendor" / name).read_text(encoding="utf-8")
                for name in ("workbench.js", "workbench-ops-quota.js")
            )
            self.assertIn("目标项目已存在同标识草稿讨论，无法移入", wb_src)
            self.assertNotIn("projectIds: delPids", wb_src)
        finally:
            self.app.lead_discusser = old_disc


if __name__ == "__main__":
    unittest.main()
