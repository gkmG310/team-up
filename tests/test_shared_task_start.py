"""SQLite start transaction tests. Windows caller tokens are synthetic."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from trisession.admin_auth import AdminTokenContext
from trisession.approval import ApprovalQueue, Intent, WRITE_TOOLS
from trisession.core import DomainError, Service
from trisession import shared_task_start as start
from trisession import shared_pilot_steps


class SharedTaskStartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.service = Service(Path(temp.name))
        self.service.source = "real"
        self.service._production_mode = self.service._shared_ledger_test = True
        self.service._production_task_preauth = True
        self.service._approval_queue = ApprovalQueue()
        self.service._approval_desktop_mode = "same_desktop_high"
        self.sid = "S-1-5-21-100-100-100-500"
        self.service._approval_sid = self.service._medium_dsh_sid = self.sid
        self.service._approval_deployment_matches = Mock(return_value=True)
        self.service._current_desktop_session = Mock(return_value=5)
        self.deployment = {
            "production_task_preauth": True, "deployment_id": "DEP-SIX-PROD-01234567",
            "ledger_instance_id": "LEDGER-SIX-PROD-01234567", "approval_client_sid": self.sid,
            "trusted_issuers": {"shared-setup": {"key_material": "isolated synthetic fixture only",
                                              "allowed_roles": ["codex"]}},
        }
        self.service._load_deployment = Mock(return_value=(self.deployment, ""))
        with self.service.store.connect() as conn:
            self.service._ensure_control_tables(conn)
            conn.execute("INSERT INTO bindings(role,generation,transport,revoked_at,harness,host,session_id) "
                         "VALUES ('codex','1','self','','codex','codex-desktop','fixture-session')")
            conn.execute("INSERT INTO ledger_meta VALUES (1,?,?,'')",
                         (self.deployment["ledger_instance_id"], self.deployment["deployment_id"]))
            conn.execute("INSERT INTO acceptor_trust_root(id,token_sha256,updated_at,issuer_id,deployment_id,"
                         "ledger_instance_id) VALUES (1,?,'','codex-independent',?,?)",
                         ("f" * 64, self.deployment["deployment_id"], self.deployment["ledger_instance_id"]))
        self.high = AdminTokenContext(self.sid, True, True, "High", "windows_named_pipe_client_token",
                                      session_id=5, identity_complete=True, admin_group_present=True,
                                      admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
        self.medium = replace(self.high, elevated=False, is_admin=False, integrity_level="Medium",
                              admin_group_enabled=False, admin_group_deny_only=True)
        self.draft = {"op": "propose_task", "request_id": "start-" + "c" * 32,
                      "title": "Proof fixture", "scope": "Write within the allocated worktree",
                      "plan": {role: "Check the named branch" for role in ("codex", *start.ROLES)}}

    def propose(self):
        return self.service.handle_coordinator_pipe_request(self.draft, self.medium)

    def test_cancel_pending_draft_is_idempotent_and_old_card_cannot_start(self):
        self.assertEqual(self.propose()["state"], "pending")
        pending = self.card()
        ref = self.draft["request_id"]
        cancel = {"op": "cancel_managed_task", "task_ref": ref, "reason": "test stopped a draft"}
        call = self.service.handle_coordinator_pipe_request
        self.assertFalse(call(cancel, self.high)["ok"])
        result = call(cancel, self.medium)
        self.assertEqual(result, {"ok": True, "state": "cancelled", "taskRef": ref})
        self.assertEqual(call(cancel, self.medium), result)
        self.assertEqual(self.propose()["state"], "cancelled")
        self.assertEqual(self.decide(pending)["state"], "cancelled")
        self.assertEqual(self.service.store.rows("tasks"), [])

    def test_cancel_commits_even_when_fifo_promotion_fails(self):
        from trisession.snapshot import _public_ref

        call = self.service.handle_coordinator_pipe_request
        pending = self._submit_draft("a")
        current = self.decide(self._submit_legacy_draft("b"))["taskId"]
        for ref in (pending["requestId"], _public_ref("TASK", current)):
            with self.subTest(ref=ref), patch.object(
                    start, "_promote", side_effect=DomainError("project_base_unavailable", "fixture")):
                result = call({"op": "cancel_managed_task", "task_ref": ref}, self.medium)
                self.assertEqual(result, {"ok": True, "state": "cancelled", "taskRef": ref,
                                          "promoteDeferred": True, "promoteError": "project_base_unavailable"})
        self.assertEqual(self._draft_status(pending)["state"], "cancelled")
        self.assertEqual(self.service.task(current)["status"], "cancelled")

    def test_cancel_invalidates_unused_final_approval_and_its_history(self):
        from trisession.approval_history import record_history_in_tx
        from trisession.shared_final_approvals import ensure_table
        from trisession.snapshot import _public_ref

        current = self.decide(self._submit_draft("b"))["taskId"]
        with self.service.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ensure_table(db)
            db.execute("INSERT INTO final_acceptance_approvals "
                       "(request_id,task_id,deployment_id,ledger_id,evidence_sha256,summary_json,card_json,"
                       "state,created_at,approved_at,expires_at) "
                       "VALUES ('final-fixture',?,'test','test','test','{}','{}','approved',1,2,9999999999)",
                       (current,))
            record_history_in_tx(db, kind="accept", request_id="final-fixture", title="Test",
                                 summary="", outcome="approved")
            db.commit()
        result = self.service.handle_coordinator_pipe_request(
            {"op": "cancel_managed_task", "task_ref": _public_ref("TASK", current)}, self.medium)
        self.assertTrue(result["ok"], result)
        with self.service.store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT state,used FROM final_acceptance_approvals").fetchone()), ("stale", 0))
            self.assertEqual(tuple(db.execute("SELECT outcome FROM approval_decision_history "
                                              "WHERE kind='accept' AND request_id='final-fixture'").fetchone()), ("stale",))

    def test_unactivated_reservation_can_close_with_or_without_its_directory(self):
        from trisession.task_stop_closeout import _frozen_stop

        base = self.service.store.root.resolve()
        root = base / ("a" * 32)
        attempt = {"task_id": "fixture-reservation", "role": "dsh", "attempt_no": "1", "state": "worktree_reserved",
                   "write_state": "not_delivered", "stop_state": "", "children_stop_state": "",
                   "target_workspace": str(root), "worktree_json": json.dumps({
                       "branch": "teamup/fixture-reservation/dsh/a1", "execution_origin": "headless_cli",
                   })}
        acl = Mock()
        with patch.object(self.service, "_worktree_policy", return_value=({"worktree_parent": str(base)}, acl)):
            self.assertIsNone(_frozen_stop(self.service, self.deployment, attempt, False))
            root.mkdir()
            actual, _, identity = _frozen_stop(self.service, self.deployment, attempt, False)
            self.assertEqual(actual, root)
            acl.verify.assert_called_once_with(root, writable=False, expected_root=identity, require_no_write_handles=True)
            with self.assertRaisesRegex(DomainError, "仍有执行端未确认停止"):
                _frozen_stop(self.service, self.deployment, {**attempt, "state": "claimed"}, False)

    def test_ambiguous_launch_failure_is_not_runner_stop_proof(self):
        from trisession.task_stop_closeout import managed_runner_finished

        reported = {"outcome": "launch_failed", "exitCode": 0, "outputSha256": "a" * 64, "sessionSha256": ""}
        for reason in (None, "spawn_error", "cli_pin"):
            with self.subTest(reason=reason):
                payload = {**reported, **({"reasonCode": reason} if reason else {})}
                self.assertIs(managed_runner_finished({"state": "failed", "result": payload}), reason == "cli_pin")

    def test_waiting_native_desktop_closeout_gets_verified_before_release(self):
        from trisession.task_stop_closeout import _frozen_stop

        root = self.service.store.root.resolve()
        attempt = {"task_id": "fixture-native-wait", "role": "kimiwork", "attempt_no": "1",
                   "state": "manual_awaiting_claim", "write_state": "not_delivered",
                   "stop_state": "", "children_stop_state": "", "worktree_json": json.dumps({
                       "dispatch_mode": "manual_wake", "execution_origin": "native_desktop",
                   })}
        acl = Mock()
        evidence = (root, acl, (1, 2))
        with patch.object(self.service, "_manual_worktree_acl", return_value=evidence):
            self.assertEqual(_frozen_stop(self.service, self.deployment, attempt, False), evidence)
            acl.verify.assert_called_once_with(root, writable=False, expected_root=(1, 2), require_no_write_handles=True)
            with self.assertRaises(DomainError):
                _frozen_stop(self.service, self.deployment, {**attempt, "write_state": "unknown"}, False)

    def bind_project(self, project_id, repo=None):
        from trisession.lead_router import compute_blueprint_digest
        from trisession.project_repository import inspect_project_repository

        if repo is None:
            repo = self.service.root / "business"
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Team Up", "-c",
                            "user.email=team@example.test", "commit", "--allow-empty", "-m", "Business base"],
                           check=True, capture_output=True)
        workspace, head = inspect_project_repository(str(repo))
        workflow = {"complexityTier": "L1", "strategyId": "multi", "maxReviewRounds": 2,
                    "gates": {f"gate{i}": True for i in range(1, 5)}}
        self.draft.update(projectId=project_id, projectWorkspace=workspace, blueprintId="bp-business",
                          revision=1, expectedRevision=1, workflow=workflow, baseCommit=head)
        self.draft.setdefault("exclusivePaths", {role: [role + ".txt"] for role in self.draft["plan"] if role != "codex"})
        self.draft["blueprintDigest"] = compute_blueprint_digest({**self.draft, **workflow})
        revision = {k: self.draft[k] for k in ("projectId", "blueprintId", "revision", "blueprintDigest")}
        registered = self.service.handle_coordinator_pipe_request(
            {"op": "register_blueprint_revision", **revision, "expectedRevision": 0}, self.medium)
        self.assertTrue(registered.get("ok"), registered)
        return workspace, head

    def test_pending_projection_is_project_and_session_scoped(self):
        call = self.service.handle_coordinator_pipe_request
        query = {"op": "pending_drafts_summary", "project_id": "proj-a"}
        self.draft.update(scope="Bearer abcdefghijklmnopq12345")
        self.bind_project("proj-a")
        self.assertTrue(self.propose()["ok"])
        projected = call(query, self.medium)["drafts"]
        self.assertEqual([item["requestId"] for item in projected], [self.draft["request_id"]])
        self.assertEqual(projected[0]["projectId"], "proj-a")
        self.assertNotIn("abcdefghijklmnopq12345", str(projected))
        self.assertFalse({"displayedDigest", "requestArgs", "argsSha", "desktopSid"} & projected[0].keys())
        self.assertEqual(call({**query, "project_id": "proj-b"}, self.medium)["drafts"], [])
        for token in (self.high, replace(self.medium, session_id=4), replace(self.medium, user_sid="S-1-5-18"),
                      replace(self.medium, ui_access=True)):
            with self.subTest(token=token):
                self.assertFalse(call(query, token)["ok"])

    def card(self, request_id=None):
        with patch("trisession.admin_auth.active_console_session_id", return_value=5):
            pending = self.service.handle_coordinator_pipe_request({"op": "approval_pending"}, self.high)
        return (pending["requests"][0] if request_id is None
                else next(card for card in pending["requests"] if card["requestId"] == request_id))

    def test_business_start_requires_signed_canonical_repository_and_live_head(self):
        self.draft["plan"] = {"codex": "Read only", "dsh": "Implement the approved files"}
        self.draft["projectId"] = "proj-business"
        self.assertEqual(self.propose()["code"], "project_repo_invalid")
        workspace, base = self.bind_project("proj-business")
        self.service._headless_runner_roles = ("codex",)
        read_only = dict(self.draft, plan={"codex": "Read only"}, exclusivePaths={})
        self.assertEqual(self.service.handle_coordinator_pipe_request(read_only, self.medium)["code"],
                         "external_write_paths_required")
        other = Path(workspace).with_name("other-business")
        subprocess.run(["git", "clone", "--no-local", workspace, str(other)], check=True, capture_output=True)
        self.draft["projectWorkspace"] = str(other)
        self.assertEqual(self.propose()["code"], "blueprint_revision_conflict")
        self.draft.update(projectWorkspace=workspace, baseCommit="0" * len(base))
        self.assertEqual(self.propose()["code"], "worktree_base_mismatch")
        self.draft["baseCommit"] = base
        self.assertEqual(self.propose()["state"], "pending")
        card = self.card()
        self.assertEqual((card["projectWorkspace"], card["baseCommit"]), (workspace, base))
        subprocess.run(["git", "-C", workspace, "-c", "user.name=Team Up", "-c",
                        "user.email=team@example.test", "commit", "--allow-empty", "-m", "Advance"],
                       check=True, capture_output=True)
        self.assertEqual(self.decide(card)["code"], "worktree_base_mismatch")
        self.assertFalse(self.service.store.rows("tasks"))

    def test_protected_start_normalizes_business_write_domains_and_rejects_overlaps(self):
        self.draft.update(plan={"codex": "Read only", "dsh": "Implement the backend", "opencode": "Implement UI"})
        long_path = "backend/" + "a" * 120
        self.draft["exclusivePaths"] = {"dsh": [long_path + "/**"], "opencode": ["ui/"]}
        self.assertEqual(self.propose()["state"], "pending")
        paths = {row["participant"]: row["exclusive_paths"] for row in self.card()["draft"]["plan"]
                 if "exclusive_paths" in row}
        self.assertEqual(paths["dsh"], [long_path])
        self.assertEqual(paths["opencode"], ["ui"])
        self.draft["exclusivePaths"]["opencode"] = ["BACKEND/"]
        self.assertEqual(self.propose()["code"], "cli_write_paths_overlap")
        self.draft["exclusivePaths"]["opencode"] = ["frontend/*/dist"]
        self.assertEqual(self.propose()["code"], "invalid_exclusive_path")
        self.draft["exclusivePaths"]["opencode"] = [long_path + "b"]
        self.assertEqual(self.propose()["code"], "exclusive_path_too_long_max_128")

    def decide(self, card, decision="approve", token=None, **change):
        return self.service.handle_coordinator_pipe_request(
            {"op": "approval_decide", "request_id": card["requestId"],
             "displayed_digest": card["displayedDigest"], "decision": decision, **change}, token or self.high)

    def test_dispatch_exception_keeps_reservation_and_records_only_a_reason_code(self):
        issuer = self.deployment["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        self.assertEqual(self.propose()["state"], "pending")
        task = self.decide(self.card())["taskId"]
        request = {"op": "shared_pilot_step", "step_id": "fixture-dispatch",
                   "task_id": task, "action": "dispatch", "payload": {"roles": ["codex"]}}
        with patch.object(self.service, "_shared_codex_summary_root", return_value=self.service.root), \
             patch.object(self.service, "dispatch",
                          side_effect=DomainError("worktree_binding_stale", "private diagnostic data")) as call:
            with self.assertRaises(DomainError):
                self.service._execute_shared_pilot_step(request, self.deployment)
            readback = self.service._execute_shared_pilot_step(request, self.deployment)
        call.assert_called_once()
        self.assertEqual(readback["state"], "unknown")
        self.assertEqual(readback["result"], {
            "ok": False, "role": "codex", "phase": "unknown", "code": "worktree_binding_stale",
        })
        self.assertEqual(self.service.store.rows("attempts", task_id=task), [])

    def test_propose_cli_accepts_powershell_bom_and_normalizes_hex_id(self):
        from scripts import approval_window

        proposal = {key: value for key, value in self.draft.items() if key != "op"}
        proposal["request_id"] = "start-" + "C" * 32
        draft_file = self.service.root / "draft.json"
        draft_file.write_bytes(json.dumps(proposal).encode("utf-8-sig"))
        descriptor = {"coordinator_pipe": "fixture", "pipe_io_timeout_sec": 1,
                      "service_sid": self.sid, "service_sid_mode": "token_user"}
        with patch("sys.argv", ["approval_window.py", "--config-dir", str(self.service.root),
                                "propose", str(draft_file)]), \
             patch.object(approval_window, "load_coordinator_client", return_value=descriptor), \
             patch.object(approval_window, "call_admin_pipe",
                          side_effect=lambda _pipe, request, **_: self.service.handle_coordinator_pipe_request(
                              request, self.medium)), \
             patch("builtins.print") as output:
            self.assertEqual(approval_window.main(), 0)
        self.assertEqual(json.loads(output.call_args.args[0])["requestId"], self.draft["request_id"])
        self.assertEqual(self.propose()["state"], "pending")
        with self.service.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM shared_task_drafts").fetchone()[0], 1)

    def test_high_can_issue_taskless_manual_challenge_and_renew_only_after_expiry(self):
        issuer = self.deployment["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        with self.service.store.connect() as conn:
            conn.execute("INSERT INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,verified) "
                         "VALUES ('kimiwork','1','mcp-claim','','kimiwork','kimi-work-desktop','manual-fixture','0')")
        request = {"op": "shared_pilot_step", "step_id": "bind-first", "task_id": "",
                   "action": "issue_binding_challenge", "payload": {"role": "kimiwork"}}
        self.assertFalse(self.service.handle_coordinator_pipe_request(request, self.medium)["ok"])
        initial = self.service.handle_coordinator_pipe_request(request, self.high)
        self.assertTrue(initial["ok"], initial)
        self.assertRegex(initial["result"]["challenge"], r"^[a-f0-9]{64}$")
        self.assertEqual(self.service.store.rows("tasks"), [])
        renew = {**request, "step_id": "bind-renew"}
        self.assertEqual(self.service.handle_coordinator_pipe_request(renew, self.high)["code"],
                         "binding_challenge_active")
        with self.service.store.connect() as conn:
            conn.execute("UPDATE bindings SET verified='1', verified_at=? WHERE role='kimiwork'", (start.utcnow(),))
            conn.execute("UPDATE shared_binding_challenges SET expires_at=0")
        self.assertEqual(self.service.handle_coordinator_pipe_request(renew, self.high)["code"],
                         "binding_already_verified")
        with self.service.store.connect() as conn:
            conn.execute("UPDATE bindings SET verified_at='2020-01-01T00:00:00Z' WHERE role='kimiwork'")
        original_rows = self.service.store.rows
        with patch.object(self.service.store, "rows") as rows:
            rows.side_effect = lambda table, **kw: (
                [{"write_state": "writing", "stop_state": "", "children_stop_state": ""}]
                if table == "attempts" and kw == {"role": "kimiwork"} else original_rows(table, **kw))
            self.assertEqual(self.service.handle_coordinator_pipe_request(renew, self.high)["code"],
                             "binding_challenge_write_locked")
        refreshed = self.service.handle_coordinator_pipe_request(renew, self.high)
        self.assertTrue(refreshed["ok"], refreshed)
        self.assertNotEqual(refreshed["result"]["challenge"], initial["result"]["challenge"])
        self.assertEqual(self.service.binding("kimiwork")["generation"], "1")

    def test_medium_can_only_stage_and_high_approval_commits_once(self):
        pending = self.propose()
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(self.service.store.rows("tasks"), [])
        card = self.card()
        self.assertEqual(card["draft"]["title"], self.draft["title"])
        self.assertFalse(self.decide(card, token=self.medium)["ok"])
        self.assertFalse(self.decide(card, displayed_digest="e" * 64)["ok"])
        committed = self.decide(card)
        self.assertEqual(committed["state"], "committed")
        self.assertEqual(self.decide(card), committed)
        task = committed["taskId"]
        self.assertTrue(self.service._plan_confirmed(task))
        self.assertEqual(len(self.service.store.rows("tasks")), 1)
        self.assertEqual(len(self.service.store.rows("branches", task_id=task)), 6)
        tool = "trisession_claim_task"
        with self.service.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT action FROM consumed_grants").fetchone()[0], "create_task")
            conn.execute("UPDATE branches SET current_attempt='1' WHERE task_id=? AND role='dsh'", (task,))
            start.require_policy(conn, self.service, task, "dsh", tool, 1)
            with self.assertRaises(DomainError):
                start.require_policy(conn, self.service, task, "dsh", "accept_task", 1)
            with self.assertRaises(DomainError):
                start.require_policy(conn, self.service, task, "dsh", tool, 2)
            conn.execute("UPDATE tasks SET scope='different' WHERE task_id=?", (task,))
            with self.assertRaises(DomainError):
                start.require_policy(conn, self.service, task, "dsh", tool, 1)

    def test_database_failure_does_not_create_task_confirm_plan_or_consume_card(self):
        self.assertTrue(self.propose()["ok"])
        card = self.card()
        with self.service.store.connect() as conn:
            conn.execute("CREATE TRIGGER veto_start BEFORE INSERT ON task_preauthorizations "
                         "BEGIN SELECT RAISE(ABORT,'synthetic disk failure'); END")
        self.assertFalse(self.decide(card)["ok"])
        with self.service.store.connect() as conn:
            for table in ("tasks", "branches", "plan_confirmations", "task_preauthorizations", "consumed_grants"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.decide(card, "status")["state"], "pending")
        self.assertEqual(self.decide(card, "reject")["state"], "rejected")
        self.assertEqual(self.decide(card)["state"], "rejected")

    def _submit_draft(self, hex_digit, *, plan=None):
        request = {**self.draft, "request_id": "start-" + hex_digit * 32}
        if plan is not None:
            request["plan"] = plan
        reply = self.service.handle_coordinator_pipe_request(request, self.medium)
        self.assertEqual(reply["state"], "pending")
        return self.card(request["request_id"])

    def _legacy_propose(self, req=None):
        # Replay the admission behavior that existed before write-scope reservation.
        with patch.object(start, "validate_start_scope"):
            return self.service.handle_coordinator_pipe_request(req or self.draft, self.medium)

    def _submit_legacy_draft(self, hex_digit, *, plan=None):
        request = {**self.draft, "request_id": "start-" + hex_digit * 32}
        if plan is not None:
            request["plan"] = plan
        reply = self._legacy_propose(request)
        self.assertEqual(reply.get("state"), "pending", reply)
        return self.card(request["request_id"])

    def _seed_legacy_approval(self, card):
        # Seed the evidence a previous release would already have written.
        plan, environment = start._approval_pins(self.service, self.deployment, card, self.sid)
        if card.get("projectWorkspace"):
            self.service._worktree_policy({"base": card["baseCommit"]}, approved=card, import_approved=True)
        request_id = card["requestId"]
        with self.service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            start.ensure_tables(conn)
            changed = conn.execute("UPDATE shared_task_drafts SET state='queued' WHERE request_id=? AND state='pending'",
                                   (request_id,))
            self.assertEqual(changed.rowcount, 1)
            conn.execute(
                "INSERT INTO shared_task_queue (request_id,approved_by_sid,displayed_digest,plan_digest,environment_digest) "
                "VALUES (?,?,?,?,?)", (request_id, self.sid, card["displayedDigest"], plan, environment),
            )
            start._record_draft_history(conn, request_id, card, 5, "queued")
            conn.commit()
        return self._draft_status(card)

    def _draft_status(self, card):
        return self.service.handle_coordinator_pipe_request(
            {"op": "task_draft_status", "request_id": card["requestId"]}, self.medium)

    def test_external_fifo_uses_approved_objects_after_source_moves(self):
        from trisession.core import project_staging_path

        active = self.decide(self._submit_draft("a"))["taskId"]
        owned = self.service.root / "deployment"
        for name in ("projects", "worktree-main", "attempts"):
            (owned / name).mkdir(parents=True)
        policy = {"staging_repo": str(owned / "staging.git"), "main_repo": str(owned / "worktree-main"),
                  "worktree_parent": str(owned / "attempts"), "pilot_base": "a" * 40}
        self.deployment.update(attempt_worktree=policy, config_path=str(owned / "deployment.json"),
                               service_sid=self.sid, dsh_medium_client_sid=self.sid)
        self.draft["plan"] = {"codex": "Check the handback", "dsh": "Implement"}
        workspace, base = self.bind_project("proj-fifo")
        pending = self._submit_legacy_draft("b")
        staging = project_staging_path(self.deployment, "proj-fifo")
        self.assertFalse(staging.exists())
        with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                patch("trisession.worktree_acl.WindowsWorktreeAcl"):
            self.assertEqual(self._seed_legacy_approval(pending)["state"], "queued")
            self.assertTrue(staging.is_dir())
            Path(workspace).rename(Path(workspace).with_name("business-moved"))
            with self.service.store.connect() as conn:
                conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
            start._promote(self.service, self.deployment, 5)
            start._promote(self.service, self.deployment, 5)
        self.assertEqual(self._draft_status(pending)["state"], "committed")
        self.assertEqual(len(self.service.store.rows("tasks")), 2)
        self.assertEqual(subprocess.run(["git", "-C", str(staging), "show-ref", "--hash", "refs/heads/pilot-base"],
                                        capture_output=True, check=True, text=True).stdout.strip(), base)

    @unittest.skipUnless(os.name == "nt", "requires real Windows NTFS ACLs")
    def test_external_approval_imports_into_real_protected_ntfs(self):
        from trisession.admin_auth import get_current_windows_token_identity, verify_protected_path
        from trisession.attempt_worktree import _git
        from trisession.core import digest, project_staging_path
        from trisession.worktree_acl import _open, _set_acl

        sid = get_current_windows_token_identity().user_sid
        temp = tempfile.TemporaryDirectory(prefix="TeamUp-test-", dir=os.environ["ProgramData"])
        self.addCleanup(temp.cleanup)
        owned = Path(temp.name)
        # Reproduce the installed DACL topology and create the repo as its
        # registered owner. Named-pipe token envelopes remain fixture inputs.
        trusted = {"S-1-5-18", "S-1-5-32-544", sid}
        with _open(owned, access=0x00060000) as (handle, _):
            _set_acl(handle, [(value, 0x1F01FF, 3) for value in sorted(trusted)])
        for name in ("projects", "worktree-main", "attempts"):
            (owned / name).mkdir()
        project_acl = [(value, 0x1301BF if value == sid else 0x1F01FF, 3)
                       for value in sorted(trusted)]
        with _open(owned / "projects", access=0x00060000) as (handle, _):
            _set_acl(handle, project_acl)
        config = owned / "deployment.json"
        config.write_text("{}", encoding="utf-8")
        self.assertTrue(verify_protected_path(config, service_sid=sid, private=True))
        self.deployment.update(
            config_path=str(config), service_sid=sid, dsh_medium_client_sid=self.sid,
            attempt_worktree={"staging_repo": str(owned / "staging.git"),
                              "main_repo": str(owned / "worktree-main"),
                              "worktree_parent": str(owned / "attempts"), "pilot_base": "a" * 40},
        )
        self.draft["plan"] = {"codex": "Review", "dsh": "Implement"}
        workspace, base = self.bind_project("proj-666f4a53ce85")
        self.assertEqual(self.propose()["state"], "pending")
        card = self.card()
        refused = self.decide(card, token=self.medium)
        self.assertFalse(refused["ok"])
        repo = project_staging_path(self.deployment, "proj-666f4a53ce85")
        self.assertFalse(repo.exists())
        with _open(repo.parent.parent, access=0x00060000) as (handle, _):
            _set_acl(handle, [*project_acl, ("S-1-5-32-545", 0x1F01FF, 3)])
            try:
                blocked = self.decide(card)
                self.assertEqual(blocked["code"], "project_staging_acl_unverified", blocked)
                self.assertFalse(self.service.store.rows("tasks"))
                self.assertFalse(repo.exists())
            finally:
                _set_acl(handle, project_acl)
        result = self.decide(card)
        self.assertEqual(result.get("state"), "committed", result)
        self.assertEqual(self.decide(card), result)
        self.assertEqual(len(self.service.store.rows("tasks")), 1)
        expected = "refs/bases/" + digest([workspace, base])
        self.assertEqual(_git(repo, "rev-parse", "--verify", expected).decode().strip(), base)

    def test_queue_follows_high_approval_order_and_stays_blocked_until_physical_stop(self):
        active = self.decide(self._submit_draft("c"))["taskId"]
        first_submitted = self._submit_legacy_draft("d")
        next_submitted = self._submit_legacy_draft("e")
        self.assertFalse(self.decide(next_submitted, token=self.medium)["ok"])
        self.assertFalse(self.decide(next_submitted, displayed_digest="f" * 64)["ok"])
        queued = self._seed_legacy_approval(next_submitted)
        self.assertEqual(queued, {"ok": True, "requestId": next_submitted["requestId"],
                                  "state": "queued", "position": 1})
        self.assertEqual(self.decide(next_submitted), queued)
        self.assertEqual(self._seed_legacy_approval(first_submitted)["position"], 2)
        with self.service.store.connect() as conn:
            self.assertEqual(start.queue_projection(conn, 5), {"pendingCount": 0, "queuedCount": 2})
            self.assertEqual(start.queue_projection(conn, 6), {"pendingCount": 0, "queuedCount": 0})
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM task_preauthorizations").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
            conn.execute("UPDATE tasks SET status='paused' WHERE task_id=?", (active,))
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(next_submitted), queued)
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='cancelled' WHERE task_id=?", (active,))
            conn.execute("UPDATE branches SET status='blocked',pause_state='pending',current_attempt='1', "
                         "pause_attempt='1',blocker='已暂停派工' WHERE task_id=? AND role='dsh'", (active,))
            conn.execute("INSERT INTO attempts(task_id,role,attempt_no,state,write_state,stop_state,children_stop_state) "
                         "VALUES (?,'dsh','1','needs_verification','unknown','','')", (active,))
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(next_submitted), queued)
        self.assertEqual(len(self.service.store.rows("tasks")), 1)
        with self.service.store.connect() as conn:
            conn.execute("UPDATE attempts SET stop_state='confirmed' WHERE task_id=?", (active,))
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(next_submitted), queued)
        with self.service.store.connect() as conn:
            conn.execute("UPDATE attempts SET children_stop_state='confirmed',state='stopped',write_state='stopped' "
                         "WHERE task_id=?", (active,))
            conn.execute("UPDATE shared_task_drafts SET expires_at=0 WHERE state='queued'")
        start.advance(self.service, self.deployment)
        promoted = self._draft_status(next_submitted)
        self.assertEqual(promoted["state"], "committed")
        self.assertTrue(self.service._plan_confirmed(promoted["taskId"]))
        self.assertEqual(self.service.branch(active, "dsh")["pause_state"], "pending")
        self.assertEqual(self._draft_status(first_submitted)["position"], 1)
        self.assertEqual(len(self.service.store.rows("tasks")), 2)
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (promoted["taskId"],))
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(first_submitted)["state"], "committed")
        self.assertEqual(len(self.service.store.rows("tasks")), 3)

    def test_stale_head_retires_even_when_the_next_head_has_a_transaction_error(self):
        active = self.decide(self._submit_draft("c"))["taskId"]
        stale = self._submit_legacy_draft("d", plan={"codex": "Review", "kimicode": "Execute"})
        valid = self._submit_legacy_draft("e", plan={"codex": "Review", "dsh": "Execute"})
        self.assertEqual(self._seed_legacy_approval(stale)["position"], 1)
        self.assertEqual(self._seed_legacy_approval(valid)["position"], 2)
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
            conn.execute("INSERT INTO bindings(role,generation,harness,host,session_id) "
                         "VALUES ('kimicode','1','kimicode','kimi-code-desktop','new-binding')")
            conn.execute("CREATE TRIGGER veto_queue_start BEFORE INSERT ON task_preauthorizations "
                         "BEGIN SELECT RAISE(ABORT,'synthetic disk failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(stale)["state"], "stale")
        self.assertEqual(self._draft_status(valid)["position"], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(valid)["position"], 1)
        self.assertEqual(len(self.service.store.rows("tasks")), 1)
        with self.service.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants").fetchone()[0], 1)
            conn.execute("DROP TRIGGER veto_queue_start")
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(valid)["state"], "committed")

    def test_busy_and_unavailable_head_keeps_its_fifo_position(self):
        active = self.decide(self._submit_draft("c"))["taskId"]
        first = self._submit_legacy_draft("d", plan={"codex": "Review", "dsh": "Execute"})
        second = self._submit_legacy_draft("e", plan={"codex": "Review", "opencode": "Execute"})
        self.assertEqual(self._seed_legacy_approval(first)["position"], 1)
        self.assertEqual(self._seed_legacy_approval(second)["position"], 2)
        with self.service.store.connect() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
        original = start._approval_pins

        def probe(code):
            def check(service, deployment, card, sid, *, queued_pins=None):
                if card["requestId"] == first["requestId"]:
                    raise DomainError(code, "fixture")
                return original(service, deployment, card, sid, queued_pins=queued_pins)
            return check

        for code in ("task_queue_busy", "cli_execution_unavailable", "desktop_execution_unavailable",
                     "project_repo_unreadable", "project_staging_unavailable", "project_base_pin_unreadable",
                     "project_base_unavailable"):
            with self.subTest(code=code), patch.object(start, "_approval_pins", side_effect=probe(code)):
                start.advance(self.service, self.deployment)
                self.assertEqual(self._draft_status(first)["position"], 1)
                self.assertEqual(self._draft_status(second)["position"], 2)
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(first)["state"], "committed")
        self.assertEqual(self._draft_status(second)["position"], 1)

    def test_corrupted_fifo_card_is_stale_without_poisoning_scoped_history_or_next_start(self):
        from trisession.approval_history import query_history_with_conn

        active = self.decide(self._submit_draft("c"))["taskId"]
        first, second = self._submit_legacy_draft("d"), self._submit_legacy_draft("e")
        self.assertEqual(self._seed_legacy_approval(first)["position"], 1)
        self.assertEqual(self._seed_legacy_approval(second)["position"], 2)
        with self.service.store.connect() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
            db.execute("UPDATE shared_task_drafts SET card_json='not-json' WHERE request_id=?", (first["requestId"],))
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(second)["state"], "committed")
        response = start.draft_status(self.service, {
            "op": "draft_status", "request_id": first["requestId"], "include_project": True,
        }, 5)
        self.assertEqual((response["state"], response["projectId"]), ("stale", "proj-default"))
        with self.service.store.connect() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for draft, expected in ((first, "stale"), (second, "used")):
                result = query_history_with_conn(db, high_detail=False, project_id="proj-default",
                                                 desktop_session=5, task_ref=draft["requestId"])
                item, = result["items"]
                self.assertEqual(item["outcome"], expected)
                self.assertEqual(item["title"], "Proof fixture")
        self.assertEqual(len(self.service.store.rows("tasks")), 2)

    def test_cli_identity_required_at_proposal_and_bound_at_start_and_queue_promotion(self):
        active = self.decide(self._submit_draft("c"))["taskId"]
        self.service._headless_runner_roles = ("kimicode",)
        self.service._headless_require_cli_identity = True
        self.draft.update(request_id="start-" + "d" * 32, plan={"codex": "Review", "kimicode": "Execute"})
        self.assertEqual(self._legacy_propose()["code"], "headless_cli_identity_unverified")
        original = {"cliSha256": "a" * 64, "cliVersion": "2.8.1", "trustMode": "pinned_sha256",
                    "cliIdentityDigest": "b" * 64}
        updated = {**original, "cliSha256": "c" * 64, "cliVersion": "2.9.0",
                   "trustMode": "authenticode_publisher", "cliIdentityDigest": "d" * 64}
        observations = {"kimicode": (time.monotonic(), original)}
        self.service._headless_cli_identities = observations
        self.service._headless_runner_live = {"kimicode": time.monotonic()}
        self.assertEqual(self._legacy_propose()["state"], "pending")
        card = self.card()
        self.assertEqual(card["cliExecutionIdentities"], {"kimicode": original})
        observations["kimicode"] = (time.monotonic(), updated)
        with patch.object(start, "validate_start_scope"):
            self.assertEqual(self.decide(card)["code"], "stale")
        observations["kimicode"] = (time.monotonic(), original)
        self.assertEqual(self._seed_legacy_approval(card)["state"], "queued")
        second = self._submit_legacy_draft("e", plan={"codex": "Review", "dsh": "Execute"})
        self.assertEqual(self._seed_legacy_approval(second)["position"], 2)
        observations["kimicode"] = (time.monotonic(), updated)
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
        del self.service._headless_runner_live["kimicode"]
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(card)["position"], 1)
        self.service._headless_runner_live["kimicode"] = time.monotonic()
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(card)["state"], "stale")
        self.assertEqual(self._draft_status(second)["state"], "committed")
        self.assertEqual(len(self.service.store.rows("tasks")), 2)

    def test_cold_runner_and_missing_identity_preserve_approved_fifo(self):
        active = self.decide(self._submit_draft("c"))["taskId"]
        self.service._headless_runner_roles = ("dsh",)
        self.service._headless_require_cli_identity = True
        identity = {"cliSha256": "a" * 64, "cliVersion": "1.0", "trustMode": "pinned_sha256",
                    "cliIdentityDigest": "b" * 64}
        with self.service.store.connect() as db:
            db.execute("INSERT INTO bindings(role,generation,harness,host,session_id,verified,verified_at) "
                       "VALUES ('dsh','1','dsh','dsh-desktop','runner','1',?)", (start.utcnow(),))
        self.draft.update(executionModes={"dsh": "cli"})
        self.service._headless_cli_identities = {"dsh": (time.monotonic(), identity)}
        self.service._headless_runner_live = {"dsh": time.monotonic()}
        first = self._submit_legacy_draft("d", plan={"codex": "Review", "dsh": "Execute"})
        self.assertEqual(self._seed_legacy_approval(first)["position"], 1)
        with self.service.store.connect() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
        self.service._headless_cli_identities.clear()
        self.service._headless_runner_live.clear()
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(first)["position"], 1)
        self.service._headless_runner_live["dsh"] = time.monotonic()
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(first)["position"], 1)
        self.service._headless_cli_identities["dsh"] = (time.monotonic(), identity)
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(first)["state"], "committed")
        self.assertEqual(len(self.service.store.rows("tasks")), 2)

    def test_revoked_frozen_binding_retires_head_even_with_offline_runner(self):
        active = self.decide(self._submit_draft("c"))["taskId"]
        self.service._headless_runner_roles = ("dsh",)
        self.service._headless_runner_live = {"dsh": time.monotonic()}
        self.service._headless_cli_identities = {"dsh": (time.monotonic(), {
            "cliSha256": "a" * 64, "cliVersion": "1.0", "trustMode": "pinned_sha256", "cliIdentityDigest": "b" * 64,
        })}
        with self.service.store.connect() as db:
            db.execute("INSERT INTO bindings(role,generation,harness,host,session_id,verified,verified_at) "
                       "VALUES ('dsh','1','dsh','dsh-desktop','runner','1',?)", (start.utcnow(),))
        self.draft["executionModes"] = {"dsh": "cli"}
        first = self._submit_legacy_draft("d", plan={"codex": "Review", "dsh": "Execute"})
        self.assertEqual(self._seed_legacy_approval(first)["position"], 1)
        del self.draft["executionModes"]
        second = self._submit_legacy_draft("e", plan={"codex": "Review", "opencode": "Execute"})
        self.assertEqual(self._seed_legacy_approval(second)["position"], 2)
        with self.service.store.connect() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE task_id=?", (active,))
            db.execute("UPDATE bindings SET revoked_at=? WHERE role='dsh'", (start.utcnow(),))
        self.service._headless_runner_live.clear()
        self.service._headless_cli_identities.clear()
        start.advance(self.service, self.deployment)
        self.assertEqual(self._draft_status(first)["state"], "stale")
        self.assertEqual(self._draft_status(second)["state"], "committed")

    def test_legacy_draft_migration_preserves_existing_pending_and_committed_rows(self):
        active_card = self._submit_draft("c")
        active = self.decide(active_card)
        next_card = self._submit_legacy_draft("d")
        with self.service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE shared_task_queue")
            conn.execute("ALTER TABLE shared_task_drafts RENAME TO fixture_new")
            conn.execute("CREATE TABLE shared_task_drafts (request_id TEXT PRIMARY KEY,args_sha TEXT NOT NULL,"
                         "card_json TEXT NOT NULL,desktop_session INTEGER NOT NULL,expires_at REAL NOT NULL,"
                         "state TEXT NOT NULL CHECK(state IN ('pending','rejected','committed')),task_id TEXT UNIQUE)")
            conn.execute("INSERT INTO shared_task_drafts SELECT * FROM fixture_new")
            conn.execute("DROP TABLE fixture_new")
            conn.execute("COMMIT")
        self.assertEqual(self._draft_status(next_card)["state"], "pending")
        self.assertEqual(self._seed_legacy_approval(next_card)["position"], 1)
        self.assertEqual(self._draft_status(active_card), active)

    def test_scheduler_waits_for_approval_and_holds_unknown_dispatch(self):
        self.assertTrue(self.propose()["ok"])
        with patch.object(self.service, "_execute_shared_pilot_step") as step:
            start.advance(self.service, self.deployment)
            step.assert_not_called()
            approved = self.decide(self.card())
            task_id = approved["taskId"]
            start.advance(self.service, self.deployment)
            request = step.call_args.args[0]
            self.assertEqual(request["payload"], {"roles": ["codex"]})
            with self.service.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                shared_pilot_steps.begin(conn, step_id=request["step_id"], task_id=task_id,
                                         action="dispatch", args=request["payload"])
                conn.execute("COMMIT")
            step.reset_mock()
            start.advance(self.service, self.deployment)
            step.assert_not_called()

    def test_scheduler_recovers_unknown_native_dispatch_when_closeout_is_blocked(self):
        task_id = self.decide(self._submit_draft("c", plan={"codex": "Review", "dsh": "Execute"}))["taskId"]
        step_id = f"run-{task_id}-dispatch-dsh"
        self.service.store.record("fixture", rows={
            "branches": self.service._branch_put(task_id, "dsh", status="blocked", current_attempt="1"),
            "attempts": {"task_id": task_id, "role": "dsh", "attempt_no": "1", "state": "needs_verification",
                         "delivery_id": "native-delivery", "worktree_json": '{"dispatch_mode":"native"}',
                         "write_state": "unknown"},
        })
        with self.service.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            shared_pilot_steps.begin(db, step_id=step_id, task_id=task_id, action="dispatch", args={"roles": ["dsh"]})
            db.commit()
        with patch.object(self.service, "_execute_shared_pilot_step", return_value={"ok": False}) as action:
            start.advance(self.service, self.deployment)
            request, _ = action.call_args.args
            self.assertEqual(request["action"], "verify_delivery")
            self.assertEqual(request["payload"], {"role": "dsh"})
            self.assertEqual(action.call_count, 1)
        self.assertEqual(self.service.attempt(task_id, "dsh", 1)["write_state"], "unknown")

    def test_pool_closed_cannot_send_mcp_message(self):
        task_id = self.decide(self._submit_draft("c", plan={"codex": "Review", "dsh": "Execute"}))["taskId"]
        with self.service.store.connect() as db:
            db.execute("UPDATE tasks SET status='pool_closed' WHERE task_id=?", (task_id,))
        with patch.object(self.service, "_mcp_binding", return_value={"generation": "1"}):
            with self.assertRaises(DomainError) as rejected:
                self.service.send_mcp_message(endpoint={"sessionKey": "dsh"}, task_id=task_id, to_role="codex",
                                              kind="question", body="late delivery")
        self.assertEqual(rejected.exception.code, "task_closed")
        self.assertFalse(self.service.store.rows("messages", task_id=task_id))

    def test_legacy_cancel_request_cannot_reopen_pool_closed(self):
        task_id = self.decide(self._submit_draft("c"))["taskId"]
        with self.service.store.connect() as db:
            db.execute("UPDATE tasks SET status='pool_closed',acceptance_state='failed' WHERE task_id=?", (task_id,))
        with patch.object(self.service, "_verify_controller_operation_grant"), self.assertRaises(DomainError) as rejected:
            self.service.cancel_request(task_id=task_id, actor="codex")
        self.assertEqual(rejected.exception.code, "task_closed")
        self.assertEqual(self.service.task(task_id)["status"], "pool_closed")

    def test_scheduler_continues_after_one_role_fails_before_dispatch_reservation(self):
        self.assertTrue(self.propose()["ok"])
        self.assertEqual(self.decide(self.card())["state"], "committed")
        self.deployment["attempt_worktree"] = {"pilot_base": "a" * 40}
        binding = {"verified": "1", "verified_at": start.utcnow()}
        with patch.object(self.service, "binding", return_value=binding), \
             patch.object(start, "execution_capabilities", return_value={"desktopReady": True, "cliReady": False}), \
             patch.object(self.service, "_execute_shared_pilot_step",
                          side_effect=({"ok": False, "code": "worktree_session_busy"},
                                       OSError("host unavailable"), {"ok": True, "state": "committed"})) as step:
            start.advance(self.service, self.deployment)
        self.assertEqual([call.args[0]["payload"]["roles"] for call in step.call_args_list],
                         [["codex"], ["dsh"], ["opencode"]])

    def test_policy_mode_does_not_claim_human_confirmation(self):
        for tool in WRITE_TOOLS:
            intent = Intent("r", "c", None, "", "", tool, {}, "dsh", "", {}, 0, 0, (),
                            policy_preauthorized=True)
            self.assertFalse(intent.human_confirmed)
            self.assertEqual(intent.approval_mode(), "policy_preauthorized")

    def test_policy_change_requires_high_token_and_frozen_plan_preserves_original_strategy(self):
        self.deployment["attempt_worktree"] = {"pilot_base": "a" * 40}
        self.assertFalse(self.service.handle_coordinator_pipe_request(
            {"op": "approval_set_policy", "policy": "strict"}, self.medium)["ok"])
        self.draft["plan"] = {"codex": "Review", "kimiwork": "Execute"}
        self.draft["baseCommit"] = "b" * 40
        self.assertEqual(self.propose()["code"], "worktree_base_mismatch")
        self.draft["baseCommit"] = "a" * 40
        self.assertTrue(self.propose()["ok"])
        card = self.card()
        self.assertEqual(card["approvalPolicy"], "auto")
        self.assertEqual(card["baseCommit"], self.draft["baseCommit"])
        for policy in start.APPROVAL_POLICIES:
            result = self.service.handle_coordinator_pipe_request(
                {"op": "approval_set_policy", "policy": policy}, self.high)
            self.assertEqual(result, {"ok": True, "approvalPolicy": policy})
        self.assertFalse(self.service.handle_coordinator_pipe_request(
            {"op": "approval_set_policy", "policy": "skip"}, self.high)["ok"])
        committed = self.decide(card)
        task = committed["taskId"]
        tool = "trisession_claim_task"
        with self.service.store.connect() as conn:
            conn.execute("UPDATE branches SET current_attempt='1' WHERE task_id=? AND role='kimiwork'", (task,))
            self.assertEqual(start.approval_policy(conn), "turbo")
            self.assertEqual(start.require_policy(conn, self.service, task, "kimiwork", tool, 1), "auto")
            for role, name, attempt in (("dsh", tool, 1), ("kimiwork", tool, 2), ("kimiwork", "accept_task", 1)):
                with self.assertRaises(DomainError):
                    start.require_policy(conn, self.service, task, role, name, attempt)

    def test_registered_hook_policy_obeys_selected_mode(self):
        server = Mock()
        server._protected_manual = True
        server.service = self.service
        server.endpoint_id = "kimiwork"
        server.expected_conv_digest = "b" * 64
        server.endpoint = {"host": "kimi-work-desktop", "hostType": "kimiwork"}
        server._check_schema.side_effect = lambda _name, args: args
        self.service._mcp_binding = Mock(return_value={"generation": "1"})
        self.service._mcp_branch = Mock(return_value={"role": "kimiwork"})
        self.service._manual_runtime_for = Mock()
        self.service._manual_runtime_for.return_value.matches_attempt.return_value = True
        self.service._plan_confirmed = Mock(return_value=True)
        self.service.attempt = Mock(return_value={})
        self.service._attempt_receipt = Mock(return_value={"receipt_id": "claim"})
        self.service._claim_matches = Mock(return_value=True)
        queue = self.service._approval_queue
        with patch.object(queue, "connection"), patch("trisession.approval.snapshot", return_value=("scope", 1)), \
             patch.object(queue, "stored_proof", return_value=None), patch.object(queue, "registration"), \
             patch("trisession.approval.artifact_summary", return_value=[]), \
             patch("trisession.shared_task_start.require_policy") as policy, patch.object(queue, "issue") as issue:
            for mode in start.APPROVAL_POLICIES:
                policy.return_value = mode
                for tool in WRITE_TOOLS:
                    args = {"taskId": "fixture", **({"claimReceiptId": "claim"} if tool.endswith("result") else {})}
                    result = queue.request(server, tool=tool, args=args, call_id=f"registered-{mode}-{tool}",
                                           connection_id="fixture", connection_proof="fixture", hook_evidence="registered")
                    intent = queue.intents[result["requestId"]]
                    auto = mode in ("auto", "turbo")
                    self.assertEqual(result["state"], "approved" if auto else "pending")
                    self.assertEqual(intent.card["hostCompletion"], "not_verified")
                    self.assertTrue(intent.task_start_authorized)
                    self.assertEqual(intent.policy_preauthorized, auto)
                    self.assertFalse(intent.human_confirmed)
            issue.assert_not_called()

    def test_bakeoff_exclusive_paths_persisted_and_headless_receipt_exact_allowlist(self):
        from trisession.bakeoff_projection import read_sealed_bakeoff_proposals
        import subprocess

        # 1. Blocker 2: propose validates & persists taskKind="bakeoff" and per-role exclusivePaths
        self.draft["taskKind"] = "bakeoff"
        self.draft["plan"] = {
            "codex": "Summarize sealed bakeoff proposals",
            "dsh": "Write proposal A",
            "opencode": "Write proposal B",
        }
        self.draft["exclusivePaths"] = {
            "dsh": ["docs/proposals/bakeoff-11223344-dsh.md"],
            "opencode": ["docs/proposals/bakeoff-11223344-opencode.md"],
        }
        res = self.propose()
        self.assertTrue(res["ok"], msg=str(res))
        card = self.card()
        self.assertEqual(card["draft"]["taskKind"], "bakeoff")
        plan_by_role = {step["participant"]: step for step in card["draft"]["plan"]}
        self.assertEqual(plan_by_role["dsh"]["exclusive_paths"], ["docs/proposals/bakeoff-11223344-dsh.md"])
        self.assertEqual(plan_by_role["opencode"]["exclusive_paths"], ["docs/proposals/bakeoff-11223344-opencode.md"])
        committed = self.decide(card)
        task_id = committed["taskId"]

        task_row = self.service.task(task_id)
        stored_plan = {step["participant"]: step for step in json.loads(task_row["plan_json"])}
        self.assertEqual(stored_plan["dsh"]["exclusive_paths"], ["docs/proposals/bakeoff-11223344-dsh.md"])
        self.assertEqual(stored_plan["opencode"]["exclusive_paths"], ["docs/proposals/bakeoff-11223344-opencode.md"])

        # 2. _check_exclusive_paths rejects any extra file but allows exact headless pin_material[0]
        with tempfile.TemporaryDirectory() as ws:
            ws_path = Path(ws).resolve()
            attempt = {
                "task_id": task_id,
                "role": "dsh",
                "attempt_no": "1",
                "worktree_json": json.dumps({"execution_origin": "headless_cli"}),
                "native_delivery_json": json.dumps({
                    "source": "headless_cli_job",
                    "state": "finished",
                    "run": "a" * 64,
                    "pathsSha256": "b" * 64,
                    "result": {
                        "outcome": "completed",
                        "exitCode": 0,
                        "outputSha256": "c" * 64,
                        "sessionSha256": "d" * 64,
                    },
                }),
            }
            import os
            protected = self.service._protected_headless_artifact_paths(attempt, str(ws_path))
            expected_receipt = Path(os.path.normcase(os.path.realpath(str(ws_path / ("teamup-headless-" + ("a" * 20) + ".json")))))
            self.assertEqual(protected, {expected_receipt})
            # Allowed: exact role proposal path + exact protected headless receipt
            self.service._check_exclusive_paths(
                task_id,
                "dsh",
                [
                    {"path": str(ws_path / "docs/proposals/bakeoff-11223344-dsh.md")},
                    {"path": str(ws_path / ("teamup-headless-" + ("a" * 20) + ".json"))},
                ],
                str(ws_path),
                protected_exact_paths=protected,
            )
            # Wildcard teamup-headless-*.json or extra file MUST be rejected!
            with self.assertRaises(DomainError):
                self.service._check_exclusive_paths(
                    task_id,
                    "dsh",
                    [
                        {"path": str(ws_path / "docs/proposals/bakeoff-11223344-dsh.md")},
                        {"path": str(ws_path / "teamup-headless-other.json")},
                    ],
                    str(ws_path),
                    protected_exact_paths=protected,
                )
            with self.assertRaises(DomainError):
                self.service._check_exclusive_paths(
                    task_id,
                    "dsh",
                    [{"path": str(ws_path / "docs/proposals/bakeoff-11223344-opencode.md")}],
                    str(ws_path),
                    protected_exact_paths=protected,
                )

        # 3. Blocker 3: real Git read_sealed_bakeoff_proposals distinguishes 2 sealed proposals & redacts secrets
        from trisession.attempt_worktree import create_worktree, pin_worktree
        from trisession.core import digest
        from trisession.snapshot import _public_ref

        with tempfile.TemporaryDirectory() as git_dir:
            git_root = Path(git_dir).resolve()
            src_repo = git_root / "source"
            staging = git_root / "staging.git"
            ws_parent = git_root / "attempts"
            src_repo.mkdir()
            ws_parent.mkdir()
            subprocess.run(["git", "init"], cwd=src_repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.name", "T"], cwd=src_repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@local"], cwd=src_repo, check=True)
            (src_repo / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=src_repo, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=src_repo, check=True, stdout=subprocess.DEVNULL)
            base_oid = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src_repo, text=True).strip()
            subprocess.run(["git", "init", "--bare", str(staging)], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "push", str(staging), "HEAD:refs/heads/baseline"], cwd=src_repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            contents_by_role = {
                "dsh": ("docs/proposals/bakeoff-11223344-dsh.md", "# 方案 A：独立状态机\n强调隔离与强校验\ntoken=sk-live-secret-9988776655443322\n", "RCP-D"),
                "opencode": ("docs/proposals/bakeoff-11223344-opencode.md", "# 方案 B：流式适配器\n降低延迟、无额外队列\n", "RCP-O"),
            }
            for idx_role, (role_name, (path_str, body_text, rcp_id)) in enumerate(contents_by_role.items()):
                branch_name = f"teamup/{task_id}/{role_name}/a1"
                role_ws = ws_parent / (str(idx_role + 1) * 32)
                create_worktree(staging, role_ws, branch_name, base_oid)
                target_file = role_ws / path_str
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_text(body_text, encoding="utf-8")
                commit_oid = pin_worktree(staging, role_ws, branch_name, base_oid)
                meta = {
                    "staging_repo": str(staging),
                    "worktree_parent": str(ws_parent),
                    "branch": branch_name,
                    "base": base_oid,
                    "commit": commit_oid,
                }
                refs = {"worktree": meta}
                arts = [{"path": path_str, "content_sha256": hashlib.sha256(body_text.encode("utf-8")).hexdigest()}]
                content_sha = digest({"refs": refs, "artifacts": arts, "evidence": [], "assertions": []})
                with self.service.store.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE branches SET current_attempt='1', handback_state='final' WHERE task_id=? AND role=?",
                        (task_id, role_name),
                    )
                    conn.execute(
                        "INSERT INTO attempts(task_id,role,attempt_no,state,target_workspace,worktree_json,updated_at) "
                        "VALUES (?,?,'1','handed_back',?,?,?)",
                        (task_id, role_name, str(role_ws), json.dumps(meta), start.utcnow()),
                    )
                    conn.execute(
                        "INSERT INTO receipts(receipt_id,handback_id,task_id,role,attempt_no,source,kind,state,"
                        "refs,artifacts_json,evidence_json,assertions_json,content_sha256) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (rcp_id, rcp_id, task_id, role_name, "1", "real", "handback", "accepted",
                         json.dumps(refs), json.dumps(arts), "[]", "[]", content_sha),
                    )
                    conn.execute("COMMIT")

            with self.service.store.connect() as conn, \
                 patch.object(self.service, "_assert_frozen_workspace_identity"), \
                 patch.object(
                     self.service,
                     "_manual_worktree_acl",
                     side_effect=lambda att: (Path(att["target_workspace"]), Mock(), None),
                 ):
                projected = read_sealed_bakeoff_proposals(self.service, conn, _public_ref("TASK", task_id))
            self.assertTrue(projected["ok"], msg=str(projected))
            dsh_text = projected["proposals"]["dsh"]["files"][0]["contentText"]
            oc_text = projected["proposals"]["opencode"]["files"][0]["contentText"]
            self.assertIn("独立状态机", dsh_text)
            self.assertNotIn("sk-live-secret-9988776655443322", dsh_text)
            self.assertIn("流式适配器", oc_text)
            self.assertNotEqual(dsh_text, oc_text)

    def test_blocker3_bakeoff_rejects_arbitrary_paths_mismatched_hashes_and_non_bakeoff_tasks(self):
        from trisession.bakeoff_projection import detect_bound_bakeoff
        from trisession.shared_task_start import DomainError, propose

        base_req = {
            "op": "task_draft_propose",
            "title": "非法比稿路径拦截测试",
            "scope": "只允许规范比稿路径",
            "taskKind": "bakeoff",
            "plan": {
                "codex": "汇总对比",
                "dsh": "写比稿 A",
                "opencode": "写比稿 B",
            },
        }

        # 1. Arbitrary relative path rejected
        with self.assertRaises(DomainError):
            propose(
                self.service, self.deployment,
                {**base_req, "request_id": "start-" + "1" * 32, "exclusivePaths": {"dsh": ["src/any.py"], "opencode": ["docs/proposals/bakeoff-11223344-opencode.md"]}},
                self.medium.session_id,
            )

        # 2. Mismatched round hashes across roles rejected
        with self.assertRaises(DomainError):
            propose(
                self.service, self.deployment,
                {**base_req, "request_id": "start-" + "2" * 32, "exclusivePaths": {"dsh": ["docs/proposals/bakeoff-11223344-dsh.md"], "opencode": ["docs/proposals/bakeoff-aabbccdd-opencode.md"]}},
                self.medium.session_id,
            )

        # 3. Multiple paths for one role rejected
        with self.assertRaises(DomainError):
            propose(
                self.service, self.deployment,
                {**base_req, "request_id": "start-" + "3" * 32, "exclusivePaths": {"dsh": ["docs/proposals/bakeoff-11223344-dsh.md", "docs/proposals/bakeoff-11223344-extra.md"], "opencode": ["docs/proposals/bakeoff-11223344-opencode.md"]}},
                self.medium.session_id,
            )

        # 4. Non-bakeoff standard task using bakeoff-shaped filenames MUST NOT be detected as bakeoff
        std_req = {
            "op": "propose_task",
            "request_id": "start-" + "4" * 32,
            "title": "普通任务借用同名路径",
            "scope": "ordinary task",
            "taskKind": "standard",
            "plan": {
                "codex": "汇总",
                "dsh": "改文档 1",
                "opencode": "改文档 2",
            },
            "exclusivePaths": {
                "dsh": ["docs/proposals/bakeoff-11223344-dsh.md"],
                "opencode": ["docs/proposals/bakeoff-11223344-opencode.md"],
            },
        }
        std_out = propose(self.service, self.deployment, std_req, self.medium.session_id)
        self.assertEqual(std_out["state"], "pending")
        dec = self.decide(self.card(std_out["requestId"]))
        self.assertEqual(dec["state"], "committed")
        with self.service.store.connect() as conn:
            self.assertIsNone(detect_bound_bakeoff(self.service, conn, dec["taskId"]))
