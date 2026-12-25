"""Murphy's-law regression tests for Team Up v0.8.0 (Control-Plane Signal Fidelity)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd.adapters.base import extract_usage_from_jsonl_events
from teamupd.mcp_bridge import (
    McpLease,
    McpLeaseManager,
    parse_mcp_usage,
    sanitize_mcp_model,
)
from teamupd.mcp_worker import (
    InvalidParams,
    McpWorkerServer,
    _validate_model_argument,
    _validate_usage_argument,
)
from teamupd.scheduler import DispatchScheduler
from teamupd.server import _detect_readonly_code_mismatch_warnings, _extract_compact_exception_frames
from teamupd.store import REASON_ZH, StoreError, TeamUpStore, _error_detail
from teamupd.worker_stream import _cli_failure, is_diff_or_code_noise_line, strip_think_tags
from teamupd.workers import HostCliInfo, WorkerRunOutcome, build_non_code_prompt_sections
from trisession import model_probe
from trisession.headless_job import _evaluate_active_grace


class Package1DaemonAndBomTests(unittest.TestCase):
    def test_cleanup_temp_dir_best_effort_swallows_winerror32(self) -> None:
        with tempfile.TemporaryDirectory() as parent:
            target = Path(parent) / "locked"
            target.mkdir()
            calls = []

            def flaky_rmtree(path, ignore_errors=False):
                calls.append((Path(path), ignore_errors))
                if not ignore_errors:
                    raise PermissionError(32, "being used by another process")

            with patch.object(model_probe.shutil, "rmtree", side_effect=flaky_rmtree), \
                 patch.object(model_probe.time, "sleep"):
                model_probe._cleanup_temp_dir_best_effort(target, retries=2, delay_sec=0.01)
            self.assertEqual(len(calls), 3)
            self.assertTrue(calls[-1][1])

    def test_clean_agy_label_rejects_bom(self) -> None:
        self.assertEqual(model_probe._clean_agy_label("\ufeffGemini Helium (High)"), "")
        self.assertEqual(model_probe._clean_agy_label("Gemini Helium\ufeff"), "")
        self.assertEqual(model_probe._clean_agy_label("Gemini Helium (High)"), "Gemini Helium (High)")

    def test_probe_antigravity_swr_nonblocking_and_retains_good_catalog(self) -> None:
        orig_cache = model_probe._AGY_CATALOG_CACHE
        orig_inflight = model_probe._AGY_REFRESH_INFLIGHT
        orig_gen = model_probe._AGY_CACHE_GEN
        orig_active = model_probe._AGY_ACTIVE_IDENTITY
        try:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                exe = home / model_probe.ANTIGRAVITY_EXE
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"fake")
                identity = model_probe._agy_cache_key_for_input(home, None)
                good = {
                    "defaultModel": None,
                    "defaultDisplayName": None,
                    "availableModels": [{"id": "gemini-helium-high", "family": "Gemini Helium"}],
                    "supportsCliOverride": True,
                    "supportsEffortOverride": True,
                    "cliFlag": "--model",
                    "source": "antigravity_cli_models",
                    "stale": False,
                }
                model_probe._AGY_CATALOG_CACHE = (identity, time.monotonic() - 1.0, good)
                model_probe._AGY_REFRESH_INFLIGHT = False
                model_probe._AGY_ACTIVE_IDENTITY = identity

                entered = threading.Event()
                release = threading.Event()

                def slow_fail(_cli):
                    acquired = model_probe._AGY_CATALOG_LOCK.acquire(blocking=False)
                    if acquired:
                        model_probe._AGY_CATALOG_LOCK.release()
                    self.assertTrue(acquired, "_AGY_CATALOG_LOCK must not be held during I/O")
                    entered.set()
                    release.wait(timeout=2.0)
                    return model_probe._parse_agy_catalog(b"", b"")

                with patch.object(model_probe, "_query_agy_catalog", side_effect=slow_fail):
                    t0 = time.monotonic()
                    res = model_probe._probe_antigravity(home, None)
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 0.5)
                    self.assertEqual(res["availableModels"][0]["id"], "gemini-helium-high")
                    self.assertTrue(entered.wait(timeout=2.0))
                    release.set()
                    deadline = time.monotonic() + 2.0
                    while model_probe._AGY_REFRESH_INFLIGHT and time.monotonic() < deadline:
                        time.sleep(0.02)
                self.assertEqual(model_probe._AGY_CATALOG_CACHE[2]["availableModels"][0]["id"], "gemini-helium-high")
                self.assertFalse(model_probe._AGY_CATALOG_CACHE[2]["stale"])
        finally:
            model_probe._AGY_CATALOG_CACHE = orig_cache
            model_probe._AGY_REFRESH_INFLIGHT = orig_inflight
            model_probe._AGY_CACHE_GEN = orig_gen
            model_probe._AGY_ACTIVE_IDENTITY = orig_active

    def test_swr_stale_background_refresh_cannot_overwrite_newer_identity(self) -> None:
        orig_cache = model_probe._AGY_CATALOG_CACHE
        orig_gen = model_probe._AGY_CACHE_GEN
        orig_active = model_probe._AGY_ACTIVE_IDENTITY
        try:
            id_a = ("exe", "a", "1", "1")
            id_b = ("exe", "b", "2", "2")
            cat_b = {
                "defaultModel": "model-b",
                "defaultDisplayName": "Model B",
                "availableModels": [{"id": "model-b", "family": "B"}],
                "supportsCliOverride": True,
                "supportsEffortOverride": False,
                "cliFlag": "--model",
                "source": "antigravity_cli_models",
                "stale": False,
            }
            model_probe._AGY_CACHE_GEN = 2
            model_probe._AGY_ACTIVE_IDENTITY = id_b
            model_probe._AGY_CATALOG_CACHE = (id_b, time.monotonic() + 300.0, cat_b)
            # Stale refresh from generation 1 (id_a) MUST NOT overwrite generation 2 (id_b).
            model_probe._refresh_agy_catalog_once(Path("."), None, id_a, expected_gen=1)
            self.assertEqual(model_probe._AGY_CATALOG_CACHE[0], id_b)
            self.assertEqual(model_probe.cached_antigravity_default_model(), "model-b")
        finally:
            model_probe._AGY_CATALOG_CACHE = orig_cache
            model_probe._AGY_CACHE_GEN = orig_gen
            model_probe._AGY_ACTIVE_IDENTITY = orig_active

    def test_schedule_agy_refresh_resets_inflight_and_returns_false_on_start_error(self) -> None:
        orig_inflight = model_probe._AGY_REFRESH_INFLIGHT
        try:
            model_probe._AGY_REFRESH_INFLIGHT = False
            with patch.object(model_probe.threading, "Thread") as thread_cls:
                thread_cls.return_value.start.side_effect = RuntimeError("cannot start thread")
                started = model_probe._schedule_agy_refresh(Path("."), None, ("exe", "x", "1", "1"))
            self.assertFalse(started)
            self.assertFalse(model_probe._AGY_REFRESH_INFLIGHT)
        finally:
            model_probe._AGY_REFRESH_INFLIGHT = orig_inflight

    def test_compact_exception_frames_includes_cause_chain_and_redacts(self) -> None:
        def inner_boom():
            raise ValueError("inner")

        def outer_boom():
            try:
                inner_boom()
            except ValueError as e1:
                raise RuntimeError("outer") from e1

        try:
            outer_boom()
        except RuntimeError as exc:
            frames = _extract_compact_exception_frames(exc, limit=8)
        self.assertTrue(any("in outer_boom" in f for f in frames))
        self.assertTrue(any("in inner_boom" in f for f in frames))
        self.assertTrue(all("test_v080_signal_fidelity.py" in f for f in frames))


class Package2ErrorsAndGraceTests(unittest.TestCase):
    def test_cli_failure_turn_failed_multiline_think_and_noise_filtering(self) -> None:
        self.assertIn("headless_provider_turn_failed", REASON_ZH)
        empty_info = {"found": False, "message": "", "fallback_name": "", "semantic_text": "", "retry_after_ms": None}

        # Multi-line <think> MUST be stripped before line splitting so reasoning never leaks.
        rc_t, detail_t = _cli_failure(
            [], [], [], ["Real error"],
            "headless_cli_exit_1", "", empty_info,
            stderr_tail="<think>\nsecret reasoning\n</think>\nReal error",
        )
        self.assertEqual(rc_t, "headless_cli_exit_1")
        self.assertEqual(detail_t, "Real error")
        self.assertNotIn("secret reasoning", detail_t)

        # Literal mid-sentence <think>/</think> MUST NOT destroy real error text.
        self.assertIn("Invalid XML tag", strip_think_tags("Invalid XML tag <think> in template line 42"))
        self.assertIn("Parse error:", strip_think_tags("Parse error: unexpected closing tag </think> at col 12"))

        # stderr turn-failed wins over unrelated earlier line.
        rc, detail = _cli_failure(
            [], [], [], ["Starting turn...", "Prompt turn ended with reason: failed"],
            "headless_cli_exit_1", "", empty_info,
            stderr_tail="Starting turn...\n), ).slice(0, 8); + const foo = 1\nPrompt turn ended with reason: failed",
        )
        self.assertEqual(rc, "headless_provider_turn_failed")
        self.assertEqual(detail, "Prompt turn ended with reason: failed")

        # Raw stdout quoting turn-failed MUST NOT false-positive reclassify an assertion failure.
        rc_so, detail_so = _cli_failure(
            [], [], ["AssertionError: test_foo failed", "Prompt turn ended with reason: failed"], [],
            "headless_cli_exit_1", "", empty_info,
            stdout_tail="AssertionError: test_foo failed\nPrompt turn ended with reason: failed",
        )
        self.assertEqual(rc_so, "headless_cli_exit_1")
        self.assertEqual(detail_so, "AssertionError: test_foo failed")

        # Quota/auth signals must still win over turn-failed text.
        rc_q, _ = _cli_failure(
            [], [], [], ["HTTP 429 too many requests\nPrompt turn ended with reason: failed"],
            "headless_cli_exit_1", "", empty_info,
            stderr_tail="HTTP 429 too many requests\nPrompt turn ended with reason: failed",
        )
        self.assertEqual(rc_q, "headless_quota_exceeded")
        rc_a, _ = _cli_failure(
            [], [], [], ["HTTP 401 unauthorized\nPrompt turn ended with reason: failed"],
            "headless_cli_exit_1", "", empty_info,
            stderr_tail="HTTP 401 unauthorized\nPrompt turn ended with reason: failed",
        )
        self.assertEqual(rc_a, "headless_auth_failed")

        # Noise lines vs real errors.
        self.assertTrue(is_diff_or_code_noise_line("), ).slice(0, 8); + foo"))
        self.assertTrue(is_diff_or_code_noise_line("diff --git a/x.py b/x.py"))
        self.assertTrue(is_diff_or_code_noise_line("@@ -1,2 +1,3 @@"))
        self.assertTrue(is_diff_or_code_noise_line("+foo = bar + 1"))
        self.assertFalse(is_diff_or_code_noise_line("--- FATAL: database unavailable"))
        self.assertFalse(is_diff_or_code_noise_line("TypeError: foo.slice(0, 8) + bar is not a function"))
        self.assertEqual(_error_detail("), ).slice(0, 8); + foo"), {})
        self.assertEqual(
            _error_detail("diff --git a/x.py b/x.py\nReal error: connection refused"),
            {"errorDetail": "Real error: connection refused"},
        )
        self.assertEqual(_error_detail("<think>hidden</think> 真实错误"), {"errorDetail": "真实错误"})

    def test_short_timeout_180s_enters_active_grace_with_75s_io_gap(self) -> None:
        timeout_now, grace_active, entered = _evaluate_active_grace(
            now=180.0,
            soft_deadline=180.0,
            hard_deadline=1080.0,
            active_grace_seconds=900.0,
            grace_idle_timeout=90.0,
            grace_active=False,
            fs_changes=0,
            activity_output_size=215000,
            last_io_activity=105.0,
        )
        self.assertFalse(timeout_now)
        self.assertTrue(grace_active)
        self.assertTrue(entered)

        timeout_idle, _, _ = _evaluate_active_grace(
            now=180.0,
            soft_deadline=180.0,
            hard_deadline=1080.0,
            active_grace_seconds=900.0,
            grace_idle_timeout=90.0,
            grace_active=False,
            fs_changes=0,
            activity_output_size=215000,
            last_io_activity=85.0,
        )
        self.assertTrue(timeout_idle)

    def test_build_stats_and_fast_crash_include_turn_failed_and_extended_sec(self) -> None:
        out = WorkerRunOutcome(
            completed=False,
            reason_code="headless_provider_turn_failed",
            elapsed_sec=4.2,
            fs_changes=0,
            extended_sec=42.5,
        )
        self.assertTrue(DispatchScheduler._is_fast_infra_crash(out))
        st = DispatchScheduler._build_stats(out)
        self.assertEqual(st.get("extendedSec"), 42.5)


class Package3WarningsAndSalvageTests(unittest.TestCase):
    def test_readonly_code_mismatch_warnings_option_a(self) -> None:
        # Non-list cards must NEVER raise TypeError (HTTP 500).
        self.assertEqual(_detect_readonly_code_mismatch_warnings("code", "t", "", 123), [])

        cards = [{"cardId": "c1", "title": "只读审查顶栏布局", "summary": "请只读诊断 Coach 遮挡问题，禁止改代码"}]
        warns = _detect_readonly_code_mismatch_warnings("code", "只读审查", "", cards)
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["code"], "readonly_intent_on_code_card")
        self.assertEqual(warns[0]["cardId"], "c1")

        # Negated write phrase must NOT suppress warning.
        neg_cards = [{"cardId": "c1", "title": "审查", "summary": "只读审查，不要直接修复或提交补丁，禁止改代码"}]
        self.assertEqual(len(_detect_readonly_code_mismatch_warnings("code", "审查", "", neg_cards)), 1)

        # Prompt field inspected even when summary is non-empty.
        prompt_cards = [{"cardId": "c1", "title": "x", "summary": "overview", "prompt": "只读分析根因"}]
        self.assertEqual(len(_detect_readonly_code_mismatch_warnings("code", "x", "", prompt_cards)), 1)

        # Silent when artifactType is consult or when card explicitly requests edits.
        self.assertEqual(_detect_readonly_code_mismatch_warnings("consult", "只读审查", "", cards), [])
        write_cards = [{"cardId": "c2", "title": "修复顶栏", "summary": "直接修复并提交补丁"}]
        self.assertEqual(_detect_readonly_code_mismatch_warnings("code", "顶栏任务", "", write_cards), [])
        # Top-level mixed "先只读分析再落地" + impl card must NOT false-positive.
        mixed_cards = [{"cardId": "c3", "title": "调整逻辑", "summary": "调整 handle_one_request 逻辑"}]
        self.assertEqual(_detect_readonly_code_mismatch_warnings("code", "先只读分析再落地", "", mixed_cards), [])

    def test_non_code_prompt_renders_readonly_focus_paths(self) -> None:
        sec = build_non_code_prompt_sections(
            task_ref="TASK-1",
            card_id="c1",
            card_title="审查",
            card_summary="看这两个文件",
            workspace=Path("D:/repo"),
            artifact_type="consult",
            focus_paths=["src/a.py", "src/b.py", "*"],
        )
        rendered = sec.render()
        self.assertIn("只读重点查阅路径", rendered)
        self.assertIn("src/a.py", rendered)
        self.assertIn("src/b.py", rendered)

    def _run_non_code_scheduler_case(
        self,
        *,
        artifact_type: str,
        outcome: WorkerRunOutcome,
        paths: list[str] | None = None,
    ) -> dict:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.db")
            try:
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-t")
                run = store.create_run(
                    project_id=proj.get("projectId") or proj.get("project_id") or "proj-t",
                    title="t",
                    scope="",
                    lead_role="codex",
                    base_commit="",
                    artifact_type=artifact_type,
                    approval_mode="auto",
                    cards=[{
                        "cardId": "c1",
                        "title": "review",
                        "summary": "analyze",
                        "paths": paths if paths is not None else [],
                        "eligibleRoles": ["opencode"],
                    }],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                self.assertIsNotNone(job)
                cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
                sched = DispatchScheduler(
                    store=store,
                    runtime=MagicMock(),
                    data_root=root,
                    clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                detail = store.get_run_detail(run["taskRef"])
                run_row = dict(detail["cards"][0]["runs"][0])
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, reason_code, summary, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                import json as _json
                run_row["status"] = raw["status"]
                run_row["reasonCode"] = raw["reason_code"]
                run_row["summary"] = raw["summary"] or ""
                run_row["stats"] = _json.loads(raw["stats_json"]) if raw and raw["stats_json"] else {}
                return run_row
            finally:
                pass

    def test_consult_overlapping_paths_and_salvage_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.db")
            try:
                cards = [
                    {"cardId": "c1", "title": "审查 A", "summary": "A", "paths": ["src/shared.py"]},
                    {"cardId": "c2", "title": "审查 B", "summary": "B", "paths": ["src/shared.py"]},
                ]
                with self.assertRaises(StoreError) as ctx:
                    store._validate_dag_and_paths(cards, allow_empty_paths=False, allow_overlapping_paths=False)
                self.assertEqual(ctx.exception.code, "cli_write_paths_overlap")
                norm = store._validate_dag_and_paths(cards, allow_empty_paths=True, allow_overlapping_paths=True)
                self.assertEqual(len(norm), 2)
            finally:
                pass

        good_prose = "结论：已完成核心机制排查。\n" + ("核心发现与修复建议说明，包含具体文件行号与验证证据。" * 10)
        # 1) consult timeout with >=200 chars real prose -> salvaged!
        d_ok = self._run_non_code_scheduler_case(
            artifact_type="consult",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_timed_out",
                partial_summary=good_prose, elapsed_sec=1200.0,
            ),
        )
        self.assertEqual(d_ok["status"], "passed")
        self.assertTrue(d_ok["stats"].get("salvaged"))
        self.assertTrue(d_ok["summary"].startswith("[超时兜底回收 · 已截断请复核]"))

        # 2) Short <200 chars -> NOT salvaged.
        d_short = self._run_non_code_scheduler_case(
            artifact_type="consult",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_timed_out",
                partial_summary="太短了只有几个字", elapsed_sec=1200.0,
            ),
        )
        self.assertEqual(d_short["status"], "failed")

        # 3) Fatal traceback / auth / quota -> NEVER salvaged.
        d_tb = self._run_non_code_scheduler_case(
            artifact_type="research",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_timed_out",
                partial_summary="Traceback (most recent call last):\n" + good_prose,
                elapsed_sec=1200.0,
            ),
        )
        self.assertEqual(d_tb["status"], "failed")

        d_auth = self._run_non_code_scheduler_case(
            artifact_type="consult",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_timed_out",
                partial_summary=good_prose,
                stderr_tail="HTTP 401 unauthorized",
                elapsed_sec=1200.0,
            ),
        )
        self.assertEqual(d_auth["status"], "failed")

        # 4) file & controlled_op NEVER salvage.
        d_file = self._run_non_code_scheduler_case(
            artifact_type="file",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_timed_out",
                partial_summary=good_prose, elapsed_sec=1200.0,
            ),
        )
        self.assertEqual(d_file["status"], "failed")

        d_ctrl = self._run_non_code_scheduler_case(
            artifact_type="controlled_op",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_timed_out",
                partial_summary=good_prose, elapsed_sec=1200.0,
            ),
        )
        self.assertEqual(d_ctrl["status"], "failed")
        self.assertEqual(d_ctrl["reasonCode"], "readback_required_before_retry")

        # 5) JSON-only noise -> NEVER salvaged.
        d_json = self._run_non_code_scheduler_case(
            artifact_type="consult",
            outcome=WorkerRunOutcome(
                completed=False, reason_code="headless_stalled",
                partial_summary='{"type":"tool_use","data":"' + ("x" * 300) + '"}',
                elapsed_sec=500.0,
            ),
        )
        self.assertEqual(d_json["status"], "failed")


class Package4UsageAndMcpObservabilityTests(unittest.TestCase):
    def test_opencode_step_finish_parsing_and_bounds(self) -> None:
        ev = {
            "type": "step_finish",
            "part": {
                "id": "prt-1",
                "messageID": "msg-1",
                "cost": 0.0025,
                "cost_currency": "USD",
                "tokens": {
                    "total": 1250,
                    "input": 200,
                    "output": 150,
                    "reasoning": 50,
                    "cache": {"read": 800, "write": 50},
                },
            },
        }
        recs = extract_usage_from_jsonl_events([ev], role="opencode", model="glm-5")
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r.call_id, "prt-1")
        self.assertEqual(r.input_tokens, 1050)
        self.assertEqual(r.cache_read_tokens, 800)
        self.assertEqual(r.cache_write_tokens, 50)
        self.assertEqual(r.output_tokens, 150)
        self.assertIs(r.input_includes_cache, False)
        self.assertAlmostEqual(r.cost_amount or 0.0, 0.0025)
        self.assertEqual(r.cost_currency, "USD")
        self.assertEqual(r.unknown_reason, "")

        # Inclusive c_read + c_write > raw_in MUST be rejected.
        bad_bounds = {
            "type": "step_finish",
            "part": {
                "id": "p2",
                "tokens": {"input": 100, "output": 20, "cache": {"read": 60, "write": 60}, "total": 120},
            },
        }
        self.assertEqual(extract_usage_from_jsonl_events([bad_bounds], role="opencode")[0].unknown_reason, "invalid_usage_bounds")

        # Malformed non-dict cache MUST be rejected.
        bad_cache = {
            "type": "step_finish",
            "part": {"id": "p3", "tokens": {"input": 100, "output": 20, "cache": "bad", "total": 120}},
        }
        self.assertEqual(extract_usage_from_jsonl_events([bad_cache], role="opencode")[0].unknown_reason, "invalid_cached_token_field")

    def test_dsh_and_zcode_camelcase_reconciliation(self) -> None:
        dsh_ev = {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 2,
            "usage": {"inputTokens": 120, "outputTokens": 50, "totalTokens": 1170, "cacheReadTokens": 1000},
        }
        dsh_recs = extract_usage_from_jsonl_events([dsh_ev], role="dsh")
        self.assertEqual(dsh_recs[0].call_id, "turn-1-step-2")
        self.assertEqual(dsh_recs[0].input_tokens, 1120)
        self.assertEqual(dsh_recs[0].cache_read_tokens, 1000)
        self.assertIs(dsh_recs[0].input_includes_cache, False)

        zcode_ev = {
            "type": "result",
            "usage": {
                "source": "session",
                "modelRequestCount": 3,
                "inputTokens": 1000,
                "outputTokens": 200,
                "totalTokens": 1200,
                "cacheReadTokens": 800,
                "cacheWriteTokens": 50,
            },
        }
        z_recs = extract_usage_from_jsonl_events([zcode_ev], role="zcode")
        self.assertEqual(z_recs[0].input_tokens, 1000)
        self.assertEqual(z_recs[0].cache_read_tokens, 800)
        self.assertEqual(z_recs[0].cache_write_tokens, 50)
        self.assertIs(z_recs[0].input_includes_cache, True)

        # Ambiguous totalTokens & null cacheReadTokens stay honest.
        bad_ev = {
            "type": "status", "phase": "step_end", "turn": 1, "step": 1,
            "usage": {"inputTokens": 100, "outputTokens": 50, "totalTokens": 9999, "cacheReadTokens": 80},
        }
        self.assertEqual(extract_usage_from_jsonl_events([bad_ev], role="dsh")[0].unknown_reason, "ambiguous_cache_accounting")

        null_ev = {
            "type": "status", "phase": "step_end", "turn": 1, "step": 1,
            "usage": {"inputTokens": 100, "outputTokens": 50, "totalTokens": 150, "cacheReadTokens": None},
        }
        self.assertEqual(extract_usage_from_jsonl_events([null_ev], role="dsh")[0].unknown_reason, "invalid_cached_token_field")

    def test_antigravity_event_result_cache_read_and_ambiguity(self) -> None:
        agy_excl = {
            "event": "result",
            "result": {
                "usage": {
                    "input_tokens": 200, "output_tokens": 100, "thinking_tokens": 50,
                    "cache_read_tokens": 800, "total_tokens": 1150,
                }
            },
        }
        recs = extract_usage_from_jsonl_events([agy_excl], role="antigravity")
        self.assertEqual(recs[0].input_tokens, 1000)
        self.assertEqual(recs[0].cache_read_tokens, 800)
        self.assertIs(recs[0].input_includes_cache, False)

        # Corrupted total_tokens even with cache_read_tokens == 0 MUST be ambiguous.
        agy_zero_bad = {
            "event": "result",
            "result": {"usage": {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20, "total_tokens": 999}},
        }
        self.assertEqual(
            extract_usage_from_jsonl_events([agy_zero_bad], role="antigravity")[0].unknown_reason,
            "ambiguous_cache_accounting",
        )

        # Missing total_tokens when cache_read_tokens > 0 MUST be ambiguous.
        agy_no_tot = {
            "event": "result",
            "result": {"usage": {"input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 20}},
        }
        self.assertEqual(
            extract_usage_from_jsonl_events([agy_no_tot], role="antigravity")[0].unknown_reason,
            "ambiguous_cache_accounting",
        )

    def test_mcp_model_and_usage_validators_parity(self) -> None:
        self.assertEqual(sanitize_mcp_model("kimi-k2.5"), "kimi-k2.5")
        self.assertEqual(_validate_model_argument("  kimi-k2.5  "), "kimi-k2.5")
        self.assertEqual(sanitize_mcp_model(None), "")
        for bad_model in (123, True, "bad\nmodel", "bad\ufeffmodel", "x" * 97):
            with self.assertRaises(StoreError):
                sanitize_mcp_model(bad_model)
            with self.assertRaises(InvalidParams):
                _validate_model_argument(bad_model)

        self.assertEqual(
            parse_mcp_usage({"input_tokens": 100, "cache_read_tokens": 40, "input_includes_cache": True}),
            {"input_tokens": 100, "cache_read_tokens": 40, "input_includes_cache": True},
        )
        for bad_usage in (
            "nope",
            {"extra": 1},
            {"input_tokens": -1},
            {"input_tokens": True},
            {"input_tokens": 1.5},
            {"input_tokens": None},
            {"input_tokens": 10**30},
            {"input_includes_cache": "yes"},
            {"input_includes_cache": None},
        ):
            with self.assertRaises(StoreError):
                parse_mcp_usage(bad_usage)
            with self.assertRaises(InvalidParams):
                _validate_usage_argument(bad_usage)

        client = MagicMock()
        client.submit_card.return_value = {"ok": True, "accepted": True}
        srv = McpWorkerServer(role="kimiwork", client=client)
        srv._invoke_tool(
            "teamup_submit_card",
            {
                "dispatch_id": "dsp-1",
                "summary": "done",
                "passed": True,
                "model": "kimi-k2.5",
                "usage": {"input_tokens": 100, "cache_read_tokens": 60, "input_includes_cache": True},
            },
        )
        client.submit_card.assert_called_once_with(
            dispatch_id="dsp-1",
            summary="done",
            passed=True,
            reason="",
            model="kimi-k2.5",
            usage={"input_tokens": 100, "cache_read_tokens": 60, "input_includes_cache": True},
        )

    def test_mcp_bridge_connected_expired_flush_usage_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MagicMock()
            store.is_dispatch_cancelled.return_value = False
            store.is_dispatch_drain_held.return_value = False
            runtime = MagicMock()
            sched = MagicMock()
            sched._finish_dispatch.side_effect = [
                RuntimeError("transient sqlite busy"),
                {"status": "accepted", "dispatches": []},
            ]
            mgr = McpLeaseManager(
                store, runtime, sched, MagicMock(), Path(td),
                settlement_retry_interval_sec=0.0,
            )
            wt = Path(td) / "wt"
            wt.mkdir()
            lease = McpLease(
                dispatch_id="dsp-abc",
                role="kimiwork",
                card_id="c1",
                task_ref="TASK-1",
                run_id="run-1",
                attempt=1,
                job={"projectId": "proj-1", "taskRef": "TASK-1", "paths": ["src/a.py"]},
                worktree_path=str(wt),
                artifact_type="consult",
                created_at=time.time(),
                lease_expires_at=time.time() + 600,
            )
            with mgr._lock:
                mgr._leases[lease.dispatch_id] = lease
                mgr._last_seen["kimiwork"] = time.time() - 9999.0

            # Active lease keeps mcpConnected=True even with stale last_seen.
            self.assertTrue(mgr.role_status("kimiwork")["mcpConnected"])

            # Expired lease MUST NOT report mcpConnected=True.
            lease.lease_expires_at = time.time() - 10.0
            self.assertFalse(mgr.role_status("kimiwork")["mcpConnected"])
            lease.lease_expires_at = time.time() + 600.0

            # Sample code lease outside lock using NUL-separated porcelain-z.
            lease.artifact_type = "code"
            fake_proc = SimpleNamespace(
                returncode=0,
                stdout=" M src/a.py\x00?? .teamup/notes 1.md\x00R  src/new.py\x00src/old.py\x00",
            )

            def fake_run(cmd, **_kwargs):
                self.assertIn("--no-optional-locks", cmd)
                self.assertIn("-z", cmd)
                got = mgr._lock.acquire(blocking=False)
                if got:
                    mgr._lock.release()
                self.assertTrue(got, "McpLeaseManager._lock must not be held during git status")
                return fake_proc

            with patch("teamupd.mcp_bridge.subprocess.run", side_effect=fake_run):
                sampled = mgr._sample_active_code_leases()
            self.assertEqual(sampled, 1)
            self.assertEqual(lease.last_fs_changed_count, 2)

            # Submit fails transiently -> flush_pending_settlements retries and STILL records usage row!
            lease.artifact_type = "consult"
            mgr.submit(
                "dsp-abc",
                role="kimiwork",
                summary="完成审查结论",
                passed=True,
                model="kimi-k2.5",
                usage={"input_tokens": 500, "cache_read_tokens": 300, "output_tokens": 80, "input_includes_cache": True},
            )
            store.record_usage_call.assert_not_called()
            mgr.flush_pending_settlements()
            u_kw = store.record_usage_call.call_args.kwargs
            self.assertEqual(u_kw["model"], "kimi-k2.5")
            self.assertEqual(u_kw["source"], "api_receipt")
            self.assertEqual(u_kw["precision"], "exact")
            self.assertEqual(u_kw["input_tokens"], 500)
            self.assertEqual(u_kw["cache_read_tokens"], 300)

    def test_mcp_bridge_incl_cache_write_bounds_and_unknown_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MagicMock()
            store.is_dispatch_cancelled.return_value = False
            store.is_dispatch_drain_held.return_value = False
            sched = MagicMock()
            sched._finish_dispatch.return_value = {"status": "accepted", "dispatches": []}
            mgr = McpLeaseManager(store, MagicMock(), sched, MagicMock(), Path(td))
            lease = McpLease(
                dispatch_id="dsp-b1", role="kimiwork", card_id="c1", task_ref="TASK-2",
                run_id="run-2", attempt=1, job={"projectId": "proj-1", "taskRef": "TASK-2"},
                artifact_type="consult", created_at=time.time(), lease_expires_at=time.time() + 600,
            )
            with mgr._lock:
                mgr._leases[lease.dispatch_id] = lease
            mgr.submit(
                "dsp-b1", role="kimiwork", summary="完成", passed=True,
                usage={"input_tokens": 100, "cache_read_tokens": 60, "cache_write_tokens": 80, "input_includes_cache": True},
            )
            u_kw = store.record_usage_call.call_args.kwargs
            self.assertEqual(u_kw["source"], "unknown")
            self.assertEqual(u_kw["unknown_reason"], "invalid_usage_bounds")

            # Omitted usage records honest usage_not_reported_by_mcp.
            lease2 = McpLease(
                dispatch_id="dsp-b2", role="kimiwork", card_id="c2", task_ref="TASK-3",
                run_id="run-3", attempt=1, job={"projectId": "proj-1", "taskRef": "TASK-3"},
                artifact_type="consult", created_at=time.time(), lease_expires_at=time.time() + 600,
            )
            with mgr._lock:
                mgr._leases[lease2.dispatch_id] = lease2
            mgr.submit("dsp-b2", role="kimiwork", summary="完成", passed=True)
            u2 = store.record_usage_call.call_args.kwargs
            self.assertEqual(u2["unknown_reason"], "usage_not_reported_by_mcp")
            self.assertIsNone(u2["input_tokens"])


class CodexR1RegressionTests(unittest.TestCase):
    def test_p1_1_timeout_consult_rejects_structured_errors_and_multiline_json(self) -> None:
        import json as _json
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        prose_559 = ("结论：已完成初步排查，定位到相关模块的异常行为与潜在根因。" * 18)[:559]
        self.assertGreaterEqual(len(prose_559), 500)

        error_cases = [
            ("auth_401", {"type": "error", "error": {"message": "HTTP 401 Unauthorized"}}),
            ("turn_failed", {"type": "error", "error": {"message": "Prompt turn ended with reason: failed"}}),
            ("quota_429", {"type": "error", "statusCode": 429, "error": {"message": "quota exceeded", "statusCode": 429}}),
        ]
        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")

        for label, err_ev in error_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                stdout = (
                    _json.dumps({"type": "text", "part": {"text": prose_559}}, ensure_ascii=False)
                    + "\n"
                    + _json.dumps(err_ev, ensure_ascii=False)
                    + "\n"
                ).encode("utf-8")
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult("timeout", 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(
                        cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True,
                    )
                self.assertFalse(outcome.completed)
                self.assertEqual(outcome.reason_code, "headless_timed_out")
                self.assertTrue(outcome.salvage_veto_reason, f"expected salvage veto for {label}")

                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r1")
                run = store.create_run(
                    project_id=proj.get("projectId") or "proj-r1",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type="consult", approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(raw["status"], "failed", f"{label} must not salvage as passed")
                self.assertFalse((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))

        # Multi-line pretty-printed JSON & fenced JSON MUST NOT salvage.
        multiline_json = _json.dumps({"type": "tool_use", "data": "x" * 350}, indent=2)
        fenced_json = "```json\n" + multiline_json + "\n```"
        for label, payload in (("multiline_json", multiline_json), ("fenced_json", fenced_json)):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                stdout = (_json.dumps({"type": "text", "part": {"text": payload}}) + "\n").encode("utf-8")
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult("timeout", 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r1j")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r1j",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type="consult", approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                conn = store._connect()
                try:
                    raw = conn.execute("SELECT status FROM dispatches WHERE dispatch_id = ?", (job["dispatchId"],)).fetchone()
                finally:
                    conn.close()
                self.assertEqual(raw["status"], "failed", f"{label} must not salvage")

        # Positive controls: pure prose AND analytical prose quoting HTTP 401 / 429 (with no error event & empty stderr) DO salvage!
        analytical_prose = (
            "结论：排查了网关鉴权与限流日志。文本中出现 HTTP 401 Unauthorized 与 HTTP 429 rate limit "
            "仅属于历史日志示例说明，本轮只读诊断未发生真实报错。"
            + ("建议核对重试退避参数与告警阈值，确保观测信号准确。" * 8)
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            stdout = (_json.dumps({"type": "text", "part": {"text": analytical_prose}}, ensure_ascii=False) + "\n").encode("utf-8")
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult("timeout", 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
            ):
                outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
            self.assertEqual(outcome.salvage_veto_reason, "")
            store = TeamUpStore(root / "teamup.db")
            proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r1ok")
            store.create_run(
                project_id=proj.get("projectId") or "proj-r1ok",
                title="t", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
            )
            job = store.claim_next_dispatch(available_roles={"opencode"})
            sched = DispatchScheduler(
                store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                worker_runner=lambda *_a, **_kw: outcome,
            )
            sched._execute_job(job, threading.Event(), cli_snap=cli)
            conn = store._connect()
            try:
                raw = conn.execute("SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?", (job["dispatchId"],)).fetchone()
            finally:
                conn.close()
            self.assertEqual(raw["status"], "passed")
            self.assertTrue((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))

    def test_p1_2_exit_zero_stderr_turn_failed_not_empty_pass(self) -> None:
        import json as _json
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult(
                    "exited", 0, b"", b"Prompt turn ended with reason: failed\n",
                    elapsed_sec=3.0, grace_entered=False,
                ),
            ):
                outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
            self.assertFalse(outcome.completed)
            self.assertEqual(outcome.reason_code, "headless_provider_turn_failed")
            self.assertIn("Prompt turn ended with reason: failed", outcome.summary)

            # Control 1: plain stdout only (no structured error, empty stderr) must NOT trigger turn_failed.
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult(
                    "exited", 0, b"Prompt turn ended with reason: failed\n", b"",
                    elapsed_sec=3.0, grace_entered=False,
                ),
            ):
                out_plain = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
            self.assertTrue(out_plain.completed)

            # Control 2: genuine terminal success frame still wins over stderr text.
            success_stdout = (
                _json.dumps({"type": "text", "part": {"text": "done ok"}})
                + "\n"
                + _json.dumps({"type": "step_finish", "part": {"reason": "stop"}})
                + "\n"
            ).encode("utf-8")
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult(
                    "exited", 0, success_stdout, b"Prompt turn ended with reason: failed\n",
                    elapsed_sec=3.0, grace_entered=False,
                ),
            ):
                out_ok = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
            self.assertTrue(out_ok.completed)

    def test_p1_3_mcp_resubmit_atomic_per_attempt_model_and_usage(self) -> None:
        from tests.test_v073_mcp_bridge import _Harness

        def _usage_rows(harness):
            conn = harness.store._connect()
            try:
                return [
                    dict(r) for r in conn.execute(
                        "SELECT call_id, model, input_tokens, cache_read_tokens, precision, unknown_reason "
                        "FROM usage_records ORDER BY call_id ASC"
                    ).fetchall()
                ]
            finally:
                conn.close()

        # Case A: resubmit omits usage & switches model -> NO splicing across attempts.
        with _Harness() as harness:
            harness.create_run(role="kimiwork", artifact_type="consult", paths=[])
            st, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(st, 200)
            did = claimed["card"]["dispatchId"]
            st1, r1 = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did, "role": "kimiwork", "summary": "", "passed": True,
                "model": "first",
                "usage": {"input_tokens": 500, "cache_read_tokens": 300, "input_includes_cache": True},
            })
            self.assertEqual(st1, 200)
            self.assertTrue(r1.get("retryInPlace"))
            st2, r2 = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did, "role": "kimiwork", "summary": "ok", "passed": True,
                "model": "second",
            })
            self.assertEqual(st2, 200)
            self.assertTrue(r2.get("accepted"))
            rows = _usage_rows(harness)
            self.assertEqual(len(rows), 2)
            self.assertEqual((rows[0]["call_id"], rows[0]["model"], rows[0]["input_tokens"], rows[0]["cache_read_tokens"], rows[0]["precision"]), ("mcp:submit-1", "first", 500, 300, "exact"))
            self.assertEqual((rows[1]["call_id"], rows[1]["model"], rows[1]["input_tokens"], rows[1]["cache_read_tokens"], rows[1]["precision"], rows[1]["unknown_reason"]), ("mcp:submit-2", "second", None, None, "unknown", "usage_not_reported_by_mcp"))

        # Case B: resubmit omits model & passes new usage -> model stays "" (not "first").
        with _Harness() as harness:
            harness.create_run(role="kimiwork", artifact_type="consult", paths=[])
            _, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            did = claimed["card"]["dispatchId"]
            harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did, "role": "kimiwork", "summary": "", "passed": True,
                "model": "first",
                "usage": {"input_tokens": 100, "cache_read_tokens": 20, "input_includes_cache": True},
            })
            _, r2 = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did, "role": "kimiwork", "summary": "ok", "passed": True,
                "usage": {"input_tokens": 250, "cache_read_tokens": 50, "input_includes_cache": True},
            })
            self.assertTrue(r2.get("accepted"))
            rows = _usage_rows(harness)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["model"], "first")
            self.assertEqual((rows[1]["model"], rows[1]["input_tokens"], rows[1]["cache_read_tokens"]), ("", 250, 50))

        # Case C: code card verify failure -> retryInPlace -> rework resubmit keeps independent rows.
        with _Harness() as harness:
            harness.create_run(
                role="kimiwork",
                artifact_type="code",
                paths=["src/allowed.txt"],
                verify_commands=[["python", "-B", "verify_ok.py"]],
                max_attempts=2,
            )
            _, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            did = claimed["card"]["dispatchId"]
            wt = Path(claimed["card"]["worktreePath"])
            (wt / "src" / "allowed.txt").write_text("bad\n", encoding="utf-8")
            _, r1 = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did, "role": "kimiwork", "summary": "try1", "passed": True,
                "model": "coder-v1",
                "usage": {"input_tokens": 400, "cache_read_tokens": 100, "input_includes_cache": True},
            })
            self.assertTrue(r1.get("retryInPlace"))
            (wt / "src" / "allowed.txt").write_text("ok\n", encoding="utf-8")
            _, r2 = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did, "role": "kimiwork", "summary": "try2", "passed": True,
                "model": "coder-v2",
                "usage": {"input_tokens": 600, "cache_read_tokens": 200, "input_includes_cache": True},
            })
            self.assertTrue(r2.get("accepted"))
            rows = _usage_rows(harness)
            self.assertEqual(len(rows), 2)
            self.assertEqual((rows[0]["call_id"], rows[0]["model"], rows[0]["input_tokens"]), ("mcp:submit-1", "coder-v1", 400))
            self.assertEqual((rows[1]["call_id"], rows[1]["model"], rows[1]["input_tokens"]), ("mcp:submit-2", "coder-v2", 600))

    def test_p1_4_decoupled_usage_retry_survives_sqlite_busy(self) -> None:
        import sqlite3 as _sqlite3
        from tests.test_v073_mcp_bridge import _Harness

        # Case 1: business succeeds, first record_usage_call hits SQLite busy -> flush retries ONLY usage!
        with _Harness() as harness:
            harness.app.mcp_leases.settlement_retry_interval_sec = 0.0
            harness.create_run(role="kimiwork", artifact_type="consult", paths=[])
            _, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            did = claimed["card"]["dispatchId"]
            orig_record = harness.store.record_usage_call
            orig_finish = harness.scheduler._finish_dispatch
            calls = {"record": 0, "finish": 0}

            def flaky_record(*a, **kw):
                calls["record"] += 1
                if calls["record"] == 1:
                    raise _sqlite3.OperationalError("database is locked")
                return orig_record(*a, **kw)

            def counting_finish(*a, **kw):
                calls["finish"] += 1
                return orig_finish(*a, **kw)

            with patch.object(harness.store, "record_usage_call", side_effect=flaky_record), \
                 patch.object(harness.scheduler, "_finish_dispatch", side_effect=counting_finish):
                st, res = harness.request("POST", "/api/mcp/worker/submit", {
                    "dispatchId": did, "role": "kimiwork", "summary": "done", "passed": True,
                    "model": "kimi-k2.5",
                    "usage": {"input_tokens": 500, "cache_read_tokens": 300, "input_includes_cache": True},
                })
                self.assertEqual(st, 200)
                self.assertTrue(res.get("accepted"))
                self.assertEqual(calls["finish"], 1)
                self.assertEqual(harness.app.mcp_leases.active_count(), 0)
                self.assertEqual(harness.app.mcp_leases.flush_pending_settlements(), 1)
                self.assertEqual(calls["finish"], 1)  # MUST NOT re-run business settlement!
                self.assertEqual(calls["record"], 2)
                self.assertEqual(harness.app.mcp_leases.flush_pending_settlements(), 0)

            conn = harness.store._connect()
            try:
                rows = conn.execute("SELECT model, input_tokens, cache_read_tokens, precision FROM usage_records").fetchall()
            finally:
                conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(tuple(rows[0]), ("kimi-k2.5", 500, 300, "exact"))

        # Case 2: business fails first, then usage fails on first flush -> subsequent flush retries ONLY usage!
        with _Harness() as harness:
            harness.app.mcp_leases.settlement_retry_interval_sec = 0.0
            harness.create_run(role="kimiwork", artifact_type="consult", paths=[])
            _, claimed = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            did = claimed["card"]["dispatchId"]
            orig_record = harness.store.record_usage_call
            orig_finish = harness.scheduler._finish_dispatch
            calls = {"record": 0, "finish": 0}

            def flaky_finish(*a, **kw):
                calls["finish"] += 1
                if calls["finish"] == 1:
                    raise _sqlite3.OperationalError("database is locked")
                return orig_finish(*a, **kw)

            def flaky_record2(*a, **kw):
                calls["record"] += 1
                if calls["record"] == 1:
                    raise _sqlite3.OperationalError("database is locked")
                return orig_record(*a, **kw)

            with patch.object(harness.scheduler, "_finish_dispatch", side_effect=flaky_finish), \
                 patch.object(harness.store, "record_usage_call", side_effect=flaky_record2):
                harness.request("POST", "/api/mcp/worker/submit", {
                    "dispatchId": did, "role": "kimiwork", "summary": "done", "passed": True,
                    "model": "kimi-k2.5",
                    "usage": {"input_tokens": 300, "cache_read_tokens": 100, "input_includes_cache": True},
                })
                self.assertEqual(calls["finish"], 1)
                self.assertEqual(calls["record"], 0)
                self.assertEqual(harness.app.mcp_leases.flush_pending_settlements(), 1)
                self.assertEqual(calls["finish"], 2)
                self.assertEqual(calls["record"], 1)
                self.assertEqual(harness.app.mcp_leases.flush_pending_settlements(), 1)
                self.assertEqual(calls["finish"], 2)  # Business NOT re-entered!
                self.assertEqual(calls["record"], 2)

        # Case 3: permanent record_usage_call failure is bounded by _USAGE_RETRY_MAX_ATTEMPTS.
        from teamupd.mcp_bridge import _USAGE_RETRY_MAX_ATTEMPTS
        with tempfile.TemporaryDirectory() as td:
            store = MagicMock()
            store.record_usage_call.side_effect = RuntimeError("permanent")
            mgr = McpLeaseManager(store, MagicMock(), MagicMock(), MagicMock(), Path(td), settlement_retry_interval_sec=0.0)
            snap = {
                "project_id": "p", "task_ref": "T", "dispatch_id": "d", "attempt": 1,
                "call_id": "mcp:submit-1", "role": "kimiwork", "model": "m", "purpose": "discuss",
                "reported_usage": None,
            }
            ok, _ = mgr._record_or_enqueue_usage(snap)
            self.assertFalse(ok)
            for _ in range(_USAGE_RETRY_MAX_ATTEMPTS + 2):
                mgr.flush_pending_usage_records()
            self.assertEqual(store.record_usage_call.call_count, _USAGE_RETRY_MAX_ATTEMPTS)
            self.assertEqual(len(mgr._pending_usage_records), 0)

    def test_p1_5_agy_stale_refresh_pre_and_post_schedule_interleave(self) -> None:
        orig_cache = model_probe._AGY_CATALOG_CACHE
        orig_inflight = model_probe._AGY_REFRESH_INFLIGHT
        orig_tokens = set(model_probe._AGY_REFRESH_INFLIGHT_TOKENS)
        orig_gen = model_probe._AGY_CACHE_GEN
        orig_active = model_probe._AGY_ACTIVE_IDENTITY
        try:
            with tempfile.TemporaryDirectory() as td:
                home_a = Path(td) / "a"
                home_b = Path(td) / "b"
                for h in (home_a, home_b):
                    exe = h / model_probe.ANTIGRAVITY_EXE
                    exe.parent.mkdir(parents=True)
                    exe.write_bytes(b"fake")
                id_a = model_probe._agy_cache_key_for_input(home_a, None)
                id_b = model_probe._agy_cache_key_for_input(home_b, None)
                cat_a = {
                    "defaultModel": "model-a", "defaultDisplayName": "A",
                    "availableModels": [{"id": "model-a", "family": "A"}],
                    "supportsCliOverride": True, "supportsEffortOverride": False,
                    "cliFlag": "--model", "source": "antigravity_cli_models", "stale": False,
                }
                cat_b = {
                    "defaultModel": "model-b", "defaultDisplayName": "B",
                    "availableModels": [{"id": "model-b", "family": "B"}],
                    "supportsCliOverride": True, "supportsEffortOverride": False,
                    "cliFlag": "--model", "source": "antigravity_cli_models", "stale": False,
                }

                # Pre-schedule interleave: A reads stale snapshot at gen 1, pauses before _schedule_agy_refresh;
                # B cold-probes to gen 2; A resumes and MUST NOT borrow gen 2 or overwrite B!
                model_probe._AGY_CACHE_GEN = 1
                model_probe._AGY_ACTIVE_IDENTITY = id_a
                model_probe._AGY_REFRESH_INFLIGHT = False
                model_probe._AGY_REFRESH_INFLIGHT_TOKENS.clear()
                model_probe._AGY_CATALOG_CACHE = (id_a, time.monotonic() - 1.0, cat_a)

                a_paused = threading.Event()
                a_resume = threading.Event()
                orig_schedule = model_probe._schedule_agy_refresh
                schedule_results: list[bool] = []

                def intercept_schedule(home, pin, identity, *, expected_gen=None):
                    if identity == id_a:
                        a_paused.set()
                        a_resume.wait(timeout=2.0)
                    res = orig_schedule(home, pin, identity, expected_gen=expected_gen)
                    if identity == id_a:
                        schedule_results.append(res)
                    return res

                def fake_query(cli_path):
                    return cat_b if str(home_b) in str(cli_path) else cat_a

                with patch.object(model_probe, "_schedule_agy_refresh", side_effect=intercept_schedule), \
                     patch.object(model_probe, "_query_agy_catalog", side_effect=fake_query):
                    t_a = threading.Thread(target=model_probe._probe_antigravity, args=(home_a, None))
                    t_a.start()
                    self.assertTrue(a_paused.wait(timeout=2.0))
                    # B switches active identity and writes gen 2 cache while A is paused.
                    res_b = model_probe._probe_antigravity(home_b, None)
                    self.assertEqual(res_b["defaultModel"], "model-b")
                    a_resume.set()
                    t_a.join(timeout=2.0)

                self.assertEqual(schedule_results, [False])
                self.assertEqual(model_probe._AGY_ACTIVE_IDENTITY, id_b)
                self.assertEqual(model_probe._AGY_CATALOG_CACHE[0], id_b)
                self.assertEqual(model_probe.cached_antigravity_default_model(), "model-b")

                # Post-schedule interleave: A's thread finishes after B started its own refresh;
                # A MUST NOT clear B's inflight token or overwrite B's cache.
                b_token = (id_b, model_probe._AGY_CACHE_GEN)
                with model_probe._AGY_CATALOG_LOCK:
                    model_probe._AGY_REFRESH_INFLIGHT_TOKENS.add(b_token)
                    model_probe._AGY_REFRESH_INFLIGHT = True
                old_started = threading.Event()
                old_release = threading.Event()
                # Simulate old gen=1 thread completing while gen=2 token is active.
                model_probe._AGY_REFRESH_INFLIGHT_TOKENS.add((id_a, 1))
                with patch.object(model_probe, "_query_agy_catalog", side_effect=lambda _c: (old_started.set(), old_release.wait(2.0), cat_a)[2]):
                    def old_run():
                        try:
                            model_probe._refresh_agy_catalog_once(home_a, None, id_a, expected_gen=1)
                        finally:
                            with model_probe._AGY_CATALOG_LOCK:
                                model_probe._AGY_REFRESH_INFLIGHT_TOKENS.discard((id_a, 1))
                                model_probe._AGY_REFRESH_INFLIGHT = bool(model_probe._AGY_REFRESH_INFLIGHT_TOKENS)
                    t_old = threading.Thread(target=old_run)
                    t_old.start()
                    self.assertTrue(old_started.wait(timeout=2.0))
                    old_release.set()
                    t_old.join(timeout=2.0)
                self.assertIn(b_token, model_probe._AGY_REFRESH_INFLIGHT_TOKENS)
                self.assertTrue(model_probe._AGY_REFRESH_INFLIGHT)
                self.assertEqual(model_probe._AGY_CATALOG_CACHE[0], id_b)
                self.assertEqual(model_probe.cached_antigravity_default_model(), "model-b")
        finally:
            model_probe._AGY_CATALOG_CACHE = orig_cache
            model_probe._AGY_REFRESH_INFLIGHT = orig_inflight
            model_probe._AGY_REFRESH_INFLIGHT_TOKENS.clear()
            model_probe._AGY_REFRESH_INFLIGHT_TOKENS.update(orig_tokens)
            model_probe._AGY_CACHE_GEN = orig_gen
            model_probe._AGY_ACTIVE_IDENTITY = orig_active

    def test_p2_1_cross_run_readonly_focus_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.db")
            proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-p21")
            pid = proj.get("projectId") or "proj-p21"

            # consult then research on same path -> BOTH succeed!
            r1 = store.create_run(
                project_id=pid, title="c", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "c", "summary": "s", "paths": ["src/core.py"], "eligibleRoles": ["opencode"]}],
            )
            r2 = store.create_run(
                project_id=pid, title="r", scope="", lead_role="codex", base_commit="",
                artifact_type="research", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "r", "summary": "s", "paths": ["src/core.py"], "eligibleRoles": ["opencode"]}],
            )
            self.assertNotEqual(r1["taskRef"], r2["taskRef"])

            # code on same path while readonly runs active -> succeeds!
            r3 = store.create_run(
                project_id=pid, title="w1", scope="", lead_role="codex", base_commit="",
                artifact_type="code", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "w", "summary": "s", "paths": ["src/core.py"], "eligibleRoles": ["opencode"]}],
            )
            self.assertTrue(r3["taskRef"])

            # Another consult on same path while code run active -> succeeds!
            r4 = store.create_run(
                project_id=pid, title="c2", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "c2", "summary": "s", "paths": ["src/core.py"], "eligibleRoles": ["opencode"]}],
            )
            self.assertTrue(r4["taskRef"])

            # Second code run on same path -> MUST raise active_write_paths_conflict!
            with self.assertRaises(StoreError) as ctx:
                store.create_run(
                    project_id=pid, title="w2", scope="", lead_role="codex", base_commit="",
                    artifact_type="code", approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "w2", "summary": "s", "paths": ["src/core.py"], "eligibleRoles": ["opencode"]}],
                )
            self.assertEqual(ctx.exception.code, "active_write_paths_conflict")

            # Bakeoff run on same path -> MUST also raise active_write_paths_conflict!
            with self.assertRaises(StoreError) as ctx_b:
                store.create_run(
                    project_id=pid, title="bake", scope="", lead_role="codex", base_commit="",
                    artifact_type="consult", approval_mode="auto",
                    spec={"taskKind": "bakeoff"},
                    cards=[
                        {"cardId": "b1", "title": "b1", "summary": "s", "paths": ["src/core.py"], "eligibleRoles": ["opencode"]},
                        {"cardId": "b2", "title": "b2", "summary": "s", "paths": ["src/other.py"], "eligibleRoles": ["dsh"]},
                    ],
                )
            self.assertEqual(ctx_b.exception.code, "active_write_paths_conflict")

    def test_p2_2_agy_zero_cache_missing_total_or_null_output(self) -> None:
        ev_missing_tot = {
            "event": "result",
            "result": {"usage": {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20}},
        }
        r_miss = extract_usage_from_jsonl_events([ev_missing_tot], role="antigravity")[0]
        self.assertEqual(r_miss.precision, "unknown")
        self.assertEqual(r_miss.unknown_reason, "ambiguous_cache_accounting")

        ev_null_out = {
            "event": "result",
            "result": {"usage": {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": None, "total_tokens": 999}},
        }
        r_null = extract_usage_from_jsonl_events([ev_null_out], role="antigravity")[0]
        self.assertEqual(r_null.precision, "unknown")
        self.assertEqual(r_null.unknown_reason, "invalid_cached_token_field")

        ev_exact = {
            "event": "result",
            "result": {"usage": {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20, "total_tokens": 120}},
        }
        r_ok = extract_usage_from_jsonl_events([ev_exact], role="antigravity")[0]
        self.assertEqual(r_ok.precision, "exact")
        self.assertEqual(r_ok.input_tokens, 100)
        self.assertEqual(r_ok.cache_read_tokens, 0)

    def test_p2_3_slow_git_sampler_does_not_block_dispatch_submit_or_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            wt.mkdir()
            store = MagicMock()
            store.is_dispatch_cancelled.return_value = False
            store.is_dispatch_drain_held.return_value = False
            store.fail_unclaimable_tasks.return_value = []
            store.claim_ready_dispatches.return_value = []
            runtime = MagicMock()
            runtime.check_scoped_changes.return_value = SimpleNamespace(ok=True)
            runtime.commit_scoped_changes.return_value = SimpleNamespace(
                ok=True, changed_paths=["src/a.py"], commit_sha="abc123", diff_stats={"files": 1, "added": 1, "deleted": 0},
            )
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, clis={})
            mgr = McpLeaseManager(store, runtime, sched, MagicMock(), root)
            lease = McpLease(
                dispatch_id="dsp-slow", role="kimiwork", card_id="c1", task_ref="TASK-S",
                run_id="run-s", attempt=1,
                job={"projectId": "proj-1", "taskRef": "TASK-S", "paths": ["src/a.py"], "verifyCommands": []},
                handle=SimpleNamespace(worktree_dir=wt),
                worktree_path=str(wt),
                artifact_type="code",
                created_at=time.time(),
                lease_expires_at=time.time() + 600,
            )
            with mgr._lock:
                mgr._leases[lease.dispatch_id] = lease

            git_entered = threading.Event()
            git_release = threading.Event()
            progress_calls: list[dict] = []

            def slow_git(*_a, **_kw):
                git_entered.set()
                git_release.wait(timeout=5.0)
                return SimpleNamespace(returncode=0, stdout=" M src/a.py\x00")

            with patch("teamupd.mcp_bridge.subprocess.run", side_effect=slow_git), \
                 patch.object(mgr, "_write_live_progress", side_effect=lambda *a, **kw: progress_calls.append(kw)), \
                 patch.object(sched, "_retry_unsettled_dispatches", wraps=sched._retry_unsettled_dispatches) as spy_retry, \
                 patch.object(sched, "_finish_dispatch", return_value={"status": "accepted", "cards": [{"cardId": "c1", "runs": [{"dispatchId": "dsp-slow", "status": "passed", "commitSha": "abc123"}]}]}):
                t0 = time.monotonic()
                sched._dispatch_available()
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertTrue(spy_retry.called)
                self.assertTrue(git_entered.wait(timeout=2.0))

                # Submit completes immediately while git status is still blocked!
                t1 = time.monotonic()
                sub = mgr.submit("dsp-slow", role="kimiwork", summary="done", passed=True)
                self.assertLess(time.monotonic() - t1, 1.0)
                self.assertTrue(sub.get("accepted"))

                # Sweep also completes immediately with an expired lease while git is blocked.
                exp_lease = McpLease(
                    dispatch_id="dsp-exp", role="kimiwork", card_id="c2", task_ref="TASK-E",
                    run_id="run-e", attempt=1,
                    job={"projectId": "proj-1", "taskRef": "TASK-E", "paths": ["src/b.py"]},
                    handle=SimpleNamespace(worktree_dir=wt),
                    worktree_path=str(wt),
                    artifact_type="code",
                    created_at=time.time() - 900,
                    lease_expires_at=time.time() - 10,
                )
                with mgr._lock:
                    mgr._leases[exp_lease.dispatch_id] = exp_lease
                t2 = time.monotonic()
                reclaimed = mgr.sweep_expired_leases()
                self.assertLess(time.monotonic() - t2, 1.0)
                self.assertEqual(reclaimed, 1)

                git_release.set()
                deadline = time.monotonic() + 2.0
                while mgr._fs_sampler_running and time.monotonic() < deadline:
                    time.sleep(0.01)
                # Stale git result MUST NOT push live progress for the already-submitted lease.
                self.assertEqual(progress_calls, [])

    def test_p2_4_extended_sec_and_summary_consistency(self) -> None:
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            # Case 1: soft limit 180s, grace entered, exits successfully at 193s -> extended_sec == 13.0.
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult("exited", 0, b"", b"", elapsed_sec=193.0, grace_entered=True),
            ):
                ok_out = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=180, read_only=True)
            self.assertEqual(ok_out.elapsed_sec, 193.0)
            self.assertEqual(ok_out.extended_sec, 13.0)

            # Case 2: soft limit 180s, grace NOT entered, timed_out at 193s -> extended_sec is None & NO "经活跃顺延".
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult("timeout", 1, b"", b"", elapsed_sec=193.0, grace_entered=False),
            ):
                to_out = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=180, read_only=True)
            self.assertIsNone(to_out.extended_sec)
            self.assertNotIn("经活跃顺延", to_out.summary)

            # Case 3a: failure exit (exit_code=1) after grace entered also records extended_sec == 13.0.
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult("exited", 1, b"", b"boom\n", elapsed_sec=193.0, grace_entered=True),
            ):
                fail_out = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=180, read_only=True)
            self.assertFalse(fail_out.completed)
            self.assertEqual(fail_out.elapsed_sec, 193.0)
            self.assertEqual(fail_out.extended_sec, 13.0)

            # Case 3b: post-return cleanup/parse delay does NOT inflate elapsed_sec or extended_sec.
            ticks = iter([100.0, 293.0, 350.0, 400.0])

            def fake_run_4arg(_argv, _ws, **kwargs):
                kwargs["on_progress"]({"timeoutGraceActive": True, "graceRemainingSec": 10.0, "outputBytes": 5, "fsChanges": 0})
                return HeadlessProcessResult("exited", 0, b"", b"")

            with patch("teamupd.workers.run_headless_process", side_effect=fake_run_4arg), \
                 patch("teamupd.workers.time.monotonic", side_effect=lambda: next(ticks, 400.0)):
                delay_out = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=180, read_only=True)
            self.assertEqual(delay_out.elapsed_sec, 193.0)
            self.assertEqual(delay_out.extended_sec, 13.0)

    def test_p2_5_nested_think_no_leak_and_linear_time(self) -> None:
        nested = "<think>one\n<think>inner</think>\nouter private</think>\nError: test"
        self.assertEqual(strip_think_tags(nested), "Error: test")

        nested_unclosed = "<think>outer\n<think>inner</think>\nunclosed private"
        self.assertEqual(strip_think_tags(nested_unclosed), "")

        self.assertEqual(strip_think_tags("Invalid XML tag <think> in template line 42"), "Invalid XML tag <think> in template line 42")
        self.assertEqual(strip_think_tags("Parse error: unexpected closing tag </think> at col 12"), "Parse error: unexpected closing tag </think> at col 12")

        t0 = time.perf_counter()
        res = strip_think_tags("z<think>" * 4000)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(res, "z<think>" * 4000)
        self.assertLess(elapsed_ms, 50.0, f"strip_think_tags took {elapsed_ms:.1f}ms (expected linear time)")

    def test_p2_6_unified_diff_headers_filtered_from_error_detail(self) -> None:
        self.assertTrue(is_diff_or_code_noise_line("--- a/a.py"))
        self.assertTrue(is_diff_or_code_noise_line("+++ b/src/pkg/file name.py"))
        self.assertFalse(is_diff_or_code_noise_line("--- FATAL: database unavailable"))
        self.assertFalse(is_diff_or_code_noise_line("--- a/ is not a valid prefix"))

        empty_info = {"found": False, "message": "", "fallback_name": "", "semantic_text": "", "retry_after_ms": None}
        diff_stderr = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\nTypeError: missing x"
        _rc, detail = _cli_failure([], [], [], [diff_stderr], "headless_cli_exit_1", "", empty_info, stderr_tail=diff_stderr)
        self.assertEqual(detail, "TypeError: missing x")

        struct_info = {
            "found": True,
            "status_code": None,
            "message": diff_stderr,
            "fallback_name": "",
            "semantic_text": diff_stderr,
            "retry_after_ms": None,
            "from_retry_fallback": False,
        }
        _rc2, detail2 = _cli_failure([], [], [], [], "headless_cli_exit_1", "", struct_info)
        self.assertEqual(detail2, "TypeError: missing x")

    def test_r2_p1_1_truncated_multi_json_fence_and_pure_diff_rejected(self) -> None:
        import json as _json
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        j = _json.dumps({"type": "tool_use", "data": "x" * 350}, indent=2)
        cases = [
            ("consult", "timed_out", "huge_json_9000", _json.dumps({"data": "x" * 9000})),
            ("consult", "timed_out", "two_pretty_json", j + "\n" + j),
            ("consult", "timed_out", "truncated_json", j[:-3]),
            ("consult", "timed_out", "unclosed_json_fence", ("`" * 3) + "json\n" + j[:-3]),
            ("consult", "timed_out", "pure_diff_long_add", "--- a/a\n+++ b/a\n@@ -1,1 +1,1 @@\n-line\n+" + ("x" * 320)),
            ("research", "stalled", "research_stalled_truncated_json", j[:-3]),
        ]
        for atype, proc_status, label, payload in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                stdout = (_json.dumps({"type": "text", "part": {"text": payload}}, ensure_ascii=False) + "\n").encode("utf-8")
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult(proc_status, 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
                self.assertEqual(outcome.partial_summary, "", f"{label} should leave empty partial_summary")
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r2p11")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r2p11",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type=atype, approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, reason_code, summary, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(raw["status"], "failed", f"{label} must not salvage as passed")
                self.assertFalse((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))

        # Positive control: prose quoting HTTP 401/429 + inline JSON & diff examples STILL salvages cleanly.
        mixed_ok = (
            "结论：排查了网关鉴权与限流日志，历史样本出现 HTTP 401 Unauthorized 与 HTTP 429 rate limit "
            "并不代表本轮运行失败，核心问题是退避策略与超时阈值配置不匹配。\n\n"
            "```json\n"
            + _json.dumps({"sample": "x" * 120}, indent=2)
            + "\n```\n\n"
            "--- a/config.py\n+++ b/config.py\n@@ -1,1 +1,1 @@\n-RETRY = 1\n+RETRY = 3\n\n"
            + ("建议同步调整告警抑制窗口、重试上限与诊断面板聚合口径，确保后续线上信号保真。" * 6)
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            stdout = (_json.dumps({"type": "text", "part": {"text": mixed_ok}}, ensure_ascii=False) + "\n").encode("utf-8")
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult("timed_out", 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
            ):
                outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
            self.assertNotIn('"sample"', outcome.partial_summary)
            self.assertNotIn("+RETRY = 3", outcome.partial_summary)
            self.assertIn("HTTP 401 Unauthorized", outcome.partial_summary)
            store = TeamUpStore(root / "teamup.db")
            proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r2ok")
            store.create_run(
                project_id=proj.get("projectId") or "proj-r2ok",
                title="t", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
            )
            job = store.claim_next_dispatch(available_roles={"opencode"})
            sched = DispatchScheduler(
                store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                worker_runner=lambda *_a, **_kw: outcome,
            )
            sched._execute_job(job, threading.Event(), cli_snap=cli)
            conn = store._connect()
            try:
                raw = conn.execute("SELECT status, summary, stats_json FROM dispatches WHERE dispatch_id = ?", (job["dispatchId"],)).fetchone()
            finally:
                conn.close()
            self.assertEqual(raw["status"], "passed")
            self.assertTrue((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))
            self.assertIn("HTTP 401 Unauthorized", raw["summary"])

    def test_r2_p1_2_unclosed_outer_think_never_leaks_into_delivery(self) -> None:
        import json as _json
        from teamupd.workers import clean_worker_summary, run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        unclosed_payload = "<think>one\n<think>inner</think>\n" + ("private analysis " * 30)
        self.assertEqual(clean_worker_summary(unclosed_payload, max_chars=8000), "")
        self.assertEqual(clean_worker_summary(unclosed_payload), "")

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        for atype, proc_status in (("consult", "timed_out"), ("research", "stalled")):
            with self.subTest(artifact_type=atype, status=proc_status), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                stdout = (_json.dumps({"type": "text", "part": {"text": unclosed_payload}}) + "\n").encode("utf-8")
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult(proc_status, 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
                self.assertEqual(outcome.partial_summary, "")
                self.assertNotIn("private analysis", outcome.summary)
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r2p12")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r2p12",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type=atype, approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                conn = store._connect()
                try:
                    raw = conn.execute("SELECT status, summary, stats_json FROM dispatches WHERE dispatch_id = ?", (job["dispatchId"],)).fetchone()
                finally:
                    conn.close()
                self.assertEqual(raw["status"], "failed")
                self.assertFalse((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))
                self.assertNotIn("private analysis", raw["summary"] or "")

        # Positive controls: closed nested think followed by real prose salvages; literal mid-sentence tag preserved.
        closed_nested = "<think>outer\n<think>inner</think>\nouter</think>\n" + ("结论：已完成根因分析并提出最小修复方案，包含验证证据与边界检查。" * 8)
        cleaned = clean_worker_summary(closed_nested, max_chars=8000)
        self.assertTrue(cleaned.startswith("结论："))
        self.assertNotIn("inner", cleaned)
        self.assertIn("<think>", clean_worker_summary("Template error: literal tag <think> found at line 12"))
        self.assertIn("</think>", clean_worker_summary("Parse error: unexpected closing tag </think> at col 8"))

    def test_r3_p1_1_single_vs_multiframe_equivalence_and_prefixed_nested_think(self) -> None:
        import json as _json
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")

        def _exec(parts: list[str], *, atype: str, proc_status: str) -> tuple[object, dict]:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                stdout = "".join(
                    _json.dumps({"type": "text", "part": {"text": p}}, ensure_ascii=False) + "\n"
                    for p in parts
                ).encode("utf-8")
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult(proc_status, 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r3p11")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r3p11",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type=atype, approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, summary, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                return outcome, {
                    "status": raw["status"],
                    "summary": raw["summary"] or "",
                    "salvaged": bool((_json.loads(raw["stats_json"] or "{}")).get("salvaged")),
                }

        blocked_part_lists = [
            ("closed_think", ["<think>", "private analysis " * 30, "more", "</think>Done."]),
            ("unclosed_think", ["<think>", "private analysis " * 30, "more", "..."]),
            ("pretty_json", ["{", '"type":"tool_use",', '"data":"' + ("x" * 300) + '"', "}"]),
        ]
        for atype, proc_status in (("consult", "timed_out"), ("research", "stalled")):
            for label, parts in blocked_part_lists:
                with self.subTest(artifact_type=atype, status=proc_status, case=label):
                    out_1, row_1 = _exec(["\n".join(parts)], atype=atype, proc_status=proc_status)
                    out_4, row_4 = _exec(parts, atype=atype, proc_status=proc_status)
                    self.assertEqual(row_1["status"], "failed")
                    self.assertEqual(row_4["status"], "failed")
                    self.assertFalse(row_1["salvaged"])
                    self.assertFalse(row_4["salvaged"])
                    self.assertNotIn("private analysis", out_1.summary)
                    self.assertNotIn("private analysis", out_4.summary)
                    self.assertNotIn("private analysis", row_4["summary"])
                    self.assertEqual(out_1.partial_summary, out_4.partial_summary)

            # Single-frame prefixed nested unclosed think (`Summary: <think>one\n<think>inner</think>\n...`).
            prefixed_nested = "Summary: <think>one\n<think>inner</think>\n" + ("private analysis " * 30)
            with self.subTest(artifact_type=atype, status=proc_status, case="prefixed_nested_unclosed"):
                out_p, row_p = _exec([prefixed_nested], atype=atype, proc_status=proc_status)
                self.assertEqual(row_p["status"], "failed")
                self.assertFalse(row_p["salvaged"])
                self.assertNotIn("private analysis", out_p.summary)
                self.assertNotIn("private analysis", out_p.partial_summary)
                self.assertNotIn("private analysis", row_p["summary"])

        # Positive equivalence control: closed think + 559-char real prose passes identically for 1-frame and 4-frame.
        prose_559 = ("结论：已完成核心机制核查，定位了异常边界与最小修补方案，所有验证证据均已记录。" * 18)[:559]
        ok_parts = ["<think>", "hidden", "</think>", prose_559]
        out_ok1, row_ok1 = _exec(["\n".join(ok_parts)], atype="consult", proc_status="timed_out")
        out_ok4, row_ok4 = _exec(ok_parts, atype="consult", proc_status="timed_out")
        self.assertEqual(row_ok1["status"], "passed")
        self.assertEqual(row_ok4["status"], "passed")
        self.assertTrue(row_ok1["salvaged"])
        self.assertTrue(row_ok4["salvaged"])
        self.assertEqual(out_ok1.partial_summary, out_ok4.partial_summary)
        self.assertNotIn("hidden", row_ok4["summary"])

        # Literal isolated mid-sentence tags remain intact.
        self.assertIn("<think>", strip_think_tags("Invalid XML tag <think> in template line 42"))
        self.assertIn("</think>", strip_think_tags("Parse error: unexpected closing tag </think> at col 12"))

    def test_r3_p1_2_adjacent_json_trailing_ok_langless_fences_and_unclosed_key(self) -> None:
        import json as _json
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        j = _json.dumps({"type": "tool_use", "data": "x" * 350})
        f = "`" * 3
        diff = "--- a/a\n+++ b/a\n@@ -1,1 +1,1 @@\n-line\n+" + ("x" * 320)

        cases = [
            ("adjacent_json_no_space", j + j),
            ("adjacent_json_with_space", j + " " + j),
            ("json_trailing_short_ok", '{"data":"' + ("x" * 300) + '"} OK'),
            ("langless_fence_double_json", f + "\n" + j + "\n" + j + "\n" + f),
            ("langless_fence_pure_diff", f + "\n" + diff + "\n" + f),
            ("unclosed_first_key", '{"' + ("x" * 320)),
        ]
        for label, payload in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                stdout = (_json.dumps({"type": "text", "part": {"text": payload}}, ensure_ascii=False) + "\n").encode("utf-8")
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult("timed_out", 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r3p12")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r3p12",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type="consult", approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=cli)
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(raw["status"], "failed", f"{label} must not salvage (partial={outcome.partial_summary[:80]!r})")
                self.assertFalse((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))

        # Positive controls: numbered `[1]` list item + langless JSON fence embedded in HTTP 401/429 analysis prose.
        pos_prose = (
            "[1] 核心发现：网关历史日志中的 HTTP 401 Unauthorized 与 HTTP 429 rate limit 仅是对照样本，本轮排查无真实接口故障。\n\n"
            + f + "\n" + j + "\n" + f + "\n\n"
            + ("[2] 建议方案：调整退避上限、核对熔断窗口与观测口径，确保信号保真与故障归因准确。" * 5)
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            stdout = (_json.dumps({"type": "text", "part": {"text": pos_prose}}, ensure_ascii=False) + "\n").encode("utf-8")
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult("timed_out", 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
            ):
                outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True)
            self.assertIn("[1] 核心发现：", outcome.partial_summary)
            self.assertIn("HTTP 401 Unauthorized", outcome.partial_summary)
            self.assertNotIn('"tool_use"', outcome.partial_summary)
            store = TeamUpStore(root / "teamup.db")
            proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r3ok")
            store.create_run(
                project_id=proj.get("projectId") or "proj-r3ok",
                title="t", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="auto",
                cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
            )
            job = store.claim_next_dispatch(available_roles={"opencode"})
            sched = DispatchScheduler(
                store=store, runtime=MagicMock(), data_root=root, clis={"opencode": cli},
                worker_runner=lambda *_a, **_kw: outcome,
            )
            sched._execute_job(job, threading.Event(), cli_snap=cli)
            conn = store._connect()
            try:
                raw = conn.execute("SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?", (job["dispatchId"],)).fetchone()
            finally:
                conn.close()
            self.assertEqual(raw["status"], "passed")
            self.assertTrue((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))

    def test_r4_p1_1_p1_2_and_p2_1_regressions(self) -> None:
        import json as _json
        from teamupd import worker_stream as _ws_mod
        from teamupd.adapters.gemini_cli import GeminiCliAdapter
        from teamupd.workers import clean_worker_summary, run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        oc_cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        gm_cli = HostCliInfo(role="gemini", configured=True, exe="gemini.exe", status="ready")
        gm_adapter = GeminiCliAdapter()

        def _run_case(payload: str, *, adapter_kind: str, atype: str, proc_status: str):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                if adapter_kind == "gemini":
                    stdout = (
                        _json.dumps({"type": "message", "role": "assistant", "content": payload}, ensure_ascii=False)
                        + "\n"
                    ).encode("utf-8")
                    cli = gm_cli
                    extra_kw = {"adapter": gm_adapter}
                else:
                    stdout = (
                        _json.dumps({"type": "text", "part": {"text": payload}}, ensure_ascii=False)
                        + "\n"
                    ).encode("utf-8")
                    cli = oc_cli
                    extra_kw = {}
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult(proc_status, 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True, **extra_kw)
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r4")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r4",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type=atype, approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": oc_cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=oc_cli)
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, summary, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                return outcome, {
                    "status": raw["status"],
                    "summary": raw["summary"] or "",
                    "salvaged": bool((_json.loads(raw["stats_json"] or "{}")).get("salvaged")),
                }

        # P1-1: prefixed outer unclosed think (with unclosed inner AND single-layer multiline unclosed).
        p1_nested_unclosed = "Summary: <think>one\n" + ("private analysis " * 30) + "\n<think>inner"
        p1_single_multiline = "Summary: <think>one\n" + ("private analysis " * 30)
        for label, payload in (("nested_both_unclosed", p1_nested_unclosed), ("single_multiline_unclosed", p1_single_multiline)):
            for adapter_kind, atype, pstat in (("opencode", "consult", "timed_out"), ("gemini", "research", "stalled")):
                with self.subTest(case=label, adapter=adapter_kind):
                    out, row = _run_case(payload, adapter_kind=adapter_kind, atype=atype, proc_status=pstat)
                    self.assertEqual(row["status"], "failed")
                    self.assertFalse(row["salvaged"])
                    self.assertNotIn("private analysis", out.summary)
                    self.assertNotIn("private analysis", out.partial_summary)
                    self.assertNotIn("private analysis", row["summary"])

        # Single-line literal tags and closed-nested + real prose positive controls.
        self.assertIn("<think>", clean_worker_summary("Invalid XML tag <think> in template line 42"))
        self.assertIn("</think>", clean_worker_summary("Parse error: unexpected closing tag </think> at col 12"))
        self.assertEqual(strip_think_tags("z<think>" * 4000, multiline_unclosed=True), "z<think>" * 4000)

        # P1-2: fenced JSON + short OK / text-fenced pure JSON must NEVER salvage or inflate prose length.
        j = _json.dumps({"type": "tool_use", "data": "x" * 350})
        f = "`" * 3
        p2_cases = [
            ("bare_json_ok", j + " OK"),
            ("fence_json_same_line_ok", f + "\n" + j + " OK\n" + f),
            ("fence_json_next_line_ok", f + "\n" + j + "\nOK\n" + f),
            ("text_fence_pure_json", f + "text\n" + j + "\n" + f),
        ]
        for label, payload in p2_cases:
            for adapter_kind, atype, pstat in (("opencode", "consult", "timed_out"), ("gemini", "research", "stalled")):
                with self.subTest(case=label, adapter=adapter_kind):
                    out, row = _run_case(payload, adapter_kind=adapter_kind, atype=atype, proc_status=pstat)
                    self.assertEqual(row["status"], "failed", f"{label} ({adapter_kind}) leaked {len(out.partial_summary)} chars")
                    self.assertFalse(row["salvaged"])
                    self.assertLess(len(out.partial_summary), 200)

        # Positive control: sufficient prose citing HTTP 401/429 with an inline text fence containing JSON salvages prose only.
        pos = (
            "[1] 核心发现：网关历史日志中的 HTTP 401 Unauthorized 与 HTTP 429 rate limit 为样本说明，本轮无真实故障。\n"
            + f + "text\n" + j + "\n" + f + "\n"
            + ("[2] 建议同步优化熔断窗口、退避上限与诊断聚合口径，确保控制面信号保真。" * 5)
        )
        out_pos, row_pos = _run_case(pos, adapter_kind="opencode", atype="consult", proc_status="timed_out")
        self.assertEqual(row_pos["status"], "passed")
        self.assertTrue(row_pos["salvaged"])
        self.assertNotIn('"tool_use"', out_pos.partial_summary)
        self.assertIn("[1] 核心发现：", out_pos.partial_summary)

        # P2-1: adjacent empty JSON objects scan linearly AND completely (4000 calls, 8000 chars).
        orig_scan = _ws_mod._advance_json_scan
        scanned_chars = {"total": 0, "calls": 0}

        def _counting_scan(text, depth, in_str, esc, *, start=0, stop_on_close=True):
            scanned_chars["calls"] += 1
            res = orig_scan(text, depth, in_str, esc, start=start, stop_on_close=stop_on_close)
            close_idx = res[3]
            scanned_chars["total"] += (close_idx - start + 1) if close_idx != -1 else max(0, len(text) - start)
            return res

        payload_8k = "{}" * 4000
        with patch.object(_ws_mod, "_advance_json_scan", side_effect=_counting_scan):
            prose_8k = _ws_mod.extract_consult_prose(payload_8k)
        self.assertEqual(prose_8k, "")
        self.assertEqual(scanned_chars["calls"], 4000, f"expected 4000 scans, got {scanned_chars['calls']}")
        self.assertEqual(scanned_chars["total"], len(payload_8k), f"expected exact linear scan 8000, got {scanned_chars['total']}")

    def test_r5_p1_1_and_p1_2_adjacent_and_multiline_closing_remainder(self) -> None:
        import json as _json
        from teamupd import worker_stream as _ws_mod
        from teamupd.adapters.gemini_cli import GeminiCliAdapter
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        oc_cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        gm_cli = HostCliInfo(role="gemini", configured=True, exe="gemini.exe", status="ready")
        gm_adapter = GeminiCliAdapter()

        obj = {"type": "tool_use", "data": "x" * 350}
        j = _json.dumps(obj)
        p = _json.dumps(obj, indent=2)
        p_escaped = _json.dumps({"msg": 'a } " { b', "data": "x" * 350}, indent=2)
        body = "Results of the partial assessment for the next release. " * 10  # 560 chars (stripped 559)

        # Single-pass extractor assertions (never rely on scheduler re-filtering).
        for label, sample in (
            ("j_plus_j", j + j),
            ("j_times_3", j * 3),
            ("j_times_3_spaced", " ".join([j] * 3)),
            ("bullet_plus_j", "[1] " + j),
            ("p_plus_p", p + p),
            ("p_plus_j_plus_p", p + j + p),
            ("p_escaped_plus_p", p_escaped + p_escaped),
        ):
            self.assertEqual(_ws_mod.extract_consult_prose(sample), "", f"{label} should extract empty prose")

        self.assertEqual(_ws_mod.extract_consult_prose(p + " " + body), body.strip())
        self.assertEqual(_ws_mod.extract_consult_prose(p_escaped + " " + body), body.strip())
        self.assertEqual(_ws_mod.extract_consult_prose("[1] " + body), "[1] " + body.strip())
        self.assertEqual(_ws_mod.extract_consult_prose(j + " OK"), "OK")

        # End-to-end across BOTH OpenCode (consult+timed_out) and Gemini (research+stalled).
        def _run_e2e(payload: str, adapter_kind: str, atype: str, proc_status: str):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws = root / "repo"
                ws.mkdir()
                if adapter_kind == "gemini":
                    stdout = (_json.dumps({"type": "message", "role": "assistant", "content": payload}) + "\n").encode("utf-8")
                    cli = gm_cli
                    extra = {"adapter": gm_adapter}
                else:
                    stdout = (_json.dumps({"type": "text", "part": {"text": payload}}) + "\n").encode("utf-8")
                    cli = oc_cli
                    extra = {}
                with patch(
                    "teamupd.workers.run_headless_process",
                    return_value=HeadlessProcessResult(proc_status, 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                ):
                    outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True, **extra)
                store = TeamUpStore(root / "teamup.db")
                proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r5")
                store.create_run(
                    project_id=proj.get("projectId") or "proj-r5",
                    title="t", scope="", lead_role="codex", base_commit="",
                    artifact_type=atype, approval_mode="auto",
                    cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                job = store.claim_next_dispatch(available_roles={"opencode"})
                sched = DispatchScheduler(
                    store=store, runtime=MagicMock(), data_root=root, clis={"opencode": oc_cli},
                    worker_runner=lambda *_a, **_kw: outcome,
                )
                sched._execute_job(job, threading.Event(), cli_snap=oc_cli)
                conn = store._connect()
                try:
                    raw = conn.execute(
                        "SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?",
                        (job["dispatchId"],),
                    ).fetchone()
                finally:
                    conn.close()
                return outcome, raw["status"], bool((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))

        for adapter_kind, atype, pstat in (("opencode", "consult", "timed_out"), ("gemini", "research", "stalled")):
            for label, payload in (
                ("j_plus_j", j + j),
                ("j_times_3", j * 3),
                ("j_times_3_spaced", " ".join([j] * 3)),
                ("bullet_plus_j", "[1] " + j),
                ("p_plus_p", p + p),
                ("p_plus_j_plus_p", p + j + p),
            ):
                with self.subTest(adapter=adapter_kind, case=label):
                    out, status, salvaged = _run_e2e(payload, adapter_kind, atype, pstat)
                    self.assertEqual(out.partial_summary, "")
                    self.assertEqual(status, "failed")
                    self.assertFalse(salvaged)
            with self.subTest(adapter=adapter_kind, case="p_plus_body"):
                out_ok, status_ok, salvaged_ok = _run_e2e(p + " " + body, adapter_kind, atype, pstat)
                self.assertEqual(out_ok.partial_summary, body.strip())
                self.assertEqual(status_ok, "passed")
                self.assertTrue(salvaged_ok)

    def test_r6_p1_1_truncated_literal_arrays_never_salvage(self) -> None:
        import json as _json
        from teamupd import worker_stream as _ws_mod
        from teamupd.adapters.gemini_cli import GeminiCliAdapter
        from teamupd.workers import run_worker_cli
        from trisession.headless_job import HeadlessProcessResult

        # Exhaustive prefix matrix matching Codex R6 (13,122 non-empty prefixes).
        checked = 0
        for first in (True, False, None, -1, 42, "note", [], {}):
            for indent in (None, 2):
                base = _json.dumps([first, "test" * 65], indent=indent)
                for sep in ("", " ", "\r\n"):
                    sample = "[" + sep + base[1:]
                    for end in range(1, len(sample) + 1):
                        prefix = sample[:end]
                        checked += 1
                        self.assertLess(
                            len(_ws_mod.extract_consult_prose(prefix)),
                            200,
                            f"truncated array leaked prose: {prefix[:60]!r} (len={end})",
                        )
        self.assertEqual(checked, 13122)

        # Preserve numbered prose control & word-boundary literal check.
        body = "Results of the partial assessment for the next release. " * 10
        self.assertEqual(_ws_mod.extract_consult_prose("[1] " + body), "[1] " + body.strip())
        self.assertEqual(_ws_mod.extract_consult_prose("[truthy] " + body), "[truthy] " + body.strip())

        # End-to-end across OpenCode (consult+timed_out) and Gemini (research+stalled).
        oc_cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        gm_cli = HostCliInfo(role="gemini", configured=True, exe="gemini.exe", status="ready")
        gm_adapter = GeminiCliAdapter()
        bad_arrays = [
            ("false_arr", _json.dumps([False, "test" * 65])[:-1]),
            ("true_arr", _json.dumps([True, "test" * 65])[:-3]),
            ("null_arr", _json.dumps([None, "test" * 65], indent=2)[:-3]),
        ]
        for adapter_kind, atype, pstat in (("opencode", "consult", "timed_out"), ("gemini", "research", "stalled")):
            for label, payload in bad_arrays:
                with self.subTest(adapter=adapter_kind, case=label), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    ws = root / "repo"
                    ws.mkdir()
                    if adapter_kind == "gemini":
                        stdout = (_json.dumps({"type": "message", "role": "assistant", "content": payload}) + "\n").encode("utf-8")
                        cli, extra = gm_cli, {"adapter": gm_adapter}
                    else:
                        stdout = (_json.dumps({"type": "text", "part": {"text": payload}}) + "\n").encode("utf-8")
                        cli, extra = oc_cli, {}
                    with patch(
                        "teamupd.workers.run_headless_process",
                        return_value=HeadlessProcessResult(pstat, 1, stdout, b"", elapsed_sec=120.0, grace_entered=False),
                    ):
                        outcome = run_worker_cli(cli, workspace=ws, prompt="review", timeout_seconds=120, read_only=True, **extra)
                    self.assertEqual(outcome.partial_summary, "")
                    store = TeamUpStore(root / "teamup.db")
                    proj = store.create_project(name="p", workspace_path=str(ws), project_id="proj-r6")
                    store.create_run(
                        project_id=proj.get("projectId") or "proj-r6",
                        title="t", scope="", lead_role="codex", base_commit="",
                        artifact_type=atype, approval_mode="auto",
                        cards=[{"cardId": "c1", "title": "review", "summary": "analyze", "paths": [], "eligibleRoles": ["opencode"]}],
                    )
                    job = store.claim_next_dispatch(available_roles={"opencode"})
                    sched = DispatchScheduler(
                        store=store, runtime=MagicMock(), data_root=root, clis={"opencode": oc_cli},
                        worker_runner=lambda *_a, **_kw: outcome,
                    )
                    sched._execute_job(job, threading.Event(), cli_snap=oc_cli)
                    conn = store._connect()
                    try:
                        raw = conn.execute(
                            "SELECT status, stats_json FROM dispatches WHERE dispatch_id = ?",
                            (job["dispatchId"],),
                        ).fetchone()
                    finally:
                        conn.close()
                    self.assertEqual(raw["status"], "failed")
                    self.assertFalse((_json.loads(raw["stats_json"] or "{}")).get("salvaged"))


if __name__ == "__main__":
    unittest.main()
