"""End-to-end tests for Team Up v0.7.3 backend MCP pull-worker bridge."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import reloader  # noqa: E402
from teamupd.adapters.base import HostCliInfo  # noqa: E402
from teamupd.diagnostics import DiagnosticsTracker  # noqa: E402
from teamupd.mcp_bridge import McpLease, McpLeaseManager, pull_worker_roles  # noqa: E402
from teamupd.runtime import LocalWorktreeRuntime  # noqa: E402
from teamupd.scheduler import DispatchScheduler  # noqa: E402
from teamupd.server import TeamUpApp, TeamUpHTTPServer  # noqa: E402
from teamupd.store import StoreError, TeamUpStore  # noqa: E402
from trisession.dispatch_spec import normalize_dispatch_pool  # noqa: E402


SECRET_SK = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx"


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


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@localhost")
    _git(repo, "config", "user.name", "Team Up Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "allowed.txt").write_text("init\n", encoding="utf-8")
    (repo / "verify_ok.py").write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('src/allowed.txt')\n"
        "txt = p.read_text(encoding='utf-8').strip() if p.exists() else ''\n"
        "if txt != 'ok':\n"
        "    print('AssertionError: BROKEN ' + '" + SECRET_SK + "')\n"
        "    sys.exit(1)\n"
        "print('verify passed')\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


class _Harness:
    def __init__(self, *, sandbox: bool = False, clis: dict[str, HostCliInfo] | None = None) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_root = self.root / "data"
        self.repo = self.root / "repo"
        self.base_commit = _init_repo(self.repo)
        self.deps_src = self.root / "deps_src"
        self.deps_src.mkdir(parents=True, exist_ok=True)
        (self.deps_src / "README.md").write_text("readonly dependency\n", encoding="utf-8")
        self.runtime = LocalWorktreeRuntime()
        self.worker_calls = []
        self.diagnostics = DiagnosticsTracker(slow_op_thresholds={"http": 0.0})
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3", diagnostics=self.diagnostics)
        self.lease_seconds = 1800
        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.data_root,
            quota_bridge=_Quota(),
            clis=clis if clis is not None else {},
            worker_runner=lambda cli, **kwargs: self.worker_calls.append((cli, kwargs)),
            diagnostics=self.diagnostics,
            sandbox_mode=sandbox,
        )
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=_Quota(),
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            cli_token="a" * 64,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=self.data_root,
            repo_root=self.root,
            diagnostics=self.diagnostics,
            sandbox_mode=sandbox,
        )
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.project = self.store.create_project(
            name="v073",
            workspace_path=str(self.repo),
            readonly_mounts=[{"target": "deps", "source": str(self.deps_src)}],
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.scheduler.stop()
        self.temp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        cli: bool = True,
        timeout: float = 15.0,
    ) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if cli:
            headers["X-TeamUp-CLI-Token"] = self.app.cli_token
        else:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        raw = None
        if method != "GET":
            raw = json.dumps(body or {}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=raw, headers=headers)
            with conn.getresponse() as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

    def create_run(
        self,
        *,
        role: str | None = "kimiwork",
        card_id: str = "card-1",
        title: str = "MCP card",
        paths: list[str] | None = None,
        verify_commands: list | None = None,
        max_attempts: int = 2,
        artifact_type: str | None = None,
        approval_mode: str = "auto",
        spec: dict | None = None,
        artifact_spec: dict | None = None,
    ) -> dict:
        card: dict = {
            "cardId": card_id,
            "title": title,
            "summary": "实现集成接线",
            "paths": paths if paths is not None else ["src/allowed.txt"],
            "maxAttempts": max_attempts,
        }
        if role is not None:
            card["eligibleRoles"] = [role]
        if verify_commands:
            card["verifyCommands"] = verify_commands
        kwargs: dict = {
            "project_id": self.project["project_id"],
            "title": "v073 MCP 任务",
            "base_commit": self.base_commit,
            "cards": [card],
            "approval_mode": approval_mode,
        }
        if artifact_type is not None:
            kwargs["artifact_type"] = artifact_type
        if spec is not None:
            kwargs["spec"] = spec
        if artifact_spec is not None:
            kwargs["artifact_spec"] = artifact_spec
        run = self.store.create_run(**kwargs)
        self.store.approve_run(run["taskRef"])
        return run


class PullRoleAndIsolationTests(unittest.TestCase):
    def test_pull_worker_roles_env_filtering_and_defaults(self) -> None:
        old = os.environ.pop("TEAMUP_MCP_PULL_ROLES", None)
        try:
            self.assertEqual(pull_worker_roles(), frozenset(("kimiwork", "geminiweb")))
            os.environ["TEAMUP_MCP_PULL_ROLES"] = "custom_1,bad role,user,lead,ADVISOR,ok-role,x"
            self.assertEqual(pull_worker_roles(), frozenset(("kimiwork", "geminiweb", "custom_1", "ok-role")))
        finally:
            if old is None:
                os.environ.pop("TEAMUP_MCP_PULL_ROLES", None)
            else:
                os.environ["TEAMUP_MCP_PULL_ROLES"] = old

    def test_dispatch_spec_and_store_allow_explicit_kimiwork(self) -> None:
        pool = normalize_dispatch_pool({
            "cards": [{
                "cardId": "card-1",
                "title": "kimi work card",
                "eligibleRoles": ["kimiwork"],
                "paths": ["src/allowed.txt"],
                "summary": "desktop pull",
            }],
        })
        self.assertEqual(pool["cards"][0]["eligibleRoles"], ["kimiwork"])
        with _Harness() as harness:
            run = harness.create_run(role=None)
            card = harness.store.get_run_detail(run["taskRef"])["cards"][0]
            self.assertNotIn("kimiwork", card["eligibleRoles"])
            listed = harness.app.mcp_leases.list_cards("kimiwork")
            self.assertEqual(listed["cards"], [])
            claimed = harness.app.mcp_leases.claim_next("kimiwork")
            self.assertEqual(claimed, {"ok": True, "claimed": False, "card": None})
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "queued")

            explicit = harness.create_run(role="kimiwork", card_id="card-2", paths=["src/other.txt"])
            res = harness.store.retry_card(explicit["taskRef"], card_id="card-2", exclude_role="kimiwork")
            detail = res[0]
            self.assertEqual(detail["cards"][0]["status"], "queued")
            with harness.store._read() as conn:
                row = conn.execute(
                    "SELECT excluded_roles_json FROM tasks WHERE run_id = ? AND card_id = 'card-2'",
                    (detail["runId"],),
                ).fetchone()
            self.assertEqual(row["excluded_roles_json"], "[]")

    def test_explicit_kimiwork_card_not_killed_or_claimed_by_headless_scheduler(self) -> None:
        clis = {"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready", version="local")}
        with _Harness(clis=clis) as harness:
            self.assertNotIn("kimiwork", harness.scheduler._ready_roles())
            run = harness.create_run(role="kimiwork", card_id="card-1")
            harness.scheduler._dispatch_available()
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "queued")
            self.assertEqual(harness.worker_calls, [])

            harness.scheduler._handoff_context[(run["runId"], "card-1")] = {
                "taskRef": run["taskRef"],
                "attempt": 1,
                "role": "codex",
                "reasonCode": "verify_hook_failed",
                "diffStat": f"1 file changed token={SECRET_SK}",
                "diff": ("diff line\n" * 800) + SECRET_SK,
                "verifyFailure": f"pytest failed {SECRET_SK}",
                "fullRef": "teamup task inspect --task X --full",
            }
            claimed = harness.app.mcp_leases.claim_next("kimiwork")
            self.assertTrue(claimed["claimed"])
            card = claimed["card"]
            self.assertEqual(card["cardId"], "card-1")
            self.assertEqual(card["maxSubmitAttempts"], 3)
            self.assertEqual(card["workspacePath"], card["worktreePath"])
            self.assertIn("handoff", card)
            self.assertLessEqual(len(card["handoff"]), 1800)
            self.assertNotIn(SECRET_SK, json.dumps(card, ensure_ascii=False))
            self.assertTrue(Path(card["worktreePath"]).is_dir())
            self.assertTrue((Path(card["worktreePath"]) / "deps").is_dir())
            self.assertEqual(harness.scheduler.active_work_counts()["mcpLeases"], 1)
            released = harness.app.mcp_leases.release(card["dispatchId"], role="kimiwork", reason="test_done")
            self.assertTrue(released["released"])
            self.assertFalse(Path(card["worktreePath"]).exists())
            self.assertEqual(harness.scheduler.active_work_counts()["mcpLeases"], 0)


class OptionARetryAndSettlementTests(unittest.TestCase):
    def test_scope_and_verify_failures_retry_in_place_and_second_fix_succeeds(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(
                role="kimiwork",
                verify_commands=[["python", "verify_ok.py"]],
            )
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            self.assertTrue(claim["claimed"])
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            self.assertTrue(wt.is_dir())
            self.assertTrue((wt / "deps").is_dir())
            self.assertTrue((wt / ".teamup" / "repo-map.md").is_file())

            # Attempt 1: out-of-scope modification is rejected in place, mounts and repo-map kept.
            outside = wt / "outside" / "bad.txt"
            outside.parent.mkdir(parents=True, exist_ok=True)
            outside.write_text("out of scope\n", encoding="utf-8")
            status, res1 = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": dispatch_id, "summary": "try 1", "passed": True},
            )
            self.assertEqual(status, 200, res1)
            self.assertTrue(res1["retryInPlace"])
            self.assertFalse(res1["settled"])
            self.assertEqual(res1["submitAttempt"], 1)
            self.assertEqual(res1["maxSubmitAttempts"], 3)
            self.assertEqual(res1["remainingSubmits"], 2)
            self.assertEqual(res1["reasonCode"], "headless_write_scope_mismatch")
            self.assertIn("outside/bad.txt", res1["outOfScopePaths"])
            self.assertEqual(res1["worktreePath"], str(wt))
            self.assertTrue(res1["conclusion"])
            self.assertNotIn("\n", res1["conclusion"])
            self.assertTrue(wt.is_dir())
            self.assertTrue((wt / "deps").is_dir())
            self.assertTrue((wt / ".teamup" / "repo-map.md").is_file())

            # Attempt 2: in-scope change fails verifyCommands (with secret in output) -> retry in place.
            outside.unlink()
            (wt / "src" / "allowed.txt").write_text("bad\n", encoding="utf-8")
            status, res2 = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": dispatch_id, "summary": "try 2", "passed": True},
            )
            self.assertEqual(status, 200, res2)
            self.assertTrue(res2["retryInPlace"])
            self.assertFalse(res2["settled"])
            self.assertEqual(res2["submitAttempt"], 2)
            self.assertEqual(res2["remainingSubmits"], 1)
            self.assertEqual(res2["reasonCode"], "verify_hook_failed")
            self.assertTrue(res2["conclusion"])
            self.assertNotIn("\n", res2["conclusion"])
            self.assertIsInstance(res2["verifyFailure"], dict)
            self.assertNotIn(SECRET_SK, json.dumps(res2, ensure_ascii=False))
            self.assertTrue(wt.is_dir())
            self.assertTrue((wt / "deps").is_dir())
            self.assertTrue((wt / ".teamup" / "repo-map.md").is_file())
            progress = harness.store.get_live_progress(dispatch_id)
            self.assertIsNotNone(progress)

            # Attempt 3: fix applied -> scoped commit succeeds, worktree cleaned, card passed & collect-ready.
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            status, res3 = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": dispatch_id, "summary": "修复完成并通过验收", "passed": True},
            )
            self.assertEqual(status, 200, res3)
            self.assertEqual(
                set(res3),
                {"ok", "accepted", "settled", "commitSha", "changedFiles"},
            )
            self.assertTrue(res3["ok"])
            self.assertTrue(res3["accepted"])
            self.assertTrue(res3["settled"])
            self.assertEqual(len(res3["commitSha"]), 40)
            self.assertIn("src/allowed.txt", res3["changedFiles"])
            self.assertFalse(wt.exists())
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["status"], "ready_to_accept")
            self.assertEqual(detail["cards"][0]["status"], "passed")
            self.assertEqual(detail["cards"][0]["commitSha"], res3["commitSha"])
            self.assertEqual(detail["cards"][0]["delivery"]["deliverySummary"], "修复完成并通过验收")
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            self.assertEqual(harness.app.mcp_leases.list_cards("kimiwork")["activeLeases"], [])

    def test_three_exhausted_submits_settle_failure_and_cleanup_worktree(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(
                role="kimiwork",
                verify_commands=[["python", "verify_ok.py"]],
                max_attempts=1,
            )
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("bad\n", encoding="utf-8")
            for expected_attempt in (1, 2, 3):
                status, res = harness.request(
                    "POST", "/api/mcp/worker/submit",
                    {"role": "kimiwork", "dispatchId": dispatch_id, "summary": "still bad", "passed": True},
                )
                self.assertEqual(status, 200, res)
                self.assertEqual(res["submitAttempt"], expected_attempt)
                self.assertEqual(res["remainingSubmits"], 3 - expected_attempt)
                if expected_attempt < 3:
                    self.assertTrue(res["retryInPlace"])
                    self.assertFalse(res["settled"])
                    self.assertTrue(wt.is_dir())
                else:
                    self.assertFalse(res["retryInPlace"])
                    self.assertTrue(res["settled"])
                    self.assertFalse(res["accepted"])
                    self.assertEqual(res["reasonCode"], "verify_hook_failed")
            self.assertFalse(wt.exists())
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "failed_exhausted")
            self.assertEqual(detail["cards"][0]["reasonCode"], "verify_hook_failed")

    def test_passed_false_captures_handoff_and_releases_lease(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("partial\n", encoding="utf-8")
            status, res = harness.request(
                "POST", "/api/mcp/worker/submit",
                {
                    "role": "kimiwork",
                    "dispatchId": card["dispatchId"],
                    "summary": "failed",
                    "passed": False,
                    "reason": "worker_aborted",
                },
            )
            self.assertEqual(status, 200, res)
            self.assertTrue(res["settled"])
            self.assertFalse(res["accepted"])
            self.assertEqual(res["reasonCode"], "worker_aborted")
            self.assertFalse(wt.exists())
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            handoff = harness.scheduler._handoff_context.get((run["runId"], "card-1"))
            self.assertIsNotNone(handoff)

    def test_non_code_consult_requires_summary_and_returns_workspace(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork", paths=[], artifact_type="consult")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            self.assertEqual(card["artifactType"], "consult")
            self.assertEqual(card["worktreePath"], "")
            self.assertEqual(card["workspacePath"], str(harness.repo))
            status, retry = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": card["dispatchId"], "summary": "", "passed": True},
            )
            self.assertEqual(status, 200, retry)
            self.assertTrue(retry["retryInPlace"])
            self.assertEqual(retry["submitAttempt"], 1)
            self.assertEqual(retry["remainingSubmits"], 2)
            status, done = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": card["dispatchId"], "summary": "研究结论完成", "passed": True},
            )
            self.assertEqual(status, 200, done)
            self.assertTrue(done["accepted"])
            self.assertTrue(done["settled"])
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "passed")
            self.assertEqual(detail["cards"][0]["delivery"]["deliverySummary"], "研究结论完成")


class LifecycleAuthAndHttpTests(unittest.TestCase):
    def test_cross_role_access_is_rejected_with_403(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            dispatch_id = claim["card"]["dispatchId"]
            for path, body in (
                ("/api/mcp/worker/heartbeat", {"role": "codex", "dispatchId": dispatch_id, "message": "hi"}),
                ("/api/mcp/worker/submit", {"role": "codex", "dispatchId": dispatch_id, "summary": "x"}),
                ("/api/mcp/worker/release", {"role": "codex", "dispatchId": dispatch_id}),
            ):
                status, payload = harness.request("POST", path, body)
                self.assertEqual(status, 403, (path, payload))
                self.assertEqual(payload["code"], "mcp_role_mismatch")
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "executing")
            status, payload = harness.request("GET", "/api/mcp/worker/cards?role=kimiwork", cli=False)
            self.assertEqual(status, 403)
            self.assertEqual(payload["code"], "cli_access_denied")
            status, payload = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"}, cli=False)
            self.assertEqual(status, 403)
            self.assertEqual(payload["code"], "cli_access_denied")

    def test_heartbeat_extends_lease_and_updates_live_progress(self) -> None:
        with _Harness() as harness:
            harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork", "leaseSec": 30})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            lease = harness.app.mcp_leases._leases[dispatch_id]
            self.assertGreaterEqual(lease.lease_expires_at - time.time(), 55)
            before = lease.lease_expires_at
            status, hb = harness.request(
                "POST", "/api/mcp/worker/heartbeat",
                {"role": "kimiwork", "dispatchId": dispatch_id, "message": f"working {SECRET_SK}", "extendSec": 600},
            )
            self.assertEqual(status, 200, hb)
            self.assertTrue(hb["ok"])
            self.assertGreaterEqual(lease.lease_expires_at, before)
            self.assertNotIn(SECRET_SK, json.dumps(hb, ensure_ascii=False))
            progress = harness.store.get_live_progress(dispatch_id)
            self.assertIsNotNone(progress)
            self.assertNotIn(SECRET_SK, json.dumps(progress, ensure_ascii=False))
            self.assertEqual(harness.app.mcp_leases.role_status("kimiwork")["activeLeases"], 1)
            self.assertTrue(harness.app.mcp_leases.role_status("kimiwork")["mcpConnected"])

    def test_cancellation_fence_cleans_worktree_and_lease(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            self.assertTrue(wt.is_dir())
            harness.store.cancel_run(run["taskRef"], runtime=harness.runtime, prune=False)
            status, hb = harness.request(
                "POST", "/api/mcp/worker/heartbeat",
                {"role": "kimiwork", "dispatchId": dispatch_id, "message": "late"},
            )
            self.assertEqual(status, 200, hb)
            self.assertEqual(hb, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
            self.assertFalse(wt.exists())
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)

            # submit cancellation fence on a fresh run
            run2 = harness.create_run(role="kimiwork", card_id="card-2", paths=["src/allowed.txt"])
            status, claim2 = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim2)
            card2 = claim2["card"]
            wt2 = Path(card2["worktreePath"])
            harness.store.cancel_run(run2["taskRef"], runtime=harness.runtime, prune=False)
            status, sub = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": card2["dispatchId"], "summary": "late", "passed": True},
            )
            self.assertEqual(status, 200, sub)
            self.assertEqual(sub, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
            self.assertFalse(wt2.exists())
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)

    def test_expired_lease_sweep_reclaims_worktree(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            wt = Path(card["worktreePath"])
            harness.app.mcp_leases._leases[card["dispatchId"]].lease_expires_at = time.time() - 10
            harness.scheduler._dispatch_available()
            self.assertFalse(wt.exists())
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["runs"][-1]["reasonCode"], "headless_timed_out")
            self.assertEqual(detail["cards"][0]["status"], "queued")

    def test_release_uses_mcp_worker_released_reason(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            dispatch_id = claim["card"]["dispatchId"]
            wt = Path(claim["card"]["worktreePath"])
            status, rel = harness.request(
                "POST", "/api/mcp/worker/release",
                {"role": "kimiwork", "dispatchId": dispatch_id},
            )
            self.assertEqual(status, 200, rel)
            self.assertTrue(rel["released"])
            self.assertEqual(rel["reasonCode"], "mcp_worker_released")
            self.assertFalse(wt.exists())
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["runs"][-1]["reasonCode"], "mcp_worker_released")
            self.assertEqual(detail["cards"][0]["runs"][-1]["reasonZh"], "桌面端 MCP 主动释放卡片")

    def test_wait_sets_stream_flag_does_not_pollute_slow_ops_and_tracks_watchers(self) -> None:
        with _Harness() as harness:
            result: dict = {}

            def do_wait() -> None:
                result["resp"] = harness.request(
                    "POST", "/api/mcp/worker/wait",
                    {"role": "kimiwork", "timeoutSec": 1},
                )

            thread = threading.Thread(target=do_wait)
            thread.start()
            _wait_for(lambda: harness.app.mcp_leases.role_status("kimiwork")["activeWatchers"] >= 1, timeout=2.0)
            status_info = harness.app.mcp_leases.role_status("kimiwork")
            self.assertTrue(status_info["mcpConnected"])
            self.assertGreaterEqual(status_info["activeWatchers"], 1)
            self.assertIsNotNone(status_info["lastSeenAt"])
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            status, payload = result["resp"]
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload, {"ok": True, "claimed": False, "timeout": True, "role": "kimiwork"})
            slow_ops = harness.diagnostics.snapshot()["slowOps"]
            wait_ops = [op for op in slow_ops if op.get("op") == "POST /api/mcp/worker/wait"]
            self.assertEqual(wait_ops, [])
            self.assertEqual(harness.app.mcp_leases.role_status("kimiwork")["activeWatchers"], 0)

    def test_wait_wakes_on_new_card_and_auto_claims(self) -> None:
        with _Harness() as harness:
            result: dict = {}

            def do_wait() -> None:
                result["resp"] = harness.request(
                    "POST", "/api/mcp/worker/wait",
                    {"role": "kimiwork", "timeoutSec": 5, "autoClaim": True},
                )

            thread = threading.Thread(target=do_wait)
            thread.start()
            time.sleep(0.2)
            run = harness.create_run(role="kimiwork")
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            status, payload = result["resp"]
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["claimed"])
            self.assertEqual(payload["card"]["cardId"], "card-1")
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "executing")

            # autoClaim=False reports availability without claiming.
            harness.app.mcp_leases.release(payload["card"]["dispatchId"], role="kimiwork", reason="done")
            status2, listing = harness.request("GET", "/api/mcp/worker/cards?role=kimiwork")
            self.assertEqual(status2, 200, listing)
            self.assertEqual(len(listing["cards"]), 1)
            status3, peek = harness.request(
                "POST", "/api/mcp/worker/wait",
                {"role": "kimiwork", "timeoutSec": 2, "autoClaim": False},
            )
            self.assertEqual(status3, 200, peek)
            self.assertFalse(peek["claimed"])
            self.assertEqual(peek["card"]["cardId"], "card-1")
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "queued")

    def test_status_card_exposes_mcp_capability_and_kimiwork_mcp(self) -> None:
        with _Harness() as harness:
            status, ops = harness.request("GET", "/api/ops/status")
            self.assertEqual(status, 200)
            card = ops["statusCard"]
            self.assertEqual(
                card["capabilities"]["mcpPullWorkers"],
                {"wired": True, "roles": ["geminiweb", "kimiwork"]},
            )
            mcp = card["hosts"]["kimiwork"]["mcp"]
            self.assertEqual(
                set(mcp),
                {
                    "mcpConnected",
                    "activeWatchers",
                    "activeLeases",
                    "lastSeenAt",
                    "maxConcurrency",
                    "perProjectConcurrency",
                    "maxActiveProjects",
                    "activeProjects",
                },
            )
            self.assertFalse(mcp["mcpConnected"])
            self.assertEqual(mcp["activeWatchers"], 0)
            self.assertEqual(mcp["activeLeases"], 0)
            self.assertIsNone(mcp["lastSeenAt"])

    def test_sandbox_mode_rejects_mcp_claim_and_writes_with_403(self) -> None:
        with _Harness(sandbox=True) as harness:
            for path in (
                "/api/mcp/worker/wait",
                "/api/mcp/worker/claim",
                "/api/mcp/worker/heartbeat",
                "/api/mcp/worker/submit",
                "/api/mcp/worker/release",
            ):
                status, payload = harness.request("POST", path, {"role": "kimiwork"})
                self.assertEqual(status, 403, (path, payload))
                self.assertEqual(payload["code"], "sandbox_read_only")
            with self.assertRaises(StoreError) as ctx:
                harness.app.mcp_leases.claim_next("kimiwork")
            self.assertEqual(ctx.exception.code, "sandbox_read_only")
            self.assertEqual(ctx.exception.status, 403)

    def test_reloader_snapshot_requires_mcp_bridge(self) -> None:
        self.assertIn(Path("src/teamupd/mcp_bridge.py"), set(reloader.REQUIRED_SNAPSHOT_FILES))
        self.assertIn("teamupd.mcp_bridge", set(reloader._STAGING_IMPORT_MODULES))
        self.assertIsInstance(McpLeaseManager, type)


class RegressionFenceAndValidationTests(unittest.TestCase):
    def test_pull_worker_roles_excludes_builtin_and_registered_roles(self) -> None:
        old = os.environ.pop("TEAMUP_MCP_PULL_ROLES", None)
        try:
            from teamupd.adapters import get_registry
            os.environ["TEAMUP_MCP_PULL_ROLES"] = "codex,antigravity,kimiwork,custom_pull"
            roles = pull_worker_roles()
            self.assertIn("kimiwork", roles)
            self.assertIn("custom_pull", roles)
            for builtin in ("codex", "antigravity", "opencode", "kimicode", "zcode", "dsh"):
                self.assertNotIn(builtin, roles)
            registered = set(get_registry().valid_roles(include_disabled=True))
            self.assertFalse((roles - {"kimiwork", "geminiweb"}) & registered)
        finally:
            if old is None:
                os.environ.pop("TEAMUP_MCP_PULL_ROLES", None)
            else:
                os.environ["TEAMUP_MCP_PULL_ROLES"] = old

    def test_local_commit_in_scope_passes_scope_check_and_submit(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork", verify_commands=[["python", "verify_ok.py"]])
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            _git(wt, "add", "src/allowed.txt")
            _git(
                wt,
                "-c", "user.name=MCP Worker",
                "-c", "user.email=worker@localhost",
                "commit", "--no-verify", "-q", "-m", "worker local commit",
            )
            lease = harness.app.mcp_leases._leases[card["dispatchId"]]
            scope = harness.runtime.check_scoped_changes(lease.handle, ["src/allowed.txt"])
            self.assertTrue(scope.ok, scope)
            self.assertIn("src/allowed.txt", scope.changed_paths)
            status, res = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": card["dispatchId"], "summary": "local commit ok", "passed": True},
            )
            self.assertEqual(status, 200, res)
            self.assertTrue(res.get("accepted"), res)
            self.assertTrue(res.get("settled"), res)
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "passed")

    def test_local_commit_out_of_scope_blocked_by_check_scoped_changes(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork", verify_commands=[["python", "verify_ok.py"]])
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            bad = wt / "outside" / "bad.txt"
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_text("out of scope\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(
                wt,
                "-c", "user.name=MCP Worker",
                "-c", "user.email=worker@localhost",
                "commit", "--no-verify", "-q", "-m", "sneaky out of scope commit",
            )
            lease = harness.app.mcp_leases._leases[dispatch_id]
            scope = harness.runtime.check_scoped_changes(lease.handle, ["src/allowed.txt"])
            self.assertFalse(scope.ok)
            self.assertEqual(scope.reason_code, "headless_write_scope_mismatch")
            self.assertIn("outside/bad.txt", scope.out_of_scope_paths)
            status, res = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": dispatch_id, "summary": "sneaky", "passed": True},
            )
            self.assertEqual(status, 200, res)
            self.assertTrue(res.get("retryInPlace"), res)
            self.assertEqual(res.get("reasonCode"), "headless_write_scope_mismatch")
            self.assertIn("outside/bad.txt", res.get("outOfScopePaths", []))
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "executing")
            harness.app.mcp_leases.release(dispatch_id, role="kimiwork", reason="cleanup")

    def test_heartbeat_cancel_does_not_dismantle_inflight_submit_worktree(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            entered = threading.Event()
            release_ev = threading.Event()
            original_commit = harness.runtime.commit_scoped_changes

            def pausing_commit(handle, paths, message):
                entered.set()
                self.assertTrue(release_ev.wait(5.0))
                return original_commit(handle, paths, message)

            harness.runtime.commit_scoped_changes = pausing_commit
            outcome: dict = {}

            def do_submit() -> None:
                try:
                    outcome["res"] = harness.app.mcp_leases.submit(
                        dispatch_id, role="kimiwork", summary="ok", passed=True,
                    )
                except Exception as exc:  # pragma: no cover - asserted below
                    outcome["exc"] = exc

            thread = threading.Thread(target=do_submit)
            thread.start()
            self.assertTrue(entered.wait(5.0))
            harness.store.cancel_run(run["taskRef"], runtime=harness.runtime, prune=False)
            hb = harness.app.mcp_leases.heartbeat(dispatch_id, role="kimiwork", message="late")
            self.assertEqual(hb, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
            self.assertTrue(wt.is_dir())
            self.assertEqual(harness.app.mcp_leases.active_count(), 1)
            release_ev.set()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("exc", outcome)
            self.assertEqual(outcome.get("res"), {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
            self.assertFalse(wt.exists())
            self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["status"], "cancelled")

    def test_concurrent_double_submit_rechecks_lease_under_lock(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            entered = threading.Event()
            release_ev = threading.Event()
            require_seen = threading.Event()
            original_commit = harness.runtime.commit_scoped_changes
            original_require = harness.app.mcp_leases._require_lease

            def pausing_commit(handle, paths, message):
                entered.set()
                self.assertTrue(release_ev.wait(5.0))
                return original_commit(handle, paths, message)

            def wrapped_require(did, role):
                lease = original_require(did, role)
                if threading.current_thread().name == "second-submit":
                    require_seen.set()
                return lease

            harness.runtime.commit_scoped_changes = pausing_commit
            harness.app.mcp_leases._require_lease = wrapped_require
            try:
                first: dict = {}
                second: dict = {}

                def do_first() -> None:
                    try:
                        first["res"] = harness.app.mcp_leases.submit(
                            dispatch_id, role="kimiwork", summary="first", passed=True,
                        )
                    except Exception as exc:  # pragma: no cover
                        first["exc"] = exc

                def do_second() -> None:
                    try:
                        second["res"] = harness.app.mcp_leases.submit(
                            dispatch_id, role="kimiwork", summary="second", passed=True,
                        )
                    except Exception as exc:
                        second["exc"] = exc

                t1 = threading.Thread(target=do_first, name="first-submit")
                t1.start()
                self.assertTrue(entered.wait(5.0))
                t2 = threading.Thread(target=do_second, name="second-submit")
                t2.start()
                self.assertTrue(require_seen.wait(5.0))
                time.sleep(0.05)
                release_ev.set()
                t1.join(timeout=10)
                t2.join(timeout=10)
                self.assertFalse(t1.is_alive())
                self.assertFalse(t2.is_alive())
                self.assertNotIn("exc", first)
                self.assertTrue(first["res"].get("accepted"), first)
                exc2 = second.get("exc")
                self.assertIsInstance(exc2, StoreError)
                self.assertEqual(exc2.code, "mcp_lease_not_found")
                self.assertEqual(exc2.status, 404)
                detail = harness.store.get_run_detail(run["taskRef"])
                card_detail = detail["cards"][0]
                self.assertEqual(card_detail["status"], "passed")
                self.assertEqual(card_detail["delivery"]["submitAttempts"], 1)
                self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            finally:
                harness.app.mcp_leases._require_lease = original_require
                harness.runtime.commit_scoped_changes = original_commit

    def test_concurrent_release_after_submit_rechecks_lease_under_lock(self) -> None:
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            card = claim["card"]
            dispatch_id = card["dispatchId"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            entered = threading.Event()
            release_ev = threading.Event()
            require_seen = threading.Event()
            original_commit = harness.runtime.commit_scoped_changes
            original_require = harness.app.mcp_leases._require_lease

            def pausing_commit(handle, paths, message):
                entered.set()
                self.assertTrue(release_ev.wait(5.0))
                return original_commit(handle, paths, message)

            def wrapped_require(did, role):
                lease = original_require(did, role)
                if threading.current_thread().name == "racing-release":
                    require_seen.set()
                return lease

            harness.runtime.commit_scoped_changes = pausing_commit
            harness.app.mcp_leases._require_lease = wrapped_require
            try:
                submitted: dict = {}
                released: dict = {}

                def do_submit() -> None:
                    try:
                        submitted["res"] = harness.app.mcp_leases.submit(
                            dispatch_id, role="kimiwork", summary="ok", passed=True,
                        )
                    except Exception as exc:  # pragma: no cover
                        submitted["exc"] = exc

                def do_release() -> None:
                    try:
                        released["res"] = harness.app.mcp_leases.release(
                            dispatch_id, role="kimiwork", reason="late-release",
                        )
                    except Exception as exc:
                        released["exc"] = exc

                t1 = threading.Thread(target=do_submit, name="submit-thread")
                t1.start()
                self.assertTrue(entered.wait(5.0))
                t2 = threading.Thread(target=do_release, name="racing-release")
                t2.start()
                self.assertTrue(require_seen.wait(5.0))
                time.sleep(0.05)
                release_ev.set()
                t1.join(timeout=10)
                t2.join(timeout=10)
                self.assertFalse(t1.is_alive())
                self.assertFalse(t2.is_alive())
                self.assertTrue(submitted["res"].get("accepted"), submitted)
                exc2 = released.get("exc")
                self.assertIsInstance(exc2, StoreError)
                self.assertEqual(exc2.code, "mcp_lease_not_found")
                self.assertEqual(exc2.status, 404)
                detail = harness.store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["cards"][0]["status"], "passed")
                self.assertEqual(harness.app.mcp_leases.active_count(), 0)
            finally:
                harness.app.mcp_leases._require_lease = original_require
                harness.runtime.commit_scoped_changes = original_commit

    def test_run_verify_forwards_cancel_check_and_persists_proc_meta(self) -> None:
        class _VerifyStore:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []
                self.cancelled = False
                self.raise_on_check = False

            def mark_dispatch_runtime(self, dispatch_id: str, **kwargs) -> None:
                self.calls.append((dispatch_id, kwargs))

            def is_dispatch_cancelled(self, dispatch_id: str) -> bool:
                if self.raise_on_check:
                    raise RuntimeError("store_unavailable")
                return self.cancelled

        class _VerifyScheduler:
            def __init__(self) -> None:
                self._stop = threading.Event()

        class _CaptureRuntime:
            def __init__(self) -> None:
                self.captured: dict = {}

            def run_verification(self, handle, commands, python_paths, **kwargs):
                self.captured = {
                    "handle": handle,
                    "commands": commands,
                    "python_paths": python_paths,
                    **kwargs,
                }
                return {"ok": True, "passed_count": len(commands), "total_count": len(commands)}

        store = _VerifyStore()
        scheduler = _VerifyScheduler()
        runtime = _CaptureRuntime()
        manager = McpLeaseManager(store, runtime, scheduler, object(), Path("."))
        lease = McpLease(dispatch_id="dsp-verify-1", role="kimiwork")
        res = manager._run_verify("handle-x", [["python", "-V"]], ["src"], lease=lease)
        self.assertTrue(res["ok"])
        self.assertEqual(runtime.captured["handle"], "handle-x")
        cancel_check = runtime.captured.get("cancel_check")
        on_proc_meta = runtime.captured.get("on_proc_meta")
        self.assertTrue(callable(cancel_check))
        self.assertTrue(callable(on_proc_meta))
        self.assertFalse(cancel_check())
        store.cancelled = True
        self.assertTrue(cancel_check())
        store.cancelled = False
        scheduler._stop.set()
        self.assertTrue(cancel_check())
        scheduler._stop.clear()
        self.assertFalse(cancel_check())
        self.assertEqual(runtime.captured.get("total_timeout"), 540.0)
        store.raise_on_check = True
        self.assertFalse(cancel_check())

        on_proc_meta({
            "state": "running", "pid": 4242, "pgid": 4243,
            "phase": "verify", "checkName": "verify-1",
        })
        did, kwargs = store.calls[-1]
        self.assertEqual(did, "dsp-verify-1")
        self.assertEqual(kwargs["pid"], 4242)
        self.assertEqual(kwargs["pgid"], 4243)
        self.assertFalse(kwargs["clear_pid"])
        self.assertEqual(kwargs["proc_meta"]["state"], "running")
        self.assertEqual(kwargs["proc_meta"]["phase"], "verify")

        on_proc_meta({"state": "launching", "phase": "verify", "checkName": "verify-1"})
        did2, kwargs2 = store.calls[-1]
        self.assertEqual(did2, "dsp-verify-1")
        self.assertIsNone(kwargs2["pid"])
        self.assertIsNone(kwargs2["pgid"])
        self.assertTrue(kwargs2["clear_pid"])
        self.assertEqual(kwargs2["proc_meta"]["state"], "launching")

    def test_claim_next_drain_fence_and_inflight_reservation(self) -> None:
        with _Harness() as harness:
            harness.create_run(role="kimiwork")
            entered = threading.Event()
            release_ev = threading.Event()
            original_prepare = harness.runtime.prepare_worktree

            def pausing_prepare(*args, **kwargs):
                handle = original_prepare(*args, **kwargs)
                entered.set()
                self.assertTrue(release_ev.wait(5.0))
                return handle

            harness.runtime.prepare_worktree = pausing_prepare
            result: dict = {}

            def do_claim() -> None:
                result["res"] = harness.app.mcp_leases.claim_next("kimiwork")

            thread = threading.Thread(target=do_claim)
            thread.start()
            self.assertTrue(entered.wait(5.0))
            self.assertEqual(harness.app.mcp_leases._inflight_claims, 1)
            self.assertEqual(harness.app.mcp_leases.active_count(), 1)
            harness.scheduler.begin_drain(reason="test_drain")
            self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.2))
            self.assertGreaterEqual(harness.scheduler.active_work_counts()["mcpLeases"], 1)
            release_ev.set()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertTrue(result["res"]["claimed"], result)
            self.assertEqual(harness.app.mcp_leases._inflight_claims, 0)
            self.assertEqual(harness.app.mcp_leases.active_count(), 1)
            harness.app.mcp_leases.release(result["res"]["card"]["dispatchId"], role="kimiwork")
            self.assertTrue(harness.scheduler.wait_until_drained(timeout=1.0))
            harness.scheduler.cancel_drain()

            # tx_fence must atomically reject a claim that races drain even if precheck was skipped.
            original_precheck = harness.app.mcp_leases._is_draining_or_paused
            harness.app.mcp_leases._is_draining_or_paused = lambda: False
            try:
                harness.scheduler.begin_drain(reason="race_drain")
                raced = harness.app.mcp_leases.claim_next("kimiwork")
            finally:
                harness.app.mcp_leases._is_draining_or_paused = original_precheck
                harness.scheduler.cancel_drain()
            self.assertEqual(raced, {"ok": True, "claimed": False, "card": None})
            self.assertEqual(harness.app.mcp_leases._inflight_claims, 0)

    def test_wait_for_card_filters_unmet_depends_and_blocking_decisions(self) -> None:
        with _Harness() as harness:
            from teamupd.adapters import get_registry
            active = list(get_registry().valid_roles(include_disabled=False))
            self.assertTrue(active)
            other_role = next((r for r in active if r != "kimiwork"), active[0])
            run = harness.store.create_run(
                project_id=harness.project["project_id"],
                title="dag filter",
                base_commit=harness.base_commit,
                cards=[
                    {
                        "cardId": "card-1", "title": "first", "summary": "upstream",
                        "paths": ["src/first.txt"], "eligibleRoles": [other_role],
                    },
                    {
                        "cardId": "card-2", "title": "second", "summary": "downstream",
                        "paths": ["src/second.txt"], "eligibleRoles": ["kimiwork"],
                        "dependsOn": ["card-1"],
                    },
                ],
                approval_mode="auto",
            )
            harness.store.approve_run(run["taskRef"])
            self.assertEqual(harness.app.mcp_leases._queued_cards("kimiwork"), [])
            waited = harness.app.mcp_leases.wait_for_card("kimiwork", timeout_sec=1, auto_claim=False)
            self.assertEqual(waited, {"ok": True, "claimed": False, "timeout": True, "role": "kimiwork"})

            run2 = harness.store.create_run(
                project_id=harness.project["project_id"],
                title="decision filter",
                base_commit=harness.base_commit,
                cards=[{
                    "cardId": "card-1", "title": "blocked", "summary": "needs decision",
                    "paths": ["src/blocked.txt"], "eligibleRoles": ["kimiwork"],
                }],
                approval_mode="auto",
                spec={"decisions": [{
                    "decisionId": "dec-1",
                    "title": "pick one",
                    "options": [{"id": "a", "label": "A"}],
                    "blocking": True,
                }]},
            )
            harness.store.approve_run(run2["taskRef"])
            self.assertEqual(harness.app.mcp_leases._queued_cards("kimiwork"), [])
            waited2 = harness.app.mcp_leases.wait_for_card("kimiwork", timeout_sec=1, auto_claim=False)
            self.assertEqual(waited2, {"ok": True, "claimed": False, "timeout": True, "role": "kimiwork"})

    def test_wait_for_card_returns_claim_error_without_retry_spin(self) -> None:
        with _Harness() as harness:
            harness.create_run(role="kimiwork")
            manager = harness.app.mcp_leases
            calls = {"n": 0}

            def failing_claim(role, *, lease_sec: int = 1800):
                calls["n"] += 1
                return {
                    "ok": False,
                    "claimed": False,
                    "code": "worktree_prepare_failed",
                    "error": "boom",
                }

            manager.claim_next = failing_claim
            res = manager.wait_for_card("kimiwork", timeout_sec=5, auto_claim=True)
            self.assertFalse(res.get("ok"))
            self.assertEqual(res.get("code"), "worktree_prepare_failed")
            self.assertEqual(calls["n"], 1)

    def test_infinity_json_and_nonfinite_numeric_inputs_return_400(self) -> None:
        with _Harness() as harness:
            status, payload = harness.request(
                "POST", "/api/mcp/worker/claim",
                {"role": "kimiwork", "leaseSec": float("inf")},
            )
            self.assertEqual(status, 400, payload)
            self.assertEqual(payload["code"], "invalid_json")

            run = harness.create_run(role="kimiwork")
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            dispatch_id = claim["card"]["dispatchId"]
            manager = harness.app.mcp_leases
            for call in (
                lambda: manager.claim_next("kimiwork", lease_sec=float("nan")),
                lambda: manager.wait_for_card("kimiwork", timeout_sec=float("inf")),
                lambda: manager.heartbeat(dispatch_id, role="kimiwork", extend_sec=float("inf")),
                lambda: manager._extend_lease(manager._leases[dispatch_id], float("nan")),
            ):
                with self.assertRaises(StoreError) as ctx:
                    call()
                self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "executing")
            manager.release(dispatch_id, role="kimiwork", reason="cleanup")


class R2RegressionTests(unittest.TestCase):
    def test_p0_1_cancel_query_read_failures_preserve_worktree_and_lease(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            run = harness.create_run(role="kimiwork", verify_commands=[["python", "verify_ok.py"]])
            claim = manager.claim_next("kimiwork")
            self.assertTrue(claim["claimed"], claim)
            card = claim["card"]
            did = card["dispatchId"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            lease = manager._leases[did]
            original_query = harness.store.is_dispatch_cancelled
            fail_state = {"left": 0}

            def flaky_cancel_check(dsid: str) -> bool:
                if fail_state["left"] > 0:
                    fail_state["left"] -= 1
                    raise sqlite3.OperationalError("database is locked")
                return original_query(dsid)

            harness.store.is_dispatch_cancelled = flaky_cancel_check
            try:
                # Single read failure during sweep must not treat unknown as cancelled.
                lease.lease_expires_at = time.time() - 5
                fail_state["left"] = 1
                self.assertEqual(manager.sweep_expired_leases(), 0)
                self.assertTrue(wt.is_dir())
                self.assertIs(manager._leases.get(did), lease)
                lease.lease_expires_at = time.time() + 1800
                self.assertEqual(manager.sweep_expired_leases(), 0)
                self.assertTrue(wt.is_dir())

                # Consecutive read failures across heartbeat/submit/sweep/verify preserve lease & worktree.
                fail_state["left"] = 100
                for _ in range(2):
                    with self.assertRaises(StoreError) as hb_ctx:
                        manager.heartbeat(did, role="kimiwork", message="still working")
                    self.assertEqual(hb_ctx.exception.code, "mcp_state_unavailable")
                    self.assertEqual(hb_ctx.exception.status, 503)
                lease.lease_expires_at = time.time() - 5
                self.assertEqual(manager.sweep_expired_leases(), 0)
                lease.lease_expires_at = time.time() + 1800
                for _ in range(2):
                    with self.assertRaises(StoreError) as sub_ctx:
                        manager.submit(did, role="kimiwork", summary="retry later", passed=True)
                    self.assertEqual(sub_ctx.exception.code, "mcp_state_unavailable")
                    self.assertEqual(sub_ctx.exception.status, 503)
                self.assertEqual(lease.submit_attempts, 0)
                verify_res = manager._run_verify(lease.handle, [["python", "verify_ok.py"]], [], lease=lease)
                self.assertTrue(getattr(verify_res, "ok", False), verify_res)
                self.assertTrue(wt.is_dir())
                self.assertIs(manager._leases.get(did), lease)
                self.assertGreaterEqual(manager.active_count(), 1)
            finally:
                fail_state["left"] = 0
                harness.store.is_dispatch_cancelled = original_query

            self.assertTrue(wt.is_dir())
            submit_res = manager.submit(did, role="kimiwork", summary="recovered deliver", passed=True)
            self.assertTrue(submit_res.get("accepted"), submit_res)
            self.assertTrue(submit_res.get("settled"), submit_res)
            self.assertFalse(wt.exists())
            self.assertEqual(manager.active_count(), 0)
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["cards"][0]["status"], "passed")
            self.assertEqual(detail["cards"][0]["commitSha"], submit_res["commitSha"])

            # True cancellation still reclaims worktree and lease.
            run2 = harness.create_run(role="kimiwork", card_id="card-2", paths=["src/second.txt"])
            claim2 = manager.claim_next("kimiwork")
            self.assertTrue(claim2["claimed"], claim2)
            did2 = claim2["card"]["dispatchId"]
            wt2 = Path(claim2["card"]["worktreePath"])
            self.assertTrue(wt2.is_dir())
            harness.store.cancel_run(run2["taskRef"], runtime=harness.runtime, prune=False)
            hb2 = manager.heartbeat(did2, role="kimiwork", message="late")
            self.assertEqual(hb2, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
            self.assertFalse(wt2.exists())
            self.assertEqual(manager.active_count(), 0)

    def test_p1_1_pending_settlement_queue_retries_without_reverify_or_recommit(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            manager.settlement_retry_interval_sec = 0.0
            original_finish = harness.store.finish_dispatch
            for idx, (artifact_type, after_write) in enumerate(
                [("code", False), ("code", True), ("consult", False), ("consult", True)]
            ):
                card_id = f"card-{idx + 1}"
                if artifact_type == "code":
                    rel_path = f"src/case_{idx}.txt"
                    verify_cmd = [
                        "python", "-c",
                        "import pathlib,sys; sys.exit(0 if pathlib.Path("
                        f"{rel_path!r}).read_text(encoding='utf-8').strip() == 'ok' else 1)",
                    ]
                    run = harness.create_run(
                        role="kimiwork", card_id=card_id, paths=[rel_path],
                        verify_commands=[verify_cmd],
                    )
                else:
                    run = harness.create_run(
                        role="kimiwork", card_id=card_id, paths=[], artifact_type="consult",
                    )
                claim = manager.claim_next("kimiwork")
                self.assertTrue(claim["claimed"], claim)
                card = claim["card"]
                did = card["dispatchId"]
                wt = Path(card["worktreePath"])
                if artifact_type == "code":
                    (wt / rel_path).write_text("ok\n", encoding="utf-8")
                counts = {"verify": 0, "commit": 0}
                original_verify = harness.runtime.run_verify
                original_commit = harness.runtime.commit_scoped_changes

                def counting_verify(*args, **kwargs):
                    counts["verify"] += 1
                    return original_verify(*args, **kwargs)

                def counting_commit(*args, **kwargs):
                    counts["commit"] += 1
                    return original_commit(*args, **kwargs)

                def failing_finish(dispatch_id, **kwargs):
                    if after_write:
                        original_finish(dispatch_id, **kwargs)
                    raise sqlite3.OperationalError("database is locked")

                harness.runtime.run_verify = counting_verify
                harness.runtime.commit_scoped_changes = counting_commit
                harness.store.finish_dispatch = failing_finish
                try:
                    res = manager.submit(
                        did, role="kimiwork", summary=f"deliver {artifact_type}", passed=True,
                    )
                    self.assertFalse(res.get("accepted"), (artifact_type, after_write, res))
                    self.assertFalse(res.get("settled"), (artifact_type, after_write, res))
                    self.assertTrue(res.get("settlementPending"), (artifact_type, after_write, res))
                    pending = manager._pending_settlements.get(did)
                    self.assertIsInstance(pending, dict)
                    self.assertEqual(pending.get("commit_sha"), res.get("commitSha"))
                    self.assertIsInstance(pending.get("delivery"), dict)
                    self.assertNotIn(did, manager._leases)
                    self.assertGreaterEqual(manager.active_count(), 1)
                    self.assertGreaterEqual(harness.scheduler.active_work_counts()["mcpLeases"], 1)
                    harness.scheduler.begin_drain(reason="pending_settlement")
                    try:
                        self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.1))
                    finally:
                        harness.scheduler.cancel_drain()
                    detail_before = harness.store.get_run_detail(run["taskRef"])
                    if after_write:
                        self.assertEqual(detail_before["cards"][0]["status"], "passed")
                    else:
                        self.assertNotEqual(detail_before["cards"][0]["status"], "passed")
                finally:
                    harness.runtime.run_verify = original_verify
                    harness.runtime.commit_scoped_changes = original_commit
                    harness.store.finish_dispatch = original_finish
                flushed = manager.flush_pending_settlements()
                self.assertEqual(flushed, 1, (artifact_type, after_write))
                self.assertNotIn(did, manager._pending_settlements)
                self.assertEqual(manager.active_count(), 0)
                detail = harness.store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["cards"][0]["status"], "passed")
                self.assertEqual(detail["cards"][0]["commitSha"], res.get("commitSha") or None)
                self.assertEqual(
                    detail["cards"][0]["delivery"]["deliverySummary"], f"deliver {artifact_type}",
                )
                if artifact_type == "code":
                    self.assertEqual(counts, {"verify": 1, "commit": 1})
                else:
                    self.assertEqual(counts, {"verify": 0, "commit": 0})
                self.assertEqual(manager.flush_pending_settlements(), 0)
                self.assertEqual(manager.sweep_expired_leases(), 0)
                events, _ = harness.store.list_events(since=0, limit=1000)
                handbacks = [
                    e for e in events
                    if e.get("kind") == "worker_handback"
                    and isinstance(e.get("meta"), dict)
                    and e["meta"].get("dispatchId") == did
                ]
                self.assertEqual(len(handbacks), 1)
                if artifact_type == "code":
                    self.assertEqual(counts, {"verify": 1, "commit": 1})

            # claim_next failure settlement also enters the durable pending queue instead of being swallowed.
            run_claim = harness.create_run(
                role="kimiwork", card_id="card-claim-fail", paths=["src/claim_fail.txt"],
            )
            original_prepare = harness.runtime.prepare_worktree

            def failing_prepare(*args, **kwargs):
                raise RuntimeError("worktree_prepare_boom")

            def failing_finish_claim(dispatch_id, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            harness.runtime.prepare_worktree = failing_prepare
            harness.store.finish_dispatch = failing_finish_claim
            try:
                failed = manager.claim_next("kimiwork")
                self.assertFalse(failed.get("ok"), failed)
                self.assertEqual(failed.get("code"), "worktree_prepare_failed")
                self.assertEqual(len(manager._pending_settlements), 1)
                self.assertGreaterEqual(manager.active_count(), 1)
            finally:
                harness.runtime.prepare_worktree = original_prepare
                harness.store.finish_dispatch = original_finish
            self.assertEqual(manager.flush_pending_settlements(), 1)
            self.assertEqual(manager._pending_settlements, {})
            self.assertEqual(manager.active_count(), 0)
            self.assertEqual(
                harness.store.get_run_detail(run_claim["taskRef"])["cards"][0]["status"], "queued",
            )

    def test_p1_2_turbo_auto_accept_and_cancel_settlement_hold_drain_placeholder(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            original_accept = harness.store.accept_run_safely

            def run_turbo_case(card_id: str, file_rel: str, *, fail_accept: bool) -> None:
                run = harness.create_run(
                    role="kimiwork", card_id=card_id, title="turbo card",
                    paths=[file_rel], approval_mode="turbo",
                )
                claim = manager.claim_next("kimiwork")
                self.assertTrue(claim["claimed"], claim)
                card = claim["card"]
                did = card["dispatchId"]
                wt = Path(card["worktreePath"])
                target = wt / file_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("ok\n", encoding="utf-8")
                entered = threading.Event()
                release_ev = threading.Event()
                calls = {"accept": 0}

                def pausing_accept(*args, **kwargs):
                    calls["accept"] += 1
                    entered.set()
                    self.assertTrue(release_ev.wait(5.0))
                    if fail_accept:
                        raise RuntimeError("merge failed")
                    return original_accept(*args, **kwargs)

                harness.store.accept_run_safely = pausing_accept
                outcome: dict = {}

                def do_submit() -> None:
                    try:
                        outcome["res"] = manager.submit(did, role="kimiwork", summary="turbo done", passed=True)
                    except Exception as exc:  # pragma: no cover
                        outcome["exc"] = exc

                thread = threading.Thread(target=do_submit)
                harness.scheduler.begin_drain(reason="turbo_placeholder")
                try:
                    thread.start()
                    self.assertTrue(entered.wait(5.0))
                    counts = harness.scheduler.active_work_counts()
                    self.assertGreaterEqual(counts["mcpLeases"], 1)
                    self.assertGreaterEqual(counts["workers"], 1)
                    self.assertGreaterEqual(counts["total"], 1)
                    self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.1))
                    release_ev.set()
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive())
                    self.assertNotIn("exc", outcome)
                    self.assertTrue(outcome["res"].get("accepted"), outcome)
                    self.assertEqual(harness.app.mcp_leases.active_count(), 0)
                    counts_after = harness.scheduler.active_work_counts()
                    self.assertEqual(counts_after["mcpLeases"], 0)
                    self.assertEqual(counts_after["total"], 0)
                    self.assertTrue(harness.scheduler.wait_until_drained(timeout=1.0))
                finally:
                    release_ev.set()
                    harness.store.accept_run_safely = original_accept
                    harness.scheduler.cancel_drain()

                self.assertEqual(calls["accept"], 1)
                detail = harness.store.get_run_detail(run["taskRef"])
                if fail_accept:
                    self.assertEqual(detail["status"], "ready_to_accept")
                else:
                    self.assertEqual(detail["status"], "accepted")
                self.assertEqual(manager._pending_settlements, {})

            run_turbo_case("turbo-ok", "src/turbo_ok.txt", fail_accept=False)
            run_turbo_case("turbo-fail", "src/turbo_fail.txt", fail_accept=True)

            # Cancellation settlement must also hold the drain placeholder before finish_dispatch.
            run = harness.create_run(role="kimiwork", card_id="cancel-card")
            claim = manager.claim_next("kimiwork")
            self.assertTrue(claim["claimed"], claim)
            did = claim["card"]["dispatchId"]
            wt = Path(claim["card"]["worktreePath"])
            harness.store.cancel_run(run["taskRef"], runtime=harness.runtime, prune=False)
            original_finish_dispatch = harness.scheduler._finish_dispatch
            entered_cancel = threading.Event()
            release_cancel = threading.Event()
            observed = {"active": 0}

            def pausing_finish_dispatch(dispatch_id, *args, **kwargs):
                observed["active"] = manager.active_count()
                entered_cancel.set()
                self.assertTrue(release_cancel.wait(5.0))
                return original_finish_dispatch(dispatch_id, *args, **kwargs)

            harness.scheduler._finish_dispatch = pausing_finish_dispatch
            cancel_outcome: dict = {}

            def do_cancel_submit() -> None:
                try:
                    cancel_outcome["res"] = manager.submit(did, role="kimiwork", summary="late", passed=True)
                except Exception as exc:  # pragma: no cover
                    cancel_outcome["exc"] = exc

            thread = threading.Thread(target=do_cancel_submit)
            harness.scheduler.begin_drain(reason="cancel_placeholder")
            try:
                thread.start()
                self.assertTrue(entered_cancel.wait(5.0))
                self.assertGreaterEqual(observed["active"], 1)
                self.assertGreaterEqual(manager.active_count(), 1)
                counts = harness.scheduler.active_work_counts()
                self.assertGreaterEqual(counts["mcpLeases"], 1)
                self.assertGreaterEqual(counts["total"], 1)
                self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.1))
                release_cancel.set()
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.assertNotIn("exc", cancel_outcome)
                self.assertEqual(
                    cancel_outcome["res"],
                    {"ok": False, "code": "dispatch_cancelled", "cancelled": True},
                )
                self.assertEqual(manager.active_count(), 0)
                self.assertTrue(harness.scheduler.wait_until_drained(timeout=1.0))
            finally:
                release_cancel.set()
                harness.scheduler._finish_dispatch = original_finish_dispatch
                harness.scheduler.cancel_drain()
            self.assertFalse(wt.exists())
            self.assertEqual(manager._pending_settlements, {})

    def test_p1_3_expired_lease_heartbeat_submit_and_inflight_submit_protection(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            finish_calls: list[str] = []
            original_finish = harness.scheduler._finish_dispatch

            def counting_finish(dispatch_id, *args, **kwargs):
                finish_calls.append(dispatch_id)
                return original_finish(dispatch_id, *args, **kwargs)

            harness.scheduler._finish_dispatch = counting_finish
            try:
                run = harness.create_run(role="kimiwork")
                claim = manager.claim_next("kimiwork")
                self.assertTrue(claim["claimed"], claim)
                did = claim["card"]["dispatchId"]
                wt = Path(claim["card"]["worktreePath"])
                lease = manager._leases[did]
                lease.lease_expires_at = time.time() - 1
                with self.assertRaises(StoreError) as ctx:
                    manager.heartbeat(did, role="kimiwork", message="late")
                self.assertEqual(ctx.exception.code, "mcp_lease_expired")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(finish_calls, [did])
                self.assertIsNone(manager._leases.get(did))
                self.assertFalse(wt.exists())
                self.assertEqual(manager.active_count(), 0)
                detail = harness.store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["cards"][0]["runs"][-1]["reasonCode"], "headless_timed_out")
                with self.assertRaises(StoreError) as ctx2:
                    manager.heartbeat(did, role="kimiwork", message="still late")
                self.assertEqual(ctx2.exception.code, "mcp_lease_not_found")
                self.assertEqual(ctx2.exception.status, 404)
                self.assertEqual(finish_calls, [did])
                self.assertEqual(manager.sweep_expired_leases(), 0)
                self.assertEqual(finish_calls, [did])

                # Expired submit is rejected before incrementing submitAttempts and settles only once.
                claim2 = manager.claim_next("kimiwork")
                self.assertTrue(claim2["claimed"], claim2)
                did2 = claim2["card"]["dispatchId"]
                wt2 = Path(claim2["card"]["worktreePath"])
                lease2 = manager._leases[did2]
                lease2.lease_expires_at = time.time() - 1
                with self.assertRaises(StoreError) as sctx:
                    manager.submit(did2, role="kimiwork", summary="late", passed=True)
                self.assertEqual(sctx.exception.code, "mcp_lease_expired")
                self.assertEqual(sctx.exception.status, 409)
                self.assertEqual(lease2.submit_attempts, 0)
                self.assertEqual(len(finish_calls), 2)
                self.assertEqual(finish_calls[-1], did2)
                self.assertFalse(wt2.exists())
                self.assertIsNone(manager._leases.get(did2))
                with self.assertRaises(StoreError) as sctx2:
                    manager.submit(did2, role="kimiwork", summary="late2", passed=True)
                self.assertEqual(sctx2.exception.code, "mcp_lease_not_found")
                self.assertEqual(len(finish_calls), 2)
                self.assertEqual(manager.sweep_expired_leases(), 0)
                self.assertEqual(len(finish_calls), 2)
            finally:
                harness.scheduler._finish_dispatch = original_finish

            # In-flight submit that expires mid-commit is not dismantled by heartbeat/sweep.
            harness.create_run(role="kimiwork", card_id="card-3", paths=["src/allowed.txt"])
            claim3 = manager.claim_next("kimiwork")
            self.assertTrue(claim3["claimed"], claim3)
            did3 = claim3["card"]["dispatchId"]
            wt3 = Path(claim3["card"]["worktreePath"])
            (wt3 / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            entered = threading.Event()
            release_ev = threading.Event()
            original_commit = harness.runtime.commit_scoped_changes

            def pausing_commit(handle, paths, message):
                entered.set()
                self.assertTrue(release_ev.wait(5.0))
                return original_commit(handle, paths, message)

            harness.runtime.commit_scoped_changes = pausing_commit
            outcome: dict = {}

            def do_submit() -> None:
                try:
                    outcome["res"] = manager.submit(did3, role="kimiwork", summary="inflight ok", passed=True)
                except Exception as exc:  # pragma: no cover
                    outcome["exc"] = exc

            thread = threading.Thread(target=do_submit)
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                manager._leases[did3].lease_expires_at = time.time() - 1
                with self.assertRaises(StoreError) as hctx:
                    manager.heartbeat(did3, role="kimiwork", message="expired during commit")
                self.assertEqual(hctx.exception.code, "mcp_lease_expired")
                self.assertEqual(hctx.exception.status, 409)
                self.assertTrue(wt3.is_dir())
                self.assertGreaterEqual(manager.active_count(), 1)
                self.assertEqual(manager.sweep_expired_leases(), 0)
                self.assertTrue(wt3.is_dir())
                self.assertEqual(manager.active_count(), 1)
            finally:
                release_ev.set()
                thread.join(timeout=10)
                harness.runtime.commit_scoped_changes = original_commit
            self.assertFalse(thread.is_alive())
            self.assertNotIn("exc", outcome)
            self.assertTrue(outcome["res"].get("accepted"), outcome)
            self.assertEqual(manager.active_count(), 0)
            self.assertFalse(wt3.exists())

    def test_p1_4_claim_projection_includes_confirmed_decisions_issue_version_and_artifact_spec(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            run = harness.create_run(
                role="kimiwork",
                card_id="dec-card",
                spec={"decisions": [{
                    "decisionId": "dec-1",
                    "title": "选择方案",
                    "options": [{"id": "a", "label": "方案 A"}, {"id": "b", "label": "方案 B"}],
                    "blocking": True,
                }]},
            )
            confirm = harness.store.confirm_task_decision(
                run["taskRef"],
                decision_id="dec-1",
                selected_option="a",
                expected_issue_version=1,
                note="采用方案 A",
            )
            self.assertEqual(confirm["issueVersion"], 2)
            status, payload = harness.request(
                "POST", "/api/mcp/worker/wait",
                {"role": "kimiwork", "timeoutSec": 5, "autoClaim": True},
            )
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload.get("claimed"), payload)
            card = payload["card"]
            self.assertEqual(card["issueVersion"], 2)
            self.assertEqual(len(card["confirmedDecisions"]), 1)
            conf = card["confirmedDecisions"][0]
            self.assertEqual(conf.get("decisionId"), "dec-1")
            self.assertEqual(conf.get("selectedOption"), "a")
            self.assertEqual(conf.get("issueVersion"), 2)
            self.assertEqual(conf.get("note"), "采用方案 A")
            self.assertIsInstance(card.get("artifactSpec"), dict)
            self.assertEqual(card["artifactSpec"], {})
            did = card["dispatchId"]
            harness.store.cancel_run(run["taskRef"], runtime=harness.runtime, prune=False)
            hb = manager.heartbeat(did, role="kimiwork")
            self.assertEqual(hb, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
            self.assertEqual(manager.active_count(), 0)

            for atype in ("file", "controlled_op", "consult", "research"):
                spec = {"path": f"out/{atype}.md", "nested": {"kind": atype}}
                run_nc = harness.create_run(
                    role="kimiwork",
                    card_id=f"{atype}-card",
                    paths=[],
                    artifact_type=atype,
                    artifact_spec=spec,
                )
                status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                self.assertEqual(status, 200, claim)
                self.assertTrue(claim.get("claimed"), (atype, claim))
                nc_card = claim["card"]
                self.assertEqual(nc_card["artifactType"], atype)
                self.assertEqual(nc_card["workspacePath"], str(harness.repo))
                self.assertEqual(nc_card["worktreePath"], "")
                self.assertEqual(nc_card["artifactSpec"], spec)
                self.assertEqual(nc_card["issueVersion"], 1)
                self.assertEqual(nc_card["confirmedDecisions"], [])
                nc_did = nc_card["dispatchId"]
                harness.store.cancel_run(run_nc["taskRef"], runtime=harness.runtime, prune=False)
                hb = manager.heartbeat(nc_did, role="kimiwork")
                self.assertEqual(hb, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})
                self.assertEqual(manager.active_count(), 0)

    def test_p1_5_http_boolean_wait_validation(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            run = harness.create_run(role="kimiwork")
            invalid_values = [
                ("null", None), ("unknown-str", "maybe"), ("off-str", "off"), ("empty-str", ""),
                ("int-one", 1), ("int-zero", 0), ("float", 1.5), ("array", []), ("object", {}),
            ]
            for label, value in invalid_values:
                status, payload = harness.request(
                    "POST", "/api/mcp/worker/wait",
                    {"role": "kimiwork", "timeoutSec": 1, "autoClaim": value},
                )
                self.assertEqual(status, 400, (label, payload))
                self.assertEqual(payload.get("code"), "invalid_mcp_param", (label, payload))
                status, payload = harness.request(
                    "POST", "/api/mcp/worker/wait",
                    {"role": "kimiwork", "timeoutSec": 1, "auto_claim": value},
                )
                self.assertEqual(status, 400, ("snake-" + label, payload))
                self.assertEqual(payload.get("code"), "invalid_mcp_param")
            status, payload = harness.request(
                "POST", "/api/mcp/worker/wait",
                {"role": "kimiwork", "timeoutSec": 1, "autoClaim": True, "auto_claim": False},
            )
            self.assertEqual(status, 400, payload)
            self.assertEqual(payload.get("code"), "invalid_mcp_param")
            self.assertEqual(manager.active_count(), 0)
            self.assertEqual(manager._leases, {})
            self.assertEqual(
                harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "queued",
            )

            for label, body in (
                ("bool-false", {"autoClaim": False}),
                ("str-false", {"autoClaim": "false"}),
                ("snake-zero", {"auto_claim": "0"}),
                ("snake-no", {"auto_claim": "no"}),
            ):
                status, payload = harness.request(
                    "POST", "/api/mcp/worker/wait",
                    {"role": "kimiwork", "timeoutSec": 1, **body},
                )
                self.assertEqual(status, 200, (label, payload))
                self.assertFalse(payload.get("claimed"), (label, payload))
                self.assertTrue(payload.get("available"), (label, payload))
                self.assertEqual(payload["card"]["cardId"], "card-1")
                self.assertEqual(manager.active_count(), 0)
                self.assertEqual(
                    harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "queued",
                )

    def test_p1_5_http_boolean_submit_validation(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            run = harness.create_run(role="kimiwork")
            status, claimed = harness.request(
                "POST", "/api/mcp/worker/wait",
                {"role": "kimiwork", "timeoutSec": 5},
            )
            self.assertEqual(status, 200, claimed)
            self.assertTrue(claimed.get("claimed"), claimed)
            card = claimed["card"]
            did = card["dispatchId"]
            wt = Path(card["worktreePath"])
            lease = manager._leases[did]
            invalid_values = [
                ("null", None), ("unknown-str", "maybe"), ("off-str", "off"), ("empty-str", ""),
                ("int-one", 1), ("int-zero", 0), ("float", 1.5), ("array", []), ("object", {}),
            ]
            for label, value in invalid_values:
                status, payload = harness.request(
                    "POST", "/api/mcp/worker/submit",
                    {"role": "kimiwork", "dispatchId": did, "summary": "bad", "passed": value},
                )
                self.assertEqual(status, 400, (label, payload))
                self.assertEqual(payload.get("code"), "invalid_mcp_param", (label, payload))
                self.assertEqual(lease.submit_attempts, 0)
                self.assertTrue(wt.is_dir())
                self.assertIs(manager._leases.get(did), lease)
            self.assertEqual(
                harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "executing",
            )
            status, res = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": did, "summary": "false str", "passed": "false"},
            )
            self.assertEqual(status, 200, res)
            self.assertFalse(res.get("accepted"), res)
            self.assertTrue(res.get("settled"), res)
            self.assertEqual(manager.active_count(), 0)
            self.assertFalse(wt.exists())

            status, claimed_b = harness.request(
                "POST", "/api/mcp/worker/wait",
                {"role": "kimiwork", "timeoutSec": 5, "autoClaim": True},
            )
            self.assertEqual(status, 200, claimed_b)
            self.assertTrue(claimed_b.get("claimed"), claimed_b)
            card_b = claimed_b["card"]
            wt_b = Path(card_b["worktreePath"])
            status, res_b = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": card_b["dispatchId"], "summary": "false bool", "passed": False},
            )
            self.assertEqual(status, 200, res_b)
            self.assertFalse(res_b.get("accepted"), res_b)
            self.assertTrue(res_b.get("settled"), res_b)
            self.assertEqual(manager.active_count(), 0)
            self.assertFalse(wt_b.exists())

    def test_p1_5_http_boolean_submit_true_and_default(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            for card_id, submit_extra in (
                ("card-true-bool", {"passed": True}),
                ("card-default", {}),
                ("card-true-str", {"passed": "true"}),
            ):
                rel_path = f"src/{card_id}.txt"
                harness.create_run(role="kimiwork", card_id=card_id, paths=[rel_path])
                status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                self.assertEqual(status, 200, claim)
                self.assertTrue(claim.get("claimed"), (card_id, claim))
                c = claim["card"]
                w = Path(c["worktreePath"])
                (w / rel_path).write_text("ok\n", encoding="utf-8")
                body = {"role": "kimiwork", "dispatchId": c["dispatchId"], "summary": f"ok {card_id}"}
                body.update(submit_extra)
                status, res_ok = harness.request("POST", "/api/mcp/worker/submit", body)
                self.assertEqual(status, 200, (card_id, res_ok))
                self.assertTrue(res_ok.get("accepted"), (card_id, res_ok))
                self.assertTrue(res_ok.get("settled"), (card_id, res_ok))
                self.assertEqual(manager.active_count(), 0)
                self.assertFalse(w.exists())

    def test_p2_1_total_verify_budget_aborts_sequential_commands(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            custom_manager = McpLeaseManager(
                harness.store, harness.runtime, harness.scheduler, object(), harness.root / "x",
                verify_total_timeout_sec=2.5,
            )
            self.assertEqual(custom_manager.verify_total_timeout_sec, 2.5)
            manager.verify_total_timeout_sec = 1.5
            harness.create_run(
                role="kimiwork",
                verify_commands=[
                    {"command": ["python", "-c", "import time; time.sleep(1)"], "timeoutSeconds": 5},
                    {"command": ["python", "-c", "import time; time.sleep(1)"], "timeoutSeconds": 5},
                ],
            )
            status, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claim)
            self.assertTrue(claim.get("claimed"), claim)
            card = claim["card"]
            wt = Path(card["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            started = time.monotonic()
            status, res = harness.request(
                "POST", "/api/mcp/worker/submit",
                {"role": "kimiwork", "dispatchId": card["dispatchId"], "summary": "too slow", "passed": True},
            )
            elapsed = time.monotonic() - started
            self.assertEqual(status, 200, res)
            self.assertTrue(res.get("retryInPlace"), res)
            self.assertFalse(res.get("settled"), res)
            self.assertEqual(res.get("reasonCode"), "verify_hook_timeout")
            self.assertEqual(res.get("submitAttempt"), 1)
            self.assertIsInstance(res.get("verifyFailure"), dict)
            self.assertIsNone(res["verifyFailure"].get("exitCode"))
            self.assertLess(elapsed, 6.0)
            self.assertTrue(wt.is_dir())

    def test_r2_p1_1_claim_and_wait_never_hand_out_card_when_cancel_state_unknown(self) -> None:
        with _Harness() as harness:
            clock = [100.0]
            manager = harness.app.mcp_leases
            manager._monotonic = lambda: clock[0]
            manager.settlement_retry_interval_sec = 2.0

            # Case A: card cancelled after mark_dispatch_runtime + single cancel-query error during wait(autoClaim=True).
            run1 = harness.create_run(role="kimiwork", card_id="r2-claim-cancel")
            orig_mark = harness.store.mark_dispatch_runtime
            orig_is_cancelled = harness.store.is_dispatch_cancelled
            injected = {"marked": False, "errored": False}

            def mark_then_cancel(dispatch_id, **kwargs):
                res = orig_mark(dispatch_id, **kwargs)
                if not injected["marked"] and kwargs.get("status") == "running":
                    injected["marked"] = True
                    harness.store.cancel_run(run1["taskRef"], runtime=harness.runtime, prune=False)
                return res

            def fail_once_cancel(dispatch_id):
                if injected["marked"] and not injected["errored"]:
                    injected["errored"] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_is_cancelled(dispatch_id)

            harness.store.mark_dispatch_runtime = mark_then_cancel
            harness.store.is_dispatch_cancelled = fail_once_cancel
            try:
                status, payload = harness.request(
                    "POST", "/api/mcp/worker/wait",
                    {"role": "kimiwork", "timeoutSec": 5, "autoClaim": True},
                )
            finally:
                harness.store.mark_dispatch_runtime = orig_mark
                harness.store.is_dispatch_cancelled = orig_is_cancelled

            self.assertEqual(status, 503, payload)
            self.assertEqual(payload.get("code"), "mcp_state_unavailable")
            self.assertEqual(manager._leases, {})
            self.assertEqual(len(manager._pending_claim_verifications), 1)
            did1 = next(iter(manager._pending_claim_verifications))
            wt1 = Path(manager._pending_claim_verifications[did1]["worktree_path"])
            self.assertTrue(wt1.is_dir())
            self.assertGreaterEqual(manager.active_count(), 1)
            harness.scheduler.begin_drain(reason="pending_claim_verify")
            try:
                self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.1))
            finally:
                harness.scheduler.cancel_drain()
            # Recover and sweep once clock advances past retry interval -> cancelled settled once & worktree removed.
            clock[0] += 3.0
            self.assertEqual(manager.sweep_expired_leases(), 1)
            self.assertEqual(manager._pending_claim_verifications, {})
            self.assertEqual(manager.active_count(), 0)
            self.assertFalse(wt1.exists())
            self.assertEqual(manager.sweep_expired_leases(), 0)
            self.assertEqual(harness.store.get_run_detail(run1["taskRef"])["status"], "cancelled")

            # Case B: non-cancelled card hits single cancel-query error during claim -> recovers and delivers via wait/claim.
            run2 = harness.create_run(role="kimiwork", card_id="r2-claim-ok", paths=["src/r2_ok.txt"])
            errored2 = {"done": False}

            def fail_once_cancel_ok(dispatch_id):
                if not errored2["done"]:
                    errored2["done"] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_is_cancelled(dispatch_id)

            harness.store.is_dispatch_cancelled = fail_once_cancel_ok
            try:
                status, payload = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.store.is_dispatch_cancelled = orig_is_cancelled

            self.assertEqual(status, 503, payload)
            self.assertEqual(payload.get("code"), "mcp_state_unavailable")
            self.assertEqual(manager._leases, {})
            self.assertEqual(len(manager._pending_claim_verifications), 1)
            did2 = next(iter(manager._pending_claim_verifications))
            wt2 = Path(manager._pending_claim_verifications[did2]["worktree_path"])
            self.assertTrue(wt2.is_dir())

            # After recovery, wait(autoClaim=True) resolves the pending claim and delivers the exact same dispatch.
            status, recovered = harness.request(
                "POST", "/api/mcp/worker/wait",
                {"role": "kimiwork", "timeoutSec": 5, "autoClaim": True},
            )
            self.assertEqual(status, 200, recovered)
            self.assertTrue(recovered.get("claimed"), recovered)
            self.assertEqual(recovered["card"]["dispatchId"], did2)
            self.assertEqual(manager._pending_claim_verifications, {})
            self.assertIn(did2, manager._leases)
            (wt2 / "src" / "r2_ok.txt").write_text("recovered\n", encoding="utf-8")
            done = manager.submit(did2, role="kimiwork", summary="ok after recovery", passed=True)
            self.assertTrue(done.get("accepted"), done)
            self.assertTrue(done.get("settled"), done)
            self.assertEqual(harness.store.get_run_detail(run2["taskRef"])["cards"][0]["status"], "passed")

    def test_r2_p1_2_authoritative_dispatch_settlement_rejects_cancelled_and_stale_dispatches(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            manager.settlement_retry_interval_sec = 0.0

            # Case A: code card cancelled before commit_scoped_changes returns + is_dispatch_cancelled throws while finish_dispatch hits real SQLite.
            run_code = harness.create_run(role="kimiwork", card_id="r2-commit-cancel", paths=["src/allowed.txt"])
            claim_code = manager.claim_next("kimiwork")
            self.assertTrue(claim_code["claimed"], claim_code)
            did_code = claim_code["card"]["dispatchId"]
            wt_code = Path(claim_code["card"]["worktreePath"])
            (wt_code / "src" / "allowed.txt").write_text("race\n", encoding="utf-8")

            orig_commit = harness.runtime.commit_scoped_changes
            orig_is_cancelled = harness.store.is_dispatch_cancelled
            commit_ran = {"yes": False}

            def commit_then_cancel(handle, paths, message):
                res = orig_commit(handle, paths, message)
                harness.store.cancel_run(run_code["taskRef"], runtime=harness.runtime, prune=False)
                commit_ran["yes"] = True
                return res

            def cancel_read_broken_after_commit(dispatch_id):
                if commit_ran["yes"]:
                    raise sqlite3.OperationalError("database is locked")
                return orig_is_cancelled(dispatch_id)

            harness.runtime.commit_scoped_changes = commit_then_cancel
            harness.store.is_dispatch_cancelled = cancel_read_broken_after_commit
            try:
                status, res = harness.request(
                    "POST", "/api/mcp/worker/submit",
                    {"role": "kimiwork", "dispatchId": did_code, "summary": "raced", "passed": True},
                )
            finally:
                harness.runtime.commit_scoped_changes = orig_commit
                harness.store.is_dispatch_cancelled = orig_is_cancelled

            self.assertEqual(status, 200, res)
            self.assertFalse(res.get("ok"), res)
            self.assertEqual(res.get("code"), "dispatch_cancelled")
            self.assertTrue(res.get("cancelled"))
            self.assertNotIn("accepted", res)
            detail_code = harness.store.get_run_detail(run_code["taskRef"])
            self.assertEqual(detail_code["status"], "cancelled")
            self.assertIsNone(detail_code["cards"][0]["commitSha"])

            # Case B: non-code consult card cancelled between pre-check and finish_dispatch.
            run_nc = harness.create_run(role="kimiwork", card_id="r2-nc-cancel", paths=[], artifact_type="consult")
            claim_nc = manager.claim_next("kimiwork")
            did_nc = claim_nc["card"]["dispatchId"]
            orig_finish = harness.store.finish_dispatch

            def cancel_before_finish(dispatch_id, **kwargs):
                harness.store.cancel_run(run_nc["taskRef"], runtime=harness.runtime, prune=False)
                return orig_finish(dispatch_id, **kwargs)

            harness.store.finish_dispatch = cancel_before_finish
            try:
                res_nc = manager.submit(did_nc, role="kimiwork", summary="consult raced", passed=True)
            finally:
                harness.store.finish_dispatch = orig_finish
            self.assertEqual(res_nc, {"ok": False, "code": "dispatch_cancelled", "cancelled": True})

            # Case C: re-dispatched old dispatch (d1 failed, d2 passed) never reads d2's passed status as d1 accepted.
            run_retry = harness.create_run(role="kimiwork", card_id="r2-stale", paths=[], artifact_type="consult", max_attempts=2)
            c1 = manager.claim_next("kimiwork")
            d1 = c1["card"]["dispatchId"]
            manager.release(d1, role="kimiwork", reason="retry me")
            c2 = manager.claim_next("kimiwork")
            d2 = c2["card"]["dispatchId"]
            ok2 = manager.submit(d2, role="kimiwork", summary="attempt 2 passed", passed=True)
            self.assertTrue(ok2.get("accepted"), ok2)
            detail_retry = harness.store.get_run_detail(run_retry["taskRef"])
            self.assertEqual(manager._inspect_settled_dispatch(detail_retry, d1)[0], "failed")
            self.assertEqual(manager._inspect_settled_dispatch(detail_retry, d2)[0], "accepted")

            # Case D: delayed pending settlement for a turbo card cancelled while pending never triggers accept_run_safely.
            run_turbo = harness.create_run(
                role="kimiwork", card_id="r2-delayed-cancel", paths=["src/allowed.txt"], approval_mode="turbo",
            )
            ct = manager.claim_next("kimiwork")
            dt = ct["card"]["dispatchId"]
            wt_t = Path(ct["card"]["worktreePath"])
            (wt_t / "src" / "allowed.txt").write_text("delayed\n", encoding="utf-8")
            accept_calls = {"n": 0}
            orig_accept = harness.store.accept_run_safely

            def fail_finish_once(dispatch_id, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            def spy_accept(*args, **kwargs):
                accept_calls["n"] += 1
                return orig_accept(*args, **kwargs)

            harness.store.finish_dispatch = fail_finish_once
            harness.store.accept_run_safely = spy_accept
            try:
                res_t = manager.submit(dt, role="kimiwork", summary="pending turbo", passed=True)
                self.assertFalse(res_t.get("accepted"), res_t)
                self.assertFalse(res_t.get("settled"), res_t)
                self.assertTrue(res_t.get("settlementPending"), res_t)
            finally:
                harness.store.finish_dispatch = orig_finish
            try:
                harness.store.cancel_run(run_turbo["taskRef"], runtime=harness.runtime, prune=False)
                self.assertEqual(manager.flush_pending_settlements(), 1)
            finally:
                harness.store.accept_run_safely = orig_accept
            self.assertEqual(accept_calls["n"], 0)
            self.assertEqual(harness.store.get_run_detail(run_turbo["taskRef"])["status"], "cancelled")

    def test_r2_p1_3_pending_settlement_backoff_prevents_busy_loop(self) -> None:
        with _Harness() as harness:
            clock = [100.0]
            manager = harness.app.mcp_leases
            manager._monotonic = lambda: clock[0]
            manager.settlement_retry_interval_sec = 2.0

            run1 = harness.create_run(role="kimiwork", card_id="r2-backoff-1", paths=[], artifact_type="consult")
            claim1 = manager.claim_next("kimiwork")
            did1 = claim1["card"]["dispatchId"]

            orig_finish = harness.store.finish_dispatch
            fail_calls = {"d1": 0, "d2": 0}
            fail_d1 = {"on": True}

            def selective_failing_finish(dispatch_id, **kwargs):
                if dispatch_id == did1:
                    fail_calls["d1"] += 1
                    if fail_d1["on"]:
                        raise sqlite3.OperationalError("database is locked")
                else:
                    fail_calls["d2"] += 1
                return orig_finish(dispatch_id, **kwargs)

            harness.store.finish_dispatch = selective_failing_finish
            harness.scheduler.begin_drain(reason="backoff_check", reload=True)
            try:
                res1 = manager.submit(did1, role="kimiwork", summary="pending consult", passed=True)
                self.assertFalse(res1.get("accepted"), res1)
                self.assertFalse(res1.get("settled"), res1)
                self.assertTrue(res1.get("settlementPending"), res1)
                self.assertEqual(fail_calls["d1"], 1)
                self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.05))

                # Even with real scheduler._loop + wakeups and repeated sweeps at the same monotonic timestamp, no retry spin occurs.
                harness.scheduler._stop.clear()
                loop_thread = threading.Thread(target=harness.scheduler._loop, daemon=True)
                loop_thread.start()
                try:
                    for _ in range(10):
                        harness.scheduler.wake()
                        manager.sweep_expired_leases()
                    time.sleep(0.08)
                    self.assertEqual(fail_calls["d1"], 1)

                    # Advancing past first backoff (2s) triggers exactly 1 retry; immediate repeats stay blocked by 4s backoff.
                    clock[0] += 2.1
                    manager.sweep_expired_leases()
                    self.assertEqual(fail_calls["d1"], 2)
                    for _ in range(5):
                        manager.sweep_expired_leases()
                    self.assertEqual(fail_calls["d1"], 2)

                    # Other unrelated settlements are unaffected by did1's backoff.
                    harness.scheduler.cancel_drain()
                    from unittest import mock as _mock
                    with _mock.patch.dict(os.environ, {"TEAMUP_MCP_PULL_ROLES": "desktopqa"}):
                        run2 = harness.create_run(role="desktopqa", card_id="r2-backoff-2", paths=[], artifact_type="consult")
                        claim2 = manager.claim_next("desktopqa")
                        self.assertTrue(claim2.get("claimed"), claim2)
                        did2 = claim2["card"]["dispatchId"]
                        res2 = manager.submit(did2, role="desktopqa", summary="other ok", passed=True)
                    self.assertTrue(res2.get("accepted"), res2)
                    self.assertEqual(fail_calls["d2"], 1)
                    self.assertEqual(harness.store.get_run_detail(run2["taskRef"])["cards"][0]["status"], "passed")

                    # Clear fault and advance past second backoff (4s) -> settles exactly once.
                    harness.scheduler.begin_drain(reason="backoff_recover", reload=True)
                    fail_d1["on"] = False
                    clock[0] += 4.1
                    harness.scheduler.wake()
                    self.assertTrue(harness.scheduler.wait_until_drained(timeout=2.0))
                finally:
                    harness.scheduler._stop.set()
                    harness.scheduler.wake()
                    loop_thread.join(timeout=5.0)
            finally:
                harness.store.finish_dispatch = orig_finish
                harness.scheduler.cancel_drain()

            self.assertEqual(fail_calls["d1"], 3)
            self.assertEqual(manager._pending_settlements, {})
            self.assertEqual(harness.store.get_run_detail(run1["taskRef"])["cards"][0]["status"], "passed")

    def test_r2_p1_4_heartbeat_lock_wait_expiry_and_expired_release(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases

            # Case A: heartbeat passes cancel check before expiry, blocks on manager._lock across expiry, must reject 409.
            run1 = harness.create_run(role="kimiwork", card_id="r2-hb-lock", paths=[], artifact_type="consult")
            claim1 = manager.claim_next("kimiwork")
            did1 = claim1["card"]["dispatchId"]
            lease1 = manager._leases[did1]
            orig_is_cancelled = harness.store.is_dispatch_cancelled
            cancel_checked = threading.Event()
            proceed_after_cancel = threading.Event()

            def pausing_cancel_check(dispatch_id):
                res = orig_is_cancelled(dispatch_id)
                cancel_checked.set()
                self.assertTrue(proceed_after_cancel.wait(5.0))
                return res

            harness.store.is_dispatch_cancelled = pausing_cancel_check
            hb_result: dict = {}

            def run_hb() -> None:
                try:
                    hb_result["res"] = manager.heartbeat(did1, role="kimiwork", message="late behind lock")
                except Exception as exc:
                    hb_result["exc"] = exc

            t = threading.Thread(target=run_hb)
            try:
                t.start()
                self.assertTrue(cancel_checked.wait(5.0))
                with manager._lock:
                    lease1.lease_expires_at = time.time() + 0.12
                    proceed_after_cancel.set()
                    time.sleep(0.22)
                t.join(timeout=5.0)
            finally:
                proceed_after_cancel.set()
                harness.store.is_dispatch_cancelled = orig_is_cancelled
            self.assertFalse(t.is_alive())
            self.assertIsInstance(hb_result.get("exc"), StoreError)
            self.assertEqual(hb_result["exc"].code, "mcp_lease_expired")
            self.assertEqual(hb_result["exc"].status, 409)
            self.assertIsNone(manager._leases.get(did1))
            detail1 = harness.store.get_run_detail(run1["taskRef"])
            self.assertEqual(detail1["cards"][0]["runs"][-1]["reasonCode"], "headless_timed_out")
            harness.store.cancel_run(run1["taskRef"], runtime=harness.runtime, prune=False)

            # Case B: expired lease calling release() must reject 409 and preserve headless_timed_out attribution.
            run2 = harness.create_run(role="kimiwork", card_id="r2-rel-exp", paths=[], artifact_type="consult")
            claim2 = manager.claim_next("kimiwork")
            did2 = claim2["card"]["dispatchId"]
            manager._leases[did2].lease_expires_at = time.time() - 1.0
            with self.assertRaises(StoreError) as rctx:
                manager.release(did2, role="kimiwork", reason="late release")
            self.assertEqual(rctx.exception.code, "mcp_lease_expired")
            self.assertEqual(rctx.exception.status, 409)
            self.assertIsNone(manager._leases.get(did2))
            self.assertEqual(manager.active_count(), 0)
            detail2 = harness.store.get_run_detail(run2["taskRef"])
            self.assertEqual(detail2["cards"][0]["runs"][-1]["reasonCode"], "headless_timed_out")
            self.assertEqual(manager.sweep_expired_leases(), 0)

    def test_r2_p2_1_failure_and_release_report_settlement_pending_honestly(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            manager.settlement_retry_interval_sec = 0.0
            orig_finish = harness.store.finish_dispatch

            for after_write in (False, True):
                for mode in ("release", "submit_false", "exhausted_summary"):
                    run = harness.create_run(
                        role="kimiwork",
                        card_id=f"r2-p21-{mode}-{'aw' if after_write else 'bw'}",
                        paths=[],
                        artifact_type="consult",
                    )
                    claim = manager.claim_next("kimiwork")
                    did = claim["card"]["dispatchId"]

                    def failing_finish(dispatch_id, **kwargs):
                        if after_write:
                            orig_finish(dispatch_id, **kwargs)
                        raise sqlite3.OperationalError("database is locked")

                    harness.store.finish_dispatch = failing_finish
                    try:
                        if mode == "release":
                            res = manager.release(did, role="kimiwork", reason="cannot continue")
                            self.assertTrue(res.get("released"), res)
                        elif mode == "submit_false":
                            res = manager.submit(did, role="kimiwork", summary="failed", passed=False, reason="err")
                        else:
                            r1 = manager.submit(did, role="kimiwork", summary="", passed=True)
                            self.assertTrue(r1.get("retryInPlace"), r1)
                            r2 = manager.submit(did, role="kimiwork", summary="", passed=True)
                            self.assertTrue(r2.get("retryInPlace"), r2)
                            res = manager.submit(did, role="kimiwork", summary="", passed=True)
                    finally:
                        harness.store.finish_dispatch = orig_finish

                    self.assertFalse(res.get("accepted"), (mode, after_write, res))
                    self.assertFalse(res.get("settled"), (mode, after_write, res))
                    self.assertTrue(res.get("settlementPending"), (mode, after_write, res))
                    self.assertNotIn(did, manager._leases)
                    self.assertIn(did, manager._pending_settlements)
                    self.assertGreaterEqual(manager.active_count(), 1)
                    harness.scheduler.begin_drain(reason="p21_pending")
                    try:
                        self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.05))
                    finally:
                        harness.scheduler.cancel_drain()

                    self.assertEqual(manager.flush_pending_settlements(), 1)
                    self.assertEqual(manager._pending_settlements, {})
                    self.assertEqual(manager.active_count(), 0)
                    self.assertEqual(manager.flush_pending_settlements(), 0)
                    detail = harness.store.get_run_detail(run["taskRef"])
                    self.assertNotEqual(detail["cards"][0]["status"], "executing")
                    harness.store.cancel_run(run["taskRef"], runtime=harness.runtime, prune=False)

    def test_r3_p1_1_undelivered_claim_atomic_requeue_matrix_and_delivered_controls(self) -> None:
        with _Harness() as harness:
            clock = [100.0]
            manager = harness.app.mcp_leases
            manager._monotonic = lambda: clock[0]
            manager.settlement_retry_interval_sec = 2.0
            orig_is_cancelled = harness.store.is_dispatch_cancelled

            def trigger_undelivered_503(run_ref: str, *, role: str = "kimiwork") -> str:
                errored = {"done": False}

                def fail_once(dispatch_id):
                    if not errored["done"]:
                        errored["done"] = True
                        raise sqlite3.OperationalError("database is locked")
                    return orig_is_cancelled(dispatch_id)

                harness.store.is_dispatch_cancelled = fail_once
                try:
                    status, payload = harness.request("POST", "/api/mcp/worker/claim", {"role": role})
                finally:
                    harness.store.is_dispatch_cancelled = orig_is_cancelled
                self.assertEqual(status, 503, payload)
                self.assertEqual(payload.get("code"), "mcp_state_unavailable")
                self.assertEqual(manager._leases, {})
                self.assertEqual(manager.active_count(), 1)
                self.assertEqual(len(manager._pending_claim_verifications), 1)
                return next(iter(manager._pending_claim_verifications))

            # 4-case matrix: (drain_sweep | expire_sweep) x (controlled_op | consult), max_attempts=1
            for mode in ("drain_sweep", "expire_sweep"):
                for atype in ("controlled_op", "consult"):
                    run = harness.create_run(
                        role="kimiwork",
                        card_id=f"r3-{mode}-{atype}",
                        paths=[],
                        artifact_type=atype,
                        max_attempts=1,
                    )
                    did = trigger_undelivered_503(run["taskRef"])
                    if mode == "drain_sweep":
                        harness.scheduler.begin_drain(reason="r3_matrix", reload=True)
                        clock[0] += 40.0
                        try:
                            self.assertEqual(manager.sweep_expired_leases(), 1)
                            self.assertTrue(harness.scheduler.wait_until_drained(timeout=0.1))
                        finally:
                            harness.scheduler.cancel_drain()
                    else:
                        manager._pending_claim_verifications[did]["expires_at"] = time.time() - 1.0
                        clock[0] += 4000.0
                        self.assertEqual(manager.sweep_expired_leases(), 1)

                    self.assertEqual(manager._pending_claim_verifications, {})
                    self.assertEqual(manager._pending_settlements, {})
                    self.assertEqual(manager.active_count(), 0)
                    detail = harness.store.get_run_detail(run["taskRef"])
                    self.assertEqual(detail["status"], "running", (mode, atype, detail))
                    card = detail["cards"][0]
                    self.assertEqual(card["status"], "queued", (mode, atype, card))
                    self.assertEqual(card["attempt"], 0, (mode, atype, card))
                    self.assertIsNone(card["reasonCode"], (mode, atype, card))

                    # Verify card can actually be claimed ONCE after recovery and delivered cleanly without duplicate delivery.
                    status, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                    self.assertEqual(status, 200, claimed)
                    self.assertTrue(claimed.get("claimed"), claimed)
                    new_did = claimed["card"]["dispatchId"]
                    self.assertNotEqual(new_did, did)
                    self.assertEqual(claimed["card"]["attempt"], 1)
                    # Second claim while already active must NOT duplicate-deliver.
                    status2, claimed2 = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                    self.assertEqual(status2, 200, claimed2)
                    self.assertFalse(claimed2.get("claimed"), claimed2)
                    done = manager.submit(new_did, role="kimiwork", summary=f"ok {atype}", passed=True)
                    self.assertTrue(done.get("accepted"), done)
                    self.assertTrue(done.get("settled"), done)
                    self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "passed")

            # Next-claim discovers expired undelivered controlled_op -> atomically requeues and immediately claims attempt 1.
            run_next = harness.create_run(
                role="kimiwork", card_id="r3-next-claim-exp", paths=[], artifact_type="controlled_op", max_attempts=1,
            )
            did_next = trigger_undelivered_503(run_next["taskRef"])
            manager._pending_claim_verifications[did_next]["expires_at"] = time.time() - 1.0
            status, claimed_next = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(status, 200, claimed_next)
            self.assertTrue(claimed_next.get("claimed"), claimed_next)
            self.assertNotEqual(claimed_next["card"]["dispatchId"], did_next)
            self.assertEqual(claimed_next["card"]["attempt"], 1)
            done_next = manager.submit(claimed_next["card"]["dispatchId"], role="kimiwork", summary="ok next", passed=True)
            self.assertTrue(done_next.get("accepted"), done_next)

            # shutdown_all on undelivered controlled_op -> atomically requeues without readback lock.
            run_shut = harness.create_run(
                role="kimiwork", card_id="r3-shutdown-undelivered", paths=[], artifact_type="controlled_op", max_attempts=1,
            )
            trigger_undelivered_503(run_shut["taskRef"])
            manager.shutdown_all()
            detail_shut = harness.store.get_run_detail(run_shut["taskRef"])
            self.assertEqual(detail_shut["cards"][0]["status"], "queued")
            self.assertEqual(detail_shut["cards"][0]["attempt"], 0)
            harness.store.cancel_run(run_shut["taskRef"], runtime=harness.runtime, prune=False)

            # Requeue DB failure retains pending settlement + drain placeholder until recovered.
            run_retry_db = harness.create_run(
                role="kimiwork", card_id="r3-requeue-db-fail", paths=[], artifact_type="controlled_op", max_attempts=1,
            )
            did_db = trigger_undelivered_503(run_retry_db["taskRef"])
            orig_requeue = harness.store.requeue_undelivered_dispatch

            def fail_requeue(dispatch_id, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            harness.store.requeue_undelivered_dispatch = fail_requeue
            harness.scheduler.begin_drain(reason="r3_db_fail", reload=True)
            try:
                manager._pending_claim_verifications[did_db]["expires_at"] = time.time() - 1.0
                clock[0] += 40.0
                self.assertEqual(manager.sweep_expired_leases(), 1)
                self.assertIn(did_db, manager._pending_settlements)
                self.assertGreaterEqual(manager.active_count(), 1)
                self.assertFalse(harness.scheduler.wait_until_drained(timeout=0.05))
            finally:
                harness.store.requeue_undelivered_dispatch = orig_requeue
            clock[0] += 40.0
            self.assertEqual(manager.flush_pending_settlements(), 1)
            self.assertTrue(harness.scheduler.wait_until_drained(timeout=0.1))
            harness.scheduler.cancel_drain()
            detail_db = harness.store.get_run_detail(run_retry_db["taskRef"])
            self.assertEqual(detail_db["cards"][0]["status"], "queued")
            self.assertEqual(detail_db["cards"][0]["attempt"], 0)
            harness.store.cancel_run(run_retry_db["taskRef"], runtime=harness.runtime, prune=False)

            # Cancelled terminal state is preserved by requeue_undelivered_dispatch (never resurrects to queued).
            run_canc = harness.create_run(
                role="kimiwork", card_id="r3-requeue-cancel-preserve", paths=[], artifact_type="controlled_op", max_attempts=1,
            )
            did_canc = trigger_undelivered_503(run_canc["taskRef"])
            harness.store.cancel_run(run_canc["taskRef"], runtime=harness.runtime, prune=False)
            harness.store.requeue_undelivered_dispatch(did_canc, summary="late requeue")
            manager._pending_claim_verifications.pop(did_canc, None)
            self.assertEqual(harness.store.get_run_detail(run_canc["taskRef"])["status"], "cancelled")

            # Reverse controls: DELIVERED controlled_op MUST retain readback_required_before_retry (even with magic reason string).
            for ctrl_mode in ("expired_sweep", "external_magic_reason", "shutdown"):
                run_ctrl = harness.create_run(
                    role="kimiwork",
                    card_id=f"r3-ctrl-{ctrl_mode}",
                    paths=[],
                    artifact_type="controlled_op",
                    max_attempts=2,
                )
                status, claimed_ctrl = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                self.assertEqual(status, 200, claimed_ctrl)
                self.assertTrue(claimed_ctrl.get("claimed"), claimed_ctrl)
                did_ctrl = claimed_ctrl["card"]["dispatchId"]
                if ctrl_mode == "expired_sweep":
                    manager._leases[did_ctrl].lease_expires_at = time.time() - 1.0
                    self.assertEqual(manager.sweep_expired_leases(), 1)
                elif ctrl_mode == "external_magic_reason":
                    res_rel = manager.release(did_ctrl, role="kimiwork", reason="mcp_undelivered_requeued")
                    self.assertTrue(res_rel.get("settled"), res_rel)
                else:
                    manager.shutdown_all()
                detail_ctrl = harness.store.get_run_detail(run_ctrl["taskRef"])
                card_ctrl = detail_ctrl["cards"][0]
                self.assertEqual(card_ctrl["status"], "blocked_non_retryable", (ctrl_mode, card_ctrl))
                self.assertEqual(card_ctrl["reasonCode"], "readback_required_before_retry", (ctrl_mode, card_ctrl))
                self.assertEqual(card_ctrl["attempt"], 1, (ctrl_mode, card_ctrl))
                harness.store.cancel_run(run_ctrl["taskRef"], runtime=harness.runtime, prune=False)

    def test_r4_p1_1_code_card_mark_runtime_failure_requeues_while_real_prepare_failure_still_fails(self) -> None:
        with _Harness() as harness:
            manager = harness.app.mcp_leases
            orig_mark = harness.store.mark_dispatch_runtime
            orig_prepare = harness.runtime.prepare_worktree

            # Case A & B: mark_dispatch_runtime fails before write OR loses receipt after write (max_attempts=1).
            for after_write in (False, True):
                rel_p = f"src/r4_mark_{'aw' if after_write else 'bw'}.txt"
                run = harness.create_run(
                    role="kimiwork",
                    card_id=f"r4-mark-{'aw' if after_write else 'bw'}",
                    paths=[rel_p],
                    max_attempts=1,
                )
                seen_old: dict[str, str] = {}

                def failing_mark(dispatch_id, **kwargs):
                    seen_old["did"] = dispatch_id
                    if after_write:
                        orig_mark(dispatch_id, **kwargs)
                    raise sqlite3.OperationalError("database is locked")

                harness.store.mark_dispatch_runtime = failing_mark
                try:
                    status, resp = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                finally:
                    harness.store.mark_dispatch_runtime = orig_mark

                self.assertEqual(status, 200, resp)
                self.assertFalse(resp.get("ok"), resp)
                self.assertFalse(resp.get("claimed"), resp)
                self.assertEqual(resp.get("code"), "mcp_state_unavailable")
                self.assertEqual(manager._leases, {})
                self.assertEqual(manager.active_count(), 0)
                detail = harness.store.get_run_detail(run["taskRef"])
                self.assertEqual(detail["status"], "running")
                self.assertEqual(detail["cards"][0]["status"], "queued")
                self.assertEqual(detail["cards"][0]["attempt"], 0)

                # Subsequent real claim succeeds (attempt=1); replaying old requeue does not touch new dispatch.
                status2, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                self.assertEqual(status2, 200, claimed)
                self.assertTrue(claimed.get("claimed"), claimed)
                new_did = claimed["card"]["dispatchId"]
                self.assertNotEqual(new_did, seen_old["did"])
                self.assertEqual(claimed["card"]["attempt"], 1)
                harness.store.requeue_undelivered_dispatch(seen_old["did"], summary="replay old")
                self.assertIn(new_did, manager._leases)
                self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "executing")
                wt = Path(claimed["card"]["worktreePath"])
                (wt / rel_p).write_text("ok after mark retry\n", encoding="utf-8")
                done = manager.submit(new_did, role="kimiwork", summary="delivered", passed=True)
                self.assertTrue(done.get("accepted"), done)
                self.assertTrue(done.get("settled"), done)

            # Case C: real prepare_worktree failure still fails as worktree_prepare_failed (never infinite retry).
            run_prep = harness.create_run(
                role="kimiwork", card_id="r4-real-prep-fail", paths=["src/r4_prep.txt"], max_attempts=1,
            )

            def broken_prepare(*args, **kwargs):
                raise RuntimeError("real git worktree failure")

            harness.runtime.prepare_worktree = broken_prepare
            try:
                status, resp_prep = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.runtime.prepare_worktree = orig_prepare
            self.assertEqual(status, 200, resp_prep)
            self.assertFalse(resp_prep.get("claimed"), resp_prep)
            self.assertEqual(resp_prep.get("code"), "worktree_prepare_failed")
            detail_prep = harness.store.get_run_detail(run_prep["taskRef"])
            self.assertEqual(detail_prep["cards"][0]["status"], "failed_exhausted")
            self.assertEqual(detail_prep["cards"][0]["attempt"], 1)
            self.assertEqual(detail_prep["cards"][0]["reasonCode"], "worktree_prepare_failed")

    def test_r4_p2_1_locked_worktree_path_preserved_for_gc_without_harming_new_claim(self) -> None:
        with _Harness() as harness:
            clock = [100.0]
            manager = harness.app.mcp_leases
            manager._monotonic = lambda: clock[0]
            manager.settlement_retry_interval_sec = 2.0
            orig_is_cancelled = harness.store.is_dispatch_cancelled
            orig_mark = harness.store.mark_dispatch_runtime

            # Scenario 1: locked worktree during undelivered drain+sweep preserves dispatches.worktree_path for GC.
            run = harness.create_run(
                role="kimiwork", card_id="r4-locked-wt", paths=["src/allowed.txt"], max_attempts=1,
            )
            errored = {"done": False}

            def fail_cancel_once(dispatch_id):
                if not errored["done"]:
                    errored["done"] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_is_cancelled(dispatch_id)

            harness.store.is_dispatch_cancelled = fail_cancel_once
            try:
                status, payload = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.store.is_dispatch_cancelled = orig_is_cancelled
            self.assertEqual(status, 503, payload)
            did1 = next(iter(manager._pending_claim_verifications))
            wt1 = Path(manager._pending_claim_verifications[did1]["worktree_path"])
            self.assertTrue(wt1.is_dir())

            # Hold real file lock on Windows (and also simulate cleanup failure if on non-Windows).
            locked_file = wt1 / "src" / "allowed.txt"
            orig_cleanup = harness.runtime.cleanup_worktree
            fh = locked_file.open("rb")
            try:
                if os.name != "nt":
                    harness.runtime.cleanup_worktree = lambda _h: (_ for _ in ()).throw(OSError("busy"))
                harness.scheduler.begin_drain(reason="r4_locked_wt", reload=True)
                clock[0] += 40.0
                try:
                    self.assertEqual(manager.sweep_expired_leases(), 1)
                    self.assertTrue(harness.scheduler.wait_until_drained(timeout=0.1))
                finally:
                    harness.scheduler.cancel_drain()
                    harness.runtime.cleanup_worktree = orig_cleanup
                self.assertTrue(wt1.exists())
                with harness.store._read() as conn:
                    d_row = conn.execute(
                        "SELECT status, reason_code, worktree_path FROM dispatches WHERE dispatch_id = ?", (did1,),
                    ).fetchone()
                    t_row = conn.execute(
                        "SELECT status, attempt, worktree_path FROM tasks WHERE card_id = ?", ("r4-locked-wt",),
                    ).fetchone()
                self.assertEqual(d_row["status"], "cancelled")
                self.assertEqual(d_row["reason_code"], "mcp_undelivered_requeued")
                self.assertEqual(d_row["worktree_path"], str(wt1))
                self.assertEqual(t_row["status"], "queued")
                self.assertEqual(t_row["attempt"], 0)
                self.assertIsNone(t_row["worktree_path"])

                # Re-claiming creates a separate worktree wt2 that is completely unaffected by wt1.
                status2, claimed2 = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
                self.assertEqual(status2, 200, claimed2)
                self.assertTrue(claimed2.get("claimed"), claimed2)
                did2 = claimed2["card"]["dispatchId"]
                wt2 = Path(claimed2["card"]["worktreePath"])
                self.assertNotEqual(wt2, wt1)
                self.assertTrue(wt2.is_dir())
            finally:
                fh.close()

            # After unlocking wt1, cancelling + terminal/restart GC removes BOTH wt1 and wt2 with zero residue.
            harness.store.cancel_run(run["taskRef"], runtime=harness.runtime, prune=True)
            manager.heartbeat(did2, role="kimiwork")
            harness.store.recover_orphaned_dispatches(runtime=harness.runtime)
            self.assertFalse(wt1.exists())
            self.assertFalse(wt2.exists())

            # Scenario 2: pre-write mark_dispatch_runtime failure while worktree is locked retains trusted handle path for GC.
            run2 = harness.create_run(
                role="kimiwork", card_id="r4-locked-mark", paths=["src/allowed.txt"], max_attempts=1,
            )
            captured: dict[str, Any] = {}

            def lock_and_fail_mark(dispatch_id, **kwargs):
                wt_p = Path(str(kwargs.get("worktree_path") or ""))
                captured["did"] = dispatch_id
                captured["wt"] = wt_p
                captured["fh"] = (wt_p / "src" / "allowed.txt").open("rb")
                if os.name != "nt":
                    harness.runtime.cleanup_worktree = lambda _h: (_ for _ in ()).throw(OSError("busy"))
                raise sqlite3.OperationalError("database is locked")

            harness.store.mark_dispatch_runtime = lock_and_fail_mark
            try:
                status_m, resp_m = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.store.mark_dispatch_runtime = orig_mark
                harness.runtime.cleanup_worktree = orig_cleanup
                if captured.get("fh") is not None:
                    captured["fh"].close()
            self.assertEqual(status_m, 200, resp_m)
            self.assertEqual(resp_m.get("code"), "mcp_state_unavailable")
            wt_m = captured["wt"]
            with harness.store._read() as conn:
                dm_row = conn.execute(
                    "SELECT worktree_path FROM dispatches WHERE dispatch_id = ?", (captured["did"],),
                ).fetchone()
            self.assertEqual(dm_row["worktree_path"], str(wt_m))
            harness.store.cancel_run(run2["taskRef"], runtime=harness.runtime, prune=True)
            harness.store.recover_orphaned_dispatches(runtime=harness.runtime)
            self.assertFalse(wt_m.exists())

            # Control: unlocked worktree is removed immediately on sweep and dispatches.worktree_path is cleared to NULL.
            run3 = harness.create_run(
                role="kimiwork", card_id="r4-unlocked-wt", paths=["src/allowed.txt"], max_attempts=1,
            )
            errored3 = {"done": False}

            def fail_cancel_once3(dispatch_id):
                if not errored3["done"]:
                    errored3["done"] = True
                    raise sqlite3.OperationalError("database is locked")
                return orig_is_cancelled(dispatch_id)

            harness.store.is_dispatch_cancelled = fail_cancel_once3
            try:
                status3, _ = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.store.is_dispatch_cancelled = orig_is_cancelled
            self.assertEqual(status3, 503)
            did3 = next(iter(manager._pending_claim_verifications))
            wt3 = Path(manager._pending_claim_verifications[did3]["worktree_path"])
            harness.scheduler.begin_drain(reason="r4_unlocked", reload=True)
            clock[0] += 40.0
            try:
                self.assertEqual(manager.sweep_expired_leases(), 1)
            finally:
                harness.scheduler.cancel_drain()
            self.assertFalse(wt3.exists())
            with harness.store._read() as conn:
                d3_row = conn.execute(
                    "SELECT worktree_path FROM dispatches WHERE dispatch_id = ?", (did3,),
                ).fetchone()
            self.assertIsNone(d3_row["worktree_path"])
            harness.store.cancel_run(run3["taskRef"], runtime=harness.runtime, prune=False)

            # Scenario 3 (R5 P2-1 immediate): cancel happens BEFORE pre-write mark_dispatch_runtime failure + locked file.
            run4 = harness.create_run(
                role="kimiwork", card_id="r5-cancel-before-mark", paths=["src/allowed.txt"], max_attempts=1,
            )
            cap4: dict[str, Any] = {}

            def cancel_then_fail_mark(dispatch_id, **kwargs):
                wt_p = Path(str(kwargs.get("worktree_path") or ""))
                cap4["did"] = dispatch_id
                cap4["wt"] = wt_p
                cap4["fh"] = (wt_p / "src" / "allowed.txt").open("rb")
                if os.name != "nt":
                    harness.runtime.cleanup_worktree = lambda _h: (_ for _ in ()).throw(OSError("busy"))
                harness.store.cancel_run(run4["taskRef"], runtime=harness.runtime, prune=False)
                raise sqlite3.OperationalError("database is locked")

            harness.store.mark_dispatch_runtime = cancel_then_fail_mark
            try:
                status4, resp4 = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.store.mark_dispatch_runtime = orig_mark
                harness.runtime.cleanup_worktree = orig_cleanup
                if cap4.get("fh") is not None:
                    cap4["fh"].close()
            self.assertEqual(status4, 200, resp4)
            self.assertEqual(resp4.get("code"), "mcp_state_unavailable")
            self.assertEqual(manager.active_count(), 0)
            wt4 = cap4["wt"]
            # Idempotent second replay must preserve cancelled/task_cancelled and original path without requeuing.
            harness.store.requeue_undelivered_dispatch(cap4["did"], summary="replay", worktree_path=str(wt4))
            with harness.store._read() as conn:
                d4_row = conn.execute(
                    "SELECT status, reason_code, worktree_path FROM dispatches WHERE dispatch_id = ?", (cap4["did"],),
                ).fetchone()
                t4_row = conn.execute(
                    "SELECT status, worktree_path FROM tasks WHERE card_id = ?", ("r5-cancel-before-mark",),
                ).fetchone()
            self.assertEqual(d4_row["status"], "cancelled")
            self.assertEqual(d4_row["reason_code"], "task_cancelled")
            self.assertEqual(d4_row["worktree_path"], str(wt4))
            self.assertEqual(t4_row["status"], "cancelled")
            self.assertIsNone(t4_row["worktree_path"])
            harness.store.prune_terminal_worktrees(harness.runtime, run4["taskRef"], existing_only=True)
            harness.store.recover_orphaned_dispatches(runtime=harness.runtime)
            self.assertFalse(wt4.exists())

            # Scenario 4 (R5 P2-1 delayed flush): both mark & initial requeue fail -> cancel -> recover flush -> GC cleans up.
            run5 = harness.create_run(
                role="kimiwork", card_id="r5-delayed-cancel-flush", paths=["src/allowed.txt"], max_attempts=1,
            )
            cap5: dict[str, Any] = {}
            orig_requeue = harness.store.requeue_undelivered_dispatch

            def lock_and_fail_mark5(dispatch_id, **kwargs):
                wt_p = Path(str(kwargs.get("worktree_path") or ""))
                cap5["did"] = dispatch_id
                cap5["wt"] = wt_p
                cap5["fh"] = (wt_p / "src" / "allowed.txt").open("rb")
                if os.name != "nt":
                    harness.runtime.cleanup_worktree = lambda _h: (_ for _ in ()).throw(OSError("busy"))
                raise sqlite3.OperationalError("database is locked")

            def fail_requeue_once(dispatch_id, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            harness.store.mark_dispatch_runtime = lock_and_fail_mark5
            harness.store.requeue_undelivered_dispatch = fail_requeue_once
            try:
                status5, resp5 = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            finally:
                harness.store.mark_dispatch_runtime = orig_mark
                harness.store.requeue_undelivered_dispatch = orig_requeue
                harness.runtime.cleanup_worktree = orig_cleanup
                if cap5.get("fh") is not None:
                    cap5["fh"].close()
            self.assertEqual(status5, 200, resp5)
            wt5 = cap5["wt"]
            self.assertEqual(
                manager._pending_settlements[cap5["did"]]["retained_worktree_path"], str(wt5),
            )
            harness.store.cancel_run(run5["taskRef"], runtime=harness.runtime, prune=False)
            clock[0] += 40.0
            self.assertEqual(manager.flush_pending_settlements(), 1)
            self.assertEqual(manager.active_count(), 0)
            with harness.store._read() as conn:
                d5_row = conn.execute(
                    "SELECT status, reason_code, worktree_path FROM dispatches WHERE dispatch_id = ?", (cap5["did"],),
                ).fetchone()
            self.assertEqual(d5_row["status"], "cancelled")
            self.assertEqual(d5_row["reason_code"], "task_cancelled")
            self.assertEqual(d5_row["worktree_path"], str(wt5))
            harness.store.prune_terminal_worktrees(harness.runtime, run5["taskRef"], existing_only=True)
            harness.store.recover_orphaned_dispatches(runtime=harness.runtime)
            self.assertFalse(wt5.exists())

def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


if __name__ == "__main__":
    unittest.main()
