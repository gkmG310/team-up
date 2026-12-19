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


if __name__ == "__main__":
    unittest.main()
