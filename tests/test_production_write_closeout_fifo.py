"""Wave 0 regression tests for verified write-lock closeout and exact-once FIFO promotion."""
from contextlib import ExitStack
import hashlib
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests import test_shared_task_start as start_fixture
from trisession import shared_pilot_steps, shared_task_start as start
from trisession.adapters import SelfAdapter
from trisession.admin_auth import sign_operation_grant
from trisession.core import canonical, digest, utcnow


class ProductionWriteCloseoutFifoTests(unittest.TestCase):
    def _setup_fixture(self):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        shared_secret = fixture.deployment["trusted_issuers"]["shared-setup"]["key_material"]
        fixture.deployment["trusted_issuers"]["shared-setup"]["fingerprint_sha256"] = hashlib.sha256(
            shared_secret.encode()
        ).hexdigest()
        fixture.deployment["trusted_issuers"]["codex-independent"] = {
            "key_material": "independent-fixture",
            "fingerprint_sha256": hashlib.sha256(b"independent-fixture").hexdigest(),
            "allowed_roles": ["codex"],
        }
        return fixture, svc

    def test_real_self_adapter_stop_remains_unconfirmed(self):
        adapter = SelfAdapter()
        res = adapter.stop({"source": "real", "task_id": "T-20261203-010203-abcdef", "attempt_no": 1})
        self.assertEqual(res.get("state"), "unconfirmed")

    def test_coordinator_summary_dispatch_and_sealed_worktree_handback_close_write_state(self):
        fixture, svc = self._setup_fixture()
        root = svc.root.resolve()
        summary_root = root / "codex-summary"
        summary_root.mkdir(parents=True, exist_ok=True)
        ws_dsh = root / "ws-dsh"
        ws_dsh.mkdir(parents=True, exist_ok=True)
        stage_repo = root / "stage-repo"
        stage_repo.mkdir(parents=True, exist_ok=True)

        with svc.store.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,workspace) "
                "VALUES ('dsh','1','mcp-claim','','dsh','dsh-host','dsh-s1',?)",
                (str(ws_dsh),),
            )
            conn.execute("UPDATE bindings SET workspace=? WHERE role='codex'", (str(summary_root),))

        fixture.draft.update(
            request_id="start-" + "1" * 32,
            title="Task 1",
            scope="Close sealed locks",
            plan={"codex": "Summarize verified work", "dsh": "Implement isolated task"},
        )
        self.assertEqual(fixture.propose()["state"], "pending")
        task1 = fixture.decide(fixture.card())["taskId"]

        with ExitStack() as stack:
            stack.enter_context(patch.object(svc, "_shared_codex_summary_root", return_value=summary_root))
            stack.enter_context(patch.object(svc, "_assert_frozen_workspace_identity"))
            stack.enter_context(patch.object(svc, "_validate_physical_exclusive_overlaps"))
            stack.enter_context(patch.object(svc.adapters, "worktree_idle", return_value=True))
            stack.enter_context(
                patch.object(svc.adapters, "deliver", return_value={"ok": True, "receipt_id": "DEL-CODEX-1"})
            )
            step_out = svc._execute_shared_pilot_step(
                {
                    "op": "shared_pilot_step",
                    "step_id": f"run-{task1}-dispatch-codex",
                    "task_id": task1,
                    "action": "dispatch",
                    "payload": {"roles": ["codex"]},
                },
                fixture.deployment,
            )
            self.assertTrue(step_out.get("ok"), step_out)
            att_codex = svc.attempt(task1, "codex", 1)
            self.assertEqual(att_codex["write_state"], "not_delivered")
            self.assertEqual(att_codex["detail"], "coordinator_aggregate")

            acl = Mock()
            pinned_meta = {
                "staging_repo": str(stage_repo),
                "branch": "teamup/dsh",
                "base": "0" * 40,
                "commit": "a" * 40,
            }
            ev_file = ws_dsh / "artifact.txt"
            ev_file.write_text("ok", encoding="utf-8")
            ev_sha = hashlib.sha256(b"ok").hexdigest()

            stack.enter_context(patch.object(svc, "_worktree_validate", return_value=pinned_meta))
            stack.enter_context(patch.object(svc, "_worktree_policy", return_value=({}, acl)))
            stack.enter_context(patch.object(svc, "_assert_isolated_lock"))
            stack.enter_context(patch.object(svc, "_manual_worktree_acl", return_value=(ws_dsh, acl, (1, 2))))
            stack.enter_context(patch("trisession.attempt_worktree.pin_worktree", return_value="a" * 40))
            stack.enter_context(patch("trisession.verify_hooks.declarative_config_info", return_value=None))
            stack.enter_context(patch("trisession.verify_hooks.verify_handback", return_value={"passed": 0}))

            svc._record(
                "attempt.created",
                rows={
                    "branches": svc._branch_put(task1, "dsh", status="claimed", current_attempt="1"),
                    "attempts": {
                        "task_id": task1,
                        "role": "dsh",
                        "attempt_no": "1",
                        "dispatch_id": "D-1",
                        "run_no": "1",
                        "state": "claimed",
                        "write_state": "writing",
                        "stop_state": "",
                        "children_stop_state": "",
                        "target_host": "dsh-host",
                        "target_session_id": "dsh-s1",
                        "target_workspace": str(ws_dsh),
                        "target_workspace_real": str(ws_dsh),
                        "target_workspace_dev": "1",
                        "target_workspace_ino": "2",
                        "binding_generation": "1",
                        "worktree_json": canonical({"staging_repo": str(stage_repo), "branch": "teamup/dsh", "base": "0" * 40}),
                        "created_at": utcnow(),
                        "updated_at": utcnow(),
                    },
                    "receipts": {
                        "receipt_id": "CLM-1",
                        "task_id": task1,
                        "role": "dsh",
                        "attempt_no": "1",
                        "kind": "claim",
                        "payload_sha256": digest("clm"),
                        "state": "accepted",
                        "detail": "claimed",
                        "refs": "{}",
                        "assertions_json": "[]",
                        "evidence_json": "[]",
                        "artifacts_json": "[]",
                        "content_sha256": digest("clm"),
                        "run_no": "1",
                        "source": "real",
                        "created_at": utcnow(),
                    },
                },
                task_id=task1,
                role="dsh",
                actor="codex",
                check_op_guard=False,
                consume_proof=False,
            )
            svc.handback(
                task_id=task1,
                role="dsh",
                attempt_no=1,
                handback_state="final",
                summary="DSH done",
                run_no=1,
                assertions=[{"name": "ok", "passed": True}],
                evidence=[{"path": str(ev_file), "sha256": ev_sha}],
                artifacts=[{"path": str(ev_file), "sha256": ev_sha}],
                authorized_roots=[str(ws_dsh)],
                actor="dsh",
            )
            acl.seal.assert_called_once()
            acl.verify.assert_called_once()
            att_dsh = svc.attempt(task1, "dsh", 1)
            self.assertEqual(att_dsh["state"], "handed_back")
            self.assertEqual(att_dsh["write_state"], "stopped")
            self.assertEqual(att_dsh["stop_state"], "")
            self.assertEqual(svc._unconfirmed_write_locks(), [])

    def test_legacy_accepted_writing_attempts_close_only_when_verified_and_promote_fifo_once(self):
        fixture, svc = self._setup_fixture()
        root = svc.root.resolve()
        summary_root = root / "codex-summary"
        summary_root.mkdir(parents=True, exist_ok=True)
        ws_dsh = root / "ws-dsh"
        ws_dsh.mkdir(parents=True, exist_ok=True)
        stage_repo = root / "stage-repo"
        stage_repo.mkdir(parents=True, exist_ok=True)

        with svc.store.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,workspace) "
                "VALUES ('dsh','1','mcp-claim','','dsh','dsh-host','dsh-s1',?)",
                (str(ws_dsh),),
            )
            conn.execute("UPDATE bindings SET workspace=? WHERE role='codex'", (str(summary_root),))

        fixture.draft.update(
            request_id="start-" + "2" * 32,
            title="Legacy Accepted Task",
            scope="Keep clean closeout",
            plan={"codex": "Summarize", "dsh": "Write artifact"},
        )
        self.assertEqual(fixture.propose()["state"], "pending")
        task1 = fixture.decide(fixture.card())["taskId"]

        fixture.draft.update(
            request_id="start-" + "3" * 32,
            title="Queued Followup Task",
            scope="Promote exactly once",
            plan={"codex": "Summarize", "dsh": "Write artifact"},
        )
        self.assertEqual(fixture.propose()["state"], "pending")
        queued_resp = fixture.decide(fixture.card(fixture.draft["request_id"]))
        self.assertEqual(queued_resp["state"], "queued")

        pinned_wt = {"staging_repo": str(stage_repo), "branch": "teamup/dsh", "base": "0" * 40, "commit": "b" * 40}
        summary_file = summary_root / f"{task1}-sum1.json"
        summary_body = canonical({"task_id": task1, "origin": "coordinator_aggregate_not_codex_session", "branches": []}).encode("utf-8")
        summary_file.write_bytes(summary_body)
        summary_sha = hashlib.sha256(summary_body).hexdigest()

        with svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            shared_pilot_steps.ensure_tables(conn)
            conn.execute(
                "UPDATE tasks SET status='accepted', acceptance_state='accepted', accepted_at=? WHERE task_id=?",
                (utcnow(), task1),
            )
            conn.execute(
                "INSERT OR REPLACE INTO shared_pilot_steps(step_id,task_id,action,args_sha256,state,result_json,updated_at) "
                "VALUES (?,?,?,?, 'committed', '{}', 1.0)",
                (f"run-{task1}-codex_handback-codex", task1, "codex_handback", digest("hb")),
            )
            for role, ws, wt_json, rcp_id, art in (
                ("dsh", str(ws_dsh), canonical(pinned_wt), "RCP-DSH-1", "[]"),
                (
                    "codex",
                    str(summary_root),
                    "",
                    "RCP-CODEX-1",
                    canonical([{"name": "coordinator_summary", "path": str(summary_file), "sha256": summary_sha}]),
                ),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO attempts(task_id,role,attempt_no,dispatch_id,state,detail,write_state,stop_state,"
                    "children_stop_state,target_host,target_session_id,target_workspace,target_workspace_real,"
                    "target_workspace_dev,target_workspace_ino,binding_generation,worktree_json,created_at,updated_at) "
                    "VALUES (?,?,'1',?, 'handed_back', '交回：final', 'writing', '', '', ?, ?, ?, ?, 1, 2, '1', ?, ?, ?)",
                    (task1, role, f"D-{role}", f"{role}-host", f"{role}-s1", ws, ws, wt_json, utcnow(), utcnow()),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO receipts(receipt_id,task_id,role,attempt_no,kind,payload_sha256,state,detail,refs,"
                    "assertions_json,evidence_json,artifacts_json,content_sha256,run_no,handback_id,source,created_at) "
                    "VALUES (?,?,?, '1', 'handback', ?, 'accepted', 'ok', ?, '[]', '[]', ?, ?, '1', ?, 'real', ?)",
                    (
                        rcp_id,
                        task1,
                        role,
                        digest(rcp_id),
                        canonical({"worktree": pinned_wt} if wt_json else {}),
                        art,
                        digest(rcp_id + "-c"),
                        rcp_id,
                        utcnow(),
                    ),
                )
            conn.execute("COMMIT")

        self.assertEqual(len(svc._unconfirmed_write_locks()), 2)

        acl_bad = Mock()
        acl_bad._check_no_writers.side_effect = PermissionError("open_write_handle")
        with patch.object(svc, "_shared_codex_summary_root", return_value=summary_root), \
             patch.object(svc, "_assert_frozen_workspace_identity"), \
             patch.object(svc, "_assert_pinned_worktree"), \
             patch.object(svc, "_manual_worktree_acl", return_value=(ws_dsh, acl_bad, (1, 2))), \
             patch("trisession.shared_task_start.enabled", return_value=True):
            start.advance(svc, fixture.deployment)
            self.assertEqual(svc.attempt(task1, "dsh", 1)["write_state"], "writing")
            self.assertEqual(svc.attempt(task1, "codex", 1)["write_state"], "not_delivered")
            with svc.store.connect() as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT state FROM shared_task_drafts WHERE request_id=?",
                        (fixture.draft["request_id"],),
                    ).fetchone()[0],
                    "queued",
                )

        acl_ok = Mock()
        with patch.object(svc, "_shared_codex_summary_root", return_value=summary_root), \
             patch.object(svc, "_assert_frozen_workspace_identity"), \
             patch.object(svc, "_assert_pinned_worktree"), \
             patch.object(svc, "_manual_worktree_acl", return_value=(ws_dsh, acl_ok, (1, 2))), \
             patch("trisession.shared_task_start.enabled", return_value=True):
            start.advance(svc, fixture.deployment)
            start.advance(svc, fixture.deployment)
            self.assertEqual(svc.attempt(task1, "dsh", 1)["write_state"], "stopped")
            self.assertEqual(svc._unconfirmed_write_locks(), [])
            with svc.store.connect() as conn:
                draft_row = conn.execute(
                    "SELECT state, task_id FROM shared_task_drafts WHERE request_id=?",
                    (fixture.draft["request_id"],),
                ).fetchone()
                q_count = conn.execute("SELECT count(*) FROM shared_task_queue").fetchone()[0]
                active_tasks = conn.execute(
                    "SELECT task_id FROM tasks WHERE status NOT IN ('accepted','cancelled')"
                ).fetchall()
            self.assertEqual(draft_row[0], "committed")
            self.assertTrue(draft_row[1])
            self.assertEqual(q_count, 0)
            self.assertEqual(len(active_tasks), 1)
            self.assertEqual(active_tasks[0][0], draft_row[1])

    def test_corrupted_legacy_summary_retains_write_lock(self):
        fixture, svc = self._setup_fixture()
        root = svc.root
        summary_root = root / "codex-summary"
        summary_root.mkdir(parents=True, exist_ok=True)
        fixture.draft.update(request_id="start-" + "4" * 32, plan={"codex": "Summarize", "dsh": "Write"})
        self.assertEqual(fixture.propose()["state"], "pending")
        task1 = fixture.decide(fixture.card())["taskId"]

        bad_file = summary_root / f"{task1}-sum1.json"
        bad_file.write_text('{"origin":"forged"}', encoding="utf-8")
        with svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            shared_pilot_steps.ensure_tables(conn)
            conn.execute(
                "UPDATE tasks SET status='accepted', acceptance_state='accepted', accepted_at=? WHERE task_id=?",
                (utcnow(), task1),
            )
            conn.execute(
                "INSERT OR REPLACE INTO shared_pilot_steps(step_id,task_id,action,args_sha256,state,result_json,updated_at) "
                "VALUES (?,?,?,?, 'committed', '{}', 1.0)",
                (f"run-{task1}-codex_handback-codex", task1, "codex_handback", digest("hb")),
            )
            conn.execute(
                "INSERT OR REPLACE INTO attempts(task_id,role,attempt_no,dispatch_id,state,detail,write_state,stop_state,"
                "children_stop_state,target_host,target_session_id,target_workspace,target_workspace_real,"
                "target_workspace_dev,target_workspace_ino,binding_generation,worktree_json,created_at,updated_at) "
                "VALUES (?,'codex','1','D-c', 'handed_back', 'ok', 'writing', '', '', 'c', 's', ?, ?, 1, 2, '', '', ?, ?)",
                (task1, str(summary_root), str(summary_root), utcnow(), utcnow()),
            )
            conn.execute(
                "INSERT OR REPLACE INTO receipts(receipt_id,task_id,role,attempt_no,kind,payload_sha256,state,detail,refs,"
                "assertions_json,evidence_json,artifacts_json,content_sha256,run_no,handback_id,source,created_at) "
                "VALUES ('RCP-BAD',?,'codex','1','handback',?,'accepted','ok','{}','[]','[]',?,?, '1','RCP-BAD','real',?)",
                (task1, digest("b"), canonical([{"path": str(bad_file), "sha256": "0" * 64}]), digest("bc"), utcnow()),
            )
            conn.execute("COMMIT")

        with patch.object(svc, "_shared_codex_summary_root", return_value=summary_root), \
             patch.object(svc, "_assert_frozen_workspace_identity"):
            closed = svc._closeout_accepted_legacy_write_locks(deployment=fixture.deployment)
        self.assertEqual(closed, 0)
        self.assertEqual(svc.attempt(task1, "codex", 1)["write_state"], "writing")
