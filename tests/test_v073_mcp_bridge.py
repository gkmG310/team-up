"""End-to-end tests for Team Up v0.7.3 backend MCP pull-worker bridge."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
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
        run = self.store.create_run(**kwargs)
        self.store.approve_run(run["taskRef"])
        return run


class PullRoleAndIsolationTests(unittest.TestCase):
    def test_pull_worker_roles_env_filtering_and_defaults(self) -> None:
        old = os.environ.pop("TEAMUP_MCP_PULL_ROLES", None)
        try:
            self.assertEqual(pull_worker_roles(), frozenset(("kimiwork",)))
            os.environ["TEAMUP_MCP_PULL_ROLES"] = "custom_1,bad role,user,lead,ADVISOR,ok-role,x"
            self.assertEqual(pull_worker_roles(), frozenset(("kimiwork", "custom_1", "ok-role")))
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
                {"wired": True, "roles": ["kimiwork"]},
            )
            mcp = card["hosts"]["kimiwork"]["mcp"]
            self.assertEqual(
                set(mcp),
                {"mcpConnected", "activeWatchers", "activeLeases", "lastSeenAt"},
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
            self.assertFalse((roles - {"kimiwork"}) & registered)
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
        store.raise_on_check = True
        self.assertTrue(cancel_check())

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


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


if __name__ == "__main__":
    unittest.main()
