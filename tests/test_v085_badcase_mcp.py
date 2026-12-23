"""Offline unit tests for v0.8.5 remote MCP reason_code enum normalization and env failover."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import store as store_mod
from teamupd.mcp_bridge import (
    McpLeaseManager,
    _REMOTE_POLICY_CODE_TOKEN_RE,
    _REMOTE_POLICY_EXCLUDE_CODES,
    _STRUCTURED_REASON_CODE_RE,
)
from teamupd.runtime import WorktreeHandle
from teamupd.server import EventBroadcaster
from teamupd.store import TeamUpStore


class _FakeRuntime:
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


class RemoteReasonEnumNormalizeTests(unittest.TestCase):
    def norm(self, reason: str, summary: str = "", **kw: object) -> str:
        return McpLeaseManager._normalize_submit_failure_reason_code(reason, summary, **kw)

    def test_exclude_codes_extended_and_regex_synced(self) -> None:
        self.assertEqual(
            set(_REMOTE_POLICY_EXCLUDE_CODES),
            {
                "ambiguous_redaction_denied",
                "sensitive_path_denied",
                "symlink_path_denied",
                "binary_file_denied",
                "verify_sandbox_missing_git",
                "remote_env_blocked",
            },
        )
        for code in ("verify_sandbox_missing_git", "remote_env_blocked"):
            self.assertTrue(_REMOTE_POLICY_CODE_TOKEN_RE.search(f"hit {code} here"))
        for code in ("verify_sandbox_missing_git", "remote_env_blocked"):
            self.assertIn(code, store_mod.REASON_ZH)

    def test_structured_reason_code_returned_directly(self) -> None:
        for code in ("timeout", "remote_env_blocked", "verify_sandbox_missing_git", "remote_verify_failed"):
            self.assertEqual(self.norm(code, "summary mentions sensitive_path_denied"), code)

    def test_policy_token_extracted_from_prose_and_summary(self) -> None:
        self.assertEqual(
            self.norm("remote failed because remote_env_blocked happened in container"),
            "remote_env_blocked",
        )
        self.assertEqual(
            self.norm("sandbox error: verify_sandbox_missing_git during setup"),
            "verify_sandbox_missing_git",
        )
        self.assertEqual(
            self.norm("", "redaction failed: ambiguous_redaction_denied"),
            "ambiguous_redaction_denied",
        )
        long_prose = "worker encountered an unrecoverable remote problem during attempt " * 3
        self.assertEqual(
            self.norm(long_prose, "earlier root cause was sensitive_path_denied"),
            "sensitive_path_denied",
        )

    def test_env_blocked_prose_classified(self) -> None:
        samples = [
            "The remote sandbox container lacks 'git' so repository operations failed completely",
            "Fatal error: No such file or directory: 'git' when trying to inspect worktree state",
            "This is an unfixable environment limitation on the remote host side, cannot proceed",
            "environment diagnostic reported missing_git inside the isolated remote runner container",
        ]
        for text in samples:
            rc = self.norm(text)
            self.assertEqual(rc, "remote_env_blocked")
            self.assertTrue(_STRUCTURED_REASON_CODE_RE.fullmatch(rc))

    def test_verify_failed_prose_classified(self) -> None:
        samples = [
            "Verification failed because verifyCommands returned non-zero exit status 1 in container",
            "The verify_hook step rejected the patch before running any tests on remote",
            "Remote run executed pytest -q and observed multiple assertion failures in tests",
            "Remote python -m unittest discover failed with assertion errors in the suite",
            "Patch failed validation due to CRLF / CR byte mismatch in checked file content",
        ]
        for text in samples:
            rc = self.norm(text)
            self.assertEqual(rc, "remote_verify_failed")
            self.assertTrue(_STRUCTURED_REASON_CODE_RE.fullmatch(rc))

    def test_long_free_text_last_policy_fallback_and_default_fallback(self) -> None:
        generic = "I could not finish the requested modifications and the attempt did not succeed overall."
        self.assertEqual(
            self.norm(generic, last_remote_policy_error="symlink_path_denied"),
            "symlink_path_denied",
        )
        self.assertEqual(self.norm(generic), "headless_cli_failed")
        self.assertEqual(
            self.norm(generic, default_code="mcp_worker_released"),
            "mcp_worker_released",
        )
        self.assertNotEqual(self.norm(generic), generic)

    def test_short_free_text_never_returned_raw_and_policy_priority_preserved(self) -> None:
        for text in (
            "编译失败",
            "Tests failed: 2 assertions",
            "Verification failed",
            "build broke on step 3",
            "worker oom-killed: exit 137!",
            "x" * 20 + " failed",
        ):
            with self.subTest(text=text):
                rc = self.norm(text, "构建阶段编译失败")
                self.assertEqual(rc, "headless_cli_failed")
                self.assertTrue(_STRUCTURED_REASON_CODE_RE.fullmatch(rc))
        self.assertEqual(
            self.norm("Verification failed", "", last_remote_policy_error="sensitive_path_denied"),
            "headless_cli_failed",
        )
        self.assertEqual(
            self.norm("Tests failed", "", default_code="mcp_worker_released"),
            "mcp_worker_released",
        )
        self.assertEqual(
            self.norm("Tests failed", "", default_code="invalid default with spaces"),
            "headless_cli_failed",
        )
        # Policy token and env/verify classification still take precedence over default fallback.
        self.assertEqual(
            self.norm("hit ambiguous_redaction_denied once"),
            "ambiguous_redaction_denied",
        )
        self.assertEqual(
            self.norm("lacks 'git' in sandbox"),
            "remote_env_blocked",
        )
        self.assertEqual(
            self.norm("verifyCommands failed"),
            "remote_verify_failed",
        )
        # Short free text must NOT pick summary policy tokens or stale policy state (false-exclusion guard).
        self.assertEqual(
            self.norm("compile broke", "earlier saw sensitive_path_denied"),
            "headless_cli_failed",
        )

    def test_store_policy_constants_include_env_reasons_without_import_side_effects(self) -> None:
        for code in ("verify_sandbox_missing_git", "remote_env_blocked"):
            self.assertIn(code, store_mod.REMOTE_POLICY_EXCLUDE_ROLE_REASONS)
            self.assertIn(code, store_mod.REASON_ZH)
            self.assertTrue(store_mod.REASON_ZH[code].strip())
        self.assertIn("remote_verify_failed", store_mod.REASON_ZH)
        self.assertNotIn("remote_verify_failed", store_mod.REMOTE_POLICY_EXCLUDE_ROLE_REASONS)


class FinishDispatchNoMonkeyPatchTests(unittest.TestCase):
    def test_call_finish_dispatch_direct_and_preserves_global_constant_identity(self) -> None:
        seen: list[tuple[str, dict[str, object], frozenset]] = []

        class _Sched:
            def _finish_dispatch(self, dispatch_id: str, **kwargs: object) -> dict[str, object]:
                seen.append((dispatch_id, dict(kwargs), store_mod.REMOTE_POLICY_EXCLUDE_ROLE_REASONS))
                return {"ok": True, "dispatchId": dispatch_id}

        original = store_mod.REMOTE_POLICY_EXCLUDE_ROLE_REASONS
        mgr = McpLeaseManager.__new__(McpLeaseManager)
        mgr.scheduler = _Sched()
        out = mgr._call_finish_dispatch("disp-1", {"passed": False, "reason_code": "remote_env_blocked"})
        self.assertEqual(out, {"ok": True, "dispatchId": "disp-1"})
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "disp-1")
        self.assertEqual(seen[0][1], {"passed": False, "reason_code": "remote_env_blocked"})
        self.assertIs(seen[0][2], original)
        self.assertIs(store_mod.REMOTE_POLICY_EXCLUDE_ROLE_REASONS, original)


class RemoteReasonEnumSubmitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "repo"
        self.ws.mkdir(parents=True, exist_ok=True)
        (self.ws / "src").mkdir(parents=True, exist_ok=True)
        (self.ws / "src" / "target.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.mgr = McpLeaseManager(
            store=self.store,
            runtime=_FakeRuntime(),
            scheduler=_FakeScheduler(self.store),
            broadcaster=EventBroadcaster(),
            data_root=self.root / "data",
        )

    def _mk_run(self, eligible_roles: list[str], max_attempts: int = 2) -> str:
        project = self.store.create_project(
            name="EnumProj",
            workspace_path=str(self.ws),
        )
        run = self.store.create_run(
            project_id=project["project_id"],
            title="enum test",
            scope="src/target.py",
            cards=[
                {
                    "cardId": "card-1",
                    "title": "Edit target",
                    "summary": "Update src/target.py",
                    "paths": ["src/target.py"],
                    "eligibleRoles": eligible_roles,
                    "maxAttempts": max_attempts,
                }
            ],
            approval_mode="auto",
            base_commit="a" * 40,
        )
        return str(run["runId"])

    def _task_row(self, run_id: str) -> dict[str, object]:
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND card_id = 'card-1'",
                (run_id,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def _disp_row(self, run_id: str) -> dict[str, object]:
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT * FROM dispatches WHERE run_id = ? AND card_id = 'card-1' ORDER BY attempt DESC, rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def test_submit_env_prose_excludes_geminiweb_and_routes_attempt_2_to_codex(self) -> None:
        run_id = self._mk_run(["geminiweb", "codex"])
        claimed = self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
        self.assertTrue(claimed.get("claimed"))
        did = str(claimed["card"]["dispatchId"])

        prose = (
            "Remote verification could not run because the container lacks 'git' "
            "(No such file or directory: 'git'), making this an unfixable environment limitation."
        )
        res = self.mgr.submit(did, role="geminiweb", passed=False, reason=prose, summary="远端环境缺少 git 工具")
        self.assertEqual(res["reasonCode"], "remote_env_blocked")

        disp = self._disp_row(run_id)
        self.assertEqual(disp["reason_code"], "remote_env_blocked")
        self.assertTrue(_STRUCTURED_REASON_CODE_RE.fullmatch(str(disp["reason_code"])))
        self.assertEqual(disp["summary"], "远端环境缺少 git 工具")
        self.assertTrue(str(disp["reason_zh"]).strip())

        t1 = self._task_row(run_id)
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["reason_code"], "remote_env_blocked")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])
        self.assertEqual(json.loads(str(t1["policy_excluded_roles_json"])), ["geminiweb"])

        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))
        job2 = self.store.claim_next_dispatch(available_roles={"codex"})
        self.assertIsNotNone(job2)
        assert job2 is not None
        self.assertEqual(job2["role"], "codex")
        self.assertEqual(job2["attempt"], 2)

    def test_submit_missing_git_prose_preserves_full_reason_in_summary_when_summary_empty(self) -> None:
        run_id = self._mk_run(["geminiweb", "codex"])
        did = str(self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)["card"]["dispatchId"])
        prose = (
            "Attempt failed: No such file or directory: 'git' inside remote sandbox; "
            "diagnostic tag verify_sandbox_missing_git applies to this failure."
        )
        res = self.mgr.submit(did, role="geminiweb", passed=False, reason=prose, summary="")
        self.assertEqual(res["reasonCode"], "verify_sandbox_missing_git")
        disp = self._disp_row(run_id)
        self.assertEqual(disp["reason_code"], "verify_sandbox_missing_git")
        self.assertIn("No such file or directory", str(disp["summary"]))
        self.assertIn("verify_sandbox_missing_git", str(disp["summary"]))
        self.assertNotEqual(disp["reason_code"], prose)

        t1 = self._task_row(run_id)
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), ["geminiweb"])

    def test_submit_verify_failed_prose_is_enum_without_policy_exclusion(self) -> None:
        run_id = self._mk_run(["geminiweb", "codex"])
        did = str(self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)["card"]["dispatchId"])
        prose = "Running pytest and verifyCommands failed on the remote worker with assertion errors in tests."
        res = self.mgr.submit(did, role="geminiweb", passed=False, reason=prose, summary="远端验证失败")
        self.assertEqual(res["reasonCode"], "remote_verify_failed")
        disp = self._disp_row(run_id)
        self.assertEqual(disp["reason_code"], "remote_verify_failed")
        self.assertEqual(disp["summary"], "远端验证失败")
        t1 = self._task_row(run_id)
        self.assertEqual(json.loads(str(t1["excluded_roles_json"])), [])

    def test_submit_generic_long_english_prose_never_written_raw_to_reason_code(self) -> None:
        run_id = self._mk_run(["geminiweb"], max_attempts=1)
        did = str(self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)["card"]["dispatchId"])
        prose = (
            "I tried to update the target module but something went wrong halfway through "
            "and I am not able to produce a clean patch for review this time."
        )
        res = self.mgr.submit(did, role="geminiweb", passed=False, reason=prose)
        self.assertEqual(res["reasonCode"], "headless_cli_failed")
        disp = self._disp_row(run_id)
        self.assertEqual(disp["reason_code"], "headless_cli_failed")
        self.assertIn(prose[:60], str(disp["summary"]))

    def test_release_env_prose_normalizes_to_enum_and_excludes_role(self) -> None:
        self._mk_run(["geminiweb", "codex"])
        did = str(self.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)["card"]["dispatchId"])
        rel = self.mgr.release(
            did,
            role="geminiweb",
            reason="The container environment lacks 'git' and this remote host has an unfixable environment setup.",
        )
        self.assertEqual(rel["reasonCode"], "remote_env_blocked")
        self.assertIsNone(self.store.claim_next_dispatch(available_roles={"geminiweb"}))
        self.assertIsNotNone(self.store.claim_next_dispatch(available_roles={"codex"}))


if __name__ == "__main__":
    unittest.main()
