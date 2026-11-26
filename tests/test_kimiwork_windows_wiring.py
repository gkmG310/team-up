"""Isolated real-mode wiring with simulated Windows caller and ACL transitions."""
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import test_mcp as mcp_fixture
from trisession.admin_auth import AdminTokenContext
from trisession.approval import ApprovalQueue
from trisession.core import Service
from trisession.intent_signing import EphemeralReceiptSigner, verify_receipt
from trisession.kimiwork_bridge import RECEIPT_TOOL
from trisession.kimiwork_coordinator import KimiWorkCoordinator
from trisession.kimiwork_intents import receipt_bytes
from trisession.mcp_server import ToolServer


CLAIM = "trisession_claim_task"
SUBMIT = "trisession_submit_result"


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
                "sessionId": session, "host": "kimiwork-desktop", "workspace": str(main),
                "roots": [str(main)], "allowedClientSids": [medium_sid], "proofDb": str(proof),
            }), encoding="utf-8")
            for role, sid, transport in (("codex", "fixture-control", "self"), ("kimiwork", session, "mcp-claim")):
                host = role + "-desktop"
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
                self.assertEqual((2, 2), db.execute("SELECT count(*),sum(used) FROM proofs").fetchone())
