"""Test the same-desktop authorization split and mouse-only decision binding."""
from dataclasses import replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import RLock
import unittest
from unittest.mock import Mock, patch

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
    def teamup_fixture(self):
        from test_shared_task_start import SharedTaskStartTests

        fixture = SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.deployment["attempt_worktree"] = {"pilot_base": "a" * 40}
        return fixture

    def test_blueprint_card_revision_and_cross_order_replay(self):
        from trisession.core import digest
        from trisession.lead_router import compute_blueprint_digest
        from scripts.approval_window import submit_task_draft

        fx = self.teamup_fixture()
        active = fx.decide(fx._submit_draft("a"))["taskId"]
        draft = dict(fx.draft, request_id="start-" + "b" * 32, projectId="proj-default", blueprintId="bp-a",
                     revision=1, expectedRevision=1, leadRole="codex", baseCommit="a" * 40,
                     plan={"codex": "汇总", "dsh": "实现"}, exclusivePaths={"dsh": ["proof.md"]},
                     modelOverrides={}, workflow={"strategyId": "dual", "complexityTier": "L0",
                     "maxReviewRounds": 2, "gates": dict(gate1=True, gate2=False, gate3=True, gate4=True)})
        draft["blueprintDigest"] = compute_blueprint_digest({**draft, **draft["workflow"]})
        fx.draft = draft
        register = {key: draft[key] for key in ("projectId", "blueprintId", "revision", "blueprintDigest")}
        register.update(op="register_blueprint_revision", expectedRevision=0)
        send = fx.service.handle_coordinator_pipe_request
        self.assertEqual(fx.propose()["code"], "blueprint_revision_conflict")
        self.assertTrue(send(register, fx.medium)["ok"])
        self.assertTrue(send(register, fx.medium)["ok"])
        callback = lambda op, **kw: fx._legacy_propose(dict(kw, op=op))
        wire = {key: value for key, value in draft.items() if key != "op"}
        self.assertEqual(submit_task_draft(callback, json.dumps(wire).encode())["state"], "pending")
        card = fx.card()
        self.assertEqual(card["argsSha"], digest(wire))
        self.assertEqual(card["displayedDigest"], digest({k: v for k, v in card.items() if k != "displayedDigest"}))
        self.assertEqual(len({card["argsSha"], card["displayedDigest"], draft["blueprintDigest"]}), 3)
        self.assertEqual(send(dict(draft, request_id="start-" + "d" * 32), fx.medium)["code"], "blueprint_revision_conflict")
        self.assertEqual(send(dict(draft, plan={"codex": "汇总", "dsh": "其他权限"}), fx.medium)["code"], "blueprint_revision_conflict")
        self.assertEqual(fx._seed_legacy_approval(card)["state"], "queued")
        next_draft = dict(draft, revision=2, expectedRevision=2)
        next_sha = compute_blueprint_digest({**next_draft, **next_draft["workflow"]})
        next_reg = dict(register, revision=2, expectedRevision=1, blueprintDigest=next_sha)
        self.assertTrue(send(next_reg, fx.medium)["ok"])
        self.assertEqual(fx.decide(card)["state"], "stale")
        self.assertEqual(send(register, fx.medium)["code"], "blueprint_revision_conflict")
        self.assertEqual(fx.propose()["code"], "blueprint_revision_conflict")
        with fx.service.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM shared_task_queue").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT task_id FROM tasks").fetchone()[0], active)

    def test_antigravity_summary_skips_codex_reader_and_rechecks_generations(self):
        from trisession import shared_task_start as start

        fx = self.teamup_fixture()
        service = fx.service
        fx.draft.update(leadRole="antigravity", plan={"codex": "只读审查", "antigravity": "汇总", "dsh": "执行"})
        self.assertEqual(fx.propose()["code"], "controller_binding_required")
        issuer = fx.deployment["trusted_issuers"]["shared-setup"]
        issuer["allowed_roles"].append("antigravity")
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        with service.store.connect() as conn:
            conn.execute("INSERT INTO bindings(role,generation,transport,verified,revoked_at,harness,host,session_id) "
                         "VALUES ('antigravity','8','mcp-claim','1','','antigravity','agy','session-a')")
        switched = service.handle_coordinator_pipe_request(
            {"op": "approval_switch_controller", "expected_role": "codex", "expected_generation": 1,
             "new_role": "antigravity"}, fx.high)
        self.assertEqual(switched.get("generation"), 2, switched)
        self.assertTrue(fx.propose()["ok"])
        card = fx.card()
        scopes = {row["participant"]: row["write_scope"] for row in card["draft"]["plan"]}
        self.assertEqual(scopes, {"antigravity": "scope:merge", "codex": "scope:readonly", "dsh": "scope:branch"})
        decision = fx.decide(card)
        self.assertEqual(decision.get("state"), "committed", decision)
        task = decision["taskId"]
        with service.store.connect() as conn:
            roles, _ = start._require_approved_plan(conn, service, fx.deployment, task)
            self.assertEqual(roles, ("dsh",))
            self.assertEqual(start.approved_card(conn, task)["bindingGeneration"], "8")
            with self.assertRaises(DomainError):
                start.require_policy(conn, service, task, "codex", "trisession_claim_task", 1)
        with patch.object(service, "_execute_shared_pilot_step", return_value={"ok": True}) as step:
            start.advance(service, fx.deployment)
            self.assertEqual(step.call_args.args[0]["payload"]["roles"], ["antigravity"])
        with service.store.connect() as conn:
            conn.execute("UPDATE bindings SET generation='9' WHERE role='antigravity'")
            with self.assertRaises(DomainError):
                start._require_approved_plan(conn, service, fx.deployment, task)
            conn.execute("UPDATE bindings SET generation='8' WHERE role='antigravity'")
            conn.execute("UPDATE control_state SET control_role='codex',generation=3 WHERE id=1")
            conn.execute("UPDATE control_state SET control_role='antigravity',generation=4 WHERE id=1")
            with self.assertRaises(DomainError):
                start._require_approved_plan(conn, service, fx.deployment, task)
        self.assertEqual(fx.propose()["code"], "stale")

    def test_invalid_lead_and_hard_gate_rejected(self):
        from trisession import shared_task_start as start

        fx = self.teamup_fixture()
        for bad in ("", "unknown", None, True, []):
            with self.subTest(bad=bad):
                fx.draft["leadRole"] = bad
                self.assertEqual(fx.propose()["code"], "bad_task_draft")
        for gate in ("gate1", "gate4"):
            gates = dict.fromkeys(("gate1", "gate2", "gate3", "gate4"), True)
            gates[gate] = False
            bp = dict(projectId="p", blueprintId="b", blueprintDigest="a" * 64, revision=1, expectedRevision=1,
                      baseCommit="a" * 40, workflow=dict(strategyId="dual", complexityTier="L1", maxReviewRounds=2, gates=gates))
            with self.assertRaisesRegex(DomainError, "草案"):
                start._blueprint_fields(bp, {}, {})

    def test_previous_controller_generation_cannot_promote_or_reapprove(self):
        from trisession import shared_task_start as start
        from trisession.core import digest

        fx = self.teamup_fixture()
        service = fx.service
        active = fx.decide(fx._submit_draft("a"))["taskId"]
        queued = fx._submit_legacy_draft("b")
        pending = fx._submit_legacy_draft("c")
        self.assertEqual(queued["argsSha"], digest(queued["draft"]))
        self.assertNotIn("requestArgs", queued)
        self.assertEqual(fx._seed_legacy_approval(queued)["state"], "queued")
        with service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
            conn.execute("UPDATE control_state SET control_role='antigravity',generation=2 WHERE id=1")
            conn.execute("UPDATE control_state SET control_role='codex',generation=3 WHERE id=1")
        self.assertEqual(fx.propose()["code"], "stale")
        self.assertEqual(fx.decide(pending)["code"], "stale")
        start.advance(service, fx.deployment)
        self.assertEqual(fx._draft_status(queued)["state"], "stale")
        self.assertEqual(len(service.store.rows("tasks")), 1)

    def test_model_overrides_require_fresh_runner_catalog_and_worker_scope(self):
        from trisession import headless_coordinator
        from trisession.shared_task_start import set_approval_policy

        fx = self.teamup_fixture()
        fx.draft.update(leadRole="codex", plan={"codex": "汇总", "dsh": "执行"})
        fx.service._headless_runner_roles = ("codex", "dsh")
        with (
            patch.object(headless_coordinator, "registered_models", return_value={"p/model"}),
            patch.object(headless_coordinator, "registered_model_efforts", return_value={"p/model": {"max", "low"}}),
        ):
            for target, model in (("dsh", "-m"), ("dsh", "other/model"), ("codex", "p/model")):
                fx.draft["modelOverrides"] = {target: model}
                self.assertEqual(fx.propose()["code"], "bad_model_override")
            fx.draft["modelOverrides"] = {"dsh": "p/model"}
            for bad in ("high", "max\n-c unsafe=true", 1):
                fx.draft["effortOverrides"] = {"dsh": bad}
                self.assertEqual(fx.propose()["code"], "bad_effort_override")
            fx.draft["effortOverrides"] = {"dsh": "max"}
            with fx.service.store.connect() as conn:
                set_approval_policy(conn, "strict")
            self.assertEqual(fx.propose()["code"], "bad_model_override")
            with fx.service.store.connect() as conn:
                set_approval_policy(conn, "auto")
            self.assertTrue(fx.propose()["ok"])
            card = fx.card()
            self.assertEqual(card["draft"]["modelOverrides"], {"dsh": "p/model"})
            self.assertEqual(card["draft"]["effortOverrides"], {"dsh": "max"})
            committed = fx.decide(card)
            self.assertEqual(committed["state"], "committed")
            from trisession.shared_task_start import approved_card
            from trisession.core import digest

            # Rehashing modified display material cannot replace the High-approved digest.
            with fx.service.store.connect() as conn:
                card["draft"]["effortOverrides"] = {"dsh": "low"}
                card["displayedDigest"] = digest({k: v for k, v in card.items() if k != "displayedDigest"})
                conn.execute("UPDATE shared_task_drafts SET card_json=? WHERE task_id=?",
                             (json.dumps(card), committed["taskId"]))
                with self.assertRaises(DomainError):
                    approved_card(conn, committed["taskId"])
                conn.execute("DELETE FROM task_preauthorizations WHERE task_id=?", (committed["taskId"],))
                with self.assertRaises(DomainError):
                    approved_card(conn, committed["taskId"])

    @unittest.skipUnless(os.name == "nt", "requires Windows console detachment")
    def test_detached_approval_polls_after_optional_switch_initialization_fails(self):
        # A child can detach its real Windows console without affecting the test runner.
        code = """
from contextlib import nullcontext
import os
from pathlib import Path
import sys
from unittest.mock import patch
from scripts import approval_window as window
from trisession import windows_approval

class BrokenStderr:
    closed = False
    def write(self, text):
        raise OSError("invalid console handle")
    def flush(self):
        raise OSError("invalid console handle")
    def close(self):
        self.closed = True
        raise OSError("invalid console handle")

def poll(call, **kwargs):
    assert original.closed
    assert sys.stderr is sys.__stderr__ and sys.stderr.name == os.devnull
    assert sys.stdout is sys.__stdout__ and sys.stdout.name == os.devnull
    assert sys.stdin is sys.__stdin__ and sys.stdin.name == os.devnull
    assert kwargs["provider_switch_store"] is None
    assert kwargs["registration_path"] == Path("fixture/approval-window.json")
    assert kwargs["require_protected_registration"] is True
    assert call("approval_pending") == {"ok": True, "requests": []}
    return 0

original = BrokenStderr()
sys.stderr = sys.__stderr__ = original
sys.argv = ["approval_window.py", "--config-dir", "fixture", "window",
            "--detach-console", "--same-desktop-high"]
descriptor = {"deployment_id": "DEP-SIX-PROD-fixture", "coordinator_pipe": "fixture",
              "pipe_io_timeout_sec": 3, "service_sid": "fixture", "service_sid_mode": "token_user"}
with (
    patch.object(window, "load_coordinator_client", return_value=descriptor),
    patch.object(window, "verify_protected_path", return_value=True),
    patch.object(windows_approval, "protect_high_window") as protect,
    patch.object(window, "call_admin_pipe", return_value={"ok": True, "requests": []}) as pipe,
    patch.object(window, "run_window", side_effect=poll),
):
    first, second = "desktop_profile_io", "reconcile_incomplete_switches"
    for name, error in ((first, OSError("token failed")), (second, TypeError("settings failed")),
                        ("SwitchQueueStore", RuntimeError("queue failed"))):
        # Start each time with the same failing streams, even after FreeConsole.
        original = BrokenStderr()
        if not isinstance(sys.stderr, BrokenStderr):
            sys.stderr.close()
        sys.stderr = sys.__stderr__ = original
        with (
            patch.object(window.cc_switch_engine, first, nullcontext),
            patch.object(window.cc_switch_engine, second),
            patch.object(window.cc_switch_engine, name, side_effect=error) as failed,
        ):
            assert window.main() == 0
            failed.assert_called_once()
    assert pipe.call_count == 3 and protect.call_count == 3
"""
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                                cwd=Path(__file__).resolve().parents[1], startupinfo=startup,
                                creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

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
