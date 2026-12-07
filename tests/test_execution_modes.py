"""Dispatch preferences require the route authorized by the High IL start card."""
import json
import time
import unittest
from unittest.mock import patch

from trisession import shared_task_start as start
from trisession.core import DomainError


class ExecutionModeTests(unittest.TestCase):
    def setUp(self):
        from tests.test_shared_task_start import SharedTaskStartTests

        self.fixture = SharedTaskStartTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.service = self.fixture.service
        self.service._headless_runner_roles = ("dsh",)
        self.service._headless_runner_live = {"dsh": time.monotonic()}
        with self.service.store.connect() as conn:
            conn.execute(
                "INSERT INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,"
                "verified,verified_at,evidence_json) VALUES ('dsh','1','mcp-claim','','dsh',"
                "'dsh-desktop','dsh-fixture-session','1',?,?)",
                (start.utcnow(), json.dumps({"method": "tls13-pinned-dsh-health"})),
            )
        self.plan = {"codex": "Review", "dsh": "Write marker"}

    def request(self, suffix, mode):
        return {**self.fixture.draft, "plan": self.plan, "request_id": "start-" + suffix * 32,
                "executionModes": {"dsh": mode}}

    def propose(self, request):
        return self.service.handle_coordinator_pipe_request(request, self.fixture.medium)

    def test_omitted_mode_freezes_default_on_the_displayed_card(self):
        request = self.request("d", "cli")
        del request["executionModes"]
        self.assertEqual(self.propose(request)["state"], "pending")
        card = self.fixture.card(request["request_id"])
        self.assertEqual(start.frozen_execution_modes(card), {"dsh": "cli"})
        self.service._headless_runner_roles = ()
        self.assertEqual(self.propose(request)["state"], "pending")
        replayed = self.fixture.card(request["request_id"])
        self.assertEqual(replayed["displayedDigest"], card["displayedDigest"])
        self.assertEqual(start.frozen_execution_modes(replayed), {"dsh": "cli"})

    def test_effort_only_zcode_approval_freezes_verified_runner_model(self):
        self.service._headless_zcode_pin = {"fixture": True}
        self.service._headless_runner_roles = ("zcode",)
        self.service._headless_runner_live["zcode"] = time.monotonic()
        self.service._headless_model_catalogs = {
            "zcode": (time.monotonic(), frozenset({"pinned-model"}),
                      {"pinned-model": frozenset({"low", "max"})}, "d" * 64),
        }
        with self.service.store.connect() as conn:
            conn.execute(
                "INSERT INTO bindings(role,generation,verified,verified_at,session_id) "
                "VALUES ('zcode','1','1',?,'fixture-session')", (start.utcnow(),),
            )
        request = {**self.fixture.draft, "plan": {"codex": "Review", "zcode": "Write marker"},
                   "baseCommit": "a" * 40, "exclusivePaths": {"zcode": ["marker.py"]},
                   "executionModes": {"zcode": "cli"}, "modelOverrides": {"zcode": "pinned-model"}}
        self.fixture.deployment["attempt_worktree"] = {"pilot_base": "a" * 40}
        with patch.object(self.service, "_zcode_registered", return_value=True):
            self.assertEqual(self.propose(request)["code"], "bad_model_override")
            self.assertEqual(self.propose({**request, "effortOverrides": {"zcode": "ultra"}})["code"], "bad_effort_override")
            request["effortOverrides"] = {"zcode": "max"}
            self.assertEqual(self.propose(request)["state"], "pending")
            card = self.fixture.card(request["request_id"])
        self.assertEqual(card["draft"]["modelOverrides"], {"zcode": "pinned-model"})
        self.assertEqual(card["draft"]["effortOverrides"], {"zcode": "max"})
        self.assertEqual(card["zcodeSelectionDigest"], "d" * 64)

    def test_native_evidence_cannot_be_replaced_by_cli_heartbeat(self):
        self.assertEqual(start.execution_capabilities(self.service, "dsh", "auto"),
                         {"desktopReady": True, "cliReady": True})
        with self.service.store.connect() as conn:
            conn.execute("UPDATE bindings SET evidence_json=? WHERE role='dsh'",
                         (json.dumps({"method": "protected-desktop-cli-broker"}),))
        self.assertEqual(start.execution_capabilities(self.service, "dsh", "auto"),
                         {"desktopReady": False, "cliReady": True})
        self.assertEqual(self.propose(self.request("d", "desktop"))["code"], "desktop_execution_unavailable")
        self.assertEqual(self.propose(self.request("d", "cli"))["state"], "pending")

    def test_strict_and_desktop_cli_model_overrides_cannot_be_substituted(self):
        for draft, policy, code in (
            ({"executionModes": {"dsh": "cli"}}, "strict", "cli_execution_unavailable"),
            ({"executionModes": {"dsh": "desktop"}, "modelOverrides": {"dsh": "p/m"}},
             "auto", "bad_execution_mode"),
            ({"executionModes": {"dsh": "cli", "kimiwork": "cli"}}, "auto", "bad_execution_mode"),
            ({"executionModes": {}}, "auto", "bad_execution_mode"),
            ({"executionModes": {"dsh": "guess"}}, "auto", "bad_execution_mode"),
        ):
            with self.subTest(draft=draft, policy=policy), self.assertRaises(DomainError) as failure:
                start._check_execution_modes(self.service, draft, ("dsh",), policy)
            self.assertEqual(failure.exception.code, code)
        self.service._headless_runner_roles = ()
        self.assertEqual(self.propose(self.request("d", "cli"))["code"], "cli_execution_unavailable")

    def test_replay_cannot_change_card_and_queued_promotion_keeps_authorized_route(self):
        active_card = self.fixture._submit_draft("c", plan=self.plan)
        active = self.fixture.decide(active_card)["taskId"]
        desktop = self.request("d", "desktop")
        self.assertEqual(self.fixture._legacy_propose(desktop)["state"], "pending")
        card = self.fixture.card(desktop["request_id"])
        self.assertEqual(card["draft"]["executionModes"], {"dsh": "desktop"})
        self.assertEqual(self.propose(self.request("d", "cli"))["code"], "task_draft_changed")

        future = self.request("e", "cli")
        self.assertEqual(self.fixture._legacy_propose(future)["state"], "pending")
        cli_card = self.fixture.card(future["request_id"])
        self.assertFalse(self.fixture.decide(card, displayed_digest=cli_card["displayedDigest"])["ok"])
        self.assertEqual(self.fixture._seed_legacy_approval(card)["state"], "queued")
        self.assertEqual(self.propose(desktop)["state"], "queued")

        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
        start.advance(self.service, self.fixture.deployment)
        promoted = self.fixture._draft_status(card)
        self.assertEqual(promoted["state"], "committed")
        with self.service.store.connect() as conn:
            saved = start.approved_card(conn, promoted["taskId"])
            self.assertEqual(saved["displayedDigest"], card["displayedDigest"])
            self.assertEqual(saved["draft"]["executionModes"], {"dsh": "desktop"})
        self.assertEqual(self.propose(desktop)["taskId"], promoted["taskId"])
        self.assertEqual(len(self.service.store.rows("tasks")), 2)

    def test_scheduler_uses_only_the_approved_route_even_if_both_modes_are_ready(self):
        base = "a" * 40
        self.fixture.deployment["attempt_worktree"] = {"pilot_base": base}
        for suffix, mode in (("d", "desktop"), ("e", "cli")):
            with self.subTest(mode=mode):
                request = {**self.request(suffix, mode), "baseCommit": base}
                self.assertEqual(self.propose(request)["state"], "pending")
                task_id = self.fixture.decide(self.fixture.card(request["request_id"]))["taskId"]
                with self.service.store.connect() as conn:
                    conn.execute("UPDATE branches SET current_attempt='1' WHERE task_id=? AND role='codex'",
                                 (task_id,))
                with patch.object(self.service, "_execute_shared_pilot_step", return_value={"ok": True}) as step:
                    start.advance(self.service, self.fixture.deployment)
                step.assert_called_once()
                req = step.call_args.args[0]
                self.assertEqual(req["action"], "dispatch")
                self.assertEqual(req["payload"]["roles"], ["dsh"])
                self.assertEqual(req["payload"]["isolated_retry"].get("manual_wake", False), mode == "cli")
                with self.service.store.connect() as conn:
                    conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (task_id,))

    def test_queue_does_not_start_in_a_different_native_session(self):
        active = self.fixture.decide(self.fixture._submit_draft("c", plan=self.plan))["taskId"]
        request = self.request("d", "desktop")
        self.assertEqual(self.fixture._legacy_propose(request)["state"], "pending")
        card = self.fixture.card(request["request_id"])
        self.assertEqual(self.fixture._seed_legacy_approval(card)["state"], "queued")
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
            conn.execute("UPDATE bindings SET session_id='replacement',generation='2' WHERE role='dsh'")
        with patch.object(self.service, "_execute_shared_pilot_step") as step:
            start.advance(self.service, self.fixture.deployment)
            step.assert_not_called()
        self.assertEqual(self.fixture._draft_status(card)["state"], "stale")
        self.assertEqual(len(self.service.store.rows("tasks")), 1)

    def test_loss_of_desktop_binding_after_approval_holds_despite_live_cli(self):
        request = self.request("f", "desktop")
        self.assertEqual(self.propose(request)["state"], "pending")
        task_id = self.fixture.decide(self.fixture.card(request["request_id"]))["taskId"]
        with self.service.store.connect() as conn:
            conn.execute("UPDATE branches SET current_attempt='1' WHERE task_id=? AND role='codex'", (task_id,))
            conn.execute("UPDATE bindings SET evidence_json=? WHERE role='dsh'",
                         (json.dumps({"method": "protected-desktop-cli-broker"}),))
        with patch.object(self.service, "_execute_shared_pilot_step") as step:
            start.advance(self.service, self.fixture.deployment)
            step.assert_not_called()
        branch = self.service.branch(task_id, "dsh")
        self.assertEqual(branch["current_attempt"], "0")
        self.assertEqual(branch["blocker"], "dsh_desktop_execution_unavailable")
