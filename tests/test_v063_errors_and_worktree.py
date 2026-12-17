"""Provider errors, retry accounting, and cancellation during worktree preparation."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from teamupd.runtime import LocalWorktreeRuntime, WorktreeHandle
from teamupd.scheduler import DispatchScheduler
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome, run_worker_cli
from trisession.headless_job import HeadlessProcessResult


CLI = HostCliInfo(role="opencode", configured=True, exe="opencode", status="ready")


class WorkerErrorTests(unittest.TestCase):
    def run_cli(self, stdout=b"", stderr=b"", *, status="exited", exit_code=1, elapsed=1):
        result = HeadlessProcessResult(status, exit_code, stdout, stderr)
        with patch("teamupd.workers.run_headless_process", return_value=result) as run, \
                patch("teamupd.workers.time.monotonic", side_effect=[100, 100 + elapsed]):
            outcome = run_worker_cli(CLI, workspace=Path.cwd(), prompt="test", timeout_seconds=600)
        self.assertEqual(run.call_args.kwargs["timeout"], 600)
        return outcome

    def test_opencode_error_before_tail_and_zero_exit(self):
        event = {"type": "error", "error": {
            "name": "GoUsageLimitError", "code": "provider.go-limit",
            "data": {"status": 429, "retryAfterMs": 9960000,
                     "message": "Usage limit reached (5-hour, resets in 2h 46m) token=hidden"},
        }}
        raw = json.dumps(event).encode() + b'\n{"type":"text","part":{"text":"' + b"x" * 5000 + b'"}}'
        for code in (0, 1):
            with self.subTest(code=code):
                out = self.run_cli(raw, exit_code=code)
                self.assertFalse(out.completed)
                self.assertEqual(out.reason_code, "headless_quota_exceeded")
                self.assertIn("订阅额度或速率受限 (429)：5-hour, resets in 2h 46m", out.summary)
                self.assertNotIn("hidden", out.summary)

    def test_provider_signals_and_retry_delay(self):
        for signal in ("provider.go-limit", "GoUsageLimitError", "status:429", "usage limit reached",
                       "rate_limit_exceeded", "insufficient_quota", "quota exceeded", "too many requests"):
            with self.subTest(signal=signal):
                out = self.run_cli(stderr=f"{signal} retryAfterMs=60001".encode())
                self.assertEqual(out.reason_code, "headless_quota_exceeded")
                self.assertIn("61s", out.summary)
        for signal in ("HTTP 401", "403 Forbidden", "invalid_api_key", "authentication_error",
                       "Unauthorized", "token expired", "Incorrect API key provided"):
            with self.subTest(signal=signal):
                out = self.run_cli(stdout=f"{signal} api_key=private123".encode())
                self.assertEqual(out.reason_code, "headless_auth_failed")
                self.assertTrue(out.summary.startswith("认证或凭据失效："))
                self.assertNotIn("private123", out.summary)
                self.assertTrue(DispatchScheduler._is_fast_infra_crash(out))
                out.elapsed_sec = 30
                self.assertFalse(DispatchScheduler._is_fast_infra_crash(out))

    def test_timeout_and_stall_override_partial_output(self):
        out = self.run_cli(b"x" * 2202009, status="timeout", elapsed=600)
        self.assertEqual(out.reason_code, "headless_timed_out")
        self.assertEqual(out.summary, "已运行 600s，达到本卡 10 分钟 (600s) 超时上限（累计输出 2.1 MB），建议拆分卡片或调大 timeoutSeconds")
        out = self.run_cli(b"data", b"429", status="stalled", elapsed=127)
        self.assertEqual(out.reason_code, "headless_stalled")
        self.assertIn("127s", out.summary)
        self.assertIn("静默", out.summary)
        self.assertIn("7 字节", out.summary)

    def test_message_then_first_stderr_line_redacted_and_bounded(self):
        raw = json.dumps({"type": "error", "error": {"message": "bad config\npassword=hidden"}}).encode()
        out = self.run_cli(raw, b"secondary", exit_code=0)
        self.assertEqual(out.reason_code, "headless_cli_failed")
        self.assertEqual(out.summary, "bad config password=[SECRET_REDACTED]")
        stderr = b"\n   at file.js:401:2\nError: api_key=private123 " + b"x" * 300 + b"\nsecondary"
        out = self.run_cli(b'{"type":"text","part":{"text":"HTTP 429"}}', stderr, exit_code=7)
        self.assertEqual(out.reason_code, "headless_cli_exit_7")
        self.assertTrue(out.summary.startswith("Error: api_key=[SECRET_REDACTED]"))
        self.assertEqual(len(out.summary), 220)
        self.assertNotIn("private123", out.summary)
        self.assertNotIn("\n", out.summary)
        self.assertTrue(self.run_cli().summary)

    def test_adversarial_secret_redaction_false_positives_and_adapter_envelopes(self):
        # 1) Redact oc_sk_*, x-api-key, ?key=..., Authorization: Token ...
        out = self.run_cli(
            stderr=b"HTTP 401 Incorrect API key provided: oc_sk_707f65a8ce7d_ABCDEF123456 x-api-key: sec99887766 https://api.test/v1?key=qsecret12345 Authorization: Token toksecret98765",
        )
        self.assertEqual(out.reason_code, "headless_auth_failed")
        for leaked in ("oc_sk_707f65a8ce7d", "sec99887766", "qsecret12345", "toksecret98765"):
            self.assertNotIn(leaked, out.summary)

        # 2) Bare 401/403/429 in compiler/test lines or tool_result events must NOT false-positive as quota/auth
        out_fp = self.run_cli(stderr=b"src/app.py:401: AssertionError: 429 ms > 403 bytes")
        self.assertEqual(out_fp.reason_code, "headless_cli_exit_1")
        tool_ev = json.dumps({"type": "tool_result", "status": "failed", "result": "HTTP 429 Too Many Requests"}).encode()
        out_tool = self.run_cli(tool_ev, b"unit test failed", exit_code=1)
        self.assertEqual(out_tool.reason_code, "headless_cli_exit_1")

        # 3) Never overwrite headless_tool_permission_denied with headless_auth_failed
        out_perm = self.run_cli(stderr=b"tool call denied: HTTP 403 Forbidden")
        self.assertEqual(out_perm.reason_code, "headless_tool_permission_denied")

        # 4) Built-in adapter error envelopes (ClaudeCode is_error, ZCode projection.failed, DSH final error)
        cc_ev = json.dumps({"type": "result", "is_error": True, "result": "API Error: HTTP 429 rate_limit_exceeded"}).encode()
        self.assertEqual(self.run_cli(cc_ev, exit_code=1).reason_code, "headless_quota_exceeded")
        zc_ev = json.dumps({"type": "result", "projection": {"status": "failed"}, "response": "HTTP 401 invalid_api_key"}).encode()
        self.assertEqual(self.run_cli(zc_ev, exit_code=1).reason_code, "headless_auth_failed")
        dsh_ev = json.dumps({"type": "final", "reason": {"kind": "error", "message": "HTTP 429 too many requests"}}).encode()
        self.assertEqual(self.run_cli(dsh_ev, exit_code=1).reason_code, "headless_quota_exceeded")


class DispatchErrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.store.create_project(name="test", project_id="p", workspace_path=str(self.repo))
        self.runtime = LocalWorktreeRuntime()
        self.runner = Mock(return_value=WorkerRunOutcome(
            completed=False, exit_code=1, reason_code="headless_quota_exceeded",
            summary="订阅额度或速率受限 (429)：resets in 2h 46m", elapsed_sec=1,
        ))
        self.scheduler = DispatchScheduler(
            self.store, self.runtime, self.root, clis={"opencode": CLI}, worker_runner=self.runner,
            fast_crash_threshold=1,
        )

    def claim(self, kind="consult", attempts=1):
        specs = {"consult": {"deliverable": "结论"}, "controlled_op": {"action": "notify"}, "code": {}}
        self.store.create_run(
            project_id="p", title="task", scope="test", lead_role="codex", base_commit="abc123",
            artifact_type=kind, artifact_spec=specs[kind], approval_mode="auto",
            cards=[{"cardId": "c", "title": "test", "summary": "test",
                    "paths": ["a.py"] if kind == "code" else [], "eligibleRoles": ["opencode", "dsh"],
                    "maxAttempts": attempts, "timeoutSeconds": 600}],
        )
        job = self.store.claim_next_dispatch(available_roles=["opencode"])
        self.assertIsNotNone(job)
        return job

    def blocked_meta(self, job):
        events, _ = self.store.list_events()
        return next(e["meta"] for e in events if e["kind"] == "worker_blocked"
                    and e["meta"].get("dispatchId") == job["dispatchId"])

    def test_quota_refunds_switches_role_and_clears_detail_on_success(self):
        job = self.claim()
        self.scheduler._execute_job(job, threading.Event())
        card = self.store.get_run_detail(job["taskRef"])["dispatchPool"]["cards"][0]
        self.assertEqual((card["status"], card["attempt"]), ("queued", 0))
        self.assertEqual(self.scheduler.clis()["opencode"].status, "cooldown")
        self.assertEqual(self.blocked_meta(job)["reasonZh"], "额度或速率受限 (429)")
        second = self.store.claim_next_dispatch(available_roles=["opencode", "dsh"])
        self.assertEqual((second["role"], second["attempt"]), ("dsh", 1))
        done = self.store.finish_dispatch(second["dispatchId"], passed=True, summary="done")["cards"][0]
        self.assertNotIn("errorDetail", done)
        self.assertNotIn("errorDetail", done["runs"][-1])
        self.assertEqual(done["runs"][0]["errorDetail"], self.runner.return_value.summary)

    def test_controlled_op_never_replays_on_quota(self):
        job = self.claim("controlled_op", attempts=3)
        self.scheduler._execute_job(job, threading.Event())
        card = self.store.get_run_detail(job["taskRef"])["cards"][0]
        self.assertEqual(card["reasonCode"], "readback_required_before_retry")
        self.assertEqual((card["status"], card["attempt"]), ("blocked_non_retryable", 1))
        self.assertIsNone(self.store.claim_next_dispatch(available_roles=["opencode", "dsh"]))
        self.assertEqual(self.scheduler.clis()["opencode"].status, "ready")
        self.runner.assert_called_once()

    def test_error_detail_in_event_and_snapshot(self):
        job = self.claim()
        detail = self.store.finish_dispatch(
            job["dispatchId"], passed=False, reason_code="headless_auth_failed",
            summary="401\nAuthorization: Bearer secret123456789 " + "x" * 300,
        )
        card = detail["dispatchPool"]["cards"][0]
        meta = self.blocked_meta(job)
        self.assertEqual(meta["timeoutSeconds"], 600)
        self.assertEqual(card["timeoutSeconds"], 600)
        for item in (card, card["runs"][-1], meta):
            self.assertEqual(item["reasonZh"], "认证或凭据失效")
            self.assertEqual(item["errorDetail"], meta["errorDetail"])
            self.assertNotIn("secret123", item["errorDetail"])
            self.assertNotIn("\n", item["errorDetail"])
            self.assertEqual(len(item["errorDetail"]), 220)

    def test_placeholder_omitted(self):
        job = self.claim()
        card = self.store.finish_dispatch(job["dispatchId"], passed=False, summary=" 非代码任务执行失败\n")["cards"][0]
        for item in (card, card["runs"][0], self.blocked_meta(job)):
            self.assertNotIn("errorDetail", item)

    def test_cancel_inside_prepare_prunes_late_path_without_launch(self):
        job = self.claim("code")
        created = []

        def prepare(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created.append(worktree_dir)
            self.store.cancel_run(job["taskRef"], runtime=self.runtime)
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir,
                                  branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare), \
                patch.object(self.runtime, "build_repo_map_text") as build_map, \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job, threading.Event())
        self.runner.assert_not_called()
        build_map.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())
        with self.store._read() as conn:
            d = conn.execute("SELECT * FROM dispatches").fetchone()
            task = conn.execute("SELECT * FROM tasks").fetchone()
        self.assertEqual((d["status"], d["worktree_path"]), ("cancelled", str(created[0])))
        self.assertEqual(task["status"], "cancelled")
        self.assertFalse(task["worktree_path"])

    def test_late_path_is_write_once_and_isolated_from_new_attempt(self):
        job = self.claim("code")
        old = job["dispatchId"]
        self.store.retry_card(job["taskRef"], card_id="c")
        new = self.store.claim_next_dispatch(available_roles=["dsh"])
        self.store.mark_dispatch_runtime(new["dispatchId"], worktree_path="new", status="running")

        def rows():
            with self.store._read() as conn:
                task = dict(conn.execute("SELECT * FROM tasks").fetchone())
                dispatches = {d["dispatch_id"]: dict(d) for d in conn.execute("SELECT * FROM dispatches")}
            return task, dispatches

        expected_task, expected_dispatches = rows()
        with self.assertRaises(StoreError):
            self.store.mark_dispatch_runtime(old, worktree_path="rejected", proc_meta={"state": "launching"})
        self.store.mark_dispatch_runtime(old, worktree_path="old", status="verifying", pid=123, pgid=123)
        self.store.mark_dispatch_runtime(old, worktree_path="replacement", status="running")
        expected_dispatches[old]["worktree_path"] = "old"
        self.assertEqual(rows(), (expected_task, expected_dispatches))

    def test_cancel_ev_before_db_cancel_and_retry_card_during_prepare_do_not_orphan(self):
        # 1) cancel_ev set before DB cancel: scheduler settles dispatch as task_cancelled (not stuck running)
        job = self.claim("code")
        cancel_ev = threading.Event()
        created = []

        def prepare(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created.append(worktree_dir)
            cancel_ev.set()
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir,
                                  branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job, cancel_ev)
        self.assertFalse(created[0].exists())
        with self.store._read() as conn:
            d = conn.execute("SELECT status FROM dispatches WHERE dispatch_id=?", (job["dispatchId"],)).fetchone()
        self.assertEqual(d["status"], "cancelled")

        # 2) retry_card cancels attempt 1 inside prepare_worktree while run stays active -> attempt 1 worktree removed
        job2 = self.claim("code")
        created2 = []

        def prepare_retry(*, worktree_dir, repo_path, branch_name, base_commit, **kwargs):
            worktree_dir.mkdir(parents=True)
            created2.append(worktree_dir)
            self.store.retry_card(job2["taskRef"], card_id="c")
            return WorktreeHandle(repo_path=repo_path, worktree_dir=worktree_dir,
                                  branch_name=branch_name, base_commit=base_commit)

        with patch.object(self.runtime, "prepare_worktree", side_effect=prepare_retry), \
                patch("teamupd.runtime._run_git"):
            self.scheduler._execute_job(job2, threading.Event())
        self.assertFalse(created2[0].exists())
