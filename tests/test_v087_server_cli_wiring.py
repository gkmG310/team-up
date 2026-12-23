"""Offline stdlib wiring tests for v0.8.7 server/CLI/reloader/evidence integration."""
from __future__ import annotations

import http.client
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
for _path in (SRC_ROOT, SCRIPTS_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from teamupd import reloader  # noqa: E402
from teamupd.adapters.base import HostCliInfo  # noqa: E402
from teamupd.artifacts import summarize_run_evidence  # noqa: E402
from teamupd.diagnostics import DiagnosticsTracker  # noqa: E402
from teamupd.evidence_gates import format_evidence_badge, run_python_test_check  # noqa: E402
from teamupd.pr_review_loop import PrReviewLedger  # noqa: E402
from teamupd.scheduler import DispatchScheduler  # noqa: E402
from teamupd.server import TeamUpApp, TeamUpHTTPServer  # noqa: E402
from teamupd.store import TeamUpStore  # noqa: E402


def _load_teamup_cli():
    spec = importlib.util.spec_from_file_location(
        "teamup_cli_v087_wiring_test", SCRIPTS_ROOT / "teamup_cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class V087ReloaderWiringTests(unittest.TestCase):
    def test_snapshot_files_and_staging_modules_registered(self) -> None:
        required = set(reloader.REQUIRED_SNAPSHOT_FILES)
        self.assertIn(Path("src/teamupd/github_pr.py"), required)
        self.assertIn(Path("src/teamupd/adapters/acp.py"), required)
        for rel in (Path("src/teamupd/github_pr.py"), Path("src/teamupd/adapters/acp.py")):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"missing snapshot file on disk: {rel}")
        modules = set(reloader._STAGING_IMPORT_MODULES)
        self.assertIn("teamupd.github_pr", modules)
        self.assertIn("teamupd.adapters.acp", modules)


class V087EvidenceSummaryTests(unittest.TestCase):
    def test_empty_and_legacy_passed_card_fail_closed_to_l0(self) -> None:
        empty = summarize_run_evidence({})
        self.assertEqual(empty["level"], "L0")
        self.assertEqual(empty["badge"], format_evidence_badge("L0"))
        self.assertEqual(empty["passedCards"], 0)
        self.assertEqual(empty["totalCards"], 0)
        self.assertEqual(empty["tiers"], {"L1": False, "L2": False, "L3": False, "L4": False})

        legacy = summarize_run_evidence({
            "cards": [
                {"status": "passed", "isolatedVerified": True},
                {"status": "passed", "checks": "not-a-list"},
            ],
            "finalApproval": {"state": "approved"},
        })
        self.assertEqual(legacy["level"], "L0")
        self.assertEqual(legacy["badge"], format_evidence_badge("L0"))
        self.assertEqual(legacy["passedCards"], 2)
        self.assertEqual(legacy["totalCards"], 2)
        self.assertFalse(any(legacy["tiers"].values()))

        malformed = summarize_run_evidence({"cards": [None, "bad", {"status": "passed"}]})
        self.assertEqual(malformed["level"], "L0")
        self.assertEqual(malformed["passedCards"], 1)
        self.assertEqual(malformed["totalCards"], 3)

    def test_explicit_checks_and_attestations_follow_ladder_strictly(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "passed": True}
        l1_only = summarize_run_evidence({
            "cards": [{
                "status": "passed",
                "checks": [l1],
                "isolatedVerified": True,
            }],
            "finalApproval": {"state": "approved"},
        })
        self.assertEqual(l1_only["level"], "L1")
        self.assertEqual(l1_only["badge"], format_evidence_badge("L1"))
        self.assertEqual(l1_only["tiers"], {"L1": True, "L2": False, "L3": False, "L4": False})
        self.assertEqual(l1_only["passedCards"], 1)
        self.assertEqual(l1_only["totalCards"], 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "test_tiny_pass.py").write_text(
                "import unittest\n"
                "class TestTiny(unittest.TestCase):\n"
                "    def test_ok(self): pass\n",
                encoding="utf-8",
            )
            framework_check = run_python_test_check("unittest", ["test_tiny_pass"], cwd=Path(tmpdir))
        l2 = summarize_run_evidence({
            "cards": [{"status": "passed", "checks": [l1, framework_check]}],
        })
        self.assertEqual(l2["level"], "L2")
        self.assertTrue(l2["tiers"]["L1"])
        self.assertTrue(l2["tiers"]["L2"])
        self.assertFalse(l2["tiers"]["L3"])

        l3 = summarize_run_evidence({
            "cards": [{"status": "passed", "checks": [l1, framework_check], "isolatedVerified": True}],
        })
        self.assertEqual(l3["level"], "L3")
        self.assertEqual(l3["badge"], format_evidence_badge("L3"))
        self.assertFalse(l3["tiers"]["L4"])

        l4 = summarize_run_evidence({
            "cards": [{"status": "passed", "checks": [l1, framework_check], "isolated_verified": True}],
            "final_approval": {"state": "approved"},
        })
        self.assertEqual(l4["level"], "L4")
        self.assertEqual(l4["badge"], format_evidence_badge("L4"))
        self.assertTrue(l4["tiers"]["L4"])


class _FakeWorkbench:
    def __init__(self):
        self.calls = []

    def call(self, path, *, data=None, query=None, timeout=None, idempotency_key=None,
             _retried_stale=False, allow_session_refresh=True):
        self.calls.append({"path": path, "data": data})
        return {"ok": True, "path": path}


class V087CliWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_teamup_cli()

    def test_task_create_pr_parser_defaults_and_run_payload(self) -> None:
        args = self.cli.parser().parse_args(["task", "create-pr", "--task", "TASK-C72938C0"])
        self.assertEqual(args.command, "task")
        self.assertEqual(args.action, "create-pr")
        self.assertEqual(args.task, "TASK-C72938C0")
        self.assertEqual(args.base, "main")
        self.assertIsNone(args.head)
        self.assertIsNone(args.title)
        self.assertIsNone(args.body)
        self.assertFalse(args.draft)
        self.assertFalse(args.dry_run)

        custom = self.cli.parser().parse_args([
            "task", "create-pr", "--task", "TASK-C72938C0", "--base", "develop",
            "--head", "feat/pr", "--title", "PR title", "--body", "PR body",
            "--draft", "--dry-run",
        ])
        self.assertEqual(custom.base, "develop")
        self.assertEqual(custom.head, "feat/pr")
        self.assertEqual(custom.title, "PR title")
        self.assertEqual(custom.body, "PR body")
        self.assertTrue(custom.draft)
        self.assertTrue(custom.dry_run)

        wb = _FakeWorkbench()
        result = self.cli.run(custom, wb)
        self.assertTrue(result["ok"])
        self.assertEqual(wb.calls, [{
            "path": "/api/tasks/TASK-C72938C0/create-pr",
            "data": {
                "baseBranch": "develop",
                "headBranch": "feat/pr",
                "title": "PR title",
                "body": "PR body",
                "draft": True,
                "dryRun": True,
            },
        }])

        wb_default = _FakeWorkbench()
        self.cli.run(
            self.cli.parser().parse_args(["task", "create-pr", "--task", "TASK-C72938C0"]),
            wb_default,
        )
        self.assertEqual(wb_default.calls[0]["data"], {
            "baseBranch": "main",
            "draft": False,
            "dryRun": False,
        })

    def test_pr_review_parser_and_run_payload(self) -> None:
        args = self.cli.parser().parse_args(["pr", "review", "--repo", "acme/teamup", "--pr", "42"])
        self.assertEqual(args.command, "pr")
        self.assertEqual(args.action, "review")
        self.assertEqual(args.repo, "acme/teamup")
        self.assertEqual(args.pr, 42)
        self.assertEqual(args.sha, "")
        self.assertFalse(args.dry_run)

        sha = "a" * 40
        custom = self.cli.parser().parse_args([
            "pr", "review", "--repo", "Acme/TeamUp", "--pr", "7", "--sha", sha, "--dry-run",
        ])
        self.assertEqual(custom.pr, 7)
        self.assertEqual(custom.sha, sha)
        self.assertTrue(custom.dry_run)

        wb = _FakeWorkbench()
        self.cli.run(custom, wb)
        self.assertEqual(wb.calls, [{
            "path": "/api/ops/pr-review",
            "data": {
                "repo": "Acme/TeamUp",
                "prNumber": 7,
                "headSha": sha,
                "dryRun": True,
            },
        }])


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


class _ServerHarness:
    def __init__(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_root = self.root / "data"
        self.diagnostics = DiagnosticsTracker(slow_op_thresholds={"http": 0.0})
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3", diagnostics=self.diagnostics)
        self.runtime = _Runtime()
        clis = {"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready", version="local")}
        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.data_root,
            quota_bridge=_Quota(),
            clis=clis,
            worker_runner=lambda cli, **kwargs: None,
            diagnostics=self.diagnostics,
            sandbox_mode=False,
        )
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=_Quota(),
            static_dir=REPO_ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=self.data_root,
            repo_root=self.root,
            diagnostics=self.diagnostics,
            sandbox_mode=False,
        )
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.project = self.store.create_project(name="v087", workspace_path=str(self.root))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.scheduler.stop()
        self.app.kimi_renewal.stop()
        self.temp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        cli_auth: bool = False,
    ) -> tuple[int, dict]:
        headers: dict[str, str] = {}
        raw = None
        if cli_auth:
            headers["X-TeamUp-CLI-Token"] = self.app.cli_token
        elif method != "GET":
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        if method != "GET":
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body or {}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            with conn.getresponse() as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

    def create_run(self) -> dict:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="v087 接线任务",
            base_commit="a" * 40,
            cards=[{
                "cardId": "card-1",
                "title": "接线卡片",
                "summary": "接入 v0.8.7 主路径",
                "paths": ["src/example.py"],
                "eligibleRoles": ["codex"],
            }],
        )
        self.store.approve_run(run["taskRef"])
        return run


class V087ServerWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = _ServerHarness()
        self.harness.__enter__()

    def tearDown(self) -> None:
        self.harness.__exit__(None, None, None)

    def test_telemetry_summary_and_unit_cost_endpoints(self) -> None:
        status, body = self.harness.request("GET", "/api/telemetry/summary?window_hours=24")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn("summary", body)
        self.assertIn("breakpoints", body)
        self.assertIn("hostReliability", body)
        self.assertIn("unitCost", body)
        self.assertEqual(body["unitCost"]["windowHours"], 24)
        self.assertIn("unitCostPerAccepted", body["unitCost"])

        status_uc, body_uc = self.harness.request("GET", "/api/telemetry/unit-cost?window_hours=24")
        self.assertEqual(status_uc, 200)
        self.assertTrue(body_uc["ok"])
        self.assertEqual(body_uc["windowHours"], 24)
        self.assertEqual(body_uc["unitCost"]["windowHours"], 24)
        self.assertIn("cacheHitRate", body_uc["unitCost"])

    def test_task_detail_has_evidence_summary_and_create_pr_dry_run(self) -> None:
        run = self.harness.create_run()
        ref = run["taskRef"]

        status, detail = self.harness.request("GET", f"/api/tasks/{ref}")
        self.assertEqual(status, 200)
        self.assertIn("evidenceSummary", detail)
        self.assertEqual(detail["evidenceSummary"]["level"], "L0")
        self.assertIn("badge", detail["evidenceSummary"])

        status_pr, pr_body = self.harness.request("POST", f"/api/tasks/{ref}/create-pr", {
            "baseBranch": "main",
            "headBranch": "feat/v087-wiring",
            "title": "feat: wire v0.8.7",
            "body": "Summary",
            "draft": True,
            "dryRun": True,
        })
        self.assertEqual(status_pr, 200)
        self.assertTrue(pr_body["ok"])
        self.assertTrue(pr_body["dryRun"] is True)
        self.assertEqual(pr_body["pr"]["action"], "dry_run")
        self.assertEqual(pr_body["action"], "dry_run")
        self.assertEqual(pr_body["pr"]["title"], "feat: wire v0.8.7")
        self.assertEqual(pr_body["pr"]["headBranch"], "feat/v087-wiring")
        self.assertTrue(pr_body["pr"]["draft"])
        self.assertIn("gh", pr_body["pr"]["commandPreview"])
        self.assertNotIn("PR_TITLE", " ".join(pr_body["pr"]["commandPreview"]))

        status_def, body_def = self.harness.request(
            "POST", f"/api/tasks/{ref}/create-pr", {"headBranch": "feat/default", "dryRun": True}
        )
        self.assertEqual(status_def, 200)
        self.assertEqual(body_def["pr"]["title"], "v087 接线任务")

        status_bad, body_bad = self.harness.request(
            "POST", f"/api/tasks/{ref}/create-pr",
            {"baseBranch": "--evil", "headBranch": "feat/x", "dryRun": True},
        )
        self.assertEqual(status_bad, 400)
        self.assertFalse(body_bad["ok"])
        self.assertEqual(body_bad["code"], "invalid_base_branch")

    def test_pr_review_dry_run_precheck_uses_ledger(self) -> None:
        sha = "a" * 40
        ledger_db = self.harness.store.db_path.parent / "pr-reviews.sqlite3"
        status, body = self.harness.request("POST", "/api/ops/pr-review", {
            "repo": "Acme/TeamUp",
            "prNumber": 42,
            "headSha": sha,
            "dryRun": True,
        })
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["dryRun"])
        self.assertTrue(body["shouldReview"])
        self.assertEqual(body["precheck"]["shouldReview"], True)
        self.assertTrue(ledger_db.is_file())

        PrReviewLedger(ledger_db).record_review(
            "acme/teamup", 42, sha, verdict="approved", summary="looks good"
        )
        status2, body2 = self.harness.request("POST", "/api/ops/pr-review", {
            "repo": "acme/teamup",
            "prNumber": 42,
            "headSha": sha,
            "dryRun": True,
        })
        self.assertEqual(status2, 200)
        self.assertFalse(body2["shouldReview"])
        self.assertEqual(body2["previousVerdict"], "approved")
        self.assertEqual(body2["reason"], "already_reviewed_sha")

        status_bad, body_bad = self.harness.request("POST", "/api/ops/pr-review", {
            "repo": "acme/teamup",
            "prNumber": 42,
            "headSha": "not-a-sha",
            "dryRun": True,
        })
        self.assertEqual(status_bad, 400)
        self.assertFalse(body_bad["ok"])

    def test_worker_read_batch_and_conditional_edit_kwargs(self) -> None:
        orig_batch = getattr(self.harness.app.mcp_leases, "read_workspace_files_batch", None)
        self.harness.app.mcp_leases.read_workspace_files_batch = None
        try:
            status, body = self.harness.request(
                "POST", "/api/mcp/worker/fs/read-batch",
                {"dispatchId": "dsp-1", "role": "codex", "items": [{"path": "a.py"}]},
                cli_auth=True,
            )
            self.assertEqual(status, 501)
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "read_batch_not_implemented")
        finally:
            if orig_batch is not None:
                self.harness.app.mcp_leases.read_workspace_files_batch = orig_batch

        batch_calls: list[dict] = []

        def fake_batch(dispatch_id, *, role, items):
            batch_calls.append({"dispatchId": dispatch_id, "role": role, "items": items})
            return {"ok": True, "files": []}

        self.harness.app.mcp_leases.read_workspace_files_batch = fake_batch
        status_b, body_b = self.harness.request(
            "POST", "/api/mcp/worker/fs/read-batch",
            {"dispatchId": "dsp-2", "role": "codex", "items": [{"path": "b.py"}]},
            cli_auth=True,
        )
        self.assertEqual(status_b, 200)
        self.assertTrue(body_b["ok"])
        self.assertEqual(batch_calls, [{
            "dispatchId": "dsp-2", "role": "codex", "items": [{"path": "b.py"}],
        }])

        edit_calls: list[dict] = []

        def fake_edit(dispatch_id, **kwargs):
            edit_calls.append({"dispatchId": dispatch_id, **kwargs})
            return {"ok": True}

        self.harness.app.mcp_leases.edit_workspace_file = fake_edit
        status_e, body_e = self.harness.request(
            "POST", "/api/mcp/worker/fs/edit",
            {
                "dispatchId": "dsp-3", "role": "codex", "path": "a.py", "mode": "replace",
                "target": "old", "replacement": "new",
                "expectedHash": "abc", "operationId": "op-1",
            },
            cli_auth=True,
        )
        self.assertEqual(status_e, 200)
        self.assertTrue(body_e["ok"])
        self.assertEqual(edit_calls[0]["expected_hash"], "abc")
        self.assertEqual(edit_calls[0]["operation_id"], "op-1")

        status_plain, _ = self.harness.request(
            "POST", "/api/mcp/worker/fs/edit",
            {
                "dispatchId": "dsp-4", "role": "codex", "path": "a.py", "mode": "replace",
                "target": "old", "replacement": "new",
            },
            cli_auth=True,
        )
        self.assertEqual(status_plain, 200)
        self.assertNotIn("expected_hash", edit_calls[1])
        self.assertNotIn("operation_id", edit_calls[1])

    def test_edited_files_are_pure_lf(self) -> None:
        for rel in (
            "src/teamupd/reloader.py",
            "src/teamupd/artifacts.py",
            "src/teamupd/server.py",
            "scripts/teamup_cli.py",
            "tests/test_v087_server_cli_wiring.py",
        ):
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {rel}")


if __name__ == "__main__":
    unittest.main()
