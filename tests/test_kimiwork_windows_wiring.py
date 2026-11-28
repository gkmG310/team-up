"""Isolated real-mode wiring with simulated Windows caller and ACL transitions."""
from contextlib import ExitStack, closing, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import test_mcp as mcp_fixture
from trisession.admin_auth import AdminTokenContext
from trisession.approval import ApprovalQueue
from trisession.core import DomainError, Service, canonical
from trisession.intent_signing import EphemeralReceiptSigner, verify_receipt
from trisession.kimiwork_bridge import RECEIPT_TOOL
from trisession.kimiwork_coordinator import KimiWorkCoordinator
from trisession.kimiwork_intents import receipt_bytes
from trisession.mcp_server import ToolServer


CLAIM = "trisession_claim_task"
SUBMIT = "trisession_submit_result"


class SharedBindingCallbackTests(unittest.TestCase):
    def test_only_pinned_manual_callback_can_upgrade(self):
        session = 'original-session'
        for host in ('kimiwork', 'kimicode', 'antigravity'):
            with self.subTest(host=host):
                service = Mock()
                service.store.lock.return_value = nullcontext()
                service.op_lock = nullcontext()
                endpoint = {'workspace': str(Path.cwd())}
                service._load_coordinator_mcp_tool.return_value = (Mock(endpoint=endpoint), None, None, None)
                service._load_deployment.return_value = ({'deployment_id': 'DEP-test', 'ledger_instance_id': 'LEDGER-test'}, '')
                service.binding.return_value = {'generation': '1', 'verified': '0'}
                challenge = 'a' * 64
                db = Mock()
                db.execute.return_value.fetchone.return_value = ('DEP-test', 'LEDGER-test', '1',
                    sha256(challenge.encode()).hexdigest(), time.time() + 120, '', '', 0)
                service.store.connect.return_value = nullcontext(db)
                service._with_proof_consumer.return_value = nullcontext()
                runtime = object.__new__(KimiWorkCoordinator)
                runtime.service, runtime.endpoint_id, runtime.shared_ledger = service, host, True
                runtime.desktop_sid, runtime.desktop_session = 'sid', 1
                runtime.config = {'session_sha256': sha256(session.encode()).hexdigest(), 'public_key_hex': 'fixture'}
                runtime._sign = Mock(return_value='synthetic-signature')
                req = {'op': 'kimiwork_verify_binding', 'tool_name': 'trisession_list_tasks',
                       'tool_args': {'teamup_binding_challenge': challenge},
                       'session_id': session, 'host_call_id': 'call-1'}
                if host == 'kimicode':
                    req['host_cwd'] = str(Path.cwd())
                if host == 'antigravity':
                    req['host_workspace_count'] = 0
                with patch('trisession.kimiwork_coordinator.require_medium_dsh'), patch(
                        'trisession.kimiwork_coordinator.verify_receipt', return_value=True):
                    for invalid in ({**req, 'session_id': 'wrong'}, {**req, 'tool_args': {'taskId': 'T-1'}},
                                    {**req, 'host_call_id': ''}):
                        self.assertFalse(runtime.handle(invalid, object())['ok'])
                    service._verify_shared_live_binding.assert_not_called()
                    self.assertTrue(runtime.handle(req, object())['ok'])
                    service._verify_shared_live_binding.assert_called_once_with(
                        host, endpoint, method='protected-original-session-hook')


@unittest.skipUnless(os.name == "nt", "requires Windows CNG")
class KimiWorkWindowsWiringTests(unittest.TestCase):
    def test_protected_manual_lifecycle(self):
        self._exercise_manual_lifecycle()

    def test_claimed_restart_holds_drifted_or_rebound_worktree(self):
        for change in ("head", "binding"):
            with self.subTest(change=change):
                self._exercise_manual_lifecycle(restart_change=change)

    def _exercise_manual_lifecycle(self, *, restart_change=None):
        with tempfile.TemporaryDirectory(prefix="Kimi Work 接线 ") as tmp, ExitStack() as stack:
            root = Path(tmp)
            state, config, main, stage, attempts = (root / name for name in ("state", "config", "main", "stage", "attempts"))
            main.mkdir()
            attempts.mkdir()

            def git(cwd, *args):
                return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.PIPE,
                                               encoding="utf-8").strip()

            git(main, "init")
            (main / "base.txt").write_bytes(b"base\n")
            git(main, "add", "base.txt")
            git(main, "-c", "user.name=Fixture", "-c", "user.email=fixture@local", "commit", "-m", "base")
            base = git(main, "rev-parse", "HEAD")
            git(root, "clone", "--bare", "--no-hardlinks", str(main), str(stage))
            git(stage, "remote", "remove", "origin")
            medium_sid = "S-1-5-21-1000-1000-1000-1234"
            medium = AdminTokenContext(medium_sid, False, False, "Medium", "windows_named_pipe_client_token",
                                       identity_complete=True, admin_group_present=True, admin_group_deny_only=True,
                                       session_id=8, ui_access=False)
            high = AdminTokenContext(medium_sid, True, True, "High", "windows_named_pipe_client_token",
                                     identity_complete=True, admin_group_present=True, admin_group_enabled=True,
                                     session_id=8, ui_access=False)
            stack.enter_context(patch("trisession.admin_auth.verify_protected_path", return_value=True))
            stack.enter_context(patch("trisession.kimiwork_coordinator.verify_protected_path", return_value=True))
            stack.enter_context(patch("trisession.admin_auth.verify_medium_dsh_layout", return_value=True))
            stack.enter_context(patch("trisession.kimiwork_coordinator.verify_medium_dsh_layout", return_value=True))
            acl = stack.enter_context(patch("trisession.worktree_acl.WindowsWorktreeAcl")).return_value
            service, grant = mcp_fixture.McpNativeRegistrationTest._init_real_deployment(
                self, state, config,
            )
            signer = stack.enter_context(EphemeralReceiptSigner())
            proxy = Mock()
            proxy.__enter__ = Mock(return_value=signer)
            proxy.__exit__ = Mock(return_value=False)
            stack.enter_context(patch("trisession.kimiwork_coordinator.EnrolledReceiptSigner", return_value=proxy))
            policy = json.loads((config / "deployment.json").read_text(encoding="utf-8"))
            policy.update(approval_client_sid=medium_sid, allowed_mcp_client_sids=[medium_sid],
                          approval_desktop_mode="same_desktop_high", dsh_medium_client_sid=medium_sid,
                          dsh_windows_session_id=8, protected_config_root=str(config),
                          attempt_worktree={"main_repo": str(main), "staging_repo": str(stage), "worktree_parent": str(attempts)},
                          kimiwork_manual={"key_name": "teamup-kimiwork-receipt-fixture", "public_key_hex": signer.public_key_hex,
                                           "connection_id": "isolated-wiring", "connection_proof": "ab" * 32})
            (config / "deployment.json").write_text(json.dumps(policy), encoding="utf-8")
            service = Service(state, service.adapters, source="real",
                              trusted_config_owners=[policy["service_sid"]])
            proof = config / "proofs.sqlite"
            proof.touch()
            (config / "mcp").mkdir()
            session = "fixture-kimiwork"
            (config / "mcp/kimiwork.json").write_text(json.dumps({
                "endpointId": "kimiwork", "hostType": "kimiwork", "sessionKey": "kimiwork",
                "sessionId": session, "host": "kimi-work-desktop", "workspace": str(main),
                "roots": [str(main)], "allowedClientSids": [medium_sid], "proofDb": str(proof),
            }), encoding="utf-8")
            for role, sid, transport in (("codex", "fixture-control", "self"), ("kimiwork", session, "mcp-claim")):
                host = "kimi-work-desktop" if role == "kimiwork" else role + "-desktop"
                service.set_operation_grant(grant("bind"))
                service.bind(role=role, host=host, session_id=sid, account="fixture", workspace=str(main),
                             host_version="fixture", transport=transport, harness=role, verified=True,
                             evidence={"method": "fixture", "host": host, "session_id": sid,
                                       "host_version": "fixture", "checked_at": datetime.now(timezone.utc).isoformat()})
            service.set_operation_grant(grant("create_task"))
            task = service.create_task(title="manual wiring fixture", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex", "task_role": "control", "write_scope": "scope:merge"},
                {"participant": "kimiwork", "harness": "kimiwork", "session": "kimiwork", "task_role": "execute", "write_scope": "scope:branch"},
            ])["task"]["task_id"]
            service._kimiwork_runtime = KimiWorkCoordinator(service, service._load_deployment()[0])
            if restart_change is None:
                with patch.object(service, "_approval_queue", None), patch.dict(
                    os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"},
                ):
                    raw = ToolServer(state, config, "kimiwork", source="real", mode="native",
                                     _coordinator_service=service)
                    for tool, args in (
                        (CLAIM, {"taskId": task}),
                        (SUBMIT, {"taskId": task, "claimReceiptId": "unapproved",
                                  "summary": "fixture", "artifacts": []}),
                    ):
                        blocked = raw.call(tool, args)
                        self.assertEqual("approval_unavailable", blocked["_meta"]["errorCode"])
                self.assertEqual([], service.store.rows("receipts", task_id=task))
            service.set_operation_grant(grant("dispatch", task))
            with patch.object(service.adapters, "deliver") as deliver:
                reserved = service.dispatch(task_id=task, roles=["kimiwork"],
                                            isolated_retry={"expected_attempt": 0, "base": base, "manual_wake": True})
            self.assertTrue(reserved["ok"], reserved)
            deliver.assert_not_called()
            self.assertEqual("manual_awaiting_claim", service.attempt(task, "kimiwork", 1)["state"])

            def call(op, caller=medium, **fields):
                return service.handle_coordinator_pipe_request({"op": op, **fields}, caller)

            def hook(op, tool, args, call_id, **fields):
                return call(op, **{"tool_name": tool, "tool_args": args, "host_call_id": call_id,
                                   "session_id": session, **fields})

            def stage_intent(tool, args, call_id):
                self.assertTrue(hook("kimiwork_pre", tool, args, call_id)["ok"])
                staged = call("kimiwork_stage", tool_name=tool, tool_args=args)["intent"]
                post = hook("kimiwork_post", tool, args, call_id, tool_output=json.dumps(staged))
                self.assertTrue(post["ok"], post)
                cards = call("approval_pending", high)["requests"]
                self.assertEqual(1, len(cards))
                self.assertEqual("not_verified", cards[0]["hostCompletion"])
                return staged["intent_id"], dict(request_id=cards[0]["requestId"], displayed_digest=cards[0]["displayedDigest"])

            def receipt(ident, **fields):
                payload = hook("kimiwork_receipt", RECEIPT_TOOL, {"intent_id": ident}, "read", **fields)
                self.assertTrue(payload["ok"], payload)
                result = json.loads(payload["hook"]["hookSpecificOutput"]["permissionDecisionReason"])
                self.assertTrue(verify_receipt(signer.public_key_hex, receipt_bytes(result["receipt"]), result["signature"]))
                return result

            claim_args = {"taskId": task}
            self.assertFalse(call("claim_mcp_task", endpoint_id="kimiwork", tool_name=CLAIM, tool_args=claim_args)["ok"])
            self.assertFalse(hook("kimiwork_pre", CLAIM, claim_args, "wrong", session_id="wrong")["ok"])
            refused_id, refused = stage_intent(CLAIM, claim_args, "denied")
            self.assertEqual("rejected", call("approval_decide", high, **refused, decision="reject")["state"])
            self.assertEqual("denied", receipt(refused_id)["receipt"]["decision"])
            self.assertEqual([], service.store.rows("receipts", task_id=task))
            claim_id, claim_card = stage_intent(CLAIM, claim_args, "claim")
            self.assertFalse(call("approval_decide", medium, **claim_card, decision="approve")["ok"])
            approved = call("approval_decide", high, **claim_card, decision="approve")
            self.assertEqual("committed", approved["state"], approved)
            self.assertEqual("committed", call("approval_decide", high, **claim_card, decision="approve")["state"])
            claim = receipt(claim_id)
            workspace = Path(claim["workspace"])
            if restart_change is None:
                # Exercise the shared route without changing the isolated fixture's deployment.
                runtime = service._kimiwork_runtime
                runtime.shared_ledger = True
                runtime.config.update(host_version="fixture", session_sha256=sha256(session.encode()).hexdigest())
                service._shared_ledger_test = True
                service._manual_runtimes = {"kimiwork": runtime}
                with service.store.connect() as db:
                    service._ensure_control_tables(db)
                with patch.object(service, "_approval_deployment_matches", return_value=True):
                    args = {"taskId": task, "toRole": "codex", "kind": "question", "body": "fixture message"}
                    runtime.ledger._hook_evidence = Mock(return_value="host_completed")
                    def stage_message(call_id):
                        self.assertTrue(hook("kimiwork_pre", "trisession_send_message", args, call_id, endpoint_id="kimiwork")["ok"])
                        return call("kimiwork_stage", endpoint_id="kimiwork", tool_name="trisession_send_message", tool_args=args)["intent"]
                    before_link = stage_message("msg-before-link")
                    with patch.object(runtime.ledger, "link_coordinator_approval", side_effect=OSError("fixture")):
                        rejected = hook("kimiwork_post", "trisession_send_message", args, "msg-before-link", endpoint_id="kimiwork", tool_output=json.dumps(before_link))
                    self.assertFalse(rejected["ok"])
                    self.assertEqual(service.store.rows("messages", task_id=task), [])
                    with closing(sqlite3.connect(proof)) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM proofs WHERE tool_name='trisession_send_message'").fetchone()[0], 0)
                    after_link = stage_message("msg-after-link")
                    with patch.object(runtime.queue, "issue", side_effect=OSError("fixture")):
                        rejected = hook("kimiwork_post", "trisession_send_message", args, "msg-after-link", endpoint_id="kimiwork", tool_output=json.dumps(after_link))
                    self.assertFalse(rejected["ok"])
                    readback = hook("kimiwork_receipt", RECEIPT_TOOL, {"intent_id": after_link["intent_id"]}, "read",
                                    endpoint_id="kimiwork")
                    self.assertTrue(readback["ok"], readback)
                    self.assertEqual(json.loads(readback["hook"]["hookSpecificOutput"]["permissionDecisionReason"])["status"], "needs_verification")
                    self.assertEqual(service.store.rows("messages", task_id=task), [])
                    issued = stage_message("msg-issued-not-sent")
                    with patch.object(ToolServer, "call", side_effect=OSError("interrupted before dispatch")):
                        interrupted = hook("kimiwork_post", "trisession_send_message", args, "msg-issued-not-sent",
                                           endpoint_id="kimiwork", tool_output=json.dumps(issued))
                    self.assertFalse(interrupted["ok"])
                    with closing(sqlite3.connect(proof)) as db:
                        self.assertEqual(db.execute("SELECT used FROM proofs WHERE host_call_id=?",
                                                    ("msg-issued-not-sent",)).fetchall(), [(0,)])
                    resumed = Service(state, service.adapters, source="real", create=False,
                                      trusted_config_owners=[policy["service_sid"]])
                    resumed._approval_queue = ApprovalQueue()
                    resumed_runtime = KimiWorkCoordinator(resumed, resumed._load_deployment()[0])
                    resumed_runtime.shared_ledger = True
                    resumed_runtime.config.update(host_version="fixture", session_sha256=sha256(session.encode()).hexdigest())
                    resumed._shared_ledger_test = True
                    resumed._manual_runtimes = {"kimiwork": resumed_runtime}
                    with patch.object(resumed, "_approval_deployment_matches", return_value=True):
                        response = resumed.handle_coordinator_pipe_request({
                            "op": "kimiwork_receipt", "endpoint_id": "kimiwork", "tool_name": RECEIPT_TOOL,
                            "tool_args": {"intent_id": issued["intent_id"]}, "host_call_id": "read-unsent-restarted",
                            "session_id": session}, medium)
                    self.assertTrue(response["ok"], response)
                    self.assertEqual(json.loads(response["hook"]["hookSpecificOutput"]["permissionDecisionReason"])["status"], "needs_verification")
                    self.assertEqual(resumed.store.rows("messages", task_id=task), [])
                    with closing(sqlite3.connect(proof)) as db:
                        self.assertEqual(db.execute("SELECT used FROM proofs WHERE host_call_id=?",
                                                    ("msg-issued-not-sent",)).fetchall(), [(0,)])
                    lost = stage_message("msg-lost")
                    real_call = ToolServer.call
                    def lose_reply(server, name, *pos, **kw):
                        result = real_call(server, name, *pos, **kw)
                        if name == "trisession_send_message":
                            raise OSError("response lost after commit")
                        return result
                    with patch.object(ToolServer, "call", lose_reply):
                        post_lost = hook("kimiwork_post", "trisession_send_message", args, "msg-lost", endpoint_id="kimiwork", tool_output=json.dumps(lost))
                    self.assertFalse(post_lost["ok"])
                    recovered = receipt(lost["intent_id"], endpoint_id="kimiwork")
                    self.assertEqual(recovered["receipt"]["decision"], "executed")
                    self.assertEqual(receipt(lost["intent_id"], endpoint_id="kimiwork"), recovered)
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 1)
                    restarted = Service(state, service.adapters, source="real", create=False,
                                        trusted_config_owners=[policy["service_sid"]])
                    restarted._approval_queue = ApprovalQueue()
                    runtime_after_restart = KimiWorkCoordinator(restarted, restarted._load_deployment()[0])
                    runtime_after_restart.shared_ledger = True
                    runtime_after_restart.config.update(host_version="fixture", session_sha256=sha256(session.encode()).hexdigest())
                    restarted._shared_ledger_test = True
                    restarted._manual_runtimes = {"kimiwork": runtime_after_restart}
                    with patch.object(restarted, "_approval_deployment_matches", return_value=True):
                        response = restarted.handle_coordinator_pipe_request({
                            "op": "kimiwork_receipt", "endpoint_id": "kimiwork", "tool_name": RECEIPT_TOOL,
                            "tool_args": {"intent_id": lost["intent_id"]}, "host_call_id": "read-restarted",
                            "session_id": session}, medium)
                        self.assertTrue(response["ok"], response)
                        restored = json.loads(response["hook"]["hookSpecificOutput"]["permissionDecisionReason"])
                        self.assertEqual(restored, recovered)
                        self.assertEqual(len(restarted.store.rows("messages", task_id=task)), 1)
                    staged = stage_message("msg-a")
                    post = hook("kimiwork_post", "trisession_send_message", args, "msg-a", endpoint_id="kimiwork", tool_output=json.dumps(staged))
                    self.assertTrue(post["ok"], post)
                    self.assertEqual(call("approval_pending", high)["requests"], [])
                    message_result = receipt(staged["intent_id"], endpoint_id="kimiwork")
                    self.assertEqual(message_result["receipt"]["decision"], "executed")
                    self.assertTrue(message_result["receipt"]["message_id"].startswith("M-"))
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 2)
                    inbox_args = {"taskId": task}
                    origin = service._message_scope(task, service.branch(task, "codex"))
                    target = service._message_scope(task, service.branch(task, "kimiwork"))
                    service.send_message(task_id=task, from_role="codex", to_role="kimiwork", kind="question",
                                         body="scoped fixture", pull_scopes=(canonical(origin), canonical(target)))
                    self.assertFalse(hook("kimiwork_inbox", "trisession_read_inbox", inbox_args, "inbox-wrong",
                                          endpoint_id="kimiwork", session_id="other")["ok"])
                    inbox = hook("kimiwork_inbox", "trisession_read_inbox", inbox_args, "inbox-a", endpoint_id="kimiwork")
                    self.assertTrue(inbox["ok"], inbox)
                    signed = json.loads(inbox["hook"]["hookSpecificOutput"]["permissionDecisionReason"])
                    self.assertEqual([m["body"] for m in signed["receipt"]["messages"]], ["scoped fixture"])
                    self.assertTrue(verify_receipt(signer.public_key_hex, receipt_bytes(signed["receipt"]), signed["signature"]))
                    del runtime.ledger._hook_evidence
                    registered = stage_message("msg-registered")
                    post = hook("kimiwork_post", "trisession_send_message", args, "msg-registered",
                                endpoint_id="kimiwork", tool_output=json.dumps(registered))
                    self.assertTrue(post["ok"], post)
                    cards = call("approval_pending", high)["requests"]
                    self.assertEqual(len(cards), 1)
                    self.assertEqual(cards[0]["hostCompletion"], "not_verified")
                    pending_intent = runtime.queue.intents[cards[0]["requestId"]]
                    with self.assertRaises(DomainError) as error:
                        runtime.queue.issue(pending_intent)
                    self.assertEqual(error.exception.code, "approval_decision_required")
                    # A mistaken internal state transition alone must not replace a human decision.
                    pending_intent.state = "approved"
                    try:
                        with self.assertRaises(DomainError) as error:
                            runtime.queue.issue(pending_intent)
                        self.assertEqual(error.exception.code, "approval_decision_required")
                    finally:
                        pending_intent.state = "pending"
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 3)  # 2 sent + 1 incoming
                    self.assertFalse(call("approval_decide", medium, request_id=cards[0]["requestId"],
                                          displayed_digest=cards[0]["displayedDigest"], decision="approve")["ok"])
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 3)
                    def read_after_runtime_restart(ident):
                        resumed = Service(state, service.adapters, source="real", create=False,
                                          trusted_config_owners=[policy["service_sid"]])
                        resumed._approval_queue = ApprovalQueue()
                        new_runtime = KimiWorkCoordinator(resumed, resumed._load_deployment()[0])
                        new_runtime.shared_ledger = True
                        new_runtime.config.update(host_version="fixture", session_sha256=sha256(session.encode()).hexdigest())
                        resumed._shared_ledger_test = True
                        resumed._manual_runtimes = {"kimiwork": new_runtime}
                        with patch.object(resumed, "_approval_deployment_matches", return_value=True):
                            result = resumed.handle_coordinator_pipe_request({
                                "op": "kimiwork_receipt", "endpoint_id": "kimiwork", "tool_name": RECEIPT_TOOL,
                                "tool_args": {"intent_id": ident}, "host_call_id": "read-pending-restart",
                                "session_id": session}, medium)
                        self.assertTrue(result["ok"], result)
                        return json.loads(result["hook"]["hookSpecificOutput"]["permissionDecisionReason"])
                    self.assertEqual(read_after_runtime_restart(registered["intent_id"])["status"], "needs_verification")
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 3)
                    approved = call("approval_decide", high, request_id=cards[0]["requestId"],
                                    displayed_digest=cards[0]["displayedDigest"], decision="approve")
                    self.assertEqual(approved["state"], "committed", approved)
                    self.assertEqual(receipt(registered["intent_id"], endpoint_id="kimiwork")["receipt"]["decision"], "executed")
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 4)
                    denied = stage_message("msg-rejected")
                    self.assertTrue(hook("kimiwork_post", "trisession_send_message", args, "msg-rejected",
                                         endpoint_id="kimiwork", tool_output=json.dumps(denied))["ok"])
                    card = call("approval_pending", high)["requests"][0]
                    self.assertEqual(call("approval_decide", high, request_id=card["requestId"],
                                          displayed_digest=card["displayedDigest"], decision="reject")["state"], "rejected")
                    self.assertEqual(receipt(denied["intent_id"], endpoint_id="kimiwork")["receipt"]["decision"], "denied")
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 4)
                    pending = stage_message("msg-link-fails")
                    self.assertTrue(hook("kimiwork_post", "trisession_send_message", args, "msg-link-fails",
                                         endpoint_id="kimiwork", tool_output=json.dumps(pending))["ok"])
                    card = call("approval_pending", high)["requests"][0]
                    with patch.object(runtime.ledger, "link_coordinator_approval", side_effect=OSError("fixture")):
                        result = call("approval_decide", high, request_id=card["requestId"],
                                      displayed_digest=card["displayedDigest"], decision="approve")
                    self.assertEqual(result["state"], "needs_verification")
                    self.assertEqual(read_after_runtime_restart(pending["intent_id"])["status"], "needs_verification")
                    self.assertEqual(len(service.store.rows("messages", task_id=task)), 4)
                runtime.shared_ledger = False
                service._shared_ledger_test = False
                service._manual_runtimes = {}
            frozen_attempt = service.attempt(task, "kimiwork", 1)
            frozen_root = (int(frozen_attempt["target_workspace_dev"]), int(frozen_attempt["target_workspace_ino"]))
            if restart_change == "head":
                git(workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@local",
                    "commit", "--allow-empty", "-m", "drift")
            elif restart_change == "binding":
                with service.store.connect() as conn:
                    conn.execute("UPDATE bindings SET generation = generation + 1 WHERE role = 'kimiwork'")
            service = Service(state, service.adapters, source="real", create=False,
                              trusted_config_owners=[policy["service_sid"]])
            service._kimiwork_runtime = KimiWorkCoordinator(service, service._load_deployment()[0])
            acl.seal.reset_mock()
            acl.verify.reset_mock()
            recovery = service.recover_manual_worktrees()
            if restart_change:
                self.assertEqual({"held": 1, "sealed": 1}, recovery)
                acl.seal.assert_called_once_with(workspace, require_no_write_handles=True, expected_root=frozen_root)
                acl.verify.assert_called_once_with(workspace, writable=False, expected_root=frozen_root)
                held = service.attempt(task, "kimiwork", 1)
                self.assertEqual("needs_verification", held["state"])
                self.assertEqual("unknown", held["write_state"])
                self.assertEqual("blocked", service.branch(task, "kimiwork")["status"])
                self.assertEqual(1, len(service.store.rows("receipts", task_id=task)))
                return
            self.assertEqual({"held": 0, "sealed": 0}, recovery)
            acl.seal.assert_not_called()
            acl.verify.assert_called_once_with(workspace, writable=True, expected_root=frozen_root)
            self.assertEqual(frozen_attempt, service.attempt(task, "kimiwork", 1))
            self.assertEqual(str(workspace), receipt(claim_id)["workspace"])
            artifact = workspace / "fixture.txt"
            artifact.write_text("fixed fixture", encoding="utf-8")
            frozen = {"path": str(artifact), "sha256": sha256(artifact.read_bytes()).hexdigest()}
            submit_args = {"taskId": task, "claimReceiptId": claim["receipt"]["claim_receipt"], "summary": "done",
                           "assertions": [{"name": "fixture written", "passed": True}],
                           "artifacts": [frozen], "evidence": [frozen]}
            submit_id, submit_card = stage_intent(SUBMIT, submit_args, "submit")
            approved = call("approval_decide", high, **submit_card, decision="approve")
            self.assertEqual("committed", approved["state"], approved)
            service._approval_queue = ApprovalQueue()
            service._kimiwork_runtime = KimiWorkCoordinator(service, service._load_deployment()[0])
            landed = receipt(submit_id)
            self.assertEqual(git(workspace, "rev-parse", "HEAD"), landed["receipt"]["commit_sha"])
            self.assertNotIn("workspace", receipt(claim_id))
            self.assertFalse(hook("kimiwork_receipt", RECEIPT_TOOL, {"intent_id": submit_id}, "read",
                                  session_id="other")["ok"])
            self.assertEqual(1, acl.activate.call_count)
            self.assertEqual(1, acl.seal.call_count)
            rows = service.store.rows("receipts", task_id=task)
            self.assertEqual(["claim", "handback"], sorted(r["kind"] for r in rows))
            with closing(sqlite3.connect(proof.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual((7, 6), db.execute("SELECT count(*),sum(used) FROM proofs").fetchone())
                modes = db.execute("SELECT approval_mode FROM proofs WHERE tool_name='trisession_send_message'").fetchall()
                self.assertCountEqual([row[0] for row in modes], ["hook_message", "hook_message", "hook_message", "human_confirmed_message"])
