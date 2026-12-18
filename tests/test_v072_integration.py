"""End-to-end wiring tests for Team Up v0.7.2 (E4/E6/E7/E8)."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
for _path in (SRC, SCRIPTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import teamup_cli
from teamupd.adapters.base import HostCliInfo
from teamupd.diagnostics import DiagnosticsTracker
from teamupd.runtime import WorktreeHandle
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore


class _Runtime:
    name = "local_worktree"

    def __init__(self) -> None:
        self.prepare_calls = 0

    def worktree_diff_stat(self, worktree_path: str, mount_targets: list[str]) -> str:
        return "1 file changed"

    def prepare_worktree(self, **kwargs):
        self.prepare_calls += 1
        raise AssertionError("sandbox must not prepare a worktree")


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


class _Harness:
    def __init__(self, *, sandbox: bool = False, versions: dict[str, str] | None = None) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_root = self.root / "data"
        self.versions = versions or {"codex": "local"}
        self.worker_calls = []
        self.runtime = _Runtime()
        self.diagnostics = DiagnosticsTracker(slow_op_thresholds={"http": 0.0})
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3", diagnostics=self.diagnostics)
        clis = {
            role: HostCliInfo(role=role, configured=True, exe="fake", status="ready", version=version)
            for role, version in self.versions.items()
        }
        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.data_root,
            quota_bridge=_Quota(),
            clis=clis,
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
        self.project = self.store.create_project(name="v072", workspace_path=str(self.root))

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

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        headers = {}
        raw = None
        if method != "GET":
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body or {}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            with conn.getresponse() as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

    def workbench(self):
        wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
        wb.port = self.port
        wb.token = self.app.cli_token
        wb.pid = os.getpid()
        wb.data_dir = str(self.data_root)
        return wb

    def create_run(self, *, role: str = "codex", summary: str = "实现集成接线") -> dict:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="v072 集成任务",
            base_commit="a" * 40,
            cards=[{
                "cardId": "card-1",
                "title": "集成卡片",
                "summary": summary,
                "paths": ["src/example.py"],
                "eligibleRoles": [role],
            }],
        )
        self.store.approve_run(run["taskRef"])
        return run


def _set_delivery(harness: _Harness, task_ref: str, summary: str) -> None:
    conn = sqlite3.connect(str(harness.store.db_path))
    try:
        conn.execute(
            "UPDATE tasks SET delivery_json = ? WHERE run_id = (SELECT run_id FROM runs WHERE task_ref = ?)",
            (json.dumps({"deliverySummary": summary}, ensure_ascii=False), task_ref),
        )
        conn.commit()
    finally:
        conn.close()


class SkillAndInspectIntegrationTests(unittest.TestCase):
    def test_skill_outputs_exact_markdown_without_daemon(self) -> None:
        env = dict(os.environ)
        env["TEAMUP_NO_AUTO_START"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "teamup_cli.py"), "--skill"],
            cwd=str(ROOT), env=env, capture_output=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(proc.stdout, (ROOT / "SKILL.md").read_bytes())

    def test_task_inspect_cli_default_compact_full_and_legacy_route(self) -> None:
        with _Harness() as harness:
            run = harness.create_run()
            ref = run["taskRef"]
            full_summary = "首行结论：交付完成\n" + ("细节" * 1200)
            _set_delivery(harness, ref, full_summary)
            wb = harness.workbench()

            compact = teamup_cli.run(
                teamup_cli.parser().parse_args(["task", "inspect", "--task", ref]), wb,
            )
            self.assertTrue(compact["ok"])
            self.assertTrue(compact["truncated"])
            self.assertEqual(compact["conclusion"], "v072 集成任务")
            self.assertLess(len(compact["cards"][0]["delivery"]["deliverySummary"]), len(full_summary))
            self.assertIn("--full", compact["cards"][0]["fullHint"])

            full = teamup_cli.run(
                teamup_cli.parser().parse_args(["task", "inspect", "--task", ref, "--full"]), wb,
            )
            self.assertEqual(full["cards"][0]["delivery"]["deliverySummary"], full_summary)
            self.assertFalse(full["truncated"])
            self.assertEqual(full["cards"][0]["conclusion"], "首行结论：交付完成")

            status, legacy = harness.request("GET", f"/api/tasks/{ref}")
            self.assertEqual(status, 200)
            self.assertEqual(legacy["cards"][0]["delivery"]["deliverySummary"], full_summary)
            self.assertNotIn("conclusion", legacy)

    def test_handoff_diff_is_truncated_before_redaction_and_formatted_with_conclusion(self) -> None:
        with _Harness() as harness:
            job = {
                "taskRef": "TASK-ABCD1234", "runId": "run-1", "cardId": "card-1",
                "attempt": 1, "role": "codex", "paths": ["src/example.py"],
            }
            handle = WorktreeHandle(
                repo_path=harness.root, worktree_dir=harness.root,
                branch_name="branch", base_commit="a" * 40,
            )
            huge_diff = "diff --git a/src/example.py b/src/example.py\n" + ("x" * 40000)
            responses = [
                type("Result", (), {"returncode": 0, "stdout": " src/example.py | 1 +"})(),
                type("Result", (), {"returncode": 0, "stdout": huge_diff})(),
                type("Result", (), {"returncode": 0, "stdout": ""})(),
            ]
            redaction_lengths = []

            def redact(text):
                redaction_lengths.append(len(text))
                return text

            with patch("teamupd.scheduler._run_git", side_effect=responses), \
                    patch("teamupd.scheduler.redact_secrets_only", side_effect=redact), \
                    patch.object(harness.runtime, "has_worktree_changes", return_value=True, create=True):
                harness.scheduler._capture_handoff(job, handle, reason_code="headless_timed_out", verify_failure=None)
            entry = harness.scheduler._handoff_context[(job["runId"], job["cardId"])]
            self.assertLessEqual(max(redaction_lengths), 16384)
            formatted = harness.scheduler._format_handoff(entry)
            self.assertIn("[首行结论]", formatted)
            self.assertLessEqual(len(formatted), 2100)


class SandboxVersionAndDiagnosticsIntegrationTests(unittest.TestCase):
    def test_sandbox_rejects_all_writes_and_never_starts_worker_or_worktree(self) -> None:
        with _Harness(sandbox=True) as harness:
            run = harness.create_run()
            harness.scheduler.start()
            harness.scheduler._dispatch_available()
            harness.scheduler._execute_job({}, threading.Event())
            self.assertEqual(harness.worker_calls, [])
            self.assertEqual(harness.runtime.prepare_calls, 0)
            queued = harness.store.get_run_detail(run["taskRef"])["cards"][0]
            self.assertEqual(queued["status"], "queued")

            for method, path in (
                ("POST", "/api/tasks"),
                ("POST", "/api/tasks/TASK-ABCD1234/manage"),
                ("POST", "/api/lead/discuss"),
                ("POST", "/api/reviews/run"),
                ("POST", "/api/ops/drain"),
                ("POST", "/api/ops/credential-dialog"),
                ("POST", "/api/quota-pools/refresh"),
                ("POST", "/api/projects"),
                ("PUT", "/api/projects"),
                ("DELETE", "/api/projects"),
            ):
                with self.subTest(method=method, path=path):
                    status, payload = harness.request(method, path, {})
                    self.assertEqual(status, 403)
                    self.assertEqual(payload["code"], "sandbox_read_only")
                    self.assertFalse(payload["ok"])
                    self.assertIn("TEAMUP_SANDBOX=1", payload["error"])
            self.assertEqual(harness.worker_calls, [])

            status, payload = harness.request("GET", "/api/ops/status")
            self.assertEqual(status, 200)
            self.assertTrue(payload["sandboxMode"])
            self.assertTrue(payload["statusCard"]["sandboxMode"])

    def test_outdated_cli_is_blocked_and_local_is_claimable(self) -> None:
        with _Harness(versions={"codex": "0.99.0"}) as harness:
            run = harness.create_run()
            harness.scheduler._dispatch_available()
            card = harness.store.get_run_detail(run["taskRef"])["cards"][0]
            self.assertEqual(card["reasonCode"], "cli_version_outdated")
            self.assertIn("升级", card["reasonZh"])
            self.assertEqual(harness.worker_calls, [])

        with _Harness(versions={"codex": "local"}) as harness:
            run = harness.create_run()
            with patch.object(harness.store, "claim_next_dispatch", return_value=None) as claim:
                harness.scheduler._dispatch_available()
            self.assertIn("codex", claim.call_args.kwargs["available_roles"])
            self.assertEqual(harness.store.get_run_detail(run["taskRef"])["cards"][0]["status"], "queued")

        with _Harness(versions={"codex": "0.99.0", "opencode": "local"}) as harness:
            self.assertEqual(harness.scheduler._ready_roles(), {"opencode"})

    def test_http_queue_diagnostics_and_ops_status_projection(self) -> None:
        self.assertGreaterEqual(TeamUpHTTPServer.request_queue_size, 64)
        with _Harness() as harness:
            harness.diagnostics.record_incident(
                scope="external", category="headless_timed_out", message="upstream timeout",
            )
            status, ops = harness.request("GET", "/api/ops/status")
            self.assertEqual(status, 200)
            card = ops["statusCard"]
            self.assertEqual(card["capabilities"]["cliVersionGate"], {"wired": True})
            self.assertEqual(card["cliVersions"]["codex"]["status"], "unverified")
            self.assertEqual(card["diagnostics"]["externalCount"], 1)

            status, payload = harness.request("GET", "/api/ops/diagnostics")
            self.assertEqual(status, 200)
            diagnostics = payload["diagnostics"]
            self.assertEqual(diagnostics["externalCount"], 1)
            self.assertEqual(diagnostics["incidents"][0]["fingerprint"], card["diagnostics"]["incidents"][0]["fingerprint"])
            self.assertTrue(any(item["kind"] == "http" for item in diagnostics["slowOps"]))
            self.assertIn("http", diagnostics["slowOpStats"])
            self.assertIs(harness.store.diagnostics, harness.diagnostics)
            self.assertIs(harness.scheduler.diagnostics, harness.diagnostics)
            self.assertIs(harness.app.diagnostics, harness.diagnostics)

    def test_scheduler_failure_and_internal_exception_are_diagnosed(self) -> None:
        with _Harness() as harness:
            with patch.object(harness.store, "finish_dispatch", side_effect=RuntimeError("database failed")):
                with self.assertRaises(RuntimeError):
                    harness.scheduler._finish_dispatch("dispatch-1", passed=False, reason_code="internal_error")
            snapshot = harness.diagnostics.snapshot()
            self.assertEqual(snapshot["internalCount"], 1)
            self.assertEqual(snapshot["incidents"][0]["category"], "dispatch_settlement_failed")

    def test_status_cli_projects_cli_versions_and_sandbox_mode(self) -> None:
        with _Harness(sandbox=True, versions={"codex": "0.99.0"}) as harness:
            wb = harness.workbench()
            payload = teamup_cli.run(teamup_cli.parser().parse_args(["status"]), wb)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["sandboxMode"])
            self.assertIn("codex", payload["cliVersions"])
            self.assertEqual(payload["cliVersions"]["codex"]["status"], "outdated")
            self.assertTrue(payload["cliVersions"]["codex"]["blocked"])

    def test_failed_card_inspect_compacts_dispatches_and_surfaces_verify_failure(self) -> None:
        with _Harness() as harness:
            run = harness.create_run()
            ref = run["taskRef"]
            conn = sqlite3.connect(str(harness.store.db_path))
            try:
                run_id = conn.execute("SELECT run_id FROM runs WHERE task_ref = ?", (ref,)).fetchone()[0]
                vf = {"checkName": "pytest", "exitCode": 1, "outputPreview": "AssertionError: boom\n" + ("log " * 500)}
                conn.execute(
                    "UPDATE tasks SET status = 'blocked_failed', reason_code = 'verify_hook_failed', "
                    "reason_zh = '验收命令未通过', verify_failure_json = ? WHERE run_id = ? AND card_id = 'card-1'",
                    (json.dumps(vf, ensure_ascii=False), run_id),
                )
                for idx in range(1, 5):
                    stats = {"stdoutTail": f"out-{idx}-" + ("a" * 1800), "stderrTail": f"err-{idx}-" + ("b" * 1800)}
                    conn.execute(
                        "INSERT INTO dispatches (dispatch_id, run_id, card_id, attempt, role, status, summary, stats_json, started_at) "
                        "VALUES (?, ?, 'card-1', ?, 'codex', 'failed', ?, ?, '2026-12-18T00:00:00Z')",
                        (f"dsp-{idx}", run_id, idx, f"attempt {idx} failed", json.dumps(stats)),
                    )
                conn.commit()
            finally:
                conn.close()

            wb = harness.workbench()
            compact = teamup_cli.run(teamup_cli.parser().parse_args(["task", "inspect", "--task", ref]), wb)
            self.assertTrue(compact["ok"])
            self.assertTrue(compact["truncated"])
            self.assertIn("card-1", compact["conclusion"])
            self.assertIn("pytest", compact["conclusion"])
            card_c = compact["cards"][0]
            self.assertEqual(len(card_c["dispatches"]), 1)
            self.assertEqual(card_c["omittedDispatches"], 3)
            self.assertLessEqual(len(card_c["dispatches"][0]["stdoutTail"]), 400)

            full = teamup_cli.run(teamup_cli.parser().parse_args(["task", "inspect", "--task", ref, "--full"]), wb)
            self.assertFalse(full["truncated"])
            self.assertEqual(len(full["cards"][0]["dispatches"]), 4)
            self.assertGreater(len(full["cards"][0]["dispatches"][0]["stdoutTail"]), 1000)

    def test_sandbox_blocks_host_git_diff_export_and_skips_advisor_refresh(self) -> None:
        with _Harness(sandbox=True) as harness:
            run = harness.create_run()
            ref = run["taskRef"]
            with patch("teamupd.server.get_cached_advisor_readiness", return_value=[]) as adv:
                status, _ = harness.request("GET", "/api/ops/status")
                self.assertEqual(status, 200)
                self.assertFalse(adv.call_args.kwargs["trigger_refresh"])
                self.assertIsNone(adv.call_args.kwargs["refresh_clis_fn"])
            for path in (f"/api/diff?task={ref}&card=card-1", f"/api/cli/export?task={ref}"):
                status, payload = harness.request("GET", path)
                self.assertEqual(status, 403)
                self.assertEqual(payload["code"], "sandbox_read_only")

    def test_http_slow_ops_ignore_keepalive_idle_wait_and_sse_streams(self) -> None:
        with _Harness() as harness:
            harness.diagnostics = DiagnosticsTracker(slow_op_thresholds={"http": 80.0})
            harness.app.diagnostics = harness.diagnostics
            conn = http.client.HTTPConnection("127.0.0.1", harness.port, timeout=5)
            try:
                conn.request("GET", "/api/ops/status")
                with conn.getresponse() as resp:
                    self.assertEqual(resp.status, 200)
                    resp.read()
                import time as _time
                _time.sleep(0.15)
                conn.request("GET", "/api/ops/diagnostics")
                with conn.getresponse() as resp:
                    self.assertEqual(resp.status, 200)
                    resp.read()
            finally:
                conn.close()
            slow_ops = harness.diagnostics.snapshot()["slowOps"]
            self.assertEqual([op for op in slow_ops if op["kind"] == "http"], [])

    def test_outdated_plus_missing_role_fails_with_cli_version_outdated_and_handoff_cap_is_secret_safe(self) -> None:
        with _Harness(versions={"codex": "0.99.0"}) as harness:
            run = harness.store.create_run(
                project_id=harness.project["project_id"],
                title="multi-role outdated",
                base_commit="a" * 40,
                cards=[{
                    "cardId": "card-1",
                    "title": "multi-role",
                    "summary": "test",
                    "paths": ["src/example.py"],
                    "eligibleRoles": ["codex", "opencode"],
                }],
            )
            harness.store.approve_run(run["taskRef"])
            harness.scheduler._dispatch_available()
            card = harness.store.get_run_detail(run["taskRef"])["cards"][0]
            self.assertEqual(card["reasonCode"], "cli_version_outdated")

            from teamupd.diagnostics import DiagnosticsTracker as _DT
            dt = _DT()
            dt.record_incident(scope="weird_value", category="protocol_error", message="bad frame")
            self.assertEqual(dt.snapshot()["internalCount"], 1)

            from teamupd.scheduler import _cap_diff_before_redaction
            secret = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz1234567890"
            prefix = ("a" * 100 + "\n") * 162
            raw = prefix + f"+API_KEY={secret}\n+tail\n"
            capped = _cap_diff_before_redaction(raw, limit=16384)
            self.assertLessEqual(len(capped), 16384)
            self.assertNotIn("sk-proj-", capped)

    def test_skill_missing_returns_structured_cli_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_cli = Path(tmp) / "scripts" / "teamup_cli.py"
            fake_cli.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SCRIPTS / "teamup_cli.py", fake_cli)
            env = dict(os.environ)
            env["PYTHONPATH"] = str(SRC)
            proc = subprocess.run(
                [sys.executable, str(fake_cli), "--skill"],
                cwd=tmp, env=env, capture_output=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout.decode("utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "skill_unavailable")

    def test_failed_exhausted_natural_lifecycle_surfaces_root_cause_in_compact_and_full(self) -> None:
        with _Harness() as harness:
            run = harness.create_run()
            ref = run["taskRef"]
            while True:
                job = harness.store.claim_next_dispatch(
                    available_roles={"codex"},
                    role_priority=lambda _r: (0.0, 0),
                    incarnation_id="test-inc",
                )
                if not job:
                    break
                harness.store.finish_dispatch(
                    job["dispatchId"],
                    passed=False,
                    reason_code="verify_hook_failed",
                    exit_code=1,
                    summary="Tests failed",
                    verify_failure={
                        "checkName": "pytest",
                        "exitCode": 1,
                        "outputPreview": "AssertionError: boom\n" + ("trace " * 200),
                    },
                )
            wb = harness.workbench()
            for extra_args in ([], ["--full"]):
                with self.subTest(args=extra_args):
                    res = teamup_cli.run(
                        teamup_cli.parser().parse_args(["task", "inspect", "--task", ref, *extra_args]),
                        wb,
                    )
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["status"], "failed")
                    self.assertEqual(res["cards"][0]["status"], "failed_exhausted")
                    self.assertIn("card-1", res["conclusion"])
                    self.assertIn("pytest", res["conclusion"])
                    self.assertIn("AssertionError: boom", res["conclusion"])

    def test_sandbox_rejected_write_with_body_closes_connection_so_next_get_succeeds(self) -> None:
        with _Harness(sandbox=True) as harness:
            origin = f"http://127.0.0.1:{harness.port}"
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                with self.subTest(method=method):
                    conn = http.client.HTTPConnection("127.0.0.1", harness.port, timeout=5)
                    try:
                        conn.request(
                            method,
                            "/api/projects",
                            body=b'{"name":"demo"}',
                            headers={"Origin": origin, "Content-Type": "application/json"},
                        )
                        with conn.getresponse() as r1:
                            self.assertEqual(r1.status, 403)
                            self.assertTrue(r1.will_close)
                            payload1 = json.loads(r1.read().decode("utf-8"))
                            self.assertEqual(payload1["code"], "sandbox_read_only")
                        # Same HTTPConnection auto-reconnects cleanly and gets 200 (never 501 '{}GET')
                        conn.request("GET", "/api/projects")
                        with conn.getresponse() as r2:
                            self.assertEqual(r2.status, 200)
                            payload2 = json.loads(r2.read().decode("utf-8"))
                            self.assertTrue(payload2["ok"])
                    finally:
                        conn.close()
            self.assertEqual(harness.diagnostics.snapshot()["internalCount"], 0)

    def test_nonzero_probe_error_with_version_does_not_block_card_dispatch(self) -> None:
        from teamupd.cli_versions import detect_cli_version
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "broken_cli.py"
            script.write_text(
                "import sys\nsys.exit('startup failed - bad component 0.0.1')\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TEAMUP_SANDBOX": "", "TEAMUP_SKIP_CLI_VERSION_PROBE": ""}, clear=False):
                detected = detect_cli_version([sys.executable, str(script), "--version"])
            self.assertEqual(detected, "")
        with _Harness(versions={"codex": detected}) as harness:
            run = harness.create_run()
            with patch.object(harness.store, "claim_next_dispatch", return_value=None) as claim:
                harness.scheduler._dispatch_available()
            self.assertIn("codex", claim.call_args.kwargs["available_roles"])
            card = harness.store.get_run_detail(run["taskRef"])["cards"][0]
            self.assertEqual(card["status"], "queued")


class OpsUiIntegrationTests(unittest.TestCase):
    def test_node_vm_renders_outdated_versions_and_read_only_diagnostics(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = textwrap.dedent(r"""
            const fs = require('fs');
            const vm = require('vm');
            const assert = require('assert');
            const source = fs.readFileSync(process.argv[1], 'utf8');
            const start = source.indexOf('  function renderOpsCard(card) {');
            const end = source.indexOf('  const OPS_UPGRADE_POLL_INTERVAL_MS', start);
            assert.ok(start >= 0 && end > start);
            function makeEl(tag, text, className) {
              return {
                tag, textContent: text == null ? '' : String(text), className: className || '', children: [],
                append(...items) { this.children.push(...items.filter((item) => item != null)); },
                replaceChildren(...items) { this.children = items.filter((item) => item != null); },
                addEventListener() {},
              };
            }
            const node = (tag, text, className) => makeEl(tag, text, className);
            const opsStatusCard = makeEl('div');
            const sandbox = {
              console, opsStatusCard, node,
              opsRebindRequestBtn: null, sidebarOpsPill: null,
              opsOverallLabels: {}, opsHostLabels: {}, cliRepinSending: new Map(),
              hostsCatalog: null,
              syncReviewRunButtonState() {}, syncOpsRebindZcodeOption() {},
              activeDisplayRoles(maps) { return Object.entries(maps[0] || {}).map(([id, info]) => [id, info.label || id]); },
              cliHealthLine() { return ''; }, svgIcon() { return makeEl('svg'); },
            };
            vm.createContext(sandbox);
            vm.runInContext(source.slice(start, end), sandbox);
            const card = {
              overallStatus: 'healthy', servicesOk: true, hosts: {}, capabilities: {},
              cliVersions: { codex: {
                role: 'codex', status: 'outdated', detectedVersion: '0.99.0', minVersion: '0.100.0',
                upgradeCommand: 'npm install -g @openai/codex@latest',
              } },
              diagnostics: {
                externalCount: 2, internalCount: 1,
                incidents: [{ fingerprint: 'abc123def456', scope: 'internal', count: 3 }],
                slowOpStats: { http: { count: 4, p95Ms: 520, maxMs: 800 } },
              },
            };
            vm.runInContext(`renderOpsCard(${JSON.stringify(card)})`, sandbox);
            const rendered = JSON.stringify(opsStatusCard);
            assert.ok(rendered.includes('CLI 版本过旧'));
            assert.ok(rendered.includes('npm install -g @openai/codex@latest'));
            assert.ok(rendered.includes('host-mode-warning'));
            assert.ok(rendered.includes('外部故障 2'));
            assert.ok(rendered.includes('内部故障 1'));
            assert.ok(rendered.includes('abc123def456'));
            assert.ok(rendered.includes('p95 520.0 ms'));
            vm.runInContext(`renderOpsCard({overallStatus:'healthy',servicesOk:true,hosts:{},capabilities:{},cliVersions:{codex:{status:'ok'}}})`, sandbox);
            const clean = JSON.stringify(opsStatusCard);
            assert.ok(!clean.includes('CLI 版本过旧'));
            assert.ok(!clean.includes('只读诊断'));
            console.log('V072_OPS_UI_VM_OK');
        """)
        proc = subprocess.run(
            [node, "-e", script, str(ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("V072_OPS_UI_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
