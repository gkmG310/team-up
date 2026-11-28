"""Isolated DSH approval policy, with Windows identities and host readback as fixtures."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import test_mcp as mcp_fixture
from trisession.admin_auth import AdminTokenContext
from trisession.approval import ApprovalQueue
from trisession.core import DomainError, digest
from trisession.mcp_server import ToolServer, handle_message

HOST_SID = "S-1-5-21-1000-1000-1000-1001"
APPROVER_SID = "S-1-5-21-1000-1000-1000-1002"
ADMIN_SID = "S-1-5-21-1000-1000-1000-500"
CONNECTION = "approval-fixture"
CREDENTIAL = "a" * 64
CLAIM = "trisession_claim_task"
SUBMIT = "trisession_submit_result"
LIST = "trisession_list_tasks"
INBOX = "trisession_read_inbox"


class DshApprovalPolicyTests(unittest.TestCase):
    def test_shared_message_auto_proof_is_scoped_and_idempotent(self):
        requested = self.request(CLAIM, "claim-before-message")
        self.assertEqual(self.approve(requested["requestId"])["state"], "approved")
        claim = self.dispatch(CLAIM, self.args, self.status(requested["requestId"]))
        self.assertTrue(claim["ok"], claim)
        self.service._shared_ledger_test = True
        self.addCleanup(setattr, self.service, "_shared_ledger_test", False)
        with self.service.store.connect() as db:
            self.service._ensure_control_tables(db)
        args = {"taskId": self.task, "toRole": "codex", "kind": "question", "body": "same"}
        with patch.object(self.service, "_approval_deployment_matches", return_value=True):
            before = self.counts()
            bad_target = self.request("trisession_send_message", "bad-target", {**args, "toRole": "missing"})
            self.assertFalse(bad_target["ok"])
            self.assertEqual(self.counts(), before)
            first = self.request("trisession_send_message", "send-a", args)
            self.assertEqual(first.get("state"), "issued", first)
            self.assertEqual(self.call("approval_pending", self.approver)["requests"], [])
            def deliver(ticket, body=args):
                return self.call("send_mcp_message", self.host, **self.connection,
                                 tool_name="trisession_send_message", tool_args=body,
                                 proof_nonce=ticket.get("proofNonce", ""),
                                 approval_request_id=ticket["requestId"])
            one = deliver(first)
            self.assertTrue(one["ok"], one)
            replay = self.request("trisession_send_message", "send-a", args)
            self.assertEqual(replay.get("state"), "committed", replay)
            self.assertEqual(self.status(first["requestId"])["state"], "committed")
            server = self.service._approval_queue.intents[first["requestId"]].server
            readback = ApprovalQueue.read_committed_business_receipt(
                server, request_id=first["requestId"], connection_id=CONNECTION, connection_proof=CREDENTIAL,
                generation=str(self.service.binding("dsh")["generation"]), task_id=self.task, attempt=1,
                host_call_id="send-a", tool="trisession_send_message", args_sha=digest(args))
            self.assertEqual(readback["receipt_id"], replay["receiptId"])
            self.assertFalse(deliver(first)["ok"])
            changed = self.request("trisession_send_message", "send-a", {**args, "body": "changed"})
            self.assertFalse(changed["ok"])
            second = self.request("trisession_send_message", "send-b", args)
            self.assertEqual(second.get("state"), "issued", second)
            self.assertTrue(deliver(second)["ok"])
            self.assertEqual(len(self.service.store.rows("messages", task_id=self.task)), 2)
            with closing(sqlite3.connect(self.proofs)) as db:
                rows = db.execute("SELECT approval_mode, used, approval_receipt_id FROM proofs "
                                  "WHERE tool_name='trisession_send_message'").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(mode == "hook_message" and used == 1 and receipt.startswith("M-")
                                for mode, used, receipt in rows))
            with self.service.store.connect() as db:
                db.execute("UPDATE bindings SET generation=CAST(generation AS INTEGER)+1 WHERE role='codex'")
            self.assertFalse(self.status(first["requestId"])["ok"])
            self.assertEqual(len(self.service.store.rows("messages", task_id=self.task)), 2)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        config = self.root / "config"
        workspace = self.root / "fixture-workspace"
        workspace.mkdir()
        self.proofs = self.root / "approval.sqlite3"
        self.proofs.touch()
        scope = patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"})
        scope.start()
        self.addCleanup(scope.stop)
        acl = patch("trisession.admin_auth.verify_protected_path", return_value=True)
        acl.start()
        self.addCleanup(acl.stop)
        self.service, self.grant = mcp_fixture.McpNativeRegistrationTest._init_real_deployment(
            self, self.root / "state", config, approval_client_sid=APPROVER_SID,
            mcp_client_sids=[HOST_SID],
        )
        self.host = self.token(HOST_SID)
        self.approver = self.token(APPROVER_SID)
        self.admin = self.token(ADMIN_SID, admin=True)
        self.connection = {"endpoint_id": "dsh", "connection_id": CONNECTION, "connection_proof": CREDENTIAL}
        (config / "mcp").mkdir()
        (config / "mcp/dsh.json").write_text(json.dumps({
            "endpointId": "dsh", "hostType": "dsh", "sessionKey": "dsh",
            "sessionId": "fixture-dsh", "host": "dsh-desktop", "workspace": str(workspace),
            "roots": [str(self.root)], "allowedClientSids": [HOST_SID],
            "proofDb": str(self.proofs),
        }), encoding="utf-8")
        for role, session, transport in (("codex", "fixture-codex", "self"),
                                         ("dsh", "fixture-dsh", "mcp-claim")):
            host = role + "-desktop"
            self.service.set_operation_grant(self.grant("bind"))
            self.service.bind(
                role=role, host=host, session_id=session, account="fixture",
                workspace=str(workspace), host_version="fixture", transport=transport, harness=role,
                verified=True, evidence={"method": "fixture", "host": host, "session_id": session,
                                         "host_version": "fixture",
                                         "checked_at": datetime.now(timezone.utc).isoformat()},
            )
        self.service.set_operation_grant(self.grant("create_task"))
        self.task = self.service.create_task(title="isolated approval fixture", plan=[
            {"participant": "codex", "harness": "codex", "session": "codex",
             "task_role": "control", "write_scope": "scope:merge"},
            {"participant": "dsh", "harness": "dsh", "session": "dsh",
             "task_role": "execute", "write_scope": "scope:branch"},
        ])["task"]["task_id"]

        def delivered(_harness, _key, envelope):
            return {"state": "delivered", "delivery_id": envelope["delivery_id"],
                    "receipt": {key: envelope[key] for key in ("delivery_id", "host", "session_id")}}

        self.service.set_operation_grant(self.grant("dispatch", self.task))
        with patch.object(self.service.adapters, "probe", return_value=[]), patch.object(
            self.service.adapters, "deliver", side_effect=delivered,
        ):
            self.assertTrue(self.service.dispatch(task_id=self.task, roles=["dsh"])["ok"])
        self.args = {"taskId": self.task}
        fields = {"endpoint_id": "dsh", "connection_id": CONNECTION,
                  "credential_sha": hashlib.sha256(CREDENTIAL.encode()).hexdigest()}
        self.assertFalse(self.call("approval_register", self.host, **fields)["ok"])
        result = self.call("approval_register", self.admin, **fields)
        self.assertTrue(result["ok"], result)

    @staticmethod
    def token(sid, *, admin=False):
        return AdminTokenContext(sid, admin, admin, "High" if admin else "Medium",
                                 "windows_named_pipe_client_token", identity_complete=True,
                                 admin_group_present=admin)

    def call(self, op, caller, **fields):
        return self.service.handle_coordinator_pipe_request({"op": op, **fields}, caller)

    def request(self, tool, call_id, args=None, **credentials):
        result = self.call("approval_request", self.host, **{**self.connection, **credentials},
                           tool_name=tool, tool_args=self.args if args is None else args, host_call_id=call_id)
        return result

    def status(self, request_id, cancel=False, **credentials):
        return self.call("approval_status", self.host, **{**self.connection, **credentials},
                         request_id=request_id, cancel=cancel)

    def approve(self, request_id, decision="approve"):
        cards = self.call("approval_pending", self.approver)["requests"]
        card = next(item for item in cards if item["requestId"] == request_id)
        return self.call("approval_decide", self.approver, request_id=request_id,
                         displayed_digest=card["displayedDigest"], decision=decision)

    def dispatch(self, tool, args, proof, **overrides):
        ops = {CLAIM: "claim_mcp_task", SUBMIT: "submit_mcp_result",
               LIST: "list_mcp_tasks", INBOX: "read_mcp_inbox"}
        fields = {**self.connection, "tool_name": tool, "tool_args": args,
                  "proof_nonce": proof.get("proofNonce", ""), "approval_request_id": proof.get("requestId", "")}
        fields.update(overrides)
        return self.call(ops[tool], self.host, **fields)

    def counts(self):
        with closing(sqlite3.connect(self.proofs.as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute("SELECT count(*),coalesce(sum(used),0) FROM proofs").fetchone()

    def test_guarded_claim_and_handback_are_each_approved_once(self):
        listed = self.request(LIST, "list-a")
        self.assertEqual(listed.get("state"), "issued", listed)
        self.assertTrue(self.dispatch(LIST, self.args, listed)["ok"])
        self.assertEqual(self.call("approval_pending", self.approver)["requests"], [])
        first = self.request(CLAIM, "claim-a")
        self.assertEqual(first["state"], "pending", first)
        self.assertFalse(self.dispatch(CLAIM, self.args, first)["ok"])
        self.assertEqual(self.request(CLAIM, "claim-a"), first)
        self.assertEqual(self.approve(first["requestId"])["state"], "approved")
        self.assertEqual(self.counts(), (1, 1))
        issued = self.status(first["requestId"])
        claim = self.dispatch(CLAIM, self.args, issued)
        self.assertTrue(claim["ok"], claim)
        self.assertEqual(self.status(first["requestId"])["receiptId"], claim["claimReceiptId"])
        self.assertFalse(self.dispatch(CLAIM, self.args, issued)["ok"])
        inbox = self.request(INBOX, "inbox-a")
        self.assertTrue(self.dispatch(INBOX, self.args, inbox)["ok"])
        artifact = self.root / "fixture.txt"
        artifact.write_text("fixture", encoding="utf-8")
        row = {"path": str(artifact), "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
        args = {**self.args, "claimReceiptId": claim["claimReceiptId"],
                "summary": "fixture", "artifacts": [row], "evidence": [row],
                "assertions": [{"name": "fixture", "passed": True}]}
        request = self.request(SUBMIT, "submit-a", args)
        self.assertEqual(request["state"], "pending", request)
        self.assertTrue(self.approve(request["requestId"])["ok"])
        proof = self.status(request["requestId"])
        artifact.write_text("drifted", encoding="utf-8")
        self.assertEqual(self.dispatch(SUBMIT, args, proof)["code"], "approval_artifact_changed")
        self.assertEqual(self.counts(), (4, 3))
        artifact.write_text("fixture", encoding="utf-8")
        original = self.service._approval_queue.assert_snapshot
        attempted_write = []

        def mutate_after_check(conn, intent):
            original(conn, intent)
            with self.assertRaises(PermissionError):
                artifact.write_bytes(b"cannot drift during commit")
            attempted_write.append(True)

        with patch.object(self.service._approval_queue, "assert_snapshot", side_effect=mutate_after_check):
            returned = self.dispatch(SUBMIT, args, proof)
        self.assertTrue(returned["ok"], returned)
        self.assertEqual(attempted_write, [True])
        self.assertEqual(artifact.read_text(encoding="utf-8"), "fixture")
        self.assertFalse(self.dispatch(SUBMIT, args, proof)["ok"])
        self.assertEqual(self.counts(), (4, 4))
        self.assertEqual(len(self.service.store.rows("attempts", task_id=self.task)), 1)
        receipts = self.service.store.rows("receipts", task_id=self.task)
        self.assertCountEqual([row["kind"] for row in receipts], ["claim", "handback"])

    def test_reject_expire_wrong_identity_and_mixed_approved_pair(self):
        pending = self.request(CLAIM, "reject-a")
        card = self.call("approval_pending", self.approver)["requests"][0]
        for caller in (self.host, self.admin, None):
            with self.subTest(caller=caller):
                self.assertFalse(self.call("approval_pending", caller)["ok"])
                self.assertFalse(self.call("approval_decide", caller, request_id=pending["requestId"],
                                           displayed_digest=card["displayedDigest"], decision="approve")["ok"])
        self.assertFalse(self.status(pending["requestId"], connection_proof="b" * 64)["ok"])
        self.assertEqual(self.approve(pending["requestId"], "reject")["state"], "rejected")
        expiring = self.request(CLAIM, "expire-a")
        expiring_card = self.call("approval_pending", self.approver)["requests"][0]
        with patch("trisession.approval.time.time", return_value=expiring_card["expiresAt"] + 1):
            self.assertEqual(self.call("approval_decide", self.approver, request_id=expiring["requestId"],
                                       displayed_digest=expiring_card["displayedDigest"],
                                       decision="approve")["state"], "expired")
        self.assertEqual(self.counts(), (0, 0))
        a, b = (self.request(CLAIM, call_id)["requestId"] for call_id in ("approved-a", "approved-b"))
        for req in (a, b):
            self.assertEqual(self.approve(req)["state"], "approved")
        aa, bb = self.status(a), self.status(b)
        self.assertFalse(self.dispatch(CLAIM, self.args, aa, approval_request_id=b)["ok"])
        self.assertFalse(self.dispatch(CLAIM, {"taskId": "different"}, bb)["ok"])
        self.assertEqual(self.counts(), (2, 0))
        self.assertEqual(self.status(b, cancel=True)["state"], "cancelled")
        self.assertFalse(self.dispatch(CLAIM, self.args, bb)["ok"])
        self.assertEqual(self.counts(), (2, 0))
        self.assertTrue(self.dispatch(CLAIM, self.args, aa)["ok"])
        self.assertEqual(self.counts(), (2, 1))

    def test_disconnected_approval_does_not_issue_and_duplicate_click_is_idempotent(self):
        pending = self.request(CLAIM, "disconnect-before-mint")
        card = self.call("approval_pending", self.approver)["requests"][0]
        fields = {"request_id": pending["requestId"], "displayed_digest": card["displayedDigest"],
                  "decision": "approve"}
        self.assertEqual(self.call("approval_decide", self.approver, **fields)["state"], "approved")
        self.assertEqual(self.call("approval_decide", self.approver, **fields)["state"], "approved")
        self.assertEqual(self.counts(), (0, 0))
        with patch("trisession.approval.time.time", return_value=card["expiresAt"] - 100):
            self.assertEqual(self.status(pending["requestId"])["state"], "expired")
        self.assertEqual(self.counts(), (0, 0))

    def test_restart_retains_commit_readback_and_invalidates_unissued_approval(self):
        durable = self.request(CLAIM, "committed-before-restart")
        self.approve(durable["requestId"])
        proof = self.status(durable["requestId"])
        receipt = self.dispatch(CLAIM, self.args, proof)
        self.assertTrue(receipt["ok"], receipt)
        unfinished = self.request(CLAIM, "unfinished-before-restart")
        self.approve(unfinished["requestId"])
        self.service._approval_queue = ApprovalQueue()
        self.assertEqual(self.status(unfinished["requestId"])["code"], "approval_request_unknown")
        readback = self.status(durable["requestId"])
        self.assertEqual(readback["state"], "committed")
        self.assertEqual(readback["receiptId"], receipt["claimReceiptId"])
        self.assertEqual(self.request(CLAIM, "committed-before-restart")["state"], "committed")
        self.assertFalse(self.dispatch(CLAIM, self.args, proof)["ok"])
        self.assertEqual(self.counts(), (1, 1))

    def test_committed_reader_uses_original_proof_and_does_not_issue_or_replay(self):
        call_id = "readback-bound-to-original"
        pending = self.request(CLAIM, call_id)
        card = self.service._approval_queue.intents[pending["requestId"]]
        server = card.server
        fields = {"request_id": pending["requestId"], "connection_id": CONNECTION,
                  "connection_proof": CREDENTIAL, "generation": card.card["bindingGeneration"],
                  "task_id": self.task, "attempt": 1, "host_call_id": call_id,
                  "tool": CLAIM, "args_sha": digest(self.args)}
        self.assertIsNone(ApprovalQueue.read_committed_business_receipt(server, **fields))
        self.assertTrue(self.approve(pending["requestId"])["ok"])
        self.assertIsNone(ApprovalQueue.read_committed_business_receipt(server, **fields))
        self.assertEqual((0, 0), self.counts())
        proof = self.status(pending["requestId"])
        result = self.dispatch(CLAIM, self.args, proof)
        self.assertTrue(result["ok"], result)
        self.service._approval_queue = ApprovalQueue()
        evidence = (self.service.store.db_path.read_bytes(), self.proofs.read_bytes())
        receipt = ApprovalQueue.read_committed_business_receipt(server, **fields)
        self.assertEqual(result["claimReceiptId"], receipt["receipt_id"])
        self.assertEqual(receipt, ApprovalQueue.read_committed_business_receipt(server, **fields))
        for change in ({"host_call_id": "other"}, {"args_sha": "b" * 64},
                       {"request_id": "c" * 64}, {"tool": SUBMIT}):
            self.assertIsNone(ApprovalQueue.read_committed_business_receipt(server, **(fields | change)))
        for change in ({"attempt": True}, {"attempt": 2}, {"generation": "999"}):
            with self.assertRaises(DomainError):
                ApprovalQueue.read_committed_business_receipt(server, **(fields | change))
        self.assertEqual(evidence, (self.service.store.db_path.read_bytes(), self.proofs.read_bytes()))
        self.assertEqual((1, 1), self.counts())

    def test_kimiwork_mint_refuses_missing_link(self):
        pending = self.request(CLAIM, "missing-persistent-link")
        self.assertTrue(self.approve(pending["requestId"])["ok"])
        queue = self.service._approval_queue
        intent = queue.intents[pending["requestId"]]
        # This fixture checks the mint gate directly. The actual Kimi Work
        # coordinator endpoint is still disabled.
        with patch.dict(intent.server.endpoint, hostType="kimiwork"):
            with self.assertRaises(DomainError) as refusal:
                queue.issue(intent)
        self.assertEqual("approval_link_required", refusal.exception.code)
        self.assertEqual((0, 0), self.counts())

    @unittest.skipUnless(os.name == "nt", "Windows CNG fixture")
    def test_coordinator_link_publishes_signed_receipt_after_business_restart(self):
        from trisession.intent_signing import EphemeralReceiptSigner, verify_receipt
        from trisession.kimiwork_intents import Binding, IntentError, IntentLedger, receipt_bytes

        call_id = "linked-original-call"
        request = self.request(CLAIM, call_id)
        queue = self.service._approval_queue
        card = queue.intents[request["requestId"]]
        server = card.server
        binding = Binding(server.endpoint_id, int(card.card["bindingGeneration"]),
                          hashlib.sha256(server.endpoint["sessionId"].encode()).hexdigest())
        path = self.root / "linked-kimiwork.sqlite3"

        def forbid_execute(*_):
            self.fail("connected intent invoked its synthetic business writer")

        def reopen(sign):
            return IntentLedger(path, sign=sign, resolve_attempt=lambda *_: 1,
                                execute=forbid_execute, allow_hook_registration=True)

        with EphemeralReceiptSigner() as signer:
            ledger = reopen(signer.sign)
            ledger.register_binding(binding)
            ledger.record_pre(binding, call_id, CLAIM, self.args)
            staged = ledger.receive(binding.endpoint, CLAIM, self.args)
            ticket = ledger.record_post(binding, call_id, CLAIM, self.args, json.dumps(staged))
            ident = staged["intent_id"]
            with self.assertRaisesRegex(IntentError, "approval_card_unverified"):
                ledger.link_coordinator_approval(binding, ident, server, queue, request["requestId"])
            self.assertTrue(self.approve(request["requestId"])["ok"])
            ledger.link_coordinator_approval(binding, ident, server, queue, request["requestId"])
            ledger.link_coordinator_approval(binding, ident, server, queue, request["requestId"])
            with self.assertRaises(IntentError):
                ledger.decide(ident, ticket["nonce"], ticket["displayed_digest"], approve=True)
            self.assertEqual({"status": "awaiting_coordinator_commit"},
                             ledger.reconcile_coordinator_receipt(binding, ident, server, connection_proof=CREDENTIAL))
            self.assertEqual((0, 0), self.counts())
            self.service._approval_queue = ApprovalQueue()
            self.assertEqual({"status": "needs_verification"},
                             ledger.reconcile_coordinator_receipt(binding, ident, server, connection_proof=CREDENTIAL))
            self.assertEqual((0, 0), self.counts())
            self.service._approval_queue = queue  # Continue the separate original-commit fixture.
            proof = self.status(request["requestId"])
            claim = self.dispatch(CLAIM, self.args, proof)
            self.assertTrue(claim["ok"], claim)
            self.service._approval_queue = ApprovalQueue()
            ledger = reopen(signer.sign)
            old = (self.service.store.db_path.read_bytes(), self.proofs.read_bytes())
            with self.assertRaisesRegex(IntentError, "receipt_signature_invalid"):
                reopen(lambda _: "").reconcile_coordinator_receipt(
                    binding, ident, server, connection_proof=CREDENTIAL)
            self.assertEqual({"status": "coordinator_channel_required"}, ledger.read_result(binding, ident))
            signed = ledger.reconcile_coordinator_receipt(binding, ident, server, connection_proof=CREDENTIAL)
            payload = signed["receipt"]
            self.assertTrue(verify_receipt(signer.public_key_hex, receipt_bytes(payload), signed["signature"]))
            self.assertEqual(request["requestId"], payload["approval_request_id"])
            self.assertEqual(claim["claimReceiptId"], payload["claim_receipt"])
            self.assertEqual(ident, payload["intent_id"])
            self.assertNotIn("worktree_root", payload)
            with self.assertRaises(IntentError):
                ledger.reconcile_coordinator_receipt(Binding(binding.endpoint, binding.epoch + 1, binding.session_digest),
                                                     ident, server, connection_proof=CREDENTIAL)
            from trisession.mcp_server import EndpointError
            with self.assertRaises(EndpointError):
                ledger.reconcile_coordinator_receipt(binding, ident, server, connection_proof="b" * 64)
            self.assertEqual(signed, ledger.reconcile_coordinator_receipt(
                binding, ident, server, connection_proof=CREDENTIAL))
            self.assertEqual({"status": "coordinator_channel_required"}, ledger.read_result(binding, ident))
            self.assertEqual(old, (self.service.store.db_path.read_bytes(), self.proofs.read_bytes()))
            self.assertEqual((1, 1), self.counts())

    def test_revoked_link_cannot_reveal_or_consume_guarded_nonce(self):
        from trisession.kimiwork_intents import Binding, IntentLedger

        call_id = "revoked-durable-link"
        pending = self.request(CLAIM, call_id)
        queue = self.service._approval_queue
        card = queue.intents[pending["requestId"]]
        server = card.server
        binding = Binding(server.endpoint_id, int(card.card["bindingGeneration"]),
                          hashlib.sha256(server.endpoint["sessionId"].encode()).hexdigest())
        ledger = IntentLedger(self.root / "revoked-link.sqlite", sign=lambda _: "a" * 128,
                              resolve_attempt=lambda *_: 1, execute=lambda *_: self.fail("synthetic write"),
                              allow_hook_registration=True)
        ledger.register_binding(binding)
        ledger.record_pre(binding, call_id, CLAIM, self.args)
        staged = ledger.receive(binding.endpoint, CLAIM, self.args)
        ledger.record_post(binding, call_id, CLAIM, self.args, json.dumps(staged))
        self.assertTrue(self.approve(pending["requestId"])["ok"])
        ledger.link_coordinator_approval(binding, staged["intent_id"], server, queue, pending["requestId"])
        check_snapshot = queue.assert_snapshot
        read_lock_checked = []

        def check_and_probe(conn, intent):
            check_snapshot(conn, intent)
            with closing(sqlite3.connect(ledger.path, timeout=0)) as second:
                second.execute("BEGIN IMMEDIATE")
                second.execute("UPDATE kwi_binding SET epoch=epoch+1")
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    second.commit()
                second.rollback()
            read_lock_checked.append(True)

        with patch.object(queue, "assert_snapshot", side_effect=check_and_probe):
            proof = self.status(pending["requestId"])
        self.assertEqual([True], read_lock_checked)
        self.assertEqual("issued", proof["state"])
        ledger.register_binding(Binding(binding.endpoint, binding.epoch + 1, "b" * 64))
        self.assertEqual("approval_link_required", self.status(pending["requestId"])["code"])
        self.assertEqual("approval_link_required", self.dispatch(CLAIM, self.args, proof)["code"])
        self.assertEqual((1, 0), self.counts())
        self.assertEqual([], self.service.store.rows("receipts", task_id=self.task))

    def test_changed_registration_cannot_issue_into_old_proof_database(self):
        pending = self.request(CLAIM, "proof-file-replaced")
        self.approve(pending["requestId"])
        next_db = self.root / "other.sqlite3"
        with closing(sqlite3.connect(self.proofs)) as old, closing(sqlite3.connect(next_db)) as new:
            old.backup(new)
        path = self.root / "config/mcp/dsh.json"
        registration = json.loads(path.read_text(encoding="utf-8"))
        registration["proofDb"] = str(next_db)
        path.write_text(json.dumps(registration), encoding="utf-8")
        self.assertEqual(self.status(pending["requestId"])["code"], "approval_registration_changed")
        with closing(sqlite3.connect(next_db)) as new:
            self.assertEqual(new.execute("SELECT count(*) FROM proofs").fetchone()[0], 0)
        self.assertEqual(self.counts(), (0, 0))

    def test_private_mcp_preflight_preserves_exact_pair(self):
        server = object.__new__(ToolServer)
        with patch.object(server, "approval_request", return_value={"ok": False}) as request:
            result = handle_message(server, {"id": 1, "method": "trisession/approval_request",
                                             "params": {"host_call_id": "test"}},
                                    connection_id=CONNECTION)
            request.assert_called_once_with("approval_request", {"host_call_id": "test"},
                                            connection_id=CONNECTION)
            self.assertEqual(result["result"], {"ok": False})
        with patch.object(server, "call", return_value={"isError": True}) as call:
            handle_message(server, {"id": 2, "method": "tools/call", "params": {
                "name": CLAIM, "arguments": self.args,
                "_meta": {"trisessionProofNonce": "n1", "trisessionApprovalRequestId": "r1"},
            }})
            call.assert_called_once_with(CLAIM, self.args, connection_id="", connection_proof="",
                                         proof_nonce="n1", approval_request_id="r1")
