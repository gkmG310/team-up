from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import workers
from teamupd.workers import HostCliInfo, run_worker_cli
from trisession.headless_job import HeadlessProcessResult


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class TestEarlyStopP01(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()

    def _cli(self, role: str) -> HostCliInfo:
        extra = {}
        if role == "dsh":
            extra["cli_js"] = "cli.js"
        elif role == "zcode":
            extra["cjs"] = "zcode.cjs"
        return HostCliInfo(role=role, configured=True, exe=f"{role}.exe", status="ready", extra=extra)

    def _run_fake(self, role: str, fake_process, cancel_check=None) -> workers.WorkerRunOutcome:
        with patch.object(workers.time, "monotonic", self.clock.monotonic), patch.object(
            workers, "run_headless_process", side_effect=fake_process
        ) as process_mock:
            outcome = run_worker_cli(
                self._cli(role),
                workspace=Path.cwd(),
                prompt="test",
                cancel_check=cancel_check,
            )
        process_mock.assert_called_once()
        return outcome

    def test_all_role_terminal_events_trigger_only_after_five_seconds(self) -> None:
        cases = [
            ("antigravity_success", "antigravity", [
                {"event": "result", "result": {"status": "SUCCESS", "conversation_id": "a1", "response": "ok"}},
            ], True),
            ("antigravity_failed", "antigravity", [
                {"event": "result", "result": {"status": "FAILED", "conversation_id": "a1"}},
            ], False),
            ("antigravity_error", "antigravity", [
                {"event": "result", "result": {"status": "ERROR", "conversation_id": "a1"}},
            ], False),
            ("dsh", "dsh", [
                {"type": "final", "reason": {"kind": "completed"}, "sessionId": "d1", "result": "ok"},
            ], True),
            ("codex", "codex", [
                {"type": "turn.completed", "thread_id": "c1", "model": "gpt"},
            ], True),
            ("opencode_message", "opencode", [
                {"type": "message.completed", "sessionID": "o1"},
            ], True),
            ("opencode_idle", "opencode", [
                {"type": "session.idle", "sessionID": "o1"},
            ], True),
            ("opencode_step", "opencode", [
                {"type": "step_finish", "sessionID": "o1", "part": {"reason": "stop"}},
            ], True),
            ("kimicode", "kimicode", [
                {"role": "assistant", "content": "ok", "model": "k2"},
                {"type": "session.resume_hint", "session_id": "k1"},
            ], True),
            ("zcode", "zcode", [
                {"type": "result", "sessionId": "z1", "response": "ok", "status": "completed"},
            ], True),
        ]
        for name, role, events, expected_completed in cases:
            with self.subTest(name=name):
                self.clock.now = 0.0
                raw = b"\n".join(json.dumps(event).encode("utf-8") for event in events) + b"\n"

                def fake_process(_argv, _workspace, **kwargs):
                    self.assertFalse(kwargs["cancelled"]())
                    kwargs["on_output"]("stdout", raw)
                    self.clock.now = 4.999
                    self.assertFalse(kwargs["cancelled"]())
                    self.clock.now = 5.0
                    self.assertTrue(kwargs["cancelled"]())
                    return HeadlessProcessResult("cancelled", 1, raw, b"")

                outcome = self._run_fake(role, fake_process)
                self.assertEqual(outcome.completed, expected_completed)
                self.assertNotEqual(outcome.reason_code, "task_cancelled")
                if expected_completed:
                    self.assertEqual(outcome.reason_code, "completed")
                    self.assertEqual(outcome.exit_code, 0)
                    self.assertTrue(outcome.parsed_completed)
                else:
                    self.assertEqual(outcome.reason_code, "headless_cli_failed")

    def test_opencode_tool_and_abnormal_step_finishes_do_not_trigger(self) -> None:
        for reason in ("tool-calls", "tool_calls", "length", "error", "cancelled"):
            for location in ("part", "top_level"):
                with self.subTest(reason=reason, location=location):
                    self.clock.now = 0.0
                    event = {"type": "step_finish", "sessionID": "o1"}
                    if location == "part":
                        event["part"] = {"reason": reason}
                    else:
                        event["reason"] = reason
                    raw = json.dumps(event).encode("utf-8") + b"\n"

                    def fake_process(_argv, _workspace, **kwargs):
                        kwargs["on_output"]("stdout", raw)
                        self.clock.now = 100.0
                        self.assertFalse(kwargs["cancelled"]())
                        return HeadlessProcessResult("exited", 0, raw, b"")

                    outcome = self._run_fake("opencode", fake_process)
                    self.assertFalse(outcome.completed)
                    self.assertEqual(outcome.reason_code, "headless_cli_failed")

    def test_role_specific_near_misses_do_not_trigger(self) -> None:
        cases = [
            ("antigravity", {"type": "result", "result": {"status": "SUCCESS"}}),
            ("antigravity", {"event": "result", "result": {"status": "success"}}),
            ("dsh", {"type": "final", "reason": {"kind": "completed"}}),
            ("codex", {"type": "turn.failed"}),
            ("opencode", {"type": "step_start"}),
            ("kimicode", {"type": "result"}),
            ("zcode", {"type": "turn.completed"}),
        ]
        for role, event in cases:
            with self.subTest(role=role, event=event):
                self.assertFalse(workers._is_terminal_worker_event(role, event))

    def test_split_jsonl_is_parsed_but_stderr_and_partial_lines_are_ignored(self) -> None:
        event = {"type": "turn.completed", "thread_id": "c1"}
        encoded = json.dumps(event).encode("utf-8") + b"\n"
        split = len(encoded) // 2

        def fake_process(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stderr", encoded)
            on_output("stdout", encoded[:split])
            self.clock.now = 10.0
            self.assertFalse(kwargs["cancelled"]())
            on_output("stdout", encoded[split:])
            self.clock.now = 14.999
            self.assertFalse(kwargs["cancelled"]())
            self.clock.now = 15.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, encoded, b"")

        outcome = self._run_fake("codex", fake_process)
        self.assertTrue(outcome.completed)
        self.assertEqual(outcome.reason_code, "completed")

    def test_external_cancel_is_not_reclassified_as_early_stop(self) -> None:
        def fake_process(_argv, _workspace, **kwargs):
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, b"", b"")

        outcome = self._run_fake("codex", fake_process, cancel_check=lambda: True)
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.reason_code, "task_cancelled")
        self.assertEqual(outcome.exit_code, 1)

    def test_external_cancel_takes_precedence_after_terminal_grace(self) -> None:
        raw = b'{"type":"turn.completed","thread_id":"c1"}\n'
        external = {"cancelled": False}

        def fake_process(_argv, _workspace, **kwargs):
            self.assertFalse(kwargs["cancelled"]())
            kwargs["on_output"]("stdout", raw)
            external["cancelled"] = True
            self.clock.now = 5.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, raw, b"")

        outcome = self._run_fake(
            "codex", fake_process, cancel_check=lambda: external["cancelled"],
        )
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.reason_code, "task_cancelled")

    def test_opencode_background_wait_cancels_early_stop_and_noise_filter(self) -> None:
        step_stop = b'{"type":"step_finish","part":{"reason":"stop"}}\n'
        bg_wait = b'{"type":"background_wait","jobs":[{"id":"sub1"}]}\n'
        final_done = b'{"type":"session.idle","sessionID":"s1"}\n'

        def fake_process(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", step_stop)
            self.clock.now = 2.0
            on_output("stdout", bg_wait)
            self.clock.now = 20.0
            self.assertFalse(kwargs["cancelled"]())
            on_output("stdout", final_done)
            self.clock.now = 25.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, step_stop + bg_wait + final_done, b"")

        outcome = self._run_fake("opencode", fake_process)
        self.assertTrue(outcome.completed)
        cleaned = workers.clean_worker_summary(
            'ZCode Built-in skipped (not-due)\n{"type":"tool_result","result":"started"}\n已完成全部改动。'
        )
        self.assertEqual(cleaned, "已完成全部改动。")
        prompt = workers.build_worker_prompt(
            task_ref="TASK-12345678", card_id="c1", card_title="t",
            card_summary="s", workspace=Path("."), exclusive_paths=["a.py"], verify_commands=[],
        )
        self.assertIn("严格禁止派生子 Agent", prompt)

    def test_large_chunked_zcode_result_and_unnewlined_kimicode_trigger_early_stop(self) -> None:
        from teamupd.scheduler import DispatchScheduler

        # 1) >20 KiB zcode terminal result split across chunks must not truncate leading '{'
        big_zcode = json.dumps({
            "type": "result",
            "sessionId": "z-big",
            "response": "ok " + ("x" * 24_000),
            "projection": {"status": "idle"},
        }).encode("utf-8") + b"\n"
        split = 18_000

        def fake_zcode(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", big_zcode[:split])
            self.clock.now = 10.0
            self.assertFalse(kwargs["cancelled"]())
            on_output("stdout", big_zcode[split:])
            self.clock.now = 15.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, big_zcode, b"")

        outcome_z = self._run_fake("zcode", fake_zcode)
        self.assertTrue(outcome_z.completed)
        self.assertTrue(outcome_z.early_stopped)
        st = DispatchScheduler._build_stats(outcome_z)
        self.assertTrue(st.get("earlyStopped"))

        # 2) Un-newlined kimicode terminal event triggers 5s early-stop without waiting for EOF
        kimi_events = (
            b'{"role":"assistant","content":"all done"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-1"}'
        )

        def fake_kimi(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", kimi_events)
            self.clock.now = 20.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, kimi_events, b"")

        outcome_k = self._run_fake("kimicode", fake_kimi)
        self.assertTrue(outcome_k.completed)
        self.assertTrue(outcome_k.early_stopped)

    def test_trailing_json_in_grace_kimicode_tool_only_and_corrupted_unnewlined_failed_event(self) -> None:
        # 1) Trailing shutdown JSON during 5s grace must not break zcode/kimicode/dsh
        zcode_raw = (
            b'{"type":"result","sessionId":"z2","response":"done","projection":{"status":"idle"}}\n'
            b'{"type":"session.telemetry","ok":true}\n'
        )
        ok, sid, _m, summary = workers.parse_worker_output("zcode", zcode_raw)
        self.assertTrue(ok)
        self.assertEqual(sid, "z2")
        self.assertEqual(summary, "done")

        # 2) kimicode tool-only turn with session.resume_hint followed by neutral session.closed
        #    must preserve the confirmed 5s early-stop timer AND parse completed=True
        kimi_tool_part1 = (
            b'{"role":"assistant","tool_calls":[{"id":"t1","function":{"name":"Edit"}}]}\n'
            b'{"role":"tool","tool_call_id":"t1","content":"ok"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-tool"}\n'
        )
        kimi_tool_part2 = b'{"role":"meta","type":"session.closed"}\n'
        ok_k, sid_k, _mk, _sk = workers.parse_worker_output("kimicode", kimi_tool_part1 + kimi_tool_part2)
        self.assertTrue(ok_k)
        self.assertEqual(sid_k, "k-tool")

        self.clock.now = 0.0

        def fake_kimi_tool_closed(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", kimi_tool_part1)
            self.clock.now = 1.0
            on_output("stdout", kimi_tool_part2)
            self.clock.now = 4.999
            self.assertFalse(kwargs["cancelled"]())
            self.clock.now = 5.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, kimi_tool_part1 + kimi_tool_part2, b"")

        out_k_tool = self._run_fake("kimicode", fake_kimi_tool_closed)
        self.assertTrue(out_k_tool.completed)
        self.assertTrue(out_k_tool.early_stopped)
        self.assertEqual(out_k_tool.session_id, "k-tool")

        # 3) Un-newlined FAILED terminal event later corrupted by trailing text must NOT return completed=True
        first_chunk = b'{"event":"result","result":{"status":"FAILED"}}'
        corrupted_full = first_chunk + b' trailing_non_json_garbage'

        def fake_corrupted(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", first_chunk)
            self.clock.now = 10.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, corrupted_full, b"")

        outcome_bad = self._run_fake("antigravity", fake_corrupted)
        self.assertFalse(outcome_bad.completed)
        self.assertFalse(outcome_bad.parsed_completed)
        self.assertEqual(outcome_bad.reason_code, "headless_cli_failed")

        # 4) Codex counterexample: provisional un-newlined result invalidated by trailing suffix on same line
        #    MUST revoke early-stop timer so worker continues to real terminal event
        bad_prefix = b'{"type":"result","sessionId":"z-bad","response":"x"}'
        bad_suffix = b' garbage_suffix\n'
        real_final = b'{"type":"result","sessionId":"z-real","response":"real done","projection":{"status":"idle"}}\n'

        def fake_revoked_provisional(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", bad_prefix)
            self.clock.now = 1.0
            on_output("stdout", bad_suffix)
            self.clock.now = 10.0
            # Must NOT trigger early stop after provisional line was invalidated!
            self.assertFalse(kwargs["cancelled"]())
            on_output("stdout", real_final)
            self.clock.now = 15.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, bad_prefix + bad_suffix + real_final, b"")

        out_revoked = self._run_fake("zcode", fake_revoked_provisional)
        self.assertTrue(out_revoked.completed)
        self.assertEqual(out_revoked.session_id, "z-real")
        self.assertEqual(out_revoked.summary, "real done")

        # 5) Codex counterexample: kimicode explicit failure must beat session.resume_hint;
        #    bare hint, empty assistant + hint, and hint followed by unclosed tool_calls all fail
        kimi_failed = (
            b'{"role":"assistant","tool_calls":[{"id":"t1","function":{"name":"Edit"}}]}\n'
            b'{"type":"turn.failed","error":"boom"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-fail"}\n'
        )
        self.assertFalse(workers.parse_worker_output("kimicode", kimi_failed)[0])
        kimi_bare_hint = b'{"role":"meta","type":"session.resume_hint","session_id":"k-bare"}\n'
        self.assertFalse(workers.parse_worker_output("kimicode", kimi_bare_hint)[0])

        kimi_empty_asst = (
            b'{"role":"assistant"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-empty"}\n'
        )

        def fake_kimi_empty(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", kimi_empty_asst)
            self.clock.now = 20.0
            self.assertFalse(kwargs["cancelled"]())
            return HeadlessProcessResult("exited", 0, kimi_empty_asst, b"")

        out_k_empty = self._run_fake("kimicode", fake_kimi_empty)
        self.assertFalse(out_k_empty.completed)
        self.assertFalse(out_k_empty.parsed_completed)

        kimi_old_hint_then_tool = (
            b'{"role":"assistant","content":"step1"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-old"}\n'
        )
        kimi_unclosed_tool = b'{"role":"assistant","tool_calls":[{"id":"t2","function":{"name":"Read"}}]}\n'

        def fake_kimi_reopened(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", kimi_old_hint_then_tool)
            self.clock.now = 2.0
            on_output("stdout", kimi_unclosed_tool)
            self.clock.now = 20.0
            self.assertFalse(kwargs["cancelled"]())
            return HeadlessProcessResult("exited", 0, kimi_old_hint_then_tool + kimi_unclosed_tool, b"")

        out_k_reopen = self._run_fake("kimicode", fake_kimi_reopened)
        self.assertFalse(out_k_reopen.completed)
        self.assertFalse(out_k_reopen.parsed_completed)

        # 6) Codex counterexample: U+2028 inside valid JSON string must NOT break parse_jsonl_events
        u2028_line = ('{"type":"result","sessionId":"z-u","response":"line1\u2028line2","projection":{"status":"idle"}}\n').encode("utf-8")
        ok_u, sid_u, _mu, sum_u = workers.parse_worker_output("zcode", u2028_line)
        self.assertTrue(ok_u)
        self.assertEqual(sid_u, "z-u")
        self.assertIn("line1", sum_u)

        # 7) Codex counterexample: confirmed terminal timer must NOT be overwritten/revoked by later bad provisional JSON
        self.clock.now = 0.0
        confirmed_step = b'{"type":"step_finish","sessionID":"op-c","part":{"reason":"stop"}}\n'
        later_provisional = b'{"type":"session.idle","sessionID":"op-c"}'
        later_invalid_tail = b' broken_tail\n'

        def fake_opencode_confirmed_preserved(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", confirmed_step)
            self.clock.now = 2.0
            on_output("stdout", later_provisional)
            self.clock.now = 3.0
            on_output("stdout", later_invalid_tail)
            self.clock.now = 5.0
            # Confirmed timer from t=0.0 must still fire at t=5.0!
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, confirmed_step + later_provisional + later_invalid_tail, b"")

        out_op_conf = self._run_fake("opencode", fake_opencode_confirmed_preserved)
        self.assertTrue(out_op_conf.completed)
        self.assertTrue(out_op_conf.early_stopped)

        # 8) Codex R3 P1-1: orphan tool + hint fails; 2 tool_calls with only 1 closed + assistant text + hint fails
        self.clock.now = 0.0
        kimi_orphan_tool = (
            b'{"role":"tool"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-orph"}\n'
        )

        def fake_kimi_orphan(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", kimi_orphan_tool)
            self.clock.now = 10.0
            self.assertFalse(kwargs["cancelled"]())
            return HeadlessProcessResult("exited", 0, kimi_orphan_tool, b"")

        out_k_orph = self._run_fake("kimicode", fake_kimi_orphan)
        self.assertFalse(out_k_orph.completed)
        self.assertFalse(out_k_orph.parsed_completed)

        self.clock.now = 0.0
        kimi_partial_tools = (
            b'{"role":"assistant","tool_calls":[{"id":"a","function":{"name":"Read"}},{"id":"b","function":{"name":"Edit"}}]}\n'
            b'{"role":"tool","tool_call_id":"a","content":"ok"}\n'
            b'{"role":"assistant","content":"checking"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-part"}\n'
        )

        def fake_kimi_partial(_argv, _workspace, **kwargs):
            kwargs["on_output"]("stdout", kimi_partial_tools)
            self.clock.now = 10.0
            self.assertFalse(kwargs["cancelled"]())
            return HeadlessProcessResult("exited", 0, kimi_partial_tools, b"")

        out_k_part = self._run_fake("kimicode", fake_kimi_partial)
        self.assertFalse(out_k_part.completed)
        self.assertFalse(out_k_part.parsed_completed)

        # 9) Codex R3 P1-2: opencode step_finish(stop) -> step_finish(error | tool-calls) and text(status=completed)
        for bad_follow in (
            b'{"type":"step_finish","part":{"reason":"error"}}\n',
            b'{"type":"step_finish","part":{"reason":"tool-calls"}}\n',
            b'{"type":"text","status":"completed","part":{"text":"still working"}}\n',
        ):
            self.clock.now = 0.0
            seq = b'{"type":"step_finish","part":{"reason":"stop"}}\n' + bad_follow

            def fake_op_bad(_argv, _workspace, _seq=seq, **kwargs):
                kwargs["on_output"]("stdout", _seq)
                self.clock.now = 10.0
                self.assertFalse(kwargs["cancelled"]())
                return HeadlessProcessResult("exited", 0, _seq, b"")

            out_op_bad = self._run_fake("opencode", fake_op_bad)
            self.assertFalse(out_op_bad.completed)
            self.assertFalse(out_op_bad.parsed_completed)

        # 10) Codex R3 P2-1: provisional un-newlined turn.failed invalidated by trailing suffix must NOT poison kimicode
        self.clock.now = 0.0
        bad_err_prefix = b'{"type":"turn.failed"}'
        bad_err_tail = b' trailing\n'
        good_kimi_turn = (
            b'{"role":"assistant","content":"OK"}\n'
            b'{"role":"meta","type":"session.resume_hint","session_id":"k-clean"}\n'
        )

        def fake_kimi_provisional_err(_argv, _workspace, **kwargs):
            on_output = kwargs["on_output"]
            on_output("stdout", bad_err_prefix)
            on_output("stdout", bad_err_tail)
            on_output("stdout", good_kimi_turn)
            self.clock.now = 5.0
            self.assertTrue(kwargs["cancelled"]())
            return HeadlessProcessResult("cancelled", 1, bad_err_prefix + bad_err_tail + good_kimi_turn, b"")

        out_k_clean = self._run_fake("kimicode", fake_kimi_provisional_err)
        self.assertTrue(out_k_clean.completed)
        self.assertTrue(out_k_clean.early_stopped)
        self.assertEqual(out_k_clean.session_id, "k-clean")

    def test_workers_wires_ignore_stderr_and_waiting_background_for_opencode_and_zcode(self) -> None:
        # 1) opencode: retry does NOT clear waiting_bg; foreground step_start/tool_use clears both waiting_bg and early_done_at
        def fake_opencode(_argv, _workspace, **kwargs):
            self.assertTrue(kwargs.get("ignore_stderr_activity"))
            is_bg = kwargs.get("is_waiting_background")
            self.assertTrue(callable(is_bg))
            self.assertFalse(is_bg())
            on_output = kwargs["on_output"]
            # step_finish arms early stop, then foreground step_start cancels early stop within 5s
            on_output("stdout", b'{"type":"step_finish","part":{"reason":"stop"}}\n')
            self.clock.now = 2.0
            on_output("stdout", b'{"type":"step_start"}\n')
            self.clock.now = 10.0
            self.assertFalse(kwargs["cancelled"]())
            # background_wait sets waiting_bg True; retry keeps it True; text clears it
            on_output("stdout", b'{"type":"background_wait","jobs":[{"id":"j1"}]}\n')
            self.assertTrue(is_bg())
            on_output("stdout", b'{"type":"retry","attempt":1}\n')
            self.assertTrue(is_bg())
            on_output("stdout", b'{"type":"text","part":{"text":"resumed"}}\n')
            self.assertFalse(is_bg())
            on_output("stdout", b'{"type":"session.idle","sessionID":"op-1"}\n')
            self.assertFalse(is_bg())
            return HeadlessProcessResult("exited", 0, b'{"type":"session.idle","sessionID":"op-1"}\n', b"")

        out_op = self._run_fake("opencode", fake_opencode)
        self.assertTrue(out_op.completed)
        # opencode killed/exited after step_finish -> step_start / text / reasoning must NOT parse as completed
        for trailing in (
            b'{"type":"step_start"}\n',
            b'{"type":"text","part":{"text":"more"}}\n',
            b'{"type":"reasoning","part":{"text":"thinking"}}\n',
        ):
            raw_div = b'{"type":"step_finish","part":{"reason":"stop"}}\n' + trailing
            self.assertFalse(workers.parse_worker_output("opencode", raw_div)[0])

        # 2) zcode: real turn.completed & BackgroundTask events set waiting_bg; active stream events clear it (clear-before-set)
        def fake_zcode(_argv, _workspace, **kwargs):
            self.assertTrue(kwargs.get("ignore_stderr_activity"))
            is_bg = kwargs.get("is_waiting_background")
            self.assertTrue(callable(is_bg))
            on_output = kwargs["on_output"]
            on_output("stdout", b'{"type":"turn.completed"}\n')
            self.assertTrue(is_bg())
            on_output("stdout", b'{"type":"model.streaming"}\n')
            self.assertFalse(is_bg())
            on_output("stdout", b'{"type":"session.updated","payload":{"taskId":"bg-1","status":"running"}}\n')
            self.assertTrue(is_bg())
            # Priority test: model_request_started must clear even if projection.status == idle
            on_output("stdout", b'{"type":"session.updated","projection":{"status":"idle"},"payload":{"type":"model_request_started"}}\n')
            self.assertFalse(is_bg())
            on_output("stdout", b'{"type":"turn.completed"}\n')
            self.assertTrue(is_bg())
            final = b'{"type":"result","sessionId":"z-bg","response":"ok","projection":{"status":"idle"}}\n'
            on_output("stdout", final)
            self.assertFalse(is_bg())
            return HeadlessProcessResult("exited", 0, final, b"")

        out_z = self._run_fake("zcode", fake_zcode)
        self.assertTrue(out_z.completed)

        # 3) kimicode keeps ignore_stderr_activity=False so stderr tool streaming stays tracked
        def fake_kimi_stderr(_argv, _workspace, **kwargs):
            self.assertFalse(kwargs.get("ignore_stderr_activity"))
            raw = b'{"role":"assistant","content":"ok"}\n{"role":"meta","type":"session.resume_hint","session_id":"k-se"}\n'
            return HeadlessProcessResult("exited", 0, raw, b"")

        out_k = self._run_fake("kimicode", fake_kimi_stderr)
        self.assertTrue(out_k.completed)


if __name__ == "__main__":
    unittest.main()
