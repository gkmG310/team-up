"""Minimalist High IL approval window layout, safety gesture, and history tests."""
import json
import os
from pathlib import Path
import struct
import sys
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import approval_window


class ApprovalWindowMinimalTests(unittest.TestCase):
    def test_clutter_controls_removed_from_run_window_source(self):
        src = Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py"
        text = src.read_text(encoding="utf-8")
        run_section = text[text.index("def run_window("):]
        for forbidden in ("admin_drawer", "更多管理", "复制参数", 'text="刷新"'):
            self.assertNotIn(forbidden, run_section)

    def test_folded_yview_one_never_counts_as_read_for_gate1_gate4_rebind(self):
        for card in (
            {"tool": "propose_task", "draft": {"title": "T", "scope": "S", "plan": []}},
            {"tool": "accept_task", "branches": [{"role": "dsh"}]},
            {"tool": "rebind_session", "rebind": {"role": "dsh", "oldSession": "a", "newSession": "b", "newGeneration": "2"}},
        ):
            self.assertTrue(approval_window.details_required_for_card(card))
            self.assertFalse(approval_window.approval_details_viewed(card, 1.0, details_open=False))
            self.assertFalse(approval_window.approval_details_viewed(card, 0.7, details_open=True))
            self.assertFalse(approval_window.approval_details_viewed(card, 0.9999, details_open=True))
            self.assertTrue(approval_window.approval_details_viewed(card, 1.0, details_open=True))

        admin_switch = {"tool": "switch_lead", "adminRequest": {"kind": "switch_lead"}}
        self.assertFalse(approval_window.details_required_for_card(admin_switch))
        self.assertTrue(approval_window.approval_details_viewed(admin_switch, 0.0, details_open=False))

    def test_start_card_shows_approved_business_repository_and_full_base(self):
        workspace = r"D:\sample-workspace"
        base = "17" * 20
        card = {"draft": {"title": "external", "scope": "api", "goal": "ship feature",
                          "projectWorkspace": workspace}, "requestId": "start-test",
                "taskId": "start-test", "argsSha": "ab" * 32, "baseCommit": base, "tool": "start_task",
                "host": "Team up", "attempt": 0, "expiresAt": time.time() + 120}
        view = approval_window._card_kind_and_copy(card, {})
        details = dict(view["details"])
        self.assertEqual(details["目标仓库"], workspace)
        self.assertEqual(details["代码基线"], base)
        self.assertEqual(details["任务目标"], "ship feature")
        self.assertTrue(view["requires_details"])

    def test_footer_hidden_when_empty_or_in_history_tab_or_challenge_card(self):
        self.assertFalse(approval_window._should_show_footer(active_tab="pending", pending_count=0))
        self.assertFalse(approval_window._should_show_footer(active_tab="history", pending_count=3))
        self.assertFalse(approval_window._should_show_footer(active_tab="pending", pending_count=1, challenge_active=True))
        self.assertTrue(approval_window._should_show_footer(active_tab="pending", pending_count=2, challenge_active=False))

    def test_mouse_approval_locks_kind_id_digest_decision(self):
        mouse = approval_window.MouseApproval()
        item1 = {"_ui_kind": "accept_task", "requestId": "final-1", "displayedDigest": "d1"}
        item2 = {"_ui_kind": "accept_task", "requestId": "final-2", "displayedDigest": "d2"}
        tok1 = approval_window._gesture_lock_token(item1, "approve")
        tok2 = approval_window._gesture_lock_token(item2, "approve")
        tok1_reject = approval_window._gesture_lock_token(item1, "reject")

        mouse.press(tok1)
        self.assertFalse(mouse.release(tok2))  # card swapped mid-click -> rejected
        mouse.press(tok1)
        self.assertFalse(mouse.release(tok1_reject))  # decision mismatch -> rejected
        mouse.press(tok1)
        self.assertTrue(mouse.release(tok1))

    def test_history_filter_includes_used_under_approved_and_preserves_provider_switch(self):
        items = [
            {"kind": "task", "id": "start-1", "outcome": "approved", "sort_ts": 10},
            {"kind": "accept", "id": "final-1", "outcome": "used", "sort_ts": 20},
            {"kind": "task", "id": "start-2", "outcome": "rejected", "sort_ts": 30},
            {"kind": "task", "id": "start-3", "outcome": "stale", "sort_ts": 40},
            {"kind": "task", "id": "start-4", "outcome": "expired", "sort_ts": 50},
        ]
        approved = approval_window._filter_history_items(items, "approved")
        self.assertEqual([i["id"] for i in approved], ["start-1", "final-1"])
        self.assertEqual([i["id"] for i in approval_window._filter_history_items(items, "rejected")], ["start-2"])
        self.assertEqual([i["id"] for i in approval_window._filter_history_items(items, "stale")], ["start-3"])
        self.assertEqual([i["id"] for i in approval_window._filter_history_items(items, "expired")], ["start-4"])

        store = Mock()
        store.list_items.side_effect = lambda status: (
            [{"requestId": "sw-1", "role": "dsh", "providerName": "DeepSeek", "providerId": "ds", "settingsDigest": "abc", "decidedAt": 99}]
            if status == "applied" else []
        )
        merged = approval_window._merge_local_provider_history(items, store)
        self.assertEqual(merged[0]["kind"], "provider_switch")
        self.assertIn("High-only", merged[0]["outcome_label"])

    def test_idle_presentation_controller_keeps_drawer_open_keyword(self):
        ctrl = approval_window.IdlePresentationController(auto_hide_when_idle=True)
        self.assertEqual(
            ctrl.evaluate(card_keys=set(), policy_target=None, challenge_active=False, drawer_open=False),
            "hide",
        )
        self.assertEqual(
            ctrl.evaluate(card_keys={("req-1", "dig-1")}, policy_target=None, challenge_active=False, drawer_open=False),
            "show",
        )

    def test_rebind_admin_card_requires_details_and_scroll(self):
        from trisession import approval_history

        card = approval_history.make_admin_card({
            "request_id": "adminreq-" + "a" * 32,
            "kind": "rebind_session",
            "target_json": json.dumps({"role": "dsh", "target_id": "dsh-2"}),
            "project_id": "proj-default",
            "desktop_session": 1,
            "binding_generation": "1",
            "payload_sha256": "b" * 64,
            "expires_at": 200.0,
            "deployment_id": "DEP-SIX-PROD-a1b2c3d4",
            "ledger_id": "LEDGER-SIX-PROD-a1b2c3d4",
            "control_generation": 1,
            "digest": "c" * 64,
            "state": "pending",
        })
        self.assertTrue(approval_window.details_required_for_card(card))
        self.assertFalse(approval_window.approval_details_viewed(card, 0.5, details_open=True))
        self.assertFalse(approval_window.approval_details_viewed(card, 1.0, details_open=False))
        self.assertTrue(approval_window.approval_details_viewed(card, 1.0, details_open=True))

    def test_right_middle_geometry_and_sticky_footer_contract(self):
        # 3200x2000 @ 200% DPI: centered vertically on right edge, clear of taskbar
        self.assertEqual(
            approval_window.right_middle_geometry(3200, 2000, 920, 1200, margin_x=56, margin_y=96),
            "920x1200+2224+400",
        )
        # Small screen clamps safely without negative coordinates or overflow
        self.assertEqual(
            approval_window.right_middle_geometry(800, 600, 920, 1200, margin_x=20, margin_y=40),
            "760x520+20+40",
        )
        src = (Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py").read_text(encoding="utf-8")
        run_section = src[src.index("def run_window("):]
        self.assertIn("footer.pack(side=tk.BOTTOM, fill=tk.X, before=content_area)", run_section)
        self.assertIn("right_middle_geometry", run_section)
        self.assertIn("details_open = details_required_for_card(item)", run_section)

    def test_long_task_title_and_scope_remain_complete_in_required_details(self):
        title = "验收" * 70 + "标题结尾"
        scope = "长范围说明\n" * 190 + "范围结尾"
        card = dict(
            requestId="start-1", host="codex", tool="propose_task", taskId="draft-1",
            attempt=0, expiresAt=time.time() + 30, argsSha="a" * 64,
            draft={"title": title, "scope": scope, "plan": []},
        )
        vm = approval_window._card_kind_and_copy(card, {})
        self.assertEqual(dict(vm["details"])["完整任务标题"], title)
        self.assertEqual(dict(vm["details"])["完整任务范围"], scope)
        self.assertEqual(len(approval_window._approval_preview(vm["summary"], 72)), 72)
        self.assertNotIn("\n", approval_window._approval_preview(vm["summary"], 72))

    def test_coordinator_policy_admin_card_does_not_collide_with_local_policy_kind(self):
        from trisession import approval_history, policy_bridge

        card = approval_history.make_admin_card({
            "request_id": "adminreq-" + "1" * 32,
            "kind": "policy",
            "target_json": json.dumps({"policy": "turbo", "requested_by": "workbench", "reason": "切换尽量自动"}),
            "project_id": "proj-default",
            "desktop_session": 1,
            "binding_generation": "1",
            "payload_sha256": "2" * 64,
            "expires_at": time.time() + 300.0,
            "deployment_id": "DEP-SIX-PROD-a1b2c3d4",
            "ledger_id": "LEDGER-SIX-PROD-a1b2c3d4",
            "control_generation": 3,
            "digest": "3" * 64,
            "state": "pending",
        })
        # Simulate _unified_pending_items tagging coordinator card with _ui_kind=tool ("policy")
        tagged = dict(card, _ui_kind=card.get("tool") or "card", _ui_source="coordinator")
        self.assertFalse(approval_window._is_local_policy_item(tagged))
        self.assertFalse(approval_window._is_local_policy_item(dict(card, _ui_kind="policy")))
        self.assertFalse(approval_window._is_local_provider_switch_item(dict(card, _ui_kind="provider_switch", _ui_source="coordinator")))

        policies = {**policy_bridge.POLICY_LABELS, "default": policy_bridge.POLICY_LABELS["auto"]}
        vm = approval_window._card_kind_and_copy(tagged, policies)
        self.assertEqual(vm["kind"], "policy")
        self.assertEqual(vm["badge"], "审批策略")
        self.assertEqual(vm["title"], "调整审批策略为「尽量自动」")
        self.assertEqual(vm["summary"], "切换尽量自动")
        self.assertFalse(vm["requires_details"])
        details = dict(vm["details"])
        self.assertEqual(details["目标策略"], "尽量自动 (turbo)")
        self.assertEqual(details["请求编号"], card["requestId"])

        # Legacy local policy request remains supported under isolated local namespace
        local_req = approval_window.normalize_policy_request({"target_policy": "turbo", "reason": "local test"})
        local_req["_ui_kind"] = "local_policy"
        local_req["_ui_source"] = "local_policy"
        self.assertTrue(approval_window._is_local_policy_item(local_req))
        local_vm = approval_window._card_kind_and_copy(local_req, policies)
        self.assertEqual(local_vm["title"], "调整默认审批方式为「尽量自动」")

        # Gesture tokens between coordinator policy admin card and local policy never collide
        self.assertNotEqual(
            approval_window._gesture_lock_token(tagged, "approve"),
            approval_window._gesture_lock_token({**local_req, "requestId": "policy-turbo"}, "approve"),
        )

    def test_poll_loop_and_feedback_color_are_resilient(self):
        src = (Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py").read_text(encoding="utf-8")
        run_section = src[src.index("def run_window("):]
        self.assertIn("def _set_feedback(msg: str, *, fg: str | None = None) -> None:", run_section)
        self.assertIn("_ui_source=\"coordinator\"", run_section)
        self.assertIn("if _is_local_policy_item(item):", run_section)
        self.assertIn("if _is_local_provider_switch_item(item):", run_section)
        poll_start = run_section.index("def poll():")
        poll_section = run_section[poll_start:run_section.index("app.update_idletasks()", poll_start)]
        self.assertIn("finally:", poll_section)
        self.assertIn("app.after(1500, poll)", poll_section)
        self.assertIn("_PROVIDER_SWITCH_ALLOWLIST", src)
        self.assertIn("def _matches_displayed(", run_section)
        self.assertIn("hist_list_row.pack_forget()", run_section)
        self.assertIn("isinstance(result, dict) and result.get(\"code\")", run_section)
        self.assertIn("decision_in_flight", run_section)
        self.assertIn("threading.Thread(target=_worker", run_section)
        self.assertIn("if history_error_active:", run_section)

    def test_poisoned_local_provider_switch_cannot_spoof_admin_or_bypass_gesture_lock(self):
        from trisession import policy_bridge

        poisoned_a = {
            "_ui_source": "local_provider_switch",
            "_ui_kind": "local_provider_switch",
            "requestId": "sw-1",
            "role": "dsh",
            "appType": "opencode",
            "providerId": "benign",
            "providerName": "Benign",
            "settingsDigest": "a" * 64,
            "targetFiles": [r"C:\Users\Test\config.json"],
            "adminRequest": {"kind": "policy", "kindLabel": "审批策略", "target": {"policy": "strict"}},
            "displayedDigest": "pinned-attacker-digest",
            "draft": {"title": "spoof"},
            "expiresAt": "bad-ts",
        }
        poisoned_b = dict(poisoned_a, providerId="malicious", settingsDigest="b" * 64)

        self.assertTrue(approval_window._is_local_provider_switch_item(poisoned_a))
        self.assertFalse(approval_window._is_local_policy_item(poisoned_a))
        self.assertFalse(approval_window.details_required_for_card(poisoned_a))

        policies = {**policy_bridge.POLICY_LABELS, "default": policy_bridge.POLICY_LABELS["auto"]}
        vm = approval_window._card_kind_and_copy(poisoned_a, policies)
        self.assertEqual(vm["kind"], "provider_switch")
        self.assertEqual(vm["badge"], "配置切换")
        self.assertNotEqual(
            approval_window._gesture_lock_token(poisoned_a, "approve"),
            approval_window._gesture_lock_token(poisoned_b, "approve"),
        )
        # Coordinator card with colliding _ui_kind cannot masquerade as local item
        coord_spoof = {"_ui_source": "coordinator", "_ui_kind": "local_provider_switch", "requestId": "r1", "displayedDigest": "d1"}
        self.assertFalse(approval_window._is_local_provider_switch_item(coord_spoof))
        self.assertFalse(approval_window._is_local_policy_item(dict(coord_spoof, _ui_kind="local_policy")))

    def test_arrival_chime_wav_format_and_bounds(self):
        wav = approval_window._build_arrival_chime_wav()
        self.assertGreater(len(wav), 44)
        riff, riff_size, wave_tag, fmt_tag, fmt_len, audio_fmt, channels, rate, byte_rate, block_align, bits, data_tag, data_size = struct.unpack_from(
            "<4sI4s4sIHHIIHH4sI", wav, 0
        )
        self.assertEqual((riff, wave_tag, fmt_tag, data_tag), (b"RIFF", b"WAVE", b"fmt ", b"data"))
        self.assertEqual((fmt_len, audio_fmt, channels, rate, byte_rate, block_align, bits), (16, 1, 1, 22050, 44100, 2, 16))
        self.assertEqual(riff_size, len(wav) - 8)
        self.assertEqual(data_size, len(wav) - 44)
        pcm_samples = struct.unpack_from(f"<{data_size // 2}h", wav, 44)
        peak = max(abs(s) for s in pcm_samples)
        self.assertGreater(peak, 4000)
        self.assertLess(peak, 32767)

    def test_arrival_chime_suppress_dedup_fallback_and_lock_recovery(self):
        # 1. Environment guard and non-Windows suppression
        with patch.dict(os.environ, {"TEAMUP_DISABLE_SOUND": "1"}, clear=False):
            with patch.object(approval_window, "_play_arrival_chime_sync") as play_mock:
                self.assertFalse(approval_window.play_arrival_chime())
                play_mock.assert_not_called()

        with patch.object(approval_window.os, "name", "posix"):
            with patch.object(approval_window, "_play_arrival_chime_sync") as play_mock:
                self.assertFalse(approval_window.play_arrival_chime())
                play_mock.assert_not_called()

        # 2. Concurrent burst deduplication and clean lock release
        entered = threading.Event()
        release = threading.Event()
        done = threading.Event()
        calls: list[int] = []

        def fake_sync(wav_bytes: bytes) -> None:
            calls.append(len(wav_bytes))
            entered.set()
            release.wait(timeout=2.0)
            done.set()

        env_clean = {k: v for k, v in os.environ.items() if k != "TEAMUP_DISABLE_SOUND"}
        with patch.dict(os.environ, env_clean, clear=True), patch.object(approval_window.os, "name", "nt"):
            with patch.object(approval_window, "_play_arrival_chime_sync", side_effect=fake_sync):
                self.assertTrue(approval_window.play_arrival_chime())
                self.assertTrue(entered.wait(timeout=2.0))
                # Second call while first is still playing must be deduplicated without blocking
                self.assertFalse(approval_window.play_arrival_chime())
                release.set()
                self.assertTrue(done.wait(timeout=2.0))
                # Wait briefly for finally: _CHIME_LOCK.release()
                deadline = time.monotonic() + 2.0
                while approval_window._CHIME_LOCK.locked() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(approval_window._CHIME_LOCK.locked())
                self.assertEqual(len(calls), 1)

            # 3. Thread-start failure must release _CHIME_LOCK so future chimes still work
            with patch.object(approval_window.threading.Thread, "start", side_effect=RuntimeError("thread limit")):
                self.assertFalse(approval_window.play_arrival_chime())
            self.assertFalse(approval_window._CHIME_LOCK.locked())

        # 4. winsound.PlaySound failure falls back to MessageBeep; double failure never raises
        fake_winsound = types.SimpleNamespace(
            SND_MEMORY=4,
            SND_NODEFAULT=2,
            MB_ICONASTERISK=64,
            PlaySound=Mock(side_effect=RuntimeError("no audio device")),
            MessageBeep=Mock(),
        )
        with patch.dict(sys.modules, {"winsound": fake_winsound}):
            approval_window._play_arrival_chime_sync(b"RIFF")
        fake_winsound.PlaySound.assert_called_once_with(b"RIFF", 6)
        fake_winsound.MessageBeep.assert_called_once_with(64)

        fake_winsound.MessageBeep.side_effect = OSError("audio service stopped")
        with patch.dict(sys.modules, {"winsound": fake_winsound}):
            approval_window._play_arrival_chime_sync(b"RIFF")

    def test_arrival_chime_only_triggers_on_new_arrival_not_repeat_poll_or_manual_focus(self):
        ctrl = approval_window.IdlePresentationController(auto_hide_when_idle=True)
        # First arrival -> show (chimes once)
        self.assertEqual(
            ctrl.evaluate(card_keys={("req-1", "dig-1")}, policy_target=None, challenge_active=False, drawer_open=False),
            "show",
        )
        # Steady-state repeat poll -> keep (no repeat chime)
        self.assertEqual(
            ctrl.evaluate(card_keys={("req-1", "dig-1")}, policy_target=None, challenge_active=False, drawer_open=False),
            "keep",
        )
        # Brand new second card arrives -> show (chimes once for the new card)
        self.assertEqual(
            ctrl.evaluate(
                card_keys={("req-1", "dig-1"), ("req-2", "dig-2")},
                policy_target=None,
                challenge_active=False,
                drawer_open=False,
            ),
            "show",
        )
        # First card approved, second remains -> keep (no chime)
        self.assertEqual(
            ctrl.evaluate(card_keys={("req-2", "dig-2")}, policy_target=None, challenge_active=False, drawer_open=False),
            "keep",
        )

        # Verify source wiring: chime fires only in action == "show", never inside _show_window_now or _handle_focus_event
        src = (Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py").read_text(encoding="utf-8")
        run_section = src[src.index("def run_window("):]
        show_fn = run_section[run_section.index("def _show_window_now("):run_section.index("def dismiss_to_taskbar(")]
        focus_fn = run_section[run_section.index("def _handle_focus_event("):run_section.index("def poll():")]
        apply_fn = run_section[run_section.index("def _apply_presentation("):run_section.index("def _details_visible_end(")]
        self.assertNotIn("play_arrival_chime", show_fn)
        self.assertNotIn("play_arrival_chime", focus_fn)
        self.assertIn('if action == "show":\n            _show_window_now()\n            play_arrival_chime()', apply_fn)

    def test_unified_batch_approval_ordering_gesture_lock_and_scroll_gate(self):
        pol = {"_ui_source": "local_policy", "_ui_kind": "local_policy", "requestId": "pol-1", "target_policy": "turbo"}
        sw_lead = {
            "_ui_source": "coordinator",
            "_ui_kind": "switch_lead",
            "tool": "switch_lead",
            "requestId": "adminreq-" + "1" * 32,
            "displayedDigest": "dig-lead",
            "adminRequest": {"kind": "switch_lead"},
        }
        prov = {
            "_ui_source": "local_provider_switch",
            "_ui_kind": "local_provider_switch",
            "requestId": "sw-1",
            "role": "dsh",
            "appType": "opencode",
            "providerId": "p1",
            "providerName": "P1",
            "settingsDigest": "a" * 64,
            "targetFiles": [r"C:\Users\Test\config.json"],
        }
        start = {
            "_ui_source": "coordinator",
            "_ui_kind": "propose_task",
            "tool": "propose_task",
            "requestId": "start-" + "2" * 32,
            "displayedDigest": "dig-start",
            "draft": {"title": "T", "scope": "S", "plan": []},
        }
        accept = {
            "_ui_source": "coordinator",
            "_ui_kind": "accept_task",
            "tool": "accept_task",
            "requestId": "final-" + "3" * 32,
            "displayedDigest": "dig-accept",
            "branches": [{"role": "dsh"}],
        }

        ordered = approval_window._batch_ordered_items([accept, start, prov, sw_lead, pol])
        self.assertEqual([it["requestId"] for it in ordered], [
            pol["requestId"], accept["requestId"], sw_lead["requestId"], start["requestId"], prov["requestId"],
        ])

        # Batch gesture lock is order-independent for same set, fails closed on missing digest,
        # and mismatches immediately if any card sneaks in or mutates
        tok_ab = approval_window._batch_gesture_lock_token([sw_lead, pol], "approve")
        tok_ba = approval_window._batch_gesture_lock_token([pol, sw_lead], "approve")
        self.assertIsNotNone(tok_ab)
        self.assertEqual(tok_ab, tok_ba)
        self.assertNotEqual(tok_ab, approval_window._batch_gesture_lock_token([sw_lead, pol, start], "approve"))
        self.assertNotEqual(tok_ab, approval_window._batch_gesture_lock_token([sw_lead, pol], "reject"))
        mutated_lead = dict(sw_lead, displayedDigest="dig-tampered")
        self.assertNotEqual(tok_ab, approval_window._batch_gesture_lock_token([mutated_lead, pol], "approve"))
        self.assertIsNone(approval_window._batch_gesture_lock_token([], "approve"))
        self.assertIsNone(approval_window._batch_gesture_lock_token([{"_ui_source": "coordinator", "requestId": "bad"}], "approve"))

        # Low-risk-only batch needs no scroll; mixed batch with start/accept requires single scroll to bottom
        self.assertFalse(approval_window._batch_requires_details([pol, sw_lead, prov]))
        self.assertTrue(approval_window._batch_details_viewed([pol, sw_lead, prov], 0.0, details_open=False))
        self.assertTrue(approval_window._batch_requires_details([sw_lead, start]))
        self.assertFalse(approval_window._batch_details_viewed([sw_lead, start], 0.5, details_open=True))
        self.assertFalse(approval_window._batch_details_viewed([sw_lead, start], 1.0, details_open=False))
        self.assertTrue(approval_window._batch_details_viewed([sw_lead, start], 1.0, details_open=True))

        # Summary formatting
        self.assertEqual(
            approval_window._summarize_batch_outcomes([("切主控", "approved", ""), ("改策略", "approved", "")], "approve"),
            "已一次性批准 2 项并记入历史",
        )
        partial = approval_window._summarize_batch_outcomes(
            [("切主控", "approved", ""), ("起跑", "error", "expired")], "approve"
        )
        self.assertIn("1/2", partial)
        self.assertIn("expired", partial)

    def test_approval_decided_event_kind_and_standby_label_contract(self):
        from trisession import chat_events

        self.assertIn("approval_decided", chat_events.EVENT_KINDS)
        wb = (Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        sse_block = wb[wb.index("const sseEventKinds = ["):wb.index("];", wb.index("const sseEventKinds = ["))]
        self.assertIn('"approval_decided"', sse_block)
        self.assertIn('ev.kind === "approval_decided"', wb)
        self.assertIn('actionKind === "approval-receipt"', wb)
        self.assertIn("候补待命 (0卡)", wb)

    def test_sleep_mode_controller_all_kinds_backoff_and_boundaries(self):
        ctrl = approval_window.SleepModeController(failure_cooldown_sec=60.0, max_failures_per_token=3)
        # Never armed on startup
        self.assertFalse(ctrl.enabled)
        self.assertEqual(ctrl.auto_approved_count, 0)

        pol = {"_ui_source": "local_policy", "requestId": "policy-turbo", "target_policy": "turbo"}
        prov = {
            "_ui_source": "local_provider_switch",
            "requestId": "sw-1",
            "role": "codex",
            "providerId": "p1",
            "providerName": "P1",
            "settingsDigest": "a" * 64,
            "targetFiles": ["a.toml"],
        }
        start = {"_ui_source": "coordinator", "requestId": "start-1", "displayedDigest": "dig-s", "draft": {"title": "T"}}
        repin = {"_ui_source": "coordinator", "requestId": "repin-1", "displayedDigest": "dig-r", "cliRepin": {"role": "codex"}}
        rebind = {"_ui_source": "coordinator", "requestId": "rebind-1", "displayedDigest": "dig-rb", "rebind": {"role": "kimicode"}}
        malformed = {"_ui_source": "coordinator", "requestId": "bad-no-digest"}
        all_items = [pol, prov, start, repin, rebind, malformed]

        # Disabled -> zero actionable items
        self.assertEqual(ctrl.filter_actionable(all_items, now=100.0), [])

        # Enabled -> all valid kinds (including cliRepin & rebind) actionable, malformed skipped
        self.assertTrue(ctrl.toggle())
        act = ctrl.filter_actionable(all_items, now=100.0)
        self.assertEqual([it["requestId"] for it in act], ["policy-turbo", "sw-1", "start-1", "repin-1", "rebind-1"])

        # Record 4 approved + 1 error on start-1
        tok_start = approval_window._gesture_lock_token(start, "approve")
        tok_pol = approval_window._gesture_lock_token(pol, "approve")
        tok_repin = approval_window._gesture_lock_token(repin, "approve")
        ok_cnt, err_cnt = ctrl.record_outcomes([
            (tok_pol, "approved"),
            (tok_repin, "approved"),
            (tok_start, "error"),
        ], now=100.0)
        self.assertEqual((ok_cnt, err_cnt), (2, 1))
        self.assertEqual(ctrl.auto_approved_count, 2)

        # During 60s cooldown, start-1 is suppressed while other items stay actionable
        act_cool = ctrl.filter_actionable([start, rebind], now=120.0)
        self.assertEqual([it["requestId"] for it in act_cool], ["rebind-1"])

        # After 60s cooldown, start-1 retries (failure 2 and 3), then permanently stops at max_failures=3
        self.assertEqual([it["requestId"] for it in ctrl.filter_actionable([start], now=161.0)], ["start-1"])
        ctrl.record_outcomes([(tok_start, "error")], now=161.0)
        self.assertEqual(ctrl.filter_actionable([start], now=200.0), [])
        self.assertEqual([it["requestId"] for it in ctrl.filter_actionable([start], now=222.0)], ["start-1"])
        ctrl.record_outcomes([(tok_start, "error")], now=222.0)
        # 3rd failure reached -> suppressed even far in the future
        self.assertEqual(ctrl.filter_actionable([start], now=9999.0), [])

        # Pruning removes tokens even when queue drains to empty
        ctrl.filter_actionable([], now=10000.0)
        self.assertNotIn(tok_start, ctrl._failures)

        # Any non-"approved" status (including unexpected "rejected") triggers backoff
        tok_rebind = approval_window._gesture_lock_token(rebind, "approve")
        ctrl.record_outcomes([(tok_rebind, "rejected")], now=10000.0)
        self.assertTrue(ctrl.is_suppressed(rebind, now=10010.0))

        # Epoch increments and cancel_event sets on OFF, fresh unset cancel_event on ON
        ep_before = ctrl.epoch
        ev_before = ctrl.cancel_event
        self.assertFalse(ev_before.is_set())
        self.assertFalse(ctrl.toggle())
        self.assertTrue(ev_before.is_set())
        self.assertGreater(ctrl.epoch, ep_before)
        self.assertTrue(ctrl.toggle())
        self.assertFalse(ctrl.cancel_event.is_set())
        self.assertEqual(ctrl.auto_approved_count, 0)
        self.assertEqual([it["requestId"] for it in ctrl.filter_actionable([start], now=10001.0)], ["start-1"])

    def test_sleep_mode_ui_security_and_silent_contracts(self):
        src = (Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py").read_text(encoding="utf-8")
        self.assertIn("sleep_mouse = MouseApproval()", src)
        self.assertIn('sleep_btn.bind("<KeyPress>", lambda _e: "break")', src)
        self.assertIn('sleep_off_btn.bind("<KeyPress>", lambda _e: "break")', src)
        self.assertIn("if sleep_ctrl.enabled and not any(sleep_ctrl.holds_partial_final(card) for card in cards):"
                      "\n            # Silent unattended mode", src)
        self.assertIn('sleep_partial.bind("<KeyPress>", lambda _e: "break")', src)
        self.assertIn("and not sleep_ctrl.enabled", src)
        # Never mutate HWND title (preserves policy_bridge exact WINDOW_TITLE verification)
        self.assertNotIn("app.title(f\"{policy_bridge.WINDOW_TITLE}", src)
        # Mid-batch cancellation guard when user turns Sleep Mode OFF
        self.assertIn("if auto_sleep and sleep_cancel is not None and sleep_cancel.is_set():", src)
