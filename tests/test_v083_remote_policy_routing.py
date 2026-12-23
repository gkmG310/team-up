"""Pure-Python unit tests for Team Up v0.8.3 remote-policy retry routing."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.mcp_bridge import McpLeaseManager
from teamupd.runtime import WorktreeHandle
from teamupd.server import EventBroadcaster
from teamupd.store import (
    REASON_ZH,
    REMOTE_POLICY_EXCLUDE_ROLE_REASONS,
    StoreError,
    TeamUpStore,
)


class _FakeRuntime:
    """Zero-subprocess runtime stub for pure-Python container-safe tests."""

    name = "fake_worktree"

    def is_isolated_verify_ready(self) -> tuple[bool, str]:
        return True, ""

    def resolve_head_commit(self, repo_path: Path) -> str:
        del repo_path
        return "a" * 40

    def prepare_worktree(
        self,
        repo_path: Path,
        base_commit: str,
        worktree_dir: Path,
        branch_name: str,
        shared_dirs: list[dict[str, str]] | None = None,
        *,
        upstream_commits: list[str] | None = None,
    ) -> WorktreeHandle:
        del shared_dirs, upstream_commits
        wt = Path(worktree_dir)
        wt.mkdir(parents=True, exist_ok=True)
        for src in Path(repo_path).rglob("*"):
            rel = src.relative_to(repo_path)
            dst = wt / rel
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        return WorktreeHandle(
            repo_path=Path(repo_path),
            worktree_dir=wt,
            branch_name=branch_name,
            base_commit=base_commit or ("a" * 40),
            effective_base=base_commit or ("a" * 40),
            linked_mounts=[],
        )

    def ensure_repo_map_file(self, handle: WorktreeHandle, paths: list[str]) -> None:
        del handle, paths

    def detach_repo_map(self, handle: WorktreeHandle) -> bool:
        del handle
        return True

    def detach_mounts(self, handle: WorktreeHandle) -> None:
        del handle

    def cleanup_worktree(self, handle: WorktreeHandle) -> None:
        shutil.rmtree(handle.worktree_dir, ignore_errors=True)

    def has_worktree_changes(self, handle: WorktreeHandle) -> bool:
        del handle
        return False


class _FakeScheduler:
    def __init__(self, store: TeamUpStore) -> None:
        self.store = store
        self._mcp_lease_manager = None
        self.incarnation_id = "test-inc"

    def _finish_dispatch(self, dispatch_id: str, **kwargs: object) -> dict[str, object]:
        return self.store.finish_dispatch(dispatch_id, **kwargs)

    def is_stopped(self) -> bool:
        return False

    def is_draining_or_paused(self) -> bool:
        return False

    def wake(self) -> None:
        return None


class RemotePolicyRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "repo"
        self.ws.mkdir(parents=True, exist_ok=True)
        (self.ws / "src").mkdir(parents=True, exist_ok=True)
        (self.ws / "src" / "ok.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.ws / "src" / "target.py").write_text("VALUE = 2\n", encoding="utf-8")
        (self.ws / ".env").write_text("DUMMY=1\n", encoding="utf-8")
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.runtime = _FakeRuntime()
        self.broadcaster = EventBroadcaster()
        self.scheduler = _FakeScheduler(self.store)
        self.project = self.store.create_project(
            name="RemotePolicyProj",
            workspace_path=str(self.ws),
            project_id="proj-rpr",
        )
        self.mgr = McpLeaseManager(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            broadcaster=self.broadcaster,
            data_root=self.root / "data",
        )

    def _create_run(
        self,
        *,
        eligible_roles: list[str],
        max_attempts: int = 2,
        cards: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        card_specs = cards or [
            {
                "cardId": "card-1",
                "title": "Edit target",
                "summary": "Update src/target.py",
                "paths": ["src/target.py"],
                "eligibleRoles": eligible_roles,
                "maxAttempts": max_attempts,
            }
        ]
        return self.store.create_run(
            project_id=self.project["project_id"],
            title="Remote policy test run",
            scope="src/target.py",
            cards=card_specs,
            approval_mode="auto",
            base_commit="a" * 40,
        )

    def _read_task_row(self, run_id: str, card_id: str) -> dict[str, object]:
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND card_id = ?",
                (run_id, card_id),
            ).fetchone()
            assert row is not None
            return dict(row)

    def _read_latest_dispatch(self, run_id: str, card_id: str) -> dict[str, object]:
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT * FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY attempt DESC, rowid DESC LIMIT 1",
                (run_id, card_id),
            ).fetchone()
            assert row is not None
            return dict(row)

    def test_reason_zh_entries_defined_for_all_remote_policy_codes(self) -> None:
        expected = {
            "ambiguous_redaction_denied",
            "sensitive_path_denied",
            "symlink_path_denied",
            "binary_file_denied",
            "verify_sandbox_missing_git",
            "remote_env_blocked",
        }
        self.assertEqual(set(REMOTE_POLICY_EXCLUDE_ROLE_REASONS), expected)
        for code in expected | {"remote_verify_failed"}:
            self.assertIn(code, REASON_ZH)
            self.assertTrue(REASON_ZH[code].strip())

    def test_geminiweb_only_card_blocks_immediately_on_attempt_1_without_requeue(self) -> None:
        run = self._create_run(
            eligible_roles=["geminiweb"],
            max_attempts=3,
            cards=[
                {
                    "cardId": "card-1",
                    "title": "Upstream remote card",
                    "summary": "Read target",
                    "paths": ["src/target.py"],
                    "eligibleRoles": ["geminiweb"],
                    "maxAttempts": 3,
                },
                {
                    "cardId": "card-2",
                    "title": "Downstream card",
                    "summary": "Depends on card-1",
                    "paths": ["src/ok.py"],
                    "dependsOn": ["card-1"],
                    "eligibleRoles": ["codex"],
                    "maxAttempts": 2,
                },
            ],
        )
        run_id = str(run["runId"])
        job = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job["cardId"], "card-1")
        self.assertEqual(job["attempt"], 1)

        # Even if is_infra_crash=True is passed, remote policy denial must never be treated as infra.
        self.store.finish_dispatch(
            job["dispatchId"],
            passed=False,
            reason_code="ambiguous_redaction_denied",
            summary="远程读取被安全脱敏策略拒绝",
            is_infra_crash=True,
        )

        t1 = self._read_task_row(run_id, "card-1")
        t2 = self._read_task_row(run_id, "card-2")
        self.assertEqual(t1["status"], "blocked_failed")
        self.assertEqual(t1["attempt"], 1)
        self.assertEqual(t1["infra_retries"], 0)
        self.assertEqual(t1["reason_code"], "ambiguous_redaction_denied")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(t2["status"], "blocked_failed")
        self.assertEqual(t2["reason_code"], "upstream_dependency_failed")

        # Must not requeue back to geminiweb.
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

    def test_multi_role_card_excludes_geminiweb_and_routes_attempt_2_to_codex(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        job1 = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        self.assertIsNotNone(job1)
        assert job1 is not None
        self.assertEqual(job1["role"], "geminiweb")
        self.assertEqual(job1["attempt"], 1)

        self.store.finish_dispatch(
            job1["dispatchId"],
            passed=False,
            reason_code="ambiguous_redaction_denied",
            summary="脱敏拒绝",
        )

        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])

        # geminiweb is blocked from claiming attempt 2.
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

        # codex can claim attempt 2.
        job2 = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job2)
        assert job2 is not None
        self.assertEqual(job2["role"], "codex")
        self.assertEqual(job2["attempt"], 2)

    def test_submit_normalizes_chinese_prose_policy_reason_and_preserves_summary(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        prose = "远程 MCP 读取目标文件 src/teamupd/feishu_bot.py 被安全脱敏策略拒绝（ambiguous_redaction_denied），请改由本地角色处理"
        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason=prose,
            summary=prose,
        )
        self.assertEqual(res["reasonCode"], "ambiguous_redaction_denied")
        disp = self._read_latest_dispatch(run_id, "card-1")
        self.assertEqual(disp["reason_code"], "ambiguous_redaction_denied")
        self.assertIn("feishu_bot.py", str(disp["summary"]))
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])

    def test_last_remote_policy_error_fallback_after_read_denial(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        with mock.patch("teamupd.mcp_bridge._redact_document_checked", return_value=("", True)):
            with self.assertRaises(StoreError) as ctx:
                self.mgr.read_workspace_file(did, role="geminiweb", path="src/target.py")
            self.assertEqual(ctx.exception.code, "ambiguous_redaction_denied")

        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason="",
            summary="无法读取目标文件源码",
        )
        self.assertEqual(res["reasonCode"], "ambiguous_redaction_denied")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "blocked_failed")
        self.assertEqual(t1["reason_code"], "ambiguous_redaction_denied")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])

    def test_explicit_structured_reason_not_overridden_by_summary_policy_token(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason="timeout",
            summary="此前出现 sensitive_path_denied，重试成功，本次超时",
        )
        self.assertEqual(res["reasonCode"], "timeout")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "timeout")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), [])

    def test_multiple_policy_codes_in_prose_pick_first_in_text_order(self) -> None:
        rc = McpLeaseManager._normalize_submit_failure_reason_code(
            "",
            "先遇到 symlink_path_denied，随后日志提到 ambiguous_redaction_denied",
        )
        self.assertEqual(rc, "symlink_path_denied")

    def test_stale_policy_error_cleared_after_subsequent_successful_op(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        # Step 1: non-critical access denied (.env -> sensitive_path_denied).
        with self.assertRaises(StoreError) as ctx:
            self.mgr.read_workspace_file(did, role="geminiweb", path=".env")
        self.assertEqual(ctx.exception.code, "sensitive_path_denied")

        # Step 2: subsequent workspace operation succeeds, clearing stale policy denial.
        ok_read = self.mgr.read_workspace_file(did, role="geminiweb", path="src/ok.py")
        self.assertTrue(ok_read["ok"])

        # Step 3: worker later fails with unrelated free-text reason ("编译失败").
        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason="编译失败",
            summary="构建阶段编译失败",
        )
        self.assertEqual(res["reasonCode"], "headless_cli_failed")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "headless_cli_failed")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), [])

    def test_release_normalizes_policy_reason_excludes_role(self) -> None:
        run1 = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run1_id = str(run1["runId"])
        did1 = str(self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)["card"]["dispatchId"])
        rel1 = self.mgr.release(did1, role="geminiweb", reason="read failed: ambiguous_redaction_denied")
        self.assertEqual(rel1["reasonCode"], "ambiguous_redaction_denied")
        t1 = self._read_task_row(run1_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])

    def test_list_files_does_not_clear_policy_denial_before_empty_release(self) -> None:
        run2 = self._create_run(eligible_roles=["geminiweb"], max_attempts=2)
        run2_id = str(run2["runId"])
        did2 = str(self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)["card"]["dispatchId"])
        with self.assertRaises(StoreError) as ctx:
            self.mgr.read_workspace_file(did2, role="geminiweb", path=".env")
        self.assertEqual(ctx.exception.code, "sensitive_path_denied")
        self.assertTrue(self.mgr.list_workspace_files(did2, role="geminiweb")["ok"])
        rel2 = self.mgr.release(did2, role="geminiweb", reason="")
        self.assertEqual(rel2["reasonCode"], "sensitive_path_denied")
        t2 = self._read_task_row(run2_id, "card-1")
        self.assertEqual(t2["status"], "blocked_failed")
        self.assertEqual(json.loads(str(t2["excluded_roles_json"])), ["geminiweb"])

    def test_unrelated_free_text_reason_does_not_falsely_exclude_role(self) -> None:
        rc1 = McpLeaseManager._normalize_submit_failure_reason_code(
            "Tests failed: 2 assertions",
            "Earlier hit ambiguous_redaction_denied, then pytest failed",
        )
        self.assertEqual(rc1, "headless_cli_failed")
        self.assertNotIn(rc1, REMOTE_POLICY_EXCLUDE_ROLE_REASONS)
        rc2 = McpLeaseManager._normalize_submit_failure_reason_code(
            "Verification failed",
            "",
            last_remote_policy_error="sensitive_path_denied",
        )
        self.assertEqual(rc2, "headless_cli_failed")
        self.assertNotIn(rc2, REMOTE_POLICY_EXCLUDE_ROLE_REASONS)

    def test_long_reason_269_chars_ending_with_policy_code_excludes_geminiweb(self) -> None:
        suffix = " sensitive_path_denied"
        long_reason = ("x" * (269 - len(suffix))) + suffix
        self.assertEqual(len(long_reason), 269)

        # Case 1: submit(passed=False) with 269-char reason ending in sensitive_path_denied.
        run1 = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run1_id = str(run1["runId"])
        claimed1 = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed1.get("claimed"))
        did1 = str(claimed1["card"]["dispatchId"])
        res1 = self.mgr.submit(
            did1,
            role="geminiweb",
            passed=False,
            reason=long_reason,
            summary="failed due to policy",
        )
        self.assertEqual(res1["reasonCode"], "sensitive_path_denied")
        t1 = self._read_task_row(run1_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "sensitive_path_denied")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

        # Case 2: release() with 269-char reason ending in sensitive_path_denied.
        run2 = self._create_run(
            eligible_roles=["geminiweb"],
            max_attempts=2,
            cards=[
                {
                    "cardId": "card-1",
                    "title": "Release target",
                    "summary": "Update src/ok.py",
                    "paths": ["src/ok.py"],
                    "eligibleRoles": ["geminiweb"],
                    "maxAttempts": 2,
                }
            ],
        )
        run2_id = str(run2["runId"])
        claimed2 = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed2.get("claimed"))
        did2 = str(claimed2["card"]["dispatchId"])
        rel2 = self.mgr.release(did2, role="geminiweb", reason=long_reason)
        self.assertEqual(rel2["reasonCode"], "sensitive_path_denied")
        t2 = self._read_task_row(run2_id, "card-1")
        self.assertEqual(t2["status"], "blocked_failed")
        self.assertEqual(t2["reason_code"], "sensitive_path_denied")
        self.assertEqual(json.loads(str(t2["excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

    def test_rework_rejects_unclaimable_policy_excluded_card_and_preserves_reason(self) -> None:
        run = self._create_run(
            eligible_roles=["geminiweb"],
            max_attempts=2,
            cards=[
                {
                    "cardId": "card-1",
                    "title": "Remote-only card",
                    "summary": "Blocked by policy",
                    "paths": ["src/target.py"],
                    "eligibleRoles": ["geminiweb"],
                    "maxAttempts": 2,
                },
                {
                    "cardId": "card-2",
                    "title": "Local codex card",
                    "summary": "Succeeds locally",
                    "paths": ["src/ok.py"],
                    "eligibleRoles": ["codex"],
                    "maxAttempts": 2,
                },
            ],
        )
        run_id = str(run["runId"])
        task_ref = str(run["taskRef"])

        # card-1 fails with sensitive_path_denied -> blocked_failed with geminiweb excluded.
        j1 = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        self.assertIsNotNone(j1)
        assert j1 is not None
        self.store.finish_dispatch(
            j1["dispatchId"],
            passed=False,
            reason_code="sensitive_path_denied",
            summary="拒绝访问敏感文件",
        )

        # card-2 passes -> run transitions to ready_to_accept (allow_partial=1).
        j2 = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(j2)
        assert j2 is not None
        self.store.finish_dispatch(
            j2["dispatchId"],
            passed=True,
            commit_sha="b" * 40,
            summary="card-2 passed",
        )

        for excl_prev in (False, True):
            with self.assertRaises(StoreError) as ctx:
                self.store.rework_cards_from_review(
                    task_ref,
                    feedback_by_card={"card-1": "Please fix card-1"},
                    exclude_previous_role=excl_prev,
                )
            self.assertEqual(ctx.exception.code, "rework_no_eligible_roles")
            t1 = self._read_task_row(run_id, "card-1")
            self.assertEqual(t1["status"], "blocked_failed")
            self.assertEqual(t1["reason_code"], "sensitive_path_denied")
            self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])
            self.assertNotEqual(t1["reason_code"], "headless_launch_failed")

    def test_raw_reason_policy_code_preserved_despite_redaction_expansion(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        # Raw len is 701 (<2000), but redacting `token=a ` expands past 2000 chars.
        reason = ("token=a " * 85) + "sensitive_path_denied"
        self.assertLess(len(reason), 2000)
        res = self.mgr.submit(did, role="geminiweb", passed=False, reason=reason, summary="failed")
        self.assertEqual(res["reasonCode"], "sensitive_path_denied")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])

    def test_rework_rejects_unclaimable_reopened_downstream_card(self) -> None:
        run = self._create_run(
            eligible_roles=["codex"],
            max_attempts=2,
            cards=[
                {
                    "cardId": "card-1",
                    "title": "Upstream codex card",
                    "summary": "Edit src/ok.py",
                    "paths": ["src/ok.py"],
                    "eligibleRoles": ["codex"],
                    "maxAttempts": 2,
                },
                {
                    "cardId": "card-2",
                    "title": "Downstream geminiweb-only card",
                    "summary": "Edit src/target.py",
                    "paths": ["src/target.py"],
                    "dependsOn": ["card-1"],
                    "eligibleRoles": ["geminiweb"],
                    "maxAttempts": 2,
                },
            ],
        )
        run_id = str(run["runId"])
        task_ref = str(run["taskRef"])

        j1 = self.store.claim_next_dispatch(available_roles={"codex"})
        assert j1 is not None
        self.store.finish_dispatch(j1["dispatchId"], passed=True, commit_sha="c" * 40, summary="c1 ok")

        j2 = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        assert j2 is not None
        # Simulate a passed downstream card whose sole eligible role was later excluded by policy;
        # reworking upstream card-1 would reopen card-2 into an unclaimable queued state.
        self.store.finish_dispatch(j2["dispatchId"], passed=True, commit_sha="d" * 40, summary="c2 ok")
        conn = self.store._connect()
        try:
            conn.execute(
                "UPDATE tasks SET excluded_roles_json = ? WHERE run_id = ? AND card_id = 'card-2'",
                (json.dumps(["geminiweb"]), run_id),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(StoreError) as ctx:
            self.store.rework_cards_from_review(
                task_ref,
                feedback_by_card={"card-1": "Fix upstream"},
                exclude_previous_role=False,
            )
        self.assertEqual(ctx.exception.code, "rework_no_eligible_roles")
        self.assertIn("card-2", str(ctx.exception))
        t1 = self._read_task_row(run_id, "card-1")
        t2 = self._read_task_row(run_id, "card-2")
        self.assertEqual(t1["status"], "passed")
        self.assertEqual(t2["status"], "passed")
        self.assertEqual(json.loads(str(t2["excluded_roles_json"])), ["geminiweb"])

    def test_long_summary_694_chars_only_policy_code_excludes_geminiweb_and_bounds_stored_summary(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        suffix = " sensitive_path_denied"
        long_summary = ("s" * (694 - len(suffix))) + suffix
        self.assertEqual(len(long_summary), 694)

        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason="",
            summary=long_summary,
        )
        self.assertEqual(res["reasonCode"], "sensitive_path_denied")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "sensitive_path_denied")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(json.loads(str(t1["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

        disp = self._read_latest_dispatch(run_id, "card-1")
        self.assertLessEqual(len(str(disp["summary"] or "")), 600)

    def test_long_summary_8000_chars_boundary_policy_code_excludes_geminiweb_and_bounds_stored_summary(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        suffix = " sensitive_path_denied"
        long_summary = ("s" * (8000 - len(suffix))) + suffix
        self.assertEqual(len(long_summary), 8000)
        self.assertTrue(long_summary.endswith("sensitive_path_denied"))

        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason="",
            summary=long_summary,
        )
        self.assertEqual(res["reasonCode"], "sensitive_path_denied")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "sensitive_path_denied")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(json.loads(str(t1["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

        disp = self._read_latest_dispatch(run_id, "card-1")
        self.assertLessEqual(len(str(disp["summary"] or "")), 600)

    def test_non_policy_reason_timeout_wins_over_policy_code_in_800_char_summary(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run_id = str(run["runId"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        suffix = " sensitive_path_denied"
        long_summary = ("y" * (800 - len(suffix))) + suffix
        self.assertEqual(len(long_summary), 800)

        res = self.mgr.submit(
            did,
            role="geminiweb",
            passed=False,
            reason="timeout",
            summary=long_summary,
        )
        self.assertEqual(res["reasonCode"], "timeout")
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "timeout")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), [])
        self.assertEqual(json.loads(str(t1["policy_excluded_roles_json"])), [])

    def test_rework_two_role_rotation_alternates_across_three_rounds(self) -> None:
        run = self._create_run(eligible_roles=["codex", "kimicode"], max_attempts=2)
        run_id = str(run["runId"])
        task_ref = str(run["taskRef"])

        # Round 1: codex claims and passes.
        j1 = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(j1)
        assert j1 is not None
        self.assertEqual(j1["role"], "codex")
        self.store.finish_dispatch(j1["dispatchId"], passed=True, commit_sha="1" * 40, summary="r1 ok")

        # Rework 1 -> excludes codex so kimicode claims.
        self.store.rework_cards_from_review(
            task_ref,
            feedback_by_card={"card-1": "Fix round 1"},
            exclude_previous_role=True,
        )
        t_after_1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t_after_1["excluded_roles_json"])), ["codex"])
        self.assertEqual(json.loads(str(t_after_1["policy_excluded_roles_json"])), [])

        # Round 2: kimicode claims and passes.
        j2 = self.store.claim_next_dispatch(available_roles={"codex", "kimicode"})
        self.assertIsNotNone(j2)
        assert j2 is not None
        self.assertEqual(j2["role"], "kimicode")
        self.store.finish_dispatch(j2["dispatchId"], passed=True, commit_sha="2" * 40, summary="r2 ok")

        # Rework 2 -> soft exclusion rotates to ['kimicode'] (does not stick on ['codex']).
        self.store.rework_cards_from_review(
            task_ref,
            feedback_by_card={"card-1": "Fix round 2"},
            exclude_previous_role=True,
        )
        t_after_2 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t_after_2["excluded_roles_json"])), ["kimicode"])
        self.assertEqual(json.loads(str(t_after_2["policy_excluded_roles_json"])), [])

        # Round 3: codex claims and passes.
        j3 = self.store.claim_next_dispatch(available_roles={"codex", "kimicode"})
        self.assertIsNotNone(j3)
        assert j3 is not None
        self.assertEqual(j3["role"], "codex")
        self.store.finish_dispatch(j3["dispatchId"], passed=True, commit_sha="3" * 40, summary="r3 ok")

        # Rework 3 -> rotates back to ['codex'].
        self.store.rework_cards_from_review(
            task_ref,
            feedback_by_card={"card-1": "Fix round 3"},
            exclude_previous_role=True,
        )
        t_after_3 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t_after_3["excluded_roles_json"])), ["codex"])

    def test_rework_three_role_rotation_preserves_hard_policy_excluded_role_every_round(self) -> None:
        run = self._create_run(eligible_roles=["geminiweb", "codex", "kimicode"], max_attempts=3)
        run_id = str(run["runId"])
        task_ref = str(run["taskRef"])

        # Step 0: geminiweb hits sensitive_path_denied -> hard policy exclusion.
        j0 = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        self.assertIsNotNone(j0)
        assert j0 is not None
        self.store.finish_dispatch(
            j0["dispatchId"],
            passed=False,
            reason_code="sensitive_path_denied",
            summary="denied .env",
        )
        t0 = self._read_task_row(run_id, "card-1")
        self.assertEqual(t0["status"], "queued")
        self.assertEqual(json.loads(str(t0["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(json.loads(str(t0["policy_excluded_roles_json"])), ["geminiweb"])

        # Round 1: codex claims and passes.
        j1 = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(j1)
        assert j1 is not None
        self.assertEqual(j1["role"], "codex")
        self.store.finish_dispatch(j1["dispatchId"], passed=True, commit_sha="a" * 40, summary="codex r1")

        # Rework 1 -> excludes geminiweb (policy) + codex (rotation).
        self.store.rework_cards_from_review(
            task_ref,
            feedback_by_card={"card-1": "Rework 1"},
            exclude_previous_role=True,
        )
        t1 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["codex", "geminiweb"])
        self.assertEqual(json.loads(str(t1["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

        # Round 2: kimicode claims and passes.
        j2 = self.store.claim_next_dispatch(available_roles={"geminiweb", "codex", "kimicode"})
        self.assertIsNotNone(j2)
        assert j2 is not None
        self.assertEqual(j2["role"], "kimicode")
        self.store.finish_dispatch(j2["dispatchId"], passed=True, commit_sha="b" * 40, summary="kimicode r2")

        # Rework 2 -> rotates soft exclusion to kimicode while keeping geminiweb policy-excluded.
        self.store.rework_cards_from_review(
            task_ref,
            feedback_by_card={"card-1": "Rework 2"},
            exclude_previous_role=True,
        )
        t2 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t2["excluded_roles_json"])), ["geminiweb", "kimicode"])
        self.assertEqual(json.loads(str(t2["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

        # Round 3: codex claims and passes.
        j3 = self.store.claim_next_dispatch(available_roles={"geminiweb", "codex", "kimicode"})
        self.assertIsNotNone(j3)
        assert j3 is not None
        self.assertEqual(j3["role"], "codex")
        self.store.finish_dispatch(j3["dispatchId"], passed=True, commit_sha="c" * 40, summary="codex r3")

        # Rework 3 -> rotates back to codex while still preserving geminiweb in both columns.
        self.store.rework_cards_from_review(
            task_ref,
            feedback_by_card={"card-1": "Rework 3"},
            exclude_previous_role=True,
        )
        t3 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(t3["excluded_roles_json"])), ["codex", "geminiweb"])
        self.assertEqual(json.loads(str(t3["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

    def test_retry_card_preserves_policy_excluded_roles(self) -> None:
        # retry_card() must never wipe policy_excluded_roles_json when resetting exhausted exclusions.
        run1 = self._create_run(eligible_roles=["geminiweb", "codex"], max_attempts=2)
        run1_id = str(run1["runId"])
        ref1 = str(run1["taskRef"])
        j1 = self.store.claim_next_dispatch(available_roles={"geminiweb"})
        assert j1 is not None
        self.store.finish_dispatch(j1["dispatchId"], passed=False, reason_code="sensitive_path_denied", summary="denied")
        j2 = self.store.claim_next_dispatch(available_roles={"codex"})
        assert j2 is not None
        self.store.finish_dispatch(j2["dispatchId"], passed=False, reason_code="test_failed", summary="failed")
        self.store.retry_card(ref1, card_id="card-1", exclude_role="codex")
        r1 = self._read_task_row(run1_id, "card-1")
        self.assertEqual(json.loads(str(r1["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(json.loads(str(r1["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

    def test_legacy_rework_persists_policy_excluded_roles(self) -> None:
        # legacy rework must persist inferred policy_excluded_roles_json across round 2.
        run2 = self._create_run(eligible_roles=["geminiweb", "codex", "kimicode"], max_attempts=3)
        run2_id = str(run2["runId"])
        ref2 = str(run2["taskRef"])
        j3 = self.store.claim_next_dispatch(available_roles={"codex"})
        assert j3 is not None
        self.store.finish_dispatch(j3["dispatchId"], passed=True, commit_sha="d" * 40, summary="ok")
        conn = self.store._connect()
        try:
            conn.execute(
                "UPDATE tasks SET excluded_roles_json = ?, policy_excluded_roles_json = '[]', reason_code = 'sensitive_path_denied' "
                "WHERE run_id = ? AND card_id = 'card-1'",
                (json.dumps(["geminiweb"]), run2_id),
            )
            conn.commit()
        finally:
            conn.close()
        self.store.rework_cards_from_review(ref2, feedback_by_card={"card-1": "r1"}, exclude_previous_role=True)
        r2 = self._read_task_row(run2_id, "card-1")
        self.assertEqual(json.loads(str(r2["policy_excluded_roles_json"])), ["geminiweb"])
        j4 = self.store.claim_next_dispatch(available_roles={"geminiweb", "codex", "kimicode"})
        assert j4 is not None and j4["role"] == "kimicode"
        self.store.finish_dispatch(j4["dispatchId"], passed=True, commit_sha="e" * 40, summary="ok2")
        self.store.rework_cards_from_review(ref2, feedback_by_card={"card-1": "r2"}, exclude_previous_role=True)
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))

    def test_secret_value_equal_to_policy_code_not_misclassified(self) -> None:
        from trisession.readable_diff import redact_secrets_only

        rc = McpLeaseManager._normalize_submit_failure_reason_code(
            "",
            redact_secrets_only("token=sensitive_path_denied"),
        )
        self.assertEqual(rc, "headless_cli_failed")

    def test_soft_rotation_plus_policy_exclusion_recovers_legal_role_without_unexcluding_policy_role(self) -> None:
        run = self._create_run(
            eligible_roles=["codex", "geminiweb"],
            cards=[
                {
                    "cardId": "card-1",
                    "title": "target",
                    "summary": "change",
                    "paths": ["src/target.py"],
                    "eligibleRoles": ["codex", "geminiweb"],
                },
                {
                    "cardId": "card-2",
                    "title": "second",
                    "summary": "other",
                    "paths": ["src/ok.py"],
                    "eligibleRoles": ["codex"],
                },
            ],
        )
        run_id = str(run["runId"])
        ref = str(run["taskRef"])
        for i in range(2):
            d = self.store.claim_next_dispatch(available_roles={"codex"})
            assert d is not None
            self.store.finish_dispatch(d["dispatchId"], passed=True, summary="ok", commit_sha=str(i + 1) * 40)

        def _rework() -> object:
            rev = self.store.save_run_review_result(
                ref,
                {"summary": "Need fix", "findings": [{"severity": "blocker", "cardId": "card-1", "summary": "fix"}]},
            )
            return self.store.rework_cards_from_review(
                ref,
                requested_card_ids=["card-1"],
                expected_review_id=rev["reviewResult"]["reviewId"],
                expected_review_fingerprint=rev["diffFingerprint"],
                require_review_identity=True,
                exclude_previous_role=True,
            )

        _rework()
        j = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(j.get("claimed"))
        self.mgr.release(j["card"]["dispatchId"], role="geminiweb", reason="sensitive_path_denied")
        row = self._read_task_row(run_id, "card-1")
        self.assertEqual(set(json.loads(str(row["excluded_roles_json"]))), {"codex", "geminiweb"})
        self.assertEqual(json.loads(str(row["policy_excluded_roles_json"])), ["geminiweb"])

        # Second rework must recover codex while keeping geminiweb hard-excluded!
        _rework()
        row2 = self._read_task_row(run_id, "card-1")
        self.assertEqual(json.loads(str(row2["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(json.loads(str(row2["policy_excluded_roles_json"])), ["geminiweb"])
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))
        j_codex = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(j_codex)
        assert j_codex is not None
        self.assertEqual(j_codex["role"], "codex")

    def test_rework_without_rotation_preserves_manual_exclusion_alongside_policy_exclusion(self) -> None:
        from teamupd.store import StoreError

        run = self._create_run(eligible_roles=["codex", "geminiweb"], max_attempts=3)
        run_id = str(run["runId"])
        ref = str(run["taskRef"])
        d = self.store.claim_next_dispatch(available_roles={"codex"})
        assert d is not None
        self.store.finish_dispatch(d["dispatchId"], passed=True, summary="ok", commit_sha="1" * 40)
        conn = self.store._connect()
        try:
            conn.execute(
                "UPDATE tasks SET excluded_roles_json = ?, policy_excluded_roles_json = ? "
                "WHERE run_id = ? AND card_id = 'card-1'",
                (json.dumps(["codex", "geminiweb"]), json.dumps(["geminiweb"]), run_id),
            )
            conn.commit()
        finally:
            conn.close()
        rev = self.store.save_run_review_result(
            ref,
            {"summary": "Need fix", "findings": [{"severity": "blocker", "cardId": "card-1", "summary": "fix"}]},
        )
        with self.assertRaises(StoreError) as ctx:
            self.store.rework_cards_from_review(
                ref,
                requested_card_ids=["card-1"],
                expected_review_id=rev["reviewResult"]["reviewId"],
                expected_review_fingerprint=rev["diffFingerprint"],
                require_review_identity=True,
                exclude_previous_role=False,
            )
        self.assertEqual(ctx.exception.code, "rework_no_eligible_roles")
        row = self._read_task_row(run_id, "card-1")
        self.assertEqual(set(json.loads(str(row["excluded_roles_json"]))), {"codex", "geminiweb"})


if __name__ == "__main__":
    unittest.main()
