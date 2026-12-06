"""Minimalist High IL approval window layout, safety gesture, and history tests."""
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock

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
