"""Offline stdlib wiring tests for v0.9.0 risk review, project memory, and worker protocol."""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
for _path in (SRC_ROOT, SCRIPTS_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from teamupd import mcp_bridge, reloader, review_committee, scheduler as scheduler_mod  # noqa: E402
from teamupd.diagnostics import DiagnosticsTracker  # noqa: E402
from teamupd.project_memory import VerifiedMemoryStore  # noqa: E402
from teamupd.server import (
    TeamUpApp,
    TeamUpHTTPServer,
    _sanitize_worker_protocol_warnings,
)  # noqa: E402
from teamupd.store import TeamUpStore  # noqa: E402
from teamupd.workers import HostCliInfo, build_worker_prompt_sections  # noqa: E402

APPROVED_FILES = [
    "src/teamupd/reloader.py",
    "src/teamupd/review_committee.py",
    "src/teamupd/mcp_bridge.py",
    "src/teamupd/scheduler.py",
    "src/teamupd/server.py",
    "scripts/teamup_cli.py",
    "scripts/start_teamupd.ps1",
    "tests/test_v090_wiring.py",
]


def _load_teamup_cli():
    spec = importlib.util.spec_from_file_location(
        "teamup_cli_v090_wiring_test", SCRIPTS_ROOT / "teamup_cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReloaderAndLineEndingTests(unittest.TestCase):
    def test_snapshot_and_staging_registered(self) -> None:
        required = set(reloader.REQUIRED_SNAPSHOT_FILES)
        modules = set(reloader._STAGING_IMPORT_MODULES)
        for rel in (
            Path("src/teamupd/risk_review.py"),
            Path("src/teamupd/project_memory.py"),
            Path("src/teamupd/worker_protocol.py"),
        ):
            self.assertIn(rel, required)
            self.assertTrue((REPO_ROOT / rel).is_file())
        for mod in ("teamupd.risk_review", "teamupd.project_memory", "teamupd.worker_protocol"):
            self.assertIn(mod, modules)

    def test_all_modified_files_are_pure_lf(self) -> None:
        for rel in APPROVED_FILES:
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", raw, msg=rel)
            self.assertTrue(raw.endswith(b"\n"), msg=rel)

    def test_start_script_accepts_wildcard_lan_listener(self) -> None:
        text = (REPO_ROOT / "scripts/start_teamupd.ps1").read_text(encoding="utf-8")
        ready_lines = [ln for ln in text.splitlines() if "$ready = " in ln and "Get-NetTCPConnection" in ln]
        self.assertEqual(len(ready_lines), 1)
        line = ready_lines[0]
        self.assertNotIn("-LocalAddress", line)
        self.assertIn("Get-NetTCPConnection -LocalPort $Port -State Listen", line)
        self.assertIn("$_.LocalAddress -in @('127.0.0.1', '0.0.0.0', '::', '::1')", line)

    def test_start_script_precheck_matches_lan_and_iterates_deduped_pids(self) -> None:
        text = (REPO_ROOT / "scripts/start_teamupd.ps1").read_text(encoding="utf-8")
        listening_lines = [
            ln for ln in text.splitlines() if "$listening = " in ln and "Get-NetTCPConnection" in ln
        ]
        self.assertEqual(len(listening_lines), 1)
        precheck = listening_lines[0]
        self.assertIn("Get-NetTCPConnection -LocalPort $Port -State Listen", precheck)
        self.assertIn("$_.LocalAddress -in @('127.0.0.1', '0.0.0.0', '::', '::1')", precheck)
        self.assertNotIn("-LocalAddress '127.0.0.1'", precheck)
        self.assertNotIn("Get-NetTCPConnection -LocalAddress", text)
        self.assertGreaterEqual(text.count("-ExpandProperty OwningProcess -Unique"), 2)
        self.assertGreaterEqual(text.count("foreach ($candidatePid in"), 2)


class ReviewCommitteeWiringTests(unittest.TestCase):
    def test_high_risk_single_card_triggers_auto_review(self) -> None:
        detail = {
            "baseCommit": "a" * 40,
            "cards": [{
                "cardId": "c1",
                "status": "passed",
                "commitSha": "b" * 40,
                "delivery": {
                    "changedPaths": ["src/teamupd/kimi_auth.py"],
                    "diffStats": {"files": 1, "insertions": 2, "deletions": 1},
                },
            }],
        }
        should, metrics = review_committee.should_auto_review_turbo(detail)
        self.assertTrue(should)
        self.assertEqual(metrics["totalCards"], 1)
        self.assertTrue(metrics["riskAssessment"]["triggersReview"])
        self.assertIn("security_auth", metrics["riskAssessment"]["riskSurfaces"])
        self.assertTrue(any("security_auth" in r for r in metrics["reasons"]))

    def test_low_risk_single_card_keeps_gate_closed_and_attaches_assessment(self) -> None:
        detail = {
            "cards": [{
                "status": "passed",
                "commitSha": "b" * 40,
                "delivery": {
                    "changedPaths": ["docs/guide.md"],
                    "diffStats": {"files": 1, "insertions": 2, "deletions": 0},
                },
            }],
        }
        should, metrics = review_committee.should_auto_review_turbo(detail)
        self.assertFalse(should)
        self.assertFalse(metrics["riskAssessment"]["triggersReview"])

    def test_select_review_roles_heterogeneous_and_legacy(self) -> None:
        clis = {
            "codex": HostCliInfo(role="codex", configured=True, exe="codex", status="ready"),
            "antigravity": HostCliInfo(role="antigravity", configured=True, exe="agy", status="ready"),
        }
        verifier = lambda cli: (True, "")
        with mock.patch.object(review_committee, "is_reviewer_in_cooldown", return_value=False):
            legacy = review_committee.select_review_roles(clis, contract_verifier=verifier)
            self.assertEqual(legacy, ["codex", "antigravity"])
            hetero = review_committee.select_review_roles(
                clis, contract_verifier=verifier, author_roles=["codex"]
            )
            self.assertEqual(hetero, ["antigravity"])
            with mock.patch.object(
                review_committee,
                "select_heterogeneous_reviewers",
                wraps=review_committee.select_heterogeneous_reviewers,
            ) as selector:
                review_committee.select_review_roles(
                    clis, contract_verifier=verifier, author_roles=["antigravity"]
                )
                self.assertEqual(selector.call_count, 1)

    def test_select_review_roles_falls_back_when_all_verified_authored(self) -> None:
        clis = {
            "codex": HostCliInfo(role="codex", configured=True, exe="codex", status="ready"),
            "antigravity": HostCliInfo(role="antigravity", configured=True, exe="agy", status="ready"),
        }
        verifier = lambda cli: (True, "")
        with mock.patch.object(review_committee, "is_reviewer_in_cooldown", return_value=False):
            both = review_committee.select_review_roles(
                clis,
                contract_verifier=verifier,
                author_roles=["codex", "antigravity"],
            )
            self.assertEqual(both, ["codex", "antigravity"])

            single = review_committee.select_review_roles(
                {"codex": clis["codex"]},
                contract_verifier=verifier,
                author_roles=["codex"],
            )
            self.assertEqual(single, ["codex"])


class PullWorkerRolesWiringTests(unittest.TestCase):
    def test_custom_pull_workers_merged_and_push_roles_never_overridden(self) -> None:
        with mock.patch.object(
            mcp_bridge,
            "load_custom_pull_workers",
            return_value=({
                "community-pull": {"role": "community-pull"},
                "codex": {"role": "codex"},
                "bad role!": {"role": "bad role!"},
            }, []),
        ):
            roles = mcp_bridge.pull_worker_roles()
        self.assertIn("community-pull", roles)
        self.assertIn("kimiwork", roles)
        self.assertIn("geminiweb", roles)
        self.assertNotIn("bad role!", roles)
        self.assertNotIn("codex", roles)

    def test_loader_exception_degrades_gracefully(self) -> None:
        with mock.patch.object(
            mcp_bridge, "load_custom_pull_workers", side_effect=RuntimeError("boom")
        ):
            roles = mcp_bridge.pull_worker_roles()
        self.assertIn("kimiwork", roles)
        self.assertIn("geminiweb", roles)

    def test_custom_pull_workers_cache_stat_key_and_missing_short_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "hosts.json"
            missing = Path(tmp) / "missing.json"
            with mock.patch.object(
                mcp_bridge,
                "_load_custom_pull_workers_uncached",
                wraps=mcp_bridge._load_custom_pull_workers_uncached,
            ) as raw:
                self.assertEqual(mcp_bridge.load_custom_pull_workers(missing), ({}, []))
                self.assertEqual(mcp_bridge.load_custom_pull_workers(missing), ({}, []))
                self.assertEqual(raw.call_count, 1)

                cfg.write_text(
                    json.dumps({"pullWorkers": {"my_desktop": {
                        "displayName": "My Desktop",
                        "transport": "mcp_stdio",
                        "maxConcurrency": 3,
                    }}}),
                    encoding="utf-8",
                )
                workers1, _ = mcp_bridge.load_custom_pull_workers(cfg)
                workers2, _ = mcp_bridge.load_custom_pull_workers(cfg)
                self.assertEqual(raw.call_count, 2)
                self.assertEqual(workers1["my_desktop"]["maxConcurrency"], 3)
                self.assertEqual(workers2["my_desktop"]["maxConcurrency"], 3)

                cfg.write_text(
                    json.dumps({"pullWorkers": {"my_desktop": {
                        "displayName": "My Desktop Changed",
                        "transport": "mcp_stdio",
                        "maxConcurrency": 2,
                    }}}),
                    encoding="utf-8",
                )
                st = cfg.stat()
                os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
                workers3, _ = mcp_bridge.load_custom_pull_workers(cfg)
                self.assertEqual(raw.call_count, 3)
                self.assertEqual(workers3["my_desktop"]["maxConcurrency"], 2)

    def test_custom_pull_worker_concurrency_limits_and_reserved_push_guard(self) -> None:
        with mock.patch.object(
            mcp_bridge,
            "load_custom_pull_workers",
            return_value=(
                {
                    "my_desktop": {"role": "my_desktop", "maxConcurrency": 3},
                    "zcode": {"role": "zcode"},
                    "opencode": {"role": "opencode"},
                    "community-pull": {"role": "community-pull"},
                },
                [],
            ),
        ):
            limits = mcp_bridge.pull_role_concurrency_limits("my_desktop")
            roles = mcp_bridge.pull_worker_roles()
        self.assertEqual(limits, {"maxTotal": 3, "perProject": 3, "maxProjects": 3})
        self.assertEqual(
            mcp_bridge.pull_role_concurrency_limits("kimiwork"),
            {"maxTotal": 1, "perProject": 1, "maxProjects": 1},
        )
        self.assertIn("community-pull", roles)
        self.assertNotIn("zcode", roles)
        self.assertNotIn("opencode", roles)

    def test_claim_card_payload_attaches_verified_project_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "teamup.sqlite3"
            mem_store = VerifiedMemoryStore(db_path.parent / "project-memory.sqlite3")
            mem_store.record_verified_memory(
                "proj-mem",
                kind="convention",
                summary="Always run unittest gates before delivery.",
                anchor_paths=["src/teamupd/server.py"],
                source_task_ref="TASK-ABCDEF12",
                source_commit_sha="a" * 40,
            )
            mgr = object.__new__(mcp_bridge.McpLeaseManager)
            mgr.store = types.SimpleNamespace(db_path=db_path)
            mgr.data_root = db_path.parent
            lease = mcp_bridge.McpLease(
                dispatch_id="d-1",
                role="kimiwork",
                card_id="c1",
                task_ref="TASK-ABCDEF12",
                run_id="r1",
                branch_name="branch-1",
                attempt=1,
            )
            job = {
                "projectId": "proj-mem",
                "paths": ["src/teamupd/server.py"],
                "cardTitle": "t",
                "cardSummary": "s",
            }
            payload = mgr._claim_card_payload(
                job, lease, workspace_path="", worktree_path="", handoff=""
            )
            self.assertIn("projectMemory", payload)
            self.assertIn(
                "Always run unittest gates before delivery.", payload["projectMemory"]
            )


class _Runtime:
    name = "local_worktree"

    def worktree_diff_stat(self, worktree_path: str, mount_targets: list[str]) -> str:
        return ""


class _Quota:
    def provider_status(self) -> dict:
        return {"name": "test", "available": True, "degraded": False}

    def role_quota_score(self, role: str) -> float:
        return 100.0

    def get_quota_pools(self, *, force_refresh: bool = False) -> dict:
        return {"ok": True, "bindings": {}, "pools": {}}


class _KimiRenewal:
    def capability_status(self) -> dict:
        return {"wired": True, "supported": False}

    def peek_status(self):
        return None

    def stop(self) -> None:
        return None


class ServerEndpointWiringTests(unittest.TestCase):
    def _harness(self, sandbox_mode: bool = False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        data_root = root / "data"
        diagnostics = DiagnosticsTracker(slow_op_thresholds={"http": 0.0})
        store = TeamUpStore(data_root / "teamup.sqlite3", diagnostics=diagnostics)
        runtime = _Runtime()
        sched = scheduler_mod.DispatchScheduler(
            store=store,
            runtime=runtime,
            data_root=data_root,
            quota_bridge=_Quota(),
            clis={},
            worker_runner=lambda cli, **kwargs: None,
            diagnostics=diagnostics,
            sandbox_mode=sandbox_mode,
        )
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=sched,
            quota_bridge=_Quota(),
            static_dir=REPO_ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=data_root,
            repo_root=root,
            diagnostics=diagnostics,
            sandbox_mode=sandbox_mode,
        )
        httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = int(httpd.server_address[1])
        app.port = port
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def _cleanup():
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)
            sched.stop()
            app.kimi_renewal.stop()

        self.addCleanup(_cleanup)

        def request(method: str, path: str, body: dict | None = None, auth: bool = True):
            headers = {}
            raw = None
            if auth:
                headers["X-TeamUp-CLI-Token"] = app.cli_token
            if method != "GET":
                headers["Content-Type"] = "application/json"
                raw = json.dumps(body or {}).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, body=raw, headers=headers)
                with conn.getresponse() as response:
                    return response.status, json.loads(response.read().decode("utf-8"))
            finally:
                conn.close()

        return store, request

    def test_memory_list_and_invalidate_endpoints(self) -> None:
        store, request = self._harness()
        project = store.create_project(name="mem", workspace_path=str(REPO_ROOT))
        pid = project["project_id"]
        mem_store = VerifiedMemoryStore(store.db_path.parent / "project-memory.sqlite3")
        item = mem_store.record_verified_memory(
            pid,
            kind="convention",
            summary="Always run unittest gates before delivery.",
            anchor_paths=["src/teamupd/server.py"],
            source_task_ref="TASK-ABCDEF12",
            source_commit_sha="a" * 40,
        )

        status, payload = request("GET", f"/api/projects/{pid}/memory")
        self.assertEqual(status, 200)
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["projectId"], pid)
        self.assertEqual(len(payload["items"]), 1)

        status, payload = request(
            "POST", f"/api/projects/{pid}/memory/{item['memory_id']}/invalidate", {"reason": "test"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "invalidated": True, "memoryId": item["memory_id"]})

        _, active_payload = request("GET", f"/api/projects/{pid}/memory")
        self.assertEqual(active_payload["items"], [])
        _, all_payload = request("GET", f"/api/projects/{pid}/memory?include_invalidated=1")
        self.assertEqual(len(all_payload["items"]), 1)
        self.assertIsNotNone(all_payload["items"][0]["invalidated_at"])

        status, second = request("POST", f"/api/projects/{pid}/memory/{item['memory_id']}/invalidate", {})
        self.assertEqual(status, 200)
        self.assertFalse(second["invalidated"])

    def test_memory_invalidate_respects_auth_and_sandbox_readonly(self) -> None:
        store, request = self._harness(sandbox_mode=True)
        status, payload = request(
            "POST", "/api/projects/proj-any/memory/mem-123/invalidate", {}, auth=False
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

        status, payload = request("POST", "/api/projects/proj-any/memory/mem-123/invalidate", {})
        self.assertEqual(status, 403)
        self.assertEqual(payload["code"], "sandbox_read_only")

    def test_worker_protocol_endpoint(self) -> None:
        _store, request = self._harness()
        with mock.patch(
            "teamupd.server.load_custom_pull_workers",
            return_value=({"custom-one": {"role": "custom-one"}}, []),
        ):
            status, payload = request("GET", "/api/ops/worker-protocol")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["spec"]["protocolVersion"], "1.0")
        self.assertIn("custom-one", payload["customPullWorkers"])
        self.assertEqual(payload["warnings"], [])

    def test_memory_invalidate_rejects_cross_project_idor_and_invalid_pid(self) -> None:
        store, request = self._harness()
        p1 = store.create_project(name="mem-p1", workspace_path=str(REPO_ROOT))["project_id"]
        p2 = store.create_project(name="mem-p2", workspace_path=str(REPO_ROOT / "src"))["project_id"]
        mem_store = VerifiedMemoryStore(store.db_path.parent / "project-memory.sqlite3")
        item = mem_store.record_verified_memory(
            p1,
            kind="convention",
            summary="Stay within project one.",
            anchor_paths=["src/teamupd/server.py"],
            source_task_ref="TASK-ABCDEF12",
            source_commit_sha="a" * 40,
        )
        status, payload = request(
            "POST", f"/api/projects/{p2}/memory/{item['memory_id']}/invalidate", {"reason": "idor"}
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["invalidated"])
        active_ids = [m["memory_id"] for m in mem_store.list_memories(p1)]
        self.assertEqual(active_ids, [item["memory_id"]])

        status, payload = request(
            "POST", f"/api/projects/bad%01pid/memory/{item['memory_id']}/invalidate", {}
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_memory_list_missing_db_is_side_effect_free_and_shared_store_reused(self) -> None:
        with mock.patch("teamupd.server.VerifiedMemoryStore", wraps=VerifiedMemoryStore) as ctor:
            store, request = self._harness(sandbox_mode=True)
            pid = store.create_project(name="mem-sb", workspace_path=str(REPO_ROOT))["project_id"]
            for _ in range(2):
                status, payload = request("GET", f"/api/projects/{pid}/memory")
                self.assertEqual(status, 200)
                self.assertEqual(payload["items"], [])
            self.assertFalse((store.db_path.parent / "project-memory.sqlite3").exists())
            self.assertEqual(ctor.call_count, 0)

        with mock.patch("teamupd.server.VerifiedMemoryStore", wraps=VerifiedMemoryStore) as ctor:
            store, request = self._harness()
            pid = store.create_project(name="mem-shared", workspace_path=str(REPO_ROOT))["project_id"]
            mem_store = VerifiedMemoryStore(store.db_path.parent / "project-memory.sqlite3")
            mem_store.record_verified_memory(
                pid,
                kind="convention",
                summary="Shared store reuse.",
                anchor_paths=["src/teamupd/server.py"],
                source_task_ref="TASK-ABCDEF12",
                source_commit_sha="a" * 40,
            )
            for _ in range(2):
                status, payload = request("GET", f"/api/projects/{pid}/memory")
                self.assertEqual(status, 200)
                self.assertEqual(len(payload["items"]), 1)
            self.assertEqual(ctor.call_count, 1)

    def test_accept_endpoint_records_memory_only_when_newly_accepted(self) -> None:
        store, request = self._harness()
        updated = {"taskRef": "TASK-ACCEPT1", "finalApproval": {"requestId": "req-1"}}
        with mock.patch.object(
            store, "accept_run_safely", return_value=(updated, None, False)
        ), mock.patch.object(
            scheduler_mod.DispatchScheduler, "record_accepted_project_memory"
        ) as recorder:
            status, payload = request(
                "POST", "/api/tasks/TASK-ACCEPT1/manage", {"action": "accept"}
            )
            self.assertEqual(status, 200)
            self.assertFalse(payload["reapplied"])
            recorder.assert_not_called()

        with mock.patch.object(
            store, "accept_run_safely", return_value=(updated, None, True)
        ), mock.patch.object(
            scheduler_mod.DispatchScheduler, "record_accepted_project_memory"
        ) as recorder:
            status, payload = request(
                "POST", "/api/tasks/TASK-ACCEPT1/manage", {"action": "accept"}
            )
            self.assertEqual(status, 200)
            self.assertTrue(payload["reapplied"])
            recorder.assert_called_once_with("TASK-ACCEPT1", updated)

    def test_worker_protocol_redacts_warnings_and_hides_local_paths_remotely(self) -> None:
        _store, request = self._harness()
        warning = (
            "bad api_key=SECRET123 at C:\\Users\\Alice\\.teamup\\hosts.json "
            "and /home/alice/.teamup/hosts.json"
        )
        with mock.patch(
            "teamupd.server.load_custom_pull_workers", return_value=({}, [warning])
        ):
            status, payload = request("GET", "/api/ops/worker-protocol")
        self.assertEqual(status, 200)
        self.assertNotIn("SECRET123", payload["warnings"][0])

        with mock.patch(
            "teamupd.server.load_custom_pull_workers",
            side_effect=RuntimeError(warning),
        ):
            status, payload = request("GET", "/api/ops/worker-protocol")
        self.assertEqual(status, 200)
        self.assertNotIn("SECRET123", payload["warnings"][0])

        remote_warnings = _sanitize_worker_protocol_warnings([warning], is_remote=True)
        self.assertNotIn("SECRET123", remote_warnings[0])
        self.assertNotIn("C:\\Users\\Alice", remote_warnings[0])
        self.assertNotIn("/home/alice", remote_warnings[0])
        self.assertIn("<local-path>", remote_warnings[0])


class SchedulerMemoryAndReworkTests(unittest.TestCase):
    def test_accepted_run_memory_invalidate_then_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "teamup.sqlite3"
            detail = {
                "status": "accepted",
                "projectId": "proj-mem",
                "taskRef": "TASK-ABCDEF12",
                "cards": [{
                    "status": "passed",
                    "commitSha": "b" * 40,
                    "delivery": {
                        "changedPaths": ["src/teamupd/foo.py"],
                        "deliverySummary": "Keep interfaces small and verified",
                    },
                    "verifyCommands": ["python -m unittest tests.test_foo"],
                }],
            }
            fake_store = type("FakeStore", (), {
                "db_path": db_path,
                "get_run_detail": lambda self, ref: detail,
            })()
            sched = object.__new__(scheduler_mod.DispatchScheduler)
            sched.store = fake_store
            sched.record_accepted_project_memory("TASK-ABCDEF12", detail, assume_accepted=True)

            mem_store = VerifiedMemoryStore(db_path.parent / "project-memory.sqlite3")
            items = mem_store.list_memories("proj-mem")
            self.assertGreaterEqual(len(items), 1)
            self.assertTrue(all(item["invalidated_at"] is None for item in items))

            # Re-accepting with overlapping changed paths first invalidates the previous memory.
            sched.record_accepted_project_memory("TASK-ABCDEF12", detail, assume_accepted=True)
            all_items = mem_store.list_memories("proj-mem", include_invalidated=True)
            active_items = mem_store.list_memories("proj-mem")
            self.assertTrue(any(item["invalidated_at"] for item in all_items))
            self.assertTrue(all(item["invalidated_at"] is None for item in active_items))

    def test_auto_rework_bounded_to_one_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[dict] = []
            detail = {
                "taskRef": "TASK-ABCDEF12",
                "projectId": "proj-1",
                "status": "ready_to_accept",
                "cards": [{"cardId": "c1", "status": "passed", "paths": ["src/a.py"]}],
            }
            fake_store = type("FakeStore", (), {
                "get_run_detail": lambda self, ref: detail,
                "rework_cards_from_review": lambda self, ref, **kw: (
                    calls.append(kw) or (detail, [], [], ["c1"])
                ),
                "drain_dispatches": lambda self, ids, **kw: (True, []),
                "emit_event": lambda self, **kw: None,
            })()
            sched = object.__new__(scheduler_mod.DispatchScheduler)
            sched.store = fake_store
            sched._auto_rework_rounds = {}
            sched._review_locks_guard = threading.Lock()
            sched._cancel_events = {}
            sched._lock = threading.Lock()
            sched.wake = lambda: None

            review_res = {
                "blocksRelease": True,
                "summary": "Fix security issue",
                "findings": [{
                    "severity": "blocker", "file": "src/a.py", "summary": "bug",
                    "suggestion": "Fix bounds check", "cardId": "c1",
                }],
            }
            self.assertTrue(sched._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
            self.assertFalse(sched._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
            self.assertEqual(len(calls), 1)

    @staticmethod
    def _minimal_scheduler(store):
        sched = object.__new__(scheduler_mod.DispatchScheduler)
        sched.store = store
        sched.runtime = _Runtime()
        sched._stop = threading.Event()
        sched._draining = False
        sched._lock = threading.Lock()
        sched._review_locks_guard = threading.Lock()
        sched._auto_rework_rounds = {}
        sched._cancel_events = {}
        sched._review_inflight = set()
        sched._turbo_resume_refs = set()
        sched.wake_calls = 0
        sched.wake = lambda: setattr(sched, "wake_calls", sched.wake_calls + 1)
        return sched

    def test_project_memory_context_injected_into_worker_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "teamup.sqlite3"
            mem_store = VerifiedMemoryStore(db_path.parent / "project-memory.sqlite3")
            mem_store.record_verified_memory(
                "proj-mem",
                kind="pitfall",
                summary="Never skip pure LF line ending checks.",
                anchor_paths=["src/teamupd/foo.py"],
                source_task_ref="TASK-ABCDEF12",
                source_commit_sha="a" * 40,
            )
            sched = self._minimal_scheduler(types.SimpleNamespace(db_path=db_path))
            block = sched._project_memory_context_block("proj-mem", ["src/teamupd/foo.py"])
            self.assertIn("Never skip pure LF line ending checks.", block)
            sections = build_worker_prompt_sections(
                task_ref="TASK-ABCDEF12",
                card_id="c1",
                card_title="t",
                card_summary="s",
                workspace=Path(tmp),
                exclusive_paths=["src/teamupd/foo.py"],
                verify_commands=[],
            )
            attached = sched._attach_optional_prompt_block(sections, block)
            self.assertIn(block, attached.render())
            missing_db_path = Path(tmp) / "other" / "teamup.sqlite3"
            missing_sched = self._minimal_scheduler(types.SimpleNamespace(db_path=missing_db_path))
            self.assertEqual(missing_sched._project_memory_context_block("proj-mem", ["src/teamupd/foo.py"]), "")
            self.assertFalse((missing_db_path.parent / "project-memory.sqlite3").exists())

    def test_maybe_auto_accept_memory_only_on_newly_accepted(self) -> None:
        detail = {
            "approvalMode": "turbo",
            "status": "ready_to_accept",
            "failedCount": 0,
            "passedCount": 1,
            "totalCards": 1,
            "artifactType": "code",
            "taskRef": "TASK-ABCDEF12",
            "projectId": "proj-1",
            "diffFingerprint": "fp-1",
            "cards": [],
        }
        updated = dict(detail, status="accepted")
        recorded: list[tuple] = []
        state = {"newly": False}

        fake_store = type("FakeStore", (), {
            "get_project": lambda self, pid: None,
            "accept_run_safely": lambda self, *a, **kw: (updated, None, state["newly"]),
        })()
        sched = self._minimal_scheduler(fake_store)
        sched.record_accepted_project_memory = lambda *a, **kw: recorded.append((a, kw))
        with mock.patch.object(
            scheduler_mod, "should_auto_review_turbo", return_value=(False, {})
        ):
            sched._maybe_auto_accept_turbo(detail)
            self.assertEqual(recorded, [])
            state["newly"] = True
            sched._maybe_auto_accept_turbo(detail)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0][0], "TASK-ABCDEF12")
        self.assertEqual(recorded[0][0][1], updated)
        self.assertNotIn("assume_accepted", recorded[0][1])

    def test_turbo_auto_rework_fences_identity_drain_and_rollback(self) -> None:
        detail = {
            "taskRef": "TASK-ABCDEF12",
            "projectId": "proj-1",
            "status": "ready_to_accept",
            "artifactType": "code",
            "cards": [{"cardId": "c1", "status": "passed", "paths": ["src/a.py"]}],
        }
        review_res = {
            "reviewId": "rev-1",
            "diffFingerprint": "fp-1",
            "blocksRelease": True,
            "summary": "Fix security issue",
            "findings": [{
                "severity": "blocker",
                "file": "src/a.py",
                "summary": "bug",
                "suggestion": "Fix bounds check",
                "cardId": "c1",
            }],
        }
        calls: list[dict] = []
        events: list[dict] = []
        state = {"drain": False, "raise": False}

        def rework(self, ref, **kw):
            calls.append(kw)
            if state["raise"]:
                raise RuntimeError("identity mismatch")
            return detail, [], ["d-left"], ["c1"]

        fake_store = type("FakeStore", (), {
            "get_run_detail": lambda self, ref: detail,
            "rework_cards_from_review": rework,
            "drain_dispatches": lambda self, ids, **kw: (state["drain"], [] if state["drain"] else ["d-left"]),
            "emit_event": lambda self, **kw: events.append(kw),
        })()

        sched = self._minimal_scheduler(fake_store)
        sched._stop.set()
        self.assertFalse(sched._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
        sched._stop.clear()
        sched._draining = True
        self.assertFalse(sched._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
        sched._draining = False
        self.assertFalse(
            sched._try_turbo_auto_rework(
                "TASK-ABCDEF12", detail, review_res, {},
                dispatch_fenced=lambda: True,
            )
        )
        self.assertEqual(calls, [])

        self.assertTrue(sched._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
        self.assertEqual(calls[0]["expected_review_id"], "rev-1")
        self.assertEqual(calls[0]["expected_review_fingerprint"], "fp-1")
        self.assertTrue(calls[0]["require_review_identity"])
        self.assertEqual(events[0]["only_if_status"], "running")
        self.assertEqual(sched.wake_calls, 0)
        self.assertEqual(sched._auto_rework_rounds["TASK-ABCDEF12"], 1)

        sched2 = self._minimal_scheduler(fake_store)
        state["raise"] = True
        self.assertFalse(sched2._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
        self.assertEqual(sched2._auto_rework_rounds.get("TASK-ABCDEF12", 0), 0)
        state["raise"] = False
        state["drain"] = True
        self.assertTrue(sched2._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))
        self.assertEqual(sched2.wake_calls, 1)
        self.assertFalse(sched2._try_turbo_auto_rework("TASK-ABCDEF12", detail, review_res, {}))

    def test_accepted_memory_path_invalidation_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "teamup.sqlite3"
            sched_store = types.SimpleNamespace(
                db_path=db_path,
                get_run_detail=lambda ref: sched_store.detail,
            )
            sched = self._minimal_scheduler(sched_store)
            mem_path = db_path.parent / "project-memory.sqlite3"

            def seed():
                mem_store = VerifiedMemoryStore(mem_path)
                item = mem_store.record_verified_memory(
                    "proj-1",
                    kind="convention",
                    summary="Anchored convention.",
                    anchor_paths=["src/teamupd/foo.py"],
                    source_task_ref="TASK-OLD00001",
                    source_commit_sha="a" * 40,
                )
                return mem_store, item["memory_id"]

            # Non-code accepted run never invalidates path-anchored memories.
            sched_store.detail = {
                "status": "accepted",
                "projectId": "proj-1",
                "taskRef": "TASK-ABCDEF12",
                "artifactType": "consult",
                "cards": [{
                    "status": "passed",
                    "commitSha": "b" * 40,
                    "delivery": {"changedPaths": ["src/teamupd/foo.py"]},
                    "paths": ["src/teamupd/foo.py"],
                }],
            }
            mem_store, mem_id = seed()
            sched.record_accepted_project_memory("TASK-ABCDEF12", sched_store.detail)
            active_ids = {m["memory_id"] for m in mem_store.list_memories("proj-1")}
            self.assertIn(mem_id, active_ids)

            # Code card with real delivery.changedPaths NOT overlapping never falls back to card.paths.
            for case in ("delivery_paths_no_fallback", "fallback_card_paths"):
                with tempfile.TemporaryDirectory() as t2:
                    db2 = Path(t2) / "teamup.sqlite3"
                    store2 = types.SimpleNamespace(db_path=db2, get_run_detail=lambda ref: store2.detail)
                    mem2 = VerifiedMemoryStore(db2.parent / "project-memory.sqlite3")
                    item2 = mem2.record_verified_memory(
                        "proj-1",
                        kind="convention",
                        summary="Anchored convention.",
                        anchor_paths=["src/teamupd/foo.py"],
                        source_task_ref="TASK-OLD00001",
                        source_commit_sha="a" * 40,
                    )
                    if case == "delivery_paths_no_fallback":
                        delivery = {"changedPaths": ["src/teamupd/other.py"]}
                    else:
                        delivery = {"deliverySummary": "done"}
                    store2.detail = {
                        "status": "accepted",
                        "projectId": "proj-1",
                        "taskRef": "TASK-ABCDEF12",
                        "artifactType": "code",
                        "cards": [{
                            "status": "passed",
                            "commitSha": "b" * 40,
                            "delivery": delivery,
                            "paths": ["src/teamupd/foo.py"],
                        }],
                    }
                    self._minimal_scheduler(store2).record_accepted_project_memory(
                        "TASK-ABCDEF12", store2.detail
                    )
                    all_items = {
                        m["memory_id"]: m
                        for m in mem2.list_memories("proj-1", include_invalidated=True)
                    }
                    if case == "delivery_paths_no_fallback":
                        self.assertIsNone(all_items[item2["memory_id"]]["invalidated_at"])
                    else:
                        self.assertIsNotNone(all_items[item2["memory_id"]]["invalidated_at"])


class CliWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_teamup_cli()

    def test_parser_shapes(self) -> None:
        wp = self.cli.parser().parse_args(["worker-protocol"])
        self.assertEqual(wp.command, "worker-protocol")

        ml = self.cli.parser().parse_args([
            "memory", "list", "--project", "proj-1", "--include-invalidated"
        ])
        self.assertEqual((ml.command, ml.action, ml.project, ml.include_invalidated),
                         ("memory", "list", "proj-1", True))

        mi = self.cli.parser().parse_args([
            "memory", "invalidate", "--project", "proj-1", "--id", "mem-abc", "--reason", "stale"
        ])
        self.assertEqual((mi.action, mi.id, mi.reason), ("invalidate", "mem-abc", "stale"))

    def test_run_routes_memory_requests(self) -> None:
        calls: list[tuple] = []

        class _WB:
            def call(self, path, **kwargs):
                calls.append((path, kwargs))
                return {"ok": True}

        wb = _WB()
        self.cli.run(self.cli.parser().parse_args([
            "memory", "list", "--project", "proj-1", "--include-invalidated"
        ]), wb)
        self.cli.run(self.cli.parser().parse_args([
            "memory", "invalidate", "--project", "proj-1", "--id", "mem-1", "--reason", "stale"
        ]), wb)
        self.assertEqual(calls[0][0], "/api/projects/proj-1/memory")
        self.assertEqual(calls[0][1]["query"], {"include_invalidated": "1"})
        self.assertEqual(calls[1][0], "/api/projects/proj-1/memory/mem-1/invalidate")
        self.assertEqual(calls[1][1]["data"], {"reason": "stale"})

    def test_worker_protocol_offline_cli_main_and_subprocess(self) -> None:
        class _Stdout:
            def __init__(self):
                self.buffer = io.BytesIO()

        cap = _Stdout()
        with mock.patch.object(self.cli, "Workbench", side_effect=AssertionError("must be offline")), \
                mock.patch.object(sys, "stdout", cap):
            rc = self.cli.main(["worker-protocol"])
        self.assertEqual(rc, 0)
        payload = json.loads(cap.buffer.getvalue().decode("utf-8"))
        self.assertEqual(payload["protocolVersion"], "1.0")

        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_ROOT / "teamup_cli.py"), "worker-protocol"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(json.loads(proc.stdout.decode("utf-8"))["protocolVersion"], "1.0")


if __name__ == "__main__":
    unittest.main()
