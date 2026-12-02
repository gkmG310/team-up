"""Test the same-desktop authorization split and mouse-only decision binding."""
from dataclasses import replace
import importlib.util
from pathlib import Path
from threading import RLock
import unittest
from unittest.mock import Mock

from test_approval import HOST_SID
from trisession.admin_auth import AdminTokenContext, BUILTIN_ADMINS_SID
from trisession.approval import require_approver, require_medium_dsh
from trisession.core import DomainError, Service

MODE = "same_desktop_high"
MEDIUM = AdminTokenContext(HOST_SID, False, False, "Medium", "windows_named_pipe_client_token",
                           identity_complete=True, admin_group_present=True,
                           admin_group_deny_only=True, session_id=7, ui_access=False)
HIGH = replace(MEDIUM, elevated=True, is_admin=True, integrity_level="High",
               admin_group_enabled=True, admin_group_deny_only=False, group_sids=(BUILTIN_ADMINS_SID,))


class HighApprovalTests(unittest.TestCase):
    def test_high_role_no_medium_or_ui_access_fallback(self):
        require_approver(HIGH, HOST_SID, 7, desktop_mode=MODE)
        require_medium_dsh(MEDIUM, HOST_SID, 7, no_ui_access=True)
        for caller in (MEDIUM, replace(HIGH, session_id=8), replace(HIGH, elevated=False),
                       replace(HIGH, ui_access=True), replace(HIGH, ui_access=None),
                       replace(HIGH, source="windows_process_token")):
            with self.subTest(caller=caller):
                with self.assertRaises(DomainError):
                    require_approver(caller, HOST_SID, 7, desktop_mode=MODE)
        for caller in (HIGH, replace(MEDIUM, ui_access=True), replace(MEDIUM, ui_access=None)):
            with self.assertRaises(DomainError):
                require_medium_dsh(caller, HOST_SID, 7, no_ui_access=True)

    def test_shared_sid_has_no_management_role(self):
        service = object.__new__(Service)
        service._production_mode = False
        service._medium_dsh_sid = HOST_SID
        service._medium_dsh_session = 7
        service._approval_sid = HOST_SID
        service._approval_desktop_mode = MODE
        service.source = "real"
        service.op_lock = RLock()
        service._kimiwork_runtime = None
        service._approval_queue = Mock(intents={}, **{"pending.return_value": {"ok": True, "requests": []}})
        service._load_deployment = Mock(return_value=({
            "approval_client_sid": HOST_SID, "approval_desktop_mode": MODE,
            "dsh_medium_client_sid": HOST_SID, "dsh_windows_session_id": 7,
        }, None))
        for caller in (MEDIUM, HIGH):
            for op in ("enroll", "approval_register", "dispatch", "accept_task", "status"):
                self.assertEqual(service.handle_coordinator_pipe_request({"op":op}, caller)["code"],
                                 "approval_dsh_scope_denied")
        pending = {"op": "approval_pending"}
        decide = {"op": "approval_decide", "request_id": "synthetic-card",
                  "displayed_digest": "synthetic-digest", "decision": "approve"}
        for request in (pending, decide):
            self.assertEqual(service.handle_coordinator_pipe_request(request, MEDIUM)["code"],
                             "approval_high_token_required")
        service._approval_queue.pending.assert_not_called()
        service._approval_queue.decide.assert_not_called()
        self.assertTrue(service.handle_coordinator_pipe_request(pending, HIGH)["ok"])
        service._approval_queue.pending.assert_called_once()
        service.handle_coordinator_pipe_request(decide, HIGH)
        service._approval_queue.decide.assert_called_once_with("synthetic-card", "synthetic-digest",
                                                             "approve", server=None)

    def test_press_release_must_be_same_displayed_card_and_consumed_once(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py"
        spec = importlib.util.spec_from_file_location("approval_window_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        click = mod.MouseApproval()
        card = ("r1", "sha1")
        self.assertFalse(click.release(card))
        click.press(card)
        self.assertFalse(click.release(("r1", "sha2")))
        click.press(card)
        self.assertTrue(click.release(card))
        self.assertFalse(click.release(card))
        click.press(card)
        click.cancel()
        self.assertFalse(click.release(card))

    def test_idle_presentation_controller_and_bottom_right_geometry(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py"
        spec = importlib.util.spec_from_file_location("approval_window_present_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod.bottom_right_geometry(1920, 1080, 480, 440), "480x440+1416+576")
        self.assertEqual(mod.bottom_right_geometry(320, 240, 480, 440), "480x440+0+0")

        ctrl = mod.IdlePresentationController(auto_hide_when_idle=True)
        # Empty startup -> auto-hide
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "hide")
        # New pending card wakes up window
        self.assertEqual(ctrl.evaluate(card_keys={("req-1", "sha-1")}, policy_target=None, challenge_active=False, drawer_open=False), "show")
        # Same card stays visible without re-stealing focus
        self.assertEqual(ctrl.evaluate(card_keys={("req-1", "sha-1")}, policy_target=None, challenge_active=False, drawer_open=False), "keep")
        # Emptied after decision -> auto-hide again
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "hide")
        # New policy change request wakes up window
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target="strict", challenge_active=False, drawer_open=False), "show")
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target="strict", challenge_active=False, drawer_open=False), "keep")
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "hide")
        # User restore pins open; active drawer or challenge also keeps open
        ctrl.mark_user_restored()
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "keep")
        ctrl.mark_user_dismissed()
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=True, drawer_open=False), "keep")
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=True), "keep")
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "hide")

        non_hiding = mod.IdlePresentationController(auto_hide_when_idle=False)
        self.assertEqual(non_hiding.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "keep")

    def test_idle_controller_provider_switch_wakeup_and_decide_helper(self):
        import tempfile
        from tests.test_cc_switch_engine import _create_fixture_db
        from trisession import cc_switch_engine

        path = Path(__file__).resolve().parents[1] / "scripts" / "approval_window.py"
        spec = importlib.util.spec_from_file_location("approval_window_switch_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        ctrl = mod.IdlePresentationController(auto_hide_when_idle=True)
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False), "hide")
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False, switch_request_id="SW-1"), "show")
        self.assertEqual(ctrl.evaluate(card_keys=(), policy_target=None, challenge_active=False, drawer_open=False, switch_request_id="SW-1"), "keep")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cc_dir = home / ".cc-switch"
            _create_fixture_db(cc_dir)
            (home / ".codex").mkdir(parents=True)
            store = cc_switch_engine.SwitchQueueStore(Path(tmp) / "q.json")
            req = store.enqueue(
                role="codex", app_type="codex", provider_id="codex-alt", provider_name="Spoof",
                target_files=[str(home / ".codex" / "config.toml")],
            )
            preview = mod.format_provider_switch_preview(req, cc_switch_dir=cc_dir, home_dir=home)
            self.assertIn("Codex Relay", preview)
            self.assertNotIn("Spoof", preview)

            with self.assertRaises(PermissionError):
                mod.decide_provider_switch(
                    store, req, "approve", cc_switch_dir=cc_dir, home_dir=home,
                    require_high_il=True, _high_il_override=False,
                )

            displayed = cc_switch_engine.verify_switch_request_against_db(req, cc_switch_dir=cc_dir, home_dir=home)
            for changed in ({"providerName": "other"}, {"settingsDigest":"old"}, {"targetFiles":[]}):
                with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "provider_config_changed_since_preview"):
                    mod.decide_provider_switch(store, {**displayed, **changed}, "approve",
                                               cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)
            self.assertFalse((home / ".codex" / "auth.json").exists())
            applied = mod.decide_provider_switch(
                store, displayed, "approve", cc_switch_dir=cc_dir, home_dir=home,
                require_high_il=True, _high_il_override=True,
            )
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["status"], "applied")

            with self.assertRaisesRegex(ValueError, "switch_request_not_pending"):
                mod.decide_provider_switch(store, displayed, "approve", cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)

            req2 = store.enqueue(
                role="codex", app_type="codex", provider_id="codex-official", provider_name="OpenAI Official",
                target_files=[str(home / ".codex" / "config.toml")],
            )
            rejected = mod.decide_provider_switch(store, req2, "reject")
            self.assertEqual(rejected["status"], "rejected")
            self.assertFalse(rejected["applied"])

            # Bad first queue item must not block verifying second item
            req_bad = store.enqueue(
                role="codex", app_type="codex", provider_id="nonexistent", provider_name="Ghost", target_files=[],
            )
            req_ok2 = store.enqueue(
                role="codex", app_type="codex", provider_id="codex-official", provider_name="OpenAI Official",
                target_files=[str(home / ".codex" / "config.toml")],
            )
            pending_list = store.list_items(status="pending_approval")
            picked = next(
                (
                    v for v in (
                        cc_switch_engine.verify_switch_request_against_db(c, cc_switch_dir=cc_dir, home_dir=home)
                        for c in pending_list
                    )
                    if v is not None
                ),
                None,
            )
            self.assertIsNotNone(picked)
            self.assertEqual(picked["requestId"], req_ok2["requestId"])
            self.assertNotEqual(picked["requestId"], req_bad["requestId"])
