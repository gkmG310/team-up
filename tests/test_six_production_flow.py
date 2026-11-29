"""Six-branch Plan A closure using a temporary ledger and simulated hosts."""
from contextlib import ExitStack, closing, nullcontext
from copy import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch

from tests import test_shared_task_start as start_fixture
from trisession import shared_task_start as start
from trisession.approval import WRITE_TOOLS, register_connection
from trisession.core import canonical, canonical_identity, digest, utcnow
from trisession.mcp_server import ToolServer


class SixProductionFlowTests(unittest.TestCase):
    def test_five_policy_handbacks_and_two_high_approval_cards(self):
        self.run_flow(start.ROLES)

    def test_subset_policy_handbacks_and_two_high_approval_cards(self):
        self.run_flow(("opencode", "kimicode"))

    def test_headless_policy_jobs_consume_only_one_claim_and_handback(self):
        self.run_flow(("kimicode", "antigravity"), headless=True)

    def run_flow(self, executors, *, headless=False, live=None):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        parent = svc.store.db_path.parent.parent
        # Match the real ledger namespace for the cross-namespace lock scan.
        svc.store.root.rename(parent / "real")
        svc.store.root = parent / "real"
        svc.store.db_path = svc.store.root / "hub.sqlite3"
        config = parent / "config"
        (config / "mcp").mkdir(parents=True)
        summary = parent / "codex-summary"
        summary.mkdir()
        roles = ("codex", *executors)
        fixture.draft["plan"] = {role: fixture.draft["plan"][role] for role in roles}
        if live is not None:
            fixture.draft.update(live.draft)
        manual = {"kimiwork", "kimicode", "antigravity"}
        public = "ab" * 64
        fingerprint = hashlib.sha256(bytes.fromhex(public)).hexdigest()
        signer_sid = "S-1-5-21-100-100-100-1100"
        signer = replace(fixture.medium, user_sid=signer_sid, session_id=0,
                         admin_group_present=False, admin_group_deny_only=False)
        host, session = canonical_identity("codex-desktop", "fixture-session")
        session_sha = digest({"host": host, "session_id": session})
        dep = fixture.deployment
        dep.update(production_mode=True, state_root=str(parent), service_sid="fixture-coordinator",
                   acceptor_client_sid=signer_sid, attempt_worktree={"pilot_base": live.base if live else "0" * 40})
        dep["trusted_issuers"]["codex-independent"] = {
            "acceptor_p256": public, "acceptor_session_sha256": session_sha,
            "fingerprint_sha256": fingerprint, "allowed_roles": ["codex"],
        }
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        svc._coordinator_service = True
        svc._opencode_pilot = {
            "host_version": "fixture", "session_sha256": hashlib.sha256(b"fixture-opencode").hexdigest(),
        }
        for role in manual:
            runtime = Mock()
            runtime.matches_attempt.side_effect = lambda _server, _binding, attempt, tool: (
                attempt["state"] == ("manual_awaiting_claim" if tool == "trisession_claim_task" else "claimed"))
            svc._manual_runtimes[role] = runtime

        if headless:
            from trisession.kimiwork_coordinator import KimiWorkCoordinator

            broker_proof = digest("fixture-broker-credential")
            svc._headless_runner_credential_sha = hashlib.sha256(broker_proof.encode()).hexdigest()
            svc._headless_runner_roles = executors
            svc._headless_runner_live = {}
            for role in executors:
                runtime = svc._manual_runtimes[role]
                runtime.endpoint_id = role
                runtime.matches_attempt.side_effect = (
                    lambda *args, ref=runtime: KimiWorkCoordinator.matches_attempt(ref, *args))

        workspaces = {}
        with svc.store.connect() as db:
            db.execute("UPDATE bindings SET workspace=?,account='fixture' WHERE role='codex'", (str(summary),))
            db.execute("UPDATE acceptor_trust_root SET token_sha256=?,public_session_sha256=? WHERE id=1",
                       (fingerprint, session_sha))
            for role in executors:
                workspace = workspaces[role] = parent / role
                workspace.mkdir()
                db.execute("INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                           "transport,verified,verified_at,revoked_at,generation) VALUES (?,?,?,?,'fixture',?,"
                           "'fixture','mcp-claim','1',?,'','1')",
                           (role, role, role + "-desktop", "fixture-" + role, str(workspace), utcnow()))
        self.assertEqual(fixture.propose().get("state"), "pending")
        self.assertEqual(svc.store.rows("tasks"), [])
        start_card = fixture.card()
        self.assertEqual(start_card["tool"], "start_task")
        self.assertFalse(fixture.decide(start_card, token=fixture.medium)["ok"])
        decision = fixture.decide(start_card)
        self.assertEqual(decision.get("state"), "committed", decision)
        self.assertEqual(fixture.decide(start_card), decision)
        task = decision["taskId"]
        self.assertTrue(svc._plan_confirmed(task))

        # Simulated host delivery sets only the frozen attempt and workspace.
        for role in roles:
            binding = svc.binding(role)
            workspace = summary if role == "codex" else workspaces[role]
            dispatch = f"{task}/{role}/a1"
            if live is not None and role != "codex":
                workspace, live_meta = live.reserve(dispatch)
                workspaces[role] = workspace
            physical = svc._require_workspace_physical_identity(str(workspace))
            mode = ("manual_wake" if role in manual else
                    "opencode_native" if role == "opencode" else "fixture_native")
            state = "manual_awaiting_claim" if role in manual else "delivered"
            attempt = {
                "task_id": task, "role": role, "attempt_no": "1", "dispatch_id": dispatch,
                "delivery_id": "DEL-" + digest({"dispatch": dispatch})[:24],
                "target_host": binding["host"], "target_session_id": binding["session_id"],
                "target_workspace": str(workspace), "binding_generation": "1",
                "target_workspace_real": physical["realPath"], "target_workspace_dev": str(physical["device"]),
                "target_workspace_ino": str(physical["inode"]), "state": state,
                "write_state": "writing" if role == "dsh" else "not_delivered",
                "worktree_json": canonical({"dispatch_mode": mode}) if role != "codex" else "",
            }
            if headless and role != "codex":
                attempt["worktree_json"] = canonical({
                    **(live_meta if live is not None else {}),
                    "dispatch_mode": mode, "execution_origin": "headless_cli",
                })
            if role == "opencode":
                attempt["native_delivery_json"] = canonical({"state": "verified", "native_message_id": "fixture"})
            svc.store.record("fixture.host_delivery", rows={
                "attempts": attempt, "branches": svc._branch_put(task, role, status=state, current_attempt="1"),
            }, task_id=task, role=role)

        servers = {}
        credentials = {}
        with patch.dict("os.environ", {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
            for role in executors:
                binding = svc.binding(role)
                proof = parent / f"proof-{role}.sqlite3"
                proof.touch()
                (config / "mcp" / f"{role}.json").write_text(json.dumps({
                    "endpointId": role, "hostType": role, "sessionKey": role, "sessionId": binding["session_id"],
                    "host": binding["host"], "workspace": binding["workspace"], "roots": [binding["workspace"]],
                    "allowedClientSids": [fixture.sid],
                }), encoding="utf-8")
                server = servers[role] = ToolServer(
                    parent, config, role, source="real", mode="native", proof_db=proof,
                    expected_conv_digest=digest(role), _coordinator_service=svc,
                    _caller_token=fixture.medium, _kimiwork_runtime=svc._manual_runtime_for(role),
                )
                credential = credentials[role] = {
                    "connection_id": "fixture-" + role, "connection_proof": digest("credential-" + role),
                }
                register_connection(server, connection_id=credential["connection_id"],
                                    credential_sha=hashlib.sha256(credential["connection_proof"].encode()).hexdigest())

                if headless:
                    runtime = svc._manual_runtimes[role]
                    runtime.server.side_effect = lambda *_a, ref=server, **_kw: copy(ref)
                    runtime.config = credentials[role]
                    runtime.credentials.return_value = credentials[role]

            acl = Mock()

            def pin(attempt, _files):
                acl.seal(Path(attempt["target_workspace"]))
                return {**json.loads(attempt["worktree_json"]), "commit": digest(attempt["role"])[:40]}

            def call(role, tool, args):
                server = servers[role]
                ticket = svc._approval_queue.request(server, tool=tool, args=args, call_id=role + "-" + tool,
                                                     hook_evidence="registered" if role in manual else "host_completed",
                                                     **credentials[role])
                intent = svc._approval_queue.intents[ticket["requestId"]]
                if role in manual:
                    self.assertEqual(ticket["state"], "approved", ticket)
                    # Model an enrolled host callback's already verified durable link.
                    intent.durable_link_guard = lambda _intent: nullcontext()
                    svc._approval_queue.issue(intent)
                else:
                    self.assertEqual(ticket["state"], "issued", ticket)
                self.assertTrue(intent.policy_preauthorized)
                self.assertFalse(intent.human_confirmed)
                self.assertEqual(svc._approval_queue.pending()["requests"], [])
                result = server.call(tool, args, proof_nonce=intent.nonce, approval_request_id=intent.request_id,
                                     **credentials[role])
                self.assertFalse(result.get("isError"), (role, tool, result))
                expected = "claimed" if tool == "trisession_claim_task" else "accepted"
                self.assertEqual(result["structuredContent"]["state"], expected, (role, tool, result))
                return result["structuredContent"]

            with ExitStack() as mocks:
                mocks.enter_context(patch.object(svc, "_load_coordinator_mcp_tool",
                    side_effect=lambda _op, request, *_a, **_kw: (servers[request["endpoint_id"]], {}, {}, {})))
                mocks.enter_context(patch("trisession.admin_auth.verify_protected_path", return_value=True))
                mocks.enter_context(patch("trisession.admin_auth._verify_p256_signature", return_value=True))
                if live is not None:
                    mocks.enter_context(patch.object(svc, "_worktree_policy", return_value=(live.policy, live.acl)))
                else:
                    mocks.enter_context(patch.object(svc, "_worktree_validate", return_value={
                        "staging_repo": str(parent), "branch": "teamup/fixture", "base": "0" * 40,
                    }))
                    mocks.enter_context(patch.object(svc, "_assert_pinned_worktree"))
                    mocks.enter_context(patch.object(svc, "_pin_attempt_worktree", side_effect=pin))
                    mocks.enter_context(patch.object(svc, "_manual_worktree_acl", side_effect=lambda attempt:
                        (Path(attempt["target_workspace"]), acl, None)))
                for role in executors:
                    artifact = workspaces[role] / "artifact.txt"
                    if headless:
                        def broker(op, token=fixture.medium, **kwargs):
                            return svc.handle_coordinator_pipe_request({
                                "op": op, "role": role, "runnerProof": broker_proof, **kwargs,
                            }, token)

                        run_id = digest(role)
                        self.assertFalse(broker("headless_take", token=fixture.high, runId=run_id)["ok"])
                        take = broker("headless_take", runId=run_id)
                        self.assertTrue(take.get("run"), take)
                        run_id = take["run"]["id"]
                        self.assertTrue(broker("headless_status", runId=run_id)["active"])
                        self.assertEqual(broker("headless_take", runId=run_id), take)
                        waiting = broker("headless_take", runId=digest(role + "-different"))
                        self.assertEqual(waiting, {"ok": True, "run": None, "waitSeconds": 5})
                        with patch("trisession.headless_coordinator._active", return_value=False):
                            self.assertEqual(broker("headless_status", runId=run_id),
                                             {"ok": True, "active": False})
                        readback = {"outcome": "completed", "exitCode": 0,
                                    "outputSha256": digest("output"), "sessionSha256": digest("cli-session")}
                        self.assertEqual(broker("headless_finish", runId=run_id,
                                               result={**readback, "hostCompletion": "verified"})["code"],
                                         "headless_result_unverified")
                        if live is not None:
                            readback = live.execute(take["run"])
                            finish = broker("headless_finish", runId=run_id, result=readback)
                        else:
                            artifact.write_text(f"isolated CLI fixture for {role}", encoding="utf-8")
                            with patch("trisession.attempt_worktree._worktree_metadata"), \
                                 patch("trisession.attempt_worktree._git", side_effect=[b"", b"artifact.txt\0"]):
                                finish = broker("headless_finish", runId=run_id, result=readback)
                        self.assertEqual(finish.get("state"), "accepted", finish)
                        if live is not None:
                            live.verify(workspaces[role], svc.attempt(task, role, 1), finish)
                        self.assertEqual(broker("headless_finish", runId=run_id, result=readback), finish)
                        self.assertEqual(broker("headless_status", runId=run_id), finish)
                        changed = dict(readback, outputSha256=digest("different"))
                        self.assertEqual(broker("headless_finish", runId=run_id, result=changed)["code"],
                                         "headless_result_changed")
                    else:
                        claim = call(role, "trisession_claim_task", {"taskId": task})
                        artifact.write_text(f"isolated fixture for {role}", encoding="utf-8")
                        item = {"path": str(artifact), "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
                        call(role, "trisession_submit_result", {
                            "taskId": task, "claimReceiptId": claim["claimReceiptId"], "summary": "Fixture result",
                            "artifacts": [item], "evidence": [item], "assertions": [{"name": "fixture", "passed": True}],
                        })
                    with closing(sqlite3.connect(servers[role].proof_db)) as proof:
                        rows = proof.execute(
                            "SELECT tool_name,approval_mode,used,approval_receipt_id FROM proofs").fetchall()
                    self.assertEqual({row[0] for row in rows}, WRITE_TOOLS)
                    self.assertTrue(all(row[1:3] == ("policy_preauthorized", 1) and row[3] for row in rows))

                # The service advances reviews and the Codex summary independently.
                for _ in range(7):
                    start.advance(svc, dep)
                self.assertEqual({branch["review_state"] for branch in svc.store.rows("branches", task_id=task)},
                                 {"accepted"})
                if live is None:
                    self.assertEqual(acl.seal.call_count, len(executors) * (2 if headless else 1))

                intent_request = {"op": "accept_intent", "args": {"task_id": task}}
                pending = svc.handle_coordinator_pipe_request(intent_request, signer)
                self.assertEqual(pending.get("state"), "pending_human_approval", pending)
                self.assertNotIn("statement", pending)
                final = fixture.card()
                self.assertEqual(final["tool"], "accept_task")
                self.assertEqual({row["name"] for row in final["artifacts"] if
                                  row.get("approvalMode") == "policy_preauthorized"}, set(executors))
                self.assertFalse(fixture.decide(final, token=fixture.medium)["ok"])
                self.assertEqual(fixture.decide(final).get("state"), "approved")
                intent = svc.handle_coordinator_pipe_request(intent_request, signer)
                grant = {**intent["statement"], "signature": "a" * 128}
                request = {"op": "accept_task", "args": {"task_id": task, "actor": "codex", "acceptor_grant": grant}}
                self.assertFalse(svc.handle_coordinator_pipe_request(request, fixture.high)["ok"])
                applied = svc.handle_coordinator_pipe_request(request, signer)
                self.assertTrue(applied.get("applied"), applied)
                self.assertFalse(svc.handle_coordinator_pipe_request(request, signer)["ok"])
        self.assertEqual(svc.task(task)["acceptance_state"], "accepted")
        with svc.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_policy_uses WHERE task_id=?", (task,)).fetchone()[0],
                             2 * len(executors))
            self.assertEqual(db.execute("SELECT sum(used) FROM final_acceptance_approvals").fetchone()[0], 1)
