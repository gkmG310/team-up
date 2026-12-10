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


if __name__ == "__main__":
    unittest.main()
