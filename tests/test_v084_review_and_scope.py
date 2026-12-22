"""Pure-Python unit tests for v0.8.4 review timeout downgrade/cooldown & scope_mismatch diagnostics."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.review_committee import (
    aggregate_committee_verdict,
    get_reviewer_cooldown_snapshot,
    is_reviewer_in_cooldown,
    record_reviewer_outcome,
    reset_reviewer_cooldowns,
    select_review_roles,
)
from teamupd.runtime import (
    LocalWorktreeRuntime,
    WorktreeHandle,
    classify_out_of_scope_path,
    fingerprint_worktree_path,
    format_scope_mismatch_summary,
    is_line_ending_only_diff,
    update_stage_tracking_post_verify,
    update_stage_tracking_pre_verify,
)
from teamupd.workers import HostCliInfo


def _make_cli(role: str, *, ready: bool = True) -> HostCliInfo:
    return HostCliInfo(
        role=role,
        configured=ready,
        exe=f"/fake/{role}",
        version="1.0.0",
        status="ready" if ready else "missing",
        reason="",
    )


class TestReviewTimeoutDowngradeAndCooldown(unittest.TestCase):
    def setUp(self) -> None:
        reset_reviewer_cooldowns()

    def tearDown(self) -> None:
        reset_reviewer_cooldowns()

    def test_single_reviewer_timeout_downgrades_to_pass(self) -> None:
        results = [
            {
                "role": "codex",
                "lens": "correctness",
                "lensLabel": "正确性",
                "status": "completed",
                "verdict": "pass",
                "reasonCode": "ok",
                "summary": "未发现问题",
                "findings": [],
                "elapsedSec": 12.5,
            },
            {
                "role": "antigravity",
                "lens": "security_regression",
                "lensLabel": "安全边界",
                "status": "timed_out",
                "verdict": "blocker",
                "reasonCode": "review_timed_out",
                "summary": "antigravity 评审超时（180s）",
                "findings": [],
                "elapsedSec": 180.0,
            },
        ]
        out = aggregate_committee_verdict(
            results,
            task_ref="TASK-TEST1",
            mode="committee",
            diff_fingerprint="abc123",
            triggered_by="auto",
            expected_reviewers=2,
        )
        self.assertFalse(out["blocksRelease"], out)
        self.assertTrue(out["timeoutDegraded"], out)
        self.assertTrue(out["degradedSingleReviewer"], out)
        self.assertEqual(out["verdict"], "pass")
        self.assertIn("antigravity", out["summary"])
        self.assertIn("降级单审放行", out["summary"])

    def test_single_reviewer_timeout_with_concern_downgrades_to_concern_non_blocking(self) -> None:
        results = [
            {
                "role": "codex",
                "lens": "correctness",
                "lensLabel": "正确性",
                "status": "completed",
                "verdict": "concern",
                "reasonCode": "ok",
                "summary": "有一处边界建议",
                "findings": [
                    {
                        "role": "codex",
                        "lens": "correctness",
                        "lensLabel": "正确性",
                        "severity": "concern",
                        "file": "src/a.py",
                        "line": 10,
                        "cardId": "c1",
                        "summary": "建议补充空值检查",
                        "suggestion": "加判空",
                    }
                ],
                "elapsedSec": 9.0,
            },
            {
                "role": "antigravity",
                "lens": "security_regression",
                "lensLabel": "安全边界",
                "status": "timed_out",
                "verdict": "blocker",
                "reasonCode": "review_timed_out",
                "summary": "antigravity 评审超时",
                "findings": [],
                "elapsedSec": 180.0,
            },
        ]
        out = aggregate_committee_verdict(
            results,
            task_ref="TASK-TEST2",
            mode="committee",
            diff_fingerprint="abc123",
            triggered_by="auto",
            expected_reviewers=2,
        )
        self.assertFalse(out["blocksRelease"], out)
        self.assertTrue(out["timeoutDegraded"], out)
        self.assertTrue(out["degradedSingleReviewer"], out)
        self.assertEqual(out["verdict"], "concern")
        self.assertIn("antigravity", out["summary"])

    def test_non_timeout_failure_still_blocks_release(self) -> None:
        for bad_status in ("error", "invalid_output", "contract_failed"):
            results = [
                {
                    "role": "codex",
                    "lens": "correctness",
                    "lensLabel": "正确性",
                    "status": "completed",
                    "verdict": "pass",
                    "reasonCode": "ok",
                    "summary": "ok",
                    "findings": [],
                },
                {
                    "role": "antigravity",
                    "lens": "security_regression",
                    "lensLabel": "安全边界",
                    "status": bad_status,
                    "verdict": "blocker",
                    "reasonCode": "review_err",
                    "summary": "failed",
                    "findings": [],
                },
            ]
            out = aggregate_committee_verdict(
                results,
                task_ref="TASK-TEST3",
                mode="committee",
                diff_fingerprint="abc123",
                triggered_by="auto",
                expected_reviewers=2,
            )
            self.assertTrue(out["blocksRelease"], msg=f"status={bad_status} out={out}")
            self.assertFalse(out["timeoutDegraded"], msg=f"status={bad_status} out={out}")

    def test_all_timed_out_still_blocks_release(self) -> None:
        results = [
            {
                "role": "codex",
                "status": "timed_out",
                "verdict": "blocker",
                "summary": "timeout",
                "findings": [],
            },
            {
                "role": "antigravity",
                "status": "timed_out",
                "verdict": "blocker",
                "summary": "timeout",
                "findings": [],
            },
        ]
        out = aggregate_committee_verdict(
            results,
            task_ref="TASK-TEST4",
            mode="committee",
            diff_fingerprint="abc123",
            triggered_by="auto",
            expected_reviewers=2,
        )
        self.assertTrue(out["blocksRelease"], out)
        self.assertEqual(out["verdict"], "blocker")
        self.assertFalse(out["timeoutDegraded"], out)

    def test_blocker_plus_timeout_still_blocks_release(self) -> None:
        results = [
            {
                "role": "codex",
                "status": "completed",
                "verdict": "blocker",
                "summary": "发现严重漏洞",
                "findings": [
                    {
                        "role": "codex",
                        "severity": "blocker",
                        "file": "src/a.py",
                        "line": 5,
                        "summary": "路径穿越漏洞",
                        "suggestion": "校验路径",
                    }
                ],
            },
            {
                "role": "antigravity",
                "status": "timed_out",
                "verdict": "blocker",
                "summary": "timeout",
                "findings": [],
            },
        ]
        out = aggregate_committee_verdict(
            results,
            task_ref="TASK-TEST5",
            mode="committee",
            diff_fingerprint="abc123",
            triggered_by="auto",
            expected_reviewers=2,
        )
        self.assertTrue(out["blocksRelease"], out)
        self.assertEqual(out["verdict"], "blocker")
        self.assertFalse(out["timeoutDegraded"], out)

    def test_cooldown_threshold_expiry_reset_and_role_selection_fallback(self) -> None:
        with patch.dict(
            os.environ,
            {"TEAMUP_REVIEW_COOLDOWN_SEC": "60", "TEAMUP_REVIEW_COOLDOWN_THRESHOLD": "2"},
        ):
            # 1st timeout does not trip cooldown (threshold=2).
            record_reviewer_outcome("antigravity", "timed_out", now=1000.0)
            self.assertFalse(is_reviewer_in_cooldown("antigravity", now=1005.0))
            snap1 = get_reviewer_cooldown_snapshot(now=1005.0)
            self.assertEqual(snap1["antigravity"]["consecutiveTimeouts"], 1)
            self.assertFalse(snap1["antigravity"]["inCooldown"])

            # 2nd consecutive timeout trips cooldown for 60s.
            record_reviewer_outcome("antigravity", "timed_out", now=1010.0)
            self.assertTrue(is_reviewer_in_cooldown("antigravity", now=1050.0))
            snap2 = get_reviewer_cooldown_snapshot(now=1050.0)
            self.assertEqual(snap2["antigravity"]["consecutiveTimeouts"], 2)
            self.assertTrue(snap2["antigravity"]["inCooldown"])
            self.assertAlmostEqual(snap2["antigravity"]["remainingSec"], 20.0, places=1)

            # After expiry (>= 1070.0), cooldown clears automatically.
            self.assertFalse(is_reviewer_in_cooldown("antigravity", now=1070.0))

            # Completed resets counter and clears cooldown.
            record_reviewer_outcome("antigravity", "timed_out", now=2000.0)
            self.assertTrue(is_reviewer_in_cooldown("antigravity", now=2010.0))
            record_reviewer_outcome("antigravity", "completed", now=2015.0)
            self.assertFalse(is_reviewer_in_cooldown("antigravity", now=2015.0))
            snap3 = get_reviewer_cooldown_snapshot(now=2015.0)
            self.assertEqual(snap3["antigravity"]["consecutiveTimeouts"], 0)

        # select_review_roles filters out cooled-down role when another verified role is healthy,
        # and falls back to keeping all verified roles when ALL are in cooldown.
        clis = {"codex": _make_cli("codex"), "antigravity": _make_cli("antigravity")}
        always_ok = lambda _cli: (True, "ok")

        with patch.dict(
            os.environ,
            {"TEAMUP_REVIEW_COOLDOWN_SEC": "300", "TEAMUP_REVIEW_COOLDOWN_THRESHOLD": "1"},
        ):
            record_reviewer_outcome("antigravity", "timed_out")
            selected = select_review_roles(clis, mode="committee", contract_verifier=always_ok)
            self.assertEqual(selected, ["codex"])

            # Now put codex in cooldown too -> must NOT return empty list!
            record_reviewer_outcome("codex", "timed_out")
            selected_all_cd = select_review_roles(clis, mode="committee", contract_verifier=always_ok)
            self.assertEqual(set(selected_all_cd), {"codex", "antigravity"})


class TestStructuredScopeMismatchDiagnostics(unittest.TestCase):
    def test_is_line_ending_only_diff(self) -> None:
        self.assertTrue(is_line_ending_only_diff(b"a\nb\nc\n", b"a\r\nb\r\nc\r\n"))
        self.assertTrue(is_line_ending_only_diff(b"a\r\nb\r\n", b"a\nb\n"))
        self.assertTrue(is_line_ending_only_diff(b"a\rb\r", b"a\nb\n"))
        self.assertFalse(is_line_ending_only_diff(b"a\nb\n", b"a\nb\n"))
        self.assertFalse(is_line_ending_only_diff(b"a\nb\n", b"a\r\nc\r\n"))

    def test_classify_out_of_scope_path_all_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "src").mkdir()
            lf_file = wt / "src" / "crlf.py"
            lf_file.write_bytes(b"x = 1\r\ny = 2\r\n")
            mod_file = wt / "src" / "mod.py"
            mod_file.write_bytes(b"x = 999\n")
            untracked_file = wt / "src" / "new.py"
            untracked_file.write_bytes(b"hello = 1\n")

            def _fake_git(_cwd, *args, **_kwargs):
                spec = args[-1] if args else ""
                if args[:2] == ("cat-file", "-s"):
                    if spec.endswith(":src/crlf.py"):
                        return subprocess.CompletedProcess(args, 0, stdout="12\n", stderr="")
                    if spec.endswith(":src/mod.py"):
                        return subprocess.CompletedProcess(args, 0, stdout="6\n", stderr="")
                    if spec.endswith(":src/deleted.py"):
                        return subprocess.CompletedProcess(args, 0, stdout="8\n", stderr="")
                    return subprocess.CompletedProcess(
                        args, 128, stdout="", stderr="fatal: path 'src/new.py' does not exist in 'deadbeef'"
                    )
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            def _fake_git_bytes(_cwd, *args, **_kwargs):
                spec = args[-1] if args else ""
                if spec.endswith(":src/crlf.py"):
                    return subprocess.CompletedProcess(args, 0, stdout=b"x = 1\ny = 2\n", stderr=b"")
                if spec.endswith(":src/mod.py"):
                    return subprocess.CompletedProcess(args, 0, stdout=b"x = 1\n", stderr=b"")
                if spec.endswith(":src/deleted.py"):
                    return subprocess.CompletedProcess(args, 0, stdout=b"old = 1\n", stderr=b"")
                return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"fatal: path not in base")

            with (
                patch("teamupd.runtime._run_git", side_effect=_fake_git),
                patch("teamupd.runtime._run_git_bytes", side_effect=_fake_git_bytes),
            ):
                d_sym = classify_out_of_scope_path(wt, "deadbeef", "src/link.py", is_symlink=True, stage="worker")
                self.assertEqual(d_sym, {"path": "src/link.py", "changeKind": "symlink", "stage": "worker"})

                d_crlf = classify_out_of_scope_path(wt, "deadbeef", "src/crlf.py", stage="verify")
                self.assertEqual(d_crlf, {"path": "src/crlf.py", "changeKind": "line_ending_only", "stage": "verify"})

                d_mod = classify_out_of_scope_path(wt, "deadbeef", "src/mod.py", stage="worker")
                self.assertEqual(d_mod, {"path": "src/mod.py", "changeKind": "content_changed", "stage": "worker"})

                d_new = classify_out_of_scope_path(wt, "deadbeef", "src/new.py", stage="verify")
                self.assertEqual(d_new, {"path": "src/new.py", "changeKind": "untracked", "stage": "verify"})

                d_del = classify_out_of_scope_path(wt, "deadbeef", "src/deleted.py", stage="worker")
                self.assertEqual(d_del, {"path": "src/deleted.py", "changeKind": "deleted", "stage": "worker"})

    def test_format_scope_mismatch_summary_tags_and_hints(self) -> None:
        # Pure worker content change: no line-ending/verify hint.
        s_worker = format_scope_mismatch_summary(
            ["src/other.py"],
            [{"path": "src/other.py", "changeKind": "content_changed", "stage": "worker"}],
        )
        self.assertIn("src/other.py[正文改动·Worker阶段]", s_worker)
        self.assertNotIn("请检查测试脚本是否写盘改写源文件", s_worker)

        # Verify stage + line-ending only: includes tags and actionable hint.
        s_verify = format_scope_mismatch_summary(
            ["src/a.py", "src/b.py"],
            [
                {"path": "src/a.py", "changeKind": "line_ending_only", "stage": "verify"},
                {"path": "src/b.py", "changeKind": "untracked", "stage": "worker"},
            ],
        )
        self.assertIn("src/a.py[仅行尾CRLF/LF·验收阶段]", s_verify)
        self.assertIn("src/b.py[新增未追踪·Worker阶段]", s_verify)
        self.assertIn("检测到仅行尾变化或验收命令期间产生的越界改动", s_verify)

        # Truncation respects max_items.
        s_trunc = format_scope_mismatch_summary(["f1.py", "f2.py", "f3.py"], max_items=2)
        self.assertIn("f1.py, f2.py (+1)", s_trunc)

    def test_format_scope_mismatch_summary_windows_backslash_paths(self) -> None:
        # Windows backslash path in out_of_scope_paths matches slash-normalized detail path.
        s_bs_path = format_scope_mismatch_summary(
            [r"docs\a.md", r".\src\b.py"],
            [
                {"path": "docs/a.md", "changeKind": "line_ending_only", "stage": "verify"},
                {"path": r"src\b.py", "changeKind": "untracked", "stage": "worker"},
            ],
        )
        self.assertIn(r"docs\a.md[仅行尾CRLF/LF·验收阶段]", s_bs_path)
        self.assertIn(r".\src\b.py[新增未追踪·Worker阶段]", s_bs_path)
        self.assertIn("检测到仅行尾变化或验收命令期间产生的越界改动", s_bs_path)

        # Forward-slash path in out_of_scope_paths matches Windows backslash detail path.
        s_bs_detail = format_scope_mismatch_summary(
            ["docs/a.md"],
            [{"path": r"docs\a.md", "changeKind": "line_ending_only", "stage": "verify"}],
        )
        self.assertIn("docs/a.md[仅行尾CRLF/LF·验收阶段]", s_bs_detail)

    def test_commit_scoped_changes_tags_worker_vs_verify_stage_without_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "src").mkdir()
            (wt / "src" / "allowed.py").write_bytes(b"ok = True\n")
            (wt / "src" / "worker_oos.py").write_bytes(b"bad = 1\n")
            (wt / "src" / "verify_oos.py").write_bytes(b"a = 1\r\n")

            rt = LocalWorktreeRuntime()
            handle = WorktreeHandle(
                repo_path=wt,
                worktree_dir=wt,
                branch_name="b1",
                base_commit="1111111111111111111111111111111111111111",
                effective_base="1111111111111111111111111111111111111111",
            )

            def _fake_git(_cwd, *args, **_kwargs):
                if args[:2] == ("rev-parse", "HEAD"):
                    return subprocess.CompletedProcess(args, 0, stdout=handle.effective_base + "\n", stderr="")
                if args[:2] == ("cat-file", "-s"):
                    return subprocess.CompletedProcess(args, 0, stdout="16\n", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            def _fake_git_bytes(_cwd, *args, **_kwargs):
                spec = args[-1] if args else ""
                if spec.endswith(":src/verify_oos.py"):
                    return subprocess.CompletedProcess(args, 0, stdout=b"a = 1\n", stderr=b"")
                if spec.endswith(":src/worker_oos.py"):
                    return subprocess.CompletedProcess(args, 0, stdout=b"bad = 0\n", stderr=b"")
                return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"")

            with (
                patch("teamupd.runtime._run_git", side_effect=_fake_git),
                patch("teamupd.runtime._run_git_bytes", side_effect=_fake_git_bytes),
                patch.object(
                    rt,
                    "_collect_worktree_changes",
                    return_value=["src/allowed.py", "src/verify_oos.py", "src/worker_oos.py"],
                ),
            ):
                res = rt.commit_scoped_changes(
                    handle,
                    ["src/allowed.py"],
                    "msg",
                    pre_verify_changed={"src/allowed.py", "src/worker_oos.py"},
                )

            self.assertFalse(res.ok)
            self.assertEqual(res.reason_code, "headless_write_scope_mismatch")
            self.assertEqual(res.out_of_scope_paths, ["src/verify_oos.py", "src/worker_oos.py"])
            by_path = {d["path"]: d for d in res.out_of_scope_details}
            self.assertEqual(by_path["src/verify_oos.py"], {"path": "src/verify_oos.py", "changeKind": "line_ending_only", "stage": "verify"})
            self.assertEqual(by_path["src/worker_oos.py"], {"path": "src/worker_oos.py", "changeKind": "content_changed", "stage": "worker"})

    def test_binary_nul_cat_file_size_error_backslash_and_summary_redaction(self) -> None:
        # Binary NUL bytes are never line_ending_only.
        self.assertFalse(is_line_ending_only_diff(b"\x00abc\n", b"\x00abc\r\n"))
        self.assertFalse(is_line_ending_only_diff(b"abc\n", b"abc\x00\r\n"))

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "src").mkdir()
            f_big = wt / "src" / "big.txt"
            f_big.write_bytes(b"hello\r\n")
            f_win = wt / "src" / "win.py"
            f_win.write_bytes(b"a = 1\r\n")

            show_called: list[str] = []

            def _fake_git_big(_cwd, *args, **_kwargs):
                if args[:2] == ("cat-file", "-s"):
                    return subprocess.CompletedProcess(args, 0, stdout=str(10 * 1024 * 1024) + "\n", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            def _fake_git_bytes_spy(_cwd, *args, **_kwargs):
                show_called.append(" ".join(args))
                return subprocess.CompletedProcess(args, 0, stdout=b"a = 1\n", stderr=b"")

            with (
                patch("teamupd.runtime._run_git", side_effect=_fake_git_big),
                patch("teamupd.runtime._run_git_bytes", side_effect=_fake_git_bytes_spy),
            ):
                det_big = classify_out_of_scope_path(wt, "deadbeef", "src/big.txt", stage="worker")
                self.assertEqual(det_big, {"path": "src/big.txt", "changeKind": "content_changed", "stage": "worker"})
                self.assertEqual(show_called, [])

            # Non-missing git error (e.g. corrupt/timeout) conservatively reports content_changed, not untracked.
            def _fake_git_err(_cwd, *args, **_kwargs):
                return subprocess.CompletedProcess(args, 128, stdout="", stderr="fatal: unable to read object")

            with patch("teamupd.runtime._run_git", side_effect=_fake_git_err):
                det_err = classify_out_of_scope_path(wt, "deadbeef", "src/win.py", stage="worker")
                self.assertEqual(det_err, {"path": "src/win.py", "changeKind": "content_changed", "stage": "worker"})

            # Windows backslash path is slash-normalized before git cat-file / show.
            def _fake_git_win(_cwd, *args, **_kwargs):
                if args[:2] == ("cat-file", "-s") and args[-1] == "deadbeef:src/win.py":
                    return subprocess.CompletedProcess(args, 0, stdout="6\n", stderr="")
                return subprocess.CompletedProcess(args, 128, stdout="", stderr="fatal: does not exist")

            with (
                patch("teamupd.runtime._run_git", side_effect=_fake_git_win),
                patch("teamupd.runtime._run_git_bytes", side_effect=_fake_git_bytes_spy),
            ):
                det_win = classify_out_of_scope_path(wt, "deadbeef", r"src\win.py", stage="verify")
                self.assertEqual(det_win, {"path": "src/win.py", "changeKind": "line_ending_only", "stage": "verify"})

        # format_scope_mismatch_summary redacts secret-like tokens in out-of-scope filenames.
        secret_tok = "sk-" + "A" * 32
        summary = format_scope_mismatch_summary([f"src/{secret_tok}.txt"])
        self.assertNotIn(secret_tok, summary)

    def test_p2_6_multi_round_self_repair_preserves_verify_stage_until_worker_edits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "ok.py").write_text("x = 1\n", encoding="utf-8")

            # Case 1: Round 0 verify creates generated.log; Round 1 self-repair only edits ok.py.
            first_seen: dict[str, str] = {}
            post_fps: dict[str, str] = {}
            pre0 = update_stage_tracking_pre_verify(wt, {"ok.py"}, first_seen, post_fps)
            self.assertEqual(pre0, {"ok.py"})
            self.assertEqual(first_seen, {"ok.py": "worker"})

            # Verify creates generated.log.
            (wt / "generated.log").write_text("verify output\n", encoding="utf-8")
            update_stage_tracking_post_verify(wt, {"ok.py"}, {"ok.py", "generated.log"}, first_seen, post_fps)
            self.assertEqual(first_seen["generated.log"], "verify")
            self.assertIn("generated.log", post_fps)

            # Round 1 worker only edits ok.py (generated.log untouched).
            (wt / "ok.py").write_text("x = 2\n", encoding="utf-8")
            pre1 = update_stage_tracking_pre_verify(wt, {"ok.py", "generated.log"}, first_seen, post_fps)
            self.assertEqual(pre1, {"ok.py"})
            self.assertEqual(first_seen["generated.log"], "verify")

            # Case 2: Round 2 worker edits generated.log -> fingerprint changes -> attributed to worker.
            (wt / "generated.log").write_text("verify output + worker edit\n", encoding="utf-8")
            pre2 = update_stage_tracking_pre_verify(wt, {"ok.py", "generated.log"}, first_seen, post_fps)
            self.assertEqual(pre2, {"ok.py", "generated.log"})
            self.assertEqual(first_seen["generated.log"], "worker")

    def test_p2_6_reverted_worker_file_recreated_by_verify_is_tagged_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "ok.py").write_text("x = 1\n", encoding="utf-8")
            (wt / "foo.txt").write_text("worker draft\n", encoding="utf-8")

            first_seen: dict[str, str] = {}
            post_fps: dict[str, str] = {}

            # Round 0: worker modifies ok.py and foo.txt.
            pre0 = update_stage_tracking_pre_verify(wt, {"ok.py", "foo.txt"}, first_seen, post_fps)
            self.assertEqual(pre0, {"ok.py", "foo.txt"})
            self.assertEqual(first_seen["foo.txt"], "worker")
            update_stage_tracking_post_verify(wt, {"ok.py", "foo.txt"}, {"ok.py", "foo.txt"}, first_seen, post_fps)

            # Round 1 self-repair: worker reverts foo.txt so it is no longer in pre_set.
            (wt / "foo.txt").unlink()
            pre1 = update_stage_tracking_pre_verify(wt, {"ok.py"}, first_seen, post_fps)
            self.assertEqual(pre1, {"ok.py"})
            self.assertNotIn("foo.txt", first_seen)
            self.assertNotIn("foo.txt", post_fps)

            # Round 1 verify recreates foo.txt -> must be attributed to verify, not stale worker.
            (wt / "foo.txt").write_text("recreated by verify\n", encoding="utf-8")
            update_stage_tracking_post_verify(wt, {"ok.py"}, {"ok.py", "foo.txt"}, first_seen, post_fps)
            self.assertEqual(first_seen["foo.txt"], "verify")
            self.assertIn("foo.txt", post_fps)

    def test_p2_6_fingerprint_worktree_path_blocks_parent_symlink_without_reading(self) -> None:
        with tempfile.TemporaryDirectory() as td_wt, tempfile.TemporaryDirectory() as td_out:
            wt = Path(td_wt)
            out_dir = Path(td_out)
            outside_file = out_dir / "secret.txt"
            outside_file.write_text("outside-secret-content\n", encoding="utf-8")
            (wt / "sub").mkdir(parents=True, exist_ok=True)
            (wt / "sub" / "plain.txt").write_text("hello\n", encoding="utf-8")

            # Always-run guard: when _has_link_or_reparse_in_tree flags an ancestor symlink/reparse point,
            # fingerprint_worktree_path must return without calling read_bytes() or lstat() on the leaf.
            read_calls: list[Path] = []
            orig_read_bytes = Path.read_bytes

            def _spy_read_bytes(self_path: Path) -> bytes:
                read_calls.append(self_path)
                return orig_read_bytes(self_path)

            with (
                patch("teamupd.runtime._has_link_or_reparse_in_tree", return_value=True),
                patch.object(Path, "read_bytes", _spy_read_bytes),
            ):
                fp_val = fingerprint_worktree_path(wt, "sub/plain.txt")
                self.assertEqual(fp_val, "symlink:ancestor")
                self.assertEqual(read_calls, [])

            # When OS permits directory symlinks, verify a real parent symlink is blocked without reading outside_file.
            link_dir = wt / "linked_dir"
            try:
                os.symlink(str(out_dir), str(link_dir), target_is_directory=True)
            except (OSError, NotImplementedError):
                return
            read_calls.clear()
            with patch.object(Path, "read_bytes", _spy_read_bytes):
                fp_real = fingerprint_worktree_path(wt, "linked_dir/secret.txt")
                self.assertEqual(fp_real, "symlink:ancestor")
                self.assertEqual(read_calls, [])

    def test_p2_8_non_timeout_outcomes_reset_consecutive_timeout_streak(self) -> None:
        reset_reviewer_cooldowns()
        try:
            with patch.dict(
                os.environ,
                {"TEAMUP_REVIEW_COOLDOWN_SEC": "120", "TEAMUP_REVIEW_COOLDOWN_THRESHOLD": "2"},
            ):
                # timed_out -> error -> timed_out must NOT enter cooldown.
                record_reviewer_outcome("codex", "timed_out", now=100.0)
                record_reviewer_outcome("codex", "error", now=105.0)
                self.assertEqual(get_reviewer_cooldown_snapshot(now=106.0)["codex"]["consecutiveTimeouts"], 0)
                record_reviewer_outcome("codex", "timed_out", now=110.0)
                self.assertFalse(is_reviewer_in_cooldown("codex", now=111.0))
                self.assertEqual(get_reviewer_cooldown_snapshot(now=111.0)["codex"]["consecutiveTimeouts"], 1)

                # timed_out -> invalid_output -> timed_out must NOT enter cooldown.
                record_reviewer_outcome("antigravity", "timed_out", now=200.0)
                record_reviewer_outcome("antigravity", "invalid_output", now=205.0)
                self.assertEqual(get_reviewer_cooldown_snapshot(now=206.0)["antigravity"]["consecutiveTimeouts"], 0)
                record_reviewer_outcome("antigravity", "timed_out", now=210.0)
                self.assertFalse(is_reviewer_in_cooldown("antigravity", now=211.0))
                self.assertEqual(get_reviewer_cooldown_snapshot(now=211.0)["antigravity"]["consecutiveTimeouts"], 1)

                # Adjacent timed_out -> timed_out MUST enter cooldown.
                record_reviewer_outcome("antigravity", "timed_out", now=215.0)
                self.assertTrue(is_reviewer_in_cooldown("antigravity", now=216.0))
                self.assertEqual(get_reviewer_cooldown_snapshot(now=216.0)["antigravity"]["consecutiveTimeouts"], 2)
        finally:
            reset_reviewer_cooldowns()


if __name__ == "__main__":
    unittest.main()
