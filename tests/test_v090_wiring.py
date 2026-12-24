"""Offline stdlib wiring tests for v0.9.0 risk review, project memory, and worker protocol."""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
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
from teamupd.server import TeamUpApp, TeamUpHTTPServer  # noqa: E402
from teamupd.store import TeamUpStore  # noqa: E402
from teamupd.workers import HostCliInfo  # noqa: E402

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
