import hashlib
import json
import sqlite3
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch

from tests import test_shared_task_start as fixtures
from trisession.approval import ApprovalQueue
from trisession.kimiwork_bridge import RECEIPT_TOOL, VERIFY_TOOL
from trisession.kimiwork_coordinator import KimiWorkCoordinator
from trisession.mcp_server import EndpointError
from trisession import shared_rebind


def sha(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class SessionRebindTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.SharedTaskStartTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.high, self.medium = self.fixture.high, self.fixture.medium
        self.dep = self.fixture.deployment
        self.role, self.host = "kimicode", "kimi-code-desktop"
        self.old, self.new = "fixture-old-conversation", "fixture-new-conversation"
        self.workspace = self.service.root / "original-workspace"
        self.workspace.mkdir()
        self.cfg = self.service.root / "private"
        (self.cfg / "mcp").mkdir(parents=True)
        self.proof = self.service.root / "proof-kimicode.sqlite"
        self.proof.touch()
        config = {"session_sha256": sha(self.old), "host_version": "1.5.1",
                  "connection_id": "fixture-connection", "connection_proof": "a" * 64}
        issuer = self.dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = sha(issuer["key_material"])
        self.dep.update(production_mode=True, kimicode_manual=config, service_sid="fixture-coordinator",
                        protected_config_root_raw=str(self.cfg), allowed_mcp_client_sids=[self.medium.user_sid])
        self.service._coordinator_service = True
        self.service._service_token = object()
        self.service.adapters.config_dir = self.cfg
        self.reg = self.cfg / "mcp/kimicode.json"
        self.reg.write_text(json.dumps({
            "endpointId": self.role, "hostType": self.role, "sessionKey": self.role,
            "host": self.host, "sessionId": self.old, "account": "fixture", "workspace": str(self.workspace),
            "expectedConvDigest": sha(self.old)[:12], "allowedClientSids": [self.medium.user_sid],
            "proofDb": str(self.proof),
        }), encoding="utf-8")
        with self.service.store.connect() as conn:
            conn.execute("INSERT INTO bindings (role,generation,harness,host,session_id,workspace,account,"
                         "host_version,transport,revoked_at,verified,verified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (self.role, "1", self.role, self.host, self.old, str(self.workspace), "fixture",
                          "1.5.1", "mcp-claim", "", "1", shared_rebind.utcnow()))
        self.runtime = self.runtime_again()
        self.service._manual_runtimes[self.role] = self.runtime
        for target in ("verify_protected_path", "verify_medium_dsh_layout"):
            patcher = patch("trisession.admin_auth." + target, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def runtime_again(self):
        runtime = KimiWorkCoordinator.__new__(KimiWorkCoordinator)
        runtime.service = self.service
        runtime.shared_ledger = True
        runtime.endpoint_id = self.role
        runtime.desktop_sid = self.medium.user_sid
        runtime.desktop_session = self.medium.session_id
        runtime.config = dict(self.dep["kimicode_manual"])
        runtime.queue = self.service._approval_queue
        runtime.ledger = Mock(paired_request=Mock(return_value=None))
        return runtime

    def issue(self, token=None):
        return self.service.handle_coordinator_pipe_request({"op": "rebind_session", "role": self.role}, token or self.high)

    def hook(self, session, args, *, tool=VERIFY_TOOL, op="kimiwork_verify_binding", **updates):
        return self.service.handle_coordinator_pipe_request({
            "op": op, "endpoint_id": self.role, "session_id": session, "host_call_id": "tool-1",
            "host_cwd": str(self.workspace), "tool_name": tool, "tool_args": args, **updates,
        }, self.medium)

    def capture(self, session, challenge, **updates):
        return self.hook(session, {"teamup_rebind_challenge": challenge}, **updates)

    def card(self):
        with patch("trisession.admin_auth.active_console_session_id", return_value=self.high.session_id):
            return self.service.handle_coordinator_pipe_request({"op": "approval_pending"}, self.high)["requests"][0]

    def locked_attempt(self):
        self.service.store.record("fixture", rows={"attempts": {
            "task_id": "T-fixture", "role": self.role, "attempt_no": "1",
            "state": "claimed", "write_state": "writing", "stop_state": "",
        }})

    def test_challenge_commit_updates_only_live_epoch_and_rejects_old_gui_and_credentials(self):
        old_server = self.runtime.server(self.medium)
        old_credentials = self.runtime.credentials()
        self.runtime._register_initial_connection(old_server)
        self.assertFalse(self.issue(self.medium)["ok"])
        challenge = self.issue()
        self.assertTrue(challenge["ok"], challenge)
        self.assertFalse(self.capture(self.old, challenge["challenge"])["ok"])
        self.assertFalse(self.capture(self.new, challenge["challenge"], host_cwd=str(self.service.root))["ok"])
        self.assertTrue(self.capture(self.new, challenge["challenge"])["ok"])
        self.assertFalse(self.capture("other-session", challenge["challenge"])["ok"])
        self.assertEqual(self.service.binding(self.role)["session_id"], self.old)
        card = self.card()
        self.assertEqual(card["rebind"]["newSession"], self.new)
        self.assertFalse(self.fixture.decide(card, token=self.medium)["ok"])
        self.assertFalse(self.fixture.decide({**card, "displayedDigest": "0" * 64})["ok"])
        self.assertEqual(self.fixture.decide(card)["state"], "committed")
        self.assertEqual(self.fixture.decide(card)["state"], "committed")
        self.assertEqual(self.service.binding(self.role)["generation"], "2")
        self.assertEqual(json.loads(self.reg.read_bytes())["sessionId"], self.old)

        # Recreate the runtime with unchanged installation configuration.
        runtime = self.runtime_again()
        self.service._manual_runtimes[self.role] = runtime
        new_server = runtime.server(self.medium)
        self.assertEqual(new_server.endpoint["sessionId"], self.new)
        self.assertEqual(new_server.expected_conv_digest, sha(self.new)[:12])
        runtime._register_initial_connection(new_server)
        new_creds = runtime.credentials()
        self.assertNotEqual(new_creds, old_credentials)
        ApprovalQueue.connection(new_server, new_creds["connection_id"], new_creds["connection_proof"], "2")
        with self.assertRaises(EndpointError):
            ApprovalQueue.connection(new_server, old_credentials["connection_id"], old_credentials["connection_proof"], "2")
        args = {"intent_id": "f" * 64}
        self.assertFalse(self.hook(self.old, args, tool=RECEIPT_TOOL, op="kimiwork_receipt")["ok"])
        self.assertTrue(self.hook(self.new, args, tool=RECEIPT_TOOL, op="kimiwork_receipt")["ok"])

    def test_claimed_attempt_blocks_issue_and_late_claim_blocks_commit(self):
        request = self.issue()
        self.assertTrue(self.capture(self.new, request["challenge"])["ok"])
        card = self.card()
        self.locked_attempt()
        self.assertEqual(self.issue()["code"], "rebind_write_locked")
        self.assertEqual(self.fixture.decide(card)["code"], "rebind_write_locked")
        self.assertEqual(self.service.binding(self.role)["session_id"], self.old)

    def test_active_sealed_attempt_blocks_rebind_but_terminal_history_is_retained(self):
        active = self.fixture.propose()
        self.assertEqual(active["state"], "pending")
        task = self.fixture.decide(self.fixture.card())["taskId"]
        request = self.issue()
        self.assertTrue(self.capture(self.new, request["challenge"])["ok"])
        card = self.card()
        self.service.store.record("fixture", rows={"attempts": {
            "task_id": task, "role": self.role, "attempt_no": "1",
            "state": "manual_awaiting_claim", "write_state": "not_delivered",
        }})
        self.assertEqual(self.issue()["code"], "rebind_active_attempt")
        self.assertEqual(self.fixture.decide(card)["code"], "rebind_active_attempt")
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='cancelled' WHERE task_id=?", (task,))
        self.assertEqual(self.fixture.decide(card)["state"], "committed")
        self.assertEqual(self.service.store.rows("attempts", task_id=task, role=self.role)[0]["state"],
                         "manual_awaiting_claim")

    def test_expiry_prevents_challenge_replay(self):
        request = self.issue()
        with patch("trisession.shared_rebind.time.time", return_value=request["expiresAt"] + 1):
            self.assertEqual(self.capture(self.new, request["challenge"])["code"], "rebind_proof_invalid")
        self.assertEqual(self.service.binding(self.role)["generation"], "1")

    def test_failure_after_consumer_rolls_back_session_and_approval(self):
        request = self.issue()
        self.assertTrue(self.capture(self.new, request["challenge"])["ok"])
        card = self.card()
        record = self.service.store.record

        def fail_after_apply(*args, **kwargs):
            consume = kwargs.get("after_apply")
            def broken(conn):
                consume(conn)
                raise sqlite3.OperationalError("fixture rollback")
            return record(*args, **{**kwargs, "after_apply": broken})

        with patch.object(self.service.store, "record", side_effect=fail_after_apply):
            self.assertFalse(self.fixture.decide(card)["ok"])
        self.assertEqual(self.service.binding(self.role)["session_id"], self.old)
        self.assertEqual(self.fixture.decide(card, decision="status")["state"], "pending")

    def test_auto_endpoint_without_trusted_rebind_is_denied(self):
        for role in ("dsh", "opencode", "codex"):
            response = self.service.handle_coordinator_pipe_request({"op": "rebind_session", "role": role}, self.high)
            self.assertEqual(response["code"], "rebind_endpoint_unavailable")

    def test_draft_status_is_visible_only_to_current_originating_desktop(self):
        request = {"op": "task_draft_status", "request_id": self.fixture.draft["request_id"]}
        self.assertEqual(self.service.handle_coordinator_pipe_request(request, self.medium)["code"], "task_draft_not_found")
        self.assertEqual(self.fixture.propose()["state"], "pending")
        self.assertEqual(self.service.handle_coordinator_pipe_request(request, self.medium)["state"], "pending")
        self.assertFalse(self.service.handle_coordinator_pipe_request(request, self.high)["ok"])
        self.service._current_desktop_session.return_value = 6
        self.assertEqual(self.service.handle_coordinator_pipe_request(request, replace(self.medium, session_id=6))["code"],
                         "task_draft_not_found")
